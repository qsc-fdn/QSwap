"""Swap state machine: taker and maker steps for both directions.

Every step checks on-chain state first, then acts, then saves the record.
Adapters are injected so tests can use in-memory fakes.
"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from decimal import Decimal

from eth_utils import to_checksum_address

from .config import NATIVE_TOKEN
from .crypto import (
    SHOR_PER_QSC, blocks_for_seconds, cfg_qsc_hash_rule,
    check_timelock_caps,
    eth_claim_margin_seconds, eth_hashlock, eth_settle_margin_seconds,
    generate_secret, qsc_claim_margin_blocks,
    qsc_reveal_eth_margin_seconds, qsc_secret_hash, sha256_bytes,
    slow_qsc_block_seconds)
from .eth_side import EthTxError
from .qsc_side import QscRejectedError, decode_lock_record
from .state import SwapRecord, SwapStore


class SwapError(RuntimeError):
    pass


log = logging.getLogger(__name__)


def _norm_token(token) -> str:
    return to_checksum_address(str(token or NATIVE_TOKEN))


class SwapEngine:
    def __init__(self, qsc, eth, store: SwapStore, cfg, qsc_key=None,
                 eth_key=None, clock=time.time):
        self.qsc = qsc
        self.eth = eth
        self.store = store
        self.cfg = cfg
        self.qsc_key = qsc_key
        self.eth_key = eth_key
        self.clock = clock
        # One accept at a time per hashlock, so a concurrent double-accept
        # or retry cannot create a second maker lock. Different swaps still
        # accept in parallel. (In-process only; the store/on-chain checks
        # below cover sequential retries and restarts.)
        self._accept_guard = threading.Lock()
        self._accept_locks: dict[str, threading.Lock] = {}

    @contextmanager
    def _accept_lock(self, hash_eth_hex: str):
        key = str(hash_eth_hex).lower()
        with self._accept_guard:
            lock = self._accept_locks.setdefault(key, threading.Lock())
        with lock:
            yield

    def _asset(self, token) -> tuple[str, str, int, int]:
        try:
            return self.cfg.eth_asset(_norm_token(token))
        except ValueError as exc:
            raise SwapError(str(exc))

    def _check_amounts(self, amount_eth_wei: int, amount_qsc_shor: int,
                       eth_token=None) -> None:
        symbol, _label, decimals, min_units = self._asset(eth_token)
        if int(amount_eth_wei) < int(min_units):
            raise SwapError(f"{symbol} amount below minimum")
        if int(amount_qsc_shor) < self.cfg.min_qsc_shor:
            raise SwapError("QSC amount below minimum")
        self._verify_token_decimals(eth_token, symbol, decimals)

    def _verify_token_decimals(self, eth_token, symbol: str,
                               decimals: int) -> None:
        """Verify configured token decimals on-chain (M6).

        Pricing/amount conversion trusts cfg decimals; a wrong value
        (or a substituted token) silently misprices every swap. The
        real adapter reads decimals() (and verifies chain/codehash
        pins first). Adapters without the method are only tolerated
        off mainnet, where fakes/custom adapters may not implement it.
        """
        token = _norm_token(eth_token)
        if token.lower() == NATIVE_TOKEN:
            return
        fn = getattr(self.eth, "token_decimals", None)
        if fn is None:
            if getattr(self.cfg, "production", False):
                raise SwapError(
                    "ETH adapter cannot verify token decimals on-chain; "
                    "refusing to price a mainnet swap from config alone")
            return
        try:
            actual = int(fn(token))
        except Exception as exc:
            raise SwapError(
                f"could not verify {symbol} decimals on-chain: {exc}")
        if actual != int(decimals):
            raise SwapError(
                f"{symbol} decimals mismatch: config says {decimals}, "
                f"token contract reports {actual}; refusing to swap")

    def _check_maker_caps(self, amount_eth_wei: int,
                          amount_qsc_shor: int, eth_token=None) -> None:
        """Per-swap maker caps from config (M6), 0 = uncapped."""
        max_qsc = int(getattr(self.cfg, "max_qsc_shor", 0) or 0)
        if max_qsc and int(amount_qsc_shor) > max_qsc:
            raise SwapError(
                f"swap exceeds the maker QSC cap ({amount_qsc_shor} "
                f"shor > {max_qsc} shor)")
        token = _norm_token(eth_token)
        if token.lower() == NATIVE_TOKEN:
            max_eth = int(getattr(self.cfg, "max_eth_wei", 0) or 0)
            if max_eth and int(amount_eth_wei) > max_eth:
                raise SwapError(
                    f"swap exceeds the maker ETH cap ({amount_eth_wei} "
                    f"wei > {max_eth} wei)")
            return
        for info in getattr(self.cfg, "eth_tokens", {}).values():
            if info.address.lower() == token.lower():
                max_units = int(getattr(info, "max_units", 0) or 0)
                if max_units and int(amount_eth_wei) > max_units:
                    raise SwapError(
                        f"swap exceeds the maker {info.symbol} cap "
                        f"({amount_eth_wei} > {max_units} base units)")
                return

    # ---- griefing controls (M7) ------------------------------------
    @property
    def auto_accept_enabled(self) -> bool:
        """Effective auto-accept default (off on mainnet unless opted in)."""
        fn = getattr(self.cfg, "auto_accept_enabled", None)
        if fn is not None:
            return bool(fn)
        return not bool(getattr(self.cfg, "production", False))

    def _check_auto_accept(self, auto_accept: bool) -> None:
        if auto_accept and not self.auto_accept_enabled:
            raise SwapError(
                "auto-accept is disabled on this network "
                "(maker_auto_accept); a maker must accept manually")

    def _max_t1(self) -> int:
        return int(getattr(self.cfg, "max_t1_seconds", 0) or 0) or 86_400

    def _max_t2(self) -> int:
        return int(getattr(self.cfg, "max_t2_seconds", 0) or 0) or 43_200

    def _accept_expiry(self) -> int:
        return max(0, int(getattr(
            self.cfg, "maker_accept_expiry_seconds", 0) or 0))

    def _check_eth_lock_age(self, eth_timeout: int) -> None:
        """Cap + accept-expiry for a taker ETH lock (direction A)."""
        remaining = int(eth_timeout) - int(self.clock())
        if remaining > self._max_t1():
            raise SwapError(
                f"ETH lock timelock is excessive ({remaining}s left, "
                f"cap {self._max_t1()}s); refusing to accept")
        expiry = self._accept_expiry()
        if expiry and remaining < int(self.cfg.t1_seconds) - expiry:
            raise SwapError(
                "ETH lock is too old to accept at the quoted terms "
                f"(accept expiry {expiry}s); the taker must re-lock "
                "at a fresh quote")

    def _check_qsc_lock_age(self, lock, t2_seconds: int) -> None:
        """Cap + accept-expiry for a taker QSC lock (direction B)."""
        height = self.qsc.height()
        interval = int(self.cfg.qsc_block_interval)
        margin = int(self.cfg.qsc_confirm_margin_blocks)
        refund_in = int(lock.refund_height) - int(height)
        if refund_in > blocks_for_seconds(self._max_t1(), interval,
                                          margin + 2):
            raise SwapError(
                "QSC lock refund height is excessive "
                f"({refund_in} blocks away, cap about "
                f"{blocks_for_seconds(self._max_t1(), interval)}); "
                "refusing to accept")
        if int(lock.unlock_height) - int(height) > \
                blocks_for_seconds(max(int(t2_seconds),
                                       int(self.cfg.t2_seconds)),
                                   interval):
            raise SwapError(
                "QSC lock unlock height is too far in the future; "
                "the ETH leg would expire before the QSC leg is "
                "claimable")
        expiry = self._accept_expiry()
        if expiry and refund_in * interval < \
                int(self.cfg.t1_seconds) - expiry:
            raise SwapError(
                "QSC lock is too old to accept at the quoted terms "
                f"(accept expiry {expiry}s); the taker must re-lock "
                "at a fresh quote")

    def _check_per_user_open(self, taker_eth: str, taker_qsc: str,
                             exclude_id: str) -> None:
        cap = int(getattr(self.cfg, "max_open_swaps_per_user", 0) or 0)
        if cap <= 0:
            return
        fn = getattr(self.store, "open_swaps_for_owner", None)
        if fn is None:
            return
        try:
            open_count = int(fn(taker_eth, taker_qsc,
                                exclude_id=exclude_id))
        except Exception:
            return  # the atomic reservation check still enforces it
        if open_count >= cap:
            raise SwapError(
                f"taker already has {open_count} open swaps with "
                f"this maker (per-user cap {cap}); refusing another "
                "accept until one settles or refunds")

    # ---- Garden registry sync/restore (M8/H2) -----------------------
    def _sync_garden_terms(self, record: SwapRecord) -> None:
        fn = getattr(self.eth, "order_terms", None) or \
            getattr(self.eth, "export_entry", None)
        if fn is None:
            return
        try:
            entry = fn(record.hash_eth_hex)
        except Exception:
            entry = None
        if entry:
            record.set_garden_terms(entry)

    def _sync_eth_anchor(self, record: SwapRecord, swap) -> None:
        if getattr(swap, "timelock_blocks", None):
            record.garden_timelock_blocks = int(swap.timelock_blocks)
        if getattr(swap, "deadline_block", None):
            record.eth_deadline_block = int(swap.deadline_block)
        if getattr(swap, "block_number", None) and \
                getattr(swap, "deadline_block", None):
            record.eth_initiated_block = int(swap.block_number)
        self._sync_garden_terms(record)

    def _restore_garden_entry(self, record: SwapRecord) -> None:
        """Rebuild the adapter registry from the record if it was lost."""
        terms = record.garden_terms() \
            if hasattr(record, "garden_terms") else None
        if not terms:
            return
        importer = getattr(self.eth, "import_entry", None)
        if importer is None:
            return
        fn = getattr(self.eth, "order_terms", None) or \
            getattr(self.eth, "export_entry", None)
        try:
            if fn is not None and fn(record.hash_eth_hex):
                return
            importer(record.hash_eth_hex, terms)
        except Exception as exc:
            log.warning("could not restore Garden registry entry "
                        "for %s: %s", record.id[:12], exc)

    # ---- maker inventory reservation (M6) --------------------------
    def inventory_reserved(self, asset: str,
                           exclude_id: str | None = None) -> int:
        fn = getattr(self.store, "reserved_inventory", None)
        if fn is None:
            return 0
        try:
            return int(fn(asset, exclude_id=exclude_id,
                          now=int(self.clock())))
        except Exception:
            return 0

    def _acquire_reservation(self, swap_id: str, asset: str,
                             amount: int, balance: int,
                             owner_eth: str = "",
                             owner_qsc: str = "") -> dict:
        """Reserve maker inventory or raise SwapError.

        The reservation is atomic in the store (flock + file), so
        concurrent accepts in this or another process cannot both
        spend the same balance. It is held across the lock submission
        and released once the lock is recorded (the wallet balance
        then already excludes the locked funds) or on a clear
        failure; an unconfirmed submission keeps it until its TTL.
        """
        reservation = {"swap_id": swap_id, "asset": asset,
                       "amount": int(amount), "keep": False}
        fn = getattr(self.store, "reserve_inventory", None)
        if fn is None:
            return reservation
        try:
            fn(swap_id, asset, int(amount), int(balance),
               int(getattr(self.cfg,
                           "inventory_reservation_ttl_seconds", 1800)
                   or 1800),
               now=int(self.clock()),
               max_open=int(getattr(self.cfg, "max_open_maker_swaps", 0)
                            or 0),
               owner_eth=owner_eth, owner_qsc=owner_qsc,
               max_per_owner=int(getattr(
                   self.cfg, "max_open_swaps_per_user", 0) or 0))
        except ValueError as exc:
            raise SwapError(str(exc))
        return reservation

    def _release_reservation(self, reservation: dict) -> None:
        if reservation.get("keep"):
            return
        fn = getattr(self.store, "release_inventory", None)
        if fn is not None:
            try:
                fn(reservation["swap_id"])
            except Exception:
                pass

    def _maker_balance(self, asset: str, eth_token=None) -> int:
        try:
            if asset == "qsc":
                return int(self.qsc.balance(self.qsc_key.address))
            token = _norm_token(eth_token)
            if token.lower() == NATIVE_TOKEN:
                return int(self.eth.balance(self.eth_key.address))
            return int(self.eth.token_balance(
                token, self.eth_key.address))
        except Exception as exc:
            raise SwapError(
                f"could not read maker {asset} balance; refusing to "
                f"accept without an inventory check: {exc}")

    # ---- stuck settlement surfacing (M4) ---------------------------
    def _flag_settle(self, record: SwapRecord, state: str,
                     message: str, count_attempt: bool = True) -> SwapRecord:
        """Record a stuck/pending settlement state and alert on it.

        The record stays non-terminal so the worker keeps retrying
        recovery; the alert is visible in views/logs instead of the
        swap silently sitting forever.
        """
        now = int(self.clock())
        changed = (record.settle_state != state
                   or record.settle_alert != message)
        record.settle_state = state
        record.settle_alert = message
        if changed or not record.settle_alert_at:
            record.settle_alert_at = now
        if count_attempt:
            record.settle_attempts = int(record.settle_attempts or 0) + 1
            record.last_settle_attempt_at = now
        threshold = max(1, int(getattr(
            self.cfg, "stuck_settle_max_attempts", 5) or 5))
        if changed:
            record.note(f"settlement {state}: {message}")
            log.warning("swap %s settlement %s: %s",
                        record.id[:12], state, message)
        elif count_attempt and record.settle_attempts == threshold:
            record.note(
                f"settlement {state} escalated after "
                f"{record.settle_attempts} attempts: {message}")
            log.warning(
                "swap %s settlement %s ESCALATED after %s attempts: %s",
                record.id[:12], state, record.settle_attempts, message)
        self.store.save(record)
        return record

    def _clear_settle(self, record: SwapRecord) -> None:
        # A reservation kept for an unconfirmed lock is done once
        # settlement progresses/terminates.
        fn = getattr(self.store, "release_inventory", None)
        if fn is not None:
            try:
                fn(record.id)
            except Exception:
                pass
        if record.settle_state or record.settle_alert:
            record.settle_state = ""
            record.settle_alert = ""
            record.settle_alert_at = 0
            record.settle_attempts = 0
            record.last_settle_attempt_at = 0

    def _normal_wait(self, record: SwapRecord) -> SwapRecord:
        """Normal waiting (not stuck): clear any stale alert."""
        if record.settle_state:
            self._clear_settle(record)
            self.store.save(record)
        return record

    def _pending_confirmation(self, record: SwapRecord,
                              message: str) -> SwapRecord:
        return self._flag_settle(record, "pending_confirmation",
                                 message, count_attempt=False)

    def _qsc_hash(self, secret: bytes, height: int) -> bytes:
        # Height regimes (crypto.cfg_qsc_hash_rule): SHA-256 before the
        # Keccak-512 fork, Keccak-512 from the fork on at every later
        # height (node consensus has no SHA-256 timelock activation).
        if cfg_qsc_hash_rule(height, self.cfg) == "sha256":
            return sha256_bytes(secret)
        return qsc_secret_hash(secret, None,
                               self.cfg.qsc_keccak512_height)

    @staticmethod
    def _check_qsc_address(address_hex, what: str = "QSC address") -> None:
        """QSC addresses are 64 bytes; reject anything else (M5)."""
        try:
            raw = bytes.fromhex(
                str(address_hex or "").strip().removeprefix("0x"))
        except (ValueError, TypeError):
            raise SwapError(f"invalid {what}")
        if len(raw) != 64 or not any(raw):
            raise SwapError(f"invalid {what} length")

    @staticmethod
    def _check_eth_address(address, what: str = "ETH address") -> None:
        try:
            to_checksum_address(str(address or ""))
        except Exception:
            raise SwapError(f"invalid {what}")

    def _verify_hash_link(self, hash_eth_hex: str, hash_qsc_hex: str,
                          trusted: bool = False) -> None:
        """Reject an order whose two hashlocks cannot be linked to one secret.

        Post-fork QSC uses Keccak-512 and Ethereum uses SHA-256 at
        every height, so the link cannot be verified from the hashes
        alone. Only a caller that generated both hashes from one
        secret, or an explicitly trusted taker, may set ``trusted``;
        otherwise equal 32-byte hashes (pre-fork orders) are the only
        verifiable link.
        """
        try:
            he = bytes.fromhex(
                str(hash_eth_hex or "").strip().removeprefix("0x"))
            hq = bytes.fromhex(
                str(hash_qsc_hex or "").strip().removeprefix("0x"))
        except (ValueError, TypeError):
            raise SwapError("invalid hashlock")
        if len(he) != 32:
            raise SwapError("invalid ETH hashlock length")
        if len(hq) not in (32, 64):
            # M5: an empty/short QSC secret_hash must never reach a
            # lock, trusted or not.
            raise SwapError("invalid QSC hashlock length")
        if trusted:
            return
        if len(hq) == 32 and he == hq:
            return
        raise SwapError(
            "cannot verify that the QSC and ETH hashlocks use the same "
            "secret (QSC uses Keccak-512 and ETH uses SHA-256 after the "
            "QSC hash fork); use a maker that generated both hashes")

    def _check_rate(self, amount_eth_wei: int, amount_qsc_shor: int,
                    decimals: int, expected_rate) -> None:
        """Re-check the quoted price from an untrusted order.

        On profiles with require_expected_rate (mainnet) an accept
        without a quoted price is refused outright (M6): the maker
        must never lock at whatever ratio an order happens to carry.
        """
        if expected_rate is None:
            if getattr(self.cfg, "require_expected_rate", False):
                raise SwapError(
                    "maker accept requires a quoted expected_rate on "
                    "this network; refusing to lock at an unquoted "
                    "price")
            return
        try:
            want = Decimal(str(expected_rate))
            if want <= 0:
                raise ValueError("non-positive price")
            eth_human = (Decimal(int(amount_eth_wei)) /
                         (Decimal(10) ** int(decimals)))
            qsc_human = Decimal(int(amount_qsc_shor)) / SHOR_PER_QSC
            rate = eth_human / qsc_human
        except Exception:
            raise SwapError("invalid quoted price")
        if abs(rate - want) / want > Decimal("0.0001"):
            raise SwapError(
                "price %s does not match the quoted price %s"
                % (rate, want))

    def _verify_qsc_lock(self, qsc_lock_tx: str, record_b64: str | None,
                         expected_sender: str, expected_beneficiary: str,
                         amount: int,
                         secret_hash: bytes | None = None) -> str:
        """Verify a QSC lock against the on-chain create tx; return its record.

        ``record_b64`` is only a hint from the counterparty and is never
        trusted: the create_timelock tx is fetched from the QSC node by id
        and sender/beneficiary/amount/secret_hash/heights and the derived
        escrow are checked on that. Fails closed when the tx cannot be
        fetched or is not a confirmed create_timelock. The returned
        canonical record_b64 (built from the on-chain tx) is what callers
        must store and claim/refund with.
        """
        fetch = getattr(self.qsc, "fetch_create_lock", None)
        if fetch is None:
            raise SwapError(
                "QSC adapter cannot fetch the on-chain create tx; "
                "refusing to trust the supplied lock record")
        try:
            found = fetch(qsc_lock_tx)
        except Exception as exc:
            raise SwapError(
                f"QSC lock create tx could not be fetched: {exc}")
        if found is None:
            raise SwapError(
                "QSC lock create tx not found or not confirmed to the "
                "required depth on chain; wait for more confirmations")
        if int(getattr(found, "confirmations", 0) or 0) < \
                max(1, int(self.cfg.qsc_confirmations)):
            raise SwapError(
                "QSC lock has %s confirmations, need %s; wait for more "
                "confirmations before locking a counterleg or revealing "
                "the secret" % (found.confirmations,
                                self.cfg.qsc_confirmations))
        canonical_b64 = found.record_b64
        try:
            lock = decode_lock_record(canonical_b64)
        except Exception:
            raise SwapError("QSC lock create tx could not be parsed")
        if bytes(lock.timelock).hex() != str(qsc_lock_tx).lower():
            raise SwapError("QSC lock id does not match the create tx")
        if bytes(lock.sender).hex() != str(expected_sender).lower():
            raise SwapError("QSC lock sender mismatch")
        if bytes(lock.beneficiary).hex() != str(expected_beneficiary).lower():
            raise SwapError("QSC lock beneficiary mismatch")
        if int(lock.amount) != int(amount):
            raise SwapError("QSC lock amount mismatch")
        if secret_hash is not None and \
                bytes(lock.secret_hash) != bytes(secret_hash):
            raise SwapError("QSC lock secret_hash mismatch")
        if len(bytes(lock.escrow)) != 64 or not any(bytes(lock.escrow)):
            raise SwapError("QSC lock escrow is invalid")
        if int(lock.refund_height) <= int(lock.unlock_height):
            raise SwapError("QSC lock window is invalid")
        return canonical_b64

    # ---- confirmation depth / deadline margins (H1/H3) --------------
    def _eth_get_swap(self, hash_eth_hex: str, lock_tx: str | None = None):
        if lock_tx:
            try:
                return self.eth.get_swap(hash_eth_hex, lock_tx=lock_tx)
            except TypeError:
                pass  # adapter without lock_tx support; depth checked below
        return self.eth.get_swap(hash_eth_hex)

    def _require_eth_confirmed(self, swap, action: str) -> None:
        """Refuse to act against a shallow ETH counterparty lock (H1)."""
        need = max(1, int(self.cfg.eth_confirmations))
        if swap.status == "pending":
            raise SwapError(
                "ETH lock is pending confirmation depth (%s of %s "
                "confirmations); wait before %s"
                % (getattr(swap, "confirmations", None), need, action))
        depth = getattr(swap, "confirmations", None)
        if depth is not None and int(depth) < need:
            raise SwapError(
                "ETH lock has %s confirmations, need %s; wait before %s"
                % (depth, need, action))
        if depth is None and need > 1 and \
                int(getattr(self.eth, "confirmations", 0) or 0) < need:
            # Adapter neither reports depth nor enforces the configured
            # depth itself: fail closed rather than trust "open".
            raise SwapError(
                "ETH lock confirmation depth is unknown and the adapter "
                "does not enforce %s confirmations; refusing to %s"
                % (need, action))

    def _require_qsc_open_confirmed(self, info, action: str) -> None:
        """Refuse to act against a shallow QSC counterparty lock (H1)."""
        need = max(1, int(self.cfg.qsc_confirmations))
        if info.status == "pending":
            raise SwapError(
                "QSC lock is pending confirmation depth (%s of %s "
                "confirmations); wait before %s"
                % (getattr(info, "confirmations", None), need, action))
        depth = getattr(info, "confirmations", None)
        if depth is not None and int(depth) < need:
            raise SwapError(
                "QSC lock has %s confirmations, need %s; wait before %s"
                % (depth, need, action))

    def _check_eth_reveal_deadline(self, record: SwapRecord,
                                   eth_timeout: int) -> None:
        """Refuse an ETH secret-revealing claim too close to a deadline.

        A claim broadcast near the ETH timeout can revert (or land after
        it) while its secret sits in the mempool: the maker could then
        claim the QSC leg and refund the ETH leg. The QSC refund height
        must also leave the maker room to settle after seeing the reveal.
        Early claims are unaffected.
        """
        margin = eth_claim_margin_seconds(self.cfg)
        remaining = int(eth_timeout) - int(self.clock())
        if remaining <= margin:
            raise SwapError(
                "ETH claim deadline too close to reveal the secret "
                "safely (%ss left, need more than %ss); refusing to claim"
                % (remaining, margin))
        qsc_margin = qsc_claim_margin_blocks(self.cfg)
        height = self.qsc.height()
        if int(record.qsc_refund_height) - int(height) <= qsc_margin:
            raise SwapError(
                "QSC refund height too close to reveal the secret "
                "safely (%s blocks left, need more than %s); refusing "
                "to claim" % (int(record.qsc_refund_height) - int(height),
                              qsc_margin))

    def _check_qsc_reveal_deadline(self, record: SwapRecord, lock) -> None:
        """Refuse a QSC secret-revealing claim too close to a deadline.

        Near the QSC refund height a late/reorged claim still reveals the
        secret while the maker refunds QSC and claims ETH. Near the ETH
        timeout (QSC blocks slower than nominal stretch the window in
        wall-clock time) the maker may have no time to claim ETH after
        seeing the reveal, while the taker refunds ETH. Early claims are
        unaffected.
        """
        height = self.qsc.height()
        margin_blocks = qsc_claim_margin_blocks(self.cfg)
        if int(lock.refund_height) - int(height) <= margin_blocks:
            raise SwapError(
                "QSC refund height too close to reveal the secret "
                "safely (%s blocks left, need more than %s); refusing "
                "to claim" % (int(lock.refund_height) - int(height),
                              margin_blocks))
        margin = qsc_reveal_eth_margin_seconds(self.cfg)
        remaining = int(record.eth_timeout) - int(self.clock())
        if remaining <= margin:
            raise SwapError(
                "ETH deadline too close to reveal the secret safely "
                "(%ss left, need more than %ss); refusing to claim"
                % (remaining, margin))

    def _accept_qsc_heights(self, record: SwapRecord, lock) -> None:
        """The maker may move the QSC window forward, never back.

        The maker moves the window when the order waited past its planned
        heights. Keep the taker record in sync with the real lock. The
        moved window is bounded against the ETH timeout (H3): even if
        QSC blocks arrive slower than nominal, a claim in the last block
        before the refund height must still leave the maker time to
        claim the ETH leg, or the taker could claim QSC after refunding
        ETH. A window that cannot satisfy that is rejected, not synced.
        """
        unlock = int(lock.unlock_height)
        refund = int(lock.refund_height)
        if unlock < int(record.qsc_unlock_height) or \
                refund < int(record.qsc_refund_height):
            raise SwapError("QSC lock heights do not match the agreed plan")
        agreed_window = int(record.qsc_refund_height) - int(record.qsc_unlock_height)
        if refund - unlock < max(1, agreed_window // 2):
            raise SwapError("QSC lock claim window is too short")
        if refund - unlock <= qsc_claim_margin_blocks(self.cfg):
            raise SwapError(
                "QSC lock claim window leaves no safe reveal margin")
        if int(record.eth_timeout or 0) > 0:
            height = self.qsc.height()
            slow = slow_qsc_block_seconds(self.cfg)
            # Last-block claim inclusion (one slow block) plus the
            # maker's ETH settlement inclusion must fit before timeout.
            latest_safe = height + int(
                (int(record.eth_timeout) - int(self.clock())
                 - slow - eth_settle_margin_seconds(self.cfg)) // slow)
            if refund > latest_safe:
                raise SwapError(
                    "QSC lock refund height %s is too late against the "
                    "ETH deadline %s if QSC blocks run slow; refusing "
                    "to reveal the secret against this window"
                    % (refund, record.eth_timeout))
        if unlock != int(record.qsc_unlock_height) or \
                refund != int(record.qsc_refund_height):
            record.qsc_unlock_height = unlock
            record.qsc_refund_height = refund
            record.note("QSC lock window moved forward")

    # ---- maker accept idempotency -----------------------------------
    def _load_existing(self, hash_eth_hex: str) -> SwapRecord | None:
        """The stored record for this hashlock, or None.

        An unreadable record fails closed: proceeding could overwrite it
        (destroying a secret in a shared store) or double-lock.
        """
        try:
            return self.store.load(hash_eth_hex)
        except FileNotFoundError:
            return None
        except Exception as exc:
            raise SwapError(
                f"existing swap record is unreadable ({exc}); "
                "refusing to accept again")

    def _check_existing_matches(self, record: SwapRecord, direction: str,
                                hash_qsc_hex: str, taker_eth: str,
                                taker_qsc: str, amount_eth_wei: int,
                                amount_qsc_shor: int,
                                eth_token: str | None = None) -> None:
        """Reject a re-accept that does not describe the stored swap."""
        if record.role != "responder" or record.direction != direction:
            raise SwapError(
                "a swap record already exists for this hashlock; "
                "refusing to overwrite it")
        if (record.hash_qsc_hex.lower() != str(hash_qsc_hex).lower()
                or record.taker_eth.lower() != str(taker_eth).lower()
                or record.taker_qsc.lower() != str(taker_qsc).lower()
                or record.maker_eth.lower() != self.eth_key.address.lower()
                or record.maker_qsc.lower()
                != self.qsc_key.address.hex().lower()
                or int(record.amount_eth_wei) != int(amount_eth_wei)
                or int(record.amount_qsc_shor) != int(amount_qsc_shor)
                or (eth_token is not None
                    and record.eth_token.lower() != eth_token.lower())):
            raise SwapError(
                "swap already accepted with different terms; "
                "refusing to lock again")

    def _find_qsc_lock(self, sender_hex: str, beneficiary_hex: str,
                       amount: int, hash_qsc_hex: str):
        """Recover an existing QSC create lock, or None if there is none."""
        finder = getattr(self.qsc, "find_create_lock_tx", None)
        if finder is None:
            return None
        try:
            return finder(bytes.fromhex(sender_hex),
                          bytes.fromhex(beneficiary_hex), int(amount),
                          bytes.fromhex(hash_qsc_hex))
        except Exception:
            return None

    # ---- direction A: ETH -> QSC, taker (secret holder) -------------
    def taker_lock_eth(self, amount_eth_wei: int, amount_qsc_shor: int,
                       maker_eth: str, maker_qsc: str,
                       eth_token=None) -> SwapRecord:
        token = _norm_token(eth_token)
        symbol, _label, decimals, _min = self._asset(token)
        self._check_amounts(amount_eth_wei, amount_qsc_shor, token)
        secret = generate_secret()
        height = self.qsc.height()
        h_eth = eth_hashlock(secret)
        h_qsc = self._qsc_hash(secret, height)
        from .crypto import plan_timeouts_eth_to_qsc
        plan = plan_timeouts_eth_to_qsc(self.clock(), height, self.cfg)
        record = SwapRecord(
            id=h_eth.hex(), direction="eth_to_qsc", role="initiator",
            secret_hex=secret.hex(), hash_eth_hex=h_eth.hex(),
            hash_qsc_hex=h_qsc.hex(), amount_eth_wei=int(amount_eth_wei),
            amount_qsc_shor=int(amount_qsc_shor),
            taker_eth=self.eth_key.address, maker_eth=maker_eth,
            taker_qsc=self.qsc_key.address.hex(), maker_qsc=maker_qsc,
            qsc_unlock_height=plan.qsc_unlock_height,
            qsc_refund_height=plan.qsc_refund_height,
            eth_timeout=plan.eth_timeout, eth_token=token,
            eth_asset=symbol, eth_decimals=decimals)
        self.store.save(record)
        try:
            if token.lower() == NATIVE_TOKEN:
                tx = self.eth.lock_native(self.eth_key, record.hash_eth_hex,
                                          maker_eth, amount_eth_wei,
                                          plan.eth_timeout)
            else:
                tx = self.eth.lock_token(self.eth_key, record.hash_eth_hex,
                                         maker_eth, token, amount_eth_wei,
                                         plan.eth_timeout)
        except EthTxError as exc:
            if exc.purpose == "lock" and exc.tx_hash:
                # The lock tx was signed and sent, but the reply or the
                # receipt wait failed. Keep its hash and raw tx so the
                # worker can find or re-broadcast it.
                record.eth_lock_tx = exc.tx_hash
                record.eth_lock_raw = exc.raw_hex
                record.note("eth lock submission unconfirmed")
            else:
                record.status = "failed"
                record.note(f"eth lock failed: {exc}")
            self.store.save(record)
            raise
        except Exception as exc:
            record.status = "failed"
            record.note(f"eth lock failed: {exc}")
            self.store.save(record)
            raise
        record.eth_lock_tx = tx
        self._sync_garden_terms(record)
        if self._accept_expiry():
            record.accept_expires_at = int(self.clock()) + \
                self._accept_expiry()
        record.note("eth locked")
        self.store.save(record)
        return record

    def _taker_secret(self, record: SwapRecord,
                      secret_hex: str | None) -> bytes:
        """Return the swap secret; accept one from the browser at claim time."""
        if record.secret_hex:
            return bytes.fromhex(record.secret_hex)
        given = str(secret_hex or "").strip().lower().removeprefix("0x")
        try:
            secret = bytes.fromhex(given)
        except ValueError:
            secret = b""
        if len(secret) != 32:
            raise SwapError("the swap secret from your browser is needed "
                            "to claim")
        if eth_hashlock(secret).hex() != record.hash_eth_hex.lower():
            raise SwapError("the swap secret does not match this swap")
        qsc_h = qsc_secret_hash(secret, None, self.cfg.qsc_keccak512_height)
        if (qsc_h.hex() != record.hash_qsc_hex.lower()
                and sha256_bytes(secret).hex() != record.hash_qsc_hex.lower()):
            raise SwapError("the swap secret does not match this swap")
        record.secret_hex = secret.hex()
        self.store.save(record)
        return secret

    # ---- direction A: taker ETH actions signed by a browser wallet ---
    def taker_prepare_eth_lock(self, amount_eth_wei: int,
                               amount_qsc_shor: int, maker_eth: str,
                               maker_qsc: str,
                               taker_eth: str,
                               taker_qsc: str | None = None,
                               eth_token=None, hashes=None
                               ) -> tuple[SwapRecord, dict]:
        """Build the ETH-side lock record and the unsigned lock request."""
        token = _norm_token(eth_token)
        symbol, _label, decimals, _min = self._asset(token)
        self._check_amounts(amount_eth_wei, amount_qsc_shor, token)
        height = self.qsc.height()
        if hashes is None:
            secret = generate_secret()
            secret_hex = secret.hex()
            h_eth = eth_hashlock(secret)
            h_qsc = self._qsc_hash(secret, height)
        else:
            secret_hex = ""
            h_eth = bytes.fromhex(hashes[0])
            h_qsc = bytes.fromhex(hashes[1])
            # Server-authoritative: in the SHA-256 regime a mismatched
            # client-supplied pair is refused here, before the taker
            # locks anything, whatever the browser computed. Below
            # activation this only checks hash lengths; the webapp's
            # mainnet trusted-hash-link guard decides acceptance.
            self._verify_hash_link(h_eth.hex(), h_qsc.hex(),
                                   trusted=True)
        from .crypto import plan_timeouts_eth_to_qsc
        plan = plan_timeouts_eth_to_qsc(self.clock(), height, self.cfg)
        record = SwapRecord(
            id=h_eth.hex(), direction="eth_to_qsc", role="initiator",
            secret_hex=secret_hex, hash_eth_hex=h_eth.hex(),
            hash_qsc_hex=h_qsc.hex(), amount_eth_wei=int(amount_eth_wei),
            amount_qsc_shor=int(amount_qsc_shor),
            taker_eth=taker_eth, maker_eth=maker_eth,
            taker_qsc=taker_qsc or self.qsc_key.address.hex(), maker_qsc=maker_qsc,
            qsc_unlock_height=plan.qsc_unlock_height,
            qsc_refund_height=plan.qsc_refund_height,
            eth_timeout=plan.eth_timeout, eth_token=token,
            eth_asset=symbol, eth_decimals=decimals)
        self.store.save(record)
        request = self.eth.lock_request(record.hash_eth_hex, maker_eth,
                                        int(amount_eth_wei), plan.eth_timeout,
                                        token=token, owner=taker_eth)
        self._sync_garden_terms(record)
        if self._accept_expiry():
            record.accept_expires_at = int(self.clock()) + \
                self._accept_expiry()
        self.store.save(record)
        return record, request

    def taker_mark_eth_lock(self, record: SwapRecord, tx_hash: str) -> SwapRecord:
        """Confirm an ETH lock sent by the taker's browser wallet.

        Bookkeeping only: a shallow ("pending") lock may be recorded;
        confirmation depth is enforced before the maker locks the
        counterleg, not here.
        """
        swap = self._eth_get_swap(record.hash_eth_hex, tx_hash)
        if swap.status not in ("open", "pending"):
            raise SwapError(f"ETH lock is {swap.status}, not open")
        if swap.initiator.lower() != record.taker_eth.lower():
            raise SwapError("ETH lock initiator does not match the browser wallet")
        if swap.recipient.lower() != record.maker_eth.lower():
            raise SwapError("ETH lock recipient mismatch")
        if swap.token.lower() != record.eth_token.lower():
            raise SwapError("ETH lock is not the agreed token")
        if int(swap.amount) != int(record.amount_eth_wei):
            raise SwapError("ETH lock amount mismatch")
        record.eth_lock_tx = tx_hash
        record.eth_lock_raw = None
        self._sync_eth_anchor(record, swap)
        record.note("eth locked")
        self.store.save(record)
        return record

    def taker_prepare_eth_claim(self, record: SwapRecord,
                                secret_hex: str | None = None) -> dict:
        """Unsigned claim request for the taker's browser wallet."""
        self._restore_garden_entry(record)
        swap = self._eth_get_swap(record.hash_eth_hex, record.eth_lock_tx)
        if swap.status == "claimed":
            raise SwapError("ETH swap is already claimed")
        self._require_eth_confirmed(swap, "revealing the secret")
        if swap.status != "open":
            raise SwapError(f"ETH swap is {swap.status}, cannot claim")
        if swap.recipient.lower() != record.taker_eth.lower():
            raise SwapError("ETH swap recipient mismatch")
        if swap.initiator.lower() != record.maker_eth.lower():
            raise SwapError("ETH swap initiator mismatch")
        if swap.token.lower() != record.eth_token.lower():
            raise SwapError("ETH swap is not the agreed token")
        if int(swap.amount) != int(record.amount_eth_wei):
            raise SwapError("ETH swap amount mismatch")
        if int(swap.timeout) <= int(self.clock()):
            raise SwapError("ETH swap already timed out")
        self._check_eth_reveal_deadline(record, int(swap.timeout))
        record.eth_timeout = int(swap.timeout)
        self.store.save(record)
        secret = self._taker_secret(record, secret_hex)
        return self.eth.claim_request(record.hash_eth_hex, secret.hex(),
                                      from_addr=record.taker_eth)

    def _check_eth_settle_tx(self, record: SwapRecord, tx_hash: str,
                             kind: str) -> dict:
        """Verify a settle tx's contents; return depth/time facts.

        Fails closed when the adapter cannot verify contents: an
        unverified tx hash must never mark a swap settled (M3).
        """
        checker = getattr(self.eth, "check_settle_tx", None)
        if checker is None:
            raise SwapError(
                "ETH adapter cannot verify settle transaction "
                "contents; refusing to mark the swap settled")
        try:
            info = checker(tx_hash, record.taker_eth,
                           record.hash_eth_hex, kind)
        except Exception as exc:
            raise SwapError(
                f"ETH {kind} transaction does not match this swap: {exc}")
        return info if isinstance(info, dict) else {}

    def _mark_eth_settle(self, record: SwapRecord, tx_hash: str,
                         kind: str) -> SwapRecord:
        """Mark a browser ETH claim/refund only after verification.

        Checks (M3): the on-chain swap matches the record, the tx
        contents are this swap's claim/refund (adapter), the tx is
        mined/successful, its block time respects the timeout, and
        it has reached the configured confirmation depth. A valid
        but shallow tx is recorded as pending_confirmation (the
        worker re-marks it at depth) instead of complete/refunded.
        """
        self._restore_garden_entry(record)
        tx_field = "eth_claim_tx" if kind == "claim" else "eth_refund_tx"
        terminal = "complete" if kind == "claim" else "refunded"
        if record.status == terminal and getattr(record, tx_field):
            if getattr(record, tx_field).lower() == str(tx_hash).lower():
                return record
            raise SwapError(f"ETH swap is already {terminal}")
        swap = self.eth.get_swap(record.hash_eth_hex)
        want_status = "claimed" if kind == "claim" else "refunded"
        # Contents first: even when the swap status lags, a verified
        # mined tx can be recorded as pending; an unverified hash
        # is rejected whatever the status says.
        info = self._check_eth_settle_tx(record, tx_hash, kind)
        if swap.status != want_status:
            setattr(record, tx_field, tx_hash)
            return self._pending_confirmation(
                record,
                f"ETH {kind} tx verified but swap status is "
                f"{swap.status}, not {want_status} yet; waiting for "
                "the chain/index to catch up")
        if kind == "claim":
            if swap.recipient.lower() != record.taker_eth.lower():
                raise SwapError("ETH swap recipient mismatch")
            if swap.initiator.lower() != record.maker_eth.lower():
                raise SwapError("ETH swap initiator mismatch")
        else:
            if swap.initiator.lower() != record.taker_eth.lower():
                raise SwapError("ETH swap initiator mismatch")
            if swap.recipient.lower() != record.maker_eth.lower():
                raise SwapError("ETH swap recipient mismatch")
        if swap.token.lower() != record.eth_token.lower():
            raise SwapError("ETH swap is not the agreed token")
        if int(swap.amount) != int(record.amount_eth_wei):
            raise SwapError("ETH swap amount mismatch")
        timeout = int(swap.timeout or record.eth_timeout or 0)
        block_ts = info.get("block_timestamp")
        if block_ts is not None and timeout:
            if kind == "claim" and int(block_ts) > timeout:
                raise SwapError(
                    "ETH claim was mined after the swap timeout")
            if kind == "refund" and int(block_ts) < timeout:
                raise SwapError(
                    "ETH refund was mined before the swap timeout")
        elif kind == "refund" and timeout and \
                int(self.clock()) < timeout:
            setattr(record, tx_field, tx_hash)
            return self._pending_confirmation(
                record,
                "ETH refund tx verified but the local clock is "
                "before the swap timeout; waiting to confirm the "
                "timeout has passed")
        depths = [int(d) for d in (getattr(swap, "confirmations", None),
                                   info.get("confirmations"))
                  if d is not None]
        need = max(1, int(self.cfg.eth_confirmations))
        if not depths and need > 1:
            raise SwapError(
                "ETH settle confirmation depth is unknown; refusing "
                "to mark the swap settled")
        depth = min(depths) if depths else 1
        setattr(record, tx_field, tx_hash)
        if depth < need:
            return self._pending_confirmation(
                record,
                f"ETH {kind} has {depth} of {need} confirmations; "
                "waiting for confirmation depth before marking "
                f"the swap {terminal}")
        record.status = terminal
        self._clear_settle(record)
        record.note(f"eth {kind}ed" if kind == "claim" else "eth refunded")
        self.store.save(record)
        return record

    def taker_mark_eth_claim(self, record: SwapRecord,
                             tx_hash: str) -> SwapRecord:
        return self._mark_eth_settle(record, tx_hash, "claim")

    def taker_prepare_eth_refund(self, record: SwapRecord) -> dict:
        """Unsigned refund request for the taker's browser wallet."""
        self._restore_garden_entry(record)
        swap = self.eth.get_swap(record.hash_eth_hex)
        if swap.status == "refunded":
            raise SwapError("ETH swap is already refunded")
        if swap.status not in ("open", "pending"):
            raise SwapError(f"ETH swap is {swap.status}, cannot refund")
        if not self._eth_refund_ready(swap):
            raise SwapError("ETH refund timeout not reached")
        return self.eth.refund_request(record.hash_eth_hex,
                                       from_addr=record.taker_eth)

    def taker_mark_eth_refund(self, record: SwapRecord,
                              tx_hash: str) -> SwapRecord:
        return self._mark_eth_settle(record, tx_hash, "refund")

    def taker_claim_qsc(self, record: SwapRecord, qsc_lock_tx: str,
                        qsc_record_b64: str) -> SwapRecord:
        # Verify on chain before revealing the secret in a claim tx; the
        # supplied blob is only a hint, the canonical record is used below.
        qsc_record_b64 = self._verify_qsc_lock(
            qsc_lock_tx, qsc_record_b64, record.maker_qsc,
            record.taker_qsc, record.amount_qsc_shor,
            bytes.fromhex(record.hash_qsc_hex))
        if record.qsc_claim_tx:
            raise SwapError("QSC is already claimed")
        lock = decode_lock_record(qsc_record_b64)
        self._accept_qsc_heights(record, lock)
        info = self.qsc.lock_status(qsc_lock_tx, from_height=1,
                                    record_b64=qsc_record_b64)
        if info.status == "claimed":
            raise SwapError("QSC is already claimed")
        if info.status == "refunded":
            raise SwapError("QSC lock is refunded")
        self._require_qsc_open_confirmed(info, "revealing the secret")
        if info.status != "open":
            raise SwapError(f"QSC lock is {info.status}, cannot claim")
        height = self.qsc.height()
        if height < int(lock.unlock_height):
            raise SwapError("QSC claim window has not opened yet")
        if height >= int(lock.refund_height):
            raise SwapError("QSC claim window has closed")
        self._check_qsc_reveal_deadline(record, lock)
        record.qsc_lock_tx = qsc_lock_tx
        record.qsc_lock_record_b64 = qsc_record_b64
        self.store.save(record)
        tx = self.qsc.claim_lock(self.qsc_key, qsc_lock_tx, qsc_record_b64,
                                 record.secret)
        record.qsc_claim_tx = tx
        record.status = "complete"
        record.note("qsc claimed")
        self.store.save(record)
        return record

    def _eth_refund_ready(self, swap) -> bool:
        """True when the wall clock is past the ETH swap timeout.

        The contract checks the timestamp of the block that includes the
        refund. Do not wait for a newer block to exist first: on a quiet or
        paused chain no block is mined, and the refund would never open.
        """
        return int(self.clock()) >= int(swap.timeout)

    def taker_refund_eth(self, record: SwapRecord) -> SwapRecord:
        self._restore_garden_entry(record)
        swap = self.eth.get_swap(record.hash_eth_hex)
        if swap.status == "refunded":
            record.status = "refunded"
            self.store.save(record)
            return record
        if swap.status not in ("open", "pending"):
            raise SwapError(f"ETH swap is {swap.status}, cannot refund")
        if not self._eth_refund_ready(swap):
            raise SwapError("ETH refund timeout not reached")
        tx = self.eth.refund(self.eth_key, record.hash_eth_hex)
        record.eth_refund_tx = tx
        record.status = "refunded"
        record.note("eth refunded")
        self.store.save(record)
        return record

    # ---- direction A: ETH -> QSC, maker (responder) -----------------
    def _topup_cap(self) -> int:
        cap = max(0, int(self.cfg.gas_topup_shor))
        hard = int(getattr(self.cfg, "gas_topup_max_shor", 0) or 0)
        return min(cap, hard) if hard else cap

    def qsc_claim_topup_checked(self, taker_qsc: str) -> int | None:
        """Claim-fee shortfall, or None when it cannot be verified.

        M7: an unreadable balance/fee estimate must defer the top-up,
        not send the full cap unconditionally to a taker who may
        already have the fee (or may abandon the swap).
        """
        cap = self._topup_cap()
        if cap <= 0:
            return 0
        estimator = getattr(self.qsc, "claim_fee_estimate", None)
        if estimator is None:
            needed = cap
        else:
            try:
                needed = max(0, int(estimator()))
            except Exception:
                return None
        needed = min(needed, cap)
        if needed <= 0:
            return 0
        try:
            balance = int(self.qsc.balance(bytes.fromhex(taker_qsc)))
        except Exception:
            return None
        return max(0, needed - balance)

    def qsc_claim_topup(self, taker_qsc: str) -> int:
        """QSC amount the taker still needs for the claim fee.

        Returns 0 when the taker already has enough QSC. The amount is at
        most the configured gas top-up cap. Legacy int contract for
        callers that already verified both legs; the engine's own
        top-up path uses qsc_claim_topup_checked and defers on None.
        """
        checked = self.qsc_claim_topup_checked(taker_qsc)
        return self._topup_cap() if checked is None else checked

    def _maker_qsc_topup(self, record: SwapRecord) -> SwapRecord:
        """Send the taker claim-fee top-up once; retry-safe.

        Only when verified/needed (M7): both legs open, the QSC
        claim window reached (unless configured otherwise), and a
        verified fee shortfall. Anything unverifiable defers to the
        next worker poll instead of paying out unconditionally.
        """
        if record.gas_topup_tx or record.gas_topup_skipped:
            return record
        if record.terminal:
            return record
        if getattr(self.cfg, "gas_topup_delay_until_unlock", True) and \
                self.qsc.height() < int(record.qsc_unlock_height):
            return record  # not claimable yet; worker retries at unlock
        if self.qsc.height() >= int(record.qsc_refund_height):
            record.gas_topup_skipped = True
            record.note("claim window closed; no gas top-up sent")
            self.store.save(record)
            return record
        # Verify both legs are still open before paying anything.
        try:
            swap = self._eth_get_swap(record.hash_eth_hex,
                                      record.eth_lock_tx)
        except Exception:
            return record
        if swap.status in ("claimed", "refunded", "none"):
            record.gas_topup_skipped = True
            record.note(f"ETH leg is {swap.status}; no gas top-up")
            self.store.save(record)
            return record
        if swap.status != "open":
            return record  # pending/unknown: defer, do not pay yet
        if record.qsc_lock_tx:
            try:
                info = self.qsc.lock_status(
                    record.qsc_lock_tx, from_height=1,
                    record_b64=record.qsc_lock_record_b64)
            except Exception:
                return record
            if info.status in ("claimed", "refunded"):
                record.gas_topup_skipped = True
                record.note(f"QSC leg is {info.status}; no gas top-up")
                self.store.save(record)
                return record
            if info.status != "open":
                return record
        topup_amount = self.qsc_claim_topup_checked(record.taker_qsc)
        if topup_amount is None:
            return record  # unverified shortfall: defer
        if topup_amount <= 0:
            record.gas_topup_skipped = True
            record.note("taker has enough QSC for the claim fee")
            self.store.save(record)
            return record
        try:
            topup = self.qsc.transfer(
                self.qsc_key, bytes.fromhex(record.taker_qsc), topup_amount)
        except Exception as exc:
            # The lock is on chain; the worker retries the top-up while the
            # claim window is open.
            record.note(f"qsc gas top-up pending: {exc}")
            self.store.save(record)
            return record
        record.gas_topup_tx = topup
        record.note("qsc gas top-up sent")
        self.store.save(record)
        return record

    def maker_lock_qsc(self, hash_eth_hex: str, hash_qsc_hex: str,
                       taker_eth: str, taker_qsc: str, amount_eth_wei: int,
                       amount_qsc_shor: int, unlock_height: int,
                       refund_height: int, trusted_hash_link: bool = False,
                       expected_rate=None, eth_lock_tx: str | None = None,
                       auto_accept: bool = False) -> SwapRecord:
        """Accept direction A idempotently: never lock QSC twice.

        A retry/double-accept for the same hashlock returns the existing
        record (recovering the lock from chain after a lost reply) instead
        of creating a second lock the same secret could also claim.
        """
        with self._accept_lock(hash_eth_hex):
            return self._maker_lock_qsc(
                hash_eth_hex, hash_qsc_hex, taker_eth, taker_qsc,
                amount_eth_wei, amount_qsc_shor, unlock_height,
                refund_height, trusted_hash_link, expected_rate, eth_lock_tx,
                auto_accept)

    def _maker_lock_qsc(self, hash_eth_hex, hash_qsc_hex, taker_eth,
                        taker_qsc, amount_eth_wei, amount_qsc_shor,
                        unlock_height, refund_height, trusted_hash_link,
                        expected_rate, eth_lock_tx,
                        auto_accept=False) -> SwapRecord:
        self._check_qsc_address(taker_qsc, "taker QSC address")
        self._check_eth_address(taker_eth, "taker ETH address")
        existing = self._load_existing(hash_eth_hex)
        if existing is not None:
            self._check_existing_matches(
                existing, "eth_to_qsc", hash_qsc_hex, taker_eth, taker_qsc,
                amount_eth_wei, amount_qsc_shor)
            if existing.qsc_lock_tx:
                self._release_reservation({'swap_id': existing.id})
                return self._maker_qsc_topup(existing)
            found = self._find_qsc_lock(
                existing.maker_qsc, taker_qsc, amount_qsc_shor, hash_qsc_hex)
            if found is not None:
                lock_id, hint_b64 = found
                canonical = self._verify_qsc_lock(
                    lock_id, hint_b64, existing.maker_qsc, taker_qsc,
                    amount_qsc_shor, bytes.fromhex(hash_qsc_hex))
                lock = decode_lock_record(canonical)
                existing.qsc_lock_tx = lock_id
                existing.qsc_lock_record_b64 = canonical
                existing.qsc_unlock_height = int(lock.unlock_height)
                existing.qsc_refund_height = int(lock.refund_height)
                existing.qsc_lock_unconfirmed = False
                existing.note("qsc lock found on chain")
                self.store.save(existing)
                self._release_reservation({'swap_id': existing.id})
                return self._maker_qsc_topup(existing)
            if existing.qsc_lock_unconfirmed:
                # A previous submission may still land; locking again could
                # double-lock. The worker keeps recovering via the finder.
                raise SwapError(
                    "previous QSC lock submission is unconfirmed and no "
                    "lock was found on chain yet; refusing to lock again")
            # Record saved but never submitted (crash before create_lock)
            # and no lock on chain: fall through and lock, reusing it.
        swap = self._eth_get_swap(hash_eth_hex, eth_lock_tx)
        token = _norm_token(swap.token)
        symbol, _label, decimals, _min = self._asset(token)
        self._check_amounts(amount_eth_wei, amount_qsc_shor, token)
        # H1: never lock the QSC counterleg against an ETH lock a reorg
        # could still erase.
        self._require_eth_confirmed(swap, "locking the QSC counterleg")
        if swap.status != "open":
            raise SwapError(f"ETH swap is {swap.status}, not open")
        if swap.initiator.lower() != taker_eth.lower():
            raise SwapError("ETH swap initiator mismatch")
        if swap.recipient.lower() != self.eth_key.address.lower():
            raise SwapError("ETH swap recipient is not this maker")
        if swap.token.lower() != token.lower():
            raise SwapError("ETH swap token mismatch")
        if int(swap.amount) != int(amount_eth_wei):
            raise SwapError("ETH swap amount mismatch")
        if int(self.clock()) >= int(swap.timeout):
            raise SwapError("ETH lock already timed out")
        if existing is None:
            # No stored record (e.g. store lost after locking): recover an
            # existing maker lock for this hashlock instead of re-locking.
            found = self._find_qsc_lock(
                self.qsc_key.address.hex(), taker_qsc, amount_qsc_shor,
                hash_qsc_hex)
            if found is not None:
                lock_id, hint_b64 = found
                canonical = self._verify_qsc_lock(
                    lock_id, hint_b64, self.qsc_key.address.hex(), taker_qsc,
                    amount_qsc_shor, bytes.fromhex(hash_qsc_hex))
                lock = decode_lock_record(canonical)
                record = SwapRecord(
                    id=hash_eth_hex, direction="eth_to_qsc", role="responder",
                    secret_hex="", hash_eth_hex=hash_eth_hex,
                    hash_qsc_hex=hash_qsc_hex,
                    amount_eth_wei=int(amount_eth_wei),
                    amount_qsc_shor=int(amount_qsc_shor), taker_eth=taker_eth,
                    maker_eth=self.eth_key.address, taker_qsc=taker_qsc,
                    maker_qsc=self.qsc_key.address.hex(),
                    qsc_unlock_height=int(lock.unlock_height),
                    qsc_refund_height=int(lock.refund_height),
                    eth_timeout=int(swap.timeout), eth_token=token,
                    eth_asset=symbol, eth_decimals=decimals)
                record.eth_lock_tx = eth_lock_tx
                record.qsc_lock_tx = lock_id
                record.qsc_lock_record_b64 = canonical
                record.note("qsc lock found on chain")
                self.store.save(record)
                self._release_reservation({'swap_id': record.id})
                return self._maker_qsc_topup(record)
        # M7 griefing controls for a new lock (recovery above exempt).
        self._check_auto_accept(auto_accept)
        self._check_eth_lock_age(int(swap.timeout))
        self._check_per_user_open(taker_eth, taker_qsc, hash_eth_hex)
        self._verify_hash_link(hash_eth_hex, hash_qsc_hex, trusted_hash_link)
        self._check_rate(amount_eth_wei, amount_qsc_shor, decimals,
                         expected_rate)
        self._check_maker_caps(amount_eth_wei, amount_qsc_shor, token)
        if int(refund_height) <= int(unlock_height):
            raise SwapError("invalid QSC lock heights")
        height = self.qsc.height()
        # Cap the supplied QSC window (M7): a far-future unlock/refund
        # would lock maker QSC for an excessive option period. A
        # window in the past is moved forward below, not rejected.
        max_window = blocks_for_seconds(
            self._max_t2(), self.cfg.qsc_block_interval,
            self.cfg.qsc_confirm_margin_blocks)
        if int(unlock_height) - int(height) > max_window or \
                int(refund_height) - int(height) > max_window or \
                int(refund_height) - int(unlock_height) > max_window:
            raise SwapError(
                "QSC lock window is excessive; refusing to lock "
                "maker QSC for that long")
        # A QSC lock must open above the block that includes it. If the order
        # waited past its planned claim height, move the window forward
        # instead of rejecting the order forever.
        unlock_height = max(int(unlock_height), height + 4)
        min_refund = height + blocks_for_seconds(
            self.cfg.t2_seconds, self.cfg.qsc_block_interval,
            self.cfg.qsc_confirm_margin_blocks) - 1
        refund_height = max(int(refund_height), min_refund, unlock_height + 1)
        # The taker can claim QSC up to refund_height. After that claim the
        # maker must still claim the ETH side before the ETH lock expires.
        # Refuse to lock QSC when the ETH lock ends too soon, estimating
        # QSC block time at the slow-block rate (H3): slower-than-nominal
        # blocks stretch the claim window towards the ETH deadline.
        slow = slow_qsc_block_seconds(self.cfg)
        need_seconds = ((int(refund_height) - int(height) + 1) * slow
                        + eth_settle_margin_seconds(self.cfg))
        if int(swap.timeout) - int(self.clock()) < need_seconds:
            raise SwapError(
                "ETH lock expires too soon to lock QSC safely")
        if existing is not None:
            record = existing
            record.qsc_unlock_height = int(unlock_height)
            record.qsc_refund_height = int(refund_height)
            record.eth_timeout = int(swap.timeout)
            record.eth_token = token
            record.eth_asset = symbol
            record.eth_decimals = decimals
            if eth_lock_tx:
                record.eth_lock_tx = eth_lock_tx
        else:
            record = SwapRecord(
                id=hash_eth_hex, direction="eth_to_qsc", role="responder",
                secret_hex="", hash_eth_hex=hash_eth_hex,
                hash_qsc_hex=hash_qsc_hex, amount_eth_wei=int(amount_eth_wei),
                amount_qsc_shor=int(amount_qsc_shor), taker_eth=taker_eth,
                maker_eth=self.eth_key.address, taker_qsc=taker_qsc,
                maker_qsc=self.qsc_key.address.hex(),
                qsc_unlock_height=int(unlock_height),
                qsc_refund_height=int(refund_height),
                eth_timeout=int(swap.timeout), eth_token=token,
                eth_asset=symbol, eth_decimals=decimals)
            record.eth_lock_tx = eth_lock_tx
        # M6: atomically reserve the QSC inventory before locking, so
        # concurrent accepts cannot race the same balance. Released
        # once the lock is recorded (balance then excludes it); kept
        # until TTL when the submission outcome is unconfirmed.
        self._sync_eth_anchor(record, swap)
        if self._accept_expiry():
            record.accept_expires_at = int(swap.timeout) - (
                int(self.cfg.t1_seconds) - self._accept_expiry())
        reservation = self._acquire_reservation(
            record.id, "qsc", int(amount_qsc_shor),
            self._maker_balance("qsc"),
            owner_eth=taker_eth, owner_qsc=taker_qsc)
        try:
            self.store.save(record)
            try:
                lock_id, record_b64 = self.qsc.create_lock(
                    self.qsc_key, bytes.fromhex(taker_qsc),
                    amount_qsc_shor, unlock_height, refund_height,
                    bytes.fromhex(hash_qsc_hex))
            except QscRejectedError:
                # A clear node rejection: no QSC is locked on chain.
                # Remove the record so the order can be accepted again.
                self.store.delete(record.id)
                raise
            except Exception as exc:
                # Timeout or transport error: the node may have
                # accepted the lock before the reply was lost. Keep
                # the record (and the inventory reservation) as
                # unconfirmed so the worker/retry can find the lock
                # with find_create_lock_tx instead of locking again.
                reservation["keep"] = True
                record.qsc_lock_unconfirmed = True
                record.note(f"qsc lock submission unconfirmed: {exc}")
                self.store.save(record)
                raise
            record.qsc_lock_tx = lock_id
            record.qsc_lock_record_b64 = record_b64
            record.qsc_lock_unconfirmed = False
            record.note("qsc locked")
            self.store.save(record)
            return self._maker_qsc_topup(record)
        finally:
            self._release_reservation(reservation)

    def maker_settle_a(self, record: SwapRecord) -> SwapRecord:
        """Settle direction A, surfacing stuck states (M4).

        Never silently falls through: a claimed lock with no usable
        secret, an unknown lock at refund height, or a failed claim
        sets settle_state/settle_alert on the record (visible in
        views/logs), keeps it non-terminal, and the next poll retries
        recovery. Returns the record instead of raising for chain
        states the worker can retry.
        """
        if record.status in ("complete", "refunded"):
            return record
        self._restore_garden_entry(record)
        try:
            return self._maker_settle_a(record)
        except Exception as exc:
            log.warning("maker settle A %s failed: %s",
                        record.id[:12], exc)
            return self._flag_settle(
                record, "needs_attention",
                f"maker settlement could not progress "
                f"({type(exc).__name__}); will retry")

    def _maker_settle_a(self, record: SwapRecord) -> SwapRecord:
        if not record.qsc_lock_tx:
            return self._flag_settle(
                record, "needs_attention",
                "QSC lock tx is not recorded yet; waiting for lock "
                "recovery before settlement")
        info = self.qsc.lock_status(record.qsc_lock_tx, from_height=1,
                                    record_b64=record.qsc_lock_record_b64)
        if info.status == "claimed":
            secret_hex = info.secret_hex
            if not secret_hex and info.tx_hash:
                fn = getattr(self.qsc, "spend_secret", None)
                if fn is not None:
                    try:
                        secret_hex = fn(info.tx_hash, record.qsc_lock_tx)
                    except Exception:
                        secret_hex = None
            if not secret_hex and record.secret_hex:
                secret_hex = record.secret_hex
            if not secret_hex:
                return self._flag_settle(
                    record, "claimed_no_secret",
                    "QSC lock is claimed but no secret is available "
                    "from the node yet; cannot claim the ETH leg, "
                    "will keep retrying secret recovery")
            try:
                secret = bytes.fromhex(
                    str(secret_hex).removeprefix("0x"))
            except ValueError:
                secret = b""
            if eth_hashlock(secret) != bytes.fromhex(record.hash_eth_hex):
                return self._flag_settle(
                    record, "needs_attention",
                    "revealed secret does not match the ETH hashlock; "
                    "refusing to claim, manual review needed")
            if record.qsc_lock_record_b64:
                qsc_record = decode_lock_record(record.qsc_lock_record_b64)
                expected_qsc = bytes(qsc_record.secret_hash)
            else:
                expected_qsc = bytes.fromhex(record.hash_qsc_hex)
            if expected_qsc != bytes.fromhex(record.hash_qsc_hex):
                return self._flag_settle(
                    record, "needs_attention",
                    "QSC lock record hashlock mismatch; manual "
                    "review needed")
            if (qsc_secret_hash(secret, None, self.cfg.qsc_keccak512_height)
                    != expected_qsc and
                    sha256_bytes(secret) != expected_qsc):
                return self._flag_settle(
                    record, "needs_attention",
                    "revealed secret does not match the QSC hashlock; "
                    "refusing to claim, manual review needed")
            # Secret is public on chain now; persist it before the
            # ETH claim so a crash cannot lose the recovery path.
            record.secret_hex = secret.hex()
            swap = self.eth.get_swap(record.hash_eth_hex)
            if swap.status == "claimed":
                depth = getattr(swap, "confirmations", None)
                need = max(1, int(self.cfg.eth_confirmations))
                if depth is not None and int(depth) < need:
                    return self._pending_confirmation(
                        record,
                        f"ETH claim has {depth} of {need} "
                        "confirmations; waiting for depth")
                record.status = "complete"
                self._clear_settle(record)
                record.note("eth claimed")
                self.store.save(record)
                return record
            if swap.status in ("refunded", "none", "unknown"):
                return self._flag_settle(
                    record, "needs_attention",
                    f"QSC leg was claimed but the ETH leg is "
                    f"{swap.status}; cannot settle automatically, "
                    "manual review needed")
            try:
                tx = self.eth.claim(self.eth_key, record.hash_eth_hex,
                                    secret.hex())
            except EthTxError as exc:
                if exc.tx_hash:
                    record.eth_claim_tx = exc.tx_hash
                    record.eth_claim_raw = exc.raw_hex
                return self._flag_settle(
                    record, "needs_attention",
                    "ETH claim submission is unconfirmed; will "
                    "check the chain and retry")
            except Exception:
                return self._flag_settle(
                    record, "needs_attention",
                    "ETH claim failed; will check the chain and retry")
            record.eth_claim_tx = tx
            record.eth_claim_raw = None
            record.status = "complete"
            self._clear_settle(record)
            record.note("eth claimed")
            self.store.save(record)
            return record
        if info.status == "pending":
            if self.qsc.height() >= int(record.qsc_refund_height):
                return self._flag_settle(
                    record, "needs_attention",
                    "QSC lock is still pending confirmation at the "
                    "refund height; will keep checking")
            return self._normal_wait(record)
        if info.status == "open" and \
                self.qsc.height() < int(record.qsc_refund_height):
            # Delayed gas top-up (M7): pay it now that the claim
            # window is open and both legs verified open inside.
            record = self._maker_qsc_topup(record)
            return self._normal_wait(record)
        if info.status in ("open", "unknown") and \
                self.qsc.height() >= int(record.qsc_refund_height):
            if info.status == "open":
                try:
                    tx = self.qsc.refund_lock(
                        self.qsc_key, record.qsc_lock_tx,
                        record.qsc_lock_record_b64)
                except Exception:
                    return self._flag_settle(
                        record, "needs_attention",
                        "QSC refund at refund height failed; "
                        "will retry")
                record.qsc_refund_tx = tx
                record.status = "refunded"
                self._clear_settle(record)
                record.note("qsc refunded")
                self.store.save(record)
                return record
            # unknown at refund height: never silent forever. Flag,
            # retry the status read each poll, and periodically probe
            # with a refund (the node rejects it if the lock was in
            # fact claimed/refunded; it succeeds if the lock is open
            # but the index is broken). A fetchable create tx proves
            # the lock exists and justifies probing immediately.
            record = self._flag_settle(
                record, "unknown_at_refund",
                "QSC lock status is unknown at the refund height; "
                "retrying status reads and refund recovery")
            threshold = max(1, int(getattr(
                self.cfg, "stuck_settle_max_attempts", 5) or 5))
            probe = record.settle_attempts % threshold == 0
            if not probe and record.settle_attempts == 1:
                fetch = getattr(self.qsc, "fetch_create_lock", None)
                if fetch is not None:
                    try:
                        probe = fetch(record.qsc_lock_tx) is not None
                    except Exception:
                        probe = False
            if probe:
                try:
                    tx = self.qsc.refund_lock(
                        self.qsc_key, record.qsc_lock_tx,
                        record.qsc_lock_record_b64)
                except Exception:
                    return self._flag_settle(
                        record, "unknown_at_refund",
                        "QSC lock status is unknown at the refund "
                        "height and a refund probe was rejected; "
                        "escalated, manual review may be needed",
                        count_attempt=False)
                record.qsc_refund_tx = tx
                record.status = "refunded"
                self._clear_settle(record)
                record.note("qsc refunded after unknown status")
                self.store.save(record)
            return record
        if info.status == "refunded":
            depth = getattr(info, "confirmations", None)
            need = max(1, int(self.cfg.qsc_confirmations))
            if depth is not None and int(depth) < need:
                return self._pending_confirmation(
                    record,
                    f"QSC refund has {depth} of {need} "
                    "confirmations; waiting for depth")
            record.status = "refunded"
            self._clear_settle(record)
            self.store.save(record)
            return record
        if info.status == "unknown":
            return self._flag_settle(
                record, "needs_attention",
                "QSC lock status is unknown; will keep retrying")
        return self._normal_wait(record)

    # ---- direction B: QSC -> ETH, taker (secret holder) -------------
    def taker_lock_qsc(self, amount_qsc_shor: int, amount_eth_wei: int,
                       maker_qsc: str, maker_eth: str,
                       taker_eth: str | None = None,
                       eth_token=None) -> SwapRecord:
        token = _norm_token(eth_token)
        symbol, _label, decimals, _min = self._asset(token)
        self._check_amounts(amount_eth_wei, amount_qsc_shor, token)
        secret = generate_secret()
        height = self.qsc.height()
        h_eth = eth_hashlock(secret)
        h_qsc = self._qsc_hash(secret, height)
        from .crypto import plan_timeouts_qsc_to_eth
        plan = plan_timeouts_qsc_to_eth(self.clock(), height, self.cfg)
        record = SwapRecord(
            id=h_eth.hex(), direction="qsc_to_eth", role="initiator",
            secret_hex=secret.hex(), hash_eth_hex=h_eth.hex(),
            hash_qsc_hex=h_qsc.hex(), amount_eth_wei=int(amount_eth_wei),
            amount_qsc_shor=int(amount_qsc_shor),
            taker_eth=taker_eth or self.eth_key.address, maker_eth=maker_eth,
            taker_qsc=self.qsc_key.address.hex(), maker_qsc=maker_qsc,
            qsc_unlock_height=plan.qsc_unlock_height,
            qsc_refund_height=plan.qsc_refund_height,
            eth_timeout=plan.eth_timeout, eth_token=token,
            eth_asset=symbol, eth_decimals=decimals)
        self.store.save(record)
        try:
            lock_id, record_b64 = self.qsc.create_lock(
                self.qsc_key, bytes.fromhex(maker_qsc), amount_qsc_shor,
                plan.qsc_unlock_height, plan.qsc_refund_height, h_qsc)
        except QscRejectedError as exc:
            record.status = "failed"
            record.note(f"qsc lock failed: {exc}")
            self.store.save(record)
            raise
        except Exception as exc:
            # The node may have accepted the lock before the reply was lost.
            # Keep the record so the worker can recover the lock.
            record.qsc_lock_unconfirmed = True
            record.note(f"qsc lock submission unconfirmed: {exc}")
            self.store.save(record)
            raise
        record.qsc_lock_tx = lock_id
        record.qsc_lock_record_b64 = record_b64
        record.note("qsc locked")
        self.store.save(record)
        return record

    # ---- taker QSC actions signed by the QSC browser wallet --------
    def taker_prepare_qsc_lock(self, amount_qsc_shor: int,
                               amount_eth_wei: int, maker_qsc: str,
                               maker_eth: str, taker_qsc: str,
                               taker_eth: str, taker_pk: str,
                               taker_scheme: str, eth_token=None, hashes=None):
        """Build the QSC lock record and the unsigned lock request."""
        token = _norm_token(eth_token)
        symbol, _label, decimals, _min = self._asset(token)
        self._check_amounts(amount_eth_wei, amount_qsc_shor, token)
        height = self.qsc.height()
        if hashes is None:
            secret = generate_secret()
            secret_hex = secret.hex()
            h_eth = eth_hashlock(secret)
            h_qsc = self._qsc_hash(secret, height)
        else:
            secret_hex = ""
            h_eth = bytes.fromhex(hashes[0])
            h_qsc = bytes.fromhex(hashes[1])
            # Server-authoritative: in the SHA-256 regime a mismatched
            # client-supplied pair is refused here, before the taker
            # locks anything, whatever the browser computed. Below
            # activation this only checks hash lengths; the webapp's
            # mainnet trusted-hash-link guard decides acceptance.
            self._verify_hash_link(h_eth.hex(), h_qsc.hex(),
                                   trusted=True)
        from .crypto import plan_timeouts_qsc_to_eth
        plan = plan_timeouts_qsc_to_eth(self.clock(), height, self.cfg)
        record = SwapRecord(
            id=h_eth.hex(), direction="qsc_to_eth", role="initiator",
            secret_hex=secret_hex, hash_eth_hex=h_eth.hex(),
            hash_qsc_hex=h_qsc.hex(), amount_eth_wei=int(amount_eth_wei),
            amount_qsc_shor=int(amount_qsc_shor),
            taker_eth=taker_eth, maker_eth=maker_eth,
            taker_qsc=taker_qsc, maker_qsc=maker_qsc,
            qsc_unlock_height=plan.qsc_unlock_height,
            qsc_refund_height=plan.qsc_refund_height,
            eth_timeout=plan.eth_timeout, eth_token=token,
            eth_asset=symbol, eth_decimals=decimals)
        self.store.save(record)
        request = self.qsc.prepare_create_lock(
            bytes.fromhex(taker_pk), taker_scheme,
            bytes.fromhex(maker_qsc), int(amount_qsc_shor),
            plan.qsc_unlock_height, plan.qsc_refund_height, h_qsc)
        return record, request

    def taker_mark_qsc_lock(self, record: SwapRecord, tx_hash: str,
                            record_b64: str) -> SwapRecord:
        """Record a QSC lock sent by the taker's browser wallet."""
        record_b64 = self._verify_qsc_lock(
            tx_hash, record_b64, record.taker_qsc, record.maker_qsc,
            record.amount_qsc_shor, bytes.fromhex(record.hash_qsc_hex))
        lock = decode_lock_record(record_b64)
        if int(lock.unlock_height) != int(record.qsc_unlock_height) or \
                int(lock.refund_height) != int(record.qsc_refund_height):
            raise SwapError("QSC lock heights do not match the agreed plan")
        if bytes(lock.timelock).hex() != tx_hash.lower():
            raise SwapError("QSC lock id does not match the transaction")
        record.qsc_lock_tx = tx_hash
        record.qsc_lock_record_b64 = record_b64
        record.note("qsc locked")
        self.store.save(record)
        return record

    def taker_prepare_qsc_claim(self, record: SwapRecord, qsc_lock_tx: str,
                                qsc_record_b64: str, taker_pk: str,
                                taker_scheme: str, secret_hex: str | None = None
                                ) -> dict:
        """Unsigned claim request for the taker's QSC browser wallet."""
        qsc_record_b64 = self._verify_qsc_lock(
            qsc_lock_tx, qsc_record_b64, record.maker_qsc,
            record.taker_qsc, record.amount_qsc_shor,
            bytes.fromhex(record.hash_qsc_hex))
        if record.qsc_claim_tx:
            raise SwapError("QSC is already claimed")
        lock = decode_lock_record(qsc_record_b64)
        self._accept_qsc_heights(record, lock)
        info = self.qsc.lock_status(qsc_lock_tx, from_height=1,
                                    record_b64=qsc_record_b64)
        if info.status == "claimed":
            raise SwapError("QSC is already claimed")
        if info.status == "refunded":
            raise SwapError("QSC lock is refunded")
        self._require_qsc_open_confirmed(info, "revealing the secret")
        if info.status != "open":
            raise SwapError(f"QSC lock is {info.status}, cannot claim")
        height = self.qsc.height()
        if height < int(lock.unlock_height):
            raise SwapError("QSC claim window has not opened yet")
        if height >= int(lock.refund_height):
            raise SwapError("QSC claim window has closed")
        self._check_qsc_reveal_deadline(record, lock)
        record.qsc_lock_tx = qsc_lock_tx
        record.qsc_lock_record_b64 = qsc_record_b64
        self.store.save(record)
        secret = self._taker_secret(record, secret_hex)
        return self.qsc.prepare_claim_lock(
            bytes.fromhex(taker_pk), taker_scheme, qsc_lock_tx,
            qsc_record_b64, secret)

    def _mark_qsc_settle(self, record: SwapRecord, tx_hash: str,
                         kind: str) -> SwapRecord:
        """Mark a browser QSC claim/refund only after verification.

        Checks (M3): the tx contents are this lock's claim/refund
        signed by the taker with the canonical record (and, for a
        claim, a secret matching the hashlock), its block respects
        the unlock/refund heights, and it has reached the configured
        confirmation depth. A verified but shallow/index-lagging tx
        is recorded as pending_confirmation, never complete/refunded
        on the strength of an arbitrary confirmed tx hash.
        """
        tx_field = "qsc_claim_tx" if kind == "claim" else "qsc_refund_tx"
        terminal = "complete" if kind == "claim" else "refunded"
        if record.status == terminal and getattr(record, tx_field):
            if getattr(record, tx_field).lower() == str(tx_hash).lower():
                return record
            raise SwapError(f"QSC swap is already {terminal}")
        if not record.qsc_lock_tx or not record.qsc_lock_record_b64:
            raise SwapError("QSC lock is not recorded yet")
        checker = getattr(self.qsc, "check_settle_tx", None)
        if checker is None:
            raise SwapError(
                "QSC adapter cannot verify settle transaction "
                "contents; refusing to mark the swap settled")
        try:
            info_tx = checker(tx_hash, record.qsc_lock_tx,
                              record.qsc_lock_record_b64, kind,
                              record.taker_qsc)
        except Exception as exc:
            raise SwapError(
                f"QSC {kind} transaction does not match this swap: {exc}")
        if not isinstance(info_tx, dict):
            info_tx = {}
        lock = decode_lock_record(record.qsc_lock_record_b64)
        block = int(info_tx.get("block_number") or 0)
        info = self.qsc.lock_status(record.qsc_lock_tx, from_height=1,
                                    record_b64=record.qsc_lock_record_b64)
        if not block:
            block = int(getattr(info, "block_number", 0) or 0)
        if block:
            if kind == "claim" and not (
                    int(lock.unlock_height) <= block
                    < int(lock.refund_height)):
                raise SwapError(
                    "QSC claim was mined outside the claim window "
                    f"(block {block}, window {lock.unlock_height}-"
                    f"{lock.refund_height})")
            if kind == "refund" and block < int(lock.refund_height):
                raise SwapError(
                    "QSC refund was mined before the refund height "
                    f"(block {block} < {lock.refund_height})")
        depths = [int(info_tx["confirmations"])] \
            if info_tx.get("confirmations") is not None else []
        want_status = "claimed" if kind == "claim" else "refunded"
        if info.status == want_status and \
                getattr(info, "confirmations", None) is not None:
            depths.append(int(info.confirmations))
        need = max(1, int(self.cfg.qsc_confirmations))
        if not depths and need > 1:
            raise SwapError(
                "QSC settle confirmation depth is unknown; refusing "
                "to mark the swap settled")
        depth = min(depths) if depths else 1
        setattr(record, tx_field, tx_hash)
        if depth < need:
            return self._pending_confirmation(
                record,
                f"QSC {kind} has {depth} of {need} confirmations; "
                "waiting for confirmation depth before marking "
                f"the swap {terminal}")
        if info.status not in (want_status, "open", "pending",
                               "unknown"):
            raise SwapError(
                f"QSC lock is {info.status}, not {want_status}")
        # Deep, content-verified tx: accept even if the address
        # index still lags behind it (info.status open/unknown).
        record.status = terminal
        self._clear_settle(record)
        record.note("qsc claimed" if kind == "claim" else "qsc refunded")
        self.store.save(record)
        return record

    def taker_mark_qsc_claim(self, record: SwapRecord,
                             tx_hash: str) -> SwapRecord:
        return self._mark_qsc_settle(record, tx_hash, "claim")

    def taker_prepare_qsc_refund(self, record: SwapRecord, taker_pk: str,
                                 taker_scheme: str) -> dict:
        """Unsigned refund request for the taker's QSC browser wallet."""
        if self.qsc.height() < int(record.qsc_refund_height):
            raise SwapError("QSC refund height not reached")
        info = self.qsc.lock_status(record.qsc_lock_tx, from_height=1,
                                    record_b64=record.qsc_lock_record_b64)
        if info.status in ("claimed", "refunded"):
            raise SwapError(f"QSC lock is {info.status}")
        return self.qsc.prepare_refund_lock(
            bytes.fromhex(taker_pk), taker_scheme, record.qsc_lock_tx,
            record.qsc_lock_record_b64)

    def taker_mark_qsc_refund(self, record: SwapRecord,
                              tx_hash: str) -> SwapRecord:
        return self._mark_qsc_settle(record, tx_hash, "refund")

    def taker_claim_eth(self, record: SwapRecord) -> SwapRecord:
        self._restore_garden_entry(record)
        swap = self._eth_get_swap(record.hash_eth_hex, record.eth_lock_tx)
        if swap.status == "claimed":
            record.status = "complete"
            self.store.save(record)
            return record
        self._require_eth_confirmed(swap, "revealing the secret")
        if swap.status != "open":
            raise SwapError(f"ETH swap is {swap.status}, cannot claim")
        if swap.recipient.lower() != record.taker_eth.lower():
            raise SwapError("ETH swap recipient mismatch")
        if swap.initiator.lower() != record.maker_eth.lower():
            raise SwapError("ETH swap initiator mismatch")
        if swap.token.lower() != record.eth_token.lower():
            raise SwapError("ETH swap is not the agreed token")
        if int(swap.amount) != int(record.amount_eth_wei):
            raise SwapError("ETH swap amount mismatch")
        if int(swap.timeout) <= int(self.clock()):
            raise SwapError("ETH swap already timed out")
        self._check_eth_reveal_deadline(record, int(swap.timeout))
        record.eth_timeout = int(swap.timeout)
        tx = self.eth.claim(self.eth_key, record.hash_eth_hex,
                            record.secret_hex)
        record.eth_claim_tx = tx
        record.status = "complete"
        record.note("eth claimed")
        self.store.save(record)
        return record

    def taker_refund_qsc(self, record: SwapRecord) -> SwapRecord:
        if self.qsc.height() < int(record.qsc_refund_height):
            raise SwapError("QSC refund height not reached")
        info = self.qsc.lock_status(record.qsc_lock_tx, from_height=1,
                                    record_b64=record.qsc_lock_record_b64)
        if info.status in ("claimed", "refunded"):
            record.status = "complete" if info.status == "claimed" else "refunded"
            self.store.save(record)
            return record
        tx = self.qsc.refund_lock(self.qsc_key, record.qsc_lock_tx,
                                  record.qsc_lock_record_b64)
        record.qsc_refund_tx = tx
        record.status = "refunded"
        record.note("qsc refunded")
        self.store.save(record)
        return record

    # ---- direction B: QSC -> ETH, maker (responder) -----------------
    def maker_lock_eth(self, hash_eth_hex: str, hash_qsc_hex: str,
                       taker_eth: str, taker_qsc: str, amount_eth_wei: int,
                       amount_qsc_shor: int, qsc_lock_tx: str,
                       qsc_record_b64: str, t2_seconds: int | None = None,
                       eth_token=None, trusted_hash_link: bool = False,
                       expected_rate=None,
                       auto_accept: bool = False) -> SwapRecord:
        """Accept direction B idempotently: never lock the ETH leg twice.

        A retry/double-accept for the same hashlock returns the existing
        record (recovering the lock from chain after a lost reply) instead
        of submitting a second lock.
        """
        with self._accept_lock(hash_eth_hex):
            return self._maker_lock_eth(
                hash_eth_hex, hash_qsc_hex, taker_eth, taker_qsc,
                amount_eth_wei, amount_qsc_shor, qsc_lock_tx, qsc_record_b64,
                t2_seconds, eth_token, trusted_hash_link, expected_rate,
                auto_accept)

    def _maker_lock_eth(self, hash_eth_hex, hash_qsc_hex, taker_eth,
                        taker_qsc, amount_eth_wei, amount_qsc_shor,
                        qsc_lock_tx, qsc_record_b64, t2_seconds, eth_token,
                        trusted_hash_link, expected_rate,
                        auto_accept=False) -> SwapRecord:
        self._check_qsc_address(taker_qsc, "taker QSC address")
        self._check_eth_address(taker_eth, "taker ETH address")
        token = _norm_token(eth_token)
        existing = self._load_existing(hash_eth_hex)
        if existing is not None:
            self._check_existing_matches(
                existing, "qsc_to_eth", hash_qsc_hex, taker_eth, taker_qsc,
                amount_eth_wei, amount_qsc_shor, eth_token=token)
            if existing.qsc_lock_tx and \
                    existing.qsc_lock_tx.lower() != str(qsc_lock_tx).lower():
                raise SwapError(
                    "swap already accepted against a different QSC lock; "
                    "refusing to lock again")
            if existing.eth_lock_tx and not existing.eth_lock_raw:
                self._release_reservation({'swap_id': existing.id})
                return existing
        symbol, _label, decimals, _min = self._asset(token)
        self._check_amounts(amount_eth_wei, amount_qsc_shor, token)
        # Verify the taker's QSC lock on chain before locking stablecoins;
        # the supplied blob is only a hint, store the canonical record.
        qsc_record_b64 = self._verify_qsc_lock(
            qsc_lock_tx, qsc_record_b64, taker_qsc,
            self.qsc_key.address.hex(), amount_qsc_shor,
            bytes.fromhex(hash_qsc_hex))
        lock = decode_lock_record(qsc_record_b64)
        # An ETH lock for this hashlock may already exist (lost reply,
        # double-accept, lost store). Recover it; never lock twice.
        swap = self.eth.get_swap(hash_eth_hex)
        if swap.status == "none" and existing is not None \
                and existing.eth_lock_raw:
            # A signed lock tx was sent but is not visible yet. Re-broadcast
            # the same raw tx (idempotent) and look again before deciding.
            resend = getattr(self.eth, "resend_raw", None)
            if resend is not None:
                try:
                    resend(existing.eth_lock_raw)
                except Exception:
                    pass
                swap = self.eth.get_swap(hash_eth_hex)
        if swap.status != "none":
            if (swap.initiator.lower() != self.eth_key.address.lower()
                    or swap.recipient.lower() != taker_eth.lower()
                    or swap.token.lower() != token.lower()
                    or int(swap.amount) != int(amount_eth_wei)):
                raise SwapError(
                    "an ETH lock already exists for this hashlock with "
                    "different terms; refusing to lock again")
            record = existing or SwapRecord(
                id=hash_eth_hex, direction="qsc_to_eth", role="responder",
                secret_hex="", hash_eth_hex=hash_eth_hex,
                hash_qsc_hex=hash_qsc_hex,
                amount_eth_wei=int(amount_eth_wei),
                amount_qsc_shor=int(amount_qsc_shor), taker_eth=taker_eth,
                maker_eth=self.eth_key.address, taker_qsc=taker_qsc,
                maker_qsc=self.qsc_key.address.hex(),
                qsc_unlock_height=int(lock.unlock_height),
                qsc_refund_height=int(lock.refund_height),
                eth_timeout=int(swap.timeout), eth_token=token,
                eth_asset=symbol, eth_decimals=decimals)
            record.qsc_lock_tx = qsc_lock_tx
            record.qsc_lock_record_b64 = qsc_record_b64
            record.qsc_unlock_height = int(lock.unlock_height)
            record.qsc_refund_height = int(lock.refund_height)
            record.eth_timeout = int(swap.timeout)
            if not record.eth_lock_tx:
                finder = getattr(self.eth, "find_lock_tx", None)
                if finder is not None:
                    try:
                        record.eth_lock_tx = finder(hash_eth_hex)
                    except Exception:
                        record.eth_lock_tx = None
            record.eth_lock_raw = None
            record.note("eth lock found on chain")
            self.store.save(record)
            self._release_reservation({'swap_id': record.id})
            return record
        if existing is not None and existing.eth_lock_raw:
            raise SwapError(
                "previous ETH lock submission is unconfirmed and no lock "
                "was found on chain yet; refusing to lock again")
        self._verify_hash_link(hash_eth_hex, hash_qsc_hex, trusted_hash_link)
        self._check_rate(amount_eth_wei, amount_qsc_shor, decimals,
                         expected_rate)
        self._check_maker_caps(amount_eth_wei, amount_qsc_shor, token)
        info = self.qsc.lock_status(qsc_lock_tx, from_height=1,
                                    record_b64=qsc_record_b64)
        # H1: never lock the ETH counterleg against a QSC lock a reorg
        # could still erase (fetch_create_lock above already enforces
        # depth; this is defense in depth against a shallow status).
        self._require_qsc_open_confirmed(
            info, "locking the ETH counterleg")
        if info.status != "open":
            raise SwapError(f"QSC lock is {info.status}, not open")
        # M7 griefing controls for a new lock (recovery above exempt).
        self._check_auto_accept(auto_accept)
        self._check_per_user_open(taker_eth, taker_qsc, hash_eth_hex)
        t2 = int(t2_seconds or self.cfg.t2_seconds)
        try:
            check_timelock_caps(self.cfg, 2 * t2, t2)
        except ValueError as exc:
            raise SwapError(str(exc))
        self._check_qsc_lock_age(lock, t2)
        eth_timeout = int(self.clock()) + t2
        if int(lock.refund_height) <= self.qsc.height():
            raise SwapError("QSC lock already at refund height")
        # Slow-block estimate (H3): the QSC refund height must leave the
        # maker time to claim QSC after the ETH timeout even if QSC
        # blocks arrive slower than nominal.
        min_refund = self.qsc.height() + blocks_for_seconds(
            2 * t2, slow_qsc_block_seconds(self.cfg),
            self.cfg.qsc_confirm_margin_blocks) - 1
        if int(lock.refund_height) < min_refund:
            raise SwapError(
                "QSC refund height leaves too little time after the ETH "
                "timeout")
        if existing is not None:
            record = existing
            record.qsc_unlock_height = int(lock.unlock_height)
            record.qsc_refund_height = int(lock.refund_height)
            record.eth_timeout = eth_timeout
            record.eth_token = token
            record.eth_asset = symbol
            record.eth_decimals = decimals
        else:
            record = SwapRecord(
                id=hash_eth_hex, direction="qsc_to_eth", role="responder",
                secret_hex="", hash_eth_hex=hash_eth_hex,
                hash_qsc_hex=hash_qsc_hex, amount_eth_wei=int(amount_eth_wei),
                amount_qsc_shor=int(amount_qsc_shor), taker_eth=taker_eth,
                maker_eth=self.eth_key.address, taker_qsc=taker_qsc,
                maker_qsc=self.qsc_key.address.hex(),
                qsc_unlock_height=int(lock.unlock_height),
                qsc_refund_height=int(lock.refund_height),
                eth_timeout=eth_timeout, eth_token=token,
                eth_asset=symbol, eth_decimals=decimals)
        record.qsc_lock_tx = qsc_lock_tx
        record.qsc_lock_record_b64 = qsc_record_b64
        # M6: atomically reserve the ETH/token inventory (see
        # direction A). Kept until TTL on an unconfirmed submission.
        asset = f"eth:{token.lower()}"
        if self._accept_expiry():
            record.accept_expires_at = int(self.clock()) + \
                self._accept_expiry()
        reservation = self._acquire_reservation(
            record.id, asset, int(amount_eth_wei),
            self._maker_balance(asset, token),
            owner_eth=taker_eth, owner_qsc=taker_qsc)
        try:
            self.store.save(record)
            try:
                if token.lower() == NATIVE_TOKEN:
                    tx = self.eth.lock_native(
                        self.eth_key, hash_eth_hex, taker_eth,
                        amount_eth_wei, eth_timeout)
                else:
                    tx = self.eth.lock_token(
                        self.eth_key, hash_eth_hex, taker_eth,
                        token, amount_eth_wei, eth_timeout)
            except EthTxError as exc:
                if exc.purpose == "lock" and exc.tx_hash:
                    reservation["keep"] = True
                    record.eth_lock_tx = exc.tx_hash
                    record.eth_lock_raw = exc.raw_hex
                    record.note("eth lock submission unconfirmed")
                else:
                    record.note(f"eth lock failed: {exc}")
                self.store.save(record)
                raise
            except Exception as exc:
                record.note(f"eth lock failed: {exc}")
                self.store.save(record)
                raise
            record.eth_lock_tx = tx
            record.eth_lock_raw = None
            self._sync_garden_terms(record)
            record.note("eth locked")
            self.store.save(record)
            return record
        finally:
            self._release_reservation(reservation)

    def maker_mark_eth_lock(self, record: SwapRecord,
                            tx_hash: str) -> SwapRecord:
        """Record a maker ETH lock found on chain after a lost reply.

        Bookkeeping only: a shallow ("pending") lock may be recorded;
        depth is enforced before the taker reveals the secret.
        """
        swap = self._eth_get_swap(record.hash_eth_hex, tx_hash)
        if swap.status not in ("open", "pending"):
            raise SwapError(f"ETH lock is {swap.status}, not open")
        if swap.initiator.lower() != record.maker_eth.lower():
            raise SwapError("ETH lock initiator does not match the maker")
        if swap.recipient.lower() != record.taker_eth.lower():
            raise SwapError("ETH lock recipient mismatch")
        if swap.token.lower() != record.eth_token.lower():
            raise SwapError("ETH lock is not the agreed token")
        if int(swap.amount) != int(record.amount_eth_wei):
            raise SwapError("ETH lock amount mismatch")
        record.eth_lock_tx = tx_hash
        record.eth_lock_raw = None
        self._sync_eth_anchor(record, swap)
        record.note("eth locked")
        self.store.save(record)
        return record

    def maker_settle_b(self, record: SwapRecord) -> SwapRecord:
        """Settle direction B, surfacing stuck states (M4).

        See maker_settle_a: claimed-without-secret, unknown locks
        and failed claims/refunds set a visible alert and stay
        non-terminal for worker retry/recovery instead of silently
        falling through forever.
        """
        if record.status in ("complete", "refunded"):
            return record
        self._restore_garden_entry(record)
        try:
            return self._maker_settle_b(record)
        except Exception as exc:
            log.warning("maker settle B %s failed: %s",
                        record.id[:12], exc)
            return self._flag_settle(
                record, "needs_attention",
                f"maker settlement could not progress "
                f"({type(exc).__name__}); will retry")

    def _maker_settle_b(self, record: SwapRecord) -> SwapRecord:
        swap = self.eth.get_swap(record.hash_eth_hex)
        if swap.status == "pending":
            # Maker ETH lock not yet at confirmation depth; wait rather
            # than refunding or settling against a reorg-able lock.
            if int(self.clock()) >= int(record.eth_timeout or 0) and \
                    int(record.eth_timeout or 0) > 0:
                return self._flag_settle(
                    record, "needs_attention",
                    "ETH lock is still pending confirmation past "
                    "its timeout; will keep checking")
            return self._normal_wait(record)
        if swap.status == "claimed":
            secret_hex = None
            if swap.preimage and int(swap.preimage, 16) != 0:
                secret_hex = swap.preimage.removeprefix("0x")
            if not secret_hex:
                fn = getattr(self.eth, "find_claim_secret", None)
                if fn is not None:
                    try:
                        secret_hex = fn(record.hash_eth_hex)
                    except Exception:
                        secret_hex = None
            if not secret_hex and record.secret_hex:
                secret_hex = record.secret_hex
            if not secret_hex:
                return self._flag_settle(
                    record, "claimed_no_secret",
                    "ETH leg is claimed but no preimage is available "
                    "from the RPC yet; cannot claim the QSC leg, "
                    "will keep retrying secret recovery")
            try:
                secret = bytes.fromhex(
                    str(secret_hex).removeprefix("0x"))
            except ValueError:
                secret = b""
            if eth_hashlock(secret) != bytes.fromhex(record.hash_eth_hex):
                return self._flag_settle(
                    record, "needs_attention",
                    "revealed secret does not match the ETH hashlock; "
                    "refusing to claim QSC, manual review needed")
            record.secret_hex = secret.hex()
            info = self.qsc.lock_status(
                record.qsc_lock_tx, from_height=1,
                record_b64=record.qsc_lock_record_b64)
            if info.status == "claimed":
                depth = getattr(info, "confirmations", None)
                need = max(1, int(self.cfg.qsc_confirmations))
                if depth is not None and int(depth) < need:
                    return self._pending_confirmation(
                        record,
                        f"QSC claim has {depth} of {need} "
                        "confirmations; waiting for depth")
                record.status = "complete"
                self._clear_settle(record)
                self.store.save(record)
                return record
            if info.status == "refunded":
                record.status = "refunded"
                record.note("qsc lock was already refunded")
                self.store.save(record)
                return self._flag_settle(
                    record, "needs_attention",
                    "ETH leg was claimed but the QSC lock was "
                    "already refunded; manual review needed",
                    count_attempt=False)
            if info.status == "pending":
                return self._pending_confirmation(
                    record,
                    "QSC lock is pending confirmation depth; "
                    "waiting before claiming")
            if info.status == "unknown":
                record = self._flag_settle(
                    record, "unknown_at_refund"
                    if self.qsc.height() >= int(record.qsc_refund_height)
                    else "needs_attention",
                    "QSC lock status is unknown after the ETH "
                    "claim; retrying status reads and claim recovery")
                threshold = max(1, int(getattr(
                    self.cfg, "stuck_settle_max_attempts", 5) or 5))
                if record.settle_attempts % threshold == 0 and \
                        self.qsc.height() < int(record.qsc_refund_height):
                    # Probe: the node rejects the claim if the lock
                    # is not actually open; it succeeds if only the
                    # index is broken.
                    try:
                        tx = self.qsc.claim_lock(
                            self.qsc_key, record.qsc_lock_tx,
                            record.qsc_lock_record_b64, secret)
                    except Exception:
                        return record
                    record.qsc_claim_tx = tx
                    record.status = "complete"
                    self._clear_settle(record)
                    record.note("qsc claimed after unknown status")
                    self.store.save(record)
                return record
            if info.status != "open":
                return self._flag_settle(
                    record, "needs_attention",
                    f"QSC lock is {info.status} after the ETH "
                    "claim; manual review needed")
            lock = decode_lock_record(record.qsc_lock_record_b64)
            height = self.qsc.height()
            if height < int(lock.unlock_height):
                # Too early: the node would reject the claim. Try
                # again on a later poll once the window opens.
                return self._normal_wait(record)
            if height >= int(lock.refund_height):
                record.status = "refunded"
                record.note("qsc claim window closed before claim")
                self.store.save(record)
                return self._flag_settle(
                    record, "needs_attention",
                    "QSC claim window closed before the maker "
                    "could claim; manual review needed",
                    count_attempt=False)
            try:
                tx = self.qsc.claim_lock(
                    self.qsc_key, record.qsc_lock_tx,
                    record.qsc_lock_record_b64, secret)
            except Exception:
                return self._flag_settle(
                    record, "needs_attention",
                    "QSC claim failed after the ETH reveal; "
                    "will retry while the window is open")
            record.qsc_claim_tx = tx
            record.status = "complete"
            self._clear_settle(record)
            record.note("qsc claimed")
            self.store.save(record)
            return record
        if swap.status == "open" and self._eth_refund_ready(swap):
            try:
                tx = self.eth.refund(self.eth_key, record.hash_eth_hex)
            except EthTxError as exc:
                if exc.tx_hash:
                    record.eth_refund_tx = exc.tx_hash
                    record.eth_refund_raw = exc.raw_hex
                return self._flag_settle(
                    record, "needs_attention",
                    "ETH refund submission is unconfirmed; will "
                    "check the chain and retry")
            except Exception:
                return self._flag_settle(
                    record, "needs_attention",
                    "ETH refund at timeout failed; will retry")
            record.eth_refund_tx = tx
            record.eth_refund_raw = None
            record.status = "refunded"
            self._clear_settle(record)
            record.note("eth refunded")
            self.store.save(record)
            return record
        if swap.status == "refunded":
            depth = getattr(swap, "confirmations", None)
            need = max(1, int(self.cfg.eth_confirmations))
            if depth is not None and int(depth) < need:
                return self._pending_confirmation(
                    record,
                    f"ETH refund has {depth} of {need} "
                    "confirmations; waiting for depth")
            record.status = "refunded"
            self._clear_settle(record)
            self.store.save(record)
            return record
        if swap.status in ("none", "unknown"):
            # A recorded maker lock that reads as none/unknown is a
            # stuck state, not a silent wait: flag it, try to find
            # the lock tx, and periodically probe a refund after the
            # timeout (rejected on chain if there is nothing to
            # refund or it was already settled).
            record = self._flag_settle(
                record, "needs_attention",
                f"ETH leg reads as {swap.status} although a maker "
                "lock was recorded; retrying lock recovery")
            finder = getattr(self.eth, "find_lock_tx", None)
            if finder is not None:
                try:
                    found_tx = finder(record.hash_eth_hex)
                except Exception:
                    found_tx = None
                if found_tx and not record.eth_lock_tx:
                    record.eth_lock_tx = found_tx
                    record.note("eth lock found on chain")
                    self.store.save(record)
            threshold = max(1, int(getattr(
                self.cfg, "stuck_settle_max_attempts", 5) or 5))
            if record.settle_attempts % threshold == 0 and \
                    int(record.eth_timeout or 0) and \
                    int(self.clock()) >= int(record.eth_timeout):
                try:
                    tx = self.eth.refund(self.eth_key,
                                         record.hash_eth_hex)
                except Exception:
                    return record
                record.eth_refund_tx = tx
                record.status = "refunded"
                self._clear_settle(record)
                record.note("eth refunded after unknown status")
                self.store.save(record)
            return record
        return self._normal_wait(record)
