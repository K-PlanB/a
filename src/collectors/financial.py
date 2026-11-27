"""재무 수집기 (function_spec/재무수집.md).

DART 고유번호 → 최근 8개 분기 + 최근 3개 사업연도에 필요한 정기보고서 재무제표를
DART fnlttSinglAcntAll.json 에서 받아 **원천 행 그대로** 반환한다.
- 계정 매핑·4분기 계산·억원 변환·YoY 등은 정제 단계 담당 → 여기서는 하지 않는다.
- 12월 결산 회사만 지원한다 (결정 9). 금융회사는 v1 범위 밖 (판별하지는 않음).
- 어떤 상황에서도 예외를 밖으로 던지지 않고 SourceResult 로 상태를 알린다.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# 키 오류 판정·재시도·비밀값 가리기는 식별·공시와 같은 DART 공용 모듈을 쓴다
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
from src.schemas import (
    CompanyId,
    FinancialData,
    FinancialReport,
    FinancialRow,
    MissingReport,
    ReportPeriod,
    SourceResult,
)

logger = logging.getLogger(__name__)

SOURCE = "DART OpenAPI (fnlttSinglAcntAll)"
KST = ZoneInfo("Asia/Seoul")
DART_FS_URL = "https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json"

# 분기 → DART 보고서 코드 (사업보고서는 4분기 자리)
REPRT_CODES: dict[int, str] = {1: "11013", 2: "11012", 3: "11014", 4: "11011"}
QUARTER_LABELS: dict[int, str] = {1: "1분기", 2: "반기", 3: "3분기", 4: "사업보고서"}
# 분기 말일 (12월 결산 기준) — 이 날이 '지나야' 그 분기를 최신 후보로 본다
QUARTER_END: dict[int, tuple[int, int]] = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}

PROBE_COUNT = 3  # 최신 보고서를 찾을 때 거꾸로 살펴볼 기간 수
QUARTER_COUNT = 8  # 5장 8분기 추이
MIN_YEAR = 2015  # DART 가 재무제표를 제공하는 첫 사업연도
FS_DIVS = ("CFS", "OFS")  # 연결 먼저, 없으면 별도 (PRD 6장)
DROP_SJ_DIV = {"SCE"}  # 자본변동표: 리포트에서 쓰지 않고 행 수가 가장 많다

STATUS_OK = "000"
STATUS_NO_DATA = "013"  # 조회된 데이터 없음 → 그 보고서가 (아직) 없다
STATUS_LIMIT = "020"  # 일일 요청 한도 초과 → 재시도해도 소용없음

# 금액 필드: 쉼표 제거 후 int 로 바꾼다 (빈 값·'-'·필드 없음 → None)
AMOUNT_FIELDS = (
    "thstrm_amount",
    "thstrm_add_amount",
    "frmtrm_amount",
    "frmtrm_q_amount",
    "frmtrm_add_amount",
    "bfefrmtrm_amount",
)

DEFAULT_SAVE_DIR = Path("prac_json")

# DART 응답 JSON(dict) 하나를 돌려주는 함수. 테스트에서 가짜로 바꿔 끼운다
Fetcher = Callable[[dict], dict]

# (사업연도, 분기) — 계획·정렬에 쓰는 내부 표현
Period = tuple[int, int]


class DartFormatError(RuntimeError):
    """응답 형식 이상·요청 불일치 → 최신이면 error (어느 기간의 보고서인지 확실하지 않다)."""


class DartContentError(RuntimeError):
    """요청한 보고서는 맞는데 내용을 쓸 수 없다 → 그 보고서만 뺀다 (최신이면 먼저 재요청).

    DartFormatError(재시도 안 함)를 물려받지 않는다: 최신 보고서에서는 재시도 대상이라서.
    """


# ---------------------------------------------------------------------------
# 외부 호출 (테스트에서 mock 하기 쉽도록 얇게 분리)
# ---------------------------------------------------------------------------


def fetch_report(params: dict) -> dict:
    """DART fnlttSinglAcntAll.json 1회 호출 결과 JSON 을 그대로 돌려준다.

    키가 URL 쿼리에 들어가므로, 여기서 나는 예외(requests 오류 메시지에 URL 포함)는
    호출한 쪽에서 반드시 mask 를 거쳐 기록한다.
    """
    import requests

    resp = requests.get(DART_FS_URL, params=params, timeout=DART_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# 캐시: 키 = (corp_code, as_of)
# ---------------------------------------------------------------------------


class FinancialCache:
    """같은 실행 안에서 같은 기업·같은 날이면 DART 를 다시 부르지 않는다 (일 2만 건 한도 보호)."""

    def __init__(self) -> None:
        self.data: dict[tuple[str, date], FinancialData] = {}

    def get(self, corp_code: str, as_of: date) -> FinancialData | None:
        return self.data.get((corp_code, as_of))

    def put(self, corp_code: str, as_of: date, fd: FinancialData) -> None:
        self.data[(corp_code, as_of)] = fd

    def clear(self) -> None:
        self.data.clear()


_CACHE = FinancialCache()


# ---------------------------------------------------------------------------
# 기간 계산 (순수 함수 — 단위 테스트로 바로 확인)
# ---------------------------------------------------------------------------


def _shift(p: Period, n: int) -> Period:
    """분기를 n 칸 옮긴다 (음수면 과거로). 예: (2026, 1) 에서 -1 → (2025, 4)."""
    idx = p[0] * 4 + (p[1] - 1) + n
    return idx // 4, idx % 4 + 1


def probe_candidates(as_of: date) -> list[Period]:
    """최신 보고서 후보: as_of 이전에 '끝난' 가장 최근 분기부터 거꾸로 PROBE_COUNT 개.

    분기 말일 당일은 아직 끝나지 않은 것으로 본다 (말일 < as_of 여야 후보).
    제출 기한은 따지지 않는다 → 실제로 있는지는 DART 조회 결과(013)로 판단한다.
    """
    p: Period = (as_of.year, 4)
    while date(p[0], *QUARTER_END[p[1]]) >= as_of:
        p = _shift(p, -1)
    return [_shift(p, -i) for i in range(PROBE_COUNT)]


def plan_reports(latest: Period) -> tuple[list[Period], Period, list[Period]]:
    """최신 기간으로 (8개 분기, 사업보고서 기간, 받을 보고서 목록) 을 만든다.

    - 1·2·3분기 → 그 분기 보고서
    - 4분기 → 그 해 사업보고서 + 같은 해 3분기 보고서 (4분기 = 연간 − 3분기 누적, 정제 단계 계산용)
    - 6장 3개년 → 최신 사업보고서 1개 (당기·전기·전전기가 함께 들어 있다)
    """
    quarters = [_shift(latest, -i) for i in range(QUARTER_COUNT - 1, -1, -1)]  # 오래된 순
    annual: Period = latest if latest[1] == 4 else (latest[0] - 1, 4)

    needed: set[Period] = {annual}
    for y, q in quarters:
        needed.add((y, q))
        if q == 4:
            needed.add((y, 3))
    return quarters, annual, sorted(needed)


def _period(p: Period) -> ReportPeriod:
    return ReportPeriod(bsns_year=p[0], reprt_code=REPRT_CODES[p[1]], quarter=p[1])


def _label(p: Period) -> str:
    return f"{p[0]} {QUARTER_LABELS[p[1]]}"


# ---------------------------------------------------------------------------
# 진입점
# ---------------------------------------------------------------------------


def collect_financials(
    company: CompanyId,
    as_of: date | None = None,
    *,
    fetch: Fetcher = fetch_report,
    sleep: Callable[[float], None] = time.sleep,
    cache: FinancialCache | None = _CACHE,
    save_dir: Path | str | None = DEFAULT_SAVE_DIR,
    clock: Callable[[], float] = time.monotonic,
) -> SourceResult[FinancialData]:
    """기업의 최근 8개 분기 + 최근 사업보고서 재무제표 원천 행을 수집한다.

    결과(성공·실패 모두)는 save_dir 에 JSON 으로 저장한다. save_dir=None 이면 저장 안 함.
    fetch / sleep / cache / clock 은 테스트 주입용. 운영 코드에서는 기본값을 쓴다.
    """
    as_of = as_of or datetime.now(KST).date()
    try:
        result = _collect(company.corp_code, as_of, fetch, sleep, cache, Deadline(clock=clock))
    except Exception as e:  # noqa: BLE001 — 스펙: 예외를 밖으로 던지지 않는다
        result = _result("error", error=_mask(f"재무 수집 중 예외: {type(e).__name__}: {e}"))
    if save_dir is not None:
        save_json(result, company.ticker, as_of, Path(save_dir))
    return result


def save_json(
    result: SourceResult[FinancialData], ticker: str, as_of: date, save_dir: Path
) -> Path | None:
    """수집 결과를 {종목코드}_{as_of}_financial.json 으로 저장한다.

    저장 실패(권한·디스크 등)는 경고만 남기고 넘어간다 → 수집 결과 자체에는 영향 없음.
    """
    path = save_dir / f"{ticker}_{as_of:%Y%m%d}_financial.json"
    try:
        save_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    except OSError as e:
        logger.warning("재무 JSON 저장 실패(%s): %s", path, type(e).__name__)
        return None
    return path


def _collect(
    corp_code: str | None,
    as_of: date,
    fetch: Fetcher,
    sleep: Callable[[float], None],
    cache: FinancialCache | None,
    deadline: Deadline,
) -> SourceResult[FinancialData]:
    """실제 수집 로직 (최신 보고서 찾기 → 조회 계획 → 보고서 받기 → 상태 판정)."""
    # 조회 대상이 없으면 DART 를 부르지 않는다
    if not corp_code:
        return _result("error", error="DART 고유번호(corp_code) 없음")

    if cache is not None and (hit := cache.get(corp_code, as_of)) is not None:
        return _result("success", data=hit)

    key = get_api_key()
    if not key:
        return _result("error", error="DART API 키 미설정 (DART_API_KEY 환경변수 필요)")

    def get(p: Period, *, retry_content: bool = False) -> FinancialReport | None:
        return _get_report(key, corp_code, p, fetch, sleep, deadline, retry_content=retry_content)

    # 1) 최신 보고서 찾기 — 여기서 실패하면 8분기 계획 자체를 세울 수 없다 → error ------------
    got: dict[Period, FinancialReport] = {}
    latest: Period | None = None
    bad_latest = ""  # 최신 보고서가 있는 건 확실하지만 못 쓰는 사유
    candidates = probe_candidates(as_of)
    for p in candidates:
        try:
            report = get(p, retry_content=True)  # 최신 보고서는 리포트의 기준 → 버리기 전에 재요청
        except DartNoRetryError as e:
            return _result("error", error=_mask(str(e)))
        except DartContentError as e:
            # 재요청해도 이상하다. 어느 분기가 최신인지는 확실하니 이 보고서만 뺀다 (재무수집 결정 13)
            bad_latest = _mask(str(e))
            logger.warning("재무 최신 보고서 %s 내용 이상: %s", _label(p), bad_latest)
            latest = p
            break
        except DartFormatError as e:
            return _result("error", error=_mask(f"DART 응답 형식 이상: {e}"))
        except CollectTimeoutError as e:
            return _result("error", error=f"DART 조회 시간 초과: {e}")
        except Exception as e:  # noqa: BLE001 — 네트워크·점검 등 재시도 소진
            return _result("error", error=_retry_exhausted(e))
        if report is not None:
            latest = p
            got[p] = report
            break
    if latest is None:
        tried = ", ".join(_label(p) for p in candidates)
        return _result("empty", error=f"최근 정기보고서 없음 (조회: {tried})")

    # 2) 조회 계획 → 3) 보고서 받기 -------------------------------------------------------
    quarters, annual, needed = plan_reports(latest)
    missing: list[tuple[Period, str]] = []
    timeout_note = ""
    for p in reversed(needed):  # 최신부터 → 시간이 끊겨도 최근 분기가 남는다
        if p in got:  # 1)에서 이미 받은 보고서는 다시 부르지 않는다
            continue
        if bad_latest and p == latest:
            missing.append((p, "조회 실패"))
            continue
        try:
            report = get(p)
        except DartNoRetryError as e:
            # 키 오류·한도 초과는 다음 호출도 똑같이 실패 → 바로 중단
            return _result("error", error=_mask(str(e)))
        except (DartFormatError, DartContentError) as e:
            # 최신이 아닌 보고서 1개가 이상해도 나머지는 살린다 (재요청하지 않는다)
            logger.warning("재무 보고서 %s 형식 이상: %s", _label(p), _mask(str(e)))
            missing.append((p, "조회 실패"))
            continue
        except CollectTimeoutError as e:
            # 시간이 다 됐다 → 남은 기간은 요청 없이 같은 처리로 빠진다
            timeout_note = f" · {e}"
            missing.append((p, "조회 실패"))
            continue
        except Exception as e:  # noqa: BLE001 — 이 보고서만 빠진 것으로 두고 계속
            logger.warning("재무 보고서 %s 조회 실패: %s", _label(p), _retry_exhausted(e))
            missing.append((p, "조회 실패"))
            continue
        if report is None:
            missing.append((p, "미제출"))
        else:
            got[p] = report

    missing.sort()  # 받은 순서는 최신부터지만 결과는 오래된 순
    if not got:
        why = f"최신: {bad_latest}{timeout_note}"
        return _result("error", error=f"쓸 수 있는 재무 보고서 없음 ({why})")

    fd = FinancialData(
        latest=_period(latest),
        quarters=[_period(p) for p in quarters],
        annual=_period(annual),
        reports=[got[p] for p in sorted(got)],
        missing=[
            MissingReport(bsns_year=p[0], reprt_code=REPRT_CODES[p[1]], reason=reason)
            for p, reason in missing
        ],
    )

    # 4) 상태 판정 — 일부가 빠져도 받은 분기로 2·5·6장 일부를 만들 수 있다 → partial ---------
    if missing:
        detail = ", ".join(f"{_label(p)}({reason})" for p, reason in missing)
        if bad_latest:
            detail += f" · 최신 보고서 내용 이상: {bad_latest}"
        return _result("partial", data=fd, error=f"일부 보고서 없음: {detail}{timeout_note}")
    # 온전히 다 받은 결과만 캐시한다 (partial 은 다음 실행에서 빠진 보고서가 생겼을 수 있다)
    if cache is not None:
        cache.put(corp_code, as_of, fd)
    return _result("success", data=fd)


# ---------------------------------------------------------------------------
# DART 호출: 보고서 하나 (연결 → 별도) + 재시도
# ---------------------------------------------------------------------------


def _get_report(
    key: str,
    corp_code: str,
    p: Period,
    fetch: Fetcher,
    sleep: Callable[[float], None],
    deadline: Deadline,
    *,
    retry_content: bool = False,
) -> FinancialReport | None:
    """보고서 하나를 받는다. 연결(CFS) 먼저, 013 이면 별도(OFS). 둘 다 없으면 None(미제출).

    2015년 이전 사업연도는 DART 가 제공하지 않으므로 부르지 않고 None.
    재시도 불가 오류는 DartNoRetryError, 형식 이상·요청 불일치는 DartFormatError,
    내용 이상은 DartContentError, 재시도 소진은 원래 예외.
    retry_content=True(최신 보고서)면 내용 이상도 재요청한다.
    """
    if p[0] < MIN_YEAR:
        return None
    for fs_div in FS_DIVS:
        params = {
            "crtfc_key": key,
            "corp_code": corp_code,
            "bsns_year": str(p[0]),
            "reprt_code": REPRT_CODES[p[1]],
            "fs_div": fs_div,
        }
        report = _request_report(params, p, fs_div, fetch, sleep, deadline, retry_content)
        if report is not None:
            return report
    return None


def _request_report(
    params: dict,
    p: Period,
    fs_div: str,
    fetch: Fetcher,
    sleep: Callable[[float], None],
    deadline: Deadline,
    retry_content: bool,
) -> FinancialReport | None:
    """연결 또는 별도 하나를 재시도까지 포함해 받는다. 013 이면 None."""
    seen: DartContentError | None = None  # 내용 이상을 봤다 = 이 보고서가 제출된 것은 확실하다

    def attempt() -> FinancialReport | None:
        nonlocal seen
        try:
            resp = _check(fetch(params))
            if resp is not None:
                return _to_report(resp, p, fs_div, params)
        except DartNoRetryError:
            raise
        except DartContentError as e:
            seen = e
            raise
        except Exception:
            if seen is None:
                raise
        # 여기 오면 013 이거나, 내용 이상을 본 뒤의 다른 실패다.
        # 제출된 게 확실한데 None 을 주면 별도·이전 분기로 내려간다 → 처음 본 사유로 계속 재요청
        if seen is not None:
            raise seen
        return None

    no_retry: tuple[type[BaseException], ...] = (DartNoRetryError, DartFormatError)
    if not retry_content:
        no_retry += (DartContentError,)
    try:
        return retry(attempt, sleep, no_retry=no_retry, label="DART 재무 조회", deadline=deadline)
    except CollectTimeoutError as e:
        if seen is None:
            raise
        raise DartContentError(f"{seen} (시간 제한으로 재요청 중단)") from e
    except DartContentError as e:
        if not retry_content:
            raise
        raise DartContentError(f"{e} (재요청 {len(RETRY_WAITS)}회 소진)") from e


def _check(resp: dict) -> dict | None:
    """DART 응답 상태 코드 판정.

    000 정상 / 013 없음(None) / 키 오류·020 재시도 불가 / 800·900·000+빈 목록·그 외는 재시도 대상.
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
    if not isinstance(resp.get("list"), list):
        raise DartFormatError("list 필드 없음")
    if not resp["list"]:
        # 없음은 013 뿐. 여기서 None 을 주면 별도·이전 분기 값이 성공처럼 들어온다
        raise RuntimeError("DART 정상 응답인데 0행")
    return resp


