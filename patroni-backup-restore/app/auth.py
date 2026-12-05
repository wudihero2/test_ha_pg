"""Local accounts from a text file:  user:role:hash   (role = viewer | admin).

The hash is werkzeug's generate_password_hash (scrypt); make one with
    python -m app hash-password
The file is read again on every login, so edits need no restart.
"""
import hmac
import secrets
import time

from werkzeug.security import check_password_hash

ROLES = ("viewer", "admin")
_DUMMY = "scrypt:32768:8:1$0000000000000000$" + "0" * 128


def load_users(path):
    users = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split(":", 2)
                if len(parts) != 3 or parts[1] not in ROLES:
                    continue
                users[parts[0]] = {"role": parts[1], "hash": parts[2]}
    except FileNotFoundError:
        pass
    return users


_fails = {}  # user -> (count, first_fail_ts): slow down guessing


def check_login(path, user, password):
    count, first = _fails.get(user, (0, 0))
    if count >= 5 and time.time() - first < 300:
        return None, "locked"
    u = load_users(path).get(user)
    ok = check_password_hash(u["hash"] if u else _DUMMY, password or "")
    if u and ok:
        _fails.pop(user, None)
        return u["role"], None
    if time.time() - first >= 300:
        count, first = 0, time.time()
    _fails[user] = (count + 1, first)
    return None, "bad"


def csrf_token(session):
    tok = session.get("csrf")
    if not tok:
        tok = session["csrf"] = secrets.token_urlsafe(24)
    return tok


def csrf_ok(session, form_value):
    tok = session.get("csrf")
    return bool(tok and form_value and hmac.compare_digest(tok, form_value))
