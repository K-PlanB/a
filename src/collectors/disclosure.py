"""공시 수집기 (function_spec/공시수집.md).

DART 고유번호 → 최근 90일 공시 목록을 DART list.json 에서 조회해 원천 값 그대로 반환한다.
- 주요 10건 선별·우선순위는 정제 단계, 원문 확인은 작업자 에이전트 담당 → 여기서는 하지 않는다.
- 어떤 상황에서도 예외를 밖으로 던지지 않고 SourceResult 로 상태를 알린다.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# 키 오류 판정·재시도·비밀값 가리기는 식별과 같은 DART 공용 모듈을 쓴다
from src.collectors.dart import (
    DART_KEY_ERRORS,
    DART_TIMEOUT,
    RETRY_WAITS,
    CollectTimeoutError,
    DartKeyError,
    DartNoRetryError,
    Deadline,
    get_api_key,
    retry,
)
from src.collectors.dart import mask as _mask
from src.schemas import CompanyId, Disclosure, DisclosureList, SourceResult

logger = logging.getLogger(__name__)

SOURCE = "DART OpenAPI (list)"
KST = ZoneInfo("Asia/Seoul")
DART_LIST_URL = "https://opendart.fss.or.kr/api/list.json"
DART_VIEW_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"

PERIOD_DAYS = 90  # 양 끝 포함 90일 → bgn_de = as_of - 89일
PAGE_COUNT = 100  # DART 한 페이지 최대 건수
MAX_PAGES = 30  # 호출(유형)당 최대 3,000건. 3~4월엔 임원 지분공시가 몰린다 (삼성전자 1,831건)

STATUS_OK = "000"
STATUS_NO_DATA = "013"  # 조회된 데이터 없음 → 실패가 아니라 0건
STATUS_LIMIT = "020"  # 일일 요청 한도 초과 → 재시도해도 소용없음

# 유형별 조회: 응답에 공시 유형이 없으므로 pblntf_ty 를 바꿔 조회한 결과로 종류를 판정한다
CATEGORY_TYPES: dict[str, str] = {"A": "정기공시", "B": "주요사항보고", "D": "지분공시"}

DEFAULT_SAVE_DIR = Path("prac_json")

# DART 응답 JSON(dict) 하나를 돌려주는 함수. 테스트에서 가짜로 바꿔 끼운다
Fetcher = Callable[[dict], dict]


class DartFormatError(RuntimeError):
    """응답 형식 이상 (필드 누락·날짜 파싱 실패·요청과 다른 회사/기간 등) → status=error."""


# ---------------------------------------------------------------------------
# 외부 호출 (테스트에서 mock 하기 쉽도록 얇게 분리)
# ---------------------------------------------------------------------------


def fetch_page(params: dict) -> dict:
    """DART list.json 한 페이지를 받아 JSON 을 그대로 돌려준다.

    키가 URL 쿼리에 들어가므로, 여기서 나는 예외(requests 오류 메시지에 URL 포함)는
    호출한 쪽에서 반드시 mask 를 거쳐 기록한다.
    """
    import requests

    resp = requests.get(DART_LIST_URL, params=params, timeout=DART_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# 캐시: 키 = (corp_code, end_de)
# ---------------------------------------------------------------------------


class DisclosureCache:
    """같은 실행 안에서 같은 기업·같은 날이면 DART 를 다시 부르지 않는다 (일 2만 건 한도 보호)."""

    def __init__(self) -> None:
        self.data: dict[tuple[str, date], DisclosureList] = {}

    def get(self, corp_code: str, end_de: date) -> DisclosureList | None:
        return self.data.get((corp_code, end_de))

    def put(self, corp_code: str, end_de: date, dl: DisclosureList) -> None:
        self.data[(corp_code, end_de)] = dl

    def clear(self) -> None:
        self.data.clear()


_CACHE = DisclosureCache()


# ---------------------------------------------------------------------------
# 진입점
# ---------------------------------------------------------------------------


def collect_disclosures(
    company: CompanyId,
    as_of: date | None = None,
    *,
    fetch: Fetcher = fetch_page,
    sleep: Callable[[float], None] = time.sleep,
    cache: DisclosureCache | None = _CACHE,
    save_dir: Path | str | None = DEFAULT_SAVE_DIR,
    clock: Callable[[], float] = time.monotonic,
) -> SourceResult[DisclosureList]:
    """기업의 최근 90일(as_of 포함) 공시 목록을 수집한다.

    결과(성공·실패 모두)는 save_dir 에 JSON 으로 저장한다. save_dir=None 이면 저장 안 함.
    fetch / sleep / cache / clock 은 테스트 주입용. 운영 코드에서는 기본값을 쓴다.
    """
    as_of = as_of or datetime.now(KST).date()
    # 공시는 휴장일과 무관하게 접수되므로 시세(전일 기준)와 달리 오늘까지 포함한다
    end_de = as_of
    bgn_de = as_of - timedelta(days=PERIOD_DAYS - 1)

    result = _collect(company.corp_code, bgn_de, end_de, fetch, sleep, cache, Deadline(clock=clock))
    if save_dir is not None:
        save_json(result, company.ticker, end_de, Path(save_dir))
    return result


def save_json(
    result: SourceResult[DisclosureList], ticker: str, end_de: date, save_dir: Path
) -> Path | None:
    """수집 결과를 {종목코드}_{end_de}_disclosure.json 으로 저장한다.

    저장 실패(권한·디스크 등)는 경고만 남기고 넘어간다 → 수집 결과 자체에는 영향 없음.
    """
    path = save_dir / f"{ticker}_{end_de:%Y%m%d}_disclosure.json"
    try:
        save_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    except OSError as e:
        logger.warning("공시 JSON 저장 실패(%s): %s", path, type(e).__name__)
        return None
    return path


def _collect(
    corp_code: str | None,
    bgn_de: date,
    end_de: date,
    fetch: Fetcher,
    sleep: Callable[[float], None],
    cache: DisclosureCache | None,
    deadline: Deadline,
) -> SourceResult[DisclosureList]:
    """실제 수집 로직 (전체 목록 → 유형별 판정 → 정렬 → 상태 판정)."""
    # 조회 대상이 없으면 DART 를 부르지 않는다
    if not corp_code:
        return _result("error", error="DART 고유번호(corp_code) 없음")

    if cache is not None and (hit := cache.get(corp_code, end_de)) is not None:
        return _result("success", data=hit)

    key = get_api_key()
    if not key:
        return _result("error", error="DART API 키 미설정 (DART_API_KEY 환경변수 필요)")

    base = {
        "crtfc_key": key,
        "corp_code": corp_code,
        "bgn_de": f"{bgn_de:%Y%m%d}",
        "end_de": f"{end_de:%Y%m%d}",
        "last_reprt_at": "Y",  # 정정된 공시는 최종본만 (정정 전 원본 중복 방지)
        "sort": "date",
        "sort_mth": "desc",
        "page_count": PAGE_COUNT,
    }

    # 1) 전체 목록 (호출 1) ---------------------------------------------------
    try:
        fetched = _fetch_all(base, fetch, sleep, deadline)
    except CollectTimeoutError as e:
        return _result("error", error=f"DART 조회 시간 초과: {e}")
    except DartNoRetryError as e:
        return _result("error", error=_mask(str(e)))
    except DartFormatError as e:
        return _result("error", error=_mask(f"DART 응답 형식 이상: {e}"))
    except Exception as e:  # noqa: BLE001 — 네트워크·점검 등 재시도 소진
        return _result(
            "error",
            error=_mask(
                f"DART 조회 실패(재시도 {len(RETRY_WAITS)}회 소진): {type(e).__name__}: {e}"
            ),
        )
    if fetched is None:  # 013: 90일간 공시 0건
        # 0건은 실패가 아니다 → 빈 목록을 주어야 리포트가 "수집 실패"와 구분한다
        none_found = DisclosureList(bgn_de=bgn_de, end_de=end_de, total_count=0, items=[])
        return _result("empty", data=none_found, error="최근 90일간 공시 없음 (DART 013)")
    rows, total_count = fetched

    # 페이지를 합친 뒤 접수번호로 중복 제거 (페이지 경계에 새 공시가 끼어 밀리는 경우 대비)
    unique: dict[str, dict] = {}
    for row in rows:
        unique.setdefault(str(row.get("rcept_no", "")), row)
    limit = MAX_PAGES * PAGE_COUNT
    if total_count > limit:  # 다시 실행해도 같으므로 건수 불일치와 다르게 안내한다
        return _result("error", error=f"공시 {total_count:,}건: 수집 상한 {limit:,}건 초과")
    if len(unique) != total_count:
        return _result(
            "error",
            error=f"공시 건수 불일치: 합친 건수 {len(unique)} ≠ total_count {total_count} (다시 실행)",
        )

    # 2) 유형별 조회 (호출 2~4) — 실패해도 목록 자체는 정확하므로 '기타'로 두고 진행 ------------
    category_of: dict[str, str] = {}
    failed_types: list[str] = []
    timeout_note = ""
    for ty, category in CATEGORY_TYPES.items():
        try:
            typed = _fetch_all({**base, "pblntf_ty": ty}, fetch, sleep, deadline)
            # 읽기까지 try 안: 응답이 깨져도 이미 받은 목록은 돌려준다 (None = 그 유형 0건)
            for row in typed[0] if typed else []:
                category_of.setdefault(str(row.get("rcept_no", "")), category)
        except CollectTimeoutError as e:
            timeout_note = f" ({e})"
            failed_types.append(ty)
        except Exception as e:  # noqa: BLE001 — 키·한도·네트워크·형식 모두 '분류 실패'로 처리
            logger.warning(
                "공시 유형 %s 조회 실패 → 기타로 둠: %s", ty, _mask(f"{type(e).__name__}: {e}")
            )
            failed_types.append(ty)

    # 3) 해석 — 예상 못한 형식도 예외 대신 error 로 돌려준다 ------------------------
    try:
        items = [_to_disclosure(row, category_of) for row in unique.values()]
        _check_request(list(unique.values()), items, corp_code, bgn_de, end_de)
    except DartFormatError as e:
        return _result("error", error=_mask(f"DART 응답이 요청과 다름: {e}"))
    except Exception as e:  # noqa: BLE001 — 스펙: 예외를 밖으로 던지지 않는다
        return _result("error", error=_mask(f"DART 응답 형식 이상: {type(e).__name__}: {e}"))

    # 최신순, 같은 날이면 접수번호가 큰(나중에 접수된) 것 먼저
    items.sort(key=lambda d: (d.rcept_dt, d.rcept_no), reverse=True)
    dl = DisclosureList(bgn_de=bgn_de, end_de=end_de, total_count=total_count, items=items)

    if failed_types:
        # 목록은 온전하지만 분류 일부가 빠졌다 → 부분 성공 (공시수집 결정 7)
        detail = ", ".join(failed_types) + timeout_note
        return _result("partial", data=dl, error=f"유형 분류 일부 실패: {detail}")
    # 분류까지 온전히 끝난 결과만 캐시한다 (일부 실패분은 다음 호출에서 다시 시도)
    if cache is not None:
        cache.put(corp_code, end_de, dl)
    return _result("success", data=dl)


# ---------------------------------------------------------------------------
# DART 호출 + 페이지 + 재시도
# ---------------------------------------------------------------------------


def _fetch_all(
    params: dict, fetch: Fetcher, sleep: Callable[[float], None], deadline: Deadline
) -> tuple[list[dict], int] | None:
    """한 조건(전체 또는 유형 하나)의 모든 페이지를 받아 (행 목록, total_count) 로 돌려준다.

    013(0건)이면 None. 재시도 불가 오류는 DartNoRetryError, 형식 이상은 DartFormatError.
    """
    first = _call(params, 1, fetch, sleep, deadline)
    if first is None:
        return None
    rows = list(first["list"])
    total_count = int(first["total_count"])
    total_page = int(first["total_page"])

    # 페이지 상한 10 → 그 이상은 받지 않는다 (건수 검증에서 error 로 드러남)
    for page in range(2, min(total_page, MAX_PAGES) + 1):
        resp = _call(params, page, fetch, sleep, deadline)
        if resp is not None:
            rows.extend(resp["list"])
    return rows, total_count


def _call(
    params: dict,
    page: int,
    fetch: Fetcher,
    sleep: Callable[[float], None],
    deadline: Deadline | None = None,
) -> dict | None:
    """DART 1회 호출 + 상태 코드 해석 + 재시도(공용 retry). 013 이면 None."""
    return retry(
        lambda: _check(fetch({**params, "page_no": page})),
        sleep,
        no_retry=(DartNoRetryError, DartFormatError),  # 재시도해도 결과가 같다
        label="DART 조회",
        deadline=deadline,
    )


def _check(resp: dict) -> dict | None:
    """DART 응답 상태 코드 판정.

    000 정상 / 013 0건(None) / 키 오류·020 재시도 불가 / 800·900·그 외는 재시도 대상.
    """
    if not isinstance(resp, dict) or "status" not in resp:
        raise DartFormatError("status 필드 없음")
    status = str(resp["status"])
    if status == STATUS_NO_DATA:
        return None
    if status in DART_KEY_ERRORS:
        # 메시지에 키·URL 은 넣지 않는다 (상태 코드만)
        raise DartKeyError(f"DART API 키 오류 (상태 코드 {status})")
    if status == STATUS_LIMIT:
        raise DartNoRetryError("DART 일일 요청 한도 초과 (상태 코드 020)")
    if status != STATUS_OK:
        raise RuntimeError(f"DART 오류 응답 (상태 코드 {status})")  # 점검(800)·기타 → 재시도
    for field in ("list", "total_count", "total_page"):
        if field not in resp:
            raise DartFormatError(f"{field} 필드 없음")
    if not isinstance(resp["list"], list) or not all(isinstance(r, dict) for r in resp["list"]):
        raise DartFormatError("list 가 객체의 목록이 아님")
    return resp


# ---------------------------------------------------------------------------
# 내부 도우미
# ---------------------------------------------------------------------------


def _to_disclosure(row: dict, category_of: dict[str, str]) -> Disclosure:
    """list[] 한 행 → Disclosure. 필드가 빠졌거나 날짜가 이상하면 예외 (→ error)."""
    rcept_no = str(row["rcept_no"])
    rm = str(row["rm"])
    return Disclosure(
        rcept_no=rcept_no,
        rcept_dt=datetime.strptime(str(row["rcept_dt"]), "%Y%m%d").date(),
        report_nm=str(row["report_nm"]),  # 원문 그대로 (스펙)
        flr_nm=str(row["flr_nm"]),
        category=category_of.get(rcept_no, "기타"),
        remarks=rm,
        is_correction="정" in rm,
        url=DART_VIEW_URL.format(rcept_no=rcept_no),
    )


def _check_request(
    rows: list[dict], items: list[Disclosure], corp_code: str, bgn_de: date, end_de: date
) -> None:
    """요청한 회사·기간의 공시인지. 남의 공시·옛 공시가 '최근 주요 공시'로 실리지 않게."""
    if any(str(r.get("corp_code")) != corp_code for r in rows):
        raise DartFormatError("corp_code 다름")
    if any(not bgn_de <= d.rcept_dt <= end_de for d in items):
        raise DartFormatError("rcept_dt 가 조회 기간 밖")


def _result(status, data: DisclosureList | None = None, error: str | None = None):
    return SourceResult[DisclosureList](
        data=data,
        source=SOURCE,
        collected_at=datetime.now(KST),
        status=status,
        error=error,
    )
