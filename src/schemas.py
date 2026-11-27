"""파이프라인 단계 사이를 오가는 공용 데이터 타입 (design.md 기준)."""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

# 수집 결과 상태: 성공 / 부분 성공 / 데이터 없음 / 오류
# empty   = 정상 조회했는데 자료가 없다 (공시 0건은 빈 목록을 data 에 담는다)
# error   = 못 받았거나 받은 값이 이상하다. empty 와 섞지 않는다
# partial = data 는 있지만 일부가 빠졌다 (예: 재무 보고서 일부 미제출, 공시 유형 분류 일부 실패).
#           빠진 내용은 error 에 적는다. 다음 단계는 data 를 쓰되 빠진 칸을 N/A + 사유로 표기한다
Status = Literal["success", "partial", "empty", "error"]


class CompanyId(BaseModel):
    """[식별] 단계 출력: 이후 모든 수집기가 이 값으로 조회한다."""

    ticker: str = Field(
        pattern=r"^[0-9A-Z]{6}$",
        description="KRX 종목코드 6자리 (신규 상장은 영문 포함, 예: 0220W0)",
    )
    corp_code: str | None = Field(default=None, description="DART 고유번호")
    name: str | None = Field(default=None, description="정식 기업명")


class SourceResult[T](BaseModel):
    """[수집] 단계 공통 출력. 수집기는 예외 대신 이 객체로 성공/실패를 알린다."""

    data: T | None = None
    source: str
    collected_at: datetime
    status: Status
    error: str | None = None


class MarketData(BaseModel):
    """시세 수집 결과 (리포트 1장 카드 10개 항목). 값은 KRX 원천 단위 그대로."""

    base_date: date  # 실제 기준 거래일 (응답 마지막 행 날짜)

    close: int  # 전일 종가 (원)
    open: int  # 전일 시가 (원)
    market_cap: int  # 시가총액 (원) — 억원 변환은 정제 단계 담당

    per: float | None  # 배. 적자/미제공이면 None (사유는 na_reasons)
    pbr: float | None  # 배
    eps: int | None  # 원
    bps: int | None  # 원
    dividend_yield: float | None  # % (무배당이면 0.0)
    dps: int | None  # 주당배당금 (원)

    high_52w: int  # 52주 최고가 (원주가 기준)
    high_52w_date: date
    low_52w: int  # 52주 최저가
    low_52w_date: date

    # 필드명 → N/A 사유. 예: {"per": "적자(EPS<=0)"}
    na_reasons: dict[str, str] = Field(default_factory=dict)


# 공시 종류: DART pblntf_ty A·B·D 조회 결과로 판정, 어디에도 없으면 기타
DisclosureCategory = Literal["정기공시", "주요사항보고", "지분공시", "기타"]


class Disclosure(BaseModel):
    """공시 1건 (DART list.json 의 list[] 한 행). 값은 DART 원문 그대로."""

    rcept_no: str = Field(pattern=r"^\d{14}$", description="접수번호 14자리 (공시 고유 키)")
    rcept_dt: date  # 접수일 (응답 'YYYYMMDD' → date)
    report_nm: str  # 공시명 원문 ([기재정정] 등 접두어 유지)
    flr_nm: str  # 제출인 (회사 또는 임원·주주 이름)
    category: DisclosureCategory
    remarks: str  # DART 비고(rm) 원문. 예: "유", "유연", "" (빈 값도 실제로 온다)
    is_correction: bool  # rm 에 '정' 포함 여부
    url: str  # DART 원문 링크 (rcept_no 로 생성)


class DisclosureList(BaseModel):
    """공시 수집 결과: 최근 90일 공시 전체 목록 (선별·요약은 다음 단계 담당)."""

    bgn_de: date  # 조회 시작일 (as_of - 89일). 응답 값이 아니라 조회 조건 기록
    end_de: date  # 조회 종료일 (as_of, 오늘 포함)
    total_count: int  # DART 가 알려준 전체 건수 (합친 건수 검증용)
    items: list[Disclosure]  # 접수일 최신순, 같은 날은 접수번호 내림차순


# 정기보고서 종류: DART reprt_code → 분기 (사업보고서 = 4분기 자리)
ReprtCode = Literal["11013", "11012", "11014", "11011"]
FsDiv = Literal["CFS", "OFS"]  # CFS 연결 / OFS 별도


