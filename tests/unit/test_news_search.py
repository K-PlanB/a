"""뉴스 검색 도구 단위 테스트 (function_spec/뉴스검색도구.md). 가짜 Tavily 주입, 네트워크 없음."""

import inspect
import logging
from datetime import date, datetime

import pytest

from src.schemas import CompanyId, ReportContext, SourceResult
from src.tools import news_search
from src.tools.news_search import TavilyKeyError, search_news

NOW = datetime(2026, 11, 18, 9, 0)
D0 = date(2026, 10, 8)
AS_OF = date(2026, 11, 18)
URL = "https://news.example.com/a1"


def make_context(*, earnings_date=D0, as_of=AS_OF, name="삼성전자"):
    def empty(src):
        return SourceResult(source=src, collected_at=NOW, status="error", error="테스트")

    return ReportContext(
        company=CompanyId(ticker="005930", corp_code="00126380", name=name),
        as_of=as_of,
        market=empty("KRX"),
        disclosure=empty("DART"),
        financial=empty("DART"),
        earnings_date=earnings_date,
    )


class Fake:
    """가짜 Tavily 호출: 응답(또는 예외)을 차례로 돌려주고 payload 를 기록한다."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.payloads = []

    def __call__(self, payload):
        self.payloads.append(payload)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def hit(url=URL):
    return {
        "results": [
            {
                "url": url,
                "title": "삼성전자 3분기 영업이익 107조",
                "content": "HBM 판매 증가로 이익 개선",
                "score": 0.82,
                "published_date": "Thu, 08 Oct 2026 00:00:00 GMT",
            }
        ]
    }


def body(url=URL):
    return {"results": [{"url": url, "raw_content": "본문 전체"}], "failed_results": []}


def run(query="삼성전자 HBM 실적", *, ctx=None, search=None, extract=None):
    search = search or Fake(hit())
    extract = extract or Fake(body())
    waits = []
    r = search_news(
        query, ctx or make_context(), search=search, extract=extract, sleep=waits.append
    )
    return r, search, extract, waits


# ── 처리 규칙 ──────────────────────────────────────────────────────────────


@pytest.mark.spec("검색 기간: D0 ~ D0+7 (코드가 계산)")
def test_period_d0_plus_7():
    r, search, *_ = run()
    assert search.payloads[0]["start_date"] == "2026-10-08"
    assert search.payloads[0]["end_date"] == "2026-10-15"
    assert (r.bgn_de, r.end_de) == (date(2026, 10, 8), date(2026, 10, 15))


@pytest.mark.spec("D0+7 이 as_of 보다 미래면 끝을 as_of 로 자른다")
def test_period_clamped_to_as_of():
    r, search, *_ = run(ctx=make_context(as_of=date(2026, 10, 11)))
    assert search.payloads[0]["start_date"] == "2026-10-08"
    assert search.payloads[0]["end_date"] == "2026-10-11"
    assert r.end_de == date(2026, 10, 11)


@pytest.mark.spec("Tavily search: topic=news, max_results=1 (상위 1개만)")
def test_search_params():
    _, search, *_ = run()
    p = search.payloads[0]
    assert p["topic"] == "news"
    assert p["max_results"] == 1


@pytest.mark.spec("작업자가 넘긴 검색어가 Tavily 쿼리로 들어간다")
def test_query_passed_through():
    r, search, *_ = run("삼성전자 HBM 실적")
    assert search.payloads[0]["query"] == "삼성전자 HBM 실적"
    assert r.query == "삼성전자 HBM 실적"


@pytest.mark.spec("검색어에 기업명이 반드시 들어간다: 없으면 코드가 앞에 붙인다")
def test_query_without_company_prefixed():
    r, search, *_ = run("HBM 실적")
    assert search.payloads[0]["query"] == "삼성전자 HBM 실적"
    assert r.query == "삼성전자 HBM 실적"


@pytest.mark.spec("검색어에 기업명이 반드시 들어간다: 없으면 코드가 앞에 붙인다")
def test_query_company_space_insensitive():
    _, search, *_ = run("삼성 전자 실적")
    assert search.payloads[0]["query"] == "삼성 전자 실적"


@pytest.mark.spec("도구는 LLM 을 부르지 않는다 (입력은 query 와 context 뿐)")
def test_no_llm_inputs():
    params = inspect.signature(search_news).parameters
    assert list(params)[:2] == ["query", "context"]
    assert "chain" not in params and "task" not in params
    assert not hasattr(news_search, "make_query_chain")


@pytest.mark.spec("상위 1개 기사의 본문을 Tavily extract 로 꺼낸다")
def test_extract_top_url():
    r, _, extract, _ = run()
    assert extract.payloads == [{"urls": [URL]}]
    assert r.article.raw_content == "본문 전체"


# ── 상태 판정 ──────────────────────────────────────────────────────────────


@pytest.mark.spec("상태: 검색 1건 + 추출 성공 → success, article 전부 채움")
def test_success():
    r, *_ = run()
    assert r.status == "success"
    assert r.error is None
    a = r.article
    assert a.title == "삼성전자 3분기 영업이익 107조"
    assert a.url == URL
    assert a.published_date == date(2026, 10, 8)
    assert a.score == pytest.approx(0.82)
    assert a.snippet == "HBM 판매 증가로 이익 개선"
    assert a.raw_content == "본문 전체"


@pytest.mark.spec("상태: 검색 1건 + 추출 실패 → partial, raw_content=None, snippet 유지")
def test_partial_failed_results():
    ext = Fake({"results": [], "failed_results": [{"url": URL, "error": "blocked"}]})
    r, *_ = run(extract=ext)
    assert r.status == "partial"
    assert r.article.raw_content is None
    assert r.article.snippet == "HBM 판매 증가로 이익 개선"
    assert "blocked" in r.error


@pytest.mark.spec("상태: 검색 1건 + 추출 실패 → partial, raw_content=None, snippet 유지")
def test_partial_extract_exception():
    ext = Fake(*[ConnectionError("x")] * 4)
    r, *_ = run(extract=ext)
    assert r.status == "partial"
    assert r.article.raw_content is None
    assert r.error


@pytest.mark.spec("상태: 검색 0건 → empty")
def test_empty():
    r, _, extract, _ = run(search=Fake({"results": []}))
    assert r.status == "empty"
    assert r.article is None
    assert r.error == "검색 결과 없음"
    assert extract.payloads == []


@pytest.mark.spec("상태: earnings_date 가 None → error, Tavily 호출 안 함")
def test_no_d0():
    r, search, extract, _ = run(ctx=make_context(earnings_date=None))
    assert r.status == "error"
    assert r.error == "D0 없음"
    assert search.payloads == [] and extract.payloads == []


@pytest.mark.spec("상태: 빈 검색어 → error, Tavily 호출 안 함")
@pytest.mark.parametrize("q", ["", "   "])
def test_blank_query(q):
    r, search, extract, _ = run(q)
    assert r.status == "error"
    assert r.error == "빈 검색어"
    assert r.query is None
    assert search.payloads == [] and extract.payloads == []


@pytest.mark.spec("Tavily 재시도: 실패 후 성공 → 정상 (대기 1초)")
def test_tavily_retry_then_success():
    search = Fake(ConnectionError("x"), hit())
    r, _, _, waits = run(search=search)
    assert r.status == "success"
    assert len(search.payloads) == 2
    assert waits == [1]


@pytest.mark.spec("상태: Tavily 재시도 소진 (4회 실패) → error")
def test_tavily_retry_exhausted():
    search = Fake(*[ConnectionError("x")] * 4)
    r, _, _, waits = run(search=search)
    assert r.status == "error"
    assert len(search.payloads) == 4
    assert waits == [1, 2, 4]


@pytest.mark.spec("상태: Tavily 키 없음·키 오류(401) → 재시도 없이 error")
def test_tavily_key_error_no_retry():
    search = Fake(TavilyKeyError("Tavily 키 오류 (401)"))
    r, _, _, waits = run(search=search)
    assert r.status == "error"
    assert "401" in r.error
    assert len(search.payloads) == 1
    assert waits == []


@pytest.mark.spec("상태: Tavily 키 없음·키 오류(401) → 재시도 없이 error")
def test_missing_key_real_post(monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    with pytest.raises(TavilyKeyError):
        news_search.tavily_search({"query": "x"})


@pytest.mark.spec("키가 로그(caplog)·error 에 없음")
def test_secret_not_leaked(monkeypatch, caplog):
    secret = "tvly-SECRET-123"
    monkeypatch.setenv("TAVILY_API_KEY", secret)
    search = Fake(ConnectionError(f"bad {secret}"), *[ConnectionError(secret)] * 3)
    with caplog.at_level(logging.WARNING):
        r, *_ = run(search=search)
    assert secret not in caplog.text
    assert secret not in (r.error or "")
    ext = Fake({"results": [], "failed_results": [{"url": URL, "error": f"x {secret}"}]})
    r2, *_ = run(extract=ext)
    assert secret not in (r2.error or "")


@pytest.mark.spec("예외를 밖으로 던지지 않는다")
def test_never_raises_on_bad_response():
    # results 가 None 이거나, 행에 url 이 없는 이상한 응답이어도 예외 없이 끝나야 한다
    r, *_ = run(search=Fake({"results": None}))
    assert r.status == "empty"
    r2, *_ = run(search=Fake({"results": [{"title": "url 없음"}]}))
    assert r2.status == "error"
    assert "형식" in r2.error


@pytest.mark.spec("published_date 를 못 읽으면 None")
def test_bad_published_date():
    h = hit()
    h["results"][0]["published_date"] = "어제"
    r, *_ = run(search=Fake(h))
    assert r.article.published_date is None


@pytest.mark.spec("발행 시각은 한국 날짜로 바꾼다 (결정 7)")
@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("Wed, 07 Oct 2026 22:50:00 GMT", date(2026, 10, 8)),
        ("Wed, 07 Oct 2026 14:59:59 GMT", date(2026, 10, 7)),
        ("Thu, 08 Oct 2026 07:50:00 +0900", date(2026, 10, 8)),
        ("Wed, 07 Oct 2026 22:50:00 -0000", date(2026, 10, 8)),
        ("2026-10-07T22:50:00Z", date(2026, 10, 8)),
        ("2026-10-07T22:50:00", date(2026, 10, 8)),
        ("2026-10-08", date(2026, 10, 8)),
        ("9999-12-31T23:59:59Z", None),
    ],
)
def test_published_date_kst(raw, want):
    h = hit()
    h["results"][0]["published_date"] = raw
    r, *_ = run(search=Fake(h))
    assert r.article.published_date == want


@pytest.mark.spec("기사가 아닌 도메인을 빼고 검색 (결정 8)")
def test_exclude_domains():
    _, search, *_ = run()
    assert search.payloads[0]["exclude_domains"] == ["tavily.com"]
    assert search.payloads[0]["max_results"] == 1


@pytest.mark.spec("제외 도메인이 그래도 오면 empty, extract 안 함 (결정 8)")
@pytest.mark.parametrize(
    "url", ["https://tavily.com/knowledge/company/abc", "https://www.tavily.com/knowledge/x"]
)
def test_non_article_is_empty(url):
    r, _, extract, _ = run(search=Fake(hit(url)))
    assert (r.status, r.error) == ("empty", "기사가 아닌 검색 결과")
    assert r.article is None and extract.payloads == []


@pytest.mark.spec("비슷한 이름의 다른 도메인·깨진 주소는 막지 않음 (결정 8)")
@pytest.mark.parametrize("url", ["https://nottavily.com/a", "https://[broken"])
def test_other_domain_kept(url):
    r, *_ = run(search=Fake(hit(url)), extract=Fake(body(url)))
    assert r.status == "success"
