"""Regressions for score recommendation tracking and reporting."""

from datetime import date

import numpy as np
import pandas as pd
import pytest

from quant_core import tracker


@pytest.mark.parametrize("holding_days, can_complete", [(20, True), (30, False)])
def test_expiry_uses_the_configured_session_and_ignores_later_bars(monkeypatch, holding_days, can_complete):
    dates = pd.bdate_range('2026-01-05', periods=24)
    bars = pd.DataFrame({
        'Open': 100.0, 'High': 104.0, 'Low': 97.0, 'Close': 100.0, 'Volume': 500_000,
    }, index=dates)
    bars.loc[dates[20], 'Close'] = 103.0
    bars.loc[dates[21]:, ['Open', 'High', 'Close']] = [115.0, 120.0, 118.0]
    row = {
        'date': '2026-01-05', 'ticker': 'TEST', 'rec_price': 100.0,
        'target_price': 110.0, 'stop_loss': 95.0,
        'rules': {'holding_days': holding_days}, 'strategy_version': tracker.CURRENT_STRATEGY_VERSION,
    }
    monkeypatch.setattr(tracker, 'load_history', lambda **kwargs: [row.copy()])
    saved = []
    monkeypatch.setattr(tracker, 'save_history', lambda history, **kwargs: saved.extend(kwargs['updated_items']))
    monkeypatch.setattr('quant_core.screener.get_benchmark_series', lambda **kwargs: None)

    class MockTicker:
        def __init__(self, ticker):
            assert ticker == 'TEST'

        def history(self, *, start, interval, auto_adjust):
            assert pd.Timestamp(start) <= dates[0]
            assert auto_adjust is False      # 배당 보정된 지난 가격과 적어 둔 손절가를 비교하면 안 된다
            return bars

    monkeypatch.setattr('yfinance.Ticker', MockTicker)
    # For the longer hold, today's partial bar already crossed the target but is out of scope.
    cutoff = dates[-1] if can_complete else dates[20]
    result = tracker.evaluate_and_learn_from_history(through_date=cutoff)
    item = result['history_items'][0]
    assert saved == [item]
    assert item['is_completed'] is can_complete
    assert item['current_price'] == 103.0
    assert item['max_price'] == 104.0
    if can_complete:
        assert item['exit_kind'] == 'TIME'
        assert item['exit_date'] == dates[20].date().isoformat()
        assert item['exit_price'] == 103.0
        assert item['realized_pnl_net_pct'] == 2.75


def test_cooldown_uses_latest_actual_stop_and_excludes_time_exits(monkeypatch):
    monkeypatch.setattr(tracker, 'get_ny_market_date_str', lambda: '2026-10-08')
    base = {'date': '2026-09-17', 'is_completed': True, 'hit_success': False, 'strategy_version': 'legacy'}
    history = [
        dict(base, ticker='RDW', exit_kind='STOP', exit_date='2026-10-07'),
        dict(base, ticker='RDW', status='⚠️ 손절선 이탈', exit_date='2026-09-28'),
        dict(base, ticker='TIME', exit_kind='TIME', exit_date='2026-10-07'),
        dict(base, ticker='FUTURE', exit_kind='STOP', exit_date='2026-10-09'),
        dict(base, ticker='LEGACY', status='⚠️ 손절선 이탈', exit_date='2026-10-01', tags=[],
             failure_reason='손절 발생'),
    ]
    result = tracker.get_adaptive_factor_weights(history=history)
    cooldowns = result['cooldown_tickers']
    assert set(cooldowns) == {'RDW', 'LEGACY'}
    assert cooldowns['RDW']['date'] == date(2026, 10, 7).isoformat()
    assert cooldowns['RDW']['days_ago'] == 1
    assert result['failure_notes'][0]['tag'] == ''


