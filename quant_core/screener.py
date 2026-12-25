"""
quant_core/screener.py
멀티팩터(피보나치·빗각·다이버전스 + 심층재무) AI 주식 스크리너 & 패턴 백테스팅 검증 엔진
"""

import os
import json
from tempfile import NamedTemporaryFile
import pandas as pd
import numpy as np
import yfinance as yf
from datetime import datetime
from typing import List, Dict, Any
from threading import Lock

from .data_loader import fetch_stock_data, clean_ohlcv, latest_completed_market_session
from .indicators import (
    calculate_all_indicators,
    calculate_supertrend,
    calculate_fibonacci_levels,
    detect_trendline_breakout,
    detect_bullish_divergence,
    detect_candlestick_reversal
)
from .prediction import predict_price_scenarios

# 스크리닝 대상 나스닥/미국 핵심 성장주 유니버스 (82개 종합 테크/혁신주)
CORE_UNIVERSE = [
    # 1. 빅테크 & 메가 플랫폼 (10)
    {'ticker': 'AAPL', 'name': '애플', 'category': '빅테크/디바이스'},
    {'ticker': 'MSFT', 'name': '마이크로소프트', 'category': '클라우드/AI'},
    {'ticker': 'GOOGL', 'name': '알파벳 (구글)', 'category': '검색/AI'},
    {'ticker': 'AMZN', 'name': '아마존', 'category': '이커머스/클라우드'},
    {'ticker': 'META', 'name': '메타 플랫폼스', 'category': 'SNS/메타버스'},
    {'ticker': 'TSLA', 'name': '테슬라', 'category': 'EV/자율주행'},
    {'ticker': 'NFLX', 'name': '넷플릭스', 'category': '스트리밍 미디어'},
    {'ticker': 'UBER', 'name': '우버', 'category': '모빌리티 플랫폼'},
    {'ticker': 'ABNB', 'name': '에어비앤비', 'category': '숙박/여행 플랫폼'},
    {'ticker': 'SPOT', 'name': '스포티파이', 'category': '오디오 스트리밍'},

    # 2. AI 및 반도체 / 장비 (22)
    {'ticker': 'NVDA', 'name': '엔비디아', 'category': 'AI 반도체'},
    {'ticker': 'TSM', 'name': 'TSMC', 'category': '파운드리 반도체'},
    {'ticker': 'AMD', 'name': 'AMD', 'category': 'CPU/GPU 반도체'},
    {'ticker': 'AVGO', 'name': '브로드컴', 'category': '통신/AI 칩'},
    {'ticker': 'QCOM', 'name': '퀄컴', 'category': '모바일/온디바이스 AI'},
    {'ticker': 'ASML', 'name': 'ASML', 'category': '반도체 노광장비'},
    {'ticker': 'AMAT', 'name': '어플라이드 머티어리얼즈', 'category': '반도체 공정장비'},
    {'ticker': 'LRCX', 'name': '램리서치', 'category': '반도체 식각장비'},
    {'ticker': 'MU', 'name': '마이크론', 'category': '메모리/HBM 반도체'},
    {'ticker': 'KLAC', 'name': 'KLA', 'category': '반도체 계측장비'},
    {'ticker': 'MRVL', 'name': '마벨 테크놀로지', 'category': '데이터센터 통신칩'},
    {'ticker': 'ON', 'name': '온세미', 'category': '차량용 전력반도체'},
    {'ticker': 'ARM', 'name': 'ARM 홀딩스', 'category': '반도체 설계 IP'},
    {'ticker': 'TXN', 'name': '텍사스 인스트루먼트', 'category': '아날로그 반도체'},
    {'ticker': 'INTC', 'name': '인텔', 'category': 'CPU/파운드리'},
    {'ticker': 'ADI', 'name': '아날로그 디바이스', 'category': '신호처리 반도체'},
    {'ticker': 'NXPI', 'name': 'NXP 세미컨덕터', 'category': '차량/IoT 반도체'},
    {'ticker': 'MPWR', 'name': '모놀리식 파워', 'category': '전력관리 반도체'},
    {'ticker': 'CDNS', 'name': '케이던스', 'category': '반도체 EDA 설계'},
    {'ticker': 'SNPS', 'name': '시놉시스', 'category': '반도체 EDA 소프트웨어'},
    {'ticker': 'SMCI', 'name': '슈퍼마이크로', 'category': 'AI 서버/인프라'},
    {'ticker': 'WOLF', 'name': '울프스피드', 'category': 'SiC 화합물 반도체'},

    # 3. AI 소프트웨어 & 클라우드 / 보안 (18)
    {'ticker': 'PLTR', 'name': '팔란티어', 'category': 'AI 빅데이터'},
    {'ticker': 'SNOW', 'name': '스노우플레이크', 'category': '데이터 클라우드'},
    {'ticker': 'DDOG', 'name': '데이터독', 'category': '클라우드 모니터링'},
    {'ticker': 'MDB', 'name': '몽고DB', 'category': '클라우드 NoSQL'},
    {'ticker': 'NET', 'name': '클라우드플레어', 'category': '엣지 컴퓨팅/보안'},
    {'ticker': 'CRWD', 'name': '크라우드스트라이크', 'category': '엔드포인트 보안'},
    {'ticker': 'PANW', 'name': '팔로알토 네트웍스', 'category': '네트워크 보안'},
    {'ticker': 'ZS', 'name': '지스케일러', 'category': '제로트러스트 보안'},
    {'ticker': 'NOW', 'name': '서비스나우', 'category': '기업 워크플로우 AI'},
    {'ticker': 'CRM', 'name': '세일즈포스', 'category': '클라우드 CRM/에이전트'},
    {'ticker': 'ADBE', 'name': '어도비', 'category': '디지털 미디어/생성 AI'},
    {'ticker': 'INTU', 'name': '인튜이트', 'category': '핀테크/재무 소프트웨어'},
    {'ticker': 'PATH', 'name': '유아이패스', 'category': '로봇 프로세스 자동화'},
    {'ticker': 'AI', 'name': 'C3.ai', 'category': '엔터프라이즈 AI'},
    {'ticker': 'SOUN', 'name': '사운드하운드', 'category': '음성 AI 솔루션'},
    {'ticker': 'BBAI', 'name': '빅베어ai', 'category': '의사결정 AI'},
    {'ticker': 'APP', 'name': '앱러빈', 'category': 'AI 모바일 광고플랫폼'},
    {'ticker': 'DUOL', 'name': '듀오링고', 'category': 'AI 언어 에듀테크'},

    # 4. 우주 항공 & UAM & 차세대 방산 (10)
    {'ticker': 'RKLB', 'name': '로켓 랩', 'category': '우주 발사체/위성'},
    {'ticker': 'LUNR', 'name': '인튜이티브 머신스', 'category': '달 탐사/우주 인프라'},
    {'ticker': 'ASTS', 'name': 'AST 스페이스모바일', 'category': '우주 위성통신'},
    {'ticker': 'RDW', 'name': '레드와이어', 'category': '우주 부품/3D프린팅'},
    {'ticker': 'AVAV', 'name': '에어로바이런먼트', 'category': '군용 무인 드론'},
    {'ticker': 'JOBY', 'name': '조비 에비에이션', 'category': '도심항공교통 UAM'},
    {'ticker': 'ACHR', 'name': '아처 에비에이션', 'category': '전기수직이착륙 eVTOL'},
    {'ticker': 'KTOS', 'name': '크라토스', 'category': '국방/자율 무인기'},
    {'ticker': 'PL', 'name': '플래닛 랩스', 'category': '지구관측 위성데이터'},
    {'ticker': 'SPCE', 'name': '버진 갤럭틱', 'category': '우주 관광'},

    # 5. 차세대 혁신 기술 (양자컴 / 가상자산 / 핀테크 / 바이오) (16)
    {'ticker': 'IONQ', 'name': '아이온큐', 'category': '이온트랩 양자컴퓨팅'},
    {'ticker': 'QBTS', 'name': '디웨이브 퀀텀', 'category': '양자 어닐링 컴퓨팅'},
    {'ticker': 'RGTI', 'name': '리게티 컴퓨팅', 'category': '초전도 양자프로세서'},
    {'ticker': 'COIN', 'name': '코인베이스', 'category': '가상자산 거래소'},
    {'ticker': 'MSTR', 'name': '마이크로스트래티지', 'category': '비트코인 보유/BI'},
    {'ticker': 'HOOD', 'name': '로빈후드', 'category': '핀테크/투자 플랫폼'},
    {'ticker': 'XYZ', 'name': '블록 (구 스퀘어)', 'category': '디지털 결제 생태계'},
    {'ticker': 'PYPL', 'name': '페이팔', 'category': '글로벌 결제 네트워크'},
    {'ticker': 'SYM', 'name': '심볼릭', 'category': 'AI 물류 로보틱스'},
    {'ticker': 'ISRG', 'name': '인튜이티브 서지컬', 'category': '로봇 정밀 수술기기'},
    {'ticker': 'SHOP', 'name': '쇼피파이', 'category': '이커머스 솔루션'},
    {'ticker': 'MELI', 'name': '메르카도리브레', 'category': '남미 아마존 이커머스'},
    {'ticker': 'SE', 'name': 'Sea Limited', 'category': '동남아 디지털 플랫폼'},
    {'ticker': 'VRTX', 'name': '버텍스 파마슈티컬', 'category': '유전자 편집/신약'},
    {'ticker': 'MRNA', 'name': '모더나', 'category': 'mRNA 백신/바이오테크'},
    {'ticker': 'CRSP', 'name': '크리스퍼 테라퓨틱스', 'category': 'CRISPR 유전자 가위'},

    # 6. 차세대 전력 & 원자력 & AI 인프라 에너지 (6)
    {'ticker': 'VST', 'name': '비스트라', 'category': 'AI 전력/유틸리티'},
    {'ticker': 'CEG', 'name': '컨스텔레이션 에너지', 'category': '원자력 청정에너지'},
    {'ticker': 'CCJ', 'name': '카메코', 'category': '원전 연료 우라늄 광산'},
    {'ticker': 'OKLO', 'name': '오클로', 'category': '초소형 모듈원전 SMR'},
    {'ticker': 'SMR', 'name': '뉴스케일 파워', 'category': 'SMR 원자로 설계'},
    {'ticker': 'BE', 'name': '블룸 에너지', 'category': '고체산화물 수소연료전지'}
]

