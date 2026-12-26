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
    # M4 stuck-settlement surfacing. settle_state is one of "",
    # "pending_confirmation", "needs_attention",
    # "unknown_at_refund", "claimed_no_secret". A non-empty alert is
    # shown in views/logs and the worker keeps retrying recovery;
    # it is cleared on progress to a terminal state.
    settle_state: str = ""
    settle_alert: str = ""
    settle_alert_at: int = 0
    settle_attempts: int = 0
    last_settle_attempt_at: int = 0
    eth_claim_raw: str | None = None
    eth_refund_raw: str | None = None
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
                    for p in sorted(self.dir.glob("*.json"))
                    if p.name != "reservations.json"]

    # ---- maker inventory reservations (M6) -------------------------
    # reservations.json maps swap id -> {asset, amount, expires_at}.
    # All updates run under the store lock (thread + flock), so two
    # processes sharing a maker store cannot both reserve the same
    # inventory. Expired entries are pruned on every access: a crash
    # mid-accept cannot block the maker forever.
    def _reservations_path(self) -> Path:
        return self.dir / "reservations.json"

    def _load_reservations_unlocked(self) -> dict:
        path = self._reservations_path()
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text())
        except Exception as exc:
            # Fail closed: guessing {} could over-reserve inventory.
            raise ValueError(
                f"inventory reservations file is corrupt: {exc}")
        if not isinstance(data, dict):
            raise ValueError("inventory reservations file is corrupt")
        return data

    def _save_reservations_unlocked(self, data: dict) -> None:
        path = self._reservations_path()
        tmp = path.with_name(
            f".reservations.{os.getpid()}."
            f"{threading.get_ident()}.tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(data, indent=2, sort_keys=True).encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        self._fsync_dir()

    @staticmethod
    def _prune_reservations(data: dict, now: int) -> dict:
        return {k: v for k, v in data.items()
                if isinstance(v, dict)
                and int(v.get("expires_at") or 0) > int(now)}

    def reserve_inventory(self, swap_id: str, asset: str, amount: int,
                          balance: int, ttl_seconds: int,
                          now: int | None = None,
                          max_open: int = 0) -> int:
        """Atomically reserve ``amount`` of ``asset`` for ``swap_id``.

        ``balance`` is the maker's current free balance of the asset.
        Raises ValueError when other live reservations plus this one
        would exceed it. Re-reserving the same swap replaces its
        entry (idempotent retry). Returns total reserved by others.
        """
        now = int(time.time()) if now is None else int(now)
        with self._locked():
            data = self._prune_reservations(
                self._load_reservations_unlocked(), now)
            if int(max_open or 0) > 0:
                # Count live reservations plus non-terminal responder
                # records, atomically under the same lock, so the
                # open-swap cap cannot be raced either.
                open_ids = set(data)
                for path in self.dir.glob("*.json"):
                    if path.name == "reservations.json":
                        continue
                    try:
                        rec = self._load_unlocked(path.stem)
                    except Exception:
                        continue
                    if rec.role != "responder" or rec.status in (
                            "complete", "refunded", "failed"):
                        continue
                    # A stale record with no lock and no unconfirmed
                    # submission (crash/failure before locking) does
                    # not hold inventory or an open slot forever.
                    if (rec.qsc_lock_tx or rec.eth_lock_tx
                            or rec.qsc_lock_unconfirmed
                            or rec.eth_lock_raw
                            or int(rec.created_at or 0)
                            > now - max(60, int(ttl_seconds))):
                        open_ids.add(rec.id)
                open_ids.discard(swap_id)
                if len(open_ids) >= int(max_open):
                    self._save_reservations_unlocked(data)
                    raise ValueError(
                        f"maker already has {len(open_ids)} open swaps "
                        f"(cap {int(max_open)}); refusing another accept")
            others = sum(
                int(v.get("amount") or 0) for k, v in data.items()
                if k != swap_id and v.get("asset") == asset)
            if others + int(amount) > int(balance):
                # Persist the pruning even on refusal.
                self._save_reservations_unlocked(data)
                raise ValueError(
                    "maker inventory is already reserved by other "
                    f"swaps ({others} of {balance} {asset} reserved; "
                    f"this swap needs {int(amount)})")
            data[swap_id] = {
                "asset": asset, "amount": int(amount),
                "expires_at": now + max(60, int(ttl_seconds))}
            self._save_reservations_unlocked(data)
            return others

    def release_inventory(self, swap_id: str) -> None:
        with self._locked():
            try:
                data = self._load_reservations_unlocked()
            except ValueError:
                return
            if swap_id in data:
                data.pop(swap_id, None)
                self._save_reservations_unlocked(data)

    def reserved_inventory(self, asset: str,
                           exclude_id: str | None = None,
                           now: int | None = None) -> int:
        now = int(time.time()) if now is None else int(now)
        with self._locked():
            data = self._prune_reservations(
                self._load_reservations_unlocked(), now)
            return sum(
                int(v.get("amount") or 0) for k, v in data.items()
                if k != exclude_id and v.get("asset") == asset)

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
