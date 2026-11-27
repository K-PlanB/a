"""CLI 진입점.

사용법:
    .venv/bin/python -m src.cli 삼성전자                # 식별 → 수집 → 리서치 루프 → 3·4장 → 0장 → 리포트 PDF
    .venv/bin/python -m src.cli 삼성전자 --no-research  # 리서치 루프는 건너뜀 (LLM·Tavily 비용 없음, PDF 의 0·3·4장은 N/A)

기업명이 정확히 일치하는 상장사가 아니거나 PDF 를 만들지 못하면 종료 코드 1로 끝낸다.
통과하면 수집 3종(시세·공시·재무)을 병렬로 실행해 ReportContext 로 묶고,
실적 발표일(D0)이 있으면 리서치 루프(최대 3라운드)를 돌려 라운드별 작업·작업자 결과·검수 결과와
최종 근거(체크리스트 항목별)·실패 목록, 그리고 그 근거로 쓴 3·4장을 출력한다.
최종 근거가 0개면 루프를 처음부터 1회만 다시 돌리고, 그래도 0개면 0·3·4장은 N/A 가 된다.
D0 가 없어 루프를 건너뛰면 3·4장도 쓰지 않는다 (예외처리: 멈추지 않고 건너뜀만 출력).
마지막에 어느 경로든 리포트를 조립해 output/{기업명}_{YYYYMMDD}.pdf 로 저장하고 경로를 출력한다
(루프를 건너뛰었으면 0·3·4장은 N/A + 사유, function_spec/리포트조립.md).
"""

from __future__ import annotations

import sys
from collections import Counter

from dotenv import load_dotenv

from src.collect import build_report_context
from src.collectors.financial import QUARTER_LABELS
from src.editor import MAX_ROUNDS, needs_research
from src.number_sections import build_number_sections, financial_absent
from src.report import build_report
from src.research_graph import build_research_graph
from src.resolver import ResolveError, resolve_company
from src.schemas import (
    NumberSections,
    ReportContext,
    ReportInput,
    ResearchState,
    SourceResult,
    WorkerResult,
)

NO_RESEARCH = "--no-research"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    research = NO_RESEARCH not in argv
    argv = [a for a in argv if a != NO_RESEARCH]
    if not argv:
        print(f"사용법: python -m src.cli <기업명> [{NO_RESEARCH}]", file=sys.stderr)
        return 2

    load_dotenv()  # .env 의 API 키·KRX 계정을 환경변수로 (값은 출력하지 않음)
    name = " ".join(argv)  # 띄어쓰기가 있는 이름을 따옴표 없이 입력해도 받도록

    try:
        company = resolve_company(name)
    except ResolveError as e:
        print(f"거부: {e}", file=sys.stderr)
        return 1

    print(f"식별: {company.name} (종목코드 {company.ticker}, DART {company.corp_code})")

    # 시세·공시·재무를 동시에 수집하고 D0·분기 실적·3개년을 붙여 ReportContext 로 묶는다
    # (하나가 실패해도 나머지 결과는 그대로 나온다)
    ctx = build_report_context(company)
    print(_market_line(ctx.market))
    print(_disclosure_line(ctx.disclosure))
    print(_financial_line(ctx.financial))
    print(f"실적 발표일(D0): {ctx.earnings_date or '없음'}")

    # 숫자 섹션은 그래프 밖에서 한 번 만든다 → 0·3·4장 작성과 리포트 조립이 같은 값을 쓴다
    numbers = build_number_sections(ctx)
    if not research:
        print("리서치 루프: 건너뜀 (--no-research)")
        return _assemble(ReportInput(context=ctx, numbers=numbers, skip_reason="--no-research"))
    if not needs_research(ctx):  # D0 가 없으면 리서치 루프에 들어가지 않는다 (에디터1 결정 12)
        # 재무를 못 받아서 발표일을 모르는 것과, 원래 발표일이 없는 것을 구분
        reason = _skip_reason(ctx)
        print(f"리서치 루프: 건너뜀 ({reason})")
        # 루프를 건너뛰면 근거가 없으므로 3·4장 작성 LLM 도 부르지 않는다 (3·4장작성 스펙)
        print("3·4장: 리서치 루프를 건너뛰어 작성하지 않음")
        print("0장: 3·4장이 없어 작성하지 않음")
        return _assemble(ReportInput(context=ctx, numbers=numbers, skip_reason=reason))
    final = _run_research(ctx, numbers)
    # 근거가 0개면 리서치를 처음(에디터 ①)부터 딱 한 번 더 한다
    if not final.get("evidence"):
        print("근거 0개 → 리서치 다시 시작 (1회)")
        final = _run_research(ctx, numbers)
    return _assemble(
        ReportInput(
            context=ctx,
            numbers=numbers,
            sections=final.get("sections"),
            summary=final.get("summary"),
            evidence=final.get("evidence", []),
        )
    )