class ReportPeriod(BaseModel):
    """정기보고서 기간 하나 (사업연도 + 보고서 종류)."""

    bsns_year: int  # 사업연도 (12월 결산 기준)
    reprt_code: ReprtCode  # 11013 1분기 / 11012 반기 / 11014 3분기 / 11011 사업보고서
    quarter: int = Field(ge=1, le=4)  # reprt_code 에서 결정 (사업보고서 = 4)


class FinancialRow(BaseModel):
    """재무제표 한 행 (DART fnlttSinglAcntAll.json 의 list[] 한 행). 값은 원천 그대로, 금액만 int(원)."""

    sj_div: str  # BS 재무상태표 / IS 손익계산서 / CIS 포괄손익계산서 / CF 현금흐름표
    sj_nm: str
    account_id: str  # 표준계정코드 (예: ifrs-full_Revenue)
    account_nm: str  # 계정명 원문
    account_detail: str | None = None
    ord: int  # 계정 표시 순서
    thstrm_nm: str | None = None  # 당기명 (예: "제 58 기 3분기")
    thstrm_amount: int | None = None  # 당기 (분·반기 손익은 3개월, 그 외는 누적·연간)
    thstrm_add_amount: int | None = None  # 당기 누적 (분·반기 손익만)
    frmtrm_amount: int | None = None  # 전기
    frmtrm_q_amount: int | None = None  # 전기 동분기 (분·반기 보고서만)
    frmtrm_add_amount: int | None = None  # 전기 누적 (분·반기 손익만)
    bfefrmtrm_amount: int | None = None  # 전전기 (사업보고서만)
    currency: str | None = None


class FinancialReport(BaseModel):
    """보고서 1개 = DART 호출 1회(연결 또는 별도)의 결과."""

    bsns_year: int
    reprt_code: ReprtCode
    quarter: int = Field(ge=1, le=4)
    fs_div: FsDiv  # 실제로 데이터를 받은 쪽 (연결 우선, 없으면 별도)
    rcept_no: str = Field(pattern=r"^\d{14}$")
    rows: list[FinancialRow]  # 응답 순서 그대로 (자본변동표 SCE 는 뺌)


class MissingReport(BaseModel):
    """받으려 했으나 못 받은 보고서."""

    bsns_year: int
    reprt_code: ReprtCode
    reason: Literal["미제출", "조회 실패"]


class FinancialData(BaseModel):
    """재무 수집 결과: 2·5·6장을 만드는 데 필요한 정기보고서 원천 행 (계정 매핑·계산은 정제 단계)."""

    latest: ReportPeriod  # 가장 최근 제출된 정기보고서 (2장 "기준 분기")
    quarters: list[ReportPeriod]  # 5장용 최근 8개 분기, 오래된 순
    annual: ReportPeriod  # 6장용 사업보고서 (당기·전기·전전기 3개년 포함)
    reports: list[FinancialReport]  # 실제로 받은 보고서, 오래된 순
    missing: list[MissingReport] = Field(default_factory=list)


class QuarterResult(BaseModel):
    """[분기 실적 계산] 출력: 분기 1개의 단독 실적 (function_spec/분기실적계산.md).

    금액은 원 단위 int 그대로 (억원 변환은 조립 단계). 못 구한 값은 None → 조립 단계에서 N/A.
    """

    bsns_year: int
    quarter: int = Field(ge=1, le=4)
    revenue: int | None = None  # 매출액 (3개월)
    operating_income: int | None = None  # 영업이익 (3개월)
    net_income_owners: int | None = None  # 지배주주순이익 (3개월)
    operating_margin: float | None = None  # 영업이익률 (%), 소수 2자리


class AnnualStatements(BaseModel):
    """[3개년 재무제표 추출] 출력: 6장 20개 항목 × 3개년 (function_spec/3개년재무제표추출.md).

    금액은 원 단위 int 그대로 (억원 변환은 조립 단계). 못 찾은 값은 None → 조립 단계에서 N/A.
    """

    years: list[int] = Field(min_length=3, max_length=3)  # [전전기, 전기, 당기] 사업연도
    fs_div: FsDiv  # 연결/별도 (6장 표기용)
    rcept_no: str = Field(pattern=r"^\d{14}$")  # 사업보고서 접수번호 (8장 출처용)
    # 항목명(예: "매출액") → [전전기, 전기, 당기] 금액
    items: dict[str, list[int | None]]


