"""운영 채점기: 리포트 1부에 시간·돈이 얼마나 들었나. 목표는 PRD 의 "5분 이내".

재료: 리포트 전체 실행이 남긴 trace.jsonl(LLM 호출 기록)과 run.json(걸린 시간·라운드 수)
가격을 모르는 모델(예: claude-haiku-5-5)의 호출은 비용에 넣지 않고 따로 센다 (추측하지 않음).
"""

from __future__ import annotations

from collections import defaultdict

TARGET_SEC = 300  # PRD: 1개 입력 → 5분 이내


def grade(events: list[dict], run: dict) -> dict:
    by_stage: dict[str, dict] = defaultdict(
        lambda: {"calls": 0, "sec": 0.0, "cost": 0.0, "errors": 0}
    )
    unpriced = defaultdict(int)  # 모델 → 가격을 몰라 비용에서 뺀 호출 수
    for e in events:
        s = by_stage[e["stage"]]
        s["calls"] += 1
        s["sec"] = round(s["sec"] + e.get("sec", 0), 1)
        if not e.get("ok", True):
            s["errors"] += 1
        elif e.get("cost") is None:
            unpriced[e.get("model", "알 수 없음")] += 1
        else:
            s["cost"] = round(s["cost"] + e["cost"], 4)
    wall = run.get("wall_sec")
    return {
        "wall_sec": wall,
        "within_target": wall is not None and wall <= TARGET_SEC,
        "rounds": run.get("rounds"),
        "restarted": run.get("restarted"),
        "llm_calls": sum(s["calls"] for s in by_stage.values()),
        "llm_errors": sum(s["errors"] for s in by_stage.values()),
        "cost_known": round(sum(s["cost"] for s in by_stage.values()), 4),
        "unpriced_calls": dict(unpriced),
        "by_stage": dict(by_stage),
        "tool_cache": run.get("tool_cache"),
    }


def report(company: str, s: dict) -> list[str]:
    ok = "✓" if s["within_target"] else "✗"
    unpriced = sum(s["unpriced_calls"].values())
    lines = [
        f"운영 {company}  {s['wall_sec']}초 {ok}(목표 {TARGET_SEC}초) · 라운드 {s['rounds']}"
        f"{' · 재시작' if s['restarted'] else ''} · LLM {s['llm_calls']}번(오류 {s['llm_errors']})"
        f" · ${s['cost_known']}" + (f" + 가격 미설정 호출 {unpriced}번" if unpriced else "")
    ]
    lines += [
        f"    {stage:<8} {v['calls']:>3}번 {v['sec']:>7}초 ${v['cost']}"
        for stage, v in sorted(s["by_stage"].items(), key=lambda kv: -kv[1]["sec"])
    ]
    if s.get("tool_cache"):
        lines.append(
            f"    도구 저장본 사용 {s['tool_cache']['hits']} · 새로 호출 {s['tool_cache']['misses']}"
        )
    return lines
