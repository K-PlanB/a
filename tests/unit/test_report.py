"""리포트 조립 단위 테스트 (function_spec/리포트조립.md). Playwright·네트워크·LLM 없음."""

import logging
import re
from datetime import date, datetime
from pathlib import Path

import pytest

from src import report as report_mod
from src.report import (
    DISCLAIMER,
    TITLES,
    axis_unit,
    bars,
    build_chart,
    build_report,
    render_html,
    report_filename,
)
from src.schemas import (
    AnnualStatements,
    Cell,
    CompanyId,
    DisclosureItem,
    Evidence,
    FinancialData,
    NumberSections,
    QuarterRow,
    ReportContext,
    ReportInput,
    ReportPeriod,
    Section1,
    Section2,
    Section5,
    Section6,
    Section7,
    SectionLine,
    Sections,
    Source,
    SourceResult,
    Summary,
    SummaryLine,
)

NOW = datetime(2026, 11, 19, 15, 44)
GEN = datetime(2026, 11, 19, 16, 0)


def c(v, unit="억원", text=None, reason="값 없음"):
    if v is None:
        return Cell(value=None, unit=unit, na_reason=reason, text="N/A")
    return Cell(value=v, unit=unit, text=text or f"{v:,}")


def context(*, financial_ok=True, annual=True, d0=date(2026, 11, 4)):
    def src(name, ok=True):
        return SourceResult(
            source=name, collected_at=NOW, status="success" if ok else "error", error=None
        )

    return ReportContext(
        company=CompanyId(ticker="017670", corp_code="00159023", name="SK텔레콤"),
        as_of=date(2026, 11, 19),
        market=src("KRX (pykrx)"),
        disclosure=src("DART OpenAPI (list)"),
        financial=src("DART OpenAPI (fnlttSinglAcntAll)", financial_ok),
        earnings_date=d0,
        annual=AnnualStatements(
            years=[2023, 2024, 2025], fs_div="CFS", rcept_no="20260318000532", items={}
        )
        if annual
        else None,
    )


def context_with_fin(d0=date(2026, 11, 4)):
    """재무 data 가 있는 컨텍스트 (머리말 서술 기준용): 최신 정기보고서 = 2026년 3분기."""

    def per(y, q, code):
        return ReportPeriod(bsns_year=y, reprt_code=code, quarter=q)

    ctx = context(d0=d0)
    ctx.financial.data = FinancialData(
        latest=per(2026, 3, "11014"), quarters=[], annual=per(2025, 4, "11011"), reports=[]
    )
    return ctx


def numbers(empty=False):
    if empty:  # 재무 실패: 5·6장 비고, 7장도 공시 없음
        return NumberSections(
            section1=Section1(
                base_date=None, cards={"종가": c(None, "원", reason="시세 수집 실패")}
            ),
            section2=Section2(
                period_label=None,
                revenue=c(None, reason="재무 수집 실패"),
                operating_income=c(None, reason="재무 수집 실패"),
                net_income_owners=c(None, reason="재무 수집 실패"),
                operating_margin=c(None, "%", reason="재무 수집 실패"),
            ),
            section5=Section5(quarters=[]),
            section6=Section6(years=None, fs_label=None, income={}, balance={}, cash_flow={}),
            section7=Section7(items=[], na_reason="공시 수집 실패"),
        )
    return NumberSections(
        section1=Section1(
            base_date=date(2026, 11, 18),
            cards={"종가": c(82_600, "원", "82,600원"), "PER": c(None, "배", reason="적자 기업")},
            high_52w_date=None,
            low_52w_date=None,
        ),
        section2=Section2(
            period_label="2026년 3분기 보고서 기준",
            revenue=c(44_973, text="4.50조원"),
            operating_income=c(5_523, text="5,523억원"),
            net_income_owners=c(4_133, text="4,133억원"),
            operating_margin=c(12.28, "%", "12.28%"),
        ),
        section5=Section5(
            quarters=[
                QuarterRow(
                    label="2025.3Q",
                    revenue=c(39_781),
                    operating_income=c(None, reason="2025년 3분기 보고서 없음"),
                    operating_margin=c(None, "%"),
                ),
                QuarterRow(
                    label="2026.3Q",
                    revenue=c(44_973),
                    operating_income=c(5_523),
                    operating_margin=c(12.28, "%", "12.28"),
                ),
            ]
        ),
        section6=Section6(
            years=[2023, 2024, 2025],
            fs_label="연결",
            income={"매출액": [c(176_085), c(179_406), c(170_992)]},
            balance={"자산총계": [c(301_192), c(305_153), c(301_078)]},
            cash_flow={"영업활동현금흐름": [c(49_472), c(None, reason="값 없음"), c(39_238)]},
        ),
        section7=Section7(
            items=[
                DisclosureItem(
                    date=date(2026, 11, 16),
                    title="분기보고서 (2026.09)",
                    summary="정기공시 · SK텔레콤",
                    url="https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261116002081",
                )
            ]
        ),
    )


