"""
야후 일봉이 마지막 거래일까지 올라왔는지 기다려 확인하는 로직 테스트.
(UTC 자정 이후 스캔이 하루 전 종가로 계산되던 문제)
"""
import os
import sys
import json

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quant_core import data_loader, db, screener, tracker
from quant_core.data_loader import (last_session_date, latest_bar_dates, wait_for_latest_daily_bars,
                                    SESSION_PROBE)
from quant_core.pattern_scanner import data_staleness
from scripts import daily_scan

FRI = pd.Timestamp('2026-10-30')
THU = pd.Timestamp('2026-10-29')


class FakeClock:
    """sleep 하면 시간이 흐르는 가짜 시계 (실제로 기다리지 않는다)."""
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, sec):
        self.sleeps.append(sec)
        self.now += sec


def _dates(n_fresh, fresh=FRI, old=THU):
    return {t: (fresh if i < n_fresh else old) for i, t in enumerate(SESSION_PROBE)}


def _wait(session, dates_seq, max_wait=5400, poll=300):
    fc = FakeClock()
    seq = iter(dates_seq)
    calls = []

    def dates_fn(_probe):
        calls.append(1)
        return next(seq)

    logs = []
    ok = wait_for_latest_daily_bars(max_wait_sec=max_wait, poll_sec=poll, session_fn=lambda: session,
                                    dates_fn=dates_fn, sleep=fc.sleep, clock=fc.clock, log=logs.append)
    return ok, fc, len(calls), logs


# 1. 이미 올라와 있으면 기다리지 않는다
def test_returns_immediately_when_bars_are_current():
    ok, fc, calls, _ = _wait(FRI, [_dates(6)])
    assert ok and fc.sleeps == [] and calls == 1


# 2. 처음엔 하루 전 봉만 있다가 확정되면 그때 통과 (실제 사고 상황)
def test_waits_until_latest_bar_is_published():
    ok, fc, calls, logs = _wait(FRI, [_dates(0), _dates(0), _dates(5)])
    assert ok
    assert fc.sleeps == [300, 300] and calls == 3
    assert len(logs) == 2                      # 기다린 횟수만큼만 로그


# 3. 끝내 안 올라오면 제한 시간 뒤 False, 그 이상 오래 기다리지 않는다
def test_gives_up_after_max_wait():
    ok, fc, calls, logs = _wait(FRI, [_dates(0)] * 100, max_wait=900, poll=300)
    assert ok is False
    assert fc.now <= 900
    assert fc.sleeps == [300, 300, 300] and calls == 4
    assert '아직 확정되지 않았습니다' in logs[-1]


# 4. 표본의 절반을 넘어야 통과 (6종목 중 3개는 부족, 4개부터 통과)
def test_requires_majority_of_probe():
    ok3, *_ = _wait(FRI, [_dates(3)] * 100, max_wait=300, poll=300)
    ok4, *_ = _wait(FRI, [_dates(4)])
    assert ok3 is False and ok4 is True


# 5. 마지막 거래일을 모르면 확인할 수 없으니 막지 않는다
def test_does_not_block_when_session_unknown():
    fc = FakeClock()
    ok = wait_for_latest_daily_bars(session_fn=lambda: None,
                                    dates_fn=lambda _p: pytest.fail('시세를 받으면 안 됨'),
                                    sleep=fc.sleep, clock=fc.clock, log=lambda _m: None)
    assert ok and fc.sleeps == []


# 6. 시세를 못 받아오는 중(빈 결과)에도 제한 시간 안에서만 기다린다
def test_empty_dates_keep_waiting_but_bounded():
    ok, fc, _, _ = _wait(FRI, [{}] * 100, max_wait=600, poll=300)
    assert ok is False and fc.now <= 600


# 7. 야후 마지막 거래일 해석: 뉴욕 시각의 tz-aware Timestamp / epoch 초 / 실패
def _patch_ticker(monkeypatch, metadata=None, history=None, boom=False):
    class FakeTicker:
        def __init__(self, _t):
            pass

        @property
        def history_metadata(self):
            if boom:
                raise RuntimeError('yahoo down')
            return metadata

        def history(self, **_kw):
            return history
    monkeypatch.setattr(data_loader.yf, 'Ticker', FakeTicker)


def test_last_session_date_from_tz_aware_timestamp(monkeypatch):
    ts = pd.Timestamp('2026-10-30 16:00:01', tz='America/New_York')
    _patch_ticker(monkeypatch, {'regularMarketTime': ts})
    assert last_session_date() == FRI


