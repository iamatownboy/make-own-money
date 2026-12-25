"""
패턴 구간 추천의 규칙·탐지·채점 테스트.
"""
import json
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quant_core.pattern_setup import (simulate, find_live_setup, evaluate_recommendation,
                                      rule_levels, to_weekly, ENTRY1, ENTRY2)
from quant_core.pattern_scanner import parse_nasdaq_listed, history_summary


def _bars(rows, start='2025-01-01'):
    a = np.array(rows, float)
    return pd.DataFrame(a, columns=['Open', 'High', 'Low', 'Close'],
                        index=pd.bdate_range(start, periods=len(a))).assign(Scale=1.0)


def _swing_then_pullback(pullback_close):
    """저점 100 부근 -> 고점 200 -> 되돌림. 60봉 이상이 되도록 앞부분을 채운다."""
    rows = [(101, 102, 100, 101)] * 50                                   # 저점 100
    rows += [(100 + i * 10, 110 + i * 10, 99 + i * 10, 110 + i * 10) for i in range(10)]  # -> 200
    rows += [(200, 200, 185, 186), (186, 187, 160, 161), (161, 162, 140, 141)]
    p = pullback_close
    rows += [(141, 142, p - 1, p)]
    return _bars(rows)


# 1. 추천 규칙 = 검증 엔진 규칙 (진입 시점 완전 일치)
def test_simulate_matches_research_engine():
    from scripts.fib_strategy_backtest import run_rules
    total = 0
    for seed in range(40):
        r = np.random.default_rng(seed)
        n = 1200
        c = 100 * np.exp(np.cumsum(r.normal(0.0005, 0.03, n)))
        o = c * np.exp(r.normal(0, 0.01, n))
        h = np.maximum(o, c) * np.exp(np.abs(r.normal(0, 0.015, n)))
        l = np.minimum(o, c) * np.exp(-np.abs(r.normal(0, 0.015, n)))
        df = pd.DataFrame({'Open': o, 'High': h, 'Low': l, 'Close': c},
                          index=pd.bdate_range('2015-01-01', periods=n))
        a = [(t['entry_t'], round(t['L'], 6), round(t['H'], 6)) for t in run_rules(df, 0.30, 120, 0.0)]
        b = [(t['entry_t'], round(t['L'], 6), round(t['H'], 6)) for t in simulate(df, 0.30, 120)[0]]
        assert a == b
        total += len(a)
    assert total > 100


# 2. 매수 구간 탐지
def test_find_live_setup_detects_zone():
    df = _swing_then_pullback(120)     # 저점 100, 고점 200 -> 0.786 = 121.4
    res = find_live_setup(df, '1d')
    assert res['status'] == 'zone'
    assert res['L'] == pytest.approx(99.0)   # 상승 첫 봉 저가 99
    assert res['H'] == pytest.approx(200.0)
    lv = res['levels']
    R = 200 - 99
    assert lv['entry1'] == pytest.approx(200 - ENTRY1 * R)
    assert lv['entry2'] == pytest.approx(200 - ENTRY2 * R)
    assert lv['stop'] == pytest.approx(99.0)
    assert lv['t1'] == pytest.approx(99 + 0.5 * R)


# 3. 구간 직전은 '근접', 너무 얕으면 해당 없음
def test_find_live_setup_watch_and_none():
    watch = _swing_then_pullback(127)   # 되돌림 약 0.72
    assert find_live_setup(watch, '1d')['status'] == 'watch'
    shallow = _swing_then_pullback(170)
    assert find_live_setup(shallow, '1d')['status'] is None


# 4. 채점: 1차 목표 먼저 -> 적중
def test_evaluate_hit():
    df = _swing_then_pullback(120)
    rec = {'rec_date': str(df.index[-1].date()), 'tf': '1d', 'L': 99.0, 'H': 200.0}
    t1 = 99 + 0.5 * 101
    extra = _bars([(121, 130, 118, 129), (129, t1 + 1, 128, t1)], start=str((df.index[-1] + pd.Timedelta(days=1)).date()))
    ev = evaluate_recommendation(rec, pd.concat([df, extra]))
    assert ev['result'] == '적중'
    assert ev['targets_hit'] >= 1


# 5. 채점: 손절 먼저 -> 손절, 갭하락은 시가 체결
def test_evaluate_stop_with_gap():
    df = _swing_then_pullback(120)
    rec = {'rec_date': str(df.index[-1].date()), 'tf': '1d', 'L': 99.0, 'H': 200.0}
    extra = _bars([(90, 92, 88, 89)], start=str((df.index[-1] + pd.Timedelta(days=1)).date()))
    ev = evaluate_recommendation(rec, pd.concat([df, extra]))
    assert ev['result'] == '손절'
    # 추천일 종가 120에 절반 매수. 다음 날 시가 90이 이미 손절선(99) 아래라
    # 0.886 추가 매수 없이 시가 90에 전량 손절 (검증 엔진과 같은 규칙)
    assert ev['entry_price'] == pytest.approx(120.0)
    assert ev['ret'] == pytest.approx(90 / 120 - 1, abs=1e-9)


# 6. 채점: 추천일 이후 데이터가 없으면 진행 중
def test_evaluate_open():
    df = _swing_then_pullback(120)
    rec = {'rec_date': str(df.index[-1].date()), 'tf': '1d', 'L': 99.0, 'H': 200.0}
    assert evaluate_recommendation(rec, df)['result'] == '진행 중'


