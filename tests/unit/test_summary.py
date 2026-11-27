"""0장 총평 작성 단위 테스트 (function_spec/0장작성.md). 가짜 chain 주입, 네트워크 없음."""

import logging
from datetime import date, datetime

import pytest
from langchain_core.runnables import RunnableLambda

from src import summary as summary_mod
from src.research_graph import build_research_graph
from src.schemas import (
    Cell,
    CompanyId,
    EditorResult,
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
    SourceResult,
    Summary,
)
from src.summary import (
    NEED_CELL,
    SYSTEM_PROMPT,
    SummaryDraft,
    cell_catalog,
    check,
    fill,
    make_prompt,
    write_summary,
    wrong_cells,
)

NOW = datetime(2026, 11, 19, 9, 0)


def c(v, unit="억원"):
    return (
        Cell(value=v, unit=unit)
        if v is not None
        else Cell(value=None, unit=unit, na_reason="값 없음")
    )


def numbers():
    """작은 숫자 섹션: 1장 2칸(PER 은 N/A), 2장 4칸, 5장 2분기, 6장 2항목 × 3년."""
    return NumberSections(
        section1=Section1(
            base_date=date(2026, 11, 18),
            cards={"종가": c(61_000, "원"), "PER": c(None, "배"), "PBR": c(1.23, "배")},
        ),
        section2=Section2(
            period_label="2026년 3분기 보고서 기준",
            revenue=c(1_234_567),
            operating_income=c(120_000),
            net_income_owners=c(-5),
            operating_margin=c(14.6, "%"),
        ),
        section5=Section5(
            quarters=[
                QuarterRow(
                    label="2025.4Q",
                    revenue=c(900_000),
                    operating_income=c(None),
                    operating_margin=c(None, "%"),
                ),
                QuarterRow(
                    label="2026.3Q",
                    revenue=c(1_234_567),
                    operating_income=c(120_000),
                    operating_margin=c(9.72, "%"),
                ),
            ]
        ),
        section6=Section6(
            years=[2023, 2024, 2025],
            fs_label="연결",
            income={"매출액": [c(100), c(200), c(300)]},
            balance={"자산총계": [c(None), c(400), c(500)]},
            cash_flow={},
        ),
        section7=Section7(items=[]),
    )


def _lines(texts):
    # 3·4장 줄: template 에는 칸 이름, text 에는 채운 문장 → 0장 입력에는 text 가 들어가야 한다
    return [SectionLine(template="초안_" + t, text=t) for t in texts]


SECTIONS = Sections(
    news_summary=_lines("HBM 판매가 실적을 이끌었다" + str(i) for i in range(5)),
    investment_points=_lines(["포인트A", "포인트B", "포인트C"]),
    risks=_lines(["리스크A", "리스크B", "리스크C"]),
)


def make_context():
    def err(s):
        return SourceResult(source=s, collected_at=NOW, status="error", error="원천오류문구")

    return ReportContext(
        company=CompanyId(ticker="005930", corp_code="00126380", name="삼성전자"),
        as_of=date(2026, 11, 19),
        market=err("KRX"),
        disclosure=err("DART"),
        financial=err("DART"),
        earnings_date=date(2026, 10, 8),
    )


def st(sections=SECTIONS, nums="default"):
    return ResearchState(
        context=make_context(), sections=sections, numbers=numbers() if nums == "default" else nums
    )


GOOD = {
    "performance": "3분기 영업이익 {s2.operating_income}, 영업이익률 {s2.operating_margin}을 기록했다.",
    "trend": "매출액은 {s5.2025Q4.revenue}에서 {s5.2026Q3.revenue}로 늘었다.",
    "issue": "PBR {s1.pbr} 수준에서 HBM 경쟁력이 핵심 쟁점이다.",
}


class FakeChain:
    def __init__(self, *responses):
        self.responses = list(responses) or [GOOD]
        self.inputs = []

    def _call(self, inp):
        self.inputs.append(inp)
        r = self.responses[min(len(self.inputs) - 1, len(self.responses) - 1)]
        if isinstance(r, Exception):
            raise r
        return r

    def runnable(self):
        return RunnableLambda(self._call)


# ── 칸 목록 ───────────────────────────────────────────────────────────────


