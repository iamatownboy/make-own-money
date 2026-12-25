"""
quant_core/pattern_scanner.py
나스닥100 구성종목에서 '피보나치 스윙 되돌림 매수 구간'에 들어온 종목을 찾는다.

흐름
----
1. 대상 종목 정하기 (환경변수 PATTERN_UNIVERSE)
   - 'ndx100'(기본): 나스닥100 구성종목. 지수 개편·중간 교체를 따라가도록 매번 나스닥 공식 API → 위키백과
     순으로 확인하고, 둘 다 실패하면 마지막으로 저장한 목록(ndx100_current.csv)을 쓴다. 바뀐 종목은
     ndx100_changes.csv 에 남긴다. 전부 대형·고유동성이라 별도 필터는 없다.
   - 'nasdaq': 나스닥 상장 보통주 전체(ETF·테스트·워런트·우선주·유닛 제외)에서
     주가 $5 이상, 최근 60일 하루 거래대금 중앙값 $30M 이상(1차 거름망) →
     시가총액 MIN_MARKET_CAP(기본 $10B) 이상인 대형주만 남김
3. 대상 종목의 HISTORY_START 이후 일봉으로 일봉(스윙 +30%)·주봉(스윙 +50%) 매수 구간 탐지
4. 오늘 결과 -> pattern_setups.json
   새 추천 -> pattern_history.json 에 추가 (추천 당시 값은 이후 바꾸지 않는다)
5. 과거 추천을 추천일 이후 시세로 채점해 pattern_history.json 의 'eval' 에 기록
"""

import csv
import io
import os
import re
import json
import time
import pickle
import hashlib
from collections import defaultdict
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from .data_loader import clean_ohlcv, last_session_date, latest_completed_market_session
from .exit_paper import PAPER_START, update_paper
from .indicators import calculate_all_indicators
from .pattern_setup import (TIMEFRAMES, find_live_setup, supporting_signals, to_weekly,
                            evaluate_recommendation)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UNIVERSE_URL = 'https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt'
UNIVERSE_CACHE = os.path.join(ROOT, 'data', 'universes', 'nasdaq_listed.csv')
SETUPS_FILE = os.path.join(ROOT, 'pattern_setups.json')
HISTORY_FILE = os.path.join(ROOT, 'pattern_history.json')
PLACEBO_FILE = os.path.join(ROOT, 'pattern_placebo.json')
PAPER_FILE = os.path.join(ROOT, 'pattern_exit_paper.json')   # 파는 방법 모의 비교 (exit_paper.py)
PLACEBO_PER_REC = 3        # 진짜 추천 1건당 무작위 비교군 수
PLACEBO_VOL_BAND = (0.67, 1.5)
EARNINGS_WARN_DAYS = 14          # 실적 발표가 이 기간 안이면 카드에 경고   # 비교군은 변동성이 진짜 추천의 0.67~1.5배인 종목 중에서만 뽑는다
BENCHMARK = 'QQQ'
# 스윙은 시세의 첫 봉부터 이어서 찾으므로 시작일이 바뀌면 판정도 바뀐다. '최근 4년'처럼 매일 밀리는 창 대신
# 과거 검증(docs/FIB_STRATEGY_STUDY.md)과 같은 날짜로 고정한다.
HISTORY_START = '2012-06-01'

# 추천 대상: 'ndx100'(나스닥100 구성종목만, 기본) | 'nasdaq'(나스닥 상장 보통주 전체 + 아래 규모 필터)
PATTERN_UNIVERSE = os.environ.get('PATTERN_UNIVERSE', 'ndx100').strip().lower()
NDX_URL = 'https://api.nasdaq.com/api/quote/list-type/nasdaq100'
# 공식 API 가 막혔을 때 쓰는 위키백과 구성종목 표. 누구나 고칠 수 있어서 이틀 동안 그대로 남아 있던 판만 읽는다.
NDX_WIKI_URL = ('https://en.wikipedia.org/w/api.php?action=query&prop=revisions&redirects=1'
                '&titles=List_of_NASDAQ-100_companies&rvprop=content&rvslots=main&rvlimit=1&rvdir=older'
                '&format=json&formatversion=2&rvstart=')
NDX_WIKI_SETTLE_HOURS = 48
NDX_CACHE = os.path.join(ROOT, 'data', 'universes', 'ndx100_current.csv')
NDX_CHANGES = os.path.join(ROOT, 'data', 'universes', 'ndx100_changes.csv')     # 편입·편출 기록
NDX_MIN_SYMBOLS = 90                  # 이보다 적게 오면 응답이 깨진 것으로 보고 저장해 둔 목록을 쓴다
NDX_MAX_SWAPS = 15                    # 연말 정기 개편도 10개 안팎이다. 이보다 많이 바뀐 목록은 믿지 않는다
NDX_UNDO_DAYS = 14                    # 이 기간 안의 교체를 되돌리는 위키백과 목록은 낡은 것으로 본다

# 지수·섹터 ETF 현황판 (전부 레버리지 없는 1배). 화면에 현황만 보여주고 추천 기록·적중률·비교군에는 넣지 않는다.
# 주식 규칙(스윙 +30% / 주봉 +50%)이 1배 지수 ETF에서는 거의 뜨지 않고 기준을 낮추면 무작위 진입보다 성적이
# 낮아서(docs/PATTERN_SCANNER.md, scripts/etf_swing_check.py) '추천'이 아니라 '현황'으로 둔다.
ETF_WATCHLIST = [('QQQ', '나스닥100'), ('SMH', '반도체'), ('SPY', 'S&P 500'), ('GLD', '금')]

MIN_COVERAGE = 0.9                    # 대상 종목 중 이만큼은 그날 시세가 들어와야 결과를 저장한다
MIN_PRICE = 5.0
MIN_DOLLAR_VOLUME = 30_000_000        # 시가총액을 조회할 후보를 줄이는 1차 거름망 ('nasdaq' 모드)
# 'nasdaq' 모드에서 대형주만 추천. 환경변수 MIN_MARKET_CAP 으로 조절, 0 이하면 시가총액 필터를 끈다.
MIN_MARKET_CAP = float(os.environ.get('MIN_MARKET_CAP', 10_000_000_000))
MARKET_CAP_CACHE = os.path.join(ROOT, 'data', 'universes', 'market_cap_cache.json')
MARKET_CAP_TTL_DAYS = 7               # 시가총액은 며칠 단위로만 바뀌어도 충분 -> 매일 조회하지 않음
FALLBACK_DOLLAR_VOLUME = 100_000_000  # 시가총액 조회가 대부분 실패했을 때 대신 쓰는 거래대금 기준
EXCLUDE_NAME = (r'\bWarrants?\b|\bRights?\b|\bUnits?\b|Preferred|\bNotes\b|Debentures?|'
                r'Subordinated|Beneficial Interest|Contingent Value')


