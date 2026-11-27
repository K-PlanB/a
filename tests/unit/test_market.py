"""시세 수집기 단위 테스트 (네트워크 없음, pykrx 는 전부 mock)."""

import logging
import sys
from datetime import date, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pandas as pd
import pytest
import requests

from src.collectors import market
from src.collectors.market import MarketCache, collect_market
from src.schemas import CompanyId, MarketData, SourceResult

SAMSUNG = CompanyId(ticker="005930", name="삼성전자")
FAKE_ID = "fake-krx-user-7788"
FAKE_PW = "fake-krx-pass-!@#"


@pytest.fixture(autouse=True)
def krx_env(monkeypatch):
    # 진짜 계정 대신 가짜 값을 넣어 '값 미노출'을 확인할 수 있게 한다
    monkeypatch.setenv("KRX_ID", FAKE_ID)
    monkeypatch.setenv("KRX_PW", FAKE_PW)


# ---------------------------------------------------------------- 가짜 KRX 응답


def ohlcv_df(rows):
    """rows: [(날짜, 시가, 고가, 저가, 종가)]"""
    idx = pd.DatetimeIndex([pd.Timestamp(r[0]) for r in rows], name="날짜")
    return pd.DataFrame([r[1:] for r in rows], index=idx, columns=["시가", "고가", "저가", "종가"])


def cap_df(last_day, market_cap=500_000_000_000_000):
    idx = pd.DatetimeIndex([pd.Timestamp("2026-11-11"), pd.Timestamp(last_day)], name="날짜")
    return pd.DataFrame({"종가": [1, 1], "시가총액": [1, market_cap]}, index=idx)


def fund_df(last_day, **kw):
    row = {"BPS": 57_000, "PER": 12.5, "PBR": 1.3, "EPS": 5_800, "DIV": 2.0, "DPS": 1_444}
    row.update(kw)
    idx = pd.DatetimeIndex([pd.Timestamp("2026-11-11"), pd.Timestamp(last_day)], name="날짜")
    return pd.DataFrame([row, row], index=idx)


DEFAULT_OHLCV = [
    ("2025-11-14", 50_000, 52_000, 49_000, 51_000),
    ("2026-03-02", 60_000, 95_000, 59_000, 90_000),  # 52주 최고 95,000
    ("2026-06-10", 45_000, 46_000, 41_000, 42_000),  # 52주 최저 41,000
    ("2026-11-12", 70_000, 72_000, 69_000, 71_500),  # 기준일 (목)
]


def make_fetch(ohlcv=None, cap=None, fund=None, calls=None):
    """fetch 대체 함수: 호출 인자를 기록하고 준비된 표를 돌려준다."""

    def fetch(ticker, end):
        if calls is not None:
            calls.append((ticker, end))
        return (
            ohlcv if ohlcv is not None else ohlcv_df(DEFAULT_OHLCV),
            cap if cap is not None else cap_df("2026-11-12"),
            fund if fund is not None else fund_df("2026-11-12"),
        )

    return fetch


def run(fetch, as_of=date(2026, 11, 13), **kw):
    kw.setdefault("cache", None)
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("save_dir", None)  # 단위 테스트는 기본적으로 파일을 만들지 않는다
    return collect_market(SAMSUNG, as_of, fetch=fetch, **kw)


# ---------------------------------------------------------------- 인터페이스


@pytest.mark.spec("인터페이스: collect_market(company, as_of) -> SourceResult")
def test_returns_source_result():
    r = run(make_fetch())
    assert isinstance(r, SourceResult)
    assert isinstance(r.data, MarketData)


@pytest.mark.spec("출력: source='KRX (pykrx)', collected_at, status, error")
def test_output_meta_fields():
    r = run(make_fetch())
    assert r.source == "KRX (pykrx)"
    assert isinstance(r.collected_at, datetime) and r.collected_at.tzinfo is not None
    assert r.status == "success"
    assert r.error is None


@pytest.mark.spec("인터페이스: collect_market(company, as_of) -> SourceResult")
def test_as_of_defaults_to_today(monkeypatch):
    calls = []
    collect_market(
        SAMSUNG, fetch=make_fetch(calls=calls), cache=None, sleep=lambda s: None, save_dir=None
    )
    today = datetime.now(market.KST).date()
    assert calls[0][1] == today.fromordinal(today.toordinal() - 1)


