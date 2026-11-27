"""뉴스 검색 도구 통합 테스트: 실제 Tavily(search·extract). 키가 없으면 건너뛴다 (도구는 LLM 을 부르지 않음)."""

import os
from datetime import date, datetime

import pytest

from src.schemas import CompanyId, ReportContext, SourceResult
from src.tools.news_search import search_news

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 18, 9, 0)
D0 = date(2026, 10, 8)  # 삼성전자 2026 3분기 잠정실적 공시일 (실적발표일 통합 테스트 기준)


@pytest.fixture(autouse=True)
def need_keys():
    for k in ("TAVILY_API_KEY",):
        if not os.getenv(k):
            pytest.skip(f"{k} 없음")


def samsung_context():
    # 이 도구는 company·as_of·earnings_date 만 읽는다 → 수집 결과는 자리만 채운다
    def stub(src):
        return SourceResult(source=src, collected_at=NOW, status="error", error="통합 테스트 생략")

    return ReportContext(
        company=CompanyId(ticker="005930", corp_code="00126380", name="삼성전자"),
        as_of=date(2026, 11, 18),
        market=stub("KRX"),
        disclosure=stub("DART"),
        financial=stub("DART"),
        earnings_date=D0,
    )


@pytest.mark.spec(
    "통합: 삼성전자 + 검색어 '삼성전자 영업이익 급증' → 기사 1개, 발행일이 기간 안, 본문 있음"
)
def test_samsung_query():
    # 작업자가 만들었다고 보고 검색어를 직접 넣는다
    r = search_news("삼성전자 영업이익 급증", samsung_context())
    print("상태:", r.status, "| 검색어:", r.query, "| 기간:", r.bgn_de, "~", r.end_de)
    if r.article:
        a = r.article
        print("기사:", a.title, "|", a.published_date, "| score", a.score, "|", a.url)
        print("본문 길이:", len(a.raw_content or ""))
    print("오류:", r.error)

    assert r.status == "success", r.error
    assert r.query == "삼성전자 영업이익 급증"
    assert (r.bgn_de, r.end_de) == (date(2026, 10, 8), date(2026, 10, 15))
    a = r.article
    assert a.published_date is not None and r.bgn_de <= a.published_date <= r.end_de
    assert a.raw_content and len(a.raw_content) > 200
