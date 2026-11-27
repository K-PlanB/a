"""리서치 루프 에디터 ② 검수 + ③ 덧붙임 (function_spec/에디터2.md).

작업자들이 모은 results(작업별 도구 결과 원문)를 도구 결과 하나하나 검수해
통과하면 근거(Evidence), 실패하면 실패(FailedTask)로 나눈다.

    결과 0개 작업 → LLM 없이 failed 1건 (작업자 error 여도 받아 둔 결과는 검수)
    도구 결과마다 코드 판정 (출처 · 기간) → 떨어지면 failed
    남은 결과는 작업마다 LLM 1번 (질문에 답하나 · 대상 기업 · 원인 · 기준 분기)
    LLM 통과분은 코드가 다시 확인 (판정 번호 · 인용이 원문에 있나 · 중복) → evidence / failed
    답(통과·중복)을 하나라도 찾은 작업의 실패 사유는 failed 에 남기지 않는다
    ③ 덧붙임: evidence·failed 누적(해결된 옛 실패는 뺌), results 비움, round + 1

- 숫자·날짜·URL 처럼 코드로 확인되는 것은 LLM 에 맡기지 않는다 ("숫자·판정은 코드")
- Source·task_id·section·item·question 과 reason 의 시도 부분은 코드가 채운다 (LLM 이 출처를 못 지어냄)
- 예외를 밖으로 던지지 않는다. LLM 이 2번 실패하면 그 작업 결과는 모두 failed("검수 실패")
"""

from __future__ import annotations

import logging
import re
from typing import Any

from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import Runnable
from pydantic import BaseModel, Field

from src.quote_match import normalize, quote_in_source
from src.schemas import (
    Evidence,
    FailedTask,
    NewsSearchResult,
    ReportContext,
    ResearchState,
    Source,
    Task,
    ToolResult,
)
from src.tools.disclosure_excerpt import CHUNK_OVERLAP, JOIN_SEP

logger = logging.getLogger(__name__)

MODEL = "claude-sonnet-5-5"  # 에디터 ①과 같은 모델
MIN_TITLE = 15  # 이보다 짧은 제목(사이트명 등)으로는 같은 기사인지 따지지 않는다
LLM_ATTEMPTS = 2  # 최초 1회 + 재시도 1회
LLM_TIMEOUT = 90  # 요청 1번 제한(초). 없으면 무응답일 때 리포트 전체가 멈춘다 (결정 9)
SDK_RETRIES = 1  # SDK 안쪽 재시도 (최악: 90초 x 2번 x LLM_ATTEMPTS = 약 6분)


class Verdict(BaseModel):
    """LLM 이 도구 결과 1개에 내린 판정."""

    no: int  # 입력에 붙인 결과 번호 (1부터)
    passed: bool
    reason: str | None = None  # 실패 사유 (passed=false 일 때)
    claim: str | None = None  # 근거의 핵심 한두 문장 (passed=true 일 때)
    quote: str | None = None  # 원문 그대로 1~3문장 (passed=true 일 때)


class ReviewOutput(BaseModel):
    """LLM 구조화 출력: 작업 1개의 결과 번호별 판정."""

    verdicts: list[Verdict]


class ReviewResult(BaseModel):
    """에디터 ② 출력. ③ 덧붙임이 상태에 넣는다."""

    evidence: list[Evidence] = Field(default_factory=list)
    failed: list[FailedTask] = Field(default_factory=list)
    # 재시도가 답을 찾아 더는 재할당할 필요 없는 옛 실패: (task_id, item)
    resolved: set[tuple[str, str]] = Field(default_factory=set)
    rejected: int = 0  # 탈락한 도구 결과 수. failed 에서 빠진 것도 센다 (표시용, 결정 21)