def test_evaluate_requires_a_quote_on_the_recommendation_date():
    df = _bars([(120, 122, 119, 120), (160, 170, 150, 165)])
    df.index = pd.to_datetime(['2025-01-02', '2025-01-06'])
    rec = {'rec_date': '2025-01-03', 'tf': '1d', 'L': 100, 'H': 200, 'price': 120}
    assert evaluate_recommendation(rec, df)['result'] == '데이터 없음'


def test_evaluate_scales_prices_after_a_split_and_requires_equal_qqq_dates():
    df = _bars([(60, 61, 59, 60), (60, 80, 56, 75)]).assign(Scale=[0.5, 1.0])     # 추천 다음 날 1주가 2주로
    rec = {'rec_date': '2025-01-01', 'tf': '1d', 'L': 100, 'H': 200, 'price': 120}
    ev = evaluate_recommendation(rec, df, df['Close'].iloc[:1])
    assert ev['result'] == '적중'
    assert ev['entry_price'] == pytest.approx(60)
    assert ev['bench_ret'] is None


def test_evaluate_ignores_a_stored_price_from_the_day_before():
    """2026년 12월까지의 기록에는 추천가가 전날 종가로 적힌 것이 있다. 그 차이만큼 목표가를 옮기면 적중을 놓친다 (WDFC 2026-09-22)."""
    df = _bars([(120, 122, 118, 120), (140, 150.5, 139, 148)])
    rec = {'rec_date': '2025-01-01', 'tf': '1d', 'L': 100, 'H': 200, 'price': 118}
    assert evaluate_recommendation(rec, df)['result'] == '적중'      # 1차 목표는 적어 둔 저점·고점의 가운데인 150


def test_etf_check_does_not_apply_dividends_twice():
    from scripts.etf_swing_check import judge

    df = _bars([(120, 122, 118, 120), (121, 149, 119, 140)]).assign(Scale=[0.5, 1.0])      # 저점·고점도 이미 지금 눈금
    assert judge(df, df.index[0], 100, 200) == '진행 중'      # 1차 목표 150에 아직 닿지 않았다


def test_evaluate_does_not_buy_again_after_opening_above_first_target():
    df = _bars([(120, 122, 118, 120), (151, 152, 105, 120)])
    rec = {'rec_date': '2025-01-01', 'tf': '1d', 'L': 100, 'H': 200, 'price': 120}
    ev = evaluate_recommendation(rec, df)
    assert ev['result'] == '적중'
    assert ev['entry_price'] == pytest.approx(120)


# 7. 주봉 날짜는 실제 마지막 거래일 (미래 날짜 금지)
def test_weekly_labels_are_actual_last_trading_day():
    idx = pd.bdate_range('2026-09-01', '2026-09-22')     # 9/22 화요일에서 끝
    df = pd.DataFrame({'Open': 1.0, 'High': 1.0, 'Low': 1.0, 'Close': 1.0, 'Volume': 1}, index=idx)
    w = to_weekly(df)
    assert w.index.max() == pd.Timestamp('2026-09-22')
    assert all(d in idx for d in w.index)


# 8. 유니버스 필터
def test_parse_nasdaq_listed_filters_non_common():
    raw = ("Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
           "AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N\n"
           "QQQ|Invesco QQQ Trust|G|N|N|100|Y|N\n"
           "ZZZT|Test Co - Common Stock|Q|Y|N|100|N|N\n"
           "ABCDW|ABC Corp - Warrants|S|N|N|100|N|N\n"
           "XYZP|XYZ Inc - Series A Preferred Stock|S|N|N|100|N|N\n"
           "BADF|Bad Fin - Common Stock|S|N|D|100|N|N\n"
           "PDD|PDD Holdings Inc. - American Depositary Shares|Q|N|N|100|N|N\n"
           "File Creation Time: 0922202621:31|||||||\n")
    out = parse_nasdaq_listed(raw)
    assert sorted(out.ticker) == ['AAPL', 'PDD']
    assert dict(zip(out.ticker, out.name))['AAPL'] == 'Apple Inc.'


# 9. 성적 요약
def test_history_summary_counts():
    hist = [
        {'tf': '1d', 'eval': {'result': '적중', 'ret': 0.10, 'bench_ret': 0.02, 'finished': True}},
        {'tf': '1d', 'eval': {'result': '손절', 'ret': -0.08, 'bench_ret': 0.01, 'finished': True}},
        {'tf': '1w', 'eval': {'result': '적중', 'ret': 0.05, 'bench_ret': 0.00, 'finished': False}},
        {'tf': '1w'},
    ]
    s = history_summary(hist)
    assert s['total'] == 4 and s['hit'] == 2 and s['stop'] == 1 and s['open'] == 1
    assert s['hit_rate'] == pytest.approx(66.7, abs=0.1)
    assert s['by_tf']['1d']['hit_rate'] == 50.0
    assert s['avg_ret'] == pytest.approx(1.0, abs=1e-6)


