"""재무 수집기 단위 테스트 (네트워크 없음, DART 는 전부 가짜 응답)."""

import json
import logging
from datetime import date, datetime

import pytest
import requests

from src.collectors import financial
from src.collectors.financial import (
    FinancialCache,
    collect_financials,
    parse_amount,
    plan_reports,
    probe_candidates,
)
from src.schemas import CompanyId, FinancialData, SourceResult

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
FAKE_KEY = "fake-dart-key-0123456789abcdef"
AS_OF = date(2026, 11, 16)  # 후보: 2026 3분기 → 반기 → 1분기

CODE = {1: "11013", 2: "11012", 3: "11014", 4: "11011"}


@pytest.fixture(autouse=True)
def dart_env(monkeypatch):
    # 진짜 키 대신 가짜 값을 넣어 '키 미노출'을 확인할 수 있게 한다
    monkeypatch.setenv("DART_API_KEY", FAKE_KEY)


# ---------------------------------------------------------------- 가짜 DART 응답


def row(sj="IS", aid="ifrs-full_Revenue", nm="매출액", ord_="1", **amounts):
    """list[] 한 행. 실제 응답처럼 문자열 금액(쉼표 없음)·회사 정보 필드를 넣는다."""
    r = {
        "rcept_no": "20261114000100",
        "sj_div": sj,
        "sj_nm": {"BS": "재무상태표", "IS": "손익계산서", "CF": "현금흐름표"}.get(sj, sj),
        "account_id": aid,
        "account_nm": nm,
        "account_detail": "-",
        "thstrm_nm": "제 58 기 3분기",
        "thstrm_amount": "1000",
        "ord": ord_,
        "currency": "KRW",
    }
    r.update(amounts)
    return r


def ok(rows=None, rcept_no="20261114000100"):
    rows = rows if rows is not None else [row()]
    return {
        "status": "000",
        "message": "정상",
        "list": [{**r, "rcept_no": rcept_no} for r in rows],
    }


NO_DATA = {"status": "013", "message": "조회된 데이타가 없습니다."}


class FakeDart:
    """(사업연도, 분기, fs_div) → 응답. 등록 안 된 조합은 013. 예외를 넣으면 그 예외를 던진다.

    responses 값이 list 면 호출할 때마다 앞에서부터 하나씩 꺼낸다 (재시도 확인용).
    호출 파라미터는 calls 에 기록한다.
    """

    def __init__(self, responses):
        self.responses = responses
        self.calls: list[dict] = []

    def __call__(self, params):
        self.calls.append(dict(params))
        q = {v: k for k, v in CODE.items()}[params["reprt_code"]]
        key = (int(params["bsns_year"]), q, params["fs_div"])
        resp = self.responses.get(key, NO_DATA)
        if isinstance(resp, list):
            resp = resp.pop(0) if len(resp) > 1 else resp[0]
        if isinstance(resp, BaseException):
            raise resp
        if isinstance(resp, dict) and isinstance(resp.get("list"), list):
            # 실제 DART 처럼 행마다 요청한 회사·연도·보고서를 적는다 (테스트가 넣은 값이 우선)
            who = {k: params[k] for k in ("corp_code", "bsns_year", "reprt_code")}
            resp = {**resp, "list": [{**who, **r} for r in resp["list"]]}
        return resp

    def periods(self):
        """호출된 (연도, 분기, fs_div) 순서."""
        q = {v: k for k, v in CODE.items()}
        return [(int(c["bsns_year"]), q[c["reprt_code"]], c["fs_div"]) for c in self.calls]


# 2026 3분기가 최신일 때 계획되는 보고서 9개 (스펙 예시)
PLAN_2026Q3 = [
    (2024, 3),
    (2024, 4),
    (2025, 1),
    (2025, 2),
    (2025, 3),
    (2025, 4),
    (2026, 1),
    (2026, 2),
    (2026, 3),
]


def all_cfs(periods=PLAN_2026Q3, override=None):
    responses = {(y, q, "CFS"): ok() for y, q in periods}
    responses.update(override or {})
    return FakeDart(responses)


def run(fetch, as_of=AS_OF, company=SAMSUNG, **kw):
    kw.setdefault("cache", None)
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("save_dir", None)  # 단위 테스트는 기본적으로 파일을 만들지 않는다
    return collect_financials(company, as_of, fetch=fetch, **kw)


def periods_of(items):
    return [(p.bsns_year, p.quarter) for p in items]


# ---------------------------------------------------------------- 인터페이스


@pytest.mark.spec("인터페이스: collect_financials(company, as_of) -> SourceResult[FinancialData]")
def test_returns_source_result():
    r = run(all_cfs())
    assert isinstance(r, SourceResult)
    assert isinstance(r.data, FinancialData)


@pytest.mark.spec("출력: source='DART OpenAPI (fnlttSinglAcntAll)', collected_at, status, error")
def test_output_meta_fields():
    r = run(all_cfs())
    assert r.source == "DART OpenAPI (fnlttSinglAcntAll)"
    assert isinstance(r.collected_at, datetime) and r.collected_at.tzinfo is not None
    assert r.status == "success"
    assert r.error is None


