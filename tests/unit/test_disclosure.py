"""공시 수집기 단위 테스트 (네트워크 없음, DART 는 전부 가짜 응답)."""

import logging
from datetime import date, datetime

import pytest
import requests

from src.collectors import disclosure
from src.collectors.disclosure import DisclosureCache, collect_disclosures
from src.schemas import CompanyId, DisclosureList, SourceResult

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
FAKE_KEY = "fake-dart-key-0123456789abcdef"
AS_OF = date(2026, 11, 16)


@pytest.fixture(autouse=True)
def dart_env(monkeypatch):
    # 진짜 키 대신 가짜 값을 넣어 '키 미노출'을 확인할 수 있게 한다
    monkeypatch.setenv("DART_API_KEY", FAKE_KEY)


# ---------------------------------------------------------------- 가짜 DART 응답


def row(no, dt="20261113", nm="분기보고서 (2026.09)", flr="삼성전자", rm="유"):
    """list[] 한 행. 실제 응답처럼 회사 정보 필드도 함께 넣는다."""
    return {
        "corp_code": "00126380",
        "corp_name": "삼성전자",
        "stock_code": "005930",
        "corp_cls": "Y",
        "report_nm": nm,
        "rcept_no": no,
        "flr_nm": flr,
        "rcept_dt": dt,
        "rm": rm,
    }


def page(rows, total_count=None, total_page=1, page_no=1):
    return {
        "status": "000",
        "message": "정상",
        "page_no": page_no,
        "page_count": 100,
        "total_count": len(rows) if total_count is None else total_count,
        "total_page": total_page,
        "list": rows,
    }


NO_DATA = {"status": "013", "message": "조회된 데이타가 없습니다."}

R1 = row("20261114000100", "20261114", "분기보고서 (2026.09)")
R2 = row("20261113801935", "20261113", "최대주주등소유주식변동신고서              ")
R3 = row(
    "20261113001527", "20261113", "임원ㆍ주요주주특정증권등소유상황보고서", flr="이재용", rm=""
)
R4 = row("20261020000050", "20261020", "동일인등출자계열회사와의상품ㆍ용역거래변경", rm="공")


class FakeDart:
    """(pblntf_ty, page_no) → 응답. 응답 자리에 예외를 넣으면 그 예외를 던진다.

    등록 안 된 유형 조회는 013(0건). 호출 파라미터는 calls 에 기록한다.
    """

    def __init__(self, responses):
        self.responses = responses
        self.calls: list[dict] = []

    def __call__(self, params):
        self.calls.append(dict(params))
        key = (params.get("pblntf_ty"), params["page_no"])
        resp = self.responses.get(key, NO_DATA if key[0] else None)
        if resp is None:
            raise AssertionError(f"예상 못한 호출: {key}")
        if isinstance(resp, BaseException):
            raise resp
        if callable(resp):
            return resp()
        return resp


def default_dart(override=None):
    responses = {
        (None, 1): page([R1, R2, R3, R4]),
        ("A", 1): page([R1]),
        ("D", 1): page([R2, R3]),
        # B 는 등록 안 함 → 013 (0건)
    }
    responses.update(override or {})
    return FakeDart(responses)


def run(fetch, as_of=AS_OF, company=SAMSUNG, **kw):
    kw.setdefault("cache", None)
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("save_dir", None)  # 단위 테스트는 기본적으로 파일을 만들지 않는다
    return collect_disclosures(company, as_of, fetch=fetch, **kw)


# ---------------------------------------------------------------- 인터페이스


@pytest.mark.spec("인터페이스: collect_disclosures(company, as_of) -> SourceResult[DisclosureList]")
def test_returns_source_result():
    r = run(default_dart())
    assert isinstance(r, SourceResult)
    assert isinstance(r.data, DisclosureList)


@pytest.mark.spec("출력: source='DART OpenAPI (list)', collected_at, status, error")
def test_output_meta_fields():
    r = run(default_dart())
    assert r.source == "DART OpenAPI (list)"
    assert isinstance(r.collected_at, datetime) and r.collected_at.tzinfo is not None
    assert r.status == "success"
    assert r.error is None