SYSTEM_PROMPT = """당신은 기업 분석 리포트의 리서치 에디터(검수 담당)입니다.
작업자가 작업 1개를 위해 모아 온 자료(뉴스 기사·공시 발췌)를 결과 번호마다 검수합니다.

판정 기준 (모두 맞아야 통과):
1. 맡긴 질문과 단서에 답하는 내용이 있는가
   체크리스트 항목 이름만 보고 판정하지 마세요. 질문·단서 기준입니다.
   예: 항목이 "이상 신호 원인"이어도 질문이 최근 실적의 원인을 묻는다면, 그 답이 있으면 통과입니다.
2. 대상 기업 이야기인가 (다른 회사·업계 일반 이야기만 있으면 실패)
3. 체크리스트 항목이 "이상 신호 원인"인 작업은 원인이 담긴 자료만 통과
   실적·주가 수치나 증감만 전하고 왜 그런지가 없으면 실패입니다. 이때 reason 은 "원인 없음 (수치만 전함)".
   (투자 포인트·리스크 작업에는 이 기준을 적용하지 않습니다)
4. 체크리스트 항목이 "이상 신호 원인"인 작업은 [기준 분기] 실적의 원인이어야 통과
   다른 연도·분기 실적의 원인만 담긴 자료는 실패입니다. 이때 reason 은 "기준 분기 아님".
   과거 실적을 비교로만 언급하는 자료는 괜찮습니다. [기준 분기]가 "알 수 없음"이면 이 기준은 건너뜁니다.
   (투자 포인트·리스크 작업에는 기준 4도 적용하지 않습니다)
출처·기사 발행일·중복은 코드가 확인하니 판단하지 마세요.

출력 (결과 번호마다 하나):
- 통과: passed=true, claim 에 그 자료가 질문에 답하는 핵심을 한두 문장으로,
  quote 에 그 근거가 되는 원문 문장을 1~3문장 그대로(고치지 말고) 옮기세요.
- 실패: passed=false, reason 에 실패 사유를 짧게 쓰세요 (검색어·공시 번호는 쓰지 않아도 됩니다).
- quote 는 코드가 원문과 글자로 대조합니다. 제목이 아닌 본문·발췌문에서 문장째 옮기고,
  말줄임(…)·번역·단어 교체를 하지 마세요. 외국어 원문이면 외국어 그대로 옮깁니다.
- 한 자료에서 근거는 1개만 뽑습니다. 같은 항목 근거가 여럿이면 claim 에 함께 적으세요.
- claim 과 reason 은 한국어로 작성하세요."""


# ---------------------------------------------------------------------------
# 외부 호출
# ---------------------------------------------------------------------------


def make_chain() -> Runnable:
    """에디터 ② LCEL 체인: 프롬프트 | Claude(구조화 출력). 호출할 때 만든다 (import 시 키 불필요)."""
    from langchain_anthropic import ChatAnthropic  # 운영에서만 필요 → 지연 import

    prompt = ChatPromptTemplate.from_messages(
        [("system", SYSTEM_PROMPT), ("human", "{review_input}")]
    )
    llm = ChatAnthropic(
        model=MODEL,
        max_tokens=8000,
        timeout=LLM_TIMEOUT,
        max_retries=SDK_RETRIES,
        # 안전 분류기가 거절하면 서버가 다른 모델로 대신 처리 (에디터 ①과 같은 설정)
        betas=["server-side-fallback-2026-07-01"],
        model_kwargs={"fallbacks": "default"},
    )
    # Sonnet 5.5 는 강제 tool_choice 를 막으므로 json_schema 구조화 출력을 쓴다
    return prompt | llm.with_structured_output(ReviewOutput, method="json_schema")


# ---------------------------------------------------------------------------
# 에디터 ②
# ---------------------------------------------------------------------------


