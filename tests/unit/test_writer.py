"""3·4장 작성 단위 테스트 (function_spec/3·4장작성.md). 가짜 chain 주입, 네트워크 없음."""

import logging
from datetime import date, datetime

import pytest
from langchain_core.runnables import RunnableLambda

from src import writer as writer_mod
from src.number_sections import cell_catalog, parse_amount
from src.research_graph import build_research_graph
from src.schemas import (
    Cell,
    CompanyId,
    Disclosure,
    DisclosureList,
    EditorResult,
    Evidence,
    NumberSections,
    QuarterRow,
    ReportContext,
    ResearchState,
    Section1,
    Section2,
    Section5,
    Section6,
    Section7,
    SectionLine,
    Sections,
    Source,
    SourceResult,
    Task,
    WorkerResult,
)
from src.writer import (
    NUMBER_RULES,
    SYSTEM_PROMPT,
    SectionsDraft,
    build_writer_input,
    check_section_line,
    make_prompt,
    write_sections,
)

NOW = datetime(2026, 11, 18, 9, 0)


def make_context():
    # 수집 데이터에 눈에 띄는 값(공시명)을 넣어 LLM 입력에 안 들어가는지 본다
    items = [
        Disclosure(
            rcept_no="20261116001482",
            rcept_dt=date(2026, 11, 16),
            report_nm="수집공시_입력에_없어야함",
            flr_nm="삼성전자",
            category="정기공시",
            remarks="",
            is_correction=False,
            url="u",
        )
    ]
    return ReportContext(
        company=CompanyId(ticker="005930", corp_code="00126380", name="삼성전자"),
        as_of=date(2026, 11, 18),
        market=SourceResult(source="KRX", collected_at=NOW, status="error", error="시세오류문구"),
        disclosure=SourceResult(
            source="DART",
            collected_at=NOW,
            status="success",
            data=DisclosureList(
                bgn_de=date(2026, 8, 21), end_de=date(2026, 11, 18), total_count=1, items=items
            ),
        ),
        financial=SourceResult(source="DART", collected_at=NOW, status="error"),
        earnings_date=date(2026, 10, 8),
    )


EV_NEWS = Evidence(
    task_id="r1-t1",
    section=3,
    item="이상 신호 원인",
    claim="HBM 판매 확대로 영업이익 급증",
    quote="HBM3E 판매가 본격화되며 DS부문 이익이 개선됐다.",
    source=Source(
        type="news",
        title="삼성전자 3분기 영업익 급증",
        url="https://news.example/1",
        published_date=date(2026, 10, 8),
    ),
)
EV_DISC = Evidence(
    task_id="r1-t3",
    section=4,
    item="투자 포인트",
    claim="자사주 매입 후 소각 계획",
    quote="취득한 자기주식 전량을 소각할 예정이다.",
    source=Source(type="disclosure", title="자기주식취득결정", rcept_no="20261015000123"),
)


def ok(n=5, p=3, r=3):
    return {
        "news_summary": [f"뉴스 {i}" for i in range(n)],
        "investment_points": [f"포인트 {i}" for i in range(p)],
        "risks": [f"리스크 {i}" for i in range(r)],
    }


def expect(d):
    """숫자 섹션 없이 쓴 결과: 줄마다 template == text."""
    return Sections(**{k: [SectionLine(template=t, text=t) for t in v] for k, v in d.items()})


class FakeChain:
    """정해 둔 응답을 차례로 돌려주는 가짜 체인. Exception 이면 던진다. 받은 입력을 기록한다."""

    def __init__(self, *responses):
        self.responses = list(responses) or [ok()]
        self.inputs = []

    def _call(self, inp):
        self.inputs.append(inp)
        r = self.responses[min(len(self.inputs) - 1, len(self.responses) - 1)]
        if isinstance(r, Exception):
            raise r
        return r

    def runnable(self):
        return RunnableLambda(self._call)


def st(*evidence):
    return ResearchState(context=make_context(), evidence=list(evidence), round=1)


# ── LLM 입력 ──────────────────────────────────────────────────────────────


