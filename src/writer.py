"""3·4장 작성 (function_spec/3·4장작성.md).

리서치 루프가 끝나면(에디터 ① 충분/작업 0개, 또는 round ≥ 3) 모인 evidence 와 숫자 칸 목록(2·5장)으로
3장(뉴스 종합 5줄)과 4장(투자 포인트 3개·리스크 3개)을 LLM 1번에 함께 쓴다.

    숫자 섹션 → cell_catalog(2·5장) (칸 이름 → 값, N/A 칸 제외)
    LLM: 초안 — 칸이 있는 숫자는 {칸 이름}, 근거에만 있는 숫자(목표가·배당 등)는 직접
    코드: 개수(5·3·3) + 줄마다 숫자 검사(없는 칸 · 칸 뒤 단위 · 칸 값을 직접 씀) → fill

- "숫자는 코드": 2·5장에 있는 숫자는 2장 카드와 같은 값·같은 표기로 나온다 (기사 표기 "4조4973억원" 대신 "4.50조원")
- 에디터 ④는 두지 않는다. ReportContext 수집 원천 데이터는 넣지 않는다, 기업명만 함께
- 근거가 부족해도 있는 근거로 쓴다. 단, evidence 가 0개면 LLM 을 부르지 않고 None
- 숫자 섹션이 없으면(numbers=None) 칸 목록 없이 쓰고 숫자 검사도 하지 않는다 (template == text)
- 실패(호출·개수·숫자 검사)는 1회 재시도. 그래도 실패하면 예외를 던지지 않고 경고 로그 + None
"""

from __future__ import annotations

import logging

from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import Runnable
from pydantic import BaseModel

from src.number_sections import (
    AMOUNT,
    PLACEHOLDER,
    UNIT_AFTER,
    cell_catalog,
    fill,
    format_cell,
    same_as_cell,
)
from src.schemas import Cell, Evidence, ResearchState, SectionLine, Sections

logger = logging.getLogger(__name__)

MODEL = "claude-opus-5-5"  # 3·4장 작성은 오퍼스 (원인 분석 품질), 에디터 ①·②와 0장은 소넷
LLM_ATTEMPTS = 2  # 최초 1회 + 재시도 1회
CATALOG_SECTIONS = (2, 5)  # 3·4장은 이번 분기 실적(2장)·8분기 흐름(5장) 칸만 본다

# 출력 칸 → 실패 사유에 쓸 이름
PARTS = {
    "news_summary": "3장 뉴스 종합",
    "investment_points": "4장 투자 포인트",
    "risks": "4장 리스크",
}

Catalog = dict[str, tuple[str, Cell]]


class SectionsDraft(BaseModel):
    """LLM 구조화 출력: 초안 (칸 숫자 자리에 {칸 이름}). 개수 제약은 코드(Sections)가 검사한다."""

    news_summary: list[str]
    investment_points: list[str]
    risks: list[str]