# 10. 무작위 비교군: 같은 모양의 가격표, 재현 가능, 변동성 비슷한 종목만
def test_placebos_same_geometry_deterministic_and_vol_matched(tmp_path, monkeypatch):
    import quant_core.pattern_scanner as ps
    monkeypatch.setattr(ps, 'PLACEBO_FILE', str(tmp_path / 'placebo.json'))

    idx = pd.bdate_range('2026-01-01', '2026-09-22')
    r = np.random.default_rng(0)

    def series(vol, start=50.0):
        c = start * np.exp(np.cumsum(r.normal(0, vol, len(idx))))
        return pd.DataFrame({'Open': c, 'High': c * 1.01, 'Low': c * 0.99, 'Close': c, 'Volume': 1e6}, index=idx)

    full = {'REAL': series(0.03)}
    for i in range(10):
        full[f'SIM{i}'] = series(0.03)      # 비슷한 변동성
        full[f'CALM{i}'] = series(0.003)    # 10분의 1 변동성 -> 제외되어야 함

    hist = [{'id': 'REAL|1d|2026-03-01|2026-06-01', 'ticker': 'REAL', 'tf': '1d',
             'rec_date': '2026-09-22', 'price': 20.0, 'L': 15.0, 'H': 40.0}]
    pl = ps.ensure_placebos(hist, full, list(full.keys()))

    assert len(pl) == ps.PLACEBO_PER_REC
    assert all(p['ticker'].startswith('SIM') for p in pl)          # 변동성 비슷한 종목만
    for p in pl:
        f = p['price'] / 20.0
        assert p['L'] == pytest.approx(15.0 * f)                    # 손절까지 거리 % 동일
        assert p['H'] == pytest.approx(40.0 * f)

    # 같은 입력이면 같은 비교군 (결과를 보고 고를 수 없음)
    os.remove(ps.PLACEBO_FILE)
    pl2 = ps.ensure_placebos(hist, full, list(full.keys()))
    assert [p['ticker'] for p in pl] == [p['ticker'] for p in pl2]
    # 이미 있으면 더 만들지 않음
    assert len(ps.ensure_placebos(hist, full, list(full.keys()))) == ps.PLACEBO_PER_REC
    # 처음 검색에서 하나만 찾았더라도 재시도에서 같은 종목을 다시 선택하지 않는다.
    first = pl[0]
    ps._save_json(ps.PLACEBO_FILE, [first])
    full['STALE'] = full[first['ticker']].iloc[:-1]
    pl3 = ps.ensure_placebos(hist, full, list(full))
    assert pl3[0] == first
    assert len({p['ticker'] for p in pl3}) == len({p['id'] for p in pl3}) == ps.PLACEBO_PER_REC
    assert 'STALE' not in {p['ticker'] for p in pl3}


# 11. 요약: 결과 난 추천과 같은 날짜의 비교군끼리 비교
def test_history_summary_includes_matched_baseline():
    hist = [
        {'id': 'A', 'tf': '1d', 'eval': {'result': '적중'}},
        {'id': 'B', 'tf': '1d', 'eval': {'result': '손절'}},
        {'id': 'C', 'tf': '1d', 'eval': {'result': '진행 중'}},
    ]
    placebo = [
        {'rec_id': rec_id, 'ticker': f'P{i}', 'eval': {'result': result}}
        for rec_id, results in [('A', ['손절', '적중', '손절']), ('B', ['손절', '손절', '진행 중']),
                                ('C', ['적중', '적중', '적중'])]
        for i, result in enumerate(results)
    ]
    s = history_summary(hist, placebo)
    assert s['hit_rate'] == 50.0
    assert s['baseline']['decided'] == 8
    assert s['baseline_matched']['recommendations'] == 1
    assert s['baseline_matched']['recommendation_hit_rate'] == 100.0
    assert s['baseline_matched']['decided'] == 3
    assert s['baseline_matched']['hit_rate'] == pytest.approx(33.3, abs=0.1)


# 11-1. 일봉·주봉 성적을 따로 내고, 둘이 똑같이 낸 추천은 합계에서 한 번만 센다
def test_history_summary_splits_timeframes_and_counts_identical_signals_once():
    def rec(rid, tf, result, L=100.0):
        return {'id': rid, 'ticker': 'AAA', 'rec_date': '2026-11-02', 'tf': tf, 'L': L, 'H': 200.0,
                'eval': {'result': result}}

    hist = [rec('week', '1w', '손절'), rec('day', '1d', '손절'), rec('other', '1w', '적중', L=90.0)]
    placebo = [{'id': f'{r["id"]}{i}', 'rec_id': r['id'], 'ticker': f'P{i}', 'eval': {'result': '적중' if i else '손절'}}
               for r in hist for i in range(3)]
    s = history_summary(hist, placebo)
    assert (s['records'], s['total'], s['decided'], s['hit_rate']) == (3, 2, 2, 50.0)     # 'week' 와 'day' 는 같은 추천
    assert s['baseline_matched']['recommendations'] == 2
    assert s['by_tf']['1w'] == {'total': 2, 'decided': 2, 'hit_rate': 50.0, 'matched': {
        'decided': 6, 'hit': 4, 'stop': 2, 'hit_rate': 66.7, 'recommendations': 2, 'recommendation_hit_rate': 50.0}}
    assert s['by_tf']['1d']['matched']['recommendation_hit_rate'] == 0.0


# 12. 실적 발표일: 14일 이내만 경고, 조회 실패는 None
def test_attach_earnings_flags_only_near_dates():
    from quant_core.pattern_scanner import attach_earnings
    setups = [{'ticker': 'A'}, {'ticker': 'B'}, {'ticker': 'C'}, {'ticker': 'D'}]
    fake = lambda ts: {'A': '2026-09-30', 'B': '2026-10-20', 'C': None, 'D': '2026-09-22'}
    attach_earnings(setups, '2026-09-22', fetch=fake)
    by = {s['ticker']: s for s in setups}
    assert by['A']['earnings_days'] == 8 and by['A']['earnings_soon'] is True
    assert by['B']['earnings_days'] == 28 and by['B']['earnings_soon'] is False
    assert by['C']['earnings_date'] is None and by['C']['earnings_soon'] is False
    assert by['D']['earnings_days'] == 0 and by['D']['earnings_soon'] is True


