"""리포트 조립 통합 테스트: 가짜 데이터(LLM·API 없음) → 실제 Playwright(Chromium) PDF + 검증용 스크린샷.

스크린샷은 reports/report_screenshot*.png 에 남겨 에이전트가 직접 열어 확인한다 (한글 · 차트 · 표 · 0~8장 순서).
Chromium 이 설치돼 있지 않으면(playwright install chromium 전) 건너뛴다.
"""

import re
from pathlib import Path

import pytest

from src.report import build_report, render_html, screenshot
from tests.unit.test_report import GEN, inp, numbers

pytestmark = pytest.mark.integration

REPORTS = Path("reports")


@pytest.fixture(autouse=True)
def need_chromium():
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            p.chromium.launch().close()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"Chromium 없음 ({type(e).__name__})")


def pages(pdf: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page[^s]", pdf))


@pytest.mark.spec("통합: 가짜 데이터 → 실제 Playwright PDF(%PDF, 1쪽 이상) + 스크린샷 확인")
def test_real_pdf_and_screenshot(tmp_path):
    path = build_report(inp(), tmp_path)
    assert path == tmp_path / "SK텔레콤_20261119.pdf"
    data = path.read_bytes()
    assert data.startswith(b"%PDF-") and pages(data) >= 1
    print(f"\nPDF {path.name}: {pages(data)}쪽, {len(data):,} bytes")

    REPORTS.mkdir(exist_ok=True)
    shot = REPORTS / "report_screenshot.png"
    screenshot(render_html(inp(), generated_at=GEN), shot)
    assert shot.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    print(f"스크린샷: {shot}")


@pytest.mark.spec("통합: 루프 건너뜀·재무 실패(0·3·4·5·6·7장 N/A)여도 PDF 생성 + 스크린샷 확인")
def test_real_pdf_all_na(tmp_path):
    na = inp(
        sections=None,
        summary=None,
        evidence=[],
        skip_reason="실적 발표일 없음",
        numbers=numbers(empty=True),
    )
    path = build_report(na, tmp_path)
    assert path is not None and path.read_bytes().startswith(b"%PDF-")
    shot = REPORTS / "report_screenshot_na.png"
    screenshot(render_html(na, generated_at=GEN), shot)
    print(f"\n스크린샷: {shot}")


@pytest.mark.spec(
    "쪽 나눔: 한 쪽보다 긴 장·묶음에만 long (잘림 허용), 나머지 장은 쪽 안에서 나누지 않음"
)
def test_mark_long_sections():
    from playwright.sync_api import sync_playwright

    from src.report import MM_TO_PX, PAGE_BODY_W_MM, mark_long_sections

    # 짧은 장 1개 + 한 쪽보다 긴 장 1개(안에 긴 묶음) + 짧은 묶음만 있는 장 1개
    rows = "".join(f"<li>항목 {i}</li>" for i in range(120))
    html = (
        "<html><body>"
        "<section id='s1'><h2>짧은 장</h2><p>내용</p></section>"
        f"<section id='s2'><h2>긴 장</h2><div class='blk' id='b1'><ul>{rows}</ul></div></section>"
        "<section id='s3'><div class='blk' id='b2'><ul><li>짧은 묶음</li></ul></div></section>"
        "</body></html>"
    )
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page(
                viewport={"width": round(PAGE_BODY_W_MM * MM_TO_PX), "height": 1000}
            )
            page.set_content(html)
            assert mark_long_sections(page) == ["s2"]  # 긴 장만
            # 긴 장 안의 긴 묶음도 long, 짧은 묶음은 그대로
            assert page.evaluate("document.getElementById('b1').classList.contains('long')")
            assert not page.evaluate("document.getElementById('b2').classList.contains('long')")
        finally:
            browser.close()
