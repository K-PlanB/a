"""식별 (function_spec/식별.md).

기업명 → CompanyId {ticker, corp_code, name}.
v1 은 CLI 전용: DART 정식명과 '정확히' 일치하는 현재 상장사(KOSPI·KOSDAQ)만 통과, 나머지는 거부.
수집기와 달리 실패 시 ResolveError 를 던진다 → 식별이 안 되면 이후 단계를 진행할 대상이 없기 때문.
"""

from __future__ import annotations

import io
import json
import logging
import os
import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# 키 오류 판정·재시도·비밀값 가리기는 공시 수집과 같은 DART 공용 모듈을 쓴다
from src.collectors.dart import DART_KEY_ERRORS, DartKeyError, get_api_key, retry
from src.collectors.dart import mask as _mask
from src.collectors.market import KrxLoginError, reset_krx_run
from src.schemas import CompanyId

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
DART_CORP_CODE_URL = "https://opendart.fss.or.kr/api/corpCode.xml"
DEFAULT_CACHE_DIR = Path(".cache")
CACHE_TTL_SEC = 24 * 60 * 60  # 캐시 유효기간 1일

# 정상 목록은 약 12만 건. 이보다 훨씬 적으면 샘플/비정상 응답으로 본다
MIN_CORP_RECORDS = 1_000


class ResolveError(Exception):
    """식별 실패. 메시지는 그대로 CLI 에 출력된다 (비밀값 없음)."""


@dataclass(frozen=True)
class CorpRecord:
    corp_code: str
    corp_name: str
    stock_code: str  # 비상장이면 ""


# ---------------------------------------------------------------------------
# 외부 호출 (테스트에서 mock 하기 쉽게 얇게 분리)
# ---------------------------------------------------------------------------


def download_corp_codes(api_key: str) -> bytes:
    """DART 기업 목록(zip) 원본 바이트를 받는다."""
    import requests

    resp = requests.get(DART_CORP_CODE_URL, params={"crtfc_key": api_key}, timeout=30)
    resp.raise_for_status()
    return resp.content


def fetch_krx_tickers(as_of: date) -> set[str]:
    """KRX 현재 KOSPI·KOSDAQ 종목코드 목록 (as_of 전일 기준, 휴장일이면 pykrx 가 가까운 거래일로 맞춘다)."""
    from src.collectors.market import _krx_stock, _quiet

    stock = _krx_stock()  # 로그인 실패면 KrxLoginError
    day = (as_of - timedelta(days=1)).strftime("%Y%m%d")
    with _quiet():  # pykrx 가 로그인 ID 를 print 하므로 stdout 차단
        kospi = stock.get_market_ticker_list(day, market="KOSPI")
        kosdaq = stock.get_market_ticker_list(day, market="KOSDAQ")
    tickers = set(kospi) | set(kosdaq)
    if not tickers:
        raise RuntimeError("KRX 종목 목록이 비어 있음")
    return tickers


# ---------------------------------------------------------------------------
# 응답 해석
# ---------------------------------------------------------------------------


def parse_corp_codes(content: bytes) -> list[CorpRecord]:
    """DART 응답 → CorpRecord 목록.

    - 정상: zip 안의 CORPCODE.xml
    - 오류: zip 이 아니라 <result><status>010</status>…</result> XML 로 온다
    """
    if not content.startswith(b"PK"):  # zip 파일 시그니처가 아니면 오류 응답
        try:
            status = ET.fromstring(content).findtext("status") or "?"
        except ET.ParseError:
            status = "?"
        if status in DART_KEY_ERRORS:
            raise DartKeyError(f"DART 상태 코드 {status}")
        raise RuntimeError(f"DART 오류 응답 (상태 코드 {status})")

    with zipfile.ZipFile(io.BytesIO(content)) as z:
        xml_bytes = z.read("CORPCODE.xml")

    records = [
        CorpRecord(
            corp_code=(el.findtext("corp_code") or "").strip(),
            corp_name=(el.findtext("corp_name") or "").strip(),
            # 비상장사는 stock_code 가 공백 한 칸(" ")으로 온다
            stock_code=(el.findtext("stock_code") or "").strip(),
        )
        for el in ET.fromstring(xml_bytes).iter("list")
    ]
    if len(records) < MIN_CORP_RECORDS:
        # 잘못된 키로 샘플(삼성전자 1건)만 오는 경우가 실제로 있었다
        raise DartKeyError(f"DART 기업 목록이 비정상적으로 적음 ({len(records)}건)")
    return records


# ---------------------------------------------------------------------------
# 진입점
# ---------------------------------------------------------------------------


