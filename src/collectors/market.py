"""시세 수집기 (function_spec/시세수집.md).

종목코드 → 기준일(전일) 지표 10개를 KRX(pykrx)에서 조회해 원천 값 그대로 반환한다.
- 단위 변환(억원)은 정제 단계, ROE는 계산 단계 담당 → 여기서는 하지 않는다.
- 어떤 상황에서도 예외를 밖으로 던지지 않고 SourceResult 로 상태를 알린다.
"""

from __future__ import annotations

import contextlib
import io
import logging
import math
import os
import sys
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from src.collectors.dart import CollectTimeoutError, Deadline
from src.schemas import CompanyId, MarketData, SourceResult

logger = logging.getLogger(__name__)

SOURCE = "KRX (pykrx)"
KST = ZoneInfo("Asia/Seoul")

# 조회 범위: 52주 고저가용 1년치, 시가총액·펀더멘털은 긴 연휴 대비 14일
OHLCV_DAYS = 364
SHORT_DAYS = 14

# 네트워크/로그인 실패 시 재시도 대기 시간(초): 1 → 2 → 4 (최초 1회 + 재시도 3회)
RETRY_WAITS: tuple[float, ...] = (1, 2, 4)

# KRX 요청 1번의 제한 시간(초). 넘으면 예외가 나서 위 재시도로 넘어간다
KRX_TIMEOUT = 15

# KRX 요청 종류(bld 끝부분) → 정상 응답에 꼭 있는 자료 칸 (2026-11-22 실제 응답으로 확인).
# 칸이 없으면 오류 응답이고, 칸이 있는데 비었으면 정말 자료가 없는 것이다
KRX_DATA_KEYS = {
    "finder_stkisu": "block1",  # 종목 검색
    "finder_listdelisu": "block1",  # 상장폐지 종목 검색
    "MDCSTAT01701": "output",  # 개별 종목 시세·시가총액
    "MDCSTAT03502": "output",  # 개별 종목 펀더멘털
    "MDCSTAT01501": "OutBlock_1",  # 전 종목 시세 (식별의 상장 목록)
}

# 수집 결과 JSON 저장 폴더 (프로젝트 루트 기준)
DEFAULT_SAVE_DIR = Path("prac_json")

# pykrx 가 돌려주는 3개 표 (OHLCV 1년, 시가총액 14일, 펀더멘털 14일)
Frames = tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]
Fetcher = Callable[[str, date], Frames]


class KrxLoginError(RuntimeError):
    """KRX 인증 중단 (로그인 거부·재로그인 상한). 재시도하면 계정이 잠길 수 있어 하지 않는다."""


class KrxResponseError(RuntimeError):
    """KRX 이상 응답. pykrx 가 삼키는 예외(ValueError 등)가 아니어야 재시도까지 올라온다."""


class KrxFundamentalError(KrxResponseError):
    """펀더멘털만 실패. 재시도를 다 써도 주가는 살릴 수 있게 받은 표를 함께 올린다."""

    def __init__(self, message: str, ohlcv: pd.DataFrame, cap: pd.DataFrame) -> None:
        super().__init__(message)
        self.ohlcv, self.cap = ohlcv, cap


# ---------------------------------------------------------------------------
# 인증 상태: 식별과 시세가 실행 단위로 함께 쓴다
# ---------------------------------------------------------------------------


class _KrxRun:
    """이번 실행의 KRX 로그인 기록. 두 단계가 각자 재시도해도 로그인이 불어나지 않게 한다."""

    def __init__(self) -> None:
        self.relogged = False  # LOGOUT 재로그인을 이미 썼는가 (실행당 1번)
        self.blocked: str | None = None  # 인증을 중단한 사유. 있으면 KRX 를 더 부르지 않는다
        self.deadline: Deadline | None = None  # 시세 수집 중에만 있는 마감 시각

    def block(self, reason: str) -> KrxLoginError:
        self.blocked = reason
        return KrxLoginError(reason)  # 메시지에 계정 값은 절대 넣지 않는다


_RUN = _KrxRun()


def reset_krx_run() -> None:
    """새 실행 시작 (식별이 부른다). 서버처럼 프로세스가 계속 살아 있어도 다음 실행은 새로 시도한다."""
    _RUN.__init__()