# ---------------------------------------------------------------- 처리 규칙


@pytest.mark.spec("기준일: 조회 종료일 = as_of - 1일")
def test_end_date_is_as_of_minus_one():
    calls = []
    run(make_fetch(calls=calls), as_of=date(2026, 11, 13))
    assert calls == [("005930", date(2026, 11, 12))]


@pytest.mark.spec("기준일: 응답 마지막 행 날짜 = base_date (휴장일 자동 건너뜀)")
def test_base_date_is_last_row_monday():
    # 월요일(11/16) 조회 → 종료일 일요일(11/15), 주말엔 행이 없으므로 마지막 행은 금요일(11/13)
    rows = DEFAULT_OHLCV[:-1] + [("2026-11-13", 70_000, 72_000, 69_000, 71_500)]
    f = make_fetch(ohlcv_df(rows), cap_df("2026-11-13"), fund_df("2026-11-13"))
    r = run(f, as_of=date(2026, 11, 16))
    assert r.status == "success"
    assert r.data.base_date == date(2026, 11, 13)


@pytest.mark.spec("조회 범위: OHLCV 364일, 시가총액·펀더멘털 14일")
def test_query_ranges(monkeypatch):
    fake = FakeStock()
    monkeypatch.setattr(market, "_krx_stock", lambda: fake)
    market.fetch_frames("005930", date(2026, 11, 12))
    assert fake.calls["ohlcv"][0][:2] == ("20251113", "20261112")  # 364일 전
    assert fake.calls["cap"][0][:2] == ("20261029", "20261112")  # 14일 전
    assert fake.calls["fund"][0][:2] == ("20261029", "20261112")


@pytest.mark.spec("주가는 adjusted=False(원주가)")
def test_ohlcv_unadjusted(monkeypatch):
    fake = FakeStock()
    monkeypatch.setattr(market, "_krx_stock", lambda: fake)
    market.fetch_frames("005930", date(2026, 11, 12))
    assert fake.calls["ohlcv"][0][3] == {"adjusted": False}


@pytest.mark.spec("수집 항목 10개 + base_date·na_reasons 매핑")
def test_fields_mapping():
    d = run(make_fetch()).data
    assert (d.close, d.open) == (71_500, 70_000)
    assert d.market_cap == 500_000_000_000_000  # 원 단위 그대로 (억원 변환 안 함)
    assert (d.per, d.pbr, d.eps, d.bps) == (12.5, 1.3, 5_800, 57_000)
    assert (d.dividend_yield, d.dps) == (2.0, 1_444)
    assert d.base_date == date(2026, 11, 12)
    assert d.na_reasons == {}


@pytest.mark.spec("52주 최고/최저 = 1년 고가 max / 저가 min (+날짜)")
def test_52w_high_low():
    d = run(make_fetch()).data
    assert (d.high_52w, d.high_52w_date) == (95_000, date(2026, 3, 2))
    assert (d.low_52w, d.low_52w_date) == (41_000, date(2026, 6, 10))


@pytest.mark.spec("52주 최고/최저 = 1년 고가 max / 저가 min (+날짜)")
def test_52w_low_ignores_suspended_zero_rows():
    # 거래정지일은 시가·고가·저가가 0 으로 온다 → 최저가 0 이 되면 안 된다
    rows = DEFAULT_OHLCV[:2] + [("2026-07-01", 0, 0, 0, 42_000)] + DEFAULT_OHLCV[2:]
    d = run(make_fetch(ohlcv=ohlcv_df(rows))).data
    assert d.low_52w == 41_000


@pytest.mark.spec("PER=0(적자) → per=None, 사유 '적자(EPS<=0)'")
def test_per_zero_deficit():
    d = run(make_fetch(fund=fund_df("2026-11-12", PER=0.0, EPS=-1_200))).data
    assert d.per is None
    assert d.na_reasons["per"] == "적자(EPS<=0)"
    assert d.eps == -1_200  # 원천 값 유지


@pytest.mark.spec("PER/PBR 미제공 시 N/A 처리(결정 3)")
def test_per_pbr_missing_na():
    d = run(make_fetch(fund=fund_df("2026-11-12", PER=float("nan"), PBR=0.0))).data
    assert d.per is None and d.pbr is None
    assert d.na_reasons["per"] == "KRX 미제공"
    assert d.na_reasons["pbr"] == "KRX 미제공"


