"""로그인 규칙과 앱 화면이 실제로 뜨는지 확인한다. 인터넷·Supabase·개인 보유 종목 파일은 쓰지 않는다."""

import hashlib
import json
import re
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from quant_core import auth

ROOT = Path(__file__).resolve().parent.parent
HOLDINGS = {'AAA': {'name': '가나다', 'shares': 3, 'avg_price': 200.0},
            'BBB': {'name': '라마바', 'shares': 1, 'avg_price': 50.0}}


def _bars(last, n=250):
    close = np.linspace(last * 0.8, last, n) + np.sin(np.arange(n))
    close[-1] = last
    return pd.DataFrame({'Open': close, 'High': close * 1.01, 'Low': close * 0.99, 'Close': close, 'Volume': 1e6},
                        index=pd.bdate_range(end='2026-12-24', periods=n))


@pytest.fixture
def app(tmp_path, monkeypatch):
    """app.py를 임시 폴더에서 지어낸 보유 종목으로 띄운다."""
    shutil.copy(ROOT / 'app.py', tmp_path / 'app.py')
    (tmp_path / 'user_portfolio.json').write_text(json.dumps({'holdings': HOLDINGS}), encoding='utf-8')
    for name in ('ADMIN_PASSWORD', 'AUTHORIZED_EMAILS', 'STREAMLIT_SHARING_MODE'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr('quant_core.db.get_supabase_client', lambda: None)
    monkeypatch.setattr('quant_core.db.get_supabase_diagnostics', lambda *args, **kwargs: {})
    monkeypatch.setattr('quant_core.tracker.is_supabase_enabled', lambda: False)

    def offline(*args, **kwargs):
        raise ConnectionError('시험 중에는 시세를 받지 않는다')

    monkeypatch.setattr('yfinance.Ticker', offline)
    monkeypatch.setattr('yfinance.download', offline)
    quotes = {'AAA': _bars(220.0), 'BBB': _bars(40.0)}
    monkeypatch.setattr('quant_core.data_loader.fetch_stock_data',
                        lambda ticker, period='1y', **kw: quotes[ticker].tail(5 if period == '5d' else 250))
    test = AppTest.from_file(str(tmp_path / 'app.py'), default_timeout=60)
    test.quotes = quotes
    return test


def _text(app):
    # 빈 줄 뒤에 네 칸 넘게 들여 쓴 HTML은 화면에 코드 글자로 나온다
    assert not [m.value for m in app.markdown if re.search(r'\n[ \t]*\n[ \t]{4,}\S', m.value)]
    return ' '.join(m.value for m in app.markdown)


def test_app_opens_with_the_first_holding_selected(app):
    app.run()
    assert not app.exception and not app.error
    assert [t.label for t in app.tabs] == ['패턴 구간', '점수제 추천', '포트폴리오']
    text = _text(app)
    assert 'AAA 기술 진단' in text and '내 평단: <b>$200.00</b> (3주)' in text     # 다른 종목의 평단이 섞이지 않는다
    assert '$700.00' in text                                                    # 220*3 + 40*1

    app.button(key='port_btn_BBB').click().run()
    assert 'BBB 기술 진단' in _text(app) and '내 평단: <b>$50.00</b> (1주)' in _text(app)


def test_portfolio_survives_missing_quotes(app):
    app.quotes['AAA'] = pd.DataFrame()
    app.run()
    assert not app.exception
    text = _text(app)
    assert '시세 없음' in text and '기술 진단' not in text
    assert any('AAA' in w.value for w in app.warning)
    assert '$40.00' in text and '$640.00' not in text       # 시세 없는 종목을 평단가로 채워 0%처럼 보이지 않는다


@pytest.mark.parametrize('bars', [1, 5, 20])
def test_portfolio_shows_newly_listed_stocks(app, bars):
    app.quotes['AAA'] = _bars(220.0, n=bars)
    app.run()
    assert not app.exception
    assert ('계산할 시세가 부족합니다' in _text(app)) is (bars == 1)


def test_logout_also_ends_the_google_sign_in(app, monkeypatch):
    class User:
        is_logged_in = True
        email = 'admin@example.com'

    calls = []
    monkeypatch.setenv('AUTHORIZED_EMAILS', 'admin@example.com')
    monkeypatch.setattr(st, 'user', User())
    monkeypatch.setattr(st, 'logout', lambda: (calls.append('logout'), setattr(User, 'is_logged_in', False)))
    monkeypatch.setattr(st, 'rerun', lambda: calls.append('rerun'))
    app.run()
    assert app.session_state['is_authenticated'] is True
    next(b for b in app.button if b.label == '로그아웃').click().run()
    # 로그아웃 뒤에 화면을 다시 그리면 로그인 쿠키를 지우라는 신호가 브라우저에 닿기 전에 대부분 사라진다
    assert calls == ['logout']
    assert app.session_state['is_authenticated'] is False


def test_google_login_package_comes_with_the_app():
    """st.login()은 Authlib가 없으면 오류를 내는데, streamlit만 적어서는 함께 설치되지 않는다."""
    assert re.search(r'(?m)^Authlib==', (ROOT / 'requirements.txt').read_text(encoding='utf-8'))
    pytest.importorskip('authlib')      # 자동 테스트에서는 설치되므로 아래까지 확인한다
    from streamlit.auth_util import is_authlib_installed
    assert is_authlib_installed()


@pytest.mark.parametrize('typed, opens', [('열려라 참깨', True), ('열려라', False)])
def test_korean_admin_password(app, monkeypatch, typed, opens):
    monkeypatch.setenv('STREAMLIT_SHARING_MODE', '1')
    monkeypatch.setenv('ADMIN_PASSWORD', '열려라 참깨')
    app.run()
    assert not app.tabs and '관리자 전용 인증' in _text(app)
    app.text_input[0].input(typed)
    next(b for b in app.button if b.label == '대시보드 입장').click().run()
    assert not app.exception
    assert bool(app.tabs) is opens
    assert bool(app.error) is not opens


def test_password_match_ignores_how_hangul_is_composed():
    import unicodedata
    assert auth.password_matches(' ' + unicodedata.normalize('NFD', '비밀번호1') + ' ', {'비밀번호1'})
    assert not auth.password_matches('비밀번호2', {'비밀번호1'})
    assert not auth.password_matches('무엇이든', set())


@pytest.mark.parametrize('configured', ['a@example.com, B@example.com', ['a@example.com', 'B@example.com']])
def test_configured_emails_replace_the_default_account(configured, monkeypatch):
    monkeypatch.setattr(auth, 'DEFAULT_ADMIN_EMAIL_SHA256', hashlib.sha256(b'old@example.com').hexdigest())
    assert auth.email_is_authorized(' b@Example.com ', configured)
    assert not auth.email_is_authorized('old@example.com', configured)
    for nothing in ('', ' , ', [], None):
        assert auth.email_is_authorized('Old@example.com', nothing)
        assert not auth.email_is_authorized('other@example.com', nothing)
        assert not auth.email_is_authorized('', nothing)


def test_source_files_contain_no_email_address():
    pattern = re.compile(r'[\w.+-]+@(?!example\.com)[\w-]+\.(?:com|net|org|io|kr)\b', re.I)
    files = [p for p in ROOT.rglob('*.py') if not {'.venv', 'venv', '.git'} & set(p.relative_to(ROOT).parts)]
    assert len(files) > 10
    assert [str(p.relative_to(ROOT)) for p in files if pattern.search(p.read_text(encoding='utf-8'))] == []