# ---------------------------------------------------------------------------
# 외부 호출 (테스트에서 mock 하기 쉽도록 얇게 분리)
# ---------------------------------------------------------------------------


def _quiet():
    """pykrx 는 로그인 시 ID 등을 print 로 찍는다 → 비밀값 노출을 막기 위해 stdout 을 버린다."""
    return contextlib.redirect_stdout(io.StringIO())


def _krx_stock():
    """pykrx 를 조용히 불러오고 로그인 세션이 살아 있는지 확인한다.

    pykrx 는 import 시점에 KRX_ID/KRX_PW 로 로그인하므로 import 자체를 stdout 차단 안에서 한다.
    """
    if _RUN.blocked:
        raise KrxLoginError(_RUN.blocked)
    if _RUN.deadline is not None:
        _RUN.deadline.check()  # import 때의 로그인도 요청이다
    first_import = "pykrx.website.comm.webio" not in sys.modules
    with _quiet():
        from pykrx import stock
        from pykrx.website.comm import webio

        # import 때 이미 거부당했으면 get_auth_session 을 부르지 않는다 (부르면 또 로그인한다)
        if first_import and webio._session is None:
            raise _RUN.block("KRX 로그인 실패")
        # pykrx 는 요청마다 이 함수로 세션을 얻는다 → 조회 도중 새로 만든 세션에도 같은 규칙이 걸린다
        webio.get_session = _krx_session
        _krx_session()
    return stock


def _krx_session():
    """로그인된 세션에 제한 시간과 응답 검사를 붙여 돌려준다."""
    if _RUN.blocked:
        raise KrxLoginError(_RUN.blocked)
    if _RUN.deadline is not None:
        _RUN.deadline.check()  # pykrx 는 요청마다 여기를 지난다 → 한 시도 안에서도 끊긴다
    from pykrx.website.comm import auth

    try:
        session = auth.get_auth_session()  # 만료됐으면 여기서 재로그인 시도
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        # 거부가 아니라 로그인 응답이 깨진 것 → 재시도. 그대로 두면 pykrx 가 빈 표로 삼킨다
        raise KrxResponseError(f"KRX 로그인 응답 이상: {type(e).__name__}") from None
    if session is None:
        raise _RUN.block("KRX 로그인 실패")

    # pykrx 는 조회에 제한 시간이 없어 KRX 가 답하지 않으면 영원히 기다린다 → 세션에 기본값을 넣는다
    http = session.session
    send = partial(type(http).request, http, timeout=KRX_TIMEOUT)

    def request(*args, **kwargs):
        resp = send(*args, **kwargs)
        query = kwargs.get("data") or kwargs.get("params") or {}
        _check_response(resp, query.get("bld", ""))  # pykrx 가 오류를 빈 표로 바꾸기 전에 검사한다
        return resp

    http.request = request
    return session


def _check_response(resp, bld: str) -> None:
    """KRX 응답이 정상이 아니면 예외 → 재시도. 메시지에 본문·URL 은 넣지 않는다."""
    if resp.content.strip() == b"LOGOUT":
        _on_logout()
    if resp.status_code >= 400:
        raise KrxResponseError(f"KRX HTTP {resp.status_code}")
    try:
        body = resp.json()
    except ValueError:
        raise KrxResponseError("KRX 응답이 JSON 아님") from None
    key = KRX_DATA_KEYS.get(bld.rsplit("/", 1)[-1])
    if key and not (isinstance(body, dict) and isinstance(body.get(key), list)):
        raise KrxResponseError(f"KRX 응답에 {key} 칸 없음")


def _on_logout() -> None:
    """LOGOUT: 세션을 버리고 재로그인은 실행당 1번만. 또 LOGOUT 이면 인증 중단."""
    from pykrx.website.comm import auth

    auth.set_auth_session(None)  # pykrx 는 만료를 모르므로 세션을 버려야 다음 시도 때 재로그인한다
    if _RUN.relogged:
        raise _RUN.block("KRX 재로그인 후에도 LOGOUT")
    _RUN.relogged = True
    raise KrxResponseError("KRX 세션 만료 (LOGOUT)")


