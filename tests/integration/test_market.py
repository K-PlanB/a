"""시세 수집기 통합 테스트 (실제 KRX 호출). 계정이 없으면 건너뛴다."""

import time
from datetime import date, timedelta

import pytest

from src.collectors.market import MarketCache, _krx_stock, _quiet, collect_market
from src.schemas import CompanyId

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("need_krx")]

SAMSUNG = CompanyId(ticker="005930", name="삼성전자")


def collect(ticker, as_of=None):
    # 테스트마다 새 캐시 → 실제 KRX 호출을 검증
    return collect_market(CompanyId(ticker=ticker), as_of, cache=MarketCache())


@pytest.fixture(scope="module")
def samsung():
    t0 = time.perf_counter()
    r = collect_market(SAMSUNG, cache=MarketCache())
    return r, time.perf_counter() - t0


@pytest.fixture(scope="module")
def market_fund(samsung):
    """기준일의 전 종목 펀더멘털 (적자·무배당 종목을 찾는 용도, 테스트 전용 호출)."""
    r, _ = samsung
    stock = _krx_stock()
    with _quiet():
        return stock.get_market_fundamental(r.data.base_date.strftime("%Y%m%d"), market="KOSPI")


@pytest.mark.spec("통합: 삼성전자 평일")
def test_samsung_weekday(samsung):
    r, _ = samsung
    assert r.status == "success", r.error
    d = r.data
    assert d.base_date < date.today() and d.base_date.weekday() < 5
    assert d.close > 0 and d.open > 0 and d.market_cap > 100_000_000_000_000  # 100조 이상
    assert d.per and d.pbr and d.eps and d.bps
    assert d.low_52w <= d.close <= d.high_52w
    assert d.low_52w_date <= d.base_date and d.high_52w_date <= d.base_date


@pytest.mark.spec("비기능: 두 번째 조회부터 15초 이내")
def test_warm_within_15s(samsung):
    # samsung 픽스처가 첫 조회(pykrx 종목 목록 로딩 포함)를 끝낸 뒤 → 다른 종목의 두 번째 조회 시간을 잰다
    assert samsung[0].status == "success"
    t0 = time.perf_counter()
    r = collect("000660")  # SK하이닉스, 새 캐시라 실제 KRX 호출
    elapsed = time.perf_counter() - t0
    assert r.status == "success", r.error
    assert elapsed < 15, f"{elapsed:.1f}s"


@pytest.mark.spec("통합: 월요일·연휴 직후 기준일")
@pytest.mark.parametrize(
    "as_of, expected",
    [
        (date(2026, 11, 9), date(2026, 11, 6)),  # 월요일 → 직전 금요일
        (date(2026, 2, 19), date(2026, 2, 13)),  # 설 연휴(2/16~18) 직후 → 연휴 전 금요일
    ],
)
def test_base_date_after_weekend_holiday(as_of, expected):
    r = collect("005930", as_of)
    assert r.status == "success", r.error
    assert r.data.base_date == expected


@pytest.mark.spec("통합: 적자 PER")
def test_deficit_per(market_fund):
    # KRX 는 적자 종목을 EPS=0·PER=0 으로 준다. BPS>0 으로 우선주(전부 0) 제외
    f = market_fund
    deficit = f[(f["PER"] == 0) & (f["EPS"] <= 0) & (f["BPS"] > 0) & f.index.str.endswith("0")]
    if deficit.empty:
        pytest.skip("기준일에 적자 종목 없음")
    r = collect(deficit.index[0])
    assert r.status == "success", r.error
    assert r.data.per is None
    assert r.data.na_reasons["per"] == "적자(EPS<=0)"


@pytest.mark.spec("통합: 무배당")
def test_no_dividend(market_fund):
    nodiv = market_fund[(market_fund["DIV"] == 0) & (market_fund["PER"] > 0)]
    if nodiv.empty:
        pytest.skip("기준일에 무배당 종목 없음")
    r = collect(nodiv.index[0])
    assert r.status == "success", r.error
    assert r.data.dividend_yield == 0.0
    assert "dividend_yield" not in r.data.na_reasons


@pytest.mark.spec("통합: 상장 1년 미만")
def test_listed_under_one_year(samsung):
    base = samsung[0].data.base_date
    stock = _krx_stock()
    with _quiet():
        now = set(stock.get_market_ticker_list(base.strftime("%Y%m%d"), market="KOSPI"))
        before = set(
            stock.get_market_ticker_list(
                (base - timedelta(days=200)).strftime("%Y%m%d"), market="KOSPI"
            )
        )
    new = sorted(t for t in now - before if t.endswith("0"))
    if not new:
        pytest.skip("최근 200일 내 신규 상장 종목 없음")
    r = collect(new[0])
    assert r.status == "success", r.error
    # 상장 이후 데이터만으로 52주 최고/최저 계산
    assert r.data.low_52w_date > base - timedelta(days=200)
    assert r.data.low_52w <= r.data.close <= r.data.high_52w


@pytest.mark.spec("통합: 없는 코드 → empty")
def test_unknown_code_empty():
    r = collect("999999")
    assert r.status == "empty"
    assert r.data is None
