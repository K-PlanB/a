"""실적 발표일 찾기 단위 테스트 (네트워크 없음, DART 는 전부 가짜 응답)."""

import inspect
import logging
from datetime import date, datetime

import pytest

from src import collect
from src.collect import build_report_context
from src.earnings_date import find_earnings_date
from src.schemas import (
    CompanyId,
    FinancialData,
    FinancialReport,
    ReportPeriod,
    SourceResult,
)

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
FAKE_KEY = "fake-dart-key-0123456789abcdef"
NOW = datetime(2026, 11, 16, 9, 0, tzinfo=collect.KST)


@pytest.fixture(autouse=True)
def dart_env(monkeypatch):
    monkeypatch.setenv("DART_API_KEY", FAKE_KEY)


# ---------------------------------------------------------------- 가짜 데이터


def fin(rcept_no="20260814003699", latest=(2026, "11012", 2)):
    """재무 수집 결과: latest = 2026 반기, 접수번호 20260814… (삼성전자 실제 값)."""
    year, code, q = latest
    period = ReportPeriod(bsns_year=year, reprt_code=code, quarter=q)
    older = FinancialReport(
        bsns_year=2026, reprt_code="11013", quarter=1, fs_div="CFS",
        rcept_no="20260515002181", rows=[],
    )  # fmt: skip
    rep = FinancialReport(
        bsns_year=year, reprt_code=code, quarter=q, fs_div="CFS", rcept_no=rcept_no, rows=[]
    )
    annual = ReportPeriod(bsns_year=2025, reprt_code="11011", quarter=4)
    return FinancialData(latest=period, quarters=[period], annual=annual, reports=[older, rep])


def row(dt, nm):
    return {"rcept_dt": dt, "report_nm": nm, "rcept_no": f"{dt}000001", "corp_code": "00126380"}


def page(rows, total_page=1):
    return {"status": "000", "total_count": len(rows), "total_page": total_page, "list": rows}


