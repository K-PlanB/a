"""에디터 ② 통합 테스트: 실제 수집 → 실제 작업자 2명 → 실제 에디터 ② 검수. 키가 없으면 건너뛴다."""

import os
from datetime import date

import pytest

from src.collect import build_report_context
from src.editor2 import review
from src.schemas import CompanyId, NewsSearchResult, ResearchState, Task
from src.tools import disclosure_excerpt
from src.worker import run_worker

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
    "통합: 삼성전자 1라운드 작업자 결과 → 에디터 ② → evidence 1개 이상, 모든 evidence 의 source 가 도구 결과에 있음"
)
def test_samsung_review():
    ctx = build_report_context(SAMSUNG, AS_OF)
    tasks = [
        Task(
            id="r1-t1",
            question="삼성전자 2026년 3분기 영업이익이 크게 늘어난 원인은 무엇인가?",
            item="이상 신호 원인",
            clue="3분기 잠정실적 영업이익 급증, HBM·메모리 가격",
            done_criteria="영업이익 증가 원인을 설명하는 기사 근거 1건 이상",
        ),
        Task(
            id="r1-t2",
            question="3분기 실적 이후 삼성전자에 제기되는 리스크 요인은 무엇인가?",
            item="리스크",
            clue="완제품(DX) 부문 수익성, 메모리 가격 고점 우려",
            done_criteria="리스크를 설명하는 근거 1건 이상",
        ),
    ]
    results = [run_worker(t, ctx) for t in tasks]
    r = review(ResearchState(context=ctx, results=results))

    print("evidence:", len(r.evidence), "| failed:", len(r.failed))
    for e in r.evidence:
        where = e.source.url or e.source.rcept_no
        print(
            f"  ✓ [{e.task_id} {e.item}] {e.claim}\n      인용: {e.quote[:80]}… ({e.source.type} {where})"
        )
    for f in r.failed:
        print(f"  ✗ [{f.task_id} {f.item}] {f.reason}")

    assert len(r.evidence) >= 1
    # 근거의 출처는 코드가 도구 결과에서 만든다 → 모두 실제 도구 결과에 있어야 한다
    urls = {
        x.article.url
        for w in results
        for x in w.tool_results
        if isinstance(x, NewsSearchResult) and x.article
    }
    rnos = {
        x.rcept_no for w in results for x in w.tool_results if not isinstance(x, NewsSearchResult)
    }
    for e in r.evidence:
        assert (e.source.url in urls) if e.source.type == "news" else (e.source.rcept_no in rnos)
        assert e.item == {"r1-t1": "이상 신호 원인", "r1-t2": "리스크"}[e.task_id]
