"""실적 발표일 찾기 (function_spec/실적발표일.md).

3종 수집 직후, 재무 수집이 찾은 최신 정기보고서의 접수일을 기준으로
그 분기의 '최초' 잠정실적 공시일(D0)을 DART 거래소공시(I)에서 찾는다.
D0 는 리서치 루프의 뉴스 검색 기간(D0 ~ D0+7)의 기준이 된다.

- 대상은 잠정실적을 내는 회사 한정. 없는 회사·월별 실적 회사는 범위 밖(추후 해결) → None
- 예외를 밖으로 던지지 않는다. DART 오류도 None + 경고 로그 (스펙 미결 4 → 가정)
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from datetime import date, timedelta

from src.collectors.dart import get_api_key
from src.collectors.dart import mask as _mask

# DART 1회 호출·상태 코드 판정·재시도는 공시 수집기와 똑같이 쓴다 (같은 list.json API)
from src.collectors.disclosure import Fetcher, _call, fetch_page
from src.schemas import CompanyId, FinancialData

logger = logging.getLogger(__name__)

LOOKBACK_DAYS = 60  # 접수일 −60일부터 조회 (상위 100 조사: 잠정→접수 최대 49일)
PAGE_COUNT = 100
PRELIM_KEYWORD = "영업(잠정)실적"  # 연결재무제표기준·별도 이름 모두 포함하는 공통 부분


def find_earnings_date(
    company: CompanyId,
    financial: FinancialData,
    *,
    fetch: Fetcher = fetch_page,
    sleep: Callable[[float], None] = time.sleep,
) -> date | None:
    """최신 정기보고서 접수일 −60일 ~ 접수일 사이 최초 잠정실적 공시일을 돌려준다. 없으면 None.

    fetch / sleep 은 테스트 주입용. 운영 코드에서는 기본값을 쓴다.
    """
    if not company.corp_code:
        return None
    end_de = receipt_date(financial)
    if end_de is None:
        return None
    bgn_de = end_de - timedelta(days=LOOKBACK_DAYS)

    key = get_api_key()
    if not key:
        logger.warning("실적 발표일: DART API 키 미설정 → None")
        return None

    params = {
        "crtfc_key": key,
        "corp_code": company.corp_code,
        "bgn_de": f"{bgn_de:%Y%m%d}",
        "end_de": f"{end_de:%Y%m%d}",
        "pblntf_ty": "I",  # 거래소공시만 (잠정실적 공정공시가 여기 있다)
        "page_count": PAGE_COUNT,
    }
    try:
        return first_prelim_date(_fetch_rows(params, fetch, sleep))
    except Exception as e:  # noqa: BLE001 — 키·한도·네트워크·형식 모두 None (가정)
        logger.warning("실적 발표일 조회 실패 → None: %s", _mask(f"{type(e).__name__}: {e}"))
        return None


def receipt_date(financial: FinancialData) -> date | None:
    """latest 정기보고서의 접수일 = rcept_no 앞 8자리 (예: 20260814003699 → 2026-08-14)."""
    latest = financial.latest
    for rep in financial.reports:
        if rep.bsns_year == latest.bsns_year and rep.reprt_code == latest.reprt_code:
            n = rep.rcept_no
            return date(int(n[:4]), int(n[4:6]), int(n[6:8]))
    return None  # latest 보고서를 못 받은 경우 (정상이라면 없음)


def first_prelim_date(rows: list[dict]) -> date | None:
    """공시명(공백 제거)에 '영업(잠정)실적'이 있는 공시 중 가장 이른 접수일.

    최초를 쓰는 이유: 마지막을 쓰면 [기재정정] 정정일이 잡힐 수 있다 (예: 키움증권 11/11).
    """
    dates = [
        date(int(d[:4]), int(d[4:6]), int(d[6:8]))
        for r in rows
        if PRELIM_KEYWORD in re.sub(r"\s+", "", str(r.get("report_nm", "")))
        and len(d := str(r.get("rcept_dt", ""))) == 8
    ]
    return min(dates) if dates else None


def _fetch_rows(params: dict, fetch: Fetcher, sleep: Callable[[float], None]) -> list[dict]:
    """모든 페이지의 list[] 를 모은다. 013(0건)이면 빈 목록."""
    first = _call(params, 1, fetch, sleep)
    if first is None:
        return []
    rows = list(first["list"])
    for page in range(2, int(first["total_page"]) + 1):
        resp = _call(params, page, fetch, sleep)
        if resp is not None:
            rows.extend(resp["list"])
    return rows
