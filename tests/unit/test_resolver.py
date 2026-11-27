"""식별 단위 테스트 (네트워크 없음, DART·KRX 는 전부 mock)."""

import io
import logging
import os
import time
import zipfile

import pytest

from src import cli, resolver
from src.collectors import market
from src.resolver import ResolveError, resolve_company
from src.schemas import CompanyId

FAKE_KEY = "fake-dart-key-0123456789abcdef"
FAKE_KRX_ID = "fake-krx-user-7788"
NOW = 1_800_000_000.0  # 고정된 '현재 시각' (2027-01-15 KST)

# (corp_code, corp_name, stock_code) — 실제 DART 에서 본 형태를 본뜸
BASE_ROWS = [
    ("00126380", "삼성전자", "005930"),
    ("00266961", "NAVER", "035420"),
    ("00893765", "삼성", " "),  # 이름은 있지만 비상장
    ("00126229", "삼성물산", "000830"),  # 합병 전 옛 삼성물산 (상장폐지)
    ("00149655", "삼성물산", "028260"),  # 현재 삼성물산
    ("00999001", "옛날회사", "123450"),  # 상장폐지되어 KRX 목록에 없음
    ("00999002", "쌍둥이", "111110"),  # 동명 상장사 (둘 다 KRX 에 있음)
    ("00999003", "쌍둥이", "222220"),
]
KRX_TICKERS = {"005930", "035420", "028260", "111110", "222220"}


def dart_zip(rows=BASE_ROWS, filler=1_200):
    """DART corpCode.xml zip 바이트를 만든다 (정상 목록처럼 보이도록 비상장 회사로 채움)."""
    items = list(rows) + [(f"9{i:07d}", f"채움회사{i}", " ") for i in range(filler)]
    body = "".join(
        f"<list><corp_code>{c}</corp_code><corp_name>{n}</corp_name>"
        f"<corp_eng_name>x</corp_eng_name><stock_code>{s}</stock_code>"
        f"<modify_date>20250101</modify_date></list>"
        for c, n, s in items
    )
    xml = f'<?xml version="1.0" encoding="UTF-8"?><result>{body}</result>'.encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("CORPCODE.xml", xml)
    return buf.getvalue()


DART_ZIP = dart_zip()


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("DART_API_KEY", FAKE_KEY)
    monkeypatch.setenv("KRX_ID", FAKE_KRX_ID)
    monkeypatch.setenv("KRX_PW", "fake-krx-pw")
    # CLI 가 실제 .env 를 읽어 진짜 키를 환경에 올리지 않도록 막는다
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)


class Calls:
    """download / fetch_krx 대역: 호출 횟수를 센다."""

    def __init__(self, dart=DART_ZIP, krx=KRX_TICKERS):
        self.dart, self.krx = dart, krx
        self.n_dart = self.n_krx = 0
        self.waits = []

    def download(self, key):
        self.n_dart += 1
        if isinstance(self.dart, Exception):
            raise self.dart
        return self.dart

    def fetch_krx(self, as_of):
        self.n_krx += 1
        if isinstance(self.krx, Exception):
            raise self.krx
        return set(self.krx)


def resolve(name, tmp_path, calls=None, now=NOW):
    calls = calls or Calls()
    return resolve_company(
        name,
        cache_dir=tmp_path,
        download=calls.download,
        fetch_krx=calls.fetch_krx,
        sleep=calls.waits.append,
        now=lambda: now,
    )


def age_cache(tmp_path, filename, seconds):
    """캐시 파일 수정 시각을 NOW 기준 seconds 초 전으로 바꾼다."""
    p = tmp_path / filename
    os.utime(p, (NOW - seconds, NOW - seconds))


# ---------------------------------------------------------------- 인터페이스·정상


@pytest.mark.spec("인터페이스: resolve_company(name) -> CompanyId")
def test_exact_match_returns_company_id(tmp_path):
    c = resolve("삼성전자", tmp_path)
    assert c == CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")


@pytest.mark.spec("DART corpCode.xml zip 파싱 (비상장 stock_code 공백)")
def test_parse_corp_codes():
    records = resolver.parse_corp_codes(DART_ZIP)
    by_name = {r.corp_name: r for r in records}
    assert by_name["삼성전자"] == resolver.CorpRecord("00126380", "삼성전자", "005930")
    assert by_name["삼성"].stock_code == ""  # " " → ""
    assert len(records) == len(BASE_ROWS) + 1_200


