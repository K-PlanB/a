"""리서치 루프 에디터 ①: 근거 충분 판단 · 작업 생성 (function_spec/에디터1.md).

LangGraph 리서치 루프의 첫 노드. 0·3·4장을 쓰기에 근거가 충분한지 체크리스트로 판단하고,
부족하면 작업자에게 맡길 작업을 최대 6개 만든다.

- LLM 호출은 LangChain LCEL 체인 (prompt | ChatAnthropic.with_structured_output) 한 번
- 라운드 상한 · 충분 판정 확인 · 6개 자르기 · 작업 id · 재시도는 체인 밖 코드가 맡는다 ("숫자·판정은 코드")
- LLM 이 충분하다고 해도 코드가 3항목 충족·출처 수를 확인하고, 부족하면 다시 맡긴다 (결정 21·22)
- 예외를 밖으로 던지지 않는다. LLM이 2번 실패하면 판단 실패 표시
  (1라운드는 ④ → 재시작, 이후는 근거 개수로만 판정, 결정 23)
"""

from __future__ import annotations

import logging
from typing import Any

from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import Runnable
from pydantic import BaseModel

from src.schemas import (
    CheckItem,
    ChecklistItem,
    EditorResult,
    Evidence,
    ReportContext,
    ResearchState,
    Section,
    Task,
)

logger = logging.getLogger(__name__)

MODEL = "claude-sonnet-5-5"
MAX_ROUNDS = 3  # 조사 라운드 상한 (PRD 7.1)
MAX_TASKS = 6  # 라운드당 작업 상한 (PRD 7.1)
LLM_ATTEMPTS = 2  # 최초 1회 + 재시도 1회 (결정 14)
LLM_TIMEOUT = 90  # 요청 1번 제한(초). 없으면 무응답일 때 리포트 전체가 멈춘다 (결정 20)
SDK_RETRIES = 1  # SDK 안쪽 재시도 (최악: 90초 x 2번 x LLM_ATTEMPTS = 약 6분)
# 쓰기 시작해도 되는 최소 출처 수. 원인이 2개인 이유: 3장 5줄이 모두 원인 이야기 (결정 21)
MIN_SOURCES: dict[ChecklistItem, int] = {"이상 신호 원인": 2, "투자 포인트": 1, "리스크": 1}
MAX_RETRY_PER_ITEM = 2  # 코드가 다시 맡길 때 항목당 작업 수 (방향이 다른 원인 작업 2개까지)
# LLM에 보여 줄 공시 분류: 정기·주요사항만 (지분공시·기타는 잡음이 많아 뺀다, 결정 5)
DISCLOSURE_KEEP = ("정기공시", "주요사항보고")

# 체크리스트 3항목 (결정 16): (항목 이름, 장, 문구)
# 항목 이름은 Task.item · Evidence.item · FailedTask.item 과 같은 값 (작업 하나 = 항목 하나, 에디터2 결정 5)
# 이상 신호가 있으면 신호 기준, 없으면 최근 실적 기준으로 충족을 본다
CHECKLIST: tuple[tuple[ChecklistItem, Section, str], ...] = (
    (
        "이상 신호 원인",
        3,
        (
            "이상 신호의 원인을 설명하는 근거(뉴스·정기공시)가 있는가"
            " (신호가 없으면: 최근 실적의 원인을 설명하는 근거가 있는가)"
        ),
    ),
    (
        "투자 포인트",
        4,
        (
            "이상 신호를 투자 포인트 관점에서 설명하는 근거가 1개 이상 있는가"
            " (신호가 없으면: 최근 실적 기준 투자 포인트 근거가 1개 이상 있는가)"
        ),
    ),
    (
        "리스크",
        4,
        (
            "이상 신호를 리스크 관점에서 설명하는 근거가 1개 이상 있는가"
            " (신호가 없으면: 최근 실적 기준 리스크 근거가 1개 이상 있는가)"
        ),
    ),
)


class TaskDraft(BaseModel):
    """LLM이 쓰는 작업 초안. id·section 은 코드가 매기므로 여기엔 없다 (section 은 item 에서)."""

    question: str
    item: ChecklistItem  # 이 작업이 메우는 체크리스트 항목 하나
    clue: str
    done_criteria: str
    retry_of: str | None = None
    feedback: str | None = None


class EditorOutput(BaseModel):
    """LLM 구조화 출력 스키마. 개수 제한은 스키마가 아니라 코드에서 자른다 (결정 8)."""

    checklist: list[CheckItem]
    sufficient: bool
    tasks: list[TaskDraft]


class EditorInput(BaseModel):
    """LLM에 넘기는 요약본 (build_editor_input 출력)."""

    round: int  # 마친 조사 라운드 수 (0이면 1라운드 시작)
    context: dict[str, Any]  # 재무 원천행 제외 · 공시 필터를 거친 ReportContext
    evidence: list[dict[str, Any]]
    failed: list[dict[str, Any]]


