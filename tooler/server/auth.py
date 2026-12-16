"""Admin password, access code, signed tokens, setup code and login rate limiting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Deque, Dict, Optional, Tuple

from .cloud import Remote, create_if_absent
from .errors import ApiError
from .settings import SettingsStore, env_password_fingerprint
from .storage import iso, write_atomic

ADMIN_TOKEN_TTL = 12 * 3600
USER_TOKEN_TTL = 7 * 24 * 3600
SETUP_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # no 0/O, 1/I/L

_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}


# --------------------------------------------------------------------------- #
# Password hashing
# --------------------------------------------------------------------------- #
def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, dklen=32, **_SCRYPT)
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: Optional[str]) -> bool:
    if not stored:
        return False
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = _unb64(digest)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
                                dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# --------------------------------------------------------------------------- #
# Tokens
# --------------------------------------------------------------------------- #
@dataclass
class TokenInfo:
    role: str
    expires_at: datetime

    def public(self, token: Optional[str] = None) -> dict:
        body = {"role": self.role, "expires_at": iso(self.expires_at)}
        if token is not None:
            body = {"token": token, **body}
        return body


SECRET_KEY_KEY = "secret.key"
SETUP_CODE_KEY = "setup_code.txt"


def load_secret_key(path: Path, remote: Optional[Remote] = None) -> bytes:
    """The token signing key: ``$TOOLER_SECRET_KEY``, else ``secret.key`` (shared store, else a 0600 file)."""
    env = (os.environ.get("TOOLER_SECRET_KEY") or "").strip()
    if len(env) >= 32:
        return env.encode("utf-8")
    if remote is not None:
        return create_if_absent(remote, SECRET_KEY_KEY, lambda: secrets.token_hex(32).encode("ascii")).strip()
    if path.exists():
        data = path.read_bytes().strip()
        if len(data) >= 32:
            return data
    key = secrets.token_hex(32).encode("ascii")
    write_atomic(path, key, mode=0o600)
    return key


class Auth:
    """Issues and verifies tokens; owns the admin password and the user access code."""

    def __init__(self, store: SettingsStore, data_dir: Path, remote: Optional[Remote] = None) -> None:
        self.store = store
        self.remote = remote
        self.secret = load_secret_key(data_dir / "secret.key", remote)
        self.setup_code_path = data_dir / "setup_code.txt"
        self.setup_code: Optional[str] = None
        self.limiter = RateLimiter()
        if self.setup_required:
            self.setup_code = self._shared_setup_code() or new_setup_code()
            write_atomic(self.setup_code_path, (self.setup_code + "\n").encode("ascii"), mode=0o600)
        elif self.setup_code_path.exists():
            self.setup_code_path.unlink()

    def _shared_setup_code(self) -> Optional[str]:
        """``$TOOLER_SETUP_CODE``, else one code shared by every instance through the shared store."""
        env = normalize_setup_code(os.environ.get("TOOLER_SETUP_CODE") or "")
        if env:
            return env
        if self.remote is not None:
            return create_if_absent(self.remote, SETUP_CODE_KEY,
                                    lambda: new_setup_code().encode("ascii")).decode("ascii").strip()
        return None

    # ------------------------------------------------------------------ state
    @property
    def env_password(self) -> Optional[str]:
        return os.environ.get("TOOLER_ADMIN_PASSWORD") or None

    @property
    def setup_required(self) -> bool:
        return self.env_password is None and self.store.password_hash() is None

    def status(self) -> dict:
        return {"setup_required": self.setup_required, "password_from_env": self.env_password is not None}

    def _version(self, role: str) -> str:
        if role == "admin":
            env = self.env_password
            if env is not None:
                return "e" + env_password_fingerprint(env, self.secret)
            return str(self.store.admin_version())
        return str(self.store.user_version())

    # ------------------------------------------------------------------ tokens
    def issue(self, role: str, ttl: Optional[int] = None) -> Tuple[str, TokenInfo]:
        ttl = ttl if ttl is not None else (ADMIN_TOKEN_TTL if role == "admin" else USER_TOKEN_TTL)
        exp = int(time.time()) + ttl
        payload = _b64(json.dumps({"r": role, "exp": exp, "v": self._version(role)},
                                  separators=(",", ":")).encode("utf-8"))
        signature = _b64(hmac.new(self.secret, payload.encode("ascii"), hashlib.sha256).digest())
        return f"{payload}.{signature}", TokenInfo(role, datetime.fromtimestamp(exp, timezone.utc))

    def verify(self, token: Optional[str]) -> Optional[TokenInfo]:
        """The token's role and expiry, or ``None`` if it is invalid, expired or revoked."""
        if not token or token.count(".") != 1 or len(token) > 1024 or not token.isascii():
            return None
        payload, signature = token.split(".")
        expected = _b64(hmac.new(self.secret, payload.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(signature.encode("ascii"), expected.encode("ascii")):
            return None
        try:
            claims = json.loads(_unb64(payload))
            role, exp, version = claims["r"], int(claims["exp"]), str(claims["v"])
        except (ValueError, KeyError, TypeError):
            return None
        if role not in ("admin", "user") or exp <= time.time():
            return None
        if not hmac.compare_digest(version.encode("utf-8"), self._version(role).encode("utf-8")):
            return None
        return TokenInfo(role, datetime.fromtimestamp(exp, timezone.utc))

    # ------------------------------------------------------------------ flows
    def setup(self, code: str, password: str, client: str) -> Tuple[str, TokenInfo]:
        if not self.setup_required:
            raise ApiError(409, "conflict", "The admin password is already set.")
        self.limiter.check("setup", client)
        expected = self.setup_code or ""
        given = normalize_setup_code(code)
        if not expected or not hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8")):
            self.limiter.fail("setup", client)
            raise ApiError(401, "invalid_setup_code",
                           "The setup code is not valid. Use the code printed in the server console.")
        self.limiter.reset("setup", client)
        self.store.set_password_hash(hash_password(password))
        self.setup_code = None
        if self.setup_code_path.exists():
            self.setup_code_path.unlink()
        if self.remote is not None:
            self.remote.delete([SETUP_CODE_KEY])
        return self.issue("admin")

    def check_password(self, password: str) -> bool:
        env = self.env_password
        if env is not None:
            return hmac.compare_digest(password.encode("utf-8"), env.encode("utf-8"))
        return verify_password(password, self.store.password_hash())

    def login(self, password: str, client: str) -> Tuple[str, TokenInfo]:
        if self.setup_required:
            raise ApiError(409, "conflict", "The admin password has not been set up yet.")
        self.limiter.check("login", client)
        if not self.check_password(password):
            self.limiter.fail("login", client)
            raise ApiError(401, "invalid_password", "Wrong password.")
        self.limiter.reset("login", client)
        return self.issue("admin")

    def change_password(self, current: str, new: str, client: str) -> Tuple[str, TokenInfo]:
        if self.env_password is not None:
            raise ApiError(409, "conflict",
                           "The admin password comes from TOOLER_ADMIN_PASSWORD; change it in the environment.")
        self.limiter.check("login", client)
        if not self.check_password(current):
            self.limiter.fail("login", client)
            raise ApiError(401, "invalid_password", "The current password is wrong.")
        self.limiter.reset("login", client)
        self.store.set_password_hash(hash_password(new))
        return self.issue("admin")

    def user_login(self, access_code: str, client: str) -> Tuple[str, TokenInfo]:
        if self.store.get("user_access") == "open":
            return self.issue("user")
        self.limiter.check("access", client)
        if not verify_password(access_code.strip(), self.store.access_code_hash()):
            self.limiter.fail("access", client)
            raise ApiError(401, "invalid_access_code", "Wrong access code.")
        self.limiter.reset("access", client)
        return self.issue("user")


def new_setup_code() -> str:
    chars = "".join(secrets.choice(SETUP_ALPHABET) for _ in range(8))
    return f"{chars[:4]}-{chars[4:]}"


def normalize_setup_code(code: str) -> str:
    """``abcd efgh`` / ``ABCDEFGH`` -> ``ABCD-EFGH``."""
    given = code.strip().upper().replace(" ", "")
    if len(given) == 8 and "-" not in given:
        given = f"{given[:4]}-{given[4:]}"
    return given


# --------------------------------------------------------------------------- #
# Rate limiting
# --------------------------------------------------------------------------- #
class RateLimiter:
    """At most ``max_failures`` failed attempts per ``window`` seconds per (action, client)."""

    def __init__(self, max_failures: int = 10, window: float = 300.0) -> None:
        self.max_failures = max_failures
        self.window = window
        self._failures: Dict[Tuple[str, str], Deque[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: Tuple[str, str]) -> Deque[float]:
        now = time.monotonic()
        entries = self._failures.setdefault(key, deque())
        while entries and now - entries[0] > self.window:
            entries.popleft()
        return entries

    def check(self, action: str, client: str) -> None:
        with self._lock:
            entries = self._recent((action, client))
            if len(entries) >= self.max_failures:
                retry = max(1, int(self.window - (time.monotonic() - entries[0])))
                raise ApiError(429, "rate_limited", f"Too many failed attempts. Try again in {retry} seconds.",
                               headers={"Retry-After": str(retry)})

    def fail(self, action: str, client: str) -> None:
        with self._lock:
            self._recent((action, client)).append(time.monotonic())

    def reset(self, action: str, client: str) -> None:
        with self._lock:
            self._failures.pop((action, client), None)
