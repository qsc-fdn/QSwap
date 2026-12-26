"""Garden Finance mainnet HTLC adapter on a local mainnet fork.

These tests run against a local anvil fork of Ethereum mainnet, so the
Garden HTLC contracts, USDC and USDT are the real deployed code but no
real funds are spent.  Skipped unless ``QSC_SWAP_GARDEN_FORK_RPC``
points at a chain-id-1 anvil fork; ``scripts/run_garden_fork_tests.py``
starts one and runs this file.
"""
from __future__ import annotations

import os
import time

import pytest
import requests
from eth_account import Account

from qsc_swap.config import load_config
from qsc_swap.crypto import eth_hashlock, generate_secret
from qsc_swap.eth_side import GardenHTLC

import devnet_support as dn

RPC_ENV = "QSC_SWAP_GARDEN_FORK_RPC"
RPC = os.environ.get(RPC_ENV, "")

pytestmark = pytest.mark.skipif(
    not RPC,
    reason="Garden fork tests need scripts/run_garden_fork_tests.py "
           f"(set {RPC_ENV})")


def _rpc(method: str, params: list):
    res = requests.post(RPC, timeout=30,
                        json={"jsonrpc": "2.0", "id": 1,
                              "method": method, "params": params})
    res.raise_for_status()
    body = res.json()
    if "error" in body:
        raise RuntimeError(f"{method}: {body['error']}")
    return body["result"]


def _setup(tmp_path):
    cfg = load_config("mainnet")
    assert int(cfg.eth_chain_id) == 1
    if int(_rpc("eth_chainId", []), 16) != 1:
        pytest.fail(f"{RPC_ENV} is not a chain-id-1 fork")
    eth = GardenHTLC(
        RPC, 1,
        {tok.address: tok.htlc for tok in cfg.eth_tokens.values()},
        confirmations=1,
        registry_path=tmp_path / "eth_orders.json",
        expected_chain_id=1,
        htlc_codehashes={tok.htlc: tok.htlc_codehash
                         for tok in cfg.eth_tokens.values()},
        token_codehashes={tok.address: tok.codehash
                          for tok in cfg.eth_tokens.values()},
        require_codehash=True)
    initiator = Account.create()
    redeemer = Account.create()
    for acct in (initiator, redeemer):
        _rpc("anvil_setBalance", [acct.address, hex(10 ** 18 * 10)])
    return cfg, eth, initiator, redeemer


def _fund_token(eth, token: str, symbol: str, owner: str, amount: int):
    """Give ``owner`` a token balance on the fork (storage write)."""
    if eth.token_balance(token, owner) >= amount:
        return
    assert dn._find_token_slot(eth, token, owner, amount) is not None, \
        f"no balance slot found for {symbol}"


def test_garden_fork_usdc_lock_read_claim(tmp_path):
    cfg, eth, initiator, redeemer = _setup(tmp_path)
    tok = cfg.eth_tokens["USDC"]
    _fund_token(eth, tok.address, "USDC", initiator.address, 50_000_000)
    secret = generate_secret()
    h = eth_hashlock(secret).hex()
    timeout = int(time.time()) + 3600
    before_i = eth.token_balance(tok.address, initiator.address)
    before_r = eth.token_balance(tok.address, redeemer.address)

    eth.lock_token(initiator, h, redeemer.address, tok.address,
                   10_000_000, timeout)
    entry = eth.export_entry(h)
    blocks = int(entry["timelock_blocks"])
    assert 250 <= blocks <= 310  # ~1 h at 12 s blocks
    assert eth.token_balance(tok.address, initiator.address) == \
        before_i - 10_000_000

    # The order reads back from the real contract's orders(orderId).
    swap = eth.get_swap(h)
    assert swap.status == "open"
    assert swap.initiator.lower() == initiator.address.lower()
    assert swap.recipient.lower() == redeemer.address.lower()
    assert swap.token.lower() == tok.address.lower()
    assert swap.amount == 10_000_000
    assert swap.timelock_blocks == blocks
    # get_swap records the initiated block from the contract in the
    # registry; the deadline block is that block plus the timelock.
    anchors = eth.export_entry(h)
    assert anchors["initiated_block"] == swap.block_number > 0
    assert swap.deadline_block == anchors["initiated_block"] + blocks
    # Timeout anchor: the initiated block's timestamp plus the block
    # timelock, within one block of the requested unix timeout.
    assert timeout <= swap.timeout <= timeout + 12

    # Redeem with the secret: the real contract pays the redeemer.
    eth.claim(redeemer, h, secret.hex())
    assert eth.token_balance(tok.address, redeemer.address) == \
        before_r + 10_000_000
    swap = eth.get_swap(h)
    assert swap.status == "claimed"
    assert swap.preimage.lower() == "0x" + secret.hex()
    assert eth.find_claim_secret(h) == secret.hex()


def test_garden_fork_usdt_lock_timeout_refund(tmp_path):
    cfg, eth, initiator, redeemer = _setup(tmp_path)
    tok = cfg.eth_tokens["USDT"]
    _fund_token(eth, tok.address, "USDT", initiator.address, 50_000_000)
    secret = generate_secret()
    h = eth_hashlock(secret).hex()
    timeout = int(time.time()) + 240
    before_i = eth.token_balance(tok.address, initiator.address)

    eth.lock_token(initiator, h, redeemer.address, tok.address,
                   20_000_000, timeout)
    assert eth.token_balance(tok.address, initiator.address) == \
        before_i - 20_000_000
    swap = eth.get_swap(h)
    assert swap.status == "open"
    assert swap.amount == 20_000_000
    deadline = int(swap.deadline_block)

    # A claim before the deadline would work; past it the adapter refuses.
    _rpc("anvil_mine", [hex(max(1, deadline - int(_rpc(
        "eth_blockNumber", []), 16) + 2))])
    assert int(_rpc("eth_blockNumber", []), 16) > deadline
    with pytest.raises(RuntimeError, match="timed out"):
        eth.claim(redeemer, h, secret.hex())

    # Refund: the real contract returns the tokens to the initiator.
    eth.refund(initiator, h)
    assert eth.token_balance(tok.address, initiator.address) == before_i
    assert eth.get_swap(h).status == "refunded"


def test_garden_fork_codehash_mismatch_refused(tmp_path):
    cfg, _eth, _i, _r = _setup(tmp_path)
    tok = cfg.eth_tokens["USDC"]
    bad = GardenHTLC(
        RPC, 1, {tok.address: tok.htlc}, confirmations=1,
        registry_path=tmp_path / "bad_orders.json",
        expected_chain_id=1,
        htlc_codehashes={tok.htlc: "00" * 32},
        token_codehashes={tok.address: tok.codehash},
        require_codehash=True)
    with pytest.raises(RuntimeError, match="codehash"):
        bad.token_balance(tok.address, _i.address)