@pytest.mark.spec(
    "LLM 입력에 evidence 의 claim·quote·출처가 들어감 / ReportContext 수집 데이터(재무·시세·공시)는 안 들어감"
)
def test_input_evidence_only():
    text = build_writer_input(st(EV_NEWS, EV_DISC))
    for s in (EV_NEWS.claim, EV_NEWS.quote, "삼성전자 3분기 영업익 급증", "2026-10-08"):
        assert s in text
    for s in (EV_DISC.claim, EV_DISC.quote, "자기주식취득결정"):
        assert s in text
    assert "[3장 · 이상 신호 원인]" in text and "[4장 · 투자 포인트]" in text
    # 수집 데이터는 넣지 않는다
    assert "수집공시_입력에_없어야함" not in text
    assert "시세오류문구" not in text
    assert "005930" not in text and "00126380" not in text


@pytest.mark.spec("기업명은 LLM 입력에 함께 준다")
def test_input_has_company_name():
    assert "기업: 삼성전자" in build_writer_input(st(EV_NEWS))


@pytest.mark.spec("3장은 section=3 근거, 4장은 section=4 근거를 주로 쓰라고 프롬프트에 적는다")
def test_prompt_section_guide():
    assert "[3장 · 이상 신호 원인]" in SYSTEM_PROMPT
    assert "[4장 · 투자 포인트]" in SYSTEM_PROMPT and "[4장 · 리스크]" in SYSTEM_PROMPT
    assert "정확히 5줄" in SYSTEM_PROMPT and SYSTEM_PROMPT.count("정확히 3개") == 2


@pytest.mark.spec(
    "프롬프트: 단순 요약이 아닌 원인 분석, 3장 = 신호 원인(없으면 최근 실적 원인), 4장 = 신호를 투자 포인트·리스크 관점 (결정 14)"
)
def test_prompt_cause_analysis():
    p = SYSTEM_PROMPT
    assert "단순 요약이 아니라 원인 분석" in p
    # 3장: 신호가 있으면 원인 분석, 없으면 최근 실적 원인
    assert "이상 신호가 있으면 그 원인을 분석해 설명하고, 없으면 최근 실적의 원인을 설명" in p
    # 4장: 신호를 투자 포인트·리스크 관점, 없으면 최근 실적 기준
    assert "그 신호를 투자 포인트·리스크 관점에서 설명하고, 없으면 최근 실적 기준" in p
    # 증감률 칸이 없으니 방향으로
    assert "증감률 칸은 없습니다" in p
    # 옛 항목 이름은 빠진다
    assert "실적 원인]" not in p


# ── 출력 ──────────────────────────────────────────────────────────────────


@pytest.mark.spec("정상 응답 → Sections (5줄·3개·3개), 3·4장을 LLM 1번에 함께 쓴다")
def test_ok_one_call():
    fc = FakeChain(ok())
    out = write_sections(st(EV_NEWS), chain=fc.runnable())
    assert isinstance(out, Sections)
    assert len(out.news_summary) == 5
    assert len(out.investment_points) == 3 and len(out.risks) == 3
    assert len(fc.inputs) == 1  # 3장·4장을 한 번에


@pytest.mark.spec("정상 응답 → Sections (5줄·3개·3개), 3·4장을 LLM 1번에 함께 쓴다")
def test_ok_pydantic_output():
    """실제 체인처럼 SectionsDraft 객체가 와도 같은 검사를 거친다."""
    fc = FakeChain(SectionsDraft(**ok()))
    assert write_sections(st(EV_NEWS), chain=fc.runnable()) == expect(ok())


@pytest.mark.spec("문장마다 근거(task_id·출처)를 연결하지 않는다")
def test_no_evidence_link_fields():
    assert set(Sections.model_fields) == {"news_summary", "investment_points", "risks"}
    assert set(SectionLine.model_fields) == {"template", "text"}


@pytest.mark.spec("개수가 맞지 않으면(5·3·3) 호출 실패로 보고 재시도")
@pytest.mark.parametrize("bad", [ok(n=4), ok(n=6), ok(p=2), ok(r=4)])
def test_wrong_count_retries(bad):
    fc = FakeChain(bad, ok())
    out = write_sections(st(EV_NEWS), chain=fc.runnable())
    assert len(fc.inputs) == 2
    assert out == expect(ok())


@pytest.mark.spec("LLM 1회 실패 후 성공 → 정상")
def test_retry_then_success():
    fc = FakeChain(TimeoutError("timeout"), ok())
    assert write_sections(st(EV_NEWS), chain=fc.runnable()) == expect(ok())
    assert len(fc.inputs) == 2