RECOMMENDATION_CACHE_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'daily_recommendations.json')


MIN_COVERAGE = 0.8     # 대상 종목 중 이만큼은 그날 종가로 분석돼야 결과를 저장한다
BENCHMARK_TICKER = 'QQQ'
_BENCHMARK_CACHE = {}
_BENCHMARK_LOCK = Lock()


def get_benchmark_series(period: str = '2y', refresh: bool = False) -> pd.Series:
    """
    벤치마크(QQQ) 종가 시계열을 1회만 받아 프로세스 내에서 재사용합니다.
    실패 시 None을 반환하며, 호출부는 벤치마크 없이도 동작해야 합니다.
    """
    with _BENCHMARK_LOCK:
        if not refresh and period in _BENCHMARK_CACHE:
            return _BENCHMARK_CACHE[period]
    try:
        bdf = clean_ohlcv(yf.Ticker(BENCHMARK_TICKER).history(period=period, interval='1d'))
        if bdf is None or bdf.empty:
            series = None
        else:
            series = bdf['Close'].copy()
            series.index = pd.to_datetime(series.index).normalize()
    except Exception:
        series = None
    if series is not None:
        with _BENCHMARK_LOCK:
            _BENCHMARK_CACHE[period] = series
    return series


def benchmark_return_between(series: pd.Series, start_date, end_date) -> float:
    """
    벤치마크의 두 날짜 사이 수익률(%)을 반환합니다.
    거래일이 정확히 일치하지 않을 수 있으므로 해당 일자 이하의 마지막 값을 사용합니다.
    """
    if series is None or len(series) == 0:
        return None
    try:
        s = pd.Timestamp(start_date).normalize()
        e = pd.Timestamp(end_date).normalize()
        series = series.dropna()
        start_slice = series.loc[:s]
        end_slice = series.loc[:e]
        if start_slice.empty or end_slice.empty:
            return None
        p0 = float(start_slice.iloc[-1])
        p1 = float(end_slice.iloc[-1])
        if not (np.isfinite(p0) and np.isfinite(p1)) or p0 <= 0:
            return None
        return ((p1 / p0) - 1) * 100
    except Exception:
        return None


