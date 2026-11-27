"""공시 원문 발췌 통합 테스트: 실제 DART 원문 + 실제 OpenAI 임베딩. 키가 없으면 건너뛴다."""

import os

import pytest

from src.tools import disclosure_excerpt as de
from src.tools.disclosure_excerpt import read_disclosure, split_chunks

pytestmark = pytest.mark.integration

SAMSUNG_Q3 = "20261116001482"  # 삼성전자 분기보고서 (2026.09)


@pytest.fixture(autouse=True)
def need_keys():
    for k in ("DART_API_KEY", "OPENAI_API_KEY"):
        if not os.getenv(k):
            pytest.skip(f"{k} 없음")
    de._CACHE.clear()


@pytest.mark.spec(
    "통합: 삼성전자 2026.09 분기보고서 + focus '부문별 매출 영업이익' → embedding, 발췌 5,000자 이하, 첫 조각 포함"
)
def test_samsung_q3_segments():
    r = read_disclosure(SAMSUNG_Q3, "부문별 매출 영업이익")
    print(
        "상태:",
        r.status,
        "| 방식:",
        r.method,
        "| 원문:",
        r.total_chars,
        "자 | 조각:",
        r.chunk_indices,
    )
    print("오류:", r.error)
    print("발췌 앞부분:", (r.text or "")[:300])
    for i in r.chunk_indices[1:]:
        print(f"--- 조각 {i}:", split_chunks(de._CACHE.texts[SAMSUNG_Q3])[i][:200])

    assert r.status == "success", r.error
    assert r.method == "embedding"
    assert r.chunk_indices[0] == 0
    chunks = split_chunks(de._CACHE.texts[SAMSUNG_Q3])
    assert sum(len(chunks[i]) for i in r.chunk_indices) <= 5000
    assert r.total_chars > 5000
