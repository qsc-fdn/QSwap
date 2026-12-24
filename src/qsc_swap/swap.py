"""Swap state machine: taker and maker steps for both directions.

Every step checks on-chain state first, then acts, then saves the record.
Adapters are injected so tests can use in-memory fakes.
"""
from __future__ import annotations

import time
from decimal import Decimal

from eth_utils import to_checksum_address

from .config import NATIVE_TOKEN
from .crypto import (
    SHOR_PER_QSC, blocks_for_seconds, eth_hashlock, generate_secret,
    qsc_secret_hash, sha256_bytes)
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
        return qsc_secret_hash(secret, height, self.cfg.qsc_keccak512_height)

    def _verify_hash_link(self, hash_eth_hex: str, hash_qsc_hex: str,
                          trusted: bool = False) -> None:
        """Reject an order whose two hashlocks cannot be linked to one secret.

        Before the QSC Keccak-512 fork both chains use SHA-256, so equal
        hashes prove the link. At and after the fork QSC uses Keccak-512 and
        Ethereum uses SHA-256; the responder cannot check the link. Only a
        caller that generated both hashes from one secret (the web app, or a
        trusted taker) may set ``trusted``.
        """
        try:
            he = bytes.fromhex(hash_eth_hex)
            hq = bytes.fromhex(hash_qsc_hex)
        except (ValueError, TypeError):
            raise SwapError("invalid hashlock")
        if len(he) != 32:
            raise SwapError("invalid ETH hashlock length")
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

    def _verify_qsc_lock(self, record_b64: str, expected_sender: str,
                         expected_beneficiary: str, amount: int,
                         secret_hash: bytes | None = None) -> None:
        lock = decode_lock_record(record_b64)
        if bytes(lock.sender).hex() != expected_sender:
            raise SwapError("QSC lock sender mismatch")
        if bytes(lock.beneficiary).hex() != expected_beneficiary:
            raise SwapError("QSC lock beneficiary mismatch")
        if int(lock.amount) != int(amount):
            raise SwapError("QSC lock amount mismatch")
        if secret_hash is not None and bytes(lock.secret_hash) != bytes(secret_hash):
            raise SwapError("QSC lock secret_hash mismatch")
        if int(lock.refund_height) <= int(lock.unlock_height):
            raise SwapError("QSC lock window is invalid")

    def _accept_qsc_heights(self, record: SwapRecord, lock) -> None:
        """The maker may move the QSC window forward, never back.

        The maker moves the window when the order waited past its planned
        heights. Keep the taker record in sync with the real lock.
        """
        unlock = int(lock.unlock_height)
        refund = int(lock.refund_height)
        if unlock < int(record.qsc_unlock_height) or \
                refund < int(record.qsc_refund_height):
            raise SwapError("QSC lock heights do not match the agreed plan")
        agreed_window = int(record.qsc_refund_height) - int(record.qsc_unlock_height)
        if refund - unlock < max(1, agreed_window // 2):
            raise SwapError("QSC lock claim window is too short")
        if unlock != int(record.qsc_unlock_height) or \
                refund != int(record.qsc_refund_height):
            record.qsc_unlock_height = unlock
            record.qsc_refund_height = refund
            record.note("QSC lock window moved forward")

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
        """Confirm an ETH lock sent by the taker's browser wallet."""
        swap = self.eth.get_swap(record.hash_eth_hex)
        if swap.status != "open":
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
        swap = self.eth.get_swap(record.hash_eth_hex)
        if swap.status == "claimed":
            raise SwapError("ETH swap is already claimed")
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
        if swap.status != "open":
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
        self._verify_qsc_lock(qsc_record_b64, record.maker_qsc,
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
        height = self.qsc.height()
        if height < int(lock.unlock_height):
            raise SwapError("QSC claim window has not opened yet")
        if height >= int(lock.refund_height):
            raise SwapError("QSC claim window has closed")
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
        if swap.status != "open":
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

    def maker_lock_qsc(self, hash_eth_hex: str, hash_qsc_hex: str,
                       taker_eth: str, taker_qsc: str, amount_eth_wei: int,
                       amount_qsc_shor: int, unlock_height: int,
                       refund_height: int, trusted_hash_link: bool = False,
                       expected_rate=None, eth_lock_tx: str | None = None) -> SwapRecord:
        swap = self.eth.get_swap(hash_eth_hex)
        token = _norm_token(swap.token)
        symbol, _label, decimals, _min = self._asset(token)
        self._check_amounts(amount_eth_wei, amount_qsc_shor, token)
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
        # Refuse to lock QSC when the ETH lock ends too soon.
        need_blocks = (int(refund_height) - int(height)
                       + int(self.cfg.qsc_confirmations) + 2)
        need_seconds = need_blocks * int(self.cfg.qsc_block_interval)
        if int(swap.timeout) - int(self.clock()) < need_seconds:
            raise SwapError(
                "ETH lock expires too soon to lock QSC safely")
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
            # so the worker can find the lock with find_create_lock_tx.
            record.note(f"qsc lock submission unconfirmed: {exc}")
            self.store.save(record)
            raise
        record.qsc_lock_tx = lock_id
        record.qsc_lock_record_b64 = record_b64
        record.note("qsc locked")
        self.store.save(record)
        topup_amount = self.qsc_claim_topup(taker_qsc)
        if topup_amount <= 0:
            record.gas_topup_skipped = True
            record.note("taker has enough QSC for the claim fee")
            self.store.save(record)
            return record
        try:
            topup = self.qsc.transfer(self.qsc_key, bytes.fromhex(taker_qsc),
                                      topup_amount)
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
        self._verify_qsc_lock(record_b64, record.taker_qsc, record.maker_qsc,
                              record.amount_qsc_shor,
                              bytes.fromhex(record.hash_qsc_hex))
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
        self._verify_qsc_lock(qsc_record_b64, record.maker_qsc,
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
        height = self.qsc.height()
        if height < int(lock.unlock_height):
            raise SwapError("QSC claim window has not opened yet")
        if height >= int(lock.refund_height):
            raise SwapError("QSC claim window has closed")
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
        swap = self.eth.get_swap(record.hash_eth_hex)
        if swap.status == "claimed":
            record.status = "complete"
            self.store.save(record)
            return record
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
        token = _norm_token(eth_token)
        symbol, _label, decimals, _min = self._asset(token)
        self._check_amounts(amount_eth_wei, amount_qsc_shor, token)
        self._verify_hash_link(hash_eth_hex, hash_qsc_hex, trusted_hash_link)
        self._check_rate(amount_eth_wei, amount_qsc_shor, decimals,
                         expected_rate)
        self._verify_qsc_lock(qsc_record_b64, taker_qsc, self.qsc_key.address.hex(),
                              amount_qsc_shor, bytes.fromhex(hash_qsc_hex))
        info = self.qsc.lock_status(qsc_lock_tx, from_height=1,
                                    record_b64=qsc_record_b64)
        if info.status != "open":
            raise SwapError(f"QSC lock is {info.status}, not open")
        lock = decode_lock_record(qsc_record_b64)
        t2 = int(t2_seconds or self.cfg.t2_seconds)
        eth_timeout = int(self.clock()) + t2
        if int(lock.refund_height) <= self.qsc.height():
            raise SwapError("QSC lock already at refund height")
        min_refund = self.qsc.height() + blocks_for_seconds(
            2 * t2, self.cfg.qsc_block_interval,
            self.cfg.qsc_confirm_margin_blocks) - 1
        if int(lock.refund_height) < min_refund:
            raise SwapError(
                "QSC refund height leaves too little time after the ETH "
                "timeout")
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
        """Record a maker ETH lock found on chain after a lost reply."""
        swap = self.eth.get_swap(record.hash_eth_hex)
        if swap.status != "open":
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