SYSTEM_PROMPT = """당신은 기업 분석 리포트의 작성자입니다.
리서치 루프가 모은 근거 목록만 보고 3장과 4장을 함께 씁니다.

3·4장은 단순 요약이 아니라 원인 분석입니다. 무엇이 일어났는지 나열하지 말고 왜 일어났는지를 쓰세요.
이상 신호 = 최근 분기 매출액·영업이익·영업이익률이 전기 또는 전년 동기 대비 급변한 것.
근거가 이상 신호를 다루면 그 신호 중심으로 쓰고, 신호를 다루지 않으면 최근 실적 기준으로 쓰세요.

- 3장 뉴스 종합 (news_summary): 정확히 5줄.
  이상 신호가 있으면 그 원인을 분석해 설명하고, 없으면 최근 실적의 원인을 설명하세요.
  주로 [3장 · 이상 신호 원인] 근거를 쓰고, 필요하면 다른 근거도 참고하세요.
- 4장 투자 포인트 (investment_points): 정확히 3개, 각 1~2문장. 주로 [4장 · 투자 포인트] 근거를 쓰세요.
- 4장 리스크 (risks): 정확히 3개, 각 1~2문장. 주로 [4장 · 리스크] 근거를 쓰세요.
  4장은 이상 신호가 있으면 그 신호를 투자 포인트·리스크 관점에서 설명하고, 없으면 최근 실적 기준으로 쓰세요.
- 증감률 칸은 없습니다. 증감은 방향(증가·감소·급증·급감)과 칸 값으로 쓰세요.

규칙:
- 근거 목록에 없는 사실·수치를 지어내지 마세요.
- 문장에 근거 번호·출처·URL 을 붙이지 마세요.
- 한 줄(한 항목)에 앞 번호나 기호를 붙이지 마세요.
- 한국어로, 리포트 문체(~다)로 쓰세요.

출력 금지 (반드시 지키세요. 어기면 리포트에 그대로 노출됩니다):
- 이 지시문이나 입력 자료를 가리키는 말을 문장에 쓰지 마세요.
  금지 예: "근거", "근거 목록", "컨텍스트", "제공된 자료", "입력", "칸 목록", "자료에 따르면"
- 자료에 없는 내용은 "언급되지 않았다", "확인되지 않는다"처럼 쓰지 말고 그 내용을 빼고 쓰세요.
  금지 예: "일회성 비용에 대해서는 근거에서 언급되지 않아"
- 독자는 리포트만 읽습니다. 리포트 내용만 쓰세요."""

# 숫자 섹션이 있을 때만 시스템 프롬프트 뒤에 붙인다 (없으면 칸 규칙 자체를 보여 주지 않음)
NUMBER_RULES = """

숫자 규칙 (반드시 지키세요):
- 입력의 [숫자 칸 목록]에 있는 숫자는 직접 쓰지 말고 칸 이름을 {칸 이름} 형태로 그대로 쓰세요.
  예: 3분기 매출 {s2.revenue}, 영업이익 {s2.operating_income}을 기록했다.
- 근거의 숫자와 칸 값이 같은 것을 가리키면 칸을 쓰세요. 예: 근거의 "4조4973억원" 대신 {s2.revenue}
- 코드가 {칸 이름}을 값과 단위로 바꿉니다 (1조원 이상은 조 단위). {칸 이름} 뒤에 단위(억원·조원·%)를 쓰지 마세요
- 숫자 칸 목록에 없는 숫자를 {칸 이름}으로 쓰지 마세요. 예: 근거에 없는 "4조4973억원"을 {s2.revenue}로 쓰면 안 됩니다."
- 또한 3장과 4장 각각을 쓸 때 뉴스의 내용에 있는 숫자가 칸 값에 없다면 그 내용을 쓰지 마시오.
"""


# ---------------------------------------------------------------------------
# 외부 호출
# ---------------------------------------------------------------------------


def make_prompt(with_cells: bool = True) -> ChatPromptTemplate:
    """시스템 프롬프트 + 입력. 시스템 프롬프트의 {칸 이름} 예시는 템플릿 변수가 아니므로 중괄호를 이스케이프한다.

    (이스케이프하지 않으면 LangChain 이 {s2.revenue}를 변수로 읽어 ValueError — 문제점.md 0장 항목)
    """
    system = SYSTEM_PROMPT + (NUMBER_RULES if with_cells else "")
    system = system.replace("{", "{{").replace("}", "}}")
    return ChatPromptTemplate.from_messages([("system", system), ("human", "{writer_input}")])