@pytest.mark.spec("as_of 기본값: 오늘(KST)")
def test_as_of_defaults_to_today():
    fake = FakeDart({})  # 전부 013 → 후보 3개만 조회하고 empty
    collect_financials(SAMSUNG, fetch=fake, cache=None, sleep=lambda s: None, save_dir=None)
    today = datetime.now(financial.KST).date()
    expected = [(y, q, "CFS") for y, q in probe_candidates(today)]
    assert [p for p in fake.periods() if p[2] == "CFS"] == expected


@pytest.mark.spec("호출 파라미터: crtfc_key·corp_code·bsns_year·reprt_code·fs_div")
def test_call_params():
    fake = all_cfs()
    run(fake)
    first = fake.calls[0]
    assert set(first) == {"crtfc_key", "corp_code", "bsns_year", "reprt_code", "fs_div"}
    assert first["corp_code"] == "00126380"
    assert (first["bsns_year"], first["reprt_code"], first["fs_div"]) == ("2026", "11014", "CFS")


# ---------------------------------------------------------------- 1) 최신 보고서 찾기


@pytest.mark.spec("최신 찾기: as_of 이전에 끝난 분기부터 거꾸로 3개 후보")
def test_probe_candidates_november():
    assert probe_candidates(date(2026, 11, 16)) == [(2026, 3), (2026, 2), (2026, 1)]


@pytest.mark.spec("최신 찾기: as_of 이전에 끝난 분기부터 거꾸로 3개 후보")
def test_probe_candidates_march():
    # 3월 20일: 2025 사업보고서(마감 전일 수 있음) → 2025 3분기 → 2025 반기
    assert probe_candidates(date(2026, 3, 20)) == [(2025, 4), (2025, 3), (2025, 2)]


@pytest.mark.spec("최신 찾기: 분기 말일 당일은 그 분기를 후보에서 뺀다")
def test_probe_candidates_quarter_end_day():
    assert probe_candidates(date(2026, 9, 30))[0] == (2026, 2)
    assert probe_candidates(date(2026, 10, 1))[0] == (2026, 3)
    assert probe_candidates(date(2026, 1, 1))[0] == (2025, 4)  # 12/31 다음 날


@pytest.mark.spec("최신 찾기: 첫 후보 013 → 다음 후보를 latest로")
def test_first_candidate_missing_uses_next():
    # 2026 3분기 미제출 (실제 삼성전자 2026-11-16 상황) → 반기가 최신
    plan = [(2024, 2), (2024, 3), (2024, 4), (2025, 1), (2025, 2), (2025, 3), (2025, 4)]
    fake = all_cfs(plan + [(2026, 1), (2026, 2)])
    r = run(fake)
    assert r.status == "success", r.error
    assert (r.data.latest.bsns_year, r.data.latest.quarter) == (2026, 2)
    assert r.data.latest.reprt_code == "11012"
    # 3분기는 연결·별도 둘 다 확인한 뒤 반기로 내려간다
    assert fake.periods()[:3] == [(2026, 3, "CFS"), (2026, 3, "OFS"), (2026, 2, "CFS")]


@pytest.mark.spec("상태: 최근 3개 기간에 정기보고서 없음 → empty")
def test_no_report_in_three_candidates():
    fake = FakeDart({})
    r = run(fake)
    assert r.status == "empty"
    assert r.data is None
    assert "최근 정기보고서 없음" in r.error
    assert len(fake.calls) == 6  # 후보 3개 × (연결 + 별도)


# ---------------------------------------------------------------- 2) 조회 계획


@pytest.mark.spec("계획: latest=2026 3분기 → 보고서 9개, annual=2025 사업보고서")
def test_plan_2026q3():
    quarters, annual, needed = plan_reports((2026, 3))
    assert quarters == [
        (2024, 4),
        (2025, 1),
        (2025, 2),
        (2025, 3),
        (2025, 4),
        (2026, 1),
        (2026, 2),
        (2026, 3),
    ]
    assert annual == (2025, 4)
    assert needed == PLAN_2026Q3


@pytest.mark.spec("계획: latest=사업보고서 → annual=그 해 사업보고서, 4분기용 3분기 포함")
def test_plan_latest_annual():
    quarters, annual, needed = plan_reports((2025, 4))
    assert quarters[0] == (2024, 1) and quarters[-1] == (2025, 4)
    assert annual == (2025, 4)
    assert (2025, 3) in needed and (2024, 3) in needed  # 두 해의 4분기 계산용
    assert len(needed) == len(set(needed)) == 8  # 2024·2025 1~4분기 (3분기는 이미 포함)


@pytest.mark.spec("결과: quarters 8개 오래된 순, reports 오래된 순")
def test_result_quarters_and_reports_order():
    r = run(all_cfs())
    assert len(r.data.quarters) == 8
    assert periods_of(r.data.quarters) == sorted(periods_of(r.data.quarters))
    assert periods_of(r.data.reports) == PLAN_2026Q3
    assert periods_of([r.data.annual]) == [(2025, 4)]
    assert r.data.annual.reprt_code == "11011"


