"""DART 공용 로직: 식별(resolver.py)과 공시 수집(disclosure.py)이 함께 쓴다.

- 키 오류 상태 코드 판정 (재시도 대상인지 아닌지)
- 재시도 (최초 1회 + 재시도 3회, 대기 1 → 2 → 4초)
- 제한 시간 (요청 1번·수집기 전체. 전체 제한은 시세 수집기도 쓴다)
- 비밀값 가리기 (DART 키는 URL 쿼리에 들어가므로 예외 메시지에 섞이기 쉽다)
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

# 재시도 대기 시간(초): 최초 1회 + 재시도 3회
RETRY_WAITS: tuple[float, ...] = (1, 2, 4)

# 요청 1번의 제한 시간(초). 보고서 1개가 최악이어도 10초 × 4번 + 대기 7초 = 47초
DART_TIMEOUT = 10

# 수집기 하나의 전체 제한 시간(초). 넘으면 받은 것까지만 쓴다
COLLECT_LIMIT = 60

# 재시도해도 소용없는 DART 상태 코드: 010 미등록 키, 011 사용 불가 키, 012 접근 불가 IP, 901 키 보유기간 만료
DART_KEY_ERRORS = {"010", "011", "012", "901"}

# 로그·예외에 절대 나오면 안 되는 환경변수 (식별은 KRX 확인도 같은 재시도를 쓰므로 KRX 계정도 함께 가린다)
SECRET_ENV_KEYS = ("DART_API_KEY", "KRX_ID", "KRX_PW")


class DartNoRetryError(Exception):
    """재시도해도 결과가 같은 DART 문제 (키 오류·일일 요청 한도 초과 등)."""


class DartKeyError(DartNoRetryError):
    """DART 키 문제 (키 없음·상태 코드 010/011/012/901)."""


class CollectTimeoutError(Exception):
    """수집기 전체 제한 시간 초과. pykrx 가 삼키는 예외(ValueError 등)가 아니어야 한다."""


class Deadline:
    """수집기 하나의 마감 시각. 요청을 끊지는 않고, 새 요청·재시도를 막는다."""

    def __init__(
        self, seconds: float = COLLECT_LIMIT, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.seconds, self._clock = seconds, clock
        self._end = clock() + seconds

    def remaining(self) -> float:
        return self._end - self._clock()

    def check(self) -> None:
        if self.remaining() <= 0:
            raise self.exceeded()

    def exceeded(self) -> CollectTimeoutError:
        return CollectTimeoutError(f"전체 제한 {self.seconds}초 초과")


def get_api_key() -> str | None:
    """DART 키는 환경변수에서만 읽는다."""
    return os.getenv("DART_API_KEY")


def mask(text: str) -> str:
    """문구 안의 비밀값을 *** 로 가린다 (로그·SourceResult.error·예외 메시지 보호)."""
    for key in SECRET_ENV_KEYS:
        secret = os.getenv(key)
        if secret:
            text = text.replace(secret, "***")
    return text


def retry[T](
    fn: Callable[[], T],
    sleep: Callable[[float], None],
    no_retry: tuple[type[BaseException], ...] = (),
    label: str = "조회",
    deadline: Deadline | None = None,
) -> T:
    """fn 을 최초 1회 + 재시도 3회(대기 1→2→4초) 실행한다.

    - no_retry 예외는 기다리지 않고 바로 올린다 (키 오류처럼 다시 해도 같은 결과)
    - 재시도를 다 써도 실패하면 마지막 예외를 그대로 올린다 → 상태 판정은 호출한 쪽 몫
    - deadline 을 넘겼거나 다음 대기가 넘기게 되면 더 부르지 않고 CollectTimeoutError
    - sleep 은 테스트에서 실제로 기다리지 않도록 주입받는다
    """
    for attempt in range(len(RETRY_WAITS) + 1):
        if deadline is not None:
            deadline.check()
        try:
            return fn()
        except no_retry:
            raise
        except Exception as e:
            if attempt == len(RETRY_WAITS):
                raise
            wait = RETRY_WAITS[attempt]
            if deadline is not None and deadline.remaining() <= wait:
                raise deadline.exceeded() from e  # 기다려 봐야 다시 부를 시간이 없다
            logger.warning(
                "%s 실패, %ss 후 재시도: %s", label, wait, mask(f"{type(e).__name__}: {e}")
            )
            sleep(wait)
    raise AssertionError("unreachable")
