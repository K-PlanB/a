"""분기 실적 계산 단위 테스트 (네트워크 없음, 재무 수집 결과를 직접 만든다)."""

import inspect
from datetime import datetime

import pytest

from src import collect
from src.collect import build_report_context
from src.quarterly import compute_quarterly
from src.schemas import (
    CompanyId,
    FinancialData,
    FinancialReport,
    FinancialRow,
    MissingReport,
    QuarterResult,
    ReportContext,
    ReportPeriod,
    SourceResult,
)

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
NOW = datetime(2026, 11, 17, 9, 0, tzinfo=collect.KST)
CODES = {1: "11013", 2: "11012", 3: "11014", 4: "11011"}
REV, OI, NI = (
    "ifrs-full_Revenue",
    "dart_OperatingIncomeLoss",
    "ifrs-full_ProfitLossAttributableToOwnersOfParent",
)

# 최신 = 2026 3분기 → 8개 분기 = 2024 4분기 ~ 2026 3분기 (오래된 순)
QUARTERS = [(2024, 4), (2025, 1), (2025, 2), (2025, 3), (2025, 4), (2026, 1), (2026, 2), (2026, 3)]


# ---------------------------------------------------------------- 가짜 데이터


def row(account_id, amount=None, add=None, ord_=1, nm="계정", sj="IS"):
    return FinancialRow(
        sj_div=sj, sj_nm="손익계산서", account_id=account_id, account_nm=nm, ord=ord_,
        thstrm_amount=amount, thstrm_add_amount=add,
    )  # fmt: skip


def rows3(rev, oi, ni, add=None):
    """매출·영업이익·지배순이익 3행. add = (매출, 영업이익, 지배순이익) 누적값."""
    add = add or (None, None, None)
    return [row(REV, rev, add[0], 1), row(OI, oi, add[1], 2), row(NI, ni, add[2], 3)]


def report(year, q, rows, fs_div="CFS"):
    return FinancialReport(
        bsns_year=year, reprt_code=CODES[q], quarter=q, fs_div=fs_div,
        rcept_no=f"{year}0101000001", rows=rows,
    )  # fmt: skip


def period(year, q):
    return ReportPeriod(bsns_year=year, reprt_code=CODES[q], quarter=q)


def default_reports():
    """분기마다 3개월 값 = 분기 번호 × 100 (매출), × 10 (영업이익), × 5 (순이익).

    3분기 보고서 누적은 매출 600·영업이익 60·지배순이익 30, 사업보고서 연간은 1000·100·50
    → 4분기 단독 = 400·40·20 (스펙 예시를 그대로 계산한 기대값)
    """
    reps = {}
    for y in (2024, 2025, 2026):
        for q in (1, 2, 3):
            add = (600, 60, 30) if q == 3 else None
            reps[(y, q)] = report(y, q, rows3(q * 100, q * 10, q * 5, add))
        reps[(y, 4)] = report(y, 4, rows3(1000, 100, 50))
    return reps


def fin(reports=None, missing=()):
    reps = default_reports() if reports is None else reports
    return FinancialData(
        latest=period(2026, 3),
        quarters=[period(y, q) for y, q in QUARTERS],
        annual=period(2025, 4),
        reports=[reps[k] for k in sorted(reps)],
        missing=list(missing),
    )


def by_q(results, year, q):
    return next(r for r in results if (r.bsns_year, r.quarter) == (year, q))


# ---------------------------------------------------------------- 인터페이스


@pytest.mark.spec("인터페이스: compute_quarterly(financial) -> list[QuarterResult]")
def test_interface():
    assert list(inspect.signature(compute_quarterly).parameters) == ["financial"]
    out = compute_quarterly(fin())
    assert all(isinstance(r, QuarterResult) for r in out)
    assert set(QuarterResult.model_fields) == {
        "bsns_year", "quarter", "revenue", "operating_income", "net_income_owners",
        "operating_margin",
    }  # fmt: skip


@pytest.mark.spec("출력: 오래된 순 8개 (quarters 순서 그대로)")
def test_order_and_count():
    out = compute_quarterly(fin())
    assert [(r.bsns_year, r.quarter) for r in out] == QUARTERS


# ---------------------------------------------------------------- 처리 규칙