@pytest.mark.spec("계획: 1)단계에서 받은 보고서는 다시 호출하지 않음")
def test_probed_report_not_refetched():
    fake = all_cfs()
    run(fake)
    assert fake.periods().count((2026, 3, "CFS")) == 1
    assert len(fake.calls) == 9  # 보고서 9개 × 연결 1회


# ---------------------------------------------------------------- 3) 보고서 하나 받기


@pytest.mark.spec("보고서: CFS 013 → OFS 조회, fs_div=OFS")
def test_ofs_fallback():
    responses = {(y, q, "OFS"): ok() for y, q in PLAN_2026Q3}
    fake = FakeDart(responses)
    r = run(fake)
    assert r.status == "success", r.error
    assert {rep.fs_div for rep in r.data.reports} == {"OFS"}
    assert fake.periods()[:2] == [(2026, 3, "CFS"), (2026, 3, "OFS")]


@pytest.mark.spec("보고서: 연결/별도는 보고서마다 따로 정한다")
def test_fs_div_per_report():
    # 2024년까지는 별도만, 2025년부터 연결 (중간에 자회사가 생긴 회사)
    responses = {(y, q, "CFS" if y >= 2025 else "OFS"): ok() for y, q in PLAN_2026Q3}
    r = run(FakeDart(responses))
    by = {(rep.bsns_year, rep.quarter): rep.fs_div for rep in r.data.reports}
    assert by[(2024, 3)] == "OFS" and by[(2025, 1)] == "CFS"


@pytest.mark.spec("보고서: CFS·OFS 모두 013 → missing 미제출")
def test_both_missing_marked_missing():
    fake = all_cfs(override={(2024, 3, "CFS"): NO_DATA})
    r = run(fake)
    assert [(m.bsns_year, m.reprt_code, m.reason) for m in r.data.missing] == [
        (2024, "11014", "미제출")
    ]
    assert (2024, 3, "OFS") in fake.periods()


@pytest.mark.spec("보고서: 2015년 이전 사업연도 → 호출 없이 missing 미제출")
def test_before_2015_not_called():
    # latest=2015 3분기 → 계획에 2013·2014 보고서가 들어간다
    fake = FakeDart({(y, q, "CFS"): ok() for y in (2015,) for q in (1, 2, 3)})
    r = run(fake, as_of=date(2015, 11, 20))
    assert all(int(c["bsns_year"]) >= 2015 for c in fake.calls)
    missing = {(m.bsns_year, m.reprt_code) for m in r.data.missing}
    assert (2014, "11011") in missing and (2013, "11011") in missing
    assert all(m.reason == "미제출" for m in r.data.missing)


@pytest.mark.spec("수집 항목: rcept_no·fs_div·rows 응답 순서 그대로")
def test_report_fields_and_row_order():
    rows = [
        row("BS", "ifrs-full_Assets", "자산총계", "1"),
        row("IS", "ifrs-full_Revenue", "매출액", "2"),
        row("CF", "ifrs-full_CashFlowsFromUsedInOperatingActivities", "영업활동현금흐름", "3"),
    ]
    r = run(all_cfs(override={(2026, 3, "CFS"): ok(rows, rcept_no="20261114000999")}))
    rep = r.data.reports[-1]
    assert (rep.bsns_year, rep.reprt_code, rep.quarter) == (2026, "11014", 3)
    assert rep.fs_div == "CFS"
    assert rep.rcept_no == "20261114000999"
    assert [x.account_id for x in rep.rows] == [
        "ifrs-full_Assets",
        "ifrs-full_Revenue",
        "ifrs-full_CashFlowsFromUsedInOperatingActivities",
    ]


@pytest.mark.spec("수집 항목: 원천 필드 그대로 (account_nm 공백 포함), ord는 int")
def test_row_fields_raw():
    raw = row(
        "CIS",
        "-표준계정코드 미사용-",
        " 지배기업 소유주지분 ",
        "12",
        account_detail="자본 [member]",
        thstrm_nm="제 58 기 3분기",
        currency="KRW",
    )
    r = run(all_cfs(override={(2026, 3, "CFS"): ok([raw])}))
    x = r.data.reports[-1].rows[0]
    assert x.sj_div == "CIS"
    assert x.account_id == "-표준계정코드 미사용-"
    assert x.account_nm == " 지배기업 소유주지분 "
    assert x.account_detail == "자본 [member]"
    assert x.thstrm_nm == "제 58 기 3분기"
    assert x.ord == 12
    assert x.currency == "KRW"


@pytest.mark.spec("수집 항목: SCE(자본변동표) 행 버림, 나머지 순서 유지")
def test_sce_dropped():
    rows = [row("BS", ord_="1"), row("SCE", ord_="2"), row("IS", ord_="3"), row("SCE", ord_="4")]
    r = run(all_cfs(override={(2026, 3, "CFS"): ok(rows)}))
    assert [x.sj_div for x in r.data.reports[-1].rows] == ["BS", "IS"]


