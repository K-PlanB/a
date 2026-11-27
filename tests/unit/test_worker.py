"""작업자 에이전트·메인 그래프 단위 테스트 (function_spec/작업자.md). 가짜 LLM·도구 주입, 네트워크 없음."""

import logging
from datetime import date, datetime

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from src.editor2 import ReviewResult
from src.research_graph import build_research_graph
from src.schemas import (
    CompanyId,
    Disclosure,
    DisclosureExcerpt,
    DisclosureList,
    EditorResult,
    FinancialData,
    FinancialReport,
    NewsSearchResult,
    ReportContext,
    ReportPeriod,
    ResearchState,
    SourceResult,
    Task,
    WorkerResult,
)
from src.worker import build_worker_graph, build_worker_prompt, run_worker

NOW = datetime(2026, 11, 18, 9, 0)
Q3 = ReportPeriod(bsns_year=2026, reprt_code="11014", quarter=3)
FY = ReportPeriod(bsns_year=2025, reprt_code="11011", quarter=4)
RNO_Q3 = "20261116001482"
RNO_FY = "20260310000001"


def make_context(*, disclosure_ok=True, financial_ok=True):
    disc_items = [
        Disclosure(
            rcept_no=RNO_Q3,
            rcept_dt=date(2026, 11, 16),
            report_nm="분기보고서 (2026.09)",
            flr_nm="삼성전자",
            category="정기공시",
            remarks="",
            is_correction=False,
            url="https://dart.fss.or.kr",
        ),
        Disclosure(
            rcept_no="20261008000111",
            rcept_dt=date(2026, 10, 8),
            report_nm="연결재무제표기준영업(잠정)실적(공정공시)",
            flr_nm="삼성전자",
            category="기타",
            remarks="유",
            is_correction=False,
            url="https://dart.fss.or.kr",
        ),
    ]
    disclosure = SourceResult(
        data=DisclosureList(
            bgn_de=date(2026, 8, 21), end_de=date(2026, 11, 18), total_count=2, items=disc_items
        )
        if disclosure_ok
        else None,
        source="DART",
        collected_at=NOW,
        status="success" if disclosure_ok else "error",
        error=None if disclosure_ok else "DART 조회 실패",
    )
    fin = FinancialData(
        latest=Q3,
        quarters=[Q3],
        annual=FY,
        reports=[
            FinancialReport(
                bsns_year=2025,
                reprt_code="11011",
                quarter=4,
                fs_div="CFS",
                rcept_no=RNO_FY,
                rows=[],
            ),
            FinancialReport(
                bsns_year=2026,
                reprt_code="11014",
                quarter=3,
                fs_div="CFS",
                rcept_no=RNO_Q3,
                rows=[],
            ),
        ],
    )
    financial = SourceResult(
        data=fin if financial_ok else None,
        source="DART",
        collected_at=NOW,
        status="success" if financial_ok else "error",
    )
    return ReportContext(
        company=CompanyId(ticker="005930", corp_code="00126380", name="삼성전자"),
        as_of=date(2026, 11, 18),
        market=SourceResult(source="KRX", collected_at=NOW, status="error", error="생략"),
        disclosure=disclosure,
        financial=financial,
        earnings_date=date(2026, 10, 8),
    )


TASK = Task(
    id="r1-t1",
    question="3분기 영업이익 급증 원인은?",
    item="이상 신호 원인",
    clue="3분기 잠정실적 영업이익 증가",
    done_criteria="원인을 설명하는 근거 1건",
)


# ── 가짜 LLM · 도구 ─────────────────────────────────────────────────────────


def call(name, n=1, **args):
    return {"name": name, "args": args, "id": f"call_{name}_{n}", "type": "tool_call"}


def tool_msg(*calls):
    return AIMessage(content="", tool_calls=list(calls))


DONE = AIMessage(content="완료")


