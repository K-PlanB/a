"""작성 채점기: 독자가 읽는 3·4장·0장 문장이 근거에 기대고 있는가.

두 가지를 잰다.
    직접 쓴 숫자 (코드)  {칸} 밖에 LLM 이 직접 쓴 "숫자+단위"가 근거(claim·quote)에 있는가
                        3·4장은 근거에만 있는 숫자를 직접 쓸 수 있다 → 근거에서 못 찾으면 "출처 불명 숫자"
                        0장은 숫자를 모두 칸으로 넣어야 해서 직접 쓴 숫자 자체가 위반이다
    근거 없는 문장 (LLM)  3·4장 문장마다 근거 목록·숫자 칸만으로 뒷받침되는지 판정 (LLM 심판)
                        심판도 틀릴 수 있다 → labels/ 로 심판을 검증하기 전에는 참고 지표로 본다

재료: 리포트 전체 실행이 남긴 state.json (sections·summary·evidence·numbers)
"""

from __future__ import annotations

import re

from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel

from src.number_sections import PLACEHOLDER, RAW_NUMBER, cell_catalog
from src.schemas import ResearchState

JUDGE_MODEL = "claude-sonnet-5-5"  # 심판은 작성자(오퍼스)와 다른 모델로 (자기 글 편들기 방지)

PARTS = {"news_summary": "3장 뉴스", "investment_points": "4장 투자포인트", "risks": "4장 리스크"}


def _digits(s: str) -> str:
    """비교용 숫자 정규화: 쉼표·공백 제거 ("5,523 억원" → "5523억원")."""
    return re.sub(r"[,\s]", "", s)


def direct_numbers(state: ResearchState) -> dict:
    """{칸} 밖에 직접 쓴 숫자를 찾아 근거에 있는지 본다."""
    corpus = _digits(" ".join(f"{e.claim} {e.quote}" for e in state.evidence))
    rows = []
    lines = []
    if state.sections:
        for field, label in PARTS.items():
            lines += [(label, ln.template) for ln in getattr(state.sections, field)]
    if state.summary:
        lines += [
            (f"0장 {k}", getattr(state.summary, k).template)
            for k in ("performance", "trend", "issue")
        ]
    for where, template in lines:
        outside = PLACEHOLDER.sub(" ", template)
        for m in RAW_NUMBER.finditer(outside):
            raw = m.group(0).strip()
            number = re.match(r"[\d,.]+", raw).group(0).rstrip(".,")
            found = _digits(number) in corpus  # 숫자 부분이 근거 원문 어딘가에 있나
            rows.append({"where": where, "number": raw, "in_evidence": found})
    zero = [r for r in rows if r["where"].startswith("0장")]
    return {
        "total": len(rows),
        "unsourced": sum(not r["in_evidence"] for r in rows if not r["where"].startswith("0장")),
        "summary_violations": len(zero),  # 0장은 직접 쓴 숫자 자체가 규칙 위반
        "items": rows,
    }


# ── LLM 심판 ──────────────────────────────────────────────────────────────


class LineVerdict(BaseModel):
    """문장 1개 판정. reason 을 supported 보다 먼저 두어, 이유를 다 쓴 뒤 결론을 내게 한다.

    (처음엔 supported 가 먼저였다. 사유는 "문제 없어 보임"인데 판정은 false 인 자기모순이 나왔다)
    """

    no: int
    reason: str  # 근거와 대조한 결과 (항상 쓴다)
    supported: bool


class JudgeOut(BaseModel):
    verdicts: list[LineVerdict]


# 판정 기준: 느슨 (2026-11-25 사용자 결정)
# 근거에서 합리적으로 끌어낸 해석은 통과, 근거에 없는 사실·숫자를 지어낸 것만 실패
JUDGE_PROMPT = """당신은 기업 분석 리포트의 사실 검수자입니다.
리포트 문장마다 아래 [근거]와 [숫자 칸]만으로 뒷받침되는지 판정합니다.

판정 기준:
- supported=true: 문장의 사실·수치가 근거나 숫자 칸에 있습니다.
  근거에서 합리적으로 끌어낸 해석·전망·평가도 true 입니다 (예: 가격 상승 전망 → "수익성 유지 여지").
  표현을 바꾼 요약도 true 입니다.
- supported=false: 근거·숫자 칸에 없는 사실이나 수치를 새로 만들었거나, 근거와 반대로 말합니다.
  (예: 근거에 없는 원인을 사실처럼 단정, 근거와 다른 숫자, 다른 회사 이야기)
- 일반 상식이나 당신이 아는 사실로 보충하지 마세요. 주어진 근거만 봅니다.

출력: 문장 번호마다 reason 에 근거와 대조한 결과를 먼저 짧게 쓰고, 그 결론대로 supported 를 정하세요."""


