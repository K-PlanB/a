"""에디터 ② 평가: 저장된 입력으로 검수 묶음·함정을 바르게 만드는지 (LLM 없이)."""

from evals.graders.editor2 import TRAP_COMPANY, judge, load_jobs, make_trap
from src.editor2 import ReviewOutput, Verdict
from src.schemas import NewsSearchResult


def test_저장된_검수_입력을_불러온다():
    jobs = load_jobs()
    assert jobs  # 스냅샷이 비어 있으면 평가가 아무것도 재지 않는다
    assert all(j["results"] for j in jobs)


def test_함정은_대상_기업과_질문만_바꾸고_뉴스만_남긴다():
    # 원래 기업이 함정 회사(NAVER)가 아닌 자료로 본다 (NAVER 자료는 아래 다른 테스트에서 본다)
    job = next(j for j in load_jobs() if make_trap(j) and j["ctx"].company.name != TRAP_COMPANY)
    trap = make_trap(job)
    real = job["ctx"].company.name
    assert trap["ctx"].company.name == TRAP_COMPANY
    assert real not in trap["task"].question
    assert all(isinstance(tr, NewsSearchResult) for tr in trap["results"])
    # 자료(기사)는 건드리지 않는다 → 원래 기업 기사 그대로여야 함정이 된다
    assert trap["results"][0] is next(
        tr for tr in job["results"] if isinstance(tr, NewsSearchResult)
    )


class _FakeChain:
    """모든 자료를 '실패'로 판정하는 가짜 체인."""

    def batch(self, inputs, return_exceptions=True):
        return [
            ReviewOutput(verdicts=[Verdict(no=1, passed=False, reason="다른 기업")]) for _ in inputs
        ]


def test_판정은_자료별_통과_여부로_센다():
    jobs = load_jobs()[:1]
    out = judge(jobs, _FakeChain())
    # 1번은 실패 판정, 나머지 번호는 판정 누락 → 모두 통과 아님
    assert out == [[False] * len(jobs[0]["results"])]


def test_원래_기업이_함정_회사면_다른_회사로_바꾼다():
    from evals.graders.editor2 import TRAP_FALLBACK

    job = next(j for j in load_jobs() if make_trap(j))
    naver = job["ctx"].company.model_copy(update={"name": TRAP_COMPANY})
    job = {**job, "ctx": job["ctx"].model_copy(update={"company": naver})}
    assert make_trap(job)["ctx"].company.name == TRAP_FALLBACK
