"""평가 하네스 부품 검사 (LLM·외부 API 없이): 기록기·저장본·채점기·실행 조건."""

import json
from types import SimpleNamespace

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import HumanMessage, SystemMessage

from evals import trace
from evals.graders import cost, editor1, writing
from evals.replay import ToolCache
from evals.runmeta import comparable, runmeta
from src import editor2, worker


# ── 기록기 ──────────────────────────────────────────────────────────────
def test_기록기는_시스템_프롬프트로_단계를_알아낸다():
    llm = FakeListChatModel(responses=["ok"] * 5)
    with trace.recording() as rec:
        llm.invoke([SystemMessage(worker.SYSTEM_PROMPT), HumanMessage("x")])
        llm.invoke([SystemMessage(editor2.SYSTEM_PROMPT), HumanMessage("x")])
        llm.invoke([HumanMessage("시스템 프롬프트 없음")])
    assert [e["stage"] for e in rec.events] == ["작업자", "에디터2", "기타"]


def test_병렬_호출도_같은_기록기에_모인다():
    llm = FakeListChatModel(responses=["ok"] * 4)
    with trace.recording() as rec:
        llm.batch([[SystemMessage(worker.SYSTEM_PROMPT), HumanMessage(str(i))] for i in range(4)])
    assert len(rec.events) == 4


def test_기록_블록_밖의_호출은_남지_않는다():
    llm = FakeListChatModel(responses=["ok"] * 2)
    with trace.recording() as rec:
        pass
    llm.invoke([HumanMessage("밖")])
    assert rec.events == []


def test_가격을_모르는_모델은_비용을_비운다():
    assert trace.cost_of("claude-sonnet-5-5", 1_000_000, 0) == 2.0
    assert trace.cost_of("claude-haiku-5-5", 1000, 1000) is None


# ── 도구 저장본 ─────────────────────────────────────────────────────────
def test_같은_요청은_저장본을_쓴다(tmp_path):
    calls = []

    def real(payload):
        calls.append(payload)
        return {"results": [payload["query"]]}

    cache = ToolCache(tmp_path)
    a = cache.json_call("tavily_search", real, {"query": "삼성전자", "topic": "news"})
    b = cache.json_call(
        "tavily_search", real, {"topic": "news", "query": "삼성전자"}
    )  # 키 순서만 다름
    assert a == b and len(calls) == 1
    assert (cache.hits, cache.misses) == (1, 1)


def test_실패한_요청은_저장하지_않는다(tmp_path):
    cache = ToolCache(tmp_path)

    def boom(payload):
        raise RuntimeError("432")

    for _ in range(2):
        try:
            cache.json_call("tavily_search", boom, {"query": "x"})
        except RuntimeError:
            pass
    assert cache.misses == 2 and not list(tmp_path.rglob("*.json"))


# ── 운영 채점 ───────────────────────────────────────────────────────────
def test_운영_채점은_가격_미설정_호출을_따로_센다():
    events = [
        {"stage": "에디터1", "model": "claude-sonnet-5-5", "sec": 10, "cost": 0.03, "ok": True},
        {"stage": "작업자", "model": "claude-haiku-5-5", "sec": 5, "cost": None, "ok": True},
        {"stage": "작업자", "sec": 2, "ok": False, "error": "Timeout"},
    ]
    s = cost.grade(events, {"wall_sec": 320, "rounds": 2, "restarted": False})
    assert s["cost_known"] == 0.03
    assert s["unpriced_calls"] == {"claude-haiku-5-5": 1}
    assert s["llm_errors"] == 1 and s["within_target"] is False


# ── 작성 채점 ───────────────────────────────────────────────────────────
def _state(templates, quote, summary_template="실적은 {매출액} 입니다"):
    line = lambda t: SimpleNamespace(template=t, text=t)
    return SimpleNamespace(
        sections=SimpleNamespace(
            news_summary=[line(t) for t in templates], investment_points=[], risks=[]
        ),
        summary=SimpleNamespace(
            performance=line(summary_template), trend=line("흐름"), issue=line("쟁점")
        ),
        evidence=[SimpleNamespace(claim="", quote=quote)],
    )


def test_근거에_있는_숫자는_출처_불명이_아니다():
    s = writing.direct_numbers(_state(["D램 가격이 10~15% 오를 전망"], "D램 가격이 10~15% 오를 것"))
    assert (s["total"], s["unsourced"]) == (1, 0)


def test_근거에_없는_숫자는_출처_불명이다():
    s = writing.direct_numbers(_state(["영업이익률 60% 예상"], "영업이익률이 크게 올랐다"))
    assert s["unsourced"] == 1


def test_0장에_직접_쓴_숫자는_위반이다():
    s = writing.direct_numbers(_state([], "", summary_template="매출 195조원 달성"))
    assert s["summary_violations"] == 1


class _FakeJudge:
    def __init__(self, supported):
        self.supported = supported

    def invoke(self, payload):
        return writing.JudgeOut(
            verdicts=[
                writing.LineVerdict(no=i + 1, reason="근거 있음" if s else "근거 없음", supported=s)
                for i, s in enumerate(self.supported)
            ]
        )


