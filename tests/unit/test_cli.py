"""CLI 단위 테스트: 식별·수집을 가짜로, 리서치 그래프는 가짜 에디터·작업자·검수를 넣은 실제 그래프로 (네트워크 없음)."""

from datetime import date, datetime
from pathlib import Path

import pytest

from src import cli
from src.editor2 import ReviewResult
from src.research_graph import build_research_graph
from src.schemas import (
    CompanyId,
    EditorResult,
    Evidence,
    FailedTask,
    FinancialData,
    MissingReport,
    NewsArticle,
    NewsSearchResult,
    ReportContext,
    ReportPeriod,
    SectionLine,
    Sections,
    Source,
    SourceResult,
    Summary,
    SummaryLine,
    Task,
    WorkerResult,
)

NOW = datetime(2026, 11, 18, 9, 0)
SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
T1 = Task(
    id="r1-t1", question="영업이익 급증 원인은?", item="이상 신호 원인", clue="c", done_criteria="d"
)
T2 = Task(id="r1-t2", question="리스크는?", item="리스크", clue="c", done_criteria="d")
NEWS = NewsSearchResult(
    query="삼성전자 영업이익",
    status="success",
    article=NewsArticle(title="기사 제목", url="https://x", score=0.8, snippet="s"),
)


def _lines(texts):
    return [SectionLine(template=t, text=t) for t in texts]


SECTIONS = Sections(
    news_summary=_lines(f"뉴스 {i}" for i in range(1, 6)),
    investment_points=_lines(f"포인트 {i}" for i in range(1, 4)),
    risks=_lines(f"리스크 {i}" for i in range(1, 4)),
)

SUMMARY = Summary(
    performance=SummaryLine(template="실적 {s2.revenue}", text="실적 문장"),
    trend=SummaryLine(template="흐름 {s2.revenue}", text="흐름 문장"),
    issue=SummaryLine(template="쟁점 {s2.revenue}", text="쟁점 문장"),
)


def ctx(d0=date(2026, 10, 8)):
    def err(src):
        return SourceResult(source=src, collected_at=NOW, status="error", error="테스트")

    return ReportContext(
        company=SAMSUNG,
        as_of=date(2026, 11, 18),
        market=err("KRX"),
        disclosure=err("DART"),
        financial=err("DART"),
        earnings_date=d0,
    )


class Spy:
    """가짜 에디터·작업자·검수를 넣은 실제 그래프. calls 로 그래프를 만든 횟수를 센다."""

    def __init__(self):
        self.calls = 0
        self.tasks = [T1, T2]  # 1라운드 작업 (2라운드는 작업 0개 → 종료)
        self.worker_error = False
        self.sufficient = False
        self.every_round = False  # True 면 매 라운드 작업을 낸다 (라운드 상한으로 끝나는 경우)
        self.editor_rounds = []  # 에디터 ①이 불린 round 기록
        self.writer_calls = 0
        self.sections = SECTIONS  # None 이면 작성 실패
        self.summary = SUMMARY  # None 이면 0장 작성 실패
        self.summary_states = []

    def editor(self, st):
        self.editor_rounds.append(st.round)
        if self.sufficient:
            return EditorResult(sufficient=True)
        give = st.round == 0 or self.every_round
        return EditorResult(sufficient=False, tasks=self.tasks if give else [])

    def worker(self, t, c):
        if self.worker_error:
            return WorkerResult(task=t, status="error", error="작업자 LLM 호출 실패")
        return WorkerResult(task=t, status="done", tool_results=[NEWS])

    def reviewer(self, st):
        ev, fail = [], []
        for r in st.results:
            if r.task.item == "이상 신호 원인" and r.status == "done":
                ev.append(
                    Evidence(
                        task_id=r.task.id,
                        section=3,
                        item="이상 신호 원인",
                        claim="HBM 판매 증가",
                        quote="q",
                        source=Source(type="news", title="기사 제목", url="https://x"),
                    )
                )
            else:
                fail.append(
                    FailedTask(
                        task_id=r.task.id,
                        section=r.task.section,
                        item=r.task.item,
                        question=r.task.question,
                        reason="뉴스 '삼성전자 영업이익': 질문과 무관",
                    )
                )
        return ReviewResult(evidence=ev, failed=fail)

    def writer(self, st):
        self.writer_calls += 1
        return self.sections

    def summarizer(self, st):
        self.summary_states.append(st)
        return self.summary if st.sections is not None else None

    def build(self):
        self.calls += 1
        return build_research_graph(
            editor=self.editor,
            worker=self.worker,
            reviewer=self.reviewer,
            writer=self.writer,
            summarizer=self.summarizer,
        )