@pytest.mark.spec("2회 모두 실패 → 예외 없음, 경고 로그, None")
def test_two_failures_none(caplog):
    fc = FakeChain(RuntimeError("secret-key-sk-123 노출되면 안 됨"), ok(n=1))
    with caplog.at_level(logging.WARNING):
        out = write_sections(st(EV_NEWS), chain=fc.runnable())
    assert out is None
    assert len(fc.inputs) == 2  # 1회 + 재시도 1회, 그 이상 부르지 않는다
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 2
    assert (
        "secret-key-sk-123" not in caplog.text
    )  # 예외 메시지(요청·키가 섞일 수 있음)는 남기지 않음


@pytest.mark.spec("2회 모두 실패 → 예외 없음, 경고 로그, None")
def test_chain_build_failure_none(monkeypatch, caplog):
    """체인을 만들다 실패해도(키 없음 등) 예외를 던지지 않는다."""

    def boom():
        raise ValueError("ANTHROPIC_API_KEY 없음")

    monkeypatch.setattr(writer_mod, "make_chain", boom)
    with caplog.at_level(logging.WARNING):
        assert write_sections(st(EV_NEWS)) is None
    assert "3·4장 작성 LLM 호출 실패 (2/2)" in caplog.text


@pytest.mark.spec("evidence 0개 → LLM 을 부르지 않고 None")
def test_no_evidence_skips():
    fc = FakeChain(ok())
    out = write_sections(st(), chain=fc.runnable())
    assert fc.inputs == []
    assert out is None


# ── 그래프 연결 ────────────────────────────────────────────────────────────

T = Task(id="r1-t1", question="원인", item="이상 신호 원인", clue="c", done_criteria="d")


class Spy:
    def __init__(self, editor_results):
        self.editor_results = editor_results  # round → EditorResult
        self.editor_rounds = []
        self.writer_states = []

    def editor(self, s):
        self.editor_rounds.append(s.round)
        return self.editor_results(s.round)

    def worker(self, t, c):
        return WorkerResult(task=t, status="done")

    def reviewer(self, s):
        from src.editor2 import ReviewResult

        return ReviewResult(evidence=[EV_NEWS.model_copy(update={"task_id": f"r{s.round + 1}"})])

    def writer(self, s):
        self.writer_states.append(s)
        return expect(ok())

    def run(self):
        g = build_research_graph(
            editor=self.editor, worker=self.worker, reviewer=self.reviewer, writer=self.writer
        )
        return g.invoke(ResearchState(context=make_context()))


@pytest.mark.spec("그래프: 에디터 ① 충분 → writer → END, 최종 상태에 sections")
def test_graph_sufficient_to_writer():
    spy = Spy(
        lambda r: EditorResult(sufficient=True) if r else EditorResult(sufficient=False, tasks=[T])
    )
    out = spy.run()
    assert spy.editor_rounds == [0, 1]
    assert len(spy.writer_states) == 1
    assert [e.task_id for e in spy.writer_states[0].evidence] == ["r1"]  # 모인 근거를 들고 온다
    assert out["sections"] == expect(ok())


@pytest.mark.spec("그래프: 작업 0개 → writer")
def test_graph_no_tasks_to_writer():
    spy = Spy(lambda r: EditorResult(sufficient=False))
    out = spy.run()
    assert spy.editor_rounds == [0]
    assert len(spy.writer_states) == 1
    assert out["sections"] is not None


@pytest.mark.spec("그래프: round 3 도달 → 에디터 ① 없이 writer")
def test_graph_round_cap_to_writer():
    spy = Spy(lambda r: EditorResult(sufficient=False, tasks=[T]))
    out = spy.run()
    assert spy.editor_rounds == [0, 1, 2]  # round 3 에서는 에디터 ①을 부르지 않는다
    assert len(spy.writer_states) == 1 and spy.writer_states[0].round == 3
    assert len(spy.writer_states[0].evidence) == 3
    assert out["sections"] == expect(ok())


@pytest.mark.spec("그래프: 에디터 ① 충분 → writer → END, 최종 상태에 sections")
def test_graph_writer_failure_none():
    spy = Spy(lambda r: EditorResult(sufficient=False))
    spy.writer = lambda s: None
    assert spy.run()["sections"] is None


# ── 숫자 칸 목록 (2·5장) · 숫자 검사 ─────────────────────────────────────────


def c(v, unit="억원"):
    return (
        Cell(value=v, unit=unit)
        if v is not None
        else Cell(value=None, unit=unit, na_reason="값 없음")
    )