def make_judge():
    """심판 체인 (호출할 때 만든다: import 시 키 불필요)."""
    from langchain_anthropic import ChatAnthropic

    llm = ChatAnthropic(
        model=JUDGE_MODEL,
        max_tokens=8000,
        timeout=120,
        max_retries=1,
        betas=["server-side-fallback-2026-07-01"],
        model_kwargs={"fallbacks": "default"},
    )
    prompt = ChatPromptTemplate.from_messages(
        [("system", JUDGE_PROMPT), ("human", "{judge_input}")]
    )
    return prompt | llm.with_structured_output(JudgeOut, method="json_schema")


def judge_lines(state: ResearchState) -> list[tuple[str, str]]:
    """심판에게 보일 3·4장 문장 (장 이름, 완성 문장)."""
    if not state.sections:
        return []
    return [(label, ln.text) for f, label in PARTS.items() for ln in getattr(state.sections, f)]


def cell_value(cell) -> str:
    """심판에게 보일 칸 값. 2장 카드 글자는 단위까지 붙어 있고("3.47조원"), 5장 표 글자는 숫자만 있다("28,856").
    단위가 이미 붙어 있으면 다시 붙이지 않는다 (예전엔 "3.47조원 억원"이 됐다)."""
    if cell.text.endswith(("원", "%", "배")):
        return cell.text
    return f"{cell.text}{cell.unit}"


def build_judge_input(state: ResearchState, lines: list[tuple[str, str]]) -> str:
    parts = ["[근거]"]
    for i, e in enumerate(state.evidence, 1):
        parts.append(f"{i}. ({e.item}) {e.claim}\n   인용: {e.quote}\n   출처: {e.source.title}")
    if state.numbers:
        parts.append("\n[숫자 칸]")
        for desc, cell in cell_catalog(state.numbers, (2, 5)).values():
            parts.append(f"- {desc}: {cell_value(cell)}")
    parts.append("\n[판정할 문장]")
    parts += [f"{no}. ({label}) {text}" for no, (label, text) in enumerate(lines, 1)]
    return "\n".join(parts)


def judge_many(
    state: ResearchState, lines: list[tuple[str, str]], judge, repeat: int
) -> list[dict]:
    """문장 목록을 repeat 번 판정해 문장별 다수결. 심판 실패 회차는 None 표."""
    if not lines:
        return []
    payload = {"judge_input": build_judge_input(state, lines)}
    runs = []
    for _ in range(repeat):
        try:
            out = judge.invoke(payload)
            out = out if isinstance(out, JudgeOut) else JudgeOut.model_validate(out)
            runs.append({v.no: v for v in out.verdicts})
        except Exception:  # noqa: BLE001 — 심판 실패는 그 회차만 빼고 센다
            runs.append(None)
    items = []
    for no, (label, text) in enumerate(lines, 1):
        got = [r[no] for r in runs if r and no in r]
        votes = [r[no].supported if r and no in r else None for r in runs]
        vs = [v for v in votes if v is not None]
        items.append(
            {
                "where": label,
                "text": text,
                "votes": votes,
                "supported": None if not vs else sum(vs) * 2 > len(vs),
                # "근거 없음" 표를 던진 회차의 이유만 모은다
                "reasons": sorted({v.reason for v in got if not v.supported}),
            }
        )
    return items


def unsupported_lines(state: ResearchState, judge, repeat: int = 3) -> dict:
    """3·4장 문장별 뒷받침 여부 (repeat 번 다수결)."""
    items = judge_many(state, judge_lines(state), judge, repeat)
    if not items:
        return {"total": 0, "unsupported": 0, "flipping": 0, "items": [], "note": "3·4장 없음"}
    return {
        "total": len(items),
        "unsupported": sum(i["supported"] is False for i in items),
        "flipping": sum(len({v for v in i["votes"] if v is not None}) > 1 for i in items),
        "items": items,
    }


def grade(state: ResearchState, judge=None, repeat: int = 3) -> dict:
    return {
        "direct_numbers": direct_numbers(state),
        "lines": unsupported_lines(state, judge or make_judge(), repeat),
    }


def report(company: str, s: dict) -> list[str]:
    d, ln = s["direct_numbers"], s["lines"]
    head = (
        f"작성 {company}  직접 쓴 숫자 {d['total']}개 중 출처 불명 {d['unsourced']}개"
        f" · 0장 위반 {d['summary_violations']}개"
        f" · 근거 없는 문장 {ln['unsupported']}/{ln['total']} (AI 심판)"
    )
    lines = [head]
    lines += [
        f'    ? {r["where"]} "{r["number"]}" 근거에서 못 찾음'
        for r in d["items"]
        if not r["in_evidence"]
    ]
    lines += [
        f"    ✗ {i['where']} {i['text'][:50]}… → {'; '.join(i['reasons'])[:80]}"
        for i in ln["items"]
        if i["supported"] is False
    ]
    return lines