@pytest.mark.spec("금액 변환: 쉼표 제거 후 int, 빈 값·'-'·필드 없음 → None")
@pytest.mark.parametrize(
    "raw, expected",
    [("1,234,567", 1234567), ("-5,000", -5000), ("0", 0), ("1234", 1234), ("", None), ("-", None)],
)
def test_parse_amount(raw, expected):
    assert parse_amount(raw) == expected


@pytest.mark.spec("금액 변환: 쉼표 제거 후 int, 빈 값·'-'·필드 없음 → None")
def test_amount_fields_in_row():
    raw = row(
        thstrm_amount="171,499,470,000,000",
        thstrm_add_amount="305372914000000",
        frmtrm_q_amount="-74,566",
        frmtrm_add_amount="",
        bfefrmtrm_amount="-",
    )
    raw.pop("frmtrm_amount", None)  # 필드 자체가 없음
    r = run(all_cfs(override={(2026, 3, "CFS"): ok([raw])}))
    x = r.data.reports[-1].rows[0]
    assert x.thstrm_amount == 171499470000000
    assert x.thstrm_add_amount == 305372914000000
    assert x.frmtrm_q_amount == -74566
    assert x.frmtrm_add_amount is None
    assert x.bfefrmtrm_amount is None
    assert x.frmtrm_amount is None


# ---------------------------------------------------------------- 상태 판정


@pytest.mark.spec("상태: 계획한 보고서를 모두 받음 → success")
def test_success_all_reports():
    r = run(all_cfs())
    assert r.status == "success"
    assert r.data.missing == []


@pytest.mark.spec("상태: 일부 보고서 missing → partial + error 메시지 + data 있음")
def test_partial_when_missing():
    fake = all_cfs(override={(2024, 3, "CFS"): NO_DATA, (2024, 4, "CFS"): NO_DATA})
    r = run(fake)
    assert r.status == "partial"
    assert r.data is not None and len(r.data.reports) == 7
    assert r.error == "일부 보고서 없음: 2024 3분기(미제출), 2024 사업보고서(미제출)"


@pytest.mark.spec("상태: corp_code 없음 → 호출 0회 error")
def test_no_corp_code():
    fake = all_cfs()
    r = run(fake, company=CompanyId(ticker="005930", corp_code=None))
    assert r.status == "error"
    assert fake.calls == []


@pytest.mark.spec("상태: DART_API_KEY 없음 → error (호출 없음)")
def test_no_api_key(monkeypatch):
    monkeypatch.delenv("DART_API_KEY", raising=False)
    fake = all_cfs()
    r = run(fake)
    assert r.status == "error"
    assert "DART_API_KEY" in r.error
    assert fake.calls == []


@pytest.mark.spec("상태: 키 오류 → 재시도 없이 error, 이후 호출 중단")
@pytest.mark.parametrize("code", ["010", "011", "012", "901"])
def test_key_error_no_retry(code):
    waits = []
    fake = FakeDart({(2026, 3, "CFS"): {"status": code, "message": "키 오류"}})
    r = run(fake, sleep=waits.append)
    assert r.status == "error"
    assert len(fake.calls) == 1 and waits == []
    assert code in r.error


@pytest.mark.spec("상태: 키 오류 → 재시도 없이 error, 이후 호출 중단")
def test_key_error_mid_plan_stops():
    # 최신은 찾았는데 계획 중간 보고서에서 키 오류 → 남은 보고서는 부르지 않는다
    fake = all_cfs(override={(2026, 2, "CFS"): {"status": "901", "message": "만료"}})
    r = run(fake)
    assert r.status == "error"
    assert fake.periods() == [(2026, 3, "CFS"), (2026, 2, "CFS")]


@pytest.mark.spec("상태: 요청 한도 초과 020 → error (재시도 없음)")
def test_limit_exceeded_no_retry():
    waits = []
    fake = FakeDart({(2026, 3, "CFS"): {"status": "020", "message": "한도 초과"}})
    r = run(fake, sleep=waits.append)
    assert r.status == "error"
    assert "020" in r.error
    assert len(fake.calls) == 1 and waits == []


@pytest.mark.spec("상태: 1)단계 네트워크·800·900 → 3회 재시도(1→2→4s) 후 error")
def test_probe_network_retry_then_error():
    waits = []
    fake = FakeDart({(2026, 3, "CFS"): ConnectionError("network down")})
    r = run(fake, sleep=waits.append)
    assert r.status == "error"
    assert waits == [1, 2, 4]
    assert len(fake.calls) == 4  # 최초 1 + 재시도 3, 다음 후보로 넘어가지 않음
    assert "재시도 3회 소진" in r.error


@pytest.mark.spec("상태: 1)단계 네트워크·800·900 → 3회 재시도(1→2→4s) 후 error")
@pytest.mark.parametrize("code", ["800", "900"])
def test_probe_maintenance_retry_then_error(code):
    waits = []
    fake = FakeDart({(2026, 3, "CFS"): {"status": code, "message": "점검"}})
    r = run(fake, sleep=waits.append)
    assert r.status == "error"
    assert waits == [1, 2, 4]


