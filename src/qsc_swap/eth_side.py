"""Ethereum side: minimal JSON-RPC client for QuantaSwap's HTLCv3 contract."""
from __future__ import annotations

import hashlib
import json
import math
import os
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


class EthHTLC:
    def __init__(self, rpc_url: str, contract: str, chain_id: int,
                 confirmations: int = 1, timeout: float = 20.0):
        if not rpc_url:
            raise ValueError("eth_rpc is empty for this network profile")
        if not contract or int(contract, 16) == 0:
            raise ValueError("eth_htlc address is not configured for this network")
        self.rpc_url = rpc_url
        self.contract = to_checksum_address(contract)
        self.chain_id = int(chain_id)
        self.confirmations = int(confirmations)
        self.timeout = timeout
        self._rpc_id = 0
        self._session = requests.Session()
        self._pending_raw: dict[str, str] = {}
        # Serialize sends from one key so nonces never collide when two swaps
        # run at the same time.
        self._send_lock = threading.RLock()

    def get_transaction(self, txhash_hex: str):
        return self.rpc("eth_getTransactionByHash", [txhash_hex])

    def check_settle_tx(self, tx_hash: str, expected_from: str,
                        hashlock_hex: str, kind: str) -> None:
        """Raise ValueError unless tx_hash is this swap's claim or refund."""
        tx = self.get_transaction(tx_hash)
        if not isinstance(tx, dict):
            raise ValueError("ETH transaction not found")
        if str(tx.get("to") or "").lower() != self.contract.lower():
            raise ValueError("ETH transaction is not for the HTLC contract")
        if str(tx.get("from") or "").lower() != str(expected_from).lower():
            raise ValueError("ETH transaction sender does not match")
        data = str(tx.get("input") or tx.get("data") or "").lower()
        want_sel = "0x" + selector(CLAIM if kind == "claim" else REFUND).hex()
        if not data.startswith(want_sel):
            raise ValueError(f"ETH transaction is not a {kind}")
        want_hash = str(hashlock_hex).lower().removeprefix("0x")
        if data[10:74] != want_hash:
            raise ValueError("ETH transaction hashlock does not match")

    # ---- JSON-RPC ---------------------------------------------------
    def rpc(self, method: str, params: list):
        self._rpc_id += 1
        res = self._session.post(
            self.rpc_url, timeout=self.timeout,
            json={"jsonrpc": "2.0", "id": self._rpc_id, "method": method,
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
        data = selector(BALANCE_OF) + abi_encode(["address"],
                                                 [to_checksum_address(owner)])
        return self._call_uint(token, data)

    def token_allowance(self, token: str, owner: str, spender: str) -> int:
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
        return self.fee_upper_bound(400_000)

    # ---- contract reads --------------------------------------------
    def get_swap(self, hashlock_hex: str) -> EthSwap:
        data = selector(GET_SWAP) + abi_encode(
            ["bytes32"], [bytes.fromhex(hashlock_hex.removeprefix("0x"))])
        raw = self.rpc("eth_call", [{"to": self.contract, "data": "0x" + data.hex()},
                                    "latest"])
        values = abi_decode(
            ["address", "address", "address", "uint256", "uint256", "uint8",
             "bytes32"], bytes.fromhex(raw.removeprefix("0x")))
        return EthSwap(
            initiator=values[0], recipient=values[1], token=values[2],
            amount=int(values[3]), timeout=int(values[4]),
            status=STATUS_NAMES.get(int(values[5]), "unknown"),
            preimage="0x" + bytes(values[6]).hex())

    # ---- writes -----------------------------------------------------
    def _send(self, key, data: bytes, value: int = 0,
              gas_buffer: int = 0, to: str | None = None,
              purpose: str = "tx") -> str:
        target = to_checksum_address(to) if to else self.contract
        tx_for_estimate = {"from": key.address, "to": target,
                           "data": "0x" + data.hex(), "value": hex(value)}
        estimate = int(self.rpc("eth_estimateGas", [tx_for_estimate]), 16)
        gas_limit = estimate + gas_buffer
        nonce = int(self.rpc("eth_getTransactionCount",
                             [key.address, "pending"]), 16)
        gas_price = int(self.rpc("eth_gasPrice", []), 16)
        priority = min(max(gas_price // 2, 1), 2 * 10 ** 9)
        max_fee = gas_price * 2 + priority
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
            # The node may have accepted the tx before the reply was lost.
            # Keep the signed tx and its hash so the caller can recover it.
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
            raise EthTxError(
                f"ETH {purpose} tx {tx_hash} not confirmed: {exc}",
                tx_hash=tx_hash,
                raw_hex=self._pending_raw.get(tx_hash.lower()),
                purpose=purpose) from exc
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

    def find_lock_tx(self, hashlock_hex: str,
                     scan_blocks: int = 2000) -> str | None:
        """Find the lock transaction for a hashlock in recent blocks.

        The base HTLC contract has no order registry, so scan block
        transactions from the latest block back. An RPC error raises, so the
        caller does not mistake a read error for "not found".
        """
        want = str(hashlock_hex).lower().removeprefix("0x")
        latest = self.block_number()
        start = max(0, latest - max(1, int(scan_blocks)) + 1)
        selectors = ("0x" + selector(LOCK_NATIVE).hex(),
                     "0x" + selector(LOCK_TOKEN).hex())
        for number in range(latest, start - 1, -1):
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
                if not data.startswith(selectors):
                    continue
                # The bytes32 hashlock is the first argument.
                if data[10:74] == want:
                    return str(tx.get("hash"))
        return None

    def lock_native(self, key, hashlock_hex: str, recipient: str,
                    amount_wei: int, timeout_unix: int) -> str:
        with self._send_lock:
            data = bytes.fromhex(lock_native_data(
                hashlock_hex, recipient, timeout_unix).removeprefix("0x"))
            tx = self._send(key, data, value=int(amount_wei), gas_buffer=50_000,
                            purpose="lock")
            return self._confirm(tx, "lock")

    def approve(self, key, token: str, spender: str,
                amount_units: int) -> str:
        with self._send_lock:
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
        with self._send_lock:
            for amount in self._approval_amounts(
                    token, key.address, self.contract, amount_units):
                self.approve(key, token, self.contract, amount)
            data = bytes.fromhex(lock_token_data(
                hashlock_hex, recipient, token, int(amount_units),
                timeout_unix).removeprefix("0x"))
            tx = self._send(key, data, gas_buffer=80_000, purpose="lock")
            return self._confirm(tx, "lock")

    def claim(self, key, hashlock_hex: str, preimage_hex: str) -> str:
        with self._send_lock:
            data = bytes.fromhex(
                claim_data(hashlock_hex, preimage_hex).removeprefix("0x"))
            tx = self._send(key, data, gas_buffer=SETTLEMENT_GAS_BUFFER,
                            purpose="claim")
            return self._confirm(tx, "claim")

    def refund(self, key, hashlock_hex: str) -> str:
        with self._send_lock:
            data = bytes.fromhex(refund_data(hashlock_hex).removeprefix("0x"))
            tx = self._send(key, data, gas_buffer=SETTLEMENT_GAS_BUFFER,
                            purpose="refund")
            return self._confirm(tx, "refund")

    # ---- unsigned transactions for a browser wallet ----------------
    def _request(self, data_hex: str, value: int = 0,
                 from_addr: str | None = None,
                 gas_buffer: int = 0) -> dict:
        req = {"to": self.contract, "data": data_hex,
               "value": str(int(value)), "chain_id": self.chain_id}
        if from_addr:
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
            gas_buffer=SETTLEMENT_GAS_BUFFER)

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
                 timeout: float = 20.0):
        if not rpc_url:
            raise ValueError("eth_rpc is empty for this network profile")
        if not token_htlcs:
            raise ValueError("token HTLC contracts are not configured")
        self.rpc_url = rpc_url
        self.contract = ""
        self.chain_id = int(chain_id)
        self.confirmations = int(confirmations)
        self.timeout = timeout
        self._rpc_id = 0
        self._session = requests.Session()
        self._pending_raw = {}
        self._send_lock = threading.RLock()
        self.token_htlcs = {
            str(token).lower(): to_checksum_address(htlc)
            for token, htlc in token_htlcs.items() if htlc}
        self.registry_path = Path(registry_path) if registry_path else None
        self.orders = {}
        if self.registry_path and self.registry_path.exists():
            try:
                self.orders = json.loads(self.registry_path.read_text())
            except Exception:
                self.orders = {}

    # ---- local order registry --------------------------------------
    @staticmethod
    def _key(hashlock_hex: str) -> str:
        return str(hashlock_hex).removeprefix("0x").lower()

    def _save_registry(self) -> None:
        if not self.registry_path:
            return
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.registry_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.orders, indent=2))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.registry_path)

    def _htlc_for(self, token: str) -> str:
        addr = str(token or NATIVE_TOKEN).lower()
        if addr == NATIVE_TOKEN:
            raise ValueError("native ETH is not supported by the Garden HTLC adapter")
        htlc = self.token_htlcs.get(addr)
        if not htlc:
            raise ValueError(f"no HTLC contract for token {token}")
        return htlc

    def _lock_spender(self, token: str | None) -> str:
        return self._htlc_for(token)

    def _latest_block(self) -> tuple[int, int]:
        block = self.rpc("eth_getBlockByNumber", ["latest", False])
        return int(block["number"], 16), int(block["timestamp"], 16)

    def _timelock_blocks(self, timeout_unix: int) -> int:
        _num, ts = self._latest_block()
        seconds = max(1, int(timeout_unix) - ts)
        return max(1, int(math.ceil(seconds / self.BLOCK_SECONDS)))

    def _register(self, hashlock_hex: str, token: str, htlc: str,
                  initiator: str, redeemer: str, amount_units: int,
                  timelock_blocks: int) -> str:
        order_id = garden_order_id(
            self.chain_id, hashlock_hex, initiator, redeemer,
            timelock_blocks, amount_units, htlc)
        self.orders[self._key(hashlock_hex)] = {
            "order_id": order_id, "htlc": htlc,
            "token": to_checksum_address(token),
            "initiator": to_checksum_address(initiator),
            "redeemer": to_checksum_address(redeemer),
            "amount": int(amount_units),
            "timelock_blocks": int(timelock_blocks),
        }
        self._save_registry()
        return order_id

    def _entry(self, hashlock_hex: str) -> dict | None:
        return self.orders.get(self._key(hashlock_hex))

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
    def get_swap(self, hashlock_hex: str) -> EthSwap:
        zero = "0x" + "0" * 40
        none = EthSwap(initiator=zero, recipient=zero, token=NATIVE_TOKEN,
                       amount=0, timeout=0, status="none",
                       preimage="0x" + "00" * 32)
        entry = self._entry(hashlock_hex)
        if not entry:
            return none
        initiator, redeemer, initiated_at, timelock, amount, fulfilled_at = \
            self._read_order(entry)
        if int(initiated_at) == 0:
            return none
        latest_num, latest_ts = self._latest_block()
        deadline_block = int(initiated_at) + int(timelock)
        timeout_unix = (int(latest_ts) +
                        max(0, deadline_block - latest_num) * self.BLOCK_SECONDS)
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
        return EthSwap(
            initiator=initiator, recipient=redeemer, token=entry["token"],
            amount=int(amount), timeout=int(timeout_unix), status=status,
            preimage=preimage)

    # ---- writes -----------------------------------------------------
    def lock_native(self, key, hashlock_hex: str, recipient: str,
                    amount_wei: int, timeout_unix: int) -> str:
        raise ValueError("native ETH is not supported by the Garden HTLC adapter")

    def lock_token(self, key, hashlock_hex: str, recipient: str, token: str,
                   amount_units: int, timeout_unix: int) -> str:
        token = to_checksum_address(token)
        with self._send_lock:
            htlc = self._htlc_for(token)
            blocks = self._timelock_blocks(timeout_unix)
            # Read the allowance before registering, so a failed read
            # leaves no registry entry for a lock that never happened.
            amounts = self._approval_amounts(token, key.address, htlc,
                                             amount_units)
            self._register(hashlock_hex, token, htlc, key.address, recipient,
                           int(amount_units), blocks)
            for amount in amounts:
                self.approve(key, token, htlc, amount)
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

    def find_lock_tx(self, hashlock_hex: str) -> str | None:
        """Return the tx hash that initiated the registered order.

        The order stores the block of the initiate transaction. Look in that
        block for the call from the initiator to the HTLC contract.
        """
        entry = self._entry(hashlock_hex)
        if not entry:
            return None
        _i, _r, initiated_at, _t, _a, _f = self._read_order(entry)
        block_num = int(initiated_at)
        if block_num <= 0:
            return None
        block = self.rpc("eth_getBlockByNumber", [hex(block_num), True])
        if not block:
            return None
        want = "0x" + selector(GARDEN_INITIATE).hex()
        for tx in block.get("transactions", []):
            if not isinstance(tx, dict):
                continue
            if str(tx.get("to") or "").lower() != str(entry["htlc"]).lower():
                continue
            if str(tx.get("from") or "").lower() != \
                    str(entry["initiator"]).lower():
                continue
            data = str(tx.get("input") or tx.get("data") or "").lower()
            if data.startswith(want):
                return str(tx.get("hash"))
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
                        hashlock_hex: str, kind: str) -> None:
        entry = self._entry(hashlock_hex)
        if not entry:
            raise ValueError("unknown Ethereum swap")
        tx = self.get_transaction(tx_hash)
        if not isinstance(tx, dict):
            raise ValueError("ETH transaction not found")
        if str(tx.get("to") or "").lower() != str(entry["htlc"]).lower():
            raise ValueError("ETH transaction is not for the HTLC contract")
        if str(tx.get("from") or "").lower() != str(expected_from).lower():
            raise ValueError("ETH transaction sender does not match")
        want_sel = "0x" + selector(
            GARDEN_REDEEM if kind == "claim" else GARDEN_REFUND).hex()
        data = str(tx.get("input") or tx.get("data") or "").lower()
        if not data.startswith(want_sel):
            raise ValueError(f"ETH transaction is not a {kind}")
        want_id = str(entry["order_id"]).lower().removeprefix("0x")
        if data[10:74] != want_id:
            raise ValueError("ETH transaction order id does not match")

    def claim(self, key, hashlock_hex: str, preimage_hex: str) -> str:
        with self._send_lock:
            entry = self._require_entry(hashlock_hex)
            _i, _r, initiated_at, timelock, _a, _f = \
                self._require_open_order(entry)
            if self.block_number() > int(initiated_at) + int(timelock):
                raise RuntimeError("ETH swap already timed out")
            data = bytes.fromhex(garden_redeem_data(
                entry["order_id"], preimage_hex).removeprefix("0x"))
            tx = self._send(key, data, gas_buffer=SETTLEMENT_GAS_BUFFER,
                            to=entry["htlc"], purpose="claim")
            return self._confirm(tx, "claim")

    def refund(self, key, hashlock_hex: str) -> str:
        with self._send_lock:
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
                    gas_buffer: int = 0) -> dict:
        req = {"to": to_checksum_address(to_addr), "data": data_hex,
               "value": "0", "chain_id": self.chain_id}
        if from_addr:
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
        blocks = self._timelock_blocks(timeout_unix)
        # Read the allowance before registering, so a failed read
        # leaves no registry entry for a lock that never happened.
        amounts = self._approval_amounts(token_addr, owner, htlc,
                                         amount_units)
        self._register(hashlock_hex, token_addr, htlc, owner, recipient,
                       int(amount_units), blocks)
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
        return req

    def claim_request(self, hashlock_hex: str, preimage_hex: str,
                      from_addr: str | None = None) -> dict:
        entry = self._require_entry(hashlock_hex)
        _i, _r, initiated_at, timelock, _a, _f = \
            self._require_open_order(entry)
        if self.block_number() > int(initiated_at) + int(timelock):
            raise RuntimeError("ETH swap already timed out")
        return self._request_to(
            entry["htlc"], garden_redeem_data(entry["order_id"], preimage_hex),
            from_addr=from_addr, gas_buffer=SETTLEMENT_GAS_BUFFER)

    def refund_request(self, hashlock_hex: str,
                       from_addr: str | None = None) -> dict:
        entry = self._require_entry(hashlock_hex)
        _i, _r, initiated_at, timelock, _a, _f = \
            self._require_open_order(entry)
        if self.block_number() <= int(initiated_at) + int(timelock):
            raise RuntimeError("ETH refund timeout not reached")
        return self._request_to(
            entry["htlc"], garden_refund_data(entry["order_id"]),
            from_addr=from_addr, gas_buffer=SETTLEMENT_GAS_BUFFER)


def build_eth_htlc(cfg, state_dir=None):
    """Create the Ethereum adapter selected by the network profile."""
    adapter = str(getattr(cfg, "eth_adapter", "htlc3") or "htlc3").lower()
    if adapter == "garden":
        token_htlcs = {
            tok.address: tok.htlc
            for tok in cfg.eth_tokens.values()
            if getattr(tok, "htlc", "")}
        registry = Path(state_dir) / "eth_orders.json" if state_dir else None
        return GardenHTLC(cfg.eth_rpc, cfg.eth_chain_id, token_htlcs,
                          cfg.eth_confirmations, registry_path=registry)
    return EthHTLC(cfg.eth_rpc, cfg.eth_htlc, cfg.eth_chain_id,
                   cfg.eth_confirmations)
