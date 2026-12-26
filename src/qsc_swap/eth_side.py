"""Ethereum side: minimal JSON-RPC client for QuantaSwap's HTLCv3 contract."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import requests
from eth_abi import decode as abi_decode, encode as abi_encode
from eth_account import Account
from eth_utils import keccak, to_checksum_address

LOCK_NATIVE = "lockNative(bytes32,address,uint256)"
LOCK_TOKEN = "lockToken(bytes32,address,address,uint256,uint256)"
CLAIM = "claim(bytes32,bytes32)"
REFUND = "refund(bytes32)"
GET_SWAP = "getSwap(bytes32)"
APPROVE = "approve(address,uint256)"
ALLOWANCE = "allowance(address,address)"
BALANCE_OF = "balanceOf(address)"
DECIMALS = "decimals()"
# Approvals are for the exact lock amount only, never unlimited: a bug or
# compromise in the HTLC contract can then take at most one swap's tokens.
# A nonzero allowance that is too small is reset to zero first (USDT refuses
# a nonzero-to-nonzero approve change).

GARDEN_INITIATE = "initiate(address,uint256,uint256,bytes32)"
GARDEN_REDEEM = "redeem(bytes32,bytes)"
GARDEN_REFUND = "refund(bytes32)"
GARDEN_ORDERS = "orders(bytes32)"
GARDEN_REDEEMED_TOPIC = "0x" + keccak(text="Redeemed(bytes32,bytes32,bytes)").hex()
GARDEN_REFUNDED_TOPIC = "0x" + keccak(text="Refunded(bytes32)").hex()

STATUS_NAMES = {0: "none", 1: "open", 2: "claimed", 3: "refunded"}
NATIVE_TOKEN = "0x" + "0" * 40
# claim()/refund() need estimateGas + DELIVERY_GAS_LIMIT (100k)
# + DELIVERY_GAS_RESERVE (150k) so a payout is not deferred to a credit.
SETTLEMENT_GAS_BUFFER = 250_000
# Explicit gas for secret-revealing claims (H5): eth_estimateGas would
# send the preimage to the RPC endpoint before broadcast, letting a
# malicious/compromised RPC claim the counterleg first. The limit is
# deliberately generous (claim + token transfer + delivery reserve);
# unused gas is refunded by the EVM. Refunds carry no secret and
# still estimate.
CLAIM_GAS_LIMIT = 500_000
GARDEN_CLAIM_GAS_LIMIT = 500_000

log = logging.getLogger(__name__)


def _norm_codehash(value) -> str:
    return str(value or "").strip().lower().removeprefix("0x")


class EthTxError(RuntimeError):
    """An ETH tx was signed/sent but its outcome is not known.

    ``tx_hash`` and ``raw_hex`` are set when the tx was signed and sent (or
    the send reply was lost), so the caller can save them and recover later.
    """

    def __init__(self, message: str, tx_hash: str | None = None,
                 raw_hex: str | None = None, purpose: str | None = None):
        super().__init__(message)
        self.tx_hash = tx_hash
        self.raw_hex = raw_hex
        self.purpose = purpose


def selector(signature: str) -> bytes:
    return keccak(text=signature)[:4]


def lock_native_data(hashlock_hex: str, recipient: str,
                     timeout_unix: int) -> str:
    data = selector(LOCK_NATIVE) + abi_encode(
        ["bytes32", "address", "uint256"],
        [bytes.fromhex(hashlock_hex.removeprefix("0x")),
         to_checksum_address(recipient), int(timeout_unix)])
    return "0x" + data.hex()


def lock_token_data(hashlock_hex: str, recipient: str, token: str,
                    amount_units: int, timeout_unix: int) -> str:
    data = selector(LOCK_TOKEN) + abi_encode(
        ["bytes32", "address", "address", "uint256", "uint256"],
        [bytes.fromhex(hashlock_hex.removeprefix("0x")),
         to_checksum_address(recipient), to_checksum_address(token),
         int(amount_units), int(timeout_unix)])
    return "0x" + data.hex()


def approve_data(spender: str, amount_units: int) -> str:
    data = selector(APPROVE) + abi_encode(
        ["address", "uint256"],
        [to_checksum_address(spender), int(amount_units)])
    return "0x" + data.hex()


def claim_data(hashlock_hex: str, preimage_hex: str) -> str:
    data = selector(CLAIM) + abi_encode(
        ["bytes32", "bytes32"],
        [bytes.fromhex(hashlock_hex.removeprefix("0x")),
         bytes.fromhex(preimage_hex.removeprefix("0x"))])
    return "0x" + data.hex()


def refund_data(hashlock_hex: str) -> str:
    data = selector(REFUND) + abi_encode(
        ["bytes32"], [bytes.fromhex(hashlock_hex.removeprefix("0x"))])
    return "0x" + data.hex()


@dataclass
class EthSwap:
    initiator: str
    recipient: str
    token: str
    amount: int
    timeout: int
    status: str
    preimage: str
    # Confirmation depth of the lock (open) or settlement (claimed /
    # refunded) when the adapter could determine it, else None. An open
    # lock shallower than the adapter's configured depth is reported as
    # status "pending", never "open" (H1).
    confirmations: int | None = None
    block_number: int | None = None
    # Garden (block-timelock) anchors (M8): the authoritative deadline
    # is a block height, not the estimated unix timeout.
    timelock_blocks: int | None = None
    deadline_block: int | None = None


class EthHTLC:
    def __init__(self, rpc_url: str, contract: str, chain_id: int,
                 confirmations: int = 1, timeout: float = 20.0,
                 expected_chain_id: int | None = None,
                 expected_codehash: str = "",
                 token_codehashes: dict | None = None,
                 require_codehash: bool = False):
        if not rpc_url:
            raise ValueError("eth_rpc is empty for this network profile")
        if not contract or int(contract, 16) == 0:
            raise ValueError("eth_htlc address is not configured for this network")
        self.rpc_url = rpc_url
        self.contract = to_checksum_address(contract)
        self.chain_id = int(chain_id)
        # H5 pins: the RPC must report this chain id, and the HTLC
        # runtime code must hash to the configured codehash.
        self.expected_chain_id = int(
            expected_chain_id if expected_chain_id is not None
            else chain_id)
        self.expected_codehash = _norm_codehash(expected_codehash)
        self.token_codehashes = {
            str(k).lower(): _norm_codehash(v)
            for k, v in (token_codehashes or {}).items() if v}
        self.require_codehash = bool(require_codehash)
        self._chain_verified = False
        self._verified_code: set[str] = set()
        self._verify_lock = threading.Lock()
        self._decimals_cache: dict[str, int] = {}
        self.confirmations = int(confirmations)
        self.timeout = timeout
        self._rpc_id = 0
        self._rpc_id_lock = threading.Lock()
        self._session_local = threading.local()
        self._pending_raw: dict[str, str] = {}
        # Held only for the nonce-reserve/sign/broadcast critical section
        # in _send, never across a receipt wait (H4), so one stuck tx does
        # not block settlements for other swaps from the same key.
        self._send_lock = threading.RLock()
        # Next nonce to use per sender address, reserved under _send_lock
        # before broadcast. Kept even if the broadcast reply is lost: the
        # tx may have landed, and reusing its nonce would collide.
        self._next_nonce: dict[str, int] = {}
        # Exact-amount approvals race if two locks for the same
        # owner/token/spender interleave (allowance read -> approve ->
        # lock). Serialize that sequence per token, not globally; the
        # lock confirmation wait still happens outside it.
        self._token_locks_guard = threading.Lock()
        self._token_locks: dict[tuple, threading.RLock] = {}
        # hashlock -> lock tx block, once found, for confirmation depth.
        self._lock_block_cache: dict[str, int] = {}
        # hashlock -> head at last fruitless lock-tx scan, so polling a
        # lock older than the scan window does not rescan every time.
        self._lock_scan_miss: dict[str, int] = {}

    @property
    def _session(self):
        session = getattr(self._session_local, "session", None)
        if session is None:
            session = requests.Session()
            self._session_local.session = session
        return session

    def _token_lock(self, owner: str, token: str, spender: str):
        key = (str(owner).lower(), str(token).lower(),
               str(spender).lower())
        with self._token_locks_guard:
            return self._token_locks.setdefault(key, threading.RLock())

    def get_transaction(self, txhash_hex: str):
        return self.rpc("eth_getTransactionByHash", [txhash_hex])

    # ---- H5 chain / contract pinning -------------------------------
    def _pinned_contracts(self):
        """(address, expected_codehash, label, required) to verify."""
        out = [(self.contract, self.expected_codehash, "HTLC contract",
                self.require_codehash)]
        out += [(addr, h, f"token {addr}", False)
                for addr, h in self.token_codehashes.items()]
        return out

    def _verify_contract_code(self, address: str, expected: str,
                              label: str, required: bool) -> None:
        addr = to_checksum_address(address)
        if addr.lower() in self._verified_code:
            return
        if required and not expected:
            raise RuntimeError(
                f"{label} codehash is not pinned in config "
                "(eth_htlc_codehash / token htlc_codehash); refusing "
                "to trust it on mainnet. Set the keccak256 of its "
                "runtime code from a trusted source first.")
        code = self.rpc("eth_getCode", [addr, "latest"])
        raw = bytes.fromhex(str(code or "0x").removeprefix("0x"))
        if not raw:
            raise RuntimeError(
                f"{label} {addr} has no contract code on this chain; "
                "refusing to trust the RPC/config")
        actual = keccak(raw).hex()
        if expected and actual != _norm_codehash(expected):
            raise RuntimeError(
                f"{label} codehash mismatch for {addr}: config pins "
                f"{_norm_codehash(expected)}, chain reports {actual}; "
                "refusing to continue (wrong chain, upgraded or "
                "substituted contract)")
        if not expected:
            log.warning(
                "%s %s codehash is not pinned in config (actual %s); "
                "pin it to detect contract substitution",
                label, addr, actual)
        self._verified_code.add(addr.lower())

    def verify_chain(self) -> None:
        """Verify eth_chainId and pinned contract code, fail closed.

        Cached after the first success; a failure is retried on the
        next call so a transient RPC error does not brick the adapter.
        """
        if self._chain_verified:
            return
        with self._verify_lock:
            if self._chain_verified:
                return
            raw = self.rpc("eth_chainId", [])
            actual = int(raw, 16) if isinstance(raw, str) else int(raw)
            if actual != int(self.expected_chain_id):
                raise RuntimeError(
                    f"ETH RPC chain id mismatch: config expects "
                    f"{self.expected_chain_id}, RPC reports {actual}; "
                    "refusing to continue")
            for address, expected, label, required in \
                    self._pinned_contracts():
                self._verify_contract_code(address, expected, label,
                                           required)
            self._chain_verified = True

    def _ensure_verified(self) -> None:
        self.verify_chain()

    def token_decimals(self, token: str) -> int:
        """On-chain ERC-20 decimals() (M6), cached per token."""
        addr = to_checksum_address(token)
        key = addr.lower()
        if key in self._decimals_cache:
            return self._decimals_cache[key]
        self._ensure_verified()
        pinned = self.token_codehashes.get(key, "")
        if pinned:
            self._verify_contract_code(addr, pinned, f"token {addr}",
                                       False)
        value = self._call_uint(addr, selector(DECIMALS))
        if not 0 <= int(value) <= 255:
            raise RuntimeError(f"token {addr} reported invalid decimals")
        self._decimals_cache[key] = int(value)
        return int(value)

    def _settle_tx_info(self, tx_hash: str, expected_to: str,
                        expected_from: str) -> dict:
        """Mined, successful settle tx facts (M3), or raise ValueError.

        Returns block_number/confirmations/block_timestamp. Depth is
        reported, not enforced here: the engine decides whether the
        marking is final or pending confirmation.
        """
        tx = self.get_transaction(tx_hash)
        if not isinstance(tx, dict):
            raise ValueError("ETH transaction not found")
        if str(tx.get("to") or "").lower() != str(expected_to).lower():
            raise ValueError("ETH transaction is not for the HTLC contract")
        if str(tx.get("from") or "").lower() != str(expected_from).lower():
            raise ValueError("ETH transaction sender does not match")
        value = tx.get("value")
        if value is not None:
            value_int = int(value, 16) if isinstance(value, str) \
                else int(value)
            if value_int != 0:
                raise ValueError("ETH settle transaction carries value")
        tx_chain = tx.get("chainId")
        if tx_chain is not None:
            tx_chain_int = int(tx_chain, 16) \
                if isinstance(tx_chain, str) else int(tx_chain)
            if tx_chain_int != int(self.expected_chain_id):
                raise ValueError("ETH transaction chain id does not match")
        block = tx.get("blockNumber")
        if block is None:
            raise ValueError("ETH transaction is not mined yet")
        block_number = int(block, 16) if isinstance(block, str) \
            else int(block)
        receipt = self.get_receipt(tx_hash)
        if not isinstance(receipt, dict):
            raise ValueError("ETH transaction receipt not found")
        status = receipt.get("status")
        if status is not None and int(status, 16) != 1:
            raise ValueError("ETH transaction reverted")
        receipt_block = receipt.get("blockNumber")
        if receipt_block is not None:
            rb = int(receipt_block, 16) \
                if isinstance(receipt_block, str) else int(receipt_block)
            if rb != block_number:
                raise ValueError("ETH receipt block does not match the tx")
        head = self.block_number()
        timestamp = None
        try:
            blk = self.rpc("eth_getBlockByNumber",
                           [hex(block_number), False])
            if isinstance(blk, dict) and blk.get("timestamp") is not None:
                ts = blk["timestamp"]
                timestamp = int(ts, 16) if isinstance(ts, str) else int(ts)
        except Exception:
            timestamp = None
        return {"tx": tx, "block_number": block_number,
                "confirmations": max(0, head - block_number + 1),
                "block_timestamp": timestamp}

    def check_settle_tx(self, tx_hash: str, expected_from: str,
                        hashlock_hex: str, kind: str) -> dict:
        """Raise ValueError unless tx_hash is this swap's claim/refund.

        Verifies contents (contract, sender, selector, hashlock, and
        for a claim that the preimage really hashes to the hashlock),
        that it is mined and successful, and returns its depth and
        block timestamp for the engine's confirmation/timeout checks.
        """
        self._ensure_verified()
        info = self._settle_tx_info(tx_hash, self.contract, expected_from)
        data = str(info["tx"].get("input") or
                   info["tx"].get("data") or "").lower()
        want_sel = "0x" + selector(CLAIM if kind == "claim" else REFUND).hex()
        if not data.startswith(want_sel):
            raise ValueError(f"ETH transaction is not a {kind}")
        want_hash = str(hashlock_hex).lower().removeprefix("0x")
        if data[10:74] != want_hash:
            raise ValueError("ETH transaction hashlock does not match")
        if kind == "claim":
            if len(data) != 2 + 4 * 2 + 64 * 2:
                raise ValueError("ETH claim calldata has the wrong length")
            preimage = bytes.fromhex(data[74:138])
            if hashlib.sha256(preimage).hexdigest() != want_hash:
                raise ValueError(
                    "ETH claim preimage does not match the hashlock")
            info["preimage"] = preimage.hex()
        elif len(data) != 2 + 4 * 2 + 64:
            raise ValueError("ETH refund calldata has the wrong length")
        return info

    def find_claim_secret(self, hashlock_hex: str,
                          scan_blocks: int = 2000) -> str | None:
        """Recover a revealed preimage from recent claim txs (M4)."""
        want = str(hashlock_hex).lower().removeprefix("0x")
        latest = self.block_number()
        want_sel = "0x" + selector(CLAIM).hex()
        numbers = (n for chunk in self._scan_block_numbers(
            latest, int(scan_blocks)) for n in chunk)
        for number in numbers:
            block = self.rpc("eth_getBlockByNumber", [hex(number), True])
            if not block:
                continue
            for tx in block.get("transactions", []):
                if not isinstance(tx, dict):
                    continue
                if str(tx.get("to") or "").lower() != \
                        self.contract.lower():
                    continue
                data = str(tx.get("input") or tx.get("data") or "").lower()
                if not data.startswith(want_sel) or data[10:74] != want:
                    continue
                if len(data) != 138:
                    continue
                preimage = bytes.fromhex(data[74:138])
                if hashlib.sha256(preimage).hexdigest() == want:
                    return preimage.hex()
        return None

    # ---- JSON-RPC ---------------------------------------------------
    def rpc(self, method: str, params: list):
        with self._rpc_id_lock:
            self._rpc_id += 1
            rpc_id = self._rpc_id
        res = self._session.post(
            self.rpc_url, timeout=self.timeout,
            json={"jsonrpc": "2.0", "id": rpc_id, "method": method,
                  "params": params})
        res.raise_for_status()
        body = res.json()
        if "error" in body:
            raise RuntimeError(f"eth RPC {method}: {body['error']}")
        return body.get("result")

    def block_number(self) -> int:
        return int(self.rpc("eth_blockNumber", []), 16)

    def balance(self, address: str) -> int:
        return int(self.rpc("eth_getBalance", [address, "latest"]), 16)

    def latest_block_timestamp(self) -> int:
        block = self.rpc("eth_getBlockByNumber", ["latest", False])
        return int(block["timestamp"], 16)

    # ---- ERC-20 reads ------------------------------------------------
    def _call_uint(self, token: str, data: bytes) -> int:
        raw = self.rpc("eth_call", [{"to": to_checksum_address(token),
                                     "data": "0x" + data.hex()}, "latest"])
        if not raw or raw == "0x":
            raise RuntimeError(f"empty eth_call result from token {token}")
        return int(abi_decode(["uint256"],
                              bytes.fromhex(raw.removeprefix("0x")))[0])

    def token_balance(self, token: str, owner: str) -> int:
        self._ensure_verified()
        data = selector(BALANCE_OF) + abi_encode(["address"],
                                                 [to_checksum_address(owner)])
        return self._call_uint(token, data)

    def token_allowance(self, token: str, owner: str, spender: str) -> int:
        self._ensure_verified()
        data = selector(ALLOWANCE) + abi_encode(
            ["address", "address"],
            [to_checksum_address(owner), to_checksum_address(spender)])
        return self._call_uint(token, data)

    # ---- fee bounds --------------------------------------------------
    def _lock_spender(self, token: str | None) -> str:
        return self.contract

    def gas_price(self) -> int:
        return int(self.rpc("eth_gasPrice", []), 16)

    def fee_upper_bound(self, gas_units: int) -> int:
        """Worst-case wei cost of one tx with this gas limit.

        Uses the same fee rule as ``_send``:
        maxFeePerGas = 2 * gasPrice + priority fee.
        """
        gas_price = self.gas_price()
        priority = min(max(gas_price // 2, 1), 2 * 10 ** 9)
        return (gas_price * 2 + priority) * int(gas_units)

    def lock_fee_upper_bound(self, token: str | None, owner: str,
                             amount_units: int) -> int:
        """Worst-case wei cost of one lock tx and any approval txs."""
        token_addr = str(token or NATIVE_TOKEN).lower()
        if token_addr == NATIVE_TOKEN:
            return self.fee_upper_bound(150_000)
        units = 350_000  # lockToken gas limit plus buffer
        try:
            allowance = self.token_allowance(
                token_addr, owner, self._lock_spender(token_addr))
            approve_needed = allowance < int(amount_units)
            reset_needed = 0 < allowance < int(amount_units)
        except Exception:
            # No approval is sent here; assume the worst case (reset plus
            # approve) so the bound never understates the lock cost. The
            # lock itself fails closed if the allowance cannot be read.
            approve_needed = reset_needed = True
        if approve_needed:
            units += 120_000  # approve gas limit plus buffer
            if reset_needed:
                units += 120_000  # reset to zero first (USDT rule)
        return self.fee_upper_bound(units)

    def settlement_fee_upper_bound(self) -> int:
        """Worst-case wei cost of one claim or refund tx."""
        return self.fee_upper_bound(CLAIM_GAS_LIMIT)

    # ---- contract reads --------------------------------------------
    def _get_swap_at(self, hashlock_hex: str, block_tag) -> EthSwap:
        data = selector(GET_SWAP) + abi_encode(
            ["bytes32"], [bytes.fromhex(hashlock_hex.removeprefix("0x"))])
        raw = self.rpc("eth_call", [{"to": self.contract, "data": "0x" + data.hex()},
                                    block_tag])
        values = abi_decode(
            ["address", "address", "address", "uint256", "uint256", "uint8",
             "bytes32"], bytes.fromhex(raw.removeprefix("0x")))
        return EthSwap(
            initiator=values[0], recipient=values[1], token=values[2],
            amount=int(values[3]), timeout=int(values[4]),
            status=STATUS_NAMES.get(int(values[5]), "unknown"),
            preimage="0x" + bytes(values[6]).hex())

    def _lock_tx_block(self, hashlock_hex: str,
                       lock_tx: str | None) -> int | None:
        """Block of the lock tx for this hashlock, or None if not mined.

        A supplied lock_tx is verified to be a lock call to this contract
        carrying this hashlock, so an unrelated old tx cannot fake depth
        for a fresh lock. Without one, recent blocks are scanned (the
        result is cached). Raises on a mismatched supplied tx.
        """
        key = str(hashlock_hex).lower().removeprefix("0x")
        cached = self._lock_block_cache.get(key)
        if cached is not None and not lock_tx:
            return cached
        if lock_tx:
            tx_hash = lock_tx
        else:
            head = self.block_number()
            miss = self._lock_scan_miss.get(key)
            if miss is not None and head - miss < 32:
                return None
            # Depth polling only needs a recent window (an older open
            # lock is proven by the confirmed-height read); the wide
            # recovery scan is for explicit find_lock_tx callers.
            tx_hash = self.find_lock_tx(hashlock_hex, scan_blocks=2000)
            if not tx_hash:
                self._lock_scan_miss[key] = head
                return None
        tx = self.get_transaction(tx_hash)
        if not isinstance(tx, dict):
            if lock_tx:
                raise RuntimeError("ETH lock transaction not found")
            return None
        if str(tx.get("to") or "").lower() != self.contract.lower():
            raise RuntimeError(
                "ETH lock transaction is not for the HTLC contract")
        data = str(tx.get("input") or tx.get("data") or "").lower()
        selectors = ("0x" + selector(LOCK_NATIVE).hex(),
                     "0x" + selector(LOCK_TOKEN).hex())
        if not data.startswith(selectors) or data[10:74] != key:
            raise RuntimeError(
                "ETH lock transaction does not match this hashlock")
        block = tx.get("blockNumber")
        if block is None:
            return None
        block_number = int(block, 16) if isinstance(block, str) \
            else int(block)
        self._lock_block_cache[key] = block_number
        return block_number

    def get_swap(self, hashlock_hex: str,
                 lock_tx: str | None = None) -> EthSwap:
        """Swap state, with confirmation depth enforced on open locks.

        An open lock with fewer than ``self.confirmations`` confirmations
        (lock tx block vs current head) is reported as "pending", not
        "open", so no caller locks a counterleg or reveals a secret
        against a lock a reorg could still erase. Depth is proven by the
        lock tx block when known, else by the lock already being open at
        the confirmed height head-(confirmations-1), else by scanning for
        the lock tx. Anything undeterminable fails closed as "pending".
        Terminal claimed/refunded states are reported as-is (the secret is
        already revealed; settlement must not wait), with depth reported
        when known. With confirmations <= 1 (devnet) no extra RPCs are
        made beyond the one-time H5 chain/codehash verification.
        """
        self._ensure_verified()
        swap = self._get_swap_at(hashlock_hex, "latest")
        need = max(1, int(self.confirmations))
        if swap.status != "open" or need <= 1:
            if swap.status != "none" and need <= 1:
                swap.confirmations = 1
            return swap
        head = self.block_number()
        depth = None
        block_number = None
        if lock_tx:
            block_number = self._lock_tx_block(hashlock_hex, lock_tx)
            if block_number is not None:
                depth = head - block_number + 1
        else:
            confirmed_height = head - need + 1
            if confirmed_height >= 0:
                try:
                    at_depth = self._get_swap_at(
                        hashlock_hex, hex(confirmed_height))
                except Exception:
                    at_depth = None
                if at_depth is not None and at_depth.status == "open" and \
                        at_depth.initiator.lower() == swap.initiator.lower() \
                        and int(at_depth.amount) == int(swap.amount) \
                        and int(at_depth.timeout) == int(swap.timeout):
                    depth = need  # at least the required depth
            if depth is None:
                block_number = self._lock_tx_block(hashlock_hex, None)
                if block_number is not None:
                    depth = head - block_number + 1
        swap.confirmations = depth
        swap.block_number = block_number
        if depth is None or depth < need:
            swap.status = "pending"
        return swap

    # ---- writes -----------------------------------------------------
    def _send(self, key, data: bytes, value: int = 0,
              gas_buffer: int = 0, to: str | None = None,
              purpose: str = "tx", gas_limit: int | None = None) -> str:
        self._ensure_verified()
        target = to_checksum_address(to) if to else self.contract
        if gas_limit is None:
            tx_for_estimate = {"from": key.address, "to": target,
                               "data": "0x" + data.hex(),
                               "value": hex(value)}
            estimate = int(
                self.rpc("eth_estimateGas", [tx_for_estimate]), 16)
            gas_limit = estimate + gas_buffer
        # else: explicit gas, no estimateGas. Claim paths use this so
        # the preimage is never sent to the RPC before broadcast (H5).
        gas_price = int(self.rpc("eth_gasPrice", []), 16)
        priority = min(max(gas_price // 2, 1), 2 * 10 ** 9)
        max_fee = gas_price * 2 + priority
        # Critical section (H4): reserve the nonce, sign and broadcast
        # under the send lock so concurrent swaps from one key get unique,
        # in-order nonces. The receipt wait (_confirm) is outside it.
        with self._send_lock:
            pending = int(self.rpc("eth_getTransactionCount",
                                   [key.address, "pending"]), 16)
            addr = str(key.address).lower()
            nonce = max(pending, self._next_nonce.get(addr, 0))
            # Reserve before broadcast: a lost reply does not prove the
            # node dropped the tx, and its nonce must not be reused.
            self._next_nonce[addr] = nonce + 1
            tx = {
                "type": 2,
                "chainId": self.chain_id,
                "nonce": nonce,
                "to": target,
                "value": value,
                "gas": gas_limit,
                "maxFeePerGas": max_fee,
                "maxPriorityFeePerGas": priority,
                "data": "0x" + data.hex(),
            }
            signed = Account.sign_transaction(tx, key.key)
            raw = getattr(signed, "raw_transaction", None) or getattr(
                signed, "rawTransaction", None)
            raw_hex = "0x" + bytes(raw).hex()
            local_hash = "0x" + bytes(signed.hash).hex()
            self._pending_raw[local_hash.lower()] = raw_hex
            try:
                sent = self.rpc("eth_sendRawTransaction", [raw_hex])
            except Exception as exc:
                # The node may have accepted the tx before the reply was
                # lost. Keep the signed tx and its hash so the caller can
                # recover it.
                raise EthTxError(f"ETH send failed: {exc}",
                                 tx_hash=local_hash, raw_hex=raw_hex,
                                 purpose=purpose) from exc
            tx_hash = str(sent or local_hash)
            self._pending_raw[tx_hash.lower()] = raw_hex
            return tx_hash

    def _confirm(self, tx_hash: str, purpose: str = "tx") -> str:
        """Wait for an ETH receipt; keep the tx hash on a wait error."""
        try:
            self.wait_receipt(tx_hash)
        except Exception as exc:
            with self._send_lock:
                raw_hex = self._pending_raw.get(tx_hash.lower())
            raise EthTxError(
                f"ETH {purpose} tx {tx_hash} not confirmed: {exc}",
                tx_hash=tx_hash, raw_hex=raw_hex,
                purpose=purpose) from exc
        with self._send_lock:
            self._pending_raw.pop(tx_hash.lower(), None)
        return tx_hash

    def resend_raw(self, raw_hex: str) -> str | None:
        """Send a previously signed raw transaction again (idempotent)."""
        try:
            sent = self.rpc("eth_sendRawTransaction", [raw_hex])
        except Exception as exc:
            raise EthTxError(f"ETH resend failed: {exc}",
                             raw_hex=raw_hex) from exc
        return str(sent) if sent else None

    # Default recovery scan window (M8): ~1.4 days of Ethereum blocks.
    # Callers that poll pass a smaller scan_blocks explicitly.
    FIND_LOCK_SCAN_BLOCKS = 10_000
    SCAN_CHUNK_BLOCKS = 500

    def _scan_block_numbers(self, latest: int, scan_blocks: int,
                            chunk_blocks: int | None = None):
        """Block numbers newest-first, grouped in bounded chunks.

        Chunking keeps one recovery scan from issuing an unbounded
        burst of RPCs without checkpoints and lets callers page with
        find_lock_tx_page instead of rescanning from the head.
        """
        chunk = max(1, int(chunk_blocks or self.SCAN_CHUNK_BLOCKS))
        start = max(0, int(latest) - max(1, int(scan_blocks)) + 1)
        high = int(latest)
        while high >= start:
            low = max(start, high - chunk + 1)
            yield range(high, low - 1, -1)
            high = low - 1

    def find_lock_tx_page(self, hashlock_hex: str,
                          scan_blocks: int | None = None,
                          chunk_blocks: int | None = None,
                          before_block: int | None = None):
        """One page of the lock-tx scan: (tx_hash | None, next_cursor).

        ``next_cursor`` is the block to pass as ``before_block`` for
        the next (older) page, or None when the window is exhausted.
        An RPC error raises, so a read error is never "not found".
        """
        want = str(hashlock_hex).lower().removeprefix("0x")
        latest = self.block_number() if before_block is None \
            else int(before_block)
        window = int(scan_blocks or self.FIND_LOCK_SCAN_BLOCKS)
        selectors = ("0x" + selector(LOCK_NATIVE).hex(),
                     "0x" + selector(LOCK_TOKEN).hex())
        for numbers in self._scan_block_numbers(
                latest, window, chunk_blocks):
            for number in numbers:
                block = self.rpc("eth_getBlockByNumber",
                                 [hex(number), True])
                if not block:
                    continue
                for tx in block.get("transactions", []):
                    if not isinstance(tx, dict):
                        continue
                    if str(tx.get("to") or "").lower() != \
                            self.contract.lower():
                        continue
                    data = str(tx.get("input")
                               or tx.get("data") or "").lower()
                    if not data.startswith(selectors):
                        continue
                    # The bytes32 hashlock is the first argument.
                    if data[10:74] == want:
                        return str(tx.get("hash")), None
            # One chunk per page.
            low = numbers.stop + 1
            return None, (low - 1 if low > 0 else None)
        return None, None

    def find_lock_tx(self, hashlock_hex: str,
                     scan_blocks: int | None = None,
                     chunk_blocks: int | None = None) -> str | None:
        """Find the lock transaction for a hashlock in recent blocks.

        The base HTLC contract has no order registry, so scan block
        transactions from the latest block back, in chunks, over a
        wider default window than the old 2000 blocks (M8).
        """
        remaining = int(scan_blocks or self.FIND_LOCK_SCAN_BLOCKS)
        key = str(hashlock_hex).lower().removeprefix("0x")
        if remaining >= 2000:
            # A wide fruitless scan is not repeated every poll: the
            # miss is cached for 32 blocks (recovery may lag that
            # long, but a 10k-block scan per poll is self-DoS).
            head = self.block_number()
            miss = self._lock_scan_miss.get(key)
            if miss is not None and head - miss < 32:
                return None
        else:
            head = None
        cursor = None
        while remaining > 0:
            page = min(remaining,
                       int(chunk_blocks or self.SCAN_CHUNK_BLOCKS))
            tx, cursor = self.find_lock_tx_page(
                hashlock_hex, scan_blocks=page,
                chunk_blocks=chunk_blocks, before_block=cursor)
            if tx:
                return tx
            remaining -= page
            if cursor is None:
                break
        if head is not None:
            self._lock_scan_miss[key] = head
        return None

    def lock_native(self, key, hashlock_hex: str, recipient: str,
                    amount_wei: int, timeout_unix: int) -> str:
        data = bytes.fromhex(lock_native_data(
            hashlock_hex, recipient, timeout_unix).removeprefix("0x"))
        tx = self._send(key, data, value=int(amount_wei), gas_buffer=50_000,
                        purpose="lock")
        return self._confirm(tx, "lock")

    def approve(self, key, token: str, spender: str,
                amount_units: int) -> str:
        data = bytes.fromhex(
            approve_data(spender, int(amount_units)).removeprefix("0x"))
        tx = self._send(key, data, gas_buffer=50_000, to=token,
                        purpose="approve")
        return self._confirm(tx, "approve")

    def _approval_amounts(self, token: str, owner: str, spender: str,
                          amount_units: int) -> list[int]:
        """Approve amounts needed before locking ``amount_units``.

        Exact-amount only: [] if the existing allowance already covers the
        lock, else [amount_units], preceded by a reset to zero when a
        smaller nonzero allowance exists (USDT refuses a nonzero-to-nonzero
        approve change). Fails closed: if the allowance cannot be read,
        raise instead of approving without knowing the current allowance.
        """
        try:
            allowance = self.token_allowance(token, owner, spender)
        except Exception as exc:
            raise RuntimeError(
                "could not read token allowance; refusing to approve "
                "or lock") from exc
        if allowance >= int(amount_units):
            return []
        if allowance > 0:
            return [0, int(amount_units)]
        return [int(amount_units)]

    def lock_token(self, key, hashlock_hex: str, recipient: str, token: str,
                   amount_units: int, timeout_unix: int) -> str:
        token = to_checksum_address(token)
        # Per-token lock across allowance/approve/lock-broadcast so exact
        # approvals cannot race; the lock receipt wait is outside it, and
        # other tokens/claims/refunds are not blocked (H4).
        with self._token_lock(key.address, token, self.contract):
            for amount in self._approval_amounts(
                    token, key.address, self.contract, amount_units):
                self.approve(key, token, self.contract, amount)
            data = bytes.fromhex(lock_token_data(
                hashlock_hex, recipient, token, int(amount_units),
                timeout_unix).removeprefix("0x"))
            tx = self._send(key, data, gas_buffer=80_000, purpose="lock")
        return self._confirm(tx, "lock")

    def claim(self, key, hashlock_hex: str, preimage_hex: str) -> str:
        data = bytes.fromhex(
            claim_data(hashlock_hex, preimage_hex).removeprefix("0x"))
        tx = self._send(key, data, purpose="claim",
                        gas_limit=CLAIM_GAS_LIMIT)
        return self._confirm(tx, "claim")

    def refund(self, key, hashlock_hex: str) -> str:
        data = bytes.fromhex(refund_data(hashlock_hex).removeprefix("0x"))
        tx = self._send(key, data, gas_buffer=SETTLEMENT_GAS_BUFFER,
                        purpose="refund")
        return self._confirm(tx, "refund")

    # ---- unsigned transactions for a browser wallet ----------------
    def _request(self, data_hex: str, value: int = 0,
                 from_addr: str | None = None,
                 gas_buffer: int = 0,
                 gas_limit: int | None = None) -> dict:
        self._ensure_verified()
        req = {"to": self.contract, "data": data_hex,
               "value": str(int(value)), "chain_id": self.chain_id}
        if gas_limit is not None:
            # Explicit gas: no estimateGas with the secret (H5). The
            # browser wallet is handed gas_limit and must not need to
            # estimate the claim itself.
            req["gas_limit"] = str(int(gas_limit))
        elif from_addr:
            try:
                estimate = int(self.rpc("eth_estimateGas", [{
                    "from": to_checksum_address(from_addr),
                    "to": req["to"], "data": data_hex,
                    "value": hex(int(value))}]), 16)
                req["gas_limit"] = str(estimate + int(gas_buffer))
            except Exception:
                pass
        return req

    def _approval_request(self, token: str, amount_units: int) -> dict:
        return {"to": to_checksum_address(token),
                "data": approve_data(self.contract, int(amount_units)),
                "value": "0", "chain_id": self.chain_id}

    def lock_request(self, hashlock_hex: str, recipient: str,
                     amount_units: int, timeout_unix: int,
                     token: str | None = None,
                     owner: str | None = None) -> dict:
        token_addr = to_checksum_address(token) if token else NATIVE_TOKEN
        if token_addr.lower() == NATIVE_TOKEN:
            return self._request(
                lock_native_data(hashlock_hex, recipient, timeout_unix),
                amount_units, from_addr=owner, gas_buffer=50_000)
        if not owner:
            # Without the owner the allowance cannot be checked; fail
            # closed rather than emit a blind approval sequence.
            raise ValueError("owner is required for a token lock request")
        amounts = self._approval_amounts(token_addr, owner, self.contract,
                                         amount_units)
        req = self._request(
            lock_token_data(hashlock_hex, recipient, token_addr,
                            int(amount_units), timeout_unix),
            0, from_addr=owner, gas_buffer=100_000)
        req["token"] = token_addr
        req["approvals"] = [self._approval_request(token_addr, amount)
                            for amount in amounts]
        return req

    def claim_request(self, hashlock_hex: str, preimage_hex: str,
                      from_addr: str | None = None) -> dict:
        return self._request(
            claim_data(hashlock_hex, preimage_hex), from_addr=from_addr,
            gas_limit=CLAIM_GAS_LIMIT)

    def refund_request(self, hashlock_hex: str,
                       from_addr: str | None = None) -> dict:
        return self._request(
            refund_data(hashlock_hex), from_addr=from_addr,
            gas_buffer=SETTLEMENT_GAS_BUFFER)

    # ---- receipts / waiting ----------------------------------------
    def get_receipt(self, txhash_hex: str):
        return self.rpc("eth_getTransactionReceipt", [txhash_hex])

    def wait_receipt(self, txhash_hex: str, timeout: float = 1200.0,
                     poll: float = 1.0,
                     confirmations: int | None = None) -> dict:
        need = self.confirmations if confirmations is None \
            else int(confirmations)
        deadline = time.time() + timeout
        while True:
            receipt = self.get_receipt(txhash_hex)
            if receipt and int(receipt.get("blockNumber", "0x0"), 16) > 0:
                if int(receipt.get("status", "0x1"), 16) != 1:
                    raise RuntimeError(f"ETH tx reverted: {txhash_hex}")
                if self.block_number() - int(receipt["blockNumber"], 16) + 1 >= \
                        max(1, need):
                    return receipt
            if time.time() >= deadline:
                raise TimeoutError(f"ETH tx {txhash_hex} not confirmed in {timeout}s")
            time.sleep(poll)

    def wait_swap(self, hashlock_hex: str, status: str, timeout: float = 600.0,
                  poll: float = 2.0) -> EthSwap:
        deadline = time.time() + timeout
        while True:
            swap = self.get_swap(hashlock_hex)
            if swap.status == status:
                return swap
            if time.time() >= deadline:
                raise TimeoutError(
                    f"ETH swap {hashlock_hex} not {status} in {timeout}s")
            time.sleep(poll)


# ---- Garden Finance HTLC ERC-20 adapter ------------------------------
def _b32(hexstr: str) -> bytes:
    return bytes.fromhex(str(hexstr).removeprefix("0x"))


def garden_order_id(chain_id: int, hashlock_hex: str, initiator: str,
                    redeemer: str, timelock_blocks: int, amount_units: int,
                    contract: str) -> str:
    """Garden order id: sha256(abi.encode(chainid, secretHash, initiator,
    redeemer, timelockBlocks, amount, contract))."""
    data = abi_encode(
        ["uint256", "bytes32", "address", "address", "uint256", "uint256",
         "address"],
        [int(chain_id), _b32(hashlock_hex), to_checksum_address(initiator),
         to_checksum_address(redeemer), int(timelock_blocks),
         int(amount_units), to_checksum_address(contract)])
    return hashlib.sha256(data).hexdigest()


def garden_initiate_data(secret_hash_hex: str, redeemer: str,
                         timelock_blocks: int, amount_units: int) -> str:
    data = selector(GARDEN_INITIATE) + abi_encode(
        ["address", "uint256", "uint256", "bytes32"],
        [to_checksum_address(redeemer), int(timelock_blocks),
         int(amount_units), _b32(secret_hash_hex)])
    return "0x" + data.hex()


def garden_redeem_data(order_id_hex: str, preimage_hex: str) -> str:
    data = selector(GARDEN_REDEEM) + abi_encode(
        ["bytes32", "bytes"],
        [_b32(order_id_hex), _b32(preimage_hex)])
    return "0x" + data.hex()


def garden_refund_data(order_id_hex: str) -> str:
    data = selector(GARDEN_REFUND) + abi_encode(
        ["bytes32"], [_b32(order_id_hex)])
    return "0x" + data.hex()


class GardenRegistryError(RuntimeError):
    """The Garden order registry is corrupt or could not be persisted.

    Raised instead of silently treating the registry as empty: losing the
    hashlock -> order mapping can make locked funds unclaimable (H2).
    """


# One lock per registry path, shared by every GardenHTLC instance in this
# process that points at the same file.
_REGISTRY_LOCKS_GUARD = threading.Lock()
_REGISTRY_LOCKS: dict[str, threading.RLock] = {}


def _registry_lock_for(path: Path | None) -> threading.RLock:
    if path is None:
        return threading.RLock()
    key = str(path.resolve())
    with _REGISTRY_LOCKS_GUARD:
        return _REGISTRY_LOCKS.setdefault(key, threading.RLock())


_GARDEN_ENTRY_KEYS = ("order_id", "htlc", "token", "initiator", "redeemer",
                      "amount", "timelock_blocks")


def _validate_registry(data, path) -> dict:
    if not isinstance(data, dict):
        raise GardenRegistryError(
            f"Garden order registry {path} is corrupt: not a JSON object")
    for key, entry in data.items():
        if not isinstance(entry, dict) or any(
                k not in entry for k in _GARDEN_ENTRY_KEYS):
            raise GardenRegistryError(
                f"Garden order registry {path} is corrupt: entry "
                f"{key!r} is missing order fields")
    return data


def _preserve_corrupt_registry(path: Path) -> Path | None:
    """Copy a corrupt registry aside (0600) for manual recovery."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    for suffix in (".corrupt", ".corrupt-1", ".corrupt-2", ".corrupt-3"):
        candidate = path.with_name(path.name + suffix)
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                         0o600)
        except FileExistsError:
            continue
        except OSError:
            return None
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        return candidate
    return None


