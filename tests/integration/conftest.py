"""통합 테스트 공용: .env 에서 KRX 계정·DART 키·Anthropic·Tavily·OpenAI 키만 환경변수로 올린다 (값은 출력하지 않음)."""

import os

import pytest
from dotenv import dotenv_values


def pytest_configure(config):
    for k, v in dotenv_values(".env").items():
        if (
            k
            in (
                "KRX_ID",
                "KRX_PW",
                "DART_API_KEY",
                "ANTHROPIC_API_KEY",
                "TAVILY_API_KEY",
                "OPENAI_API_KEY",
            )
            and v
            and not os.getenv(k)
        ):
            os.environ[k] = v


@pytest.fixture
def need_krx():
    if not (os.getenv("KRX_ID") and os.getenv("KRX_PW")):
        pytest.skip("KRX_ID/KRX_PW 없음")