@pytest.mark.spec("as_of 기본값: 오늘(KST)")
def test_as_of_defaults_to_today():
    fake = default_dart()
    collect_disclosures(SAMSUNG, fetch=fake, cache=None, sleep=lambda s: None, save_dir=None)
    today = datetime.now(disclosure.KST).date()
    assert fake.calls[0]["end_de"] == f"{today:%Y%m%d}"


# ---------------------------------------------------------------- 수집 항목


@pytest.mark.spec("Disclosure: rcept_no·report_nm·flr_nm·remarks 원문 그대로, rcept_dt만 date 변환")
def test_disclosure_fields_raw():
    r = run(default_dart())
    d = {x.rcept_no: x for x in r.data.items}["20261113801935"]
    assert d.rcept_dt == date(2026, 11, 13)
    # 실제 DART 응답처럼 공시명 뒤 공백도 원문 그대로 둔다 (스펙: 원문 그대로)
    assert d.report_nm == "최대주주등소유주식변동신고서              "
    assert d.flr_nm == "삼성전자"
    assert d.remarks == "유"
    # 빈 비고("")도 None 이 아니라 빈 문자열로 유지
    assert {x.rcept_no: x for x in r.data.items}["20261113001527"].remarks == ""


@pytest.mark.spec("Disclosure: rcept_no·report_nm·flr_nm·remarks 원문 그대로, rcept_dt만 date 변환")
def test_report_nm_prefix_kept():
    nm = "[기재정정]분기보고서 (2026.09)"
    fake = default_dart({(None, 1): page([row("20261114000200", nm=nm, rm="유정")])})
    r = run(fake)
    assert r.data.items[0].report_nm == nm


@pytest.mark.spec("url: rcept_no로 DART 원문 링크 생성")
def test_url_from_rcept_no():
    r = run(default_dart())
    for d in r.data.items:
        assert d.url == f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={d.rcept_no}"


@pytest.mark.spec("DisclosureList: bgn_de·end_de·total_count·items")
def test_disclosure_list_fields():
    r = run(default_dart())
    assert r.data.bgn_de == date(2026, 8, 19)
    assert r.data.end_de == date(2026, 11, 16)
    assert r.data.total_count == 4
    assert len(r.data.items) == 4


@pytest.mark.spec("is_correction: rm에 '정' 포함")
def test_is_correction():
    fake = default_dart(
        {(None, 1): page([row("20261114000200", rm="유정"), row("20261113000100", rm="유")])}
    )
    r = run(fake)
    by_no = {d.rcept_no: d for d in r.data.items}
    assert by_no["20261114000200"].is_correction is True
    assert by_no["20261113000100"].is_correction is False


# ---------------------------------------------------------------- 데이터 원천


@pytest.mark.spec(
    "공통 파라미터: corp_code·bgn_de·end_de·last_reprt_at=Y·sort=date·sort_mth=desc·page_count=100"
)
def test_common_params():
    fake = default_dart()
    run(fake)
    for p in fake.calls:
        assert p["crtfc_key"] == FAKE_KEY
        assert p["corp_code"] == "00126380"
        assert p["last_reprt_at"] == "Y"
        assert p["sort"] == "date" and p["sort_mth"] == "desc"
        assert p["page_count"] == 100


@pytest.mark.spec("유형 조회 A·B·D로 category 판정, 어디에도 없으면 기타")
def test_category_by_type_queries():
    fake = default_dart({("B", 1): page([R4])})
    r = run(fake)
    by_no = {d.rcept_no: d.category for d in r.data.items}
    assert by_no == {
        "20261114000100": "정기공시",
        "20261113801935": "지분공시",
        "20261113001527": "지분공시",
        "20261020000050": "주요사항보고",
    }
    assert sorted(p.get("pblntf_ty") or "" for p in fake.calls) == ["", "A", "B", "D"]


@pytest.mark.spec("유형 조회 A·B·D로 category 판정, 어디에도 없으면 기타")
def test_category_default_etc():
    r = run(default_dart())  # R4 는 A·B·D 어디에도 없음
    assert {d.rcept_no: d.category for d in r.data.items}["20261020000050"] == "기타"


# ---------------------------------------------------------------- 처리 규칙


