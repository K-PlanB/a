"""수집 단계: 수집기들을 병렬로 실행해 수집 컨텍스트로 모은다.

흐름(design.md): 기업명 → 3종 병렬 수집(시세·공시·재무) → 수집 컨텍스트.
뉴스는 수집 단계에서 받지 않는다 → LangGraph 리서치 루프의 작업자 뉴스 검색이 찾는다.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from zoneinfo import ZoneInfo

from src.annual import extract_annual
from src.collectors.disclosure import collect_disclosures
from src.collectors.financial import collect_financials
from src.collectors.market import collect_market
from src.earnings_date import find_earnings_date
from src.quarterly import compute_quarterly
from src.schemas import CompanyId, FinancialData, ReportContext, SourceResult

KST = ZoneInfo("Asia/Seoul")

Collector = Callable[[CompanyId, date | None], SourceResult]
EarningsFinder = Callable[[CompanyId, FinancialData], date | None]

# 수집 컨텍스트의 키 → 수집기. 순서는 결과 dict 순서(CLI 출력 순서)가 된다
COLLECTORS: dict[str, Collector] = {
    "market": collect_market,  # 시세 (KRX)
    "disclosure": collect_disclosures,  # 공시 목록 (DART)
    "financial": collect_financials,  # 재무제표 (DART)
}


def collect_all(
    company: CompanyId,
    as_of: date | None = None,
    *,
    collectors: dict[str, Collector] | None = None,
) -> dict[str, SourceResult]:
    """모든 수집기를 동시에 실행하고 {이름: SourceResult} 로 돌려준다.

    - 수집기마다 스레드 하나: 대부분 시간이 네트워크 대기라 스레드로 충분하다
    - 수집기는 원래 예외를 던지지 않지만(스펙), 만에 하나 던져도 그 수집기만 error 로 바꾸고
      나머지 결과는 그대로 살린다 (design.md: 수집 하나가 실패해도 나머지로 보고서 생성)
    - collectors 는 테스트 주입용. 운영 코드에서는 COLLECTORS 를 쓴다
    """
    collectors = COLLECTORS if collectors is None else collectors
    if not collectors:
        return {}

    with ThreadPoolExecutor(max_workers=len(collectors)) as pool:
        # 1) 전부 먼저 출발시킨다 → 동시에 실행됨
        futures = {name: pool.submit(fn, company, as_of) for name, fn in collectors.items()}
        # 2) 출발 순서대로 결과를 모은다 (기다리는 순서만 정해질 뿐 실행은 이미 병렬)
        results: dict[str, SourceResult] = {}
        for name, future in futures.items():
            try:
                results[name] = future.result()
            except Exception as e:  # noqa: BLE001 — 한 수집기 실패가 다른 수집기를 막지 않게
                results[name] = SourceResult(
                    source=name,
                    collected_at=datetime.now(KST),
                    status="error",
                    error=f"수집기 예외: {type(e).__name__}",  # 메시지는 비밀값이 섞일 수 있어 넣지 않음
                )
    return results


def build_report_context(
    company: CompanyId,
    as_of: date | None = None,
    *,
    collectors: dict[str, Collector] | None = None,
    find_d0: EarningsFinder = find_earnings_date,
) -> ReportContext:
    """3종을 병렬 수집한 뒤 ReportContext 하나로 묶는다 (에디터에 넘기는 값).

    - collect_all 결과의 키(market·disclosure·financial)가 그대로 ReportContext 필드가 된다
    - 실패한 수집도 빼지 않고 담는다 → 에디터가 status·error 를 보고 부족한 근거를 판단한다
    - 3종 수집 직후 실적 발표일(D0)을 찾아 함께 담는다 (재무 결과가 필요해 병렬 수집 뒤에 실행)
    - 이어서 8개 분기 단독 실적·영업이익률을 계산해 담는다 (2장·5장, function_spec/분기실적계산.md)
    - 6장 3개년 재무제표 20개 항목도 골라 담는다 (function_spec/3개년재무제표추출.md)
    - 세 작업(D0·분기 실적·3개년)은 서로 독립이고 차례대로 실행한다. 원천 행은 버리지 않는다
    - collectors·find_d0 는 테스트 주입용 (collectors 는 3종 키가 모두 있어야 한다)
    """
    results = collect_all(company, as_of, collectors=collectors)
    fin = results["financial"].data
    # 재무 수집이 실패해 data 가 없으면 접수일을 모르므로 D0 도 찾지 않는다
    earnings_date = find_d0(company, fin) if isinstance(fin, FinancialData) else None
    # 분기 실적 계산은 D0 찾기 다음 단계. 재무 data 가 없으면 계산할 원천이 없어 None
    quarterly = compute_quarterly(fin) if isinstance(fin, FinancialData) else None
    # 3개년 추출: 사업보고서 1장에서 값만 고른다. 재무 data 가 없으면 None
    annual = extract_annual(fin) if isinstance(fin, FinancialData) else None
    return ReportContext(
        company=company,
        as_of=as_of or datetime.now(KST).date(),  # 수집기와 같은 규칙으로 기준일 기록
        **results,
        earnings_date=earnings_date,
        quarterly=quarterly,
        annual=annual,
    )