def review(state: ResearchState, *, chain: Runnable | None = None) -> ReviewResult:
    """results 를 도구 결과 단위로 검수해 evidence / failed 로 나눈다. 예외를 던지지 않는다."""
    out = ReviewResult()
    allowed = allowed_rcepts(state.context)
    jobs: list[tuple[Task, list[ToolResult]]] = []  # LLM 에 보낼 (작업, 코드 판정 통과 결과들)

    for wr in state.results:
        task = wr.task
        # 1) 작업자 오류는 사유만 남긴다. 그 전에 받아 둔 결과는 아래에서 그대로 검수한다 (결정 10)
        if wr.status == "error":
            out.failed.append(_failed(task, f"작업자 오류: {wr.error}"))
        elif not wr.tool_results:
            out.failed.append(_failed(task, "도구 결과 없음"))
        # 2) 도구 결과마다 코드 판정 (출처 · 기간). 근거 중복은 LLM 판정 뒤에 본다 (결정 16)
        candidates, taken = [], set()
        for tr in wr.tool_results:
            why = _code_check(tr, allowed)
            if why:
                out.rejected += 1
                out.failed.append(_failed(task, f"{attempt_of(tr)}: {why}"))
            elif _material_key(tr) not in taken:  # 같은 작업 안의 같은 자료는 한 번만 검수
                taken.add(_material_key(tr))
                candidates.append(tr)
        if candidates:
            jobs.append((task, candidates))

    if not jobs:
        return out

    # 3) 작업마다 LLM 1번, 작업들은 동시에 (batch). 실패하면 그 작업만 1회 다시
    inputs = [{"review_input": build_review_input(t, c, state.context)} for t, c in jobs]
    outputs = _batch_with_retry(chain or make_chain(), inputs)
    answered: dict[str, Task] = {}  # 답을 찾은 작업 (통과 또는 중복)

    for (task, candidates), verdicts in zip(jobs, outputs, strict=True):
        if verdicts is None:  # 2번 다 실패 → 다음 라운드에 다시 맡길 수 있게 실패로
            out.rejected += len(candidates)
            out.failed += [_failed(task, f"{attempt_of(tr)}: 검수 실패") for tr in candidates]
            continue
        for no, tr in enumerate(candidates, start=1):
            # LLM 이 통과라고 해도 저장 전에 코드가 확인한다
            why = _verdict_error(verdicts.verdicts, no, len(candidates), tr)
            if why:
                out.rejected += 1
                out.failed.append(_failed(task, f"{attempt_of(tr)}: {why}"))
                continue
            v = next(v for v in verdicts.verdicts if v.no == no)
            # 같은 자료의 근거가 이미 있으면 출처는 처음 것으로 통일 (결정 17)
            known = [*state.evidence, *out.evidence]
            source = canonical_source(tr, source_of(tr, state.context), known)
            answered[task.id] = task
            if is_duplicate(task.item, source, v.quote, known):  # 통과한 근거끼리만 (결정 16)
                continue  # 답은 이미 근거에 있으므로 저장도 재할당도 하지 않는다
            out.evidence.append(
                Evidence(
                    task_id=task.id,
                    section=task.section,
                    item=task.item,  # 작업의 항목을 코드가 그대로 복사 (결정 5)
                    claim=v.claim,  # 요약은 그대로. 작성 단계가 quote 와 함께 본다 (결정 20)
                    quote=v.quote,
                    source=source,  # 출처는 코드가 도구 결과에서
                )
            )
    # 4) 답을 찾은 작업은 재할당 목록에서 뺀다 (결정 19)
    out.failed = [f for f in out.failed if f.task_id not in answered]
    out.resolved = {(t.retry_of, t.item) for t in answered.values() if t.retry_of}
    return out


# ---------------------------------------------------------------------------
# ③ 덧붙임 (코드, LLM 없음)
# ---------------------------------------------------------------------------


def append_review(state: ResearchState, result: ReviewResult) -> dict[str, Any]:
    """evidence·failed 누적(해결된 옛 실패는 뺌), results 는 비움(None = 비우기 신호), round + 1."""
    still_failed = [f for f in state.failed if (f.task_id, f.item) not in result.resolved]
    return {
        "evidence": [*state.evidence, *result.evidence],
        "failed": [*still_failed, *result.failed],
        "rejected": result.rejected,
        "results": None,
        "round": state.round + 1,
    }


# ---------------------------------------------------------------------------
# 코드 판정 · 입력 만들기
# ---------------------------------------------------------------------------


def _material_key(tr: ToolResult) -> tuple:
    """같은 작업 안에서 같은 자료인지: 뉴스 URL / 공시 (접수번호, 발췌 조각)."""
    if isinstance(tr, NewsSearchResult):
        return ("news", tr.article.url)
    return ("disclosure", tr.rcept_no, tuple(tr.chunk_indices))


def canonical_source(tr: ToolResult, source: Source, known: list[Evidence]) -> Source:
    """같은 자료로 확인되면 먼저 저장한 출처를, 아니면 자기 출처를 돌려준다 (결정 17)."""
    for e in known:
        if _source_key(e.source) == _source_key(source):
            return e.source
    if source.type != "news" or source.published_date is None:
        return source
    title = normalize(source.title)
    if len(title) < MIN_TITLE:
        return source
    for e in known:
        old = e.source
        if (
            old.type == "news"
            and old.published_date == source.published_date
            and normalize(old.title) == title
            # 제목만 같은 다른 기사에 남의 URL 을 붙이지 않게 본문까지 확인
            and quote_in_source(e.quote, source_segments(tr))
        ):
            return old
    return source


def is_duplicate(item: str, source: Source, quote: str, known: list[Evidence]) -> bool:
    """같은 항목 + 같은 자료 + 겹치는 인용이면 중복 (결정 16)."""
    new = normalize(quote)
    for e in known:
        if e.item == item and _source_key(e.source) == _source_key(source):
            old = normalize(e.quote)
            if new in old or old in new:
                return True
    return False


