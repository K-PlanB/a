"""병렬 수집(collect_all)과 CLI 출력 단위 테스트 (네트워크 없음)."""

import threading
from datetime import date, datetime

import pytest
from pydantic import ValidationError

from src import cli, collect
from src.collect import build_report_context, collect_all
from src.collectors.disclosure import collect_disclosures
from src.number_sections import build_number_sections
from src.report import render_html
from src.schemas import (
    CompanyId,
    Disclosure,
    DisclosureList,
    ReportContext,
    ReportInput,
    SourceResult,
)

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
NOW = datetime(2026, 11, 16, 9, 0, tzinfo=collect.KST)


def ok(source="x", data=None, error=None):
    return SourceResult(source=source, collected_at=NOW, status="success", data=data, error=error)


@pytest.mark.spec("병렬 수집: 수집기 3종을 동시에 실행")
def test_collectors_run_concurrently():
    # 세 수집기가 서로를 기다린다 → 셋 다 동시에 실행될 때만 통과 (순차면 2초 뒤 BrokenBarrierError)
    barrier = threading.Barrier(3, timeout=2)

    def slow(name):
        def fn(company, as_of):
            barrier.wait()
            return ok(source=name)

        return fn

    r = collect_all(
        SAMSUNG,
        collectors={"market": slow("m"), "disclosure": slow("d"), "financial": slow("f")},
    )
    assert [x.status for x in r.values()] == ["success"] * 3


@pytest.mark.spec("병렬 수집: 기본 수집기는 시세(market)·공시(disclosure)·재무(financial)")
def test_default_collectors():
    from src.collectors.disclosure import collect_disclosures
    from src.collectors.financial import collect_financials
    from src.collectors.market import collect_market

    assert collect.COLLECTORS == {
        "market": collect_market,
        "disclosure": collect_disclosures,
        "financial": collect_financials,
    }


@pytest.mark.spec("병렬 수집: 같은 company·as_of가 모든 수집기에 전달")
def test_same_inputs_passed():
    seen = []

    def rec(company, as_of):
        seen.append((company.ticker, as_of))
        return ok()

    collect_all(SAMSUNG, date(2026, 11, 16), collectors={"a": rec, "b": rec})
    assert seen == [("005930", date(2026, 11, 16))] * 2


@pytest.mark.spec("병렬 수집: 한 수집기가 예외를 던져도 나머지 결과 유지")
def test_one_collector_raises_others_kept():
    secret = "fake-dart-key-0123456789abcdef"

    def boom(company, as_of):
        raise RuntimeError(f"unexpected {secret}")

    r = collect_all(SAMSUNG, collectors={"market": boom, "disclosure": lambda c, a: ok()})
    assert r["market"].status == "error"
    assert secret not in r["market"].error  # 예외 메시지는 비밀값이 섞일 수 있어 넣지 않음
    assert r["disclosure"].status == "success"


@pytest.mark.spec("CLI: 기업명 → 식별 후 시세·공시·재무 결과 출력")
def test_cli_prints_three_results(monkeypatch, capsys):
    items = [
        Disclosure(
            rcept_no=f"2026111300{i:04d}",
            rcept_dt=date(2026, 11, 13),
            report_nm="x",
            flr_nm="삼성전자",
            category=cat,
            remarks="",
            is_correction=False,
            url="u",
        )
        for i, cat in enumerate(["지분공시", "지분공시", "기타"])
    ]
    dl = DisclosureList(
        bgn_de=date(2026, 8, 19), end_de=date(2026, 11, 16), total_count=3, items=items
    )
    failed = SourceResult(source="KRX (pykrx)", collected_at=NOW, status="empty", error="KRX 오류")
    monkeypatch.setattr(cli, "resolve_company", lambda name: SAMSUNG)
    fin_failed = SourceResult(
        source="DART OpenAPI (fnlttSinglAcntAll)",
        collected_at=NOW,
        status="empty",
        error="DART 오류",
    )
    # CLI 는 build_report_context(안에서 collect_all) 결과를 출력한다
    monkeypatch.setattr(
        cli,
        "build_report_context",
        lambda c: ReportContext(
            company=c,
            as_of=date(2026, 11, 16),
            market=failed,
            disclosure=ok(data=dl),
            financial=fin_failed,
        ),
    )
    assert cli.main(["삼성전자", "--no-research"]) == 0
    out = capsys.readouterr().out
    # 시세가 실패해도 공시 결과는 나온다
    assert "시세: empty (KRX 오류)" in out
    assert "공시: 최근 90일 3건 (지분공시 2 · 기타 1) → prac_json/ 저장" in out
    assert "재무: empty (DART 오류)" in out


@pytest.mark.spec("CLI: partial 결과면 [주의: 사유]를 함께 출력")
def test_cli_disclosure_partial_warning():
    dl = DisclosureList(
        bgn_de=date(2026, 8, 19), end_de=date(2026, 11, 16), total_count=0, items=[]
    )
    line = cli._disclosure_line(ok(data=dl, error="유형 분류 일부 실패: D"))
    assert "[주의: 유형 분류 일부 실패: D]" in line


