"""리포트 조립 0~8장 → PDF (function_spec/리포트조립.md).

    ReportInput → 5장 차트(matplotlib, PNG base64) → Jinja2 HTML → Playwright(Chromium) PDF
    → output/{기업명}_{YYYYMMDD}.pdf

- LLM·새 계산 없음: 칸은 숫자 섹션이 정한 Cell.text, 서술은 SectionLine/SummaryLine.text 를 그대로 찍는다
- 0~8장은 언제나 순서대로 모두 있다. 비면 장을 빼지 않고 N/A + 사유
- 렌더링·저장 실패는 예외를 밖으로 던지지 않고 경고 로그 + None (리포트를 멈추지 않는 원칙)
- 스크린샷(screenshot)은 검증용. CLI 는 부르지 않는다
"""

from __future__ import annotations

import base64
import io
import logging
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from src.number_sections import FISCAL_CARDS, financial_absent, market_absent
from src.schemas import ReportContext, ReportInput, Section5

logger = logging.getLogger(__name__)

TEMPLATES = Path(__file__).parent / "templates"
OUTPUT_DIR = Path("output")
JO = 10_000  # 1조 = 1만 억원

# matplotlib 은 .ttc(Apple SD Gothic Neo)를 못 읽어 한글이 □로 깨진다 → TTF 파일을 직접 등록
KOREAN_FONT = Path("/System/Library/Fonts/Supplemental/AppleGothic.ttf")

DISCLAIMER = (
    "본 리포트는 AI가 공개 데이터를 기반으로 자동 생성한 정보 제공용 자료이며, 투자 권유가 아닙니다. "
    "데이터 오류 가능성이 있으며 투자 판단의 책임은 이용자에게 있습니다."
)

STATUS_KO = {"success": "성공", "partial": "부분 성공", "empty": "데이터 없음", "error": "실패"}

# 장 순서와 제목 (템플릿이 이 순서대로 찍는다)
TITLES = [
    "총평",
    "핵심 지표",
    "최근 실적 요약",
    "뉴스 종합",
    "투자 포인트와 리스크",
    "8분기 추이",
    "3개년 재무제표",
    "최근 주요 공시",
    "출처와 면책",
]


# ---------------------------------------------------------------------------
# N/A 사유
# ---------------------------------------------------------------------------


def narrative_na(inp: ReportInput) -> dict[str, str | None]:
    """0·3·4장이 비었을 때 보일 문구. 값이 None 이면 그 장은 정상."""
    if inp.skip_reason:
        # 리서치 루프를 건너뛰었으면 세 장 모두 같은 이유
        msg = f"N/A (리서치 루프 건너뜀 · {inp.skip_reason})"
        return {"s0": msg, "s3": msg, "s4": msg}
    if inp.sections is None and not inp.evidence:
        # 근거가 없어서 안 쓴 것 (작성 실패와 구분)
        msg = "N/A (확인된 근거 없음)"
        return {"s0": msg, "s3": msg, "s4": msg}
    if inp.sections is None:
        # 3·4장이 실패하면 0장은 아예 쓰지 않는다 (0장작성 스펙)
        return {
            "s0": "N/A (3·4장이 없어 작성하지 않음)",
            "s3": "N/A (작성 실패)",
            "s4": "N/A (작성 실패)",
        }
    return {"s0": "N/A (작성 실패)" if inp.summary is None else None, "s3": None, "s4": None}


def financial_na(ctx: ReportContext, what: str) -> str:
    """5·6장이 통째로 비었을 때 사유 (칸 하나하나의 사유는 Cell.na_reason)."""
    if ctx.financial.data is None:
        return f"N/A ({financial_absent(ctx)})"
    return f"N/A ({what} 없음)"


# ---------------------------------------------------------------------------
# 5장 차트
# ---------------------------------------------------------------------------


def bars(values: list[float | None]) -> list[tuple[int, float]]:
    """(x 위치, 값) 목록. N/A(None) 분기는 빼서 막대를 그리지 않는다 (0으로 그리면 '0원'처럼 보인다)."""
    return [(i, v) for i, v in enumerate(values) if v is not None]


def axis_unit(values: list[float | None]) -> tuple[int, str]:
    """칸의 가장 큰 절댓값이 1조(10,000억원) 이상이면 조원 축, 아니면 억원 축 → (나눌 값, 단위)."""
    big = max((abs(v) for v in values if v is not None), default=0)
    return (JO, "조원") if big >= JO else (1, "억원")


def _use_korean_font(plt, font_manager) -> None:
    if KOREAN_FONT.exists():
        font_manager.fontManager.addfont(str(KOREAN_FONT))
        plt.rcParams["font.family"] = font_manager.FontProperties(fname=str(KOREAN_FONT)).get_name()
    plt.rcParams["axes.unicode_minus"] = False  # 음수 기호가 □로 깨지지 않게