# 13. 알림: 메시지 형식, 설정 없으면 안 보냄, 설정 있으면 텔레그램 호출(토큰은 URL에만)
def _setup(t, tf='1w', **kw):
    base = {'id': f'{t}|{tf}', 'ticker': t, 'tf': tf, 'tf_label': '주봉' if tf == '1w' else '일봉',
            'position': '구간 안', 'price': 91.89, 'buy_low': 87.89, 'buy_high': 92.24,
            'stop': 82.92, 'stop_pct': -9.8, 't1': 104.7, 't1_pct': 13.9, 'earnings_soon': False}
    base.update(kw)
    return base


def test_notifier_message_and_channels(monkeypatch):
    from quant_core import notifier
    setups = [_setup('VC', '1w'), _setup('VC', '1d'),
              _setup('CBRL', '1d', earnings_soon=True, earnings_days=1)]
    m = notifier.build_message(setups, '2026-09-22', 1017, 'https://app.example')
    assert m['subject'] == '[패턴 구간] 새 추천 2종목 (2026-09-22)'   # VC 일봉·주봉은 하나로
    assert 'VC · 일봉 · 주봉도' in m['text']
    assert '⚠ 실적 발표 D-1' in m['text']
    assert '손절 $82.92 (-9.8%)' in m['text'] and m['text'].endswith('https://app.example')

    for k in ('TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID', 'ALERT_EMAIL_TO', 'SMTP_USER', 'SMTP_PASSWORD'):
        monkeypatch.delenv(k, raising=False)
    assert notifier.notify_new_setups(setups, '2026-09-22') == []      # 설정 없음 -> 조용히 건너뜀
    assert notifier.notify_new_setups([], '2026-09-22') == []          # 새 추천 없음 -> 안 보냄

    calls = []

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=0):
        calls.append((req.full_url, json.loads(req.data.decode('utf-8'))))
        return Resp()

    import json
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', 'SECRET123')
    monkeypatch.setenv('TELEGRAM_CHAT_ID', '42')
    monkeypatch.setattr(notifier.urllib.request, 'urlopen', fake_urlopen)
    assert notifier.notify_new_setups(setups, '2026-09-22') == ['telegram']
    url, body = calls[0]
    assert url == 'https://api.telegram.org/botSECRET123/sendMessage'
    assert body['chat_id'] == '42' and 'SECRET123' not in body['text']


# 14. 기록: 새 추천 ID만 돌려주고, 같은 날 다시 돌려도 중복 기록·중복 알림 없음
def test_append_history_returns_only_new_ids(tmp_path, monkeypatch):
    import quant_core.pattern_scanner as ps
    monkeypatch.setattr(ps, 'HISTORY_FILE', str(tmp_path / 'h.json'))
    s = dict(_setup('VC'), name='Visteon', L=82.92, H=126.48, L_date='2026-03-20', H_date='2026-06-26',
             entry_date='2026-09-21', signals=[])
    assert ps.append_history([s], '2026-09-22') == ['VC|1w']
    assert ps.append_history([s], '2026-09-23') == []


# 14-1. 기록 파일 보호: 읽을 수 없는 파일을 빈 기록으로 보고 덮어쓰지 않고, 쓰다가 끊겨도 원래 파일이 남는다
def test_broken_history_file_stops_the_scan_and_is_not_overwritten(tmp_path, monkeypatch):
    import quant_core.pattern_scanner as ps
    for attr, name in (('HISTORY_FILE', 'h.json'), ('PLACEBO_FILE', 'p.json')):
        path = tmp_path / name
        monkeypatch.setattr(ps, attr, str(path))
        path.write_text('[{"id": "KEEP|1d", "rec_', encoding='utf-8')          # 쓰다가 잘린 파일
    for step in (lambda: ps.append_history([], '2026-12-24'), lambda: ps.evaluate_history({}, None),
                 lambda: ps.ensure_placebos([], {}, []), lambda: ps.evaluate_placebos({}, None)):
        with pytest.raises(RuntimeError, match='깨져'):
            step()
    assert {p.read_text(encoding='utf-8') for p in tmp_path.iterdir()} == {'[{"id": "KEEP|1d", "rec_'}
    assert ps._load_json(ps.HISTORY_FILE, {}, rebuildable=True) == {}          # 다시 만들 수 있는 파일은 기본값


def test_interrupted_save_keeps_the_previous_file(tmp_path, monkeypatch):
    import quant_core.pattern_scanner as ps
    path = tmp_path / 'h.json'
    ps._save_json(str(path), [{'id': 'KEEP'}])

    def cut_off(obj, file, **kwargs):
        file.write('[{"id"')
        raise OSError('disk full')

    monkeypatch.setattr(ps.json, 'dump', cut_off)
    with pytest.raises(OSError):
        ps._save_json(str(path), [{'id': 'KEEP'}, {'id': 'NEW'}])
    assert json.loads(path.read_text(encoding='utf-8')) == [{'id': 'KEEP'}]


# 15. 대형주 필터: 시가총액 기준 미만·조회 실패 종목 제외, 캐시 재사용, 조회 대량 실패 시 거래대금으로 대체
def _vol_df(dollar, price=50.0):
    idx = pd.bdate_range('2026-06-01', periods=60)
    return pd.DataFrame({'Open': price, 'High': price, 'Low': price, 'Close': price,
                         'Volume': dollar / price}, index=idx)


