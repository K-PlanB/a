"""KRX 로그인 횟수: 진짜 pykrx + 가짜 전송으로 식별 → 시세를 이어서 돌린다 (네트워크 없음).

pykrx 는 import 할 때 로그인하므로 사례마다 새 프로세스에서 잰다.
"""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

SCRIPT = textwrap.dedent(
    """
    import json, os, socket, sys
    from datetime import date

    import requests

    case, use_resolver = sys.argv[1], sys.argv[2] == "resolve"
    os.environ.update(KRX_ID="fake-id", KRX_PW="fake-pw")


    def blocked(*a, **k):
        raise RuntimeError("network blocked")


    socket.socket.connect = blocked
    seen = {"login": 0, "post": 0}
    ROW = {
        "TRD_DD": "2026/11/20", "TDD_CLSPRC": "70,000", "FLUC_TP_CD": "1",
        "CMPPREVDD_PRC": "0", "FLUC_RT": "0.00", "TDD_OPNPRC": "70,000",
        "TDD_HGPRC": "71,000", "TDD_LWPRC": "69,000", "ACC_TRDVOL": "10",
        "ACC_TRDVAL": "700,000", "MKTCAP": "400,000,000,000", "LIST_SHRS": "5,000,000",
    }
    FUND = {
        "TRD_DD": "2026/11/20", "TDD_CLSPRC": "70,000", "FLUC_TP_CD": "1",
        "CMPPREVDD_PRC": "0", "FLUC_RT": "0.00", "EPS": "5,000", "PER": "14.00",
        "FWD_EPS": "-", "FWD_PER": "-", "BPS": "50,000", "PBR": "1.40",
        "DPS": "1,000", "DVD_YLD": "1.42",
    }
    STOCK = {
        "full_code": "KR7005930003", "short_code": "005930", "codeName": "테스트",
        "marketCode": "STK", "marketName": "유가증권", "marketEngName": "KOSPI",
        "ord1": "", "ord2": "",
    }


    def reply(body, code=200):
        resp = requests.Response()
        resp.status_code, resp.encoding = code, "utf-8"
        resp._content = (body if isinstance(body, str) else json.dumps(body)).encode()
        return resp


    def route(self, method, url, **kw):
        if "MDCCOMS001D1" in url:
            seen["login"] += 1
            if case == "login_html_once" and seen["login"] == 1:
                return reply("<html>")
            return reply({"_error_code": "CD002" if case == "rejected" else "CD001"})
        if "MDCCOMS001" in url or "login.jsp" in url:
            return reply("")
        seen["post"] += 1
        bld = (kw.get("data") or kw.get("params"))["bld"]
        if case == "logout" or (case == "logout_once" and seen["post"] == 1):
            return reply("LOGOUT", 400)
        if case == "error_once" and seen["post"] == 1:
            return reply({"error": "later"})
        if "finder" in bld:
            return reply({"block1": [] if "delist" in bld else [STOCK]})
        if bld.endswith("01501"):
            return reply({"error": "not used"})
        return reply({"output": [FUND if bld.endswith("03502") else ROW]})


    requests.Session.request = route

    from src import resolver
    from src.collectors import market
    from src.collectors.dart import retry
    from src.schemas import CompanyId

    AS_OF, wait = date(2026, 11, 22), lambda s: None
    market.reset_krx_run()
    if use_resolver:
        try:
            retry(lambda: resolver.fetch_krx_tickers(AS_OF), wait, (market.KrxLoginError,))
        except Exception:
            pass
    r = market.collect_market(
        CompanyId(ticker="005930"), AS_OF, sleep=wait, cache=None, save_dir=None
    )
    print(json.dumps({**seen, "status": r.status}))
    """
)


def simulate(case, start="market"):
    done = subprocess.run(
        [sys.executable, "-c", SCRIPT, case, start],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,  # 실패하면 아래에서 stderr 와 함께 알린다
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.splitlines()[-1])


@pytest.mark.spec("로그인 거부 → 식별·시세 합쳐 로그인 1회, 조회 0회")
@pytest.mark.parametrize("start", ["market", "resolve"])
def test_rejected_logs_in_once(start):
    assert simulate("rejected", start) == {"login": 1, "post": 0, "status": "error"}


@pytest.mark.spec("LOGOUT 지속 → 식별·시세 합쳐 로그인 2회")
@pytest.mark.parametrize("start", ["market", "resolve"])
def test_logout_relogs_once(start):
    assert simulate("logout", start) == {"login": 2, "post": 2, "status": "error"}


@pytest.mark.spec("일시 오류는 재시도해서 success")
@pytest.mark.parametrize(
    "case, logins", [("ok", 1), ("logout_once", 2), ("login_html_once", 2), ("error_once", 1)]
)
def test_transient_recovers(case, logins):
    got = simulate(case)
    assert (got["login"], got["status"]) == (logins, "success")