@pytest.mark.spec(
    "cell_catalog 칸 이름 규칙: s1.{MarketData 필드} · s2.{필드} · s5.{분기}.{필드} · s6.{연도}.{항목명}"
)
def test_catalog_keys():
    cat = cell_catalog(numbers())
    for key in (
        "s1.close",
        "s1.pbr",
        "s2.revenue",
        "s2.operating_income",
        "s2.net_income_owners",
        "s2.operating_margin",
        "s5.2025Q4.revenue",
        "s5.2026Q3.operating_margin",
        "s6.2023.매출액",
        "s6.2025.자산총계",
    ):
        assert key in cat, key
    label, cell = cat["s2.operating_income"]
    assert cell.value == 120_000 and "2장" in label and "영업이익" in label
    assert "2026년 3분기" in label


@pytest.mark.spec("cell_catalog: 값이 N/A인 칸은 목록에 넣지 않는다")
def test_catalog_excludes_na():
    cat = cell_catalog(numbers())
    assert "s1.per" not in cat
    assert "s5.2025Q4.operating_income" not in cat
    assert "s6.2023.자산총계" not in cat


# ── 치환 ──────────────────────────────────────────────────────────────────


@pytest.mark.spec("fill: {칸 이름} → 값+단위 (정수 천 단위 쉼표, 실수 소수 2자리, 단위는 코드가)")
def test_fill_format():
    cat = cell_catalog(numbers())
    # 억원은 1조(10,000억원) 이상이면 조 단위, 소수 셋째 자리에서 반올림
    assert fill("영업이익 {s2.operating_income}", cat) == "영업이익 12.00조원"
    assert fill("매출 {s2.revenue}", cat) == "매출 123.46조원"
    assert fill("6장 {s6.2025.매출액}", cat) == "6장 300억원"
    assert fill("이익률 {s2.operating_margin}", cat) == "이익률 14.60%"
    assert fill("PBR {s1.pbr}", cat) == "PBR 1.23배"
    assert fill("종가 {s1.close}", cat) == "종가 61,000원"
    assert fill("순이익 {s2.net_income_owners}", cat) == "순이익 -5억원"


@pytest.mark.spec("fill: 칸 바로 뒤 조사를 값의 받침에 맞게 바꾼다 (로/으로·은/는·이/가·을/를·과/와)")
def test_fill_particle():
    cat = cell_catalog(numbers())
    # '원'은 받침 있음 → 으로·은·이·을·과
    assert fill("매출이 {s2.revenue}로 늘었다", cat) == "매출이 123.46조원으로 늘었다"
    assert fill("{s2.revenue}는 최대다", cat) == "123.46조원은 최대다"
    assert fill("{s1.close}가 올랐다", cat) == "61,000원이 올랐다"
    assert fill("{s2.revenue}를 기록했다", cat) == "123.46조원을 기록했다"
    assert fill("{s2.revenue}와 {s2.operating_income}", cat) == "123.46조원과 12.00조원"
    # '%'(퍼센트)·'배'는 받침 없음 → 로·는·가
    assert fill("이익률이 {s2.operating_margin}으로 올랐다", cat) == "이익률이 14.60%로 올랐다"
    assert fill("PBR은 {s1.pbr}이다", cat) == "PBR은 1.23배이다"  # '이다'는 조사로 안 봄
    assert fill("{s1.pbr}은 낮다", cat) == "1.23배는 낮다"
    # 문장 끝·쉼표 앞 조사도 바꾼다
    assert fill("{s2.revenue}로, 늘었다", cat) == "123.46조원으로, 늘었다"
    # 없는 칸은 조사째 그대로 둔다
    assert fill("{s9.none}로 늘었다", cat) == "{s9.none}로 늘었다"


# ── 검사 ──────────────────────────────────────────────────────────────────


@pytest.mark.spec("check: 줄마다 {칸 이름} 1개 이상")
def test_check_needs_placeholder():
    cat = cell_catalog(numbers())
    assert check(GOOD["performance"], cat) == []
    assert any("칸 이름 없음" in e for e in check("실적이 좋았다.", cat))


@pytest.mark.spec("check: 없는 칸 이름 (N/A 칸 포함)")
def test_check_unknown_key():
    cat = cell_catalog(numbers())
    errs = check("PER {s1.per}, 매출 {s9.xxx}", cat)
    assert any("없는 칸" in e and "s1.per" in e and "s9.xxx" in e for e in errs)


@pytest.mark.spec("check: {} 밖에 숫자 + 단위가 있으면 실패 (연도·분기 표기는 허용)")
def test_check_raw_number():
    cat = cell_catalog(numbers())
    for bad in (
        "영업이익 12조원 {s2.revenue}",
        "이익률 14.6% {s2.revenue}",
        "매출 1,234억원 {s2.revenue}",
        "PER 10배 {s1.pbr}",
        "{s2.revenue}, 전년 대비 3%p 개선",
    ):
        assert any("밖 숫자" in e for e in check(bad, cat)), bad
    assert check("2026년 3분기 매출 {s2.revenue}을 냈다.", cat) == []