def sl(template, text):
    return SectionLine(template=template, text=text)


SECTIONS = Sections(
    news_summary=[sl("매출 {s2.revenue}", "매출 4.50조원")]
    + [sl(f"뉴스 {i}", f"뉴스 {i}") for i in range(2, 6)],
    investment_points=[sl(f"포인트 {i}", f"포인트 {i}") for i in range(1, 4)],
    risks=[sl(f"리스크 {i}", f"리스크 {i}") for i in range(1, 4)],
)
SUMMARY = Summary(
    performance=SummaryLine(template="영업이익 {s2.operating_income}", text="영업이익 5,523억원"),
    trend=SummaryLine(template="흐름 {s5.2026Q3.revenue}", text="흐름 문장"),
    issue=SummaryLine(template="쟁점 {s2.revenue}", text="쟁점 문장"),
)


def ev(task_id, title, url=None, rcept_no=None, kind="news"):
    return Evidence(
        task_id=task_id,
        section=3,
        item="이상 신호 원인",
        claim="c",
        quote="q",
        source=Source(
            type=kind,
            title=title,
            url=url,
            published_date=date(2026, 11, 4) if kind == "news" else None,
            rcept_no=rcept_no,
        ),
    )


EVIDENCE = [
    ev("r1-t1", "SK텔레콤 3분기 영업익 <5523억원> & 11배", url="https://news.example/a"),
    ev("r1-t2", "같은 기사 중복", url="https://news.example/a"),
    ev("r1-t3", "현금ㆍ현물배당결정", rcept_no="20261029800802", kind="disclosure"),
]


def inp(**kw):
    base = {
        "context": context(),
        "numbers": numbers(),
        "sections": SECTIONS,
        "summary": SUMMARY,
        "evidence": EVIDENCE,
    }
    return ReportInput(**{**base, **kw})


def html(**kw):
    return render_html(inp(**kw), generated_at=GEN)


def section(doc, no):
    """<section id="sN"> … </section> 한 장만 잘라낸다."""
    m = re.search(rf'<section id="s{no}"[^>]*>(.*?)</section>', doc, re.DOTALL)
    assert m, no
    return m.group(1)


# ── 장 순서 · 머리말 ──────────────────────────────────────────────────────


@pytest.mark.spec("0~8장은 언제나 순서대로 모두 있다 (비어도 빼지 않음)")
@pytest.mark.parametrize(
    "kw", [{}, {"sections": None, "summary": None, "numbers": numbers(empty=True)}]
)
def test_all_sections_in_order(kw):
    doc = html(**kw)
    pos = [doc.index(f'<section id="s{i}"') for i in range(9)]
    assert pos == sorted(pos)
    for i, title in enumerate(TITLES):
        assert f'<span class="no">{i}</span>{title}</h2>' in doc


@pytest.mark.spec("머리말: 기업명 · 종목코드 · 서술 기준 · 시세 기준일 · 생성 시각")
def test_header():
    head = html(context=context_with_fin()).split("</header>")[0]
    for s in (
        "SK텔레콤",
        "017670",
        "서술 기준 2026년 3분기 실적발표 (2026-11-04)",
        "시세 기준일 2026-11-18",  # 1장과 같은 실제 거래일 (as_of 2026-11-19 아님)
        "생성 2026-11-19 16:00",
    ):
        assert s in head
    assert "리포트 기준일" not in head and "실적 발표일" not in head


