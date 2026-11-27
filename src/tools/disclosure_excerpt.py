"""작업자 도구 ②: 공시 원문 발췌 (function_spec/공시원문검색.md).

흐름: (작업자가 고른) 접수번호 + focus → DART 원문 zip → 본문 파일만 → 태그 제거
      → 5,000자 이하면 통째 / 넘으면 1,000자 조각(100자 겹침)을 focus 와 비교해 발췌 → 반환

- LLM 을 부르지 않는다. 접수번호·focus 는 작업자 에이전트가 정한다
- 순위: focus 임베딩 코사인 유사도. 임베딩이 실패하면 키워드 빈도로 대신한다 (재시도 없음)
- 같은 원문을 여러 작업이 동시에 읽으므로 원문·조각 임베딩을 접수번호 키로 잠그고 캐시한다
- 예외를 밖으로 던지지 않는다. 모든 실패는 DisclosureExcerpt(status, error) 로 돌려준다
"""

from __future__ import annotations

import html
import io
import logging
import math
import os
import re
import threading
import time
import zipfile
from collections.abc import Callable

from src.collectors.dart import (
    DART_KEY_ERRORS,
    DartKeyError,
    DartNoRetryError,
    get_api_key,
    retry,
)
from src.collectors.dart import mask as _dart_mask
from src.schemas import DisclosureExcerpt

logger = logging.getLogger(__name__)

DART_DOCUMENT_URL = "https://opendart.fss.or.kr/api/document.xml"
EMBEDDING_MODEL = "text-embedding-3-small"  # 결정 7 (잠정)
WHOLE_LIMIT = 5000  # 이 길이 이하면 통째로 준다
CHUNK_SIZE = 1000  # 조각 길이
CHUNK_OVERLAP = 100  # 조각 겹침 → 시작이 900자씩 이동
EXCERPT_LIMIT = 5000  # 발췌에 담을 조각 글자 수 합계 상한
EMBED_TIMEOUT = 30  # 임베딩 요청 1번 제한(초). 없으면 작업자가 여기서 멈춘다 (결정 9)
EMBED_BATCH = 100  # 한 번에 임베딩할 조각 수 (요청 1건 토큰 한도를 넘지 않게)
JOIN_SEP = "\n"  # 발췌 조각 사이 구분자 (5,000자 상한에는 넣지 않는다)

RCEPT_NO = re.compile(r"^\d{14}$")
_TAG = re.compile(r"<[^>]+>")
_SPACES = re.compile(r"\s+")

Fetch = Callable[[str], bytes]  # 접수번호 → DART 응답 원본 바이트 (zip 또는 오류 XML)
Embed = Callable[[list[str]], list[list[float]]]  # 문장 목록 → 벡터 목록


# ---------------------------------------------------------------------------
# 외부 호출 (테스트에서 바꿔 끼우기 쉽도록 얇게 분리)
# ---------------------------------------------------------------------------


def fetch_document(rcept_no: str) -> bytes:
    """DART 원문 API 한 번. 응답 바이트를 그대로 돌려준다 (zip 인지는 호출한 쪽이 판단).

    키가 URL 쿼리에 들어가므로, 여기서 나는 예외는 호출한 쪽에서 반드시 mask 를 거쳐 기록한다.
    """
    import requests

    key = get_api_key()
    if not key:
        raise DartKeyError("DART_API_KEY 없음")
    resp = requests.get(
        DART_DOCUMENT_URL, params={"crtfc_key": key, "rcept_no": rcept_no}, timeout=60
    )
    resp.raise_for_status()
    return resp.content


def embed_texts(texts: list[str]) -> list[list[float]]:
    """OpenAI 임베딩. 조각이 수백 개라 EMBED_BATCH 개씩 나눠 보낸다."""
    from langchain_openai import OpenAIEmbeddings  # 운영에서만 필요 → 지연 import

    client = OpenAIEmbeddings(model=EMBEDDING_MODEL, chunk_size=EMBED_BATCH, timeout=EMBED_TIMEOUT)
    return client.embed_documents(texts)


# ---------------------------------------------------------------------------
# 캐시: 키 = 접수번호 (결정 8). 실행 중 메모리에만 둔다
# ---------------------------------------------------------------------------


