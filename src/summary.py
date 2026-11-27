"""0장 총평 작성 (function_spec/0장작성.md).

3·4장 결과와 숫자 섹션 칸 목록을 보고 0장 총평 3줄(실적·흐름·쟁점)을 쓴다.

    숫자 섹션 → cell_catalog (칸 이름 → 값, N/A 칸 제외)
    LLM: 3줄 초안 — 숫자 자리에는 {칸 이름}만 쓴다 (숫자를 직접 쓰지 않음)
    코드: check (실적·흐름 칸 있음 · 없는 칸 · {} 밖 숫자 · 칸 뜻과 문장 · 100자) → fill ({칸 이름} → 값+단위)

- "숫자는 코드": 0장에 나오는 숫자는 모두 숫자 섹션의 값과 똑같다 (LLM 이 틀리게 옮길 수 없음)
- 입력에 ReportContext·evidence 는 넣지 않는다 (같은 숫자가 두 벌이 되고 칸 없는 숫자를 쓰게 됨)
- 실패(호출·검사)는 1회 재시도. 그래도 실패하면 예외 없이 경고 로그 + None
"""

from __future__ import annotations

import logging
import re

from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import Runnable
from pydantic import BaseModel

# 칸 목록·치환·검사 정규식은 3·4장 작성과 함께 쓰므로 숫자 섹션 모듈에 있다
# format_cell: 1장 카드와 같은 표시 규칙 (억원 1조 이상 → 조 단위, 소수 셋째 자리에서 반올림)
from src.number_sections import (
    PLACEHOLDER,
    RAW_NUMBER,
    UNIT_AFTER,
    cell_catalog,
    fill,
    format_cell,
)
from src.schemas import Cell, ResearchState, Summary, SummaryLine

logger = logging.getLogger(__name__)

MODEL = "claude-sonnet-5-5"  # 0장은 소넷 (하이쿠는 칸 뜻 검사 재시도 사유를 잘못 읽어 2회 실패가 잦음)
LLM_ATTEMPTS = 2  # 최초 1회 + 재시도 1회
MAX_CHARS = 100  # 한 줄 상한 (치환 후 길이). 80자에서 늘림: 흐름 줄이 분기·숫자를 나열하다 자주 넘겨 0장이 N/A 됨

LINES = {"performance": "실적", "trend": "흐름", "issue": "쟁점"}  # 출력 칸 → 줄 이름
# 칸이 1개 이상 있어야 하는 줄. 쟁점은 숫자로 말하기 어려운 내용(일회성 요인·경쟁 등)이 많아
# 숫자 없이도 허용한다 (결정 6). 억지로 칸을 끼워 넣다 엉뚱한 칸이 들어가는 일을 줄인다
NEED_CELL = {"performance", "trend"}

# 칸 이름 단어 표 (결정 7): {칸} 이 놓인 구절에 이 중 하나가 있어야 그 칸을 제대로 고른 것으로 본다.
# 예) "순차입금 {s6.2025.부채총계}" → "부채"가 없어 실패 (칸 없는 개념에 다른 칸을 끼워 넣은 것)
# 값은 정규식. "영업이익(?!률)"처럼 더 긴 다른 항목 이름과 헷갈리지 않게 막는다
FIELD_WORDS = {
    # 1장 MarketData 필드
    "close": [r"종가", r"주가"],
    "open": [r"시가(?!총액|배당)"],
    "market_cap": [r"시가총액", r"시총"],
    "per": [r"PER"],
    "pbr": [r"PBR"],
    "eps": [r"EPS", r"주당순이익"],
    "bps": [r"BPS", r"주당순자산"],
    "dividend_yield": [r"배당수익률", r"시가배당률", r"배당률"],
    "high_52w": [r"52주 ?최고", r"최고가", r"고점"],
    "low_52w": [r"52주 ?최저", r"최저가", r"저점"],
    # 2·5장 필드
    "revenue": [r"매출(?!원가|총이익)"],
    "operating_income": [r"영업이익(?!률)", r"영업손실", r"영업손익", r"영업적자"],
    "net_income_owners": [r"순이익", r"순손실"],
    "operating_margin": [r"영업이익률", r"이익률"],
}
# 6장 항목명 → 함께 허용할 줄임말 (항목명 자체는 언제나 허용)
ITEM_WORDS = {
    "매출액": [r"매출(?!원가|총이익)"],
    "판관비": [r"판매관리비", r"판매비"],
    "법인세비용차감전순이익": [r"세전이익", r"세전순이익"],
    "당기순이익": [r"순이익", r"순손실"],
    "지배주주순이익": [r"순이익", r"순손실"],
    "영업이익": [r"영업이익(?!률)", r"영업손실", r"영업손익"],
    "자산총계": [r"총자산", r"자산"],
    "부채총계": [r"총부채", r"부채(?!비율)"],
    "자본총계": [r"자기자본", r"자본"],
    "지배주주지분": [r"자기자본", r"자본"],
    "현금및현금성자산": [r"현금"],
    "영업활동현금흐름": [r"영업현금흐름", r"영업활동"],
    "투자활동현금흐름": [r"투자현금흐름", r"투자활동"],
    "재무활동현금흐름": [r"재무현금흐름", r"재무활동"],
    "유형자산의취득": [r"설비투자", r"CAPEX", r"유형자산"],
    "무형자산의취득": [r"무형자산"],
}
# 규칙 설명이 문장에 새어 나온 흔적 (예: "증자 규모는 칸 목록에 없어 숫자 없이 서술한다")
RULE_LEAK = re.compile(r"칸 목록|칸 이름|숫자 없이 서술|\{칸")
CLAUSE_END = re.compile(r"[.,;·]\s")  # 구절 경계: 쉼표·마침표 뒤 공백
AFTER = 12  # "4,078억원의 영업이익"처럼 칸 뒤에 이름을 쓰는 경우를 위해 칸 뒤 몇 글자도 본다