def evaluate_pattern_match(df_slice: pd.DataFrame, pattern_type: str = 'auto') -> bool:
    """
    실시간 스크리너와 과거 백테스팅이 100% 동일하게 공유하는 단일 진입 패턴 판정 함수 (Single Source of Truth)
    - df_slice: 해당 판정 시점까지의 과거 데이터 슬라이스 (미래 정보 유입 Look-Ahead Bias 완전 차단)
    """
    if len(df_slice) < 25:
        return False

    if pattern_type == 'fibonacci':
        fib = calculate_fibonacci_levels(df_slice, window=60)
        return bool(fib.get('is_in_golden_pocket') or fib.get('is_at_fib_382'))
    elif pattern_type == 'trendline':
        tl = detect_trendline_breakout(df_slice, window=50)
        return bool(tl.get('is_breakout') or tl.get('is_approaching'))
    elif pattern_type == 'divergence':
        div = detect_bullish_divergence(df_slice, window=30)
        return bool(div.get('has_divergence'))
    elif pattern_type == 'auto':
        if len(df_slice) < 2:
            return False
        curr_bar = df_slice.iloc[-1]
        prev_bar = df_slice.iloc[-2]
        close_curr = float(curr_bar['Close'])
        open_curr = float(curr_bar['Open'])
        low_curr = float(curr_bar['Low'])
        st_curr = curr_bar.get('Supertrend_Direction', 0)
        st_prev = prev_bar.get('Supertrend_Direction', 0)
        ema20 = curr_bar.get('EMA_21', close_curr)
        is_st_turn = (st_curr == 1 and st_prev == -1)
        is_ema_bounce = (low_curr <= ema20 * 1.01 and close_curr > ema20 and close_curr > open_curr)
        return bool(is_st_turn or is_ema_bounce)
    return False


def get_market_context_regime(close: pd.Series = None) -> Dict[str, Any]:
    """
    실시간 나스닥 지수(QQQ)를 바탕으로 실제 거시 시장 레짐(Market Regime)을 산출합니다.
    """
    try:
        if close is None:
            close = get_benchmark_series(period='3mo', refresh=True)
        if close is None or len(close) < 20:
            return {'regime': '정상장세', 'nasdaq_trend': '중립', 'volatility': '보통'}
        curr_p = float(close.iloc[-1])
        ma20 = float(close.tail(20).mean())
        ma50 = float(close.tail(min(50, len(close))).mean())
        ret_20d = float(((curr_p / close.iloc[-20]) - 1) * 100)

        if curr_p >= ma20 and ma20 >= ma50:
            regime = "강세 상승장"
            trend = "상승 우위"
        elif curr_p < ma20 and curr_p < ma50 and ret_20d < -5.0:
            regime = "약세 조정장"
            trend = "하락 경계"
        else:
            regime = "박스권 횡보장"
            trend = "중립 관망"

        return {
            'regime': regime,
            'nasdaq_trend': trend,
            'qqq_20d_return': round(ret_20d, 1),
            'above_20ma': bool(curr_p >= ma20)
        }
    except Exception:
        return {'regime': '정상장세', 'nasdaq_trend': '중립', 'volatility': '보통'}


def wilson_lower_bound(wins: int, total: int, z: float = 1.645) -> float:
    """
    승률의 Wilson score 신뢰구간 하한(기본 90% 신뢰수준)을 반환합니다.
    표본이 적을수록 하한이 크게 낮아지므로, 3~5건짜리 우연한 고승률이
    점수에 반영되는 소표본 과적합을 구조적으로 차단합니다.
    """
    if total <= 0:
        return 0.0
    p = wins / total
    denom = 1 + (z ** 2) / total
    centre = p + (z ** 2) / (2 * total)
    margin = z * np.sqrt((p * (1 - p) / total) + (z ** 2) / (4 * total ** 2))
    return max(0.0, ((centre - margin) / denom) * 100)


def resolve_triple_barrier(
    entry_price: float,
    target_price: float,
    stop_price: float,
    forward_bars: pd.DataFrame,
    fee_slippage_pct: float = 0.25
) -> Dict[str, Any]:
    """
    실전 추적 엔진(tracker)과 동일한 청산 규칙으로 한 건의 진입을 정산합니다.
    - 목표가 선도달 / 손절가 선도달 / 기간 만료의 3중 배리어
    - 갭 체결 반영: 시가가 이미 배리어를 넘긴 경우 시가로 체결 (손실 과소계상 방지)
    - 동일봉에서 목표·손절 동시 도달 시 보수적으로 손절 처리
    """
    if forward_bars.empty:
        return {'net_return': -fee_slippage_pct, 'outcome': 'NO_DATA', 'gapped': False, 'exit_offset': 0}

    for offset, (_, row) in enumerate(forward_bars.iterrows(), start=1):
        bar_open = float(row['Open'])
        bar_high = float(row['High'])
        bar_low = float(row['Low'])

        # 1) 시가 갭으로 이미 배리어를 벗어난 경우 -> 시가 체결
        if bar_open >= target_price:
            gross = ((bar_open / entry_price) - 1) * 100
            return {'net_return': gross - fee_slippage_pct, 'outcome': 'TARGET', 'gapped': True, 'exit_offset': offset}
        if bar_open <= stop_price:
            gross = ((bar_open / entry_price) - 1) * 100
            return {'net_return': gross - fee_slippage_pct, 'outcome': 'STOP', 'gapped': True, 'exit_offset': offset}

        hit_target = bar_high >= target_price
        hit_stop = bar_low <= stop_price

        # 2) 동일봉 동시 도달 -> 보수적 손절 우선
        if hit_stop:
            gross = ((stop_price / entry_price) - 1) * 100
            return {'net_return': gross - fee_slippage_pct, 'outcome': 'STOP', 'gapped': False, 'exit_offset': offset}
        if hit_target:
            gross = ((target_price / entry_price) - 1) * 100
            return {'net_return': gross - fee_slippage_pct, 'outcome': 'TARGET', 'gapped': False, 'exit_offset': offset}

    # 3) 기간 만료 -> 마지막 종가 청산
    exit_price = float(forward_bars['Close'].iloc[-1])
    gross = ((exit_price / entry_price) - 1) * 100
    return {'net_return': gross - fee_slippage_pct, 'outcome': 'TIME', 'gapped': False, 'exit_offset': len(forward_bars)}