@pytest.mark.spec("check: {칸 이름} 뒤에 단위를 쓰면 실패 (단위는 코드가 붙임)")
def test_check_unit_after():
    cat = cell_catalog(numbers())
    assert any("단위" in e for e in check("영업이익 {s2.operating_income}억원", cat))


@pytest.mark.spec("check: 치환 후 한 줄 100자 초과면 실패")
def test_check_length():
    cat = cell_catalog(numbers())
    ok = "가" * (100 - len("영업이익 12.00조원")) + "영업이익 {s2.operating_income}"
    assert len(fill(ok, cat)) == 100 and check(ok, cat) == []  # 100자는 통과
    bad = "가" + ok
    assert any("100자 초과" in e for e in check(bad, cat))  # 101자는 실패


# ── LLM 입력 ──────────────────────────────────────────────────────────────


@pytest.mark.spec("LLM 입력에 3·4장과 칸 목록이 들어가고 ReportContext·evidence 원천값은 없음")
def test_input_contents():
    fc = FakeChain()
    write_summary(st(), chain=fc.runnable())
    text = fc.inputs[0]["summary_input"]
    for s in (*SECTIONS.news_summary, *SECTIONS.investment_points, *SECTIONS.risks):
        assert s.text in text
    assert "초안_" not in text  # 3·4장은 완성 문장(text)으로 들어간다
    assert "s2.operating_income = 12.00조원 (2장" in text
    assert "s1.per" not in text  # N/A 칸은 고를 수 없게 빠짐
    assert "원천오류문구" not in text and "00126380" not in text


# ── 작성 ──────────────────────────────────────────────────────────────────


@pytest.mark.spec("정상: 3줄 template·text (text 의 숫자는 숫자 섹션 값), LLM 1번")
def test_ok():
    fc = FakeChain(GOOD)
    out = write_summary(st(), chain=fc.runnable())
    assert isinstance(out, Summary)
    assert len(fc.inputs) == 1
    assert out.performance.template == GOOD["performance"]
    assert out.performance.text == "3분기 영업이익 12.00조원, 영업이익률 14.60%를 기록했다."
    assert out.trend.text == "매출액은 90.00조원에서 123.46조원으로 늘었다."
    assert "{" not in out.issue.text and "1.23배" in out.issue.text


@pytest.mark.spec("정상: 3줄 template·text (text 의 숫자는 숫자 섹션 값), LLM 1번")
def test_ok_pydantic():
    out = write_summary(st(), chain=FakeChain(SummaryDraft(**GOOD)).runnable())
    assert out is not None


@pytest.mark.spec("검사 실패 → 재시도 → 성공 (재시도 입력에 지난 실패 사유)")
def test_check_fail_then_retry():
    bad = {**GOOD, "trend": "매출이 12조원으로 늘었다."}
    fc = FakeChain(bad, GOOD)
    out = write_summary(st(), chain=fc.runnable())
    assert out is not None and len(fc.inputs) == 2
    assert "지난 초안의 문제" in fc.inputs[1]["summary_input"]
    assert "흐름" in fc.inputs[1]["summary_input"]


@pytest.mark.spec("LLM 호출 1회 실패 후 성공 → 정상")
def test_call_fail_then_success():
    fc = FakeChain(TimeoutError("t"), GOOD)
    assert write_summary(st(), chain=fc.runnable()) is not None


@pytest.mark.spec("2회 실패 → 예외 없이 경고 로그 + None")
def test_two_failures(caplog):
    bad = {
        **GOOD,
        "trend": "흐름이 좋다.",
    }  # 흐름 줄은 칸이 필수 (쟁점 줄은 칸 없어도 통과, 결정 6)
    fc = FakeChain(RuntimeError("secret-sk-999"), bad)
    with caplog.at_level(logging.WARNING):
        assert write_summary(st(), chain=fc.runnable()) is None
    assert len(fc.inputs) == 2
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2
    assert "secret-sk-999" not in caplog.text


@pytest.mark.spec("2회 실패 → 예외 없이 경고 로그 + None")
def test_chain_build_failure(monkeypatch):
    def boom():
        raise ValueError("키 없음")

    monkeypatch.setattr(summary_mod, "make_chain", boom)
    assert write_summary(st()) is None


@pytest.mark.spec("3·4장이 None(작성 실패)이면 0장도 쓰지 않는다")
def test_no_sections_no_call():
    fc = FakeChain()
    assert write_summary(st(sections=None), chain=fc.runnable()) is None
    assert write_summary(st(nums=None), chain=fc.runnable()) is None
    assert fc.inputs == []


