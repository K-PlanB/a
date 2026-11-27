"""3개년 재무제표 추출 단위 테스트 (네트워크 없음, 재무 수집 결과를 직접 만든다)."""

import inspect
from datetime import datetime

import pytest

from src import collect
from src.annual import ITEMS, extract_annual
from src.collect import build_report_context
from src.schemas import (
    AnnualStatements,
    CompanyId,
    FinancialData,
    FinancialReport,
    FinancialRow,
    MissingReport,
    ReportContext,
    ReportPeriod,
    SourceResult,
)

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
NOW = datetime(2026, 11, 17, 9, 0, tzinfo=collect.KST)
CODES = {1: "11013", 2: "11012", 3: "11014", 4: "11011"}
ANNUAL_RCEPT = "20260310000123"

# 스펙 처리 규칙의 계정 표 그대로 (구현 상수를 복사하지 않고 스펙에서 옮겨 적음)
SPEC_ACCOUNTS = {
    "매출액": ("IS", "ifrs-full_Revenue"),
    "매출원가": ("IS", "ifrs-full_CostOfSales"),
    "매출총이익": ("IS", "ifrs-full_GrossProfit"),
    "판관비": ("IS", "dart_TotalSellingGeneralAdministrativeExpenses"),
    "영업이익": ("IS", "dart_OperatingIncomeLoss"),
    "법인세비용차감전순이익": ("IS", "ifrs-full_ProfitLossBeforeTax"),
    "당기순이익": ("IS", "ifrs-full_ProfitLoss"),
    "지배주주순이익": ("IS", "ifrs-full_ProfitLossAttributableToOwnersOfParent"),
    "자산총계": ("BS", "ifrs-full_Assets"),
    "유동자산": ("BS", "ifrs-full_CurrentAssets"),
    "현금및현금성자산": ("BS", "ifrs-full_CashAndCashEquivalents"),
    "부채총계": ("BS", "ifrs-full_Liabilities"),
    "유동부채": ("BS", "ifrs-full_CurrentLiabilities"),
    "자본총계": ("BS", "ifrs-full_Equity"),
    "지배주주지분": ("BS", "ifrs-full_EquityAttributableToOwnersOfParent"),
    "영업활동현금흐름": ("CF", "ifrs-full_CashFlowsFromUsedInOperatingActivities"),
    "투자활동현금흐름": ("CF", "ifrs-full_CashFlowsFromUsedInInvestingActivities"),
    "재무활동현금흐름": ("CF", "ifrs-full_CashFlowsFromUsedInFinancingActivities"),
    "유형자산의취득": (
        "CF",
        "ifrs-full_PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
    ),
    "무형자산의취득": (
        "CF",
        "ifrs-full_PurchaseOfIntangibleAssetsClassifiedAsInvestingActivities",
    ),
}


# ---------------------------------------------------------------- 가짜 데이터


def row(sj, account_id, amounts=(1, 2, 3), ord_=1, nm="계정"):
    """amounts = (전전기, 전기, 당기)."""
    bfe, frm, th = amounts
    return FinancialRow(
        sj_div=sj, sj_nm=sj, account_id=account_id, account_nm=nm, ord=ord_,
        bfefrmtrm_amount=bfe, frmtrm_amount=frm, thstrm_amount=th,
    )  # fmt: skip


def full_rows():
    """20개 항목 모두 있음. i번째 항목 = (i*100+1, i*100+2, i*100+3)."""
    return [
        row(sj, aid, (i * 100 + 1, i * 100 + 2, i * 100 + 3), ord_=i)
        for i, (sj, aid) in enumerate(SPEC_ACCOUNTS.values(), start=1)
    ]


def report(year, q, rows, fs_div="CFS", rcept_no=None):
    return FinancialReport(
        bsns_year=year, reprt_code=CODES[q], quarter=q, fs_div=fs_div,
        rcept_no=rcept_no or f"{year}0101000001", rows=rows,
    )  # fmt: skip


def period(year, q):
    return ReportPeriod(bsns_year=year, reprt_code=CODES[q], quarter=q)


def fin(annual_rows=None, *, include_annual=True, fs_div="CFS", missing=()):
    """latest = 2026 3분기 → annual = 2025 사업보고서. 분기 보고서도 섞어 넣는다."""
    reports = [
        report(2025, 3, [row("IS", "ifrs-full_Revenue", (None, None, 999))]),
        report(2026, 3, [row("IS", "ifrs-full_Revenue", (None, None, 888))]),
    ]
    if include_annual:
        rows = full_rows() if annual_rows is None else annual_rows
        reports.insert(1, report(2025, 4, rows, fs_div=fs_div, rcept_no=ANNUAL_RCEPT))
    return FinancialData(
        latest=period(2026, 3),
        quarters=[period(2026, 3)],
        annual=period(2025, 4),
        reports=reports,
        missing=list(missing),
    )


