"""숫자 섹션 생성 1·2·5·6·7장 (function_spec/숫자섹션.md).

ReportContext 의 값을 리포트에 보일 값(표시 단위 + N/A 사유)으로 한 번만 바꾼다.
- LLM 없음, 새 계산 없음: 분기 단독값·영업이익률·3개년 값은 이미 ReportContext 에 있다
- 0장 작성·논리 검증·조립이 모두 이 결과를 같이 쓴다 → 표의 숫자와 0장 문장의 숫자가 어긋나지 않는다
- 예외를 던지지 않는다: 수집 실패·값 없음은 모두 Cell.na_reason 으로 표시한다
"""

from __future__ import annotations

import re

from src.annual import BALANCE, CASH_FLOW, INCOME, ITEMS
from src.schemas import (
    Cell,
    CellUnit,
    Disclosure,
    DisclosureItem,
    FinancialData,
    FsLabel,
    NumberSections,
    QuarterResult,
    QuarterRow,
    ReportContext,
    ReportPeriod,
    Section1,
    Section2,
    Section5,
    Section6,
    Section7,
)

EOK = 100_000_000  # 1억 원
JO = 10_000  # 1조 = 1만 억원 (표시용: 1조 이상은 조 단위, 소수 둘째 자리까지)

# 분기 → DART 보고서 코드 (누락 보고서 찾기용)
REPRT_CODE = {1: "11013", 2: "11012", 3: "11014", 4: "11011"}

# 1장 카드: 표시 이름 → (MarketData 필드, 단위). dict 순서 = 카드 순서
CARDS: dict[str, tuple[str, CellUnit]] = {
    "종가": ("close", "원"),
    "시가": ("open", "원"),
    "시가총액": ("market_cap", "억원"),
    "PER": ("per", "배"),
    "PBR": ("pbr", "배"),
    "EPS": ("eps", "원"),
    "BPS": ("bps", "원"),
    "배당수익률": ("dividend_yield", "%"),
    "52주 최고": ("high_52w", "원"),
    "52주 최저": ("low_52w", "원"),
}

# PER 이 이 값(배) 이상이면 EPS 가 0에 가까워 PER 이 의미 없다 → "N/M" (증권사 관행, 개선사항 P0-3)
PER_NM = 100
NM_TEXT = "N/M"
NM_REASON = "EPS가 0에 가까워 의미 없음"

# 결산 연도를 표기하는 1장 카드 (KRX 는 기준일 종가 ÷ 최근 결산 EPS·BPS 로 PER·PBR 을 준다)
FISCAL_CARDS = ("PER", "PBR", "EPS", "BPS")

# 7장 우선순위: 숫자가 작을수록 먼저 고른다
CATEGORY_PRIORITY = {"정기공시": 0, "주요사항보고": 1, "지분공시": 2, "기타": 3}
MAX_DISCLOSURES = 10

# 결측 사유 문구
MARKET_FAILED = "시세 수집 실패"
FINANCIAL_FAILED = "재무 수집 실패"
NO_MARKET = "시세 자료 없음"
NO_REPORT = "정기보고서 없음"
NO_VALUE = "값 없음"
DISCLOSURE_FAILED = "공시 수집 실패"
NO_DISCLOSURE = "최근 90일 공시 없음"


# ---------------------------------------------------------------------------
# 도우미
# ---------------------------------------------------------------------------


