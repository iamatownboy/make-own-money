# Make Own Money: 나스닥100 패턴 구간

나스닥100 종목이 크게 오른 뒤 깊게 눌린 자리(**매수 검토 구간**)에 들어오면 보여 주고,
그 추천이 실제로 맞았는지 매일 자동으로 채점하는 개인용 도구입니다.

"반드시 사라"는 뜻이 아니라 "이 규칙 기준으로 검토할 자리"라는 뜻입니다. 투자 결정은 차트를 직접 보고 내립니다.

---

## 화면

1. **패턴 구간 (메인)**: 피보나치 스윙 되돌림 0.786~0.886 구간에 들어온 나스닥100 종목
   - 카드마다 매수 구간, 손절, 1차 목표와 함께 **실제 추천 성적**을 같은 날 무작위 종목·과거 시험 숫자와 나란히 표시
   - 레버리지 없는 지수 ETF(QQQ, SMH, SPY, GLD)는 추천이 아니라 현황만 표시
   - 규칙과 근거: [docs/PATTERN_SCANNER.md](docs/PATTERN_SCANNER.md)
2. **점수제 추천 (보조)**: 82개 성장주를 기술·재무·과거 통계로 점수 매겨 68점 이상, 손익비 1.2 이상만 표시
   - 완료된 추천의 순수익률을 같은 기간 QQQ와 비교
   - 규칙을 바꾸면 전략 버전을 올리고 성적을 따로 집계 (지금은 v1.1.0)
3. **포트폴리오**: `user_portfolio.json`이 있을 때만 나타남. 개인 정보라 저장소에는 올리지 않음

## 매일 자동으로 하는 일

GitHub Actions가 화~토요일 아침(한국 시간)에 미국 정규장 종가로 스캔하고 결과를 저장소에 커밋합니다.

1. 마지막 거래일의 일봉이 올라왔는지, 기록 파일이 온전한지 확인
2. 나스닥100 명단 확인 후 매수 구간 탐지
3. 지난 추천과 무작위 비교군 채점
4. 점수제 스캔과 채점
5. 새 추천이 있으면 텔레그램이나 메일로 알림 (설정한 경우)

---

## 빠른 시작

파이썬 3.11 이상이 필요합니다.

```bash
pip install -r requirements.txt
```

```bash
streamlit run app.py
```

브라우저에서 `http://localhost:8501`을 엽니다.

### 고친 뒤 확인하기

```bash
pip install pytest
```

```bash
python3 -m pytest tests -q
```

PR을 만들면 같은 테스트가 GitHub에서 자동으로 돕니다. 브랜치와 합치는 순서는 [docs/GIT_WORKFLOW.md](docs/GIT_WORKFLOW.md)를 봅니다.

---

## 프로젝트 구조
```text
make_own_money/
├── app.py                      # 화면 시작점 (로그인, 점수제 추천, 포트폴리오)
├── pattern_tab.py              # 패턴 구간 화면
├── ui_styles.py, styles/       # 공통 스타일
├── quant_core/
│   ├── pattern_setup.py        # 패턴 규칙·탐지·채점 (단일 기준)
│   ├── pattern_scanner.py      # 나스닥100 명단, 시세, 스캔, 기록, 요약
│   ├── exit_paper.py           # 파는 방법 모의 비교 (가짜 돈)
│   ├── spread_picks.py         # 여러 종목에 나눠 샀을 때의 결과
│   ├── notifier.py             # 새 추천 알림 (텔레그램·메일)
│   ├── screener.py             # 점수제 82종목 스캔
│   ├── tracker.py              # 점수제 추천 채점과 QQQ 비교
│   ├── auth.py                 # 관리자 로그인 확인 규칙
│   ├── db.py                   # Supabase 연동 (없으면 JSON 사용)
│   └── indicators.py, prediction.py, data_loader.py, backtester.py
├── scripts/
│   ├── daily_scan.py           # 매일 도는 스캔
│   └── fib_strategy_backtest.py 등  # 과거 시험
├── tests/                      # 자동 테스트
├── data/universes/             # 나스닥100 명단과 편입·편출 기록
├── pattern_*.json              # 패턴 결과와 누적 기록 (스캔이 만듦)
├── daily_recommendations.json, recommendation_history.json  # 점수제 결과와 누적 기록 (스캔이 만듦)
├── supabase_schema.sql         # Supabase 테이블과 접근 규칙
└── docs/                       # 규칙, 과거 시험 결과, 작업 방법
```