# ── 그래프 ────────────────────────────────────────────────────────────────


@pytest.mark.spec("그래프: writer → summary → END, 최종 상태에 summary")
def test_graph_writer_then_summary():
    order = []

    def writer(s):
        order.append("writer")
        return SECTIONS

    def summarizer(s):
        order.append("summary")
        assert s.sections == SECTIONS and s.numbers is not None  # 3·4장 결과와 숫자 섹션을 받는다
        return write_summary(s, chain=FakeChain().runnable())

    g = build_research_graph(
        editor=lambda s: EditorResult(sufficient=False),  # 작업 0개 → 바로 writer
        writer=writer,
        summarizer=summarizer,
    )
    out = g.invoke(st(sections=None))
    assert order == ["writer", "summary"]
    assert isinstance(out["summary"], Summary)


@pytest.mark.spec("실제 프롬프트: 시스템 프롬프트의 {칸 이름} 예시가 템플릿 변수로 읽히지 않음")
def test_real_prompt_formats():
    msgs = make_prompt().format_messages(summary_input="입력 {s2.revenue} 그대로")
    assert msgs[0].content == SYSTEM_PROMPT  # {s2.operating_income} 예시가 그대로 남는다
    assert msgs[1].content == "입력 {s2.revenue} 그대로"


# ── 칸 뜻 검사 (결정 7) · 쟁점 줄 칸 선택 (결정 6) · 프롬프트 (결정 5) ──────────────


@pytest.mark.spec(
    "check: 칸이 놓인 구절에 그 칸의 이름 단어가 없으면 실패 (다른 개념 자리에 끼워 넣은 칸)"
)
@pytest.mark.parametrize(
    "line, key",
    [
        ("순차입금 {s6.2025.자산총계} 대비 부담이 크다.", "s6.2025.자산총계"),  # 한솔제지 사례 형태
        (
            "유상증자 자금 {s6.2025.매출액} 규모가 부담이다.",
            "s6.2025.매출액",
        ),  # 삼성바이오로직스 사례 형태
        (
            "영업이익률 {s2.operating_income}을 기록했다.",
            "s2.operating_income",
        ),  # 이익률 ≠ 영업이익
        ("매출원가 {s2.revenue}가 늘었다.", "s2.revenue"),  # 매출원가 ≠ 매출
        ("목표주가는 {s1.close}이다.", None),  # '주가' 포함 → 종가 칸 허용 단어 (통과)
    ],
)
def test_check_wrong_cell(line, key):
    cat = cell_catalog(numbers())
    errs = check(line, cat)
    if key is None:
        assert not any("칸의 뜻" in e for e in errs)
    else:
        assert any("칸의 뜻과 문장이 다름" in e and key in e for e in errs), errs


@pytest.mark.spec("check: 칸 이름 단어가 칸 앞 구절이나 칸 바로 뒤에 있으면 통과")
@pytest.mark.parametrize(
    "line",
    [
        "3분기 영업이익 {s2.operating_income}, 영업이익률 {s2.operating_margin}을 기록했다.",
        "매출은 {s2.revenue}, 영업이익은 {s2.operating_income}으로 늘었다.",
        "매출액은 {s5.2025Q4.revenue}에서 {s5.2026Q3.revenue}로 늘었다.",  # 한 주어 뒤 여러 칸
        "일회성 요인이 포함된 {s2.operating_income}의 영업이익 지속성이 쟁점이다.",  # 칸 뒤 이름
        "PBR {s1.pbr} 수준에서 HBM 경쟁력이 쟁점이다.",
        "2025년 매출액 {s6.2025.매출액}로 성장했다.",
    ],
)
def test_check_right_cell(line):
    cat = cell_catalog(numbers())
    assert check(line, cat) == [], check(line, cat)


@pytest.mark.spec("wrong_cells: 다른 칸 이름(영문)은 지우고 보며, 표에 없는 칸은 판단하지 않음")
def test_wrong_cells_scope():
    assert wrong_cells("순차입금 {s6.2025.부채총계} 대비") == ["s6.2025.부채총계"]
    assert wrong_cells("부채총계 {s6.2025.부채총계}") == []
    assert (
        wrong_cells("무엇 {s9.unknown}") == []
    )  # 표에 없는 칸 → 판단 안 함 (없는 칸 검사가 따로 잡음)


