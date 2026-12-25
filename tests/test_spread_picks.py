"""나눠 사기: 계산이 손으로 푼 값과 맞는지, 화면이 실제 추천을 먼저 보여주는지 확인한다."""
import pytest

from pattern_tab import _spread_html
from quant_core.spread_picks import MIN_PICKS, PAST, SIZES, spread_outcomes


def test_matches_hand_calculation():
    # 20건 중 5건은 +30%, 15건은 -10%. 10종목을 사면 오른 종목이 2개 이하일 때만 손해이고, 그 확률은 정확히 절반이다
    count, out = spread_outcomes([0.3] * 5 + [-0.1] * 15, ['2026-10-01'] * 20)
    assert count == 20 and list(out) == list(SIZES)
    assert out[1] == {'loss': pytest.approx(75, abs=1.5), 'bad': -10.0}
    # 오른 종목이 0개일 확률 1.6%, 1개 이하일 확률 15.2% -> 하위 5%는 오른 종목이 1개일 때의 평균
    assert out[10] == {'loss': pytest.approx(50, abs=1.5), 'bad': -6.0}


def test_periods_are_not_mixed_and_thin_periods_are_left_out():
    up, down = [0.1] * MIN_PICKS, [-0.1] * MIN_PICKS
    dates = ['2026-06-30'] * MIN_PICKS + ['2026-07-01'] * MIN_PICKS
    count, out = spread_outcomes(up + down, dates)
    assert count == 2 * MIN_PICKS
    assert all(out[k] == {'loss': 50.0, 'bad': -10.0} for k in SIZES)     # 섞였다면 10종목은 서로 상쇄된다
    count, out = spread_outcomes(up + down[1:], dates[:-1])
    assert count == MIN_PICKS and out[10] == {'loss': 0.0, 'bad': 10.0}
    assert spread_outcomes(down[1:], dates[MIN_PICKS + 1:]) == (0, {})
    assert spread_outcomes([], []) == (0, {})


def _picks(n, tf='1d', ret=-0.05):
    return [{'id': f'T{i}|{tf}', 'ticker': f'T{i}', 'tf': tf, 'rec_date': '2026-10-01', 'L': 80.0, 'H': 120.0,
             'eval': {'result': '손절', 'ret': ret}} for i in range(n)]


def test_screen_shows_real_picks_before_the_past_test():
    twins = _picks(5, '1w')                                               # 일봉과 똑같은 주봉 추천
    waiting = [dict(_picks(1)[0], ticker='NEW', eval={'result': '진행 중'})]   # 아직 수익률이 없는 추천
    html = _spread_html(_picks(MIN_PICKS) + twins + waiting, '나스닥100')
    row = html.split('1종목</th>')[1].split('</tr>')[0]
    assert row.index('100%') < row.index('-5%') < row.index(f"{PAST[1]['loss']:.0f}%")
    assert f'나스닥100 {MIN_PICKS}건' in html


def test_screen_waits_for_enough_real_picks():
    html = _spread_html(_picks(MIN_PICKS - 1), '나스닥100')
    assert f'{MIN_PICKS}건이 쌓이면' in html and html.count('<td><b>-</b></td>') == 2 * len(SIZES)
    assert f"{PAST[10]['loss']:.0f}%" in html
