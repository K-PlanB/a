"""에디터 ① 통합 테스트: 실제 수집 → 실제 Claude(Sonnet 5.5) 1회. 키가 없으면 건너뛴다."""

import os
from datetime import date

import pytest

from src.collect import build_report_context
from src.editor import build_editor_input, editor_plan, needs_research
from src.schemas import CompanyId, ResearchState

pytestmark = pytest.mark.integration

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
AS_OF = date(2026, 11, 17)


@pytest.fixture(autouse=True)
def need_keys():
    for k in ("DART_API_KEY", "ANTHROPIC_API_KEY"):
        if not os.getenv(k):
            pytest.skip(f"{k} 없음")


@pytest.mark.spec("통합: 삼성전자 ReportContext 로 1라운드 작업이 1~6개, section 이 3·4만")
def test_samsung_round1():
    ctx = build_report_context(SAMSUNG, AS_OF)
    assert needs_research(ctx), "D0 가 없으면 이 테스트의 전제가 깨진다"
    state = ResearchState(context=ctx)

    inp = build_editor_input(state)
    print("LLM 입력 크기(문자):", len(inp.model_dump_json()))

    r = editor_plan(state)
    for c in r.checklist:
        print("체크", c.section, c.met, c.item, "-", c.reason)
    for t in r.tasks:
        print(t.id, t.section, t.question, "| 단서:", t.clue, "| 완료:", t.done_criteria)

    assert r.sufficient is False
    assert 1 <= len(r.tasks) <= 6
    assert {t.section for t in r.tasks} <= {3, 4}
    assert [t.id for t in r.tasks] == [f"r1-t{i}" for i in range(1, len(r.tasks) + 1)]
