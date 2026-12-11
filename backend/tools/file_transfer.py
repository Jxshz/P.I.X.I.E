import hashlib
import hmac
import mimetypes
import os
import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_TRANSFER_BYTES = 15 * 1024 * 1024  # 15 MB
DEFAULT_TRANSFER_TTL_SECONDS = 900.0  # 15 minutes
DEFAULT_TRANSFER_DIR = Path(
    os.getenv("PIXIE_TRANSFER_DIR", "").strip()
    or str(Path(tempfile.gettempdir()) / "pixie_transfers")
)

_PROCESS_DOWNLOAD_SECRET = secrets.token_bytes(32)


def _download_signing_secret() -> bytes:
    configured = (
        os.getenv("PIXIE_UNLOCK_SECRET", "").strip()
        or os.getenv("PIXIE_API_TOKEN", "").strip()
    )
    if configured:
        return configured.encode("utf-8")
    if os.getenv("RENDER", "").strip():
        raise RuntimeError(
            "PIXIE_UNLOCK_SECRET or PIXIE_API_TOKEN must be configured when RENDER is set."
        )
    return _PROCESS_DOWNLOAD_SECRET


@dataclass
class TransferRecord:
    transfer_id: str
    filename: str
    mime_type: str
    size_bytes: int
    file_path: Path
    created_at: float
    expires_at: float


class TransferStore:
    """Thread-safe TTL cache for cross-device file transfers stored in temp files."""

    def __init__(
        self,
        base_dir: Path | None = None,
        ttl_seconds: float = DEFAULT_TRANSFER_TTL_SECONDS,
    ) -> None:
        self._base_dir = (
            Path(base_dir) if base_dir is not None else DEFAULT_TRANSFER_DIR
        )
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._records: dict[str, TransferRecord] = {}
        self._memory_fallback: dict[str, bytes] = {}

    def _prune_expired_locked(self, now: float | None = None) -> None:
        cutoff = now if now is not None else time.time()
        expired_ids = [
            tid for tid, rec in self._records.items() if rec.expires_at <= cutoff
        ]
        for tid in expired_ids:
            rec = self._records.pop(tid, None)
            self._memory_fallback.pop(tid, None)
            if rec is not None:
                try:
                    shutil.rmtree(rec.file_path.parent, ignore_errors=True)
                except OSError:
                    pass

    def store_bytes(
        self,
        filename: str,
        raw_bytes: bytes,
        mime_type: str | None = None,
        ttl_seconds: float | None = None,
    ) -> TransferRecord:
        if len(raw_bytes) > MAX_TRANSFER_BYTES:
            raise ValueError(
                f"Transfer size ({len(raw_bytes)} bytes) exceeds {MAX_TRANSFER_BYTES} byte limit."
            )

        safe_name = Path(str(filename or "download.bin")).name or "download.bin"
        resolved_mime = (
            (mime_type or "").strip()
            or mimetypes.guess_type(safe_name)[0]
            or "application/octet-stream"
        )
        transfer_id = secrets.token_urlsafe(18)
        now = time.time()
        ttl = ttl_seconds if ttl_seconds is not None else self.ttl_seconds
        target_dir = self._base_dir / transfer_id
        target_path = target_dir / safe_name

        with self._lock:
            self._prune_expired_locked(now)
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(raw_bytes)
            except OSError:
                self._memory_fallback[transfer_id] = raw_bytes

            rec = TransferRecord(
                transfer_id=transfer_id,
                filename=safe_name,
                mime_type=resolved_mime,
                size_bytes=len(raw_bytes),
                file_path=target_path,
                created_at=now,
                expires_at=now + ttl,
            )
            self._records[transfer_id] = rec
            return rec

    def get(self, transfer_id: str) -> tuple[TransferRecord, bytes] | None:
        if not transfer_id or not isinstance(transfer_id, str):
            return None
        with self._lock:
            self._prune_expired_locked()
            rec = self._records.get(transfer_id)
            if rec is None:
                return None
            if rec.file_path.is_file():
                try:
                    return rec, rec.file_path.read_bytes()
                except OSError:
                    pass
            mem_bytes = self._memory_fallback.get(transfer_id)
            if mem_bytes is not None:
                return rec, mem_bytes
            return None

    def issue_download_token(
        self, transfer_id: str, ttl_seconds: float | None = None
    ) -> str:
        ttl = ttl_seconds if ttl_seconds is not None else self.ttl_seconds
        exp_ts = str(int(time.time() + ttl))
        msg = f"{transfer_id}.{exp_ts}".encode()
        sig = hmac.new(_download_signing_secret(), msg, hashlib.sha256).hexdigest()
        return f"{exp_ts}.{sig}"

    def verify_download_token(self, transfer_id: str, token: str | None) -> bool:
        if not token or not isinstance(token, str) or "." not in token:
            return False
        exp_str, _, provided_sig = token.strip().partition(".")
        if not exp_str or not provided_sig:
            return False
        try:
            exp_ts = int(exp_str)
        except ValueError:
            return False
        if time.time() > exp_ts:
            return False
        msg = f"{transfer_id}.{exp_str}".encode()
        try:
            secret = _download_signing_secret()
        except RuntimeError:
            return False
        expected_sig = hmac.new(secret, msg, hashlib.sha256).hexdigest()
        return hmac.compare_digest(provided_sig, expected_sig)

    def build_attachment_payload(self, record: TransferRecord) -> dict[str, Any]:
        token = self.issue_download_token(record.transfer_id)
        return {
            "id": record.transfer_id,
            "filename": record.filename,
            "mime_type": record.mime_type,
            "size_bytes": record.size_bytes,
            "download_url": f"/files/transfer/{record.transfer_id}",
            "token": token,
        }

    def clear(self) -> None:
        with self._lock:
            for rec in self._records.values():
                try:
                    shutil.rmtree(rec.file_path.parent, ignore_errors=True)
                except OSError:
                    pass
            self._records.clear()
            self._memory_fallback.clear()


transfer_store = TransferStore()