# ---------------------------------------------------------------------------
# 응답 해석
# ---------------------------------------------------------------------------


def _to_report(resp: dict, p: Period, fs_div: str, params: dict) -> FinancialReport:
    """응답 → FinancialReport. 요청 확인 → 내용 확인 순서 (어디서 걸렸는지에 따라 상태가 다르다)."""
    raw = resp["list"]
    # 1) 요청한 보고서인가. 아니면 그 분기가 제출됐다는 증거가 없다
    _check_request(raw, params)
    # 2) 요청한 보고서는 맞다 → 여기부터의 문제는 이 보고서만 빼면 된다
    try:
        return _read_content(raw, p, fs_div)
    except DartFormatError as e:
        raise DartContentError(str(e)) from e


def _check_request(raw: list, params: dict) -> None:
    """모든 행의 회사·연도·보고서 종류가 요청과 같은지."""
    for r in raw:
        if not isinstance(r, dict):
            raise DartFormatError("list 행이 객체가 아님")
        for field in ("corp_code", "bsns_year", "reprt_code"):
            if str(r.get(field)) != params[field]:
                raise DartFormatError(f"{field} 요청과 다름")


def _read_content(raw: list[dict], p: Period, fs_div: str) -> FinancialReport:
    """행을 읽고 값이 쓸 만한지 본다. SCE 행은 버리고, 나머지는 응답 순서 그대로."""
    try:
        rcept_no = str(raw[0]["rcept_no"])
    except (KeyError, TypeError, IndexError) as e:
        raise DartFormatError("rcept_no 필드 없음") from e
    try:
        # 실적 발표일 단계가 접수번호 앞 8자리로 날짜를 만든다 → 실제 있는 날짜인지 여기서 거른다
        datetime.strptime(rcept_no[:8], "%Y%m%d")
    except ValueError as e:
        raise DartFormatError("접수번호의 날짜 이상") from e
    rows = [_to_row(r) for r in raw if r.get("sj_div") not in DROP_SJ_DIV]
    # 0·음수는 값이다. 당기 값이 한 칸도 없을 때만 막는다 (일부 계정이 없는 회사는 정상)
    if all(r.thstrm_amount is None and r.thstrm_add_amount is None for r in rows):
        raise DartFormatError("당기 금액 없음")
    if any(r.currency != "KRW" for r in rows):
        raise DartFormatError(
            "통화가 KRW 아님"
        )  # 뒤 단계는 모든 금액을 원으로 보고 억원으로 바꾼다
    try:
        return FinancialReport(
            bsns_year=p[0],
            reprt_code=REPRT_CODES[p[1]],
            quarter=p[1],
            fs_div=fs_div,
            rcept_no=rcept_no,
            rows=rows,
        )
    except ValueError as e:  # 접수번호 형식 이상 등
        raise DartFormatError(f"보고서 형식 이상: {type(e).__name__}") from e