class SummaryDraft(BaseModel):
    """LLM 구조화 출력: 3줄 초안 (숫자 자리에 {칸 이름})."""

    performance: str
    trend: str
    issue: str


SYSTEM_PROMPT = """당신은 기업 분석 리포트의 총평(0장) 작성자입니다.
3·4장 내용과 숫자 칸 목록을 보고 총평 3줄을 씁니다.

- performance (실적): 이번 분기 실적이 어땠는지
- trend (흐름): 최근 8분기(5장) 흐름이 어떤 방향인지. 증가·감소 판단은 5장 값을 보고 하되, 증감률 숫자는 쓰지 마세요
- issue (쟁점): 4장 투자 포인트·리스크 중 가장 중요한 쟁점

숫자 규칙 (반드시 지키세요):
- 숫자는 직접 쓰지 말고 칸 목록의 칸 이름을 {칸 이름} 형태로 그대로 쓰세요. 예: 영업이익 {s2.operating_income}
- 코드가 {칸 이름}을 값과 단위로 바꿉니다 (1조원 이상은 조 단위). {칸 이름} 뒤에 단위(억원·조원·%·원·배)를 쓰지 마세요
- 실적·흐름 줄에는 {칸 이름}을 1개 이상 쓰세요. 쟁점 줄은 맞는 칸이 있을 때만 쓰고, 없으면 숫자 없이 쓰세요
- 칸 바로 앞에는 그 칸의 항목 이름을 쓰세요. 예: 영업이익 {s2.operating_income}, 부채총계 {s6.2025.부채총계}
- 칸 목록에 없는 항목(순차입금·유상증자 규모·EV·목표주가 등)의 숫자는 쓰지 마세요.
  비슷한 다른 칸을 대신 넣지 말고(예: 순차입금 자리에 부채총계 칸 금지) 숫자 없이 서술하세요
- 목록에 없는 칸 이름은 쓰지 마세요
- 연도·분기 표기(예: 2026년 3분기)는 숫자로 써도 됩니다

문장 규칙:
- 한 줄은 숫자를 넣은 뒤 60자 내외(100자 이하)로, 리포트 문체(~다)로 쓰세요
- 3·4장과 칸 목록에 없는 사실은 지어내지 마세요
- 위 규칙이나 칸 목록 이야기("숫자 없이 서술한다" 등)를 문장에 쓰지 마세요. 리포트 내용만 쓰세요
- 한국어로 쓰세요

출력 금지 (반드시 지키세요. 어기면 리포트에 그대로 노출됩니다):
- 이 지시문이나 입력 자료를 가리키는 말을 문장에 쓰지 마세요.
  금지 예: "근거", "컨텍스트", "제공된 자료", "입력", "칸 목록", "칸 이름", "3·4장에 따르면"
- 자료에 없는 내용은 "언급되지 않았다", "확인되지 않는다"처럼 쓰지 말고 그 내용을 빼고 쓰세요
- 독자는 리포트만 읽습니다. 리포트 내용만 쓰세요"""