def test_read_only_score_report_averages_only_known_net_returns(monkeypatch):
    history = [
        {'date': '2026-01-05', 'ticker': 'UP', 'is_completed': True, 'hit_success': True,
         'realized_pnl_pct': 4, 'fee_slippage_pct': 0.5, 'strategy_version': 'v1.0.0'},
        {'date': '2026-01-05', 'ticker': 'FLAT', 'is_completed': True, 'hit_success': True,
         'realized_pnl_pct': 0, 'fee_slippage_pct': 0.5, 'strategy_version': 'v1.0.0'},
        {'date': '2026-01-06', 'ticker': 'MISSING', 'is_completed': True, 'hit_success': False,
         'fee_slippage_pct': 0.5, 'strategy_version': 'v1.0.0'},
        {'date': '2026-01-07', 'ticker': 'PENDING', 'is_completed': False, 'strategy_version': 'v1.0.0'},
    ]
    reads = []

    def load_history():
        reads.append(True)
        return history

    def forbid(*args, **kwargs):
        pytest.fail('read-only statistics must not save or download stock prices')

    monkeypatch.setattr(tracker, 'load_history', load_history)
    monkeypatch.setattr(tracker, 'save_history', forbid)
    monkeypatch.setattr('yfinance.Ticker', forbid)
    monkeypatch.setattr('quant_core.screener.get_benchmark_series', forbid)

    result = tracker.evaluate_and_learn_from_history('v1.0.0', refresh_prices=False)
    assert reads == [True]
    assert result['completed_count'] == 3
    assert result['completed_signal_dates'] == 2
    assert result['realized_return_samples'] == 2
    assert result['expected_value'] == 1.5
    assert result['avg_return_net'] == 1.5
    assert result['avg_excess_return'] is None

    # 이미 읽은 기록을 넘기면 다시 읽지 않고, 저장해 둔 QQQ 수익률로 비교한다
    history[0]['benchmark_return_pct'], history[1]['benchmark_return_pct'] = 1.0, 2.0
    result = tracker.evaluate_and_learn_from_history('v1.0.0', refresh_prices=False, history=history)
    assert reads == [True]
    assert (result['benchmark_samples'], result['avg_benchmark_return'], result['avg_excess_return']) == (2, 1.5, 0.0)


def _open_pick(**kwargs):
    return {'date': '2026-01-05', 'ticker': 'SPLT', 'rec_price': 100.0, 'target_price': 110.0, 'stop_loss': 95.0,
            'fee_slippage_pct': 0.25, 'rules': {'holding_days': 20}, **kwargs}


def _split_bars(split_on, closes=(100.0, 101.0, 10.3, 10.4), split_known=True):
    """10대 1 분할 뒤의 야후 시세: 분할 전 가격도 10분의 1로 바뀌어 있다."""
    idx = pd.bdate_range('2026-01-05', periods=len(closes), tz='America/New_York')
    close = pd.Series([c / 10 if c > 50 else c for c in closes], index=idx)
    bars = pd.DataFrame({'Open': close, 'High': close * 1.01, 'Low': close * 0.99, 'Close': close, 'Volume': 1e6})
    bars['Stock Splits'] = [10.0 if split_known and str(d.date()) == split_on else 0.0 for d in idx]
    return bars


def _track(monkeypatch, item, bars):
    monkeypatch.setattr('yfinance.Ticker', lambda ticker: type('T', (), {'history': lambda self, **kw: bars})())
    return tracker._refresh_open_recommendations([item], None)


def test_split_after_the_pick_is_not_a_loss(monkeypatch):
    item = _open_pick()
    _track(monkeypatch, item, _split_bars('2026-01-07'))
    assert item['is_completed'] is False                    # 예전에는 10달러를 손절가 95달러 아래로 보고 -90% 손절 처리
    assert item['current_pnl_pct'] == 4.0
    assert item['current_price'] == 104.0


def test_split_already_in_the_recorded_price_changes_nothing(monkeypatch):
    item = _open_pick(rec_price=10.0, target_price=11.0, stop_loss=9.5)
    _track(monkeypatch, item, _split_bars('2026-01-05'))
    assert item['is_completed'] is False
    assert item['current_pnl_pct'] == 4.0


def test_verdict_waits_when_the_split_record_is_missing(monkeypatch, capsys):
    item = _open_pick()
    assert _track(monkeypatch, item, _split_bars('2026-01-07', split_known=False)) == []
    assert 'is_completed' not in item
    assert '채점 보류' in capsys.readouterr().out


