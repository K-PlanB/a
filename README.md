# report-ai — 기업분석 리포트 AI 에이전트

상장사 이름 하나를 넣으면 **시세·공시·재무를 모으고, 실적 발표 전후 뉴스·공시 원문에서 근거를 찾아, 0~8장짜리 기업분석 리포트 PDF**를 만들어 주는 에이전트입니다.

```bash
uv run python -m src.cli 삼성전자
# → output/삼성전자_20261122.pdf
```

## 원칙: "숫자는 코드, 문장은 LLM"

- 리포트에 나오는 **숫자는 모두 코드가 DART·KRX 원천 값으로 계산**합니다. LLM이 숫자를 직접 옮겨 적지 않습니다.
- LLM은 문장을 쓸 때 숫자 자리에 `{칸 이름}`만 남기고, 실제 값은 코드가 채웁니다. 그래서 표의 숫자와 본문 문장의 숫자가 항상 같습니다.
- LLM이 낸 판정(근거 충분·검수 통과)은 코드가 한 번 더 확인합니다. 예를 들어 "인용한 문장이 원문에 정말 있는지"를 코드가 대조합니다.
- 수집·작성 중 일부가 실패해도 리포트를 멈추지 않습니다. 빈 칸은 장을 빼지 않고 **N/A와 사유**로 표시합니다.

## 동작 흐름

```mermaid
flowchart TD
    A[기업명 입력] --> B[식별<br/>DART 정식명 = 상장사?]
    B -->|아니면| X[거부 · 종료 코드 1]
    B --> C[3종 병렬 수집<br/>시세 KRX · 공시 DART · 재무 DART]
    C --> D[분기 실적 · 3개년 계산<br/>실적 발표일 D0 찾기]
    D --> E[숫자 섹션 1·2·5·6·7장]
    D -->|D0 있음| F

    subgraph F[리서치 루프 · LangGraph · 최대 3라운드]
        F1[에디터 ①<br/>근거 충분? · 작업 최대 6개] -->|부족| F2[작업자 × N 병렬<br/>뉴스 검색 · 공시 원문 발췌]
        F2 --> F3[에디터 ②<br/>도구 결과 검수 → 근거/실패]
        F3 -->|라운드 < 3| F1
    end

    F1 -->|충분| G[3·4장 작성<br/>뉴스 종합 · 투자 포인트 · 리스크]
    F3 -->|라운드 = 3| G
    G --> H[0장 총평 3줄]
    E --> I[리포트 조립<br/>Jinja2 HTML → Playwright PDF]
    H --> I
    D -->|D0 없음| I
    I --> J[output/기업명_YYYYMMDD.pdf]
```

## 리포트 구성

| 장 | 제목 | 만드는 곳 |
|---|---|---|
| 0 | 총평 (실적·흐름·쟁점 3줄) | LLM 초안 + 코드가 숫자 채움 |
| 1 | 핵심 지표 | 코드 |
| 2 | 최근 실적 요약 | 코드 |
| 3 | 뉴스 종합 (5줄) | LLM (검수 통과한 근거만 사용) |
| 4 | 투자 포인트와 리스크 (각 3개) | LLM (검수 통과한 근거만 사용) |
| 5 | 8분기 추이 (차트) | 코드 · matplotlib |
| 6 | 3개년 재무제표 | 코드 |
| 7 | 최근 주요 공시 | 코드 |
| 8 | 출처와 면책 | 코드 |

## 단계별 모델

| 단계 | 모델 | 하는 일 |
|---|---|---|
| 에디터 ① | `claude-sonnet-5-5` | 체크리스트(이상 신호 원인·투자 포인트·리스크)로 근거가 충분한지 판단하고 작업 생성 |
| 작업자 | `claude-haiku-5-5` | 작업마다 도구를 골라 실행 (최대 4회). 원문을 요약하지 않고 그대로 모음 |
| 에디터 ② | `claude-sonnet-5-5` | 도구 결과마다 출처·기간·대상 기업·질문 적합성 검수 |
| 3·4장 작성 | `claude-opus-5-5` | 근거로 뉴스 종합·투자 포인트·리스크 작성 |
| 0장 작성 | `claude-sonnet-5-5` | 3·4장과 숫자 칸으로 총평 3줄 작성 |
| 공시 원문 발췌 | `text-embedding-3-small` | 긴 공시를 조각으로 나눠 작업 주제와 가까운 부분만 발췌 (실패하면 키워드 빈도로 대체) |

## 설치

