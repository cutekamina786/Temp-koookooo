"""KuKuFM refresh-token expiry tracking (used by /remindexpiry and the 24h auto reminder).

How the expiry is found (best first):
  1. The token is a JWT -> its payload has `exp` (unix time)  -> exact, "live" expiry.
  2. Otherwise: the moment the token was saved + 15 days (minus 1 second).

The moment a token is saved is stored in bot settings (`kuku_token_set_at`), so it survives restarts.
"""
from __future__ import annotations

import base64
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

IST = timezone(timedelta(hours=5, minutes=30))
TOKEN_LIFETIME_SECONDS = 15 * 24 * 3600 - 1      # 14d 23h 59m 59s
REMIND_BEFORE_SECONDS = 24 * 3600

_K_TOKEN = "kuku_refresh_token"
_K_SET_AT = "kuku_token_set_at"
_K_EXP = "kuku_token_exp"
_K_REMINDED = "kuku_token_reminded_exp"
_K_EXPIRED_NOTICE = "kuku_token_expired_notice_exp"


def _get(key: str, default: str = "") -> str:
    try:
        from admin_db import get_setting
        return get_setting(key, default) or default
    except Exception:
        return default


def _set(key: str, value: str) -> None:
    try:
        from admin_db import set_setting
        set_setting(key, value)
    except Exception:
        pass


def clean_token(token: str) -> str:
    t = (token or "").strip().lstrip(">").strip()
    for prefix in ("jwt ", "bearer ", "JWT ", "Bearer "):
        if t.startswith(prefix):
            t = t[len(prefix):].strip()
    return t


def decode_jwt_payload(token: str) -> Optional[Dict[str, Any]]:
    """Payload dict of a JWT (no signature check) or None."""
    try:
        t = clean_token(token)
        if t.startswith("{"):                       # raw JSON pasted
            data = json.loads(t)
            return data if isinstance(data, dict) else None
        parts = t.split(".")
        if len(parts) < 2:
            return None
        seg = parts[1]
        seg += "=" * (-len(seg) % 4)
        data = json.loads(base64.urlsafe_b64decode(seg.encode()).decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def token_exp_from_jwt(token: str) -> int:
    """`exp` (unix seconds) from the token payload, 0 if there is none."""
    payload = decode_jwt_payload(token)
    try:
        exp = int((payload or {}).get("exp") or 0)
    except (TypeError, ValueError):
        return 0
    if exp > 10_000_000_000:                        # milliseconds
        exp //= 1000
    return exp if exp > 0 else 0


def record_token_set(token: str) -> None:
    """Call every time a new token is saved: remembers WHEN it was set and its exp."""
    tok = clean_token(token)
    if not tok:
        return
    prev_tok = _get(_K_TOKEN, "")
    if prev_tok and clean_token(prev_tok) == tok and _get(_K_SET_AT, ""):
        return                                      # same token re-saved: keep the original set time
    _set(_K_SET_AT, str(int(time.time())))
    _set(_K_EXP, str(token_exp_from_jwt(tok)))


def get_expiry_info(token: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Everything about the active token's expiry, or None when no token is set."""
    tok = clean_token(token if token is not None else _current_token())
    if not tok:
        return None
    now = int(time.time())
    try:
        set_at = int(_get(_K_SET_AT, "0") or 0)
    except ValueError:
        set_at = 0
    exp = token_exp_from_jwt(tok)
    source = "token"
    if not exp:
        source = "set_time"
        if not set_at:                              # token existed before this feature: start counting now
            set_at = now
            _set(_K_SET_AT, str(set_at))
        exp = set_at + TOKEN_LIFETIME_SECONDS
    remaining = exp - now
    return {
        "token": tok,
        "exp": exp,
        "set_at": set_at,
        "source": source,                           # 'token' (real exp) | 'set_time' (set time + 15 days)
        "remaining": remaining,
        "expired": remaining <= 0,
    }


def _current_token() -> str:
    tok = _get(_K_TOKEN, "")
    if tok:
        return tok
    try:
        from config import config
        return (config.KUKU_REFRESH_TOKEN or "").strip()
    except Exception:
        return ""


# ─────────────────────────────────────────────────────────────────────────────
# formatting (always IST)
# ─────────────────────────────────────────────────────────────────────────────

def fmt_ist(ts: int) -> str:
    """1799053571 -> '4 January 2027, 08:46:11 AM (IST)'."""
    dt = datetime.fromtimestamp(int(ts), tz=IST)
    return f"{dt.day} {dt.strftime('%B %Y, %I:%M:%S %p')} (IST)"


def fmt_remaining(seconds: int) -> str:
    seconds = int(seconds)
    if seconds <= 0:
        return "expired"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60

    def _p(n: int, word: str) -> str:
        return f"{n} {word}{'' if n == 1 else 's'}"

    return f"{_p(days, 'day')}, {_p(hours, 'hour')}, {_p(minutes, 'minute')}"


def now_ist_str() -> str:
    return fmt_ist(int(time.time()))


# ─────────────────────────────────────────────────────────────────────────────
# reminder bookkeeping (so the 24h reminder is sent exactly once per token)
# ─────────────────────────────────────────────────────────────────────────────

def reminder_already_sent(exp: int) -> bool:
    return _get(_K_REMINDED, "") == str(int(exp))


def mark_reminder_sent(exp: int) -> None:
    _set(_K_REMINDED, str(int(exp)))


def expired_notice_already_sent(exp: int) -> bool:
    return _get(_K_EXPIRED_NOTICE, "") == str(int(exp))


def mark_expired_notice_sent(exp: int) -> None:
    _set(_K_EXPIRED_NOTICE, str(int(exp)))