def test_large_cap_filter_cache_and_fallback(tmp_path, monkeypatch):
    import quant_core.pattern_scanner as ps
    monkeypatch.setattr(ps, 'MARKET_CAP_CACHE', str(tmp_path / 'cap.json'))
    monkeypatch.setattr(ps, 'MIN_MARKET_CAP', 10e9)
    short = {t: _vol_df(200e6) for t in ('BIG', 'MID', 'SMALL', 'NONE')}
    liquid = list(short)
    calls = []

    def fetch(ts):
        calls.append(sorted(ts))
        return {'BIG': 500e9, 'MID': 12e9, 'SMALL': 0.8e9, 'NONE': None}

    r = ps.large_cap_tickers(liquid, short, fetch=fetch)
    assert r['mode'] == 'market_cap' and r['tickers'] == ['BIG', 'MID']     # 소형주·시총 미확인 종목 제외

    # 같은 주에 다시 돌리면 캐시를 쓰고 값을 못 구한 종목(NONE)만 다시 조회
    ps.large_cap_tickers(liquid, short, fetch=fetch)
    assert calls[1] == ['NONE']

    # 조회 실패 시 마지막으로 안 값 사용 (캐시가 만료돼도)
    old = pd.Timestamp.now().normalize() + pd.Timedelta(days=30)
    caps = ps.load_market_caps(liquid, fetch=lambda ts: {}, today=old)
    assert caps['BIG'] == 500e9 and 'NONE' not in caps

    # 조회가 절반 넘게 실패 -> 거래대금 $100M 이상으로 대체
    short2 = {'A': _vol_df(500e6), 'B': _vol_df(40e6), 'C': _vol_df(500e6)}
    monkeypatch.setattr(ps, 'MARKET_CAP_CACHE', str(tmp_path / 'cap2.json'))
    r2 = ps.large_cap_tickers(list(short2), short2, fetch=lambda ts: {})
    assert r2['mode'] == 'fallback' and r2['tickers'] == ['A', 'C']

    # 0 이하면 필터 끔
    monkeypatch.setattr(ps, 'MIN_MARKET_CAP', 0)
    assert ps.large_cap_tickers(liquid, short, fetch=fetch)['mode'] == 'off'


# 16. 나스닥100 유니버스: 응답 파싱, 조회 실패·이상 응답 시 저장본 사용, 저장본도 없으면 오류
def _ndx_raw(symbols):
    rows = [{'symbol': s, 'companyName': f'{s} Inc. Common Stock'} for s in symbols]
    return json.dumps({'data': {'data': {'rows': rows}}}).encode('utf-8')


class _Resp:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body


def test_parse_ndx100_drops_bad_symbols_and_duplicates():
    from quant_core.pattern_scanner import parse_ndx100
    d = parse_ndx100(_ndx_raw(['AAPL', 'MSFT', 'MSFT', 'BRK.B', '']).decode())
    assert list(d.ticker) == ['AAPL', 'MSFT']


def _wiki_raw(symbols):
    """위키백과 구성종목 표가 든 API 응답."""
    rows = ''.join(f'|-\n| {t} || [[{t} (company)|{t} Holdings]] || {{{{ISIN|sl=n|US0}}}} || Technology\n' for t in symbols)
    text = ('== Component stocks ==\n{| class="wikitable sortable" id="constituents"\n|-\n'
            '! Ticker !! Company !! ISIN !! Industry\n' + rows + '|}\n\n{| class="wikitable"\n| ZZZZ || Other table\n|}')
    page = {'revisions': [{'slots': {'main': {'content': text}}}]}
    return json.dumps({'query': {'pages': [page]}}).encode('utf-8')


@pytest.fixture
def ndx(tmp_path, monkeypatch):
    """공식 API·위키백과 응답을 바꿔 가며 나스닥100 목록 조회를 시험한다 (None 이면 접속 실패)."""
    import quant_core.pattern_scanner as ps
    monkeypatch.setattr(ps, 'NDX_CACHE', str(tmp_path / 'ndx.csv'))
    monkeypatch.setattr(ps, 'NDX_CHANGES', str(tmp_path / 'changes.csv'))
    web = {'nasdaq': None, 'wikipedia': None}

    def urlopen(req, timeout=0):
        assert req.get_header('User-agent')        # 공식 API 는 User-Agent 없으면 막힌다
        body = web['nasdaq' if req.full_url == ps.NDX_URL else 'wikipedia']
        if body is None:
            raise OSError('network down')
        return _Resp(body)

    monkeypatch.setattr(ps.urllib.request, 'urlopen', urlopen)
    return ps, web, [f'T{chr(65 + i // 26)}{chr(65 + i % 26)}' for i in range(100)]


def test_load_ndx100_saves_list_and_falls_back(ndx):
    ps, web, syms = ndx
    web['nasdaq'] = _ndx_raw(syms)
    downloaded = ps.load_ndx100()
    assert list(downloaded.ticker) == syms
    assert downloaded.attrs['universe_source'] == 'nasdaq'
    assert os.path.exists(ps.NDX_CACHE)

    web['nasdaq'] = None                            # 두 곳 모두 조회 실패 -> 저장본
    cached = ps.load_ndx100()
    assert list(cached.ticker) == syms
    assert cached.attrs['universe_source'] == 'saved'
    web['nasdaq'] = _ndx_raw(syms[:20])             # 종목이 너무 적게 온 이상 응답 -> 저장본, 저장본을 덮어쓰지 않음
    assert list(ps.load_ndx100().ticker) == syms
    assert len(pd.read_csv(ps.NDX_CACHE)) == 100
    assert not os.path.exists(ps.NDX_CHANGES)       # 바뀐 종목이 없으면 기록도 없음

    os.remove(ps.NDX_CACHE)                         # 저장본도 없으면 조용히 넘어가지 않고 오류
    with pytest.raises(ValueError):
        ps.load_ndx100()


