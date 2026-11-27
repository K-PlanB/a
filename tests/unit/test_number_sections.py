"""숫자 섹션 생성 단위 테스트 (네트워크 없음, ReportContext 를 직접 만든다).

기대값은 function_spec/숫자섹션.md 에서 옮겨 적는다 (구현 상수를 복사하지 않음).
"""

from datetime import date, datetime

import pytest

from src.number_sections import (
    build_number_sections,
    cell_catalog,
    disclosure_summary,
    format_amount,
    format_cell,
    na_reason,
    period_label,
    pick_disclosures,
    to_eok,
)
from src.schemas import (
    AnnualStatements,
    Cell,
    CompanyId,
    Disclosure,
    DisclosureList,
    FinancialData,
    FinancialReport,
    MarketData,
    MissingReport,
    NumberSections,
    QuarterResult,
    ReportContext,
    ReportPeriod,
    SourceResult,
)

NOW = datetime(2026, 11, 19, 9, 0)
SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
CODES = {1: "11013", 2: "11012", 3: "11014", 4: "11011"}

# 스펙 1장 순서 그대로
SPEC_CARDS = [
    "종가",
    "시가",
    "시가총액",
    "PER",
    "PBR",
    "EPS",
    "BPS",
    "배당수익률",
    "52주 최고",
    "52주 최저",
]
# 스펙(3개년재무제표추출) 6장 묶음과 순서
SPEC_INCOME = [
    "매출액",
    "매출원가",
    "매출총이익",
    "판관비",
    "영업이익",
    "법인세비용차감전순이익",
    "당기순이익",
    "지배주주순이익",
]
SPEC_BALANCE = [
    "자산총계",
    "유동자산",
    "현금및현금성자산",
    "부채총계",
    "유동부채",
    "자본총계",
    "지배주주지분",
]
SPEC_CASH_FLOW = [
    "영업활동현금흐름",
    "투자활동현금흐름",
    "재무활동현금흐름",
    "유형자산의취득",
    "무형자산의취득",
]


# ---------------------------------------------------------------- 가짜 데이터


def period(year, q):
    return ReportPeriod(bsns_year=year, reprt_code=CODES[q], quarter=q)


# 2024.4Q ~ 2026.3Q 8개 분기 (오래된 순)
QUARTERS = [(2024, 4), (2025, 1), (2025, 2), (2025, 3), (2025, 4), (2026, 1), (2026, 2), (2026, 3)]


def market(**over):
    base = {
        "base_date": date(2026, 11, 18),
        "close": 100_000,
        "open": 99_000,
        "market_cap": 6_000_000_000_000_000,
        "per": 12.34,
        "pbr": 1.5,
        "eps": 8_000,
        "bps": 60_000,
        "dividend_yield": 2.1,
        "dps": 1_500,
        "high_52w": 120_000,
        "high_52w_date": date(2026, 7, 1),
        "low_52w": 50_000,
        "low_52w_date": date(2025, 12, 1),
    }
    base.update(over)
    return MarketData(**base)


def fin_data(missing=(), latest=(2026, 3)):
    return FinancialData(
        latest=period(*latest),
        quarters=[period(y, q) for y, q in QUARTERS],
        annual=period(2025, 4),
        reports=[],
        missing=[MissingReport(bsns_year=y, reprt_code=CODES[q], reason=r) for y, q, r in missing],
    )


def quarterly(none_at=()):
    """i번째 분기: 매출 (i+1)*1000억, 영업이익 (i+1)*100억. none_at 분기는 값 없음."""
    out = []
    for i, (y, q) in enumerate(QUARTERS):
        if (y, q) in none_at:
            out.append(QuarterResult(bsns_year=y, quarter=q))
            continue
        out.append(
            QuarterResult(
                bsns_year=y,
                quarter=q,
                revenue=(i + 1) * 1000 * 10**8,
                operating_income=(i + 1) * 100 * 10**8,
                net_income_owners=(i + 1) * 80 * 10**8,
                operating_margin=10.0,
            )
        )
    return out