# ─────────────────────────────────────────────────────────────────────────────
# 유니버스
# ─────────────────────────────────────────────────────────────────────────────
def _clean_name(name: str) -> str:
    return str(name).split(' - ')[0].strip()


def parse_nasdaq_listed(raw: str) -> pd.DataFrame:
    """nasdaqlisted.txt 원문에서 보통주만 추린다 (ETF·테스트 종목·비정상 상태·워런트·우선주·유닛 등 제외)."""
    d = pd.read_csv(io.StringIO(raw), sep='|')
    d = d[~d['Symbol'].astype(str).str.startswith('File Creation')]
    d = d[(d['Test Issue'] == 'N') & (d['ETF'] == 'N') & (d['Financial Status'] == 'N')]
    d = d[~d['Security Name'].str.contains(EXCLUDE_NAME, case=False, na=False, regex=True)]
    d = d[d['Symbol'].astype(str).str.fullmatch(r'[A-Z]{1,5}')]
    return pd.DataFrame({'ticker': d['Symbol'].astype(str),
                         'name': d['Security Name'].map(_clean_name)}).reset_index(drop=True)


def load_nasdaq_universe() -> pd.DataFrame:
    """나스닥 상장 보통주 목록. 다운로드 실패 시 마지막으로 저장한 목록을 쓴다."""
    try:
        raw = urllib.request.urlopen(UNIVERSE_URL, timeout=30).read().decode('utf-8', 'ignore')
        out = parse_nasdaq_listed(raw)
        os.makedirs(os.path.dirname(UNIVERSE_CACHE), exist_ok=True)
        out.to_csv(UNIVERSE_CACHE, index=False)
        return out
    except Exception as exc:
        if os.path.exists(UNIVERSE_CACHE):
            print(f"  [유니버스] 다운로드 실패({exc}) -> 저장된 목록 사용")
            return pd.read_csv(UNIVERSE_CACHE)
        raise


def parse_ndx100(raw: str) -> pd.DataFrame:
    """나스닥 공식 나스닥100 구성종목 응답(JSON)에서 종목 목록을 뽑는다."""
    rows = json.loads(raw)['data']['data']['rows']
    d = pd.DataFrame({'ticker': [str(r['symbol']).strip() for r in rows],
                      'name': [_clean_name(r.get('companyName', '')) for r in rows]})
    d = d[d['ticker'].str.fullmatch(r'[A-Z]{1,5}')].drop_duplicates('ticker')
    return d.reset_index(drop=True)


def parse_ndx100_wiki(raw: str) -> pd.DataFrame:
    """위키백과 API 응답(JSON)의 구성종목 표에서 종목 목록을 뽑는다."""
    text = json.loads(raw)['query']['pages'][0]['revisions'][0]['slots']['main']['content']
    rows = []
    for line in text.split('id="constituents"', 1)[1].split('\n|}', 1)[0].split('\n'):
        cells = [c.strip() for c in line.lstrip('|').split('||')]
        if line.startswith('|') and len(cells) > 1 and re.fullmatch(r'[A-Z]{1,5}', cells[0]):
            name = re.sub(r'\[\[(?:[^\]|]*\|)?([^\]]*)\]\]', r'\1', cells[1])     # [[문서|표시]] -> 표시
            rows.append({'ticker': cells[0], 'name': re.sub(r'<[^>]*>|\{\{.*?\}\}', '', name).strip()})
    return pd.DataFrame(rows, columns=['ticker', 'name']).drop_duplicates('ticker').reset_index(drop=True)


def _get_text(url: str, user_agent: str) -> str:
    req = urllib.request.Request(url, headers={'User-Agent': user_agent, 'Accept': 'application/json'})
    return urllib.request.urlopen(req, timeout=30).read().decode('utf-8', 'ignore')


def _fetch_ndx100_wiki() -> pd.DataFrame:
    settled = pd.Timestamp.now(tz='UTC') - pd.Timedelta(hours=NDX_WIKI_SETTLE_HOURS)
    return parse_ndx100_wiki(_get_text(NDX_WIKI_URL + settled.strftime('%Y-%m-%dT%H:%M:%SZ'), 'index-list-check/1.0'))


def load_ndx_changes() -> List[Dict[str, str]]:
    """나스닥100 편입(added)·편출(removed) 기록."""
    if not os.path.exists(NDX_CHANGES):
        return []
    with open(NDX_CHANGES, encoding='utf-8') as f:
        return list(csv.DictReader(f))


def ndx_members_on(date: str, tickers, changes: List[Dict[str, str]]) -> set:
    """date 당시의 구성종목. 지금 목록(tickers)에서 그 뒤에 일어난 교체를 최근 것부터 되돌린다."""
    members = set(tickers)
    for c in sorted(changes, key=lambda c: c['date'], reverse=True):
        if c['date'] <= date:
            break
        if c['action'] == 'added':
            members.discard(c['ticker'])
        else:
            members.add(c['ticker'])
    return members


def _check_ndx100(new: pd.DataFrame, stored: Optional[pd.DataFrame]) -> None:
    """종목 수나 바뀐 폭이 이상하면 ValueError."""
    if len(new) < NDX_MIN_SYMBOLS:
        raise ValueError(f"구성종목이 {len(new)}개뿐")
    if stored is not None:
        added, removed = set(new.ticker) - set(stored.ticker), set(stored.ticker) - set(new.ticker)
        if max(len(added), len(removed)) > NDX_MAX_SWAPS:
            raise ValueError(f"한 번에 {len(added)}개 편입·{len(removed)}개 편출")


def _check_ndx100_wiki(new: pd.DataFrame, stored: pd.DataFrame, listed: set, today: str) -> None:
    """위키백과는 공식 자료가 아니므로 새 종목이 실제 상장 종목인지, 최근 교체를 되돌리지 않는지 더 본다."""
    changed = set(new.ticker) ^ set(stored.ticker)
    unknown = (set(new.ticker) - set(stored.ticker)) - listed
    if unknown:
        raise ValueError(f"나스닥 상장 목록에 없는 종목 {sorted(unknown)}")
    since = str((pd.Timestamp(today) - pd.Timedelta(days=NDX_UNDO_DAYS)).date())
    undone = changed & {c['ticker'] for c in load_ndx_changes() if c['date'] >= since}
    if undone:
        raise ValueError(f"최근 교체를 되돌리는 낡은 목록 {sorted(undone)}")