# ---------------------------------------------------------------- 인터페이스


@pytest.mark.spec("인터페이스: extract_annual(financial: FinancialData) -> AnnualStatements | None")
def test_interface():
    sig = inspect.signature(extract_annual)
    assert list(sig.parameters) == ["financial"]
    assert isinstance(extract_annual(fin()), AnnualStatements)


@pytest.mark.spec("출력: years [전전기, 전기, 당기], fs_div, rcept_no, items")
def test_output_fields():
    out = extract_annual(fin(fs_div="OFS"))
    assert out.years == [2023, 2024, 2025]
    assert out.fs_div == "OFS"
    assert out.rcept_no == ANNUAL_RCEPT  # 분기 보고서 접수번호가 아니라 사업보고서 것
    assert list(out.items) == list(SPEC_ACCOUNTS)  # 20개, 6장 표 순서


@pytest.mark.spec("annual 사업보고서가 reports에 없으면 None")
def test_no_annual_report():
    missing = [MissingReport(bsns_year=2025, reprt_code="11011", reason="미제출")]
    assert extract_annual(fin(include_annual=False, missing=missing)) is None


# ---------------------------------------------------------------- 처리 규칙


@pytest.mark.spec("값: bfefrmtrm(전전기)·frmtrm(전기)·thstrm(당기) 그대로, 3년 값 순서")
def test_three_year_order():
    out = extract_annual(fin([row("IS", "ifrs-full_Revenue", (10, 20, 30))]))
    assert out.items["매출액"] == [10, 20, 30]


@pytest.mark.spec("금액은 원 단위 int 그대로 (억원 변환 안 함), 음수도 그대로")
def test_amount_in_won():
    big = 300_870_903_000_000  # 300조 원 → 억원으로 나누지 않음
    out = extract_annual(fin([row("CF", SPEC_ACCOUNTS["투자활동현금흐름"][1], (-5, 0, big))]))
    assert out.items["투자활동현금흐름"] == [-5, 0, big]
    assert all(isinstance(v, int) for v in out.items["투자활동현금흐름"])


@pytest.mark.spec("못 찾으면 None: 계정 없음 → 그 항목만 [None, None, None]")
def test_account_missing():
    rows = [r for r in full_rows() if r.account_id != "ifrs-full_CostOfSales"]
    out = extract_annual(fin(rows))
    assert out.items["매출원가"] == [None, None, None]
    assert out.items["매출액"] == [101, 102, 103]  # 나머지는 영향 없음


@pytest.mark.spec("못 찾으면 None: 원천 금액이 비어 있으면 그 해만 None")
def test_amount_none_kept():
    out = extract_annual(fin([row("BS", "ifrs-full_Assets", (None, 2, 3))]))
    assert out.items["자산총계"] == [None, 2, 3]


@pytest.mark.spec("손익: IS 없으면 CIS")
def test_cis_fallback():
    out = extract_annual(fin([row("CIS", "ifrs-full_Revenue", (7, 8, 9))]))
    assert out.items["매출액"] == [7, 8, 9]


@pytest.mark.spec("손익: IS 먼저 (IS·CIS 둘 다 있으면 IS)")
def test_is_first():
    rows = [
        row("CIS", "ifrs-full_ProfitLoss", (1, 1, 1), ord_=1),
        row("IS", "ifrs-full_ProfitLoss", (5, 5, 5), ord_=9),
    ]
    assert extract_annual(fin(rows)).items["당기순이익"] == [5, 5, 5]


@pytest.mark.spec("재무상태는 BS, 현금흐름은 CF에서만 찾음")
def test_statement_scope():
    rows = [
        row("IS", "ifrs-full_Assets", (1, 1, 1)),  # 표가 틀리면 잡지 않음
        row("BS", "ifrs-full_CashFlowsFromUsedInOperatingActivities", (2, 2, 2)),
    ]
    out = extract_annual(fin(rows))
    assert out.items["자산총계"] == [None, None, None]
    assert out.items["영업활동현금흐름"] == [None, None, None]


@pytest.mark.spec("CF의 당기순이익·기말현금 행을 잡지 않음")
def test_cf_rows_not_used():
    rows = [
        # CF 가 앞(ord 작음)에 와도 표가 다르면 무시
        row("CF", "ifrs-full_ProfitLoss", (-1, -1, -1), ord_=1),
        row("CF", "ifrs-full_CashAndCashEquivalents", (-2, -2, -2), ord_=2),
        row("IS", "ifrs-full_ProfitLoss", (10, 20, 30), ord_=50),
        row("BS", "ifrs-full_CashAndCashEquivalents", (40, 50, 60), ord_=60),
    ]
    out = extract_annual(fin(rows))
    assert out.items["당기순이익"] == [10, 20, 30]
    assert out.items["현금및현금성자산"] == [40, 50, 60]


