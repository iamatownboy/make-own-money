import json

import numpy as np
import pandas as pd
import pytest

from quant_core import exit_paper as ep
from quant_core import pattern_scanner as ps


def flat(n, p=100.0):
    return pd.DataFrame({'Open': p, 'High': p + 1, 'Low': p - 1, 'Close': p, 'Volume': 1.0, 'Scale': 1.0},
                        index=pd.bdate_range('2027-01-04', periods=n))


def rec(df, base=30, **kw):
    d = str(df.index[base].date())
    return {'id': 'X|1d', 'ticker': 'X', 'tf': '1d', 'rec_date': d, 'entry_date': d,
            'price': float(df.Close.iloc[base]), 'L': 80.0, 'H': 180.0, **kw}


def fills(method, o, h, l, c):
    return ep.exit_fills(method, *(np.array(x, float) for x in (o, h, l, c)), np.ones(len(c)), 1, 80., 180., 95.)


def test_exit_prices_match_hand_calculation():
    got = fills('current', [100, 100, 120, 150], [101, 110, 135, 250], [95, 99, 119, 149], [100, 109, 134, 240])
    assert [x[0] for x in got] == [2, 3, 3, 3]
    assert np.allclose([x[1] for x in got], [130, 150, 161.81, 206.35])
    assert fills('current', [100, 100], [101, 140], [95, 79], [100, 90]) == [(1, 80.0, 1.0)]
    assert fills('trail', [100, 100, 109], [101, 110, 109], [95, 98, 106], [100, 109, 107]) == [(2, 107.0, 1.0)]


def test_weekly_picks_can_be_held_longer():
    bars = [[p] * (ep.HORIZON + 50) for p in (100, 101, 99, 100)]
    assert fills('current', *bars) == [(ep.HORIZON, 100.0, 1.0)]
    longer = ep.exit_fills('current', *(np.array(x, float) for x in bars), None, 1, 80., 180., 95., horizon=130)
    assert longer == [(130, 100.0, 1.0)]


def test_waits_buys_next_open_and_finishes_after_horizon():
    df = flat(31 + ep.HORIZON)
    r = rec(df)
    assert ep.evaluate_exits(r, df.iloc[:31], df.iloc[:31]) == {'status': 'waiting'}
    mid = ep.evaluate_exits(r, df.iloc[:41], df.iloc[:41])
    assert (mid['status'], mid['days'], mid['buy_date']) == ('open', 10, str(df.index[31].date()))
    done = ep.evaluate_exits(r, df, df)
    assert done['status'] == 'done' and done['days'] == ep.HORIZON
    assert done['trail']['excess'] == pytest.approx((1 - ep.FEE) ** 2 - 1)


def test_split_after_recommendation_does_not_look_like_a_stop():
    df = flat(60)
    split = ep.evaluate_exits(rec(df), df / 10, df)
    assert split['current']['ret'] == pytest.approx(ep.evaluate_exits(rec(df), df, df)['current']['ret'])


def test_gap_past_stop_is_not_bought_and_stale_quotes_are_not_scored():
    df = flat(60)
    gap = df.copy()
    gap.iloc[31] = [79, 80, 78, 79, 1, 1]
    assert ep.evaluate_exits(rec(df), gap, df)['status'] == 'skipped'
    assert ep.evaluate_exits(rec(df), df.iloc[:55], df) is None


def test_only_new_recommendations_are_added_and_finished_records_are_frozen():
    df = flat(60)
    out = ep.update_paper([], [rec(df, id='old', rec_date='2026-12-24'), rec(df)], {'X': df}, df)
    assert [r['id'] for r in out] == ['X|1d']
    frozen = [{**out[0], 'eval': {'status': 'done', 'last_date': '2027-02-01'}}]
    assert ep.update_paper(frozen, [rec(df)], {'X': df}, df) == frozen


def test_paper_file_round_trip_and_corrupt_file_is_not_overwritten(tmp_path, monkeypatch):
    path = tmp_path / 'paper.json'
    monkeypatch.setattr(ps, 'PAPER_FILE', str(path))
    df = flat(60)
    assert ps.update_paper_file([rec(df)], {'X': df}, df) == 1
    assert json.loads(path.read_text())[0]['eval']['status'] == 'open'
    path.write_text('{broken')
    with pytest.raises(RuntimeError, match='깨져'):
        ps.update_paper_file([], {}, df)
    assert path.read_text() == '{broken'
