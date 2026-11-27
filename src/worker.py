"""리서치 루프 작업자 에이전트 (function_spec/작업자.md).

작업자 서브그래프 (작업 1개 = 실행 1번):

    START → agent ─(도구 요청 있음 & 남은 횟수 안)→ tools ─(4회 미만)→ agent …
                  └(도구 요청 없음 / 남은 횟수 초과 / LLM 실패)→ END
                                                    tools ─(4회 다 씀)→ END

- agent: 도구는 한 번에 1개. 결과를 읽고 다음 도구를 고른다 (결정 17)
- agent: Task 를 보고 도구를 고르면서 입력(검색어·접수번호·focus)도 함께 만든다 (Haiku 5.5)
- tools: 고른 도구를 실행한다. search_news 에는 context 를 코드가 붙인다
- 작업자는 근거를 정리·요약하지 않는다. 도구 결과 원문을 그대로 모아 WorkerResult 로 돌려준다
- prebuilt(create_react_agent, ToolNode)는 쓰지 않고 노드·엣지를 직접 정의한다
- 예외를 밖으로 던지지 않는다. LLM 이 2번 실패하거나 응답이 거절·잘림이면 status=error (그 전 도구 결과는 남김)
"""

from __future__ import annotations

import logging
import operator
from collections.abc import Callable
from typing import Annotated, Any, Literal

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from pydantic import BaseModel, Field

from src.schemas import ReportContext, Task, ToolResult, WorkerResult
from src.tools.disclosure_excerpt import read_disclosure
from src.tools.news_search import search_news

logger = logging.getLogger(__name__)

MODEL = "claude-haiku-5-5"  # 작업자는 하이쿠 (편집장 ①·②만 소넷)
MAX_TOOL_CALLS = 4  # 작업 1개당 도구 호출 상한 (결정 3)
LLM_ATTEMPTS = 2  # 최초 1회 + 재시도 1회 (결정 11)
LLM_TIMEOUT = 90  # 요청 1번 제한(초). 작업자 1명이 멈추면 검수·PDF 까지 못 간다 (결정 15)
SDK_RETRIES = 1  # SDK 안쪽 재시도
# HTTP 200 이어도 정상 완료가 아닌 응답 (결정 16)
BAD_STOPS = {
    "refusal": "거절",
    "max_tokens": "잘림 (max_tokens)",
    "model_context_window_exceeded": "잘림 (입력 한도)",
}

# 작업자 LLM 에 보이는 도구 입력. context 는 코드가 붙이므로 여기에 없다
TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "search_news",
        "description": (
            "실적 발표일 전후 1주일 뉴스에서 검색어와 가장 관련 높은 기사 1건을 찾아 본문까지 돌려준다. "
            "검색 기간은 자동으로 정해진다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "기업명을 넣은 2~3단어 검색어"}
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_disclosure",
        "description": (
            "공시 원문에서 focus 와 관련된 구간을 발췌해 돌려준다 (최대 약 5,000자). "
            "접수번호는 프롬프트의 공시 목록·정기보고서 접수번호에 있는 것만 쓴다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "rcept_no": {"type": "string", "description": "공시 접수번호 14자리"},
                "focus": {
                    "type": "string",
                    "description": "원문에서 찾을 내용 (예: 부문별 매출 영업이익)",
                },
            },
            "required": ["rcept_no", "focus"],
        },
    },
]

