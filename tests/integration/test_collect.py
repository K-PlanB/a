"""병렬 수집(collect_all) 통합 테스트: 실제 KRX·DART 로 수집 3종을 동시에 돌린다.

수집기별 통합 테스트는 각자 따로 있다. 여기서는 '셋을 함께 돌렸을 때'만 본다.
- 3종이 모두 끝나고 결과가 제대로 나오는지
- 정말 동시에 돌았는지 (실행 구간이 겹치는지, 전체 시간이 각자 시간의 합보다 짧은지)
- 시세 수집기의 stdout 바꿔 끼우기가 다른 스레드·호출한 쪽에 흔적을 남기지 않는지
- 비밀값이 결과·출력·저장 파일에 없는지
KRX 계정이나 DART 키가 없으면 건너뛴다.
"""

import contextlib
import io
import os
import sys
import threading
import time
from datetime import datetime
from functools import partial

import pytest

from src import collect
from src.collect import KST, collect_all
from src.collectors.disclosure import DisclosureCache
from src.collectors.financial import FinancialCache
from src.collectors.market import MarketCache
from src.schemas import CompanyId, DisclosureList, FinancialData, MarketData

pytestmark = pytest.mark.integration

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
SECRET_KEYS = ("KRX_ID", "KRX_PW", "DART_API_KEY")
# 수집기마다 새 캐시를 넣어 실제 호출을 검증한다
FRESH_CACHE = {"market": MarketCache, "disclosure": DisclosureCache, "financial": FinancialCache}


def _need_secrets():
    missing = [k for k in SECRET_KEYS if not os.getenv(k)]
    if missing:
        pytest.skip(f"{', '.join(missing)} 없음")


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    """등록된 실제 수집기 3종을 collect_all 로 한 번 돌리고 결과·시간·출력을 모은다."""
    _need_secrets()
    save_dir = tmp_path_factory.mktemp("prac_json")
    spans: dict[str, tuple[float, float]] = {}
    seen_inputs: dict[str, tuple] = {}
    lock = threading.Lock()

    def timed(name, fn):
        # 진짜 수집기를 감싸 실행 시작·끝 시각만 기록한다 (동작은 그대로)
        def wrapper(company, as_of):
            t0 = time.perf_counter()
            try:
                return fn(company, as_of)
            finally:
                with lock:
                    spans[name] = (t0, time.perf_counter())
                    seen_inputs[name] = (company.ticker, as_of)

        return wrapper

    # COLLECTORS 에 등록된 함수 그대로 + 새 캐시 + 임시 저장 폴더
    collectors = {
        name: timed(name, partial(fn, cache=FRESH_CACHE[name](), save_dir=save_dir))
        for name, fn in collect.COLLECTORS.items()
    }

    stdout_before = sys.stdout
    captured = io.StringIO()
    t0 = time.perf_counter()
    with contextlib.redirect_stdout(captured):
        inner_stdout = sys.stdout
        results = collect_all(SAMSUNG, collectors=collectors)
        stdout_after_inside = sys.stdout
    wall = time.perf_counter() - t0
    return {
        "results": results,
        "wall": wall,
        "spans": spans,
        "inputs": seen_inputs,
        "save_dir": save_dir,
        "stdout_ok": stdout_after_inside is inner_stdout and sys.stdout is stdout_before,
        "printed": captured.getvalue(),
    }


@pytest.mark.spec("통합: 삼성전자 수집 3종(시세·공시·재무)이 모두 success로 끝남")
def test_all_three_success(run):
    r = run["results"]
    assert list(r) == ["market", "disclosure", "financial"]
    for name, res in r.items():
        assert res.status == "success", f"{name}: {res.status} ({res.error})"


@pytest.mark.spec("통합: 결과 타입이 수집기별 데이터 모델과 일치")
def test_result_types(run):
    r = run["results"]
    assert isinstance(r["market"].data, MarketData)
    assert isinstance(r["disclosure"].data, DisclosureList)
    assert isinstance(r["financial"].data, FinancialData)
    assert r["market"].source == "KRX (pykrx)"
    assert r["disclosure"].source == "DART OpenAPI (list)"
    assert r["financial"].source == "DART OpenAPI (fnlttSinglAcntAll)"


@pytest.mark.spec("통합: 세 수집기에 같은 company·as_of가 전달되고 기준일이 서로 맞음")
def test_same_inputs_and_dates(run):
    inputs = run["inputs"]
    assert set(inputs.values()) == {("005930", None)}  # as_of 를 안 주면 각자 오늘(KST)
    today = datetime.now(KST).date()
    r = run["results"]
    assert r["market"].data.base_date < today  # 시세는 전일까지 중 마지막 거래일
    assert r["disclosure"].data.end_de == today  # 공시는 오늘 포함
    # 재무 최신 보고서는 오늘 이전에 접수된 보고서
    last = r["financial"].data.reports[-1]
    assert last.rcept_no[:8] <= f"{today:%Y%m%d}"


@pytest.mark.spec("통합: 3종이 실제로 동시에 실행됨 (실행 구간 겹침, 전체 시간 < 각자 시간 합)")
def test_really_concurrent(run):
    spans = run["spans"]
    assert set(spans) == {"market", "disclosure", "financial"}
    latest_start = max(s for s, _ in spans.values())
    earliest_end = min(e for _, e in spans.values())
    assert latest_start < earliest_end, "세 수집기가 함께 돌던 순간이 없음"
    total = sum(e - s for s, e in spans.values())
    assert run["wall"] < total, f"전체 {run['wall']:.1f}s ≥ 합 {total:.1f}s"


@pytest.mark.spec("비기능: 병렬 수집 전체 60초 이내")
def test_wall_time(run):
    assert run["wall"] < 60, f"{run['wall']:.1f}s"


@pytest.mark.spec("통합: 시세 수집기의 stdout 차단이 끝나면 원래 stdout으로 돌아옴")
def test_stdout_restored(run):
    assert run["stdout_ok"]


@pytest.mark.spec("통합: 비밀값이 결과·표준 출력·저장 파일에 없음")
def test_no_secrets(run):
    secrets = [os.environ[k] for k in SECRET_KEYS]
    blobs = [res.model_dump_json() for res in run["results"].values()]
    blobs.append(run["printed"])
    blobs += [p.read_text(encoding="utf-8") for p in run["save_dir"].iterdir()]
    for blob in blobs:
        for s in secrets:
            assert s not in blob


@pytest.mark.spec("통합: 수집기별 결과 파일 3개 저장")
def test_files_saved(run):
    names = sorted(p.name for p in run["save_dir"].iterdir())
    base = run["results"]["market"].data.base_date
    today = datetime.now(KST).date()
    assert names == sorted(
        [
            f"005930_{base:%Y%m%d}.json",
            f"005930_{today:%Y%m%d}_disclosure.json",
            f"005930_{today:%Y%m%d}_financial.json",
        ]
    )