def _source_key(source: Source) -> tuple:
    return (source.type, source.url if source.type == "news" else source.rcept_no)


def _code_check(tr: ToolResult, allowed: set[str]) -> str | None:
    """출처 · 기간을 코드로 본다. 떨어지면 사유, 통과면 None."""
    if tr.status == "error":  # 못 받은 것과 자료가 없는 것을 섞지 않는다 (결정 18)
        return f"도구 실패 ({tr.error})" if tr.error else "도구 실패"
    if tr.status == "empty":
        return "자료 없음"
    if isinstance(tr, NewsSearchResult):
        if tr.article is None or not tr.article.url:
            return "출처 없음"
        d = tr.article.published_date
        # 날짜가 없으면 통과 (Tavily 가 기간으로 이미 거름)
        if d and tr.bgn_de and tr.end_de and not (tr.bgn_de <= d <= tr.end_de):
            return f"기간 밖 기사 ({d.isoformat()})"
        return None
    # 공시 원문 발췌: 접수일 기간은 판정하지 않는다
    if not tr.text:
        return "출처 없음"
    if tr.rcept_no not in allowed:  # 작업자가 지어냈거나 범위 밖인 공시 (결정 12)
        return "목록 밖 접수번호"
    return None


def allowed_rcepts(context: ReportContext) -> set[str]:
    """작업자 프롬프트에 보여 준 접수번호: 공시 목록 + 기준 분기 보고서 + 사업보고서."""
    disc, fin = context.disclosure.data, context.financial.data
    allowed = {d.rcept_no for d in disc.items} if disc else set()
    if fin:
        # 사업보고서는 보통 90일 공시 목록 밖이라 따로 더한다
        shown = {(p.bsns_year, p.reprt_code) for p in (fin.latest, fin.annual)}
        allowed |= {r.rcept_no for r in fin.reports if (r.bsns_year, r.reprt_code) in shown}
    return allowed


def _verdict_error(verdicts: list[Verdict], no: int, total: int, tr: ToolResult) -> str | None:
    """LLM 판정을 근거로 쓸 수 없으면 사유, 쓸 수 있으면 None."""
    # 0부터 세는 등 번호가 밀렸으면 남의 출처가 붙으므로 그 작업 판정은 믿지 않는다 (결정 13)
    if any(not 1 <= v.no <= total for v in verdicts):
        return "검수 번호 오류"
    found = [v for v in verdicts if v.no == no]
    if not found:
        return "검수 누락"
    if len(found) > 1:
        return "검수 번호 중복"
    v = found[0]
    if not v.passed:
        return v.reason or "사유 없음"
    if not (v.claim or "").strip() or not (v.quote or "").strip():
        return "근거 문장 없음"
    if not quote_in_source(v.quote, source_segments(tr)):  # 지어낸 인용 (결정 14)
        return "인용이 원문에 없음"
    return None


def body_of(tr: ToolResult) -> str:
    """LLM 에게 보여 주는 본문. 본문이 없는 뉴스(partial)는 검색 요약."""
    if isinstance(tr, NewsSearchResult):
        return tr.article.raw_content or tr.article.snippet
    return tr.text or ""


def source_segments(tr: ToolResult) -> list[str]:
    """인용을 찾을 '이어진 구간' 목록. 떨어진 구간을 이어 붙인 가짜 문장을 막는다."""
    body = body_of(tr)
    if isinstance(tr, NewsSearchResult):
        # 검색 요약은 떨어진 문장들을 말줄임으로 이어 준다
        return [body] if tr.article.raw_content else re.split(r"\.{3}|…", body)
    parts, idx = body.split(JOIN_SEP), tr.chunk_indices
    if len(parts) != len(idx):  # 통째로 준 원문
        return parts
    segments = [parts[0]]
    for i in range(1, len(parts)):
        prev, cur = parts[i - 1], parts[i]
        if idx[i] == idx[i - 1] + 1 and prev[-CHUNK_OVERLAP:] == cur[:CHUNK_OVERLAP]:
            segments[-1] += cur[CHUNK_OVERLAP:]  # 연속 조각은 겹친 100자를 걷고 잇는다
        else:
            segments.append(cur)
    return segments


def attempt_of(tr: ToolResult) -> str:
    """failed.reason 앞에 붙일 '무엇을 시도했나' (코드가 붙인다)."""
    if isinstance(tr, NewsSearchResult):
        return f"뉴스 '{tr.query}'"
    return f"공시 {tr.rcept_no} (focus '{tr.focus}')"


