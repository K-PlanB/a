"""숫자 채점기: 1~4분기 단독 실적의 합이 연간 값과 같은지 본다.

- 4분기 = 연간 − 3분기 누적 (src/quarterly.py) 이므로, 이 검사는 결국
  "1·2·3분기 단독 값의 합 = 3분기 누적" 이 맞는지를 확인하는 셈이다
- 정정 공시·연결/별도 혼재·기준 변경이 있으면 여기서 어긋난다
- 리포트는 억원 단위로 보이므로 차이가 1억원 이상이면 오류로 센다
"""

from __future__ import annotations

from src.schemas import ReportContext

EOK = 100_000_000  # 1억원 (원 단위)

# 분기 실적 필드 → 3개년 재무제표 항목명 (둘 다 같은 표준계정코드에서 나온 값)
ACCOUNTS = {
    "revenue": "매출액",
    "operating_income": "영업이익",
    "net_income_owners": "지배주주순이익",
}


def grade_quarter_sum(ctx: ReportContext) -> dict:
    """1~4분기가 모두 있는 해마다, 계정 3개의 분기 합과 연간 값을 비교한다.

    반환: {"checked": 비교한 칸 수, "errors": 오류 칸 수, "skipped": 값이 없어 못 본 칸 수, "details": [...]}
    """
    details = []
    if not ctx.quarterly or not ctx.annual:
        # 재무 수집 실패 등으로 비교할 재료가 없음 → 채점 불가로 기록
        return {"checked": 0, "errors": 0, "skipped": 0, "details": [], "note": "재무 데이터 없음"}

    # 사업연도 → 그 해에 있는 분기 실적들
    by_year: dict[int, list] = {}
    for q in ctx.quarterly:
        by_year.setdefault(q.bsns_year, []).append(q)

    for year, quarters in by_year.items():
        # 1~4분기가 다 있고, 3개년 재무제표에도 그 해가 있어야 비교할 수 있다
        if sorted(q.quarter for q in quarters) != [1, 2, 3, 4] or year not in ctx.annual.years:
            continue
        idx = ctx.annual.years.index(year)
        for field, item in ACCOUNTS.items():
            values = [getattr(q, field) for q in quarters]
            annual = ctx.annual.items[item][idx]
            if annual is None or any(v is None for v in values):
                details.append({"year": year, "item": item, "status": "skipped"})
                continue
            diff = sum(values) - annual
            details.append(
                {
                    "year": year,
                    "item": item,
                    # 1억원 미만 차이는 리포트에 보이지 않으므로 통과
                    "status": "error" if abs(diff) >= EOK else "ok",
                    "quarter_sum": sum(values),
                    "annual": annual,
                    "diff_eok": round(diff / EOK, 1),
                }
            )

    return {
        "checked": sum(d["status"] != "skipped" for d in details),
        "errors": sum(d["status"] == "error" for d in details),
        "skipped": sum(d["status"] == "skipped" for d in details),
        "details": details,
    }