def backtest_pattern_reliability(
    df: pd.DataFrame,
    pattern_type: str = 'auto',
    holding_days: int = 20,
    fee_slippage_pct: float = 0.25,
    min_signal_gap: int = None,
    min_rr: float = 1.20,
    benchmark: pd.Series = None
) -> Dict[str, Any]:
    """
    과거 2년 데이터에서 실제 스크리너 진입 패턴(evaluate_pattern_match)과 동일한 조건이
    발생한 시점을 시뮬레이션하여 승률과 평균 수익률을 산출합니다.

    [정확도 보정 사항]
    1) 신호 디듀프: 직전 신호로부터 최소 holding_days 경과한 시점만 독립 표본으로 인정.
       (골든포켓처럼 수십 일 연속 참이 되는 패턴이 표본 수를 부풀리고,
        보유기간이 통째로 겹쳐 표본 독립성이 깨지던 문제를 차단)
    2) Triple-barrier 정산: 고정 20일 종가 청산이 아니라 실전과 동일하게
       목표가/손절가/기간만료 선도달로 판정. (검증 대상 전략 = 실행 전략)
    3) 갭 체결 반영으로 손실 과소계상 방지.
    4) Wilson 하한 승률을 함께 산출해 소표본 고승률의 점수 반영을 억제.
    """
    if min_signal_gap is None:
        min_signal_gap = holding_days

    empty_result = {
        'sample_count': 0,
        'win_rate': None,
        'win_rate_lb': None,
        'avg_return': None,
        'alpha_win_rate': None,
        'alpha_win_rate_lb': None,
        'avg_excess_return': None,
        'avg_benchmark_return': None,
        'benchmark_ticker': BENCHMARK_TICKER,
        'benchmark_samples': 0,
        'target_hit_rate': None,
        'stop_hit_rate': None,
        'pattern_tested': pattern_type,
        'holding_days': holding_days,
        'fee_slippage_applied': True,
        'exit_model': 'triple_barrier',
        'signal_dedup_gap': min_signal_gap,
        'min_rr_gate': min_rr
    }

    if len(df) < 60:
        return {**empty_result, 'status': '데이터 부족 (검증 불가)'}

    data = df.copy()
    results = []
    last_signal_idx = -10 ** 9

    for i in range(30, len(data) - holding_days):
        # (1) 신호 디듀프 - 보유기간이 겹치는 중복 신호 제거
        if (i - last_signal_idx) < min_signal_gap:
            continue

        df_slice = data.iloc[:i + 1]
        if not evaluate_pattern_match(df_slice, pattern_type):
            continue

        entry_price = float(data['Close'].iloc[i])

        # (2) 진입 시점까지의 정보만으로 실전과 동일한 목표가/손절가 산출
        scenario = predict_price_scenarios(df_slice, days_ahead=5)
        target_price = float(scenario.get('bull_target_1') or 0.0)
        stop_price = float(scenario.get('stop_loss') or 0.0)
        if not (0 < stop_price < entry_price < target_price):
            continue  # 유효한 배리어를 구성할 수 없는 시점은 표본에서 제외

        # (3) 실전 진입 게이트(min_rr)를 통과했을 신호만 집계한다.
        #     실전에서는 손익비 1.20 미만이면 추천 자체를 하지 않으므로,
        #     그 신호까지 승률에 포함하면 '실행하지 않는 거래'로 전략을 평가하게 된다.
        rr = (target_price - entry_price) / (entry_price - stop_price)
        if rr < min_rr:
            continue

        last_signal_idx = i
        forward_bars = data.iloc[i + 1: i + 1 + holding_days]
        outcome = resolve_triple_barrier(
            entry_price, target_price, stop_price, forward_bars, fee_slippage_pct
        )

        # (4) 동일 보유기간 벤치마크(QQQ) 수익률 대비 초과수익 산출.
        #     상승장 유니버스에서는 승률 자체가 베타일 수 있으므로,
        #     '그냥 지수를 샀을 때보다 나았는가'를 별도로 측정한다.
        outcome['excess_return'] = None
        if benchmark is not None and outcome['exit_offset'] > 0:
            entry_date = data.index[i]
            exit_date = forward_bars.index[outcome['exit_offset'] - 1]
            bench_ret = benchmark_return_between(benchmark, entry_date, exit_date)
            if bench_ret is not None:
                outcome['benchmark_return'] = bench_ret
                outcome['excess_return'] = outcome['net_return'] - bench_ret

        results.append(outcome)

    if not results:
        return {**empty_result, 'status': '과거 2년 독립 시그널 부재'}

    net_returns = [r['net_return'] for r in results]
    total = len(results)
    target_hits = sum(1 for r in results if r['outcome'] == 'TARGET')
    stop_hits = sum(1 for r in results if r['outcome'] == 'STOP')

    # 실전 추적 엔진의 hit_success 정의와 동일: 목표 도달 또는 만료 시 플러스 마감
    wins = sum(
        1 for r in results
        if r['outcome'] == 'TARGET' or (r['outcome'] == 'TIME' and r['net_return'] > 0)
    )
    win_rate = (wins / total) * 100
    win_rate_lb = wilson_lower_bound(wins, total)

    # 벤치마크 대비 알파 집계 (초과수익 > 0 인 비율 = 알파 승률)
    excess = [r['excess_return'] for r in results if r.get('excess_return') is not None]
    if excess:
        alpha_wins = sum(1 for e in excess if e > 0)
        alpha_win_rate = round((alpha_wins / len(excess)) * 100, 1)
        alpha_win_rate_lb = round(wilson_lower_bound(alpha_wins, len(excess)), 1)
        avg_excess_return = round(float(np.mean(excess)), 2)
        avg_benchmark_return = round(
            float(np.mean([r['benchmark_return'] for r in results if r.get('benchmark_return') is not None])), 2
        )
        benchmark_samples = len(excess)
    else:
        alpha_win_rate = None
        alpha_win_rate_lb = None
        avg_excess_return = None
        avg_benchmark_return = None
        benchmark_samples = 0

    return {
        'sample_count': total,
        'win_rate': round(win_rate, 1),
        'win_rate_lb': round(win_rate_lb, 1),
        'avg_return': round(float(np.mean(net_returns)), 1),
        'alpha_win_rate': alpha_win_rate,
        'alpha_win_rate_lb': alpha_win_rate_lb,
        'avg_excess_return': avg_excess_return,
        'avg_benchmark_return': avg_benchmark_return,
        'benchmark_ticker': BENCHMARK_TICKER,
        'benchmark_samples': benchmark_samples,
        'target_hit_rate': round((target_hits / total) * 100, 1),
        'stop_hit_rate': round((stop_hits / total) * 100, 1),
        'status': f'검증 완료 (독립표본 {total}건, 비용 {fee_slippage_pct}% 차감)',
        'pattern_tested': pattern_type,
        'holding_days': holding_days,
        'fee_slippage_applied': True,
        'exit_model': 'triple_barrier',
        'signal_dedup_gap': min_signal_gap,
        'min_rr_gate': min_rr
    }



