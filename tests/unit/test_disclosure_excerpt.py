"""공시 원문 발췌 도구 단위 테스트 (function_spec/공시원문검색.md). 가짜 fetch·embed 주입, 네트워크 없음."""

import io
import logging
import threading
import time
import zipfile

import pytest

from src.collectors.dart import DartKeyError
from src.tools import disclosure_excerpt as de
from src.tools.disclosure_excerpt import read_disclosure, split_chunks

RNO = "20261116001482"


@pytest.fixture(autouse=True)
def clear_cache():
    de._CACHE.clear()
    yield
    de._CACHE.clear()


def make_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body.encode("utf-8"))
    return buf.getvalue()


def doc(body: str, *, attach: str | None = None, rno=RNO) -> bytes:
    files = {f"{rno}.xml": f"<DOCUMENT><BODY><P>{body}</P></BODY></DOCUMENT>"}
    if attach is not None:
        files[f"{rno}_00760.xml"] = f"<DOCUMENT>{attach}</DOCUMENT>"
    return make_zip(files)


def dart_error(code: str) -> bytes:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><result><status>{code}</status>'
        f"<message>오류</message></result>"
    ).encode()


class Fetch:
    """응답(또는 예외)을 차례로 돌려주고 호출 접수번호를 기록한다."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, rcept_no):
        self.calls.append(rcept_no)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(r, Exception):
            raise r
        return r


class Embed:
    """조각 안에 'HIT' 가 있으면 focus 와 같은 방향, 아니면 직각 벡터. 입력 기록."""

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def __call__(self, texts):
        self.calls.append(list(texts))
        if self.fail:
            raise RuntimeError("embed down")
        return [[1.0, 0.0] if "HIT" in t or t.startswith("FOCUS") else [0.0, 1.0] for t in texts]


def long_text(n_chunks: int, hits: tuple[int, ...] = ()) -> str:
    """900자 블록 n개. 조각 i = [900i, 900i+1000) 이므로 블록 i 의 200번째 자리에 'HIT' 를 넣으면
    조각 i 에만 들어간다 (앞 조각은 블록 i 의 첫 100자까지만 덮음)."""
    blocks = []
    for i in range(n_chunks):
        mark = "HIT " if i in hits else "나나나 "
        blocks.append("나" * 200 + mark + "가" * (700 - len(mark)))
    return "".join(blocks)


def run(body=None, *, raw=None, focus="FOCUS 처분금액", fetch=None, embed=None, rno=RNO):
    fetch = fetch or Fetch(raw if raw is not None else doc(body))
    embed = embed or Embed()
    waits = []
    r = read_disclosure(rno, focus, fetch=fetch, embed=embed, sleep=waits.append)
    return r, fetch, embed, waits


# ── 원문 · 텍스트 ───────────────────────────────────────────────────────────


@pytest.mark.spec("원문 zip 안의 본문 파일({rcept_no}.xml)만 쓴다 (첨부 무시)")
def test_main_file_only():
    r, *_ = run(raw=doc("본문내용", attach="첨부내용"))
    assert r.text == "본문내용"
    assert "첨부" not in r.text


@pytest.mark.spec("XML 태그를 지워 텍스트만 남긴다 (연속 공백은 하나로)")
def test_strip_tags():
    r, *_ = run(raw=make_zip({f"{RNO}.xml": "<A>  가 \n\n<B x='1'>나&amp;다</B>\t 라 </A>"}))
    assert r.text == "가 나&다 라"
    assert r.total_chars == len("가 나&다 라")


# ── 길이에 따른 발췌 방식 ──────────────────────────────────────────────────


@pytest.mark.spec("5,000자 이하 → 통째 (method=whole)")
def test_whole_at_5000():
    body = "가" * 5000
    r, _, embed, _ = run(body)
    assert r.status == "success"
    assert r.method == "whole"
    assert r.text == body
    assert r.chunk_indices == []
    assert embed.calls == []  # 통째면 임베딩하지 않는다


@pytest.mark.spec("5,000자 초과 → 1,000자 조각 (100자 겹침)으로 발췌")
def test_chunked_at_5001():
    r, *_ = run("가" * 5001)
    assert r.method == "embedding"
    assert r.total_chars == 5001


@pytest.mark.spec("5,000자 초과 → 1,000자 조각 (100자 겹침)으로 발췌")
def test_split_positions():
    text = "".join(f"{i % 10}" * 1 for i in range(2800))
    chunks = split_chunks(text)
    # 시작 위치 0, 900, 1800 → 각 1,000자, 마지막은 남은 만큼
    assert chunks[0] == text[0:1000]
    assert chunks[1] == text[900:1900]
    assert chunks[2] == text[1800:2800]
    assert len(chunks) == 3
    assert chunks[0][-100:] == chunks[1][:100]  # 100자 겹침


@pytest.mark.spec("유사도는 태스크가 아니라 focus 와 비교 (임베딩에 focus 가 들어감)")
def test_embed_gets_focus():
    _, _, embed, _ = run(long_text(10), focus="FOCUS 부문별 매출")
    assert embed.calls[0][-1] == "FOCUS 부문별 매출"


# ── 발췌 조립 ──────────────────────────────────────────────────────────────


@pytest.mark.spec("첫 조각(0번)은 항상 넣는다")
def test_first_chunk_always():
    # HIT 가 없는 조각 0 도 들어가야 한다
    r, *_ = run(long_text(12, hits=(5, 9)))
    assert r.chunk_indices[0] == 0


@pytest.mark.spec("점수 높은 순으로 합계 5,000자까지, 원래 순서로 이어 붙인다")
def test_pick_by_score_original_order():
    r, *_ = run(long_text(20, hits=(15, 3, 11, 7)))
    # 첫 조각 + 유사도 높은 4개 = 1,000자 × 5 = 5,000자
    assert r.chunk_indices == [0, 3, 7, 11, 15]
    chunks = split_chunks(long_text(20, hits=(15, 3, 11, 7)))
    assert sum(len(chunks[i]) for i in r.chunk_indices) <= 5000
    assert r.text == de.JOIN_SEP.join(chunks[i] for i in [0, 3, 7, 11, 15])


@pytest.mark.spec("넣으면 5,000자를 넘는 조각은 넣지 않는다")
def test_budget_skips_overflow():
    chunks = ["a" * 1000] * 5 + ["b" * 1000, "c" * 300]
    scores = [0, 5, 4, 3, 2, 9, 1]
    # 0(1000) + 5(1000) + 1·2·3(3000) = 5000 → 4·6 은 넘쳐서 못 들어감
    assert de.pick_chunks(chunks, scores) == [0, 1, 2, 3, 5]
    chunks2 = ["a" * 1000] * 5 + ["c" * 300]
    # 0 + 1·2·3 = 4000, 다음 4(1000)=5000 OK, 5(300) 는 넘침
    assert de.pick_chunks(chunks2, [0, 9, 8, 7, 6, 5]) == [0, 1, 2, 3, 4]


@pytest.mark.spec("이웃 조각이 함께 뽑히면 겹친 100자 중복을 허용한다")
def test_overlap_duplicated():
    text = long_text(10, hits=(1,))
    r, *_ = run(text)
    assert 1 in r.chunk_indices and 0 in r.chunk_indices
    chunks = split_chunks(text)
    overlap = chunks[0][-100:]
    assert r.text.count(overlap) >= 2


# ── 임베딩 실패 → 키워드 빈도 ───────────────────────────────────────────────


@pytest.mark.spec("임베딩 실패 → 재시도 없이 키워드 빈도 순위 (method=keyword)")
def test_keyword_fallback(caplog):
    text = long_text(12)
    phrase = "처분금액 처분금액 처분금액"
    # 7,300자 자리 = 조각 8 [7200, 8200) 에만 들어가고 조각 7 [6300, 7300) 에는 안 들어감
    text = text[:7300] + phrase + text[7300 + len(phrase) :]
    embed = Embed(fail=True)
    with caplog.at_level(logging.WARNING):
        r, *_ = run(text, focus="처분금액", embed=embed)
    assert r.status == "success"
    assert r.method == "keyword"
    assert r.error is None
    assert len(embed.calls) == 1  # 재시도 없음
    assert 8 in r.chunk_indices
    assert r.chunk_indices == [0, 1, 2, 3, 8]  # 0 + 빈도 1위(8) + 동점은 앞 조각부터
    assert "임베딩 실패" in caplog.text


@pytest.mark.spec("임베딩 실패 → 재시도 없이 키워드 빈도 순위 (method=keyword)")
def test_keyword_score_sum_of_words():
    assert de.keyword_scores(["처분 금액 처분", "금액", "없음"], "처분 금액") == [3.0, 1.0, 0.0]


@pytest.mark.spec("임베딩 실패 → 재시도 없이 키워드 빈도 순위 (method=keyword)")
def test_embedding_count_mismatch_is_failure():
    r, *_ = run(long_text(10), embed=lambda texts: [[1.0, 0.0]])
    assert r.method == "keyword"


# ── 상태 판정 ──────────────────────────────────────────────────────────────


@pytest.mark.spec("상태: 태그를 지우니 텍스트 0자 → empty")
def test_empty_text():
    r, *_ = run(raw=make_zip({f"{RNO}.xml": "<A> <B></B>\n</A>"}))
    assert r.status == "empty"
    assert r.error == "본문 텍스트 없음"


@pytest.mark.spec("상태: 본문 파일이 zip 에 없음 → error")
def test_no_main_file():
    r, *_ = run(raw=make_zip({f"{RNO}_00760.xml": "<A>첨부</A>"}))
    assert r.status == "error"
    assert r.error == "본문 파일 없음"


@pytest.mark.spec("상태: 접수번호 형식 오류 → error, DART 호출 안 함")
@pytest.mark.parametrize("bad", ["", "2026111600148", "2026111600148X", "abc"])
def test_bad_rcept_no(bad):
    r, fetch, *_ = run("x", rno=bad)
    assert r.status == "error"
    assert r.error == "접수번호 형식 오류"
    assert fetch.calls == []


@pytest.mark.spec("상태: zip 이 아닌 응답(DART 오류 XML) → error, 재시도 안 함")
def test_dart_error_xml():
    r, fetch, _, waits = run(raw=dart_error("013"))
    assert r.status == "error"
    assert "013" in r.error
    assert len(fetch.calls) == 1 and waits == []


@pytest.mark.spec("상태: DART 키 없음·키 오류 → error, 재시도 안 함")
def test_dart_key_error_status():
    r, fetch, _, waits = run(raw=dart_error("010"))
    assert r.status == "error"
    assert "키 오류" in r.error
    assert len(fetch.calls) == 1 and waits == []


@pytest.mark.spec("상태: DART 키 없음·키 오류 → error, 재시도 안 함")
def test_dart_key_missing(monkeypatch):
    monkeypatch.delenv("DART_API_KEY", raising=False)
    with pytest.raises(DartKeyError):
        de.fetch_document(RNO)
    r, _, _, waits = run(fetch=Fetch(DartKeyError("DART_API_KEY 없음")))
    assert r.status == "error" and waits == []


@pytest.mark.spec("DART 재시도: 실패 후 성공 → 정상 (대기 1초)")
def test_dart_retry_then_success():
    fetch = Fetch(ConnectionError("x"), doc("본문"))
    r, _, _, waits = run(fetch=fetch)
    assert r.status == "success"
    assert len(fetch.calls) == 2
    assert waits == [1]


@pytest.mark.spec("상태: DART 재시도 소진 (4회 실패) → error")
def test_dart_retry_exhausted():
    fetch = Fetch(ConnectionError("x"))
    r, _, _, waits = run(fetch=fetch)
    assert r.status == "error"
    assert len(fetch.calls) == 4
    assert waits == [1, 2, 4]


@pytest.mark.spec("키가 로그(caplog)·error 에 없음")
def test_secrets_not_leaked(monkeypatch, caplog):
    dart_key, oa_key = "DARTSECRET123", "sk-OPENAISECRET"
    monkeypatch.setenv("DART_API_KEY", dart_key)
    monkeypatch.setenv("OPENAI_API_KEY", oa_key)
    # 원문 받기 경로에는 DART 키가, 임베딩 경로에는 OpenAI 키가 섞일 수 있다 → 경로별로 확인
    fetch = Fetch(ConnectionError(f"url?crtfc_key={dart_key}"))
    with caplog.at_level(logging.WARNING):
        r, *_ = run(fetch=fetch)
    assert dart_key not in caplog.text
    assert dart_key not in r.error

    def leaky_embed(texts):
        raise RuntimeError(f"bad key {oa_key}")

    with caplog.at_level(logging.WARNING):
        run(long_text(10), embed=leaky_embed)
    assert oa_key not in caplog.text


@pytest.mark.spec("예외를 밖으로 던지지 않는다")
def test_never_raises_on_broken_zip():
    r, *_ = run(raw=b"PK\x03\x04broken")
    assert r.status == "error"


# ── 캐시 ───────────────────────────────────────────────────────────────────


@pytest.mark.spec("캐시: 같은 접수번호 두 번 → DART 1회, 두 번째는 focus 임베딩 1개만")
def test_cache_same_rcept_no():
    text = long_text(10, hits=(4,))
    fetch = Fetch(doc(text))
    embed = Embed()
    r1 = read_disclosure(RNO, "FOCUS 매출", fetch=fetch, embed=embed, sleep=lambda s: None)
    r2 = read_disclosure(RNO, "FOCUS 이익", fetch=fetch, embed=embed, sleep=lambda s: None)
    assert len(fetch.calls) == 1
    assert len(embed.calls[0]) == len(split_chunks(text)) + 1  # 첫 번째: 조각 전부 + focus
    assert embed.calls[1] == ["FOCUS 이익"]  # 두 번째: focus 1개만
    assert r1.chunk_indices == r2.chunk_indices


@pytest.mark.spec("캐시: 다른 접수번호는 따로 받는다")
def test_cache_other_rcept_no():
    other = "20260814003699"
    fetch = Fetch(doc("가"), doc("나", rno=other))
    read_disclosure(RNO, "f", fetch=fetch, embed=Embed(), sleep=lambda s: None)
    r = read_disclosure(other, "f", fetch=fetch, embed=Embed(), sleep=lambda s: None)
    assert fetch.calls == [RNO, other]
    assert r.text == "나"


@pytest.mark.spec("캐시: 임베딩이 실패한 조각 임베딩은 저장하지 않는다")
def test_cache_not_saved_on_embed_failure():
    text = long_text(10)
    fetch = Fetch(doc(text))
    read_disclosure(RNO, "f", fetch=fetch, embed=Embed(fail=True), sleep=lambda s: None)
    assert RNO not in de._CACHE.embeddings
    embed = Embed()
    r = read_disclosure(RNO, "FOCUS", fetch=fetch, embed=embed, sleep=lambda s: None)
    assert r.method == "embedding"
    assert len(embed.calls[0]) == len(split_chunks(text)) + 1  # 다시 전부 임베딩
    assert len(fetch.calls) == 1  # 원문 텍스트는 캐시에서


@pytest.mark.spec("임베딩 요청 제한 시간 30초 (결정 9)")
def test_embedding_timeout(monkeypatch):
    import langchain_openai

    seen = {}

    class FakeEmbeddings:
        def __init__(self, **kw):
            seen.update(kw)

        def embed_documents(self, texts):
            return [[1.0] for _ in texts]

    monkeypatch.setattr(langchain_openai, "OpenAIEmbeddings", FakeEmbeddings)
    de.embed_texts(["a"])
    assert seen["timeout"] == 30


def read_at_once(rnos, fetch, embed):
    """작업자 여러 명이 동시에 읽는 상황."""
    out = [None] * len(rnos)
    start = threading.Barrier(len(rnos))

    def work(i):
        start.wait()
        out[i] = read_disclosure(
            rnos[i], f"HIT {i}", fetch=fetch, embed=embed, sleep=lambda s: None
        )

    threads = [threading.Thread(target=work, args=(i,)) for i in range(len(rnos))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    return out


@pytest.mark.spec("동시에 같은 공시를 읽어도 원문·조각 임베딩은 1번 (결정 10)")
def test_same_document_once_when_parallel():
    fetched, embedded = [], []

    def fetch(rno):
        fetched.append(rno)
        time.sleep(0.05)
        return doc("가" * 6000, rno=rno)

    def embed(texts):
        embedded.append(len(texts))
        time.sleep(0.05)
        return [[1.0, 0.0]] * len(texts)

    out = read_at_once([RNO] * 4, fetch, embed)
    assert [r.method for r in out] == ["embedding"] * 4
    assert fetched == [RNO]
    assert sum(n > 1 for n in embedded) == 1  # 조각 묶음은 1번
    assert embedded.count(1) == 3  # 나머지는 focus 만


@pytest.mark.spec("먼저 간 작업자의 임베딩이 실패하면 다음 작업자가 다시 시도 (결정 10)")
def test_next_retries_after_failure():
    calls = []

    def embed(texts):
        calls.append(len(texts))
        time.sleep(0.02)
        if len(calls) == 1:
            raise RuntimeError("429")
        return [[1.0, 0.0]] * len(texts)

    out = read_at_once([RNO] * 3, lambda rno: doc("가" * 6000, rno=rno), embed)
    assert sorted(r.method for r in out) == ["embedding", "embedding", "keyword"]


@pytest.mark.spec("접수번호가 다르면 서로 기다리지 않음 (결정 10)")
def test_other_document_not_blocked():
    both = threading.Barrier(2, timeout=2)  # 둘이 동시에 들어와야 풀린다

    def fetch(rno):
        both.wait()
        return doc("짧은 본문", rno=rno)

    out = read_at_once([RNO, "20261029800087"], fetch, lambda texts: [[1.0]] * len(texts))
    assert [r.status for r in out] == ["success", "success"]
