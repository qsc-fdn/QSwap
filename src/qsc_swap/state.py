"""Local swap record storage. The secret lives here until settlement."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

try:
    import fcntl
except ImportError:  # non-POSIX: thread lock only
    fcntl = None


@dataclass
class SwapRecord:
    id: str                         # hashlock hex (Ethereum SHA-256 hashlock)
    direction: str                  # eth_to_qsc | qsc_to_eth
    role: str                       # initiator | responder
    secret_hex: str
    hash_eth_hex: str
    hash_qsc_hex: str
    amount_eth_wei: int             # base units of the ETH-side asset
    amount_qsc_shor: int
    taker_eth: str
    maker_eth: str
    taker_qsc: str
    maker_qsc: str
    qsc_unlock_height: int
    qsc_refund_height: int
    eth_timeout: int
    eth_token: str = "0x" + "0" * 40  # ERC-20 address, or zero for native ETH
    eth_asset: str = "ETH"
    eth_decimals: int = 18
    status: str = "created"
    qsc_lock_tx: str | None = None
    qsc_lock_record_b64: str | None = None
    qsc_claim_tx: str | None = None
    qsc_refund_tx: str | None = None
    eth_lock_tx: str | None = None
    eth_lock_raw: str | None = None
    eth_lock_rebroadcast_at: int = 0
    eth_lock_checked_at: int = 0
    eth_claim_tx: str | None = None
    eth_refund_tx: str | None = None
    gas_topup_tx: str | None = None
    gas_topup_skipped: bool = False
    qsc_lock_unconfirmed: bool = False
    events: list = field(default_factory=list)
    created_at: int = field(default_factory=lambda: int(time.time()))

    @property
    def secret(self) -> bytes:
        return bytes.fromhex(self.secret_hex)

    def note(self, text: str) -> None:
        self.events.append({"at": int(time.time()), "text": text})


# Swap ids are hashlock hex; the charset also blocks path traversal
# ("../", "/") when an id comes from a CLI argument or API path (M2).
_SWAP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class SwapStore:
    """One JSON file per swap record, written atomically.

    Saves are serialized (thread lock + POSIX flock, so the web app
    and a CLI process sharing a store cannot interleave), fsynced
    before the rename and after it, and created 0600 from the start
    (no write-then-chmod window for the secret). Loads validate the
    record shape and that the id matches the filename, failing
    closed on a corrupt or swapped file.
    """

    def __init__(self, directory: str | os.PathLike):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self._lock = threading.RLock()

    @contextmanager
    def _locked(self):
        with self._lock:
            if fcntl is None:
                yield
                return
            fd = os.open(self.dir / ".lock",
                         os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def _path(self, swap_id: str) -> Path:
        if not _SWAP_ID_RE.match(str(swap_id or "")):
            raise ValueError(f"invalid swap id: {swap_id!r}")
        return self.dir / f"{swap_id}.json"

    def _fsync_dir(self) -> None:
        try:
            fd = os.open(self.dir, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def save(self, record: SwapRecord) -> None:
        p = self._path(record.id)
        with self._locked():
            if not record.secret_hex:
                # Never destroy a stored secret by overwriting with a
                # responder record that does not know it yet (C3/M2).
                try:
                    existing = self._load_unlocked(record.id)
                except Exception:
                    existing = None
                if existing is not None and existing.secret_hex:
                    record.secret_hex = existing.secret_hex
            tmp = p.with_name(
                f".{record.id}.{os.getpid()}."
                f"{threading.get_ident()}.tmp")
            data = json.dumps(asdict(record), indent=2).encode()
            fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC,
                         0o600)
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, p)
            self._fsync_dir()

    def _load_unlocked(self, swap_id: str) -> SwapRecord:
        data = json.loads(self._path(swap_id).read_text())
        if not isinstance(data, dict):
            raise ValueError("swap record is not a JSON object")
        record = SwapRecord(**data)
        if record.id != swap_id:
            raise ValueError("swap record id does not match its file")
        if record.direction not in ("eth_to_qsc", "qsc_to_eth"):
            raise ValueError("swap record has an unknown direction")
        if record.role not in ("initiator", "responder"):
            raise ValueError("swap record has an unknown role")
        for name in ("amount_eth_wei", "amount_qsc_shor"):
            if not isinstance(getattr(record, name), int) or \
                    getattr(record, name) < 0:
                raise ValueError(f"swap record has an invalid {name}")
        return record

    def load(self, swap_id: str) -> SwapRecord:
        with self._locked():
            return self._load_unlocked(swap_id)

    def list(self) -> list[SwapRecord]:
        with self._locked():
            return [self._load_unlocked(p.stem)
                    for p in sorted(self.dir.glob("*.json"))]

    def delete(self, swap_id: str) -> None:
        try:
            p = self._path(swap_id)
        except ValueError:
            return  # an invalid id names nothing in this store
        with self._locked():
            try:
                p.unlink()
            except FileNotFoundError:
                pass
            else:
                self._fsync_dir()