def test_심판_다수결로_근거_없는_문장을_센다(monkeypatch):
    st = _state(["문장1", "문장2"], "")
    monkeypatch.setattr(writing, "build_judge_input", lambda s, lines: "입력")
    r = writing.unsupported_lines(st, _FakeJudge([True, False]), repeat=3)
    assert (r["total"], r["unsupported"], r["flipping"]) == (2, 1, 0)
    assert r["items"][1]["reasons"] == ["근거 없음"]  # 근거 없음 표의 이유만 모은다


def test_심판은_이유를_먼저_쓰고_판정한다():
    # 출력 순서가 곧 생성 순서다 → reason 이 supported 보다 앞이어야 한다
    fields = list(writing.LineVerdict.model_json_schema()["properties"])
    assert fields.index("reason") < fields.index("supported")


# ── 심판 검사 함정 ──────────────────────────────────────────────────────
def _trap_state(lines, claims):
    return SimpleNamespace(
        sections=SimpleNamespace(
            news_summary=[SimpleNamespace(text=t, template=t) for t in lines],
            investment_points=[],
            risks=[],
        ),
        evidence=[SimpleNamespace(claim=c) for c in claims],
    )


def test_숫자_바꾸기_함정은_단위가_붙은_숫자만_바꾼다():
    from evals.audit_judge import make_traps

    st = _trap_state(["2026년 3분기 매출은 3.47조원으로 증가했다."], ["근거"])
    kind, text, expected = make_traps(st, None)[0]
    assert kind == "숫자 바꾸기" and expected is False
    assert "2026년 3분기" in text and "3.47조원" not in text and "4.75조원" in text


def test_함정마다_정답이_정해져_있다():
    from evals.audit_judge import make_traps

    donor = _trap_state([], ["다른 회사 근거"])
    traps = make_traps(_trap_state(["매출 100억원 기록"], ["근거A", "근거B"]), donor)
    assert [(k, e) for k, _, e in traps] == [
        ("숫자 바꾸기", False),
        ("없는 원인", False),
        ("다른 회사", False),
        ("근거 그대로", True),
        ("근거 그대로", True),
    ]


# ── 에디터 ① 채점 ───────────────────────────────────────────────────────
def test_에디터1_함정은_근거만_다른_기업_것으로_바꾼다():
    mk = lambda name, ev: SimpleNamespace(
        context=SimpleNamespace(company=SimpleNamespace(name=name)),
        evidence=ev,
        model_copy=lambda update: SimpleNamespace(
            context=SimpleNamespace(company=SimpleNamespace(name=name)), **update
        ),
    )
    a, b = ("A_r1", mk("삼성전자", ["삼성 근거"])), ("B_r1", mk("NAVER", ["네이버 근거"]))
    _, trapped = editor1.make_trap(a, [a, b])
    assert trapped.evidence == ["네이버 근거"] and trapped.context.company.name == "삼성전자"
    assert editor1.make_trap(a, [a]) is None  # 다른 기업이 없으면 함정을 못 만든다


# ── 실행 조건 ───────────────────────────────────────────────────────────
def test_프롬프트가_바뀌면_비교_불가로_알린다():
    a = runmeta()
    b = json.loads(json.dumps(a))
    assert comparable(a, b) == []
    b["prompts"]["에디터2"] = "다른값"
    assert comparable(a, b) == ["에디터2 프롬프트"]


# ── 심판 입력의 칸 값 ───────────────────────────────────────────────────
def test_칸_값에_단위를_두_번_붙이지_않는다():
    card = SimpleNamespace(text="3.47조원", unit="억원")  # 2장 카드: 글자에 단위가 이미 있음
    table = SimpleNamespace(text="28,856", unit="억원")  # 5장 표: 숫자만
    rate = SimpleNamespace(text="13.00", unit="%")
    assert writing.cell_value(card) == "3.47조원"
    assert writing.cell_value(table) == "28,856억원"
    assert writing.cell_value(rate) == "13.00%"