def test_qqq_return_is_stored_once_and_only_with_the_exit_day_close(monkeypatch):
    done = {'is_completed': True, 'date': '2026-01-05', 'realized_pnl_pct': 3.0}
    history = [dict(done, ticker='OK', exit_date='2026-01-07'), dict(done, ticker='EARLY', exit_date='2026-01-08'),
               {'ticker': 'OPEN', 'date': '2026-01-05', 'is_completed': False}]
    qqq = pd.Series([100.0, 101.0, 102.0], index=pd.bdate_range('2026-01-05', periods=3))
    monkeypatch.setattr('quant_core.screener.get_benchmark_series', lambda **kw: qqq)
    assert tracker._fill_benchmark_returns(history) == 1
    assert history[0]['benchmark_return_pct'] == 2.0
    assert all('benchmark_return_pct' not in it for it in history[1:])

    monkeypatch.setattr('quant_core.screener.get_benchmark_series', lambda **kw: pytest.fail('이미 채운 기록은 다시 받지 않는다'))
    assert tracker._fill_benchmark_returns(history[:1]) == 0


def test_report_shows_how_much_one_stock_carries(monkeypatch):
    def done(ticker, pnl):
        return {'date': '2026-01-05', 'ticker': ticker, 'is_completed': True, 'hit_success': pnl > 0,
                'realized_pnl_pct': pnl, 'fee_slippage_pct': 0.0, 'strategy_version': 'v1.0.0'}

    history = [done('BIG', 15.0), done('BIG', 17.0), done('SMALL', 1.0), done('LOSS', -3.0)]
    result = tracker.evaluate_and_learn_from_history('v1.0.0', refresh_prices=False, history=history)
    assert result['completed_tickers'] == 3
    assert result['avg_return_net'] == 7.5
    assert (result['top_ticker'], result['avg_return_net_without_top']) == ('BIG', -1.0)
    result = tracker.evaluate_and_learn_from_history('v1.0.0', refresh_prices=False, history=history[:2])
    assert (result['top_ticker'], result['avg_return_net_without_top']) == (None, None)


def test_feedback_finds_grouped_tags_and_applies_each_once():
    table = {'백테스트_승률70이상': 3, '월가괴리_25이상': -2, '상승다이버전스': 0, '다른태그': 5}
    tags = ['백테스트승률72%', '월가목표+28%', '월가괴리_25이상', '상승다이버전스']
    assert tracker.matched_adjustments(tags, table) == {'백테스트_승률70이상': 3, '월가괴리_25이상': -2}


def test_every_tag_is_recorded_for_the_feedback(monkeypatch):
    monkeypatch.setattr(tracker, 'load_history', lambda: [])
    monkeypatch.setattr(tracker, 'save_history', lambda *args, **kwargs: None)
    pick = {'ticker': 'AAA', 'name': 'A', 'current_price': 100.0, 'tags': list('abcd'), 'all_tags': list('abcdef')}
    assert tracker.record_daily_recommendations([pick])[0]['tags'] == list('abcdef')


@pytest.mark.parametrize('close, near, breakout', [
    (75.0, False, False),       # 추세선(80.5)보다 3% 넘게 아래
    (79.0, True, False),        # 바로 아래
    (80.5, False, True),        # 오늘 넘어섬
    (95.0, False, False),       # 이미 한참 위: 예전에는 여기서도 '돌파 임박'
])
def test_near_breakout_means_just_below_the_line(close, near, breakout):
    from quant_core.indicators import detect_trendline_breakout
    # 고점 100(10번째)과 90(30번째)을 이은 선은 하루 0.5씩 내려와 마지막 날 80.5, 전날 81
    high = np.interp(range(50), [0, 10, 20, 30, 49], [60, 100, 70, 90, 60])
    bars = pd.DataFrame({'High': high, 'Close': 60.0}, index=pd.bdate_range('2026-01-05', periods=50))
    bars.loc[bars.index[-1], 'Close'] = close
    if close > 90:
        bars.loc[bars.index[-2], 'Close'] = close                     # 전날도 이미 추세선 위
    r = detect_trendline_breakout(bars, window=50)
    assert r['trendline_value'] == 80.5
    assert (r['is_approaching'], r['is_breakout']) == (near, breakout)
    assert ('이미' in r['status']) == (close > 90)