def test_last_session_date_from_epoch_seconds(monkeypatch):
    # 2026-10-30 16:00 ET = 20:00 UTC. UTC 로 읽어도 뉴욕 날짜(10/30)여야 한다
    epoch = int(pd.Timestamp('2026-10-30 20:00:00', tz='UTC').timestamp())
    _patch_ticker(monkeypatch, {'regularMarketTime': epoch})
    assert last_session_date() == FRI


def test_last_session_date_uses_new_york_date_not_utc(monkeypatch):
    # 뉴욕 22시 = 다음날 02시(UTC). 날짜는 뉴욕 기준 10/30 이어야 한다
    ts = pd.Timestamp('2026-10-31 02:00:00', tz='UTC')
    _patch_ticker(monkeypatch, {'regularMarketTime': ts})
    assert last_session_date() == FRI


@pytest.mark.parametrize('kwargs', [{'metadata': {}}, {'metadata': {'regularMarketTime': None}}, {'boom': True}])
def test_last_session_date_returns_none_on_failure(monkeypatch, kwargs):
    _patch_ticker(monkeypatch, **kwargs)
    assert last_session_date() is None


# 8. 당일 행이 OHLC NaN 으로 오면 마지막 봉 날짜는 하루 전 (사고의 원인 재현)
def test_unfinished_bar_with_nan_ohlc_is_not_counted(monkeypatch):
    idx = pd.to_datetime(['2026-10-28', '2026-10-29', '2026-10-30'])
    hist = pd.DataFrame({'Open': [1.0, 2.0, float('nan')], 'High': [1.0, 2.0, float('nan')],
                         'Low': [1.0, 2.0, float('nan')], 'Close': [1.0, 2.0, float('nan')],
                         'Volume': [10, 10, 5]}, index=idx)
    _patch_ticker(monkeypatch, history=hist)
    assert latest_bar_dates(['QQQ']) == {'QQQ': THU}


def test_latest_bar_dates_skips_failed_tickers(monkeypatch):
    _patch_ticker(monkeypatch, history=pd.DataFrame())
    assert latest_bar_dates(['QQQ', 'AAPL']) == {}


# 9. 결과 파일에 낡은 시세 표시
@pytest.mark.parametrize('rec_date, session, expected', [
    ('2026-10-29', FRI, {'latest_session': '2026-10-30', 'stale': True}),
    ('2026-10-30', FRI, {'latest_session': '2026-10-30', 'stale': False}),
    ('2026-10-30', None, {'latest_session': None, 'stale': False}),
])
def test_data_staleness(rec_date, session, expected):
    assert data_staleness(rec_date, session_fn=lambda: session) == expected


@pytest.mark.parametrize(('now', 'expected'), [
    ('2026-12-01T10:00:35Z', '2026-11-30'),  # 실제 늦게 실행된 일일 스캔
    ('2026-12-01T20:59:00Z', '2026-11-30'),
    ('2026-12-01T21:01:00Z', '2026-12-01'),
    ('2026-11-26T22:00:00Z', '2026-11-25'),  # 추수감사절
    ('2026-11-27T18:01:00Z', '2026-11-27'),  # 뉴욕 13시 조기 폐장
    ('2026-11-29T17:00:00Z', '2026-11-27'),  # 주말
])
def test_latest_completed_session(now, expected):
    assert data_loader.latest_completed_market_session(pd.Timestamp(now)) == pd.Timestamp(expected)


def test_score_snapshot_uses_only_verified_session_without_recording(monkeypatch, tmp_path):
    cache = tmp_path / 'daily.json'
    monkeypatch.setattr(screener, 'RECOMMENDATION_CACHE_FILE', str(cache))
    monkeypatch.setattr(db, 'db_load_daily_cache', lambda date: [{'ticker': 'LATE'}])
    monkeypatch.setattr(tracker, 'record_daily_recommendations', lambda _: pytest.fail('조회 중 기록'))
    legacy = {'date': '2026-10-30', 'recommendations': [{'ticker': 'OLD'}]}
    cache.write_text(json.dumps(legacy), encoding='utf-8')

    assert screener.load_score_snapshot(FRI) == legacy

    current = {'date': '2026-10-30', 'market_date': '2026-10-30', 'recommendations': []}
    cache.write_text(json.dumps(current), encoding='utf-8')
    assert screener.run_full_market_scan(expected_session=FRI) == []