def _skip_reason(ctx: ReportContext) -> str:
    """실적 발표일이 없는 이유. 최신 보고서의 접수일로 찾으므로 그걸 못 받은 경우를 따로 말한다."""
    fin = ctx.financial.data
    if fin is None:
        return financial_absent(ctx)
    latest = (fin.latest.bsns_year, fin.latest.reprt_code)
    if latest in {(m.bsns_year, m.reprt_code) for m in fin.missing}:
        return "최신 보고서 조회 실패"
    return "실적 발표일 없음"


def _assemble(inp: ReportInput) -> int:
    """리포트 조립 → PDF 저장 경로 출력. 종료 코드를 돌려준다 (성공 0, 실패 1)."""
    path = build_report(inp)
    print(f"PDF: {path}" if path else "PDF: 생성 실패")
    return 0 if path else 1


def _run_research(ctx: ReportContext, numbers: NumberSections | None = None, graph=None) -> dict:
    """리서치 루프(에디터 ① → 작업자 ×N → 에디터 ② → … 최대 3라운드)를 돌리며 단계별로 출력하고 최종 상태를 돌려준다.

    실제 Sonnet·Tavily·DART·OpenAI 를 호출한다. graph 는 테스트 주입용.
    """
    print(f"리서치 루프: 실행 중 … (최대 {MAX_ROUNDS}라운드)")
    graph = graph or build_research_graph()
    final: dict = {}
    round_no = 0
    # updates: 노드가 바꾼 칸만 / values: 매 단계 전체 상태 (마지막 값이 최종 결과)
    for mode, chunk in graph.stream(
        ResearchState(context=ctx, numbers=numbers), stream_mode=["updates", "values"]
    ):
        if mode == "values":
            final = chunk
            round_no = chunk["round"]
            continue
        for node, up in chunk.items():
            if node == "editor":
                tasks = up["tasks"]
                head = f"[{round_no + 1}라운드] 에디터 ①:"
                if up["judge_failed"]:  # 실패를 "작업 없음"으로 보이게 하지 않는다
                    head += " 판단 실패(AI 호출 실패) ·"
                for why in up["shortage"]:
                    print(f"  근거 부족 - {why}")
                if up["sufficient"]:
                    print(f"{head} 근거 충분 → 종료")
                elif not tasks:
                    print(f"{head} 작업 없음 → 종료")
                else:
                    print(f"{head} 작업 {len(tasks)}개")
                    for t in tasks:
                        retry = f" (재시도: {t.retry_of})" if t.retry_of else ""
                        print(f"  [{t.id}] {t.section}장 · {t.item}{retry} · {t.question}")
            elif node == "worker":
                for r in up["results"]:
                    print(_worker_lines(r))
            elif node == "review":
                n_e = len(up["evidence"]) - len(final.get("evidence", []))
                # 재시도 성공으로 옛 실패가 빠질 수 있어 길이 차가 아니라 새로 생긴 것만 센다
                before = final.get("failed", [])
                # 재할당 대상은 사유 건수가 아니라 작업 수
                n_f = len({f.task_id for f in up["failed"] if f not in before})
                print(f"  에디터 ②: 통과 {n_e} · 탈락 {up['rejected']} · 재할당 대상 {n_f}")
                # 라운드 상한에 닿으면 그래프가 에디터 ①을 거치지 않고 바로 끝낸다
                if up["round"] >= MAX_ROUNDS:
                    print(f"라운드 상한({MAX_ROUNDS}) 도달 → 종료")

    _print_evidence(final.get("evidence", []), final.get("failed", []))
    if final.get("evidence"):
        _print_sections(final.get("sections"))
        _print_summary(final.get("summary"), final.get("sections"))
    else:  # 근거가 없어서 안 쓴 것이지 작성 실패가 아니다
        print("3·4장·0장: 확인된 근거가 없어 작성하지 않음")
    return final  # 리포트 조립이 3·4장·0장·근거를 쓴다