class ExcerptCache:
    """같은 원문을 여러 작업이 읽을 때 DART·조각 임베딩을 다시 부르지 않는다."""

    def __init__(self) -> None:
        self.texts: dict[str, str] = {}  # 접수번호 → 태그를 지운 원문 텍스트
        self.embeddings: dict[str, list[list[float]]] = {}  # 접수번호 → 조각 임베딩
        self._locks: dict[str, threading.Lock] = {}  # 접수번호 → 잠금
        self._guard = threading.Lock()  # 잠금을 만드는 순간끼리 겹치지 않게

    def lock(self, rcept_no: str) -> threading.Lock:
        """접수번호별 잠금. 동시에 처음 읽어도 1명만 받고 나머지는 그 결과를 쓴다 (결정 10)."""
        with self._guard:
            return self._locks.setdefault(rcept_no, threading.Lock())

    def clear(self) -> None:
        self.texts.clear()
        self.embeddings.clear()


_CACHE = ExcerptCache()


# ---------------------------------------------------------------------------
# 본체
# ---------------------------------------------------------------------------


def read_disclosure(
    rcept_no: str,
    focus: str,
    *,
    fetch: Fetch | None = None,
    embed: Embed | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> DisclosureExcerpt:
    """공시 원문에서 focus 에 맞는 구간을 발췌한다. 예외를 던지지 않는다."""
    fetch = fetch or fetch_document
    embed = embed or embed_texts

    def fail(status, error) -> DisclosureExcerpt:
        return DisclosureExcerpt(rcept_no=rcept_no, focus=focus, status=status, error=_mask(error))

    # 1) 접수번호 형식부터 본다 → 틀리면 DART 를 부르지 않는다
    if not RCEPT_NO.match(rcept_no or ""):
        return fail("error", "접수번호 형식 오류")

    # 2) 원문 텍스트: 캐시에 있으면 DART 를 다시 부르지 않는다 (동시에 와도 1번)
    with _CACHE.lock(rcept_no):
        text = _CACHE.texts.get(rcept_no)
        if text is None:
            try:
                raw = retry(
                    lambda: fetch(rcept_no), sleep, no_retry=(DartNoRetryError,), label="원문"
                )
                text = to_text(main_xml(raw, rcept_no))
            except _NoMainFile:
                return fail("error", "본문 파일 없음")
            except DartKeyError as e:
                return fail("error", f"DART 키 오류: {e}")
            except DartNoRetryError as e:
                return fail("error", str(e))
            except Exception as e:  # noqa: BLE001 — 재시도를 다 써도 실패 → error 로 돌려준다
                return fail("error", f"원문 받기 실패: {type(e).__name__}: {e}")
            _CACHE.texts[rcept_no] = text

    if not text:
        return fail("empty", "본문 텍스트 없음")

    base = {"rcept_no": rcept_no, "focus": focus, "status": "success", "total_chars": len(text)}

    # 3) 5,000자 이하면 통째로
    if len(text) <= WHOLE_LIMIT:
        return DisclosureExcerpt(**base, method="whole", text=text)

    # 4) 넘으면 조각으로 자르고 focus 와 비교해 순위를 매긴다
    chunks = split_chunks(text)
    scores = _embedding_scores(rcept_no, chunks, focus, embed)
    method = "embedding"
    if scores is None:  # 임베딩 실패 → 재시도 없이 키워드 빈도로 (대체 방법이 있으므로)
        scores = keyword_scores(chunks, focus)
        method = "keyword"

    # 5) 첫 조각 + 점수순 5,000자까지, 원래 순서로 이어 붙인다 (겹친 100자 중복은 허용)
    picked = pick_chunks(chunks, scores)
    return DisclosureExcerpt(
        **base,
        method=method,
        text=JOIN_SEP.join(chunks[i] for i in picked),
        chunk_indices=picked,
    )


class _NoMainFile(Exception):
    """zip 안에 본문 파일({rcept_no}.xml)이 없다."""


def main_xml(raw: bytes, rcept_no: str) -> str:
    """DART 응답에서 본문 파일만 꺼내 문자열로 돌려준다 (첨부 파일은 쓰지 않음, 결정 4).

    - zip 이 아니면 DART 오류 응답(<result><status>…)으로 보고 상태 코드로 예외를 낸다
    """
    if not raw.startswith(b"PK"):
        status = re.search(rb"<status>(\d+)</status>", raw)
        code = status.group(1).decode() if status else "?"
        if code in DART_KEY_ERRORS:
            raise DartKeyError(f"상태 코드 {code}")
        raise DartNoRetryError(f"DART 원문 오류 (상태 코드 {code})")
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        name = f"{rcept_no}.xml"
        if name not in zf.namelist():
            raise _NoMainFile(name)
        data = zf.read(name)
    # 대부분 UTF-8, 오래된 문서는 EUC-KR(CP949)일 수 있다
    for enc in ("utf-8", "cp949"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="ignore")


def to_text(xml: str) -> str:
    """XML 태그를 지우고 연속 공백·줄바꿈을 공백 하나로 줄인다 (&amp; 같은 엔티티도 글자로)."""
    return _SPACES.sub(" ", html.unescape(_TAG.sub(" ", xml))).strip()


def split_chunks(text: str) -> list[str]:
    """1,000자 조각, 100자 겹침. 조각 시작 위치는 0, 900, 1800 … 마지막 조각은 짧을 수 있다."""
    step = CHUNK_SIZE - CHUNK_OVERLAP
    chunks = []
    start = 0
    while True:
        chunks.append(text[start : start + CHUNK_SIZE])
        if start + CHUNK_SIZE >= len(text):
            return chunks
        start += step


def keyword_scores(chunks: list[str], focus: str) -> list[float]:
    """키워드 빈도: focus 를 공백으로 나눈 단어가 조각에 나온 횟수의 합."""
    words = focus.split()
    return [float(sum(c.count(w) for w in words)) for c in chunks]


def pick_chunks(chunks: list[str], scores: list[float]) -> list[int]:
    """첫 조각은 항상, 나머지는 점수 높은 순으로 합계 5,000자까지. 원래 순서로 돌려준다.

    넣으면 5,000자를 넘는 조각은 건너뛰고 다음 조각을 본다 (짧은 마지막 조각은 들어갈 수 있음).
    점수가 같으면 앞 조각 먼저.
    """
    picked = [0]
    total = len(chunks[0])
    for i in sorted(range(1, len(chunks)), key=lambda i: (-scores[i], i)):
        if total + len(chunks[i]) <= EXCERPT_LIMIT:
            picked.append(i)
            total += len(chunks[i])
    return sorted(picked)


def _embedding_scores(
    rcept_no: str, chunks: list[str], focus: str, embed: Embed
) -> list[float] | None:
    """조각마다 focus 와의 코사인 유사도. 실패하면 None (경고 로그만 남긴다).

    조각 임베딩이 캐시에 있으면 focus 1개만 새로 임베딩한다.
    """
    try:
        focus_vec = None
        # 조각 수백 개를 여러 작업자가 동시에 보내면 429 가 난다 → 처음 1명만 (결정 10)
        with _CACHE.lock(rcept_no):
            chunk_vecs = _CACHE.embeddings.get(rcept_no)
            if chunk_vecs is None or len(chunk_vecs) != len(chunks):
                vecs = embed([*chunks, focus])
                if len(vecs) != len(chunks) + 1:
                    raise ValueError("임베딩 개수 불일치")
                *chunk_vecs, focus_vec = vecs
                # 성공한 조각 임베딩만 저장한다 (실패하면 다음 작업에서 다시 시도)
                _CACHE.embeddings[rcept_no] = chunk_vecs
        if focus_vec is None:  # 캐시를 썼으면 focus 1개만, 잠금 밖에서
            [focus_vec] = embed([focus])
        return [_cosine(v, focus_vec) for v in chunk_vecs]
    except Exception as e:  # noqa: BLE001 — 임베딩 실패는 키워드 빈도로 대신한다
        # 예외 메시지에 요청 내용·헤더가 섞일 수 있어 종류만 남긴다
        logger.warning("임베딩 실패, 키워드 빈도로 대신: %s", type(e).__name__)
        return None


def _cosine(a: list[float], b: list[float]) -> float:
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return 0.0
    return sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)


def _mask(text: str | None) -> str | None:
    """DART 키(공용 mask)와 OpenAI 키를 *** 로 가린다."""
    if text is None:
        return None
    text = _dart_mask(text)
    secret = os.getenv("OPENAI_API_KEY")
    return text.replace(secret, "***") if secret else text