---

## 🗄️ 데이터베이스 & 보안 (Supabase RLS 연동 가이드)

Streamlit Community Cloud는 재시작 시 로컬 파일이 초기화되는 휘발성 컨테이너 환경입니다.
추천 이력과 일일 캐시를 영구 보존하기 위해 **Supabase (PostgreSQL)** 연동을 지원하며, **RLS (Row Level Security)** 정책을 통해 데이터 무단 변조를 원천 차단합니다.

> **하이브리드 무중단 폴백 구조**:
> Supabase 시크릿이 설정되지 않은 상태에서도 로컬 JSON 파일로 100% 정상 작동하며 오류가 발생하지 않습니다.

### 1. Supabase 스키마 생성 및 RLS 보안 활성화
Supabase 대시보드의 **SQL Editor**에서 [`supabase_schema.sql`](supabase_schema.sql) 파일의 내용을 실행합니다.

주요 보안 정책:
- **`recommendation_history` 및 `daily_recommendation_cache` 비공개 RLS 활성화**
- **복합 고유 키 (`date, ticker, strategy_version`)**: 전략 버전이 달라도 동일 날짜/종목의 추천 이력을 충돌 없이 영구 보존
- **읽기(SELECT)**: 오직 인증된 사용자(`authenticated`) 및 백엔드(`service_role`)만 허용하여 외부 미인증 `anon` 접근 원천 차단 (Default Deny)
- **쓰기/수정/삭제(ALL/WRITE)**: 오직 백엔드 서버의 `service_role` (Secret key)만 허용하여, 외부에서 공개 키(`anon`)로 데이터를 조작/삭제하는 것을 원천 차단

### 2. Streamlit Cloud 시크릿 설정
Streamlit Cloud 대시보드 (`Settings` > `Secrets`)에 다음을 추가합니다:

```toml
# 관리자 인증
ADMIN_PASSWORD = "여기에_나만의_안전한_비밀번호_입력"
# Google 로그인을 허용할 계정 (여러 개면 쉼표로 구분)
AUTHORIZED_EMAILS = "admin@example.com"

# Supabase 연결 설정
SUPABASE_URL = "https://your-project-id.supabase.co"
# 쓰기 권한이 필요한 경우 Supabase Settings > API의 'Secret keys' (service_role) 사용 권장
SUPABASE_KEY = "your-supabase-key"
```

`[auth]`처럼 대괄호로 시작하는 묶음이 이미 있으면 위 값들은 그보다 **위에** 적습니다. 아래에 적으면 그 묶음 안의 값으로 읽힙니다.

### 3. GitHub Actions 시크릿 설정 (선택)
GitHub 저장소의 `Settings` > `Secrets and variables` > `Actions`에 등록하면 매일 도는 스캔이 사용합니다. 없어도 스캔은 돕니다.

| 이름 | 쓰임 |
|---|---|
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | 새 추천을 텔레그램으로 알림 ([만드는 방법](docs/PATTERN_SCANNER.md#새-추천-알림)) |
| `SMTP_USER`, `SMTP_PASSWORD`, `ALERT_EMAIL_TO` | 새 추천을 메일로 알림 |
| `APP_URL` | 알림 끝에 붙일 앱 주소 |
| `SUPABASE_URL`, `SUPABASE_KEY` | 앱의 '최근 종가 재스캔'으로 Supabase에만 저장된 추천도 함께 채점 |