_CHECKLIST_TEXT = "\n".join(f"- [{name}] {s}장: {text}" for name, s, text in CHECKLIST)

SYSTEM_PROMPT = f"""당신은 기업 분석 리포트의 리서치 에디터입니다.
리포트의 서술 섹션은 0장 총평, 3장 뉴스 종합, 4장 투자 포인트와 리스크입니다.
숫자 섹션(시세·실적·재무제표·공시)은 이미 코드로 만들어졌고, 입력 JSON의 context 에 들어 있습니다.
당신의 일은 3·4장을 쓰기에 근거가 충분한지 판단하고, 부족하면 작업자에게 맡길 조사 작업을 만드는 것입니다.

이상 신호 (먼저 찾으세요):
- context 의 market(1장 시세: 종가·52주 최고·최저·PER 등)과 quarterly(5장 8분기 실적, 마지막 원소가 최근 분기)를 보세요.
- 이상 신호 = 최근 분기 실적이 전기(직전 분기) 대비 또는 전년 동기 대비 급변한 것.
  볼 항목은 매출액(revenue)·영업이익(operating_income)·영업이익률(operating_margin) 3가지,
  기준은 ±30% 근처입니다. 시세도 함께 보고 판단하세요.
- 금액은 원 단위입니다. 자릿수를 잘못 읽지 않게 주의하세요.
- 이상 신호가 있으면 작업을 만들어, 작업자가 뉴스 또는 정기공시에서 그 신호의 원인을 찾게 하세요.
- "이상 신호 원인" 작업은 신호마다가 아니라 변한 방향마다 1개만 만드세요.
  매출액·영업이익·영업이익률, 전기·전년 동기 대비를 가리지 않고 같은 방향이면 한 작업으로 묶습니다.
  증가·개선(흑자 전환 포함)과 감소·악화(적자 전환 포함)가 함께 있을 때만 방향마다 1개씩, 최대 2개입니다.
  예: 매출액·영업이익·영업이익률이 모두 증가 → 1개 / 매출액은 증가, 영업이익은 감소 → 2개
  묶은 작업의 question 은 공통 원인을 묻고, done_criteria 는 "묶은 신호의 원인을 설명하는 서로 다른 출처 2개 이상.
  뉴스는 검색어를 바꿔 2번 이상 검색"으로 하세요.
  묶은 신호는 clue 에 빠짐없이 적고, 영업이익률이 있으면 원가·판관비도 찾을 것으로 적으세요.
  clue 에 신호 내용(어느 항목이 전기/전년 동기 대비 어떻게 변했는지)과 찾을 곳(뉴스·정기공시)을 적으세요.
- 이상 신호가 없으면 최근 실적을 기준으로 작업을 만드세요 (체크리스트의 "신호가 없으면").

체크리스트 (항목마다 충족 여부 met 과 이유 reason 을 채우세요. [ ] 안은 항목 이름):
{_CHECKLIST_TEXT}

규칙:
- 근거로 인정하는 것은 evidence 에 들어 있는 항목뿐입니다. context 의 숫자는 근거가 아니라 이상 신호를 찾고 작업 단서를 쓰는 데 씁니다.
- evidence 의 item 으로 어느 체크리스트 항목의 근거인지 구분하고,
  claim·quote·source 를 보고 그 항목을 실제로 충족하는지 판단하세요.
- round 가 0이면 아직 조사 전이라 근거가 없습니다. 체크리스트를 채우고 반드시 작업을 1개 이상 만드세요.
- 작업은 최대 {MAX_TASKS}개. 미충족 항목을 메우는 작업만 만드세요.
- 작업 하나는 체크리스트 항목 하나만 메웁니다. item 에 그 항목 이름("이상 신호 원인"/"투자 포인트"/"리스크")을 적으세요.
- question 은 작업자가 답할 질문, clue 는 찾을 때 쓸 단서(공시명·실적 변화 등), done_criteria 는 완료 기준입니다.
- 검색 기간이나 날짜는 작업에 적지 마세요. 작업자가 실적 발표일 기준으로 따로 정합니다.
- failed 에 실패 작업이 있고 아직 필요하면 우선 다시 맡기세요. 이때 retry_of 에 원래 작업 id(task_id),
  feedback 에 실패 사유(reason)를 적고, item 은 원래 작업과 같게 합니다.
  reason 앞부분의 검색어·공시는 이미 실패한 시도이니 clue 에 다른 방법을 적으세요.
- 모든 항목이 충족되면 sufficient 를 true 로 하고 tasks 는 비웁니다.
- 한국어로 작성하세요."""