@pytest.mark.spec("입력 정규화: 앞뒤 공백만 제거, 대소문자·띄어쓰기 그대로")
def test_strip_only(tmp_path):
    assert resolve("  삼성전자 \t", tmp_path).ticker == "005930"
    assert resolve("NAVER", tmp_path).ticker == "035420"
    for name in ("naver", "삼성 전자", "Naver"):
        with pytest.raises(ResolveError, match="정확히 일치하는 기업이 없습니다"):
            resolve(name, tmp_path)


# ---------------------------------------------------------------- 거부


@pytest.mark.spec("빈 입력 → 조회 없이 거부")
@pytest.mark.parametrize("name", ["", "   ", None])
def test_empty_input(tmp_path, name):
    calls = Calls()
    with pytest.raises(ResolveError, match="기업명을 입력하세요"):
        resolve(name, tmp_path, calls)
    assert calls.n_dart == 0 and calls.n_krx == 0


@pytest.mark.spec("완전 일치만 통과, 없으면 거부")
def test_no_match(tmp_path):
    with pytest.raises(ResolveError, match="'삼성전'과 정확히 일치하는 기업이 없습니다"):
        resolve("삼성전", tmp_path)


@pytest.mark.spec("비상장 → 거부")
def test_unlisted(tmp_path):
    with pytest.raises(ResolveError, match="'삼성'은\\(는\\) 비상장 기업입니다"):
        resolve("삼성", tmp_path)


@pytest.mark.spec("KRX 현재 목록에 없음(상장폐지) → 거부")
def test_delisted(tmp_path):
    with pytest.raises(ResolveError, match="상장폐지되었거나 KOSPI·KOSDAQ 종목이 아닙니다"):
        resolve("옛날회사", tmp_path)


@pytest.mark.spec("동명 상장사 2개 이상(KRX 대조 후) → 거부")
def test_duplicate_listed(tmp_path):
    with pytest.raises(ResolveError, match="일치하는 상장사가 여러 개입니다"):
        resolve("쌍둥이", tmp_path)


@pytest.mark.spec("동명 상장사 2개 이상(KRX 대조 후) → 거부")
def test_duplicate_in_dart_resolved_by_krx(tmp_path):
    # DART 에는 삼성물산 종목코드가 2개지만, 현재 상장은 028260 하나 → 통과해야 한다
    c = resolve("삼성물산", tmp_path)
    assert (c.ticker, c.corp_code) == ("028260", "00149655")


# ---------------------------------------------------------------- DART 실패


@pytest.mark.spec("DART 키 없음/오류 → 재시도 없이 거부")
def test_missing_dart_key(tmp_path, monkeypatch):
    monkeypatch.delenv("DART_API_KEY")
    calls = Calls()
    with pytest.raises(ResolveError, match="DART API 키를 확인하세요"):
        resolve("삼성전자", tmp_path, calls)
    assert calls.n_dart == 0


@pytest.mark.spec("DART 키 없음/오류 → 재시도 없이 거부")
@pytest.mark.parametrize(
    "content",
    [
        # 실제 DART 가 잘못된 키에 돌려준 응답
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><result>'
        "<status>010</status><message>등록되지 않은 인증키입니다.</message></result>".encode(),
        dart_zip(BASE_ROWS[:1], filler=0),  # 샘플(삼성전자 1건)만 온 경우
    ],
)
def test_dart_key_error_no_retry(tmp_path, content):
    calls = Calls(dart=content)
    with pytest.raises(ResolveError, match="DART API 키를 확인하세요"):
        resolve("삼성전자", tmp_path, calls)
    assert calls.n_dart == 1
    assert calls.waits == []


@pytest.mark.spec("DART 네트워크 실패 → 3회 재시도(1→2→4s) 후 거부")
def test_dart_network_retry_then_reject(tmp_path):
    calls = Calls(dart=ConnectionError("timeout"))
    with pytest.raises(ResolveError, match="DART 기업 목록을 받지 못했습니다"):
        resolve("삼성전자", tmp_path, calls)
    assert calls.n_dart == 4
    assert calls.waits == [1, 2, 4]


@pytest.mark.spec("DART 네트워크 실패 → 3회 재시도(1→2→4s) 후 거부")
def test_dart_recovers_on_retry(tmp_path):
    calls = Calls()
    state = {"n": 0}

    def flaky(key):
        state["n"] += 1
        if state["n"] == 1:
            raise ConnectionError("timeout")
        return DART_ZIP

    calls.download = flaky
    assert resolve("삼성전자", tmp_path, calls).ticker == "005930"
    assert calls.waits == [1]


