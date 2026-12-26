"""Local swap record storage. The secret lives here until settlement.

At-rest protection (M1):
- On a terminal status (complete/refunded/failed) the secret and any
  raw claim tx carrying it are wiped from the record before it is
  persisted; the hashlocks stay for audit/recovery.
- If QSC_SWAP_STATE_PASSPHRASE is set, secret-bearing fields are
  stored AES-256-GCM encrypted (scrypt-derived key, per-record salt
  encoded in the value). Plaintext records written before the
  passphrase was set still load and are encrypted on the next save.
  A wrong passphrase fails closed: encrypted records will not load,
  and a key-check file stops a wrong passphrase from re-encrypting
  plaintext records under the wrong key.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

STATE_PASSPHRASE_ENV = "QSC_SWAP_STATE_PASSPHRASE"
_ENC_PREFIX = "enc:v1:"
# Fields that carry the secret (eth_claim_raw is a signed claim tx
# whose calldata contains the preimage).
_SECRET_FIELDS = ("secret_hex", "eth_claim_raw", "eth_refund_raw",
                  "eth_lock_raw")
TERMINAL_STATUSES = ("complete", "refunded", "failed")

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
    # M7 accept expiry (unix seconds; 0 = none) and M1 wipe audit.
    accept_expires_at: int = 0
    secret_wiped_at: int = 0
    # M8 reconstructible Garden order terms: everything needed to
    # rebuild the adapter's hashlock -> order registry entry (and the
    # block-anchored deadline) if eth_orders.json is lost. Empty/0
    # for the HTLCv3 adapter and for records written before this.
    garden_order_id: str = ""
    garden_htlc: str = ""
    garden_token: str = ""
    garden_initiator: str = ""
    garden_redeemer: str = ""
    garden_amount: int = 0
    garden_timelock_blocks: int = 0
    eth_initiated_block: int = 0
    eth_deadline_block: int = 0
    events: list = field(default_factory=list)
    created_at: int = field(default_factory=lambda: int(time.time()))

    @property
    def secret(self) -> bytes:
        return bytes.fromhex(self.secret_hex)

    def note(self, text: str) -> None:
        self.events.append({"at": int(time.time()), "text": text})

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def wipe_secret(self) -> bool:
        """Drop the secret (and raw txs carrying it); keep the hashes."""
        had = bool(self.secret_hex or self.eth_claim_raw
                   or self.eth_refund_raw)
        self.secret_hex = ""
        self.eth_claim_raw = None
        self.eth_refund_raw = None
        if had and not self.secret_wiped_at:
            self.secret_wiped_at = int(time.time())
        return had

    def garden_terms(self) -> dict | None:
        """Registry entry reconstructible from this record, or None."""
        if not (self.garden_order_id and self.garden_htlc
                and self.garden_token and self.garden_initiator
                and self.garden_redeemer and self.garden_amount
                and self.garden_timelock_blocks):
            return None
        return {
            "order_id": self.garden_order_id,
            "htlc": self.garden_htlc,
            "token": self.garden_token,
            "initiator": self.garden_initiator,
            "redeemer": self.garden_redeemer,
            "amount": int(self.garden_amount),
            "timelock_blocks": int(self.garden_timelock_blocks),
            "initiated_block": int(self.eth_initiated_block or 0),
            "deadline_block": int(self.eth_deadline_block or 0),
        }

    def set_garden_terms(self, entry: dict) -> None:
        self.garden_order_id = str(entry.get("order_id") or "")
        self.garden_htlc = str(entry.get("htlc") or "")
        self.garden_token = str(entry.get("token") or "")
        self.garden_initiator = str(entry.get("initiator") or "")
        self.garden_redeemer = str(entry.get("redeemer") or "")
        self.garden_amount = int(entry.get("amount") or 0)
        self.garden_timelock_blocks = int(
            entry.get("timelock_blocks") or 0)
        if entry.get("initiated_block"):
            self.eth_initiated_block = int(entry["initiated_block"])
        if entry.get("deadline_block"):
            self.eth_deadline_block = int(entry["deadline_block"])


# Swap ids are hashlock hex; the charset also blocks path traversal
# ("../", "/") when an id comes from a CLI argument or API path (M2).
_SWAP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class StatePassphraseError(ValueError):
    """State passphrase missing/wrong for encrypted records (fail closed)."""


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    return hashlib.scrypt(passphrase.encode(), salt=salt,
                          n=2 ** 14, r=8, p=1, dklen=32)


def _encrypt_value(passphrase: str, record_id: str, field_name: str,
                   value: str, key_cache: dict) -> str:
    from Crypto.Cipher import AES
    # Deterministic per-record salt: the key can be cached per record
    # in-process (worker polls save often) while different records
    # still use different keys. The salt is stored in the value.
    salt = hashlib.sha256(
        f"qsc-swap-state-v1:{record_id}".encode()).digest()[:16]
    cache_key = (record_id, salt)
    key = key_cache.get(cache_key)
    if key is None:
        key = _derive_key(passphrase, salt)
        key_cache[cache_key] = key
    nonce = os.urandom(12)
    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
    cipher.update(f"{record_id}:{field_name}".encode())
    ct, tag = cipher.encrypt_and_digest(value.encode())
    blob = b".".join(base64.urlsafe_b64encode(part)
                     for part in (salt, nonce, tag, ct))
    return _ENC_PREFIX + blob.decode()


def _decrypt_value(passphrase: str | None, record_id: str,
                   field_name: str, value: str,
                   key_cache: dict) -> str:
    if not str(value).startswith(_ENC_PREFIX):
        return value  # plaintext record from before encryption
    if not passphrase:
        raise StatePassphraseError(
            f"swap record {record_id[:12]} has an encrypted "
            f"{field_name} but {STATE_PASSPHRASE_ENV} is not set; "
            "refusing to load it without the passphrase")
    from Crypto.Cipher import AES
    try:
        salt, nonce, tag, ct = (
            base64.urlsafe_b64decode(part)
            for part in value[len(_ENC_PREFIX):].split("."))
    except Exception:
        raise StatePassphraseError(
            f"swap record {record_id[:12]} has a malformed encrypted "
            f"{field_name}; refusing to load it")
    cache_key = (record_id, salt)
    key = key_cache.get(cache_key)
    if key is None:
        key = _derive_key(passphrase, salt)
        key_cache[cache_key] = key
    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
    cipher.update(f"{record_id}:{field_name}".encode())
    try:
        return cipher.decrypt_and_verify(ct, tag).decode()
    except Exception:
        raise StatePassphraseError(
            f"could not decrypt {field_name} of swap record "
            f"{record_id[:12]}: wrong {STATE_PASSPHRASE_ENV} or "
            "corrupt record; refusing to load it")


class SwapStore:
    """One JSON file per swap record, written atomically.

    Saves are serialized (thread lock + POSIX flock, so the web app
    and a CLI process sharing a store cannot interleave), fsynced
    before the rename and after it, and created 0600 from the start
    (no write-then-chmod window for the secret). Loads validate the
    record shape and that the id matches the filename, failing
    closed on a corrupt or swapped file.
    """

    def __init__(self, directory: str | os.PathLike,
                 passphrase: str | None = None):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self._lock = threading.RLock()
        if passphrase is None:
            passphrase = os.environ.get(STATE_PASSPHRASE_ENV)
        if passphrase is not None and passphrase == "":
            raise StatePassphraseError(
                f"{STATE_PASSPHRASE_ENV} is set but empty; refusing "
                "to guess whether state secrets should be encrypted")
        self._passphrase = passphrase or None
        self._key_cache: dict = {}
        self._key_checked = False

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

    # ---- at-rest encryption (M1) ----------------------------------
    def _key_check_path(self) -> Path:
        return self.dir / ".state-key-check.json"

    def _check_passphrase_unlocked(self, create: bool) -> None:
        """Verify the passphrase against the key-check file.

        Without this, a wrong passphrase would happily load plaintext
        records and re-encrypt them under the wrong key on save,
        orphaning every secret. The first save with a passphrase
        creates the check file; later loads/saves must match it.
        """
        if not self._passphrase or self._key_checked:
            return
        path = self._key_check_path()
        if path.exists():
            try:
                stored = json.loads(path.read_text())["check"]
            except Exception:
                raise StatePassphraseError(
                    "state key-check file is corrupt; refusing to "
                    "load or save swap records")
            plain = _decrypt_value(self._passphrase, "key-check",
                                   "check", stored, self._key_cache)
            if plain != "qsc-swap-state-key-check-v1":
                raise StatePassphraseError(
                    f"wrong {STATE_PASSPHRASE_ENV} for this state "
                    "directory; refusing to load or save swap records")
            self._key_checked = True
            return
        if not create:
            return
        value = _encrypt_value(self._passphrase, "key-check", "check",
                               "qsc-swap-state-key-check-v1",
                               self._key_cache)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps({"check": value}).encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        self._fsync_dir()
        self._key_checked = True

    def _encode_record(self, record: SwapRecord) -> dict:
        data = asdict(record)
        if self._passphrase:
            for name in _SECRET_FIELDS:
                value = data.get(name)
                if value:
                    data[name] = _encrypt_value(
                        self._passphrase, record.id, name, str(value),
                        self._key_cache)
        return data

    def _decode_record(self, data: dict, swap_id: str) -> SwapRecord:
        known = {f.name for f in fields(SwapRecord)}
        # Unknown keys are ignored (a newer writer's fields must not
        # brick an older reader); missing required keys still fail.
        clean = {k: v for k, v in data.items() if k in known}
        for name in _SECRET_FIELDS:
            value = clean.get(name)
            if value:
                clean[name] = _decrypt_value(
                    self._passphrase, swap_id, name, str(value),
                    self._key_cache)
        return SwapRecord(**clean)

    def save(self, record: SwapRecord) -> None:
        p = self._path(record.id)
        with self._locked():
            self._check_passphrase_unlocked(create=True)
            if record.terminal:
                # M1: a settled/refunded/failed swap must not keep
                # the secret at rest. This also overrides the
                # secret-preservation below: a terminal responder
                # record wipes a shared initiator secret too (the
                # secret is public on chain by then, or the swap
                # refunded and it must never be usable again).
                record.wipe_secret()
            elif not record.secret_hex:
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
            data = json.dumps(self._encode_record(record),
                              indent=2).encode()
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
        self._check_passphrase_unlocked(create=False)
        data = json.loads(self._path(swap_id).read_text())
        if not isinstance(data, dict):
            raise ValueError("swap record is not a JSON object")
        record = self._decode_record(data, swap_id)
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
                    if p.name not in ("reservations.json",
                                  ".state-key-check.json")]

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
                          max_open: int = 0,
                          owner_eth: str = "", owner_qsc: str = "",
                          max_per_owner: int = 0) -> int:
        """Atomically reserve ``amount`` of ``asset`` for ``swap_id``.

        ``balance`` is the maker's current free balance of the asset.
        Raises ValueError when other live reservations plus this one
        would exceed it. Re-reserving the same swap replaces its
        entry (idempotent retry). Returns total reserved by others.

        ``max_open`` caps all open maker swaps and ``max_per_owner``
        caps open swaps for one taker identity (M7: a record counts
        against the owner when either its taker ETH or taker QSC
        address matches, so rotating one address does not reset the
        cap). Both are counted under the store lock.
        """
        now = int(time.time()) if now is None else int(now)
        owner_eth = str(owner_eth or "").lower()
        owner_qsc = str(owner_qsc or "").lower()
        with self._locked():
            data = self._prune_reservations(
                self._load_reservations_unlocked(), now)
            if int(max_open or 0) > 0 or int(max_per_owner or 0) > 0:
                # Count live reservations plus non-terminal responder
                # records, atomically under the same lock, so the
                # open-swap caps cannot be raced either.
                open_ids = set(data)
                owner_ids = {
                    k for k, v in data.items()
                    if (owner_eth and str(v.get("owner_eth") or "")
                        .lower() == owner_eth)
                    or (owner_qsc and str(v.get("owner_qsc") or "")
                        .lower() == owner_qsc)}
                for path in self.dir.glob("*.json"):
                    if path.name in ("reservations.json",
                                     ".state-key-check.json"):
                        continue
                    try:
                        rec = self._load_unlocked(path.stem)
                    except Exception:
                        continue
                    if rec.role != "responder" or rec.terminal:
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
                        if ((owner_eth and rec.taker_eth.lower()
                                == owner_eth)
                                or (owner_qsc and rec.taker_qsc.lower()
                                    == owner_qsc)):
                            owner_ids.add(rec.id)
                open_ids.discard(swap_id)
                owner_ids.discard(swap_id)
                if int(max_per_owner or 0) > 0 and \
                        len(owner_ids) >= int(max_per_owner):
                    self._save_reservations_unlocked(data)
                    raise ValueError(
                        f"taker already has {len(owner_ids)} open "
                        f"swaps with this maker (per-user cap "
                        f"{int(max_per_owner)}); refusing another "
                        "accept until one settles or refunds")
                if int(max_open or 0) > 0 and \
                        len(open_ids) >= int(max_open):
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
                "owner_eth": owner_eth, "owner_qsc": owner_qsc,
                "expires_at": now + max(60, int(ttl_seconds))}
            self._save_reservations_unlocked(data)
            return others

    def open_swaps_for_owner(self, owner_eth: str = "",
                             owner_qsc: str = "",
                             exclude_id: str | None = None) -> int:
        """Non-terminal responder swaps for one taker identity (M7)."""
        owner_eth = str(owner_eth or "").lower()
        owner_qsc = str(owner_qsc or "").lower()
        count = 0
        for rec in self.list():
            if rec.id == exclude_id or rec.role != "responder" \
                    or rec.terminal:
                continue
            if not (rec.qsc_lock_tx or rec.eth_lock_tx
                    or rec.qsc_lock_unconfirmed or rec.eth_lock_raw):
                continue
            if (owner_eth and rec.taker_eth.lower() == owner_eth) or \
                    (owner_qsc and rec.taker_qsc.lower() == owner_qsc):
                count += 1
        return count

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