def _store_ndx100(new: pd.DataFrame, stored: Optional[pd.DataFrame], today: str) -> pd.DataFrame:
    """종목이 바뀌었을 때만 목록을 저장하고 편입·편출을 기록한다. 이미 있던 종목의 이름은 그대로 둔다."""
    if stored is None:
        os.makedirs(os.path.dirname(NDX_CACHE), exist_ok=True)
        new.to_csv(NDX_CACHE, index=False)
        return new
    before, after = dict(zip(stored.ticker, stored.name)), dict(zip(new.ticker, new.name))
    if set(before) == set(after):
        return stored
    rows = [{'date': today, 'action': 'added', 'ticker': t, 'name': after[t]} for t in sorted(set(after) - set(before))]
    rows += [{'date': today, 'action': 'removed', 'ticker': t, 'name': before[t]} for t in sorted(set(before) - set(after))]
    print("  [나스닥100] 구성종목 변경: " + ', '.join(('+' if r['action'] == 'added' else '-') + r['ticker'] for r in rows))
    out = pd.DataFrame({'ticker': list(after), 'name': [before.get(t, n) for t, n in after.items()]})
    out.to_csv(NDX_CACHE, index=False)
    pd.DataFrame(load_ndx_changes() + rows).to_csv(NDX_CHANGES, index=False)
    return out


def load_ndx100(listed=(), today: Optional[str] = None) -> pd.DataFrame:
    """
    나스닥100 구성종목. 공식 API -> 위키백과 -> 마지막으로 저장한 목록 순으로 쓴다.
    listed 는 나스닥 상장 종목(위키백과 검증용), today 는 교체를 기록할 날짜.
    attrs['universe_source'] 는 'nasdaq' | 'wikipedia' | 'saved', 'saved' 면 이번에 확인하지 못했다는 뜻이다.
    """
    today = today or str(datetime.now().date())
    stored = pd.read_csv(NDX_CACHE) if os.path.exists(NDX_CACHE) else None
    try:
        new, source = parse_ndx100(_get_text(NDX_URL, 'Mozilla/5.0')), 'nasdaq'
        _check_ndx100(new, stored)
    except Exception as exc:
        if stored is None:
            raise
        print(f"  [나스닥100] 공식 목록 조회 실패({exc}) -> 위키백과 확인")
        try:
            new, source = _fetch_ndx100_wiki(), 'wikipedia'
            _check_ndx100(new, stored)
            _check_ndx100_wiki(new, stored, set(listed), today)
        except Exception as wiki_exc:
            print(f"  [나스닥100] 위키백과 목록도 쓸 수 없음({wiki_exc}) -> 저장된 목록 사용")
            new, source = stored, 'saved'
    out = _store_ndx100(new, stored, today)
    out.attrs['universe_source'] = source
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 시세
# ─────────────────────────────────────────────────────────────────────────────
def _adjusted_daily(raw: pd.DataFrame) -> pd.DataFrame:
    """
    야후 원본 일봉을 배당·분할이 반영된 일봉으로 바꾼다 (yfinance 의 auto_adjust 와 같은 값).
    Scale 은 그날 실제 거래된 가격에 곱하면 지금 눈금이 되는 배율이다. 그 뒤에 배당·분할이 없었으면 1.
    """
    dividend = raw['Adj Close'] / raw['Close']
    split = raw['Stock Splits'].where(raw['Stock Splits'] > 0, 1.0)
    later_splits = split[::-1].cumprod()[::-1] / split          # 그날보다 뒤에 일어난 분할만
    out = raw[['Open', 'High', 'Low']].mul(dividend, axis=0)
    return clean_ohlcv(out.assign(Close=raw['Adj Close'], Volume=raw['Volume'], Scale=dividend / later_splits))


def _as_of(d: pd.DataFrame, session: pd.Timestamp) -> pd.DataFrame:
    """
    그날까지의 일봉을 그날 실제 거래된 가격 눈금으로 돌려준다.
    다음 날 장중에 스캔하면 그날 생긴 배당·분할이 지난 가격에 이미 섞여 있다. 그대로 기록하면 채점할 때 또 반영된다.
    """
    d = d.loc[:session].copy()
    if not d.empty:
        d[['Open', 'High', 'Low', 'Close', 'Scale']] /= d['Scale'].iloc[-1]
    return d


def download_daily(tickers: List[str], period: Optional[str] = None, batch: int = 150,
                   cache_path: Optional[str] = None, verbose: bool = True,
                   deadline: Optional[float] = None, start: Optional[str] = None) -> Dict[str, pd.DataFrame]:
    """
    yfinance 일봉을 묶음으로 받는다. 기간은 period('3mo' 등)나 start(시작일) 중 하나로 정한다.
    cache_path 를 주면 중간 결과를 저장해 이어받을 수 있다(개발용).
    deadline(time.time 기준)을 넘기면 받은 데까지만 돌려준다.
    """
    import yfinance as yf

    out: Dict[str, pd.DataFrame] = {}
    if cache_path and os.path.exists(cache_path):
        with open(cache_path, 'rb') as f:
            cached = pickle.load(f)
        out = {t: cached[t] for t in tickers if t in cached and not cached[t].empty}
    todo = [t for t in tickers if t not in out]
    for k in range(0, len(todo), batch):
        if deadline and time.time() > deadline:
            break
        chunk = todo[k:k + batch]
        df = None
        for attempt in range(3):
            try:
                df = yf.download(chunk, period=period, start=start, auto_adjust=False, actions=True,
                                 progress=False, threads=True, group_by='ticker')
                break
            except Exception:
                time.sleep(5 * (attempt + 1))
        for t in chunk:
            try:
                d = _adjusted_daily(df[t] if isinstance(df.columns, pd.MultiIndex) else df)
            except Exception:
                d = pd.DataFrame()
            out[t] = d
        if cache_path:
            pickle.dump(out, open(cache_path, 'wb'))
        if verbose:
            print(f"    {min(k + batch, len(todo))}/{len(todo)}", flush=True)
        time.sleep(1)
    return out


def _median_dollar_volume(d: pd.DataFrame) -> float:
    tail = d.tail(60)
    return float((tail['Close'] * tail['Volume']).median())


