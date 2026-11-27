"""평가 하네스 숫자 채점기: 분기 합 ≠ 연간 을 정말 잡아내는지 일부러 틀린 데이터로 확인한다."""

from types import SimpleNamespace

from evals.graders.numbers import EOK, grade_quarter_sum
from src.schemas import AnnualStatements, QuarterResult


def _ctx(q_revenues, annual_revenue, years=(2023, 2024, 2025)):
    """2025년 4개 분기(매출액만 바꿔 가며) + 3개년 재무제표를 가진 가짜 컨텍스트.

    채점기는 quarterly·annual 만 읽으므로 나머지 필드는 만들지 않는다.
    """
    quarterly = [
        QuarterResult(
            bsns_year=2025, quarter=i + 1, revenue=r, operating_income=10, net_income_owners=5
        )
        for i, r in enumerate(q_revenues)
    ]
    annual = AnnualStatements(
        years=list(years),
        fs_div="CFS",
        rcept_no="20260310000001",
        items={
            "매출액": [None, None, annual_revenue],
            "영업이익": [None, None, 40],
            "지배주주순이익": [None, None, 20],
        },
    )
    return SimpleNamespace(quarterly=quarterly, annual=annual)


def test_합이_맞으면_오류_없음():
    r = grade_quarter_sum(_ctx([100 * EOK] * 4, 400 * EOK))
    assert (r["checked"], r["errors"]) == (3, 0)


def test_1억원_이상_차이는_오류():
    r = grade_quarter_sum(_ctx([100 * EOK] * 4, 398 * EOK))
    assert r["errors"] == 1
    bad = next(d for d in r["details"] if d["status"] == "error")
    assert (bad["item"], bad["diff_eok"]) == ("매출액", 2.0)


def test_1억원_미만_차이는_통과():
    # 리포트는 억원 단위로 보이므로 1억원 미만 차이는 독자에게 보이지 않는다
    r = grade_quarter_sum(_ctx([100 * EOK] * 4, 400 * EOK - 5_000_000))
    assert r["errors"] == 0


def test_값이_없으면_못_본_칸으로_센다():
    r = grade_quarter_sum(_ctx([100 * EOK, None, 100 * EOK, 100 * EOK], 400 * EOK))
    assert (r["checked"], r["errors"], r["skipped"]) == (2, 0, 1)


def test_연간_표에_없는_해는_비교하지_않는다():
    r = grade_quarter_sum(_ctx([100 * EOK] * 4, 400 * EOK, years=(2022, 2023, 2024)))
    assert r["checked"] == 0


def test_재무_데이터가_없으면_채점_불가로_기록():
    r = grade_quarter_sum(SimpleNamespace(quarterly=None, annual=None))
    assert r["note"] == "재무 데이터 없음"