def _to_row(r: dict) -> FinancialRow:
    """list[] 한 행 → FinancialRow. 필수 필드가 없거나 숫자가 이상하면 DartFormatError."""
    try:
        base = {
            "sj_div": str(r["sj_div"]),
            "sj_nm": str(r["sj_nm"]),
            "account_id": str(r["account_id"]),
            "account_nm": str(r["account_nm"]),  # 원문 그대로 (공백 포함)
            "ord": int(str(r["ord"]).strip()),
        }
    except KeyError as e:
        raise DartFormatError(f"{e.args[0]} 필드 없음") from e
    except ValueError as e:
        raise DartFormatError(f"ord 변환 실패: {r.get('ord')!r}") from e
    amounts = {f: parse_amount(r.get(f), f) for f in AMOUNT_FIELDS}
    return FinancialRow(
        **base,
        account_detail=_opt_str(r.get("account_detail")),
        thstrm_nm=_opt_str(r.get("thstrm_nm")),
        currency=_opt_str(r.get("currency")),
        **amounts,
    )


def parse_amount(value: object, field: str = "금액") -> int | None:
    """DART 금액 문자열 → int(원). 예: "1,234" → 1234, "-5,000" → -5000, ""·"-"·None → None."""
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if text in ("", "-"):
        return None
    try:
        return int(text)
    except ValueError as e:
        raise DartFormatError(f"{field} 변환 실패: {value!r}") from e


def _opt_str(value: object) -> str | None:
    return None if value is None else str(value)


def _retry_exhausted(e: Exception) -> str:
    return _mask(f"DART 조회 실패(재시도 {len(RETRY_WAITS)}회 소진): {type(e).__name__}: {e}")


def _result(status, data: FinancialData | None = None, error: str | None = None):
    return SourceResult[FinancialData](
        data=data,
        source=SOURCE,
        collected_at=datetime.now(KST),
        status=status,
        error=error,
    )