필요한 것: Python 3.12 이상, [uv](https://docs.astral.sh/uv/)

```bash
uv sync                                   # 의존성 설치 (.venv 생성)
uv run playwright install chromium        # PDF 렌더링용 브라우저
```

프로젝트 루트에 `.env` 파일을 만들고 키를 넣습니다. `.env`는 `.gitignore`에 들어 있어 커밋되지 않습니다.

```dotenv
DART_API_KEY=        # 식별·공시·재무 수집 (https://opendart.fss.or.kr)
KRX_ID=              # KRX 데이터 로그인 계정 (pykrx 시세·상장사 목록)
KRX_PW=
ANTHROPIC_API_KEY=   # 에디터·작업자·작성 LLM
TAVILY_API_KEY=      # 작업자 뉴스 검색·본문 추출
OPENAI_API_KEY=      # 공시 원문 발췌 임베딩
```

`--no-research`로 실행하면 `DART_API_KEY`와 `KRX_ID`/`KRX_PW`만 있어도 됩니다.

## 사용법

```bash
uv run python -m src.cli 삼성전자                  # 전체 실행: 수집 → 리서치 루프 → 0·3·4장 → PDF
uv run python -m src.cli 삼성전자 --no-research    # 리서치 루프 생략 (LLM·Tavily 비용 없음, 0·3·4장은 N/A)
uv run python -m src.cli LG에너지솔루션             # 띄어쓰기가 있는 이름도 따옴표 없이 입력 가능
```

진행 상황(수집 결과, 라운드별 작업·검수, 최종 근거와 출처)이 터미널에 출력되고, 마지막 줄에 PDF 경로가 나옵니다.

| 종료 코드 | 의미 |
|---|---|
| 0 | PDF 생성 성공 |
| 1 | 식별 실패(정식명과 일치하는 상장사 아님) 또는 PDF 생성 실패 |
| 2 | 기업명을 입력하지 않음 |

## 지원 범위 (v1)

- KOSPI·KOSDAQ 현재 상장사 중 **DART 정식명과 정확히 일치**하는 이름만 받습니다.
- **12월 결산** 회사만 지원합니다. 금융회사는 범위 밖입니다.
- 리서치 루프는 **잠정실적 공시를 내는 회사**만 돕니다. 실적 발표일(D0)을 못 찾으면 루프를 건너뛰고, 0·3·4장은 N/A와 사유로 채웁니다.
- 뉴스는 실적 발표일부터 7일 뒤(D0 ~ D0+7)까지만 찾습니다.

## 폴더 구조

```
src/
├── cli.py                 # 진입점: 식별 → 수집 → 리서치 루프 → 리포트
├── resolver.py            # 기업명 → 종목코드·DART 고유번호
├── collect.py             # 시세·공시·재무 병렬 수집 → ReportContext
├── collectors/            # KRX 시세 · DART 공시 · DART 재무 수집기 (+ DART 공용 재시도·키 가리기)
├── quarterly.py           # 8개 분기 단독 실적 (4분기 = 연간 − 3분기 누적)
├── annual.py              # 3개년 재무제표 20개 항목
├── earnings_date.py       # 실적 발표일(D0) 찾기
├── number_sections.py     # 1·2·5·6·7장 표시값 + N/A 사유
├── research_graph.py      # LangGraph 리서치 루프 메인 그래프
├── editor.py              # 에디터 ① 근거 충분 판단·작업 생성
├── worker.py              # 작업자 에이전트 서브그래프
├── tools/                 # 작업자 도구: 뉴스 검색(Tavily) · 공시 원문 발췌
├── editor2.py             # 에디터 ② 검수 + 근거 누적
├── quote_match.py         # 인용 문장이 원문에 있는지 대조
├── writer.py              # 3·4장 작성
├── summary.py             # 0장 총평
├── report.py              # 차트 → HTML → PDF 조립
├── schemas.py             # 단계 사이 공용 데이터 타입 (pydantic)
└── templates/report.html.j2
tests/
├── unit/                  # 외부 호출 없는 단위 테스트
└── integration/           # 실제 외부 API를 호출하는 테스트
evals/                     # 평가 하네스 (아래 참고)
```

## 테스트

```bash
uv run pytest tests/unit          # 단위 테스트 (외부 API 호출 없음, 키 불필요)
uv run pytest -m integration      # 실제 DART·KRX·LLM·Tavily 호출 (키 필요, 비용 발생)
uv run ruff check .               # 린트
```

## 평가 (evals/)

에이전트를 고칠 때마다 **같은 조건으로 반복 채점**해서 점수가 나아졌는지 확인합니다. 수집 결과와 도구 응답을 스냅샷으로 고정해 두고 채점합니다.

```bash
uv run python -m evals.run           # 숫자 채점: 1~4분기 합 = 연간 (LLM 없음, 무료)
uv run python -m evals.run --llm     # + 에디터 ①·② 판정의 흔들림·함정 적발률
uv run python -m evals.run --e2e     # + 리포트 전체 생성 → 출처 불명 숫자·근거 없는 문장·시간·비용
```

지표 정의, 함정 입력, AI 심판 검증 방법은 [evals/README.md](evals/README.md)에 있습니다.

## 면책

이 프로젝트가 만드는 리포트는 공개 데이터를 자동으로 정리한 참고 자료이며, 투자 권유가 아닙니다. 데이터 오류나 누락이 있을 수 있으니 투자 판단 전에 원문 공시를 확인하세요.