def skt_numbers():
    """SK텔레콤 2026년 3분기 값 (2026-11-19 실행). 1·6장에도 값을 넣어 입력에 안 들어가는지 본다."""
    return NumberSections(
        section1=Section1(base_date=date(2026, 11, 18), cards={"종가": c(82_600, "원")}),
        section2=Section2(
            period_label="2026년 3분기 보고서 기준",
            revenue=c(44_973),
            operating_income=c(5_523),
            net_income_owners=c(4_133),
            operating_margin=c(12.28, "%"),
        ),
        section5=Section5(
            quarters=[
                QuarterRow(
                    label="2025.3Q",
                    revenue=c(39_781),
                    operating_income=c(484),
                    operating_margin=c(1.22, "%"),
                ),
                QuarterRow(
                    label="2026.3Q",
                    revenue=c(44_973),
                    operating_income=c(5_523),
                    operating_margin=c(12.28, "%"),
                ),
            ]
        ),
        section6=Section6(
            years=[2025], fs_label="연결", income={"매출액": [c(170_992)]}, balance={}, cash_flow={}
        ),
        section7=Section7(items=[]),
    )


def stn(*evidence):
    return ResearchState(
        context=make_context(), evidence=list(evidence), round=1, numbers=skt_numbers()
    )


GOOD = {
    "news_summary": [
        "3분기 매출 {s2.revenue}, 영업이익 {s2.operating_income}을 기록했다.",
        "영업이익률은 {s2.operating_margin}이다.",
        "전년 동기 영업이익은 {s5.2025Q3.operating_income}에 그쳤다.",
        "영업이익은 전년 대비 1040% 늘었다.",
        "AI 데이터센터 매출은 감소했다.",
    ],
    "investment_points": [
        "목표가는 11만5000원이다.",
        "주당 830원 배당을 결정했다.",
        "희석은 0.0005%다.",
    ],
    "risks": [
        "기저효과가 크다.",
        "전분기 대비 영업이익이 2.4% 줄었다.",
        "AI 성과 확인이 필요하다.",
    ],
}


@pytest.mark.spec(
    "LLM 입력에 evidence + 2·5장 칸 목록이 들어감 / 1·6장 칸, ReportContext 수집 데이터는 안 들어감"
)
def test_input_has_catalog_2_5_only():
    fc = FakeChain(GOOD)
    write_sections(stn(EV_NEWS), chain=fc.runnable())
    text = fc.inputs[0]["writer_input"]
    assert EV_NEWS.claim in text and EV_NEWS.quote in text
    assert "[숫자 칸 목록]" in text
    assert "s2.revenue = 4.50조원 (2장 · 2026년 3분기 보고서 기준 매출액)" in text
    assert "s2.operating_income = 5,523억원" in text and "s2.operating_margin = 12.28%" in text
    assert "s5.2025Q3.operating_income = 484억원 (5장 · 2025.3Q 영업이익)" in text
    assert "s1." not in text and "s6." not in text and "82,600" not in text
    assert "수집공시_입력에_없어야함" not in text and "00126380" not in text


@pytest.mark.spec("cell_catalog(ns, sections): 3·4장은 (2, 5)만, 0장 기본값은 1·2·5·6장 전부")
def test_catalog_sections_arg():
    ns = skt_numbers()
    part = cell_catalog(ns, (2, 5))
    assert part and all(k.startswith(("s2.", "s5.")) for k in part)
    full = cell_catalog(ns)
    assert {"s1.close", "s6.2025.매출액", "s2.revenue", "s5.2026Q3.revenue"} <= set(full)


@pytest.mark.spec(
    "프롬프트 숫자 규칙: 칸이 있으면 {칸 이름}, 칸 값에 없는 숫자의 내용은 쓰지 않음 (숫자 섹션 있을 때만)"
)
def test_prompt_number_rules():
    for rule in (
        "{칸 이름}",
        "{s2.revenue}",
        "뒤에 단위",
        "목록에 없는 숫자를 {칸 이름}으로 쓰지 마세요",
        "칸 값에 없다면 그 내용을 쓰지",
    ):
        assert rule in NUMBER_RULES
    assert "근거에 적힌 그대로 직접" not in NUMBER_RULES  # 이전 규칙 (결정 13 으로 바뀜)
    # 시스템 프롬프트의 {s2.revenue} 예시가 템플릿 변수로 읽히지 않는다 (문제점.md 0장 항목)
    msgs = make_prompt(True).format_messages(writer_input="입력 {s2.revenue} 그대로")
    assert msgs[0].content == SYSTEM_PROMPT + NUMBER_RULES
    assert msgs[1].content == "입력 {s2.revenue} 그대로"
    assert make_prompt(False).format_messages(writer_input="x")[0].content == SYSTEM_PROMPT


