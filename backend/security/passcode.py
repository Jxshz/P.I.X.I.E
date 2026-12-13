import hashlib
import hmac
import math
import os
import secrets
import threading
import time

UNLOCK_HEADER_NAME = "X-Pixie-Storage-Unlock"
STORAGE_UNLOCK_HEADER_NAME = UNLOCK_HEADER_NAME
DEFAULT_UNLOCK_TTL_MINUTES = 15.0
MAX_FAILED_ATTEMPTS_PER_MINUTE = 5
RATE_LIMIT_WINDOW_SECONDS = 60.0

_PROCESS_SIGNING_SECRET = secrets.token_bytes(32)


def _get_signing_secret() -> bytes:
    unlock_secret = os.getenv("PIXIE_UNLOCK_SECRET", "").strip()
    if unlock_secret:
        return unlock_secret.encode()

    api_token = os.getenv("PIXIE_API_TOKEN", "").strip()
    if api_token:
        return hashlib.sha256(
            f"pixie-unlock-api:{api_token}".encode()
        ).digest()

    render_service_id = os.getenv("RENDER_SERVICE_ID", "").strip()
    if render_service_id:
        return hashlib.sha256(
            f"pixie-unlock-render:{render_service_id}".encode()
        ).digest()

    return _PROCESS_SIGNING_SECRET


def hash_passcode(passcode: str, salt: str | None = None) -> str:
    """Generate a salted SHA-256 passcode hash formatted as sha256$<salt>$<hexdigest>."""
    if not isinstance(passcode, str) or not passcode:
        raise ValueError("Passcode must be a non-empty string.")
    resolved_salt = salt or secrets.token_hex(16)
    digest = hashlib.sha256(f"{resolved_salt}:{passcode}".encode()).hexdigest()
    return f"sha256${resolved_salt}${digest}"


def _parse_salted_sha256_hash(raw_hash: str) -> tuple[str, str] | None:
    text = raw_hash.strip()
    if not text:
        return None

    salt = ""
    digest = ""
    if text.startswith("sha256$"):
        parts = text.split("$")
        if len(parts) != 3:
            return None
        _, salt, digest = parts
    elif text.startswith("sha256:"):
        parts = text.split(":")
        if len(parts) != 3:
            return None
        _, salt, digest = parts
    elif "$" in text:
        parts = text.split("$")
        if len(parts) != 2:
            return None
        salt, digest = parts
    elif ":" in text:
        parts = text.split(":")
        if len(parts) != 2:
            return None
        salt, digest = parts
    else:
        return None

    digest = digest.lower()
    if not salt or len(digest) != 64:
        return None
    try:
        int(digest, 16)
    except ValueError:
        return None
    return salt, digest


def verify_salted_sha256_hash(passcode: str, stored_hash: str) -> bool:
    """Verify a passcode against a salted SHA-256 hash using constant-time comparison."""
    if not isinstance(passcode, str) or not passcode:
        return False
    parsed = _parse_salted_sha256_hash(stored_hash)
    if parsed is None:
        return False
    salt, expected_digest = parsed
    colon_digest = hashlib.sha256(f"{salt}:{passcode}".encode()).hexdigest()
    concat_digest = hashlib.sha256(f"{salt}{passcode}".encode()).hexdigest()
    match_colon = hmac.compare_digest(colon_digest, expected_digest)
    match_concat = hmac.compare_digest(concat_digest, expected_digest)
    return match_colon or match_concat


def get_unlock_ttl_minutes() -> float:
    raw = (
        os.getenv("PIXIE_STORAGE_UNLOCK_TTL_MINUTES", "").strip()
        or os.getenv("PIXIE_UNLOCK_TTL_MINUTES", "").strip()
    )
    if not raw:
        return DEFAULT_UNLOCK_TTL_MINUTES
    try:
        value = float(raw)
        if math.isfinite(value) and value > 0:
            return value
    except ValueError:
        pass
    return DEFAULT_UNLOCK_TTL_MINUTES


