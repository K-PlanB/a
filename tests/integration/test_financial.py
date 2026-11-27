"""재무 수집기 통합 테스트 (실제 DART 호출). 키가 없으면 건너뛴다."""

import os
import time

import pytest

from src.collectors.financial import FinancialCache, collect_financials, probe_candidates
from src.schemas import CompanyId

pytestmark = pytest.mark.integration

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
# 연결 대상(자회사)이 없어 별도재무제표만 내는 회사 (2026-11-16 DART 확인: 2025 사업보고서 CFS 013·OFS 000)
OFS_ONLY = CompanyId(ticker="033100", corp_code="00185356", name="제룡전기")
# 상장 1년 미만 신규 상장사 (영문 포함 종목코드). 2026-11-16 기준 2026 3분기 보고서만 있음
NEW_LISTED = CompanyId(ticker="0220W0", corp_code="02042949", name="한화머시너리앤서비스홀딩스")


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
    r = collect_financials(SAMSUNG, cache=FinancialCache(), save_dir=None)
    return r, time.perf_counter() - t0


def _idx(p):
    return p.bsns_year * 4 + p.quarter


@pytest.mark.spec("통합: 삼성전자 success·latest가 최근 3개 기간 안·quarters 8개 연속·모두 CFS")
def test_samsung(samsung):
    r, _ = samsung
    assert r.status == "success", r.error
    d = r.data
    candidates = probe_candidates(r.collected_at.date())
    assert (d.latest.bsns_year, d.latest.quarter) in candidates
    idx = [_idx(p) for p in d.quarters]
    assert len(idx) == 8 and idx == list(range(idx[0], idx[0] + 8))  # 빠짐없이 연속
    assert d.quarters[-1] == d.latest
    assert {rep.fs_div for rep in d.reports} == {"CFS"}
    assert all(rep.rows for rep in d.reports)


@pytest.mark.spec("통합: 삼성전자 annual 손익에 전전기 값 있음 (3개년 확보)")
def test_samsung_annual_three_years(samsung):
    r, _ = samsung
    a = r.data.annual
    rep = next(x for x in r.data.reports if (x.bsns_year, x.quarter) == (a.bsns_year, 4))
    pl = [x for x in rep.rows if x.sj_div in ("IS", "CIS")]
    assert any(x.bfefrmtrm_amount is not None for x in pl)
    # 6장 대표 항목: 매출액 3개년 모두 있음
    rev = next(x for x in pl if x.account_id == "ifrs-full_Revenue")
    assert None not in (rev.thstrm_amount, rev.frmtrm_amount, rev.bfefrmtrm_amount)


@pytest.mark.spec("통합: 삼성전자 분·반기 손익에 누적 값 있음")
def test_samsung_quarterly_cumulative(samsung):
    r, _ = samsung
    for rep in (x for x in r.data.reports if x.quarter in (1, 2, 3)):
        pl = [x for x in rep.rows if x.sj_div in ("IS", "CIS")]
        assert any(x.thstrm_add_amount is not None for x in pl), (rep.bsns_year, rep.quarter)


@pytest.mark.spec("통합: 별도만 있는 회사 → success, fs_div=OFS")
def test_ofs_only_company():
    r = collect_financials(OFS_ONLY, cache=FinancialCache(), save_dir=None)
    assert r.status == "success", r.error
    assert {rep.fs_div for rep in r.data.reports} == {"OFS"}


@pytest.mark.spec("통합: 상장 1년 미만 → partial + missing, 또는 empty")
def test_new_listed():
    r = collect_financials(NEW_LISTED, cache=FinancialCache(), save_dir=None)
    assert r.status in ("partial", "empty"), r.error
    if r.status == "partial":
        assert r.data.missing and r.data.reports


@pytest.mark.spec("통합: 결과에 키 값 없음")
def test_key_not_in_result(samsung):
    r, _ = samsung
    assert os.environ["DART_API_KEY"] not in r.model_dump_json()


@pytest.mark.spec("비기능: 15초 이내")
def test_samsung_within_15s(samsung):
    _, elapsed = samsung
    assert elapsed < 15, f"{elapsed:.1f}s"
