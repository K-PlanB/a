"""도구 응답 저장본: 뉴스 검색(Tavily)·공시 원문(DART) 응답을 처음 한 번 저장하고, 다음부터 그걸 돌려준다.

뉴스는 날마다 바뀐다. 저장본 없이 리포트를 다시 만들면 점수 변화가 "코드 때문인지 뉴스 때문인지" 모른다.
- 같은 요청(검색어·기간이 같은 payload, 같은 접수번호)이면 저장된 응답을 그대로 쓴다
- 처음 보는 요청이면 실제로 부르고 저장한다 (작업자 LLM 이 매번 다른 검색어를 쓸 수 있어 완전 고정은 아니다)
- API 키는 헤더·URL 에만 있고 payload 에는 없어서 저장 파일에 키가 남지 않는다

src 는 고치지 않는다. 리서치 그래프에 "저장본을 쓰는 작업자"를 끼워 넣는다.
"""

from __future__ import annotations

import hashlib
import json
from functools import partial
from pathlib import Path

from src.tools import disclosure_excerpt, news_search
from src.worker import build_worker_graph, run_worker

TOOLS = Path(__file__).parent / "snapshots" / "tools"


class ToolCache:
    """도구 응답 저장소. hits/misses 로 저장본을 얼마나 썼는지 센다."""

    def __init__(self, root: Path = TOOLS) -> None:
        self.root = root
        self.hits = 0
        self.misses = 0

    def _path(self, kind: str, key: str, ext: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        return self.root / kind / f"{digest}.{ext}"

    def json_call(self, kind: str, real, payload: dict) -> dict:
        """payload → 응답 JSON. 저장본이 있으면 그걸, 없으면 real(payload) 를 부르고 저장."""
        path = self._path(kind, json.dumps(payload, sort_keys=True, ensure_ascii=False), "json")
        if path.exists():
            self.hits += 1
            return json.loads(path.read_text(encoding="utf-8"))
        self.misses += 1
        # 실패하면 예외가 그대로 올라가 도구의 재시도 규칙을 탄다 (실패는 저장 안 함)
        resp = real(payload)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(resp, ensure_ascii=False), encoding="utf-8")
        return resp

    def fetch(self, rcept_no: str) -> bytes:
        """공시 원문 원본 바이트 (zip). 접수번호가 같으면 원문도 같다."""
        path = self.root / "dart" / f"{rcept_no}.bin"
        if path.exists():
            self.hits += 1
            return path.read_bytes()
        self.misses += 1
        data = disclosure_excerpt.fetch_document(rcept_no)
        if data[:2] == b"PK":  # zip 일 때만 저장 (오류 XML 은 다음에 다시 받아 보게)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return data

    def tools(self) -> dict:
        """작업자 도구 2개를 저장본을 쓰도록 감싼다 (작업자가 부르는 모양은 그대로)."""
        return {
            "search_news": partial(
                news_search.search_news,
                search=partial(self.json_call, "tavily_search", news_search.tavily_search),
                extract=partial(self.json_call, "tavily_extract", news_search.tavily_extract),
            ),
            "read_disclosure": partial(disclosure_excerpt.read_disclosure, fetch=self.fetch),
        }

    def worker(self, task, context):
        """리서치 그래프에 끼울 작업자: 실제 작업자 그대로, 도구만 저장본을 쓴다."""
        return run_worker(task, context, graph=build_worker_graph(tools=self.tools()))