def annual(fs_div="CFS"):
    names = SPEC_INCOME + SPEC_BALANCE + SPEC_CASH_FLOW
    return AnnualStatements(
        years=[2023, 2024, 2025],
        fs_div=fs_div,
        rcept_no="20260310000123",
        items={
            n: [
                (i + 1) * 10**8,
                (i + 1) * 2 * 10**8,
                None if n == "판관비" else (i + 1) * 3 * 10**8,
            ]
            for i, n in enumerate(names)
        },
    )


def disc(no, dt, category="기타", flr="삼성전자", correction=False, nm="공시"):
    return Disclosure(
        rcept_no=f"2026{no:010d}",
        rcept_dt=dt,
        report_nm=nm,
        flr_nm=flr,
        category=category,
        remarks="정" if correction else "",
        is_correction=correction,
        url=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo=2026{no:010d}",
    )


def src(data, status="success"):
    return SourceResult(data=data, source="t", collected_at=NOW, status=status)


def failed():
    return SourceResult(source="t", collected_at=NOW, status="error", error="boom")


def ctx(*, market_r=None, disclosure_r=None, financial_r=None, quarterly_v="d", annual_v="d"):
    fin_r = financial_r or src(fin_data())
    has_fin = fin_r.data is not None
    return ReportContext(
        company=SAMSUNG,
        as_of=date(2026, 11, 19),
        market=market_r or src(market()),
        disclosure=disclosure_r
        or src(
            DisclosureList(
                bgn_de=date(2026, 8, 22),
                end_de=date(2026, 11, 19),
                total_count=1,
                items=[disc(1, date(2026, 11, 1))],
            )
        ),
        financial=fin_r,
        quarterly=(quarterly() if has_fin else None) if quarterly_v == "d" else quarterly_v,
        annual=(annual() if has_fin else None) if annual_v == "d" else annual_v,
    )


# ---------------------------------------------------------------- to_eok


@pytest.mark.spec("단위: to_eok 반올림 (149,999,999 → 1 / 150,000,000 → 2)")
def test_to_eok_rounding():
    assert to_eok(149_999_999) == 1
    assert to_eok(150_000_000) == 2
    assert to_eok(250_000_000) == 3  # 은행가 반올림(2)이 아니라 사사오입


@pytest.mark.spec("단위: to_eok 음수는 절댓값 반올림 후 부호")
def test_to_eok_negative():
    assert to_eok(-150_000_000) == -2
    assert to_eok(-149_999_999) == -1


@pytest.mark.spec("단위: to_eok 0·None")
def test_to_eok_zero_none():
    assert to_eok(0) == 0
    assert to_eok(None) is None


# ---------------------------------------------------------------- na_reason


@pytest.mark.spec("N/A 사유 ① 수집 실패 → 시세|재무 수집 실패")
def test_na_reason_collection_failed():
    c = ctx(market_r=failed(), financial_r=failed())
    assert na_reason(c, field="per") == "시세 수집 실패"
    assert na_reason(c, period=(2026, 3)) == "재무 수집 실패"


@pytest.mark.spec("N/A 사유 ② financial.missing → 그 reason")
def test_na_reason_missing():
    c = ctx(financial_r=src(fin_data(missing=[(2026, 2, "미제출")]), status="partial"))
    assert na_reason(c, period=(2026, 2)) == "미제출"
    assert na_reason(c, period=(2026, 1)) == "값 없음"  # 다른 분기는 누락 아님