def test_ndx100_official_change_is_saved_and_logged(ndx):
    ps, web, syms = ndx
    web['nasdaq'] = _ndx_raw(syms)
    ps.load_ndx100(today='2026-12-01')
    web['nasdaq'] = _ndx_raw(syms[1:] + ['NEW'])
    out = ps.load_ndx100(today='2026-12-21')
    assert set(out.ticker) == set(syms[1:]) | {'NEW'}
    assert [(c['date'], c['action'], c['ticker']) for c in ps.load_ndx_changes()] == [
        ('2026-12-21', 'added', 'NEW'), ('2026-12-21', 'removed', syms[0])]
    # 교체 전날까지는 옛 종목이, 교체한 날부터는 새 종목이 구성종목이다
    before = ps.ndx_members_on('2026-12-20', out.ticker, ps.load_ndx_changes())
    after = ps.ndx_members_on('2026-12-21', out.ticker, ps.load_ndx_changes())
    assert syms[0] in before and 'NEW' not in before
    assert 'NEW' in after and syms[0] not in after


def test_ndx100_uses_wikipedia_when_official_list_is_blocked(ndx):
    ps, web, syms = ndx
    web['nasdaq'] = _ndx_raw(syms)
    ps.load_ndx100(today='2026-12-01')
    web.update(nasdaq=None, wikipedia=_wiki_raw(syms[1:] + ['NEW']))
    out = ps.load_ndx100(listed=syms + ['NEW'], today='2026-12-21')
    assert out.attrs['universe_source'] == 'wikipedia'
    assert set(out.ticker) == set(syms[1:]) | {'NEW'}                 # 다른 표의 'ZZZZ' 는 섞이지 않는다
    names = dict(zip(out.ticker, out.name))
    assert names['NEW'] == 'NEW Holdings'                             # 문서 표기는 걷어낸다
    assert names[syms[1]] == f'{syms[1]} Inc. Common Stock'           # 이미 있던 종목 이름은 유지


def test_ndx100_rejects_suspicious_wikipedia_lists(ndx):
    ps, web, syms = ndx
    web['nasdaq'] = _ndx_raw(syms)
    ps.load_ndx100(today='2026-12-01')
    web['nasdaq'] = None

    def source(tickers, listed, today):
        web['wikipedia'] = _wiki_raw(tickers)
        out = ps.load_ndx100(listed=listed, today=today)
        return out.attrs['universe_source']

    assert source(syms[1:] + ['FAKE'], syms, '2026-12-02') == 'saved'                 # 상장 목록에 없는 종목
    many = [f'N{chr(65 + i)}' for i in range(ps.NDX_MAX_SWAPS + 1)]
    assert source(syms[len(many):] + many, syms + many, '2026-12-02') == 'saved'      # 한 번에 너무 많이 바뀜
    assert list(pd.read_csv(ps.NDX_CACHE).ticker) == syms

    # 공식 목록으로 교체를 반영한 직후, 아직 고쳐지지 않은 위키백과가 교체를 되돌리면 받지 않는다
    web['nasdaq'] = _ndx_raw(syms[1:] + ['NEW'])
    ps.load_ndx100(today='2026-12-21')
    web['nasdaq'] = None
    assert source(syms, syms + ['NEW'], '2026-12-22') == 'saved'
    later = str((pd.Timestamp('2026-12-21') + pd.Timedelta(days=ps.NDX_UNDO_DAYS + 1)).date())
    assert source(syms, syms + ['NEW'], later) == 'wikipedia'                         # 오래 이어지면 진짜 변경으로 본다


def test_stored_ndx100_list_matches_its_change_log():
    """저장소에 든 목록과 교체 기록이 서로 맞는지: 들어온 종목은 있고, 나간 종목은 없어야 한다."""
    import quant_core.pattern_scanner as ps
    tickers = set(pd.read_csv(ps.NDX_CACHE).ticker)
    latest = {c['ticker']: c['action'] for c in sorted(ps.load_ndx_changes(), key=lambda c: c['date'])}
    assert ps.NDX_MIN_SYMBOLS <= len(tickers) <= 110
    assert {t for t, action in latest.items() if action == 'added'} <= tickers
    assert not {t for t, action in latest.items() if action == 'removed'} & tickers


