"""문제지 검사: 시험 재료(스냅샷·저장본·라벨)가 멀쩡한지 확인한다. LLM 없음, 몇 초.

채점기가 맞아도 재료가 깨져 있으면 점수가 조용히 거짓이 된다. 이런 것을 잡는다.
- 평가셋 기업의 수집 스냅샷이 없거나, 지금 코드의 스키마로 안 읽힌다 (코드가 바뀐 뒤 옛 스냅샷)
- 스냅샷 기준일이 평가셋 기준일과 다르다 (다른 날짜 데이터로 비교하게 됨)
- 에디터 ①·② 재료가 안 읽히거나, 채점에 쓸 자료가 0개다 (점수가 0/0 이 됨)
- 공시 원문 저장본이 zip 이 아니다 (오류 응답이 저장됨)
- 라벨이 지금 없는 자료를 가리킨다 (재료를 바꾼 뒤 라벨을 안 고침)

    uv run python -m evals.audit_snapshots      # 문제가 있으면 종료 코드 1
"""

from __future__ import annotations

import json
import sys
from datetime import date

from pydantic import ValidationError

from evals import audit_judge
from evals.graders import editor1, editor2
from evals.graders.writing import judge_lines
from evals.replay import TOOLS
from evals.run import DATASET, SNAPSHOTS
from src.schemas import ReportContext, ResearchState

MAX_AGE_DAYS = 120  # 기준일이 이보다 오래되면 경고 (실적 시즌이 바뀜)


def audit() -> tuple[list[str], list[str]]:
    """(문제, 경고). 문제는 점수를 믿을 수 없게 만드는 것, 경고는 알아 두면 좋은 것."""
    problems, warnings = [], []
    data = json.loads(DATASET.read_text(encoding="utf-8"))
    as_of = data.get("as_of")

    # 1) 수집 스냅샷
    for name in data["companies"]:
        path = SNAPSHOTS / f"{name}.json"
        if not path.exists():
            problems.append(f"{name}: 수집 스냅샷 없음 (evals.run 을 한 번 실행하면 생김)")
            continue
        try:
            ctx = ReportContext.model_validate_json(path.read_text(encoding="utf-8"))
        except ValidationError as e:
            problems.append(f"{name}: 지금 스키마로 안 읽힘 ({e.error_count()}곳) → --refresh 필요")
            continue
        if as_of and str(ctx.as_of) != as_of:
            problems.append(f"{name}: 스냅샷 기준일 {ctx.as_of} ≠ 평가셋 기준일 {as_of}")
        if (date.today() - ctx.as_of).days > MAX_AGE_DAYS:
            warnings.append(f"{name}: 기준일이 {MAX_AGE_DAYS}일 넘게 지남 ({ctx.as_of})")
        for src in ("market", "disclosure", "financial"):
            if getattr(ctx, src).status != "success":
                warnings.append(f"{name}: {src} 수집이 {getattr(ctx, src).status} 상태로 저장됨")

    # 2) 판정기 재료
    folders = (
        ("에디터②", editor2.CASES),
        ("에디터①", editor1.CASES),
        ("golden 에디터②", editor2.GOLDEN),
        ("golden 작성", audit_judge.GOLDEN),
    )
    for kind, folder in folders:
        for path in sorted(p for p in folder.glob("*.json") if p.name != "labels.json"):
            try:
                ResearchState.model_validate_json(path.read_text(encoding="utf-8"))
            except ValidationError as e:
                problems.append(f"{kind} {path.name}: 지금 스키마로 안 읽힘 ({e.error_count()}곳)")
    try:
        if not editor2.load_jobs():
            problems.append("에디터②: 채점할 자료가 0개")
    except ValidationError:
        pass  # 위에서 이미 문제로 적었다
    if not editor1.load_cases():
        warnings.append("에디터①: 채점 재료 없음 (--e2e 로 리포트를 만들면 생김)")

    # 3) 도구 저장본
    for path in sorted((TOOLS / "dart").glob("*.bin")):
        if path.read_bytes()[:2] != b"PK":
            problems.append(
                f"공시 원문 저장본 {path.name}: zip 이 아님 (오류 응답이 저장됨) → 지우고 다시 받기"
            )

    # 4) 라벨이 지금 있는 golden 자료를 가리키는가 (golden 을 바꾸고 라벨을 안 고치면 어긋난다)
    try:
        golden = editor2.load_jobs(editor2.GOLDEN)
        e2_keys = {
            editor2.label_key(i)
            for i in editor2.per_item(golden, [[[None] * len(j["results"]) for j in golden]])
        }
        w_keys = {
            audit_judge.label_key(c, text)
            for c, st in audit_judge.golden_states().items()
            for _, text in judge_lines(st)
        }
    except ValidationError:
        return problems, warnings  # 위에서 이미 문제로 적었다
    for kind, path, keys, answers in (
        ("에디터②", editor2.LABELS, e2_keys, ("통과", "실패")),
        ("작성", audit_judge.LABELS, w_keys, ("근거 있음", "근거 없음")),
    ):
        if not path.exists():
            warnings.append(f"{kind} 라벨 파일 없음 ({path.relative_to(path.parents[2])})")
            continue
        rows = json.loads(path.read_text(encoding="utf-8"))
        stale = [r["key"] for r in rows if r["key"] not in keys]
        if stale:
            problems.append(
                f"{kind} 라벨 {len(stale)}개가 golden 에 없는 자료를 가리킴 (예: {stale[0]})"
            )
        if missing := len(keys - {r["key"] for r in rows}):
            warnings.append(f"{kind} golden 자료 {missing}개에 라벨 칸이 없음")
        filled = sum(r.get("label") in answers for r in rows)
        if filled < len(rows):
            warnings.append(f"{kind} 라벨 {len(rows) - filled}/{len(rows)}개가 비어 있음")

    return problems, warnings


def main() -> int:
    problems, warnings = audit()
    for p in problems:
        print(f"✗ {p}")
    for w in warnings:
        print(f"! {w}")
    if not problems:
        print(f"✓ 문제 없음 (경고 {len(warnings)}개)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
