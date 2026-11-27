"""0장 작성 통합 테스트: 실제 삼성전자 수집 → 숫자 섹션 → 실제 Sonnet 0장. 키가 없으면 건너뛴다."""

import os
import re
from datetime import date

import pytest

from src.collect import build_report_context
from src.number_sections import build_number_sections
from src.schemas import CompanyId, ResearchState, SectionLine, Sections
from src.summary import PLACEHOLDER, cell_catalog, check, fill, format_cell, write_summary

pytestmark = pytest.mark.integration

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
AS_OF = date(2026, 11, 19)


# 3·4장은 이전 실행(2026-11-19) 결과를 고정해 쓴다 (리서치 루프 비용 없이 0장만 본다)
def _lines(texts):
    return [SectionLine(template=t, text=t) for t in texts]


SECTIONS = Sections(
    news_summary=_lines(
        [
            "삼성전자의 3분기 영업이익은 크게 늘었다.",
            "실적 급증의 가장 큰 요인은 범용 D램 가격 상승이다.",
            "AI 데이터센터 확대로 범용 D램 공급이 부족해졌다.",
            "메모리 사업은 HBM4 판매를 대폭 늘렸다.",
            "완제품(DX) 부문은 메모리 원가 상승으로 적자로 추정된다.",
        ]
    ),
    investment_points=_lines(
        [
            "메모리 가격 상승과 HBM4 공급 확대로 4분기에도 실적 개선이 이어질 전망이다.",
            "HBM 점유율이 상승해 시장 주도권이 강화되고 있다.",
            "대규모 자사주 취득으로 주주환원 규모가 크다.",
        ]
    ),
    risks=_lines(
        [
            "시장이 피크아웃 밸류에이션을 반영하기 시작했다.",
            "중국 CXMT 추격으로 2028년 공급과잉 우려가 있다.",
            "빅테크 설비투자 증가율 둔화가 부담이다.",
        ]
    ),
)


@pytest.fixture(autouse=True)
def need_keys():
    for k in ("DART_API_KEY", "ANTHROPIC_API_KEY", "KRX_ID", "KRX_PW"):
        if not os.getenv(k):
            pytest.skip(f"{k} 없음")


@pytest.mark.spec("통합: 삼성전자 → 3줄 모두 검사 통과, text 의 숫자가 모두 NumberSections 값")
def test_samsung_summary():
    ctx = build_report_context(SAMSUNG, AS_OF)
    numbers = build_number_sections(ctx)
    out = write_summary(ResearchState(context=ctx, sections=SECTIONS, numbers=numbers))
    assert out is not None
    cat = cell_catalog(numbers)
    values = {format_cell(cell) for _, cell in cat.values()}
    print()
    for name, line in (("실적", out.performance), ("흐름", out.trend), ("쟁점", out.issue)):
        print(f"[{name}] template: {line.template}\n       text:     {line.text}")
        assert check(line.template, cat) == []
        assert line.text == fill(line.template, cat)
        # 문장 속 칸 값은 모두 숫자 섹션 칸 값 그대로
        for key in PLACEHOLDER.findall(line.template):
            assert format_cell(cat[key.strip()][1]) in values
        assert not re.search(r"\{|\}", line.text)