def fetch_frames(ticker: str, end: date) -> Frames:
    """KRX 에 정확히 3번 호출한다 (비기능 요구: 종목당 KRX 호출 3회)."""
    stock = _krx_stock()
    end_s = end.strftime("%Y%m%d")
    start_1y = (end - timedelta(days=OHLCV_DAYS)).strftime("%Y%m%d")
    start_short = (end - timedelta(days=SHORT_DAYS)).strftime("%Y%m%d")
    with _quiet():
        # 원주가(adjusted=False): 수정주가는 KRX 공식 화면 값과 어긋나기 때문
        ohlcv = stock.get_market_ohlcv(start_1y, end_s, ticker, adjusted=False)
        cap = stock.get_market_cap(start_short, end_s, ticker)
        try:
            fund = stock.get_market_fundamental(start_short, end_s, ticker)
        except (KrxResponseError, CollectTimeoutError, requests.Timeout) as e:
            raise KrxFundamentalError(str(e), ohlcv, cap) from e
    return ohlcv, cap, fund


# ---------------------------------------------------------------------------
# 캐시: 키 = (ticker, base_date)
# ---------------------------------------------------------------------------


class MarketCache:
    """같은 종목·같은 기준일은 KRX 를 다시 부르지 않는다 (과도한 호출 시 차단 방지).

    기준일(base_date)은 조회해 봐야 알 수 있으므로,
    (ticker, 조회 종료일) → base_date 매핑을 따로 기억해 두 번째부터는 호출 없이 찾는다.
    """

    def __init__(self) -> None:
        self.data: dict[tuple[str, date], MarketData] = {}
        self._end_to_base: dict[tuple[str, date], date] = {}

    def get(self, ticker: str, end: date) -> MarketData | None:
        base = self._end_to_base.get((ticker, end))
        return None if base is None else self.data.get((ticker, base))

    def put(self, ticker: str, end: date, md: MarketData) -> None:
        self.data[(ticker, md.base_date)] = md
        self._end_to_base[(ticker, end)] = md.base_date

    def clear(self) -> None:
        self.data.clear()
        self._end_to_base.clear()


_CACHE = MarketCache()


# ---------------------------------------------------------------------------
# 진입점
# ---------------------------------------------------------------------------


def collect_market(
    company: CompanyId,
    as_of: date | None = None,
    *,
    fetch: Fetcher = fetch_frames,
    sleep: Callable[[float], None] = time.sleep,
    cache: MarketCache | None = _CACHE,
    save_dir: Path | str | None = DEFAULT_SAVE_DIR,
    clock: Callable[[], float] = time.monotonic,
) -> SourceResult[MarketData]:
    """종목의 기준일(as_of 전일까지 중 마지막 거래일) 시세 지표를 수집한다.

    결과(성공·실패 모두)는 save_dir 에 JSON 으로 저장한다. save_dir=None 이면 저장 안 함.
    fetch / sleep / cache / clock 은 테스트 주입용. 운영 코드에서는 기본값을 쓴다.
    """
    ticker = company.ticker
    as_of = as_of or datetime.now(KST).date()
    # 조회 종료일 = 어제. 휴장일은 응답에 행이 없으므로 마지막 행이 곧 기준 거래일이 된다
    end = as_of - timedelta(days=1)

    _RUN.deadline = Deadline(clock=clock)
    try:
        result = _collect(ticker, end, fetch, sleep, cache, _RUN.deadline)
    finally:
        _RUN.deadline = None
    if save_dir is not None:
        save_json(result, ticker, end, Path(save_dir))
    return result


def save_json(
    result: SourceResult[MarketData], ticker: str, end: date, save_dir: Path
) -> Path | None:
    """수집 결과를 {종목코드}_{날짜}.json 으로 저장한다.

    - 날짜: 성공이면 실제 기준일(base_date), 실패면 조회 종료일(as_of-1일)
    - 저장 실패(권한·디스크 등)는 경고만 남기고 넘어간다 → 수집 결과 자체에는 영향 없음
    """
    day = result.data.base_date if result.data else end
    path = save_dir / f"{ticker}_{day:%Y%m%d}.json"
    try:
        save_dir.mkdir(parents=True, exist_ok=True)
        # model_dump_json 은 한글을 이스케이프하지 않으므로 utf-8 로 그대로 쓴다
        path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    except OSError as e:
        logger.warning("시세 JSON 저장 실패(%s): %s", path, type(e).__name__)
        return None
    return path