def liquid_tickers(short: Dict[str, pd.DataFrame], min_dollar: float = MIN_DOLLAR_VOLUME) -> List[str]:
    keep = []
    for t, d in short.items():
        if d is None or len(d) < 40:
            continue
        if float(d['Close'].iloc[-1]) >= MIN_PRICE and _median_dollar_volume(d) >= min_dollar:
            keep.append(t)
    return keep


def fetch_market_caps(tickers: List[str], workers: int = 8) -> Dict[str, Optional[float]]:
    """yfinance 에서 시가총액(USD)을 가져온다. 실패하면 None."""
    import yfinance as yf
    from concurrent.futures import ThreadPoolExecutor

    def one(t):
        try:
            v = getattr(yf.Ticker(t).fast_info, 'market_cap', None)
            return t, (float(v) if v else None)
        except Exception:
            return t, None

    with ThreadPoolExecutor(max_workers=workers) as ex:
        return dict(ex.map(one, sorted(set(tickers))))


def load_market_caps(tickers: List[str], fetch=fetch_market_caps,
                     today: Optional[pd.Timestamp] = None) -> Dict[str, float]:
    """
    시가총액을 캐시(MARKET_CAP_CACHE)와 함께 돌려준다. 캐시가 MARKET_CAP_TTL_DAYS 일 안이면 다시 조회하지 않고,
    조회에 실패한 종목은 오래된 값이라도 쓴다. 값을 끝내 못 구한 종목은 결과에 없다.
    """
    today = pd.Timestamp(today if today is not None else datetime.now().date())
    cache = _load_json(MARKET_CAP_CACHE, {}, rebuildable=True)
    caps: Dict[str, float] = {}
    todo: List[str] = []
    for t in tickers:
        c = cache.get(t)
        if c and (today - pd.Timestamp(c['date'])).days <= MARKET_CAP_TTL_DAYS:
            caps[t] = float(c['cap'])
        else:
            todo.append(t)
    got = fetch(todo) if todo else {}
    for t in todo:
        v = got.get(t)
        if v:
            caps[t] = float(v)
            cache[t] = {'cap': float(v), 'date': str(today.date())}
        elif t in cache:
            caps[t] = float(cache[t]['cap'])      # 조회 실패 -> 마지막으로 안 값
    if todo:
        keep = set(tickers)
        _save_json(MARKET_CAP_CACHE, {t: c for t, c in cache.items() if t in keep})
    return caps


def large_cap_tickers(liquid: List[str], short: Dict[str, pd.DataFrame],
                      fetch=fetch_market_caps) -> Dict[str, Any]:
    """
    유동성 필터를 통과한 종목 중 시가총액 MIN_MARKET_CAP 이상만 남긴다.
    시가총액 조회가 절반 넘게 실패하면(네트워크 문제 등) 거래대금 FALLBACK_DOLLAR_VOLUME 이상으로 대신 거른다.
    돌려주는 값: {'tickers': [...], 'mode': 'market_cap' | 'off' | 'fallback'}
    """
    if MIN_MARKET_CAP <= 0:
        return {'tickers': list(liquid), 'mode': 'off'}
    caps = load_market_caps(liquid, fetch=fetch)
    if liquid and len(caps) < len(liquid) * 0.5:
        keep = [t for t in liquid if _median_dollar_volume(short[t]) >= FALLBACK_DOLLAR_VOLUME]
        return {'tickers': keep, 'mode': 'fallback'}
    return {'tickers': [t for t in liquid if caps.get(t, 0) >= MIN_MARKET_CAP], 'mode': 'market_cap'}


# ─────────────────────────────────────────────────────────────────────────────
# 스캔
# ─────────────────────────────────────────────────────────────────────────────
def scan_universe(full: Dict[str, pd.DataFrame], names: Dict[str, str]) -> Dict[str, List[Dict[str, Any]]]:
    setups, watch = [], []
    for t, df in full.items():
        if df is None or len(df) < 260:
            continue
        ind = None
        for tf in ('1d', '1w'):
            d = df if tf == '1d' else to_weekly(df)
            try:
                res = find_live_setup(d, tf)
            except Exception:
                continue
            if res.get('status') == 'zone':
                if ind is None:
                    try:
                        ind = calculate_all_indicators(df.tail(400))
                    except Exception:
                        ind = df
                lv = res['levels']
                setups.append({
                    'id': f"{t}|{tf}|{res['L_date']}|{res['H_date']}",
                    'ticker': t, 'name': names.get(t, t), 'tf': tf,
                    'tf_label': TIMEFRAMES[tf]['label'],
                    'price': round(res['price'], 4),
                    'L': res['L'], 'H': res['H'],
                    'L_date': res['L_date'], 'H_date': res['H_date'],
                    'entry_date': res['entry_date'],
                    'retrace': round(res['retrace'], 3),
                    'swing_pct': round(res['swing_pct'] * 100, 1),
                    'buy_high': round(lv['entry1'], 4), 'buy_low': round(lv['entry2'], 4),
                    'stop': round(lv['stop'], 4), 't1': round(lv['t1'], 4),
                    't2': round(lv['t2'], 4), 't3': round(lv['t3'], 4), 't4': round(lv['t4'], 4),
                    'stop_pct': round((lv['stop'] / res['price'] - 1) * 100, 1),
                    'position': ('구간 위' if res['price'] > lv['entry1'] else
                                 ('구간 안' if res['price'] >= lv['entry2'] else '구간 아래')),
                    't1_pct': round((lv['t1'] / res['price'] - 1) * 100, 1),
                    'signals': supporting_signals(ind),
                    'base_rate': TIMEFRAMES[tf]['base_rate'],
                })
            elif res.get('status') == 'watch':
                watch.append({
                    'ticker': t, 'name': names.get(t, t), 'tf': tf,
                    'tf_label': TIMEFRAMES[tf]['label'],
                    'price': round(res['price'], 4),
                    'buy_high': round(res['levels']['entry1'], 4),
                    'distance_pct': round(res['distance_to_zone'] * 100, 1),
                })
    # 일봉 먼저(실제 추천 성적이 주봉보다 낫다), 같은 시간봉 안에서는 최근에 구간에 들어온 순
    setups.sort(key=lambda s: (s['tf'] != '1d', -pd.Timestamp(s['entry_date']).value))
    watch.sort(key=lambda w: (w['tf'] != '1d', w['distance_pct']))
    return {'setups': setups, 'watch': watch}


