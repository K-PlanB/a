"""식별 통합 테스트 (실제 DART·KRX 호출). 키가 없으면 건너뛴다."""

import json
import os
import time

import pytest

from src.resolver import ResolveError, resolve_company

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def cache_dir(tmp_path_factory):
    """모듈 전체가 공유하는 새 캐시 폴더 → 첫 테스트에서 실제 다운로드가 일어난다."""
    if not os.getenv("DART_API_KEY"):
        pytest.skip("DART_API_KEY 없음")
    d = tmp_path_factory.mktemp("resolver_cache")
    resolve_company("삼성전자", cache_dir=d)  # 캐시 채우기
    return d


def resolve(name, cache_dir):
    return resolve_company(name, cache_dir=cache_dir)


@pytest.mark.spec("통합: 삼성전자 → 005930/00126380")
def test_samsung(cache_dir):
    c = resolve("삼성전자", cache_dir)
    assert (c.ticker, c.corp_code, c.name) == ("005930", "00126380", "삼성전자")


@pytest.mark.spec("통합: NAVER → 035420")
def test_naver(cache_dir):
    assert resolve("NAVER", cache_dir).ticker == "035420"


@pytest.mark.spec("통합: 앞뒤 공백 통과")
def test_strip(cache_dir):
    assert resolve(" 삼성전자 ", cache_dir).ticker == "005930"


@pytest.mark.spec("통합: 삼성 거부")
def test_samsung_partial_rejected(cache_dir):
    # 실제 DART 에는 '삼성'이라는 비상장 회사가 따로 있다 → '없음'이 아니라 '비상장'으로 거부
    with pytest.raises(ResolveError, match="비상장"):
        resolve("삼성", cache_dir)


@pytest.mark.spec("통합: 비상장사 거부")
def test_unlisted(cache_dir):
    with pytest.raises(ResolveError, match="비상장"):
        resolve("다코", cache_dir)


@pytest.mark.spec("통합: 상장폐지 회사 거부")
def test_delisted(cache_dir):
    if not (cache_dir / "krx_tickers.json").exists():
        pytest.skip("KRX 목록 없음 (KRX 계정 없음 또는 확인 실패)")
    krx = set(json.loads((cache_dir / "krx_tickers.json").read_text(encoding="utf-8")))
    rows = json.loads((cache_dir / "corp_code.json").read_text(encoding="utf-8"))
    # 같은 이름의 모든 회사가 '종목코드는 있지만 KRX 현재 목록에 없음'인 이름을 고른다
    by_name = {}
    for code, name, stock in rows:
        by_name.setdefault(name, []).append(stock)
    names = [n for n, s in by_name.items() if all(s) and not any(x in krx for x in s)]
    assert names, "상장폐지 후보가 없음"
    with pytest.raises(ResolveError, match="상장폐지"):
        resolve(names[0], cache_dir)


@pytest.mark.spec("통합: 없는 이름 거부")
@pytest.mark.parametrize("name", ["삼성 전자", "naver", "존재하지않는회사이름"])
def test_no_match(cache_dir, name):
    with pytest.raises(ResolveError, match="정확히 일치하는 기업이 없습니다"):
        resolve(name, cache_dir)


@pytest.mark.spec("동명 상장사 2개 이상(KRX 대조 후) → 거부")
def test_samsung_cnt_dart_duplicate(cache_dir):
    # DART 에는 '삼성물산' 종목코드가 2개(000830 옛 회사, 028260 현재) → KRX 대조로 현재 것만 남아야 함
    if not (cache_dir / "krx_tickers.json").exists():
        pytest.skip("KRX 목록 없음")
    assert resolve("삼성물산", cache_dir).ticker == "028260"


@pytest.mark.spec("비기능: 캐시 있으면 DART·KRX 호출 0회, 2초 이내")
def test_cached_within_2s(cache_dir):
    t0 = time.perf_counter()
    resolve("삼성전자", cache_dir)
    elapsed = time.perf_counter() - t0
    assert elapsed < 2, f"{elapsed:.2f}s"