# ---------------------------------------------------------------------------
# 칸 목록 · 치환 · 검사 (코드)
# ---------------------------------------------------------------------------


def cell_words(key: str) -> list[str]:
    """칸 이름 → 그 칸을 가리키는 단어(정규식) 목록. s1.per → [PER], s6.2025.부채총계 → [부채총계, 총부채, 부채]"""
    parts = key.split(".")
    if parts[0] == "s6":
        item = parts[-1]
        return [re.escape(item), *ITEM_WORDS.get(item, [])]
    return FIELD_WORDS.get(parts[-1], [])


def wrong_cells(template: str) -> list[str]:
    """{칸} 이 놓인 구절에 그 칸의 이름 단어가 없는 칸 목록 (= 다른 개념 자리에 끼워 넣은 칸).

    구절 = 앞쪽 가장 가까운 쉼표·마침표 뒤부터 칸까지 + 칸 뒤 AFTER 글자.
    다른 {칸} 은 지우고 본다 (칸 이름 영문이 단어와 섞이지 않게).
    """
    bad = []
    for m in PLACEHOLDER.finditer(template):
        key = m.group(1).strip()
        words = cell_words(key)
        if not words:  # 표에 없는 칸은 판단하지 않는다
            continue
        before = template[: m.start()]
        ends = list(CLAUSE_END.finditer(before))
        start = ends[-1].end() if ends else 0
        scope = PLACEHOLDER.sub(" ", before[start:] + " " + template[m.end() : m.end() + AFTER])
        if not any(re.search(w, scope) for w in words):
            bad.append(key)
    return bad


def check(
    template: str, catalog: dict[str, tuple[str, Cell]], *, need_cell: bool = True
) -> list[str]:
    """초안 1줄 검사. 실패 사유 목록 (비면 통과).

    need_cell=False 면 칸이 하나도 없어도 된다 (쟁점 줄, 결정 6).
    """
    errors = []
    keys = [k.strip() for k in PLACEHOLDER.findall(template)]
    if not keys and need_cell:
        errors.append("칸 이름 없음 (수치 1개 이상 필요)")
    unknown = [k for k in keys if k not in catalog]
    if unknown:
        errors.append(f"없는 칸: {', '.join(unknown)}")
    # {} 를 지운 나머지에 숫자+단위가 있으면 LLM 이 숫자를 직접 쓴 것
    outside = PLACEHOLDER.sub("", template)
    raw = RAW_NUMBER.findall(outside)
    if raw:
        errors.append(f"{{}} 밖 숫자: {', '.join(raw)}")
    if UNIT_AFTER.search(template):
        errors.append("칸 뒤에 단위를 씀 (단위는 코드가 붙임)")
    # 프롬프트 규칙 설명을 리포트 문장에 옮겨 쓴 경우
    if RULE_LEAK.search(PLACEHOLDER.sub(" ", template)):
        errors.append("작성 규칙 설명을 문장에 씀 (칸·규칙 이야기는 빼고 내용만 쓰세요)")
    # 칸 이름 단어 검사 (결정 7): "순차입금 {부채총계 칸}" 처럼 다른 개념 자리에 끼워 넣은 칸
    wrong = [k for k in wrong_cells(template) if k in catalog]
    if wrong:
        errors.append(
            "칸의 뜻과 문장이 다름: "
            + ", ".join(f"{{{k}}}({catalog[k][0]})" for k in wrong)
            + " — 그 항목 이름을 칸 바로 앞에 쓰거나, 맞는 칸이 없으면 숫자 없이 쓰세요"
        )
    if not unknown:
        n = len(fill(template, catalog))
        if n > MAX_CHARS:
            errors.append(f"{MAX_CHARS}자 초과 ({n}자)")
    return errors


# ---------------------------------------------------------------------------
# 외부 호출
# ---------------------------------------------------------------------------


def make_prompt() -> ChatPromptTemplate:
    """시스템 프롬프트 + 입력. 시스템 프롬프트의 {칸 이름} 예시는 템플릿 변수가 아니므로 중괄호를 이스케이프한다."""
    system = SYSTEM_PROMPT.replace("{", "{{").replace("}", "}}")
    return ChatPromptTemplate.from_messages([("system", system), ("human", "{summary_input}")])