def etf_board(etf_full: Dict[str, pd.DataFrame]) -> List[Dict[str, Any]]:
    """
    지수·ETF 현황: 현재가, 전일 대비, 52주 고점 대비. 주식과 같은 규칙에 해당하면(구간 안 / 구간 근접)
    매수 구간·손절·1차 목표도 붙인다. 시세가 모자란 ETF는 건너뛴다.
    """
    out = []
    for t, label in ETF_WATCHLIST:
        d = etf_full.get(t)
        if d is None or len(d) < 60:
            continue
        price = float(d['Close'].iloc[-1])
        row = {'ticker': t, 'name': label, 'price': round(price, 2),
               'chg_pct': round((price / float(d['Close'].iloc[-2]) - 1) * 100, 2),
               'from_high_pct': round((price / float(d['High'].tail(252).max()) - 1) * 100, 1),
               'status': None}
        found = {}
        for tf in ('1d', '1w'):
            try:
                res = find_live_setup(d if tf == '1d' else to_weekly(d), tf)
            except Exception:
                continue
            if res.get('status') in ('zone', 'watch'):
                found.setdefault(res['status'], (tf, res))
        pick = found.get('zone') or found.get('watch')
        if pick:
            tf, res = pick
            lv = res['levels']
            row.update(status=res['status'], tf_label=TIMEFRAMES[tf]['label'], retrace=round(res['retrace'], 3),
                       buy_high=round(lv['entry1'], 2), buy_low=round(lv['entry2'], 2),
                       stop=round(lv['stop'], 2), t1=round(lv['t1'], 2))
        out.append(row)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 실적 발표일
# ─────────────────────────────────────────────────────────────────────────────
def fetch_earnings_dates(tickers: List[str], workers: int = 8) -> Dict[str, Optional[str]]:
    """yfinance 캘린더에서 다음 실적 발표 예정일을 가져온다. 실패하면 None."""
    import yfinance as yf
    from concurrent.futures import ThreadPoolExecutor

    today = pd.Timestamp(datetime.now().date())

    def one(t):
        try:
            cal = yf.Ticker(t).calendar
            dates = cal.get('Earnings Date') if isinstance(cal, dict) else None
            if not dates:
                return t, None
            ds = sorted(pd.Timestamp(d) for d in dates)
            upcoming = [d for d in ds if d >= today - pd.Timedelta(days=3)]
            # 예정일이 없으면 지난 발표일이 돌아오는 경우가 있다 -> 비워 둔다 (과거 날짜를 '다음'으로 표시하지 않음)
            return t, (str(upcoming[0].date()) if upcoming else None)
        except Exception:
            return t, None

    with ThreadPoolExecutor(max_workers=workers) as ex:
        return dict(ex.map(one, sorted(set(tickers))))


def attach_earnings(setups: List[Dict[str, Any]], rec_date: str, fetch=fetch_earnings_dates) -> None:
    """각 추천에 다음 실적 발표일과 추천일로부터 남은 날(달력일)을 붙인다."""
    if not setups:
        return
    dates = fetch([s['ticker'] for s in setups])
    base = pd.Timestamp(rec_date)
    for s in setups:
        d = dates.get(s['ticker'])
        s['earnings_date'] = d
        s['earnings_days'] = int((pd.Timestamp(d) - base).days) if d else None
        s['earnings_soon'] = bool(d is not None and 0 <= s['earnings_days'] <= EARNINGS_WARN_DAYS)


# ─────────────────────────────────────────────────────────────────────────────
# 기록·채점
# ─────────────────────────────────────────────────────────────────────────────
def _load_json(path: str, default, rebuildable: bool = False):
    """
    JSON 파일을 읽는다. 파일이 없으면 default.
    있는데 읽을 수 없으면 멈춘다. 빈 기록으로 보고 이어 쓰면 쌓아 둔 추천 기록이 통째로 사라지기 때문이다.
    다음 스캔이 다시 만들 수 있는 파일(rebuildable)만 default 로 대신한다.
    """
    if not os.path.exists(path):
        return default
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except ValueError as exc:
        if rebuildable:
            return default
        raise RuntimeError(f'{os.path.basename(path)} 파일이 깨져 있어 멈췄습니다. '
                           f'깃 기록에서 되돌린 뒤 다시 실행하세요. ({exc})') from exc


def _save_json(path: str, obj) -> None:
    """임시 파일에 다 쓴 뒤 바꿔 넣는다. 쓰다가 끊겨도 원래 파일이 반쪽으로 남지 않는다."""
    temporary = f'{path}.tmp'
    with open(temporary, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, default=float)
    os.replace(temporary, path)


def append_history(setups: List[Dict[str, Any]], rec_date: str) -> List[str]:
    """처음 나타난 추천만 기록한다. 추천 당시 값은 이후 바꾸지 않는다. 새로 기록한 ID 목록을 돌려준다."""
    hist = _load_json(HISTORY_FILE, [])
    seen = {h['id'] for h in hist}
    added: List[str] = []
    for s in setups:
        if s['id'] in seen:
            continue
        rec = {k: s[k] for k in ('id', 'ticker', 'name', 'tf', 'price', 'L', 'H', 'L_date', 'H_date',
                                 'entry_date', 'buy_high', 'buy_low', 'stop', 't1', 'signals')}
        rec['earnings_date'] = s.get('earnings_date')   # 나중에 '실적 직전 추천'의 성적을 따로 보기 위해
        rec['rec_date'] = rec_date
        hist.append(rec)
        seen.add(s['id'])
        added.append(s['id'])
    _save_json(HISTORY_FILE, hist)
    return added


def _evaluate_records(records: List[Dict[str, Any]], full: Dict[str, pd.DataFrame],
                      bench: Optional[pd.Series], fetch_missing: bool) -> None:
    pending = [r for r in records if not (r.get('eval') or {}).get('finished')]
    need = sorted({r['ticker'] for r in pending
                   if full.get(r['ticker']) is None or full[r['ticker']].empty})
    extra = download_daily(need, '4y', verbose=False) if need and fetch_missing else {}
    last_session = bench.index[-1] if bench is not None and not bench.empty else None
    for record in pending:
        old = record.get('eval') or {}
        df = full.get(record['ticker'])
        if df is None or df.empty:
            df = extra.get(record['ticker'])
        if df is None or df.empty:
            continue
        if last_session is not None:
            df = df.loc[:last_session]
        if old.get('last_date') and (df.empty or df.index[-1] < pd.Timestamp(old['last_date'])):
            continue
        try:
            result = evaluate_recommendation(record, df, bench)
        except Exception as exc:
            result = {'result': f'채점 오류: {exc}'}
        if old.get('last_date') and (not result.get('last_date') or result['days'] < old.get('days', 0)):
            continue
        record['eval'] = result


