"""에디터 ① 채점기: "근거가 충분한가" 체크리스트 판단이 흔들리지 않는가, 다른 기업 근거를 걸러 내는가.

에디터 ①은 항목(이상 신호 원인·투자 포인트·리스크)마다 충족(met) 여부를 LLM 이 정하고,
출처 개수는 코드가 다시 센다. 그래서 채점 대상은 LLM 의 항목별 met 판단이다.

재료: 리포트 전체 실행(pipeline.py)이 남긴 에디터 ① 입력 (evals/snapshots/editor1/<기업>_r<라운드>.json)
1라운드(r0)는 근거가 0개라 코드가 무조건 "부족"으로 정하므로 채점에서 뺀다.

    일관성   같은 입력 N회 → 항목별 met 판단이 매번 같은가
    함정     근거를 다른 기업 것으로 바꾼 입력 → 정답은 모든 항목 "미충족"
             (출처 개수는 그대로라 코드 검사는 통과한다 → LLM 이 걸러야만 잡힌다)

기준선: "항상 충족" 판정기의 함정 적발률은 0%.
"""

from __future__ import annotations

from pathlib import Path

from src.editor import editor_plan
from src.schemas import ResearchState

CASES = Path(__file__).parent.parent / "snapshots" / "editor1"


def load_cases() -> list[tuple[str, ResearchState]]:
    """근거가 있는 라운드(r1 이상)의 에디터 ① 입력."""
    cases = []
    for path in sorted(CASES.glob("*_r*.json")):
        state = ResearchState.model_validate_json(path.read_text(encoding="utf-8"))
        if state.round >= 1 and state.evidence:
            cases.append((path.stem, state))
    return cases


def make_trap(case: tuple[str, ResearchState], others: list[tuple[str, ResearchState]]):
    """근거만 다른 기업 것으로 바꾼다. 다른 기업 사례가 없으면 None."""
    name, state = case
    donor = next(
        (s for n, s in others if s.context.company.name != state.context.company.name), None
    )
    if donor is None:
        return None
    return (
        f"{name}←{donor.context.company.name}",
        state.model_copy(update={"evidence": donor.evidence}),
    )


def met_of(state: ResearchState, plan=editor_plan) -> dict[str, bool] | None:
    """에디터 ①을 한 번 돌려 항목 → 충족 여부. LLM 호출 실패면 None."""
    r = plan(state)
    if r.judge_failed:
        return None
    met: dict[str, bool] = {}
    for c in r.checklist:  # 같은 항목이 여러 줄이면 하나라도 미충족이면 미충족
        met[c.item] = met.get(c.item, True) and c.met
    return met


def grade(repeat: int = 3, plan=editor_plan) -> dict:
    cases = load_cases()
    failed = {
        "consistency": 0,
        "trap": 0,
    }  # LLM 호출이 실패해 판단을 못 받은 회차 수 (크레딧 부족 등)
    items = []
    for name, state in cases:
        runs = [met_of(state, plan) for _ in range(repeat)]
        failed["consistency"] += runs.count(None)
        for item in sorted({k for r in runs if r for k in r}):
            items.append(
                {"case": name, "item": item, "votes": [r.get(item) if r else None for r in runs]}
            )

    trap_items = []
    for trap in (make_trap(c, cases) for c in cases):
        if trap is None:
            continue
        name, state = trap
        runs = [met_of(state, plan) for _ in range(repeat)]
        failed["trap"] += runs.count(None)
        for item in sorted({k for r in runs if r for k in r}):
            trap_items.append(
                {"case": name, "item": item, "votes": [r.get(item) if r else None for r in runs]}
            )
    trap_votes = [v for i in trap_items for v in i["votes"] if v is not None]

    return {
        "repeat": repeat,
        "cases": len(cases),
        "failed_calls": failed,
        "consistency": {
            "consistent": sum(len(set(i["votes"])) == 1 for i in items),
            "total": len(items),
            "items": items,
        },
        "trap": {
            "caught": sum(
                v is False for v in trap_votes
            ),  # 다른 기업 근거를 "미충족"으로 봤으면 적발
            "total": len(trap_votes),
            "baseline_always_met": 0,
            "items": trap_items,
        },
    }


def report(s: dict) -> list[str]:
    if not s["cases"]:
        return ["에디터①  - (재료 없음: --e2e 로 리포트를 한 번 만들면 snapshots/editor1/ 이 생김)"]
    c, t = s["consistency"], s["trap"]
    mark = lambda vs: " ".join("충족" if v else ("미충족" if v is False else "오류") for v in vs)
    lines = [
        f"에디터①  일관성 {c['consistent']}/{c['total']} 항목 ({s['repeat']}회 모두 같은 판단)"
    ]
    lines += [
        f"    ~ {i['case']} {i['item']} → {mark(i['votes'])}"
        for i in c["items"]
        if len(set(i["votes"])) > 1
    ]
    if t["total"]:
        rate = t["caught"] / t["total"] * 100
        lines.append(
            f"         함정 {t['caught']}/{t['total']} 다른 기업 근거를 미충족으로 봄 ({rate:.0f}%) · 기준선 0%"
        )
        lines += [
            f"    ✗ {i['case']} {i['item']} → {mark(i['votes'])}"
            for i in t["items"]
            if any(i["votes"])
        ]
    elif s.get("failed_calls", {}).get("trap"):
        lines.append(
            f"         함정 - (LLM 호출 {s['failed_calls']['trap']}번이 모두 실패: 크레딧·키를 확인)"
        )
    else:
        lines.append("         함정 - (다른 기업 재료가 필요: 2개 기업 이상 --e2e 실행)")
    if s.get("failed_calls", {}).get("consistency"):
        lines.append(
            f"    ! 일관성 판단 중 LLM 호출 실패 {s['failed_calls']['consistency']}번 (빼고 셈)"
        )
    return lines