def resolve_company(
    name: str,
    *,
    cache_dir: Path | str = DEFAULT_CACHE_DIR,
    download: Callable[[str], bytes] = download_corp_codes,
    fetch_krx: Callable[[date], set[str]] = fetch_krx_tickers,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.time,
) -> CompanyId:
    """기업명과 정확히 일치하는 현재 상장사를 찾는다. 아니면 ResolveError.

    download / fetch_krx / sleep / now / cache_dir 는 테스트 주입용.
    """
    reset_krx_run()  # 실행의 시작점 → KRX 인증 기록을 비운다 (이후 시세 수집까지 함께 쓴다)
    name = (name or "").strip()  # 정규화는 앞뒤 공백 제거만
    if not name:
        raise ResolveError("기업명을 입력하세요")

    cache_dir = Path(cache_dir)
    records = _load_corp_records(cache_dir, download, sleep, now)

    # 1) DART 정식명 완전 일치
    matches = [r for r in records if r.corp_name == name]
    if not matches:
        raise ResolveError(f"'{name}'과 정확히 일치하는 기업이 없습니다")

    # 2) 종목코드가 있는 것만 (비상장 제외)
    listed = [r for r in matches if r.stock_code]
    if not listed:
        raise ResolveError(f"'{name}'은(는) 비상장 기업입니다")

    # 3) KRX 현재 상장 목록과 대조 — DART 에는 상장폐지·합병 전 회사의 종목코드도 남아 있다
    #    (예: '삼성물산'은 DART 에 종목코드가 2개지만 현재 상장은 028260 하나)
    as_of = datetime.fromtimestamp(now(), KST).date()
    tickers = _load_krx_tickers(cache_dir, fetch_krx, as_of, sleep, now)
    if tickers is not None:
        listed = [r for r in listed if r.stock_code in tickers]
        if not listed:
            raise ResolveError(f"'{name}'은(는) 상장폐지되었거나 KOSPI·KOSDAQ 종목이 아닙니다")

    # 4) 동명 상장사 판정은 KRX 대조 '후에' 한다
    if len(listed) > 1:
        raise ResolveError(f"'{name}'과 일치하는 상장사가 여러 개입니다")

    r = listed[0]
    return CompanyId(ticker=r.stock_code, corp_code=r.corp_code, name=r.corp_name)


# ---------------------------------------------------------------------------
# 캐시 + 재시도
# ---------------------------------------------------------------------------


def _load_corp_records(
    cache_dir: Path,
    download: Callable[[str], bytes],
    sleep: Callable[[float], None],
    now: Callable[[], float],
) -> list[CorpRecord]:
    """DART 기업 목록: 1일 이내 캐시 → 다운로드(재시도) → 실패 시 만료 캐시."""
    path = cache_dir / "corp_code.json"
    _drop_if_broken(path)
    if _is_fresh(path, now):
        return _read_corp_cache(path)

    key = get_api_key()
    try:
        if not key:
            raise DartKeyError("DART_API_KEY 환경변수 없음")
        records = retry(lambda: parse_corp_codes(download(key)), sleep, no_retry=(DartKeyError,))
    except DartKeyError as e:
        return _stale_or_fail(path, "DART API 키를 확인하세요", str(e))
    except Exception as e:  # noqa: BLE001 — 네트워크 등 재시도 소진
        return _stale_or_fail(
            path, "DART 기업 목록을 받지 못했습니다", _mask(f"{type(e).__name__}: {e}")
        )

    _write_json(path, [[r.corp_code, r.corp_name, r.stock_code] for r in records], now())
    return records


def _stale_or_fail(path: Path, user_msg: str, detail: str) -> list[CorpRecord]:
    """다운로드 실패: 만료 캐시라도 있으면 그걸로 진행, 없으면 거부."""
    if path.exists():
        logger.warning("DART 기업 목록 갱신 실패, 이전 캐시 사용: %s", detail)
        return _read_corp_cache(path)
    logger.warning("DART 기업 목록 다운로드 실패: %s", detail)
    raise ResolveError(user_msg)


def _load_krx_tickers(
    cache_dir: Path,
    fetch_krx: Callable[[date], set[str]],
    as_of: date,
    sleep: Callable[[float], None],
    now: Callable[[], float],
) -> set[str] | None:
    """KRX 현재 종목 목록. 확인 자체가 실패하면 None (→ 경고 후 DART 기준으로 통과)."""
    path = cache_dir / "krx_tickers.json"
    _drop_if_broken(path)
    if _is_fresh(path, now):
        return set(json.loads(path.read_text(encoding="utf-8")))

    if not (os.getenv("KRX_ID") and os.getenv("KRX_PW")):
        logger.warning("KRX 계정 미설정 → 상장 여부를 DART 기준으로만 판단")
        return None
    try:
        tickers = retry(lambda: fetch_krx(as_of), sleep, no_retry=(KrxLoginError,))
    except Exception as e:  # noqa: BLE001 — 식별 때문에 리포트 전체가 막히지 않게
        logger.warning(
            "KRX 종목 목록 확인 실패 → DART 기준으로 판단: %s", _mask(f"{type(e).__name__}: {e}")
        )
        return None
    _write_json(path, sorted(tickers), now())
    return tickers


def _drop_if_broken(path: Path) -> None:
    """캐시 파일이 깨졌으면 지운다 → 없을 때와 똑같이 새로 받는다."""
    if not path.exists():
        return
    try:
        json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        logger.warning("캐시 파일 손상 → 다시 받음: %s", path.name)
        path.unlink(missing_ok=True)


def _is_fresh(path: Path, now: Callable[[], float]) -> bool:
    return path.exists() and now() - path.stat().st_mtime < CACHE_TTL_SEC


def _read_corp_cache(path: Path) -> list[CorpRecord]:
    rows: Iterable[list[str]] = json.loads(path.read_text(encoding="utf-8"))
    return [CorpRecord(*row) for row in rows]


def _write_json(path: Path, obj, saved_at: float) -> None:
    """캐시 저장. 수정 시각을 saved_at 으로 맞춰 '받은 시각' 기준으로 1일 만료를 판단한다.

    저장 실패는 식별 결과에 영향 없음 (경고만).
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        os.utime(path, (saved_at, saved_at))
    except OSError as e:
        logger.warning("캐시 저장 실패(%s): %s", path, type(e).__name__)