SYSTEM_PROMPT = """당신은 기업 분석 리포트의 리서치 작업자입니다.
편집장이 맡긴 작업 1개에 답할 자료를 도구로 모읍니다. 답을 정리하거나 요약할 필요는 없습니다.
도구가 돌려준 원문이 그대로 편집장에게 전달됩니다.

도구 사용 규칙:
- search_news: 검색어는 기업명을 넣어 2~3단어로 씁니다. 날짜·기간은 넣지 않습니다.
- read_disclosure: 접수번호는 아래 공시 목록과 정기보고서 접수번호에 있는 것만 씁니다.
  focus 에는 원문에서 찾을 내용을 짧게 씁니다.
- 도구는 한 번에 1개만 부릅니다. 결과를 읽고 나서 다음 도구를 정하세요. 작업 1개당 최대 4번입니다.
- 결과가 질문에 답하지 않거나 이미 쓴 자료면, 같은 입력을 되풀이하지 말고 검색어·공시·focus 를 바꾸세요.
- 재시도 작업이면 실패 사유를 보고 이전과 다른 검색어·공시·focus 를 씁니다.
- 체크리스트 항목이 "이상 신호 원인"인 작업:
  - search_news 부터 씁니다. 단서에 분기보고서가 적혀 있어도 뉴스가 먼저입니다. (공시에는 수치는 있어도 원인 설명이 드뭅니다)
  - read_disclosure 는 검색어를 바꿔 2번 검색하고도 원인이 모자랄 때만 씁니다.
  - 수치·증감만 있고 "왜"가 없는 자료는 완료 기준의 출처로 세지 않습니다.
  (투자 포인트·리스크 작업은 뉴스와 공시 중 맞는 것부터 쓰면 됩니다)
- 작업의 완료 기준을 채울 자료를 모았으면 도구를 더 부르지 말고 "완료"라고만 답하세요."""

# 도구 실행 함수: search_news(query, context) / read_disclosure(rcept_no, focus)
Tools = dict[str, Callable[..., ToolResult]]


class WorkerState(BaseModel):
    """작업자 서브그래프 상태 (작업자 1명 안에서만 씀). task·context 는 읽기만 한다."""

    task: Task
    context: ReportContext
    messages: Annotated[list[AnyMessage], add_messages] = Field(
        default_factory=list
    )  # LLM 응답·도구 결과
    tool_results: Annotated[list[ToolResult], operator.add] = Field(default_factory=list)
    tool_calls: int = 0  # 실행한 도구 호출 수 (상한 판정용)
    status: Literal["done", "error"] = "done"
    error: str | None = None


# ---------------------------------------------------------------------------
# 프롬프트 (코드, LLM 없음)
# ---------------------------------------------------------------------------


def build_worker_prompt(task: Task, context: ReportContext) -> str:
    """작업자에게 보여 줄 내용: 작업 · 기업명 · 공시 목록 · 정기보고서 접수번호 (D0 는 넣지 않음, 결정 4)."""
    lines = [
        "[작업]",
        f"- 작업 id: {task.id}",
        f"- 채울 장 · 체크리스트 항목: {task.section}장 · {task.item}",
        f"- 질문: {task.question}",
        f"- 단서: {task.clue}",
        f"- 완료 기준: {task.done_criteria}",
    ]
    if task.retry_of:  # 재시도면 이전 실패 사유를 보여 줘 다른 방법을 쓰게 한다
        lines += [
            f"- 재시도: 이전 작업 {task.retry_of}",
            f"- 이전 실패 사유: {task.feedback or ''}",
        ]

    name = context.company.name or context.company.ticker
    lines += ["", "[기업]", f"- {name} ({context.company.ticker})"]

    lines += ["", "[공시 목록] 접수번호 | 접수일 | 분류 | 공시명"]
    disc = context.disclosure
    if disc.data is None or not disc.data.items:
        reason = disc.error or disc.status
        lines.append(f"- 공시 목록 없음 ({reason})")
    else:
        lines += [
            f"- {d.rcept_no} | {d.rcept_dt.isoformat()} | {d.category} | {d.report_nm}"
            for d in disc.data.items
        ]

    lines += ["", "[정기보고서 접수번호] (공시 목록에 없을 수 있어 따로 적음)"]
    lines += _periodic_report_lines(context) or ["- 정기보고서 접수번호 없음"]
    return "\n".join(lines)