def evaluate_history(full: Dict[str, pd.DataFrame], bench: Optional[pd.Series],
                     fetch_missing: bool = True) -> List[Dict[str, Any]]:
    hist = _load_json(HISTORY_FILE, [])
    if not hist:
        return hist
    _evaluate_records(hist, full, bench, fetch_missing)
    _save_json(HISTORY_FILE, hist)
    return hist


def _stable_seed(text: str) -> int:
    return int(hashlib.md5(text.encode('utf-8')).hexdigest()[:8], 16)


def _recent_vol(df: pd.DataFrame, asof: pd.Timestamp, days: int = 60) -> Optional[float]:
    """추천일까지 최근 N거래일 일간 수익률 표준편차 (그 시점 정보만 사용)."""
    c = df['Close'].loc[:asof].tail(days + 1)
    if len(c) < days // 2:
        return None
    v = float(c.pct_change().dropna().std())
    return v if v > 0 else None


def ensure_placebos(hist: List[Dict[str, Any]], full: Dict[str, pd.DataFrame],
                    pool: List[str]) -> List[Dict[str, Any]]:
    """
    무작위 비교군(위약): 진짜 추천 1건마다 같은 날 무작위 종목 PLACEBO_PER_REC 개에
    '같은 모양의 가격표'를 붙인다. 가격표는 진짜 추천의 스윙 저점·고점을 그 종목의 추천일 종가에 맞춰
    비율 그대로 옮긴 것(매수 구간·손절·목표까지의 거리 % 가 동일).

    - 추천일 시세와 그날 스캔 대상만 사용한다.
    - 무작위 선택은 추천 ID 로 시드를 고정 -> 다시 돌려도 같은 종목. 결과를 보고 고를 수 없다.
    - 같은 날·같은 시장 조건끼리 비교한다.
    - 변동성이 비슷한 종목(PLACEBO_VOL_BAND)에서만 뽑는다. 변동성이 낮은 종목에 같은 % 손절·목표를 붙이면
      어느 쪽에도 잘 닿지 않아 비교가 기울기 때문이다.
    """
    pl = _load_json(PLACEBO_FILE, [])
    have = defaultdict(list)
    for p in pl:
        have[p['rec_id']].append(p)
    pool = sorted(set(pool))
    for h in hist:
        existing = have[h['id']]
        used = {p['ticker'] for p in existing}
        need = PLACEBO_PER_REC - len(used)
        if need <= 0:
            continue
        rng = np.random.default_rng(_stable_seed(h['id']))
        rec_date = pd.Timestamp(h['rec_date'])
        own = full.get(h['ticker'])
        if own is None or rec_date not in own.index:
            continue
        own_vol = _recent_vol(own, rec_date)
        if own_vol is None:
            continue
        cands = [t for t in pool if t != h['ticker'] and t not in used]
        order = rng.permutation(len(cands))
        ids = {p['id'] for p in existing}
        k = 0
        for j in order:
            if need <= 0:
                break
            t = cands[j]
            df = full.get(t)
            if df is None or rec_date not in df.index:
                continue
            v = _recent_vol(df, rec_date)
            if v is None or not (PLACEBO_VOL_BAND[0] * own_vol <= v <= PLACEBO_VOL_BAND[1] * own_vol):
                continue
            p = float(df.loc[rec_date, 'Close'])
            f = p / float(h['price'])
            while f"{h['id']}#p{k}" in ids:
                k += 1
            pl.append({'id': f"{h['id']}#p{k}", 'rec_id': h['id'], 'ticker': t, 'tf': h['tf'],
                       'rec_date': h['rec_date'], 'price': p,
                       'L': float(h['L']) * f, 'H': float(h['H']) * f})
            k += 1
            need -= 1
    _save_json(PLACEBO_FILE, pl)
    return pl


def evaluate_placebos(full: Dict[str, pd.DataFrame], bench: Optional[pd.Series],
                      fetch_missing: bool = True) -> List[Dict[str, Any]]:
    pl = _load_json(PLACEBO_FILE, [])
    _evaluate_records(pl, full, bench, fetch_missing)
    _save_json(PLACEBO_FILE, pl)
    return pl


def update_paper_file(hist: List[Dict[str, Any]], full: Dict[str, pd.DataFrame], bench: pd.DataFrame) -> int:
    """파는 방법 모의 비교 기록을 갱신한다. 파일이 깨져 있으면 덮어쓰지 않고 예외를 낸다."""
    records = _load_json(PAPER_FILE, [])
    known = {r['id'] for r in records}
    active = {r['ticker'] for r in records if (r.get('eval') or {}).get('status') not in ('done', 'skipped')}
    active |= {h['ticker'] for h in hist if h['rec_date'] >= PAPER_START and h['id'] not in known}
    missing = sorted(t for t in active if full.get(t) is None or full[t].empty)
    extra = download_daily(missing, '4y', verbose=False) if missing else {}
    quotes = {**full, **{t: d.loc[:bench.index[-1]] for t, d in extra.items() if not d.empty}}
    records = update_paper(records, hist, quotes, bench)
    _save_json(PAPER_FILE, records)
    return len(records)