def build_chart(section5: Section5) -> str | None:
    """5장 차트 PNG(base64). 한 칸에 매출액·영업이익 막대 + 영업이익률 선(오른쪽 축). 분기가 없으면 None."""
    rows = section5.quarters
    if not rows:
        return None
    import matplotlib  # 조립 때만 필요 → 지연 import

    matplotlib.use("Agg")  # 화면 없이 그림 파일만
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    _use_korean_font(plt, font_manager)
    labels = [r.label for r in rows]
    rev = [r.revenue.value for r in rows]
    op = [r.operating_income.value for r in rows]
    margin = [r.operating_margin.value for r in rows]

    fig, ax = plt.subplots(figsize=(8.6, 3.6), dpi=200)

    # 매출액·영업이익은 같은 축을 쓰므로 둘을 합쳐 단위를 정한다 (1조 이상이면 조원)
    div, unit = axis_unit(rev + op)
    w = 0.38  # 한 분기에 막대 두 개를 나란히
    for values, shift, color, label in (
        (rev, -w / 2, "#2f5d8a", "매출액"),
        (op, w / 2, "#e39b3b", "영업이익"),
    ):
        pts = bars(values)  # N/A 분기는 막대를 비운다 (0으로 그리지 않음)
        ax.bar([x + shift for x, _ in pts], [v / div for _, v in pts], w, color=color, label=label)
    ax.set_ylabel(f"금액 ({unit})", fontsize=8)
    ax.axhline(0, color="#999", lw=0.6)  # 적자 분기는 0 아래로
    ax.set_ylim(bottom=min(0, ax.get_ylim()[0]))  # 막대 축은 0부터 (축을 자르지 않음)
    ax.set_xticks(range(len(rows)), labels)

    # 영업이익률 선: 오른쪽 축. N/A 분기는 NaN 으로 두어 선이 그 자리에서 끊긴다
    right = ax.twinx()
    right.plot(
        range(len(rows)),
        [m if m is not None else float("nan") for m in margin],
        color="#c0392b",
        marker="o",
        ms=3,
        lw=1.4,
        label="영업이익률",
    )
    right.set_ylabel("영업이익률 (%)", fontsize=8)

    for a in (ax, right):
        a.tick_params(labelsize=8)
        a.spines[["top"]].set_visible(False)
    ax.spines[["right"]].set_visible(False)

    # 범례는 차트 밖 위쪽에 한 줄로 → 첫 분기 막대를 덮지 않는다
    h1, l1 = ax.get_legend_handles_labels()
    h2, l2 = right.get_legend_handles_labels()
    ax.legend(
        h1 + h2,
        l1 + l2,
        loc="lower left",
        bbox_to_anchor=(0, 1.0),
        ncol=3,
        fontsize=8,
        frameon=False,
    )
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode()


# ---------------------------------------------------------------------------
# 8장 출처
# ---------------------------------------------------------------------------


def collection_sources(ctx: ReportContext) -> list[str]:
    """수집 출처: 시세·공시·재무 각 출처 이름·조회 시각·상태 (+ 사업보고서 접수번호)."""
    out = [
        f"{label}: {r.source} · 조회 {r.collected_at:%Y-%m-%d %H:%M} · {STATUS_KO.get(r.status, r.status)}"
        for label, r in (
            ("시세", ctx.market),
            ("공시 목록", ctx.disclosure),
            ("재무제표", ctx.financial),
        )
    ]
    if ctx.annual:
        out.append(f"6장 사업보고서: DART 접수번호 {ctx.annual.rcept_no}")
    return out


def research_sources(inp: ReportInput) -> list[dict]:
    """리서치 출처: 최종 evidence 의 출처만, 같은 출처(뉴스 URL / 공시 접수번호)는 한 번만."""
    seen: set[str] = set()
    out = []
    for ev in inp.evidence:
        s = ev.source
        key = s.url or s.rcept_no or s.title
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "type": "뉴스" if s.type == "news" else "공시",
                "title": s.title,
                "url": s.url if s.type == "news" else None,
                "date": s.published_date,
                "rcept_no": s.rcept_no,
            }
        )
    return out


# ---------------------------------------------------------------------------
# HTML · PDF
# ---------------------------------------------------------------------------


def render_html(inp: ReportInput, *, generated_at: datetime | None = None) -> str:
    """0~8장 HTML 한 장. 기사 제목·공시명의 <, & 가 HTML 로 해석되지 않게 autoescape 를 켠다."""
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=True)
    ctx = inp.context
    try:
        chart = build_chart(inp.numbers.section5)
    except Exception as e:  # noqa: BLE001 — 차트가 실패해도 PDF 는 만든다
        logger.warning("차트 생성 실패: %s", type(e).__name__)
        chart = None
    return env.get_template("report.html.j2").render(
        c=ctx.company,
        ctx=ctx,
        ns=inp.numbers,
        sections=inp.sections,
        summary=inp.summary,
        na=narrative_na(inp),
        s1_na=market_absent(ctx),
        s2_na=financial_absent(ctx),
        s5_na=financial_na(ctx, "분기 실적"),
        s6_na=financial_na(ctx, "사업보고서"),
        chart=chart,
        collection=collection_sources(ctx),
        research=research_sources(inp),
        disclaimer=DISCLAIMER,
        titles=TITLES,
        generated_at=generated_at or datetime.now(),
        narrative_basis=narrative_basis(ctx),
        fiscal_cards=FISCAL_CARDS,
    )


