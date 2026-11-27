"""리포트 전체 실행 (평가용): 수집 스냅샷 → 숫자 섹션 → 리서치 루프 → 3·4장 → 0장.

CLI(src/cli.py)와 같은 순서로 돌리되, 평가에 필요한 것을 옆에서 남긴다.
- 수집 결과는 스냅샷을, 작업자 도구는 저장본(replay.py)을 쓴다 → 입력 고정
- LLM 호출은 trace.py 가 기록한다 → 시간·비용 채점 재료
- 에디터 ①이 판단할 때마다 그 입력 상태를 저장한다 → 에디터 ① 채점 재료
- 에디터 ②가 검수할 때마다 그 입력 상태(작업자 결과 포함)를 저장한다 → 에디터 ② 채점 재료
- PDF 조립은 하지 않는다 (채점은 3·4장·0장 객체로 한다)
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from evals.replay import ToolCache
from evals.trace import recording
from src.editor import editor_plan, needs_research
from src.editor2 import review
from src.number_sections import build_number_sections
from src.research_graph import build_research_graph
from src.schemas import ReportContext, ResearchState

EDITOR1 = Path(__file__).parent / "snapshots" / "editor1"
EDITOR2 = Path(__file__).parent / "snapshots" / "editor2"


def clear_inputs(name: str) -> None:
    """이 기업의 예전 판정기 재료(<기업>_r<숫자>.json)를 지운다.

    같은 이름만 덮어쓰면, 라운드 수가 줄었을 때 지난 실행의 높은 라운드 파일이 남아 채점에 섞인다
    (예: 지난번 3라운드의 NAVER_r2 가 이번 1라운드 실행 채점에 들어감).
    """
    for folder in (EDITOR1, EDITOR2):
        for path in folder.glob(f"{name}_r[0-9]*.json"):
            path.unlink()


def save_input(folder: Path, name: str, state: ResearchState, *, keep_results: bool) -> None:
    """판정기에 들어간 입력 상태를 <기업>_r<라운드>.json 으로 남긴다 (다음 실행이 같은 이름을 덮어씀).

    keep_results: 작업자 결과(기사 본문·공시 발췌)까지 남길지. 에디터 ②는 그게 검수 대상이라 남긴다.
    """
    folder.mkdir(parents=True, exist_ok=True)
    snap = state if keep_results else state.model_copy(update={"results": []})
    (folder / f"{name}_r{state.round}.json").write_text(snap.model_dump_json(), "utf-8")


def run_report(ctx: ReportContext, out_dir: Path, *, cache: ToolCache | None = None) -> dict:
    """기업 1곳의 리포트를 만들고 out_dir 에 state.json · trace.jsonl 을 남긴다. 요약 dict 반환."""
    cache = cache or ToolCache()
    name = ctx.company.name
    numbers = build_number_sections(ctx)
    out_dir.mkdir(parents=True, exist_ok=True)

    if not needs_research(ctx):  # CLI 와 같은 관문: 실적 발표일이 없으면 리서치를 건너뛴다
        return {"company": name, "skipped": "실적 발표일 없음"}

    clear_inputs(name)  # 이번 실행 재료만 남게 먼저 비운다

    def editor(state: ResearchState):
        # 에디터 ① 입력을 그대로 남긴다 (라운드마다 1개). 1라운드는 근거가 0개라 채점에 안 쓴다
        save_input(EDITOR1, name, state, keep_results=False)
        return editor_plan(state)

    def reviewer(state: ResearchState):
        # 에디터 ② 입력: 이번 라운드 작업자 결과가 그대로 들어 있다 (라운드마다 1개)
        save_input(EDITOR2, name, state, keep_results=True)
        return review(state)

    graph = build_research_graph(editor=editor, worker=cache.worker, reviewer=reviewer)
    t0 = time.time()
    with recording() as rec:
        final = ResearchState.model_validate(
            graph.invoke(ResearchState(context=ctx, numbers=numbers))
        )
        restarted = False
        if not final.evidence:  # CLI 규칙: 근거 0개면 처음부터 1번 더
            restarted = True
            final = ResearchState.model_validate(
                graph.invoke(ResearchState(context=ctx, numbers=numbers))
            )
    wall = round(time.time() - t0, 1)

    (out_dir / "state.json").write_text(final.model_dump_json(), encoding="utf-8")
    rec.save(out_dir / "trace.jsonl")
    info = {
        "company": name,
        "wall_sec": wall,
        "rounds": final.round,
        "restarted": restarted,
        "evidence": len(final.evidence),
        "tool_cache": {"hits": cache.hits, "misses": cache.misses},
    }
    (out_dir / "run.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), "utf-8")
    return info
