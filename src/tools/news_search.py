"""작업자 도구 ①: 뉴스 검색 (function_spec/뉴스검색도구.md).

흐름: (작업자가 만든) 2~3단어 검색어 → 기업명 확인 → Tavily search 상위 1개 → Tavily extract 본문 → 끝

- 도구는 LLM 을 부르지 않는다. 작업자가 Task 를 보고 도구를 고르면서 검색어도 함께 만든다
- 검색 기간 D0 ~ min(D0+7, as_of) 은 코드가 계산한다 (LLM에 날짜를 맡기지 않음)
- 예외를 밖으로 던지지 않는다. 모든 실패는 NewsSearchResult(status, error) 로 돌려준다
- Tavily 는 최초 1회 + 재시도 3회 (DART 공용 모듈과 같음)
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from src.schemas import NewsArticle, NewsSearchResult, ReportContext

logger = logging.getLogger(__name__)

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
SEARCH_DAYS = 7  # 검색 기간 D0 ~ D0+7 (결정 1)
MAX_RESULTS = 1  # Tavily 상위 1개만 (결정 3)
# 기사가 아닌 곳. topic="news" 여도 Tavily 자체 기업 소개 쪽이 1위로 온다 (결정 8)
EXCLUDE_DOMAINS = ["tavily.com"]
KST = timezone(timedelta(hours=9))  # D0 가 한국 날짜라 기사 날짜도 한국 기준으로 맞춘다
RETRY_WAITS: tuple[float, ...] = (1, 2, 4)  # Tavily 재시도 대기(초)

# 로그·error 에 절대 나오면 안 되는 환경변수
SECRET_ENV_KEYS = ("TAVILY_API_KEY",)

Search = Callable[[dict], dict]
Extract = Callable[[dict], dict]


class TavilyKeyError(Exception):
    """Tavily 키 없음·키 오류(401/403). 다시 해도 결과가 같아 재시도하지 않는다."""


# ---------------------------------------------------------------------------
# 외부 호출 (테스트에서 바꿔 끼우기 쉽도록 얇게 분리)
# ---------------------------------------------------------------------------


def tavily_search(payload: dict) -> dict:
    """Tavily search 한 번. 응답 JSON 을 그대로 돌려준다."""
    return _post(TAVILY_SEARCH_URL, payload, timeout=30)


def tavily_extract(payload: dict) -> dict:
    """Tavily extract 한 번. 응답 JSON 을 그대로 돌려준다."""
    return _post(TAVILY_EXTRACT_URL, payload, timeout=60)


def _post(url: str, payload: dict, timeout: int) -> dict:
    import requests

    key = os.getenv("TAVILY_API_KEY")
    if not key:
        raise TavilyKeyError("TAVILY_API_KEY 없음")
    # 키는 URL 이 아니라 헤더에 넣는다 → 예외 메시지(URL 포함)에 키가 섞이지 않는다
    resp = requests.post(
        url, json=payload, headers={"Authorization": f"Bearer {key}"}, timeout=timeout
    )
    if resp.status_code in (401, 403):
        raise TavilyKeyError(f"Tavily 키 오류 ({resp.status_code})")
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# 본체
# ---------------------------------------------------------------------------


def search_news(
    query: str,
    context: ReportContext,
    *,
    search: Search = tavily_search,
    extract: Extract = tavily_extract,
    sleep: Callable[[float], None] = time.sleep,
) -> NewsSearchResult:
    """작업자가 만든 검색어로 뉴스 1건을 찾아 본문까지 꺼낸다. 예외를 던지지 않는다.

    query 는 작업자(LLM)가 채우고, context 는 코드가 넣는다 (기업명·D0·as_of).
    """

    def fail(status, error, **kw) -> NewsSearchResult:
        return NewsSearchResult(status=status, error=_mask(error), **kw)

    # 1) 검색 기간은 코드가 정한다. D0 가 없으면 Tavily 를 부르지 않는다
    d0 = context.earnings_date
    if d0 is None:
        return fail("error", "D0 없음")
    bgn_de, end_de = search_period(d0, context.as_of)
    period = {"bgn_de": bgn_de, "end_de": end_de}

    # 2) 검색어: 비어 있으면 부르지 않는다. 기업명이 빠졌으면 코드가 앞에 붙인다 (결정 6)
    if not (query or "").strip():
        return fail("error", "빈 검색어", **period)
    query = ensure_company(query, context.company.name)

    # 3) Tavily search: 상위 1개만 (결정 3)
    payload = {
        "query": query,
        "topic": "news",
        "max_results": MAX_RESULTS,
        "exclude_domains": EXCLUDE_DOMAINS,  # 빼고 나서의 1위를 받는다
        "start_date": bgn_de.isoformat(),
        "end_date": end_de.isoformat(),
    }
    try:
        resp = _retry(lambda: search(payload), sleep, label="Tavily search")
    except TavilyKeyError as e:
        return fail("error", str(e), query=query, **period)
    except Exception as e:  # noqa: BLE001 — 재시도를 다 써도 실패 → error 로 돌려준다
        return fail("error", f"Tavily search 실패: {type(e).__name__}", query=query, **period)

    results = resp.get("results") or []
    if not results:
        return fail("empty", "검색 결과 없음", query=query, **period)
    top = results[0]
    try:
        article = NewsArticle(
            title=top.get("title") or "",
            url=top["url"],
            published_date=_parse_date(top.get("published_date")),
            score=float(top.get("score") or 0.0),
            snippet=top.get("content") or "",
        )
    except Exception as e:  # noqa: BLE001 — 응답 모양이 예상과 다르면 예외 대신 error
        return fail("error", f"Tavily 응답 형식 오류: {type(e).__name__}", query=query, **period)

    if _excluded(article.url):  # 제외를 요청했는데도 오면 기사로 주지 않는다
        return fail("empty", "기사가 아닌 검색 결과", query=query, **period)

    # 4) Tavily extract: 그 기사 본문을 꺼낸다. 실패해도 검색 요약은 남긴다 (partial)
    raw_content, reason = _extract_body(article.url, extract, sleep)
    if raw_content is None:
        return fail("partial", reason, query=query, article=article, **period)
    article.raw_content = raw_content
    return NewsSearchResult(query=query, status="success", article=article, **period)


def search_period(d0: date, as_of: date) -> tuple[date, date]:
    """검색 기간 D0 ~ D0+7. 끝이 as_of(리포트 기준일)보다 미래면 as_of 에서 자른다 (결정 5)."""
    return d0, min(d0 + timedelta(days=SEARCH_DAYS), as_of)


def _excluded(url: str) -> bool:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:  # 깨진 주소
        return False
    return any(host == d or host.endswith(f".{d}") for d in EXCLUDE_DOMAINS)


def ensure_company(query: str, company: str | None) -> str:
    """검색어에 기업명이 없으면 앞에 붙인다. 공백 차이('삼성 전자')는 같은 이름으로 본다."""
    query = query.strip()
    if not company:  # 기업명을 모르면 붙일 것이 없다
        return query
    if company.replace(" ", "") in query.replace(" ", ""):
        return query
    return f"{company} {query}"


def _extract_body(url: str, extract: Extract, sleep) -> tuple[str | None, str]:
    """extract 로 본문을 꺼낸다. (본문, 실패 사유) — 성공이면 사유는 빈 문자열."""
    try:
        resp = _retry(lambda: extract({"urls": [url]}), sleep, label="Tavily extract")
    except TavilyKeyError as e:
        return None, str(e)
    except Exception as e:  # noqa: BLE001
        return None, f"Tavily extract 실패: {type(e).__name__}"
    for r in resp.get("results") or []:
        if r.get("url") == url and (r.get("raw_content") or "").strip():
            return r["raw_content"], ""
    # Tavily 는 못 꺼낸 URL 을 예외 대신 failed_results 에 담아 준다
    for r in resp.get("failed_results") or []:
        if r.get("url") == url:
            return None, f"본문 추출 실패: {r.get('error') or '사유 없음'}"
    return None, "본문 추출 실패: 본문 없음"


def _retry[T](fn: Callable[[], T], sleep: Callable[[float], None], label: str) -> T:
    """최초 1회 + 재시도 3회 (대기 1→2→4초). 키 오류는 기다리지 않고 바로 올린다."""
    for attempt in range(len(RETRY_WAITS) + 1):
        try:
            return fn()
        except TavilyKeyError:
            raise
        except Exception as e:
            if attempt == len(RETRY_WAITS):
                raise
            wait = RETRY_WAITS[attempt]
            logger.warning("%s 실패, %ss 후 재시도: %s", label, wait, type(e).__name__)
            sleep(wait)
    raise AssertionError("unreachable")


def _parse_date(value: str | None) -> date | None:
    """Tavily published_date (RFC 또는 ISO) → 한국 날짜. 못 읽으면 None."""
    if not value:
        return None
    try:
        return _kst_date(parsedate_to_datetime(value))
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        if len(value) == 10:  # 날짜만 있으면 옮길 시각이 없다
            return date.fromisoformat(value)
        return _kst_date(datetime.fromisoformat(value))
    except (ValueError, OverflowError):
        return None


def _kst_date(dt: datetime) -> date:
    """시각 → 한국 날짜. 예: 10/07 22:50 GMT = 10/08 07:50 KST → 10/08."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(KST).date()


def _mask(text: str | None) -> str | None:
    """문구 안의 비밀값을 *** 로 가린다 (error 필드 보호)."""
    if text is None:
        return None
    for key in SECRET_ENV_KEYS:
        secret = os.getenv(key)
        if secret:
            text = text.replace(secret, "***")
    return text