def _collect(
    ticker: str,
    end: date,
    fetch: Fetcher,
    sleep: Callable[[float], None],
    cache: MarketCache | None,
    deadline: Deadline,
) -> SourceResult[MarketData]:
    """실제 수집 로직 (조회 → 재시도 → 해석 → 상태 판정)."""
    if cache is not None and (hit := cache.get(ticker, end)) is not None:
        return _result("success", data=hit)

    # 계정이 아예 없으면 재시도해도 소용없고, 조회도 못 했으므로 바로 error
    if not (os.getenv("KRX_ID") and os.getenv("KRX_PW")):
        return _result("error", error="KRX 계정 미설정 (KRX_ID/KRX_PW 환경변수 필요)")

    # 1) 조회 + 재시도 ------------------------------------------------------
    frames: Frames | None = None
    price_only: KrxFundamentalError | None = None  # 마지막 시도에서 펀더멘털만 실패했으면 그 예외
    last_err = ""
    gave_up = f"재시도 {len(RETRY_WAITS)}회 소진"
    for attempt in range(len(RETRY_WAITS) + 1):
        try:
            frames = fetch(ticker, end)
            price_only = None
            break
        except KrxLoginError as e:  # 다시 해도 같고 계정만 잠긴다 → 바로 중단
            return _result("error", error=_mask(f"KRX 인증 중단: {e}"))
        except CollectTimeoutError as e:  # 앞 시도에서 받은 주가(price_only)는 그대로 쓴다
            gave_up = str(e)
            break
        except Exception as e:  # noqa: BLE001 — 네트워크·이상 응답 등은 재시도 대상
            price_only = e if isinstance(e, KrxFundamentalError) else None
            last_err = _mask(f"{type(e).__name__}: {e}")
            if attempt < len(RETRY_WAITS):
                wait = RETRY_WAITS[attempt]
                if deadline.remaining() <= wait:
                    gave_up = str(deadline.exceeded())
                    break
                logger.warning("KRX 조회 실패(%s), %ss 후 재시도: %s", ticker, wait, last_err)
                sleep(wait)
    if price_only is not None:
        frames = price_only.ohlcv, price_only.cap, None
    if frames is None:
        logger.warning("KRX 조회 중단(%s, %s): %s", ticker, gave_up, last_err)
        return _result("error", error=f"KRX 조회 실패({gave_up}): {last_err}")

    # 2) 해석 — 예상 못한 응답 형식도 예외 대신 error 로 돌려준다 -----------------
    try:
        ohlcv, cap, fund = frames
        # 주가·시가총액은 필수. 펀더멘털은 없어도 나머지를 살린다
        if any(df is None or len(df) == 0 for df in (ohlcv, cap)):
            return _result("empty", error="KRX 응답 0행 (잘못된 종목코드·거래정지 등)")

        no_fund = fund is None or len(fund) == 0
        dated = {"ohlcv": ohlcv, "cap": cap} | ({} if no_fund else {"fund": fund})
        # 행이 있는 응답끼리는 마지막 날짜가 같아야 같은 기준일 데이터다
        last_dates = {name: pd.Timestamp(df.index[-1]).date() for name, df in dated.items()}
        if len(set(last_dates.values())) != 1:
            detail = ", ".join(f"{name}={day}" for name, day in last_dates.items())
            return _result("error", error=f"기준일 불일치: {detail}")

        md = _to_market_data(ohlcv, cap, None if no_fund else fund, base_date=last_dates["ohlcv"])
    except Exception as e:  # noqa: BLE001 — 스펙: 예외를 밖으로 던지지 않는다
        return _result("error", error=_mask(f"KRX 응답 해석 실패: {type(e).__name__}: {e}"))

    if md.close <= 0 or md.market_cap <= 0:
        return _result("error", error="KRX 값 이상: 종가·시가총액이 0 이하")
    if no_fund:  # 다음 실행에서 다시 받아 보도록 캐시하지 않는다
        why = "KRX 펀더멘털 0행"
        if price_only is not None:
            why = f"KRX 펀더멘털 조회 실패({gave_up}): {last_err}"
            # 없는 것과 못 받은 것 구분
            md.na_reasons = dict.fromkeys(md.na_reasons, "KRX 조회 실패")
        return _result("partial", data=md, error=f"{why} (PER·PBR 등 지표만 N/A)")
    if cache is not None:
        cache.put(ticker, end, md)
    return _result("success", data=md)