@pytest.mark.spec("1~3분기: 해당 분기 보고서의 thstrm_amount(3개월) 그대로")
def test_q1_to_q3_as_is():
    out = compute_quarterly(fin())
    q3 = by_q(out, 2025, 3)
    # 누적(600)이 아니라 3개월 값(300)을 써야 한다
    assert (q3.revenue, q3.operating_income, q3.net_income_owners) == (300, 30, 15)
    q1 = by_q(out, 2026, 1)
    assert (q1.revenue, q1.operating_income, q1.net_income_owners) == (100, 10, 5)


@pytest.mark.spec("4분기: 사업보고서 연간 − 같은 해 3분기 누적")
def test_q4_subtraction():
    out = compute_quarterly(fin())
    for y in (2024, 2025):
        q4 = by_q(out, y, 4)
        assert (q4.revenue, q4.operating_income, q4.net_income_owners) == (400, 40, 20)


@pytest.mark.spec("4분기: 사업보고서 연간 − 같은 해 3분기 누적")
def test_q4_uses_same_year_q3():
    reps = default_reports()
    # 다른 해 3분기 누적이 바뀌어도 2025 4분기에는 영향이 없어야 한다
    reps[(2024, 3)] = report(2024, 3, rows3(1, 1, 1, add=(999, 99, 9)))
    reps[(2025, 3)] = report(2025, 3, rows3(1, 1, 1, add=(700, 70, 35)))
    q4 = by_q(compute_quarterly(fin(reps)), 2025, 4)
    assert (q4.revenue, q4.operating_income, q4.net_income_owners) == (300, 30, 15)


@pytest.mark.spec("4분기: 적자(음수)도 그대로 뺀다")
def test_q4_negative():
    reps = default_reports()
    reps[(2025, 4)] = report(2025, 4, rows3(1000, -50, -80))  # 연간 적자
    q4 = by_q(compute_quarterly(fin(reps)), 2025, 4)
    assert (q4.operating_income, q4.net_income_owners) == (-110, -110)


@pytest.mark.spec("영업이익률 = 영업이익 ÷ 매출액 × 100, 소수 2자리 반올림")
def test_margin():
    reps = default_reports()
    reps[(2026, 1)] = report(2026, 1, rows3(9876, 1234, 1))  # 12.4949… → 12.49
    reps[(2026, 2)] = report(2026, 2, rows3(3, 1, 1))  # 33.333… → 33.33
    reps[(2026, 3)] = report(2026, 3, rows3(800, -100, 1, add=(600, 60, 30)))  # 적자 → -12.5
    out = compute_quarterly(fin(reps))
    assert by_q(out, 2026, 1).operating_margin == 12.49
    assert by_q(out, 2026, 2).operating_margin == 33.33
    assert by_q(out, 2026, 3).operating_margin == -12.5
    assert by_q(out, 2025, 4).operating_margin == 10.0  # 4분기 단독값(40 ÷ 400)으로 계산


@pytest.mark.spec("금액은 원 단위 int 그대로 (억원 변환 안 함)")
def test_amount_in_won():
    reps = default_reports()
    reps[(2026, 3)] = report(2026, 3, rows3(86_061_747_000_000, 12_166_142_000_000, 1))
    q = by_q(compute_quarterly(fin(reps)), 2026, 3)
    assert q.revenue == 86_061_747_000_000 and isinstance(q.revenue, int)


# ---------------------------------------------------------------- 못 구하면 None


@pytest.mark.spec("None: 보고서 누락(missing)")
def test_missing_report():
    reps = default_reports()
    del reps[(2025, 2)]
    out = compute_quarterly(
        fin(reps, missing=[MissingReport(bsns_year=2025, reprt_code="11012", reason="미제출")])
    )
    q = by_q(out, 2025, 2)
    assert (q.revenue, q.operating_income, q.net_income_owners, q.operating_margin) == (None,) * 4
    assert by_q(out, 2025, 1).revenue == 100  # 다른 분기는 그대로


@pytest.mark.spec("None: 3분기 보고서 누락 → 4분기 None")
def test_q4_without_q3():
    reps = default_reports()
    del reps[(2025, 3)]
    q4 = by_q(compute_quarterly(fin(reps)), 2025, 4)
    assert q4 == QuarterResult(bsns_year=2025, quarter=4)  # 모든 값 None