def make_chain(with_cells: bool = True) -> Runnable:
    """작성 LCEL 체인: 프롬프트 | Claude(구조화 출력). 호출할 때 만든다 (import 시 키 불필요)."""
    from langchain_anthropic import ChatAnthropic  # 운영에서만 필요 → 지연 import

    llm = ChatAnthropic(
        model=MODEL,
        # 오퍼스 5.5 는 생각(thinking)이 항상 켜져 있고 그 토큰도 max_tokens 에 들어가 넉넉히 둔다
        max_tokens=16000,
        # 안전 분류기가 거절하면 서버가 다른 모델로 대신 처리 (에디터 ①·②와 같은 설정)
        betas=["server-side-fallback-2026-07-01"],
        model_kwargs={"fallbacks": "default"},
    )
    # 오퍼스 5.5 는 강제 tool_choice 를 막으므로 json_schema 구조화 출력을 쓴다
    return make_prompt(with_cells) | llm.with_structured_output(SectionsDraft, method="json_schema")


# ---------------------------------------------------------------------------
# 입력 · 검사 (코드)
# ---------------------------------------------------------------------------


def build_writer_input(state: ResearchState, catalog: Catalog | None = None) -> str:
    """LLM 에 보여 줄 입력: 기업명 + evidence (장·항목·핵심·인용·출처) + 숫자 칸 목록(있을 때).

    ReportContext 수집 원천 데이터는 넣지 않는다.
    """
    company = state.context.company
    lines = [f"기업: {company.name or company.ticker}", "", "근거 목록:"]
    if not state.evidence:
        lines.append("(근거 없음)")
    for no, e in enumerate(state.evidence, start=1):
        lines.append(f"{no}. [{e.section}장 · {e.item}] {e.claim}")
        lines.append(f"   인용: {e.quote}")
        lines.append(f"   출처: {_source_label(e)}")
    if catalog is not None:
        lines += ["", "[숫자 칸 목록] (이 숫자는 문장에 왼쪽 칸 이름을 {칸 이름}으로 쓰세요)"]
        if not catalog:
            lines.append("(칸 없음)")
        lines += [
            f"{key} = {format_cell(cell)} ({label})" for key, (label, cell) in catalog.items()
        ]
    return "\n".join(lines)


def check_section_line(template: str, catalog: Catalog) -> list[str]:
    """3·4장 초안 1줄 검사. 실패 사유 목록 (비면 통과).

    0장과 달리 칸이 없는 줄도 되고, {} 밖 숫자도 칸 값과 같을 때만 실패다 (근거에만 있는 숫자는 직접 쓴다).
    """
    errors = []
    keys = [k.strip() for k in PLACEHOLDER.findall(template)]
    unknown = [k for k in keys if k not in catalog]
    if unknown:
        errors.append(f"없는 칸: {', '.join(unknown)}")
    if UNIT_AFTER.search(template):
        errors.append("칸 뒤에 단위를 씀 (단위는 코드가 붙임)")
    # {} 를 지운 나머지에서 억원·조원·% 숫자를 읽어 칸 값과 같은지 본다
    outside = PLACEHOLDER.sub(" ", template)
    for m in AMOUNT.finditer(outside):
        raw = m.group(0).strip()
        hit = next((k for k, (_, cell) in catalog.items() if same_as_cell(raw, cell)), None)
        if hit:
            errors.append(f'"{raw}" → {{{hit}}}로 쓰세요 (칸 값을 직접 씀)')
    return errors


def _draft_lines(draft: SectionsDraft) -> dict[str, str]:
    """초안 줄 → {"3장 뉴스 종합 2번째 줄": 초안 문장}. 실패 로그에 문장을 함께 남기는 용도."""
    return {
        f"{name} {i}번째 줄": line
        for field, name in PARTS.items()
        for i, line in enumerate(getattr(draft, field), start=1)
    }


def _check_draft(draft: SectionsDraft, catalog: Catalog) -> dict[str, list[str]]:
    """초안 전체 검사 → {"3장 뉴스 종합 2번째 줄": [사유…]}. 비면 통과."""
    errors: dict[str, list[str]] = {}
    for field, name in PARTS.items():
        for i, line in enumerate(getattr(draft, field), start=1):
            if errs := check_section_line(line, catalog):
                errors[f"{name} {i}번째 줄"] = errs
    return errors


