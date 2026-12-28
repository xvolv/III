"""One password for the whole site. The cookie is signed, so nothing about a login is stored on the server."""
import hashlib
import hmac
import os
import time

from . import db

COOKIE = "radar_login"
DAYS = 30
MIN_LENGTH = 8  # online only; on this computer any password works
MAX_FAILURES = 10  # wrong passwords per address in 15 minutes


def hosted():
    return bool(os.environ.get("VERCEL"))


def password():
    return db.setting("APP_PASSWORD")


def problem():
    """Why the site must stay closed, or None. On this computer any password, or none, is fine."""
    if not hosted() or len(password()) >= MIN_LENGTH:
        return None
    return f"Set APP_PASSWORD to at least {MIN_LENGTH} characters."


def sign(expires):
    key = hashlib.scrypt(password().encode(), salt=b"company-radar", n=2**14, r=8, p=1)
    return hmac.new(key, str(expires).encode(), "sha256").hexdigest()


def new_cookie():
    expires = int(time.time()) + DAYS * 86400
    return f"{expires}.{sign(expires)}"


def valid_cookie(value):
    expires, _, signature = (value or "").partition(".")
    if not (expires.isascii() and expires.isdigit() and int(expires) > time.time()):
        return False
    return hmac.compare_digest(signature.encode(), sign(expires).encode())


def check_password(con, ip, attempt):
    """True, False, or None when this address has failed too often."""
    failures = con.execute("SELECT COUNT(*) FROM login_failures WHERE ip=%s AND at > now() - interval '15 minutes'",
                           (ip,)).fetchone()[0]
    if failures >= MAX_FAILURES:
        return None
    if hmac.compare_digest(attempt.encode(), password().encode()):
        return True
    con.execute("DELETE FROM login_failures WHERE at < now() - interval '1 day'")
    con.execute("INSERT INTO login_failures(ip) VALUES(%s)", (ip,))
    return False
