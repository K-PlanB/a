"""공시 수집기 통합 테스트 (실제 DART 호출). 키가 없으면 건너뛴다."""

import os
import re
import time

import pytest

from src.collectors.disclosure import DisclosureCache, collect_disclosures
from src.schemas import CompanyId

pytestmark = pytest.mark.integration

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
# 공시가 많지 않은 소형 상장사 (KOSPI, DART 고유번호는 corpCode.xml 기준)
SMALL = CompanyId(ticker="000020", corp_code="00119195", name="동화약품")


@pytest.fixture(autouse=True)
def need_dart():
    if not os.getenv("DART_API_KEY"):
        pytest.skip("DART_API_KEY 없음")


@pytest.fixture(scope="module")
def samsung():
    if not os.getenv("DART_API_KEY"):
        pytest.skip("DART_API_KEY 없음")
    t0 = time.perf_counter()
    # 새 캐시 → 실제 DART 호출을 검증. 파일 저장은 하지 않는다
    r = collect_disclosures(SAMSUNG, cache=DisclosureCache(), save_dir=None)
    return r, time.perf_counter() - t0


@pytest.mark.spec("통합: 삼성전자 90일 success·최신순·rcept_no 14자리")
def test_samsung_90days(samsung):
    r, _ = samsung
    assert r.status == "success", r.error
    items = r.data.items
    assert len(items) == r.data.total_count > 0
    keys = [(d.rcept_dt, d.rcept_no) for d in items]
    assert keys == sorted(keys, reverse=True)  # 최신순
    assert all(re.fullmatch(r"\d{14}", d.rcept_no) for d in items)
    assert all(r.data.bgn_de <= d.rcept_dt <= r.data.end_de for d in items)
    # 정기공시는 분기마다 나오므로 90일 안에 없을 수 있다 → 건수는 검사하지 않는다


@pytest.mark.spec("통합: 모든 url이 rcpNo= 포함")
def test_samsung_urls(samsung):
    r, _ = samsung
    assert all(f"rcpNo={d.rcept_no}" in d.url for d in r.data.items)


@pytest.mark.spec("통합: 소형사 success 또는 empty")
def test_small_company():
    r = collect_disclosures(SMALL, cache=DisclosureCache(), save_dir=None)
    assert r.status in ("success", "empty"), r.error


@pytest.mark.spec("비기능: 10초 이내")
def test_samsung_within_10s(samsung):
    _, elapsed = samsung
    assert elapsed < 10, f"{elapsed:.1f}s"


@pytest.mark.spec("키·URL 미노출 (*** 마스킹)")
def test_key_not_in_result(samsung):
    r, _ = samsung
    assert os.environ["DART_API_KEY"] not in r.model_dump_json()


@pytest.mark.spec("유형 조회 A·B·D로 category 판정, 어디에도 없으면 기타")
def test_samsung_categories_real(samsung):
    """실제 응답으로 유형 판정 확인: 주요사항보고서·대량보유 보고서가 제 종류로 분류되는지."""
    r, _ = samsung
    by_name = {}
    for d in r.data.items:
        by_name.setdefault(d.report_nm.strip(), set()).add(d.category)
    major = [n for n in by_name if n.startswith("주요사항보고서")]
    stake = [n for n in by_name if n.startswith("주식등의대량보유상황보고서")]
    assert major and all(by_name[n] == {"주요사항보고"} for n in major), major
    assert stake and all(by_name[n] == {"지분공시"} for n in stake), stake
    assert r.error is None  # 유형 조회 3번이 모두 성공