class ReportContext(BaseModel):
    """수집 컨텍스트: 수집기 3종 결과를 한곳에 모은 것 (리서치 루프 에디터 ①의 입력).

    - 수집 실패도 그대로 담는다 (status/error 유지) → 에디터가 빠진 근거를 알고 작업을 만든다
    - 필드 타입이 수집기별로 정해져 있어, 시세 자리에 공시 결과가 들어오면 검증에서 막힌다
    """

    company: CompanyId
    as_of: date  # 리포트 기준일 (수집기에 넘긴 날짜, 없으면 수집한 날의 KST 날짜)
    market: SourceResult[MarketData]  # 시세 (KRX)
    disclosure: SourceResult[DisclosureList]  # 최근 90일 공시 목록 (DART)
    financial: SourceResult[FinancialData]  # 정기보고서 재무제표 (DART)
    # 실적 발표일 D0: 최신 정기보고서 분기의 최초 잠정실적 공시일 (뉴스 검색 기간 D0 ~ D0+7 기준)
    # 잠정실적이 없거나 재무 수집 실패·조회 실패면 None (function_spec/실적발표일.md)
    earnings_date: date | None = None
    # 8개 분기 단독 실적 + 영업이익률, 오래된 순 (2장 최근 분기·5장 8분기 추이)
    # 재무 수집 data 가 없으면 None (function_spec/분기실적계산.md)
    quarterly: list[QuarterResult] | None = None
    # 6장 3개년 재무제표 20개 항목. 재무 data 가 없거나 사업보고서를 못 받았으면 None
    # (function_spec/3개년재무제표추출.md)
    annual: AnnualStatements | None = None


# ───────────────────────── 숫자 섹션 1·2·5·6·7장 (function_spec/숫자섹션.md) ─────────────────────────

CellUnit = Literal["원", "억원", "배", "%"]
# 재무 표 기준: 그 표를 만든 보고서가 모두 연결이면 "연결", 모두 별도면 "별도", 섞이면 "연결·별도 혼재"
FsLabel = Literal["연결", "별도", "연결·별도 혼재"]


class Cell(BaseModel):
    """표·카드의 칸 하나 = 보일 값 + 단위. 값이 없으면 value=None 이고 na_reason 에 사유."""

    value: int | float | None
    unit: CellUnit
    na_reason: str | None = None
    # 화면에 보일 글자 (build_number_sections 가 장별 규칙으로 채움 → 조립은 이 글자를 그대로 찍는다)
    #   1·2장 카드: 1조원 이상 조 단위 (예: "104.62조원") / 5·6장 표: 숫자만 (예: "1,046,155", 단위는 표 머리)
    #   값이 없으면 "N/A"
    text: str = ""


class Section1(BaseModel):
    """1장 시세 카드 10개. 시세 수집이 실패하면 base_date 없이 10칸 모두 N/A."""

    base_date: date | None
    # PER·PBR·EPS·BPS 의 결산 연도 (KRX 는 기준일 종가 ÷ 최근 결산 EPS·BPS). 재무 수집 실패면 None
    fiscal_year: int | None = None
    cards: dict[
        str, Cell
    ]  # 순서 고정: 종가·시가·시가총액·PER·PBR·EPS·BPS·배당수익률·52주 최고·최저
    high_52w_date: date | None = None
    low_52w_date: date | None = None


class Section2(BaseModel):
    """2장 최근 실적 요약: financial.latest 분기의 단독 실적."""

    period_label: str | None  # 예: "2026년 3분기 보고서 기준". 재무 수집 실패면 None
    fs_label: FsLabel | None = None  # 연결/별도 (그 분기 보고서 기준). 재무 수집 실패면 None
    revenue: Cell
    operating_income: Cell
    net_income_owners: Cell
    operating_margin: Cell


class QuarterRow(BaseModel):
    """5장 한 분기 (차트·표 한 칸)."""

    label: str  # 예: "2025.4Q"
    revenue: Cell
    operating_income: Cell
    operating_margin: Cell


class Section5(BaseModel):
    """5장 8분기 추이, 오래된 순. 재무 수집 실패면 빈 목록."""

    quarters: list[QuarterRow]
    fs_label: FsLabel | None = None  # 8개 분기 보고서의 연결/별도. 섞이면 "연결·별도 혼재"