@pytest.mark.spec("무배당은 dividend_yield 0.0 유지")
def test_no_dividend_keeps_zero():
    d = run(make_fetch(fund=fund_df("2026-11-12", DIV=0.0, DPS=0))).data
    assert d.dividend_yield == 0.0
    assert d.dps == 0
    assert "dividend_yield" not in d.na_reasons


@pytest.mark.spec("DIV는 소수 2자리 반올림")
def test_div_rounded():
    import numpy as np

    d = run(make_fetch(fund=fund_df("2026-11-12", DIV=np.float32(0.8)))).data
    assert d.dividend_yield == 0.8  # float32 → 0.800000011920929 그대로면 실패
    d = run(make_fetch(fund=fund_df("2026-11-12", DIV=2.456))).data
    assert d.dividend_yield == 2.46


@pytest.mark.spec("PER·PBR은 소수 2자리 반올림")
def test_per_pbr_rounded():
    import numpy as np

    # 실제 KRX 응답에서 본 값: PBR 3.13 이 3.130000114440918 로 저장됐었다
    d = run(
        make_fetch(fund=fund_df("2026-11-12", PER=np.float32(36.61), PBR=np.float32(3.13)))
    ).data
    assert d.per == 36.61
    assert d.pbr == 3.13
    d = run(make_fetch(fund=fund_df("2026-11-12", PER=12.345, PBR=1.005))).data
    assert d.per == round(12.345, 2)
    assert d.pbr == round(1.005, 2)


# ---------------------------------------------------------------- 상태 판정


@pytest.mark.spec("상태: 정상(일부 N/A 포함) → success")
def test_success_with_partial_na():
    r = run(make_fetch(fund=fund_df("2026-11-12", PER=0.0, EPS=-5)))
    assert r.status == "success"
    assert r.data.per is None


@pytest.mark.spec("상태: 주가·시가총액 0행 → empty")
@pytest.mark.parametrize("which", ["ohlcv", "cap", "all"])
def test_empty_response(which):
    empty = pd.DataFrame()
    kw = {}
    if which in ("ohlcv", "all"):
        kw["ohlcv"] = empty
    if which in ("cap", "all"):
        kw["cap"] = empty
    if which == "all":
        kw["fund"] = empty
    r = run(make_fetch(**kw))
    assert r.status == "empty"
    assert r.data is None
    assert r.error


@pytest.mark.spec("상태: 펀더멘털만 0행 → partial, 지표 5개 N/A, 캐시 안 함")
def test_fundamental_empty_partial():
    cache, calls = MarketCache(), []
    fetch = make_fetch(fund=pd.DataFrame(), calls=calls)
    r = run(fetch, cache=cache)
    assert r.status == "partial" and r.error
    d = r.data
    assert (d.close, d.market_cap, d.high_52w) == (71_500, 500_000_000_000_000, 95_000)
    assert (d.per, d.pbr, d.eps, d.bps, d.dps, d.dividend_yield) == (None,) * 6
    fields = ("per", "pbr", "eps", "bps", "dps", "dividend_yield")
    assert d.na_reasons == dict.fromkeys(fields, "KRX 미제공")
    assert run(fetch, cache=cache).status == "partial"
    assert len(calls) == 2  # 부분 성공은 캐시하지 않는다


@pytest.mark.spec("상태: 행이 있는 응답끼리 기준일이 다르면 error")
def test_date_mismatch_without_fundamental():
    r = run(make_fetch(cap=cap_df("2026-11-10"), fund=pd.DataFrame()))
    assert r.status == "error"


@pytest.mark.spec("상태: 기준일 불일치 → error")
def test_date_mismatch_error():
    # 펀더멘털만 하루 전 날짜까지 옴 → 서로 다른 날짜 값이 섞이면 안 된다
    r = run(make_fetch(fund=fund_df("2026-11-11")))
    assert r.status == "error"
    assert r.data is None
    assert "기준일 불일치" in r.error


@pytest.mark.spec("상태: 인증 중단 → 재시도 없이 error")
def test_login_failure_no_retry():
    attempts, waits = [], []

    def failing(ticker, end):
        attempts.append(1)
        raise market.KrxLoginError("KRX 로그인 실패")

    r = run(failing, sleep=waits.append)
    assert r.status == "error"
    assert r.data is None
    assert len(attempts) == 1
    assert waits == []


