"""
scripts/spread_check.py
과거 추천을 여러 종목에 나눠 샀다면 결과가 얼마나 달라졌는지 계산한다. 앱의 추천 규칙은 바꾸지 않는다.
여기서 나온 숫자를 quant_core/spread_picks.py 의 PAST 에 적어 화면에 쓴다.

- 신호: 일봉 스윙 +30%, 주봉 스윙 +50% (scripts/fib_strategy_backtest.run_rules 와 같은 진입 시점)
- 매수: 신호가 확정된 다음 거래일 시가
- 매도: 앱 규칙 (손절 + 4단계 익절). 일봉은 최대 120거래일, 주봉은 최대 260거래일
- 비용: 매수·매도 각각 0.05%
- 일봉과 주봉이 같은 스윙을 가리키면 앱의 카드처럼 한 번만 센다

사용
    python scripts/exit_comparison.py --download   # 시세 받기 (data/cache, git 제외)
    python scripts/spread_check.py
"""
import os
import pickle
import sys
from concurrent.futures import ProcessPoolExecutor

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from quant_core.exit_paper import FEE, exit_fills
from quant_core.pattern_setup import T1_ORIG, TIMEFRAMES, ZONE_TOLERANCE, to_weekly
from quant_core.spread_picks import spread_outcomes
from scripts.exit_comparison import CACHE_FILE
from scripts.fib_strategy_backtest import load_market, run_rules


def collect(tf):
    cfg = TIMEFRAMES[tf]
    assets, _, _ = load_market('stocks', '1d')
    with open(CACHE_FILE, 'rb') as f:
        calendar = pickle.load(f)['QQQ'].index
    rows = []
    for name, df in assets.items():
        bars = df
        if tf == '1w':
            bars = to_weekly(df)
            bars['member'] = df['member'].reindex(bars.index)
        o, h, l, c = (df[k].values.astype(float) for k in ('Open', 'High', 'Low', 'Close'))
        for x in run_rules(bars, cfg['swing'], cfg['max_bars'], FEE):
            bar, L, H = bars.iloc[x['entry_t']], x['L'], x['H']
            s = df.index.get_loc(bar.name) + 1
            if (s >= len(df) or bar['Low'] <= L or bar['Close'] > x['z1'] * (1 + ZONE_TOLERANCE)
                    or o[s] <= L or o[s] >= L + T1_ORIG * (H - L)):
                continue
            if calendar.searchsorted(df.index[s]) + cfg['eval_days'] > len(calendar):
                continue                               # 최대 보유 기간이 아직 다 지나지 않은 신호
            fills = exit_fills('current', o, h, l, c, None, s, L, H, bar['Low'], cfg['eval_days'])
            rows.append({'tf': tf, 'asset': name.split('#')[0], 'date': df.index[s], 'L': L, 'H': H,
                         'ret': sum(q * px for _, px, q in fills) / o[s] * (1 - FEE) ** 2 - 1})
    return pd.DataFrame(rows)


if __name__ == '__main__':
    with ProcessPoolExecutor(2) as pool:
        every = pd.concat(pool.map(collect, ('1d', '1w')), ignore_index=True)
    picks = every.drop_duplicates(['asset', 'L', 'H'])      # 일봉이 먼저라 일봉을 남긴다
    for label, d in (('일봉', every[every.tf == '1d']), ('주봉', every[every.tf == '1w']), ('화면에 쓰는 값', picks)):
        count, out = spread_outcomes(d.ret, d.date)
        print(f'[{label}] {len(d):,}건 중 {count:,}건 사용, {d.date.min():%Y-%m} ~ {d.date.max():%Y-%m}, '
              f'평균 {d.ret.mean() * 100:+.1f}%')
        for k, v in out.items():
            print(f"  {k:>2}종목: 손해 {v['loss']:.1f}%, 나쁜 경우 {v['bad']:+.1f}%")