class Section6(BaseModel):
    """6장 3개년 재무제표. 묶음마다 항목명 → [전전기, 전기, 당기] 칸."""

    years: list[int] | None
    fs_label: Literal["연결", "별도"] | None
    income: dict[str, list[Cell]]  # 손익계산서
    balance: dict[str, list[Cell]]  # 재무상태표
    cash_flow: dict[str, list[Cell]]  # 현금흐름표


class DisclosureItem(BaseModel):
    """7장 공시 한 줄."""

    date: date
    title: str  # 공시명 원문
    summary: str  # "{종류} · {제출인}" (+ " (정정)")
    url: str


class Section7(BaseModel):
    """7장 최근 주요 공시 (최대 10건, 최신순). 0건·실패면 items=[] + na_reason."""

    items: list[DisclosureItem] = Field(max_length=10)
    na_reason: str | None = None


class NumberSections(BaseModel):
    """숫자 섹션 1·2·5·6·7장. 0장 작성·논리 검증·조립이 이 값 하나를 같이 쓴다."""

    section1: Section1
    section2: Section2
    section5: Section5
    section6: Section6
    section7: Section7


# ───────────────────────── 리서치 루프 (function_spec/에디터1.md) ─────────────────────────

Section = Literal[3, 4]  # 작업이 채울 장. 0장은 3·4장을 바탕으로 쓰므로 대상 아님


# 체크리스트 항목 이름 (에디터 ① CHECKLIST 의 3항목). 작업 하나는 항목 하나만 맡는다 (에디터2 결정 5)
# 3장 항목은 "실적 원인" → "이상 신호 원인" 으로 바뀌었다 (에디터1 결정 16)
ChecklistItem = Literal["이상 신호 원인", "투자 포인트", "리스크"]
# 항목 → 채울 장. section 은 LLM 이 아니라 코드가 이 표로 정한다 (item 과 어긋나지 않게)
SECTION_OF: dict[str, int] = {"이상 신호 원인": 3, "투자 포인트": 4, "리스크": 4}


class Task(BaseModel):
    """에디터 ① → 작업자로 넘기는 작업 1개. 날짜·기간 같은 사실은 넣지 않는다 (작업자가 context 에서 읽음)."""

    id: str  # 코드가 매긴다 (LLM이 만들지 않음). 예: "r1-t3"
    question: str
    item: ChecklistItem  # 이 작업이 메우는 체크리스트 항목 (작업 하나 = 항목 하나)
    section: Section | None = None  # 채울 장. 비워 두면 item 에서 코드가 채운다
    clue: str
    done_criteria: str
    retry_of: str | None = None  # 실패 작업을 다시 맡길 때 원래 작업 id
    feedback: str | None = None  # 그때 실패 사유

    @model_validator(mode="after")
    def _section_from_item(self) -> "Task":
        """section 은 item 에서 정한다. 따로 넣었는데 item 과 다르면 오류 (이상 신호 원인=3장, 나머지=4장)."""
        expected = SECTION_OF[self.item]
        if self.section is None:
            self.section = expected
        elif self.section != expected:
            raise ValueError(f"item '{self.item}' 은 {expected}장인데 section={self.section}")
        return self


class Source(BaseModel):
    """근거의 출처 (코드가 도구 결과에서 채움, LLM 이 쓰지 않음). 8장 출처 목록에 그대로 쓰인다."""

    type: Literal["news", "disclosure"]
    title: str  # 기사 제목 / 공시명
    url: str | None = None  # 뉴스 URL
    published_date: date | None = None  # 기사 발행일
    rcept_no: str | None = None  # 공시 접수번호


class Evidence(BaseModel):
    """통과한 근거 1개 (에디터 ②가 뽑고 ③이 state.evidence 에 덧붙임, function_spec/에디터2.md).

    에디터 ①은 item 으로 체크리스트 항목을 구분하고 claim·quote·source 로 충족 여부를 판단한다.
    """

    task_id: str  # 어느 작업에서 나왔나 (코드)
    section: Section  # 채울 장 (코드, Task.section)
    item: ChecklistItem  # 어느 체크리스트 항목의 근거인지 (코드, Task.item 복사)
    claim: str  # 근거가 말하는 핵심 한두 문장 (LLM)
    quote: str  # 도구 결과 원문 그대로 1~3문장 (LLM)
    source: Source  # (코드)


