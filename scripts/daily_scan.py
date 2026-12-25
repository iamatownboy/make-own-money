"""
scripts/daily_scan.py
매일 미국 장 마감 후 자동 실행되는 일일 퀀트 스캔 및 성과 학습 자동화 스크립트
"""

import argparse
import json
import os
import sys
import traceback
from datetime import datetime

# 프로젝트 루트 경로 추가
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from quant_core.screener import RECOMMENDATION_CACHE_FILE, run_full_market_scan
from quant_core.tracker import HISTORY_FILE as SCORE_HISTORY_FILE, evaluate_and_learn_from_history
from quant_core.pattern_scanner import (HISTORY_FILE as PATTERN_HISTORY_FILE, PAPER_FILE, PLACEBO_FILE, SETUPS_FILE,
                                        notify_pattern_scan_results, run_pattern_scan)
from quant_core.data_loader import latest_completed_market_session, wait_for_latest_daily_bars

# 야후 일봉 확인 최대 대기 시간(분). 0이면 한 번만 확인한다.
FRESH_BAR_MAX_WAIT_MIN = float(os.environ.get('FRESH_BAR_MAX_WAIT_MIN', 90))


def _read_json(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def check_records_intact():
    """
    지난 스캔이 적어 둔 건수보다 추천 기록이 적으면 멈춘다.
    파일이 지워지거나 잘리거나 옛 버전으로 덮인 채 이어 쓰면 사라진 기록을 되찾기 어렵다.
    """
    summary = (_read_json(SETUPS_FILE) or {}).get('summary') or {}
    expected = ((PATTERN_HISTORY_FILE, summary.get('records', summary.get('total'))),
                (PLACEBO_FILE, (summary.get('baseline') or {}).get('total')),
                (SCORE_HISTORY_FILE, (_read_json(RECOMMENDATION_CACHE_FILE) or {}).get('history_total')))
    for path, count in expected:
        found = len(_read_json(path) or [])
        if found < (count or 0):
            raise RuntimeError(f'{os.path.basename(path)} 기록이 지난 스캔 때 {count}건이었는데 지금 {found}건입니다. '
                               '깃 기록에서 되돌린 뒤 다시 실행하세요.')


def wait_for_fresh_bars(session):
    """두 스캔에서 쓸 거래일 종가가 충분히 올라올 때까지 기다린다."""
    print(f"🕐 {session.date()} 정규장 일봉 확인 (최대 {FRESH_BAR_MAX_WAIT_MIN:g}분 대기)")
    if not wait_for_latest_daily_bars(max_wait_sec=max(0, FRESH_BAR_MAX_WAIT_MIN * 60),
                                      session_fn=lambda: session):
        raise RuntimeError(f'{session.date()} 정규장 종가가 아직 반영되지 않았습니다.')
    print("  ✅ 최신 거래일 일봉 확인")


def run_pattern_part(session):
    """메인: 나스닥 전 종목 패턴 구간 스캔 + 추천 기록 채점"""
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 📐 [메인] 나스닥 패턴 구간 스캔 시작")
    r = run_pattern_scan(expected_session=session, notify=False)
    s = r.get('summary', {})
    print(f"  ✅ 매수 구간 {len(r['setups'])}건 · 근접 {len(r['watch'])}건 · 소요 {r['elapsed_sec']}초")
    for x in r['setups'][:15]:
        print(f"    [{x['tf_label']}] {x['ticker']:<6} ${x['price']:.2f}  구간 ${x['buy_low']:.2f}~{x['buy_high']:.2f}"
              f"  손절 ${x['stop']:.2f}  1차 ${x['t1']:.2f}")
    if s.get('decided'):
        print(f"  📊 누적 {s['total']}건 · 결과 {s['decided']}건 중 1차 목표 먼저 {s['hit_rate']}%")
    return r


def session_already_saved(session):
    """예약 실행에서 이미 저장한 거래일을 다시 스캔하지 않는다."""
    session_date = session.date().isoformat()
    for path, date_key in ((SETUPS_FILE, 'date'), (RECOMMENDATION_CACHE_FILE, 'market_date')):
        snapshot = _read_json(path)
        if not isinstance(snapshot, dict) or snapshot.get(date_key) != session_date or snapshot.get('stale'):
            return False
    return True


def run_part(run, session, files):
    """
    스캔 한쪽을 실행하고 (성공 여부, 결과)를 돌려준다.
    도중에 실패하면 그쪽 파일을 스캔 전으로 되돌린다. 비교군 없는 추천처럼 반쪽짜리 기록이 저장되면 안 된다.
    """
    before = {}
    for path in files:
        if os.path.exists(path):
            with open(path, 'rb') as f:
                before[path] = f.read()
    try:
        return True, run(session)
    except Exception:
        traceback.print_exc()
    for path in files:
        if path in before:
            with open(path, 'wb') as f:
                f.write(before[path])
        elif os.path.exists(path):
            os.remove(path)
    return False, None


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--skip-current', action='store_true', help='이미 저장한 거래일은 건너뜀')
    args = parser.parse_args(argv)
    session = latest_completed_market_session()
    if args.skip_current and session_already_saved(session):
        print(f"✅ {session.date()} 결과가 이미 저장되어 있습니다.")
        return
    check_records_intact()
    wait_for_fresh_bars(session)
    pattern_ok, pattern_result = run_part(run_pattern_part, session,
                                          (PATTERN_HISTORY_FILE, PLACEBO_FILE, PAPER_FILE, SETUPS_FILE))
    score_ok, _ = run_part(run_score_part, session, (SCORE_HISTORY_FILE, RECOMMENDATION_CACHE_FILE))
    if pattern_ok:
        notify_pattern_scan_results(pattern_result)
    if pattern_ok != score_ok and os.environ.get('GITHUB_OUTPUT'):
        # 실행이 실패로 끝나도 성공한 쪽의 결과는 커밋하라고 daily_scan.yml에 알린다
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as f:
            f.write('half_saved=true\n')
    failed = [name for name, ok in (('패턴', pattern_ok), ('점수제', score_ok)) if not ok]
    if failed:
        raise SystemExit(f"❌ {', '.join(failed)} 스캔이 실패했습니다. 다음 예약 때 다시 시도합니다.")
    print(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] ✨ 모든 일일 작업 종료\n")


def run_score_part(session):
    print(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 📊 [서브] 점수제 82종목 스캔 & 학습 시작")
    # 1. 기존 추천 종목 성과 추적 및 학습 모델 업데이트
    print("\n📊 1단계: 과거 추천 종목 실전 성과 추적 및 팩터 학습 중...")
    eval_result = evaluate_and_learn_from_history(through_date=session)
    print(f"  • {eval_result['strategy_version']} 누적 표본수: {eval_result['total_recs']}개 (완료: {eval_result['completed_count']}개, 추적중: {eval_result['ongoing_count']}개)")
    print(f"  • 현재 공식 승률: {eval_result['win_rate']}% · 평균 수익률: {eval_result['avg_return']:+}%")

    adaptive = eval_result.get('adaptive_weights', {})
    if adaptive.get('penalized_factors'):
        print("\n  ⚠️ [실패 피드백 감점 팩터]:")
        for pf in adaptive['penalized_factors']:
            print(f"    - '{pf['tag']}': 승률 {pf['win_rate']}% ➡️ {pf['adj']}")
    if adaptive.get('boosted_factors'):
        print("  🎯 [고승률 가산 팩터]:")
        for bf in adaptive['boosted_factors']:
            print(f"    - '{bf['tag']}': 승률 {bf['win_rate']}% ➡️ {bf['adj']}")
    if adaptive.get('cooldown_tickers'):
        print(f"  🧊 [최근 손절 쿨다운 종목]: {', '.join(adaptive['cooldown_tickers'].keys())}")


    # 2. 82개 종목 전체 병렬 스캔 실행
    print("\n🔍 2단계: 82개 유니버스 병렬 스캔 및 오늘의 Top 7 선별 중...")
    recs = run_full_market_scan(force_refresh=True, expected_session=session)

    if recs:
        print(f"  ✅ 스캔 완료! 선별된 유망 종목: {len(recs)}개")
        for i, r in enumerate(recs, 1):
            curr_p = r['current_price']
            t1 = r.get('bull_target_1', curr_p * 1.08)
            t1_pct = ((t1 / curr_p) - 1) * 100 if curr_p > 0 else 0.0
            print(f"    {i}. [{r['ticker']}] {r['name']} | 현재가: ${curr_p:.2f} | 1차목표가: ${t1:.2f} (+{t1_pct:.1f}%) | 점수: {r['total_score']}점")

    else:
        print("  ⚠️ 추천 조건에 부합하는 종목이 없습니다.")

if __name__ == '__main__':
    main()
