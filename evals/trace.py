"""실행 기록기: 리포트를 만드는 동안 LLM 호출마다 단계·모델·시간·토큰·비용을 남긴다.

src 를 고치지 않는다. LangChain 의 전역 콜백 훅에 기록기를 걸어, 모든 체인 호출을 옆에서 본다.
- 어느 단계 호출인지는 시스템 프롬프트 앞부분으로 알아낸다 (모듈마다 프롬프트가 다르다)
- 병렬 호출(batch·작업자 여러 명)도 컨텍스트가 복사되어 같은 기록기로 모인다

    with recording() as rec:
        ... 리포트 생성 ...
    rec.events  # 호출 1번 = 1줄
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tracers.context import register_configure_hook

from evals.runmeta import STAGES

# 100만 토큰당 달러 (입력, 출력). 2026-09-25 공식 가격표 기준
# claude-haiku-5-5 는 가격표에 없어 비워 둔다 → 비용은 "미설정"으로 따로 센다 (추측 금지)
PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
}

# 시스템 프롬프트 앞 40자 → 단계 이름
_PREFIX = {m.SYSTEM_PROMPT[:40]: name for name, m in STAGES.items()}


def stage_of(system_text: str) -> str:
    """시스템 프롬프트로 어느 단계의 호출인지 찾는다. 모르는 프롬프트면 '기타'."""
    for prefix, name in _PREFIX.items():
        if system_text.startswith(prefix):
            return name
    return "기타"


def cost_of(model: str, input_tokens: int, output_tokens: int) -> float | None:
    """호출 1번의 비용(달러). 가격을 모르는 모델이면 None."""
    price = PRICES.get(model)
    if price is None:
        return None
    return (input_tokens * price[0] + output_tokens * price[1]) / 1_000_000


class Recorder(BaseCallbackHandler):
    """LLM 호출 시작·끝을 짝지어 한 줄씩 남긴다. 여러 스레드에서 동시에 불려도 안전하다."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self._open: dict[UUID, tuple[str, float]] = {}  # run_id → (단계, 시작 시각)
        self._lock = threading.Lock()

    def on_chat_model_start(self, serialized: dict, messages: list[list], *, run_id: UUID, **kw):
        first = messages[0][0] if messages and messages[0] else None
        system = first.content if first is not None and first.type == "system" else ""
        with self._lock:
            self._open[run_id] = (stage_of(system if isinstance(system, str) else ""), time.time())

    def on_llm_end(self, response, *, run_id: UUID, **kw: Any):
        with self._lock:
            stage, t0 = self._open.pop(run_id, ("기타", time.time()))
        msg = getattr(response.generations[0][0], "message", None) if response.generations else None
        usage = (getattr(msg, "usage_metadata", None) or {}) if msg is not None else {}
        meta = (getattr(msg, "response_metadata", None) or {}) if msg is not None else {}
        model = meta.get("model_name") or meta.get("model") or "알 수 없음"
        i, o = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
        self._add(
            {
                "stage": stage,
                "model": model,
                "sec": round(time.time() - t0, 2),
                "input_tokens": i,
                "output_tokens": o,
                "cost": cost_of(model, i, o),
                "stop": meta.get("stop_reason"),
                "ok": True,
            }
        )

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kw: Any):
        with self._lock:
            stage, t0 = self._open.pop(run_id, ("기타", time.time()))
        # 오류 메시지에는 요청 내용이 섞일 수 있어 종류만 남긴다
        self._add({"stage": stage, "sec": round(time.time() - t0, 2), "ok": False,
                   "error": type(error).__name__})  # fmt: skip

    def _add(self, event: dict) -> None:
        with self._lock:
            self.events.append(event)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "\n".join(json.dumps(e, ensure_ascii=False) for e in self.events), encoding="utf-8"
        )


_current: ContextVar[Recorder | None] = ContextVar("eval_recorder", default=None)
# 모든 LangChain 호출에 _current 에 든 기록기를 콜백으로 붙인다 (값이 None 이면 아무것도 안 붙음)
register_configure_hook(_current, inheritable=True)


@contextmanager
def recording():
    """이 블록 안의 LLM 호출을 모두 기록한다."""
    rec = Recorder()
    token = _current.set(rec)
    try:
        yield rec
    finally:
        _current.reset(token)


def load(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    return [json.loads(line) for line in text.splitlines() if line.strip()]
