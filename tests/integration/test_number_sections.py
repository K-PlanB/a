"""숫자 섹션 생성 통합 테스트 (실제 KRX·DART 호출). 키가 없으면 건너뛴다.

병렬 수집 → ReportContext → 숫자 섹션을 실제로 이어서 돌린다.
"""

import os
from datetime import date

import pytest

from src.collect import build_report_context
from src.number_sections import build_number_sections
from src.schemas import CompanyId

pytestmark = pytest.mark.integration

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
AS_OF = date(2026, 11, 17)


@pytest.fixture(autouse=True)
def need_keys():
    if not os.getenv("DART_API_KEY"):
        pytest.skip("DART_API_KEY 없음")
    if not (os.getenv("KRX_ID") and os.getenv("KRX_PW")):
        pytest.skip("KRX_ID/KRX_PW 없음")


@pytest.mark.spec("통합: 삼성전자 → 1장 10칸, 5장 8분기, 6장 20항목에 값")
def test_samsung():
    c = build_report_context(SAMSUNG, AS_OF)
    out = build_number_sections(c)

    s1 = out.section1
    assert len(s1.cards) == 10
    assert all(cell.value is not None for cell in s1.cards.values()), s1.cards
    assert s1.base_date is not None

    s5 = out.section5
    assert len(s5.quarters) == 8
    assert all(q.revenue.value is not None for q in s5.quarters), s5.quarters

    s6 = out.section6
    cells = {**s6.income, **s6.balance, **s6.cash_flow}
    assert len(cells) == 20
    assert all(v.value is not None for cs in cells.values() for v in cs)
    assert s6.fs_label == "연결"

    assert out.section2.period_label == "2026년 3분기 보고서 기준"
    assert 1 <= len(out.section7.items) <= 10