@pytest.mark.spec("상태: 1)단계 네트워크·800·900 → 3회 재시도(1→2→4s) 후 error")
def test_retry_then_success():
    fake = all_cfs(override={(2026, 3, "CFS"): [ConnectionError("blip"), ok()]})
    r = run(fake)
    assert r.status == "success"


@pytest.mark.spec("000+빈 목록 → 재시도, 별도·이전 분기로 넘어가지 않음")
def test_empty_list_on_latest_is_error():
    waits = []
    fake = all_cfs(override={(2026, 3, "CFS"): {"status": "000", "list": []}})
    r = run(fake, sleep=waits.append)
    assert r.status == "error" and r.data is None
    assert fake.periods() == [(2026, 3, "CFS")] * 4
    assert waits == [1, 2, 4]


@pytest.mark.spec("000+빈 목록 → 재시도, 별도·이전 분기로 넘어가지 않음")
def test_empty_list_then_success():
    r = run(all_cfs(override={(2026, 3, "CFS"): [{"status": "000", "list": []}, ok()]}))
    assert r.status == "success"
    assert (r.data.latest.quarter, r.data.reports[-1].fs_div) == (3, "CFS")


@pytest.mark.spec("000+빈 목록 → 재시도, 별도·이전 분기로 넘어가지 않음")
def test_empty_list_on_older_is_partial():
    fake = all_cfs(override={(2025, 2, "CFS"): {"status": "000", "list": []}})
    r = run(fake)
    assert r.status == "partial" and "2025 반기(조회 실패)" in r.error
    assert (2025, 2, "OFS") not in fake.periods()


@pytest.mark.spec("접수일 이상 → 최신이든 아니든 partial")
@pytest.mark.parametrize("period, status", [((2026, 3), "partial"), ((2025, 2), "partial")])
@pytest.mark.parametrize("day", ["20261399", "20260230", "00000000"])
def test_bad_receipt_date(period, status, day):
    bad = ok(rcept_no=f"{day}000001")
    r = run(all_cfs(override={(*period, "CFS"): bad}))
    assert r.status == status


@pytest.mark.spec("상태: 2)·3)단계 보고서 하나 재시도 실패 → missing 조회 실패, partial")
def test_one_report_network_failure_partial(caplog):
    waits = []
    fake = all_cfs(override={(2025, 2, "CFS"): ConnectionError("network down")})
    with caplog.at_level(logging.WARNING):
        r = run(fake, sleep=waits.append)
    assert r.status == "partial"
    assert r.data is not None and len(r.data.reports) == 8
    assert [(m.bsns_year, m.reprt_code, m.reason) for m in r.data.missing] == [
        (2025, "11012", "조회 실패")
    ]
    assert r.error == "일부 보고서 없음: 2025 반기(조회 실패)"
    assert waits == [1, 2, 4]
    assert (2026, 1, "CFS") in fake.periods()  # 나머지는 계속 받는다
    assert "2025 반기 조회 실패" in caplog.text


@pytest.mark.spec("상태: 2015년 이전 보고서가 계획에 들어감 → partial")
def test_before_2015_partial():
    fake = FakeDart({(2015, q, "CFS"): ok() for q in (1, 2, 3)})
    r = run(fake, as_of=date(2015, 11, 20))
    assert r.status == "partial"


@pytest.mark.spec("상태: 최신 보고서 내용 이상 → latest 유지, partial")
def test_bad_amount_partial():
    r = run(all_cfs(override={(2026, 3, "CFS"): ok([row(thstrm_amount="abc")])}))
    assert r.status == "partial"
    assert "thstrm_amount" in r.error


@pytest.mark.spec("상태: 최신 보고서 내용 이상 → latest 유지, partial")
def test_bad_ord_partial():
    r = run(all_cfs(override={(2026, 3, "CFS"): ok([row(ord_="x")])}))
    assert r.status == "partial"
    assert "ord" in r.error


@pytest.mark.spec("상태: 최신이 아닌 보고서의 응답 형식 이상 → 그 보고서만 빼고 partial")
def test_bad_older_report_partial(caplog):
    bad = row()
    del bad["account_id"]
    r = run(all_cfs(override={(2025, 1, "CFS"): ok([bad])}))  # 계획 중간 보고서
    assert r.status == "partial"
    assert "2025 1분기(조회 실패)" in r.error
    # 나머지 보고서는 그대로 남고, 어느 필드가 이상했는지는 로그에 남는다
    assert len(r.data.reports) == 8
    assert (2025, 1) not in {(x.bsns_year, x.quarter) for x in r.data.reports}
    assert "account_id" in caplog.text


@pytest.mark.spec("상태: 응답 형식 이상(필드 누락·금액·ord 변환 실패) → error")
def test_missing_list_field_error():
    r = run(FakeDart({(2026, 3, "CFS"): {"status": "000", "message": "정상"}}))
    assert r.status == "error"