@pytest.fixture
def patched(monkeypatch):
    """resolve·수집은 가짜, 그래프는 Spy 가 만든 실제 그래프."""
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(cli, "resolve_company", lambda name: SAMSUNG)
    state = {"ctx": ctx()}
    monkeypatch.setattr(cli, "build_report_context", lambda company: state["ctx"])
    spy = Spy()
    monkeypatch.setattr(cli, "build_research_graph", spy.build)
    # 리포트 조립은 가짜: 받은 ReportInput 을 기록하고 경로를 돌려준다 (실제 Playwright 를 부르지 않음)
    state["reports"] = []

    def fake_build_report(inp):
        state["reports"].append(inp)
        return state.get("pdf_path", Path("output/삼성전자_20261118.pdf"))

    monkeypatch.setattr(cli, "build_report", fake_build_report)
    return state, spy


@pytest.mark.spec("CLI: 수집 후 리서치 루프(에디터 ① → 작업자 → 에디터 ②)를 라운드별로 출력")
def test_runs_research(patched, capsys):
    _, spy = patched
    assert cli.main(["삼성전자"]) == 0
    out = capsys.readouterr().out
    assert spy.calls == 1
    assert "실적 발표일(D0): 2026-10-08" in out
    assert "[1라운드] 에디터 ①: 작업 2개" in out
    assert "[r1-t1] 3장 · 이상 신호 원인 · 영업이익 급증 원인은?" in out
    assert "[r1-t2] 4장 · 리스크 · 리스크는?" in out
    assert "작업자 r1-t1: done · 도구 결과 1개" in out
    assert "뉴스 [success] '삼성전자 영업이익' → 기사 제목" in out
    assert "에디터 ②: 통과 1 · 탈락" in out and "재할당 대상 1" in out
    assert "[2라운드] 에디터 ①: 작업 없음" in out


@pytest.mark.spec("CLI: 최종 근거를 체크리스트 항목별로, 실패 목록과 함께 출력")
def test_final_evidence(patched, capsys):
    cli.main(["삼성전자"])
    out = capsys.readouterr().out
    assert "최종 근거 1개 · 미해결 실패 1건" in out
    assert "[이상 신호 원인] 1개" in out and "[투자 포인트] 0개" in out and "[리스크] 0개" in out
    assert "(r1-t1) HBM 판매 증가" in out
    assert "출처: 기사 제목 · https://x" in out
    assert "✗ (r1-t2 리스크) 뉴스 '삼성전자 영업이익': 질문과 무관" in out


@pytest.mark.spec("CLI: --no-research 면 리서치 루프를 건너뜀")
def test_no_research_flag(patched, capsys):
    _, spy = patched
    assert cli.main(["삼성전자", "--no-research"]) == 0
    assert spy.calls == 0
    assert "건너뜀 (--no-research)" in capsys.readouterr().out


@pytest.mark.spec("CLI: D0 가 없으면 리서치 루프를 건너뜀")
def test_no_d0_skips(patched, capsys):
    state, spy = patched
    state["ctx"] = ctx(d0=None)
    assert cli.main(["삼성전자"]) == 0
    assert spy.calls == 0
    assert "건너뜀 (재무 수집 실패)" in capsys.readouterr().out