def to_eok(won: int | None) -> int | None:
    """원 → 억원. 절댓값을 반올림한 뒤 부호를 붙인다 (음수도 양수와 같은 방향으로 반올림되게).

    round() 는 .5 를 짝수 쪽으로 보내므로(은행가 반올림) 정수 연산으로 직접 사사오입한다.
    예: 149,999,999 → 1 / 150,000,000 → 2 / -150,000,000 → -2
    """
    if won is None:
        return None
    eok = (abs(won) + EOK // 2) // EOK
    return -eok if won < 0 else eok


def format_amount(eok: int) -> str:
    """억원 정수 → 표시 글자. 1조(10,000억원) 이상이면 조 단위로 바꾸고 소수 셋째 자리에서 반올림한다.

    값(Cell.value)은 억원 그대로 두고 보일 때만 바꾼다 (논리 검증은 억원 값으로 대조).
    예: 9,999 → "9,999억원" / 10,000 → "1.00조원" / 1,074,405 → "107.44조원" / -12,345 → "-1.23조원"
    """
    if abs(eok) < JO:
        return f"{eok:,}억원"
    # 0.01조 = 100억원 단위로 사사오입 (round() 는 .5 를 짝수로 보내므로 정수 연산으로 직접)
    hundredths = (abs(eok) + 50) // 100
    sign = "-" if eok < 0 else ""
    return f"{sign}{hundredths // 100:,}.{hundredths % 100:02d}조원"


def format_cell(cell: Cell) -> str:
    """칸 값 → 화면·문장에 넣을 글자 (0장 총평·1장 카드 공용).

    억원은 format_amount(1조 이상 조 단위, 소수 둘째 자리), 그 밖의 정수는 천 단위 쉼표, 실수는 소수 2자리. 단위는 코드가 붙인다.
    """
    v = cell.value
    if cell.unit == "억원" and isinstance(v, int):
        return format_amount(v)
    num = f"{v:,}" if isinstance(v, int) else f"{v:,.2f}"
    return f"{num}{cell.unit}"


def na_reason(
    ctx: ReportContext,
    *,
    field: str | None = None,
    period: ReportPeriod | tuple[int, int] | None = None,
) -> str:
    """값이 없는 칸의 N/A 사유. 위에서부터 먼저 맞는 것 하나.

    - field: 시세 칸이면 MarketData 필드명 (예: "per")
    - period: 재무 칸이면 어느 기간의 값인지
      · (사업연도, 분기) 튜플 = 분기 단독값 (2·5장). 4분기는 사업보고서 + 같은 해 3분기 보고서가 필요
      · ReportPeriod = 그 보고서 하나만 필요 (6장 사업보고서)
    ① data 없음 → 없음(empty) 또는 수집 실패(error) 문구  ② financial.missing → 그 보고서의 reason
    ③ 시세 na_reasons[field]  ④ "값 없음"
    """
    # ① data 자체가 없으면 어떤 칸도 채울 수 없다
    if field is not None and ctx.market.data is None:
        return market_absent(ctx)
    if period is not None and ctx.financial.data is None:
        return financial_absent(ctx)

    # ② 필요한 보고서가 누락 목록에 있으면 그 사유 (미제출 / 조회 실패)
    if period is not None:
        missing = {(m.bsns_year, m.reprt_code): m.reason for m in ctx.financial.data.missing}
        for key in _needed_reports(period):
            if key in missing:
                return missing[key]

    # ③ 시세 수집기가 남긴 칸별 사유 (예: PER "적자(EPS<=0)")
    if field is not None and field in ctx.market.data.na_reasons:
        return ctx.market.data.na_reasons[field]

    return NO_VALUE


def market_absent(ctx: ReportContext) -> str:
    """시세 data 가 없는 이유. 정말 없음(empty)과 못 받음(error)은 다르다."""
    return NO_MARKET if ctx.market.status == "empty" else MARKET_FAILED


def financial_absent(ctx: ReportContext) -> str:
    """재무 data 가 없는 이유. 정말 없음(empty)과 못 받음(error)은 다르다."""
    return NO_REPORT if ctx.financial.status == "empty" else FINANCIAL_FAILED


def _needed_reports(period: ReportPeriod | tuple[int, int]) -> list[tuple[int, str]]:
    """그 값을 만드는 데 필요한 보고서 (사업연도, 보고서 코드) 목록."""
    if isinstance(period, ReportPeriod):
        return [(period.bsns_year, period.reprt_code)]
    year, quarter = period
    if quarter == 4:
        # 4분기 단독값 = 사업보고서 연간 − 같은 해 3분기 누적 → 둘 다 있어야 한다
        return [(year, REPRT_CODE[4]), (year, REPRT_CODE[3])]
    return [(year, REPRT_CODE[quarter])]


def period_label(latest: ReportPeriod) -> str:
    """2장 기준 분기 문구. 4분기는 사업보고서, 2분기는 DART 이름대로 반기 보고서."""
    if latest.quarter == 4:
        return f"{latest.bsns_year}년 사업보고서 기준"
    if latest.quarter == 2:
        return f"{latest.bsns_year}년 반기 보고서 기준"
    return f"{latest.bsns_year}년 {latest.quarter}분기 보고서 기준"


def pick_disclosures(items: list[Disclosure]) -> list[Disclosure]:
    """7장 공시 최대 10건.

    1) 우선순위(정기공시 → 주요사항보고 → 지분공시 → 기타), 같은 종류는 최신순으로 줄 세워 10건
    2) 고른 10건은 화면에 최신순으로 보인다
    """
    # 최신순 = 접수일 내림차순, 같은 날은 접수번호 내림차순 (수집기 정렬과 같은 규칙)
    newest_first = sorted(items, key=lambda d: (d.rcept_dt, d.rcept_no), reverse=True)
    # sorted 는 안정 정렬 → 같은 우선순위 안에서는 위의 최신순이 유지된다
    by_priority = sorted(newest_first, key=lambda d: CATEGORY_PRIORITY[d.category])
    picked = by_priority[:MAX_DISCLOSURES]
    return sorted(picked, key=lambda d: (d.rcept_dt, d.rcept_no), reverse=True)


def disclosure_summary(d: Disclosure) -> str:
    """7장 한 줄 요약 (LLM 없이 코드로): "{종류} · {제출인}", 정정공시면 " (정정)"."""
    summary = f"{d.category} · {d.flr_nm}"
    return summary + " (정정)" if d.is_correction else summary


# ---------------------------------------------------------------------------
# 장별 생성
# ---------------------------------------------------------------------------


def build_number_sections(ctx: ReportContext) -> NumberSections:
    """ReportContext → 1·2·5·6·7장. 장마다 독립이라 한 수집이 실패해도 다른 장은 정상으로 나온다."""
    return NumberSections(
        section1=_section1(ctx),
        section2=_section2(ctx),
        section5=_section5(ctx),
        section6=_section6(ctx),
        section7=_section7(ctx),
    )


def _section1(ctx: ReportContext) -> Section1:
    md = ctx.market.data
    fin = ctx.financial.data
    cards = {}
    for name, (field, unit) in CARDS.items():
        raw = getattr(md, field) if md is not None else None
        if field == "per" and raw is not None and raw >= PER_NM:
            # EPS 가 0에 가까우면 PER 이 수백 배로 튄다 → 숫자 대신 N/M. EPS 칸은 그대로 둔다
            cards[name] = Cell(value=None, unit=unit, na_reason=NM_REASON, text=NM_TEXT)
            continue
        # 시가총액만 억원으로 바꾸고 나머지(원·배·%)는 원천 그대로
        value = to_eok(raw) if unit == "억원" else raw
        cards[name] = _cell(value, unit, lambda f=field: na_reason(ctx, field=f), card=True)
    return Section1(
        base_date=md.base_date if md else None,
        # KRX EPS·BPS 는 가장 최근 사업보고서 연도 값 = 6장 사업보고서 연도
        fiscal_year=fin.annual.bsns_year if fin else None,
        cards=cards,
        high_52w_date=md.high_52w_date if md else None,
        low_52w_date=md.low_52w_date if md else None,
    )


def _section2(ctx: ReportContext) -> Section2:
    fin = ctx.financial.data
    if fin is None:
        q, period, label = None, None, None
    else:
        period = (fin.latest.bsns_year, fin.latest.quarter)
        # quarterly 중 latest 와 같은 분기 (보통 마지막 칸이지만 위치에 기대지 않고 찾는다)
        q = next(
            (r for r in ctx.quarterly or [] if (r.bsns_year, r.quarter) == period),
            None,
        )
        label = period_label(fin.latest)
    fs = fs_label(fin, [period]) if fin else None

    def reason() -> str:
        # 재무 실패면 period 가 없으므로 아무 분기를 넣어 ① 단계 사유(없음·수집 실패)를 받는다
        return na_reason(ctx, period=period or (0, 1))

    return Section2(
        period_label=label,
        fs_label=fs,
        revenue=_cell(to_eok(q.revenue) if q else None, "억원", reason, card=True),
        operating_income=_cell(
            to_eok(q.operating_income) if q else None, "억원", reason, card=True
        ),
        net_income_owners=_cell(
            to_eok(q.net_income_owners) if q else None, "억원", reason, card=True
        ),
        operating_margin=_cell(q.operating_margin if q else None, "%", reason, card=True),
    )


def _section5(ctx: ReportContext) -> Section5:
    # quarterly 는 이미 오래된 순 8개 → 순서 그대로 칸만 바꾼다. 차트는 조립 단계가 같은 값으로 그린다
    quarters = ctx.quarterly or []
    fin = ctx.financial.data
    fs = fs_label(fin, [(q.bsns_year, q.quarter) for q in quarters]) if fin else None
    return Section5(quarters=[_quarter_row(ctx, q) for q in quarters], fs_label=fs)


def fs_label(fin: FinancialData, periods: list[tuple[int, int]]) -> FsLabel | None:
    """분기 값들을 만든 보고서의 연결/별도. 모두 연결 → "연결", 모두 별도 → "별도", 섞이면 "연결·별도 혼재".

    수집기는 보고서마다 연결을 먼저 받고 없으면 별도를 받는다 → 한 회사 안에서도 분기마다 다를 수 있다.
    4분기는 사업보고서 + 같은 해 3분기 보고서 둘 다 본다. 받은 보고서가 하나도 없으면 None.
    """
    needed = {key for p in periods for key in _needed_reports(p)}
    divs = {r.fs_div for r in fin.reports if (r.bsns_year, r.reprt_code) in needed}
    if not divs:
        return None
    if len(divs) > 1:
        return "연결·별도 혼재"
    return "연결" if divs == {"CFS"} else "별도"


def _quarter_row(ctx: ReportContext, q: QuarterResult) -> QuarterRow:
    def reason() -> str:
        return na_reason(ctx, period=(q.bsns_year, q.quarter))

    return QuarterRow(
        label=f"{q.bsns_year}.{q.quarter}Q",
        revenue=_cell(to_eok(q.revenue), "억원", reason),
        operating_income=_cell(to_eok(q.operating_income), "억원", reason),
        operating_margin=_cell(q.operating_margin, "%", reason),
    )


def _section6(ctx: ReportContext) -> Section6:
    annual = ctx.annual
    fin = ctx.financial.data

    def reason() -> str:
        # 6장은 사업보고서 하나만 필요. 재무 실패면 아무 기간을 넣어 ① 단계 사유를 받는다
        return na_reason(ctx, period=fin.annual if fin else (0, 1))

    # ITEMS 표의 묶음(손익 / 재무상태 / 현금흐름)과 순서를 그대로 따른다
    groups: dict[tuple[str, ...], dict[str, list[Cell]]] = {
        INCOME: {},
        BALANCE: {},
        CASH_FLOW: {},
    }
    for name, (sj_divs, _) in ITEMS.items():
        values = annual.items.get(name, [None] * 3) if annual else [None] * 3
        groups[sj_divs][name] = [_cell(to_eok(v), "억원", reason) for v in values]

    fs_label = None
    if annual is not None:
        fs_label = "연결" if annual.fs_div == "CFS" else "별도"
    return Section6(
        years=list(annual.years) if annual else None,
        fs_label=fs_label,
        income=groups[INCOME],
        balance=groups[BALANCE],
        cash_flow=groups[CASH_FLOW],
    )


def _section7(ctx: ReportContext) -> Section7:
    dl = ctx.disclosure.data
    if dl is None:
        return Section7(items=[], na_reason=DISCLOSURE_FAILED)
    if not dl.items:
        return Section7(items=[], na_reason=NO_DISCLOSURE)
    return Section7(
        items=[
            DisclosureItem(
                date=d.rcept_dt, title=d.report_nm, summary=disclosure_summary(d), url=d.url
            )
            for d in pick_disclosures(dl.items)
        ]
    )


def _cell(value: float | None, unit: CellUnit, reason, *, card: bool = False) -> Cell:
    """값이 있으면 사유 없이, 없으면 reason() 으로 사유를 구해 칸을 만든다 (사유는 필요할 때만 계산).

    보일 글자(text)도 여기서 정한다. 어느 장에 어떤 표기를 쓸지는 조립이 아니라 이 코드가 정한다.
    - card=True (1·2장 카드): format_cell → 억원은 1조 이상 조 단위
    - card=False (5·6장 표): 숫자만 (정수 쉼표, 실수 소수 2자리). 단위는 표 머리에 한 번
    """
    if value is None:
        return Cell(value=None, unit=unit, na_reason=reason(), text="N/A")
    cell = Cell(value=value, unit=unit)
    cell.text = format_cell(cell) if card else table_text(value)
    return cell


def table_text(value: float) -> str:
    """5·6장 표 칸 글자: 정수는 천 단위 쉼표, 실수는 소수 2자리, 단위 없음 (예: 1,046,155 / 79.66)."""
    return f"{value:,}" if isinstance(value, int) else f"{value:,.2f}"


# ---------------------------------------------------------------------------
# 칸 목록 · 치환 · 직접 쓴 숫자 읽기 (0장 작성·3·4장 작성이 함께 씀)
# ---------------------------------------------------------------------------

# 2·5장 필드 → 설명
FIELD_NAMES = {
    "revenue": "매출액",
    "operating_income": "영업이익",
    "net_income_owners": "지배주주순이익",
    "operating_margin": "영업이익률",
}

PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
UNITS = r"(?:억원|조원|조|원|%p|%|배)"
# {} 밖에 "숫자 + 단위"가 있으면 LLM 이 숫자를 직접 쓴 것 ("2026년 3분기"처럼 연도·분기는 단위가 아니라 허용)
RAW_NUMBER = re.compile(r"\d[\d,.]*\s*" + UNITS)
# {칸} 바로 뒤에 단위를 또 쓰면 "120,000억원억원"이 된다 (단위는 코드가 붙임)
UNIT_AFTER = re.compile(r"\}\s*" + UNITS)

# 칸 값과 비교할 "직접 쓴 숫자": 억원·조원(조·억 섞임 포함)·% 만 읽는다 (원·배·%p·주 등은 안 봄)
# 예: "4조4973억원" · "4.5조원" · "4조" · "5,523억원" · "5523억 원" · "12.3%"
AMOUNT = re.compile(
    r"(?<![\d.,])(\d[\d,]*(?:\.\d+)?)\s*"
    r"(?:조(?:\s*(\d[\d,]*)\s*억)?\s*(?:원)?|억\s*원|%(?!p))"
)


def cell_catalog(
    ns: NumberSections, sections: tuple[int, ...] = (1, 2, 5, 6)
) -> dict[str, tuple[str, Cell]]:
    """숫자 섹션 → {칸 이름: (설명, 칸)}. 값이 N/A 인 칸은 넣지 않는다 (LLM 이 고를 수 없게).

    sections: 넣을 장. 0장은 기본값(1·2·5·6장 전부), 3·4장은 (2, 5) — 이번 분기 실적·흐름 칸만
    """
    out: dict[str, tuple[str, Cell]] = {}

    def put(key: str, label: str, cell: Cell) -> None:
        if cell.value is not None:
            out[key] = (label, cell)

    # 1장: s1.{MarketData 필드}. 카드 표시 이름 → 필드명은 CARDS 표로 바꾼다
    if 1 in sections:
        s1 = ns.section1
        for name, cell in s1.cards.items():
            field = CARDS[name][0] if name in CARDS else name
            # 설명에 기준 시점을 붙인다. PER·PBR·EPS·BPS 는 결산 연도도 (LLM 문장에 기준이 따라가게)
            basis = [f"{s1.base_date} 기준"] if s1.base_date else []
            if name in FISCAL_CARDS and s1.fiscal_year:
                basis.append(f"FY{s1.fiscal_year} 결산")
            when = f" ({' · '.join(basis)})" if basis else ""
            put(f"s1.{field}", f"1장 · {name}{when}", cell)

    # 2장: s2.{필드}
    if 2 in sections:
        s2 = ns.section2
        fs = f" ({s2.fs_label})" if s2.fs_label else ""
        for field, name in FIELD_NAMES.items():
            put(
                f"s2.{field}",
                f"2장 · {s2.period_label or '최근 분기'} {name}{fs}",
                getattr(s2, field),
            )

    # 5장: s5.{분기 라벨}.{필드}. 라벨 "2025.4Q" → 칸 이름에는 "2025Q4"
    if 5 in sections:
        fs = f" ({ns.section5.fs_label})" if ns.section5.fs_label else ""
        for row in ns.section5.quarters:
            year, q = row.label.split(".")
            qkey = f"{year}Q{q.rstrip('Q')}"
            for field in ("revenue", "operating_income", "operating_margin"):
                put(
                    f"s5.{qkey}.{field}",
                    f"5장 · {row.label} {FIELD_NAMES[field]}{fs}",
                    getattr(row, field),
                )

    # 6장: s6.{사업연도}.{항목명}
    s6 = ns.section6
    if 6 in sections and s6.years:
        fs = f" ({s6.fs_label})" if s6.fs_label else ""
        for group in (s6.income, s6.balance, s6.cash_flow):
            for name, cells in group.items():
                for year, cell in zip(s6.years, cells, strict=False):
                    put(f"s6.{year}.{name}", f"6장 · {year} {name}{fs}", cell)
    return out


# {칸} 바로 뒤에 붙은 조사. LLM 은 칸에 들어갈 값을 모르므로 받침에 맞는 조사를 고를 수 없다
# → 코드가 값을 넣은 뒤 받침에 맞게 다시 고른다. 긴 것(으로)을 먼저 맞춰야 "으로"가 "로"로 잘리지 않는다.
# 조사 뒤가 띄어쓰기·문장부호·끝일 때만 조사로 본다 ("{칸}이다"의 '이'를 '가'로 바꾸지 않도록)
PARTICLE_AFTER = re.compile(r"\{([^{}]*)\}(으로|로|은|는|이|가|을|를|과|와)(?=[\s,.)·]|$)")
# 조사 쌍: (받침 있을 때, 받침 없을 때)
PARTICLE_PAIRS = {
    "으로": ("으로", "로"),
    "로": ("으로", "로"),
    "은": ("은", "는"),
    "는": ("은", "는"),
    "이": ("이", "가"),
    "가": ("이", "가"),
    "을": ("을", "를"),
    "를": ("을", "를"),
    "과": ("과", "와"),
    "와": ("과", "와"),
}
# 한글이 아닌 끝 글자를 읽을 때의 받침 (%는 '퍼센트', 숫자는 '영·일·이·삼…')
#   값: (받침 있음, 받침이 ㄹ)
NON_HANGUL_BATCHIM = {
    "%": (False, False),
    "0": (True, False),  # 영
    "1": (True, True),  # 일
    "2": (False, False),  # 이
    "3": (True, False),  # 삼
    "4": (False, False),  # 사
    "5": (False, False),  # 오
    "6": (True, False),  # 육
    "7": (True, True),  # 칠
    "8": (True, True),  # 팔
    "9": (False, False),  # 구
}


def _batchim(ch: str) -> tuple[bool, bool]:
    """끝 글자의 받침 → (받침 있음, 받침이 ㄹ). 모르는 글자는 받침 없음으로 본다."""
    if "가" <= ch <= "힣":
        jong = (ord(ch) - 0xAC00) % 28  # 종성 번호 (0 = 받침 없음, 8 = ㄹ)
        return jong != 0, jong == 8
    return NON_HANGUL_BATCHIM.get(ch, (False, False))


def _josa(value: str, particle: str) -> str:
    """값 뒤에 붙을 조사를 받침에 맞게 고른다. 예: ("195.25조원", "로") → "으로"."""
    has, is_rieul = _batchim(value[-1]) if value else (False, False)
    with_b, without_b = PARTICLE_PAIRS[particle]
    if particle in ("으로", "로") and is_rieul:
        return "로"  # ㄹ 받침 뒤에는 '로' (예: 일로, 칠로)
    return with_b if has else without_b


def fill(template: str, catalog: dict[str, tuple[str, Cell]]) -> str:
    """{칸 이름} → 값+단위 (format_cell). 없는 칸은 그대로 둔다 (검사가 먼저 걸러낸다).

    칸 바로 뒤에 조사(로/으로·은/는·이/가·을/를·과/와)가 붙어 있으면 값의 받침에 맞게 바꾼다.
    """

    # 1) 칸 + 뒤 조사: 값을 넣고 조사를 받침에 맞게 다시 고른다
    def sub_with_particle(m: re.Match) -> str:
        key = m.group(1).strip()
        if key not in catalog:
            return m.group(0)
        value = format_cell(catalog[key][1])
        return value + _josa(value, m.group(2))

    # 2) 조사 없는 나머지 칸: 값만 넣는다
    def sub(m: re.Match) -> str:
        key = m.group(1).strip()
        return format_cell(catalog[key][1]) if key in catalog else m.group(0)

    return PLACEHOLDER.sub(sub, PARTICLE_AFTER.sub(sub_with_particle, template))


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def _step(s: str) -> float:
    """쓴 숫자의 자릿수 = 한 칸 크기. "4.5" → 0.1, "12" → 1, "5,523" → 1."""
    return 10 ** -len(s.split(".")[1]) if "." in s else 1


def parse_amount(text: str) -> tuple[float, str, float] | None:
    """직접 쓴 숫자 1개 → (값, 단위 "억원"|"%", 쓴 자릿수 크기). 읽지 않는 단위면 None.

    조는 억원으로 바꾼다. 자릿수 크기는 "얼마 단위까지 적었나" — 칸 값을 이 크기로 반올림해 비교한다.
    - "4조4973억원" → (44973, 억원, 1)   "4.5조원" → (45000, 억원, 1000)   "4조원" → (40000, 억원, 10000)
    - "5,523억원" → (5523, 억원, 1)      "12.3%" → (12.3, %, 0.1)          "830원"·"3%p" → None
    """
    m = AMOUNT.fullmatch(text.strip())
    if not m:
        return None
    head, eok_part = m.group(1), m.group(2)
    body = m.group(0)
    if body.rstrip().endswith("%"):
        return _num(head), "%", _step(head)
    if "조" in body:
        if eok_part:  # "4조4973억원": 억 자리까지 적었다
            return _num(head) * JO + _num(eok_part), "억원", 1
        return _num(head) * JO, "억원", _step(head) * JO
    return _num(head), "억원", _step(head)


def same_as_cell(text: str, cell: Cell) -> bool:
    """직접 쓴 숫자가 칸 값과 같은가. 칸 값을 쓴 자릿수로 반올림했을 때 같으면 같다고 본다.

    예: "12.3%" ↔ 12.28% 같음 / "4.5조원" ↔ 44,973억원 같음 / "5,500억원" ↔ 5,523억원 다름
    """
    parsed = parse_amount(text)
    if parsed is None or cell.value is None or parsed[1] != cell.unit:
        return False
    value, _, step = parsed
    # 부동소수 오차를 조금 허용한 "반 칸 이내" 비교 = 반올림해서 같음
    return abs(cell.value - value) <= step / 2 + 1e-9