@pytest.mark.spec("예외를 던지지 않음")
def test_never_raises():
    # fetch 가 엉뚱한 타입을 돌려줘도 예외 대신 SourceResult
    r = run(lambda params: "not a dict")
    assert isinstance(r, SourceResult)
    assert r.status == "error"


@pytest.mark.spec("예외를 던지지 않음")
def test_never_raises_unexpected(monkeypatch):
    def boom(*a, **k):
        raise ZeroDivisionError("unexpected")

    monkeypatch.setattr(financial, "plan_reports", boom)
    r = run(all_cfs())
    assert r.status == "error"


# ---------------------------------------------------------------- 비밀값


@pytest.mark.spec("키·URL 미노출 (*** 마스킹)")
def test_key_masked_in_error_and_log(caplog):
    url = f"https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json?crtfc_key={FAKE_KEY}"
    fake = FakeDart({(2026, 3, "CFS"): ConnectionError(f"failed: {url}")})
    with caplog.at_level(logging.WARNING):
        r = run(fake)
    assert FAKE_KEY not in r.error
    assert FAKE_KEY not in caplog.text
    assert "***" in r.error


@pytest.mark.spec("키·URL 미노출 (*** 마스킹)")
def test_key_masked_in_partial_log(caplog):
    fake = all_cfs(override={(2025, 1, "CFS"): ConnectionError(f"key={FAKE_KEY}")})
    with caplog.at_level(logging.WARNING):
        r = run(fake)
    assert FAKE_KEY not in caplog.text
    assert FAKE_KEY not in r.model_dump_json()


# ---------------------------------------------------------------- 캐시·저장


@pytest.mark.spec("캐시: (corp_code, as_of) 두 번째 호출 DART 0회")
def test_cache_second_call_no_fetch():
    cache = FinancialCache()
    first = all_cfs()
    r1 = run(first, cache=cache)
    second = all_cfs()
    r2 = run(second, cache=cache)
    assert r1.status == r2.status == "success"
    assert second.calls == []
    assert r2.data == r1.data


@pytest.mark.spec("캐시: (corp_code, as_of) 두 번째 호출 DART 0회")
def test_cache_key_includes_as_of():
    cache = FinancialCache()
    run(all_cfs(), cache=cache)
    other_day = all_cfs()
    run(other_day, as_of=date(2026, 11, 17), cache=cache)
    assert other_day.calls != []


@pytest.mark.spec("캐시: success만 (partial·실패는 캐시 안 함)")
def test_partial_not_cached():
    cache = FinancialCache()
    run(all_cfs(override={(2024, 3, "CFS"): NO_DATA}), cache=cache)
    again = all_cfs()
    r = run(again, cache=cache)
    assert again.calls != []
    assert r.status == "success"


@pytest.mark.spec("캐시: success만 (partial·실패는 캐시 안 함)")
def test_failure_not_cached():
    cache = FinancialCache()
    run(FakeDart({}), cache=cache)
    again = all_cfs()
    run(again, cache=cache)
    assert again.calls != []


@pytest.mark.spec("결과 저장: prac_json/{종목코드}_{YYYYMMDD}_financial.json, 날짜=as_of")
def test_save_json_path(tmp_path):
    r = run(all_cfs(), save_dir=tmp_path)
    path = tmp_path / "005930_20261116_financial.json"
    assert path.exists()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["status"] == r.status == "success"
    assert FAKE_KEY not in path.read_text(encoding="utf-8")


@pytest.mark.spec("결과 저장: prac_json/{종목코드}_{YYYYMMDD}_financial.json, 날짜=as_of")
def test_save_json_on_failure(tmp_path):
    run(FakeDart({}), save_dir=tmp_path)
    saved = json.loads((tmp_path / "005930_20261116_financial.json").read_text(encoding="utf-8"))
    assert saved["status"] == "empty"


@pytest.mark.spec("결과 저장: 기본 저장 폴더는 prac_json")
def test_default_save_dir():
    assert str(financial.DEFAULT_SAVE_DIR) == "prac_json"


@pytest.mark.spec("저장 실패해도 결과 동일 (경고 로그)")
def test_save_failure_does_not_change_result(tmp_path, caplog):
    blocker = tmp_path / "file"
    blocker.write_text("x")  # 파일을 폴더 자리에 둬서 mkdir 실패를 만든다
    with caplog.at_level(logging.WARNING):
        r = run(all_cfs(), save_dir=blocker / "sub")
    assert r.status == "success"
    assert "재무 JSON 저장 실패" in caplog.text


# ---------------------------------------------------------------- 비기능


@pytest.mark.spec("비기능: 기업당 DART 호출 보통 9~10회 (별도만 있으면 최대 2배)")
def test_call_count():
    fake = all_cfs()
    run(fake)
    assert len(fake.calls) == 9
    ofs_only = FakeDart({(y, q, "OFS"): ok() for y, q in PLAN_2026Q3})
    run(ofs_only)
    assert len(ofs_only.calls) == 18


# ---------------------------------------------------------------- 요청·내용 확인


OTHER = [("corp_code", "99999999"), ("bsns_year", "2019"), ("reprt_code", "11013")]


