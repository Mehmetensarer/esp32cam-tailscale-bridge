"""Authentication, scrypt password hashing, signed sessions, and rate limiting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional, Tuple

from aiohttp import web


def hash_password(password: str) -> str:
    """Hash a plaintext password using scrypt with a random 16-byte salt."""
    if not password:
        raise ValueError("Password must not be empty")
    salt = os.urandom(16)
    n, r, p = 16384, 8, 1
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=32,
    )
    return f"scrypt${n}${r}${p}${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Verify a password against a stored scrypt hash in constant time."""
    try:
        scheme, n_s, r_s, p_s, salt_hex, hash_hex = stored.split("$", 5)
        if scheme != "scrypt":
            return False
        n, r, p = int(n_s), int(r_s), int(p_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except (ValueError, TypeError):
        return False

    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=len(expected),
    )
    return hmac.compare_digest(derived, expected)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


class SessionManager:
    """HMAC-SHA256 signed cookie sessions with server-side logout revocation."""

    def __init__(self, secret_key: str, ttl_seconds: int = 43200) -> None:
        if not secret_key or len(secret_key) < 32:
            raise ValueError("SESSION_SECRET must be at least 32 characters")
        self._key = secret_key.encode("utf-8")
        self._ttl = ttl_seconds
        self._revoked: Dict[str, float] = {}

    def _sign(self, payload_b64: str) -> str:
        sig = hmac.new(self._key, payload_b64.encode("ascii"), hashlib.sha256).digest()
        return _b64url_encode(sig)

    def _prune_revoked(self, now: float) -> None:
        expired = [jti for jti, exp in self._revoked.items() if exp <= now]
        for jti in expired:
            del self._revoked[jti]

    def create_session(self, username: str) -> str:
        now = int(time.time())
        payload = {
            "sub": username,
            "iat": now,
            "exp": now + self._ttl,
            "jti": secrets.token_hex(16),
        }
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        payload_b64 = _b64url_encode(raw)
        sig_b64 = self._sign(payload_b64)
        return f"{payload_b64}.{sig_b64}"

    def verify_session(self, token: Optional[str]) -> Optional[Dict[str, object]]:
        if not token or "." not in token:
            return None
        try:
            payload_b64, sig_b64 = token.split(".", 1)
            expected_sig = self._sign(payload_b64)
            if not hmac.compare_digest(sig_b64, expected_sig):
                return None
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except Exception:
            return None

        now = time.time()
        exp = payload.get("exp")
        jti = payload.get("jti")
        sub = payload.get("sub")
        if not isinstance(exp, (int, float)) or not isinstance(jti, str) or not isinstance(sub, str):
            return None
        if exp <= now:
            return None
        self._prune_revoked(now)
        if jti in self._revoked:
            return None
        return payload

    def revoke_session(self, token: Optional[str]) -> None:
        payload = self.verify_session(token)
        if not payload:
            return
        jti = str(payload["jti"])
        exp = float(payload["exp"])  # type: ignore[arg-type]
        self._revoked[jti] = exp

    def create_csrf_token(self, ttl_seconds: int = 1800) -> str:
        exp = int(time.time()) + ttl_seconds
        nonce = secrets.token_hex(12)
        body = f"csrf:{exp}:{nonce}"
        body_b64 = _b64url_encode(body.encode("ascii"))
        sig_b64 = self._sign(body_b64)
        return f"{body_b64}.{sig_b64}"

    def verify_csrf_token(self, token: Optional[str]) -> bool:
        if not token or "." not in token:
            return False
        try:
            body_b64, sig_b64 = token.split(".", 1)
            if not hmac.compare_digest(sig_b64, self._sign(body_b64)):
                return False
            body = _b64url_decode(body_b64).decode("ascii")
            prefix, exp_s, _nonce = body.split(":", 2)
            if prefix != "csrf":
                return False
            return int(exp_s) > int(time.time())
        except Exception:
            return False


class LoginRateLimiter:
    """Per-IP sliding window lockout and global brute-force protection."""

    def __init__(
        self,
        max_attempts: int = 5,
        window_seconds: int = 600,
        lockout_seconds: int = 900,
        global_max_attempts: int = 40,
        global_window_seconds: int = 3600,
    ) -> None:
        self._max_attempts = max_attempts
        self._window = window_seconds
        self._lockout = lockout_seconds
        self._global_max = global_max_attempts
        self._global_window = global_window_seconds
        self._attempts: Dict[str, Deque[float]] = defaultdict(deque)
        self._locked_until: Dict[str, float] = {}
        self._global_attempts: Deque[float] = deque()

    def _prune(self, ip: str, now: float) -> None:
        q = self._attempts[ip]
        while q and now - q[0] > self._window:
            q.popleft()
        if not q and ip in self._attempts:
            del self._attempts[ip]

        while self._global_attempts and now - self._global_attempts[0] > self._global_window:
            self._global_attempts.popleft()

        locked_exp = self._locked_until.get(ip)
        if locked_exp is not None and locked_exp <= now:
            del self._locked_until[ip]

    def is_blocked(self, ip: str) -> Tuple[bool, int]:
        now = time.monotonic()
        self._prune(ip, now)

        locked_exp = self._locked_until.get(ip)
        if locked_exp is not None and locked_exp > now:
            return True, max(1, int(locked_exp - now))

        if len(self._global_attempts) >= self._global_max:
            oldest = self._global_attempts[0]
            retry = max(1, int(self._global_window - (now - oldest)))
            return True, retry

        return False, 0

    def record_failure(self, ip: str) -> None:
        now = time.monotonic()
        self._prune(ip, now)
        q = self._attempts[ip]
        q.append(now)
        self._global_attempts.append(now)
        if len(q) >= self._max_attempts:
            self._locked_until[ip] = now + self._lockout

    def record_success(self, ip: str) -> None:
        self._attempts.pop(ip, None)
        self._locked_until.pop(ip, None)


def get_client_ip(request: web.Request, trust_proxy_loopback: bool = True) -> str:
    """Resolve real client IP, trusting X-Forwarded-For only from local Tailscale proxy."""
    peer_ip = request.remote or "unknown"
    if trust_proxy_loopback and peer_ip in ("127.0.0.1", "::1"):
        xff = request.headers.get("X-Forwarded-For", "").strip()
        if xff:
            first = xff.split(",")[0].strip()
            if first:
                return first
    return peer_ip


def is_https_request(request: web.Request, cookie_secure_mode: str = "auto") -> bool:
    """Determine whether cookies should carry the Secure attribute."""
    mode = cookie_secure_mode.strip().lower()
    if mode == "true":
        return True
    if mode == "false":
        return False
    if request.scheme == "https":
        return True
    proto = request.headers.get("X-Forwarded-Proto", "").strip().lower()
    return proto == "https"