@pytest.mark.spec("N/A 사유 ② 4분기는 사업보고서 + 같은 해 3분기 보고서")
def test_na_reason_q4_needs_q3():
    # 사업보고서는 받았지만 같은 해 3분기 보고서가 조회 실패 → 4분기 단독값을 못 만든다
    c = ctx(financial_r=src(fin_data(missing=[(2025, 3, "조회 실패")]), status="partial"))
    assert na_reason(c, period=(2025, 4)) == "조회 실패"
    # 사업보고서 미제출
    c2 = ctx(financial_r=src(fin_data(missing=[(2025, 4, "미제출")]), status="partial"))
    assert na_reason(c2, period=(2025, 4)) == "미제출"


@pytest.mark.spec("N/A 사유 ② 6장은 사업보고서만")
def test_na_reason_annual_report_only():
    # 3분기 보고서가 빠져도 6장(사업보고서 한 개)의 사유가 되지 않는다
    c = ctx(financial_r=src(fin_data(missing=[(2025, 3, "조회 실패")]), status="partial"))
    assert na_reason(c, period=period(2025, 4)) == "값 없음"
    c2 = ctx(financial_r=src(fin_data(missing=[(2025, 4, "미제출")]), status="partial"))
    assert na_reason(c2, period=period(2025, 4)) == "미제출"


@pytest.mark.spec("N/A 사유 ③ 시세 na_reasons[field]")
def test_na_reason_market_field():
    c = ctx(market_r=src(market(per=None, na_reasons={"per": "적자(EPS<=0)"})))
    assert na_reason(c, field="per") == "적자(EPS<=0)"


@pytest.mark.spec("N/A 사유 ④ 값 없음")
def test_na_reason_default():
    c = ctx()
    assert na_reason(c, field="pbr") == "값 없음"
    assert na_reason(c, period=(2026, 3)) == "값 없음"


# ---------------------------------------------------------------- 1장


@pytest.mark.spec("1장: 10칸·순서·단위, 시가총액 억원, 기준일")
def test_section1_cards():
    s1 = build_number_sections(ctx()).section1
    assert list(s1.cards) == SPEC_CARDS
    assert s1.base_date == date(2026, 11, 18)
    assert s1.high_52w_date == date(2026, 7, 1) and s1.low_52w_date == date(2025, 12, 1)
    assert s1.cards["시가총액"].value == 60_000_000 and s1.cards["시가총액"].unit == "억원"
    assert s1.cards["종가"].value == 100_000 and s1.cards["종가"].unit == "원"
    assert s1.cards["PER"].value == 12.34 and s1.cards["PER"].unit == "배"  # 원천 그대로
    assert s1.cards["배당수익률"].unit == "%"
    assert all(c.na_reason is None for c in s1.cards.values())


@pytest.mark.spec("1장: 값 없는 칸은 N/A + 시세 사유")
def test_section1_na_field():
    s1 = build_number_sections(
        ctx(market_r=src(market(per=None, na_reasons={"per": "적자(EPS<=0)"})))
    ).section1
    assert s1.cards["PER"].value is None and s1.cards["PER"].na_reason == "적자(EPS<=0)"


@pytest.mark.spec("1장: 시세 실패 시 10칸 전부 N/A")
def test_section1_market_failed():
    s1 = build_number_sections(ctx(market_r=failed())).section1
    assert list(s1.cards) == SPEC_CARDS
    assert s1.base_date is None
    assert all(c.value is None and c.na_reason == "시세 수집 실패" for c in s1.cards.values())


# ---------------------------------------------------------------- 2장


@pytest.mark.spec("2장: financial.latest 분기 고르기")
def test_section2_picks_latest():
    s2 = build_number_sections(ctx()).section2
    # latest = 2026.3Q = QUARTERS 의 8번째 → 매출 8000억, 영업이익 800억, 순이익 640억
    assert s2.revenue.value == 8000 and s2.revenue.unit == "억원"
    assert s2.operating_income.value == 800
    assert s2.net_income_owners.value == 640
    assert s2.operating_margin.value == 10.0 and s2.operating_margin.unit == "%"