@pytest.mark.spec("머리말: 실적 발표일 없음·재무 실패면 서술 기준 N/A, 시세 실패면 시세 기준일 N/A")
def test_header_na():
    no_d0 = render_html(inp(context=context_with_fin(d0=None)), generated_at=GEN)
    assert "서술 기준 N/A" in no_d0.split("</header>")[0]
    no_fin = html().split("</header>")[0]  # context() 는 재무 data 가 없다
    assert "서술 기준 N/A" in no_fin
    empty = html(numbers=numbers(empty=True)).split("</header>")[0]
    assert "시세 기준일 N/A" in empty


@pytest.mark.spec("1장 기준 줄·카드: EPS·BPS 결산 연도 표기, PER N/M 은 N/M 글자 + 사유")
def test_section1_fiscal_and_nm():
    ns = numbers()
    ns.section1.fiscal_year = 2025
    ns.section1.cards["PER"] = Cell(
        value=None, unit="배", na_reason="EPS가 0에 가까워 의미 없음", text="N/M"
    )
    ns.section1.cards["EPS"] = c(40, "원", "40원")
    s1 = section(html(numbers=ns), 1)
    assert "2026-11-18 종가 기준 · EPS·BPS는 FY2025 결산 · KRX" in s1
    assert "N/M<small>EPS가 0에 가까워 의미 없음</small>" in s1
    assert s1.count("FY2025 결산</small>") == 2  # PER·EPS 카드 (픽스처에 PBR·BPS 없음)
    assert "FY" not in section(html(), 1)  # 결산 연도를 모르면 표기 안 함


@pytest.mark.spec("2·5장: 6장처럼 연결/별도 표기, 없으면 생략")
def test_section2_5_fs_label():
    ns = numbers()
    ns.section2.fs_label = "연결"
    ns.section5.fs_label = "연결·별도 혼재"
    doc = html(numbers=ns)
    assert "2026년 3분기 보고서 기준 · 연결 · DART" in section(doc, 2)
    assert "연결·별도 혼재 기준 · 단위: 억원, %" in section(doc, 5)
    plain = html()
    assert "2026년 3분기 보고서 기준 · DART" in section(plain, 2)
    assert '<p class="unit">단위: 억원, %</p>' in section(plain, 5)


# ── 칸 · 서술 ─────────────────────────────────────────────────────────────


@pytest.mark.spec("칸은 Cell.text 를 그대로, 값이 없으면 N/A 아래 na_reason")
def test_cells_text_and_na():
    doc = html()
    s2 = section(doc, 2)
    for t in ("4.50조원", "5,523억원", "4,133억원", "12.28%", "2026년 3분기 보고서 기준"):
        assert t in s2
    s1 = section(doc, 1)
    assert "82,600원" in s1 and "N/A<small>적자 기업</small>" in s1
    assert "N/A<small>2025년 3분기 보고서 없음</small>" in section(doc, 5)
    assert "N/A<small>값 없음</small>" in section(doc, 6)


@pytest.mark.spec(
    "서술은 SectionLine.text·SummaryLine.text 를 찍고 template({칸 이름})은 HTML 에 없음"
)
def test_narrative_uses_text():
    doc = html()
    assert "매출 4.50조원" in section(doc, 3)
    assert "영업이익 5,523억원" in section(doc, 0)
    assert "{s2." not in doc and "{s5." not in doc
    s4 = section(doc, 4)
    assert "투자 포인트" in s4 and "리스크" in s4 and "포인트 3" in s4 and "리스크 3" in s4


# ── 0·3·4장 N/A 사유 ──────────────────────────────────────────────────────