def make_chain() -> Runnable:
    """에디터 ① LCEL 체인: 프롬프트 | Claude(구조화 출력). 호출할 때 만든다 (import 시 키 불필요)."""
    from langchain_anthropic import ChatAnthropic  # 운영에서만 필요 → 지연 import

    prompt = ChatPromptTemplate.from_messages(
        [("system", SYSTEM_PROMPT), ("human", "{editor_input}")]
    )
    llm = ChatAnthropic(
        model=MODEL,
        max_tokens=16000,
        timeout=LLM_TIMEOUT,
        max_retries=SDK_RETRIES,
        # 안전 분류기가 거절하면 서버가 다른 모델로 대신 처리 (Sonnet 5.5 기본 권장)
        betas=["server-side-fallback-2026-07-01"],
        model_kwargs={"fallbacks": "default"},
    )
    # json_schema = output_config.format 구조화 출력. 기본값(function_calling)은 도구 호출을 강제하는데
    # Sonnet 5.5는 강제 tool_choice 를 400으로 막으므로 쓰지 않는다
    return prompt | llm.with_structured_output(EditorOutput, method="json_schema")


def needs_research(context: ReportContext) -> bool:
    """그래프 진입 전 관문: D0 가 없으면 리서치 루프를 건너뛴다 (결정 12, 원인 구분 없음)."""
    return context.earnings_date is not None


def build_editor_input(state: ResearchState) -> EditorInput:
    """LLM에 보여 줄 요약본을 만든다 (LLM 없음).

    - 재무: reports[].rows(원천행)만 빼고 기준 분기·누락 등은 남긴다
    - 공시: 정기공시·주요사항보고만 남긴다
    - 각 수집의 status·error 는 그대로 (수집 실패 = 빠진 근거라는 신호)
    """
    ctx = state.context.model_dump(
        mode="json",
        exclude={"financial": {"data": {"reports": {"__all__": {"rows"}}}}},
    )
    disclosures = ctx["disclosure"]["data"]
    if disclosures is not None:
        disclosures["items"] = [d for d in disclosures["items"] if d["category"] in DISCLOSURE_KEEP]
    return EditorInput(
        round=state.round,
        context=ctx,
        evidence=[e.model_dump(mode="json") for e in state.evidence],
        failed=[f.model_dump(mode="json") for f in state.failed],
    )


def editor_plan(state: ResearchState, *, chain: Runnable | None = None) -> EditorResult:
    """에디터 ①. 체크리스트를 채우고 이번 라운드 작업(최대 6개)을 돌려준다.

    chain 은 테스트 주입용. 운영 코드는 기본값(make_chain, 실제 Claude)을 쓴다.
    """
    # 1) 라운드 상한은 코드가 판정 → LLM 을 부르지 않고 끝 (결정 8)
    #    그래프는 ③ 덧붙임 다음에 상한을 먼저 보고 에디터 ①을 건너뛴다. 여기는 잘못 불렸을 때의 안전장치
    if state.round >= MAX_ROUNDS:
        return EditorResult(sufficient=False)

    payload = build_editor_input(state).model_dump_json()
    out = _invoke_with_retry(chain or make_chain(), payload)
    checklist = out.checklist if out else []
    drafts = list(out.tasks) if out else []

    # 2) 1라운드는 근거가 0개라 충분 판단을 하지 않는다 → 무조건 부족 (결정 7)
    if state.round == 0:
        return EditorResult(
            sufficient=False,
            checklist=checklist,
            tasks=_number_tasks(drafts, state.round),
            judge_failed=out is None,  # 실패면 작업 0개 → ④ → 근거 0개라 재시작 (결정 17·23)
        )

    # 3) LLM 이 충분하다고 해도 코드가 다시 센다. LLM 이 실패했으면 개수로만 (결정 21·23)
    short = find_shortage(state.evidence, checklist if out else None)
    if short:
        covered = {d.item for d in drafts}
        for item, reason in short.items():
            if item not in covered:  # 부족한데 맡길 작업이 없으면 코드가 만든다 (결정 22)
                drafts += _retry_drafts(state, item, reason)
        drafts.sort(key=lambda d: d.item not in short)  # 부족한 항목부터 (6개에서 잘리지 않게)
        sufficient = False
    else:
        # 조건을 채웠어도 LLM 이 더 찾자며 작업을 주면 따른다
        sufficient = out is None or out.sufficient or not drafts
        if sufficient:
            drafts = []
    return EditorResult(
        sufficient=sufficient,
        checklist=checklist,
        tasks=_number_tasks(drafts, state.round),
        shortage=[f"{item}: {reason}" for item, reason in short.items()],
        judge_failed=out is None,
    )


