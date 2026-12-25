"""C1: SHA-256 timelock regime makes the hash link verifiable.

From qsc_sha256_timelock_height (default 12000) plus the profile's
qsc_confirmations margin, hash_qsc == hash_eth == SHA-256(secret):
maker accepts verify equality and refuse mismatched pairs even with
trusted_hash_link=True, and mainnet browser-secret swaps need no
trusted-hash-link opt-in. Below that threshold the Keccak-512 rule
and the mainnet guard are unchanged.
"""
import time

import pytest

from qsc_swap.config import load_config
from qsc_swap.crypto import (
    cfg_qsc_hash_rule, cfg_sha256_timelock_active, eth_hashlock,
    hash_link_rule, keccak512_bytes, qsc_hash_rule, qsc_secret_hash,
    sha256_bytes, sha256_timelock_active)
from qsc_swap.state import SwapStore
from qsc_swap.swap import SwapEngine, SwapError
from qsc_swap.webapp import create_app

from fakes import Clock, FakeEth, FakeEthKey, FakeQsc, FakeQscKey

BROWSER = "0x" + "c" * 40


# ---- crypto / config -------------------------------------------------

def test_hash_rule_regimes_and_margin():
    # sepolia: keccak fork 3200, activation 12000, margin 3.
    cfg = load_config("sepolia")
    assert cfg.qsc_sha256_timelock_height == 12000
    assert cfg_qsc_hash_rule(100, cfg) == "sha256"       # pre-fork
    assert cfg_qsc_hash_rule(3200, cfg) == "keccak512"
    assert cfg_qsc_hash_rule(11999, cfg) == "keccak512"
    assert cfg_qsc_hash_rule(12000, cfg) == "keccak512"  # margin
    assert cfg_qsc_hash_rule(12002, cfg) == "keccak512"
    assert cfg_qsc_hash_rule(12003, cfg) == "sha256"     # 12000 + 3
    assert cfg_sha256_timelock_active(12003, cfg)
    assert not cfg_sha256_timelock_active(12002, cfg)
    assert not cfg_sha256_timelock_active(None, cfg)
    # mainnet margin is its 5 confirmations.
    mainnet = load_config("mainnet")
    assert cfg_qsc_hash_rule(12004, mainnet) == "keccak512"
    assert cfg_qsc_hash_rule(12005, mainnet) == "sha256"
    # Pure helpers.
    assert sha256_timelock_active(12000, 12000)
    assert not sha256_timelock_active(12000, 12000, margin_blocks=1)
    assert not sha256_timelock_active(99999, None)
    assert not sha256_timelock_active(99999, 0)
    assert qsc_hash_rule(13000, 3200, 12000, margin_blocks=3) == "sha256"
    assert hash_link_rule(13000, 3200, 12000, margin_blocks=3) == "sha256"
    assert hash_link_rule(4000, 3200, 12000) == "keccak512"
    s = b"s" * 32
    assert qsc_secret_hash(s, 13000, 3200, 12000, 3) == sha256_bytes(s)
    assert qsc_secret_hash(s, 4000, 3200, 12000, 3) == keccak512_bytes(s)
    # Disabled activation: Keccak-512 forever.
    cfg.qsc_sha256_timelock_height = None
    assert cfg_qsc_hash_rule(99999, cfg) == "keccak512"


def test_config_env_override(monkeypatch):
    monkeypatch.setenv("QSC_SWAP_SHA256_TIMELOCK_HEIGHT", "0")
    assert load_config("mainnet").qsc_sha256_timelock_height is None
    monkeypatch.setenv("QSC_SWAP_SHA256_TIMELOCK_HEIGHT", "none")
    assert load_config("mainnet").qsc_sha256_timelock_height is None
    monkeypatch.setenv("QSC_SWAP_SHA256_TIMELOCK_HEIGHT", "15000")
    assert load_config("mainnet").qsc_sha256_timelock_height == 15000
    monkeypatch.setenv("QSC_SWAP_SHA256_TIMELOCK_HEIGHT", "soon")
    with pytest.raises(ValueError):
        load_config("mainnet")
    monkeypatch.delenv("QSC_SWAP_SHA256_TIMELOCK_HEIGHT")
    for profile in ("devnet", "sepolia", "mainnet"):
        assert load_config(profile).qsc_sha256_timelock_height == 12000


# ---- swap engine ------------------------------------------------------

def _setup(tmp_path, height):
    cfg = load_config("sepolia")  # threshold 12000 + 3
    clock = Clock()
    qsc = FakeQsc(clock=clock)
    qsc.height_value = height
    eth = FakeEth(clock)
    taker = SwapEngine(qsc, eth, SwapStore(tmp_path / "taker"), cfg,
                       qsc_key=FakeQscKey(1),
                       eth_key=FakeEthKey("0x" + "a" * 40), clock=clock)
    maker = SwapEngine(qsc, eth, SwapStore(tmp_path / "maker"), cfg,
                       qsc_key=FakeQscKey(2),
                       eth_key=FakeEthKey("0x" + "b" * 40), clock=clock)
    return taker, maker, qsc, eth, clock


