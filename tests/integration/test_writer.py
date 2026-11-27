"""3·4장 작성 통합 테스트: 삼성전자 근거 몇 개 → 실제 Sonnet → Sections 5·3·3. 키가 없으면 건너뛴다."""

import os
from datetime import date, datetime

import pytest

from src.schemas import (
    CompanyId,
    Evidence,
    ReportContext,
    ResearchState,
    Source,
    SourceResult,
)
from src.writer import write_sections

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 19, 9, 0)


@pytest.fixture(autouse=True)
def need_key():
    if not os.getenv("ANTHROPIC_API_KEY"):
        pytest.skip("ANTHROPIC_API_KEY 없음")


def ctx():
    def err(src):
        return SourceResult(source=src, collected_at=NOW, status="error")

    return ReportContext(
        company=CompanyId(ticker="005930", corp_code="00126380", name="삼성전자"),
        as_of=date(2026, 11, 19),
        market=err("KRX"),
        disclosure=err("DART"),
        financial=err("DART"),
        earnings_date=date(2026, 10, 8),
    )


def ev(task_id, section, item, claim, quote, title):
    return Evidence(
        task_id=task_id,
        section=section,
        item=item,
        claim=claim,
        quote=quote,
        source=Source(type="news", title=title, url=f"https://news.example/{task_id}"),
    )


EVIDENCE = [
    ev(
        "r1-t1",
        3,
        "이상 신호 원인",
        "HBM 등 고부가 메모리 판매 확대와 메모리 가격 상승으로 3분기 영업이익이 크게 늘었음",
        "3분기 HBM3E 판매가 본격화되고 범용 D램 가격이 상승하면서 DS부문 영업이익이 크게 개선됐다.",
        "삼성전자 3분기 영업익 급증…HBM·메모리 가격이 견인",
    ),
    ev(
        "r1-t3",
        4,
        "투자 포인트",
        "AI 서버 수요로 HBM 공급 계약이 늘어 4분기에도 메모리 이익 성장이 기대됨",
        "주요 고객사와의 HBM 공급 물량이 확대되면서 내년까지 메모리 업황 호조가 이어질 전망이다.",
        "삼성전자, HBM 공급 확대…메모리 호황 이어진다",
    ),
    ev(
        "r1-t4",
        4,
        "리스크",
        "메모리 가격 상승으로 DX(폰·가전) 부문 적자가 4분기에도 이어질 수 있음",
        "이미 적자가 확대된 상황에서 부품 가격마저 더 오르면 DX부문의 수익성은 한층 악화될 수 있다.",
        "삼성전자 역대급 실적에도…DX부문은 '먹구름'",
    ),
]


@pytest.mark.spec("통합: 삼성전자 evidence 몇 개 → Sections 5·3·3")
def test_samsung_sections():
    out = write_sections(ResearchState(context=ctx(), evidence=EVIDENCE, round=1))
    assert out is not None
    assert len(out.news_summary) == 5
    assert len(out.investment_points) == 3 and len(out.risks) == 3
    assert all(s.text.strip() for s in [*out.news_summary, *out.investment_points, *out.risks])
    print("\n3장 뉴스 종합")
    for s in out.news_summary:
        print("  -", s.text)
    print("4장 투자 포인트")
    for s in out.investment_points:
        print("  -", s.text)
    print("4장 리스크")
    for s in out.risks:
        print("  -", s.text)


# ── SK텔레콤: 숫자 칸 목록(2·5장) → 2장과 같은 표기 ─────────────────────────────
# 근거는 2026-11-19 실행 결과를 고정해 쓰고(리서치 루프 비용 없음), 숫자 섹션은 실제 수집으로 만든다

SKT = CompanyId(ticker="017670", corp_code="00159023", name="SK텔레콤")
SKT_EVIDENCE = [
    ev(
        "r1-t1",
        3,
        "이상 신호 원인",
        "전년 동기 대비 영업이익 급증은 지난해 3분기 유심 정보 유출 사고 이후 요금 할인·고객 보상 "
        "비용으로 실적이 부진했던 데 따른 기저효과다.",
        "큰 폭의 영업이익 증가는 지난해 실적 부진에 따른 기저효과 때문이다. 지난해 3분기 영업이익은 "
        "유심 정보 유출 사고 이후 요금 할인과 고객 보상 등의 비용이 반영되면서 484억원에 그쳤다.",
        "SK텔레콤 3분기 영업익 5523억원…전년 대비 11배",
    ),
    ev(
        "r1-t3",
        4,
        "투자 포인트",
        "3분기 영업이익률 12.3%와 통신 본업 회복이 확인됐지만, AI 데이터센터 성과는 확인이 필요해 "
        "다올투자증권이 목표가를 11만5000원으로 낮추고 '매수'는 유지했다.",
        "SK텔레콤의 3분기 연결 매출액은 4조4973억원, 영업이익은 5523억원으로 전년 동기 대비 각각 "
        "13.1%, 1040% 증가했다. 영업이익률은 12.3%를 기록했다. 본업인 통신 사업은 회복세를 보였다.",
        "“SK텔레콤, AI 데이터센터 사업 확인 필요”…목표가 ↓",
    ),
    ev(
        "r2-t1",
        4,
        "리스크",
        "올해 영업이익 급증은 기저효과가 반영된 결과이며, 직전 분기 대비 영업이익은 2.4% 감소했다.",
        "영업이익의 큰 폭 증가는 지난해 해킹 사태 이후 고객 보상 등에 따른 기저효과가 반영된 결과다.",
        "“해킹 충격 벗어나나?”…SK텔레콤, 영업익 11배로 뛰었다",
    ),
]


@pytest.mark.spec(
    "통합: SK텔레콤 → Sections 5·3·3, 3장의 매출·영업이익·영업이익률이 2장 칸 값과 같은 표기"
)
def test_skt_sections_use_cells():
    import re

    from src.collect import build_report_context
    from src.number_sections import PLACEHOLDER, build_number_sections, cell_catalog, fill
    from src.writer import check_section_line

    for k in ("DART_API_KEY", "KRX_ID", "KRX_PW"):
        if not os.getenv(k):
            pytest.skip(f"{k} 없음")
    rc = build_report_context(SKT, date(2026, 11, 19))
    numbers = build_number_sections(rc)
    out = write_sections(ResearchState(context=rc, evidence=SKT_EVIDENCE, numbers=numbers, round=1))
    assert out is not None
    cat = cell_catalog(numbers, (2, 5))
    lines = [*out.news_summary, *out.investment_points, *out.risks]
    print()
    for x in lines:
        print(f"  template: {x.template}\n  text:     {x.text}")
        assert check_section_line(x.template, cat) == []  # 칸 값을 직접 쓴 숫자 없음
        assert x.text == fill(x.template, cat)
        assert not re.search(r"[{}]", x.text)
    used = {k.strip() for x in lines for k in PLACEHOLDER.findall(x.template)}
    assert used & {"s2.revenue", "s2.operating_income", "s2.operating_margin"}  # 2장 칸을 썼다
    body = " ".join(x.text for x in out.news_summary)
    # 기사 표기가 아니라 2장 카드와 같은 표기
    for raw in ("4조4973억원", "5523억원", "12.3%"):
        assert raw not in body