def analyze_single_stock_advanced(stock_item: Dict[str, str], adaptive_data: Dict[str, Any] = None,
                                  benchmark: pd.Series = None, expected_session: pd.Timestamp = None) -> Dict[str, Any]:
    """
    단일 종목에 대해 기술적/기본적/모멘텀 분석을 수행하고, AI 자가 학습 피드백(실패 페널티 및 쿨다운)을 적용합니다.
    """
    ticker = stock_item['ticker']
    name = stock_item['name']
    category = stock_item['category']

    
    try:
        t = yf.Ticker(ticker)
        # 2년치 데이터 수집 (충분한 백테스팅 표본 확보)
        df = clean_ohlcv(t.history(period='2y', interval='1d'))
        if df is None or df.empty or len(df) < 50:
            df = clean_ohlcv(t.history(period='1y', interval='1d'))
            if df is None or df.empty or len(df) < 30:
                return None
        if expected_session is not None:
            df = df.loc[:expected_session]
            if len(df) < 30 or df.index[-1].normalize() != expected_session:
                return None
            
        df = calculate_all_indicators(df)
        pred = predict_price_scenarios(df, days_ahead=5)
        
        # 1. 고급 기술 패턴 계산
        fib = calculate_fibonacci_levels(df, window=60)
        trendline = detect_trendline_breakout(df, window=50)
        divergence = detect_bullish_divergence(df, window=30)
        reversal_candle = detect_candlestick_reversal(df)
        
        # 감지된 추천 핵심 패턴 유형 판별 (실제 추천 패턴과 100% 동일한 단일 판정 함수 evaluate_pattern_match 사용)
        if evaluate_pattern_match(df, 'fibonacci'):
            primary_pattern = 'fibonacci'
        elif evaluate_pattern_match(df, 'trendline'):
            primary_pattern = 'trendline'
        elif evaluate_pattern_match(df, 'divergence'):
            primary_pattern = 'divergence'
        else:
            primary_pattern = 'auto'
            
        # 과거 패턴 신뢰도 백테스팅 (추천 패턴과 일치하는 과거 시점만 전수 시뮬레이션)
        bt_stats = backtest_pattern_reliability(df, pattern_type=primary_pattern, holding_days=20, benchmark=benchmark)
        
        last = df.iloc[-1]
        prev = df.iloc[-2]
        curr_price = float(last['Close'])
        prev_price = float(prev['Close'])
        change_pct = ((curr_price - prev_price) / prev_price) * 100
        
        # 2. 심층 기본적 분석 데이터 수집
        info = t.info or {}
        raw_target = info.get('targetMeanPrice') or info.get('targetMedianPrice')
        has_analyst_target = bool(raw_target and float(raw_target) > 0)
        target_price = round(float(raw_target), 2) if has_analyst_target else None
        upside_pct = round(((target_price / curr_price) - 1) * 100, 1) if has_analyst_target else None
        analyst_count = info.get('numberOfAnalystOpinions', None)

        rev_growth = info.get('revenueGrowth', 0.0) or 0.0
        op_margin = info.get('operatingMargins', 0.0) or 0.0
        profit_margin = info.get('profitMargins', 0.0) or 0.0
        peg_ratio = info.get('pegRatio', 0.0) or 0.0
        debt_to_equity = info.get('debtToEquity', 0.0) or 0.0
        fcf = info.get('freeCashflow', 0) or 0
        rec_key = info.get('recommendationKey', 'none')
        
        # 3. 종합 점수화 (기술 40 + 기본 30 + 모멘텀/백테스트 30)
        # ※ 기본 점수 거품 완전 제거: 증거가 없으면 0점부터 시작
        tech_score = 0
        fund_score = 0
        mom_score = 0
        
        reasons = []  # List of {'category': str, 'text': str}
        tags = []
        
        # 패턴 상태 관리
        pattern_status = "타점 형성 중"
        status_color = "#9094a6"
        
        # --- [1] 고급 기술적 분석 (40점) ---
        # 1) 피보나치 지지
        if fib.get('is_in_golden_pocket'):
            tech_score += 15
            reasons.append({'category': '기술적 패턴 타점', 'text': f"피보나치 0.618~0.500 되돌림 지지선(${fib['fib_618']:.2f}) 부근에서 하방 경직성을 확보하고 있습니다."})
            tags.append("피보나치지지")
            pattern_status = "진입 적기"
            status_color = "#00e676"
        elif fib.get('is_at_fib_382'):
            tech_score += 12
            reasons.append({'category': '기술적 패턴 타점', 'text': f"피보나치 0.382 지지선(${fib['fib_382']:.2f}) 상단을 유지하며 단기 추세를 보존하고 있습니다."})
            tags.append("피보나치0.382지지")
            
        # 2) 빗각(대각 추세선) 돌파
        if trendline.get('is_breakout'):
            tech_score += 15
            reasons.append({'category': '기술적 패턴 타점', 'text': f"하락 추세선(${trendline['trendline_value']:.2f})을 상향 돌파하여 단기 추세 반전 흐름을 보이고 있습니다."})
            tags.append("하락빗각돌파")
            pattern_status = "진입 적기"
            status_color = "#00e676"
        elif trendline.get('is_approaching'):
            tech_score += 8
            reasons.append({'category': '기술적 패턴 타점', 'text': f"하락 추세 저항선(${trendline['trendline_value']:.2f}) 부근에 근접하여 방향성 분기점에 위치해 있습니다."})
            tags.append("빗각돌파임박")
            pattern_status = "타점 임박"
            status_color = "#ffd700"
            
        # 3) RSI 상승 다이버전스
        if divergence.get('has_divergence'):
            tech_score += 10
            reasons.append({'category': '기술적 패턴 타점', 'text': "주가 신저가 대비 RSI 저점이 상승하는 다이버전스가 포착되어 단기 하락 모멘텀 둔화가 확인되었습니다."})
            tags.append("상승다이버전스")
            
        # 4) 아래꼬리 반등 캔들
        if reversal_candle.get('has_reversal_candle'):
            tech_score = min(40, tech_score + 5)
            reasons.append({'category': '기술적 패턴 타점', 'text': f"지지 구간 부근에서 {reversal_candle['type']} 형태의 반등 캔들이 형성되었습니다."})
            tags.append("반등캔들출현")
            
        # --- [2] 심층 기본적 분석 (30점) ---
        # 1) 월가 목표가 괴리율 (실제 애널리스트 데이터만 반영 및 태그 버킷화)
        if has_analyst_target and upside_pct is not None:
            if upside_pct >= 25:
                fund_score += 12
                reasons.append({'category': '기본적 펀더멘털', 'text': f"월가 애널리스트({analyst_count or '다수'}명) 평균 목표가 ${target_price:.2f} 기준 +{upside_pct:.1f}% 괴리율이 집계되었습니다."})
                tags.append(f"월가목표+{int(upside_pct)}%")
                tags.append("월가괴리_25이상")
            elif upside_pct >= 12:
                fund_score += 8
                reasons.append({'category': '기본적 펀더멘털', 'text': f"월가 평균 목표주가(${target_price:.2f}) 기준 +{upside_pct:.1f}% 상승 여력이 집계되었습니다."})
                tags.append("월가괴리_12_25")
            elif upside_pct > 0:
                fund_score += 5
                tags.append("월가괴리_12미만")
        else:
            reasons.append({'category': '기본적 펀더멘털', 'text': "월가 공식 애널리스트 목표가 집계가 없어 자체 재무 지표와 기술적 지표로만 검증되었습니다."})
            tags.append("컨센서스미집계")
            
        # 2) 실적 성장성 (매출 및 영업이익률)
        if rev_growth >= 0.20:
            fund_score += 10
            reasons.append({'category': '기본적 펀더멘털', 'text': f"최근 분기 매출 성장률이 +{rev_growth*100:.1f}%로 양호한 성장세를 나타내고 있습니다."})
            tags.append("매출고성장")
        elif rev_growth > 0:
            fund_score += 5
            
        # 3) 영업이익률 & 밸류에이션(PEG)
        if op_margin >= 0.20:
            fund_score += 5
            reasons.append({'category': '기본적 펀더멘털', 'text': f"영업이익률이 {op_margin*100:.1f}%로 안정적인 마진율을 유지하고 있습니다."})
            tags.append("고마진우량주")
        if 0 < peg_ratio <= 1.5:
            fund_score += 3
            tags.append("PEG저평가")
            
        # --- [3] 시장 모멘텀 & 과거 백테스트 검증 (30점) ---
        # 1) 백테스트 신뢰도 점수 (표본 3회 이상일 때만 엄밀하게 반영, 표본 부족 시 가산점 0점)
        # ※ 가산 기준: 절대 승률이 아니라 '벤치마크(QQQ) 대비 알파'의 Wilson 90% 신뢰하한.
        #   상승장 성장주 유니버스에서 절대 승률은 대부분 베타이므로,
        #   그냥 지수를 산 것보다 나았는지를 기준으로 점수를 준다.
        #   벤치마크 수집 실패 시에만 절대 승률 하한으로 폴백한다.
        if bt_stats['sample_count'] >= 3:
            wr = bt_stats['win_rate']
            n = bt_stats['sample_count']
            avg_r = bt_stats['avg_return']
            use_alpha = bt_stats.get('alpha_win_rate_lb') is not None
            lb = bt_stats['alpha_win_rate_lb'] if use_alpha else bt_stats.get('win_rate_lb')
            basis = "QQQ 대비 초과수익" if use_alpha else "절대 승률"
            excess = bt_stats.get('avg_excess_return')

            if lb is None:
                reasons.append({'category': '과거 통계 검증', 'text': f"과거 2년 독립표본 {n}건이나 통계적 신뢰하한을 산출하지 못해 가산점은 부여하지 않았습니다."})
            elif lb >= 60:
                mom_score += 15
                reasons.append({'category': '과거 통계 검증', 'text': f"과거 2년 독립표본 {n}건 기준 {basis} 우위가 확인되었습니다 (승률 {wr}%, 평균 손익 {avg_r:+.1f}%, 초과수익 {excess:+.2f}%p, 신뢰하한 {lb}%)."})
                tags.append(f"백테스트승률{int(wr)}%")
            elif lb >= 45:
                mom_score += 10
                reasons.append({'category': '과거 통계 검증', 'text': f"과거 2년 독립표본 {n}건 기준 {basis}가 완만한 우위를 보였습니다 (승률 {wr}%, 초과수익 {excess if excess is not None else '-'}%p, 신뢰하한 {lb}%)."})
                tags.append(f"백테스트승률{int(wr)}%")
            elif excess is not None and excess < 0:
                mom_score -= 5
                reasons.append({'category': '과거 통계 검증', 'text': f"과거 2년 동일 패턴의 QQQ 대비 평균 초과수익이 {excess:+.2f}%p로 열위여서 보수적 감점(-5점)이 적용되었습니다 (독립표본 {n}건)."})
            elif wr < 50:
                mom_score -= 5
                reasons.append({'category': '과거 통계 검증', 'text': f"과거 2년 동일 패턴 승률이 {wr}%(독립표본 {n}건)로 저조하여 보수적 감점(-5점)이 적용되었습니다."})
            else:
                reasons.append({'category': '과거 통계 검증', 'text': f"과거 2년 승률 {wr}%(독립표본 {n}건)이나 {basis} 신뢰하한 {lb}%로 표본이 얇아 가산점은 부여하지 않았습니다."})
        else:
            # 증거 부재 = 0점 (중립 가산점 완전 배제)
            mom_score += 0
            reasons.append({'category': '과거 통계 검증', 'text': f"과거 2년간 보유기간 비중복 독립 표본({bt_stats['sample_count']}회)이 적어 과거 승률 수치는 산출하지 않았습니다."})
            tags.append("백테스트표본부족")
            
        # 2) 52주 고점 대비 견고함
        #    ※ df는 2년치이므로 df['High'].max()는 '2년 고점'이었음. 실제 52주(252거래일)로 한정.
        high_52 = float(df['High'].tail(min(252, len(df))).max())
        drop_from_high = ((high_52 - curr_price) / high_52) * 100
        if drop_from_high <= 15:
            mom_score += 15
            tags.append("신고가근접")
        else:
            mom_score += 8

        # --- [4] 성과 피드백 & 실패 페널티 적용 ---
        if adaptive_data:
            factor_adjustments = adaptive_data.get('factor_adjustments', {})
            cooldown_tickers = adaptive_data.get('cooldown_tickers', {})
            
            # 1) 팩터별 성공/실패율에 따른 가중치 보너스 또는 페널티 적용
            total_adj = 0
            for tag in tags:
                if tag in factor_adjustments:
                    adj = factor_adjustments[tag]
                    total_adj += adj
                    if adj < 0:
                        reasons.append({'category': '성과 피드백 보정', 'text': f"최근 '{tag}' 패턴의 실패율 상승으로 가중치 페널티 감점({adj}점)이 적용되었습니다."})
                    elif adj > 0:
                        reasons.append({'category': '성과 피드백 보정', 'text': f"최근 '{tag}' 패턴의 고승률 유지로 가중치 보너스(+{adj}점)가 가산되었습니다."})
            
            tech_score = max(0, tech_score + total_adj)
            
            # 2) 최근 14일 이내 손절선 이탈 종목 쿨다운 페널티 적용
            if ticker in cooldown_tickers:
                cd_info = cooldown_tickers[ticker]
                penalty = cd_info.get('penalty', -12)
                mom_score = max(0, mom_score + penalty)
                reasons.insert(0, {'category': '리스크 관리', 'text': f"최근 {cd_info['days_ago']}일 전 손절선 이탈({cd_info['reason']}) 이력으로 쿨다운 감점({penalty}점)이 적용되었습니다."})
                tags.insert(0, "최근손절쿨다운")
                pattern_status = "쿨다운(반등확인)"
                status_color = "#f04452"

        total_score = min(100, max(0, tech_score + fund_score + mom_score))

        # 목표가 및 손절가 계산
        bull_target_1 = pred.get('bull_target_1', round(curr_price * 1.05, 2))
        bull_target_2 = pred.get('bull_target_2', round(curr_price * 1.12, 2))
        stop_loss = pred.get('stop_loss', round(curr_price * 0.95, 2))
        
        target_1_pct = round(((bull_target_1 / curr_price) - 1) * 100, 1)
        target_2_pct = round(((bull_target_2 / curr_price) - 1) * 100, 1)
        stop_loss_pct = round(((stop_loss / curr_price) - 1) * 100, 1)
        
        potential_gain = max(0.01, bull_target_1 - curr_price)
        potential_loss = max(0.01, curr_price - stop_loss)
        risk_reward_ratio = round(potential_gain / potential_loss, 2)

        # 실전 진입 적격 여부 판정 (최소 점수 68점 & 손익비 1.20 이상 & 쿨다운 미해당 - 화면 설명과 100% 일치)
        is_qualified = (
            total_score >= 68 and
            risk_reward_ratio >= 1.20 and
            pattern_status != "쿨다운(반등확인)"
        )
        
        # 다각도 추천 근거 4개 엄선
        core_reasons = reasons[:4] if len(reasons) >= 4 else (reasons + [{'category': '종합 분석', 'text': "기술적 지표와 기본적 재무 안정성이 고루 뒷받침되는 종목입니다."}])[:4]
        
        return {
            'ticker': ticker,
            'name': name,
            'category': category,
            'current_price': round(curr_price, 2),
            'prev_price': round(prev_price, 2),
            'change_pct': round(change_pct, 2),
            'has_analyst_target': has_analyst_target,
            'target_price': target_price,
            'upside_pct': upside_pct,
            'analyst_count': analyst_count,
            'total_score': total_score,
            'tech_score': tech_score,
            'fund_score': fund_score,
            'mom_score': mom_score,
            'pattern_status': pattern_status,
            'status_color': status_color,
            'tags': tags[:4],
            'core_reasons': core_reasons,
            'fibonacci': fib,
            'trendline': trendline,
            'divergence': divergence,
            'backtest_stats': bt_stats,
            'bull_target_1': bull_target_1,
            'bull_target_2': bull_target_2,
            'stop_loss': stop_loss,
            'target_1_pct': target_1_pct,
            'target_2_pct': target_2_pct,
            'stop_loss_pct': stop_loss_pct,
            'risk_reward_ratio': risk_reward_ratio,
            'is_qualified': is_qualified,
            'strategy_version': 'v1.0.0',
            'rules': {'min_score': 68, 'min_rr': 1.20, 'holding_days': 20},
            'fee_slippage_pct': 0.25,
            'atr': pred.get('atr', round(curr_price * 0.03, 2)),
            'market_date': df.index[-1].date().isoformat(),
            'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M')
        }

    except Exception as e:
        print(f"[{ticker}] 고급 스크리닝 분석 실패: {e}")
        return None