class PasscodeGate:
    """Manages storage passcode verification, rate limiting, and signed unlock tokens."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runtime_passcode_source: str | None = None
        self._runtime_passcode_hash: str | None = None
        self._failed_attempts: dict[str, list[float]] = {}
        self._revoked_tokens: dict[str, float] = {}
        self._lock_generation: int = 0

    def _resolve_active_hash(self) -> str | None:
        env_hash = os.getenv("PIXIE_PASSCODE_HASH", "").strip()
        if env_hash:
            return env_hash

        env_passcode = os.getenv("PIXIE_PASSCODE", "").strip()
        if env_passcode:
            with self._lock:
                if (
                    self._runtime_passcode_source != env_passcode
                    or not self._runtime_passcode_hash
                ):
                    self._runtime_passcode_source = env_passcode
                    self._runtime_passcode_hash = hash_passcode(env_passcode)
                return self._runtime_passcode_hash

        with self._lock:
            self._runtime_passcode_source = None
            self._runtime_passcode_hash = None
        return None

    def is_configured(self) -> bool:
        return bool(
            os.getenv("PIXIE_PASSCODE_HASH", "").strip()
            or os.getenv("PIXIE_PASSCODE", "").strip()
        )

    def verify_passcode(self, passcode: str) -> bool:
        active_hash = self._resolve_active_hash()
        if not active_hash:
            return False
        return verify_salted_sha256_hash(passcode, active_hash)

    def _prune_attempts_locked(self, client_key: str, now: float) -> list[float]:
        cutoff = now - RATE_LIMIT_WINDOW_SECONDS
        recent = [t for t in self._failed_attempts.get(client_key, []) if t > cutoff]
        if recent:
            self._failed_attempts[client_key] = recent
        else:
            self._failed_attempts.pop(client_key, None)
        return recent

    def check_rate_limit(self, client_key: str) -> tuple[bool, int]:
        now = time.time()
        with self._lock:
            recent = self._prune_attempts_locked(client_key, now)
            if len(recent) >= MAX_FAILED_ATTEMPTS_PER_MINUTE:
                oldest = recent[0]
                retry_after = max(
                    1, math.ceil(RATE_LIMIT_WINDOW_SECONDS - (now - oldest))
                )
                return False, retry_after
            return True, 0

    def record_failed_attempt(self, client_key: str) -> None:
        now = time.time()
        with self._lock:
            recent = self._prune_attempts_locked(client_key, now)
            recent.append(now)
            self._failed_attempts[client_key] = recent

    def reset_failed_attempts(self, client_key: str) -> None:
        with self._lock:
            self._failed_attempts.pop(client_key, None)

    def _compute_signature(
        self, jti: str, exp_ms_str: str, generation: int, hash_fp: str
    ) -> str:
        payload = f"{jti}.{exp_ms_str}.{generation}.{hash_fp}".encode()
        return hmac.new(_get_signing_secret(), payload, hashlib.sha256).hexdigest()

    def _hash_fingerprint(self, active_hash: str) -> str:
        return hashlib.sha256(active_hash.encode()).hexdigest()[:16]

    def issue_token(self) -> tuple[str, float]:
        active_hash = self._resolve_active_hash()
        if not active_hash:
            raise ValueError("Passcode lock is not configured.")
        ttl_seconds = get_unlock_ttl_minutes() * 60.0
        now = time.time()
        expires_at = now + ttl_seconds
        exp_ms_str = str(round(expires_at * 1000))
        jti = secrets.token_urlsafe(16)
        hash_fp = self._hash_fingerprint(active_hash)
        with self._lock:
            generation = self._lock_generation
        sig = self._compute_signature(jti, exp_ms_str, generation, hash_fp)
        return f"{jti}.{exp_ms_str}.{sig}", expires_at

    def _prune_revoked_locked(self, now_ms: float) -> None:
        expired = [k for k, exp_ms in self._revoked_tokens.items() if exp_ms <= now_ms]
        for k in expired:
            del self._revoked_tokens[k]

    def verify_token(self, token: str | None) -> bool:
        if not token or not isinstance(token, str):
            return False
        active_hash = self._resolve_active_hash()
        if not active_hash:
            return False

        parts = token.strip().split(".")
        if len(parts) != 3:
            return False
        jti, exp_ms_str, provided_sig = parts
        if not jti or not exp_ms_str or not provided_sig:
            return False

        try:
            exp_ms = int(exp_ms_str)
        except ValueError:
            return False

        now_ms = time.time() * 1000.0
        if now_ms >= exp_ms:
            return False

        hash_fp = self._hash_fingerprint(active_hash)
        with self._lock:
            self._prune_revoked_locked(now_ms)
            if jti in self._revoked_tokens:
                return False
            generation = self._lock_generation

        expected_sig = self._compute_signature(jti, exp_ms_str, generation, hash_fp)
        return hmac.compare_digest(provided_sig, expected_sig)

    def lock(self, token: str | None = None) -> None:
        now_ms = time.time() * 1000.0
        if token and isinstance(token, str) and token.strip():
            parts = token.strip().split(".")
            if len(parts) == 3 and parts[0]:
                try:
                    exp_ms = float(int(parts[1]))
                except ValueError:
                    exp_ms = now_ms + (get_unlock_ttl_minutes() * 60.0 * 1000.0)
                with self._lock:
                    self._prune_revoked_locked(now_ms)
                    self._revoked_tokens[parts[0]] = exp_ms
                return

        with self._lock:
            self._lock_generation += 1
            self._revoked_tokens.clear()

    def reset_state(self) -> None:
        with self._lock:
            self._runtime_passcode_source = None
            self._runtime_passcode_hash = None
            self._failed_attempts.clear()
            self._revoked_tokens.clear()
            self._lock_generation = 0


_default_gate = PasscodeGate()


def is_passcode_configured() -> bool:
    return _default_gate.is_configured()


def verify_passcode(passcode: str) -> bool:
    return _default_gate.verify_passcode(passcode)


def check_unlock_rate_limit(client_key: str) -> tuple[bool, int]:
    return _default_gate.check_rate_limit(client_key)


def record_failed_unlock_attempt(client_key: str) -> None:
    _default_gate.record_failed_attempt(client_key)


def reset_failed_unlock_attempts(client_key: str) -> None:
    _default_gate.reset_failed_attempts(client_key)


def issue_unlock_token() -> tuple[str, float]:
    return _default_gate.issue_token()


def verify_unlock_token(token: str | None) -> bool:
    return _default_gate.verify_token(token)


def lock_session(token: str | None = None) -> None:
    _default_gate.lock(token)


def lock_storage(token: str | None = None) -> None:
    _default_gate.lock(token)


def reset_passcode_state() -> None:
    _default_gate.reset_state()


if __name__ == "__main__":
    import getpass

    secret = getpass.getpass("Enter new P.I.X.I.E. passcode: ")
    if not secret:
        raise SystemExit("Passcode cannot be empty.")
    print(f'PIXIE_PASSCODE_HASH="{hash_passcode(secret)}"')