@pytest.mark.spec("요청 불일치: 최신이면 error (기간을 확정할 수 없음)")
@pytest.mark.parametrize("field, value", OTHER + [("corp_code", None)])
def test_latest_mismatch_error(field, value):
    fake = all_cfs(override={(2026, 3, "CFS"): ok([row(), row(**{field: value})])})
    r = run(fake)
    assert r.status == "error" and r.data is None
    assert field in r.error
    assert fake.periods() == [(2026, 3, "CFS")]  # 재시도·별도·이전 분기로 넘어가지 않는다


@pytest.mark.spec("요청 불일치: 과거 보고서면 그 보고서만 빼고 partial")
@pytest.mark.parametrize("field, value", OTHER)
def test_older_mismatch_partial(field, value):
    r = run(all_cfs(override={(2025, 2, "CFS"): ok([row(**{field: value})])}))
    assert r.status == "partial" and "2025 반기(조회 실패)" in r.error
    assert len(r.data.reports) == 8


@pytest.mark.spec("요청 불일치: 행이 객체가 아니면 기간을 확정할 수 없어 error")
def test_latest_row_not_dict_error():
    bad = {"status": "000", "list": ["x"]}
    r = run(lambda params: bad)
    assert r.status == "error" and "재시도" not in r.error


BAD_CONTENT = {
    "달러": [row(currency="USD")],
    "일부만 달러": [row(), row(currency="USD")],
    "통화 없음": [row(currency=None)],
    "당기 금액 없음": [row(thstrm_amount="", frmtrm_amount="500")],
    "자본변동표뿐": [row(sj="SCE")],
}


@pytest.mark.spec("내용 이상: 최신이면 latest 유지 + missing, 별도·이전 분기로 안 넘어감")
@pytest.mark.parametrize("rows", BAD_CONTENT.values(), ids=BAD_CONTENT.keys())
def test_latest_bad_content_partial(rows):
    cache = FinancialCache()
    fake = all_cfs(override={(2026, 3, "CFS"): ok(rows)})
    r = run(fake, cache=cache)
    assert r.status == "partial" and "최신 보고서 내용 이상" in r.error
    assert (r.data.latest.bsns_year, r.data.latest.quarter) == (2026, 3)
    assert periods_of(r.data.quarters)[-1] == (2026, 3)
    assert [(m.bsns_year, m.reprt_code, m.reason) for m in r.data.missing] == [
        (2026, "11014", "조회 실패")
    ]
    assert periods_of(r.data.reports) == PLAN_2026Q3[:-1]
    assert (2026, 3, "OFS") not in fake.periods()
    assert fake.periods().count((2026, 3, "CFS")) == 4  # 버리기 전에 3번 재요청
    assert cache.data == {}


@pytest.mark.spec("내용 이상: 과거 보고서면 그 보고서만 빼고 partial")
@pytest.mark.parametrize("rows", BAD_CONTENT.values(), ids=BAD_CONTENT.keys())
def test_older_bad_content_partial(rows):
    r = run(all_cfs(override={(2025, 2, "CFS"): ok(rows)}))
    assert r.status == "partial" and len(r.data.reports) == 8


@pytest.mark.spec("내용 이상으로 받은 보고서가 0개 → error")
def test_all_bad_content_error():
    responses = {(y, q, "CFS"): ok([row(currency="USD")]) for y, q in PLAN_2026Q3}
    r = run(FakeDart(responses))
    assert r.status == "error" and r.data is None and "KRW" in r.error


@pytest.mark.spec("내용 확인: 0·음수·누적만·자본변동표 통화는 정상")
@pytest.mark.parametrize(
    "rows",
    [
        [row(thstrm_amount="0")],
        [row(thstrm_amount="-5,000")],
        [row(thstrm_amount="", thstrm_add_amount="300")],
        [row(), row(sj="SCE", currency="USD")],
        [row(), row(aid="x", thstrm_amount="")],
    ],
)
def test_normal_content_passes(rows):
    assert run(all_cfs(override={(2026, 3, "CFS"): ok(rows)})).status == "success"


# ---------------------------------------------------------------- 최신 내용 이상 → 재요청


@pytest.mark.spec("내용 이상(최신): 재요청에서 정상이면 그대로 사용")
@pytest.mark.parametrize("rows", BAD_CONTENT.values(), ids=BAD_CONTENT.keys())
@pytest.mark.parametrize("times, expected", [(1, [1]), (2, [1, 2]), (3, [1, 2, 4])])
def test_latest_bad_content_recovers(rows, times, expected):
    waits = []
    fake = all_cfs(override={(2026, 3, "CFS"): [ok(rows)] * times + [ok()]})
    r = run(fake, sleep=waits.append)
    assert r.status == "success" and r.error is None
    assert periods_of(r.data.reports) == PLAN_2026Q3
    assert waits == expected


@pytest.mark.spec("내용 이상(최신): 3회 재요청(1→2→4s) 후 그 보고서만 제외")
def test_latest_bad_content_exhausted():
    waits = []
    r = run(all_cfs(override={(2026, 3, "CFS"): ok([row(currency="USD")])}), sleep=waits.append)
    assert r.status == "partial" and "재요청 3회" in r.error
    assert periods_of(r.data.reports) == PLAN_2026Q3[:-1]
    assert waits == [1, 2, 4]


