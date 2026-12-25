"""
scripts/exit_comparison.py
같은 자리에서 샀을 때 '파는 방법'만 바꾸면 결과가 달라지는지 비교한다. 연구용이며 앱의 추천 규칙은 바꾸지 않는다.

아래 설계는 결과를 보기 전에 정했다.
- 신호  : 일봉 스윙 +30%, 0.786 매수 구간 진입 (scripts/fib_strategy_backtest.run_rules 와 같은 진입 시점)
- 매수  : 신호가 확정된 다음 거래일 시가에 전액 (장 마감 뒤 추천을 보고 실제로 할 수 있는 매수)
- 매도  : METHODS 네 가지. 모두 최대 120거래일
- 채점  : 매수 후 120거래일 시점의 재산. 먼저 판 돈은 그날부터 지수에 넣어 둔 것으로 계산해 보유 기간 차이를 없앤다
- 비용  : 주식 매수·매도 각각 0.05%
- 시험지: 연습 = 2021-06 까지 진입, 숨김 = 2022-01 이후 진입 (120거래일이 다 지난 신호만)
- 합격선: QQQ 대비 초과수익의 95% 구간이 종목 묶음, 6개월 블록 묶음 모두에서 0보다 클 것
          연습 구간에서 현행 외 평균이 가장 높은 방법 1개만 숨김 구간에서 시험한다 (--holdout)

사용
    python scripts/exit_comparison.py --download   # 시세 받기 (data/cache, git 제외)
    python scripts/exit_comparison.py              # 연습 구간 비교
    python scripts/exit_comparison.py --holdout 방법이름
"""
import argparse
import os
import pickle
import sys
import time

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from quant_core.exit_paper import FEE, HORIZON, exit_fills, wealth, wilder_atr
from scripts.fib_strategy_backtest import (CACHE, MEMBERSHIP_PATH, cluster_bootstrap, load_market, run_rules)

METHODS = {'current': '현행 (손절 + 4단계 익절)', 'stop_hold': '손절만, 익절 없음',
           'trail': '손절 + 3ATR 추적 손절', 'time': '손절·익절 없이 120일 보유'}
SWING = 0.30
TRAIN_END, HOLDOUT_START = pd.Timestamp('2021-06-30'), pd.Timestamp('2022-01-01')
CACHE_FILE = os.path.join(CACHE, 'sp500_ohlc.pkl')


def download():
    import yfinance as yf
    names = sorted(pd.read_csv(MEMBERSHIP_PATH)['ticker'].astype(str).unique()) + ['SPY', 'QQQ']
    os.makedirs(CACHE, exist_ok=True)
    out = pickle.load(open(CACHE_FILE, 'rb')) if os.path.exists(CACHE_FILE) else {}
    todo = [n for n in names if n not in out]
    for k in range(0, len(todo), 50):
        chunk = todo[k:k + 50]
        df = yf.download([n.replace('.', '-') for n in chunk], start='2012-06-01', auto_adjust=True,
                         progress=False, group_by='ticker', threads=True)
        for n in chunk:
            try:
                d = df[n.replace('.', '-')][['Open', 'High', 'Low', 'Close', 'Volume']].dropna()
            except KeyError:
                continue
            if len(d):
                out[n] = d
        with open(CACHE_FILE, 'wb') as f:
            pickle.dump(out, f)
        print(f'{min(k + 50, len(todo))}/{len(todo)} (확보 {len(out)})', flush=True)
        time.sleep(1)