def _periodic_report_lines(context: ReportContext) -> list[str]:
    """financial.latest(2장 기준 분기)·annual(사업보고서)의 접수번호를 찾는다."""
    fin = context.financial.data
    if fin is None:
        return []
    out = []
    for label, period in (("기준 분기 보고서", fin.latest), ("사업보고서", fin.annual)):
        for r in fin.reports:
            if r.bsns_year == period.bsns_year and r.reprt_code == period.reprt_code:
                out.append(f"- {label} ({period.bsns_year}년 {period.quarter}분기): {r.rcept_no}")
                break
    return out


# ---------------------------------------------------------------------------
# 서브그래프
# ---------------------------------------------------------------------------


def make_worker_llm():
    """도구 2개를 붙인 Haiku 5.5. 호출할 때 만든다 (import 시 키 불필요)."""
    from langchain_anthropic import ChatAnthropic  # 운영에서만 필요 → 지연 import

    llm = ChatAnthropic(
        model=MODEL,
        max_tokens=4000,
        timeout=LLM_TIMEOUT,
        max_retries=SDK_RETRIES,
        # fallbacks 는 넣지 않는다: Haiku 5.5 는 서버 측 fallback 이 없다 → 거절은 agent 가 처리
    )
    # 도구를 강제하지 않는다 (auto). 다 모았으면 안 부르고 끝낼 수 있어야 한다
    # 한 번에 1개: 없으면 결과를 보기 전에 2~4개를 다 골라 버린다 (결정 17)
    return llm.bind_tools(TOOL_SPECS, parallel_tool_calls=False)


def default_tools() -> Tools:
    return {"search_news": search_news, "read_disclosure": read_disclosure}


def build_worker_graph(*, llm=None, tools: Tools | None = None):
    """작업자 서브그래프: agent ↔ tools. llm·tools 는 테스트 주입용."""
    llm = llm or make_worker_llm()
    tools = tools or default_tools()

    def agent(state: WorkerState) -> dict:
        """Haiku 호출. 응답을 대화에 붙인다. 2번 실패하거나 거절·잘림이면 error."""
        prompt = [
            SystemMessage(SYSTEM_PROMPT),
            HumanMessage(build_worker_prompt(state.task, state.context)),
            *state.messages,
        ]
        for attempt in range(1, LLM_ATTEMPTS + 1):
            try:
                reply = llm.invoke(prompt)
            except Exception as e:  # noqa: BLE001 — 어떤 실패든 작업자를 멈추지 않는다
                # 예외 메시지에 요청 내용·헤더가 섞일 수 있어 종류만 남긴다
                logger.warning(
                    "작업자 %s LLM 호출 실패 (%d/%d): %s",
                    state.task.id,
                    attempt,
                    LLM_ATTEMPTS,
                    type(e).__name__,
                )
                last = type(e).__name__
                continue
            # 거절·잘림은 예외 없이 온다. 도구 요청이 붙어 있어도 불완전하므로 실행하지 않는다
            stop = reply.response_metadata.get("stop_reason")
            if stop in BAD_STOPS:
                logger.warning("작업자 %s LLM 응답 %s", state.task.id, stop)
                return {"status": "error", "error": f"작업자 LLM 응답 {BAD_STOPS[stop]}"}
            return {"messages": [reply]}
        return {"status": "error", "error": f"작업자 LLM 호출 실패: {last}"}

    def run_tools(state: WorkerState) -> dict:
        """마지막 응답의 도구 요청을 모두 실행한다 (개수 판정은 엣지에서 이미 끝남)."""
        calls = _tool_calls(state)
        results: list[ToolResult] = []
        tool_msgs: list[ToolMessage] = []
        for call in calls:
            result, content = _execute(call, tools, state.context)
            if result is not None:
                results.append(result)
            # Claude 는 모든 도구 요청에 결과 메시지가 있어야 다음 호출을 받는다
            tool_msgs.append(ToolMessage(content=content, tool_call_id=call["id"]))
        return {
            "messages": tool_msgs,
            "tool_results": results,
            "tool_calls": state.tool_calls + len(calls),
        }

    g = StateGraph(WorkerState)
    g.add_node("agent", agent)
    g.add_node("tools", run_tools)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", route_after_agent, ["tools", END])
    g.add_conditional_edges("tools", route_after_tools, ["agent", END])
    return g.compile()


