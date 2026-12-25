"""
quant_core/auth.py
관리자 로그인 확인 규칙. 비밀번호와 이메일 원문은 코드에 적지 않는다.
"""

import hashlib
import hmac
import unicodedata
from typing import Iterable, Union

# AUTHORIZED_EMAILS를 아직 등록하지 않았을 때만 쓰는 기존 관리자 계정의 해시.
# 설정을 옮기는 동안 로그인이 끊기지 않게 하려는 것이며, 등록하면 쓰이지 않는다.
DEFAULT_ADMIN_EMAIL_SHA256 = "efe1c4fda863bc4c3c737905ccf0eb2e8a02dfacef17eb01fbf8a3f1e2cdc862"


def _normalized(text: str) -> bytes:
    """같은 한글도 기기에 따라 자모가 풀려 들어올 수 있어 모양을 맞춘 뒤 바이트로 바꾼다."""
    return unicodedata.normalize('NFC', text.strip()).encode('utf-8')


def password_matches(entered: str, passwords: Iterable[str]) -> bool:
    """입력한 암호가 등록된 암호와 같은지 확인한다. compare_digest는 한글 문자열을 받지 못해 바이트로 비교한다."""
    return any(hmac.compare_digest(_normalized(entered), _normalized(pw)) for pw in passwords)


def email_is_authorized(email: str, configured: Union[str, Iterable[str], None]) -> bool:
    """configured는 AUTHORIZED_EMAILS 설정값(쉼표로 구분한 글자나 목록)이다."""
    email = email.strip().lower()
    names = configured.split(',') if isinstance(configured, str) else (configured or [])
    allowed = {str(name).strip().lower() for name in names if str(name).strip()}
    if allowed:
        return email in allowed
    return hashlib.sha256(email.encode('utf-8')).hexdigest() == DEFAULT_ADMIN_EMAIL_SHA256