def load_score_snapshot(expected_session: pd.Timestamp = None) -> Dict[str, Any]:
    """저장된 스캔 결과만 읽는다. 오래된 기록은 화면에서 기준일을 확인할 수 있게 남긴다."""
    from .db import db_load_daily_cache

    session = expected_session if expected_session is not None else latest_completed_market_session()
    session_date = session.date().isoformat()
    try:
        with open(RECOMMENDATION_CACHE_FILE, encoding='utf-8') as f:
            local = json.load(f)
        if not isinstance(local, dict) or not isinstance(local.get('recommendations'), list):
            local = {}
    except (OSError, ValueError):
        local = {}
    if local.get('market_date') == session_date:
        return local
    cloud = db_load_daily_cache(session_date)
    if cloud and all(r.get('market_date') == session_date for r in cloud):
        return {'date': session_date, 'market_date': session_date, 'recommendations': cloud}
    return local


def run_full_market_scan(force_refresh: bool = False, expected_session: pd.Timestamp = None) -> List[Dict[str, Any]]:
    """마지막 정규장 종가로 적격 종목을 선별하고 추천 이력과 캐시에 저장한다."""
    from .db import db_save_daily_cache, is_supabase_enabled
    from .tracker import get_adaptive_factor_weights, read_history_file, record_daily_recommendations

    session = expected_session if expected_session is not None else latest_completed_market_session()
    session_date = session.date().isoformat()
    if not force_refresh:
        cached = load_score_snapshot(session)
        if cached.get('market_date') == session_date:
            return cached['recommendations']

    adaptive_data = get_adaptive_factor_weights()

    from concurrent.futures import ThreadPoolExecutor, as_completed

    # 벤치마크(QQQ)는 전 종목이 공유하므로 스캔 시작 전 1회만 수집
    benchmark_series = get_benchmark_series(period='2y', refresh=True)
    if benchmark_series is not None:
        benchmark_series = benchmark_series.loc[:session]
    if benchmark_series is None or benchmark_series.empty or benchmark_series.index[-1] != session:
        raise RuntimeError(f'{session_date} QQQ 종가를 받지 못했습니다.')

    results = []
    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = [executor.submit(analyze_single_stock_advanced, item, adaptive_data,
                                   benchmark_series, session) for item in CORE_UNIVERSE]

        for future in as_completed(futures):
            try:
                res = future.result()
                if res and res.get('market_date') == session_date:
                    results.append(res)
            except Exception:
                pass
    if len(results) < len(CORE_UNIVERSE) * MIN_COVERAGE:
        raise RuntimeError(f'{session_date} 종가로 분석할 수 있는 점수제 종목이 '
                           f'{len(CORE_UNIVERSE)}개 중 {len(results)}개뿐이라 저장하지 않았습니다.')

    # 실전 진입 적격 종목만 선별 (최소 점수 68점 & 손익비 1.2 이상 & 쿨다운 미해당)
    qualified_results = [r for r in results if r.get('is_qualified', False)]
    qualified_results.sort(key=lambda x: (-x['total_score'], x['ticker']))
    top_picks = qualified_results[:7]

    # 적격 0건은 정상적인 결과일 수 있으므로(시장 국면 또는 패턴 신뢰도 미달),
    # 침묵하지 않고 근접 미달 상위 종목과 미달 사유를 진단으로 남긴다.
    scan_diagnostics = {
        'scanned': len(results),
        'universe_size': len(CORE_UNIVERSE),
        'qualified': len(qualified_results),
        'near_miss': []
    }
    if not qualified_results:
        near = sorted(results, key=lambda x: (-x['total_score'], x['ticker']))[:5]
        for r in near:
            blockers = []
            if r['total_score'] < 68:
                blockers.append(f"점수 {r['total_score']}/68")
            if r['risk_reward_ratio'] < 1.20:
                blockers.append(f"손익비 {r['risk_reward_ratio']}/1.20")
            if r['pattern_status'] == "쿨다운(반등확인)":
                blockers.append("쿨다운")
            scan_diagnostics['near_miss'].append({
                'ticker': r['ticker'],
                'name': r['name'],
                'total_score': r['total_score'],
                'risk_reward_ratio': r['risk_reward_ratio'],
                'blockers': blockers
            })
        near_desc = ', '.join(
            "{}({}점)".format(n['ticker'], n['total_score'])
            for n in scan_diagnostics['near_miss']
        )
        print("[스캔] 적격 종목 0건 (스캔 {}/{}). 근접: {}".format(
            len(results), len(CORE_UNIVERSE), near_desc))

    # 실시간 나스닥 거시 시장 레짐 산출 및 추천 메타데이터에 부착
    market_context = get_market_context_regime(benchmark_series)
    for p in top_picks:
        p['market_context'] = market_context
    
    def np_encoder(obj):
        if isinstance(obj, np.generic):
            return obj.item()
        return str(obj)

    if top_picks:
        record_daily_recommendations(top_picks)
    temporary_path = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', delete=False,
                                dir=os.path.dirname(RECOMMENDATION_CACHE_FILE)) as f:
            temporary_path = f.name
            json.dump({
                'date': session_date,
                'market_date': session_date,
                'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'recommendations': top_picks,
                'scan_diagnostics': scan_diagnostics,
                'history_total': len(read_history_file())    # 다음 스캔이 기록이 줄지 않았는지 확인하는 기준
            }, f, ensure_ascii=False, indent=2, default=np_encoder)
        os.replace(temporary_path, RECOMMENDATION_CACHE_FILE)
        temporary_path = None
    finally:
        if temporary_path is not None:
            os.unlink(temporary_path)

    # Supabase 클라우드 캐시 동시 저장
    if is_supabase_enabled():
        db_save_daily_cache(session_date, top_picks)
        
    return top_picks