@pytest.mark.spec("2장: latest 가 마지막 칸이 아니어도 같은 분기를 찾는다")
def test_section2_latest_not_last():
    c = ctx(financial_r=src(fin_data(latest=(2025, 4))))
    s2 = build_number_sections(c).section2
    assert s2.revenue.value == 5000  # 2025.4Q = 5번째
    assert s2.period_label == "2025년 사업보고서 기준"


@pytest.mark.spec("2장: 문구 '2026년 3분기 보고서 기준' / 4분기 '2025년 사업보고서 기준'")
def test_period_label():
    assert period_label(period(2026, 3)) == "2026년 3분기 보고서 기준"
    assert period_label(period(2025, 4)) == "2025년 사업보고서 기준"
    assert period_label(period(2026, 1)) == "2026년 1분기 보고서 기준"
    assert build_number_sections(ctx()).section2.period_label == "2026년 3분기 보고서 기준"


@pytest.mark.spec("2장: 값 없는 칸은 N/A + 사유")
def test_section2_na():
    c = ctx(
        financial_r=src(fin_data(missing=[(2026, 3, "미제출")]), status="partial"),
        quarterly_v=quarterly(none_at=[(2026, 3)]),
    )
    s2 = build_number_sections(c).section2
    assert s2.revenue.value is None and s2.revenue.na_reason == "미제출"
    assert s2.operating_margin.na_reason == "미제출"


# ---------------------------------------------------------------- 5장


@pytest.mark.spec("5장: 8개·오래된 순·라벨 2025.4Q")
def test_section5():
    s5 = build_number_sections(ctx()).section5
    assert [q.label for q in s5.quarters] == [
        "2024.4Q",
        "2025.1Q",
        "2025.2Q",
        "2025.3Q",
        "2025.4Q",
        "2026.1Q",
        "2026.2Q",
        "2026.3Q",
    ]
    assert [q.revenue.value for q in s5.quarters] == [1000 * i for i in range(1, 9)]
    assert s5.quarters[0].operating_income.value == 100
    assert s5.quarters[0].operating_margin.unit == "%"


@pytest.mark.spec("5장: 4분기 단독값 결측은 3분기 보고서 누락 사유")
def test_section5_q4_na():
    c = ctx(
        financial_r=src(fin_data(missing=[(2025, 3, "조회 실패")]), status="partial"),
        quarterly_v=quarterly(none_at=[(2025, 3), (2025, 4)]),
    )
    rows = {q.label: q for q in build_number_sections(c).section5.quarters}
    assert rows["2025.3Q"].revenue.na_reason == "조회 실패"
    assert rows["2025.4Q"].revenue.na_reason == "조회 실패"
    assert rows["2026.1Q"].revenue.na_reason is None


# ---------------------------------------------------------------- 6장


@pytest.mark.spec("6장: 3묶음·순서·연결/별도·억원")
def test_section6():
    s6 = build_number_sections(ctx()).section6
    assert list(s6.income) == SPEC_INCOME
    assert list(s6.balance) == SPEC_BALANCE
    assert list(s6.cash_flow) == SPEC_CASH_FLOW
    assert s6.years == [2023, 2024, 2025]
    assert s6.fs_label == "연결"
    assert [c.value for c in s6.income["매출액"]] == [1, 2, 3]
    assert all(c.unit == "억원" for cells in s6.income.values() for c in cells)
    assert s6.income["판관비"][2].value is None and s6.income["판관비"][2].na_reason == "값 없음"

    s6_ofs = build_number_sections(ctx(annual_v=annual("OFS"))).section6
    assert s6_ofs.fs_label == "별도"


@pytest.mark.spec("6장: annual None → 20항목 모두 N/A + 사유")
def test_section6_annual_none():
    c = ctx(
        financial_r=src(fin_data(missing=[(2025, 4, "미제출")]), status="partial"),
        annual_v=None,
    )
    s6 = build_number_sections(c).section6
    assert s6.years is None and s6.fs_label is None
    cells = [c for g in (s6.income, s6.balance, s6.cash_flow) for v in g.values() for c in v]
    assert len(cells) == 60
    assert all(c.value is None and c.na_reason == "미제출" for c in cells)