def test_score_scan_rejects_old_quotes_and_records_verified_session(monkeypatch, tmp_path):
    cache = tmp_path / 'daily.json'
    monkeypatch.setattr(screener, 'RECOMMENDATION_CACHE_FILE', str(cache))
    monkeypatch.setattr(screener, 'CORE_UNIVERSE', [{'ticker': 'NEW'}, {'ticker': 'OLD'}])
    monkeypatch.setattr(screener, 'get_benchmark_series', lambda **kw: pd.Series(
        [100.0, 101.0, 102.0], index=pd.to_datetime(['2026-10-29', '2026-10-30', '2026-11-02'])
    ))
    monkeypatch.setattr(tracker, 'get_adaptive_factor_weights', lambda: {})
    monkeypatch.setattr(db, 'is_supabase_enabled', lambda: False)
    recorded = []
    monkeypatch.setattr(tracker, 'record_daily_recommendations', recorded.extend)

    def analyze(item, _adaptive, benchmark, session):
        assert benchmark.index[-1] == session == FRI
        ticker = item['ticker']
        return {'ticker': ticker, 'market_date': (FRI if ticker == 'NEW' else THU).date().isoformat(),
                'is_qualified': True, 'total_score': 70}

    monkeypatch.setattr(screener, 'analyze_single_stock_advanced', analyze)
    monkeypatch.setattr(tracker, 'read_history_file', lambda: [{}] * 24)
    with pytest.raises(RuntimeError, match='2개 중 1개뿐'):      # 절반만 분석된 날은 저장하지 않는다
        screener.run_full_market_scan(True, FRI)
    assert recorded == [] and not cache.exists()

    monkeypatch.setattr(screener, 'MIN_COVERAGE', 0.5)
    assert [r['ticker'] for r in screener.run_full_market_scan(True, FRI)] == ['NEW']
    assert [r['market_date'] for r in recorded] == ['2026-10-30']
    saved = json.loads(cache.read_text(encoding='utf-8'))
    assert saved['date'] == saved['market_date'] == '2026-10-30'
    assert saved['scan_diagnostics']['scanned'] == 1
    assert saved['scan_diagnostics']['universe_size'] == 2
    assert saved['history_total'] == 24

    monkeypatch.setattr(screener, 'analyze_single_stock_advanced', lambda *args: None)
    with pytest.raises(RuntimeError, match='분석할 수 있는'):
        screener.run_full_market_scan(True, FRI)
    assert json.loads(cache.read_text(encoding='utf-8')) == saved


@pytest.fixture
def record_files(monkeypatch, tmp_path):
    """지난 스캔이 적어 둔 건수(패턴 3, 비교군 9, 점수제 2)와 그만큼의 기록 파일."""
    paths = {name: tmp_path / f'{name}.json' for name in ('SETUPS_FILE', 'RECOMMENDATION_CACHE_FILE',
                                                          'PATTERN_HISTORY_FILE', 'PLACEBO_FILE', 'SCORE_HISTORY_FILE')}
    for name, path in paths.items():
        monkeypatch.setattr(daily_scan, name, str(path))
    paths['SETUPS_FILE'].write_text('{"summary": {"total": 3, "baseline": {"total": 9}}}', encoding='utf-8')
    paths['RECOMMENDATION_CACHE_FILE'].write_text('{"history_total": 2}', encoding='utf-8')
    for name, count in (('PATTERN_HISTORY_FILE', 3), ('PLACEBO_FILE', 9), ('SCORE_HISTORY_FILE', 2)):
        paths[name].write_text(json.dumps([{}] * count), encoding='utf-8')
    return paths


@pytest.mark.parametrize('name, content', [
    ('PATTERN_HISTORY_FILE', '[{}, {}]'), ('PLACEBO_FILE', '[]'), ('SCORE_HISTORY_FILE', '[{}, {'),
    ('SCORE_HISTORY_FILE', None),
])
def test_scan_stops_when_a_record_file_shrank(record_files, monkeypatch, name, content):
    daily_scan.check_records_intact()                                  # 그대로면 통과
    if content is None:
        record_files[name].unlink()
    else:
        record_files[name].write_text(content, encoding='utf-8')
    monkeypatch.setattr(daily_scan, 'latest_completed_market_session', lambda: FRI)
    monkeypatch.setattr(daily_scan, 'wait_for_fresh_bars', lambda _: pytest.fail('기록이 줄었는데 스캔 진행'))
    with pytest.raises(RuntimeError, match=record_files[name].name):
        daily_scan.main([])


def test_record_check_allows_growth_and_unknown_counts(record_files):
    record_files['PATTERN_HISTORY_FILE'].write_text('[{}, {}, {}, {}]', encoding='utf-8')
    record_files['RECOMMENDATION_CACHE_FILE'].write_text('{}', encoding='utf-8')     # 건수를 적기 전의 옛 결과
    record_files['SCORE_HISTORY_FILE'].write_text('[]', encoding='utf-8')
    daily_scan.check_records_intact()


