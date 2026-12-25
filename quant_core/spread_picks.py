"""
quant_core/spread_picks.py
추천을 한 종목만 샀을 때와 여러 종목에 같은 금액씩 나눠 샀을 때를 비교한다.
화면에 보여 주기만 하며 추천·채점·알림에는 영향을 주지 않는다.

계산 (실제 추천과 과거 시험에 똑같이 쓴다)
- 같은 반년 안에 나온 추천에서 k개를 무작위로 골라 같은 금액씩 산 결과를 여러 번 구한다.
  여러 시기를 섞어 고르면 오르는 장과 내리는 장이 서로 상쇄되어 실제보다 안전해 보인다.
- 추천이 MIN_PICKS건보다 적은 반년은 뺀다.
"""

from typing import Any, Dict, Iterable, Tuple

import numpy as np
import pandas as pd

SIZES = (1, 3, 5, 10)
MIN_PICKS = 20
DRAWS = 20000

# 과거 시험: S&P 500 과거 구성종목의 2013~2026년 일봉·주봉 추천 (python scripts/spread_check.py)
PAST_PICKS = 1530
PAST = {1: {'loss': 54.1, 'bad': -16.7}, 3: {'loss': 36.7, 'bad': -11.1},
        5: {'loss': 32.2, 'bad': -8.6}, 10: {'loss': 24.4, 'bad': -5.3}}


def spread_outcomes(returns: Iterable[float], dates: Iterable[Any]) -> Tuple[int, Dict[int, Dict[str, float]]]:
    """
    (계산에 쓴 추천 수, {나눠 산 종목 수: {'loss': 합쳐서 손해였던 비율(%), 'bad': 20번 중 1번은 이보다 나빴던 수익률(%)}}).
    추천이 MIN_PICKS건 이상인 반년이 없으면 (0, {}).
    """
    picks = pd.DataFrame({'ret': list(returns), 'date': pd.to_datetime(list(dates))})
    half = picks.date.dt.year * 2 + (picks.date.dt.month > 6)
    groups = [g.ret.to_numpy(float) for _, g in picks.groupby(half) if len(g) >= MIN_PICKS]
    if not groups:
        return 0, {}
    rng, total = np.random.default_rng(0), sum(len(g) for g in groups)
    sizes, results = np.array(SIZES), []
    for g in groups:
        order = rng.random((round(DRAWS * len(g) / total), len(g))).argsort(axis=1)[:, :max(SIZES)]
        results.append(g[order].cumsum(axis=1)[:, sizes - 1] / sizes)
    avg = np.vstack(results)
    return total, {k: {'loss': round(float((avg[:, i] < 0).mean() * 100), 1),
                       'bad': round(float(np.percentile(avg[:, i], 5) * 100), 1)} for i, k in enumerate(SIZES)}
