"""평가 하네스: 평가셋 기업마다 입력을 고정하고, 채점하고, 성적표를 지난 실행과 비교한다.

사용법 (프로젝트 루트에서):
    uv run python -m evals.run                 # 무료: 숫자 채점 (LLM 없음, 1초)
    uv run python -m evals.run --llm           # + 에디터 ①·② 판정 채점 (저장된 입력으로, 1~2분)
    uv run python -m evals.run --e2e           # + 리포트 전체 생성 → 작성·운영 채점 (기업당 수 분)
    uv run python -m evals.run --rescore       # 리포트를 다시 만들지 않고, 가장 최근 리포트로 채점만
    uv run python -m evals.run --rescore results/20261125_101255   # 특정 실행 폴더로
    --refresh      수집 스냅샷을 새로 받는다
    --repeat N     LLM 채점 반복 횟수 (기본 3)

흐름: 평가셋 → 입력 준비(스냅샷) → 채점 → 성적표 저장(+실행 조건) → 지난 실행과 비교
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path

from dotenv import load_dotenv

from evals import trace
from evals.graders import cost, editor1, editor2, writing
from evals.graders.numbers import grade_quarter_sum
from evals.runmeta import comparable, runmeta
from src.collect import build_report_context
from src.resolver import resolve_company
from src.schemas import ReportContext, ResearchState

ROOT = Path(__file__).parent
DATASET = ROOT / "dataset.json"
SNAPSHOTS = ROOT / "snapshots"  # 고정된 입력 (기업별 ReportContext JSON)
RESULTS = ROOT / "results"  # 실행마다 성적표 폴더 하나


def load_dataset() -> dict:
    data = json.loads(DATASET.read_text(encoding="utf-8"))
    data["as_of"] = date.fromisoformat(data["as_of"]) if data.get("as_of") else None
    return data


def load_context(name: str, refresh: bool, as_of: date | None = None) -> ReportContext:
    """입력 고정: 스냅샷이 있으면 그대로 쓰고, 없거나 --refresh 면 기준일로 새로 수집해 저장한다.

    같은 스냅샷으로 채점해야 "코드를 고쳐서 점수가 바뀌었다"고 말할 수 있다.
    """
    path = SNAPSHOTS / f"{name}.json"
    if path.exists() and not refresh:
        return ReportContext.model_validate_json(path.read_text(encoding="utf-8"))
    ctx = build_report_context(resolve_company(name), as_of)
    SNAPSHOTS.mkdir(parents=True, exist_ok=True)
    path.write_text(ctx.model_dump_json(indent=2), encoding="utf-8")
    return ctx


def previous_scores() -> dict | None:
    """가장 최근 실행의 성적표 (비교 기준). 첫 실행이면 None."""
    runs = sorted(RESULTS.glob("*/scores.json")) if RESULTS.exists() else []
    return json.loads(runs[-1].read_text(encoding="utf-8")) if runs else None


def headline(s: dict) -> dict[str, float | int | None]:
    """지난번과 비교할 대표 숫자 (작을수록 좋은 것은 이름에 ↓)."""
    h: dict[str, float | int | None] = {
        "숫자 오류↓": sum(c["numbers"]["errors"] for c in s["companies"].values()),
    }
    if "editor2" in s:
        e = s["editor2"]
        h["에디터② 흔들린 자료↓"] = e["consistency"]["total"] - e["consistency"]["consistent"]
        h["에디터② 함정 적발률"] = (
            round(e["trap"]["caught"] / e["trap"]["total"], 2) if e["trap"]["total"] else None
        )
    if "editor1" in s and s["editor1"]["cases"]:
        e = s["editor1"]
        h["에디터① 흔들린 항목↓"] = e["consistency"]["total"] - e["consistency"]["consistent"]
        h["에디터① 함정 적발률"] = (
            round(e["trap"]["caught"] / e["trap"]["total"], 2) if e["trap"]["total"] else None
        )
    written = [c for c in s["companies"].values() if "writing" in c]
    if written:
        h["출처 불명 숫자↓"] = sum(c["writing"]["direct_numbers"]["unsourced"] for c in written)
        h["0장 숫자 위반↓"] = sum(
            c["writing"]["direct_numbers"]["summary_violations"] for c in written
        )
        h["근거 없는 문장↓"] = sum(c["writing"]["lines"]["unsupported"] for c in written)
        h["평균 시간(초)↓"] = round(sum(c["cost"]["wall_sec"] for c in written) / len(written), 1)
        h["알려진 비용($)↓"] = round(sum(c["cost"]["cost_known"] for c in written), 4)
    return h


def rescore_dir(argv: list[str]) -> Path:
    """--rescore 뒤에 폴더가 있으면 그 폴더, 없으면 리포트(state.json)가 있는 가장 최근 실행 폴더."""
    i = argv.index("--rescore")
    if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
        path = Path(argv[i + 1])
        return path if path.is_absolute() or path.exists() else ROOT / argv[i + 1]
    runs = [p for p in sorted(RESULTS.glob("2*")) if any(p.glob("*/state.json"))]
    if not runs:
        raise SystemExit("채점할 리포트가 없음: 먼저 --e2e 로 리포트를 만드세요")
    return runs[-1]


def grade_saved(folder: Path, repeat: int = 3) -> dict:
    """이미 만든 리포트 1개(state.json · trace.jsonl · run.json)를 작성·운영 채점. 리포트가 없으면 표시만."""
    if not (folder / "state.json").exists():
        return {"skipped": "저장된 리포트 없음"}
    print(f"채점 중: {folder.name} …", flush=True)
    state = ResearchState.model_validate_json((folder / "state.json").read_text("utf-8"))
    info = json.loads((folder / "run.json").read_text("utf-8"))
    return {
        "writing": writing.grade(state, repeat=repeat),
        "cost": cost.grade(trace.load(folder / "trace.jsonl"), info),
    }


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    refresh, llm, e2e = "--refresh" in argv, "--llm" in argv, "--e2e" in argv
    rescore = rescore_dir(argv) if "--rescore" in argv else None
    repeat = int(argv[argv.index("--repeat") + 1]) if "--repeat" in argv else 3
    load_dotenv()  # 새로 수집·LLM 채점할 때 필요한 API 키

    data = load_dataset()
    before = previous_scores()  # 이번 결과를 저장하기 전에 지난 성적표를 읽어 둔다
    # --rescore: 이미 만든 리포트 폴더에 성적표를 쓴다 (리포트와 성적표가 같은 폴더에 있게)
    out = rescore or RESULTS / datetime.now().strftime("%Y%m%d_%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    scores: dict = {
        "meta": runmeta(),
        "mode": {"llm": llm, "e2e": e2e, "rescore": bool(rescore), "repeat": repeat},
        "companies": {},
    }

    # 1) 기업마다: 입력 준비 → 숫자 채점 (→ 리포트 생성 → 작성·운영 채점)
    for name in data["companies"]:
        ctx = load_context(name, refresh, data["as_of"])
        company = {"as_of": str(ctx.as_of), "numbers": grade_quarter_sum(ctx)}
        if e2e:
            from evals.pipeline import run_report  # 무거운 그래프 import 는 필요할 때만

            print(f"리포트 생성 중: {name} …", flush=True)
            info = run_report(ctx, out / name)
            if "skipped" in info:
                company["skipped"] = info["skipped"]
            else:
                state = ResearchState.model_validate_json(
                    (out / name / "state.json").read_text("utf-8")
                )
                company["writing"] = writing.grade(state, repeat=repeat)  # 심판도 반복해 다수결
                company["cost"] = cost.grade(trace.load(out / name / "trace.jsonl"), info)
        elif rescore:
            company.update(grade_saved(out / name, repeat))
        scores["companies"][name] = company

    # 2) 저장된 입력으로 판정기 채점 (e2e 가 에디터 ① 재료를 새로 만들었으면 그것도 쓴다)
    if llm or e2e or rescore:
        print("에디터 ①·② 채점 중 …", flush=True)
        scores["editor2"] = editor2.grade(repeat)
        scores["editor1"] = editor1.grade(repeat)

    scores["headline"] = headline(scores)
    (out / "scores.json").write_text(
        json.dumps(scores, ensure_ascii=False, indent=2, default=str), "utf-8"
    )

    _print(scores, before)
    print(f"\n저장: {out / 'scores.json'}")
    return 0


def _print(s: dict, before: dict | None) -> None:
    print("\n── 숫자 ──")
    print("기업          기준일       비교한 칸  오류  못 본 칸")
    for name, c in s["companies"].items():
        g = c["numbers"]
        print(f"{name:<10}  {c['as_of']}  {g['checked']:>8}  {g['errors']:>4}  {g['skipped']:>8}")
        for d in g["details"]:
            if d["status"] == "error":
                print(f"    ✗ {d['year']} {d['item']}: 분기 합 − 연간 = {d['diff_eok']}억원")
        if g.get("note"):
            print(f"    ! {g['note']}")

    if any("writing" in c or "skipped" in c for c in s["companies"].values()):
        print("\n── 작성·운영 ──")
        for name, c in s["companies"].items():
            if "skipped" in c:
                print(f"{name}: 리서치 건너뜀 ({c['skipped']})")
                continue
            print("\n".join(writing.report(name, c["writing"])))
            print("\n".join(cost.report(name, c["cost"])))

    if "editor2" in s:
        print("\n── 판정기 ──")
        print("\n".join(editor2.report(s["editor2"])))
        print("\n".join(editor1.report(s["editor1"])))

    # 지난 실행과 비교: 같은 항목만, 실행 조건이 다르면 먼저 알린다
    print("\n── 지난번과 비교 ──")
    prev = (before or {}).get("headline", {})
    diffs = comparable(s["meta"], (before or {}).get("meta"))
    if before and diffs:
        print(f"! 실행 조건이 다름: {', '.join(diffs)} → 점수 차이가 이 변경 때문일 수 있음")
    for key, now in s["headline"].items():
        old = prev.get(key)
        print(f"{key:<20} {'-' if old is None else old!s:>8} → {now!s:>8}")


if __name__ == "__main__":
    sys.exit(main())