def test_direction_a_sha256_regime_untrusted_accept(tmp_path):
    taker, maker, qsc, eth, _clock = _setup(tmp_path, 12003)
    rec = taker.taker_lock_eth(10 ** 16, 10 * 10 ** 9,
                               maker.eth_key.address,
                               maker.qsc_key.address.hex())
    assert rec.hash_qsc_hex == rec.hash_eth_hex
    assert len(bytes.fromhex(rec.hash_qsc_hex)) == 32
    # No trusted flag: equality verifies the link.
    maker_rec = maker.maker_lock_qsc(
        rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
        rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_unlock_height,
        rec.qsc_refund_height, trusted_hash_link=False,
        eth_lock_tx=rec.eth_lock_tx)
    qsc.height_value = maker_rec.qsc_unlock_height
    taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                          maker_rec.qsc_lock_record_b64)
    settled = maker.maker_settle_a(maker_rec)
    assert settled.status == "complete"
    assert eth.get_swap(rec.hash_eth_hex).status == "claimed"


def test_direction_b_sha256_regime_untrusted_accept(tmp_path):
    taker, maker, qsc, eth, _clock = _setup(tmp_path, 12003)
    rec = taker.taker_lock_qsc(10 * 10 ** 9, 10 ** 16,
                               maker.qsc_key.address.hex(),
                               maker.eth_key.address)
    assert rec.hash_qsc_hex == rec.hash_eth_hex
    maker_rec = maker.maker_lock_eth(
        rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
        rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_lock_tx,
        rec.qsc_lock_record_b64, trusted_hash_link=False)
    assert eth.get_swap(rec.hash_eth_hex).status == "open"
    taker.taker_claim_eth(rec)
    qsc.height_value = rec.qsc_unlock_height
    settled = maker.maker_settle_b(maker_rec)
    assert settled.status == "complete"
    assert qsc.locks[rec.qsc_lock_tx]["status"] == "claimed"


def test_mismatched_pair_refused_in_sha256_regime_even_trusted(tmp_path):
    taker, maker, qsc, eth, _clock = _setup(tmp_path, 12003)
    rec = taker.taker_lock_eth(10 ** 16, 10 * 10 ** 9,
                               maker.eth_key.address,
                               maker.qsc_key.address.hex())
    secret = bytes.fromhex(rec.secret_hex)
    for bad_hash_qsc in (keccak512_bytes(secret).hex(),      # keccak pair
                         sha256_bytes(b"x" * 32).hex()):    # other secret
        with pytest.raises(SwapError, match="do not match"):
            maker.maker_lock_qsc(
                rec.hash_eth_hex, bad_hash_qsc, rec.taker_eth,
                rec.taker_qsc, rec.amount_eth_wei, rec.amount_qsc_shor,
                rec.qsc_unlock_height, rec.qsc_refund_height,
                trusted_hash_link=True, eth_lock_tx=rec.eth_lock_tx)
    assert qsc.locks == {}  # maker never locked

    # Direction B: a real on-chain QSC lock under a Keccak-512 hash
    # (prepared before activation) is still refused at accept time
    # in the SHA-256 regime, trusted flag or not.
    lock_id, record_b64 = qsc.create_lock(
        taker.qsc_key, maker.qsc_key.address, 10 * 10 ** 9,
        qsc.height_value + 4, qsc.height_value + 200,
        keccak512_bytes(secret))
    with pytest.raises(SwapError, match="do not match"):
        maker.maker_lock_eth(
            eth_hashlock(b"y" * 32).hex(), keccak512_bytes(secret).hex(),
            rec.taker_eth, rec.taker_qsc, rec.amount_eth_wei,
            rec.amount_qsc_shor, lock_id, record_b64,
            trusted_hash_link=True)
    # The maker's ETH leg was never locked for that hashlock.
    assert eth.get_swap(eth_hashlock(b"y" * 32).hex()).status == "none"


def test_below_activation_keccak_and_trusted_behavior_unchanged(tmp_path):
    # Activation reached but margin not yet deep: still Keccak-512.
    taker, maker, qsc, eth, _clock = _setup(tmp_path, 12002)
    rec = taker.taker_lock_eth(10 ** 16, 10 * 10 ** 9,
                               maker.eth_key.address,
                               maker.qsc_key.address.hex())
    assert len(bytes.fromhex(rec.hash_qsc_hex)) == 64
    with pytest.raises(SwapError, match="cannot verify"):
        maker.maker_lock_qsc(
            rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth,
            rec.taker_qsc, rec.amount_eth_wei, rec.amount_qsc_shor,
            rec.qsc_unlock_height, rec.qsc_refund_height,
            trusted_hash_link=False, eth_lock_tx=rec.eth_lock_tx)
    maker_rec = maker.maker_lock_qsc(
        rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
        rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_unlock_height,
        rec.qsc_refund_height, trusted_hash_link=True,
        eth_lock_tx=rec.eth_lock_tx)
    assert maker_rec.qsc_lock_tx


