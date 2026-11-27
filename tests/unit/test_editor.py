"""에디터 ① 단위 테스트 (function_spec/에디터1.md). 가짜 LCEL 체인 주입, 네트워크 없음."""

import logging
from datetime import date, datetime

import pytest
from langchain_core.runnables import RunnableLambda
from pydantic import ValidationError

from src import editor
from src.editor import (
    EditorOutput,
    build_editor_input,
    editor_plan,
    goes_to_summary,
    needs_research,
)
from src.schemas import (
    CompanyId,
    Disclosure,
    DisclosureList,
    Evidence,
    FailedTask,
    FinancialData,
    FinancialReport,
    FinancialRow,
    ReportContext,
    ReportPeriod,
    ResearchState,
    Source,
    SourceResult,
    Task,
)

SAMSUNG = CompanyId(ticker="005930", corp_code="00126380", name="삼성전자")
NOW = datetime(2026, 11, 17, 9, 0)
Q3 = ReportPeriod(bsns_year=2026, reprt_code="11014", quarter=3)
FY = ReportPeriod(bsns_year=2025, reprt_code="11011", quarter=4)


def _disc(no, category):
    return Disclosure(
        rcept_no=f"2026111700000{no}",
        rcept_dt=date(2026, 11, 17),
        report_nm=f"공시{no}",
        flr_nm="삼성전자",
        category=category,
        remarks="",
        is_correction=False,
        url="https://dart.fss.or.kr",
    )


def _row():
    return FinancialRow(
        sj_div="IS",
        sj_nm="손익계산서",
        account_id="ifrs-full_Revenue",
        account_nm="매출액",
        ord=1,
        thstrm_amount=100,
    )


def make_context(*, earnings_date=date(2026, 10, 8), fin_status="success", disc_data=True):
    disclosures = DisclosureList(
        bgn_de=date(2026, 8, 20),
        end_de=date(2026, 11, 17),
        total_count=4,
        items=[
            _disc(1, "정기공시"),
            _disc(2, "주요사항보고"),
            _disc(3, "지분공시"),
            _disc(4, "기타"),
        ],
    )
    fin = FinancialData(
        latest=Q3,
        quarters=[Q3],
        annual=FY,
        reports=[
            FinancialReport(
                bsns_year=2026,
                reprt_code="11014",
                quarter=3,
                fs_div="CFS",
                rcept_no="20261116000001",
                rows=[_row(), _row()],
            )
        ],
    )
    return ReportContext(
        company=SAMSUNG,
        as_of=date(2026, 11, 17),
        market=SourceResult(
            source="krx", collected_at=NOW, status="error", error="KRX 로그인 실패"
        ),
        disclosure=SourceResult(
            source="dart",
            collected_at=NOW,
            status="success",
            data=disclosures if disc_data else None,
        ),
        financial=SourceResult(
            source="dart",
            collected_at=NOW,
            status=fin_status,
            data=fin,
            error="일부 미제출" if fin_status == "partial" else None,
        ),
        earnings_date=earnings_date,
    )


ITEMS = (("이상 신호 원인", 3), ("투자 포인트", 4), ("리스크", 4))


def checks(*unmet):
    """체크리스트 3항목. unmet 에 준 항목만 미충족."""
    return [
        {"section": s, "item": name, "met": name not in unmet, "reason": "근거 없음"}
        for name, s in ITEMS
    ]


def output(n_tasks=2, sufficient=False, checklist=None, **task_kw):
    return EditorOutput(
        checklist=checks("이상 신호 원인") if checklist is None else checklist,
        sufficient=sufficient,
        tasks=[
            {
                "question": f"질문{i}",
                "item": "이상 신호 원인" if i % 2 else "리스크",
                "clue": "단서",
                "done_criteria": "기준",
                **task_kw,
            }
            for i in range(1, n_tasks + 1)
        ],
    )


def evidence(item, url, task_id="r1-t1", quote="인용"):
    return Evidence(
        task_id=task_id,
        section=3 if item == "이상 신호 원인" else 4,
        item=item,
        claim="요약",
        quote=quote,
        source=Source(type="news", title=f"기사 {url}", url=url),
    )