@pytest.mark.spec("CLI: 에디터 ①이 작업 0개·충분이면 종료로 출력")
def test_editor_no_tasks(patched, capsys):
    _, spy = patched
    spy.tasks = []
    cli.main(["삼성전자"])
    assert "[1라운드] 에디터 ①: 작업 없음" in capsys.readouterr().out
    spy.sufficient = True
    cli.main(["삼성전자"])
    assert "[1라운드] 에디터 ①: 근거 충분 → 종료" in capsys.readouterr().out


@pytest.mark.spec("CLI: 작업자 error 도 출력")
def test_worker_error_line(patched, capsys):
    _, spy = patched
    spy.worker_error = True
    cli.main(["삼성전자"])
    assert "작업자 r1-t1: error (작업자 LLM 호출 실패) · 도구 결과 0개" in capsys.readouterr().out


@pytest.mark.spec("CLI: 기업명이 없으면 사용법 출력 (종료 코드 2)")
def test_usage(capsys):
    assert cli.main(["--no-research"]) == 2
    assert "사용법" in capsys.readouterr().err


@pytest.mark.spec("CLI: 3라운드 검수 후 라운드 상한이면 에디터 ① 없이 종료하고 상한 도달을 출력")
def test_round_cap_ends_after_review(patched, capsys):
    _, spy = patched
    spy.every_round = True
    assert cli.main(["삼성전자"]) == 0
    out = capsys.readouterr().out
    assert spy.editor_rounds == [0, 1, 2]  # round 3 에서는 에디터 ①이 불리지 않는다
    assert "[3라운드] 에디터 ①: 작업 2개" in out
    assert "라운드 상한(3) 도달 → 종료" in out
    assert "[4라운드]" not in out


@pytest.mark.spec("CLI: 루프가 끝난 뒤 3·4장 결과를 출력")
def test_prints_sections(patched, capsys):
    _, spy = patched
    assert cli.main(["삼성전자"]) == 0
    out = capsys.readouterr().out
    assert spy.writer_calls == 1
    assert "3장 뉴스 종합" in out and "  5. 뉴스 5" in out
    assert "4장 투자 포인트" in out and "  3. 포인트 3" in out
    assert "4장 리스크" in out and "  3. 리스크 3" in out
    # 순서: 최종 근거 다음에 3·4장
    assert out.index("최종 근거") < out.index("3장 뉴스 종합")


@pytest.mark.spec("CLI: 3·4장 작성 실패(None)면 실패로 출력")
def test_prints_sections_failed(patched, capsys):
    _, spy = patched
    spy.sections = None
    assert cli.main(["삼성전자"]) == 0
    assert "3·4장: 작성 실패" in capsys.readouterr().out


@pytest.mark.spec(
    "루프를 건너뛴 경우(needs_research False): 작성 LLM 을 부르지 않고 CLI 에 건너뜀 출력, 3·4장 비움"
)
def test_no_d0_skips_sections(patched, capsys):
    state, spy = patched
    state["ctx"] = ctx(d0=None)
    assert cli.main(["삼성전자"]) == 0
    out = capsys.readouterr().out
    assert spy.calls == 0 and spy.writer_calls == 0
    assert "3·4장: 리서치 루프를 건너뛰어 작성하지 않음" in out
    assert "3장 뉴스 종합" not in out


@pytest.mark.spec("CLI: 3·4장 다음에 0장 3줄 출력")
def test_prints_summary(patched, capsys):
    _, spy = patched
    assert cli.main(["삼성전자"]) == 0
    out = capsys.readouterr().out
    assert "0장 총평" in out
    assert "[실적] 실적 문장" in out and "[흐름] 흐름 문장" in out and "[쟁점] 쟁점 문장" in out
    assert out.index("4장 리스크") < out.index("0장 총평")
    # CLI 가 그래프 전에 숫자 섹션을 만들어 상태에 넣는다
    assert spy.summary_states[0].numbers is not None


@pytest.mark.spec("CLI: 3·4장 다음에 0장 3줄 출력")
def test_prints_summary_failed(patched, capsys):
    _, spy = patched
    spy.summary = None
    cli.main(["삼성전자"])
    assert "0장: 작성 실패" in capsys.readouterr().out