@pytest.mark.spec("상태: 네트워크/로그인 실패 → 3회 재시도(1→2→4s) 후 error")
def test_network_recovers_on_retry():
    state = {"n": 0}
    ok = make_fetch()

    def flaky(ticker, end):
        state["n"] += 1
        if state["n"] < 3:
            raise ConnectionError("timeout")
        return ok(ticker, end)

    waits = []
    r = run(flaky, sleep=waits.append)
    assert r.status == "success"
    assert waits == [1, 2]


@pytest.mark.spec("인증: KRX_ID/KRX_PW 환경변수, 로그·예외에 값 미노출")
def test_secrets_not_exposed(caplog):
    def leaky(ticker, end):
        # 일부러 예외 메시지에 계정 값을 섞어 본다
        raise ConnectionError(f"login failed for {FAKE_ID}/{FAKE_PW}")

    with caplog.at_level(logging.DEBUG):
        r = run(leaky)
    assert r.status == "error"
    for text in (r.error, caplog.text, r.model_dump_json()):
        assert FAKE_ID not in text
        assert FAKE_PW not in text
    assert "***" in r.error


@pytest.mark.spec("인증: KRX_ID/KRX_PW 환경변수, 로그·예외에 값 미노출")
def test_missing_credentials_error_without_call(monkeypatch):
    monkeypatch.delenv("KRX_ID")
    calls = []
    r = run(make_fetch(calls=calls))
    assert r.status == "error"
    assert "KRX_ID" in r.error
    assert calls == []


@pytest.mark.spec("인증: KRX_ID/KRX_PW 환경변수, 로그·예외에 값 미노출")
def test_pykrx_stdout_suppressed(monkeypatch, capsys):
    # pykrx 는 로그인 때 ID 를 print 한다 → fetch_frames 안의 print 는 화면에 나오면 안 된다
    class Printing(FakeStock):
        def get_market_ohlcv(self, *a, **kw):
            print(f"로그인 ID: {FAKE_ID}")
            return super().get_market_ohlcv(*a, **kw)

    monkeypatch.setattr(market, "_krx_stock", lambda: Printing())
    market.fetch_frames("005930", date(2026, 11, 12))
    assert FAKE_ID not in capsys.readouterr().out


@pytest.mark.spec("예외를 던지지 않고 SourceResult로 반환")
@pytest.mark.parametrize(
    "fetch",
    [
        lambda t, e: (_ for _ in ()).throw(RuntimeError("boom")),  # 조회 중 예외
        lambda t, e: (
            (pd.DataFrame({"x": [1]}, index=[pd.Timestamp("2026-11-12")]),) * 3
        ),  # 이상한 컬럼
        lambda t, e: None,  # 엉뚱한 반환값
    ],
)
def test_never_raises(fetch):
    r = run(fetch)
    assert isinstance(r, SourceResult)
    assert r.status == "error"
    assert r.data is None


# ---------------------------------------------------------------- 비기능


class FakeStock:
    """pykrx.stock 대역: 호출을 기록한다."""

    def __init__(self):
        self.calls = {"ohlcv": [], "cap": [], "fund": []}

    def get_market_ohlcv(self, start, end, ticker, **kw):
        self.calls["ohlcv"].append((start, end, ticker, kw))
        return ohlcv_df(DEFAULT_OHLCV)

    def get_market_cap(self, start, end, ticker, **kw):
        self.calls["cap"].append((start, end, ticker, kw))
        return cap_df("2026-11-12")

    def get_market_fundamental(self, start, end, ticker, **kw):
        self.calls["fund"].append((start, end, ticker, kw))
        return fund_df("2026-11-12")


@pytest.mark.spec("비기능: 종목당 KRX 호출 3회")
def test_three_krx_calls(monkeypatch):
    fake = FakeStock()
    monkeypatch.setattr(market, "_krx_stock", lambda: fake)
    r = collect_market(SAMSUNG, date(2026, 11, 13), cache=None, save_dir=None)
    assert r.status == "success"
    assert sum(len(v) for v in fake.calls.values()) == 3