class FakeDart:
    """page_no → 응답. 응답 자리에 예외를 넣으면 던진다. 호출 파라미터는 calls 에 남긴다."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def __call__(self, params):
        self.calls.append(params)
        resp = self.pages[params["page_no"]]
        if isinstance(resp, Exception):
            raise resp
        return resp


# 삼성전자 2026 반기 실제 구간 모양: 1차 잠정 7/7, 확정 7/30(원본+[기재정정]), 그 외 거래소공시
SAMSUNG_ROWS = [
    row("20260730", "[기재정정]연결재무제표기준영업(잠정)실적(공정공시)"),
    row("20260730", "연결재무제표기준영업(잠정)실적(공정공시)"),
    row("20260721", "기업설명회(IR)개최(안내공시)"),
    row("20260707", "연결재무제표기준영업(잠정)실적(공정공시)               "),
    row("20260702", "최대주주등소유주식변동신고서"),
]


def run(fake, financial=None, company=SAMSUNG):
    return find_earnings_date(company, financial or fin(), fetch=fake, sleep=lambda s: None)


# ---------------------------------------------------------------- 인터페이스


@pytest.mark.spec("인터페이스: find_earnings_date(company, financial) -> date | None")
def test_interface():
    params = list(inspect.signature(find_earnings_date).parameters)
    assert params[:2] == ["company", "financial"]
    assert run(FakeDart({1: page(SAMSUNG_ROWS)})) == date(2026, 7, 7)


# ---------------------------------------------------------------- 처리 규칙


@pytest.mark.spec("구간 끝 end_de = latest 정기보고서 접수일 (rcept_no 앞 8자리)")
def test_end_is_receipt_date():
    fake = FakeDart({1: page([])})
    run(fake)
    assert fake.calls[0]["end_de"] == "20260814"  # 1분기(0515)가 아니라 latest(반기) 보고서


@pytest.mark.spec("구간 시작 bgn_de = 접수일 − 60일")
def test_start_is_minus_60():
    fake = FakeDart({1: page([])})
    run(fake)
    assert fake.calls[0]["bgn_de"] == "20260615"
    assert (date(2026, 8, 14) - date(2026, 6, 15)).days == 60


@pytest.mark.spec("pblntf_ty=I(거래소공시만)로 list.json 호출")
def test_query_exchange_only():
    fake = FakeDart({1: page([])})
    run(fake)
    p = fake.calls[0]
    assert p["pblntf_ty"] == "I"
    assert p["corp_code"] == "00126380" and p["page_count"] == 100
    assert "last_reprt_at" not in p  # 정정 전 원본(최초 공시)도 받아야 한다


@pytest.mark.spec("공시명(공백 제거)에 '영업(잠정)실적'이 들어간 공시만 후보 (연결/별도 모두)")
def test_name_filter():
    rows = [
        row("20260705", "기업설명회(IR)개최(안내공시)"),
        row("20260710", "영업(잠정)실적(공정공시)"),  # 별도 이름
        row("20260708", "연결재무제표기준영업 (잠정) 실적(공정공시)"),  # 공백 섞임
    ]
    assert run(FakeDart({1: page(rows)})) == date(2026, 7, 8)


@pytest.mark.spec("후보 중 최초 접수일 = D0 (마지막·정정일 아님)")
def test_first_date():
    assert run(FakeDart({1: page(SAMSUNG_ROWS)})) == date(2026, 7, 7)
    # 키움증권 모양: 잠정 10/30 → [기재정정] 11/11 → 최초인 10/30
    kiwoom = [
        row("20261111", "[기재정정]연결재무제표기준영업(잠정)실적(공정공시)"),
        row("20261030", "연결재무제표기준영업(잠정)실적(공정공시)"),
    ]
    assert run(FakeDart({1: page(kiwoom)})) == date(2026, 10, 30)


@pytest.mark.spec("페이지가 여러 개면 모두 받아 그중 최초")
def test_all_pages():
    p1 = page([row("20260730", "연결재무제표기준영업(잠정)실적(공정공시)")], total_page=2)
    p2 = page([row("20260707", "연결재무제표기준영업(잠정)실적(공정공시)")], total_page=2)
    fake = FakeDart({1: p1, 2: p2})
    assert run(fake) == date(2026, 7, 7)
    assert [c["page_no"] for c in fake.calls] == [1, 2]


@pytest.mark.spec("후보 없음 → None (잠정실적 없는 회사는 범위 밖)")
def test_no_candidate():
    rows = [row("20260721", "기업설명회(IR)개최(안내공시)")]
    assert run(FakeDart({1: page(rows)})) is None
    # 013 (구간 안 거래소공시 0건)
    assert run(FakeDart({1: {"status": "013", "message": "없음"}})) is None


@pytest.mark.spec("corp_code·키·latest 보고서가 없으면 호출 없이 None")
def test_missing_inputs(monkeypatch):
    fake = FakeDart({1: page(SAMSUNG_ROWS)})
    assert run(fake, company=CompanyId(ticker="005930")) is None
    no_latest = fin(latest=(2026, "11014", 3))  # reports 에 3분기 보고서가 없음
    no_latest.reports = [r for r in no_latest.reports if r.reprt_code != "11014"]
    assert run(fake, financial=no_latest) is None
    monkeypatch.delenv("DART_API_KEY")
    assert run(fake) is None
    assert fake.calls == []


# ---------------------------------------------------------------- DART 공용 모듈 (키·재시도·비밀값)


@pytest.mark.spec("DART 공용 모듈: 키 오류는 재시도 없이 None, 네트워크 오류는 3회 재시도")
def test_dart_errors():
    waits = []
    key_err = FakeDart({1: {"status": "010", "message": "키 오류"}})
    assert find_earnings_date(SAMSUNG, fin(), fetch=key_err, sleep=waits.append) is None
    assert len(key_err.calls) == 1 and waits == []

    net = FakeDart({1: ConnectionError("down")})
    assert find_earnings_date(SAMSUNG, fin(), fetch=net, sleep=waits.append) is None
    assert len(net.calls) == 4 and waits == [1, 2, 4]


@pytest.mark.spec("DART 공용 모듈: 재시도 후 성공하면 정상 결과")
def test_retry_then_ok():
    calls = []

    def flaky(params):
        calls.append(params)
        if len(calls) == 1:
            raise ConnectionError("일시 오류")
        return page(SAMSUNG_ROWS)

    assert find_earnings_date(SAMSUNG, fin(), fetch=flaky, sleep=lambda s: None) == date(2026, 7, 7)


@pytest.mark.spec("비밀값: DART 키가 로그에 나오지 않음")
def test_no_secret_in_log(caplog):
    fake = FakeDart({1: ConnectionError(f"https://x?crtfc_key={FAKE_KEY}")})
    with caplog.at_level(logging.WARNING):
        assert run(fake) is None
    assert "실적 발표일 조회 실패" in caplog.text
    assert FAKE_KEY not in caplog.text


@pytest.mark.spec("형식 이상 응답도 예외 대신 None")
def test_bad_format():
    assert run(FakeDart({1: {"status": "000"}})) is None  # list 등 필드 없음
    bad_date = [row("2026XX07", "연결재무제표기준영업(잠정)실적(공정공시)")]
    assert run(FakeDart({1: page(bad_date)})) is None


# ---------------------------------------------------------------- ReportContext 연결


def collectors(financial):
    ok = SourceResult(source="x", collected_at=NOW, status="success")
    return {
        "market": lambda c, a: ok,
        "disclosure": lambda c, a: ok,
        "financial": lambda c, a: SourceResult(
            source="DART", collected_at=NOW, status="success", data=financial
        ),
    }


@pytest.mark.spec("3종 수집 직후 수행: 재무 결과로 D0를 찾아 ReportContext.earnings_date 에 담음")
def test_context_has_d0():
    seen = []

    def finder(company, financial):
        seen.append((company.ticker, financial.latest.reprt_code))
        return date(2026, 7, 7)

    ctx = build_report_context(SAMSUNG, collectors=collectors(fin()), find_d0=finder)
    assert ctx.earnings_date == date(2026, 7, 7)
    assert seen == [("005930", "11012")]  # 재무 수집 결과가 그대로 넘어감


@pytest.mark.spec("재무 수집 실패(data 없음)면 D0를 찾지 않고 None")
def test_context_no_financial():
    called = []
    ctx = build_report_context(
        SAMSUNG, collectors=collectors(None), find_d0=lambda c, f: called.append(1)
    )
    assert ctx.earnings_date is None and called == []


@pytest.mark.spec("기본 D0 찾기 함수는 find_earnings_date")
def test_default_finder():
    sig = inspect.signature(build_report_context)
    assert sig.parameters["find_d0"].default is find_earnings_date


@pytest.mark.spec("ReportContext.earnings_date 기본값 None")
def test_context_field_default():
    from src.schemas import ReportContext

    assert ReportContext.model_fields["earnings_date"].default is None
    assert FinancialData  # 타입 import 확인용