def _hit_stats(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    res = [(i.get('eval') or {}).get('result', '진행 중') for i in items]
    hit, stop = res.count('적중'), res.count('손절')
    dec = hit + stop
    return {'decided': dec, 'hit': hit, 'stop': stop,
            'hit_rate': round(hit / dec * 100, 1) if dec else None}


def _one_per_signal(hist: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """일봉과 주봉이 같은 스윙을 가리켜 종목·날짜·손절·목표가 모두 같은 추천은 합칠 때 한 번만 센다 (일봉을 남긴다)."""
    kept = {}
    for h in sorted(hist, key=lambda h: h['tf'] != '1d'):
        same = (h['ticker'], h['rec_date'], round(h['L'], 4), round(h['H'], 4)) if 'L' in h else id(h)
        kept.setdefault(same, h)
    chosen = {id(h) for h in kept.values()}
    return [h for h in hist if id(h) in chosen]


def _matched_baseline(hist: List[Dict[str, Any]], controls_by_rec) -> Dict[str, Any]:
    """추천 1건과 비교군 3건이 모두 1차 목표 또는 손절로 판정된 것끼리 비교한다."""
    recs, controls = [], []
    for h in hist:
        own = list(controls_by_rec.get(h.get('id'), {}).values())
        if (_hit_stats([h])['decided'] and len(own) == PLACEBO_PER_REC
                and _hit_stats(own)['decided'] == PLACEBO_PER_REC):
            recs.append(h)
            controls.extend(own)
    return {**_hit_stats(controls), 'recommendations': len(recs),
            'recommendation_hit_rate': _hit_stats(recs)['hit_rate']}


def history_summary(hist: Optional[List[Dict[str, Any]]] = None,
                    placebo: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """
    추천 성적 요약. 적중률 = 결과가 난 추천 중 1차 목표에 손절보다 먼저 닿은 비율.
    합계는 일봉·주봉이 똑같이 낸 추천을 한 번만 세고, by_tf 는 일봉·주봉을 따로 센다.
    records 는 기록 파일의 전체 건수(다음 스캔이 기록이 줄지 않았는지 확인하는 기준).
    hist 를 직접 넘기면 비교군도 넘긴 것만 쓴다(파일을 읽지 않음).
    """
    from_file = hist is None
    every = hist if hist is not None else _load_json(HISTORY_FILE, [])
    if placebo is None:
        placebo = _load_json(PLACEBO_FILE, []) if from_file else []
    controls_by_rec = defaultdict(dict)
    for p in placebo:
        controls_by_rec[p['rec_id']].setdefault(p['ticker'], p)
    hist = _one_per_signal(every)
    rows = []
    for h in hist:
        e = h.get('eval') or {}
        rows.append({'tf': h['tf'], 'result': e.get('result', '진행 중'), 'ret': e.get('ret'),
                     'bench': e.get('bench_ret'), 'finished': e.get('finished', False)})
    df = pd.DataFrame(rows)
    out = {'total': len(df), 'records': len(every)}
    if df.empty:
        return {**out, 'hit': 0, 'stop': 0, 'open': 0, 'hit_rate': None}
    decided = df[df.result.isin(['적중', '손절'])]
    out.update({
        'hit': int((df.result == '적중').sum()),
        'stop': int((df.result == '손절').sum()),
        'open': int((~df.result.isin(['적중', '손절'])).sum()),
        'hit_rate': round(float((decided.result == '적중').mean() * 100), 1) if len(decided) else None,
        'decided': int(len(decided)),
    })
    fin = df[df.finished & df.ret.notna()]
    if len(fin):
        out['avg_ret'] = round(float(fin.ret.mean() * 100), 2)
        fb = fin[fin.bench.notna()]
        if len(fb):
            out['avg_excess'] = round(float((fb.ret - fb.bench).mean() * 100), 2)
        out['finished'] = int(len(fin))
    out['by_tf'] = {}
    for tf in sorted({h['tf'] for h in every}):
        group = [h for h in every if h['tf'] == tf]
        stats = _hit_stats(group)
        out['by_tf'][tf] = {'total': len(group), 'decided': stats['decided'], 'hit_rate': stats['hit_rate'],
                            'matched': _matched_baseline(group, controls_by_rec)}

    # 무작위 비교군 (같은 날짜들의 위약)
    if placebo:
        out['baseline'] = {'total': len(placebo), **_hit_stats(placebo)}
    out['baseline_matched'] = _matched_baseline(hist, controls_by_rec)
    return out


def universe_subset(hist: List[Dict[str, Any]], placebo: List[Dict[str, Any]],
                    tickers, changes: List[Dict[str, str]] = ()) -> Any:
    """
    추천 대상(tickers)에 속한 종목의 추천 기록과, 그 추천에 딸린 비교군만 남긴다.
    changes(편입·편출 기록)를 주면 추천한 날의 구성종목을 기준으로 고른다. 지금 명단으로만 고르면
    지수에서 빠진 종목의 옛 추천이 성적에서 함께 사라진다.
    """
    members = {d: ndx_members_on(d, tickers, changes) for d in {h['rec_date'] for h in hist}}
    sub = [h for h in hist if h['ticker'] in members[h['rec_date']]]
    ids = {h['id'] for h in sub}
    return sub, [p for p in placebo if p['rec_id'] in ids]


# ─────────────────────────────────────────────────────────────────────────────
# 전체 실행
# ─────────────────────────────────────────────────────────────────────────────
def _select_wide_nasdaq(uni: pd.DataFrame, cache_dir: Optional[str], verbose: bool) -> Dict[str, Any]:
    """'nasdaq' 모드: 상장 보통주 전체에서 유동성 → 시가총액 순으로 거른다."""
    c_short = os.path.join(cache_dir, 'nasdaq_3mo.pkl') if cache_dir else None
    short = download_daily(list(uni.ticker), '3mo', cache_path=c_short, verbose=verbose)
    liquid = liquid_tickers(short)
    big = large_cap_tickers(liquid, short)
    tickers, mode = big['tickers'], big['mode']
    if verbose:
        if mode == 'market_cap':
            print(f"  [2/4] 유동성 필터 통과 {len(liquid):,}개 -> 시가총액 ${MIN_MARKET_CAP / 1e9:.0f}B+ 대형주 {len(tickers):,}개")
        elif mode == 'fallback':
            print(f"  [2/4] ⚠️ 시가총액 조회 실패 -> 거래대금 ${FALLBACK_DOLLAR_VOLUME / 1e6:.0f}M+ 로 대체: {len(tickers):,}개")
        else:
            print(f"  [2/4] 유동성 필터(주가 ${MIN_PRICE:.0f}+, 거래대금 ${MIN_DOLLAR_VOLUME / 1e6:.0f}M+) 통과 {len(tickers):,}개")
    return {'tickers': tickers, 'mode': mode}


def data_staleness(rec_date: str, session_fn=None) -> Dict[str, Any]:
    """스캔 기준일이 야후가 말하는 마지막 거래일보다 앞서 있으면 stale. 거래일을 모르면 stale 아님."""
    session = (session_fn or last_session_date)()
    if session is None:
        return {'latest_session': None, 'stale': False}
    return {'latest_session': str(session.date()), 'stale': bool(pd.Timestamp(rec_date) < session)}


def notify_pattern_scan_results(result: Dict[str, Any], verbose: bool = True) -> None:
    new_ids = set(result['new_ids'])
    if not new_ids:
        return
    try:
        from .notifier import notify_new_setups
        sent = notify_new_setups(
            [s for s in result['setups'] if s['id'] in new_ids], result['date'], result['scanned'],
            universe='나스닥100' if result['universe_name'] == 'ndx100' else '나스닥',
        )
        if verbose:
            print(f"  [알림] 새 추천 {len(new_ids)}건 -> {', '.join(sent) if sent else '설정된 채널 없음'}")
    except Exception as exc:
        if verbose:
            print(f"  [알림] 실패: {type(exc).__name__}")


def run_pattern_scan(cache_dir: Optional[str] = None, verbose: bool = True,
                     expected_session: Optional[pd.Timestamp] = None, notify: bool = True) -> Dict[str, Any]:
    """
    매일 스캔 진입점. cache_dir 를 주면 다운로드를 캐시해 이어받는다(개발·로컬 테스트용).
    """
    t0 = time.time()
    session = (latest_completed_market_session() if expected_session is None
               else pd.Timestamp(expected_session).normalize())
    rec_date = str(session.date())
    uni = load_nasdaq_universe()          # 종목 이름 표시용 + 'nasdaq' 모드의 후보
    names = dict(zip(uni.ticker, uni.name))
    ndx_mode = PATTERN_UNIVERSE != 'nasdaq'
    universe_source = 'nasdaq'
    if ndx_mode:
        ndx = load_ndx100(listed=uni.ticker, today=rec_date)
        names = {**dict(zip(ndx.ticker, ndx.name)), **names}
        liquid, cap_mode, n_universe = list(ndx.ticker), 'ndx100', len(ndx)
        universe_source = ndx.attrs.get('universe_source', 'nasdaq')
        if verbose:
            print(f"  [1/4] 나스닥100 구성종목 {len(liquid)}개 (출처 {universe_source}, 유동성·시총 필터 없음)")
    else:
        if verbose:
            print(f"  [1/4] 나스닥 보통주 {len(uni):,}개")
        picked = _select_wide_nasdaq(uni, cache_dir, verbose)
        liquid, cap_mode, n_universe = picked['tickers'], picked['mode'], len(uni)

    c_full = os.path.join(cache_dir, 'nasdaq_daily.pkl') if cache_dir else None
    etf_tickers = [t for t, _ in ETF_WATCHLIST]
    extra = [t for t in etf_tickers + [BENCHMARK] if t not in liquid]       # QQQ 는 벤치마크이자 ETF
    quotes = download_daily(liquid + list(dict.fromkeys(extra)), start=HISTORY_START, cache_path=c_full,
                            verbose=verbose)
    bench_df = quotes.get(BENCHMARK)
    if bench_df is None or bench_df.empty:
        raise RuntimeError(f'{BENCHMARK} 일봉이 없어 스캔 기준일을 확인할 수 없습니다.')
    if session not in bench_df.index:
        raise RuntimeError(f'{BENCHMARK}의 {session.date()} 일봉이 아직 반영되지 않았습니다.')
    bench_df = bench_df.loc[:session]
    bench = bench_df['Close']
    previous = _load_json(SETUPS_FILE, {}, rebuildable=True) or {}
    if rec_date < previous.get('date', rec_date):
        raise RuntimeError(f'시세 기준일 {rec_date}이 이전 스캔 기준일 {previous["date"]}보다 오래되었습니다.')
    full = {t: _as_of(quotes[t], session) for t in liquid if t in quotes and t not in etf_tickers + [BENCHMARK]}
    arrived = sum(session in df.index for df in full.values())
    if arrived < len(liquid) * MIN_COVERAGE:
        raise RuntimeError(f'{rec_date} 시세가 대상 {len(liquid)}종목 중 {arrived}종목만 들어와 저장하지 않았습니다.')
    current = {t: df for t, df in full.items() if session in df.index and len(df) >= 260}
    if not current:
        raise RuntimeError(f'{rec_date} 기준으로 분석할 수 있는 종목 시세가 없습니다.')
    etf_full = {t: _as_of(quotes[t], session) for t in etf_tickers if t in quotes and session in quotes[t].index}
    board = etf_board(etf_full)
    if verbose:
        print(f"  [ETF] 현황판 {len(board)}종 (구간 {sum(e['status'] == 'zone' for e in board)}, "
              f"근접 {sum(e['status'] == 'watch' for e in board)})")

    res = scan_universe(current, names)
    try:
        attach_earnings(res['setups'], rec_date)
    except Exception as exc:
        if verbose:
            print(f"  [실적일] 조회 실패: {exc}")
    if verbose:
        print(f"  [3/4] 매수 구간 {len(res['setups'])}개, 구간 근접 {len(res['watch'])}개 (기준일 {rec_date})")

    new_ids = append_history(res['setups'], rec_date)
    added = len(new_ids)
    hist = evaluate_history(full, bench)
    ensure_placebos([h for h in hist if h['rec_date'] == rec_date], current, list(current))
    placebo = evaluate_placebos(full, bench)
    try:
        n_paper = update_paper_file(hist, full, bench_df)
        if verbose:
            print(f"  [모의] 파는 방법 비교 {n_paper}건")
    except Exception as exc:          # 모의 기록 문제로 본 스캔을 멈추지 않는다
        print(f"  [모의] 파는 방법 비교 갱신 실패: {exc}")
    summary = history_summary(hist, placebo)
    if ndx_mode:
        # 추천 대상이 소형주 포함 -> 시총 $10B+ -> 나스닥100 으로 바뀌어 옛 기록이 섞여 있다.
        # 추천한 날 나스닥100 이던 종목만의 성적을 따로 내서 화면에서 먼저 보여준다.
        summary['current'] = history_summary(*universe_subset(hist, placebo, liquid, load_ndx_changes()))
    if verbose:
        print(f"  [4/4] 새 추천 기록 {added}개, 누적 {summary['total']}개 채점 완료")

    payload = {
        'date': rec_date,
        'latest_session': rec_date, 'stale': False,
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'universe': int(n_universe), 'universe_name': 'ndx100' if ndx_mode else 'nasdaq',
        'universe_source': universe_source,
        # 명단을 마지막으로 확인한 날. 이번에 확인하지 못했으면 지난 기록을 이어 간다.
        'universe_checked': (rec_date if universe_source != 'saved' else
                             previous.get('universe_checked') or
                             max((c['date'] for c in load_ndx_changes()), default=None)),
        'liquid': int(len(liquid)), 'scanned': len(current), 'etf': board,
        'min_market_cap': MIN_MARKET_CAP if cap_mode == 'market_cap' else None,
        'setups': res['setups'], 'watch': res['watch'][:30],
        'summary': summary,
        'elapsed_sec': round(time.time() - t0, 1),
    }
    _save_json(SETUPS_FILE, payload)
    result = {**payload, 'new_ids': new_ids}
    if notify:
        notify_pattern_scan_results(result, verbose)
    return result