@pytest.mark.spec("비기능: 캐시 키 (ticker, base_date)")
def test_cache_by_ticker_base_date():
    cache = MarketCache()
    calls = []
    f = make_fetch(calls=calls)
    r1 = run(f, as_of=date(2026, 11, 13), cache=cache)
    r2 = run(f, as_of=date(2026, 11, 13), cache=cache)
    assert len(calls) == 1  # 두 번째는 KRX 호출 없음
    assert r2.data == r1.data
    assert list(cache.data) == [("005930", date(2026, 11, 12))]


@pytest.mark.spec("비기능: 캐시 키 (ticker, base_date)")
def test_cache_not_store_failures():
    cache = MarketCache()
    run(make_fetch(fund=fund_df("2026-11-11")), cache=cache)  # error
    assert cache.data == {}


@pytest.mark.spec("PER=0(적자) → per=None, 사유 '적자(EPS<=0)'")
def test_per_zero_with_eps_zero_is_deficit():
    # 실제 KRX 는 적자 종목을 EPS=0, PER=0 으로 준다 (음수가 아님)
    d = run(make_fetch(fund=fund_df("2026-11-12", PER=0.0, EPS=0, BPS=31_492))).data
    assert d.per is None
    assert d.na_reasons["per"] == "적자(EPS<=0)"


@pytest.mark.spec("PER/PBR 미제공 시 N/A 처리(결정 3)")
def test_preferred_share_no_fundamental():
    # 우선주: BPS·EPS·PER·PBR 모두 0 → '적자'가 아니라 '미제공'
    d = run(make_fetch(fund=fund_df("2026-11-12", PER=0.0, EPS=0, BPS=0, PBR=0.0))).data
    assert d.per is None and d.pbr is None
    assert d.na_reasons["per"] == "KRX 미제공"


@pytest.mark.spec("인터페이스: collect_market(company, as_of) -> SourceResult")
def test_alnum_ticker_accepted():
    # 2024년 이후 신규 상장 종목은 영문이 섞인 6자리 코드 (예: 0220W0)
    assert CompanyId(ticker="0220W0").ticker == "0220W0"
    with pytest.raises(ValueError):
        CompanyId(ticker="12345")


# ---------------------------------------------------------------- JSON 저장


@pytest.mark.spec("결과 JSON 저장: prac_json/{종목코드}_{기준일}.json")
def test_save_json_success(tmp_path):
    import json

    r = run(make_fetch(), save_dir=tmp_path)
    path = tmp_path / "005930_20261112.json"  # 기준일 기준 파일명
    assert path.exists()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["status"] == "success"
    assert saved["source"] == "KRX (pykrx)"
    assert saved["data"]["close"] == 71_500
    assert saved["data"]["base_date"] == "2026-11-12"
    # 저장된 JSON 으로 다시 모델을 만들 수 있어야 한다 (정제 단계 입력용)
    assert SourceResult[MarketData].model_validate(saved) == r


@pytest.mark.spec("결과 JSON 저장: prac_json/{종목코드}_{기준일}.json")
def test_save_json_failure_also_saved(tmp_path):
    import json

    run(make_fetch(fund=fund_df("2026-11-11")), save_dir=tmp_path)  # 기준일 불일치 → error
    path = tmp_path / "005930_20261112.json"  # 실패면 조회 종료일(as_of-1) 기준
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["status"] == "error"
    assert saved["data"] is None
    assert "기준일 불일치" in saved["error"]  # 한글이 이스케이프 없이 저장됨


@pytest.mark.spec("결과 JSON 저장: prac_json/{종목코드}_{기준일}.json")
def test_save_json_no_secret(tmp_path):
    def leaky(ticker, end):
        raise ConnectionError(f"login failed for {FAKE_ID}/{FAKE_PW}")

    run(leaky, save_dir=tmp_path)
    text = (tmp_path / "005930_20261112.json").read_text(encoding="utf-8")
    assert FAKE_ID not in text and FAKE_PW not in text


@pytest.mark.spec("결과 JSON 저장: prac_json/{종목코드}_{기준일}.json")
def test_save_json_error_does_not_raise(tmp_path):
    # 저장 위치가 파일이라 폴더를 만들 수 없는 상황 → 예외 없이 수집 결과는 그대로 반환
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    r = run(make_fetch(), save_dir=blocker)
    assert r.status == "success"


@pytest.mark.spec("결과 JSON 저장: prac_json/{종목코드}_{기준일}.json")
def test_default_save_dir_is_prac_json():
    assert market.DEFAULT_SAVE_DIR == Path("prac_json")