# 17. 나스닥100 모드 스캔: 구성종목 + ETF + 벤치마크만 내려받고, 유동성·시총 조회는 하지 않으며,
#     ETF 는 현황판에만 쓰고 주식 스캔·비교군 풀에는 섞이지 않는다
def test_run_pattern_scan_ndx_mode_scans_only_members(tmp_path, monkeypatch):
    import quant_core.pattern_scanner as ps
    for attr, name in (('SETUPS_FILE', 's.json'), ('HISTORY_FILE', 'h.json'), ('PLACEBO_FILE', 'p.json'),
                       ('PAPER_FILE', 'e.json')):
        monkeypatch.setattr(ps, attr, str(tmp_path / name))
    monkeypatch.setattr(ps, 'PATTERN_UNIVERSE', 'ndx100')
    monkeypatch.setattr(ps, 'ETF_WATCHLIST', [('QQQ', '나스닥100'), ('GLD', '금')])    # QQQ = 벤치마크이기도 함
    monkeypatch.setattr(ps, 'load_nasdaq_universe', lambda: pd.DataFrame(
        {'ticker': ['AAA', 'BBB', 'ZZZ'], 'name': ['Alpha', 'Beta', 'Zeta']}))
    members = pd.DataFrame({'ticker': ['AAA', 'BBB'], 'name': ['Alpha Inc. Common Stock', 'Beta Inc. Common Stock']})
    members.attrs['universe_source'] = 'saved'
    monkeypatch.setattr(ps, 'load_ndx100', lambda **kwargs: members)
    asked, pools, scanned = [], [], []
    idx = pd.bdate_range('2025-01-01', periods=300)

    def fake_download(tickers, period=None, start=None, **kw):
        asked.append((list(tickers), period, start))
        return {t: pd.DataFrame({'Open': 100.0, 'High': 101.0, 'Low': 99.0, 'Close': 100.0,
                                 'Volume': 1e6, 'Scale': 1.0}, index=idx[:-1] if t == 'BBB' else idx)
                for t in tickers + ['ZZZ']}

    def boom(*a, **kw):
        raise AssertionError('나스닥100 모드에서는 유동성·시총 필터를 쓰지 않는다')

    monkeypatch.setattr(ps, 'download_daily', fake_download)
    monkeypatch.setattr(ps, 'large_cap_tickers', boom)
    monkeypatch.setattr(ps, 'liquid_tickers', boom)
    monkeypatch.setattr(ps, 'ensure_placebos', lambda hist, full, pool: pools.append(sorted(pool)) or [])
    monkeypatch.setattr(ps, 'scan_universe', lambda full, names: scanned.extend(full) or {'setups': [], 'watch': []})

    ps._save_json(ps.SETUPS_FILE, {'date': str(idx[-2].date()), 'setups': [{'ticker': 'KEEP'}],
                                   'universe_checked': '2026-01-05'})
    with pytest.raises(RuntimeError, match='QQQ'):
        ps.run_pattern_scan(verbose=False, expected_session=idx[-1] + pd.offsets.BDay())
    with pytest.raises(RuntimeError, match='2종목 중 1종목'):      # 시세가 대부분 들어오지 않은 날은 저장하지 않는다
        ps.run_pattern_scan(verbose=False, expected_session=idx[-1])
    assert ps._load_json(ps.SETUPS_FILE, {})['setups'] == [{'ticker': 'KEEP'}]
    assert not os.path.exists(ps.HISTORY_FILE)
    asked.clear()
    monkeypatch.setattr(ps, 'MIN_COVERAGE', 0.5)

    out = ps.run_pattern_scan(verbose=False, expected_session=idx[-1])
    # 'ZZZ'(비구성종목)·3개월 유동성 조회 없음, QQQ 중복 없음, 시작일은 매일 밀리지 않는 고정 날짜
    assert asked == [(['AAA', 'BBB', 'QQQ', 'GLD'], None, ps.HISTORY_START)]
    assert scanned == ['AAA']                              # 구버전 시세, ETF, 캐시의 비구성 종목 제외
    assert pools == [['AAA']]
    assert [e['ticker'] for e in out['etf']] == ['QQQ', 'GLD']
    assert out['universe_name'] == 'ndx100' and out['universe'] == 2 and out['liquid'] == 2
    assert out['scanned'] == 1
    assert out['min_market_cap'] is None
    # 이번에 명단을 확인하지 못했으면 마지막으로 확인한 날을 이어 적는다
    assert out['universe_source'] == 'saved' and out['universe_checked'] == '2026-01-05'
    assert json.load(open(ps.SETUPS_FILE, encoding='utf-8'))['universe_name'] == 'ndx100'


def test_download_adjusts_prices_and_keeps_how_far_old_prices_moved(monkeypatch):
    import yfinance as yf
    import quant_core.pattern_scanner as ps

    # 실제 거래 가격은 100 -> 102 -> (1주가 2주로) 51 -> (배당 1달러) 50.
    # 야후의 Close 는 분할만, Adj Close 는 배당까지 반영해 지난 가격을 바꿔 놓는다.
    traded, close, paid = [100.0, 102.0, 51.0, 50.0], np.array([50.0, 51.0, 51.0, 50.0]), 1 - 1 / 51
    raw = pd.DataFrame({'Open': close, 'High': close + 2, 'Low': close - 2, 'Close': close,
                        'Adj Close': close * [paid, paid, paid, 1], 'Volume': 1000,
                        'Dividends': [0, 0, 0, 1.0], 'Stock Splits': [0, 0, 2.0, 0]},
                       index=pd.bdate_range('2026-01-05', periods=4))
    asked = []
    monkeypatch.setattr(yf, 'download', lambda *args, **kwargs: asked.append((kwargs['period'], kwargs['start']))
                        or pd.concat({'QQQ': raw}, axis=1))
    monkeypatch.setattr(ps.time, 'sleep', lambda _: None)
    bars = ps.download_daily(['QQQ'], '3mo', verbose=False)['QQQ']
    assert bars['Close'].tolist() == pytest.approx([50 * paid, 51 * paid, 51 * paid, 50])
    assert bars['High'].tolist() == pytest.approx([52 * paid, 53 * paid, 53 * paid, 52])
    assert (bars['Scale'] * traded).tolist() == pytest.approx(bars['Close'].tolist())
    ps.download_daily(['QQQ'], start='2012-06-01', verbose=False)
    assert asked == [('3mo', None), (None, '2012-06-01')]