def _print_summary(summary, sections) -> None:
    """0장 총평 3줄. 3·4장이 없으면 쓰지 않았고, 있는데 None 이면 작성 실패."""
    if summary is None:
        print("0장: 3·4장이 없어 작성하지 않음" if sections is None else "0장: 작성 실패")
        return
    print("0장 총평")
    for name, line in (
        ("실적", summary.performance),
        ("흐름", summary.trend),
        ("쟁점", summary.issue),
    ):
        print(f"  [{name}] {line.text}")


def _print_sections(sections) -> None:
    """3·4장 작성 결과. None 이면 작성 실패 (LLM 2회 실패)."""
    if sections is None:
        print("3·4장: 작성 실패")
        return
    print("3장 뉴스 종합")
    for i, line in enumerate(sections.news_summary, start=1):
        print(f"  {i}. {line.text}")
    print("4장 투자 포인트")
    for i, line in enumerate(sections.investment_points, start=1):
        print(f"  {i}. {line.text}")
    print("4장 리스크")
    for i, line in enumerate(sections.risks, start=1):
        print(f"  {i}. {line.text}")


def _print_evidence(evidence: list, failed: list) -> None:
    print(f"최종 근거 {len(evidence)}개 · 미해결 실패 {len(failed)}건")
    for name in ("이상 신호 원인", "투자 포인트", "리스크"):
        items = [e for e in evidence if e.item == name]
        print(f"  [{name}] {len(items)}개")
        for e in items:
            where = e.source.url or e.source.rcept_no
            print(f"    - ({e.task_id}) {e.claim}")
            print(f"      출처: {e.source.title} · {where}")
    for f in failed:
        print(f"  ✗ ({f.task_id} {f.item}) {f.reason}")


def _worker_lines(r: WorkerResult) -> str:
    if r.status == "error":
        head = f"    작업자 {r.task.id}: error ({r.error}) · 도구 결과 {len(r.tool_results)}개"
    else:
        head = f"    작업자 {r.task.id}: done · 도구 결과 {len(r.tool_results)}개"
    lines = [head]
    for x in r.tool_results:
        if type(x).__name__ == "NewsSearchResult":
            title = x.article.title if x.article else "-"
            lines.append(f"      - 뉴스 [{x.status}] {x.query!r} → {title}")
        else:
            lines.append(
                f"      - 공시 [{x.status}] {x.rcept_no} focus={x.focus!r} → "
                f"{x.method or '-'} {len(x.text or '')}자"
            )
    return "\n".join(lines)


def _market_line(r: SourceResult) -> str:
    if r.data:
        return f"시세: {r.data.base_date} 기준 종가 {r.data.close:,}원 → prac_json/ 저장"
    return f"시세: {r.status} ({r.error})"


def _disclosure_line(r: SourceResult) -> str:
    if not r.data or r.status == "empty":  # 0건은 빈 목록 data 와 함께 온다
        return f"공시: {r.status} ({r.error})"
    # 종류별 건수: 많은 순 (예: 지분공시 44 · 기타 29 · 주요사항보고 2)
    counts = Counter(d.category for d in r.data.items).most_common()
    detail = " · ".join(f"{name} {n}" for name, n in counts)
    line = f"공시: 최근 90일 {len(r.data.items)}건 ({detail}) → prac_json/ 저장"
    if r.error:  # partial: 유형 분류 일부 실패
        line += f" [주의: {r.error}]"
    return line


def _financial_line(r: SourceResult) -> str:
    if not r.data:
        return f"재무: {r.status} ({r.error})"
    fd = r.data
    latest = f"{fd.latest.bsns_year} {QUARTER_LABELS[fd.latest.quarter]}"
    # 연결/별도 보고서 수 (예: 연결 8) — 둘이 섞인 회사면 둘 다 보인다
    divs = Counter("연결" if rep.fs_div == "CFS" else "별도" for rep in fd.reports)
    detail = " · ".join(f"{name} {n}" for name, n in divs.most_common())
    line = f"재무: 최신 {latest} · 보고서 {len(fd.reports)}개 ({detail}) → prac_json/ 저장"
    if r.error:  # partial: 일부 보고서 없음
        line += f" [주의: {r.error}]"
    return line


if __name__ == "__main__":
    sys.exit(main())
