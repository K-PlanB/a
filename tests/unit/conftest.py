"""단위 테스트 공통 설정."""

import pytest


@pytest.fixture(autouse=True)
def fresh_krx_run():
    """KRX 인증 중단 상태는 실행 단위로 남는다 → 테스트마다 새 실행으로 시작."""
    from src.collectors import market

    market.reset_krx_run()
    yield
    market.reset_krx_run()


@pytest.fixture(autouse=True)
def no_real_report(monkeypatch):
    """단위 테스트에서 CLI 가 실제 Playwright 로 output/ 에 PDF 를 쓰지 않게 막는다.

    CLI 는 어느 경로든(--no-research 포함) 마지막에 리포트를 조립한다 (리포트조립 스펙).
    조립을 직접 검증하는 테스트는 test_report.py 가 renderer 를 주입해서 따로 본다.
    """
    from src import cli

    monkeypatch.setattr(cli, "build_report", lambda inp: "test.pdf")


class FakeClock:
    """가짜 시계: 실제로 기다리지 않고 시간만 흘린다."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()