# ---------------------------------------------------------------- 7장


def dl(items):
    return src(
        DisclosureList(
            bgn_de=date(2026, 8, 22), end_de=date(2026, 11, 19), total_count=len(items), items=items
        )
    )


@pytest.mark.spec("7장: 우선순위 정기→주요사항→지분→기타, 같은 종류 최신순 10건")
def test_pick_priority():
    items = (
        [disc(i, date(2026, 11, i), "기타") for i in range(1, 6)]  # 기타 5건 (가장 최신)
        + [disc(10 + i, date(2026, 9, i), "지분공시") for i in range(1, 7)]  # 지분 6건
        + [disc(20 + i, date(2026, 8, 25 + i), "주요사항보고") for i in range(1, 4)]  # 주요 3건
        + [disc(30, date(2026, 8, 23), "정기공시")]  # 정기 1건 (가장 오래됨)
    )
    picked = pick_disclosures(items)
    assert len(picked) == 10
    cats = [d.category for d in picked]
    # 정기 1 + 주요 3 + 지분 6 = 10 → 기타는 최신이어도 빠진다
    assert cats.count("정기공시") == 1 and cats.count("주요사항보고") == 3
    assert cats.count("지분공시") == 6 and "기타" not in cats


@pytest.mark.spec("7장: 같은 종류 안에서는 최신순으로 자른다")
def test_pick_same_category_newest():
    items = [disc(i, date(2026, 9, i), "지분공시") for i in range(1, 13)]  # 12건
    picked = pick_disclosures(items)
    assert [d.rcept_dt.day for d in picked] == list(range(12, 2, -1))  # 12일~3일, 1·2일 빠짐


@pytest.mark.spec("7장: 고른 10건은 최신순으로 보인다")
def test_pick_output_newest_first():
    items = [
        disc(1, date(2026, 8, 30), "정기공시"),
        disc(2, date(2026, 11, 1), "기타"),
        disc(3, date(2026, 10, 1), "주요사항보고"),
        disc(4, date(2026, 10, 1), "지분공시"),
    ]
    picked = pick_disclosures(items)
    # 같은 날(10/1)은 접수번호 내림차순
    assert [d.rcept_no[-1] for d in picked] == ["2", "4", "3", "1"]


@pytest.mark.spec("7장: 요약 '{종류} · {제출인}', 정정이면 ' (정정)'")
def test_summary():
    assert disclosure_summary(disc(1, date(2026, 11, 1), "지분공시", flr="국민연금공단")) == (
        "지분공시 · 국민연금공단"
    )
    assert disclosure_summary(disc(2, date(2026, 11, 1), "정기공시", correction=True)) == (
        "정기공시 · 삼성전자 (정정)"
    )
    s7 = build_number_sections(
        ctx(disclosure_r=dl([disc(5, date(2026, 11, 2), "주요사항보고", nm="자기주식취득결정")]))
    ).section7
    item = s7.items[0]
    assert item.title == "자기주식취득결정" and item.summary == "주요사항보고 · 삼성전자"
    assert item.date == date(2026, 11, 2) and item.url.endswith("20260000000005")
    assert s7.na_reason is None


@pytest.mark.spec("7장: 수집 실패 '공시 수집 실패' / 0건 '최근 90일 공시 없음'")
def test_section7_failed_empty():
    s7 = build_number_sections(ctx(disclosure_r=failed())).section7
    assert s7.items == [] and s7.na_reason == "공시 수집 실패"
    s7 = build_number_sections(ctx(disclosure_r=dl([]))).section7
    assert s7.items == [] and s7.na_reason == "최근 90일 공시 없음"