class FailedTask(BaseModel):
    """실패 1건 = 다음 라운드 재할당 재료 (function_spec/에디터2.md).

    reason 은 "{무엇을 시도했나}: {왜 실패했나}" 형식이고 시도 부분은 코드가 붙인다.
    """

    task_id: str  # → 새 작업의 retry_of
    section: Section  # → 새 작업도 같은 장
    item: ChecklistItem  # → 새 작업도 같은 체크리스트 항목
    question: str  # 원래 질문 → 새 질문을 다시 만들 재료
    reason: str  # → 새 작업의 feedback


class CheckItem(BaseModel):
    """체크리스트 한 항목을 LLM이 채운 결과."""

    section: Section
    item: ChecklistItem  # 항목 이름 고정 (코드가 이 이름으로 충족 여부를 센다, 에디터1 결정 21)
    met: bool  # 충족 여부
    reason: str  # 그렇게 판단한 이유


class SectionLine(BaseModel):
    """3·4장 1줄 (0장 SummaryLine 과 같은 모양). 숫자 섹션에 칸이 있는 숫자는 코드가 넣는다."""

    template: (
        str  # LLM 초안: 칸 숫자 자리에 {칸 이름} (논리 검증이 칸에서 온 숫자와 직접 쓴 숫자를 구분)
    )
    text: str  # 코드가 {칸 이름}을 값+단위로 바꾼 완성 문장 (0장 입력·CLI·조립은 이것을 쓴다)


class Sections(BaseModel):
    """3·4장 서술 (function_spec/3·4장작성.md). 개수는 코드가 검사한다 (틀리면 작성 실패로 본다).

    문장마다 근거(task_id·출처)는 연결하지 않는다 (결정 4).
    """

    news_summary: list[SectionLine] = Field(min_length=5, max_length=5)  # 3장 뉴스 종합 5줄
    investment_points: list[SectionLine] = Field(min_length=3, max_length=3)  # 4장 투자 포인트 3개
    risks: list[SectionLine] = Field(min_length=3, max_length=3)  # 4장 리스크 3개


class SummaryLine(BaseModel):
    """0장 총평 1줄 (function_spec/0장작성.md). 숫자는 LLM 이 아니라 코드가 넣는다."""

    template: str  # LLM 초안: 숫자 자리에 {칸 이름} (논리 검증이 어느 칸을 썼는지 본다)
    text: str  # 코드가 {칸 이름}을 값+단위로 바꾼 완성 문장


class Summary(BaseModel):
    """0장 총평 3줄: 실적 · 흐름 · 쟁점."""

    performance: SummaryLine
    trend: SummaryLine
    issue: SummaryLine


def merge_results(left: list | None, right: list | None) -> list:
    """results reducer: 작업자 결과는 이어 붙이고, None 이 오면 비운다 (③ 덧붙임이 라운드 끝에 비움)."""
    if right is None:
        return []
    return (left or []) + right


class ResearchState(BaseModel):
    """리서치 루프 그래프 상태. context 는 읽기 전용 (근거는 evidence 에 따로 쌓는다)."""

    context: ReportContext
    round: int = 0  # 마친 조사 라운드 수, 최대 2
    tasks: list[Task] = Field(default_factory=list)  # 이번 라운드 작업 (최대 6)
    evidence: list[Evidence] = Field(default_factory=list)  # 통과 근거 누적 (③이 덧붙임)
    failed: list[FailedTask] = Field(default_factory=list)  # 실패 작업 + 사유
    # 직전 검수에서 탈락한 도구 결과 수 (표시용). 답을 찾은 작업의 탈락은 failed 에 없어서 따로 센다
    rejected: int = 0
    sufficient: bool = False
    # 에디터 ① 판정 표시용 (에디터1 결정 21·23)
    shortage: list[str] = Field(default_factory=list)  # 근거가 부족한 항목과 이유
    judge_failed: bool = False  # 에디터 ① LLM 호출 실패
    # 작업자 결과를 모으는 칸 (function_spec/작업자.md). 병렬 작업자 결과를 이어 붙인다 (reducer)
    # 에디터 ②가 작업별로 검수한 뒤 ③이 evidence/failed 로 옮기고 비운다
    results: Annotated[list["WorkerResult"], merge_results] = Field(default_factory=list)
    # 루프가 끝난 뒤 3·4장 작성 결과 (function_spec/3·4장작성.md). 작성 실패면 None
    sections: Sections | None = None
    # 숫자 섹션 (function_spec/숫자섹션.md). CLI 가 그래프 전에 넣는 읽기 전용 입력 → 0장 작성이 읽는다
    numbers: NumberSections | None = None
    # 0장 총평 (function_spec/0장작성.md). 작성하지 않았거나 실패면 None
    summary: Summary | None = None