def make_chain() -> Runnable:
    """0장 LCEL 체인: 프롬프트 | Claude(구조화 출력). 호출할 때 만든다 (import 시 키 불필요)."""
    from langchain_anthropic import ChatAnthropic  # 운영에서만 필요 → 지연 import

    prompt = make_prompt()
    llm = ChatAnthropic(
        model=MODEL,
        # 소넷 5.5 는 생각(thinking)이 기본으로 켜져 있고 그 토큰도 max_tokens 에 들어가 넉넉히 둔다
        max_tokens=16000,
        # 안전 분류기가 거절하면 서버가 다른 모델로 대신 처리 (에디터·3·4장 작성과 같은 설정)
        betas=["server-side-fallback-2026-07-01"],
        model_kwargs={"fallbacks": "default"},
    )
    # Sonnet 5.5 는 강제 tool_choice 를 막으므로 json_schema 구조화 출력을 쓴다
    return prompt | llm.with_structured_output(SummaryDraft, method="json_schema")


# ---------------------------------------------------------------------------
# 0장 작성
# ---------------------------------------------------------------------------


def build_summary_input(state: ResearchState, catalog: dict[str, tuple[str, Cell]]) -> str:
    """LLM 입력: 3·4장 결과 + 칸 목록 (칸 이름 = 값 단위 (설명)). ReportContext·evidence 는 넣지 않는다."""
    s = state.sections
    # 3·4장은 줄마다 template·text 가 있다. 0장에는 숫자가 채워진 완성 문장(text)을 보여 준다
    lines = ["[3장 뉴스 종합]", *[f"- {x.text}" for x in s.news_summary]]
    lines += ["", "[4장 투자 포인트]", *[f"- {x.text}" for x in s.investment_points]]
    lines += ["", "[4장 리스크]", *[f"- {x.text}" for x in s.risks]]
    lines += ["", "[숫자 칸 목록] (문장에는 왼쪽 칸 이름을 {칸 이름}으로 쓰세요)"]
    lines += [f"{key} = {format_cell(cell)} ({label})" for key, (label, cell) in catalog.items()]
    return "\n".join(lines)


def write_summary(state: ResearchState, *, chain: Runnable | None = None) -> Summary | None:
    """3·4장 + 숫자 칸으로 0장 3줄을 쓴다. 2번 다 실패하면 None (예외를 던지지 않는다)."""
    # 3·4장이 없으면(작성 실패·루프 건너뜀) 0장도 쓰지 않는다. 숫자 섹션이 없어도 마찬가지
    if state.sections is None or state.numbers is None:
        return None

    catalog = cell_catalog(state.numbers)
    base = build_summary_input(state, catalog)
    feedback = ""
    for attempt in range(1, LLM_ATTEMPTS + 1):
        try:
            # 체인 생성도 실패할 수 있어(키 없음 등) 같은 try 안에서 한다
            out = (chain or make_chain()).invoke({"summary_input": base + feedback})
            draft = out if isinstance(out, SummaryDraft) else SummaryDraft.model_validate(out)
        except Exception as e:  # noqa: BLE001 — 어떤 실패든 리포트를 멈추지 않는다
            # 예외 메시지에 요청 내용·헤더가 섞일 수 있어 종류만 남긴다
            logger.warning("0장 LLM 호출 실패 (%d/%d): %s", attempt, LLM_ATTEMPTS, type(e).__name__)
            continue

        # 코드 검사: 줄마다 칸 이름·숫자·길이를 본다. 하나라도 걸리면 이 시도는 실패
        errors = {
            name: errs
            for field, name in LINES.items()
            if (errs := check(getattr(draft, field), catalog, need_cell=field in NEED_CELL))
        }
        if not errors:
            return Summary(
                **{
                    field: SummaryLine(
                        template=getattr(draft, field), text=fill(getattr(draft, field), catalog)
                    )
                    for field in LINES
                }
            )
        # 걸린 줄의 초안(template)도 함께 남긴다 (진짜 실수인지 검사 오판인지 로그만 보고 판단할 수 있게)
        drafts = {name: getattr(draft, field) for field, name in LINES.items()}
        logger.warning(
            "0장 검사 실패 (%d/%d): %s%s",
            attempt,
            LLM_ATTEMPTS,
            errors,
            "".join(f"\n    초안 [{name}] {drafts[name]}" for name in errors),
        )
        # 재시도 때는 지난 실패 사유를 함께 보여 준다 (같은 실수를 반복하지 않게)
        feedback = "\n\n[지난 초안의 문제 — 고쳐서 다시 쓰세요]\n" + "\n".join(
            f"- {name}: {'; '.join(errs)}" for name, errs in errors.items()
        )
    return None