def collect(holdout):
    assets, _, _ = load_market('stocks', '1d')
    raw = pickle.load(open(CACHE_FILE, 'rb'))
    benches = {b: raw[b] for b in ('QQQ', 'SPY')}
    cal = benches['QQQ'].index
    rows = []
    for name, df in assets.items():
        o, h, l, c = (df[k].values.astype(float) for k in ('Open', 'High', 'Low', 'Close'))
        atr = wilder_atr(h, l, c)
        for x in run_rules(df, SWING, HORIZON, FEE):
            e, s, L, H = x['entry_t'], x['entry_t'] + 1, x['L'], x['H']
            if s >= len(c) or l[e] <= L or c[e] > x['z1'] * 1.02 or o[s] <= L or o[s] >= L + 0.5 * (H - L):
                continue
            d = df.index[s]
            if (d < HOLDOUT_START) if holdout else (d > TRAIN_END):
                continue
            k = cal.searchsorted(d)
            if k + HORIZON - 1 >= len(cal):
                continue                               # 120거래일이 아직 다 지나지 않은 신호
            end_date = cal[k + HORIZON - 1]
            row = {'asset': name.split('#')[0], 'date': d}
            for b, bd in benches.items():
                row[b] = bd['Close'].asof(end_date) / bd['Open'].asof(d)
            for m in METHODS:
                f = exit_fills(m, o, h, l, c, atr, s, L, H, l[e])
                row[f'{m}_raw'] = sum(q * px for _, px, q in f) / o[s] * (1 - FEE) ** 2 - 1
                row[f'{m}_days'] = sum(q * (t - s + 1) for t, _, q in f)
                for b, bd in benches.items():
                    row[f'{m}_{b}'] = wealth(f, o[s], df.index, bd['Close'], end_date) - row[b]
            rows.append(row)
    return pd.DataFrame(rows)


def block_ci(x, dates, block=6, n_boot=4000, seed=7):
    """연속한 6개월을 한 덩어리로 뽑는 부트스트랩. 120거래일 보유가 서로 겹치는 상관을 반영한다."""
    p = dates.dt.to_period('M')
    months = pd.period_range(p.min(), p.max(), freq='M')
    g = pd.DataFrame({'x': x.values, 'p': p.values}).groupby('p')['x'].agg(['sum', 'count']).reindex(months, fill_value=0).values
    rng, n = np.random.default_rng(seed), len(g)
    starts = rng.integers(0, n, (n_boot, int(np.ceil(n / block))))
    idx = ((starts[:, :, None] + np.arange(block)) % n).reshape(n_boot, -1)[:, :n]
    s = g[idx].sum(axis=1)
    return np.percentile(s[:, 0] / np.maximum(s[:, 1], 1), [2.5, 97.5])


def line(x, d):
    _, lo, hi = cluster_bootstrap(x, d.asset)
    blo, bhi = block_ci(x, d.date)
    return (f'{x.mean() * 100:+6.2f}%p  종목묶음[{lo * 100:+.2f},{hi * 100:+.2f}] '
            f'6개월블록[{blo * 100:+.2f},{bhi * 100:+.2f}]'), lo > 0 and blo > 0


def report(d, methods):
    print(f'신호 {len(d):,}건, 종목 {d.asset.nunique()}개, 진입 {d.date.min():%Y-%m-%d} ~ {d.date.max():%Y-%m-%d}')
    print(f'같은 120일 지수: QQQ {(d.QQQ.mean() - 1) * 100:+.2f}%  SPY {(d.SPY.mean() - 1) * 100:+.2f}%')
    for m in methods:
        r = d[f'{m}_raw']
        q, ok = line(d[f'{m}_QQQ'], d)
        print(f'\n[{METHODS[m]}] 평균 {r.mean() * 100:+.2f}%  중앙값 {r.median() * 100:+.2f}%  이익 비율 {(r > 0).mean() * 100:.1f}%  '
              f'하위5% {r.quantile(.05) * 100:+.1f}%  평균보유 {d[f"{m}_days"].mean():.0f}일')
        print('  QQQ 대비', q, '=> 합격' if ok else '=> 불합격')
        print('  SPY 대비', line(d[f'{m}_SPY'], d)[0])
        if m != 'current':
            print('  현행 대비', line(d[f'{m}_QQQ'] - d.current_QQQ, d)[0])
            top = d[f'{m}_QQQ'].sort_values().iloc[:-max(1, len(d) // 50)]
            print(f'  상위 2% 거래 제외 시 QQQ 대비 {top.mean() * 100:+.2f}%p')


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--download', action='store_true')
    ap.add_argument('--holdout', choices=[m for m in METHODS if m != 'current'])
    a = ap.parse_args()
    if a.download:
        download()
    else:
        report(collect(bool(a.holdout)), ['current', a.holdout] if a.holdout else list(METHODS))