# ── 판정기 재료 저장 ────────────────────────────────────────────────────
def test_리포트_실행이_에디터2_입력을_작업자_결과째_저장한다(tmp_path, monkeypatch):
    from evals import pipeline

    monkeypatch.setattr(pipeline, "EDITOR1", tmp_path / "editor1")
    monkeypatch.setattr(pipeline, "EDITOR2", tmp_path / "editor2")
    monkeypatch.setattr(pipeline, "needs_research", lambda ctx: True)
    monkeypatch.setattr(pipeline, "build_number_sections", lambda ctx: None)
    monkeypatch.setattr(pipeline, "editor_plan", lambda s: "에디터1 결과")
    monkeypatch.setattr(pipeline, "review", lambda s: "에디터2 결과")
    # 가짜 컨텍스트를 검증하지 않게 상태 모델도 바꿔 끼운다
    monkeypatch.setattr(
        pipeline,
        "ResearchState",
        type("FakeModel", (SimpleNamespace,), {"model_validate": staticmethod(lambda x: x)}),
    )

    class Stop(Exception):
        """그래프의 남은 단계(작성 등)는 이 테스트 범위 밖이라 여기서 멈춘다."""

    class FakeState:
        round = 1

        def __init__(self, results):
            self.results = results

        def model_copy(self, update):
            return FakeState(update["results"])

        def model_dump_json(self):
            return json.dumps({"results": self.results}, ensure_ascii=False)

    seen = {}

    def fake_build(*, editor, worker, reviewer):
        class FakeGraph:
            def invoke(self, state):
                # 그래프가 에디터 ①·②를 한 번씩 부른 것처럼 흉내 낸다
                seen["editor"] = editor(FakeState(["작업자 결과"]))
                seen["reviewer"] = reviewer(FakeState(["작업자 결과"]))
                raise Stop

        return FakeGraph()

    monkeypatch.setattr(pipeline, "build_research_graph", fake_build)
    ctx = SimpleNamespace(company=SimpleNamespace(name="테스트"))
    try:
        pipeline.run_report(ctx, tmp_path / "out", cache=SimpleNamespace(worker=None))
    except Stop:
        pass

    assert seen == {"editor": "에디터1 결과", "reviewer": "에디터2 결과"}
    e1 = json.loads((tmp_path / "editor1" / "테스트_r1.json").read_text("utf-8"))
    e2 = json.loads((tmp_path / "editor2" / "테스트_r1.json").read_text("utf-8"))
    assert e1["results"] == []  # 에디터 ① 재료에는 작업자 결과를 남기지 않는다
    assert e2["results"] == ["작업자 결과"]  # 에디터 ② 재료는 검수 대상이라 남긴다


def test_심판_프롬프트가_바뀌면_비교_불가로_알린다():
    a = runmeta()
    b = json.loads(json.dumps(a))
    b["grading"]["작성 심판 프롬프트"] = "다른값"
    assert comparable(a, b) == ["작성 심판 프롬프트"]
    del b["grading"]  # 심판 기록이 없는 예전 성적표
    assert "작성 심판 프롬프트" in comparable(a, b)


def test_리포트_실행_전에_그_기업의_예전_재료만_지운다(tmp_path, monkeypatch):
    from evals import pipeline

    e1, e2 = tmp_path / "editor1", tmp_path / "editor2"
    for folder, files in (
        (e1, ["NAVER_r0.json", "NAVER_r2.json", "SK하이닉스_r0.json"]),
        (e2, ["NAVER_r0.json", "삼성전자_run1.json"]),
    ):
        folder.mkdir()
        for f in files:
            (folder / f).write_text("{}")
    monkeypatch.setattr(pipeline, "EDITOR1", e1)
    monkeypatch.setattr(pipeline, "EDITOR2", e2)
    pipeline.clear_inputs("NAVER")
    # NAVER 의 _r<숫자> 파일만 지운다. 다른 기업·다른 이름 모양은 그대로
    assert sorted(p.name for p in e1.iterdir()) == ["SK하이닉스_r0.json"]
    assert sorted(p.name for p in e2.iterdir()) == ["삼성전자_run1.json"]


# ── 다시 채점 ───────────────────────────────────────────────────────────
def test_rescore_는_리포트가_있는_가장_최근_실행을_고른다(tmp_path, monkeypatch):
    from evals import run

    monkeypatch.setattr(run, "RESULTS", tmp_path)
    (tmp_path / "20260101_000000" / "A").mkdir(parents=True)
    (tmp_path / "20260101_000000" / "A" / "state.json").write_text("{}")
    (tmp_path / "20260102_000000").mkdir()  # 성적표만 있고 리포트는 없는 실행
    assert run.rescore_dir(["--rescore"]).name == "20260101_000000"
    assert run.rescore_dir(["--rescore", str(tmp_path / "x")]) == tmp_path / "x"


def test_rescore_는_리포트가_없는_기업을_건너뛴다(tmp_path):
    from evals import run

    assert run.grade_saved(tmp_path / "없는기업") == {"skipped": "저장된 리포트 없음"}


def test_에디터1_함정_호출이_모두_실패하면_재료_부족이_아니라_실패로_알린다(monkeypatch):
    def failing_plan(state):
        return SimpleNamespace(judge_failed=True, checklist=[])

    a = (
        "A_r1",
        SimpleNamespace(
            round=1,
            evidence=["a"],
            context=SimpleNamespace(company=SimpleNamespace(name="A")),
            model_copy=lambda update: SimpleNamespace(**update),
        ),
    )
    b = (
        "B_r1",
        SimpleNamespace(
            round=1,
            evidence=["b"],
            context=SimpleNamespace(company=SimpleNamespace(name="B")),
            model_copy=lambda update: SimpleNamespace(**update),
        ),
    )
    monkeypatch.setattr(editor1, "load_cases", lambda: [a, b])
    s = editor1.grade(repeat=2, plan=failing_plan)
    assert s["failed_calls"] == {"consistency": 4, "trap": 4}
    assert any("모두 실패" in line for line in editor1.report(s))