# ---------------------------------------------------------------- 장 사이 독립


@pytest.mark.spec("재무 실패 → 2·5·6장 N/A, 1·7장 정상")
def test_financial_failed_isolated():
    out = build_number_sections(ctx(financial_r=failed()))
    assert isinstance(out, NumberSections)
    s2 = out.section2
    assert s2.period_label is None
    for cell in (s2.revenue, s2.operating_income, s2.net_income_owners, s2.operating_margin):
        assert cell.value is None and cell.na_reason == "재무 수집 실패"
    assert out.section5.quarters == []
    cells = [
        c
        for g in (out.section6.income, out.section6.balance, out.section6.cash_flow)
        for v in g.values()
        for c in v
    ]
    assert len(cells) == 60 and all(c.na_reason == "재무 수집 실패" for c in cells)
    # 1·7장은 영향 없음
    assert all(c.na_reason is None for c in out.section1.cards.values())
    assert len(out.section7.items) == 1 and out.section7.na_reason is None


@pytest.mark.spec("build_number_sections 는 예외를 던지지 않는다")
def test_all_failed_no_exception():
    out = build_number_sections(ctx(market_r=failed(), disclosure_r=failed(), financial_r=failed()))
    assert out.section1.cards["종가"].na_reason == "시세 수집 실패"
    assert out.section7.na_reason == "공시 수집 실패"


@pytest.mark.spec("표시: 억원은 1조(10,000억원) 이상이면 조 단위, 소수 셋째 자리에서 반올림")
def test_format_amount_jo():
    assert format_amount(9_999) == "9,999억원"
    assert format_amount(10_000) == "1.00조원"
    assert format_amount(1_074_405) == "107.44조원"
    assert format_amount(49_270) == "4.93조원"  # 4.927 → 셋째 자리 7 올림
    assert format_amount(10_049) == "1.00조원"  # 1.0049 → 내림
    assert format_amount(10_050) == "1.01조원"  # 1.005 → 사사오입 올림 (짝수 반올림 아님)
    assert format_amount(99_995) == "10.00조원"  # 자리 올림
    assert format_amount(12_345_678) == "1,234.57조원"
    assert format_amount(0) == "0억원"


@pytest.mark.spec("표시: 억원은 1조(10,000억원) 이상이면 조 단위, 소수 셋째 자리에서 반올림")
def test_format_amount_negative():
    assert format_amount(-9_999) == "-9,999억원"
    assert format_amount(-12_345) == "-1.23조원"
    assert format_amount(-10_050) == "-1.01조원"  # 절댓값 반올림 후 부호


@pytest.mark.spec("표시: 1장 카드 서식 (시가총액 조 단위 소수 2자리, 원은 쉼표, 배·%는 소수 2자리)")
def test_format_cell_card():
    assert format_cell(Cell(value=4_234_567, unit="억원")) == "423.46조원"
    assert format_cell(Cell(value=5_000, unit="억원")) == "5,000억원"
    assert format_cell(Cell(value=61_000, unit="원")) == "61,000원"
    assert format_cell(Cell(value=12.3, unit="배")) == "12.30배"
    assert format_cell(Cell(value=2.5, unit="%")) == "2.50%"


@pytest.mark.spec("표시: 1장 카드 서식 (시가총액 조 단위 소수 2자리, 원은 쉼표, 배·%는 소수 2자리)")
def test_market_cap_card_value_stays_eok():
    """값은 억원 그대로 두고 보일 때만 조로 바꾼다 (논리 검증은 억원 값으로 대조)."""
    cell = build_number_sections(ctx()).section1.cards["시가총액"]
    assert cell.unit == "억원" and isinstance(cell.value, int)