class FakeLLM:
    """응답(AIMessage 또는 예외)을 차례로 돌려주고, 받은 메시지 목록을 기록한다."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def invoke(self, messages):
        self.calls.append(list(messages))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def news(query="q", status="success"):
    return NewsSearchResult(query=query, status=status)


def excerpt(rcept_no=RNO_Q3, focus="f"):
    return DisclosureExcerpt(rcept_no=rcept_no, focus=focus, status="success", text="발췌")


class FakeTools(dict):
    """search_news(query, context) / read_disclosure(rcept_no, focus) 가짜. 인자 기록."""

    def __init__(self, news_status="success"):
        self.log = []
        super().__init__(
            search_news=lambda q, ctx: (self.log.append(("news", q, ctx)), news(q, news_status))[1],
            read_disclosure=lambda r, f: (self.log.append(("disc", r, f)), excerpt(r, f))[1],
        )


def run(*responses, tools=None, task=TASK, ctx=None):
    llm = FakeLLM(*responses)
    tools = tools if tools is not None else FakeTools()
    graph = build_worker_graph(llm=llm, tools=tools)
    r = run_worker(task, ctx or make_context(), graph=graph)
    return r, llm, tools


# ── 프롬프트 ───────────────────────────────────────────────────────────────


@pytest.mark.spec("프롬프트: Task·기업명·공시 목록(한 줄 한 건)·정기보고서 접수번호가 들어감")
def test_prompt_contents():
    p = build_worker_prompt(TASK, make_context())
    for s in (TASK.id, TASK.question, TASK.clue, TASK.done_criteria, "3장", "삼성전자"):
        assert s in p
    assert f"{RNO_Q3} | 2026-11-16 | 정기공시 | 분기보고서 (2026.09)" in p
    assert "20261008000111 | 2026-10-08 | 기타 | 연결재무제표기준영업(잠정)실적(공정공시)" in p
    assert f"기준 분기 보고서 (2026년 3분기): {RNO_Q3}" in p
    assert f"사업보고서 (2025년 4분기): {RNO_FY}" in p


@pytest.mark.spec("프롬프트: D0 는 안 들어감")
def test_prompt_no_d0():
    p = build_worker_prompt(TASK, make_context())
    assert "D0" not in p and "실적 발표일" not in p
    # D0(10/8)는 공시 목록의 잠정실적 접수일로만 나온다 (D0 로서 따로 적지 않음)
    assert p.count("2026-10-08") == 1


@pytest.mark.spec("프롬프트: 재시도면 feedback 이 들어감")
def test_prompt_retry_feedback():
    t = TASK.model_copy(update={"id": "r2-t1", "retry_of": "r1-t1", "feedback": "기간 밖 기사뿐"})
    p = build_worker_prompt(t, make_context())
    assert "r1-t1" in p and "기간 밖 기사뿐" in p
    assert "재시도" not in build_worker_prompt(TASK, make_context())


@pytest.mark.spec("프롬프트: 공시 수집 실패면 '공시 목록 없음'")
def test_prompt_no_disclosures():
    p = build_worker_prompt(TASK, make_context(disclosure_ok=False, financial_ok=False))
    assert "공시 목록 없음 (DART 조회 실패)" in p
    assert "정기보고서 접수번호 없음" in p


# ── 도구 실행 ──────────────────────────────────────────────────────────────


@pytest.mark.spec("도구 실행: search_news(query) 에 context 를 코드가 붙여 실행")
def test_search_news_gets_context():
    ctx = make_context()
    _, _, tools = run(tool_msg(call("search_news", query="삼성전자 영업이익 급증")), DONE, ctx=ctx)
    kind, q, passed_ctx = tools.log[0]
    assert (kind, q) == ("news", "삼성전자 영업이익 급증")
    assert passed_ctx == ctx


@pytest.mark.spec("도구 실행: read_disclosure(rcept_no, focus) 실행")
def test_read_disclosure_called():
    r, _, tools = run(tool_msg(call("read_disclosure", rcept_no=RNO_Q3, focus="부문별 매출")), DONE)
    assert tools.log == [("disc", RNO_Q3, "부문별 매출")]
    assert r.tool_results[0].rcept_no == RNO_Q3


@pytest.mark.spec("도구 결과가 다음 agent 호출의 대화에 붙음")
def test_tool_result_in_next_call():
    _, llm, _ = run(tool_msg(call("search_news", query="삼성전자 실적")), DONE)
    second = llm.calls[1]
    assert isinstance(second[-1], ToolMessage)
    assert second[-1].tool_call_id == "call_search_news_1"
    assert '"query":"삼성전자 실적"' in second[-1].content
    assert isinstance(second[-2], AIMessage) and second[-2].tool_calls


# ── 출력 ───────────────────────────────────────────────────────────────────


@pytest.mark.spec("출력: 도구 결과 원문이 호출 순서대로 tool_results 에 들어감")
def test_tool_results_in_order():
    r, *_ = run(
        tool_msg(call("search_news", query="A")),
        tool_msg(call("read_disclosure", rcept_no=RNO_Q3, focus="B")),
        tool_msg(call("search_news", 2, query="C")),
        DONE,
    )
    assert r.status == "done"
    assert [type(x).__name__ for x in r.tool_results] == [
        "NewsSearchResult",
        "DisclosureExcerpt",
        "NewsSearchResult",
    ]
    assert [r.tool_results[0].query, r.tool_results[2].query] == ["A", "C"]


@pytest.mark.spec("출력: LLM 글은 담지 않음 (task·status·tool_results·error 만)")
def test_no_llm_text_in_result():
    r, *_ = run(AIMessage(content="HBM 때문입니다. 정리하면 …"))
    assert set(WorkerResult.model_fields) == {"task", "status", "tool_results", "error"}
    assert "HBM" not in r.model_dump_json()
    assert r.task == TASK


# ── 엣지 ───────────────────────────────────────────────────────────────────


@pytest.mark.spec("엣지: LLM 이 도구를 안 부르면 END")
def test_no_tool_call_ends():
    r, llm, tools = run(DONE)
    assert r.status == "done" and r.tool_results == []
    assert len(llm.calls) == 1 and tools.log == []


@pytest.mark.spec("엣지: 도구 4회 후 agent 로 안 돌아감")
def test_stops_after_four_calls():
    r, llm, tools = run(
        *[tool_msg(call("search_news", i, query=f"q{i}")) for i in range(1, 5)],
        DONE,  # 5번째 응답은 쓰이지 않아야 한다
    )
    assert len(r.tool_results) == 4
    assert len(llm.calls) == 4
    assert len(tools.log) == 4


@pytest.mark.spec("엣지: 한 응답의 도구 요청이 남은 횟수보다 많으면 하나도 실행하지 않고 END")
def test_over_limit_in_one_response():
    r, llm, tools = run(
        *[tool_msg(call("search_news", i, query=f"q{i}")) for i in range(1, 4)],  # 3회 사용
        tool_msg(
            call("search_news", 4, query="x"),
            call("read_disclosure", 5, rcept_no=RNO_Q3, focus="y"),
        ),
        DONE,
    )
    assert len(r.tool_results) == 3  # 4·5번째 요청은 실행 안 함
    assert len(tools.log) == 3
    assert len(llm.calls) == 4


@pytest.mark.spec("엣지: 한 응답의 도구 요청이 남은 횟수보다 많으면 하나도 실행하지 않고 END")
def test_five_calls_at_once():
    r, _, tools = run(
        tool_msg(*[call("search_news", i, query=f"q{i}") for i in range(1, 6)]),
        DONE,
    )
    assert r.status == "done" and r.tool_results == [] and tools.log == []


@pytest.mark.spec("엣지: 한 응답에 도구 여러 개(남은 횟수 안)면 모두 실행")
def test_multiple_calls_within_limit():
    r, *_ = run(
        tool_msg(
            call("search_news", query="a"), call("read_disclosure", rcept_no=RNO_Q3, focus="b")
        ),
        DONE,
    )
    assert len(r.tool_results) == 2


# ── 실패 처리 ──────────────────────────────────────────────────────────────


@pytest.mark.spec("LLM 1회 실패 후 성공 → 정상")
def test_llm_retry_then_success():
    r, llm, _ = run(RuntimeError("boom"), tool_msg(call("search_news", query="a")), DONE)
    assert r.status == "done"
    assert len(r.tool_results) == 1
    assert len(llm.calls) == 3


@pytest.mark.spec("LLM 2회 실패 → error, 예외 없음, 그 전 도구 결과는 남음")
def test_llm_two_failures_keeps_results(caplog):
    with caplog.at_level(logging.WARNING):
        r, *_ = run(
            tool_msg(call("search_news", query="a")),
            RuntimeError("boom1"),
            RuntimeError("boom2"),
        )
    assert r.status == "error"
    assert "LLM 호출 실패" in r.error
    assert len(r.tool_results) == 1  # 실패 전 도구 결과
    assert "boom" not in caplog.text  # 예외 메시지 대신 종류만


@pytest.mark.spec("도구가 error 를 돌려줘도 작업자는 계속 진행하고 결과에 그대로 담음")
def test_tool_error_kept():
    r, llm, _ = run(
        tool_msg(call("search_news", query="a")),
        tool_msg(call("read_disclosure", rcept_no=RNO_Q3, focus="b")),
        DONE,
        tools=FakeTools(news_status="error"),
    )
    assert r.status == "done"
    assert r.tool_results[0].status == "error"
    assert len(r.tool_results) == 2 and len(llm.calls) == 3


@pytest.mark.spec("예외를 밖으로 던지지 않는다")
def test_bad_tool_requests_no_exception():
    r, llm, _ = run(
        tool_msg(call("unknown_tool", x=1), call("search_news", 2)),  # 모르는 도구 + 입력 누락
        DONE,
    )
    assert r.status == "done" and r.tool_results == []
    msgs = [m.content for m in llm.calls[1] if isinstance(m, ToolMessage)]
    assert any("알 수 없는 도구" in m for m in msgs) and any("입력 누락" in m for m in msgs)


@pytest.mark.spec("예외를 밖으로 던지지 않는다")
def test_run_worker_graph_crash():
    class Broken:
        def invoke(self, _):
            raise RuntimeError("crash")

    r = run_worker(TASK, make_context(), graph=Broken())
    assert r.status == "error" and r.task == TASK


# ── 메인 그래프 ────────────────────────────────────────────────────────────


def tasks(n):
    return [TASK.model_copy(update={"id": f"r1-t{i}"}) for i in range(1, n + 1)]


def graph_run(editor_result, worker=None):
    """1라운드만: 에디터 ①은 round 0 에서만 작업을 내고, 가짜 에디터 ②는 받은 results 를 기록한다."""
    seen = []
    reviewed = {"results": []}

    def fake_worker(task, context):
        seen.append((task.id, context))
        if worker:
            return worker(task, context)
        return WorkerResult(task=task, status="done", tool_results=[news(task.id)])

    def fake_editor(state):
        return editor_result if state.round == 0 else EditorResult(sufficient=False)

    def fake_reviewer(state):
        reviewed["results"] = list(state.results)  # 작업자 결과가 모두 모인 상태로 검수에 들어옴
        return ReviewResult()

    g = build_research_graph(
        editor=fake_editor, worker=fake_worker, reviewer=fake_reviewer, writer=lambda st: None
    )
    ctx = make_context()
    out = g.invoke(ResearchState(context=ctx))
    out["results"] = reviewed[
        "results"
    ]  # 검수 뒤에는 ③이 results 를 비우므로 검수 때 본 값으로 확인
    return out, seen, ctx


@pytest.mark.spec("메인 그래프: 작업 3개 → 작업자 3번 실행, results 3개")
def test_graph_three_tasks():
    out, seen, ctx = graph_run(EditorResult(sufficient=False, tasks=tasks(3)))
    assert sorted(t for t, _ in seen) == ["r1-t1", "r1-t2", "r1-t3"]
    assert all(c == ctx for _, c in seen)  # 상태의 context 가 그대로 넘어감
    assert sorted(r.task.id for r in out["results"]) == ["r1-t1", "r1-t2", "r1-t3"]
    assert out["round"] == 1  # 1라운드 뒤 에디터 ①이 작업 0개로 끝냄


@pytest.mark.spec("메인 그래프: 충분 또는 작업 0개 → 작업자 0번")
@pytest.mark.parametrize(
    "result",
    [EditorResult(sufficient=True, tasks=[]), EditorResult(sufficient=False, tasks=[])],
)
def test_graph_no_workers(result):
    out, seen, _ = graph_run(result)
    assert seen == [] and out["results"] == []


@pytest.mark.spec("메인 그래프: 작업자 하나가 error 여도 나머지 결과는 남음")
def test_graph_one_worker_error():
    def worker(task, context):
        if task.id == "r1-t2":
            return WorkerResult(task=task, status="error", error="LLM 실패")
        return WorkerResult(task=task, status="done", tool_results=[news(task.id)])

    out, *_ = graph_run(EditorResult(sufficient=False, tasks=tasks(3)), worker)
    by_id = {r.task.id: r for r in out["results"]}
    assert set(by_id) == {"r1-t1", "r1-t2", "r1-t3"}
    assert by_id["r1-t2"].status == "error"
    assert by_id["r1-t1"].status == by_id["r1-t3"].status == "done"


@pytest.mark.spec("메인 그래프: 작업 6개 → 작업자 6번 병렬 실행 (실제 작업자 서브그래프)")
def test_graph_with_real_subgraph():
    # 작업자마다 가짜 LLM 이 search_news 1번 → 완료
    def worker(task, context):
        llm = FakeLLM(tool_msg(call("search_news", query=task.id)), DONE)
        return run_worker(task, context, graph=build_worker_graph(llm=llm, tools=FakeTools()))

    out, *_ = graph_run(EditorResult(sufficient=False, tasks=tasks(6)), worker)
    assert len(out["results"]) == 6
    assert sorted(r.tool_results[0].query for r in out["results"]) == [
        f"r1-t{i}" for i in range(1, 7)
    ]


# ── 제한 시간 · 거절 · 잘림 (결정 15·16) ───────────────────────────────────


@pytest.mark.spec("LLM 제한 시간 90초·SDK 재시도 1회, Haiku 에 fallbacks 안 보냄 (결정 15)")
def test_worker_llm_settings(monkeypatch):
    from src.worker import make_worker_llm

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    llm = make_worker_llm().bound
    assert (llm.default_request_timeout, llm.max_retries) == (90, 1)
    assert "fallbacks" not in llm.model_kwargs and not llm.betas


@pytest.mark.spec("거절·잘림 → error + 사유, 그 응답의 도구는 실행 안 함 (결정 16)")
@pytest.mark.parametrize(
    ("stop", "word"),
    [("refusal", "거절"), ("max_tokens", "잘림"), ("model_context_window_exceeded", "잘림")],
)
def test_bad_stop_is_error(stop, word):
    bad = AIMessage(
        content="",
        tool_calls=[call("search_news", query="q")],
        response_metadata={"stop_reason": stop},
    )
    r, llm, tools = run(bad)
    assert r.status == "error" and word in r.error
    assert len(llm.calls) == 1 and tools.log == []


@pytest.mark.spec("거절·잘림이어도 그 전 도구 결과는 남김 (결정 16)")
def test_bad_stop_keeps_results():
    bad = AIMessage(content="", response_metadata={"stop_reason": "refusal"})
    r, _, _ = run(tool_msg(call("search_news", query="q")), bad)
    assert r.status == "error" and len(r.tool_results) == 1


@pytest.mark.spec("도구는 한 번에 1개: API 설정과 프롬프트 (결정 17)")
def test_one_tool_at_a_time(monkeypatch):
    from src.worker import SYSTEM_PROMPT, make_worker_llm

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    choice = make_worker_llm().kwargs["tool_choice"]
    assert choice == {"type": "auto", "disable_parallel_tool_use": True}  # 강제 호출은 아님
    assert "한 번에 1개만" in SYSTEM_PROMPT and "결과를 읽고 나서" in SYSTEM_PROMPT
    assert "한 번에 여러 도구를 요청하면" not in SYSTEM_PROMPT


@pytest.mark.spec("원인 작업은 뉴스 먼저, 4장 작업에는 적용 안 함 (결정 18)")
def test_news_first_for_cause():
    from src.worker import SYSTEM_PROMPT

    assert '"이상 신호 원인"인 작업' in SYSTEM_PROMPT and "뉴스가 먼저" in SYSTEM_PROMPT
    assert "2번 검색하고도 원인이 모자랄 때만" in SYSTEM_PROMPT
    assert "출처로 세지 않습니다" in SYSTEM_PROMPT
    assert "투자 포인트·리스크 작업은 뉴스와 공시 중" in SYSTEM_PROMPT