@pytest.mark.spec("상태: KRX 무응답도 네트워크 실패 → 제한 시간을 넘기면 재시도")
def test_krx_request_has_timeout(monkeypatch):
    # 진짜 pykrx 는 import 할 때 로그인하므로 가짜 모듈로 바꾼다
    http = requests.Session()
    pykrx, _, _ = fake_pykrx(monkeypatch, http)
    seen = []

    def send(req, **kw):
        seen.append(kw["timeout"])
        return krx_response(200, b"{}")

    monkeypatch.setattr(http, "send", send)

    assert market._krx_stock() is pykrx.stock
    http.post("https://krx.invalid")  # pykrx 조회처럼 제한 시간 없이 부름
    http.get("https://krx.invalid", timeout=3)  # 로그인처럼 직접 정한 값은 그대로
    assert seen == [15, 3]


def fake_pykrx(monkeypatch, http):
    pykrx, comm = ModuleType("pykrx"), ModuleType("pykrx.website.comm")
    auth, webio = ModuleType("pykrx.website.comm.auth"), ModuleType("pykrx.website.comm.webio")
    pykrx.stock = object()
    auth.get_auth_session = lambda: SimpleNamespace(session=http)
    comm.auth, comm.webio = auth, webio
    for mod in (pykrx, comm, auth, webio):
        monkeypatch.setitem(sys.modules, mod.__name__, mod)
    return pykrx, auth, webio


def krx_response(code, body):
    resp = requests.Response()
    resp.status_code, resp._content = code, body
    return resp


@pytest.fixture
def fake_krx(monkeypatch):
    """_krx_stock 은 진짜로 쓰고 pykrx 모듈과 전송만 가짜로 바꾼다."""
    http = requests.Session()
    _, auth, _ = fake_pykrx(monkeypatch, http)
    dropped = []
    auth.set_auth_session = dropped.append

    def use(code, body):
        monkeypatch.setattr(http, "send", lambda req, **kw: krx_response(code, body))
        market._krx_stock()
        return http

    return use, dropped


@pytest.mark.spec("응답 검사: HTTP 400 이상·JSON 아님은 빈 표가 되기 전에 예외 → 재시도")
@pytest.mark.parametrize(
    "code, body",
    [(200, b"<html>"), (200, b""), (500, b"{}"), (429, b"{}"), (403, b"denied")],
)
def test_bad_krx_response_raises(fake_krx, code, body):
    use, dropped = fake_krx
    http = use(code, body)
    with pytest.raises(market.KrxResponseError):
        http.post("https://krx.invalid")
    assert dropped == []


@pytest.mark.spec("응답 검사: LOGOUT → 세션을 버려 다음 시도에서 재로그인")
@pytest.mark.parametrize("code", [200, 400])
def test_logout_drops_session(fake_krx, code):
    use, dropped = fake_krx
    http = use(code, b"LOGOUT")
    with pytest.raises(market.KrxResponseError, match="세션 만료"):
        http.post("https://krx.invalid")
    assert dropped == [None]


@pytest.mark.spec("응답 검사: 정상 JSON 은 그대로 통과 (0행 포함)")
def test_good_krx_response_passes(fake_krx):
    use, _ = fake_krx
    assert use(200, b'{"output": []}').post("https://krx.invalid").json() == {"output": []}


@pytest.mark.spec("응답 검사: pykrx 의 빈 표 변환에 삼켜지지 않는 예외")
def test_response_error_not_swallowed_by_pykrx():
    swallowed = (AttributeError, KeyError, TypeError, ValueError)
    assert not issubclass(market.KrxResponseError, swallowed)


BLD_KEYS = [
    ("dbms/comm/finder/finder_stkisu", "block1"),
    ("dbms/comm/finder/finder_listdelisu", "block1"),
    ("dbms/MDC/STAT/standard/MDCSTAT01701", "output"),
    ("dbms/MDC/STAT/standard/MDCSTAT03502", "output"),
    ("dbms/MDC/STAT/standard/MDCSTAT01501", "OutBlock_1"),
]