# ---------------------------------------------------------------------------
# 내부 도우미
# ---------------------------------------------------------------------------


def _to_market_data(
    ohlcv: pd.DataFrame, cap: pd.DataFrame, fund: pd.DataFrame | None, base_date: date
) -> MarketData:
    """pykrx 표 3개 → MarketData. 값은 원천 그대로, N/A 는 사유와 함께 None."""
    last, c = ohlcv.iloc[-1], cap.iloc[-1]
    f = {} if fund is None else fund.iloc[-1]  # 표가 없으면 지표는 모두 "KRX 미제공"
    na: dict[str, str] = {}

    eps = _int(f.get("EPS"))
    bps = _int(f.get("BPS"))
    dps = _int(f.get("DPS"))
    for name, v in (("eps", eps), ("bps", bps), ("dps", dps)):
        if v is None:
            na[name] = "KRX 미제공"

    # PER: KRX 는 적자(EPS<=0)일 때 PER 을 0 으로 준다 → 0 을 그대로 쓰면 '아주 싼 주식'으로 오해됨
    # 단, 우선주 등은 BPS·EPS 가 모두 0(펀더멘털 자체가 없음) → 적자가 아니라 미제공으로 구분
    per = _float(f.get("PER"))
    if per is None or per <= 0:
        no_fundamental = per is None or eps is None or (eps == 0 and not bps)
        na["per"] = "KRX 미제공" if no_fundamental else "적자(EPS<=0)"
        per = None
    else:
        # KRX 값이 float32 라 3.130000114… 처럼 오차가 붙는다 → 소수 2자리로 반올림
        per = round(per, 2)

    # PBR: 직접 계산은 보류(스펙 결정 3) → 0/없음이면 N/A
    pbr = _float(f.get("PBR"))
    if pbr is None or pbr <= 0:
        na["pbr"] = "KRX 미제공"
        pbr = None
    else:
        pbr = round(pbr, 2)  # float32 오차 제거 (PER 과 같은 이유)

    # 배당수익률: float32 오차(0.800000011…) 제거. 무배당 0.0 은 N/A 가 아니라 실제 값이다
    div = _float(f.get("DIV"))
    if div is None:
        na["dividend_yield"] = "KRX 미제공"
    else:
        div = round(div, 2)

    # 52주 최고/최저: 거래정지일은 시가·고가·저가가 0 으로 오므로 0 은 제외하고 찾는다
    highs = ohlcv["고가"][ohlcv["고가"] > 0]
    lows = ohlcv["저가"][ohlcv["저가"] > 0]

    return MarketData(
        base_date=base_date,
        close=int(last["종가"]),
        open=int(last["시가"]),
        market_cap=int(c["시가총액"]),
        per=per,
        pbr=pbr,
        eps=eps,
        bps=bps,
        dividend_yield=div,
        dps=dps,
        high_52w=int(highs.max()),
        high_52w_date=pd.Timestamp(highs.idxmax()).date(),
        low_52w=int(lows.min()),
        low_52w_date=pd.Timestamp(lows.idxmin()).date(),
        na_reasons=na,
    )


def _float(v) -> float | None:
    """NaN/None → None, 나머지는 float."""
    if v is None:
        return None
    v = float(v)
    return None if math.isnan(v) else v


def _int(v) -> int | None:
    v = _float(v)
    return None if v is None else int(v)


def _mask(text: str) -> str:
    """에러 문구에 계정 값이 섞여 들어가도 *** 로 가린다 (로그·SourceResult.error 보호)."""
    for key in ("KRX_ID", "KRX_PW"):
        secret = os.getenv(key)
        if secret:
            text = text.replace(secret, "***")
    return text


def _result(status, data: MarketData | None = None, error: str | None = None):
    return SourceResult[MarketData](
        data=data,
        source=SOURCE,
        collected_at=datetime.now(KST),
        status=status,
        error=error,
    )
