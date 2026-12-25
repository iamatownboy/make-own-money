"""Regressions for score recommendation tracking and reporting."""

from datetime import date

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
        'rules': {'holding_days': holding_days}, 'strategy_version': 'v1.0.0',
    }
    monkeypatch.setattr(tracker, 'load_history', lambda **kwargs: [row.copy()])
    saved = []
    monkeypatch.setattr(tracker, 'save_history', lambda history, **kwargs: saved.extend(kwargs['updated_items']))
    monkeypatch.setattr('quant_core.screener.get_benchmark_series', lambda **kwargs: None)

    class MockTicker:
        def __init__(self, ticker):
            assert ticker == 'TEST'

        def history(self, *, start, interval):
            assert pd.Timestamp(start) <= dates[0]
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

    result = tracker.evaluate_and_learn_from_history(refresh_prices=False)
    assert reads == [True]
    assert result['completed_count'] == 3
    assert result['completed_signal_dates'] == 2
    assert result['realized_return_samples'] == 2
    assert result['expected_value'] == 1.5
    assert result['avg_return_net'] == 1.5