def _empty_dl():
    return DisclosureList(
        bgn_de=date(2026, 8, 19), end_de=date(2026, 11, 16), total_count=0, items=[]
    )


@pytest.mark.spec("수집 컨텍스트: 3종 결과를 ReportContext 한곳에 모은다")
def test_report_context_collects_three():
    dl = _empty_dl()
    failed = SourceResult(source="KRX", collected_at=NOW, status="error", error="KRX 오류")
    ctx = build_report_context(
        SAMSUNG,
        date(2026, 11, 16),
        collectors={
            "market": lambda c, a: failed,
            "disclosure": lambda c, a: ok(data=dl),
            "financial": lambda c, a: ok(),
        },
    )
    assert isinstance(ctx, ReportContext)
    assert ctx.company == SAMSUNG and ctx.as_of == date(2026, 11, 16)
    # 실패한 수집도 빠지지 않고 상태·사유 그대로 담긴다 (에디터가 부족한 근거를 판단)
    assert (ctx.market.status, ctx.market.error) == ("error", "KRX 오류")
    assert ctx.disclosure.data == dl
    assert ctx.financial.status == "success"


@pytest.mark.spec("수집 컨텍스트: as_of 없으면 오늘(KST) 날짜 기록")
def test_report_context_default_as_of():
    ctx = build_report_context(
        SAMSUNG, collectors={k: (lambda c, a: ok()) for k in ("market", "disclosure", "financial")}
    )
    assert ctx.as_of == datetime.now(collect.KST).date()


@pytest.mark.spec("수집 컨텍스트: 수집기 결과 타입이 자리와 다르면 거부")
def test_report_context_rejects_wrong_type():
    with pytest.raises(ValidationError):
        build_report_context(
            SAMSUNG,
            collectors={
                "market": lambda c, a: ok(data=_empty_dl()),  # 시세 자리에 공시 목록
                "disclosure": lambda c, a: ok(),
                "financial": lambda c, a: ok(),
            },
        )


@pytest.mark.spec("공시 0건은 '공시 없음', 못 받으면 '수집 실패'로 리포트·CLI 까지 구분")
@pytest.mark.parametrize(
    "code, status, reason",
    [("013", "empty", "최근 90일 공시 없음"), ("020", "error", "공시 수집 실패")],
)
def test_no_disclosure_vs_failure(monkeypatch, code, status, reason):
    monkeypatch.setenv("DART_API_KEY", "fake-key")
    disc = collect_disclosures(SAMSUNG, fetch=lambda p: {"status": code}, cache=None, save_dir=None)
    failed = SourceResult(source="x", collected_at=NOW, status="error")
    ctx = build_report_context(
        SAMSUNG,
        collectors={
            "market": lambda c, a: failed,
            "disclosure": lambda c, a: disc,
            "financial": lambda c, a: failed,
        },
    )
    assert build_number_sections(ctx).section7.na_reason == reason
    assert cli._disclosure_line(ctx.disclosure).startswith(f"공시: {status} (")


@pytest.mark.spec("시세·재무: 없음과 실패를 리포트 모든 자리와 CLI 사유에서 구분")
@pytest.mark.parametrize("market_status", ["empty", "error"])
@pytest.mark.parametrize("financial_status", ["empty", "error"])
def test_absent_vs_failed(market_status, financial_status):
    def got(status):
        return lambda c, a: SourceResult(source="x", collected_at=NOW, status=status)

    ctx = build_report_context(
        SAMSUNG,
        collectors={
            "market": got(market_status),
            "disclosure": got("error"),
            "financial": got(financial_status),
        },
    )
    market = {"empty": "시세 자료 없음", "error": "시세 수집 실패"}[market_status]
    fin = {"empty": "정기보고서 없음", "error": "재무 수집 실패"}[financial_status]

    ns = build_number_sections(ctx)
    assert {c.na_reason for c in ns.section1.cards.values()} == {market}
    assert ns.section2.revenue.na_reason == fin
    assert {c.na_reason for cells in ns.section6.income.values() for c in cells} == {fin}
    assert cli._skip_reason(ctx) == fin

    html = render_html(ReportInput(context=ctx, numbers=ns, skip_reason=fin))
    body = {n: html.split(f'<section id="s{n}"')[1].split("</section>")[0] for n in (1, 2, 5, 6)}
    for n, text in body.items():
        mine = market if n == 1 else fin
        others = {"시세 자료 없음", "시세 수집 실패", "정기보고서 없음", "재무 수집 실패"} - {mine}
        assert mine in text, n
        assert not any(x in text for x in others), n
    assert f'<p class="basis">{market}' in body[1]
    assert f'<p class="basis">{fin}' in body[2]