@pytest.mark.spec("None: 사업보고서 누락 → 4분기 None")
def test_q4_without_annual():
    reps = default_reports()
    del reps[(2024, 4)]
    q4 = by_q(compute_quarterly(fin(reps)), 2024, 4)
    assert q4.revenue is None and q4.operating_margin is None


@pytest.mark.spec("None: 계정 없음 (해당 값만 None)")
def test_account_missing():
    reps = default_reports()
    rows = rows3(100, 10, 5)[:2]  # 지배순이익 행 없음 (알테오젠 사례)
    reps[(2026, 1)] = report(2026, 1, rows)
    q = by_q(compute_quarterly(fin(reps)), 2026, 1)
    assert q.net_income_owners is None
    assert (q.revenue, q.operating_income, q.operating_margin) == (100, 10, 10.0)


@pytest.mark.spec("None: 4분기 계산에 필요한 계정 값이 None")
def test_q4_amount_none():
    reps = default_reports()
    reps[(2025, 3)] = report(2025, 3, rows3(300, 30, 15, add=(None, 60, 30)))  # 매출 누적 없음
    q4 = by_q(compute_quarterly(fin(reps)), 2025, 4)
    assert q4.revenue is None and q4.operating_income == 40
    assert q4.operating_margin is None


@pytest.mark.spec("None: 매출액 0 또는 None → 영업이익률 None")
def test_margin_zero_revenue():
    reps = default_reports()
    reps[(2026, 1)] = report(2026, 1, rows3(0, 10, 5))
    reps[(2026, 2)] = report(2026, 2, rows3(None, 10, 5))
    out = compute_quarterly(fin(reps))
    assert by_q(out, 2026, 1).operating_margin is None
    assert by_q(out, 2026, 2).operating_margin is None


# ---------------------------------------------------------------- 결정 사항


@pytest.mark.spec("결정 4: account_id 로만 찾고 계정명으로 찾지 않음")
def test_account_id_only():
    reps = default_reports()
    reps[(2026, 1)] = report(2026, 1, [
        row("-표준계정코드 미사용-", 100, ord_=1, nm="매출액"),  # 이름은 맞지만 코드가 다름
        row(OI, 10, ord_=2, nm="영업이익(손실)"),
        row(NI, 5, ord_=3, nm="분기순이익"),  # 삼성전자 2025 1분기처럼 이름이 달라도 코드로 찾는다
    ])  # fmt: skip
    q = by_q(compute_quarterly(fin(reps)), 2026, 1)
    assert q.revenue is None
    assert (q.operating_income, q.net_income_owners) == (10, 5)


@pytest.mark.spec("결정 4: 손익(IS·CIS) 행에서 찾음")
def test_cis_rows():
    reps = default_reports()
    reps[(2026, 1)] = report(2026, 1, [row(REV, 100, sj="CIS"), row(OI, 10, ord_=2, sj="CIS")])
    q = by_q(compute_quarterly(fin(reps)), 2026, 1)
    assert (q.revenue, q.operating_income) == (100, 10)


@pytest.mark.spec("결정 5: 같은 account_id 행이 여럿이면 ord 최소 행")
def test_duplicate_min_ord():
    reps = default_reports()
    reps[(2026, 1)] = report(
        2026, 1, [row(REV, 999, ord_=7), row(REV, 100, ord_=2), row(OI, 10, ord_=3)]
    )
    assert by_q(compute_quarterly(fin(reps)), 2026, 1).revenue == 100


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


@pytest.mark.spec("결정 1: D0 찾기 다음 단계, 결과를 ReportContext.quarterly 에 담음")
def test_context_has_quarterly():
    ctx = build_report_context(SAMSUNG, collectors=collectors(fin()), find_d0=lambda c, f: None)
    assert ctx.quarterly == compute_quarterly(fin())
    assert len(ctx.quarterly) == 8


@pytest.mark.spec("재무 수집 data 없음 → ReportContext.quarterly None")
def test_context_no_financial():
    ctx = build_report_context(SAMSUNG, collectors=collectors(None), find_d0=lambda c, f: None)
    assert ctx.quarterly is None
    assert ReportContext.model_fields["quarterly"].default is None
