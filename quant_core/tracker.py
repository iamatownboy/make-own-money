"""
quant_core/tracker.py
퀀트 추천 종목 이력 기록, 실제 주가 성과 추적 및 규칙 기반 가중치 피드백(Feedback Loop) 모듈
"""

import os
import json
import pandas as pd
import numpy as np
import yfinance as yf
import re
import tempfile
import pytz
from datetime import date, datetime, timedelta
from typing import Dict, List, Any, Optional
from .db import db_load_history, db_upsert_history_items, is_supabase_enabled
from .data_loader import clean_ohlcv

HISTORY_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'recommendation_history.json')


# v1.1.0: '빗각돌파임박'을 추세선 바로 아래(3% 이내)에서만 인정. v1.0.0은 이미 한참 위에 있는 종목에도 8점을 줬다.
CURRENT_STRATEGY_VERSION = "v1.1.0"
CURRENT_STRATEGY_RULES = {
    "min_score": 68,
    "min_rr": 1.20,
    "holding_days": 20,
    "risk_model": "dynamic_volume_profile",
    "fee_slippage_pct": 0.25
}

# 추천일 시세가 적어 둔 추천가와 이보다 크게 다르면 분할 정보가 빠진 것으로 보고 손절·적중을 확정하지 않는다
MAX_REC_PRICE_GAP = 0.2


def get_iso_timestamp() -> str:
    """현재 시점의 ISO 8601 타임스탬프 (KST 기준) 반환"""
    try:
        kst = pytz.timezone('Asia/Seoul')
        return datetime.now(kst).isoformat()
    except Exception:
        return datetime.now().isoformat()


def get_ny_market_date_str() -> str:
    """미국 동부 뉴욕 증시(US/Eastern) 거래일 날짜 문자열 반환"""
    try:
        eastern = pytz.timezone('US/Eastern')
        return datetime.now(eastern).strftime('%Y-%m-%d')
    except Exception:
        return datetime.now().strftime('%Y-%m-%d')


def normalize_factor_tag(tag: str) -> str:
    """
    동적 수치가 포함된 태그를 정규화 버킷으로 분류하여
    통계적 표본이 안전하게 누적될 수 있도록 그룹화합니다.
    """
    m = re.search(r'월가목표\+?(-?\d+)', tag)
    if m:
        pct = int(m.group(1))
        if pct >= 25:
            return "월가괴리_25이상"
        elif pct >= 12:
            return "월가괴리_12_25"
        else:
            return "월가괴리_12미만"
            
    m_bt = re.search(r'백테스트승률(\d+)', tag)
    if m_bt:
        win = int(m_bt.group(1))
        if win >= 70:
            return "백테스트_승률70이상"
        elif win >= 55:
            return "백테스트_승률55_70"
        else:
            return "백테스트_승률55미만"
            
    return tag


def matched_adjustments(tags: List[str], factor_adjustments: Dict[str, int]) -> Dict[str, int]:
    """
    종목의 태그에 걸리는 보정 점수(0점 제외)를 돌려줍니다.
    보정표는 묶음 이름(예: 백테스트_승률70이상)으로 쌓이므로 같은 이름으로 바꿔 찾고, 같은 묶음은 한 번만 적용합니다.
    """
    names = dict.fromkeys(normalize_factor_tag(tag) for tag in tags)
    return {name: factor_adjustments[name] for name in names if factor_adjustments.get(name)}