# ---------------------------------------------------------------- KRX 실패 → 경고 후 통과


@pytest.mark.spec("KRX 확인 실패 → 재시도 후 경고 + DART 기준 통과")
def test_krx_failure_falls_back(tmp_path, caplog):
    calls = Calls(krx=ConnectionError("krx down"))
    with caplog.at_level(logging.WARNING):
        c = resolve("옛날회사", tmp_path, calls)  # KRX 확인 불가 → 상장폐지여도 통과
    assert c.ticker == "123450"
    assert calls.n_krx == 4 and calls.waits == [1, 2, 4]
    assert "DART 기준" in caplog.text


@pytest.mark.spec("KRX 확인 실패 → 재시도 후 경고 + DART 기준 통과")
def test_krx_failure_duplicate_still_rejected(tmp_path):
    # KRX 대조를 못 하면 DART 동명 2개(삼성물산)를 가릴 수 없다 → 거부
    calls = Calls(krx=ConnectionError("krx down"))
    with pytest.raises(ResolveError, match="여러 개"):
        resolve("삼성물산", tmp_path, calls)


@pytest.mark.spec("KRX 확인 실패 → 재시도 후 경고 + DART 기준 통과")
def test_krx_no_credentials_skips_without_call(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("KRX_ID")
    calls = Calls()
    with caplog.at_level(logging.WARNING):
        assert resolve("삼성전자", tmp_path, calls).ticker == "005930"
    assert calls.n_krx == 0
    assert "KRX 계정 미설정" in caplog.text


# ---------------------------------------------------------------- 캐시


@pytest.mark.spec("DART 기업 목록 캐시 1일 (만료 시 재다운로드)")
def test_dart_cache_reuse_and_expiry(tmp_path):
    calls = Calls()
    resolve("삼성전자", tmp_path, calls)
    age_cache(tmp_path, "corp_code.json", 23 * 3600)  # 23시간 전 → 아직 유효
    resolve("NAVER", tmp_path, calls)
    assert calls.n_dart == 1
    age_cache(tmp_path, "corp_code.json", 25 * 3600)  # 25시간 전 → 만료
    resolve("NAVER", tmp_path, calls)
    assert calls.n_dart == 2


@pytest.mark.spec("다운로드 실패 시 만료 캐시 사용")
def test_stale_cache_used_on_failure(tmp_path, caplog):
    resolve("삼성전자", tmp_path, Calls())
    age_cache(tmp_path, "corp_code.json", 3 * 24 * 3600)
    calls = Calls(dart=ConnectionError("timeout"))
    with caplog.at_level(logging.WARNING):
        assert resolve("삼성전자", tmp_path, calls).ticker == "005930"
    assert calls.n_dart == 4
    assert "이전 캐시 사용" in caplog.text


@pytest.mark.spec("KRX 종목 목록 캐시 1일")
def test_krx_cache_reuse_and_expiry(tmp_path):
    calls = Calls()
    resolve("삼성전자", tmp_path, calls)
    resolve("NAVER", tmp_path, calls)
    assert calls.n_krx == 1
    age_cache(tmp_path, "krx_tickers.json", 25 * 3600)
    resolve("NAVER", tmp_path, calls)
    assert calls.n_krx == 2


@pytest.mark.spec("비기능: 캐시 있으면 DART·KRX 호출 0회, 2초 이내")
def test_cached_zero_calls(tmp_path):
    resolve("삼성전자", tmp_path, Calls())
    calls = Calls()
    t0 = time.perf_counter()
    resolve("삼성전자", tmp_path, calls)
    assert (calls.n_dart, calls.n_krx) == (0, 0)
    assert time.perf_counter() - t0 < 2


@pytest.mark.spec("캐시 파일이 깨졌으면 지우고 새로 받는다")
@pytest.mark.parametrize("filename", ["corp_code.json", "krx_tickers.json"])
@pytest.mark.parametrize("broken", [b'[["001', b"", b"\xff\xfe\x00"])
def test_broken_cache_refetched(tmp_path, filename, broken):
    resolve("삼성전자", tmp_path, Calls())
    (tmp_path / filename).write_bytes(broken)
    age_cache(tmp_path, filename, 60)  # 1일 이내라 원래는 그대로 읽는 파일
    calls = Calls()
    assert resolve("삼성전자", tmp_path, calls).ticker == "005930"
    assert (calls.n_dart, calls.n_krx) == ((1, 0) if filename == "corp_code.json" else (0, 1))


@pytest.mark.spec("만료 캐시가 깨졌고 다운로드도 실패하면 안내하고 거부")
def test_broken_stale_cache_rejected(tmp_path):
    resolve("삼성전자", tmp_path, Calls())
    (tmp_path / "corp_code.json").write_text("[", encoding="utf-8")
    age_cache(tmp_path, "corp_code.json", 3 * 24 * 3600)
    with pytest.raises(ResolveError, match="받지 못했습니다"):
        resolve("삼성전자", tmp_path, Calls(dart=ConnectionError("timeout")))


# ---------------------------------------------------------------- 비밀값


@pytest.mark.spec("비기능: DART 키·KRX 계정 값 로그·예외 미노출")
def test_secrets_not_exposed(tmp_path, caplog):
    # requests 예외처럼 URL(키 포함)이 메시지에 들어간 상황
    leak = ConnectionError(f"GET https://opendart.fss.or.kr/api/corpCode.xml?crtfc_key={FAKE_KEY}")
    calls = Calls(dart=leak, krx=ConnectionError(f"login {FAKE_KRX_ID}"))
    with caplog.at_level(logging.DEBUG), pytest.raises(ResolveError) as ei:
        resolve("삼성전자", tmp_path, calls)
    for text in (str(ei.value), caplog.text):
        assert FAKE_KEY not in text
        assert FAKE_KRX_ID not in text
    assert "***" in caplog.text

    # KRX 실패 경로의 로그도 확인 (DART 는 정상)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        resolve("삼성전자", tmp_path, Calls(krx=ConnectionError(f"login {FAKE_KRX_ID}")))
    assert FAKE_KRX_ID not in caplog.text


# ---------------------------------------------------------------- CLI


@pytest.mark.spec("실패 시 ResolveError → CLI가 메시지 출력 후 종료 코드 1")
def test_cli_reject_exit_1(monkeypatch, capsys):
    def reject(name):
        raise ResolveError(f"'{name}'과 정확히 일치하는 기업이 없습니다")

    monkeypatch.setattr(cli, "resolve_company", reject)
    assert cli.main(["삼성"]) == 1
    assert "거부: '삼성'과 정확히 일치하는 기업이 없습니다" in capsys.readouterr().err


@pytest.mark.spec("실패 시 ResolveError → CLI가 메시지 출력 후 종료 코드 1")
def test_cli_success_exit_0(monkeypatch, capsys):
    from src.schemas import SourceResult

    company = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
    monkeypatch.setattr(cli, "resolve_company", lambda name: company)
    empty = SourceResult(source="x", collected_at="2026-11-13T00:00:00+09:00", status="empty")
    # 수집은 실제로 하지 않는다 (네트워크·파일 저장 없이 식별 출력만 확인)
    from src.schemas import ReportContext

    monkeypatch.setattr(
        cli,
        "build_report_context",
        lambda c: ReportContext(
            company=c, as_of="2026-11-13", market=empty, disclosure=empty, financial=empty
        ),
    )
    assert cli.main(["삼성전자", "--no-research"]) == 0
    assert "식별: 삼성전자 (종목코드 005930, DART 00126380)" in capsys.readouterr().out


@pytest.mark.spec("실패 시 ResolveError → CLI가 메시지 출력 후 종료 코드 1")
def test_cli_no_args():
    assert cli.main([]) == 2


@pytest.mark.spec("KRX 인증 중단 → 재시도 없이 경고 후 통과")
def test_krx_login_rejected_no_retry(tmp_path):
    calls, waits = [], []

    def rejected(as_of):
        calls.append(as_of)
        raise market.KrxLoginError("KRX 로그인 실패")

    got = resolve_company(
        "삼성전자",
        cache_dir=tmp_path,
        download=Calls().download,
        fetch_krx=rejected,
        sleep=waits.append,
    )
    assert got.ticker == "005930"
    assert len(calls) == 1 and waits == []


@pytest.mark.spec("식별 시작 때 KRX 인증 상태 초기화")
def test_resolve_resets_krx_run(monkeypatch):
    resets = []
    monkeypatch.setattr("src.resolver.reset_krx_run", lambda: resets.append(1))
    with pytest.raises(ResolveError):
        resolve_company("")
    assert resets == [1]
