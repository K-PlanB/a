"""실적 발표일 찾기 통합 테스트 (실제 DART 호출). 키가 없으면 건너뛴다.

재무 수집 → 실적 발표일 찾기를 실제로 이어서 돌린다.
"""

import os
from datetime import date

import pytest

from src.collectors.financial import FinancialCache, collect_financials
from src.earnings_date import find_earnings_date
from src.schemas import CompanyId

pytestmark = pytest.mark.integration

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
# 잠정실적을 내지 않는 회사 (2026-11-16 상위 100 조사) → 범위 밖이지만 None 으로 끝나는지만 본다
SK = CompanyId(ticker="034730", corp_code="00181712", name="SK")
AS_OF = date(2026, 11, 17)  # 이 날 기준 삼성전자 latest = 2026 3분기 (접수 11/16)


@pytest.fixture(autouse=True)
def need_dart():
    if not os.getenv("DART_API_KEY"):
        pytest.skip("DART_API_KEY 없음")


def financial_of(company):
    r = collect_financials(company, AS_OF, cache=FinancialCache(), save_dir=None)
    assert r.data is not None, r.error
    return r.data


@pytest.mark.spec("통합: 삼성전자 2026 3분기 → 2026-10-08")
def test_samsung():
    fd = financial_of(SAMSUNG)
    assert (fd.latest.bsns_year, fd.latest.reprt_code) == (2026, "11014")
    assert find_earnings_date(SAMSUNG, fd) == date(2026, 10, 8)


@pytest.mark.spec("후보 없음 → None (잠정실적 없는 회사는 범위 밖)")
def test_no_prelim_company():
    assert find_earnings_date(SK, financial_of(SK)) is None
