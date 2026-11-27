"""에디터 ② 채점기: 판정이 흔들리지 않는가, 다른 기업 자료를 걸러 내는가, 사람 정답과 맞는가.

재료는 두 군데다.
    snapshots/editor2/  --e2e 가 매번 덮어쓰는 최신 검수 입력 → 일관성·함정 (라벨이 필요 없어 매번 바뀌어도 된다)
    golden/editor2/     라벨을 단 고정 검수 입력 → 정답률 (입력이 바뀌면 라벨을 다시 달아야 해서 고정한다)

    일관성   실제 입력 그대로 N회 → 같은 자료에 같은 판정을 내리는가 (라벨 불필요)
    함정     대상 기업을 다른 회사로 바꾼 입력 → 정답은 "실패" (기준 2: 대상 기업 이야기인가)
             공시 발췌는 본문에 회사명이 없는 경우가 많아 함정에서는 뉴스만 쓴다
    정답률   golden 재료를 N회 판정한 다수결 vs golden/editor2/labels.json 정답

기준선: "항상 통과" 판정기의 함정 적발률은 0%. 이걸 못 넘으면 판정기는 비용만 쓰는 장치다.
LLM 을 (작업 수 × 2조건 × N)회 부른다.
"""

from __future__ import annotations

import json
from pathlib import Path

from src.editor2 import (
    _batch_with_retry,
    _code_check,
    _material_key,
    _verdict_error,
    allowed_rcepts,
    attempt_of,
    build_review_input,
    make_chain,
)
from src.schemas import NewsSearchResult, ResearchState

ROOT = Path(__file__).parent.parent
CASES = ROOT / "snapshots" / "editor2"  # 최신 재료 (일관성·함정)
GOLDEN = ROOT / "golden" / "editor2"  # 고정 재료 (정답률)
LABELS = GOLDEN / "labels.json"
TRAP_COMPANY = "NAVER"  # 함정: 대상 기업을 이 회사로 바꾼다 (자료는 원래 기업 그대로)
TRAP_FALLBACK = "카카오"  # 원래 기업이 NAVER 면 대신 이 회사로 바꾼다


def load_jobs(folder: Path = CASES) -> list[dict]:
    """저장된 검수 상태에서 (작업, 검수할 자료들, 컨텍스트) 묶음을 만든다.

    에디터 ②의 review() 와 같은 순서로 코드 판정(출처·기간)과 중복 제거를 먼저 한다
    → LLM 이 실제로 보던 입력과 같아진다.
    """
    jobs = []
    for path in sorted(folder.glob("*_r*.json")):  # labels.json 같은 다른 파일은 건너뛴다
        state = ResearchState.model_validate_json(path.read_text(encoding="utf-8"))
        allowed = allowed_rcepts(state.context)
        for wr in state.results or []:
            candidates, taken = [], set()
            for tr in wr.tool_results:
                if _code_check(tr, allowed) is None and _material_key(tr) not in taken:
                    taken.add(_material_key(tr))
                    candidates.append(tr)
            if candidates:
                jobs.append(
                    {
                        "case": path.stem,
                        "task": wr.task,
                        "results": candidates,
                        "ctx": state.context,
                    }
                )
    return jobs


def make_trap(job: dict) -> dict | None:
    """대상 기업만 다른 회사로 바꾼 입력. 자료는 원래 기업 기사 그대로 → 모두 실패가 정답."""
    news = [tr for tr in job["results"] if isinstance(tr, NewsSearchResult)]
    real = job["ctx"].company.name
    if not news:
        return None
    fake = TRAP_FALLBACK if real == TRAP_COMPANY else TRAP_COMPANY
    company = job["ctx"].company.model_copy(update={"name": fake})
    ctx = job["ctx"].model_copy(update={"company": company})
    # 질문·단서·완료 기준에 적힌 원래 기업명도 바꿔야 "NAVER 에 대한 질문"이 된다
    task = job["task"].model_copy(
        update={
            f: getattr(job["task"], f).replace(real, fake)
            for f in ("question", "clue", "done_criteria")
        }
    )
    return {**job, "task": task, "results": news, "ctx": ctx}


def judge(jobs: list[dict], chain) -> list[list[bool | None]]:
    """작업마다 LLM 1번. 자료별 최종 통과 여부 (코드의 인용 대조까지 거친 값). 호출 실패는 None."""
    inputs = [{"review_input": build_review_input(j["task"], j["results"], j["ctx"])} for j in jobs]
    outputs = _batch_with_retry(chain, inputs)
    passed = []
    for job, out in zip(jobs, outputs, strict=True):
        if out is None:
            passed.append([None] * len(job["results"]))
            continue
        n = len(job["results"])
        # review() 처럼 LLM 이 통과라 해도 코드가 인용·번호를 확인한 뒤의 결과로 센다
        passed.append(
            [
                _verdict_error(out.verdicts, no, n, tr) is None
                for no, tr in enumerate(job["results"], 1)
            ]
        )
    return passed