@pytest.mark.spec("0·3·4장 N/A 사유 4가지 (루프 건너뜀 2 · 3·4장 실패 · 0장 실패)")
@pytest.mark.parametrize(
    "kw, s0, s34",
    [
        (
            {"sections": None, "summary": None, "evidence": [], "skip_reason": "실적 발표일 없음"},
            "N/A (리서치 루프 건너뜀 · 실적 발표일 없음)",
            "N/A (리서치 루프 건너뜀 · 실적 발표일 없음)",
        ),
        (
            {"sections": None, "summary": None, "evidence": [], "skip_reason": "--no-research"},
            "N/A (리서치 루프 건너뜀 · --no-research)",
            "N/A (리서치 루프 건너뜀 · --no-research)",
        ),
        (
            {"sections": None, "summary": None},
            "N/A (3·4장이 없어 작성하지 않음)",
            "N/A (작성 실패)",
        ),
        (
            {"sections": None, "summary": None, "evidence": []},
            "N/A (확인된 근거 없음)",
            "N/A (확인된 근거 없음)",
        ),
        ({"summary": None}, "N/A (작성 실패)", None),
    ],
)
def test_narrative_na(kw, s0, s34):
    doc = html(**kw)
    assert s0 in section(doc, 0)
    if s34 is None:  # 0장만 실패: 3·4장은 정상
        assert "매출 4.50조원" in section(doc, 3) and "N/A" not in section(doc, 4)
    else:
        assert s34 in section(doc, 3) and s34 in section(doc, 4)


@pytest.mark.spec("5·6·7장이 통째로 비면 N/A + 사유")
def test_number_sections_empty():
    doc = render_html(
        inp(context=context(financial_ok=False, annual=False), numbers=numbers(empty=True)),
        generated_at=GEN,
    )
    assert "N/A (재무 수집 실패)" in section(doc, 5) and "<img" not in section(doc, 5)
    assert "N/A (재무 수집 실패)" in section(doc, 6)
    assert "N/A (공시 수집 실패)" in section(doc, 7)
    assert "N/A<small>재무 수집 실패</small>" in section(doc, 2)


@pytest.mark.spec("5장: 차트 + 8분기 표 / 6장: 3묶음 표 / 7장: 공시 표(DART 링크)")
def test_number_section_tables():
    doc = html()
    s5 = section(doc, 5)
    assert '<img class="chart"' in s5 and "data:image/png;base64," in s5 and "2026.3Q" in s5
    s6 = section(doc, 6)
    for t in ("손익계산서", "재무상태표", "현금흐름표", "연결 기준", "176,085"):
        assert t in s6
    s7 = section(doc, 7)
    assert 'href="https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261116002081"' in s7
    assert "분기보고서 (2026.09)" in s7 and "정기공시 · SK텔레콤" in s7


# ── 8장 ──────────────────────────────────────────────────────────────────


@pytest.mark.spec("8장: 수집 출처(시세·공시·재무 + 사업보고서 접수번호)")
def test_collection_sources():
    s8 = section(html(), 8)
    for t in (
        "시세: KRX (pykrx) · 조회 2026-11-19 15:44 · 성공",
        "공시 목록: DART OpenAPI (list)",
        "재무제표: DART OpenAPI (fnlttSinglAcntAll)",
        "6장 사업보고서: DART 접수번호 20260318000532",
    ):
        assert t in s8
    failed = section(render_html(inp(context=context(financial_ok=False)), generated_at=GEN), 8)
    assert "재무제표: DART OpenAPI (fnlttSinglAcntAll) · 조회 2026-11-19 15:44 · 실패" in failed


@pytest.mark.spec("8장: 리서치 출처는 최종 evidence 만, 같은 출처는 한 번 (탈락 근거 제외)")
def test_research_sources():
    s8 = section(html(), 8)
    assert s8.count('href="https://news.example/a"') == 1  # 같은 URL 은 한 번
    assert "같은 기사 중복" not in s8
    assert "[공시] 현금ㆍ현물배당결정 · 접수번호 20261029800802" in s8
    assert "· 2026-11-04" in s8  # 뉴스 발행일
    assert "<li>없음</li>" in section(html(evidence=[]), 8)


@pytest.mark.spec("8장: 면책 문구는 PRD 고정 문구, 계산식 설명은 넣지 않음")
def test_disclaimer():
    s8 = section(html(), 8)
    assert DISCLAIMER in s8
    assert DISCLAIMER.startswith(
        "본 리포트는 AI가 공개 데이터를 기반으로 자동 생성한 정보 제공용 자료이며"
    )
    assert "계산식" not in s8 and "영업이익률 =" not in s8


