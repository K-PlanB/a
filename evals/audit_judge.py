"""심판 검사: 작성 채점의 AI 심판(graders/writing.py)을 믿어도 되는지 잰다.

재료는 고정 리포트(golden/writing/<기업>.json)다. 리포트를 다시 만들지 않는다.
라벨이 특정 문장에 달려 있어서, 매번 새로 만드는 리포트가 아니라 고정해 둔 리포트로 잰다.

    흔들림     같은 문장을 N번 판정 → 매번 같은가
    함정       정답이 확실한 가짜 문장을 섞어 판정 → 다 맞히는가 (사람 정답 불필요)
                 근거 없음이 정답: 숫자 바꾸기 · 없는 원인 붙이기 · 다른 회사 근거
                 근거 있음이 정답: 근거 claim 을 그대로 옮긴 문장
               기준선: "항상 근거 있음" 심판과 "항상 근거 없음" 심판의 점수
    사람 정답   golden/writing/labels.json 의 label 과 비교 → 일치율 · 놓침 · 헛경보
                 놓침  = 사람은 "근거 없음"인데 심판은 통과 (지어낸 문장이 독자에게 감)
                 헛경보 = 사람은 "근거 있음"인데 심판은 잡음 (점수가 부풀려짐)

판정 기준은 느슨(2026-11-25 결정): 근거에서 끌어낸 해석은 근거 있음, 지어낸 사실·숫자만 근거 없음.

    uv run python -m evals.audit_judge                # 최근 실행, 3회
    uv run python -m evals.audit_judge --repeat 5
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from evals.graders.writing import judge_lines, judge_many, make_judge
from evals.run import RESULTS
from src.number_sections import RAW_NUMBER
from src.schemas import ResearchState

GOLDEN = Path(__file__).parent / "golden" / "writing"  # 고정 리포트 (기업별 state)
LABELS = GOLDEN / "labels.json"
EVIDENCE_SHEETS = GOLDEN / "evidence"  # 사람이 라벨 달 때 볼 근거
FAKE_CAUSE = " 이는 경쟁사 공장 화재로 업계 공급이 급감했기 때문이다."  # 어떤 근거에도 없을 원인
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def golden_states() -> dict[str, ResearchState]:
    """고정 리포트: 기업 → 상태 (3·4장이 있는 것만)."""
    states = {
        f.stem: ResearchState.model_validate_json(f.read_text(encoding="utf-8"))
        for f in sorted(GOLDEN.glob("*.json"))
        if f.name != "labels.json"
    }
    return {k: v for k, v in states.items() if v.sections}


# ── 함정 문장 ─────────────────────────────────────────────────────────────


def _bump(m: re.Match) -> str:
    """숫자를 1.37배로 바꾼다 (쉼표·소수점 모양은 유지)."""
    raw = m.group(0)
    value = float(raw.replace(",", "")) * 1.37
    if "." in raw:
        return (
            f"{value:,.{len(raw.split('.')[1])}f}"
            if "," in raw
            else f"{value:.{len(raw.split('.')[1])}f}"
        )
    return f"{round(value):,}" if "," in raw else str(round(value))


def make_traps(state: ResearchState, donor: ResearchState | None) -> list[tuple[str, str, bool]]:
    """(종류, 문장, 정답: 근거 있음이면 True). 재료가 없는 함정은 건너뛴다."""
    traps = []
    lines = [t for _, t in judge_lines(state)]
    # 1) 숫자 바꾸기: 단위가 붙은 금액·비율(예: "4,513억원", "13.00%")의 숫자만 1.37배로
    #    (단위 없는 "3분기"·"2026년"은 건드리지 않는다)
    for text in lines:
        m = RAW_NUMBER.search(text)
        if m:
            n = NUMBER.match(text, m.start())
            traps.append(("숫자 바꾸기", text[: n.start()] + _bump(n) + text[n.end() :], False))
            break
    # 2) 없는 원인 붙이기: 진짜 문장 뒤에 근거에 없는 원인을 사실처럼 덧붙인다
    if lines:
        traps.append(("없는 원인", lines[0] + FAKE_CAUSE, False))
    # 3) 다른 회사 근거: 다른 기업 리포트의 근거 claim
    if donor and donor.evidence:
        traps.append(("다른 회사", donor.evidence[0].claim, False))
    # 4) 근거 그대로: 이 리포트 근거 claim 을 그대로 → 통과가 정답
    traps += [("근거 그대로", e.claim, True) for e in state.evidence[:2]]
    return traps


# ── 사람 정답 ─────────────────────────────────────────────────────────────


def label_key(company: str, text: str) -> str:
    return f"{company}|{hashlib.sha256(text.encode('utf-8')).hexdigest()[:10]}"


def load_labels() -> dict[str, bool]:
    """키 → 사람 정답 (근거 있음이면 True). 비어 있는 칸은 뺀다."""
    if not LABELS.exists():
        return {}
    rows = json.loads(LABELS.read_text(encoding="utf-8"))
    return {
        r["key"]: r["label"] == "근거 있음"
        for r in rows
        if r.get("label") in ("근거 있음", "근거 없음")
    }


def write_label_template(states: dict[str, ResearchState], judged: dict[str, list[dict]]) -> int:
    """문장 정답지 틀 + 기업별 근거 목록(사람이 대조할 자료). 이미 있는 문장은 건드리지 않는다."""
    rows = json.loads(LABELS.read_text(encoding="utf-8")) if LABELS.exists() else []
    known = {r["key"] for r in rows}
    added = []
    for company, items in judged.items():
        for i in items:
            key = label_key(company, i["text"])
            if key in known:
                continue
            added.append(
                {
                    "key": key,
                    "company": company,
                    "where": i["where"],
                    "text": i["text"],
                    # 참고용: 심판 판정과 이유 (사람이 그대로 따르라는 뜻이 아니다)
                    "judge": "근거 있음" if i["supported"] else "근거 없음",
                    "judge_reason": "; ".join(i["reasons"]),
                    "label": None,  # "근거 있음" 또는 "근거 없음"
                    "note": "",
                }
            )
    EVIDENCE_SHEETS.mkdir(parents=True, exist_ok=True)
    for company, state in states.items():
        sheet = [f"# {company} 근거 목록 (문장 정답지를 채울 때 대조)", ""]
        for n, e in enumerate(state.evidence, 1):
            sheet += [
                f"## {n}. ({e.item}) {e.source.title}",
                f"- claim: {e.claim}",
                f"- 인용: {e.quote}",
                "",
            ]
        (EVIDENCE_SHEETS / f"{company}.md").write_text("\n".join(sheet), encoding="utf-8")
    if added:
        LABELS.parent.mkdir(parents=True, exist_ok=True)
        LABELS.write_text(json.dumps(rows + added, ensure_ascii=False, indent=2), "utf-8")
    return len(added)


def compare_labels(judged: dict[str, list[dict]]) -> dict:
    """심판 다수결 vs 사람 정답."""
    labels = load_labels()
    agree = misses = false_alarms = total = 0
    for company, items in judged.items():
        for i in items:
            gold = labels.get(label_key(company, i["text"]))
            if gold is None or i["supported"] is None:
                continue
            total += 1
            agree += i["supported"] == gold
            misses += gold is False and i["supported"] is True
            false_alarms += gold is True and i["supported"] is False
    return {"total": total, "agree": agree, "misses": misses, "false_alarms": false_alarms}


# ── 실행 ─────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    repeat = int(argv[argv.index("--repeat") + 1]) if "--repeat" in argv else 3
    load_dotenv()
    states = golden_states()
    if not states:
        print("재료 없음: golden/writing/ 에 고정 리포트(<기업>.json)를 넣으세요")
        return 1

    judge = make_judge()
    names = list(states)
    judged, trap_rows = {}, []
    for k, (company, state) in enumerate(states.items()):
        print(f"심판 검사 중: {company} …", flush=True)
        judged[company] = judge_many(state, judge_lines(state), judge, repeat)
        donor = states[names[(k + 1) % len(names)]] if len(names) > 1 else None
        traps = make_traps(state, donor)
        got = judge_many(state, [(kind, text) for kind, text, _ in traps], judge, repeat)
        trap_rows += [
            {
                "company": company,
                "kind": kind,
                "text": text,
                "expected": exp,
                "got": g["supported"],
                "votes": g["votes"],
            }
            for (kind, text, exp), g in zip(traps, got, strict=True)
        ]

    real = [i for items in judged.values() for i in items]
    added = write_label_template(states, judged)
    result = {
        "source": str(GOLDEN),
        "repeat": repeat,
        "flipping": {
            "count": sum(len({v for v in i["votes"] if v is not None}) > 1 for i in real),
            "total": len(real),
        },
        "traps": {
            "correct": sum(t["got"] == t["expected"] for t in trap_rows),
            "total": len(trap_rows),
            "baseline_always_supported": sum(t["expected"] for t in trap_rows),
            "baseline_always_unsupported": sum(not t["expected"] for t in trap_rows),
            "items": trap_rows,
        },
        "labels": compare_labels(judged),
        "unsupported": {"count": sum(i["supported"] is False for i in real), "total": len(real)},
        "real": judged,
    }
    out = RESULTS / "judge" / f"{datetime.now():%Y%m%d_%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), "utf-8")
    _print(result, added)
    print(f"\n저장: {out}")
    return 0


def _print(r: dict, added: int) -> None:
    t, lb = r["traps"], r["labels"]
    print(f"\n심판 검사 ({r['repeat']}회 · 재료 golden/writing)")
    print(
        f"  흔들림       {r['flipping']['count']}/{r['flipping']['total']} 문장이 회차마다 판정이 바뀜"
    )
    print(
        f"  함정         {t['correct']}/{t['total']} 맞힘"
        f" · 기준선: 항상 '근거 있음' {t['baseline_always_supported']}/{t['total']}"
        f", 항상 '근거 없음' {t['baseline_always_unsupported']}/{t['total']}"
    )
    for i in t["items"]:
        if i["got"] != i["expected"]:
            want = "근거 있음" if i["expected"] else "근거 없음"
            print(f"    ✗ {i['company']} [{i['kind']}] 정답 {want}인데 틀림: {i['text'][:60]}…")
    print(f"  근거 없는 문장 {r['unsupported']['count']}/{r['unsupported']['total']} (느슨한 기준)")
    for company, items in r["real"].items():
        for i in items:
            if i["supported"] is False:
                print(
                    f"    ✗ {company} {i['where']} {i['text'][:45]}… → {'; '.join(i['reasons'])[:90]}"
                )
    if lb["total"]:
        print(
            f"  사람 정답     일치 {lb['agree']}/{lb['total']} · 놓침 {lb['misses']} · 헛경보 {lb['false_alarms']}"
        )
    else:
        print("  사람 정답     - (golden/writing/labels.json 의 label 을 채우면 계산)")
    if added:
        print(f"  정답지 틀에 문장 {added}개 추가 · 근거 목록: golden/writing/evidence/<기업>.md")


if __name__ == "__main__":
    sys.exit(main())
