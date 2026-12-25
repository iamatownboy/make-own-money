"""
pattern_tab.py
메인 화면: 패턴 구간 추천.

원칙: 한 종목 = 카드 한 장, 숫자 세 개(매수 구간·손절·1차 목표). 나머지는 접어 둔다.
데이터는 매일 스캔이 만든 pattern_setups.json / pattern_history.json 을 읽기만 한다.
"""

import csv
import json
import os
from datetime import date
from html import escape

import streamlit as st

from quant_core.data_loader import latest_completed_market_session
from quant_core.exit_paper import HORIZON, PAPER_START, paper_summary
from quant_core.pattern_scanner import (NDX_CACHE, PAPER_FILE, PLACEBO_FILE, history_summary, load_ndx_changes,
                                        one_per_signal, universe_subset)
from quant_core.pattern_setup import TIMEFRAMES
from quant_core.spread_picks import MIN_PICKS, PAST, PAST_PICKS, SIZES, spread_outcomes
from ui_styles import render_styles

ROOT = os.path.dirname(os.path.abspath(__file__))
SETUPS_FILE = os.path.join(ROOT, 'pattern_setups.json')
HISTORY_FILE = os.path.join(ROOT, 'pattern_history.json')

@st.cache_data(ttl=600)
def _load(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _money(x):
    if x is None:
        return '-'
    return f"${x:,.2f}" if x >= 1 else f"${x:,.4f}"


def _group_by_ticker(setups):
    """같은 종목이 일봉·주봉에 모두 있으면 일봉 카드 하나로 합친다."""
    cards = {}
    for s in sorted(setups, key=lambda s: s['tf'] != '1d'):
        t = s['ticker']
        if t not in cards:
            cards[t] = dict(s, also=[])
        else:
            cards[t]['also'].append(s['tf_label'])
    return list(cards.values())


def _pct(x):
    return '-' if x is None else f'{x:.1f}%'


def _record_text(s, live):
    """카드에 붙이는 성적 한 줄. 과거 시험 숫자만 보이면 실제보다 좋아 보이므로 실제 추천 성적을 먼저 쓴다."""
    label = escape(s['tf_label'])
    past = f'과거 시험 {_pct((s.get("base_rate") or {}).get("hit"))}'
    if not (live or {}).get('recommendations'):
        return f'{label} 추천이 1차 목표에 먼저 닿은 비율: 실제 결과는 아직 없음 · {past}'
    return (f'{label} 추천이 1차 목표에 먼저 닿은 비율: <b>실제 {_pct(live["recommendation_hit_rate"])}</b> '
            f'(전체 기록 {live["recommendations"]}건) · 같은 날 무작위 종목 {_pct(live["hit_rate"])} · {past}')


def _card_html(s, live=None):
    pos = s.get('position', '구간 안')
    pos_cls = {'구간 안': 'in', '구간 위': 'up', '구간 아래': 'dn'}.get(pos, '')
    badges = f'<span class="pt-b">{escape(s["tf_label"])}</span>'
    badges += f'<span class="pt-b {pos_cls}">{escape(pos)}</span>'
    for a in s.get('also', []):
        badges += f'<span class="pt-b">{escape(a)}도 구간</span>'
    if s.get('earnings_soon'):
        dd = s.get('earnings_days')
        label = '실적 발표 오늘' if dd == 0 else f'실적 발표 D-{dd}'
        badges += f'<span class="pt-b dn" title="발표 직후 갭으로 손절선을 건너뛸 수 있습니다">{label}</span>'

    sig = ''
    if s.get('signals'):
        sig = '<div class="pt-sig">참고 근거: ' + ', '.join(escape(x) for x in s['signals']) + '</div>'

    br = s.get('base_rate') or {}
    detail = (
        f'<details><summary>자세히</summary><div>'
        f'스윙 저점 {_money(s["L"])} ({escape(s["L_date"])}) → 고점 {_money(s["H"])} ({escape(s["H_date"])}), +{s["swing_pct"]:.0f}%<br>'
        f'구간 진입일 {escape(s["entry_date"])} · 현재 되돌림 {s["retrace"]:.2f}<br>'
        f'2차 {_money(s["t2"])} · 3차 {_money(s["t3"])} · 4차 {_money(s["t4"])}<br>'
        + (f'다음 실적 발표 {escape(s["earnings_date"])}<br>' if s.get('earnings_date') else '') +
        f'과거 시험(S&amp;P 500, 2013~2026년)에서 1차 목표 먼저 도달 {br.get("hit", "-")}% '
        f'(아무 때나 샀을 때 {br.get("random", "-")}%)'
        f'</div></details>'
    )
    chart = f'https://www.tradingview.com/chart/?symbol=NASDAQ%3A{escape(s["ticker"])}'
    return f"""
<article class="pt-card" aria-label="{escape(s['ticker'])} 패턴 구간">
  <div class="pt-row">
    <div class="pt-identity">
      <h3 class="pt-tk">{escape(s['ticker'])}</h3>
      <div class="pt-nm">{escape(s['name'])}</div>
      <div class="pt-badges">{badges}</div>
    </div>
    <div class="pt-current"><div class="pt-lb">현재가</div><div class="pt-px">{_money(s['price'])}</div></div>
    <dl class="pt-grid">
      <div class="pt-cell"><dt class="pt-lb">매수 구간</dt>
        <dd class="pt-v pt-range"><span>{_money(s['buy_low'])}~</span><span>{_money(s['buy_high'])}</span></dd></div>
      <div class="pt-cell"><dt class="pt-lb">손절</dt>
        <dd class="pt-v red">{_money(s['stop'])} <span class="pt-sub">{s['stop_pct']:+.1f}%</span></dd></div>
      <div class="pt-cell"><dt class="pt-lb">1차 목표</dt>
        <dd class="pt-v green">{_money(s['t1'])} <span class="pt-sub">{s['t1_pct']:+.1f}%</span></dd></div>
    </dl>
  </div>
  {sig}
  <div class="pt-sig">{_record_text(s, live)}</div>
  <div class="pt-foot">{detail}<a href="{chart}" target="_blank" rel="noopener noreferrer">차트 보기</a></div>
</article>"""



def _etf_board_html(board):
    """지수·ETF 현황판. 추천이 아니라 현황이다 (추천 기록·적중률에는 들어가지 않는다)."""
    cells = ''
    for e in board:
        up = e['chg_pct'] >= 0
        extra = ''
        if e.get('status') == 'zone':
            extra = (f'<div class="pt-es"><span class="pt-b in">{escape(e["tf_label"])} 매수 구간</span><br>'
                     f'구간 {_money(e["buy_low"])}~{_money(e["buy_high"])}<br>손절 {_money(e["stop"])} · 1차 {_money(e["t1"])}</div>')
        elif e.get('status') == 'watch':
            extra = (f'<div class="pt-es"><span class="pt-b up">{escape(e["tf_label"])} 구간 근접</span><br>'
                     f'구간 상단 {_money(e["buy_high"])}</div>')
        cells += (
            f'<a class="pt-ec" href="https://www.tradingview.com/chart/?symbol={escape(e["ticker"])}" target="_blank" rel="noopener noreferrer">'
            f'<div><span class="pt-tk">{escape(e["ticker"])}</span><span class="pt-nm">{escape(e["name"])}</span></div>'
            f'<div class="pt-px">{_money(e["price"])} <span class="pt-sub {"up" if up else "dn"}">{e["chg_pct"]:+.1f}%</span></div>'
            f'<div class="pt-es">52주 고점 대비 {e["from_high_pct"]:+.1f}%</div>{extra}</a>')
    return (f'<h2 class="pt-sec">지수·ETF 현황 (1배)</h2><div class="pt-etf">{cells}</div>'
            '<div class="pt-etf-note">주식과 같은 규칙(스윙 +30%·주봉 +50%)에 해당할 때만 구간을 표시합니다. '
            '이 규칙은 1배 지수 ETF에서 거의 뜨지 않고, 기준을 낮춰도 무작위 진입보다 성적이 낮아 '
            '추천 기록·적중률에는 넣지 않습니다.</div>')


# 비교할 표본이 이보다 적으면 적중률 차이를 표시하지 않는다.
RELIABLE_DECIDED = 100


def _timeframe_table_html(by_tf):
    """일봉·주봉 추천의 실제 성적과 과거 시험 성적을 나란히 놓는다."""
    rows = ''
    for tf, cfg in TIMEFRAMES.items():
        live = (by_tf.get(tf) or {}).get('matched') or {}
        count = live.get('recommendations', 0)
        rows += (f'<tr><th scope="row">{cfg["label"]}<span>{count}건</span></th>'
                 f'<td><b>{_pct(live.get("recommendation_hit_rate"))}</b></td><td>{_pct(live.get("hit_rate"))}</td>'
                 f'<td>{_pct(cfg["base_rate"]["hit"])}</td><td>{_pct(cfg["base_rate"]["random"])}</td></tr>')
    return ('<table class="pt-tf"><caption>1차 목표에 손절보다 먼저 닿은 비율 · 전체 추천 기록 기준</caption><thead>'
            '<tr><td></td><th colspan="2" scope="colgroup">실제 결과</th><th colspan="2" scope="colgroup">과거 시험</th></tr>'
            '<tr><td></td><th scope="col">추천</th><th scope="col">무작위</th>'
            '<th scope="col">추천</th><th scope="col">무작위</th></tr>'
            f'</thead><tbody>{rows}</tbody></table>')


def _score_text(summary, who='지금까지 추천'):
    if not summary or not summary.get('total'):
        return '추천 기록을 쌓기 시작했습니다. 결과가 나오면 여기에 적중률이 표시됩니다.'
    decided = summary.get('decided', 0)
    if not decided:
        return (f'{who} <b>{summary["total"]}건</b> · 아직 결과가 난 추천이 없습니다. '
                f'같은 날 무작위 종목 비교군도 함께 기록 중입니다.')
    line = (f'{who} <b>{summary["total"]}건</b> · 결과 난 {decided}건 중 '
            f'<b>1차 목표 먼저 {summary["hit_rate"]}%</b> (적중 {summary["hit"]} · 손절 {summary["stop"]})')
    bm = summary.get('baseline_matched') or {}
    if summary.get('avg_excess') is not None:
        line += f' · 끝난 추천의 QQQ 대비 평균 {summary["avg_excess"]:+.1f}%p'
    if bm.get('recommendations'):
        line += (f'<br>비교군 3건까지 결과가 나온 추천 {bm["recommendations"]}건 · '
                 f'추천 <b>{bm["recommendation_hit_rate"]}%</b> · '
                 f'같은 날 무작위 종목 <b>{bm["hit_rate"]}%</b> ({bm["decided"]}건)')
        if bm['recommendations'] >= RELIABLE_DECIDED:
            diff = bm['recommendation_hit_rate'] - bm['hit_rate']
            line += f' · 차이 <b>{diff:+.1f}%p</b>'
    elif 'recommendations' in bm:
        line += '<br>추천과 비교군 3건의 결과가 모두 나온 기록이 아직 없습니다.'
    return line


def _score_line(summary, scope=None):
    """
    summary['current'](지금 추천 대상 종목만의 성적)가 있으면 그것을 먼저 보여준다.
    전체 기록에는 대상이 달랐던 시기(소형주 포함 등)의 추천이 섞여 있어, 지금 보는 종목들의 성적이 아니다.
    """
    cur = (summary or {}).get('current')
    if not cur:
        return _score_text(summary)
    scope = scope or '현재 대상'
    small = cur.get('decided', 0) < RELIABLE_DECIDED
    line = _score_text(cur, f'{scope} 종목 추천')
    if cur.get('total') and small:
        line += (f'<br><span class="pt-muted">결과 난 추천이 {cur.get("decided", 0)}건뿐이라 오차가 큽니다. '
                 f'{RELIABLE_DECIDED}건 이상 쌓이기 전에는 참고만 하세요.</span>')
    if summary.get('total'):
        line += (f'<br><span class="pt-muted">전체 기록(대상이 달랐던 이전 추천 포함) · '
                 f'{_score_text(summary, "추천")}</span>')
    return line


def _universe_label(data):
    if data.get('universe_name') == 'ndx100':
        return '나스닥100'
    cap = data.get('min_market_cap')
    return f'나스닥 시총 ${cap / 1e9:.0f}B 이상 대형주' if cap else '나스닥 상장 종목'


# 나스닥100 명단을 이만큼 확인하지 못하면 화면에 경고한다.
UNIVERSE_STALE_DAYS = 14


def _universe_notice(data):
    """이번 스캔에서 나스닥100 명단을 새로 확인하지 못했으면 (경고 여부, 문구), 확인했으면 None."""
    if data.get('universe_source') != 'saved':
        return None
    checked = data.get('universe_checked')
    days = (date.fromisoformat(data['date']) - date.fromisoformat(checked)).days if checked else None
    if days is not None and days < UNIVERSE_STALE_DAYS:
        return False, f'나스닥100 명단은 {checked}에 마지막으로 확인한 것을 사용했습니다.'
    since = f'{checked} 이후 {days}일째' if checked else '한동안'
    return True, (f'나스닥100 명단을 {since} 확인하지 못했습니다. 새로 들어온 종목이 빠지거나, '
                  '지수에서 나간 종목이 추천될 수 있어요.')


def _current_records(data, history, placebo=()):
    """지금 추천 대상의 (추천, 비교군)만 남긴다. 나스닥100 명단을 읽을 수 없으면 None."""
    if data.get('universe_name') != 'ndx100':
        return history, placebo
    try:
        with open(NDX_CACHE, encoding='utf-8') as file:
            tickers = [row['ticker'] for row in csv.DictReader(file)]
    except (OSError, KeyError):
        return None
    return universe_subset(history, placebo, tickers, load_ndx_changes())


def _performance_summary(data, history):
    stored = data.get('summary') or {}
    by_tf = stored.get('by_tf') or {}
    if not history or (by_tf and all('matched' in stats for stats in by_tf.values())):
        return stored
    # 이전 형식으로 저장된 요약이면 원래 추천·비교군 기록으로 다시 계산한다.
    placebo = _load(PLACEBO_FILE) or []
    summary = history_summary(history, placebo)
    if data.get('universe_name') == 'ndx100':
        current = _current_records(data, history, placebo)
        summary['current'] = history_summary(*current) if current else stored.get('current')
    return summary


def _spread_html(records, scope):
    """추천을 몇 종목에 나눠 샀는지에 따른 결과. 실제 추천을 먼저 놓고 과거 시험을 옆에 둔다."""
    picks = [h for h in one_per_signal(records) if (h.get('eval') or {}).get('ret') is not None]
    count, live = spread_outcomes([h['eval']['ret'] for h in picks], [h['rec_date'] for h in picks])

    def cells(row, tag):
        values = (f'{row["loss"]:.0f}%', f'{round(row["bad"]):+d}%') if row else ('-', '-')
        return ''.join(f'<td><{tag}>{v}</{tag}></td>' for v in values)

    rows = ''.join(f'<tr><th scope="row">{k}종목</th>{cells(live.get(k), "b")}{cells(PAST[k], "span")}</tr>'
                   for k in SIZES)
    real = (f'{escape(scope)} {count}건, 진행 중이면 지금 가격으로 계산' if live
            else f'반년 안에 {MIN_PICKS}건이 쌓이면 표시')
    return ('<section class="pt-performance"><h2 class="pt-sec">나눠 사기</h2>'
            '<table class="pt-tf"><caption>추천을 같은 금액씩 나눠 샀을 때</caption><thead>'
            '<tr><td></td><th colspan="2" scope="colgroup">실제 추천</th><th colspan="2" scope="colgroup">과거 시험</th></tr>'
            '<tr><td></td><th scope="col">손해 확률</th><th scope="col">나쁠 때</th>'
            '<th scope="col">손해 확률</th><th scope="col">나쁠 때</th></tr>'
            f'</thead><tbody>{rows}</tbody></table>'
            '<div class="pt-score">여러 종목에 나눠 사면 <b>크게 잃는 일이 줄어듭니다.</b> 크게 버는 일도 함께 줄고, '
            '평균 수익은 그대로입니다. 한 주에 몰아 사면 같이 떨어지기 쉬워 효과가 줄어듭니다.'
            '<br><span class="pt-muted">손해 확률: 산 종목을 합쳐 손해였던 비율. 시장에 따라 크게 달라집니다.'
            '<br>나쁠 때: 20번 중 1번은 이보다 더 잃었습니다.'
            f'<br>실제 추천: {real}'
            f'<br>과거 시험: S&amp;P 500 과거 구성종목의 2013~2026년 추천 {PAST_PICKS:,}건</span></div></section>')


def _paper_text(records):
    """파는 방법 모의 비교. 추천이나 추천 성과에는 쓰지 않는다."""
    lines = [f'{PAPER_START} 이후 추천을 다음 거래일 시가에 샀다고 가정하고, 현행 방법과 추적 손절을 '
             f'가짜 돈으로 비교합니다. 매수 후 {HORIZON}거래일이 지나야 채점이 끝나며, '
             '먼저 판 돈은 QQQ에 둔 것으로 계산합니다.']
    if not records:
        return lines[0] + '\n\n아직 기록된 추천이 없습니다.'
    summary = paper_summary(records)
    for tf, label in (('1d', '일봉'), ('1w', '주봉 (과거 시험 없음)')):
        row = summary[tf]
        if not row['total']:
            continue
        lines.append(f'**{label}** 추천 {row["total"]}건 · 매수하지 않음 {row["skipped"]}건')
        for status, name in (('done', '채점 완료'), ('open', '진행 중 (중간 점수)')):
            g = row[status]
            if g['n']:
                lines.append(f'{name} {g["n"]}건, QQQ 대비 평균: 현행 {g["current"]:+.2f}%p / '
                             f'추적 손절 {g["trail"]:+.2f}%p')
    if sum(row['done']['n'] for row in summary.values()) < RELIABLE_DECIDED:
        lines.append(f'채점 완료가 {RELIABLE_DECIDED}건이 되기 전에는 참고만 하세요.')
    return '\n\n'.join(lines)


def render_pattern_tab():
    render_styles("pattern.css")
    data = _load(SETUPS_FILE)
    if not data:
        st.info('아직 스캔 결과가 없습니다. GitHub Actions의 Daily Quant Scan을 한 번 실행하면 여기에 표시됩니다.')
        return

    cards = _group_by_ticker(data.get('setups', []))
    st.markdown(
        f'<div class="pt-heading"><div><h1>패턴 구간</h1>'
        f'<p class="pt-head">{escape(data["date"])} 종가 기준<br>'
        f'{_universe_label(data)} {data.get("liquid", 0):,}종목 중</p></div>'
        f'<div class="pt-count"><strong>{len(cards)}종목</strong>매수 구간</div></div>',
        unsafe_allow_html=True)
    latest = latest_completed_market_session().date().isoformat()
    if data.get('stale') or data['date'] < latest:
        st.warning(f'최신 거래일({latest}) 시세가 아직 반영되지 않았습니다. '
                   f'아래 가격과 매수 구간은 {data["date"]} 종가 기준이라 실제와 다를 수 있어요.')
    scanned = data.get('scanned', data.get('liquid', 0))
    notice = _universe_notice(data)
    if notice:
        (st.warning if notice[0] else st.caption)(notice[1])
    if scanned < data.get('liquid', 0):
        st.caption(f'거래일 시세와 분석 이력이 확보된 {scanned:,}종목을 확인했습니다.')
    hist = _load(HISTORY_FILE) or []
    summary = _performance_summary(data, hist)
    by_tf = summary.get('by_tf') or {}
    st.markdown('<h2 class="pt-section-title">매수 구간</h2>', unsafe_allow_html=True)
    if not cards:
        st.markdown('<div class="pt-empty">확인한 종목 중 매수 구간에 들어온 종목이 없습니다.</div>', unsafe_allow_html=True)
    for s in cards:
        st.markdown(_card_html(s, (by_tf.get(s['tf']) or {}).get('matched')), unsafe_allow_html=True)

    if data.get('etf'):
        st.markdown(_etf_board_html(data['etf']), unsafe_allow_html=True)

    score = _score_line(summary, _universe_label(data))
    table = _timeframe_table_html(by_tf) if by_tf else ''
    st.markdown('<section class="pt-performance"><h2 class="pt-sec">추천 성과</h2>'
                f'{table}<div class="pt-score">{score}</div></section>', unsafe_allow_html=True)
    current = _current_records(data, hist)
    st.markdown(_spread_html(current[0] if current else [], _universe_label(data)), unsafe_allow_html=True)

    watch = data.get('watch') or []
    if watch:
        with st.expander(f'곧 구간에 들어올 종목 ({len(watch)})'):
            for w in watch:
                st.markdown(
                    f'<div class="pt-watch-row"><div><b>{escape(w["ticker"])}</b>'
                    f'<span>{escape(w["tf_label"])}</span></div><div>현재 {_money(w["price"])}</div>'
                    f'<div>구간 상단 {_money(w["buy_high"])}까지 {(w["buy_high"] / w["price"] - 1) * 100:.1f}%</div></div>',
                    unsafe_allow_html=True)

    if hist:
        with st.expander(f'추천 기록 ({len(hist)}건)'):
            import pandas as pd
            rows = []
            for h in sorted(hist, key=lambda x: x['rec_date'], reverse=True):
                e = h.get('eval') or {}
                ret = e.get('ret')
                b = e.get('bench_ret')
                rows.append({
                    '추천일': h['rec_date'], '종목': h['ticker'],
                    '봉': '주봉' if h['tf'] == '1w' else '일봉',
                    '결과': e.get('result', '진행 중'),
                    '수익률': None if ret is None else round(ret * 100, 1),
                    'QQQ 대비': None if (ret is None or b is None) else round((ret - b) * 100, 1),
                })
            st.dataframe(pd.DataFrame(rows), hide_index=True, width='stretch')

    with st.expander('파는 방법 모의 비교 (가짜 돈)'):
        st.markdown(_paper_text(_load(PAPER_FILE) or []))

    st.markdown(
        '<div class="pt-note">규칙: 저점→고점 스윙 후 0.786~0.886 분할 매수 · 원래 저점(1) 이탈 시 손절 · '
        '1차 목표는 스윙의 0.5. 과거 시험은 S&P 500 과거 구성종목(2013~2026년) 기준입니다. 매수 추천이 아니라 검토 후보이니 차트를 직접 확인하세요.</div>',
        unsafe_allow_html=True)