@pytest.mark.spec("조회 기간: end_de=as_of, bgn_de=as_of-89일 (양 끝 포함 90일)")
def test_query_period():
    fake = default_dart()
    run(fake, as_of=date(2026, 11, 16))
    assert fake.calls[0]["bgn_de"] == "20260819"
    assert fake.calls[0]["end_de"] == "20261116"
    assert (date(2026, 11, 16) - date(2026, 8, 19)).days + 1 == 90


@pytest.mark.spec("corp_code 없으면 호출 없이 error")
def test_no_corp_code():
    fake = default_dart()
    r = run(fake, company=CompanyId(ticker="005930"))
    assert r.status == "error"
    assert fake.calls == []


@pytest.mark.spec("페이지: total_page만큼 받기, 상한 10")
@pytest.mark.spec("합친 뒤 rcept_no 중복 제거")
def test_two_pages_merged_and_deduped():
    # 2페이지 첫 줄에 1페이지 마지막 공시가 다시 나옴 (새 공시가 끼어 밀린 상황)
    fake = default_dart(
        {
            (None, 1): page([R1, R2], total_count=4, total_page=2),
            (None, 2): page([R2, R3, R4], total_count=4, total_page=2, page_no=2),
        }
    )
    r = run(fake)
    assert r.status == "success", r.error
    assert [d.rcept_no for d in r.data.items].count("20261113801935") == 1
    assert len(r.data.items) == 4


@pytest.mark.spec("페이지: total_page만큼 받기, 상한 30")
def test_page_limit_30():
    pages = {
        (None, n): page([row(f"2026111400{n:04d}")], total_count=32, total_page=32, page_no=n)
        for n in range(1, 33)
    }
    fake = default_dart(pages)
    r = run(fake)
    main_pages = [p["page_no"] for p in fake.calls if "pblntf_ty" not in p]
    assert main_pages == list(range(1, 31))  # 31·32 페이지는 받지 않음
    assert r.status == "error"  # 30건 ≠ total_count 32


