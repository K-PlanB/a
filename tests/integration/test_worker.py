"""작업자 통합 테스트: 실제 수집 → 실제 Sonnet + 실제 도구(Tavily·DART·OpenAI). 키가 없으면 건너뛴다."""

import os
from datetime import date

import pytest

from src.collect import build_report_context
from src.schemas import CompanyId, Task
from src.tools import disclosure_excerpt
from src.worker import MAX_TOOL_CALLS, build_worker_prompt, run_worker

pytestmark = pytest.mark.integration

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
AS_OF = date(2026, 11, 18)


@pytest.fixture(autouse=True)
def need_keys():
    for k in ("DART_API_KEY", "ANTHROPIC_API_KEY", "TAVILY_API_KEY", "OPENAI_API_KEY"):
        if not os.getenv(k):
            pytest.skip(f"{k} 없음")
    disclosure_excerpt._CACHE.clear()


@pytest.mark.spec(
    "통합: 삼성전자 ReportContext + 3장 작업 1개 → done, 도구 결과 1개 이상, 도구 호출 4회 이하"
)
def test_samsung_section3_worker():
    ctx = build_report_context(SAMSUNG, AS_OF)
    task = Task(
        id="r1-t1",
        question="삼성전자 2026년 3분기 영업이익이 크게 늘어난 원인은 무엇인가?",
        item="이상 신호 원인",
        clue="3분기 잠정실적 영업이익 전년 동기 대비 급증, 분기보고서 부문별 실적",
        done_criteria="영업이익 증가 원인을 설명하는 기사 또는 공시 근거 1건 이상",
    )
    print("프롬프트 길이(문자):", len(build_worker_prompt(task, ctx)))

    r = run_worker(task, ctx)
    print("상태:", r.status, "| 오류:", r.error, "| 도구 결과:", len(r.tool_results))
    for i, x in enumerate(r.tool_results, 1):
        kind = type(x).__name__
        if kind == "NewsSearchResult":
            title = x.article.title if x.article else None
            print(f"  {i}. 뉴스 [{x.status}] 검색어={x.query!r} → {title}")
        else:
            print(
                f"  {i}. 공시 [{x.status}] {x.rcept_no} focus={x.focus!r} → {x.method}, {len(x.text or '')}자"
            )

    assert r.status == "done", r.error
    assert 1 <= len(r.tool_results) <= MAX_TOOL_CALLS
    assert r.task == task
