"""실행 조건 메모: 성적표에 "어떤 코드·모델·프롬프트로 쟀는지"를 같이 남긴다.

두 성적표를 나란히 놓았을 때 "이 둘은 비교해도 되는 점수인가?"를 파일만 보고 판단하려고 쓴다.
(프롬프트가 바뀌었는데 같은 조건인 줄 알고 비교하면 결론이 틀린다)
"""

from __future__ import annotations

import hashlib
import platform
import subprocess
from datetime import datetime

from src import editor, editor2, summary, worker, writer

# 단계 이름 → 모듈 (모델명·프롬프트를 여기서 읽는다)
STAGES = {"에디터1": editor, "에디터2": editor2, "작업자": worker, "3·4장": writer, "0장": summary}


def _git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], capture_output=True, text=True, check=True, timeout=5
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "알 수 없음"


def prompt_hash(text: str) -> str:
    """프롬프트 지문 (앞 10자리). 한 글자만 바뀌어도 달라진다."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]


def runmeta() -> dict:
    """지금 실행 환경의 지문."""
    return {
        "at": datetime.now().isoformat(timespec="seconds"),
        "commit": _git("rev-parse", "--short", "HEAD"),
        # 커밋 안 된 수정이 있으면 같은 커밋이어도 코드가 다르다
        "dirty": bool(_git("status", "--porcelain", "--", "src")),
        "python": platform.python_version(),
        "models": {name: m.MODEL for name, m in STAGES.items()},
        "prompts": {name: prompt_hash(m.SYSTEM_PROMPT) for name, m in STAGES.items()},
        "max_rounds": editor.MAX_ROUNDS,
        # 채점하는 쪽도 기록한다: 심판이 바뀌면 재는 자가 바뀐 것이라 점수를 그대로 비교할 수 없다
        "grading": grading(),
    }


def grading() -> dict:
    """채점 조건 지문: 작성 심판의 모델·프롬프트."""
    from evals.graders import writing  # 채점기는 무거운 import 라 필요할 때만

    return {
        "작성 심판 모델": writing.JUDGE_MODEL,
        "작성 심판 프롬프트": prompt_hash(writing.JUDGE_PROMPT),
    }


def comparable(a: dict | None, b: dict | None) -> list[str]:
    """두 지문에서 점수에 영향을 주는 차이 목록. 비어 있으면 같은 조건."""
    if not a or not b:
        return ["지문 없음"]
    diffs = []
    for key in ("models", "prompts"):
        for stage in STAGES:
            if a.get(key, {}).get(stage) != b.get(key, {}).get(stage):
                diffs.append(f"{stage} {'모델' if key == 'models' else '프롬프트'}")
    if a.get("max_rounds") != b.get("max_rounds"):
        diffs.append("라운드 상한")
    # 예전 성적표에는 grading 칸이 없다 → 빈 값과 비교되어 "다름"으로 나온다 (심판 기록이 없으니 맞는 경고)
    ga, gb = a.get("grading") or {}, b.get("grading") or {}
    diffs += [key for key in sorted(set(ga) | set(gb)) if ga.get(key) != gb.get(key)]
    return diffs
