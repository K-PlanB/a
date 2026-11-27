"""분기 실적 계산 (function_spec/분기실적계산.md).

재무 수집 결과(DART 원천 행)로 8개 분기의 단독 실적과 영업이익률을 만든다.
- 1~3분기: 그 분기 보고서의 3개월 값(thstrm_amount) 그대로
- 4분기: 사업보고서 연간 값 − 같은 해 3분기 보고서 누적 값 (DART 에 4분기 단독 값이 없어서)
- 계정은 account_id 로만 찾는다. 계정명은 회사마다 제각각이라 쓰지 않는다
- 못 구한 값은 None (조립 단계에서 N/A 로 표기)
"""

from __future__ import annotations

from src.schemas import FinancialData, FinancialReport, FinancialRow, QuarterResult

# 결과 필드 → 표준계정코드 (2026-11-17 12개사 조회로 확인)
ACCOUNT_IDS = {
    "revenue": "ifrs-full_Revenue",
    "operating_income": "dart_OperatingIncomeLoss",
    "net_income_owners": "ifrs-full_ProfitLossAttributableToOwnersOfParent",
}
INCOME_STATEMENTS = ("IS", "CIS")  # 손익계산서 / 포괄손익계산서 (회사마다 둘 중 하나에 손익이 있다)


def compute_quarterly(financial: FinancialData) -> list[QuarterResult]:
    """quarters 순서(오래된 순) 그대로 분기마다 QuarterResult 를 만든다."""
    # (사업연도, 분기) → 보고서. missing 보고서는 reports 에 없으므로 자연히 None 이 된다
    reports = {(r.bsns_year, r.quarter): r for r in financial.reports}
    results = []
    for p in financial.quarters:
        values = {
            field: _quarter_amount(reports, p.bsns_year, p.quarter, aid)
            for field, aid in ACCOUNT_IDS.items()
        }
        results.append(
            QuarterResult(
                bsns_year=p.bsns_year,
                quarter=p.quarter,
                **values,
                operating_margin=operating_margin(values["revenue"], values["operating_income"]),
            )
        )
    return results


def operating_margin(revenue: int | None, operating_income: int | None) -> float | None:
    """영업이익률(%) = 영업이익 ÷ 매출액 × 100, 소수 2자리. 매출액 0·None 이면 나눌 수 없어 None."""
    if not revenue or operating_income is None:
        return None
    return round(operating_income / revenue * 100, 2)


def _quarter_amount(
    reports: dict[tuple[int, int], FinancialReport], year: int, quarter: int, account_id: str
) -> int | None:
    """분기 1개의 단독(3개월) 금액. 필요한 보고서나 계정이 없으면 None."""
    if quarter in (1, 2, 3):
        row = _find_row(reports.get((year, quarter)), account_id)
        return row.thstrm_amount if row else None

    # 4분기 = 연간(사업보고서 당기) − 3분기 누적(3분기 보고서 당기 누적)
    annual = _find_row(reports.get((year, 4)), account_id)
    q3 = _find_row(reports.get((year, 3)), account_id)
    if annual is None or q3 is None:
        return None
    if annual.thstrm_amount is None or q3.thstrm_add_amount is None:
        return None
    return annual.thstrm_amount - q3.thstrm_add_amount


def _find_row(report: FinancialReport | None, account_id: str) -> FinancialRow | None:
    """손익 행 중 account_id 가 같은 행. 여럿이면 ord 가 가장 작은 행 (스펙 결정 5)."""
    if report is None:
        return None
    rows = [r for r in report.rows if r.sj_div in INCOME_STATEMENTS and r.account_id == account_id]
    return min(rows, key=lambda r: r.ord) if rows else None