@pytest.mark.spec("3·4장이 None(작성 실패)이면 0장도 쓰지 않는다")
def test_no_sections_no_summary(patched, capsys):
    _, spy = patched
    spy.sections = None
    cli.main(["삼성전자"])
    assert "0장: 3·4장이 없어 작성하지 않음" in capsys.readouterr().out


# ── 리포트 조립 연결 (function_spec/리포트조립.md) ─────────────────────────────


@pytest.mark.spec("CLI: 루프 실행 후 조립하고 PDF 경로 출력 (3·4장·0장·근거를 넘김)")
def test_assembles_after_research(patched, capsys):
    state, _ = patched
    assert cli.main(["삼성전자"]) == 0
    out = capsys.readouterr().out
    assert "PDF: output/삼성전자_20261118.pdf" in out
    assert out.index("0장") < out.index("PDF:")  # 0장 다음에 조립
    (inp,) = state["reports"]
    assert inp.skip_reason is None
    assert inp.sections == SECTIONS and inp.summary is not None
    assert inp.evidence and inp.numbers is not None


@pytest.mark.spec("CLI: 실적 발표일이 없어 루프를 건너뛰어도 조립 (0·3·4장 N/A)")
def test_assembles_when_no_d0(patched, capsys):
    state, spy = patched
    state["ctx"] = ctx(d0=None)
    assert cli.main(["삼성전자"]) == 0
    (inp,) = state["reports"]
    assert spy.calls == 0
    assert inp.skip_reason == "재무 수집 실패" and inp.sections is None and inp.summary is None
    assert "PDF: output/" in capsys.readouterr().out


@pytest.mark.spec("CLI: --no-research 도 조립 (0·3·4장 N/A)")
def test_assembles_with_no_research(patched, capsys):
    state, spy = patched
    assert cli.main(["삼성전자", "--no-research"]) == 0
    (inp,) = state["reports"]
    assert spy.calls == 0
    assert inp.skip_reason == "--no-research" and inp.evidence == []
    assert "PDF: output/" in capsys.readouterr().out


@pytest.mark.spec('CLI: 조립 실패면 "PDF: 생성 실패" 출력, 종료 코드 1')
def test_assemble_failure(patched, capsys):
    state, _ = patched
    state["pdf_path"] = None
    assert cli.main(["삼성전자"]) == 1
    assert "PDF: 생성 실패" in capsys.readouterr().out


@pytest.mark.spec("CLI: 근거 0개면 리서치를 처음부터 1회만 재시작")
def test_restarts_once_without_evidence(patched, capsys):
    state, spy = patched
    spy.worker_error = True  # 작업자가 계속 실패 → 근거 0개
    cli.main(["삼성전자"])
    assert spy.calls == 2  # 두 번째도 0개지만 세 번째는 없다
    assert state["reports"][0].evidence == []
    assert "리서치 다시 시작 (1회)" in capsys.readouterr().out


@pytest.mark.spec("CLI: 근거가 있으면 리서치를 다시 하지 않는다")
def test_no_restart_with_evidence(patched, capsys):
    _, spy = patched
    cli.main(["삼성전자"])
    assert spy.calls == 1
    assert "리서치 다시 시작" not in capsys.readouterr().out


@pytest.mark.spec("CLI: PDF 실패는 루프를 건너뛴 경로에서도 종료 코드 1")
@pytest.mark.parametrize("args", [["삼성전자"], ["삼성전자", "--no-research"]])
def test_assemble_failure_when_skipped(patched, args):
    state, _ = patched
    state["ctx"] = ctx(d0=None)
    state["pdf_path"] = None
    assert cli.main(args) == 1


@pytest.mark.spec("CLI: 재무는 받았는데 발표일이 없으면 사유는 실적 발표일 없음")
def test_skip_reason_when_financial_ok(patched, capsys):
    state, _ = patched
    period = ReportPeriod(bsns_year=2026, reprt_code="11014", quarter=3)
    data = FinancialData(latest=period, quarters=[period], annual=period, reports=[])
    ok = SourceResult[FinancialData](source="DART", collected_at=NOW, status="partial", data=data)
    state["ctx"] = ctx(d0=None).model_copy(update={"financial": ok})
    assert cli.main(["삼성전자"]) == 0
    assert state["reports"][0].skip_reason == "실적 발표일 없음"
    assert "건너뜀 (실적 발표일 없음)" in capsys.readouterr().out


