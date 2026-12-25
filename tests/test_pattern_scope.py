"""
추천 기록이 대상이 달랐던 시기(소형주 포함 등)와 섞여 있을 때, 지금 대상 종목만의 성적을 따로 내는지 테스트.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quant_core.pattern_scanner import history_summary, universe_subset
from pattern_tab import (_group_by_ticker, _performance_summary, _record_text, _score_line,
                         _timeframe_table_html, _universe_notice, RELIABLE_DECIDED)


def _rec(i, ticker, result, tf='1d'):
    return {'id': f'{ticker}|{tf}|{i}', 'ticker': ticker, 'tf': tf, 'rec_date': '2026-10-01',
            'eval': {'result': result, 'finished': result != '진행 중', 'ret': 0.1 if result == '적중' else -0.08,
                     'bench_ret': 0.01}}


def _placebo(rec, result, i):
    return {'id': f'P|{rec["id"]}|{i}', 'rec_id': rec['id'], 'ticker': f'ZZZ{i}', 'tf': rec['tf'],
            'rec_date': rec['rec_date'], 'eval': {'result': result}}


def _data():
    hist = [_rec(1, 'AAPL', '적중'), _rec(2, 'MSFT', '손절'), _rec(3, 'NVDA', '진행 중'),
            _rec(4, 'TINY', '손절'), _rec(5, 'SMALL', '손절'), _rec(6, 'MICRO', '적중')]
    placebo = [_placebo(h, '손절', i) for h in hist for i in range(3)]
    return hist, placebo


def test_universe_subset_keeps_only_current_tickers_and_their_placebos():
    hist, placebo = _data()
    h, p = universe_subset(hist, placebo, ['AAPL', 'MSFT', 'NVDA'])
    assert [x['ticker'] for x in h] == ['AAPL', 'MSFT', 'NVDA']
    # 비교군은 비교군 종목(ZZZ)이 아니라 딸린 추천 기준으로 걸러진다
    assert {x['rec_id'] for x in p} == {x['id'] for x in h}


def test_subset_uses_the_membership_on_the_recommendation_day():
    """지수에서 빠진 종목도 추천한 날 구성종목이었으면 성적에 남고, 들어오기 전 추천은 넣지 않는다."""
    changes = [{'date': '2026-12-21', 'action': 'removed', 'ticker': 'GONE'},
               {'date': '2026-12-21', 'action': 'added', 'ticker': 'NEW'}]
    hist = [_rec(1, 'AAPL', '적중'), _rec(2, 'GONE', '손절'), _rec(3, 'NEW', '적중'),
            dict(_rec(4, 'NEW', '손절'), rec_date='2026-12-22'), dict(_rec(5, 'GONE', '적중'), rec_date='2026-12-22')]
    kept, _ = universe_subset(hist, [], ['AAPL', 'NEW'], changes)
    assert [h['id'] for h in kept] == ['AAPL|1d|1', 'GONE|1d|2', 'NEW|1d|4']


def test_universe_notice_escalates_when_the_list_was_not_checked_for_long():
    data = {'date': '2026-12-24', 'universe_source': 'saved', 'universe_checked': '2026-12-21'}
    assert _universe_notice(dict(data, universe_source='wikipedia')) is None
    assert _universe_notice({'date': '2026-12-24'}) is None                     # 이 값이 없던 옛 스캔 결과
    assert _universe_notice(data)[0] is False
    warn, text = _universe_notice(dict(data, universe_checked='2026-10-10'))
    assert warn and '2026-10-10 이후 75일째' in text
    assert _universe_notice(dict(data, universe_checked=None))[0] is True


def test_subset_summary_ignores_other_universe_records():
    hist, placebo = _data()
    cur = history_summary(*universe_subset(hist, placebo, ['AAPL', 'MSFT', 'NVDA']))
    assert (cur['total'], cur['decided'], cur['hit'], cur['stop'], cur['open']) == (3, 2, 1, 1, 1)
    assert cur['hit_rate'] == 50.0
    assert cur['baseline']['total'] == 9 and cur['baseline_matched']['decided'] == 6
    assert cur['baseline_matched']['recommendations'] == 2
    full = history_summary(hist, placebo)
    assert full['total'] == 6 and full['decided'] == 5      # 전체는 그대로


def test_subset_with_no_records_is_empty_not_error():
    hist, placebo = _data()
    cur = history_summary(*universe_subset(hist, placebo, ['NOPE']))
    assert cur['total'] == 0 and cur['hit_rate'] is None


def test_card_uses_the_daily_setup_when_both_timeframes_match():
    weekly = {'ticker': 'AAA', 'tf': '1w', 'tf_label': '주봉'}
    daily = {'ticker': 'AAA', 'tf': '1d', 'tf_label': '일봉'}
    cards = _group_by_ticker([weekly, {'ticker': 'BBB', 'tf': '1w', 'tf_label': '주봉'}, daily])
    assert [(c['ticker'], c['tf'], c['also']) for c in cards] == [('AAA', '1d', ['주봉']), ('BBB', '1w', [])]


def test_card_shows_the_live_result_next_to_the_backtest():
    setup = {'tf_label': '주봉', 'base_rate': {'hit': 48.1, 'random': 38.0}}
    text = _record_text(setup, {'recommendations': 27, 'recommendation_hit_rate': 22.2, 'hit_rate': 22.2})
    assert '<b>실제 22.2%</b> (전체 기록 27건)' in text and '무작위 종목 22.2%' in text
    assert text.index('실제') < text.index('과거 시험 48.1%')
    for nothing in (None, {}, {'recommendations': 0}):
        assert '아직 없음' in _record_text(setup, nothing) and '과거 시험 48.1%' in _record_text(setup, nothing)


def test_timeframe_table_lists_both_rows_even_without_results():
    html = _timeframe_table_html({'1d': {'matched': {'recommendations': 83, 'recommendation_hit_rate': 38.6,
                                                     'hit_rate': 29.3}}})
    daily, weekly = html.split('주봉')
    assert '83건' in daily and '38.6%' in daily and '29.3%' in daily and '46.0%' in daily
    assert '0건' in weekly and '48.1%' in weekly and '<b>-</b>' in weekly


def test_summary_saved_in_the_old_format_is_recalculated(monkeypatch):
    hist, placebo = _data()
    monkeypatch.setattr('pattern_tab._load', lambda path: placebo)
    old = {'summary': {'total': 999, 'by_tf': {'1d': {'total': 999}}, 'baseline_matched': {'recommendations': 9}}}
    assert _performance_summary(old, hist)['by_tf']['1d']['matched']['recommendations'] == 5
    new = {'summary': history_summary(hist, placebo)}
    assert _performance_summary(new, hist) is new['summary']


def test_score_line_without_current_is_unchanged_legacy_text():
    hist, placebo = _data()
    s = history_summary(hist, placebo)
    line = _score_line(s)
    assert '전체 기록' not in line and '지금까지 추천 <b>6건</b>' in line


def test_score_line_shows_current_universe_first_with_small_sample_warning():
    hist, placebo = _data()
    s = history_summary(hist, placebo)
    s['current'] = history_summary(*universe_subset(hist, placebo, ['AAPL', 'MSFT', 'NVDA']))
    line = _score_line(s, '나스닥100')
    assert line.index('나스닥100 종목 추천 <b>3건</b>') < line.index('전체 기록')
    assert '결과 난 추천이 2건뿐이라 오차가 큽니다' in line
    # 표본이 적으면 두 수치만 표시하고 차이는 숨긴다.
    cur_part = line.split('전체 기록')[0]
    assert '차이' not in cur_part


def test_score_line_shows_diff_once_sample_is_large_enough():
    cur = {'total': 150, 'decided': RELIABLE_DECIDED, 'hit': 40, 'stop': 60, 'hit_rate': 40.0,
           'baseline_matched': {'decided': 300, 'recommendations': RELIABLE_DECIDED,
                                'recommendation_hit_rate': 40.0, 'hit_rate': 30.0}}
    line = _score_line({'total': 150, 'decided': 100, 'hit': 40, 'stop': 60, 'hit_rate': 40.0, 'current': cur}, '나스닥100')
    cur_part = line.split('전체 기록')[0]
    assert '차이 <b>+10.0%p</b>' in cur_part and '오차가 큽니다' not in cur_part


def test_score_line_hides_old_unpaired_rate_and_small_paired_gap():
    summary = {'total': 150, 'decided': 110, 'hit': 44, 'stop': 66, 'hit_rate': 40.0,
               'baseline_matched': {'decided': 200, 'hit_rate': 30.0}}
    assert '무작위' not in _score_line(summary)
    summary['baseline_matched'].update(decided=270, recommendations=90, recommendation_hit_rate=35.0)
    line = _score_line(summary)
    assert '추천 <b>35.0%</b>' in line and '같은 날 무작위 종목 <b>30.0%</b>' in line
    assert '차이' not in line


def test_score_line_when_no_current_records_yet():
    hist, placebo = _data()
    s = history_summary(hist, placebo)
    s['current'] = history_summary(*universe_subset(hist, placebo, ['NOPE']))
    line = _score_line(s, '나스닥100')
    assert '추천 기록을 쌓기 시작했습니다' in line and '전체 기록' in line