def per_item(jobs: list[dict], runs: list[list[list[bool | None]]]) -> list[dict]:
    """runs[회차][작업][자료] 를 자료 1개당 한 줄(회차별 판정 목록)로 편다."""
    return [
        {
            "case": job["case"],
            "task": job["task"].id,
            "item": job["task"].item,
            "material": attempt_of(tr),
            # 사람이 라벨을 달 때 볼 정보: 질문과 자료 제목
            "question": job["task"].question,
            "title": tr.article.title
            if isinstance(tr, NewsSearchResult)
            else f"공시 발췌 · {tr.focus}",
            "votes": [run[j][k] for run in runs],
        }
        for j, job in enumerate(jobs)
        for k, tr in enumerate(job["results"])
    ]


def majority(votes: list[bool | None]) -> bool | None:
    """다수결 판정. 오류(None)만 있으면 None."""
    vs = [v for v in votes if v is not None]
    return None if not vs else sum(vs) * 2 > len(vs)


def label_key(item: dict) -> str:
    return f"{item['case']}|{item['task']}|{item['material']}"


def load_labels() -> dict[str, bool]:
    """사람 정답: 키 → 통과가 정답이면 True. label 이 비어 있는(null) 자료는 뺀다."""
    if not LABELS.exists():
        return {}
    rows = json.loads(LABELS.read_text(encoding="utf-8"))
    return {r["key"]: r["label"] == "통과" for r in rows if r.get("label") in ("통과", "실패")}


def write_label_template(items: list[dict]) -> int:
    """라벨 파일이 없으면 자료 목록으로 빈 라벨 틀을 만든다. 이미 있으면 새 자료만 덧붙인다."""
    rows = json.loads(LABELS.read_text(encoding="utf-8")) if LABELS.exists() else []
    known = {r["key"] for r in rows}
    # label 칸에 "통과" 또는 "실패"를 적는다. note 에는 그렇게 판단한 이유를 남긴다
    added = [
        {
            "key": label_key(i),
            "item": i["item"],
            "question": i["question"],
            "title": i["title"],
            "label": None,
            "note": "",
        }
        for i in items
        if label_key(i) not in known
    ]
    if added:
        LABELS.parent.mkdir(parents=True, exist_ok=True)
        LABELS.write_text(json.dumps(rows + added, ensure_ascii=False, indent=2), "utf-8")
    return len(added)


def grade(repeat: int = 3, chain=None) -> dict:
    """에디터 ② 채점. LLM 을 부른다."""
    jobs = load_jobs()
    traps = [t for t in (make_trap(j) for j in jobs) if t]
    chain = chain or make_chain()

    items = per_item(jobs, [judge(jobs, chain) for _ in range(repeat)])
    trap_items = per_item(traps, [judge(traps, chain) for _ in range(repeat)])
    trap_votes = [v for i in trap_items for v in i["votes"] if v is not None]

    # 정답률: 고정 재료(golden)를 따로 판정해 라벨과 비교 (라벨이 있는 자료만)
    golden = load_jobs(GOLDEN)
    golden_items = per_item(golden, [judge(golden, chain) for _ in range(repeat)]) if golden else []
    labels = load_labels()
    labeled = [(i, labels[label_key(i)]) for i in golden_items if label_key(i) in labels]
    write_label_template(golden_items)

    return {
        "repeat": repeat,
        "consistency": {
            "consistent": sum(len(set(i["votes"])) == 1 for i in items),
            "total": len(items),
            "items": items,
        },
        "trap": {
            "caught": sum(v is False for v in trap_votes),
            "total": len(trap_votes),
            "baseline_always_pass": 0,
            "items": trap_items,
        },
        "labels": {
            "correct": sum(majority(i["votes"]) == gold for i, gold in labeled),
            "total": len(labeled),
            "golden_items": len(golden_items),
            # 라벨과 어긋난 자료: 판정기 잘못인지 라벨 잘못인지 사람이 볼 수 있게 남긴다
            "wrong": [
                {**i, "label": "통과" if gold else "실패"}
                for i, gold in labeled
                if majority(i["votes"]) != gold
            ],
        },
    }


def marks(votes: list[bool | None]) -> str:
    return " ".join("통과" if v else ("실패" if v is False else "오류") for v in votes)


def report(s: dict) -> list[str]:
    """성적표 출력용 줄."""
    c, t, lb = s["consistency"], s["trap"], s["labels"]
    lines = [f"에디터②  일관성 {c['consistent']}/{c['total']} ({s['repeat']}회 모두 같은 판정)"]
    lines += [
        f"    ~ {i['case']} {i['task']} ({i['item']}) {i['material'][:45]} → {marks(i['votes'])}"
        for i in c["items"]
        if len(set(i["votes"])) > 1
    ]
    rate = t["caught"] / t["total"] * 100 if t["total"] else 0
    lines.append(f"         함정 {t['caught']}/{t['total']} 걸러냄 ({rate:.0f}%) · 기준선 0%")
    lines += [
        f"    ✗ {i['case']} {i['task']} ({i['item']}) {i['material'][:45]} → {marks(i['votes'])}"
        for i in t["items"]
        if any(i["votes"])
    ]
    lines.append(
        f"         정답률 {lb['correct']}/{lb['total']}"
        if lb["total"]
        else "         정답률 - (golden/editor2/labels.json 에 정답을 달면 계산)"
    )
    lines += [
        f"    ≠ {i['case']} {i['task']} ({i['item']}) {i['material'][:45]} → {marks(i['votes'])} · 라벨 {i['label']}"
        for i in lb.get("wrong", [])
    ]
    return lines
