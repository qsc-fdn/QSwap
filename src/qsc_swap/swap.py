"""Swap state machine: taker and maker steps for both directions.

Every step checks on-chain state first, then acts, then saves the record.
Adapters are injected so tests can use in-memory fakes.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from decimal import Decimal

from eth_utils import to_checksum_address

from .config import NATIVE_TOKEN
from .crypto import (
    SHOR_PER_QSC, blocks_for_seconds, cfg_qsc_hash_rule,
    cfg_sha256_timelock_active, eth_claim_margin_seconds,
    eth_hashlock, eth_settle_margin_seconds, generate_secret,
    qsc_claim_margin_blocks, qsc_reveal_eth_margin_seconds,
    qsc_secret_hash, sha256_bytes, slow_qsc_block_seconds)
from .eth_side import EthTxError
from .qsc_side import QscRejectedError, decode_lock_record
from .state import SwapRecord, SwapStore


class SwapError(RuntimeError):
    pass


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
        symbol, _label, _decimals, min_units = self._asset(eth_token)
        if int(amount_eth_wei) < int(min_units):
            raise SwapError(f"{symbol} amount below minimum")
        if int(amount_qsc_shor) < self.cfg.min_qsc_shor:
            raise SwapError("QSC amount below minimum")

    def _qsc_hash(self, secret: bytes, height: int) -> bytes:
        # Height regimes (crypto.cfg_qsc_hash_rule): SHA-256 before the
        # Keccak-512 fork, Keccak-512 after it, and SHA-256 again once
        # the SHA-256 timelock activation is qsc_confirmations deep.
        # The rule is chosen at prepare/accept height; the lock lands
        # at that height or later, so a SHA-256 lock is never offered
        # to a node below activation.
        if cfg_qsc_hash_rule(height, self.cfg) == "sha256":
            return sha256_bytes(secret)
        return qsc_secret_hash(secret, None,
                               self.cfg.qsc_keccak512_height)

    def _sha256_regime(self) -> bool:
        """True in the verifiable SHA-256 regime at the current height.

        Fails closed: if the height cannot be read the regime is not
        assumed (the caller then gets the pre-activation behavior,
        which refuses untrusted/unverifiable links).
        """
        try:
            height = int(self.qsc.height())
        except Exception:
            return False
        return cfg_sha256_timelock_active(height, self.cfg)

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

        Regimes, by QSC height at accept time:

        * SHA-256 timelock active (activation + qsc_confirmations):
          hash_qsc must be the same 32-byte SHA-256 as hash_eth.
          Equality is verified here and a mismatched pair is refused
          even when ``trusted`` is set -- the trusted path must not
          become a way around the now-verifiable link (C1). This also
          refuses Keccak-512 pairs prepared before activation but
          accepted after it; the taker refunds its leg instead of the
          maker locking against an unverifiable link.
        * Before that (Keccak-512 regime): unchanged. Only a caller
          that generated both hashes from one secret, or an explicitly
          trusted taker, may set ``trusted``; otherwise equal 32-byte
          hashes (pre-fork orders) are the only verifiable link.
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
        if self._sha256_regime():
            if len(hq) == 32 and he == hq:
                return
            raise SwapError(
                "QSC and ETH hashlocks do not match: since the QSC "
                "SHA-256 timelock activation both hashlocks must be "
                "the same SHA-256 hash; refusing to lock against an "
                "unverifiable hash link")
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
        """Re-check the quoted price from an untrusted order."""
        if expected_rate is None:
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
        record.note("eth locked")
        self.store.save(record)
        return record

    def taker_prepare_eth_claim(self, record: SwapRecord,
                                secret_hex: str | None = None) -> dict:
        """Unsigned claim request for the taker's browser wallet."""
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
                             kind: str) -> None:
        """Reject a tx hash that is not this swap's claim or refund."""
        checker = getattr(self.eth, "check_settle_tx", None)
        if checker is None:
            return
        try:
            checker(tx_hash, record.taker_eth, record.hash_eth_hex, kind)
        except Exception as exc:
            raise SwapError(
                f"ETH {kind} transaction does not match this swap: {exc}")

    def taker_mark_eth_claim(self, record: SwapRecord,
                             tx_hash: str) -> SwapRecord:
        swap = self.eth.get_swap(record.hash_eth_hex)
        if swap.status != "claimed":
            raise SwapError(f"ETH swap is {swap.status}, not claimed")
        self._check_eth_settle_tx(record, tx_hash, "claim")
        record.eth_claim_tx = tx_hash
        record.status = "complete"
        record.note("eth claimed")
        self.store.save(record)
        return record

    def taker_prepare_eth_refund(self, record: SwapRecord) -> dict:
        """Unsigned refund request for the taker's browser wallet."""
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
        swap = self.eth.get_swap(record.hash_eth_hex)
        if swap.status != "refunded":
            raise SwapError(f"ETH swap is {swap.status}, not refunded")
        self._check_eth_settle_tx(record, tx_hash, "refund")
        record.eth_refund_tx = tx_hash
        record.status = "refunded"
        record.note("eth refunded")
        self.store.save(record)
        return record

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
    def qsc_claim_topup(self, taker_qsc: str) -> int:
        """QSC amount the taker still needs for the claim fee.

        Returns 0 when the taker already has enough QSC. The amount is at
        most the configured gas top-up.
        """
        cap = max(0, int(self.cfg.gas_topup_shor))
        estimator = getattr(self.qsc, "claim_fee_estimate", None)
        if estimator is None:
            needed = cap
        else:
            try:
                needed = max(0, int(estimator()))
            except Exception:
                needed = cap
        needed = min(needed, cap)
        if needed <= 0:
            return 0
        try:
            balance = int(self.qsc.balance(bytes.fromhex(taker_qsc)))
        except Exception:
            return needed
        return max(0, needed - balance)

    def _maker_qsc_topup(self, record: SwapRecord) -> SwapRecord:
        """Send the taker claim-fee top-up once; retry-safe."""
        if record.gas_topup_tx or record.gas_topup_skipped:
            return record
        if record.status in ("complete", "refunded", "failed"):
            return record
        topup_amount = self.qsc_claim_topup(record.taker_qsc)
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
                       expected_rate=None, eth_lock_tx: str | None = None) -> SwapRecord:
        """Accept direction A idempotently: never lock QSC twice.

        A retry/double-accept for the same hashlock returns the existing
        record (recovering the lock from chain after a lost reply) instead
        of creating a second lock the same secret could also claim.
        """
        with self._accept_lock(hash_eth_hex):
            return self._maker_lock_qsc(
                hash_eth_hex, hash_qsc_hex, taker_eth, taker_qsc,
                amount_eth_wei, amount_qsc_shor, unlock_height,
                refund_height, trusted_hash_link, expected_rate, eth_lock_tx)

    def _maker_lock_qsc(self, hash_eth_hex, hash_qsc_hex, taker_eth,
                        taker_qsc, amount_eth_wei, amount_qsc_shor,
                        unlock_height, refund_height, trusted_hash_link,
                        expected_rate, eth_lock_tx) -> SwapRecord:
        self._check_qsc_address(taker_qsc, "taker QSC address")
        self._check_eth_address(taker_eth, "taker ETH address")
        existing = self._load_existing(hash_eth_hex)
        if existing is not None:
            self._check_existing_matches(
                existing, "eth_to_qsc", hash_qsc_hex, taker_eth, taker_qsc,
                amount_eth_wei, amount_qsc_shor)
            if existing.qsc_lock_tx:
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
                return self._maker_qsc_topup(record)
        self._verify_hash_link(hash_eth_hex, hash_qsc_hex, trusted_hash_link)
        self._check_rate(amount_eth_wei, amount_qsc_shor, decimals,
                         expected_rate)
        if int(refund_height) <= int(unlock_height):
            raise SwapError("invalid QSC lock heights")
        height = self.qsc.height()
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
        self.store.save(record)
        try:
            lock_id, record_b64 = self.qsc.create_lock(
                self.qsc_key, bytes.fromhex(taker_qsc), amount_qsc_shor,
                unlock_height, refund_height, bytes.fromhex(hash_qsc_hex))
        except QscRejectedError:
            # A clear node rejection: no QSC is locked on chain. Remove the
            # record so the order can be accepted again.
            self.store.delete(record.id)
            raise
        except Exception as exc:
            # Timeout or transport error: the node may have accepted the
            # lock before the reply was lost. Keep the record as unconfirmed
            # so the worker/retry can find the lock with find_create_lock_tx
            # instead of locking a second time.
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

    def maker_settle_a(self, record: SwapRecord) -> SwapRecord:
        if not record.qsc_lock_tx:
            raise SwapError("QSC lock tx is not recorded yet")
        info = self.qsc.lock_status(record.qsc_lock_tx, from_height=1,
                                    record_b64=record.qsc_lock_record_b64)
        if info.status == "claimed" and info.secret_hex:
            secret = bytes.fromhex(info.secret_hex)
            if eth_hashlock(secret) != bytes.fromhex(record.hash_eth_hex):
                raise SwapError("revealed secret does not match the ETH hashlock")
            if record.qsc_lock_record_b64:
                qsc_record = decode_lock_record(record.qsc_lock_record_b64)
                expected_qsc = bytes(qsc_record.secret_hash)
            else:
                expected_qsc = bytes.fromhex(record.hash_qsc_hex)
            if expected_qsc != bytes.fromhex(record.hash_qsc_hex):
                raise SwapError("QSC lock record hashlock mismatch")
            if (qsc_secret_hash(secret, None, self.cfg.qsc_keccak512_height)
                    != expected_qsc and
                    sha256_bytes(secret) != expected_qsc):
                raise SwapError("revealed secret does not match the QSC hashlock")
            swap = self.eth.get_swap(record.hash_eth_hex)
            if swap.status == "claimed":
                record.status = "complete"
                self.store.save(record)
                return record
            tx = self.eth.claim(self.eth_key, record.hash_eth_hex, secret.hex())
            record.eth_claim_tx = tx
            record.secret_hex = secret.hex()
            record.status = "complete"
            record.note("eth claimed")
            self.store.save(record)
            return record
        if info.status == "pending":
            # Create tx not yet at confirmation depth; wait, do not act.
            return record
        if info.status in ("open", "unknown") and \
                self.qsc.height() >= int(record.qsc_refund_height):
            if info.status == "open":
                tx = self.qsc.refund_lock(self.qsc_key, record.qsc_lock_tx,
                                          record.qsc_lock_record_b64)
                record.qsc_refund_tx = tx
                record.status = "refunded"
                record.note("qsc refunded")
                self.store.save(record)
            return record
        if info.status == "refunded":
            record.status = "refunded"
            self.store.save(record)
        return record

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

    def _qsc_tx_confirmed(self, tx_hash: str) -> bool:
        get_tx = getattr(self.qsc, "get_transaction", None)
        if tx_hash and get_tx is not None:
            try:
                return int(get_tx(tx_hash).confirmations) >= 1
            except Exception:
                return False
        return False

    def taker_mark_qsc_claim(self, record: SwapRecord,
                             tx_hash: str) -> SwapRecord:
        info = self.qsc.lock_status(record.qsc_lock_tx, from_height=1,
                                    record_b64=record.qsc_lock_record_b64)
        # The node address index can lag behind a new block. The claim tx
        # is already confirmed, so record it and let the maker settle.
        if info.status != "claimed" and not self._qsc_tx_confirmed(tx_hash):
            raise SwapError(f"QSC lock is {info.status}, not claimed")
        record.qsc_claim_tx = tx_hash
        record.status = "complete"
        record.note("qsc claimed")
        self.store.save(record)
        return record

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
        info = self.qsc.lock_status(record.qsc_lock_tx, from_height=1,
                                    record_b64=record.qsc_lock_record_b64)
        # The node address index can lag behind a new block.
        if info.status != "refunded" and not self._qsc_tx_confirmed(tx_hash):
            raise SwapError(f"QSC lock is {info.status}, not refunded")
        record.qsc_refund_tx = tx_hash
        record.status = "refunded"
        record.note("qsc refunded")
        self.store.save(record)
        return record

    def taker_claim_eth(self, record: SwapRecord) -> SwapRecord:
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
                       expected_rate=None) -> SwapRecord:
        """Accept direction B idempotently: never lock the ETH leg twice.

        A retry/double-accept for the same hashlock returns the existing
        record (recovering the lock from chain after a lost reply) instead
        of submitting a second lock.
        """
        with self._accept_lock(hash_eth_hex):
            return self._maker_lock_eth(
                hash_eth_hex, hash_qsc_hex, taker_eth, taker_qsc,
                amount_eth_wei, amount_qsc_shor, qsc_lock_tx, qsc_record_b64,
                t2_seconds, eth_token, trusted_hash_link, expected_rate)

    def _maker_lock_eth(self, hash_eth_hex, hash_qsc_hex, taker_eth,
                        taker_qsc, amount_eth_wei, amount_qsc_shor,
                        qsc_lock_tx, qsc_record_b64, t2_seconds, eth_token,
                        trusted_hash_link, expected_rate) -> SwapRecord:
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
            return record
        if existing is not None and existing.eth_lock_raw:
            raise SwapError(
                "previous ETH lock submission is unconfirmed and no lock "
                "was found on chain yet; refusing to lock again")
        self._verify_hash_link(hash_eth_hex, hash_qsc_hex, trusted_hash_link)
        self._check_rate(amount_eth_wei, amount_qsc_shor, decimals,
                         expected_rate)
        info = self.qsc.lock_status(qsc_lock_tx, from_height=1,
                                    record_b64=qsc_record_b64)
        # H1: never lock the ETH counterleg against a QSC lock a reorg
        # could still erase (fetch_create_lock above already enforces
        # depth; this is defense in depth against a shallow status).
        self._require_qsc_open_confirmed(
            info, "locking the ETH counterleg")
        if info.status != "open":
            raise SwapError(f"QSC lock is {info.status}, not open")
        t2 = int(t2_seconds or self.cfg.t2_seconds)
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
        self.store.save(record)
        try:
            if token.lower() == NATIVE_TOKEN:
                tx = self.eth.lock_native(self.eth_key, hash_eth_hex, taker_eth,
                                          amount_eth_wei, eth_timeout)
            else:
                tx = self.eth.lock_token(self.eth_key, hash_eth_hex, taker_eth,
                                         token, amount_eth_wei, eth_timeout)
        except EthTxError as exc:
            if exc.purpose == "lock" and exc.tx_hash:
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
        record.note("eth locked")
        self.store.save(record)
        return record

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
        record.note("eth locked")
        self.store.save(record)
        return record

    def maker_settle_b(self, record: SwapRecord) -> SwapRecord:
        swap = self.eth.get_swap(record.hash_eth_hex)
        if swap.status == "pending":
            # Maker ETH lock not yet at confirmation depth; wait rather
            # than refunding or settling against a reorg-able lock.
            return record
        if swap.status == "claimed":
            if swap.preimage and int(swap.preimage, 16) != 0:
                secret = bytes.fromhex(swap.preimage.removeprefix("0x"))
                record.secret_hex = secret.hex()
                info = self.qsc.lock_status(record.qsc_lock_tx, from_height=1,
                                            record_b64=record.qsc_lock_record_b64)
                if info.status == "claimed":
                    record.status = "complete"
                    self.store.save(record)
                    return record
                if info.status == "refunded":
                    record.status = "refunded"
                    record.note("qsc lock was already refunded")
                    self.store.save(record)
                    return record
                if info.status == "pending":
                    return record
                if info.status != "open":
                    raise SwapError(f"QSC lock is {info.status}, cannot claim")
                lock = decode_lock_record(record.qsc_lock_record_b64)
                height = self.qsc.height()
                if height < int(lock.unlock_height):
                    # Too early: the node would reject the claim. Try again on
                    # a later poll once the QSC claim window opens.
                    return record
                if height >= int(lock.refund_height):
                    record.status = "refunded"
                    record.note("qsc claim window closed before claim")
                    self.store.save(record)
                    return record
                tx = self.qsc.claim_lock(self.qsc_key, record.qsc_lock_tx,
                                         record.qsc_lock_record_b64, secret)
                record.qsc_claim_tx = tx
                record.status = "complete"
                record.note("qsc claimed")
                self.store.save(record)
                return record
        if swap.status == "open" and self._eth_refund_ready(swap):
            tx = self.eth.refund(self.eth_key, record.hash_eth_hex)
            record.eth_refund_tx = tx
            record.status = "refunded"
            record.note("eth refunded")
            self.store.save(record)
            return record
        if swap.status == "refunded":
            record.status = "refunded"
            self.store.save(record)
        return record