def test_recommendation_keeps_traded_prices_when_a_dividend_comes_the_next_day():
    """다음 날 장중에 스캔해도 추천일의 실제 가격을 적어야, 채점할 때 배당을 두 번 빼지 않는다."""
    from quant_core.pattern_scanner import _as_of

    # 추천일까지 100 -> 200 -> 120 으로 거래됐고, 다음 날 배당 때문에 지난 가격이 모두 2% 낮아졌다.
    quotes = _bars([(100, 101, 100, 101), (190, 200, 188, 195), (121, 122, 118, 120), (146, 149, 145, 148)])
    quotes.iloc[:3] *= 0.98
    day = quotes.index[2]
    seen = _as_of(quotes, day)
    assert seen['Close'].iloc[-1] == pytest.approx(120) and len(seen) == 3
    rec = {'rec_date': str(day.date()), 'tf': '1d', 'L': seen['Low'].min(), 'H': seen['High'].max()}
    assert (rec['L'], rec['H']) == pytest.approx((100, 200))
    ev = evaluate_recommendation(rec, quotes)
    assert ev['result'] == '적중' and ev['entry_price'] == pytest.approx(120 * 0.98)      # 1차 목표 150 x 0.98 = 147
    assert _as_of(pd.DataFrame(), day).empty


# 17-0. 정렬: 일봉이 주봉보다 먼저, 같은 시간봉 안에서는 최근에 들어온 순
def test_scan_lists_daily_setups_first(monkeypatch):
    import quant_core.pattern_scanner as ps
    found = {('A', '1w'): '2026-12-24', ('B', '1d'): '2026-12-10', ('C', '1d'): '2026-12-20'}
    bars = {t: pd.DataFrame({'Open': 1.0, 'High': 1.0, 'Low': 1.0, 'Close': 1.0, 'Volume': 1.0, 'who': t},
                            index=pd.bdate_range('2025-01-01', periods=300)) for t in 'ABC'}
    monkeypatch.setattr(ps, 'to_weekly', lambda df: df)
    monkeypatch.setattr(ps, 'calculate_all_indicators', lambda df: df)
    monkeypatch.setattr(ps, 'supporting_signals', lambda df: [])

    def live(df, tf):
        entry = found.get((df['who'].iloc[0], tf))
        return {'status': None} if entry is None else {
            'status': 'zone', 'L': 100, 'H': 200, 'L_date': '2026-01-05', 'H_date': '2026-06-05', 'entry_date': entry,
            'retrace': 0.8, 'swing_pct': 1.0, 'price': 120.0, 'levels': rule_levels(100, 200)}

    monkeypatch.setattr(ps, 'find_live_setup', live)
    assert [(s['ticker'], s['tf']) for s in ps.scan_universe(bars, {})['setups']] == [
        ('C', '1d'), ('B', '1d'), ('A', '1w')]


def test_evaluation_keeps_result_when_quotes_regress_and_retries_missing_ticker(tmp_path, monkeypatch):
    import quant_core.pattern_scanner as ps

    monkeypatch.setattr(ps, 'HISTORY_FILE', str(tmp_path / 'history.json'))
    bars = _bars([(120, 122, 118, 120), (121, 151, 119, 149)])
    rec = {'rec_date': '2025-01-01', 'tf': '1d', 'L': 100, 'H': 200, 'price': 120, 'ticker': 'TEST'}
    hit = evaluate_recommendation(rec, bars)
    ps._save_json(ps.HISTORY_FILE, [{**rec, 'eval': hit}])
    assert ps.evaluate_history({'TEST': bars.iloc[:-1]}, None)[0]['eval'] == hit
    fetched = []
    monkeypatch.setattr(ps, 'download_daily', lambda ts, *args, **kwargs: fetched.extend(ts) or {'TEST': bars})
    assert ps.evaluate_history({'TEST': pd.DataFrame()}, None)[0]['eval'] == hit
    assert fetched == ['TEST']


# 17-1. ETF 현황판: 숫자 계산, 규칙에 해당하면 구간 표시, 해당 없으면 구간 없음, 시세 부족은 건너뜀
def test_etf_board_numbers_and_strict_rule(monkeypatch):
    import quant_core.pattern_scanner as ps
    monkeypatch.setattr(ps, 'ETF_WATCHLIST', [('ZON', '구간'), ('FLT', '평평'), ('NEW', '신규')])
    zone = _swing_then_pullback(120)                                   # 일봉 규칙에 해당 (고점 200 -> 현재 120)
    idx = pd.bdate_range('2025-01-01', periods=80)
    flat = pd.DataFrame({'Open': 50.0, 'High': 51.0, 'Low': 49.0, 'Close': 50.0, 'Volume': 1e6}, index=idx)
    rows = ps.etf_board({'ZON': zone, 'FLT': flat, 'NEW': flat.head(30)})
    assert [r['ticker'] for r in rows] == ['ZON', 'FLT']              # 시세 60봉 미만 NEW 는 건너뜀
    z, f = rows
    assert z['status'] == 'zone' and z['tf_label'] == '일봉'
    assert z['price'] == 120.0 and z['from_high_pct'] == pytest.approx((120 / 200 - 1) * 100, abs=0.1)
    assert z['chg_pct'] == pytest.approx((120 / 141 - 1) * 100, abs=0.01)
    assert z['stop'] == 99.0 and z['buy_low'] < z['buy_high'] and z['t1'] == pytest.approx(149.5)
    assert f['status'] is None and 'buy_high' not in f and f['from_high_pct'] == pytest.approx(-2.0, abs=0.1)


# 18. 알림 문구에 유니버스 이름이 들어간다 (기본값은 기존 '나스닥')
def test_notifier_message_names_universe():
    from quant_core import notifier
    setups = [_setup('AAPL')]
    assert '나스닥100 100종목 중' in notifier.build_message(setups, '2026-10-08', 100, '', '나스닥100')['text']
    assert '나스닥 1,017종목 중' in notifier.build_message(setups, '2026-10-08', 1017)['text']
