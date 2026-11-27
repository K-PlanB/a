"""3개년 재무제표 추출 통합 테스트 (실제 DART 호출). 키가 없으면 건너뛴다.

재무 수집 → 3개년 추출을 실제로 이어서 돌린다.
"""

import os
from datetime import date

import pytest

from src.annual import extract_annual
from src.collectors.financial import FinancialCache, collect_financials
from src.schemas import CompanyId

pytestmark = pytest.mark.integration

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
# 이 날 기준 삼성전자 latest = 2026 3분기 → annual = 2025 사업보고서 (2023·2024·2025)
AS_OF = date(2026, 11, 17)


@pytest.fixture(autouse=True)
def need_dart():
    if not os.getenv("DART_API_KEY"):
        pytest.skip("DART_API_KEY 없음")


@pytest.mark.spec("통합: 삼성전자 20개 항목 × 3년 모두 값 있음, fs_div=CFS")
def test_samsung():
    r = collect_financials(SAMSUNG, AS_OF, cache=FinancialCache(), save_dir=None)
    assert r.data is not None, r.error
    out = extract_annual(r.data)

    assert out is not None
    assert out.years == [2023, 2024, 2025]
    assert out.fs_div == "CFS"
    assert len(out.items) == 20
    for name, values in out.items.items():
        assert None not in values, name
    # 상식 검증: 자산총계 = 부채총계 + 자본총계 (BS 를 맞는 표에서 잡았는지)
    a, l, e = out.items["자산총계"], out.items["부채총계"], out.items["자본총계"]
    assert all(a[i] == l[i] + e[i] for i in range(3))
    # 매출총이익 = 매출액 − 매출원가
    rev, cogs, gp = out.items["매출액"], out.items["매출원가"], out.items["매출총이익"]
    assert all(gp[i] == rev[i] - cogs[i] for i in range(3))