def source_of(tr: ToolResult, context: ReportContext) -> Source:
    """근거의 출처를 도구 결과에서 만든다 (LLM 이 쓰지 않음)."""
    if isinstance(tr, NewsSearchResult):
        a = tr.article
        return Source(type="news", title=a.title, url=a.url, published_date=a.published_date)
    return Source(
        type="disclosure", title=disclosure_title(tr.rcept_no, context), rcept_no=tr.rcept_no
    )


def disclosure_title(rcept_no: str, context: ReportContext) -> str:
    """공시명: 공시 목록 → 정기보고서(연도·분기) → '공시 {접수번호}' 순으로 찾는다."""
    if context.disclosure.data:
        for d in context.disclosure.data.items:
            if d.rcept_no == rcept_no:
                return d.report_nm.strip()  # DART 공시명 끝에 공백이 길게 붙어 오는 경우가 있다
    if context.financial.data:
        for r in context.financial.data.reports:
            if r.rcept_no == rcept_no:
                if r.quarter == 4:
                    return f"사업보고서 ({r.bsns_year}년)"
                kind = "반기보고서" if r.quarter == 2 else "분기보고서"
                return f"{kind} ({r.bsns_year}년 {r.quarter}분기)"
    return f"공시 {rcept_no}"


def target_period(context: ReportContext) -> str:
    """검수할 기준 분기 (2장 기준 분기와 같음)."""
    fin = context.financial.data
    return f"{fin.latest.bsns_year}년 {fin.latest.quarter}분기" if fin else "알 수 없음"


def build_review_input(task: Task, results: list[ToolResult], context: ReportContext) -> str:
    """LLM 에 보여 줄 작업 1개분: 작업 · 기업명 · 코드 판정을 통과한 결과들(번호)."""
    lines = [
        "[작업]",
        f"- 질문: {task.question}",
        f"- 채울 장 · 체크리스트 항목: {task.section}장 · {task.item}",
        f"- 단서: {task.clue}",
        f"- 완료 기준: {task.done_criteria}",
        "",
        f"[대상 기업] {context.company.name or context.company.ticker}",
        f"[기준 분기] {target_period(context)}",
    ]
    for no, tr in enumerate(results, start=1):
        lines.append("")
        if isinstance(tr, NewsSearchResult):
            a = tr.article
            body = body_of(tr)  # 인용 대조도 같은 본문으로 한다
            lines += [
                f"[결과 {no}] 뉴스",
                f"- 제목: {a.title}",
                f"- URL: {a.url}",
                f"- 발행일: {a.published_date or '알 수 없음'}",
                f"- 본문:\n{body}",
            ]
        else:
            lines += [
                f"[결과 {no}] 공시",
                f"- 공시명: {disclosure_title(tr.rcept_no, context)}",
                f"- 접수번호: {tr.rcept_no}",
                f"- focus: {tr.focus}",
                f"- 발췌문:\n{tr.text}",
            ]
    return "\n".join(lines)


def _failed(task: Task, reason: str) -> FailedTask:
    return FailedTask(
        task_id=task.id, section=task.section, item=task.item, question=task.question, reason=reason
    )


def _batch_with_retry(chain: Runnable, inputs: list[dict]) -> list[ReviewOutput | None]:
    """작업마다 체인을 동시에 부른다. 실패한 작업만 1번 더. 그래도 실패하면 None."""
    results: list[ReviewOutput | None] = [None] * len(inputs)
    pending = list(range(len(inputs)))
    for attempt in range(1, LLM_ATTEMPTS + 1):
        outs = chain.batch([inputs[i] for i in pending], return_exceptions=True)
        still = []
        for i, o in zip(pending, outs, strict=True):
            try:
                if isinstance(o, Exception):
                    raise o
                # 가짜 체인이 dict 를 돌려줘도 같은 스키마 검증을 거친다
                results[i] = o if isinstance(o, ReviewOutput) else ReviewOutput.model_validate(o)
            except Exception as e:  # noqa: BLE001 — 어떤 실패든 리포트를 멈추지 않는다
                # 예외 메시지에 요청 내용·헤더가 섞일 수 있어 종류만 남긴다
                logger.warning(
                    "에디터 ② LLM 호출 실패 (%d/%d): %s", attempt, LLM_ATTEMPTS, type(e).__name__
                )
                still.append(i)
        pending = still
        if not pending:
            break
    return results