@pytest.mark.spec("쟁점 줄은 칸이 없어도 통과, 실적·흐름 줄은 칸 1개 이상 필수")
def test_issue_line_no_cell():
    cat = cell_catalog(numbers())
    assert NEED_CELL == {"performance", "trend"}
    no_num = "AMPC 등 일회성 요인을 빼면 이익 지속성이 불투명한 점이 핵심 쟁점이다."
    assert check(no_num, cat, need_cell=False) == []
    assert any("칸 이름 없음" in e for e in check(no_num, cat))  # 실적·흐름 줄이면 실패
    # 쟁점 줄도 칸 밖 숫자·엉뚱한 칸은 여전히 실패
    assert any("밖 숫자" in e for e in check("유상증자 2.71조원이 부담이다.", cat, need_cell=False))


@pytest.mark.spec("쟁점 줄은 칸이 없어도 통과, 실적·흐름 줄은 칸 1개 이상 필수")
def test_write_summary_issue_without_cell():
    no_num_issue = {**GOOD, "issue": "중국 업체와의 경쟁 심화가 핵심 쟁점이다."}
    fc = FakeChain(no_num_issue)
    out = write_summary(st(), chain=fc.runnable())
    assert out is not None and len(fc.inputs) == 1
    assert out.issue.text == "중국 업체와의 경쟁 심화가 핵심 쟁점이다."
    no_num_trend = {**GOOD, "trend": "매출이 꾸준히 늘었다."}
    fc = FakeChain(no_num_trend, GOOD)
    assert write_summary(st(), chain=fc.runnable()) is not None
    assert len(fc.inputs) == 2 and "흐름: 칸 이름 없음" in fc.inputs[1]["summary_input"]


@pytest.mark.spec(
    "check: 칸이 놓인 구절에 그 칸의 이름 단어가 없으면 실패 (다른 개념 자리에 끼워 넣은 칸)"
)
def test_write_summary_wrong_cell_retry():
    bad = {**GOOD, "issue": "순차입금 {s6.2025.자산총계} 대비 부담이 쟁점이다."}
    fc = FakeChain(bad, GOOD)
    out = write_summary(st(), chain=fc.runnable())
    assert out is not None and len(fc.inputs) == 2
    retry = fc.inputs[1]["summary_input"]
    assert "쟁점: 칸의 뜻과 문장이 다름" in retry and "s6.2025.자산총계" in retry


@pytest.mark.spec(
    "프롬프트: 칸 없는 항목의 숫자는 쓰지 말고 다른 칸을 대신 넣지 말 것 · 쟁점 줄은 숫자 없어도 됨"
)
def test_prompt_rules_a_e():
    for rule in (
        "순차입금",
        "대신 넣지 말고",
        "숫자 없이 서술",
        "쟁점 줄은 맞는 칸이 있을 때만",
        "항목 이름",
    ):
        assert rule in SYSTEM_PROMPT


@pytest.mark.spec("check: 작성 규칙 설명이 문장에 새어 나오면 실패")
def test_check_rule_leak():
    cat = cell_catalog(numbers())
    leak = "증자 부담이 쟁점이다. 증자 조달 규모는 칸 목록에 없어 숫자 없이 서술한다."
    assert any("규칙 설명" in e for e in check(leak, cat, need_cell=False))
    assert check("증자 부담이 핵심 쟁점이다.", cat, need_cell=False) == []
    assert "문장에 쓰지 마세요" in SYSTEM_PROMPT


@pytest.mark.spec("검사 실패 로그에 걸린 줄의 초안 문장을 함께 남긴다")
def test_fail_log_has_draft(caplog):
    bad = {**GOOD, "trend": "매출이 12조원으로 늘었다."}
    fc = FakeChain(bad, GOOD)
    with caplog.at_level(logging.WARNING):
        write_summary(st(), chain=fc.runnable())
    assert "0장 검사 실패 (1/2)" in caplog.text
    assert "초안 [흐름] 매출이 12조원으로 늘었다." in caplog.text
    assert "초안 [실적]" not in caplog.text  # 통과한 줄은 찍지 않는다


@pytest.mark.spec("시스템 프롬프트: 지시문·입력 자료를 가리키는 말 출력 금지 강제 (개선사항 P0-6)")
def test_prompt_bans_prompt_words():
    assert "출력 금지 (반드시 지키세요" in SYSTEM_PROMPT
    for word in ("근거", "컨텍스트", "제공된 자료", "칸 목록", "3·4장에 따르면"):
        assert word in SYSTEM_PROMPT.split("출력 금지")[1]
    assert "언급되지 않았다" in SYSTEM_PROMPT  # 자료에 없는 내용은 빼고 쓴다
