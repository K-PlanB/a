"""리서치 루프 메인 그래프 (function_spec/작업자.md · 에디터2.md).

    START → editor ─(충분 또는 작업 0개)→ writer → summary → END (논리 검증 자리)
                   └(작업 N개)→ Send("worker") × N → worker → review ─(round < 3)→ editor …
                                                                     └(round ≥ 3)→ writer → …

- editor: 에디터 ①(editor_plan)을 부르고 작업·충분 여부를 상태에 넣는다
- worker: 작업자 서브그래프(src/worker.py)를 작업 1개로 돌리고, 결과를 results 에 이어 붙인다
- review: 작업자가 모두 끝나면 한 번 실행. 에디터 ②(검수) → ③ 덧붙임(evidence·failed 누적,
          results 비움, round + 1)
- review 다음: 라운드 상한(3)에 닿으면 에디터 ①을 거치지 않고 바로 끝낸다 (판단할 것이 없으므로).
          아니면 에디터 ①로 돌아가 충분 여부를 판단한다 (LLM 판정을 코드가 다시 확인)
- writer: 루프가 끝나면(두 갈래 모두) evidence 로 3·4장을 쓴다 (function_spec/3·4장작성.md, 에디터 ④ 없음)
- summary: 3·4장 + 숫자 섹션 칸 목록으로 0장 총평 3줄 (function_spec/0장작성.md)
"""

from __future__ import annotations

from collections.abc import Callable

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from pydantic import BaseModel

from src.editor import MAX_ROUNDS, editor_plan, goes_to_summary
from src.editor2 import ReviewResult, append_review, review
from src.schemas import (
    EditorResult,
    ReportContext,
    ResearchState,
    Sections,
    Summary,
    Task,
    WorkerResult,
)
from src.summary import write_summary
from src.worker import run_worker
from src.writer import write_sections

Editor = Callable[[ResearchState], EditorResult]
Worker = Callable[[Task, ReportContext], WorkerResult]
Reviewer = Callable[[ResearchState], ReviewResult]
Writer = Callable[[ResearchState], Sections | None]
Summarizer = Callable[[ResearchState], Summary | None]


class WorkerInput(BaseModel):
    """Send 로 작업자 1명에게 넘기는 입력: 작업 1개 + 수집 컨텍스트."""

    task: Task
    context: ReportContext


def build_research_graph(
    *,
    editor: Editor | None = None,
    worker: Worker | None = None,
    reviewer: Reviewer | None = None,
    writer: Writer | None = None,
    summarizer: Summarizer | None = None,
):
    """메인 그래프. editor·worker·reviewer·writer 는 테스트 주입용 (기본값은 실제 에디터 ①·작업자·에디터 ②·3·4장 작성)."""
    editor = editor or editor_plan
    worker = worker or run_worker
    reviewer = reviewer or review
    writer = writer or write_sections
    summarizer = summarizer or write_summary

    def editor_node(state: ResearchState) -> dict:
        r = editor(state)
        # EditorResult 를 그대로 들고 다니지 않고 상태 칸에 옮긴다
        return {
            "tasks": r.tasks,
            "sufficient": r.sufficient,
            "shortage": r.shortage,
            "judge_failed": r.judge_failed,
        }

    def route(state: ResearchState):
        """에디터 ① 다음: 충분하거나 작업이 0개면 3·4장 작성으로, 아니면 작업마다 작업자 1명 (병렬)."""
        result = EditorResult(sufficient=state.sufficient, tasks=state.tasks)
        if goes_to_summary(result):
            return "writer"
        return [Send("worker", WorkerInput(task=t, context=state.context)) for t in state.tasks]

    def worker_node(inp: WorkerInput) -> dict:
        # 결과 1개를 리스트로 돌려주면 reducer(이어 붙이기)가 results 에 모은다
        return {"results": [worker(inp.task, inp.context)]}

    def review_node(state: ResearchState) -> dict:
        # 에디터 ② 검수 → ③ 덧붙임 (한 노드: 검수 결과를 상태에 따로 두지 않고 바로 덧붙인다)
        return append_review(state, reviewer(state))

    def after_review(state: ResearchState):
        """③ 다음: 라운드 상한에 닿았으면 바로 3·4장 작성으로, 아니면 에디터 ①이 충분 여부를 판단."""
        return "writer" if state.round >= MAX_ROUNDS else "editor"

    def writer_node(state: ResearchState) -> dict:
        # 근거가 부족해도 지금까지 모은 evidence 로 쓴다. 실패하면 None
        return {"sections": writer(state)}

    def summary_node(state: ResearchState) -> dict:
        # 3·4장이 None 이면 write_summary 가 LLM 없이 None 을 돌려준다
        return {"summary": summarizer(state)}

    g = StateGraph(ResearchState)
    g.add_node("editor", editor_node)
    g.add_node("worker", worker_node)
    g.add_node("review", review_node)
    g.add_node("writer", writer_node)
    g.add_node("summary", summary_node)
    g.add_edge(START, "editor")
    g.add_conditional_edges("editor", route, ["worker", "writer"])
    g.add_edge("worker", "review")  # 작업자가 모두 끝난 뒤 한 번 실행된다 (fan-in)
    g.add_conditional_edges("review", after_review, ["editor", "writer"])
    g.add_edge("writer", "summary")  # 3·4장을 바탕으로 0장
    g.add_edge("summary", END)  # 다음은 논리 검증 자리
    return g.compile()