def enough():
    """판정 기준(원인 2 · 투자 1 · 리스크 1)을 딱 채운 근거."""
    return [
        evidence("이상 신호 원인", "a"),
        evidence("이상 신호 원인", "b"),
        evidence("투자 포인트", "c", "r1-t2"),
        evidence("리스크", "d", "r1-t3"),
    ]


def last_tasks():
    return [
        Task(id=f"r1-t{i}", question=f"직전{i}", item=name, clue=f"단서{i}", done_criteria="기준")
        for i, (name, _) in enumerate(ITEMS, start=1)
    ]


def after_round1(ev=None, tasks=None, failed=()):
    return ResearchState(
        context=make_context(),
        round=1,
        evidence=enough() if ev is None else ev,
        tasks=last_tasks() if tasks is None else tasks,
        failed=list(failed),
    )


class FakeChain:
    """가짜 체인: 정해진 응답(또는 예외)을 차례로 돌려주고 호출 횟수를 센다."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0
        self.inputs = []

    def __call__(self, x):
        self.calls += 1
        self.inputs.append(x)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def runnable(self):
        return RunnableLambda(self)


def state(round=0, **ctx_kw):
    return ResearchState(context=make_context(**ctx_kw), round=round)


# ── build_editor_input ──────────────────────────────────────────


@pytest.mark.spec(
    "LLM 입력: 재무 reports[].rows(원천행)만 빼고 latest·quarters·annual·missing·보고서 메타는 남긴다"
)
def test_input_drops_financial_rows_only():
    fin = build_editor_input(state()).context["financial"]["data"]
    assert all("rows" not in r for r in fin["reports"])
    assert fin["reports"][0]["rcept_no"] == "20261116000001"  # 보고서 메타는 남음
    assert {"latest", "quarters", "annual", "missing"} <= fin.keys()


@pytest.mark.spec("LLM 입력: 공시는 정기공시·주요사항보고만")
def test_input_filters_disclosures():
    items = build_editor_input(state()).context["disclosure"]["data"]["items"]
    assert [d["category"] for d in items] == ["정기공시", "주요사항보고"]


@pytest.mark.spec("LLM 입력: 공시 data 가 없어도(수집 실패) 오류 없이 만든다")
def test_input_without_disclosure_data():
    assert build_editor_input(state(disc_data=False)).context["disclosure"]["data"] is None


@pytest.mark.spec("LLM 입력: 각 SourceResult 의 status·error 유지")
def test_input_keeps_status_error():
    ctx = build_editor_input(state(fin_status="partial")).context
    assert ctx["market"]["status"] == "error" and ctx["market"]["error"] == "KRX 로그인 실패"
    assert ctx["financial"]["status"] == "partial" and ctx["financial"]["error"] == "일부 미제출"


@pytest.mark.spec(
    "LLM 입력: company·as_of·market·earnings_date·quarterly·annual 그대로 + evidence·failed"
)
def test_input_keeps_other_fields():
    s = state(round=1)
    ev = Evidence(
        task_id="r1-t1",
        section=3,
        item="이상 신호 원인",
        claim="HBM 판매 증가",
        quote="기사A",
        source=Source(type="news", title="기사", url="https://x"),
    )
    fail = FailedTask(
        task_id="r1-t2", section=4, item="리스크", question="리스크는?", reason="뉴스 'q': 기간 밖"
    )
    s.evidence = [ev]
    s.failed = [fail]
    inp = build_editor_input(s)
    assert inp.round == 1
    assert {
        "company",
        "as_of",
        "market",
        "earnings_date",
        "quarterly",
        "annual",
    } <= inp.context.keys()
    assert inp.context["earnings_date"] == "2026-10-08"
    assert inp.evidence == [ev.model_dump(mode="json")]
    assert inp.evidence[0]["item"] == "이상 신호 원인"
    assert inp.failed == [fail.model_dump(mode="json")]


@pytest.mark.spec("LLM 입력: ReportContext 원본은 바꾸지 않는다 (읽기 전용)")
def test_input_does_not_mutate_context():
    s = state()
    build_editor_input(s)
    assert len(s.context.financial.data.reports[0].rows) == 2
    assert len(s.context.disclosure.data.items) == 4


# ── 관문 · 라운드 · 라우팅 ──────────────────────────────────────


@pytest.mark.spec("전제: earnings_date 가 None 이면 그래프 진입 전에 걸러 리서치 루프를 건너뛴다")
def test_needs_research_gate():
    assert needs_research(make_context()) is True
    assert needs_research(make_context(earnings_date=None)) is False


@pytest.mark.spec("round >= 3 → LLM 호출 0회, ④로")
def test_round_limit_no_llm():
    fake = FakeChain()
    r = editor_plan(state(round=3), chain=fake.runnable())
    assert fake.calls == 0
    assert r.tasks == [] and goes_to_summary(r)


@pytest.mark.spec("1라운드 → sufficient = False 고정, 작업 1개 이상")
def test_round1_forces_insufficient():
    fake = FakeChain(output(n_tasks=2, sufficient=True))  # LLM이 충분이라 해도
    r = editor_plan(state(round=0), chain=fake.runnable())
    assert r.sufficient is False
    assert len(r.tasks) == 2 and not goes_to_summary(r)


@pytest.mark.spec("2라운드 3항목 충족 + 출처 2·1·1 → ④로 (결정 21)")
@pytest.mark.parametrize("said", [True, False])
def test_round2_sufficient_goes_summary(said):
    out = output(0, sufficient=said, checklist=checks())
    r = editor_plan(after_round1(), chain=FakeChain(out).runnable())
    assert r.sufficient is True and r.tasks == [] and r.shortage == []
    assert goes_to_summary(r) and r.judge_failed is False


@pytest.mark.spec("충분 + 조건 충족이면 LLM 이 같이 준 작업은 안 돌림 (결정 21)")
def test_sufficient_drops_tasks():
    out = output(2, sufficient=True, checklist=checks())
    r = editor_plan(after_round1(), chain=FakeChain(out).runnable())
    assert r.sufficient is True and r.tasks == []


@pytest.mark.spec("조건을 채웠어도 LLM 이 부족하다며 작업을 주면 따름 (결정 21)")
def test_follow_llm_tasks_when_enough():
    out = output(2, sufficient=False, checklist=checks())
    r = editor_plan(after_round1(), chain=FakeChain(out).runnable())
    assert r.sufficient is False and len(r.tasks) == 2 and not goes_to_summary(r)


@pytest.mark.spec("2라운드 미충족 + 작업 있음 → 작업자로")
def test_round2_with_tasks_goes_worker():
    r = editor_plan(after_round1(), chain=FakeChain(output(3)).runnable())
    assert len(r.tasks) == 3 and not goes_to_summary(r)


# ── 작업 ───────────────────────────────────────────────────────


@pytest.mark.spec("작업 7개 이상 응답 → 앞 6개만")
def test_cut_to_six():
    r = editor_plan(state(), chain=FakeChain(output(n_tasks=8)).runnable())
    assert [t.question for t in r.tasks] == [f"질문{i}" for i in range(1, 7)]


@pytest.mark.spec("작업 id 는 코드가 r{라운드}-t{순번} 으로 매긴다")
def test_task_ids_by_code():
    r1 = editor_plan(state(round=0), chain=FakeChain(output(2)).runnable())
    r2 = editor_plan(after_round1(), chain=FakeChain(output(2)).runnable())
    assert [t.id for t in r1.tasks] == ["r1-t1", "r1-t2"]
    assert [t.id for t in r2.tasks] == ["r2-t1", "r2-t2"]


@pytest.mark.spec("Task 스키마: section 은 3·4만")
def test_section_only_3_4():
    # section 은 이제 LLM 이 아니라 코드가 item 에서 정한다 → item 이 세 항목 밖이면 막힌다
    with pytest.raises(ValidationError):
        EditorOutput.model_validate(
            {
                "checklist": [],
                "sufficient": False,
                "tasks": [{"question": "q", "item": "기타", "clue": "c", "done_criteria": "d"}],
            }
        )
    r = editor_plan(state(), chain=FakeChain(output(2)).runnable())
    assert {t.section for t in r.tasks} <= {3, 4}


@pytest.mark.spec(
    "작업 하나 = 체크리스트 항목 하나: LLM 은 item 을 쓰고 section 은 코드가 item 에서 정함"
)
def test_item_sets_section():
    r = editor_plan(state(), chain=FakeChain(output(2)).runnable())
    assert [(t.item, t.section) for t in r.tasks] == [("이상 신호 원인", 3), ("리스크", 4)]
    assert "section" not in EditorOutput.model_json_schema()["$defs"]["TaskDraft"]["properties"]
    # item 이 빠진 작업은 막힌다
    with pytest.raises(ValidationError):
        EditorOutput.model_validate(
            {
                "checklist": [],
                "sufficient": False,
                "tasks": [{"question": "q", "clue": "c", "done_criteria": "d"}],
            }
        )


@pytest.mark.spec(
    "시스템 프롬프트: 작업 1개 = 항목 1개, evidence 의 item 으로 항목 구분, 재시도는 같은 item"
)
def test_prompt_mentions_item_rules():
    p = editor.SYSTEM_PROMPT
    assert "작업 하나는 체크리스트 항목 하나만" in p
    assert "evidence 의 item" in p
    assert "item 은 원래 작업과 같게" in p
    for name, _, _ in editor.CHECKLIST:
        assert f"[{name}]" in p


@pytest.mark.spec("프롬프트에 이상 신호 정의와 신호 없을 때 대체 규칙이 들어감 (결정 15)")
def test_prompt_anomaly_signal():
    p = editor.SYSTEM_PROMPT
    # 1장·5장 데이터를 본다
    assert "market" in p and "quarterly" in p
    # 최근 분기 기준 전기·전년 동기 대비, 3개 항목, ±30% 근처
    assert "전기(직전 분기) 대비 또는 전년 동기 대비" in p
    assert "매출액" in p and "영업이익(operating_income)" in p and "영업이익률" in p
    assert "±30% 근처" in p
    # 신호 내용은 clue 에, 찾을 곳은 뉴스·정기공시
    assert "clue 에 신호 내용" in p and "뉴스 또는 정기공시" in p
    # 신호가 없으면 최근 실적 기준
    assert "이상 신호가 없으면 최근 실적을 기준으로" in p
    # 옛 규칙("context 숫자는 단서로만")은 빠진다
    assert "근거 보충의 단서로만" not in p


@pytest.mark.spec("프롬프트: 같은 방향 신호는 원인 작업 1개, 방향이 다르면 2개 (결정 18)")
def test_prompt_bundles_signals():
    p = editor.SYSTEM_PROMPT
    assert "신호마다 작업을 만들어" not in p  # 옛 규칙이 남으면 서로 충돌한다
    assert "변한 방향마다 1개만" in p
    assert "같은 방향이면 한 작업으로" in p
    assert "모두 증가 → 1개" in p and "영업이익은 감소 → 2개" in p
    assert "원가·판관비" in p
    # 묶으면 작업자가 1명이라, 1건만 찾고 멈추면 3장 재료가 1건이 된다
    assert "서로 다른 출처 2개 이상" in p and "검색어를 바꿔 2번 이상 검색" in p
    assert "하나 이상의 원인" not in p


@pytest.mark.spec("체크리스트 3항목: 신호가 있으면 신호 기준, 없으면 최근 실적 기준 (결정 16)")
def test_checklist_signal_and_fallback():
    assert [(n, s) for n, s, _ in editor.CHECKLIST] == [
        ("이상 신호 원인", 3),
        ("투자 포인트", 4),
        ("리스크", 4),
    ]
    for _, _, text in editor.CHECKLIST:
        assert "이상 신호" in text and "신호가 없으면" in text and "최근 실적" in text


@pytest.mark.spec("item '이상 신호 원인' → section 3 / 옛 이름 '실적 원인' → 스키마 검증 실패")
def test_item_renamed():
    t = Task(id="r1-t1", question="q", item="이상 신호 원인", clue="c", done_criteria="d")
    assert t.section == 3
    with pytest.raises(ValidationError):
        Task(id="r1-t1", question="q", item="실적 원인", clue="c", done_criteria="d")
    with pytest.raises(ValidationError):
        EditorOutput.model_validate(
            {
                "checklist": [],
                "sufficient": False,
                "tasks": [
                    {"question": "q", "item": "실적 원인", "clue": "c", "done_criteria": "d"}
                ],
            }
        )


@pytest.mark.spec("실패 작업 재시도 시 retry_of·feedback 유지")
def test_retry_fields_kept():
    out = output(1, retry_of="r1-t2", feedback="기간 밖 기사")
    r = editor_plan(state(round=1), chain=FakeChain(out).runnable())
    assert (r.tasks[0].retry_of, r.tasks[0].feedback) == ("r1-t2", "기간 밖 기사")


@pytest.mark.spec("체크리스트: LLM이 채운 항목별 충족 여부·이유를 결과에 담는다")
def test_checklist_passed_through():
    r = editor_plan(state(), chain=FakeChain(output(1)).runnable())
    assert r.checklist[0].met is False and r.checklist[0].reason == "근거 없음"


@pytest.mark.spec("체크리스트 초기 3항목이 시스템 프롬프트에 들어간다")
def test_checklist_in_prompt():
    assert len(editor.CHECKLIST) == 3
    for _, _, text in editor.CHECKLIST:
        assert text in editor.SYSTEM_PROMPT


@pytest.mark.spec("체인에 build_editor_input 요약본(JSON)을 넘긴다")
def test_chain_receives_input_json():
    fake = FakeChain(output(1))
    editor_plan(state(), chain=fake.runnable())
    payload = fake.inputs[0]["editor_input"]
    assert '"rows"' not in payload and "지분공시" not in payload


# ── LLM 실패 ───────────────────────────────────────────────────


@pytest.mark.spec("LLM 1회 실패 후 성공 → 정상 결과")
def test_one_failure_then_success():
    fake = FakeChain(TimeoutError("timeout"), output(2))
    r = editor_plan(state(), chain=fake.runnable())
    assert fake.calls == 2 and len(r.tasks) == 2


@pytest.mark.spec("LLM 2회 연속 실패 → 예외 없음, 경고 로그, 작업 0개 → ④")
def test_two_failures_goes_summary(caplog):
    fake = FakeChain(ConnectionError("x"), ValueError("y"))
    with caplog.at_level(logging.WARNING, logger="src.editor"):
        r = editor_plan(state(), chain=fake.runnable())
    assert fake.calls == 2
    assert r.tasks == [] and goes_to_summary(r)
    assert sum("LLM 호출 실패" in m for m in caplog.messages) == 2


@pytest.mark.spec("스키마 불일치 응답도 실패로 보고 재시도")
def test_schema_mismatch_is_failure():
    fake = FakeChain({"tasks": "형식 오류"}, output(1))
    r = editor_plan(state(), chain=fake.runnable())
    assert fake.calls == 2 and len(r.tasks) == 1


@pytest.mark.spec("실패 로그에 예외 메시지(비밀값 가능)를 넣지 않는다")
def test_log_has_no_exception_message(caplog):
    secret = "sk-ant-SECRET"
    fake = FakeChain(RuntimeError(secret), RuntimeError(secret))
    with caplog.at_level(logging.WARNING, logger="src.editor"):
        editor_plan(state(), chain=fake.runnable())
    assert secret not in caplog.text


@pytest.mark.spec("구조화 출력: 기본 체인은 prompt | ChatAnthropic(Sonnet 5.5, json_schema)")
def test_default_chain_shape(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    chain = editor.make_chain()
    # prompt | (llm.bind(output_config) | parser) 가 한 줄로 펼쳐진다
    _, llm, parser = chain.steps
    assert llm.bound.model == "claude-sonnet-5-5"
    assert "output_config" in llm.kwargs and "format" in llm.kwargs["output_config"]
    assert "tool_choice" not in llm.kwargs  # Sonnet 5.5 강제 tool_choice 금지
    assert parser.pydantic_object is EditorOutput


@pytest.mark.spec("LLM 요청 제한 시간 90초·SDK 재시도 1회 (결정 20)")
def test_chain_has_timeout(monkeypatch):
    import langchain_anthropic
    from langchain_core.runnables import RunnableLambda

    seen = {}

    class FakeChat:
        def __init__(self, **kw):
            seen.update(kw)

        def with_structured_output(self, *args, **kw):
            return RunnableLambda(lambda x: x)

    monkeypatch.setattr(langchain_anthropic, "ChatAnthropic", FakeChat)
    editor.make_chain()
    assert (seen["timeout"], seen["max_retries"]) == (90, 1)


# ── 충분 판정 (결정 21·22·23) ──────────────────────────────────────────────


def judge(st, checklist=None, n_tasks=0):
    """LLM 이 '충분'이라고 답한 상황."""
    out = output(n_tasks, sufficient=True, checklist=checks() if checklist is None else checklist)
    return editor_plan(st, chain=FakeChain(out).runnable())


@pytest.mark.spec("항목마다 최소 출처 수를 못 채우면 부족 (결정 21)")
@pytest.mark.parametrize(
    ("drop", "item"), [(0, "이상 신호 원인"), (2, "투자 포인트"), (3, "리스크")]
)
def test_too_few_sources(drop, item):
    ev = enough()
    del ev[drop]
    r = judge(after_round1(ev))
    assert r.sufficient is False and not goes_to_summary(r)
    assert [t.item for t in r.tasks] == [item]
    assert len(r.shortage) == 1 and r.shortage[0].startswith(item)


@pytest.mark.spec("같은 자료에서 인용 2개는 출처 1개 (결정 21)")
def test_same_source_counts_once():
    ev = enough()
    ev[1] = evidence("이상 신호 원인", "a", quote="다른 인용")
    assert judge(after_round1(ev)).sufficient is False


@pytest.mark.spec("공시 출처는 접수번호로 구별 (결정 21)")
@pytest.mark.parametrize(("second", "ok"), [("20261116000001", False), ("20261116000002", True)])
def test_disclosure_sources(second, ok):
    ev = enough()
    for i, rno in enumerate(("20261116000001", second)):
        ev[i].source = Source(type="disclosure", title="분기보고서", rcept_no=rno)
    assert judge(after_round1(ev)).sufficient is ok


@pytest.mark.spec("개수를 채워도 미충족 항목이 있으면 부족 (결정 21)")
@pytest.mark.parametrize("item", [name for name, _ in ITEMS])
def test_unmet_item(item):
    r = judge(after_round1(), checks(item))
    assert r.sufficient is False and [t.item for t in r.tasks] == [item]
    assert "미충족 (근거 없음)" in r.tasks[0].feedback


@pytest.mark.spec("체크리스트 빈 값·빠진 항목·서로 다른 중복 판정은 미충족 (결정 21)")
def test_broken_checklist():
    assert len(judge(after_round1(), []).shortage) == 3
    assert judge(after_round1(), checks()[:2]).tasks[0].item == "리스크"
    both = [*checks(), checks("리스크")[2]]
    assert judge(after_round1(), both).tasks[0].item == "리스크"


@pytest.mark.spec("체크리스트 항목 이름은 3개로 고정 (결정 21)")
def test_check_item_name_fixed():
    bad = {"section": 3, "item": "원인을 설명하는 근거", "met": True, "reason": "r"}
    with pytest.raises(ValidationError):
        EditorOutput.model_validate({"checklist": [bad], "sufficient": True, "tasks": []})


@pytest.mark.spec("부족한데 작업이 없으면 직전 작업을 사유와 함께 재시도 (결정 22)")
def test_code_retry():
    from src.worker import build_worker_prompt

    failed = FailedTask(
        task_id="r1-t1",
        section=3,
        item="이상 신호 원인",
        question="q",
        reason="뉴스 '검색어': 무관",
    )
    st = after_round1(enough()[1:], failed=[failed])
    t = judge(st).tasks[0]
    assert (t.id, t.retry_of) == ("r2-t1", "r1-t1")
    assert (t.question, t.clue, t.done_criteria) == ("직전1", "단서1", "기준")
    prompt = build_worker_prompt(t, st.context)
    for part in ("출처 1개 (필요 2개)", "기사 b", "뉴스 '검색어': 무관", "다른 검색어"):
        assert part in prompt  # 작업자가 실제로 읽는 글에 들어가야 한다


@pytest.mark.spec("재시도는 답을 못 찾은 작업부터, 항목당 최대 2개 (결정 22)")
def test_retry_unanswered_first():
    tasks = [
        Task(id=f"r1-t{i}", question="q", item="이상 신호 원인", clue="c", done_criteria="d")
        for i in range(1, 5)
    ]
    r = judge(after_round1(enough()[1:], tasks=tasks))
    assert [t.retry_of for t in r.tasks] == ["r1-t2", "r1-t3"]


@pytest.mark.spec("직전 작업이 없으면 기본 작업, 사유는 clue 에 (결정 22)")
def test_retry_without_last_task():
    from src.worker import build_worker_prompt

    st = after_round1(enough()[1:], tasks=[])
    t = judge(st).tasks[0]
    assert t.retry_of is None and t.item == "이상 신호 원인"
    assert "2026년 3분기" in t.question and "삼성전자" in t.question
    assert "출처 1개 (필요 2개)" in build_worker_prompt(t, st.context)


@pytest.mark.spec("LLM 이 부족한 항목 작업을 줬으면 코드는 더 안 만듦 (결정 22)")
def test_llm_task_covers_shortage():
    r = judge(after_round1(enough()[1:]), n_tasks=1)
    assert [t.question for t in r.tasks] == ["질문1"] and r.sufficient is False


@pytest.mark.spec("부족한 항목 작업은 6개 상한에서 잘리지 않음 (결정 22)")
def test_shortage_not_cut():
    ev = [e for e in enough() if e.item != "투자 포인트"]
    r = judge(after_round1(ev), n_tasks=8)
    assert len(r.tasks) == 6 and r.tasks[0].item == "투자 포인트"


@pytest.mark.spec("LLM 실패: 2라운드부터 근거 개수로만 판정 (결정 23)")
@pytest.mark.parametrize("ok", [True, False])
def test_llm_failure_counts_only(ok):
    fake = FakeChain(ConnectionError("x"), ConnectionError("y"))
    r = editor_plan(after_round1(enough() if ok else enough()[1:]), chain=fake.runnable())
    assert r.judge_failed is True and r.sufficient is ok
    assert [t.item for t in r.tasks] == ([] if ok else ["이상 신호 원인"])


@pytest.mark.spec("LLM 실패: 1라운드는 작업 0개 + 판단 실패 표시 (결정 23)")
def test_llm_failure_round1():
    fake = FakeChain(ConnectionError("x"), ConnectionError("y"))
    r = editor_plan(state(), chain=fake.runnable())
    assert r.judge_failed is True and r.tasks == [] and goes_to_summary(r)


@pytest.mark.spec("그래프: 충분이라 해도 부족하면 재시도 작업자로, 상한 3에서 종료 (결정 21·22)")
@pytest.mark.parametrize(("found", "rounds"), [(True, 2), (False, 3)])
def test_graph_runs_retry(found, rounds):
    from src.editor2 import ReviewResult
    from src.research_graph import build_research_graph
    from src.schemas import WorkerResult

    first = EditorOutput(
        checklist=checks(*[name for name, _ in ITEMS]),
        sufficient=False,
        tasks=[
            t.model_dump(include={"question", "item", "clue", "done_criteria"})
            for t in last_tasks()
        ],
    )
    done = output(0, sufficient=True, checklist=checks())
    fake = FakeChain(first, done, done, done).runnable()
    worked = []

    def worker(t, _ctx):
        worked.append((t.id, t.retry_of))
        return WorkerResult(task=t, status="done")

    def reviewer(st):
        if st.round == 0:
            return ReviewResult(evidence=enough()[1:])
        new = [evidence("이상 신호 원인", "new", "r2-t1")] if found else []
        return ReviewResult(evidence=new)

    g = build_research_graph(
        editor=lambda st: editor_plan(st, chain=fake),
        worker=worker,
        reviewer=reviewer,
        writer=lambda st: None,
        summarizer=lambda st: None,
    )
    out = g.invoke(state())
    assert out["round"] == rounds
    assert worked[3:] == [("r2-t1", "r1-t1"), ("r3-t1", "r2-t1")][: rounds - 1]
