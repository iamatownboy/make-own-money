"""
quant_core/exit_paper.py
모의 기록(가짜 돈): 같은 추천을 현행 방법과 3ATR 추적 손절로 각각 팔았을 때를 나란히 기록한다.
앱의 추천·채점·알림에는 영향을 주지 않는다.

- 대상: PAPER_START 이후의 새 추천만. 그 전 시세는 과거 비교(scripts/exit_comparison.py)에 이미 썼다.
- 매수: 추천 다음 거래일 시가에 전액. 시가가 손절가 이하이거나 1차 목표 이상이면 두 방법 모두 매수하지 않는다.
- 채점: 매수 후 HORIZON 거래일의 재산. 먼저 판 돈은 그날부터 QQQ에 넣어 둔 것으로 계산한다.
"""

from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

PAPER_START = '2026-12-25'
METHODS = {'current': '현행 (손절 + 4단계 익절)', 'trail': '추적 손절 (3ATR)'}
HORIZON, FEE, ATR_MULT = 120, 0.0005, 3.0
ENDED_AFTER = 10      # 지수보다 이만큼 거래일이 뒤처지면 거래가 끝난 종목으로 본다


def wilder_atr(h, l, c, span: int = 14) -> np.ndarray:
    pc = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))
    return pd.Series(tr).ewm(alpha=1 / span, adjust=False).mean().values


def exit_fills(method, o, h, l, c, atr, s, L, H, low0, horizon=HORIZON):
    """s 봉 시가에 1주를 산 뒤의 매도 목록 [(봉, 가격, 비율)]. 같은 봉에서는 손절을 먼저 본다."""
    end = min(s + horizon - 1, len(c) - 1)
    fills, left, hit, bottom, peak = [], 1.0, 0, low0, o[s]
    for t in range(s, end + 1):
        def target():
            if hit == 0:
                return L + 0.5 * (H - L)
            return bottom + (0.5, 0.786, 1.31)[hit - 1] * (H - bottom)
        if method == 'current':
            while hit < 4 and o[t] >= target():
                fills.append((t, o[t], 0.25)); left -= 0.25; hit += 1
            if left <= 1e-9:
                return fills
        if method != 'time':
            stop = max(L, peak - ATR_MULT * atr[t - 1]) if method == 'trail' else L
            if l[t] <= stop:
                fills.append((t, min(o[t], stop), left))
                return fills
        if method == 'current':
            while hit < 4 and h[t] >= target():
                fills.append((t, target(), 0.25)); left -= 0.25; hit += 1
            if left <= 1e-9:
                return fills
        bottom, peak = min(bottom, l[t]), max(peak, h[t])
    fills.append((end, c[end], left))
    return fills


def wealth(fills, price, dates, bench, end_date):
    """매수 1.0 이 채점일에 얼마가 됐나. 판 돈은 그날 종가부터 지수에 둔다."""
    last = bench.asof(end_date)
    return sum(q * px * (1 - FEE) ** 2 / price * last / bench.asof(dates[t]) for t, px, q in fills)


def evaluate_exits(rec: Dict[str, Any], df: pd.DataFrame, bench: pd.DataFrame) -> Optional[Dict[str, Any]]:
    """두 방법의 성적. 시세가 덜 들어와 판단할 수 없으면 None (이전 기록을 그대로 둔다)."""
    rec_date = pd.Timestamp(rec['rec_date'])
    if df is None or df.empty or rec_date not in df.index or rec_date not in bench.index:
        return None
    if bench.index[-1] <= rec_date:
        return {'status': 'waiting'}
    base = df.index.get_loc(rec_date)
    s = base + 1
    k = bench.index.get_loc(rec_date) + 1                  # 지수 달력에서의 매수일
    end_date = bench.index[min(k + HORIZON - 1, len(bench) - 1)]
    behind = int((bench.index > df.index[-1]).sum())
    if s >= len(df) or df.index[s] != bench.index[k] or (df.index[-1] < end_date and behind < ENDED_AFTER):
        return None

    o, h, l, c = (df[x].values.astype(float) for x in ('Open', 'High', 'Low', 'Close'))
    scale = float(df['Scale'].iloc[base])                  # 추천 뒤 분할·배당으로 바뀐 가격 눈금 맞추기
    L, H = float(rec['L']) * scale, float(rec['H']) * scale
    if o[s] <= L or o[s] >= L + 0.5 * (H - L):
        return {'status': 'skipped', 'buy_date': str(df.index[s].date())}
    first = min(base, int(df.index.searchsorted(pd.Timestamp(rec.get('entry_date') or rec_date))))
    atr, low0 = wilder_atr(h, l, c), float(l[first:s].min())
    index_value = float(bench['Close'].asof(end_date) / bench['Open'].iloc[k])
    ended = len(bench) >= k + HORIZON or df.index[-1] < end_date
    out = {'status': 'done' if ended else 'open',
           'buy_date': str(df.index[s].date()), 'last_date': str(end_date.date()),
           'days': int(min(HORIZON, len(bench) - k)), 'qqq_ret': index_value - 1}
    for m in METHODS:
        # 아직 들고 있는 몫은 마지막 종가로 평가한다
        fills = exit_fills(m, o, h, l, c, atr, s, L, H, low0)
        value = float(wealth(fills, o[s], df.index, bench['Close'], end_date))
        out[m] = {'ret': value - 1, 'excess': value - index_value}
    return out


def update_paper(records: List[Dict[str, Any]], history: List[Dict[str, Any]],
                 quotes: Dict[str, pd.DataFrame], bench: pd.DataFrame) -> List[Dict[str, Any]]:
    """새 추천을 더하고 끝나지 않은 기록만 다시 채점한다. 추천 당시 값은 바꾸지 않는다."""
    records = list(records)
    seen = {r['id'] for r in records}
    for h in history:
        if h['rec_date'] >= PAPER_START and h['id'] not in seen:
            records.append({k: h.get(k) for k in ('id', 'ticker', 'tf', 'rec_date', 'entry_date', 'price', 'L', 'H')})
            seen.add(h['id'])
    for i, r in enumerate(records):
        old = r.get('eval') or {}
        if old.get('status') in ('done', 'skipped'):
            continue
        new = evaluate_exits(r, quotes.get(r['ticker']), bench)
        if new and (not old.get('last_date') or new.get('last_date', '') >= old['last_date']):
            records[i] = {**r, 'eval': new}
    return records


def paper_summary(records: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """일봉·주봉별 건수와 두 방법의 QQQ 대비 평균(%p). done = 채점 완료, open = 중간 점수."""
    out = {}
    for tf in ('1d', '1w'):
        ev = [r.get('eval') or {} for r in records if r['tf'] == tf]
        row: Dict[str, Any] = {'total': len(ev), 'skipped': sum(e.get('status') == 'skipped' for e in ev)}
        for status in ('done', 'open'):
            g = [e for e in ev if e.get('status') == status]
            row[status] = {'n': len(g), **{m: round(float(np.mean([e[m]['excess'] for e in g])) * 100, 2)
                                           if g else None for m in METHODS}}
        out[tf] = row
    return out
