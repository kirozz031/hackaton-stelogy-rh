import hashlib
import hmac
import os
import secrets
import time
from collections import deque
from threading import Lock

COOKIE = "rh_session"
SESSION_HOURS = 12
_RANDOM_SECRET = secrets.token_bytes(32)


def password():
    return os.environ.get("RH_PASSWORD", "")


def _key():
    secret = os.environ.get("SESSION_SECRET", "").encode() or _RANDOM_SECRET
    return hmac.new(secret, password().encode(), hashlib.sha256).digest()


def _sign(expires):
    return hmac.new(_key(), f"rh:{expires}".encode(), hashlib.sha256).hexdigest()


def check_password(candidate):
    expected = password()
    return bool(expected) and hmac.compare_digest(
        hashlib.sha256(candidate.encode()).digest(), hashlib.sha256(expected.encode()).digest()
    )


def new_session():
    expires = int(time.time()) + SESSION_HOURS * 3600
    return f"{expires}.{_sign(expires)}"


def valid_session(value):
    if not value or not password():
        return False
    expires, _, signature = value.partition(".")
    return expires.isdigit() and int(expires) > time.time() and hmac.compare_digest(signature, _sign(expires))


class Limiter:
    def __init__(self, limit, window_seconds):
        self.limit, self.window, self.hits, self.lock = limit, window_seconds, {}, Lock()

    def blocked(self, key):
        now = time.monotonic()
        with self.lock:
            hits = self.hits.get(key)
            if not hits:
                return False
            while hits and hits[0] <= now - self.window:
                hits.popleft()
            if not hits:
                del self.hits[key]
            return len(hits) >= self.limit

    def fail(self, key):
        with self.lock:
            self.hits.setdefault(key, deque()).append(time.monotonic())

    def reset(self):
        with self.lock:
            self.hits.clear()


LOGIN = Limiter(5, 15 * 60)
LINKS = Limiter(30, 15 * 60)