@pytest.mark.spec("Jinja2 autoescape: 기사 제목의 <, & 가 HTML 로 해석되지 않음")
def test_escape():
    bad = ev("r9", '<script>alert("x")</script> & 제목', url="https://news.example/z")
    doc = html(evidence=[bad])
    assert "<script>" not in doc
    assert "&lt;script&gt;" in doc and "&amp; 제목" in doc
    assert "&lt;5523억원&gt; &amp; 11배" in html()


# ── 5장 차트 ──────────────────────────────────────────────────────────────


@pytest.mark.spec("차트: 분기가 없으면 None, 있으면 PNG(base64)")
def test_chart_png():
    assert build_chart(Section5(quarters=[])) is None
    import base64

    png = base64.b64decode(build_chart(numbers().section5))
    assert png[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.spec("차트: N/A 분기는 막대를 비움 (0으로 그리지 않음)")
def test_chart_na_not_zero():
    assert bars([100, None, -5, 0]) == [(0, 100), (2, -5), (3, 0)]


@pytest.mark.spec("차트: 칸의 최대 절댓값이 1조 이상이면 조원 축, 아니면 억원 축")
def test_chart_axis_unit():
    assert axis_unit([44_973, 39_781]) == (10_000, "조원")
    assert axis_unit([5_523, None, -12_000]) == (10_000, "조원")
    assert axis_unit([5_523, 484, None]) == (1, "억원")
    assert axis_unit([None, None]) == (1, "억원")


@pytest.mark.spec("차트: 한글 폰트는 AppleGothic.ttf 를 직접 등록 (.ttc 는 □로 깨짐)")
def test_chart_font():
    assert report_mod.KOREAN_FONT.name == "AppleGothic.ttf"


# ── 저장 · 실패 ────────────────────────────────────────────────────────────


@pytest.mark.spec("저장: output/{기업명}_{YYYYMMDD}.pdf (as_of 날짜), 폴더가 없으면 만든다")
def test_build_report_path(tmp_path):
    got = []
    out_dir = tmp_path / "output"
    path = build_report(inp(), out_dir, renderer=lambda h, p: got.append((h, p)))
    assert path == out_dir / "SK텔레콤_20261119.pdf"
    assert out_dir.is_dir()
    assert got and got[0][1] == path and '<section id="s8"' in got[0][0]
    assert report_filename(inp()) == "SK텔레콤_20261119.pdf"


@pytest.mark.spec("저장: 같은 이름은 덮어쓴다, HTML·PNG 는 저장하지 않음")
def test_build_report_overwrite(tmp_path):
    def write(h, p):
        Path(p).write_bytes(b"%PDF-" + str(len(h)).encode())

    first = build_report(inp(), tmp_path, renderer=write)
    second = build_report(inp(summary=None), tmp_path, renderer=write)
    assert first == second
    assert sorted(p.name for p in tmp_path.iterdir()) == ["SK텔레콤_20261119.pdf"]


@pytest.mark.spec("실패하면 예외 없이 경고 로그 + None")
def test_build_report_failure(tmp_path, caplog):
    def boom(h, p):
        raise RuntimeError("browser crashed secret-token-123")

    with caplog.at_level(logging.WARNING):
        assert build_report(inp(), tmp_path, renderer=boom) is None
    assert "리포트 PDF 생성 실패: RuntimeError" in caplog.text
    assert "secret-token-123" not in caplog.text


@pytest.mark.spec("5장: 차트가 실패해도 차트만 N/A, 표와 PDF 는 만든다")
def test_chart_failure_keeps_report(tmp_path, monkeypatch, caplog):
    def boom(section5):
        raise RuntimeError("font secret-token-123")

    monkeypatch.setattr(report_mod, "build_chart", boom)
    s5 = section(html(), 5)
    assert "N/A (차트 생성 실패)" in s5 and "<table" in s5
    assert build_report(inp(), tmp_path, renderer=lambda h, p: None) is not None
    assert "secret-token-123" not in caplog.text