def read_history_file() -> List[Dict[str, Any]]:
    """
    저장된 추천 기록 JSON을 읽습니다. 파일이 없으면 빈 목록입니다.
    있는데 읽을 수 없으면 멈춥니다. 빈 목록으로 보고 이어 쓰면 쌓아 둔 기록이 사라집니다.
    """
    if not os.path.exists(HISTORY_FILE):
        return []
    try:
        with open(HISTORY_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except ValueError as exc:
        raise RuntimeError(f'{os.path.basename(HISTORY_FILE)} 파일이 깨져 있어 멈췄습니다. '
                           f'깃 기록에서 되돌린 뒤 다시 실행하세요. ({exc})') from exc


def load_history() -> List[Dict[str, Any]]:
    """일일 스캔 JSON과 Supabase 추천 기록을 합쳐 읽습니다."""
    def _sanitize_item(it: Dict[str, Any]) -> Dict[str, Any]:
        if not it.get('strategy_version'):
            it['strategy_version'] = 'legacy'
        if not it.get('recommendation_id'):
            it['recommendation_id'] = f"{it.get('date')}_{it.get('ticker')}_{it.get('strategy_version')}"
        if 'fee_slippage_pct' not in it:
            it['fee_slippage_pct'] = 0.25
        return it

    local_items = [_sanitize_item(i) for i in read_history_file()]
    db_items = db_load_history()
    if not db_items:
        return local_items

    def _history_key(item: Dict[str, Any]) -> tuple[str, str, str]:
        return item['date'], item['ticker'], item['strategy_version']

    merged_items = {}
    for db_item in db_items:
        item = _sanitize_item(db_item)
        merged_items[_history_key(item)] = item
    for item in local_items:
        key = _history_key(item)
        db_item = merged_items.get(key)
        # 완료 기록을 우선하고 진행 상태가 같으면 일일 스캔 기록을 사용합니다.
        if not db_item or item.get('is_completed') or not db_item.get('is_completed'):
            merged_items[key] = item

    return sorted(merged_items.values(), key=lambda item: item['date'], reverse=True)


def save_history(
    history: List[Dict[str, Any]],
    *,
    updated_items: Optional[List[Dict[str, Any]]] = None,
    insert_only: bool = False,
):
    """로컬 JSON을 교체하고 Supabase에 갱신된 항목을 저장합니다."""
    temp_path = None
    try:
        history_directory = os.path.dirname(os.path.abspath(HISTORY_FILE))
        with tempfile.NamedTemporaryFile(
            mode='w', dir=history_directory, encoding='utf-8', delete=False
        ) as f:
            temp_path = f.name
            json.dump(history, f, ensure_ascii=False, indent=2)
        os.replace(temp_path, HISTORY_FILE)
        temp_path = None
    finally:
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass

    db_items = history if updated_items is None else updated_items
    if db_items and is_supabase_enabled():
        try:
            db_upsert_history_items(db_items, ignore_duplicates=insert_only)
        except Exception as e:
            print(f"Supabase 클라우드 DB 동기화 실패: {e}")


def record_daily_recommendations(recs: List[Dict[str, Any]]):
    """
    오늘 퀀트 엔진이 선별한 추천 종목들을 성과 추적 데이터베이스에 기록합니다.
    (동일 날짜·종목이라도 전략 버전이 다르면 고유 저장 지원: date + ticker + strategy_version)
    """
    history = load_history()
    today_str = get_ny_market_date_str()
    existing_keys = {
        f"{item['date']}_{item['ticker']}_{item.get('strategy_version', 'legacy')}"
        for item in history
    }
    
    added_items = []
    for r in recs:
        rec_date_val = r.get('market_date') or r.get('date') or today_str
        strat_ver = r.get('strategy_version') or CURRENT_STRATEGY_VERSION
        rec_id = f"{rec_date_val}_{r['ticker']}_{strat_ver}"

        if rec_id not in existing_keys:
            item = {
                'recommendation_id': rec_id,
                'strategy_version': strat_ver,
                'recommended_at': r.get('recommended_at', get_iso_timestamp()),
                'market_date': rec_date_val,
                'date': rec_date_val,
                'ticker': r['ticker'],
                'name': r['name'],
                'category': r.get('category', ''),
                'rec_price': r['current_price'],
                'target_price': r.get('bull_target_1', r['current_price'] * 1.08),
                'target_price_2': r.get('bull_target_2', r['current_price'] * 1.15),
                'stop_loss': r.get('stop_loss', r['current_price'] * 0.94),
                'expected_upside': r.get('upside_pct', 15.0),
                'ai_score': r.get('total_score', 80),
                'tags': r.get('all_tags') or r.get('tags', []),     # 화면용 4개가 아니라 전부 남겨야 팩터 통계가 쌓인다
                'pattern_status': r.get('pattern_status', '진입 적기'),
                'rules': r.get('rules', CURRENT_STRATEGY_RULES.copy()),
                'market_context': r.get('market_context', {'regime': '정상장세'}),
                'fee_slippage_pct': float(r.get('fee_slippage_pct', 0.25)),
                'status': 'HOLD',  # HOLD, WIN_TARGET1, WIN_TARGET2, STOP_LOSS
                'max_price': r['current_price'],
                'current_price': r['current_price'],
                'current_pnl_pct': 0.0,
                'realized_pnl_pct': None,
                'realized_pnl_net_pct': None,
                'hit_success': False,
                'is_completed': False
            }
            history.append(item)
            added_items.append(item)
            existing_keys.add(rec_id)
            
    if added_items:
        save_history(history, updated_items=added_items, insert_only=True)
    return history


def get_adaptive_factor_weights(
    strategy_version: str = CURRENT_STRATEGY_VERSION,
    *,
    history: List[Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    """
    과거 추천 이력의 성공/실패 데이터를 바탕으로:
    1. 각 팩터별 승률 및 가중치 보너스(+)/페널티(-) 계산 (1종목당 중복 태그 원천 제거)
    2. 최근 14일 내 손절 이탈 종목(쿨다운 대상) 식별
    3. 전략 버전(strategy_version)별 분리 필터링 적용
    """
    if history is None:
        history = load_history()
    if not history:
        return {
            'strategy_version': strategy_version,
            'factor_adjustments': {},
            'cooldown_tickers': {},
            'failure_notes': [],
            'boosted_factors': [],
            'penalized_factors': []
        }

    factor_stats = {}
    cooldown_tickers = {}
    failure_notes = []
    today_date = datetime.strptime(get_ny_market_date_str(), '%Y-%m-%d').date()

    for item in history:
        t = item['ticker']
        is_completed = item.get('is_completed', False)
        hit_success = item.get('hit_success', False)
        # 최근 14일(약 10거래일) 이내 손절 이탈 종목 쿨다운 등록 (포트폴리오 리스크 방어망: 전체 이력 대상)
        exit_kind = item.get('exit_kind')
        stopped = exit_kind in {'STOP', 'STOP_SAMEBAR'} or (
            not exit_kind and '손절' in (item.get('status') or item.get('failure_reason') or '')
        )
        if is_completed and not hit_success and stopped:
            stop_date_str = item.get('exit_date') or item.get('date', '')
            try:
                stop_date = datetime.strptime(stop_date_str, '%Y-%m-%d').date()
                days_ago = (today_date - stop_date).days
            except (TypeError, ValueError):
                days_ago = 999

            if 0 <= days_ago <= 14:
                stop_info = {
                    'ticker': t,
                    'name': item.get('name', t),
                    'date': stop_date_str,
                    'days_ago': days_ago,
                    'reason': item.get('failure_reason') or '손절선 이탈',
                    'penalty': -12
                }
                if t not in cooldown_tickers or days_ago < cooldown_tickers[t]['days_ago']:
                    cooldown_tickers[t] = stop_info
                if item.get('failure_reason'):
                    failure_notes.append({**stop_info, 'tag': (item.get('tags') or [''])[0]})

        # 전략 버전 분리: 요청된 전략 버전(v1.0.0 등)만 선별 집계 (서로 다른 룰셋 간 팩터 통계 오염 방지)
        if strategy_version and strategy_version != 'all':
            item_ver = item.get('strategy_version', 'legacy')
            if item_ver != strategy_version:
                continue

        # 팩터별 성패 집계 (정규화 버킷 적용 & 1추천당 중복 태그 set으로 원천 제거)
        if is_completed:
            normalized_tags = {
                normalize_factor_tag(tag)
                for tag in item.get('tags', [])
                if tag
            }
            for norm_tag in normalized_tags:
                if norm_tag not in factor_stats:
                    factor_stats[norm_tag] = {'total': 0, 'wins': 0, 'losses': 0}
                factor_stats[norm_tag]['total'] += 1
                if hit_success:
                    factor_stats[norm_tag]['wins'] += 1
                else:
                    factor_stats[norm_tag]['losses'] += 1

    # 팩터 가중치 조정값 산출 (통계적 과적합 방지: 표본 단계별 보정 상한 적용)
    # - 0~29건: 실험 단계, 가중치 변경 금지 (0점 고정)
    # - 30~99건: 참고 단계 (오차범위 ±18%p) -> 최대 ±2점 극히 제한 보정
    # - 100~299건: 1차 평가 가능 단계 (오차범위 ±10%p) -> 최대 ±5점 제한 보정
    # - 300건 이상: 통계적 안정 단계 -> 전체 반영
    factor_adjustments = {}
    boosted_factors = []
    penalized_factors = []

    for tag, stats in factor_stats.items():
        total = stats['total']
        if total < 30:
            # 0~29건: 실험 단계, 가중치 동결
            factor_adjustments[tag] = 0
            continue

        win_rate = (stats['wins'] / total) * 100
        if win_rate >= 70:
            raw_adj = 5 if win_rate >= 80 else 3
        elif win_rate <= 40:
            raw_adj = -10 if win_rate <= 25 else -6
        else:
            raw_adj = 0

        if total < 100:
            # 30~99건: 참고 단계 (오차 ±18%p, ±2점 제한)
            adj = max(-2, min(2, raw_adj))
        elif total < 300:
            # 100~299건: 1차 평가 단계 (오차 ±10%p, ±5점 제한)
            adj = max(-5, min(5, raw_adj))
        else:
            # 300건 이상: 통계적 안정 단계
            adj = raw_adj

        factor_adjustments[tag] = adj
        if adj > 0:
            boosted_factors.append({
                'tag': tag,
                'win_rate': round(win_rate, 1),
                'adj': f"+{adj}점 (표본 {total}건)",
                'samples': total
            })
        elif adj < 0:
            penalized_factors.append({
                'tag': tag,
                'win_rate': round(win_rate, 1),
                'adj': f"{adj}점 (표본 {total}건)",
                'samples': total
            })

    return {
        'strategy_version': strategy_version,
        'factor_adjustments': factor_adjustments,
        'cooldown_tickers': cooldown_tickers,
        'failure_notes': sorted(failure_notes, key=lambda item: item['date'])[-5:],
        'boosted_factors': boosted_factors,
        'penalized_factors': penalized_factors
    }


def evaluate_and_learn_from_history(
    strategy_version: str = CURRENT_STRATEGY_VERSION,
    *,
    refresh_prices: bool = True,
    through_date: date | str | None = None,
    history: List[Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    """
    과거에 추천했던 모든 종목들의 실제 주가를 야후 파이낸스로 재조회하여:
    1. 실제 목표가 도달/손절선 이탈 여부 실시간 판정
    2. 전략 버전(strategy_version)별 독립 성과 집계 (v1.1.0, v1.0.0, legacy 분리)
    3. 팩터별 실시간 승률(태그 중복 제거) 및 기대값/Profit Factor 산출

    화면에서는 refresh_prices=False로 저장된 결과만 집계합니다. 이미 읽은 기록이 있으면 history로 넘깁니다.
    """
    if history is None:
        history = load_history()
    if not history:
        return {
            'strategy_version': strategy_version,
            'selected_version': strategy_version,
            'available_versions': [CURRENT_STRATEGY_VERSION],
            'total_recs': 0,
            'completed_count': 0,
            'ongoing_count': 0,
            'completed_signal_dates': 0,
            'completed_tickers': 0,
            'top_ticker': None,
            'avg_return_net_without_top': None,
            'realized_return_samples': 0,
            'wins': 0,
            'losses': 0,
            'win_rate': 0.0,
            'avg_return': 0.0,
            'avg_return_net': 0.0,
            'benchmark_ticker': 'QQQ',
            'avg_benchmark_return': None,
            'avg_excess_return': None,
            'alpha_win_rate': None,
            'alpha_win_rate_lb': None,
            'excess_tstat': None,
            'alpha_is_significant': False,
            'benchmark_samples': 0,
            'avg_win': 0.0,
            'avg_loss': 0.0,
            'expected_value': 0.0,
            'profit_factor': 0.0,
            'profit_factor_display': "0.00",
            'sample_tier': "실험 단계 (0~29건)",
            'sample_tier_desc': "표본 축적 단계로, 통계적 왜곡 방지를 위해 가중치 변경이 동결되어 있습니다.",
            'sample_error_margin': "±20%p 이상",
            'history_items': [],
            'best_factors': [],
            'adaptive_weights': get_adaptive_factor_weights(strategy_version=strategy_version, history=history)
        }

    if refresh_prices:
        updated_items = _refresh_open_recommendations(history, through_date)
        # QQQ 수익률은 JSON 기록에만 남긴다 (Supabase 표에는 그 칸이 없다)
        if _fill_benchmark_returns(history) or updated_items:
            save_history(history, updated_items=updated_items)

    return _summarize_history(history, strategy_version)


def _fill_benchmark_returns(history: List[Dict[str, Any]]) -> int:
    """완료된 추천마다 같은 기간 QQQ 수익률(%)을 기록에 남기고 새로 채운 건수를 돌려줍니다. 화면은 이 값을 읽기만 합니다."""
    missing = [it for it in history if it.get('is_completed') and it.get('date') and it.get('exit_date')
               and it.get('benchmark_return_pct') is None]
    if not missing:
        return 0
    from .screener import benchmark_return_between, get_benchmark_series
    series = get_benchmark_series(period='2y')
    if series is None or series.empty:
        return 0
    filled = 0
    for it in missing:
        # 청산일 종가가 아직 없으면 전날 값으로 굳어 버리므로 다음 스캔까지 비워 둔다
        if pd.Timestamp(it['exit_date']) > series.index[-1]:
            continue
        benchmark_return = benchmark_return_between(series, it['date'], it['exit_date'])
        if benchmark_return is not None:
            it['benchmark_return_pct'] = round(benchmark_return, 2)
            filled += 1
    return filled


def _refresh_open_recommendations(
    history: List[Dict[str, Any]], through_date: date | str | None
) -> List[Dict[str, Any]]:
    cutoff = pd.Timestamp(through_date).date() if through_date is not None else None
    pending = []
    earliest_dates = {}
    for item in history:
        if item.get('is_completed'):
            continue
        try:
            rec_date = datetime.strptime(item.get('date', ''), '%Y-%m-%d').date()
        except (TypeError, ValueError):
            continue
        if cutoff is not None and rec_date > cutoff:
            continue
        ticker = item['ticker']
        pending.append((item, rec_date))
        earliest_dates[ticker] = min(rec_date, earliest_dates.get(ticker, rec_date))

    # 추적이 한동안 쉬었어도 초기 목표가/손절가 도달을 확인할 수 있게 진입일부터 조회한다.
    stock_dfs = {}
    for ticker, rec_date in earliest_dates.items():
        try:
            start = rec_date - timedelta(days=7)
            # 배당 보정(auto_adjust)을 끈다. 켜면 배당락 뒤 지난 가격이 낮아져 적어 둔 손절가에 닿은 것처럼 보인다.
            raw = yf.Ticker(ticker).history(start=start.isoformat(), interval='1d', auto_adjust=False)
            df = clean_ohlcv(raw)
            if df is not None and not df.empty and {'Open', 'High', 'Low', 'Close'} <= set(df.columns):
                splits = raw['Stock Splits'] if 'Stock Splits' in raw.columns else pd.Series(dtype=float)
                stock_dfs[ticker] = (df.loc[df.index.date <= cutoff] if cutoff is not None else df,
                                     splits[splits > 0])
        except Exception:
            pass

    updated_items = []
    for item, rec_date in pending:
        df, splits = stock_dfs.get(item['ticker'], (None, None))
        if df is None or df.empty or df.index[0].date() > rec_date:
            continue

        try:
            rec_p = float(item.get('rec_price') or 0)
            target = float(item.get('target_price') or 0)
            stop = float(item.get('stop_loss') or 0)
            fee = float(item.get('fee_slippage_pct', 0.25))
        except (TypeError, ValueError):
            continue
        if not np.isfinite(rec_p) or rec_p <= 0 or not np.isfinite(fee):
            continue

        # 야후는 분할 뒤 지난 가격까지 새 단위로 바꾼다. 적어 둔 추천가·목표가·손절가와 같은 단위로 되돌린다.
        split_factor = 1.0
        if not splits.empty:
            split_factor = float(splits[pd.DatetimeIndex(splits.index).date > rec_date].prod())
        df = df[['Open', 'High', 'Low', 'Close']] * split_factor
        rec_day_close = df.loc[df.index.date == rec_date, 'Close']
        if not rec_day_close.empty and abs(float(rec_day_close.iloc[-1]) / rec_p - 1) > MAX_REC_PRICE_GAP:
            print(f"[채점 보류] {item['ticker']} {rec_date}: 추천가 ${rec_p:.2f}와 시세 "
                  f"${float(rec_day_close.iloc[-1]):.2f}의 차이가 커서 판정하지 않았습니다.")
            continue

        previous = item.copy()
        holding_days = (item.get('rules') or {}).get('holding_days')
        if not isinstance(holding_days, int) or holding_days < 1:
            holding_days = CURRENT_STRATEGY_RULES['holding_days']
        observed = df.loc[df.index.date > rec_date].head(holding_days)
        if observed.empty:
            continue

        exit_kind = None
        exit_price = None
        gapped = False
        for bar_date, row in observed.iterrows():
            opening = float(row['Open'])
            hit_target = target > 0 and row['High'] >= target
            hit_stop = stop > 0 and row['Low'] <= stop
            if target > 0 and opening >= target:
                exit_kind, exit_price, gapped = 'TARGET', opening, True
            elif stop > 0 and opening <= stop:
                exit_kind, exit_price, gapped = 'STOP', opening, True
            elif hit_stop:
                exit_kind, exit_price = ('STOP_SAMEBAR' if hit_target else 'STOP'), stop
            elif hit_target:
                exit_kind, exit_price = 'TARGET', target
            if exit_kind:
                observed = observed.loc[:bar_date]
                break

        close = float(observed['Close'].iloc[-1])
        item['current_price'] = round(close, 2)
        item['current_pnl_pct'] = round((close / rec_p - 1) * 100, 2)
        item['max_price'] = round(max(rec_p, float(observed['High'].max())), 2)

        if exit_kind is None and len(observed) == holding_days:
            exit_kind, exit_price = 'TIME', close
        if exit_kind is None:
            item['status'] = f'📈 보유 {len(observed)}일차 추적 중'
            item['hit_success'] = False
            item['is_completed'] = False
        else:
            exit_date = observed.index[-1]
            realized = round((exit_price / rec_p - 1) * 100, 2)
            item.update(
                is_completed=True,
                exit_price=round(exit_price, 2),
                exit_date=exit_date.date().isoformat(),
                exit_kind=exit_kind,
                exit_gapped=gapped,
                realized_pnl_pct=realized,
                realized_pnl_net_pct=round(realized - fee, 2),
                hit_success=exit_kind == 'TARGET' or (exit_kind == 'TIME' and exit_price >= rec_p),
                failure_reason=None,
            )

            if exit_kind == 'TARGET':
                item['status'] = '🎯 목표가 갭 도달 (성공)' if gapped else '🎯 목표가 도달 (성공)'
            elif exit_kind == 'TIME':
                item['status'] = '기간 만료 마감'
                if not item['hit_success']:
                    item['failure_reason'] = f"보유 기간 만료 종가 ${exit_price:.2f} · 추천가 ${rec_p:.2f}"
            elif exit_kind == 'STOP_SAMEBAR':
                item['status'] = '⚠️ 변동성 손절 이탈 (동일봉 도달)'
                item['failure_reason'] = f"같은 거래일에 목표가와 손절가에 모두 도달해 손절가 ${stop:.2f} 적용"
            elif gapped:
                item['status'] = '⚠️ 갭하락 손절 이탈 (시가 체결)'
                item['failure_reason'] = f"시가 ${exit_price:.2f}가 손절가 ${stop:.2f} 이하여서 시가 적용"
            else:
                item['status'] = '⚠️ 손절선 이탈'
                item['failure_reason'] = f"장중 손절가 ${stop:.2f} 도달"

        if item != previous:
            updated_items.append(item)
    return updated_items


def _summarize_history(history: List[Dict[str, Any]], strategy_version: str) -> Dict[str, Any]:
    available_versions = sorted(list({item.get('strategy_version', 'legacy') for item in history}))
    if CURRENT_STRATEGY_VERSION not in available_versions:
        available_versions.insert(0, CURRENT_STRATEGY_VERSION)

    # 3. 요청된 전략 버전 필터링 (버전별 독립 평가)
    if strategy_version and strategy_version != 'all':
        eval_items = [it for it in history if it.get('strategy_version', 'legacy') == strategy_version]
    else:
        eval_items = history

    completed_items = [it for it in eval_items if it.get('is_completed', False)]
    completed_samples = len(completed_items)
    completed_signal_dates = len({it['date'] for it in completed_items if it.get('date')})
    ongoing_count = len([it for it in eval_items if not it.get('is_completed', False)])
    wins = len([it for it in completed_items if it.get('hit_success', False)])
    losses = completed_samples - wins

    total_pnls = []
    total_net_pnls = []
    net_by_ticker = {}
    for it in completed_items:
        try:
            pnl = float(it.get('realized_pnl_pct'))
            fee = float(it.get('fee_slippage_pct', 0.25))
        except (TypeError, ValueError):
            continue
        if np.isfinite(pnl) and np.isfinite(fee):
            total_pnls.append(pnl)
            total_net_pnls.append(pnl - fee)
            net_by_ticker.setdefault(it['ticker'], []).append(pnl - fee)

    win_rate = (wins / completed_samples * 100) if completed_samples > 0 else 0.0
    avg_return = float(np.mean(total_pnls)) if total_pnls else 0.0
    avg_return_net = float(np.mean(total_net_pnls)) if total_net_pnls else 0.0

    # 한 종목이 평균을 끌어올렸는지 볼 수 있게, 가장 많이 번 종목을 뺀 평균을 함께 낸다
    top_ticker = max(net_by_ticker, key=lambda t: sum(net_by_ticker[t])) if len(net_by_ticker) > 1 else None
    others = [pnl for t, pnls in net_by_ticker.items() if t != top_ticker for pnl in pnls]
    avg_return_net_without_top = round(float(np.mean(others)), 1) if top_ticker else None

    # ── 벤치마크(QQQ) 대비 초과수익 집계 ────────────────────────────────
    # 상승장 유니버스에서는 절대 승률 대부분이 시장 베타다.
    # '같은 기간 그냥 지수를 샀을 때보다 나았는가'를 별도 지표로 산출한다.
    excess_list = []
    bench_list = []
    for it in completed_items:
        pnl, b_ret = it.get('realized_pnl_pct'), it.get('benchmark_return_pct')
        if pnl is None or b_ret is None:
            continue
        excess_list.append(pnl - float(it.get('fee_slippage_pct', 0.25)) - b_ret)
        bench_list.append(b_ret)

    if excess_list:
        from .screener import wilson_lower_bound
        alpha_wins = sum(1 for e in excess_list if e > 0)
        alpha_win_rate = round((alpha_wins / len(excess_list)) * 100, 1)
        alpha_win_rate_lb = round(wilson_lower_bound(alpha_wins, len(excess_list)), 1)
        avg_excess_return = round(float(np.mean(excess_list)), 2)
        avg_benchmark_return = round(float(np.mean(bench_list)), 2)
        # 초과수익의 통계적 유의성 (|t| > 1.96 이면 95% 유의)
        if len(excess_list) >= 2:
            se = float(np.std(excess_list, ddof=1)) / np.sqrt(len(excess_list))
            excess_tstat = round(avg_excess_return / se, 2) if se > 0 else 0.0
        else:
            excess_tstat = 0.0
        alpha_is_significant = bool(abs(excess_tstat) > 1.96)
    else:
        alpha_win_rate = None
        alpha_win_rate_lb = None
        avg_excess_return = None
        avg_benchmark_return = None
        excess_tstat = None
        alpha_is_significant = False

    # 팩터별 승률 집계 (1추천당 중복 태그 set으로 원천 제거)
    factor_hits = {}
    for it in completed_items:
        normalized_tags = {
            normalize_factor_tag(tag)
            for tag in it.get('tags', [])
            if tag
        }
        for norm_tag in normalized_tags:
            if norm_tag not in factor_hits:
                factor_hits[norm_tag] = {'total': 0, 'wins': 0}
            factor_hits[norm_tag]['total'] += 1
            if it.get('hit_success', False):
                factor_hits[norm_tag]['wins'] += 1

    win_pnls = [p for p in total_pnls if p > 0]
    loss_pnls = [p for p in total_pnls if p <= 0]
    avg_win = float(np.mean(win_pnls)) if win_pnls else 0.0
    avg_loss = float(np.mean(loss_pnls)) if loss_pnls else 0.0

    sum_win = float(sum(win_pnls)) if win_pnls else 0.0
    sum_loss = float(abs(sum(loss_pnls))) if loss_pnls else 0.0

    if sum_loss > 0:
        profit_factor = round(sum_win / sum_loss, 2)
        profit_factor_display = f"{profit_factor:.2f}"
    elif sum_win > 0:
        profit_factor = 99.9
        profit_factor_display = "손실 없음 (∞)"
    else:
        profit_factor = 0.0
        profit_factor_display = "0.00"

    # 관측된 거래당 순손익의 평균. 목표가 도달 여부와 금전적 손익은 서로 다른 분류다.
    expected_value = round(avg_return_net, 2)

    # 표본 수에 따른 통계적 신뢰도 단계
    if completed_samples < 30:
        sample_tier = "실험 단계 (0~29건)"
        sample_tier_desc = "표본 축적 단계로, 통계적 왜곡 방지를 위해 가중치 변경이 동결되어 있습니다."
        sample_error_margin = "±20%p 이상"
    elif completed_samples < 100:
        sample_tier = "참고 단계 (30~99건)"
        sample_tier_desc = "완료 기록이 30~99건인 팩터는 최대 ±2점까지 보정합니다."
        sample_error_margin = "대략 ±18%p"
    elif completed_samples < 300:
        sample_tier = "1차 평가 단계 (100~299건)"
        sample_tier_desc = "완료 기록이 100~299건인 팩터는 최대 ±5점까지 보정합니다."
        sample_error_margin = "대략 ±10%p"
    else:
        sample_tier = "통계적 안정 단계 (300건 이상)"
        sample_tier_desc = "완료 기록이 300건 이상인 팩터에는 표본 수에 따른 보정 상한을 풀어 줍니다."
        sample_error_margin = "±5%p 이내"

    best_factors = []
    for tag, counts in factor_hits.items():
        if counts['total'] >= 1:
            f_rate = (counts['wins'] / counts['total']) * 100
            best_factors.append({
                'factor': tag,
                'win_rate': round(f_rate, 1),
                'count': counts['total']
            })
    best_factors.sort(key=lambda x: x['win_rate'], reverse=True)

    adaptive_weights = get_adaptive_factor_weights(strategy_version=strategy_version, history=history)

    return {
        'strategy_version': CURRENT_STRATEGY_VERSION,
        'strategy_rules': CURRENT_STRATEGY_RULES,
        'selected_version': strategy_version,
        'available_versions': available_versions,
        'total_recs': len(eval_items),
        'completed_count': completed_samples,
        'ongoing_count': ongoing_count,
        'completed_signal_dates': completed_signal_dates,
        'completed_tickers': len({it['ticker'] for it in completed_items}),
        'top_ticker': top_ticker,
        'avg_return_net_without_top': avg_return_net_without_top,
        'realized_return_samples': len(total_net_pnls),
        'wins': wins,
        'losses': losses,
        'win_rate': round(win_rate, 1),
        'avg_return': round(avg_return, 1),
        'avg_return_net': round(avg_return_net, 1),
        'benchmark_ticker': 'QQQ',
        'avg_benchmark_return': avg_benchmark_return,
        'avg_excess_return': avg_excess_return,
        'alpha_win_rate': alpha_win_rate,
        'alpha_win_rate_lb': alpha_win_rate_lb,
        'excess_tstat': excess_tstat,
        'alpha_is_significant': alpha_is_significant,
        'benchmark_samples': len(excess_list),
        'avg_win': round(avg_win, 2),
        'avg_loss': round(avg_loss, 2),
        'expected_value': expected_value,
        'profit_factor': profit_factor,
        'profit_factor_display': profit_factor_display,
        'sample_tier': sample_tier,
        'sample_tier_desc': sample_tier_desc,
        'sample_error_margin': sample_error_margin,
        'history_items': eval_items[::-1],
        'best_factors': best_factors[:4],
        'adaptive_weights': adaptive_weights
    }

