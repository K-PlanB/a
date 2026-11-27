"""3개년 재무제표 추출 (function_spec/3개년재무제표추출.md).

최신 사업보고서 1개에서 6장 20개 항목의 전전기·전기·당기 값을 골라낸다.
- 사업보고서 한 장에 3개년(당기·전기·전전기)이 함께 들어 있어 계산 없이 값만 고른다
- 계정은 account_id 로만 찾는다. 계정명은 회사마다 제각각이라 쓰지 않는다
- 못 찾은 값은 None (조립 단계에서 N/A 로 표기)
"""

from __future__ import annotations

from src.schemas import AnnualStatements, FinancialData, FinancialReport, FinancialRow

# 어느 표에서 찾을지: 손익은 IS 먼저, 없으면 CIS (IS 없이 CIS 에만 손익을 내는 회사가 많다)
INCOME = ("IS", "CIS")
BALANCE = ("BS",)
CASH_FLOW = ("CF",)

# 항목명 → (찾을 표 순서, 표준계정코드). 순서 = 6장 표의 행 순서
# 표를 꼭 지정하는 이유: 당기순이익·현금및현금성자산은 CF 에도 같은 account_id 로 나온다
ITEMS: dict[str, tuple[tuple[str, ...], str]] = {
    # 손익계산서
    "매출액": (INCOME, "ifrs-full_Revenue"),
    "매출원가": (INCOME, "ifrs-full_CostOfSales"),
    "매출총이익": (INCOME, "ifrs-full_GrossProfit"),
    "판관비": (INCOME, "dart_TotalSellingGeneralAdministrativeExpenses"),
    "영업이익": (INCOME, "dart_OperatingIncomeLoss"),
    "법인세비용차감전순이익": (INCOME, "ifrs-full_ProfitLossBeforeTax"),
    "당기순이익": (INCOME, "ifrs-full_ProfitLoss"),
    "지배주주순이익": (INCOME, "ifrs-full_ProfitLossAttributableToOwnersOfParent"),
    # 재무상태표
    "자산총계": (BALANCE, "ifrs-full_Assets"),
    "유동자산": (BALANCE, "ifrs-full_CurrentAssets"),
    "현금및현금성자산": (BALANCE, "ifrs-full_CashAndCashEquivalents"),
    "부채총계": (BALANCE, "ifrs-full_Liabilities"),
    "유동부채": (BALANCE, "ifrs-full_CurrentLiabilities"),
    "자본총계": (BALANCE, "ifrs-full_Equity"),
    "지배주주지분": (BALANCE, "ifrs-full_EquityAttributableToOwnersOfParent"),
    # 현금흐름표
    "영업활동현금흐름": (CASH_FLOW, "ifrs-full_CashFlowsFromUsedInOperatingActivities"),
    "투자활동현금흐름": (CASH_FLOW, "ifrs-full_CashFlowsFromUsedInInvestingActivities"),
    "재무활동현금흐름": (CASH_FLOW, "ifrs-full_CashFlowsFromUsedInFinancingActivities"),
    "유형자산의취득": (
        CASH_FLOW,
        "ifrs-full_PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
    ),
    "무형자산의취득": (
        CASH_FLOW,
        "ifrs-full_PurchaseOfIntangibleAssetsClassifiedAsInvestingActivities",
    ),
}


def extract_annual(financial: FinancialData) -> AnnualStatements | None:
    """financial.annual 사업보고서에서 20개 항목 × 3개년을 고른다. 그 보고서가 없으면 None."""
    a = financial.annual
    report = next(
        (
            r
            for r in financial.reports
            if (r.bsns_year, r.reprt_code) == (a.bsns_year, a.reprt_code)
        ),
        None,
    )
    if report is None:  # 사업보고서 미제출·조회 실패 → missing 에만 있고 reports 에 없다
        return None

    items = {}
    for name, (sj_divs, account_id) in ITEMS.items():
        row = _find_row(report, sj_divs, account_id)
        # 사업보고서의 금액 3칸: 전전기(bfefrmtrm) · 전기(frmtrm) · 당기(thstrm), 계산 없이 그대로
        items[name] = (
            [row.bfefrmtrm_amount, row.frmtrm_amount, row.thstrm_amount] if row else [None] * 3
        )

    return AnnualStatements(
        years=[a.bsns_year - 2, a.bsns_year - 1, a.bsns_year],
        fs_div=report.fs_div,
        rcept_no=report.rcept_no,
        items=items,
    )


def _find_row(
    report: FinancialReport, sj_divs: tuple[str, ...], account_id: str
) -> FinancialRow | None:
    """sj_divs 순서대로 표를 보며 account_id 가 같은 행을 찾는다. 여럿이면 ord 가 가장 작은 행."""
    for sj in sj_divs:  # 손익은 IS 에 있으면 CIS 는 보지 않는다
        rows = [r for r in report.rows if r.sj_div == sj and r.account_id == account_id]
        if rows:
            return min(rows, key=lambda r: r.ord)
    return None