@pytest.mark.spec("CF의 당기순이익·기말현금 행을 잡지 않음")
def test_cf_only_gives_none():
    rows = [
        row("CF", "ifrs-full_ProfitLoss", (-1, -1, -1)),
        row("CF", "ifrs-full_CashAndCashEquivalents", (-2, -2, -2)),
    ]
    out = extract_annual(fin(rows))
    assert out.items["당기순이익"] == [None, None, None]
    assert out.items["현금및현금성자산"] == [None, None, None]


@pytest.mark.spec("같은 표에 같은 account_id가 여럿이면 ord 최소 행")
def test_duplicate_min_ord():
    rows = [
        row("BS", "ifrs-full_Equity", (9, 9, 9), ord_=30),
        row("BS", "ifrs-full_Equity", (1, 2, 3), ord_=12),
    ]
    assert extract_annual(fin(rows)).items["자본총계"] == [1, 2, 3]


@pytest.mark.spec("계정 20개: 스펙의 항목명·표·account_id 그대로")
def test_all_20_accounts():
    out = extract_annual(fin())
    assert len(out.items) == 20
    for i, name in enumerate(SPEC_ACCOUNTS, start=1):
        assert out.items[name] == [i * 100 + 1, i * 100 + 2, i * 100 + 3], name
    # 구현 상수도 스펙 표와 같은 계정을 쓴다
    assert {k: v[1] for k, v in ITEMS.items()} == {k: v[1] for k, v in SPEC_ACCOUNTS.items()}


@pytest.mark.spec("결정 3: account_id로만 찾고 계정명으로 찾지 않음")
def test_account_id_only():
    rows = [row("IS", "-표준계정코드 미사용-", (1, 2, 3), nm="매출액")]
    assert extract_annual(fin(rows)).items["매출액"] == [None, None, None]


@pytest.mark.spec("결정 3: 카카오형(영업비용 한 줄) → 매출원가·매출총이익·판관비 None")
def test_operating_expense_company():
    drop = {"ifrs-full_CostOfSales", "ifrs-full_GrossProfit"}
    drop.add("dart_TotalSellingGeneralAdministrativeExpenses")
    rows = [r for r in full_rows() if r.account_id not in drop]
    out = extract_annual(fin(rows))
    for name in ("매출원가", "매출총이익", "판관비"):
        assert out.items[name] == [None, None, None]
    assert sum(v != [None] * 3 for v in out.items.values()) == 17


@pytest.mark.spec("사업보고서만 읽음 (분기 보고서 값 섞지 않음)")
def test_only_annual_report():
    out = extract_annual(fin([]))  # 사업보고서에 행이 없으면 분기 보고서 매출이 있어도 None
    assert out.items["매출액"] == [None, None, None]


# ---------------------------------------------------------------- ReportContext 연결


def collectors(financial):
    ok = SourceResult(source="x", collected_at=NOW, status="success")
    return {
        "market": lambda c, a: ok,
        "disclosure": lambda c, a: ok,
        "financial": lambda c, a: SourceResult(
            source="DART", collected_at=NOW, status="success", data=financial
        ),
    }


@pytest.mark.spec("결정 2: 결과를 새 필드 ReportContext.annual 에 담고 원천 행은 버리지 않음")
def test_context_has_annual_and_rows():
    f = fin()
    ctx = build_report_context(SAMSUNG, collectors=collectors(f), find_d0=lambda c, x: None)
    assert ctx.annual == extract_annual(f)
    rows_in_ctx = sum(len(r.rows) for r in ctx.financial.data.reports)
    assert rows_in_ctx == sum(len(r.rows) for r in f.reports)  # 원천 행 그대로


@pytest.mark.spec("결정 1: D0·분기 실적 계산과 독립 (D0 없어도 annual 채움)")
def test_independent_of_d0():
    ctx = build_report_context(SAMSUNG, collectors=collectors(fin()), find_d0=lambda c, x: None)
    assert ctx.earnings_date is None
    assert ctx.annual is not None
    assert ctx.quarterly is not None


@pytest.mark.spec("재무 수집 data 없음 → ReportContext.annual None")
def test_context_no_financial():
    ctx = build_report_context(SAMSUNG, collectors=collectors(None), find_d0=lambda c, x: None)
    assert ctx.annual is None
    assert ReportContext.model_fields["annual"].default is None