def test_stored_records_are_intact():
    """저장소에 든 실제 기록: 지난 스캔 때보다 줄지 않았고, 같은 기록이 두 번 들어 있지 않다."""
    daily_scan.check_records_intact()
    for path, key in ((daily_scan.PATTERN_HISTORY_FILE, 'id'), (daily_scan.PLACEBO_FILE, 'id'),
                      (daily_scan.SCORE_HISTORY_FILE, 'recommendation_id')):
        ids = [r[key] for r in daily_scan._read_json(path)]
        assert ids and len(ids) == len(set(ids)), path


@pytest.mark.parametrize('broken', [(), ('pattern',), ('score',), ('pattern', 'score')])
def test_failed_half_is_undone_and_finished_half_is_saved(record_files, monkeypatch, tmp_path, broken):
    """한쪽이 도중에 실패하면 그쪽 파일만 되돌리고, 끝까지 성공한 쪽은 저장하고 알린다. 실행은 실패로 표시한다."""
    written = {'pattern': ['PATTERN_HISTORY_FILE', 'PLACEBO_FILE', 'PAPER_FILE', 'SETUPS_FILE'],
               'score': ['SCORE_HISTORY_FILE', 'RECOMMENDATION_CACHE_FILE']}
    paths = {**record_files, 'PAPER_FILE': tmp_path / 'paper.json'}              # 모의 기록은 아직 없는 파일
    before = {name: path.read_text() if path.exists() else None for name, path in paths.items()}
    alerts, marker = [], tmp_path / 'output.txt'

    def part(name):
        def run(session):
            assert session == FRI
            for file in written[name]:
                paths[file].write_text('new')
            if name in broken:
                raise RuntimeError(f'{name} scan failure')
            return {'part': name}
        return run

    monkeypatch.setenv('GITHUB_OUTPUT', str(marker))
    monkeypatch.setattr(daily_scan, 'PAPER_FILE', str(paths['PAPER_FILE']))
    monkeypatch.setattr(daily_scan, 'latest_completed_market_session', lambda: FRI)
    monkeypatch.setattr(daily_scan, 'wait_for_fresh_bars', lambda _: None)
    monkeypatch.setattr(daily_scan, 'run_pattern_part', part('pattern'))
    monkeypatch.setattr(daily_scan, 'run_score_part', part('score'))
    monkeypatch.setattr(daily_scan, 'notify_pattern_scan_results', alerts.append)
    if broken:
        with pytest.raises(SystemExit) as stop:
            daily_scan.main([])
        assert stop.value.code                                                   # 0이면 실패가 묻힌다
    else:
        daily_scan.main([])

    for name, files in written.items():
        for file in files:
            now = paths[file].read_text() if paths[file].exists() else None
            assert now == (before[file] if name in broken else 'new'), file
    assert alerts == ([] if 'pattern' in broken else [{'part': 'pattern'}])
    # 한쪽만 실패했을 때만 표시를 남기고, 워크플로는 그 표시를 보고 커밋한다
    assert marker.exists() == (len(broken) == 1)
    if marker.exists():
        key, value = marker.read_text().strip().split('=')
        with open(os.path.join(daily_scan.PROJECT_ROOT, '.github', 'workflows', 'daily_scan.yml'), encoding='utf-8') as f:
            assert f"if: ${{{{ success() || steps.scan.outputs.{key} == '{value}' }}}}" in f.read()


def test_scheduled_retry_skips_only_when_both_snapshots_cover_session(monkeypatch, tmp_path):
    pattern, score = tmp_path / 'pattern.json', tmp_path / 'score.json'
    monkeypatch.setattr(daily_scan, 'SETUPS_FILE', pattern)
    monkeypatch.setattr(daily_scan, 'RECOMMENDATION_CACHE_FILE', score)
    pattern.write_text('{"date": "2026-10-30", "stale": false}', encoding='utf-8')
    score.write_text('{"date": "2026-10-30"}', encoding='utf-8')
    assert not daily_scan.session_already_saved(FRI)

    score.write_text('{"date": "2026-10-30", "market_date": "2026-10-30"}', encoding='utf-8')
    assert daily_scan.session_already_saved(FRI)
    monkeypatch.setattr(daily_scan, 'latest_completed_market_session', lambda: FRI)
    monkeypatch.setattr(daily_scan, 'wait_for_fresh_bars', lambda _: pytest.fail('중복 스캔'))
    daily_scan.main(['--skip-current'])