def _load_registry(path: Path) -> dict:
    """Load the registry, failing closed on any corruption (H2).

    A missing file is an empty registry. A present but unreadable/invalid
    file is preserved as a .corrupt copy and raises: silently starting
    from {} would orphan every order it held.
    """
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
        return _validate_registry(data, path)
    except GardenRegistryError:
        preserved = _preserve_corrupt_registry(path)
        raise GardenRegistryError(
            f"Garden order registry {path} is corrupt; refusing to "
            f"continue with an empty registry"
            + (f" (preserved copy: {preserved})" if preserved else ""))
    except Exception as exc:
        preserved = _preserve_corrupt_registry(path)
        raise GardenRegistryError(
            f"Garden order registry {path} is corrupt ({exc}); refusing "
            f"to continue with an empty registry"
            + (f" (preserved copy: {preserved})" if preserved else "")
        ) from exc


class GardenHTLC(EthHTLC):
    """Ethereum leg on Garden Finance's audited per-token HTLC contracts.

    Garden locks are keyed by an order id derived from the lock parameters.
    This adapter keeps a small local registry (state_dir/eth_orders.json) that
    maps our hashlock swap id to the order id and its lock parameters.
    Timelocks are in Ethereum blocks; the adapter converts the unix deadline
    used by the swap engine to blocks and back.
    """
    BLOCK_SECONDS = 12

    def __init__(self, rpc_url: str, chain_id: int, token_htlcs: dict,
                 confirmations: int = 1, registry_path=None,
                 timeout: float = 20.0,
                 expected_chain_id: int | None = None,
                 htlc_codehashes: dict | None = None,
                 token_codehashes: dict | None = None,
                 require_codehash: bool = False,
                 sign_ttl_seconds: int = 900,
                 max_timelock_blocks: int = 0):
        if not rpc_url:
            raise ValueError("eth_rpc is empty for this network profile")
        if not token_htlcs:
            raise ValueError("token HTLC contracts are not configured")
        self.rpc_url = rpc_url
        self.contract = ""
        self.chain_id = int(chain_id)
        self.expected_chain_id = int(
            expected_chain_id if expected_chain_id is not None
            else chain_id)
        self.expected_codehash = ""
        self.htlc_codehashes = {
            str(k).lower(): _norm_codehash(v)
            for k, v in (htlc_codehashes or {}).items() if v}
        self.token_codehashes = {
            str(k).lower(): _norm_codehash(v)
            for k, v in (token_codehashes or {}).items() if v}
        self.require_codehash = bool(require_codehash)
        self._chain_verified = False
        self._verified_code: set[str] = set()
        self._verify_lock = threading.Lock()
        self._decimals_cache: dict[str, int] = {}
        self.confirmations = int(confirmations)
        self.timeout = timeout
        self._rpc_id = 0
        self._rpc_id_lock = threading.Lock()
        self._session_local = threading.local()
        self._pending_raw = {}
        self._send_lock = threading.RLock()
        self._next_nonce: dict[str, int] = {}
        self._token_locks_guard = threading.Lock()
        self._token_locks: dict[tuple, threading.RLock] = {}
        self._lock_block_cache: dict[str, int] = {}
        self._lock_scan_miss: dict[str, int] = {}
        self.token_htlcs = {
            str(token).lower(): to_checksum_address(htlc)
            for token, htlc in token_htlcs.items() if htlc}
        # M8: a prepared lock request expires for signing after this
        # long, and no lock may carry a timelock over the cap (M7).
        self.sign_ttl_seconds = max(60, int(sign_ttl_seconds or 900))
        self.max_timelock_blocks = int(max_timelock_blocks or 0) or \
            (86_400 // self.BLOCK_SECONDS)
        self.registry_path = Path(registry_path) if registry_path else None
        self._registry_lock = _registry_lock_for(self.registry_path)
        self.orders = {}
        if self.registry_path:
            with self._registry_lock:
                self.orders = _load_registry(self.registry_path)

    # ---- local order registry --------------------------------------
    @staticmethod
    def _key(hashlock_hex: str) -> str:
        return str(hashlock_hex).removeprefix("0x").lower()

    def _save_registry(self) -> None:
        """Persist the registry atomically and durably (H2).

        Write a unique temp file in the same directory (mode 0600 from
        creation), fsync it, rename over the registry, then fsync the
        directory. Entries another instance/process wrote to disk since
        this instance loaded are merged in first, never overwritten away.
        A corrupt on-disk registry fails closed instead of being replaced.
        """
        if not self.registry_path:
            return
        path = self.registry_path
        with self._registry_lock:
            merged = _load_registry(path)
            merged.update(self.orders)
            self.orders = merged
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self.orders, indent=2, sort_keys=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(path.parent), prefix=path.name + ".",
                suffix=".tmp")
            tmp = Path(tmp_name)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
                try:
                    dir_fd = os.open(path.parent, os.O_RDONLY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                except OSError:
                    pass
            except BaseException:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise

    def _htlc_for(self, token: str) -> str:
        addr = str(token or NATIVE_TOKEN).lower()
        if addr == NATIVE_TOKEN:
            raise ValueError("native ETH is not supported by the Garden HTLC adapter")
        htlc = self.token_htlcs.get(addr)
        if not htlc:
            raise ValueError(f"no HTLC contract for token {token}")
        return htlc

    def _pinned_contracts(self):
        out = []
        for htlc in sorted(set(self.token_htlcs.values())):
            out.append((htlc,
                        self.htlc_codehashes.get(htlc.lower(), ""),
                        f"Garden HTLC {htlc}", self.require_codehash))
        out += [(addr, h, f"token {addr}", False)
                for addr, h in self.token_codehashes.items()]
        return out

    def _lock_spender(self, token: str | None) -> str:
        return self._htlc_for(token)

    def _latest_block(self) -> tuple[int, int]:
        block = self.rpc("eth_getBlockByNumber", ["latest", False])
        return int(block["number"], 16), int(block["timestamp"], 16)

    def _timelock_anchor(self, timeout_unix: int):
        """(blocks, anchor_block, anchor_ts) for a unix deadline.

        Anchored to the latest block at signing time (M8): callers
        compute this as late as possible (lock_token: after approvals,
        immediately before broadcast; lock_request: at prepare time
        with a sign-by expiry), so a delayed signature cannot silently
        extend the deadline far past the agreed timeout. A past or
        excessive deadline is rejected, never clamped to 1 block.
        """
        num, ts = self._latest_block()
        seconds = int(timeout_unix) - int(ts)
        if seconds <= 0:
            raise ValueError(
                "ETH lock timeout is already in the past at the "
                "latest block; re-prepare the swap")
        blocks = max(1, int(math.ceil(seconds / self.BLOCK_SECONDS)))
        if blocks > self.max_timelock_blocks:
            raise ValueError(
                f"Garden timelock {blocks} blocks exceeds the cap "
                f"{self.max_timelock_blocks} blocks; refusing an "
                "excessive timelock")
        return blocks, int(num), int(ts)

    def _timelock_blocks(self, timeout_unix: int) -> int:
        return self._timelock_anchor(timeout_unix)[0]

    def _register(self, hashlock_hex: str, token: str, htlc: str,
                  initiator: str, redeemer: str, amount_units: int,
                  timelock_blocks: int, anchor_block: int = 0,
                  anchor_ts: int = 0, target_timeout_unix: int = 0,
                  sign_by_unix: int = 0) -> str:
        if int(timelock_blocks) <= 0 or \
                int(timelock_blocks) > self.max_timelock_blocks:
            raise ValueError(
                f"Garden timelock {timelock_blocks} blocks is outside "
                f"1..{self.max_timelock_blocks}; refusing to register")
        order_id = garden_order_id(
            self.chain_id, hashlock_hex, initiator, redeemer,
            timelock_blocks, amount_units, htlc)
        with self._registry_lock:
            previous = self.orders.get(self._key(hashlock_hex)) or {}
            entry = {
                "order_id": order_id, "htlc": htlc,
                "token": to_checksum_address(token),
                "initiator": to_checksum_address(initiator),
                "redeemer": to_checksum_address(redeemer),
                "amount": int(amount_units),
                "timelock_blocks": int(timelock_blocks),
                # M8 reconstructible timeout anchors.
                "prepared_block": int(anchor_block or 0),
                "prepared_timestamp": int(anchor_ts or 0),
                "target_timeout_unix": int(target_timeout_unix or 0),
                "sign_by_unix": int(sign_by_unix or 0),
                "initiated_block": int(
                    previous.get("initiated_block") or 0)
                if previous.get("order_id") == order_id else 0,
                "deadline_block": int(
                    previous.get("deadline_block") or 0)
                if previous.get("order_id") == order_id else 0,
                "timeout_unix": int(previous.get("timeout_unix") or 0)
                if previous.get("order_id") == order_id else 0,
            }
            self.orders[self._key(hashlock_hex)] = entry
            # Persist before any lock tx is sent: if this raises, no lock
            # is created without its registry entry.
            self._save_registry()
        return order_id

    def export_entry(self, hashlock_hex: str) -> dict | None:
        """Registry entry for storage in the SwapRecord (M8/H2)."""
        return self._entry(hashlock_hex)

    # Engine-facing alias.
    def order_terms(self, hashlock_hex: str) -> dict | None:
        return self.export_entry(hashlock_hex)

    def import_entry(self, hashlock_hex: str, entry: dict) -> dict:
        """Rebuild a registry entry from SwapRecord terms (M8/H2).

        The order id is recomputed from the terms and must match, so
        a corrupt/tampered record cannot point settlement at another
        order. Persisted before returning.
        """
        missing = [k for k in _GARDEN_ENTRY_KEYS if k not in entry]
        if missing:
            raise ValueError(
                f"Garden order terms are missing {missing}; cannot "
                "reconstruct the registry entry")
        order_id = garden_order_id(
            self.chain_id, hashlock_hex, entry["initiator"],
            entry["redeemer"], int(entry["timelock_blocks"]),
            int(entry["amount"]), entry["htlc"])
        if order_id.lower() != str(entry["order_id"]).lower() \
                .removeprefix("0x"):
            raise ValueError(
                "Garden order terms do not recompute to the stored "
                "order id; refusing to reconstruct the registry")
        if int(entry["timelock_blocks"]) > self.max_timelock_blocks:
            raise ValueError("Garden timelock exceeds the cap")
        clean = {
            "order_id": order_id,
            "htlc": to_checksum_address(entry["htlc"]),
            "token": to_checksum_address(entry["token"]),
            "initiator": to_checksum_address(entry["initiator"]),
            "redeemer": to_checksum_address(entry["redeemer"]),
            "amount": int(entry["amount"]),
            "timelock_blocks": int(entry["timelock_blocks"]),
            "prepared_block": int(entry.get("prepared_block") or 0),
            "prepared_timestamp": int(
                entry.get("prepared_timestamp") or 0),
            "target_timeout_unix": int(
                entry.get("target_timeout_unix") or 0),
            "sign_by_unix": int(entry.get("sign_by_unix") or 0),
            "initiated_block": int(entry.get("initiated_block") or 0),
            "deadline_block": int(entry.get("deadline_block") or 0),
            "timeout_unix": int(entry.get("timeout_unix") or 0),
        }
        with self._registry_lock:
            self.orders[self._key(hashlock_hex)] = clean
            self._save_registry()
        return dict(clean)

    def _entry(self, hashlock_hex: str) -> dict | None:
        with self._registry_lock:
            entry = self.orders.get(self._key(hashlock_hex))
            return dict(entry) if entry is not None else None

    def _read_order(self, entry: dict) -> tuple:
        data = selector(GARDEN_ORDERS) + abi_encode(
            ["bytes32"], [_b32(entry["order_id"])])
        raw = self.rpc("eth_call", [{"to": entry["htlc"],
                                     "data": "0x" + data.hex()}, "latest"])
        return abi_decode(
            ["address", "address", "uint256", "uint256", "uint256",
             "uint256"], bytes.fromhex(raw.removeprefix("0x")))

    def _redeemed_secret(self, entry: dict, block_number: int) -> bytes | None:
        logs = self.rpc("eth_getLogs", [{
            "address": entry["htlc"],
            "fromBlock": hex(int(block_number)),
            "toBlock": hex(int(block_number)),
            "topics": [GARDEN_REDEEMED_TOPIC,
                       "0x" + entry["order_id"]],
        }])
        if logs is None:
            raise RuntimeError("eth_getLogs returned no result for the Garden order")
        if not logs:
            return None
        secret = abi_decode(
            ["bytes"],
            bytes.fromhex(str(logs[0].get("data", "0x")).removeprefix("0x")))[0]
        return bytes(secret)

    def _is_refunded(self, entry: dict, block_number: int) -> bool:
        logs = self.rpc("eth_getLogs", [{
            "address": entry["htlc"],
            "fromBlock": hex(int(block_number)),
            "toBlock": hex(int(block_number)),
            "topics": [GARDEN_REFUNDED_TOPIC,
                       "0x" + entry["order_id"]],
        }])
        if logs is None:
            raise RuntimeError("eth_getLogs returned no result for the Garden order")
        return bool(logs)

    # ---- contract reads --------------------------------------------
    def get_swap(self, hashlock_hex: str,
                 lock_tx: str | None = None) -> EthSwap:
        # lock_tx is accepted for interface parity; the order's
        # initiated_at block is the authoritative lock block here.
        zero = "0x" + "0" * 40
        none = EthSwap(initiator=zero, recipient=zero, token=NATIVE_TOKEN,
                       amount=0, timeout=0, status="none",
                       preimage="0x" + "00" * 32)
        entry = self._entry(hashlock_hex)
        if not entry:
            return none
        self._ensure_verified()
        initiator, redeemer, initiated_at, timelock, amount, fulfilled_at = \
            self._read_order(entry)
        if int(initiated_at) == 0:
            return none
        latest_num, latest_ts = self._latest_block()
        deadline_block = int(initiated_at) + int(timelock)
        # Anchor the unix estimate to the initiated block (M8), not
        # to "now + remaining blocks": the estimate is then stable
        # across polls and is a lower bound on the real deadline
        # (missed slots only push the deadline block later), which
        # is the safe direction for secret-revealing claims. The
        # authoritative deadline is deadline_block itself.
        timeout_unix = int(entry.get("timeout_unix") or 0)
        if not timeout_unix:
            try:
                blk = self.rpc("eth_getBlockByNumber",
                               [hex(int(initiated_at)), False])
                initiated_ts = int(blk["timestamp"], 16)
                timeout_unix = initiated_ts + \
                    int(timelock) * self.BLOCK_SECONDS
            except Exception:
                timeout_unix = (int(latest_ts) + max(
                    0, deadline_block - latest_num)
                    * self.BLOCK_SECONDS)
        # Persist the reconstructible anchors (best effort: a read
        # must not fail because the registry write did).
        if (int(entry.get("initiated_block") or 0) != int(initiated_at)
                or int(entry.get("deadline_block") or 0)
                != deadline_block
                or int(entry.get("timelock_blocks") or 0)
                != int(timelock)
                or int(entry.get("timeout_unix") or 0) != timeout_unix):
            with self._registry_lock:
                current = self.orders.get(self._key(hashlock_hex))
                if current is not None and \
                        current.get("order_id") == entry["order_id"]:
                    current.update({
                        "initiated_block": int(initiated_at),
                        "deadline_block": deadline_block,
                        "timelock_blocks": int(timelock),
                        "timeout_unix": int(timeout_unix)})
                    try:
                        self._save_registry()
                    except Exception:
                        log.warning(
                            "could not persist Garden timeout anchors "
                            "for %s", str(hashlock_hex)[:12])
        preimage = "0x" + "00" * 32
        if int(fulfilled_at) > 0:
            # Fail closed: an RPC error raises. An empty log result is not
            # enough to say "refunded"; look for the Refunded event, else
            # report an unknown outcome.
            secret = self._redeemed_secret(entry, int(fulfilled_at))
            if secret is not None:
                status = "claimed"
                preimage = "0x" + secret.hex()
            elif self._is_refunded(entry, int(fulfilled_at)):
                status = "refunded"
            else:
                status = "unknown"
        else:
            status = "open"
        # Confirmation depth (H1): an open order younger than the
        # configured depth is "pending", not "open", so no counterleg is
        # locked and no secret revealed against a reorg-able lock.
        if status == "open":
            depth = max(0, latest_num - int(initiated_at) + 1)
            block_number = int(initiated_at)
            if int(self.confirmations) > 1 and \
                    depth < int(self.confirmations):
                status = "pending"
        elif int(fulfilled_at) > 0:
            depth = max(0, latest_num - int(fulfilled_at) + 1)
            block_number = int(fulfilled_at)
        else:
            depth = None
            block_number = int(initiated_at)
        return EthSwap(
            initiator=initiator, recipient=redeemer, token=entry["token"],
            amount=int(amount), timeout=int(timeout_unix), status=status,
            preimage=preimage, confirmations=depth,
            block_number=block_number,
            timelock_blocks=int(timelock),
            deadline_block=deadline_block)

    # ---- writes -----------------------------------------------------
    def lock_native(self, key, hashlock_hex: str, recipient: str,
                    amount_wei: int, timeout_unix: int) -> str:
        raise ValueError("native ETH is not supported by the Garden HTLC adapter")

    def lock_token(self, key, hashlock_hex: str, recipient: str, token: str,
                   amount_units: int, timeout_unix: int) -> str:
        token = to_checksum_address(token)
        htlc = self._htlc_for(token)
        # Per-token lock across allowance/approve/lock-broadcast (exact
        # approvals must not race); receipt wait outside it (H4).
        with self._token_lock(key.address, token, htlc):
            # Validate the deadline up front, but anchor the block
            # timelock only after approvals (M8): approval txs can
            # take minutes, and a timelock computed before them would
            # extend the deadline past the agreed timeout by that
            # long. The registry entry is written with the final
            # anchored terms, still before the lock tx is sent.
            self._timelock_anchor(timeout_unix)
            amounts = self._approval_amounts(token, key.address, htlc,
                                             amount_units)
            for amount in amounts:
                self.approve(key, token, htlc, amount)
            blocks, anchor_block, anchor_ts = self._timelock_anchor(
                timeout_unix)
            self._register(hashlock_hex, token, htlc, key.address,
                           recipient, int(amount_units), blocks,
                           anchor_block=anchor_block,
                           anchor_ts=anchor_ts,
                           target_timeout_unix=int(timeout_unix))
            data = bytes.fromhex(garden_initiate_data(
                hashlock_hex, recipient, blocks,
                int(amount_units)).removeprefix("0x"))
            tx = self._send(key, data, gas_buffer=100_000, to=htlc,
                            purpose="lock")
        return self._confirm(tx, "lock")

    def _require_entry(self, hashlock_hex: str) -> dict:
        entry = self._entry(hashlock_hex)
        if not entry:
            raise RuntimeError(f"unknown Ethereum swap {hashlock_hex}")
        return entry

    def find_lock_tx(self, hashlock_hex: str,
                     scan_blocks: int | None = None,
                     chunk_blocks: int | None = None) -> str | None:
        """Return the tx hash that initiated the order.

        With a registry entry, look in the order's initiated block.
        Without one (registry lost / counterparty lock, H2/M8), scan
        recent blocks in chunks for an initiate call carrying this
        secret hash to a known Garden HTLC, verify it against the
        on-chain order, reconstruct + persist the registry entry,
        and return the tx. The default window is wider than the old
        2000 blocks; polling callers pass a smaller scan_blocks.
        """
        entry = self._entry(hashlock_hex)
        if entry:
            _i, _r, initiated_at, _t, _a, _f = self._read_order(entry)
            block_num = int(initiated_at)
            if block_num > 0:
                block = self.rpc("eth_getBlockByNumber",
                                 [hex(block_num), True])
                if not block:
                    return None
                want = "0x" + selector(GARDEN_INITIATE).hex()
                for tx in block.get("transactions", []):
                    if not isinstance(tx, dict):
                        continue
                    if str(tx.get("to") or "").lower() != \
                            str(entry["htlc"]).lower():
                        continue
                    if str(tx.get("from") or "").lower() != \
                            str(entry["initiator"]).lower():
                        continue
                    data = str(tx.get("input")
                               or tx.get("data") or "").lower()
                    if data.startswith(want):
                        return str(tx.get("hash"))
                return None
        return self._scan_initiate_tx(
            hashlock_hex,
            int(scan_blocks or self.FIND_LOCK_SCAN_BLOCKS),
            chunk_blocks)

    def _scan_initiate_tx(self, hashlock_hex: str, scan_blocks: int,
                          chunk_blocks: int | None = None) -> str | None:
        want_hash = str(hashlock_hex).lower().removeprefix("0x")
        htlc_to_token = {htlc.lower(): token
                         for token, htlc in self.token_htlcs.items()}
        want_sel = "0x" + selector(GARDEN_INITIATE).hex()
        latest = self.block_number()
        if int(scan_blocks) >= 2000:
            miss = self._lock_scan_miss.get(want_hash)
            if miss is not None and latest - miss < 32:
                return None
        for numbers in self._scan_block_numbers(
                latest, scan_blocks, chunk_blocks):
            for number in numbers:
                block = self.rpc("eth_getBlockByNumber",
                                 [hex(number), True])
                if not block:
                    continue
                for tx in block.get("transactions", []):
                    if not isinstance(tx, dict):
                        continue
                    htlc = str(tx.get("to") or "").lower()
                    if htlc not in htlc_to_token:
                        continue
                    data = str(tx.get("input")
                               or tx.get("data") or "").lower()
                    if not data.startswith(want_sel):
                        continue
                    try:
                        redeemer, blocks, amount, secret_hash = \
                            abi_decode(
                                ["address", "uint256", "uint256",
                                 "bytes32"],
                                bytes.fromhex(data[10:]))
                    except Exception:
                        continue
                    if bytes(secret_hash).hex() != want_hash:
                        continue
                    initiator = str(tx.get("from") or "")
                    if not initiator:
                        continue
                    # Verify against the on-chain order before
                    # trusting/reconstructing anything from calldata.
                    order_id = garden_order_id(
                        self.chain_id, hashlock_hex, initiator,
                        redeemer, int(blocks), int(amount),
                        to_checksum_address(htlc))
                    candidate = {
                        "order_id": order_id,
                        "htlc": to_checksum_address(htlc),
                        "token": to_checksum_address(
                            htlc_to_token[htlc]),
                        "initiator": to_checksum_address(initiator),
                        "redeemer": to_checksum_address(redeemer),
                        "amount": int(amount),
                        "timelock_blocks": int(blocks),
                        "initiated_block": int(number),
                        "deadline_block": int(number) + int(blocks),
                    }
                    try:
                        _i, _r, initiated_at, timelock, amt, _f = \
                            self._read_order(candidate)
                    except Exception:
                        continue
                    if int(initiated_at) != int(number) or \
                            int(timelock) != int(blocks) or \
                            int(amt) != int(amount):
                        continue
                    self.import_entry(hashlock_hex, candidate)
                    return str(tx.get("hash"))
        if int(scan_blocks) >= 2000:
            self._lock_scan_miss[want_hash] = latest
        return None

    def _require_open_order(self, entry: dict) -> tuple:
        order = self._read_order(entry)
        initiator, redeemer, initiated_at, timelock, amount, fulfilled_at = \
            order
        if int(initiated_at) == 0:
            raise RuntimeError("ETH order is not initiated")
        if int(fulfilled_at) > 0:
            raise RuntimeError("ETH order is already settled")
        return order

    def check_settle_tx(self, tx_hash: str, expected_from: str,
                        hashlock_hex: str, kind: str) -> dict:
        entry = self._entry(hashlock_hex)
        if not entry:
            raise ValueError("unknown Ethereum swap")
        self._ensure_verified()
        info = self._settle_tx_info(tx_hash, entry["htlc"], expected_from)
        want_sel = "0x" + selector(
            GARDEN_REDEEM if kind == "claim" else GARDEN_REFUND).hex()
        data = str(info["tx"].get("input") or
                   info["tx"].get("data") or "").lower()
        if not data.startswith(want_sel):
            raise ValueError(f"ETH transaction is not a {kind}")
        want_id = str(entry["order_id"]).lower().removeprefix("0x")
        if data[10:74] != want_id:
            raise ValueError("ETH transaction order id does not match")
        if kind == "claim":
            try:
                preimage = abi_decode(
                    ["bytes32", "bytes"],
                    bytes.fromhex(data[10:]))[1]
            except Exception:
                raise ValueError("ETH claim calldata could not be decoded")
            want_hash = str(hashlock_hex).lower().removeprefix("0x")
            if hashlib.sha256(bytes(preimage)).hexdigest() != want_hash:
                raise ValueError(
                    "ETH claim preimage does not match the hashlock")
            info["preimage"] = bytes(preimage).hex()
        elif len(data) != 2 + 4 * 2 + 64:
            raise ValueError("ETH refund calldata has the wrong length")
        return info

    def find_claim_secret(self, hashlock_hex: str,
                          scan_blocks: int | None = None) -> str | None:
        """Recover a revealed preimage from the Redeemed log (M4)."""
        entry = self._entry(hashlock_hex)
        if not entry:
            return None
        _i, _r, initiated_at, _t, _a, fulfilled_at = \
            self._read_order(entry)
        if int(fulfilled_at) > 0:
            secret = self._redeemed_secret(entry, int(fulfilled_at))
            if secret is not None:
                return secret.hex()
        logs = self.rpc("eth_getLogs", [{
            "address": entry["htlc"],
            "fromBlock": hex(int(initiated_at or 0)),
            "toBlock": "latest",
            "topics": [GARDEN_REDEEMED_TOPIC,
                       "0x" + entry["order_id"]],
        }])
        for log_entry in logs or []:
            try:
                secret = abi_decode(
                    ["bytes"], bytes.fromhex(
                        str(log_entry.get("data", "0x"))
                        .removeprefix("0x")))[0]
            except Exception:
                continue
            if hashlib.sha256(bytes(secret)).hexdigest() == \
                    str(hashlock_hex).lower().removeprefix("0x"):
                return bytes(secret).hex()
        return None

    def claim(self, key, hashlock_hex: str, preimage_hex: str) -> str:
        entry = self._require_entry(hashlock_hex)
        _i, _r, initiated_at, timelock, _a, _f = \
            self._require_open_order(entry)
        if self.block_number() > int(initiated_at) + int(timelock):
            raise RuntimeError("ETH swap already timed out")
        data = bytes.fromhex(garden_redeem_data(
            entry["order_id"], preimage_hex).removeprefix("0x"))
        tx = self._send(key, data, to=entry["htlc"], purpose="claim",
                        gas_limit=GARDEN_CLAIM_GAS_LIMIT)
        return self._confirm(tx, "claim")

    def refund(self, key, hashlock_hex: str) -> str:
        entry = self._require_entry(hashlock_hex)
        _i, _r, initiated_at, timelock, _a, _f = \
            self._require_open_order(entry)
        if self.block_number() <= int(initiated_at) + int(timelock):
            raise RuntimeError("ETH refund timeout not reached")
        data = bytes.fromhex(garden_refund_data(
            entry["order_id"]).removeprefix("0x"))
        tx = self._send(key, data, gas_buffer=SETTLEMENT_GAS_BUFFER,
                        to=entry["htlc"], purpose="refund")
        return self._confirm(tx, "refund")

    # ---- unsigned transactions for a browser wallet ----------------
    def _request_to(self, to_addr: str, data_hex: str,
                    from_addr: str | None = None,
                    gas_buffer: int = 0,
                    gas_limit: int | None = None) -> dict:
        self._ensure_verified()
        req = {"to": to_checksum_address(to_addr), "data": data_hex,
               "value": "0", "chain_id": self.chain_id}
        if gas_limit is not None:
            req["gas_limit"] = str(int(gas_limit))
        elif from_addr:
            try:
                estimate = int(self.rpc("eth_estimateGas", [{
                    "from": to_checksum_address(from_addr),
                    "to": req["to"], "data": data_hex, "value": "0x0"}]), 16)
                req["gas_limit"] = str(estimate + int(gas_buffer))
            except Exception:
                pass
        return req

    def lock_request(self, hashlock_hex: str, recipient: str,
                     amount_units: int, timeout_unix: int,
                     token: str | None = None,
                     owner: str | None = None) -> dict:
        if not token or str(token).lower() == NATIVE_TOKEN:
            raise ValueError("native ETH is not supported by the Garden HTLC adapter")
        if not owner:
            raise ValueError("owner is required for a Garden lock request")
        token_addr = to_checksum_address(token)
        htlc = self._htlc_for(token_addr)
        blocks, anchor_block, anchor_ts = self._timelock_anchor(
            timeout_unix)
        # Read the allowance before registering, so a failed read
        # leaves no registry entry for a lock that never happened.
        amounts = self._approval_amounts(token_addr, owner, htlc,
                                         amount_units)
        # M8: the browser signs later, so the request carries a
        # sign-by expiry. Signing after it must re-prepare (fresh
        # anchor) instead of extending the deadline by the delay.
        sign_by = min(int(timeout_unix) - self.BLOCK_SECONDS,
                      anchor_ts + self.sign_ttl_seconds)
        self._register(hashlock_hex, token_addr, htlc, owner, recipient,
                       int(amount_units), blocks,
                       anchor_block=anchor_block, anchor_ts=anchor_ts,
                       target_timeout_unix=int(timeout_unix),
                       sign_by_unix=sign_by)
        req = self._request_to(
            htlc, garden_initiate_data(hashlock_hex, recipient, blocks,
                                       int(amount_units)),
            from_addr=owner, gas_buffer=120_000)
        req["token"] = token_addr
        req["approvals"] = [{
            "to": token_addr,
            "data": approve_data(htlc, amount),
            "value": "0", "chain_id": self.chain_id}
            for amount in amounts]
        # H8: order fields so the browser can recompute the Garden
        # order id and check initiator/redeemer/amount/timelock
        # against the agreed swap before signing.
        req["garden"] = self._garden_terms(
            hashlock_hex, owner, recipient, int(amount_units), blocks,
            htlc, token_addr)
        req["garden"].update({
            "prepared_block": anchor_block,
            "prepared_timestamp": anchor_ts,
            "target_timeout_unix": int(timeout_unix),
            "sign_by_unix": sign_by,
            "sign_by_block": anchor_block + max(
                1, (sign_by - anchor_ts) // self.BLOCK_SECONDS),
        })
        req["sign_by_unix"] = sign_by
        return req

    def _garden_terms(self, hashlock_hex, initiator, redeemer, amount,
                      timelock_blocks, htlc, token) -> dict:
        return {
            "order_id": garden_order_id(
                self.chain_id, hashlock_hex, initiator, redeemer,
                int(timelock_blocks), int(amount), htlc),
            "initiator": to_checksum_address(initiator),
            "redeemer": to_checksum_address(redeemer),
            "amount": str(int(amount)),
            "timelock_blocks": int(timelock_blocks),
            "htlc": to_checksum_address(htlc),
            "token": to_checksum_address(token),
        }

    def _entry_garden_terms(self, hashlock_hex, entry) -> dict:
        return self._garden_terms(
            hashlock_hex, entry["initiator"], entry["redeemer"],
            int(entry["amount"]), int(entry["timelock_blocks"]),
            entry["htlc"], entry["token"])

    def claim_request(self, hashlock_hex: str, preimage_hex: str,
                      from_addr: str | None = None) -> dict:
        entry = self._require_entry(hashlock_hex)
        _i, _r, initiated_at, timelock, _a, _f = \
            self._require_open_order(entry)
        if self.block_number() > int(initiated_at) + int(timelock):
            raise RuntimeError("ETH swap already timed out")
        req = self._request_to(
            entry["htlc"], garden_redeem_data(entry["order_id"], preimage_hex),
            from_addr=from_addr, gas_limit=GARDEN_CLAIM_GAS_LIMIT)
        req["garden"] = self._entry_garden_terms(hashlock_hex, entry)
        req["token"] = to_checksum_address(entry["token"])
        return req

    def refund_request(self, hashlock_hex: str,
                       from_addr: str | None = None) -> dict:
        entry = self._require_entry(hashlock_hex)
        _i, _r, initiated_at, timelock, _a, _f = \
            self._require_open_order(entry)
        if self.block_number() <= int(initiated_at) + int(timelock):
            raise RuntimeError("ETH refund timeout not reached")
        req = self._request_to(
            entry["htlc"], garden_refund_data(entry["order_id"]),
            from_addr=from_addr, gas_buffer=SETTLEMENT_GAS_BUFFER)
        req["garden"] = self._entry_garden_terms(hashlock_hex, entry)
        req["token"] = to_checksum_address(entry["token"])
        return req


def build_eth_htlc(cfg, state_dir=None):
    """Create the Ethereum adapter selected by the network profile."""
    adapter = str(getattr(cfg, "eth_adapter", "htlc3") or "htlc3").lower()
    expected_chain_id = int(
        getattr(cfg, "eth_expected_chain_id", 0) or cfg.eth_chain_id)
    token_codehashes = {
        tok.address: getattr(tok, "codehash", "")
        for tok in cfg.eth_tokens.values()
        if getattr(tok, "codehash", "")}
    require_codehash = bool(getattr(cfg, "require_htlc_codehash", False))
    if adapter == "garden":
        token_htlcs = {
            tok.address: tok.htlc
            for tok in cfg.eth_tokens.values()
            if getattr(tok, "htlc", "")}
        htlc_codehashes = {
            tok.htlc: getattr(tok, "htlc_codehash", "")
            for tok in cfg.eth_tokens.values()
            if getattr(tok, "htlc", "")
            and getattr(tok, "htlc_codehash", "")}
        registry = Path(state_dir) / "eth_orders.json" if state_dir else None
        return GardenHTLC(
            cfg.eth_rpc, cfg.eth_chain_id, token_htlcs,
            cfg.eth_confirmations, registry_path=registry,
            expected_chain_id=expected_chain_id,
            htlc_codehashes=htlc_codehashes,
            token_codehashes=token_codehashes,
            require_codehash=require_codehash,
            sign_ttl_seconds=int(getattr(
                cfg, "garden_lock_sign_ttl_seconds", 900) or 900),
            max_timelock_blocks=max(1, int(
                getattr(cfg, "max_t1_seconds", 0) or 86_400)
                // GardenHTLC.BLOCK_SECONDS))
    return EthHTLC(
        cfg.eth_rpc, cfg.eth_htlc, cfg.eth_chain_id,
        cfg.eth_confirmations, expected_chain_id=expected_chain_id,
        expected_codehash=getattr(cfg, "eth_htlc_codehash", ""),
        token_codehashes=token_codehashes,
        require_codehash=require_codehash)