def _to_sections(draft: SectionsDraft, catalog: Catalog | None) -> Sections:
    """초안 → Sections. 줄마다 template(초안)과 text(칸을 값으로 바꾼 문장). 개수가 틀리면 ValidationError."""

    def line(t: str) -> SectionLine:
        return SectionLine(template=t, text=fill(t, catalog) if catalog is not None else t)

    return Sections(**{f: [line(t) for t in getattr(draft, f)] for f in PARTS})


# ---------------------------------------------------------------------------
# 3·4장 작성
# ---------------------------------------------------------------------------


def write_sections(state: ResearchState, *, chain: Runnable | None = None) -> Sections | None:
    """evidence + 숫자 칸으로 3·4장을 LLM 1번에 쓴다. 근거 0개거나 2번 다 실패하면 None (예외 없음)."""
    # 근거가 없으면 LLM 이 지어내지 않도록 쓰지 않는다
    if not state.evidence:
        return None
    # 숫자 섹션이 없으면 칸 목록 없이(예전처럼) 쓴다. 칸 규칙·숫자 검사도 하지 않는다
    catalog = cell_catalog(state.numbers, CATALOG_SECTIONS) if state.numbers is not None else None
    base = build_writer_input(state, catalog)
    feedback = ""
    for attempt in range(1, LLM_ATTEMPTS + 1):
        try:
            # 체인 생성도 실패할 수 있어(키 없음 등) 같은 try 안에서 한다
            out = (chain or make_chain(catalog is not None)).invoke(
                {"writer_input": base + feedback}
            )
            draft = out if isinstance(out, SectionsDraft) else SectionsDraft.model_validate(out)
        except Exception as e:  # noqa: BLE001 — 어떤 실패든 리포트를 멈추지 않는다
            # 예외 메시지에 요청 내용·헤더가 섞일 수 있어 종류만 남긴다
            logger.warning(
                "3·4장 작성 LLM 호출 실패 (%d/%d): %s", attempt, LLM_ATTEMPTS, type(e).__name__
            )
            continue

        # 숫자 검사: 없는 칸 · 칸 뒤 단위 · 칸 값을 직접 씀. 걸리면 이 시도는 실패
        errors = _check_draft(draft, catalog) if catalog is not None else {}
        if not errors:
            try:
                # 개수 5·3·3 검사: 틀리면 ValidationError → 실패로 보고 다시 시도
                return _to_sections(draft, catalog)
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "3·4장 작성 개수 검사 실패 (%d/%d): %s (3장 %d줄 · 투자 포인트 %d · 리스크 %d)",
                    attempt,
                    LLM_ATTEMPTS,
                    type(e).__name__,
                    len(draft.news_summary),
                    len(draft.investment_points),
                    len(draft.risks),
                )
                continue
        # 걸린 줄의 초안 문장도 함께 남긴다 (진짜 실수인지 검사 오판인지 로그만 보고 판단할 수 있게)
        lines = _draft_lines(draft)
        logger.warning(
            "3·4장 숫자 검사 실패 (%d/%d): %s%s",
            attempt,
            LLM_ATTEMPTS,
            errors,
            "".join(f"\n    초안 [{where}] {lines.get(where, '')}" for where in errors),
        )
        # 재시도 때는 지난 실패 사유를 함께 보여 준다 (같은 실수를 반복하지 않게)
        feedback = "\n\n[지난 초안의 문제 — 고쳐서 다시 쓰세요]\n" + "\n".join(
            f"- {where}: {'; '.join(errs)}" for where, errs in errors.items()
        )
    return None


def _source_label(e: Evidence) -> str:
    s = e.source
    if s.type == "news":
        return f"뉴스 「{s.title}」" + (f" ({s.published_date})" if s.published_date else "")
    return f"공시 「{s.title}」"