@pytest.mark.spec("정상 응답 → {칸 이름}이 format_cell 값으로 바뀐 text, template 은 초안 그대로")
def test_fill_template_text():
    fc = FakeChain(GOOD)
    out = write_sections(stn(EV_NEWS), chain=fc.runnable())
    assert out is not None and len(fc.inputs) == 1
    first = out.news_summary[0]
    assert first.template == GOOD["news_summary"][0]
    assert first.text == "3분기 매출 4.50조원, 영업이익 5,523억원을 기록했다."
    assert out.news_summary[1].text == "영업이익률은 12.28%이다."
    assert out.news_summary[2].text == "전년 동기 영업이익은 484억원에 그쳤다."
    # 근거에만 있는 숫자는 그대로
    assert out.investment_points[0].text == "목표가는 11만5000원이다."
    assert all("{" not in x.text for x in [*out.news_summary, *out.investment_points, *out.risks])


@pytest.mark.spec("숫자 검사: 없는 칸 → 실패")
def test_check_unknown_cell():
    cat = cell_catalog(skt_numbers(), (2, 5))
    errs = check_section_line("종가 {s1.close}, 매출 {s9.xxx}", cat)
    assert any("없는 칸" in e and "s1.close" in e and "s9.xxx" in e for e in errs)


@pytest.mark.spec("숫자 검사: {} 뒤 단위 → 실패")
def test_check_unit_after():
    cat = cell_catalog(skt_numbers(), (2, 5))
    assert any("단위" in e for e in check_section_line("영업이익 {s2.operating_income}억원", cat))


@pytest.mark.spec("숫자 검사: 칸 값을 직접 쓰면 실패 + 써야 할 칸 이름")
@pytest.mark.parametrize(
    "line, key",
    [
        ("매출은 4조4973억원이다.", "s2.revenue"),
        ("매출은 4조 4973억 원이다.", "s2.revenue"),
        ("매출은 4.5조원이다.", "s2.revenue"),
        ("영업이익은 5523억원이다.", "s2.operating_income"),
        ("영업이익은 5,523억원이다.", "s2.operating_income"),
        ("영업이익률은 12.3%다.", "s2.operating_margin"),
        ("영업이익률은 12.28%다.", "s2.operating_margin"),
        ("작년 영업이익은 484억원이었다.", "s5.2025Q3.operating_income"),
    ],
)
def test_check_raw_cell_value(line, key):
    cat = cell_catalog(skt_numbers(), (2, 5))
    errs = check_section_line(line, cat)
    assert any(f"{{{key}}}로 쓰세요" in e for e in errs), errs


@pytest.mark.spec("숫자 검사: 칸 값이 아닌 숫자(근거에만 있는 숫자)·숫자 없는 줄 → 통과")
@pytest.mark.parametrize(
    "line",
    [
        "목표가를 11만5000원으로 낮췄다.",
        "주당 830원을 배당한다.",
        "영업이익이 1040% 늘었다.",
        "시가배당률은 1.1%다.",
        "발행주식의 0.0005%다.",
        "이익률이 3%p 개선됐다.",
        "배당금 총액은 약 1,768억원이다.",
        "영업이익은 5,500억원 안팎이다.",
        "AI 성과 확인이 필요하다.",
        "3분기 매출 {s2.revenue}을 기록했다.",
    ],
)
def test_check_non_cell_numbers_pass(line):
    cat = cell_catalog(skt_numbers(), (2, 5))
    assert check_section_line(line, cat) == []


@pytest.mark.spec("숫자 검사 실패 → 사유를 붙여 재시도 → 성공")
def test_check_fail_then_retry():
    bad = {**GOOD, "news_summary": ["3분기 매출은 4조4973억원이다.", *GOOD["news_summary"][1:]]}
    fc = FakeChain(bad, GOOD)
    out = write_sections(stn(EV_NEWS), chain=fc.runnable())
    assert out is not None and len(fc.inputs) == 2
    retry = fc.inputs[1]["writer_input"]
    assert "지난 초안의 문제" in retry
    assert "3장 뉴스 종합 1번째 줄" in retry and "{s2.revenue}로 쓰세요" in retry