@pytest.mark.spec("응답 검사: bld 별 자료 칸이 목록으로 없으면 예외 → 재시도")
@pytest.mark.parametrize("bld, key", BLD_KEYS)
@pytest.mark.parametrize(
    "body", ['{"error":"later"}', "{}", "[]", '"%s"', '{"%s":null}', '{"%s":{}}']
)
def test_missing_data_key_raises(fake_krx, bld, key, body):
    use, _ = fake_krx
    http = use(200, body.replace("%s", key).encode())
    with pytest.raises(market.KrxResponseError, match=key):
        http.post("https://krx.invalid", data={"bld": bld})


@pytest.mark.spec("응답 검사: 자료 칸이 있으면 비어 있어도 통과")
@pytest.mark.parametrize("bld, key", BLD_KEYS)
@pytest.mark.parametrize("method, where", [("post", "data"), ("get", "params")])
def test_empty_data_key_passes(fake_krx, bld, key, method, where):
    use, _ = fake_krx
    http = use(200, f'{{"{key}": []}}'.encode())
    assert getattr(http, method)("https://krx.invalid", **{where: {"bld": bld}}).json()


@pytest.mark.spec("LOGOUT 재로그인은 실행당 1회, 또 LOGOUT 이면 인증 중단")
def test_second_logout_blocks(fake_krx):
    use, dropped = fake_krx
    http = use(400, b"LOGOUT")
    with pytest.raises(market.KrxResponseError):
        http.post("https://krx.invalid")
    with pytest.raises(market.KrxLoginError):
        http.post("https://krx.invalid")
    with pytest.raises(market.KrxLoginError):  # 중단 뒤에는 세션도 얻지 않는다
        market._krx_stock()
    assert dropped == [None, None]
    market.reset_krx_run()
    market._krx_stock()  # 다음 실행은 새로 시작


@pytest.mark.spec("pykrx 가 조회 도중 새로 만든 세션에도 제한 시간·응답 검사 적용")
def test_new_session_is_guarded(monkeypatch):
    first, second = requests.Session(), requests.Session()
    _, auth, webio = fake_pykrx(monkeypatch, first)
    market._krx_stock()
    auth.get_auth_session = lambda: SimpleNamespace(session=second)
    seen = []

    def send(req, **kw):
        seen.append(kw["timeout"])
        return krx_response(500, b"{}")

    monkeypatch.setattr(second, "send", send)
    http = webio.get_session().session  # pykrx 는 요청마다 이 함수로 세션을 얻는다
    with pytest.raises(market.KrxResponseError):
        http.post("https://krx.invalid")
    assert seen == [15]


@pytest.mark.spec("로그인 응답 이상은 인증 중단이 아니라 재시도 (pykrx 에 삼켜지지도 않음)")
@pytest.mark.parametrize("error", [ValueError("not json"), AttributeError("no get")])
def test_broken_login_response_retryable(monkeypatch, error):
    _, auth, _ = fake_pykrx(monkeypatch, requests.Session())

    def broken():
        raise error

    auth.get_auth_session = broken
    for _ in range(2):
        with pytest.raises(market.KrxResponseError):
            market._krx_stock()


@pytest.mark.spec("상태: 펀더멘털만 이상 응답으로 재시도 소진 → partial")
def test_fundamental_failure_partial():
    ohlcv, cap, _ = make_fetch()("005930", None)
    waits, cache = [], MarketCache()

    def fetch(ticker, end):
        raise market.KrxFundamentalError("KRX 응답에 output 칸 없음", ohlcv, cap)

    r = run(fetch, sleep=waits.append, cache=cache)
    assert r.status == "partial" and waits == [1, 2, 4]
    assert (r.data.close, r.data.per) == (71_500, None)
    assert set(r.data.na_reasons.values()) == {"KRX 조회 실패"}
    assert cache.data == {}


@pytest.mark.spec("상태: 마지막 시도에서 주가도 못 받으면 이전 시도의 주가를 쓰지 않고 error")
def test_fundamental_then_price_failure_error():
    ohlcv, cap, _ = make_fetch()("005930", None)
    errors = [market.KrxFundamentalError("x", ohlcv, cap)] + [ConnectionError("down")] * 3

    def fetch(ticker, end):
        raise errors.pop(0)

    assert run(fetch).status == "error"


@pytest.mark.spec("fetch_frames: 펀더멘털 이상 응답이면 받은 주가를 함께 올린다")
def test_fetch_frames_keeps_price(monkeypatch):
    class Broken(FakeStock):
        def get_market_fundamental(self, *a, **kw):
            raise market.KrxResponseError("KRX HTTP 500")

    monkeypatch.setattr(market, "_krx_stock", lambda: Broken())
    with pytest.raises(market.KrxFundamentalError) as e:
        market.fetch_frames("005930", date(2026, 11, 12))
    assert e.value.ohlcv is not None and e.value.cap is not None