def narrative_basis(ctx: ReportContext) -> str | None:
    """머리말 "서술 기준": 0·3·4장이 기준으로 삼은 실적발표. 예: "2026년 3분기 실적발표 (2026-10-08)".

    리포트 범위 = 가장 최근 정기보고서 분기 + 그 분기의 실적발표 → 본문 시제도 이 날짜 기준이다.
    실적 발표일이 없거나(리서치 건너뜀) 재무 수집이 실패하면 None → 템플릿이 "N/A".
    """
    fin = ctx.financial.data
    if ctx.earnings_date is None or fin is None:
        return None
    return f"{fin.latest.bsns_year}년 {fin.latest.quarter}분기 실적발표 ({ctx.earnings_date})"


# A4 한 쪽의 본문 크기 (mm). 템플릿 @page { size: A4; margin: 14mm 13mm 16mm; } 과 맞춰야 한다
PAGE_BODY_W_MM = 210 - 13 - 13
PAGE_BODY_H_MM = 297 - 14 - 16
MM_TO_PX = 96 / 25.4  # CSS 1mm = 96/25.4 px

# 나누지 않는 덩어리(장 section, 장 안 묶음 .blk·tbody.grp)마다 높이를 재서, 한 쪽 본문보다 긴 것에만 long 을 붙인다.
# long 이 없는 덩어리는 쪽 안에서 나뉘지 않고(남은 자리에 안 들어가면 통째로 다음 쪽), long 인 것만 잘려도 된다.
# (장 안 묶음도 재는 이유: 한 쪽보다 긴 묶음이 통째로 밀리면 앞 쪽이 거의 빈 채로 남는다)
# 붙인 장 id 목록을 돌려준다 (로그·테스트용)
_MARK_LONG_JS = """
(pageH) => {
  const marked = [];
  for (const el of document.querySelectorAll('body > section, .blk, tbody.grp')) {
    if (el.getBoundingClientRect().height > pageH) {
      el.classList.add('long');
      if (el.matches('body > section')) marked.push(el.id);
    }
  }
  return marked;
}
"""


def mark_long_sections(page) -> list[str]:
    """인쇄 모드·본문 너비로 장 높이를 재서 한 쪽보다 긴 장에 long 을 붙인다. 붙인 장 id 를 돌려준다."""
    page.emulate_media(media="print")  # PDF 와 같은 인쇄용 스타일로 잰다
    return page.evaluate(_MARK_LONG_JS, PAGE_BODY_H_MM * MM_TO_PX)


def render_pdf(html: str, path: Path) -> None:
    """Playwright(Chromium 헤드리스)로 A4 PDF 저장. 실패하면 예외 (build_report 가 받는다)."""
    from playwright.sync_api import sync_playwright  # 렌더링 때만 필요 → 지연 import

    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            # 화면 너비를 A4 본문 너비로 맞춰야 잰 높이가 PDF 에서의 높이와 같다
            page = browser.new_page(
                viewport={"width": round(PAGE_BODY_W_MM * MM_TO_PX), "height": 1000}
            )
            page.set_content(html, wait_until="load")
            long_ids = mark_long_sections(page)
            if long_ids:
                logger.info("한 쪽보다 긴 장 → 잘림 허용: %s", ", ".join(long_ids))
            # 여백은 CSS @page 로 정한다 (prefer_css_page_size). 배경색(카드·표 머리)도 인쇄
            page.pdf(path=str(path), format="A4", print_background=True, prefer_css_page_size=True)
        finally:
            browser.close()


def screenshot(html: str, path: Path) -> None:
    """검증용: 같은 HTML 을 인쇄 모드로 열어 전체 페이지를 PNG 로 찍는다 (CLI 는 부르지 않음)."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 820, "height": 1100})
            page.emulate_media(media="print")  # PDF 와 같은 인쇄용 스타일
            page.set_content(html, wait_until="load")
            page.screenshot(path=str(path), full_page=True)
        finally:
            browser.close()


def report_filename(inp: ReportInput) -> str:
    """PRD 파일명 규칙: {기업명}_{YYYYMMDD}.pdf (날짜는 리포트 기준일)."""
    c = inp.context.company
    return f"{c.name or c.ticker}_{inp.context.as_of:%Y%m%d}.pdf"


def build_report(inp: ReportInput, out_dir: Path = OUTPUT_DIR, *, renderer=None) -> Path | None:
    """차트 → HTML → PDF 저장. 저장 경로를 돌려준다. 실패하면 경고 로그 + None (예외를 던지지 않음).

    renderer 는 테스트 주입용 (기본값 render_pdf).
    """
    renderer = renderer or render_pdf
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / report_filename(inp)
        renderer(render_html(inp), path)  # 같은 이름이 있으면 덮어쓴다
        return path
    except Exception as e:  # noqa: BLE001 — 어떤 실패든 리포트 파이프라인을 멈추지 않는다
        logger.warning("리포트 PDF 생성 실패: %s", type(e).__name__)
        return None
