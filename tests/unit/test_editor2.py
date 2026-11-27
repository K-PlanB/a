"""에디터 ② 검수 · ③ 덧붙임 · 루프 연결 단위 테스트 (function_spec/에디터2.md). 가짜 체인, 네트워크 없음."""

import logging
import re
from datetime import date, datetime

import pytest
from langchain_core.runnables import RunnableLambda

from src.editor2 import ReviewOutput, ReviewResult, append_review, build_review_input, review
from src.research_graph import build_research_graph
from src.schemas import (
    CompanyId,
    Disclosure,
    DisclosureExcerpt,
    DisclosureList,
    EditorResult,
    Evidence,
    FailedTask,
    FinancialData,
    NewsArticle,
    NewsSearchResult,
    ReportContext,
    ResearchState,
    Source,
    SourceResult,
    Task,
    WorkerResult,
)
from src.tools.disclosure_excerpt import split_chunks

NOW = datetime(2026, 11, 18, 9, 0)
RNO = "20261116001482"
BGN, END_ = date(2026, 10, 8), date(2026, 10, 15)
# 가짜 LLM 이 인용할 문장들. 인용 대조를 통과하도록 가짜 원문에 그대로 넣는다
QUOTES = [f"테스트용 인용 문장 {i}번입니다." for i in range(1, 5)]
BODY = " ".join(QUOTES)


