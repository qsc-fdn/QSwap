"""Shared setup for the devnet integration tests.

The tests run against two real local chains started by
``scripts/run_devnet_tests.py``:

* a QSC devnet node (QSC_node ``Tutorial/devnet.py``), and
* an anvil fork of Sepolia with the deployed HTLCv3 contract and tokens.

Environment variables (set by the runner, or by hand for a prepared devnet):

* ``QSC_SWAP_DEVNET_CONFIG``: path to a networks JSON file.
* ``QSC_SWAP_DEVNET_NETWORK``: profile name in that file (default
  ``devnet-test``).
* ``QSC_SWAP_DEVNET_VALIDATOR_KEY``: path to the QSC devnet
  ``pos-validator.json``. The validator funds the test QSC keys.
* ``QSC_SWAP_DEVNET_FUND``: set to ``0`` to skip funding steps.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from eth_account import Account
from eth_abi import encode as abi_encode
from eth_utils import keccak

from qsc.crypto.slhdsa import KeyPair
from qsc_swap.config import load_config
from qsc_swap.eth_side import EthHTLC, selector
from qsc_swap.qsc_side import QscChain, generate_qsc_key
from qsc_swap.state import SwapStore
from qsc_swap.swap import SwapEngine

CONFIG_ENV = "QSC_SWAP_DEVNET_CONFIG"
NETWORK_ENV = "QSC_SWAP_DEVNET_NETWORK"
VALIDATOR_ENV = "QSC_SWAP_DEVNET_VALIDATOR_KEY"
FUND_ENV = "QSC_SWAP_DEVNET_FUND"

# QSC amount sent to each test key (in QSC, not shor). Each ETH->QSC
# swap spends 1000 QSC from the maker wallet, so keep enough for all tests.
QSC_FUND = 20000
# Token amount sent to each test ETH key (in whole tokens).
TOKEN_FUND = 5000
# ETH amount set on each test ETH key (in ETH).
ETH_FUND = 5

# Sepolia USDC (FiatTokenV2) stores balances in mapping slot 9.
USDC_BALANCE_SLOT = 9


def configured() -> bool:
    return bool(os.environ.get(CONFIG_ENV))


class DevQscChain(QscChain):
    """QscChain with a shorter tx wait so a stuck test fails quickly."""

    def wait_tx(self, txhash_hex: str, timeout: float = 90.0,
                poll: float = 0.5, confirmations: int | None = None) -> int:
        return super().wait_tx(txhash_hex, timeout=timeout, poll=poll,
                               confirmations=confirmations)


class DevEthHTLC(EthHTLC):
    """EthHTLC with a shorter receipt wait so a stuck test fails quickly."""

    def wait_receipt(self, txhash_hex: str, timeout: float = 90.0,
                     poll: float = 0.5, confirmations: int | None = None):
        return super().wait_receipt(txhash_hex, timeout=timeout, poll=poll,
                                    confirmations=confirmations)


@dataclass
class DevnetEnv:
    cfg: object
    qsc: DevQscChain
    eth: DevEthHTLC
    state_dir: Path
    taker_qsc: KeyPair
    maker_qsc: KeyPair
    browser_qsc: KeyPair
    taker_eth: object
    maker_eth: object
    browser_eth: object
    validator: KeyPair

    # ---- engines -----------------------------------------------------
    def engine(self, role: str, store_dir: Path, *, browser: bool = False):
        """Build a SwapEngine for one role with its own state store."""
        if role == "taker":
            qkey = self.browser_qsc if browser else self.taker_qsc
            ekey = self.browser_eth if browser else self.taker_eth
        else:
            qkey, ekey = self.maker_qsc, self.maker_eth
        return SwapEngine(self.qsc, self.eth, SwapStore(store_dir), self.cfg,
                          qsc_key=qkey, eth_key=ekey)

    def engines(self, tmp_path: Path):
        return (self.engine("taker", tmp_path / "taker"),
                self.engine("maker", tmp_path / "maker"))

    # ---- waiting -----------------------------------------------------
    def wait_qsc_height(self, height: int, timeout: float = 150.0) -> int:
        deadline = time.time() + timeout
        while True:
            now = self.qsc.height()
            if now >= int(height):
                return now
            if time.time() >= deadline:
                raise AssertionError(
                    f"QSC height {now} did not reach {height} in {timeout}s")
            time.sleep(0.3)

    def wait_eth_deadline(self, deadline_unix: float,
                          margin: float = 2.0) -> None:
        """Wait past an ETH timeout wall clock, then mine a later block.

        The HTLC contract checks the block timestamp, not the wall clock.
        Anvil block timestamps can trail the wall clock (and ``evm_mine``
        without a timestamp uses the parent + 1), so mine a block whose
        timestamp is explicitly past the deadline.
        """
        while time.time() < float(deadline_unix) + margin:
            time.sleep(0.2)
        latest = self.eth.rpc("eth_getBlockByNumber", ["latest", False])
        latest_ts = int(latest["timestamp"], 16)
        target = max(int(deadline_unix) + int(margin) + 1, latest_ts + 1)
        self.eth.rpc("evm_mine", [target])

    def wait_claim_ready(self, get_view, timeout: float = 120.0) -> dict:
        """Poll a web view until the taker claim action is available."""
        deadline = time.time() + timeout
        while True:
            view = get_view()
            if view["actions"]["claim"]["available"]:
                return view
            if time.time() >= deadline:
                raise AssertionError(
                    "claim did not become available: %r"
                    % (view["actions"]["claim"].get("reason"),))
            time.sleep(0.5)

    # ---- browser wallet helpers -------------------------------------
    def sign_qsc_request(self, key: KeyPair, req: dict) -> str:
        """Sign a prepared QSC tx hash the way the browser wallet does."""
        return key.sign(bytes.fromhex(req["hash"])).hex()

    def send_eth_request(self, key, req: dict, purpose: str = "lock") -> str:
        """Send an unsigned ETH request (approvals first), like the page."""
        if int(req.get("chain_id") or 0) not in (0, self.eth.chain_id):
            raise AssertionError("request chain id mismatch")
        for ap in req.get("approvals") or []:
            tx = self.eth._send(
                key, bytes.fromhex(ap["data"].removeprefix("0x")),
                value=int(ap.get("value") or 0), to=ap["to"],
                gas_buffer=50_000, purpose="approve")
            self.eth._confirm(tx, "approve")
        tx = self.eth._send(
            key, bytes.fromhex(req["data"].removeprefix("0x")),
            value=int(req.get("value") or 0), to=req["to"],
            gas_buffer=150_000, purpose=purpose)
        return self.eth._confirm(tx, purpose)

    # ---- balances ----------------------------------------------------
    def token_by_symbol(self, symbol: str):
        return self.cfg.token_by_symbol(symbol)

    def balances(self, token) -> dict:
        addr = getattr(token, "address", token)
        return {
            "taker_qsc": self.qsc.balance(self.taker_qsc.address),
            "maker_qsc": self.qsc.balance(self.maker_qsc.address),
            "browser_qsc": self.qsc.balance(self.browser_qsc.address),
            "taker_token": self.eth.token_balance(addr, self.taker_eth.address),
            "maker_token": self.eth.token_balance(addr, self.maker_eth.address),
            "browser_token": self.eth.token_balance(addr,
                                                    self.browser_eth.address),
        }


def _retry(fn, what: str, timeout: float = 90.0, interval: float = 0.5):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - keep retrying a fresh node
            last = exc
            time.sleep(interval)
    raise RuntimeError(f"{what} not ready after {timeout}s: {last}")


def _load_validator(path: Path) -> KeyPair:
    data = json.loads(path.read_text())
    return KeyPair.from_keys(bytes.fromhex(data["public_key"]),
                             bytes.fromhex(data["secret_key"]),
                             data["algorithm"])


def _find_token_slot(eth: EthHTLC, token: str, owner: str,
                     amount: int) -> int | None:
    """Set an ERC-20 balance directly (devnet anvil only)."""
    for slot in range(0, 16):
        key = keccak(abi_encode(["address", "uint256"], [owner, slot]))
        eth.rpc("anvil_setStorageAt",
                [token, "0x" + key.hex(), "0x%064x" % int(amount)])
        if eth.token_balance(token, owner) == int(amount):
            return slot
        eth.rpc("anvil_setStorageAt", [token, "0x" + key.hex(), "0x" + "00" * 32])
    return None


def _fund_token(eth: EthHTLC, token: str, symbol: str, owner_key,
                amount: int) -> None:
    if eth.token_balance(token, owner_key.address) >= amount:
        return
    # The Sepolia test USDT has a public faucet(). Try it first.
    try:
        tx = eth._send(owner_key, selector("faucet()"), gas_buffer=80_000,
                       to=token, purpose="faucet")
        eth._confirm(tx, "faucet")
    except Exception:
        pass
    if eth.token_balance(token, owner_key.address) >= amount:
        return
    # Storage fallback for tokens without a faucet (Sepolia USDC).
    if symbol.upper() == "USDC":
        key = keccak(abi_encode(["address", "uint256"],
                                [owner_key.address, USDC_BALANCE_SLOT]))
        eth.rpc("anvil_setStorageAt",
                [token, "0x" + key.hex(), "0x%064x" % int(amount)])
        if eth.token_balance(token, owner_key.address) >= amount:
            return
    if _find_token_slot(eth, token, owner_key.address, amount) is not None:
        return
    raise RuntimeError(
        f"cannot fund {symbol} for {owner_key.address} on this devnet")


def setup() -> DevnetEnv:
    config_path = os.environ.get(CONFIG_ENV)
    if not config_path:
        raise RuntimeError(f"{CONFIG_ENV} is not set")
    profile = os.environ.get(NETWORK_ENV, "devnet-test")
    cfg = load_config(profile, config_path)
    state_dir = Path(os.environ.get("QSC_SWAP_DEVNET_STATE",
                                    "/tmp/qsc-swap-devnet-state"))
    state_dir.mkdir(parents=True, exist_ok=True)
    qsc = DevQscChain(cfg.qsc_node, cfg.qsc_keccak512_height,
                      cfg.qsc_confirmations,
                      nonce_path=state_dir / "qsc_nonces.json")
    eth = DevEthHTLC(cfg.eth_rpc, cfg.eth_htlc, cfg.eth_chain_id,
                     cfg.eth_confirmations)
    _retry(qsc.height, "QSC devnet")
    _retry(eth.block_number, "Ethereum devnet")
    for name, addr in (("HTLC contract", cfg.eth_htlc),) + tuple(
            (f"{sym} token", tok.address)
            for sym, tok in cfg.eth_tokens.items()):
        code = eth.rpc("eth_getCode", [addr, "latest"])
        if not code or code == "0x":
            raise RuntimeError(f"{name} has no code at {addr} on {cfg.eth_rpc}")

    keys = {
        "taker_qsc": generate_qsc_key("ml_dsa_44"),
        "maker_qsc": generate_qsc_key("ml_dsa_44"),
        "browser_qsc": generate_qsc_key("ml_dsa_44"),
        "taker_eth": Account.create(),
        "maker_eth": Account.create(),
        "browser_eth": Account.create(),
    }
    validator = None
    validator_path = os.environ.get(VALIDATOR_ENV)
    if os.environ.get(FUND_ENV, "1") != "0":
        if not validator_path:
            raise RuntimeError(
                f"{VALIDATOR_ENV} is needed to fund the QSC test keys")
        validator = _load_validator(Path(validator_path))
        for name in ("taker_qsc", "maker_qsc", "browser_qsc"):
            key = keys[name]
            if qsc.balance(key.address) < QSC_FUND * 10 ** 9:
                qsc.transfer(validator, key.address, QSC_FUND * 10 ** 9)
            if qsc.balance(key.address) < QSC_FUND * 10 ** 9:
                raise RuntimeError(f"QSC funding failed for {name}")
        for name in ("taker_eth", "maker_eth", "browser_eth"):
            acct = keys[name]
            eth.rpc("anvil_setBalance", [acct.address, hex(ETH_FUND * 10 ** 18)])
            for symbol, tok in cfg.eth_tokens.items():
                amount = TOKEN_FUND * (10 ** tok.decimals)
                _fund_token(eth, tok.address, symbol, acct, amount)
    env = DevnetEnv(cfg=cfg, qsc=qsc, eth=eth, state_dir=state_dir,
                    validator=validator, **keys)
    return env


def order_from_record(record) -> dict:
    """Arguments for maker_lock_qsc that describe a taker ETH lock."""
    return dict(
        hash_eth_hex=record.hash_eth_hex,
        hash_qsc_hex=record.hash_qsc_hex,
        taker_eth=record.taker_eth,
        taker_qsc=record.taker_qsc,
        amount_eth_wei=record.amount_eth_wei,
        amount_qsc_shor=record.amount_qsc_shor,
        unlock_height=record.qsc_unlock_height,
        refund_height=record.qsc_refund_height,
        trusted_hash_link=True,
        eth_lock_tx=record.eth_lock_tx,
    )