@pytest.mark.spec("2회 모두 실패 → 예외 없음, 경고 로그, None")
def test_check_fail_twice_none(caplog):
    bad = {**GOOD, "risks": ["영업이익률 12.3%가 부담이다.", "b", "c"]}
    fc = FakeChain(bad, bad)
    with caplog.at_level(logging.WARNING):
        assert write_sections(stn(EV_NEWS), chain=fc.runnable()) is None
    assert len(fc.inputs) == 2
    assert caplog.text.count("3·4장 숫자 검사 실패") == 2


@pytest.mark.spec("parse_amount: 조·억 섞임, 쉼표, 조 소수, %, 읽지 않는 단위 → None")
def test_parse_amount():
    assert parse_amount("4조4973억원") == (44_973, "억원", 1)
    assert parse_amount("4조 4,973억 원") == (44_973, "억원", 1)
    assert parse_amount("4.5조원") == (45_000, "억원", 1_000)
    assert parse_amount("4조") == (40_000, "억원", 10_000)
    assert parse_amount("5,523억원") == (5_523, "억원", 1)
    assert parse_amount("12.3%") == (12.3, "%", pytest.approx(0.1))
    for none in ("830원", "3%p", "1.37배", "1,061주", "11만5000원", "매출"):
        assert parse_amount(none) is None, none


@pytest.mark.spec("숫자 섹션이 None → 칸 목록 없이 호출, 숫자 검사 없음, template == text")
def test_no_numbers_plain():
    raw = {**GOOD, "news_summary": ["3분기 매출은 4조4973억원이다.", *GOOD["news_summary"][1:]]}
    fc = FakeChain(raw)
    out = write_sections(st(EV_NEWS), chain=fc.runnable())  # st() 는 numbers 가 없다
    assert out is not None and len(fc.inputs) == 1  # 칸 값 직접 써도 검사하지 않음
    assert "[숫자 칸 목록]" not in fc.inputs[0]["writer_input"]
    assert all(x.template == x.text for x in out.news_summary)
    assert out.news_summary[1].text == "영업이익률은 {s2.operating_margin}이다."  # 치환도 안 함


@pytest.mark.spec("숫자 섹션이 None → 칸 목록 없이 호출, 숫자 검사 없음, template == text")
def test_no_numbers_real_chain_without_rules(monkeypatch):
    """실제 체인을 만들 때 숫자 섹션이 없으면 칸 규칙 없는 프롬프트를 쓴다."""
    seen = []
    monkeypatch.setattr(
        writer_mod,
        "make_chain",
        lambda with_cells=True: seen.append(with_cells) or FakeChain(ok()).runnable(),
    )
    write_sections(st(EV_NEWS))
    write_sections(stn(EV_NEWS))
    assert seen == [False, True]


@pytest.mark.spec("검사 실패 로그에 걸린 줄의 초안 문장을 함께 남긴다")
def test_fail_log_has_draft(caplog):
    bad = {
        **GOOD,
        "investment_points": ["자사주 취득 결정.", "영업이익률은 12.3%다.", "배당 결정."],
    }
    fc = FakeChain(bad, GOOD)
    with caplog.at_level(logging.WARNING):
        write_sections(stn(EV_NEWS), chain=fc.runnable())
    assert "3·4장 숫자 검사 실패 (1/2)" in caplog.text
    assert "초안 [4장 투자 포인트 2번째 줄] 영업이익률은 12.3%다." in caplog.text
    assert "초안 [4장 투자 포인트 1번째 줄]" not in caplog.text


@pytest.mark.spec("검사 실패 로그에 걸린 줄의 초안 문장을 함께 남긴다")
def test_count_fail_log_has_counts(caplog):
    fc = FakeChain(ok(n=4), ok())
    with caplog.at_level(logging.WARNING):
        write_sections(st(EV_NEWS), chain=fc.runnable())
    assert (
        "개수 검사 실패 (1/2): ValidationError (3장 4줄 · 투자 포인트 3 · 리스크 3)" in caplog.text
    )


@pytest.mark.spec("시스템 프롬프트: 지시문·입력 자료를 가리키는 말 출력 금지 강제 (개선사항 P0-6)")
def test_prompt_bans_prompt_words():
    assert "출력 금지 (반드시 지키세요" in SYSTEM_PROMPT
    for word in ("근거", "컨텍스트", "제공된 자료", "칸 목록", "근거에서 언급되지 않아"):
        assert word in SYSTEM_PROMPT.split("출력 금지")[1]
    assert "언급되지 않았다" in SYSTEM_PROMPT  # 자료에 없는 내용은 빼고 쓴다