def make_context():
    items = [
        Disclosure(
            rcept_no=RNO,
            rcept_dt=date(2026, 11, 16),
            report_nm="분기보고서 (2026.09)",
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
        market=SourceResult(source="KRX", collected_at=NOW, status="error"),
        disclosure=SourceResult(
            source="DART",
            collected_at=NOW,
            status="success",
            data=DisclosureList(bgn_de=BGN, end_de=END_, total_count=1, items=items),
        ),
        financial=SourceResult(source="DART", collected_at=NOW, status="error"),
        earnings_date=BGN,
    )


def task(i=1, item="이상 신호 원인", question=None):
    return Task(
        id=f"r1-t{i}",
        question=question or f"질문{i}",
        item=item,
        clue="단서",
        done_criteria="기준",
    )


def news(
    query="삼성전자 실적",
    url="https://n/1",
    d=date(2026, 10, 9),
    status="success",
    body=f"본문 {BODY}",
):
    return NewsSearchResult(
        query=query,
        bgn_de=BGN,
        end_de=END_,
        status=status,
        article=NewsArticle(
            title=f"기사 {url}",
            url=url,
            published_date=d,
            score=0.8,
            snippet="요약",
            raw_content=body,
        )
        if url
        else None,
    )


def disc(rno=RNO, focus="부문별", chunks=(0, 5), text=f"발췌문 {BODY}", status="success"):
    return DisclosureExcerpt(
        rcept_no=rno,
        focus=focus,
        status=status,
        method="embedding" if chunks else "whole",
        text=text if status == "success" else None,
        chunk_indices=list(chunks),
    )


def wr(t, *tool_results, status="done", error=None):
    return WorkerResult(task=t, status=status, tool_results=list(tool_results), error=error)


def state(*results, evidence=(), failed=(), round=0):
    return ResearchState(
        context=make_context(),
        round=round,
        results=list(results),
        evidence=list(evidence),
        failed=list(failed),
    )


class FakeChain:
    """작업 입력 → 판정. decide(text) 가 ReviewOutput/dict/예외를 돌려준다. 입력 기록."""

    def __init__(self, decide=None):
        self.inputs = []
        self.decide = decide or (lambda text: pass_all(text))

    def runnable(self):
        def run(inp):
            text = inp["review_input"]
            self.inputs.append(text)
            out = self.decide(text)
            if isinstance(out, Exception):
                raise out
            return out

        return RunnableLambda(run)


def n_results(text):
    return len(re.findall(r"^\[결과 \d+\]", text, flags=re.MULTILINE))


def pass_all(text):
    return ReviewOutput(
        verdicts=[
            {"no": i, "passed": True, "claim": "핵심", "quote": QUOTES[i - 1]}
            for i in range(1, n_results(text) + 1)
        ]
    )


def fail_all(text, reason="질문과 무관"):
    return ReviewOutput(
        verdicts=[
            {"no": i, "passed": False, "reason": reason} for i in range(1, n_results(text) + 1)
        ]
    )


def run(st, decide=None):
    fc = FakeChain(decide)
    return review(st, chain=fc.runnable()), fc


# ── 결과 없는 작업 ─────────────────────────────────────────────────────────


@pytest.mark.spec("결과 0개 작업 → LLM 없이 failed 1건, reason 에 시도 부분 없음")
def test_no_results_or_worker_error():
    t1, t2 = task(1), task(2, item="리스크")
    r, fc = run(state(wr(t1), wr(t2, status="error", error="작업자 LLM 호출 실패: X")))
    assert fc.inputs == []
    assert [(f.task_id, f.reason) for f in r.failed] == [
        ("r1-t1", "도구 결과 없음"),
        ("r1-t2", "작업자 오류: 작업자 LLM 호출 실패: X"),
    ]
    f2 = r.failed[1]
    assert (f2.section, f2.item, f2.question) == (4, "리스크", "질문2")
    assert r.evidence == []


@pytest.mark.spec("작업자 error 여도 받아 둔 결과는 검수 (결정 10)")
def test_worker_error_keeps_results():
    r, fc = run(state(wr(task(), news(), status="error", error="X")))
    assert r.failed == []  # 답을 찾았으니 재할당하지 않는다
    assert len(fc.inputs) == 1
    assert [e.task_id for e in r.evidence] == ["r1-t1"]


@pytest.mark.spec("LLM 요청 제한 시간 90초·SDK 재시도 1회 (결정 9)")
def test_chain_has_timeout(monkeypatch):
    import langchain_anthropic

    from src.editor2 import make_chain

    seen = {}

    class FakeChat:
        def __init__(self, **kw):
            seen.update(kw)

        def with_structured_output(self, *args, **kw):
            return RunnableLambda(lambda x: x)

    monkeypatch.setattr(langchain_anthropic, "ChatAnthropic", FakeChat)
    make_chain()
    assert (seen["timeout"], seen["max_retries"]) == (90, 1)


# ── 코드 판정 ──────────────────────────────────────────────────────────────


@pytest.mark.spec("코드 판정: 도구 실패·자료 없음·출처 없음을 구분 (결정 18)")
def test_no_source():
    broken = news(status="error", url=None)
    broken.error = "Tavily 키 오류 (401)"
    blank = disc(text="")
    results = [broken, news(status="empty", url=None), news(url=None), disc(status="error"), blank]
    r, fc = run(state(wr(task(), *results)))
    assert [f.reason for f in r.failed] == [
        "뉴스 '삼성전자 실적': 도구 실패 (Tavily 키 오류 (401))",
        "뉴스 '삼성전자 실적': 자료 없음",
        "뉴스 '삼성전자 실적': 출처 없음",
        f"공시 {RNO} (focus '부문별'): 도구 실패",
        f"공시 {RNO} (focus '부문별'): 출처 없음",
    ]
    assert fc.inputs == [] and r.evidence == []


@pytest.mark.spec("코드 판정: LLM 에는 코드 판정을 통과한 결과만")
def test_only_checked_results_to_llm():
    r, fc = run(state(wr(task(), news(status="error"), news(url="https://ok"))))
    assert n_results(fc.inputs[0]) == 1
    assert [e.source.url for e in r.evidence] == ["https://ok"]


@pytest.mark.spec("코드 판정: 뉴스 기간 밖 → failed / 날짜 없음 → 통과")
def test_period():
    late = wr(task(1), news(url="https://a", d=date(2026, 10, 20)))
    r, _ = run(state(late, wr(task(2), news(url="https://b", d=None))))
    assert [f.reason for f in r.failed] == ["뉴스 '삼성전자 실적': 기간 밖 기사 (2026-10-20)"]
    assert [e.source.url for e in r.evidence] == ["https://b"]


def old_evidence(source, quote=QUOTES[0], item="이상 신호 원인"):
    return Evidence(task_id="r0-t1", section=3, item=item, claim="c", quote=quote, source=source)


@pytest.mark.spec("같은 작업의 같은 자료는 한 번만 검수 (결정 16)")
def test_same_material_in_one_task():
    a = wr(task(), news(url="https://a"), news(query="다른 검색어", url="https://a"))
    r, fc = run(state(a))
    assert n_results(fc.inputs[0]) == 1
    assert len(r.evidence) == 1 and r.failed == []


@pytest.mark.spec("앞 작업에서 탈락한 자료도 다른 작업에서 통과, 순서와 무관 (결정 16)")
@pytest.mark.parametrize("reverse", [False, True])
def test_rejected_material_not_duplicate(reverse):
    results = [wr(task(1), news()), wr(task(2, item="리스크"), news())]
    if reverse:
        results.reverse()
    decide = lambda text: pass_all(text) if "4장 · 리스크" in text else fail_all(text)
    r, fc = run(state(*results), decide)
    assert len(fc.inputs) == 2
    assert [e.item for e in r.evidence] == ["리스크"]


@pytest.mark.spec("같은 자료라도 항목이 다르면 중복 아님 (결정 16)")
def test_other_item_not_duplicate():
    r, _ = run(state(wr(task(1), news()), wr(task(2, item="리스크"), news())))
    assert [e.item for e in r.evidence] == ["이상 신호 원인", "리스크"]


@pytest.mark.spec("같은 항목·같은 자료라도 인용이 다르면 중복 아님 (결정 16)")
def test_other_quote_not_duplicate():
    def decide(text):
        quote = QUOTES[0] if "질문1" in text else QUOTES[1]
        return {"verdicts": [{"no": 1, "passed": True, "claim": "핵심", "quote": quote}]}

    r, _ = run(state(wr(task(1), news()), wr(task(2), news())), decide)
    assert [e.quote for e in r.evidence] == QUOTES[:2]


@pytest.mark.spec("항목·자료·인용이 겹치면 중복: 이번 라운드와 기존 evidence (결정 16)")
def test_duplicate_evidence():
    r, _ = run(state(wr(task(1), news()), wr(task(2), news())))
    assert [e.task_id for e in r.evidence] == ["r1-t1"]

    old = old_evidence(Source(type="news", title="t", url="https://old"))
    r, _ = run(state(wr(task(1), news(url="https://old")), evidence=[old]))
    assert r.evidence == []


@pytest.mark.spec("공시 조각이 달라도 같은 인용이면 중복 (결정 16)")
def test_duplicate_disclosure_quote():
    r, _ = run(state(wr(task(1), disc(chunks=(0, 5))), wr(task(2), disc(chunks=(0, 9)))))
    assert len(r.evidence) == 1


@pytest.mark.spec("옛 인용이 들어 있어도 새 구간은 검수·통과 (결정 16)")
def test_old_quote_does_not_block_new_part():
    old = old_evidence(
        Source(type="disclosure", title="분기보고서", rcept_no=RNO), quote="DS 부문 영업이익 증가"
    )
    tr = disc(chunks=(0, 7), text=f"DS 부문 영업이익 증가 {BODY}")
    r, fc = run(state(wr(task(), tr), evidence=[old]))
    assert len(fc.inputs) == 1
    assert [e.quote for e in r.evidence] == [QUOTES[0]]


TITLE = "미국 기술주 덮친 AI 투자 우려... 삼성전자·SK하이닉스 반등에도 걸림돌"


def titled(url, title=TITLE, body=BODY, d=date(2026, 10, 9)):
    n = news(url=url, body=body, d=d)
    n.article.title = title
    return n


@pytest.mark.spec("URL 만 다른 같은 기사 → 중복 (결정 17)")
def test_same_article_other_url():
    r, _ = run(state(wr(task(1), titled("https://g/1")), wr(task(2), titled("https://g/2"))))
    assert [e.source.url for e in r.evidence] == ["https://g/1"]


@pytest.mark.spec("URL 만 다른 같은 기사 → 항목이 달라도 출처는 처음 것으로 통일 (결정 17)")
def test_same_article_source_unified():
    results = [wr(task(1), titled("https://g/1")), wr(task(2, "리스크"), titled("https://g/2"))]
    r, _ = run(state(*results))
    assert [e.source.url for e in r.evidence] == ["https://g/1", "https://g/1"]


@pytest.mark.spec("짧은 제목·다른 날짜·날짜 없음·다른 본문이면 합치지 않음 (결정 17)")
@pytest.mark.parametrize(
    "second",
    [
        {"title": "CEOSCOREDAILY"},
        {"d": date(2026, 10, 10)},
        {"d": None},
        {"body": f"다른 매체의 기사. {QUOTES[1]}"},
    ],
)
def test_different_article_not_merged(second):
    first = titled("https://a", title=second.get("title", TITLE))
    other = titled("https://b", **second)

    def decide(text):
        quote = QUOTES[1] if "https://b" in text else QUOTES[0]
        return {"verdicts": [{"no": 1, "passed": True, "claim": "핵심", "quote": quote}]}

    r, _ = run(state(wr(task(1), first), wr(task(2), other)), decide)
    assert [e.source.url for e in r.evidence] == ["https://a", "https://b"]


# ── LLM 판정 ───────────────────────────────────────────────────────────────


@pytest.mark.spec(
    "LLM 판정 통과 → evidence (claim·quote 는 LLM, source·task_id·section·item 은 코드)"
)
def test_pass_builds_evidence():
    t = task(1, item="리스크")
    r, _ = run(state(wr(t, news(url="https://a"), disc())))
    e1, e2 = r.evidence
    assert (e1.task_id, e1.section, e1.item, e1.claim, e1.quote) == (
        "r1-t1",
        4,
        "리스크",
        "핵심",
        QUOTES[0],
    )
    assert e1.source == Source(
        type="news", title="기사 https://a", url="https://a", published_date=date(2026, 10, 9)
    )
    assert e2.source == Source(type="disclosure", title="분기보고서 (2026.09)", rcept_no=RNO)
    assert r.failed == []


@pytest.mark.spec("공시명은 공시 목록에서 찾아 넣고, 없으면 '공시 {접수번호}'")
def test_disclosure_title_strips_spaces():
    ctx = make_context()
    ctx.disclosure.data.items[0].report_nm = "장래사업ㆍ경영계획(공정공시)          "
    from src.editor2 import disclosure_title

    assert disclosure_title(RNO, ctx) == "장래사업ㆍ경영계획(공정공시)"


@pytest.mark.spec("공시명은 공시 목록에서 찾아 넣고, 없으면 '공시 {접수번호}'")
def test_disclosure_title_fallback():
    from src.editor2 import disclosure_title

    assert disclosure_title("20261029000539", make_context()) == "공시 20261029000539"


ANNUAL, OLD_Q = "20260310002820", "20260515000001"


def context_with_financial():
    """기준 분기 2026년 3분기 + 목록 밖 사업보고서(보여 줌)·1분기 보고서(안 보여 줌)."""
    q3 = {"bsns_year": 2026, "reprt_code": "11014", "quarter": 3}
    q1 = {"bsns_year": 2026, "reprt_code": "11013", "quarter": 1}
    fy = {"bsns_year": 2025, "reprt_code": "11011", "quarter": 4}
    data = FinancialData(
        latest=q3,
        quarters=[q3],
        annual=fy,
        reports=[
            {**p, "fs_div": "CFS", "rcept_no": rno, "rows": []}
            for p, rno in ((fy, ANNUAL), (q1, OLD_Q), (q3, RNO))
        ],
    )
    ctx = make_context()
    ctx.financial = SourceResult(source="DART", collected_at=NOW, status="success", data=data)
    return ctx


@pytest.mark.spec("LLM 입력에 기준 분기와 공시의 연도·분기 (결정 11)")
def test_review_input_has_period():
    ctx = context_with_financial()
    text = build_review_input(task(), [disc(rno=ANNUAL)], ctx)
    assert "[기준 분기] 2026년 3분기" in text
    assert "공시명: 사업보고서 (2025년)" in text
    assert "분기보고서 (2026년 1분기)" in build_review_input(task(), [disc(rno=OLD_Q)], ctx)
    assert "[기준 분기] 알 수 없음" in build_review_input(task(), [disc()], make_context())


@pytest.mark.spec("프롬프트: 원인 작업은 기준 분기의 원인만 통과, 4장에는 적용 안 함 (결정 11)")
def test_prompt_period_rule():
    from src.editor2 import SYSTEM_PROMPT

    assert "[기준 분기] 실적의 원인이어야 통과" in SYSTEM_PROMPT
    assert "기준 4도 적용하지 않습니다" in SYSTEM_PROMPT
    # "기간은 판단하지 마세요"라는 옛 문구가 남으면 기준 4와 충돌한다
    assert "출처·기사 발행일·중복은 코드가 확인" in SYSTEM_PROMPT


@pytest.mark.spec("작업자에게 보여 주지 않은 접수번호 → LLM 없이 failed (결정 12)")
def test_rcept_not_shown():
    r, fc = run(state(wr(task(), disc(rno="20200101000001"))))
    assert fc.inputs == [] and r.evidence == []
    assert [f.reason for f in r.failed] == [
        "공시 20200101000001 (focus '부문별'): 목록 밖 접수번호"
    ]


@pytest.mark.spec("허용 접수번호 = 작업자 프롬프트에 보여 준 접수번호 (결정 12)")
def test_allowed_same_as_worker_prompt():
    from src.editor2 import allowed_rcepts
    from src.worker import build_worker_prompt

    ctx = context_with_financial()
    shown = set(re.findall(r"(?<!\d)\d{14}(?!\d)", build_worker_prompt(task(), ctx)))
    assert allowed_rcepts(ctx) == shown == {RNO, ANNUAL}


@pytest.mark.spec(
    "LLM 판정 실패 → failed (question 과 reason 의 시도 부분은 코드, 사유 부분은 LLM)"
)
def test_fail_builds_failed():
    t = task(5, item="투자 포인트", question="자사주 처분 목적과 시장 평가는?")
    r, _ = run(
        state(wr(t, news(query="삼성전자 자사주 처분"), disc(focus="처분금액"))),
        decide=lambda text: fail_all(text, "실적 기사라 질문과 무관"),
    )
    assert [f.model_dump() for f in r.failed] == [
        {
            "task_id": "r1-t5",
            "section": 4,
            "item": "투자 포인트",
            "question": "자사주 처분 목적과 시장 평가는?",
            "reason": "뉴스 '삼성전자 자사주 처분': 실적 기사라 질문과 무관",
        },
        {
            "task_id": "r1-t5",
            "section": 4,
            "item": "투자 포인트",
            "question": "자사주 처분 목적과 시장 평가는?",
            "reason": f"공시 {RNO} (focus '처분금액'): 실적 기사라 질문과 무관",
        },
    ]


@pytest.mark.spec("LLM 입력: 코드 판정 통과 결과만, 작업 질문·항목·기업명·본문")
def test_review_input_contents():
    t = task(1, item="리스크", question="리스크 요인은?")
    text = build_review_input(
        t, [news(url="https://a", body="기사 본문 전체"), disc()], make_context()
    )
    for s in (
        "리스크 요인은?",
        "4장 · 리스크",
        "삼성전자",
        "[결과 1] 뉴스",
        "https://a",
        "기사 본문 전체",
    ):
        assert s in text
    assert "[결과 2] 공시" in text and "분기보고서 (2026.09)" in text and "발췌문" in text
    # partial 뉴스(본문 없음)는 요약을 보여 준다
    p = news(url="https://p", body=None, status="partial")
    assert "요약" in build_review_input(t, [p], make_context())


@pytest.mark.spec("작업마다 LLM 1번 (작업들은 함께 부름)")
def test_one_call_per_task():
    r, fc = run(
        state(wr(task(1), news(url="https://a"), disc()), wr(task(2), news(url="https://b")))
    )
    assert len(fc.inputs) == 2
    assert len(r.evidence) == 3


@pytest.mark.spec("LLM 1회 실패 후 성공 → 정상")
def test_llm_retry_then_success():
    calls = {"n": 0}

    def decide(text):
        calls["n"] += 1
        return RuntimeError("boom") if calls["n"] == 1 else pass_all(text)

    r, fc = run(state(wr(task(), news())), decide)
    assert len(fc.inputs) == 2 and len(r.evidence) == 1 and r.failed == []


@pytest.mark.spec("LLM 2회 실패 → 그 작업 결과 모두 failed('검수 실패'), 다른 작업은 정상")
def test_llm_two_failures_only_that_task(caplog):
    def decide(text):
        return RuntimeError("secret-boom") if "질문1" in text else pass_all(text)

    with caplog.at_level(logging.WARNING):
        r, _ = run(
            state(wr(task(1), news(url="https://a"), disc()), wr(task(2), news(url="https://b"))),
            decide,
        )
    assert [f.reason for f in r.failed] == [
        "뉴스 '삼성전자 실적': 검수 실패",
        f"공시 {RNO} (focus '부문별'): 검수 실패",
    ]
    assert [e.task_id for e in r.evidence] == ["r1-t2"]
    assert "secret-boom" not in caplog.text


@pytest.mark.spec("결과 번호 누락 → failed('검수 누락') / 통과인데 claim·quote 없음 → failed")
def test_missing_verdicts():
    def decide(text):
        return {"verdicts": [{"no": 1, "passed": True, "claim": "c", "quote": None}]}

    r, _ = run(state(wr(task(), news(url="https://a"), news(query="b", url="https://b"))), decide)
    assert [f.reason for f in r.failed] == [
        "뉴스 '삼성전자 실적': 근거 문장 없음",
        "뉴스 'b': 검수 누락",
    ]


@pytest.mark.spec("예외를 밖으로 던지지 않는다")
def test_garbage_output_no_exception():
    r, _ = run(state(wr(task(), news())), decide=lambda text: {"엉뚱한": "출력"})
    assert [f.reason for f in r.failed] == ["뉴스 '삼성전자 실적': 검수 실패"]


# ── ③ 덧붙임 ───────────────────────────────────────────────────────────────


@pytest.mark.spec("③: evidence·failed 누적 / results 비움 / round + 1")
def test_append_review():
    old_e = Evidence(
        task_id="r1-t1",
        section=3,
        item="이상 신호 원인",
        claim="c",
        quote="q",
        source=Source(type="news", title="t", url="u"),
    )
    old_f = FailedTask(task_id="r1-t2", section=4, item="리스크", question="q", reason="r")
    new_e = old_e.model_copy(update={"task_id": "r2-t1"})
    new_f = old_f.model_copy(update={"task_id": "r2-t2"})
    st = state(wr(task(), news()), evidence=[old_e], failed=[old_f], round=1)
    up = append_review(st, ReviewResult(evidence=[new_e], failed=[new_f]))
    assert [e.task_id for e in up["evidence"]] == ["r1-t1", "r2-t1"]
    assert [f.task_id for f in up["failed"]] == ["r1-t2", "r2-t2"]
    assert up["results"] is None  # 비우기 신호 (reducer 가 [] 로 바꿈)
    assert up["round"] == 2


# ── 루프 연결 ──────────────────────────────────────────────────────────────


@pytest.mark.spec(
    "그래프: 1라운드 → review → editor(2라운드) → … → review 후 round 3 이면 에디터 ① 없이 END, 2라운드 에디터 ① 입력에 1라운드 evidence·failed"
)
def test_full_loop_two_rounds():
    seen_by_editor = []

    def fake_editor(st):
        seen_by_editor.append((st.round, len(st.evidence), len(st.failed), len(st.results)))
        n = st.round + 1
        return EditorResult(
            sufficient=False,
            tasks=[
                Task(
                    id=f"r{n}-t1",
                    question="원인",
                    item="이상 신호 원인",
                    clue="c",
                    done_criteria="d",
                ),
                Task(id=f"r{n}-t2", question="리스크", item="리스크", clue="c", done_criteria="d"),
            ],
        )

    def fake_worker(t, ctx):
        if t.item == "리스크":
            return WorkerResult(task=t, status="done")  # 결과 없음 → failed
        return WorkerResult(task=t, status="done", tool_results=[news(url=f"https://{t.id}")])

    fc = FakeChain()
    g = build_research_graph(
        editor=fake_editor,
        worker=fake_worker,
        reviewer=lambda st: review(st, chain=fc.runnable()),
        writer=lambda st: None,  # 3·4장 작성은 이 테스트 대상이 아님 (실제 LLM 을 부르지 않게)
    )
    out = g.invoke(ResearchState(context=make_context()))
    # (round, evidence 수, failed 수, results 수): 2라운드 에디터는 1라운드 결과를 보고, results 는 비어 있다
    # round 3 이 되면 ③ 다음에 바로 끝나므로 에디터 ①은 3번만 불린다
    assert seen_by_editor == [(0, 0, 0, 0), (1, 1, 1, 0), (2, 2, 2, 0)]
    assert out["round"] == 3
    assert [e.task_id for e in out["evidence"]] == ["r1-t1", "r2-t1", "r3-t1"]
    assert [f.task_id for f in out["failed"]] == ["r1-t2", "r2-t2", "r3-t2"]
    assert out["results"] == []
    assert all(e.item == "이상 신호 원인" and e.section == 3 for e in out["evidence"])


@pytest.mark.spec(
    "프롬프트: 항목 이름이 아니라 질문·단서 기준으로 판정, '이상 신호 원인' 작업은 원인 담긴 자료만 통과 (결정 7·8)"
)
def test_prompt_judge_by_question_and_cause():
    from src.editor2 import SYSTEM_PROMPT

    # 결정 7: 질문·단서 기준 (신호 없을 때 붙은 '이상 신호 원인' 이름만 보고 떨어뜨리지 않게)
    assert "맡긴 질문과 단서에 답하는" in SYSTEM_PROMPT
    assert "항목 이름만 보고 판정하지 마세요" in SYSTEM_PROMPT
    assert "체크리스트 항목에 답하는" not in SYSTEM_PROMPT
    # 결정 8: 원인 있는 자료만, 수치만 전하면 실패, 4장 작업에는 적용 안 함
    assert '"이상 신호 원인"인 작업은 원인이 담긴 자료만 통과' in SYSTEM_PROMPT
    assert "원인 없음 (수치만 전함)" in SYSTEM_PROMPT
    assert "투자 포인트·리스크 작업에는 이 기준을 적용하지 않습니다" in SYSTEM_PROMPT


@pytest.mark.spec(
    "item '이상 신호 원인' → Evidence·FailedTask 에 그대로 / 옛 이름 '실적 원인' → 검증 실패"
)
def test_item_renamed_in_evidence():
    from pydantic import ValidationError

    from src.schemas import FailedTask

    f = FailedTask(task_id="r1-t1", section=3, item="이상 신호 원인", question="q", reason="r")
    assert f.item == "이상 신호 원인"
    with pytest.raises(ValidationError):
        FailedTask(task_id="r1-t1", section=3, item="실적 원인", question="q", reason="r")


# ── 저장 전 확인 (결정 13·14·15) ───────────────────────────────────────────


def verdict(no=1, passed=True, claim="메모리 가격 상승이 원인", quote=QUOTES[0]):
    return {"no": no, "passed": passed, "reason": "무관", "claim": claim, "quote": quote}


def decide_with(*verdicts):
    return lambda text: {"verdicts": list(verdicts)}


@pytest.mark.spec("같은 번호 판정 2개 → 실패 (결정 13)")
def test_duplicate_verdict_no():
    r, _ = run(state(wr(task(), news())), decide_with(verdict(passed=False), verdict()))
    assert r.evidence == []
    assert [f.reason for f in r.failed] == ["뉴스 '삼성전자 실적': 검수 번호 중복"]


@pytest.mark.spec("범위 밖 판정 번호 → 그 작업 판정 전부 실패 (결정 13)")
@pytest.mark.parametrize("numbers", [(0, 1), (1, 3)])
def test_verdict_no_out_of_range(numbers):
    st = state(wr(task(), news(url="https://a"), news(url="https://b")))
    r, _ = run(st, decide_with(*[verdict(no=n) for n in numbers]))
    assert r.evidence == []
    assert [f.reason.split(": ")[1] for f in r.failed] == ["검수 번호 오류"] * 2


@pytest.mark.spec("인용이 원문에 없으면 실패 (결정 14)")
@pytest.mark.parametrize(
    ("body", "quote"),
    [
        ("메모리 가격 상승으로 이익이 늘었다.", "환율 상승으로 이익이 늘었다."),
        ("영업이익은 104억원을 기록했다.", "4억원을 기록했다고 밝혔다."),
        ("메모리 가격 상승으로 이익이 늘었다.", "메모리 가격 상승으로…늘었다."),
    ],
)
def test_quote_not_in_body(body, quote):
    r, _ = run(state(wr(task(), news(body=body))), decide_with(verdict(quote=quote)))
    assert r.evidence == []
    assert [f.reason for f in r.failed] == ["뉴스 '삼성전자 실적': 인용이 원문에 없음"]


@pytest.mark.spec("제목만 인용하면 실패 (결정 14)")
def test_quote_from_title():
    n = news(body="본문에는 다른 이야기만 있습니다.")
    n.article.title = "메모리 가격 급등에 삼성전자 이익 급증"
    r, _ = run(state(wr(task(), n)), decide_with(verdict(quote=n.article.title)))
    assert r.evidence == []


@pytest.mark.spec("본문이 없으면 검색 요약과 대조, 말줄임 양쪽은 이어진 문장이 아님 (결정 14)")
def test_quote_in_snippet():
    n = news(body=None, status="partial")
    n.article.snippet = "메모리 가격이 크게 올랐다 ... 영업이익이 함께 늘었다"
    ok, _ = run(state(wr(task(), n)), decide_with(verdict(quote="영업이익이 함께 늘었다")))
    joined = "메모리 가격이 크게 올랐다 영업이익이 함께 늘었다"
    bad, _ = run(state(wr(task(), n)), decide_with(verdict(quote=joined)))
    assert len(ok.evidence) == 1 and bad.evidence == []


def long_text():
    return " ".join(f"{i}번째 사업부의 매출이 늘었다." for i in range(400))


@pytest.mark.spec("공시 연속 조각의 경계에 걸친 인용은 통과 (결정 14)")
def test_quote_across_adjacent_chunks():
    text = long_text()
    chunks = split_chunks(text)
    tr = disc(chunks=(0, 1), text=f"{chunks[0]}\n{chunks[1]}")
    quote = text[850:1150]  # 겹친 100자(900~1000)를 가로지른다
    quote = quote[quote.index(" ") + 1 : quote.rindex(" ")]
    r, _ = run(state(wr(task(), tr)), decide_with(verdict(quote=quote)))
    assert len(r.evidence) == 1


@pytest.mark.spec("떨어진 공시 조각을 이어 붙인 인용은 실패 (결정 14)")
def test_quote_across_distant_chunks():
    chunks = split_chunks(long_text())
    tr = disc(chunks=(0, 3), text=f"{chunks[0]}\n{chunks[3]}")
    # 그냥 이어 붙인 문장 · 연속 조각처럼 100자를 걷고 이어 붙인 문장 둘 다 가짜다
    for tail in (chunks[3][:25], chunks[3][100:125]):
        quote = chunks[0][-25:] + tail
        r, _ = run(state(wr(task(), tr)), decide_with(verdict(quote=quote)))
        assert r.evidence == []


@pytest.mark.spec("claim 은 숫자가 있어도 LLM 이 쓴 그대로 (결정 20)")
@pytest.mark.parametrize(
    "claim", ["3분기에 개선", "4분기 HBM4 판매 확대", "영업이익 80억원", "메모리 가격 상승이 원인"]
)
def test_claim_kept(claim):
    r, _ = run(state(wr(task(), news())), decide_with(verdict(claim=claim)))
    assert (r.evidence[0].claim, r.evidence[0].quote) == (claim, QUOTES[0])


@pytest.mark.spec("통과인데 claim 이 공백뿐 → failed")
def test_blank_claim():
    r, _ = run(state(wr(task(), news())), decide_with(verdict(claim="  ")))
    assert [f.reason for f in r.failed] == ["뉴스 '삼성전자 실적': 근거 문장 없음"]


@pytest.mark.spec("프롬프트: 인용은 문장째, claim 숫자 금지 지시는 없음 (결정 14·20)")
def test_prompt_quote_rules():
    from src.editor2 import SYSTEM_PROMPT

    assert "quote 는 코드가 원문과" in SYSTEM_PROMPT
    assert "claim 에는 숫자를 쓰지 마세요" not in SYSTEM_PROMPT


# ── 실패 기록 (결정 19) ────────────────────────────────────────────────────


@pytest.mark.spec("답을 하나라도 찾은 작업은 failed 에 없음 (결정 19)")
def test_answered_task_not_failed():
    results = wr(task(), news(url="https://a"), news(url="https://b"), news(status="error"))
    r, _ = run(state(results), decide_with(verdict(1), verdict(2, passed=False)))
    assert len(r.evidence) == 1 and r.failed == []


@pytest.mark.spec("중복으로 끝난 작업도 답을 찾은 것 (결정 19)")
def test_duplicate_is_answered():
    r, _ = run(state(wr(task(1), news()), wr(task(2), news())))
    assert len(r.evidence) == 1 and r.failed == []


@pytest.mark.spec("답을 못 찾은 작업은 작업자 오류와 결과별 사유를 모두 남김 (결정 19)")
def test_unanswered_keeps_all_reasons():
    r, _ = run(state(wr(task(), news(), status="error", error="X")), fail_all)
    assert [f.reason for f in r.failed] == ["작업자 오류: X", "뉴스 '삼성전자 실적': 질문과 무관"]


def retry_state(retry_of="r1-t1", item="이상 신호 원인"):
    """1라운드 실패 2건이 있고, 2라운드에서 재시도 작업이 자료 1개를 가져온 상태."""
    old = [
        FailedTask(task_id=i, section=3, item="이상 신호 원인", question="q", reason="r")
        for i in ("r1-t1", "r1-t9")
    ]
    retry = Task(
        id="r2-t1", question="다시", item=item, clue="c", done_criteria="d", retry_of=retry_of
    )
    return state(wr(retry, news()), failed=old, round=1)


@pytest.mark.spec("③: 재시도가 답을 찾으면 원래 실패를 뺌 (결정 19)")
def test_retry_success_clears_old_failure():
    st = retry_state()
    r, _ = run(st)
    assert [f.task_id for f in append_review(st, r)["failed"]] == ["r1-t9"]


@pytest.mark.spec("③: 재시도가 실패했거나 항목이 다르면 원래 실패를 남김 (결정 19)")
def test_retry_keeps_old_failure():
    st = retry_state()
    r, _ = run(st, fail_all)
    assert [f.task_id for f in append_review(st, r)["failed"]] == ["r1-t1", "r1-t9", "r2-t1"]

    st = retry_state(item="리스크")
    r, _ = run(st)
    assert [f.task_id for f in append_review(st, r)["failed"]] == ["r1-t1", "r1-t9"]


# ── 탈락 수 (결정 21) ──────────────────────────────────────────────────────


@pytest.mark.spec("탈락 수: 코드·LLM·인용 탈락을 세고 답을 찾은 작업 것도 포함 (결정 21)")
def test_rejected_count():
    results = [news(url=f"https://{i}") for i in range(3)]
    st = state(wr(task(), *results, news(status="error")))
    bad_quote = verdict(3, quote="원문에 전혀 없는 문장입니다.")
    r, _ = run(st, decide_with(verdict(1), verdict(2, passed=False), bad_quote))
    assert (len(r.evidence), r.failed, r.rejected) == (1, [], 3)
    assert append_review(st, r)["rejected"] == 3


@pytest.mark.spec("탈락 수: 검수 실패는 세고, 중복·결과 없음·작업자 오류는 안 셈 (결정 21)")
def test_rejected_count_edges():
    r, _ = run(state(wr(task(), news())), lambda text: RuntimeError("boom"))
    assert r.rejected == 1
    r, _ = run(state(wr(task(1)), wr(task(2), status="error", error="X")))
    assert r.rejected == 0
    r, _ = run(state(wr(task(1), news()), wr(task(2), news())))
    assert r.rejected == 0


@pytest.mark.spec("탈락 수가 그래프 상태까지 전달 (결정 21)")
def test_rejected_in_graph_state():
    g = build_research_graph(
        editor=lambda st: EditorResult(sufficient=st.round > 0, tasks=[] if st.round else [task()]),
        worker=lambda t, c: wr(t, news(status="error")),
        writer=lambda st: None,
        summarizer=lambda st: None,
    )
    assert g.invoke(ResearchState(context=make_context()))["rejected"] == 1