def paged(ty, rows):
    """rows 를 100건씩 나눈 DART 응답들."""
    n = -(-len(rows) // 100)
    return {(ty, i + 1): page(rows[i * 100 : (i + 1) * 100], len(rows), n, i + 1) for i in range(n)}


@pytest.mark.spec("1,000건 초과 ~ 3,000건은 전부 받는다 (유형 조회도)")
@pytest.mark.parametrize("total", [1001, 1831, 3000])
def test_large_list_collected(total):
    rows = [row(f"20261114{i:06d}") for i in range(total)]
    r = run(default_dart({**paged(None, rows), **paged("D", rows), ("A", 1): NO_DATA}))
    assert r.status == "success", r.error
    assert len(r.data.items) == r.data.total_count == total
    assert {d.category for d in r.data.items} == {"지분공시"}  # 유형 조회도 끝까지 받았다


@pytest.mark.spec("3,000건 초과 → error + 상한 초과 안내 ('다시 실행' 아님)")
def test_over_limit_message():
    rows = [row(f"20261114{i:06d}") for i in range(3001)]
    r = run(default_dart(paged(None, rows)))
    assert r.status == "error" and r.data is None
    assert "상한 3,000건 초과" in r.error and "3,001" in r.error
    assert "다시 실행" not in r.error


@pytest.mark.spec("합친 건수 ≠ total_count → error")
def test_count_mismatch_error():
    fake = default_dart({(None, 1): page([R1, R2], total_count=3)})
    r = run(fake)
    assert r.status == "error"
    assert "total_count" in r.error


@pytest.mark.spec("정렬: rcept_dt 내림차순, 같은 날 rcept_no 내림차순")
def test_sort_order():
    fake = default_dart({(None, 1): page([R4, R3, R1, R2])})
    r = run(fake)
    assert [d.rcept_no for d in r.data.items] == [
        "20261114000100",
        "20261113801935",
        "20261113001527",
        "20261020000050",
    ]


@pytest.mark.spec("전체 013 → empty + 빈 목록")
def test_all_no_data_empty():
    fake = default_dart({(None, 1): NO_DATA})
    r = run(fake)
    assert r.status == "empty"
    assert r.data.items == [] and r.data.total_count == 0
    assert r.data.bgn_de < r.data.end_de
    assert len(fake.calls) == 1  # 유형 조회까지 가지 않는다


@pytest.mark.spec("유형 013 → 그 유형 0건으로 진행")
def test_type_no_data_continues():
    r = run(default_dart())  # B 는 013
    assert r.status == "success"
    assert r.error is None
    assert "주요사항보고" not in {d.category for d in r.data.items}


@pytest.mark.spec("키 오류(010·011·012·901) → 재시도 없이 error")
@pytest.mark.parametrize("code", ["010", "011", "012", "901"])
def test_key_error_no_retry(code):
    waits = []
    fake = default_dart({(None, 1): {"status": code, "message": "키 오류"}})
    r = run(fake, sleep=waits.append)
    assert r.status == "error"
    assert len(fake.calls) == 1
    assert waits == []
    assert FAKE_KEY not in r.error


@pytest.mark.spec("키·URL 미노출 (*** 마스킹)")
def test_key_masked_in_error_and_log(caplog):
    # requests 오류 메시지에는 키가 든 URL 이 그대로 들어간다 → 그 상황을 흉내 낸다
    leak = ConnectionError(f"Max retries: /api/list.json?crtfc_key={FAKE_KEY}&corp_code=00126380")
    fake = default_dart({(None, 1): leak})
    with caplog.at_level(logging.WARNING):
        r = run(fake)
    assert r.status == "error"
    assert FAKE_KEY not in r.error
    assert "***" in r.error
    assert FAKE_KEY not in caplog.text


@pytest.mark.spec("키·URL 미노출 (*** 마스킹)")
def test_fetch_page_uses_params_not_url(monkeypatch):
    """실제 fetch_page: 키를 URL 문자열에 직접 붙이지 않고 params 로 넘긴다."""
    seen = {}

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return NO_DATA

    def fake_get(url, params, timeout):
        seen.update(url=url, params=params)
        return Resp()

    import requests

    monkeypatch.setattr(requests, "get", fake_get)
    assert disclosure.fetch_page({"crtfc_key": FAKE_KEY, "page_no": 1}) == NO_DATA
    assert seen["url"] == "https://opendart.fss.or.kr/api/list.json"
    assert FAKE_KEY not in seen["url"]


@pytest.mark.spec("캐시: (corp_code, end_de) 두 번째 호출 DART 0회")
def test_cache_second_call_no_fetch():
    cache = DisclosureCache()
    fake = default_dart()
    r1 = run(fake, cache=cache)
    n = len(fake.calls)
    r2 = run(fake, cache=cache)
    assert len(fake.calls) == n
    assert r2.status == "success"
    assert r2.data == r1.data


@pytest.mark.spec("캐시: (corp_code, end_de) 두 번째 호출 DART 0회")
def test_cache_key_includes_end_de():
    cache = DisclosureCache()
    fake = default_dart()
    run(fake, cache=cache, as_of=date(2026, 11, 16))
    n = len(fake.calls)
    run(fake, cache=cache, as_of=date(2026, 11, 17))  # 다른 날 → 다시 조회
    assert len(fake.calls) > n


@pytest.mark.spec("결과 저장: prac_json/{종목코드}_{YYYYMMDD}_disclosure.json, 날짜=end_de")
def test_save_json_path(tmp_path):
    r = run(default_dart(), save_dir=tmp_path)
    path = tmp_path / "005930_20261116_disclosure.json"
    assert path.exists()
    saved = SourceResult[DisclosureList].model_validate_json(path.read_text(encoding="utf-8"))
    assert saved.data == r.data


@pytest.mark.spec("결과 저장: prac_json/{종목코드}_{YYYYMMDD}_disclosure.json, 날짜=end_de")
def test_save_json_on_failure(tmp_path):
    run(default_dart({(None, 1): NO_DATA}), save_dir=tmp_path)
    saved = (tmp_path / "005930_20261116_disclosure.json").read_text(encoding="utf-8")
    assert '"status": "empty"' in saved


@pytest.mark.spec("저장 실패해도 결과 동일 (경고 로그)")
def test_save_failure_does_not_change_result(tmp_path, caplog):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")  # 파일을 폴더 자리에 둬서 저장이 실패하게 만든다
    with caplog.at_level(logging.WARNING):
        r = run(default_dart(), save_dir=blocker)
    assert r.status == "success"
    assert len(r.data.items) == 4
    assert "공시 JSON 저장 실패" in caplog.text


# ---------------------------------------------------------------- 상태 판정


@pytest.mark.spec("정상 1건 이상 → success")
def test_success_one_item():
    fake = default_dart({(None, 1): page([R4])})
    r = run(fake)
    assert r.status == "success"
    assert len(r.data.items) == 1


@pytest.mark.spec("DART_API_KEY 없음 → error (호출 없음)")
def test_no_api_key(monkeypatch):
    monkeypatch.delenv("DART_API_KEY")
    fake = default_dart()
    r = run(fake)
    assert r.status == "error"
    assert fake.calls == []


@pytest.mark.spec("요청 한도 초과 020 → error (재시도 없음)")
def test_limit_exceeded_no_retry():
    waits = []
    fake = default_dart({(None, 1): {"status": "020", "message": "요청 제한 초과"}})
    r = run(fake, sleep=waits.append)
    assert r.status == "error"
    assert len(fake.calls) == 1
    assert waits == []


@pytest.mark.spec("네트워크·800·900 → 3회 재시도(1→2→4s) 후 error")
def test_network_retry_then_error():
    waits = []
    fake = default_dart({(None, 1): ConnectionError("network down")})
    r = run(fake, sleep=waits.append)
    assert r.status == "error"
    assert waits == [1, 2, 4]
    assert len(fake.calls) == 4


@pytest.mark.spec("네트워크·800·900 → 3회 재시도(1→2→4s) 후 error")
@pytest.mark.parametrize("code", ["800", "900"])
def test_maintenance_retry_then_error(code):
    waits = []
    fake = default_dart({(None, 1): {"status": code, "message": "점검/오류"}})
    r = run(fake, sleep=waits.append)
    assert r.status == "error"
    assert waits == [1, 2, 4]


@pytest.mark.spec("네트워크·800·900 → 3회 재시도(1→2→4s) 후 error")
def test_retry_then_success():
    attempts = {"n": 0}

    def flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise ConnectionError("일시 장애")
        return page([R1, R2, R3, R4])

    waits = []
    r = run(default_dart({(None, 1): flaky}), sleep=waits.append)
    assert r.status == "success"
    assert waits == [1, 2]


@pytest.mark.spec("응답 형식 이상(필드 누락·날짜 파싱 실패) → error")
def test_missing_field_error():
    bad = row("20261114000100")
    del bad["flr_nm"]
    r = run(default_dart({(None, 1): page([bad])}))
    assert r.status == "error"


@pytest.mark.spec("응답 형식 이상(필드 누락·날짜 파싱 실패) → error")
def test_bad_date_error():
    r = run(default_dart({(None, 1): page([row("20261114000100", dt="2026-11-14")])}))
    assert r.status == "error"


@pytest.mark.spec("응답 형식 이상(필드 누락·날짜 파싱 실패) → error")
def test_missing_list_field_error():
    r = run(default_dart({(None, 1): {"status": "000", "message": "정상"}}))
    assert r.status == "error"


@pytest.mark.spec("유형 조회만 실패 → partial + 해당 유형 기타 + error 메시지")
def test_type_query_failure_partial_success(caplog):
    fake = default_dart({("D", 1): ConnectionError("network down")})
    with caplog.at_level(logging.WARNING):
        r = run(fake)
    assert r.status == "partial"
    assert r.error == "유형 분류 일부 실패: D"
    by_no = {d.rcept_no: d.category for d in r.data.items}
    assert by_no["20261113801935"] == "기타"  # D 로 판정될 공시가 기타로 남음
    assert by_no["20261114000100"] == "정기공시"  # 다른 유형은 정상 판정
    assert "공시 유형 D 조회 실패" in caplog.text


@pytest.mark.spec("예외를 던지지 않음")
def test_never_raises():
    # fetch 가 엉뚱한 타입을 돌려줘도 예외 대신 SourceResult
    r = run(lambda params: "not a dict")
    assert isinstance(r, SourceResult)
    assert r.status == "error"


# ---------------------------------------------------------------- 비기능


@pytest.mark.spec("기업당 DART 호출 4회 + 추가 페이지")
def test_call_count_four():
    fake = default_dart()
    run(fake)
    assert len(fake.calls) == 4


@pytest.mark.spec("요청과 다른 회사·기간 → error")
@pytest.mark.parametrize(
    "bad",
    [
        {"corp_code": "99999999"},
        {"corp_code": None},
        {"rcept_dt": "20200101"},
        {"rcept_dt": "20260818"},  # 시작일 하루 전
        {"rcept_dt": "20261117"},  # 종료일 다음 날
    ],
)
def test_other_company_or_period_error(bad):
    cache = DisclosureCache()
    fake = default_dart({(None, 1): page([R1, {**R3, **bad}])})
    r = run(fake, cache=cache)
    assert r.status == "error" and r.data is None
    assert cache.data == {}


@pytest.mark.spec("조회 기간 양 끝은 포함")
@pytest.mark.parametrize("day", ["20260819", "20261116"])
def test_period_edges_pass(day):
    r = run(default_dart({(None, 1): page([{**R1, "rcept_dt": day}])}))
    assert r.status == "success"


# ---------------------------------------------------------------- 깨진 행·시간 제한


BROKEN_LISTS = [["x"], [None], [R1, "x"], None, "abc", {"a": 1}]


@pytest.mark.spec("유형 조회 응답이 깨져도 목록은 살리고 그 유형만 기타 → partial")
@pytest.mark.parametrize("broken", BROKEN_LISTS)
def test_broken_type_rows_keep_list(broken):
    bad = {**page([R2]), "list": broken}
    cache = DisclosureCache()
    r = run(default_dart({("D", 1): bad}), cache=cache)
    assert r.status == "partial" and r.error == "유형 분류 일부 실패: D"
    by_no = {d.rcept_no: d.category for d in r.data.items}
    assert len(by_no) == 4
    assert by_no[R1["rcept_no"]] == "정기공시"  # 성공한 유형은 그대로
    assert by_no[R2["rcept_no"]] == "기타"
    assert cache.data == {}


@pytest.mark.spec("유형 조회 응답의 건수·쪽수가 깨져도 목록은 살린다")
@pytest.mark.parametrize("field", ["total_count", "total_page"])
def test_broken_type_meta_keep_list(field):
    r = run(default_dart({("D", 1): {**page([R2]), field: "x"}}))
    assert r.status == "partial" and len(r.data.items) == 4


@pytest.mark.spec("전체 목록이 깨지면 예외 대신 error + 형식 이상, 재시도 없음")
@pytest.mark.parametrize("broken", BROKEN_LISTS)
def test_broken_main_rows_error(broken):
    fake = default_dart({(None, 1): {**page([R1]), "list": broken}})
    r = run(fake)
    assert r.status == "error" and "형식 이상" in r.error
    assert len(fake.calls) == 1


@pytest.mark.spec("시간 제한: 요청 1번 10초")
def test_fetch_page_timeout(monkeypatch):
    seen = []

    def get(url, params, timeout):
        seen.append(timeout)
        raise requests.ReadTimeout()

    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(requests.ReadTimeout):
        disclosure.fetch_page({})
    assert seen == [10]


@pytest.mark.spec("시간 제한: 전체 목록을 받기 전 60초 초과 → error")
def test_deadline_before_list_error(clock):
    started = []

    def slow(params):
        started.append(clock.now)
        clock.now += 20  # 연결 10초 + 응답 10초
        raise requests.ReadTimeout()

    r = run(slow, sleep=clock.sleep, clock=clock)
    assert r.status == "error" and "60초" in r.error
    assert max(started) < 60 and clock.now < 80


@pytest.mark.spec("시간 제한: 목록을 받은 뒤 초과 → 남은 유형은 기타, partial")
def test_deadline_after_list_partial(clock):
    fake, started = default_dart(), []

    def slow(params):
        started.append(clock.now)
        clock.now += 35
        return fake(params)

    cache = DisclosureCache()
    r = run(slow, sleep=clock.sleep, clock=clock, cache=cache)
    assert r.status == "partial" and "60초" in r.error
    assert started == [0, 35]  # 목록 + 정기공시. 60초 뒤에는 새 요청 없음
    assert len(r.data.items) == 4
    assert {d.category for d in r.data.items} == {"정기공시", "기타"}
    assert cache.data == {}