def route_after_agent(state: WorkerState) -> str:
    """agent 다음: 도구 요청이 있고 남은 횟수 안이면 tools, 아니면 끝."""
    if state.status == "error":
        return END
    calls = _tool_calls(state)
    if not calls:  # 도구를 더 안 부름 → 끝
        return END
    # 한 응답의 도구 요청이 남은 횟수보다 많으면 하나도 실행하지 않고 끝 (결정 13)
    if len(calls) > MAX_TOOL_CALLS - state.tool_calls:
        logger.info(
            "작업자 %s: 도구 요청 %d개가 남은 횟수 %d를 넘어 실행하지 않고 끝",
            state.task.id,
            len(calls),
            MAX_TOOL_CALLS - state.tool_calls,
        )
        return END
    return "tools"


def route_after_tools(state: WorkerState) -> str:
    """tools 다음: 4회를 다 썼으면 끝 (LLM 을 더 부르지 않음), 아니면 agent 로."""
    return END if state.tool_calls >= MAX_TOOL_CALLS else "agent"


def _tool_calls(state: WorkerState) -> list[dict]:
    """마지막 메시지가 LLM 응답이면 그 도구 요청 목록."""
    if not state.messages:
        return []
    last = state.messages[-1]
    return list(last.tool_calls) if isinstance(last, AIMessage) else []


def _execute(call: dict, tools: Tools, context: ReportContext) -> tuple[ToolResult | None, str]:
    """도구 1개 실행 → (결과 원문, LLM 에 돌려줄 내용). 이상한 요청도 예외 없이 처리한다."""
    name, args = call.get("name"), call.get("args") or {}
    try:
        if name == "search_news":
            result = tools["search_news"](args["query"], context)  # context 는 코드가 붙인다
        elif name == "read_disclosure":
            result = tools["read_disclosure"](args["rcept_no"], args["focus"])
        else:
            return None, f"알 수 없는 도구: {name}"
    except KeyError as e:  # 필수 입력이 빠진 요청
        return None, f"도구 입력 누락: {e}"
    except Exception as e:  # noqa: BLE001 — 도구는 예외를 안 던지지만 혹시 몰라 막는다
        return None, f"도구 실행 실패: {type(e).__name__}"
    return result, result.model_dump_json()


# ---------------------------------------------------------------------------
# 진입점
# ---------------------------------------------------------------------------


def run_worker(task: Task, context: ReportContext, *, graph=None) -> WorkerResult:
    """작업자 서브그래프를 한 번 돌려 WorkerResult 로 바꾼다. 예외를 던지지 않는다.

    WorkerState(작업 중 메모장) → WorkerResult(종착 결과): task·status·tool_results·error 만 옮긴다.
    """
    try:
        graph = graph or build_worker_graph()
        out = graph.invoke({"task": task, "context": context})
        # 그래프 출력(dict)에는 노드가 한 번도 안 쓴 칸(status·error 기본값 등)이 빠져 있다
        # → WorkerState 로 다시 검증해 기본값을 채운다
        final = WorkerState.model_validate(out)
    except Exception as e:  # noqa: BLE001 — 그래프 자체가 깨져도 다른 작업자는 계속 간다
        logger.warning("작업자 %s 실행 실패: %s", task.id, type(e).__name__)
        return WorkerResult(
            task=task, status="error", error=f"작업자 실행 실패: {type(e).__name__}"
        )
    return WorkerResult(
        task=final.task,
        status=final.status,
        tool_results=final.tool_results,
        error=final.error,
    )