@pytest.mark.spec("CLI: 근거 0개는 작성 실패로 출력하지 않는다")
def test_no_evidence_is_not_write_failure(patched, capsys):
    _, spy = patched
    spy.worker_error = True
    spy.sections = spy.summary = None
    cli.main(["삼성전자"])
    out = capsys.readouterr().out
    assert "확인된 근거가 없어 작성하지 않음" in out
    assert "작성 실패" not in out


@pytest.mark.spec("CLI: 최신 보고서를 못 받았으면 사유는 최신 보고서 조회 실패")
def test_skip_reason_when_latest_missing(patched, capsys):
    state, _ = patched
    latest = ReportPeriod(bsns_year=2026, reprt_code="11014", quarter=3)
    data = FinancialData(
        latest=latest,
        quarters=[latest],
        annual=latest,
        reports=[],
        missing=[MissingReport(bsns_year=2026, reprt_code="11014", reason="조회 실패")],
    )
    got = SourceResult[FinancialData](source="DART", collected_at=NOW, status="partial", data=data)
    state["ctx"] = ctx(d0=None).model_copy(update={"financial": got})
    assert cli.main(["삼성전자"]) == 0
    assert state["reports"][0].skip_reason == "최신 보고서 조회 실패"


@pytest.mark.spec("옛 실패가 빠져도 이번 라운드 실패 수는 새로 생긴 것만 센다 (에디터2 결정 19)")
def test_failed_count_when_old_failure_removed(capsys):
    def failure(task_id):
        return FailedTask(
            task_id=task_id, section=3, item="이상 신호 원인", question="q", reason="r"
        )

    old = [failure("r1-t1"), failure("r1-t2"), failure("r1-t3")]
    now = [failure("r2-t1")]

    class Graph:
        def stream(self, *args, **kwargs):
            base = {"round": 1, "evidence": [], "failed": old}
            yield "values", base
            yield "updates", {"review": {"round": 2, "evidence": [], "failed": now, "rejected": 4}}
            yield "values", {**base, "round": 2, "failed": now}

    cli._run_research(ctx(), graph=Graph())
    assert "통과 0 · 탈락 4 · 재할당 대상 1" in capsys.readouterr().out


@pytest.mark.spec("답을 찾은 작업의 탈락도 보이고, 재할당 대상은 작업 수 (에디터2 결정 21)")
@pytest.mark.parametrize("n_failed", [0, 3])
def test_rejected_is_shown(capsys, n_failed):
    failed = [
        FailedTask(task_id="r1-t1", section=3, item="이상 신호 원인", question="q", reason=str(i))
        for i in range(n_failed)
    ]

    class Graph:
        def stream(self, *args, **kwargs):
            base = {"round": 0, "evidence": [], "failed": []}
            yield "values", base
            update = {"round": 1, "evidence": [], "failed": failed, "rejected": 4}
            yield "updates", {"review": update}
            yield "values", {**base, **update}

    cli._run_research(ctx(), graph=Graph())
    assert f"탈락 4 · 재할당 대상 {min(n_failed, 1)}" in capsys.readouterr().out


@pytest.mark.spec("에디터 ① 판단 실패·근거 부족을 작업 없음과 구분해 표시 (에디터1 결정 23)")
def test_editor_failure_is_shown(capsys):
    graph = build_research_graph(
        editor=lambda st: EditorResult(
            sufficient=False, judge_failed=True, shortage=["리스크: 출처 0개 (필요 1개)"]
        ),
        writer=lambda st: None,
        summarizer=lambda st: None,
    )
    cli._run_research(ctx(), graph=graph)
    out = capsys.readouterr().out
    assert "판단 실패(AI 호출 실패)" in out
    assert "근거 부족 - 리스크: 출처 0개 (필요 1개)" in out