# ---------------------------------------------------------------- 칸 글자 (text)
def big_quarterly():
    """매출 1조 4,405억 → 조 단위 경계를 넘는 값, 영업이익 9,999억 → 경계 아래."""
    return [
        QuarterResult(
            bsns_year=y,
            quarter=q,
            revenue=1_044_05 * 10**8 // 10,  # 10,440.5억 → to_eok 반올림 10,441억
            operating_income=9_999 * 10**8,
            net_income_owners=-12_345 * 10**8,
            operating_margin=79.656,
        )
        for y, q in QUARTERS
    ]


@pytest.mark.spec("칸 글자: 1장 카드는 format_cell (시가총액 1조 이상 조 단위)")
def test_text_section1_cards():
    s1 = build_number_sections(ctx()).section1
    assert s1.cards["시가총액"].text == "6,000.00조원"  # 6,000조 원 = 60,000,000억원
    assert s1.cards["종가"].text == "100,000원"
    assert s1.cards["PER"].text == "12.34배"
    assert s1.cards["배당수익률"].text == "2.10%"


@pytest.mark.spec("칸 글자: 2장 카드도 1장처럼 1조 이상 조 단위")
def test_text_section2_cards():
    s2 = build_number_sections(ctx(quarterly_v=big_quarterly())).section2
    assert s2.revenue.text == "1.04조원"  # 10,441억원
    assert s2.operating_income.text == "9,999억원"  # 1조 미만은 억원
    assert s2.net_income_owners.text == "-1.23조원"
    assert s2.operating_margin.text == "79.66%"


@pytest.mark.spec("칸 글자: 5·6장 표는 숫자만 (억원 그대로 쉼표, 단위는 표 머리)")
def test_text_tables_plain():
    ns = build_number_sections(ctx(quarterly_v=big_quarterly()))
    row = ns.section5.quarters[-1]
    assert row.revenue.text == "10,441"  # 조로 바꾸지 않는다
    assert row.operating_margin.text == "79.66"
    assert ns.section6.income["매출액"][0].text == "1"  # 1억원
    assert ns.section6.income["판관비"][2].text == "N/A"


@pytest.mark.spec("칸 글자: 값이 없으면 N/A (사유는 na_reason)")
def test_text_na():
    ns = build_number_sections(ctx(market_r=failed()))
    cell = ns.section1.cards["시가총액"]
    assert cell.text == "N/A" and cell.na_reason == "시세 수집 실패"


# ---------------------------------------------------------------- P0-3 PER N/M · 결산 연도


@pytest.mark.spec("1장: PER 100배 이상(EPS 0 근처)이면 N/M, EPS 는 그대로")
def test_per_nm_when_eps_near_zero():
    s1 = build_number_sections(ctx(market_r=src(market(per=250.0, eps=40)))).section1
    per = s1.cards["PER"]
    assert per.value is None and per.text == "N/M"
    assert per.na_reason == "EPS가 0에 가까워 의미 없음"
    assert s1.cards["EPS"].value == 40  # EPS 는 숫자 그대로


@pytest.mark.spec("1장: PER 100배 경계 (100 → N/M, 99.99 → 숫자)")
def test_per_nm_boundary():
    nm = build_number_sections(ctx(market_r=src(market(per=100.0)))).section1
    ok = build_number_sections(ctx(market_r=src(market(per=99.99)))).section1
    assert nm.cards["PER"].text == "N/M"
    assert ok.cards["PER"].value == 99.99 and ok.cards["PER"].text == "99.99배"


@pytest.mark.spec("1장: 적자 PER 은 기존대로 N/A + 적자 사유")
def test_per_deficit_stays_na():
    s1 = build_number_sections(
        ctx(market_r=src(market(per=None, eps=-500, na_reasons={"per": "적자(EPS<=0)"})))
    ).section1
    assert s1.cards["PER"].text == "N/A" and s1.cards["PER"].na_reason == "적자(EPS<=0)"