def find_shortage(
    evidence: list[Evidence], checklist: list[CheckItem] | None
) -> dict[ChecklistItem, str]:
    """부족한 항목 → 이유. 비어 있으면 써도 된다. checklist 가 None 이면 개수만 본다."""
    short: dict[ChecklistItem, str] = {}
    for item, need in MIN_SOURCES.items():
        # 같은 기사·공시에서 인용을 여러 개 뽑아도 출처는 1개
        have = len({_source_id(e) for e in evidence if e.item == item})
        reasons = [f"출처 {have}개 (필요 {need}개)"] if have < need else []
        if checklist is not None:
            checks = [c for c in checklist if c.item == item]
            if not checks:
                reasons.append("체크리스트에 없음")
            elif unmet := [c.reason for c in checks if not c.met]:
                reasons.append(f"미충족 ({' / '.join(unmet)})")
        if reasons:
            short[item] = ", ".join(reasons)
    return short


def _source_id(e: Evidence) -> tuple[str, str | None]:
    s = e.source
    return (s.type, s.url if s.type == "news" else s.rcept_no)


def _retry_drafts(state: ResearchState, item: ChecklistItem, reason: str) -> list[TaskDraft]:
    """부족한 항목의 직전 작업을 사유와 함께 다시 맡긴다 (결정 22).

    state.tasks 는 이 노드가 덮어쓰기 전이라 직전 라운드 작업이 그대로 남아 있다.
    """
    evidence = [e for e in state.evidence if e.item == item]
    used = " / ".join(dict.fromkeys(e.source.title for e in evidence))
    notes = [f"근거 부족: {reason}"]
    if used:
        notes.append(f"이미 쓴 자료(다시 쓰지 말 것): {used}")
    notes.append("다른 검색어·공시·focus 로 다른 출처를 찾을 것")

    answered = {e.task_id for e in evidence}
    # 답을 못 찾은 작업부터
    last = sorted((t for t in state.tasks if t.item == item), key=lambda t: t.id in answered)
    drafts = []
    for t in last[:MAX_RETRY_PER_ITEM]:
        tried = [f.reason for f in state.failed if f.task_id == t.id]
        why = [*notes, f"직전에 실패한 시도: {' / '.join(tried)}"] if tried else notes
        drafts.append(
            TaskDraft(
                question=t.question,
                item=item,
                clue=t.clue,
                done_criteria=t.done_criteria,
                retry_of=t.id,
                feedback=". ".join(why),
            )
        )
    if drafts:
        return drafts

    # 직전 라운드에 그 항목 작업이 없었으면 기본 작업. 작업자는 retry_of 가 없으면
    # feedback 을 못 보므로 사유를 clue 에 적는다
    fin = state.context.financial.data
    period = f"{fin.latest.bsns_year}년 {fin.latest.quarter}분기" if fin else "최근 분기"
    name = state.context.company.name or state.context.company.ticker
    what = "실적 변화의 원인" if item == "이상 신호 원인" else item
    return [
        TaskDraft(
            question=f"{name}의 {period} 실적 기준으로 '{what}'에 해당하는 내용은 무엇인가?",
            item=item,
            clue=". ".join(notes),
            done_criteria=f"'{what}'에 해당하는 새로운 출처의 근거 1개 이상",
        )
    ]


def _number_tasks(drafts: list[TaskDraft], done_rounds: int) -> list[Task]:
    """7개 이상이면 앞 6개만, id 는 코드가 "r{이번 라운드}-t{순번}" 으로 매긴다."""
    return [
        Task(id=f"r{done_rounds + 1}-t{i}", **draft.model_dump())
        for i, draft in enumerate(drafts[:MAX_TASKS], start=1)
    ]


def goes_to_summary(result: EditorResult) -> bool:
    """① 다음 갈 곳: 충분하거나 작업이 0개면 ④ 종합 기록, 아니면 작업자."""
    return result.sufficient or not result.tasks


def _invoke_with_retry(chain: Runnable, payload: str) -> EditorOutput | None:
    """체인을 최대 2번 부른다. 네트워크·서버·키·거절·스키마 불일치 모두 실패로 본다."""
    for attempt in range(1, LLM_ATTEMPTS + 1):
        try:
            out = chain.invoke({"editor_input": payload})
            # 가짜 체인이 dict 를 돌려줘도 같은 스키마 검증을 거친다
            return out if isinstance(out, EditorOutput) else EditorOutput.model_validate(out)
        except Exception as e:  # noqa: BLE001 — 어떤 실패든 리포트를 멈추지 않는다 (결정 14)
            # 예외 메시지는 요청 내용·헤더가 섞일 수 있어 종류만 남긴다
            logger.warning(
                "에디터 ① LLM 호출 실패 (%d/%d): %s", attempt, LLM_ATTEMPTS, type(e).__name__
            )
    return None