class EditorResult(BaseModel):
    """에디터 ① 출력. 그래프가 상태에 반영한다."""

    sufficient: bool
    checklist: list[CheckItem] = Field(default_factory=list)
    tasks: list[Task] = Field(default_factory=list, max_length=6)
    shortage: list[str] = Field(default_factory=list)  # 근거가 부족한 항목과 이유 (코드 판정)
    judge_failed: bool = False  # LLM 호출 실패 ("작업 없음"과 구분)


# ───────────────────────── 작업자 도구: 뉴스 검색 (function_spec/뉴스검색도구.md) ─────────────────────────


class NewsArticle(BaseModel):
    """Tavily search 상위 1개 기사 + extract 본문."""

    title: str
    url: str
    published_date: date | None = None  # Tavily 응답 그대로 (없거나 못 읽으면 None)
    score: float  # Tavily 관련도 점수
    snippet: str  # Tavily search 의 요약(content)
    raw_content: str | None = None  # Tavily extract 본문. 추출 실패면 None


class NewsSearchResult(BaseModel):
    """뉴스 검색 도구 출력. 예외 대신 status + error 로 성공/실패를 알린다."""

    query: str | None = None  # 기업명이 들어간 최종 검색어 (빈 검색어면 None)
    bgn_de: date | None = None  # 검색 기간 시작 = D0 (D0 가 없으면 None)
    end_de: date | None = None  # 검색 기간 끝 = min(D0 + 7, as_of)
    status: Status
    article: NewsArticle | None = None
    error: str | None = None


# ───────────────────────── 작업자 도구: 공시 원문 발췌 (function_spec/공시원문검색.md) ─────────────────────────

ExcerptMethod = Literal["whole", "embedding", "keyword"]  # 통째 / 임베딩 순위 / 키워드 빈도 순위


class DisclosureExcerpt(BaseModel):
    """공시 원문 발췌 도구 출력. 예외 대신 status + error 로 성공/실패를 알린다."""

    rcept_no: str
    focus: str
    status: Literal["success", "empty", "error"]
    method: ExcerptMethod | None = None
    total_chars: int | None = None  # 태그를 지운 원문 텍스트 길이
    text: str | None = None  # 발췌문 (통째면 원문 텍스트 전체)
    chunk_indices: list[int] = Field(default_factory=list)  # 쓴 조각 번호 (원래 순서). 통째면 []
    error: str | None = None


# ───────────────────────── 작업자 에이전트 (function_spec/작업자.md) ─────────────────────────

ToolResult = NewsSearchResult | DisclosureExcerpt  # 도구 결과 원문 (도구 스펙의 출력 그대로)


class WorkerResult(BaseModel):
    """작업자 1명의 결과 묶음 = 작업자 서브그래프의 종착 결과. ResearchState.results 의 한 칸.

    작업자는 근거를 정리·요약하지 않는다. 도구 결과 원문을 호출 순서대로 그대로 담는다.
    """

    task: Task  # 에디터 ①이 만든 작업 그대로
    status: Literal["done", "error"]  # error = 작업자 LLM 호출 실패
    tool_results: list[ToolResult] = Field(default_factory=list)
    error: str | None = None


ResearchState.model_rebuild()  # results 의 "WorkerResult" 문자열 참조를 실제 클래스로 연결


class ReportInput(BaseModel):
    """[리포트 조립] 입력 (function_spec/리포트조립.md).

    ResearchState 를 그대로 받지 않는 이유: 리서치 루프를 건너뛰면(실적 발표일 없음·--no-research)
    ResearchState 가 없다. 그때도 숫자 섹션으로 PDF 를 만들고 0·3·4장은 N/A + 사유로 둔다.
    """

    context: ReportContext  # 머리말 · 8장 수집 출처
    numbers: NumberSections  # 1·2·5·6·7장
    sections: Sections | None = None  # 3·4장 (None 이면 N/A + 사유)
    summary: Summary | None = None  # 0장 (None 이면 N/A + 사유)
    evidence: list[Evidence] = Field(default_factory=list)  # 8장 리서치 출처 (최종 근거만)
    skip_reason: str | None = (
        None  # 리서치 루프를 건너뛴 이유 ("실적 발표일 없음" · "--no-research")
    )