@pytest.mark.spec("1장: N/M PER 은 칸 목록에서 빠진다 (LLM 이 쓸 수 없게)")
def test_per_nm_not_in_catalog():
    ns = build_number_sections(ctx(market_r=src(market(per=250.0))))
    assert "s1.per" not in cell_catalog(ns)
    assert "s1.eps" in cell_catalog(ns)


@pytest.mark.spec("1장: EPS·BPS 결산 연도 = 사업보고서 연도, 재무 실패면 None")
def test_fiscal_year():
    assert build_number_sections(ctx()).section1.fiscal_year == 2025
    assert build_number_sections(ctx(financial_r=failed())).section1.fiscal_year is None


@pytest.mark.spec("칸 목록: PER·PBR·EPS·BPS 설명에 결산 연도, 종가에는 없음")
def test_catalog_fiscal_label():
    cat = cell_catalog(build_number_sections(ctx()))
    assert cat["s1.per"][0] == "1장 · PER (2026-11-18 기준 · FY2025 결산)"
    assert cat["s1.bps"][0].endswith("FY2025 결산)")
    assert "FY" not in cat["s1.close"][0]


# ---------------------------------------------------------------- P0-4 2·5장 연결/별도


def report(year, q, fs_div="CFS"):
    return FinancialReport(
        bsns_year=year, reprt_code=CODES[q], quarter=q, fs_div=fs_div,
        rcept_no="20261114000001", rows=[],
    )


def fin_with_reports(ofs=()):
    """8개 분기 + 2025 사업보고서. ofs 에 든 (연도, 분기) 보고서만 별도."""
    data = fin_data()
    data.reports = [report(y, q, "OFS" if (y, q) in ofs else "CFS") for y, q in QUARTERS]
    return data


@pytest.mark.spec("2·5장: 보고서가 모두 연결이면 연결")
def test_fs_label_all_cfs():
    ns = build_number_sections(ctx(financial_r=src(fin_with_reports())))
    assert ns.section2.fs_label == "연결" and ns.section5.fs_label == "연결"


@pytest.mark.spec("2·5장: 모두 별도면 별도")
def test_fs_label_all_ofs():
    ns = build_number_sections(ctx(financial_r=src(fin_with_reports(ofs=QUARTERS))))
    assert ns.section2.fs_label == "별도" and ns.section5.fs_label == "별도"


@pytest.mark.spec("2·5장: 분기마다 섞이면 5장은 혼재, 2장은 그 분기 기준")
def test_fs_label_mixed():
    ns = build_number_sections(ctx(financial_r=src(fin_with_reports(ofs=[(2025, 1)]))))
    assert ns.section5.fs_label == "연결·별도 혼재"
    assert ns.section2.fs_label == "연결"  # 2026.3Q 보고서는 연결


@pytest.mark.spec("2장: 4분기는 사업보고서 + 같은 해 3분기 보고서를 함께 본다")
def test_fs_label_q4_needs_q3():
    data = fin_with_reports(ofs=[(2025, 3)])  # 3분기만 별도, 사업보고서는 연결
    data.latest = period(2025, 4)
    ns = build_number_sections(ctx(financial_r=src(data)))
    assert ns.section2.fs_label == "연결·별도 혼재"


@pytest.mark.spec("2·5장: 받은 보고서가 없거나 재무 실패면 None")
def test_fs_label_none():
    assert build_number_sections(ctx()).section2.fs_label is None  # reports 비어 있음
    ns = build_number_sections(ctx(financial_r=failed()))
    assert ns.section2.fs_label is None and ns.section5.fs_label is None


@pytest.mark.spec("칸 목록: 2·5장 설명에 연결/별도")
def test_catalog_fs_label():
    cat = cell_catalog(build_number_sections(ctx(financial_r=src(fin_with_reports()))))
    assert cat["s2.revenue"][0] == "2장 · 2026년 3분기 보고서 기준 매출액 (연결)"
    assert cat["s5.2025Q4.operating_income"][0] == "5장 · 2025.4Q 영업이익 (연결)"