@pytest.mark.spec("종가·시가총액이 0 이하 → error")
@pytest.mark.parametrize("close, market_cap", [(0, 10**14), (-1, 10**14), (71_500, 0)])
def test_nonpositive_price_error(close, market_cap):
    ohlcv = ohlcv_df([("2026-11-12", 70_000, 72_000, 69_000, close)])
    cache = MarketCache()
    r = run(make_fetch(ohlcv=ohlcv, cap=cap_df("2026-11-12", market_cap)), cache=cache)
    assert r.status == "error" and r.data is None and cache.data == {}


@pytest.mark.spec("거래정지일 시가 0은 정상")
def test_halted_open_zero_passes():
    rows = DEFAULT_OHLCV[:-1] + [("2026-11-12", 0, 0, 0, 71_500)]
    assert run(make_fetch(ohlcv=ohlcv_df(rows))).status == "success"


# ---------------------------------------------------------------- 시간 제한


@pytest.mark.spec("시간 제한: 60초 초과 → 재시도 중단, error")
def test_deadline_market_error(clock):
    started = []

    def slow(ticker, end):
        started.append(clock.now)
        clock.now += 25
        raise requests.ReadTimeout()

    r = run(slow, sleep=clock.sleep, clock=clock)
    assert r.status == "error" and "60초" in r.error
    assert started == [0, 26, 53] and clock.now == 78


@pytest.mark.spec("시간 제한: 주가를 받았으면 partial")
def test_deadline_market_keeps_price(clock):
    ohlcv, cap, _ = make_fetch()("005930", None)

    def slow(ticker, end):
        clock.now += 59.5
        raise market.KrxFundamentalError("timeout", ohlcv, cap)

    r = run(slow, sleep=clock.sleep, clock=clock)
    assert r.status == "partial" and "60초" in r.error
    assert r.data.close == 71_500 and r.data.na_reasons["per"] == "KRX 조회 실패"


@pytest.mark.spec("시간 제한: 재시도 도중 끊겨도 앞 시도에서 받은 주가는 살린다")
def test_deadline_midway_keeps_earlier_price(clock):
    ohlcv, cap, _ = make_fetch()("005930", None)
    errors = [market.KrxFundamentalError("timeout", ohlcv, cap), market.CollectTimeoutError("60초")]

    def slow(ticker, end):
        clock.now += 30
        raise errors.pop(0)

    r = run(slow, sleep=clock.sleep, clock=clock)
    assert r.status == "partial" and r.data.close == 71_500


@pytest.mark.spec("시간 제한: 펀더멘털 요청이 시간 초과여도 받은 주가를 함께 올린다")
@pytest.mark.parametrize("error", [market.CollectTimeoutError("60초"), requests.ReadTimeout()])
def test_fetch_frames_timeout_keeps_price(monkeypatch, error):
    class Slow(FakeStock):
        def get_market_fundamental(self, *a, **kw):
            raise error

    monkeypatch.setattr(market, "_krx_stock", lambda: Slow())
    with pytest.raises(market.KrxFundamentalError):
        market.fetch_frames("005930", date(2026, 11, 12))


@pytest.mark.spec("시간 제한: 한 번의 시도 안에서도 KRX 요청마다 검사")
def test_deadline_checked_per_request(monkeypatch, clock):
    http = requests.Session()
    _, _, webio = fake_pykrx(monkeypatch, http)
    seen = []

    def slow(ticker, end):
        market._krx_stock()
        for _ in range(5):
            webio.get_session()  # pykrx 는 요청마다 부른다
            seen.append(clock.now)
            clock.now += 25

    r = run(slow, sleep=clock.sleep, clock=clock)
    assert r.status == "error" and seen == [0, 25, 50]


@pytest.mark.spec("시간 제한은 수집이 끝나면 풀린다 (식별·다음 실행에 남지 않음)")
def test_deadline_released_after_collect(monkeypatch, clock):
    run(make_fetch(), clock=clock)
    clock.now = 1000
    fake_pykrx(monkeypatch, requests.Session())
    market._krx_stock()
