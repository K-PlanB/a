"""DART 공용 모듈 단위 테스트 (식별·공시 수집이 함께 쓰는 재시도·키 오류·가리기)."""

import logging

import pytest

from src import resolver
from src.collectors import dart, disclosure
from src.collectors.dart import DartKeyError, DartNoRetryError, mask, retry

FAKE_KEY = "fake-dart-key-0123456789abcdef"


@pytest.mark.spec("DART 공용 모듈: 식별·공시 수집이 같은 키 오류 판정·재시도·가리기 사용")
def test_shared_by_resolver_and_disclosure():
    # 두 모듈이 같은 객체를 쓰는지 (복사본이 아니라 공용 모듈 하나)
    assert resolver.retry is dart.retry is disclosure.retry
    assert resolver._mask is dart.mask is disclosure._mask
    assert resolver.DART_KEY_ERRORS is dart.DART_KEY_ERRORS is disclosure.DART_KEY_ERRORS
    assert resolver.DartKeyError is dart.DartKeyError
    assert dart.DART_KEY_ERRORS == {"010", "011", "012", "901"}
    assert issubclass(DartKeyError, DartNoRetryError)


@pytest.mark.spec("DART 공용 모듈: 식별·공시 수집이 같은 키 오류 판정·재시도·가리기 사용")
def test_retry_waits_then_raises():
    waits, calls = [], []

    def fail():
        calls.append(1)
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        retry(fail, waits.append)
    assert waits == [1, 2, 4]
    assert len(calls) == 4


@pytest.mark.spec("DART 공용 모듈: 식별·공시 수집이 같은 키 오류 판정·재시도·가리기 사용")
def test_retry_no_retry_raises_immediately():
    waits = []

    def fail():
        raise DartKeyError("010")

    with pytest.raises(DartKeyError):
        retry(fail, waits.append, no_retry=(DartNoRetryError,))
    assert waits == []


@pytest.mark.spec("DART 공용 모듈: 식별·공시 수집이 같은 키 오류 판정·재시도·가리기 사용")
def test_retry_log_masks_key(monkeypatch, caplog):
    monkeypatch.setenv("DART_API_KEY", FAKE_KEY)
    attempts = {"n": 0}

    def flaky():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise ConnectionError(f"/api/list.json?crtfc_key={FAKE_KEY}")
        return "ok"

    with caplog.at_level(logging.WARNING):
        assert retry(flaky, lambda s: None, label="DART 조회") == "ok"
    assert "DART 조회 실패, 1s 후 재시도" in caplog.text
    assert FAKE_KEY not in caplog.text
    assert mask(f"x{FAKE_KEY}y") == "x***y"


# ---------------------------------------------------------------- 전체 제한 시간


@pytest.mark.spec("시간 제한: 넘으면 새 요청을 하지 않는다")
def test_deadline_blocks_new_attempt(clock):
    deadline, calls = dart.Deadline(60, clock), []
    clock.now = 60
    with pytest.raises(dart.CollectTimeoutError):
        dart.retry(lambda: calls.append(1), clock.sleep, deadline=deadline)
    assert calls == []


@pytest.mark.spec("시간 제한: 재시도 대기가 제한을 넘기면 기다리지 않고 중단")
def test_deadline_skips_useless_wait(clock):
    deadline, waits = dart.Deadline(60, clock), []

    def slow():
        clock.now += 59.5
        raise ConnectionError("down")

    with pytest.raises(dart.CollectTimeoutError):
        dart.retry(slow, waits.append, deadline=deadline)
    assert waits == []