def test_hash_and_address_length_validation(tmp_path):
    taker, maker, qsc, eth, _clock = _setup(tmp_path, 3300)
    good_eth = eth_hashlock(b"s" * 32).hex()
    for bad_qsc in ("", "abcd", "ab" * 31, "ab" * 33, "zz" * 32):
        with pytest.raises(SwapError):
            maker._verify_hash_link(good_eth, bad_qsc, trusted=True)
    with pytest.raises(SwapError):
        maker._verify_hash_link("abcd", "ab" * 64, trusted=True)
    # Maker accept rejects a short taker QSC address before locking.
    rec = taker.taker_lock_eth(10 ** 16, 10 * 10 ** 9,
                               maker.eth_key.address,
                               maker.qsc_key.address.hex())
    with pytest.raises(SwapError, match="taker QSC address"):
        maker.maker_lock_qsc(
            rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, "abcd",
            rec.amount_eth_wei, rec.amount_qsc_shor,
            rec.qsc_unlock_height, rec.qsc_refund_height,
            trusted_hash_link=True, eth_lock_tx=rec.eth_lock_tx)
    with pytest.raises(SwapError, match="taker ETH address"):
        maker.maker_lock_qsc(
            rec.hash_eth_hex, rec.hash_qsc_hex, "0x1234", rec.taker_qsc,
            rec.amount_eth_wei, rec.amount_qsc_shor,
            rec.qsc_unlock_height, rec.qsc_refund_height,
            trusted_hash_link=True, eth_lock_tx=rec.eth_lock_tx)


# ---- webapp -----------------------------------------------------------

def _mainnet_client(tmp_path, monkeypatch, height):
    monkeypatch.delenv("QSC_SWAP_ALLOW_TRUSTED_HASH_LINK", raising=False)
    cfg = load_config("mainnet")  # threshold 12000 + 5
    clock = Clock(now=int(time.time()))
    qsc = FakeQsc(clock=clock)
    qsc.height_value = height
    eth = FakeEth(clock)
    for tok in cfg.eth_tokens.values():
        for owner in ("0x" + "a" * 40, BROWSER):
            eth.token_balances[(tok.address.lower(), owner.lower())] = \
                int(1000000 * 10 ** tok.decimals)
        eth.token_balances[tok.address.lower()] = \
            int(1000000 * 10 ** tok.decimals)
    app = create_app(
        cfg, tmp_path / "state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=qsc, eth=eth, start_worker=False, require_login=False,
        cookie_secure=True)
    app.testing = True
    return app.test_client(), qsc, eth


def _browser_body(hash_qsc=None):
    secret = b"b" * 32
    return {"direction": "eth_to_qsc", "amount": "105",
            "eth_asset": "USDC", "taker_eth": BROWSER,
            "hash_eth": eth_hashlock(secret).hex(),
            "hash_qsc": hash_qsc or eth_hashlock(secret).hex()}


def test_mainnet_browser_secret_enabled_in_sha256_regime(
        tmp_path, monkeypatch):
    client, qsc, eth = _mainnet_client(tmp_path, monkeypatch, 12005)
    status = client.get("/api/status").get_json()
    assert status["browser_secret_swaps_enabled"] is True
    assert status["qsc"]["hash_rule"] == "sha256"
    assert status["qsc"]["hash_link_verifiable"] is True
    assert status["qsc"]["sha256_timelock_height"] == 12000
    # No opt-in set, yet the verifiable browser-secret swap runs.
    body = _browser_body()
    res = client.post("/api/swaps", json=body)
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    tx = eth.lock_token(FakeEthKey(BROWSER), body["hash_eth"],
                        view["maker_eth"], view["tx_request"]["token"],
                        int(view["amount_eth_wei"]), view["eth_timeout"])
    assert client.post(f"/api/swaps/{body['hash_eth']}/submitted",
                       json={"kind": "lock_eth", "tx": tx}
                       ).status_code == 200
    res = client.post(f"/api/swaps/{body['hash_eth']}/accept")
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["status"] == "in_progress"
    lock = next(iter(qsc.locks.values()))
    assert lock["secret_hash"].hex() == body["hash_eth"]


def test_mainnet_mismatched_browser_hashes_refused_in_regime(
        tmp_path, monkeypatch):
    client, qsc, eth = _mainnet_client(tmp_path, monkeypatch, 12005)
    for bad in (sha256_bytes(b"x" * 32).hex(),
                keccak512_bytes(b"b" * 32).hex()):
        res = client.post("/api/swaps", json=_browser_body(bad))
        assert res.status_code == 400, res.get_json()
    assert client.get("/api/swaps").get_json() == []
    assert qsc.locks == {}


def test_mainnet_guard_unchanged_below_activation(tmp_path, monkeypatch):
    # 12004 = activation reached, margin (5) not yet deep.
    client, qsc, eth = _mainnet_client(tmp_path, monkeypatch, 12004)
    status = client.get("/api/status").get_json()
    assert status["browser_secret_swaps_enabled"] is False
    assert status["qsc"]["hash_rule"] == "keccak512"
    assert status["qsc"]["hash_link_verifiable"] is False
    res = client.post("/api/swaps", json=_browser_body())
    assert res.status_code == 403, res.get_json()
    assert "disabled on mainnet" in res.get_json()["error"]