@pytest.mark.spec("내용 이상(최신): 재요청 중 013·네트워크 실패여도 별도·이전 분기로 안 내려감")
@pytest.mark.parametrize(
    "then",
    [NO_DATA, ConnectionError("down"), {"status": "000", "list": []}, {"status": "000"}],
    ids=["013", "network", "0rows", "no-list"],
)
def test_latest_bad_content_then_unavailable(then):
    fake = all_cfs(override={(2026, 3, "CFS"): [ok([row(currency="USD")]), then]})
    r = run(fake)
    assert r.status == "partial"
    assert (r.data.latest.bsns_year, r.data.latest.quarter) == (2026, 3)
    assert periods_of(r.data.reports) == PLAN_2026Q3[:-1]
    assert (2026, 3, "OFS") not in fake.periods()


@pytest.mark.spec("내용 이상(최신): 재요청 중 키 오류·한도 초과 → error")
@pytest.mark.parametrize("code", ["010", "020"])
def test_latest_bad_content_then_no_retry_error(code):
    fake = all_cfs(override={(2026, 3, "CFS"): [ok([row(currency="USD")]), {"status": code}]})
    r = run(fake)
    assert r.status == "error" and r.data is None
    assert len(fake.calls) == 2


@pytest.mark.spec("내용 이상(과거): 재요청 없이 그 보고서만 제외")
def test_older_bad_content_not_retried():
    waits = []
    fake = all_cfs(override={(2025, 2, "CFS"): ok([row(currency="USD")])})
    assert run(fake, sleep=waits.append).status == "partial"
    assert fake.periods().count((2025, 2, "CFS")) == 1
    assert waits == []


# ---------------------------------------------------------------- 시간 제한


@pytest.mark.spec("시간 제한: 요청 1번 10초")
def test_fetch_report_timeout(monkeypatch):
    seen = []

    def get(url, params, timeout):
        seen.append(timeout)
        raise requests.ReadTimeout()

    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(requests.ReadTimeout):
        financial.fetch_report({})
    assert seen == [10]


@pytest.mark.spec("최신 기간부터 받고, 결과는 오래된 순")
def test_newest_first():
    fake = all_cfs()
    r = run(fake)
    assert fake.periods() == [(y, q, "CFS") for y, q in reversed(PLAN_2026Q3)]
    assert periods_of(r.data.reports) == PLAN_2026Q3


@pytest.mark.spec("시간 제한: 1)단계에서 60초 초과 → error")
def test_deadline_probe_error(clock):
    started = []

    def slow(params):
        started.append(clock.now)
        clock.now += 20
        raise requests.ReadTimeout()

    r = run(slow, sleep=clock.sleep, clock=clock)
    assert r.status == "error" and "60초" in r.error
    assert max(started) < 60 and clock.now < 80


@pytest.mark.spec("시간 제한: 2)단계에서 초과 → 최근 분기부터 남기고 partial")
def test_deadline_keeps_recent(clock):
    fake, cache = all_cfs(), FinancialCache()

    def slow(params):
        clock.now += 16
        return fake(params)

    r = run(slow, sleep=clock.sleep, clock=clock, cache=cache)
    assert r.status == "partial" and "60초" in r.error
    assert periods_of(r.data.reports) == PLAN_2026Q3[-4:]
    assert [(m.bsns_year, m.reprt_code, m.reason) for m in r.data.missing] == [
        (y, CODE[q], "조회 실패") for y, q in PLAN_2026Q3[:-4]
    ]
    assert len(fake.calls) == 4  # 60초 뒤에는 새 요청 없음
    assert cache.data == {}


@pytest.mark.spec("시간 제한: 연결 013 뒤 초과면 미제출이 아니라 조회 실패")
def test_deadline_before_ofs_is_not_unsubmitted(clock):
    fake = all_cfs(override={(2026, 2, "CFS"): NO_DATA})

    def slow(params):
        clock.now += 30
        return fake(params)

    r = run(slow, sleep=clock.sleep, clock=clock)
    assert r.status == "partial"
    assert {m.reason for m in r.data.missing} == {"조회 실패"}


@pytest.mark.spec("시간 제한: 내용 이상 재요청 중 초과 → 재요청만 멈추고 그 보고서 제외")
def test_deadline_during_content_retry(clock):
    fake = all_cfs(override={(2026, 3, "CFS"): ok([row(currency="USD")])})

    def slow(params):
        clock.now += 25 if params["reprt_code"] == "11014" and params["bsns_year"] == "2026" else 1
        return fake(params)

    r = run(slow, sleep=clock.sleep, clock=clock)
    # 최신을 60초 내내 재요청하면 나머지를 받을 시간이 없어 쓸 보고서가 0개
    assert r.status == "error" and "재요청 중단" in r.error
    assert fake.periods().count((2026, 3, "CFS")) == 3
