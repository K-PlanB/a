"""분기 실적 계산 통합 테스트 (실제 DART 호출). 키가 없으면 건너뛴다.

재무 수집 → 분기 실적 계산을 실제로 이어서 돌린다.
"""

import os
from datetime import date

import pytest

from src.collectors.financial import FinancialCache, collect_financials
from src.quarterly import compute_quarterly
from src.schemas import CompanyId

pytestmark = pytest.mark.integration

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
# 이 날 기준 삼성전자 latest = 2026 3분기 → 8개 분기 2024 4분기 ~ 2026 3분기
AS_OF = date(2026, 11, 17)


@pytest.fixture(autouse=True)
def need_dart():
    if not os.getenv("DART_API_KEY"):
        pytest.skip("DART_API_KEY 없음")


@pytest.mark.spec("통합: 삼성전자 8분기 결과가 8개, 4분기 값이 None이 아님")
def test_samsung():
    r = collect_financials(SAMSUNG, AS_OF, cache=FinancialCache(), save_dir=None)
    assert r.data is not None, r.error
    out = compute_quarterly(r.data)

    assert len(out) == 8
    q4s = [q for q in out if q.quarter == 4]
    assert len(q4s) == 2  # 2024·2025 4분기
    for q in q4s:
        assert None not in (q.revenue, q.operating_income, q.net_income_owners, q.operating_margin)
        assert q.revenue > 0  # 연간 − 3분기 누적이 양수 (뺄셈 방향 확인)
    # 모든 분기 값이 채워짐 (삼성전자는 세 계정 모두 표준코드로 제출)
    for q in out:
        assert q.operating_margin == round(q.operating_income / q.revenue * 100, 2)
