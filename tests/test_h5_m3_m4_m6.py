"""H5 chain pinning, M3 settlement marking, M4 stuck states, M6 caps.

See ~/workspace/qswap-review/QSWAP-REVIEW.md items H5/M3/M4/M6.
"""
import json
import logging
import threading

import pytest
from eth_abi import encode
from eth_utils import keccak

from qsc_swap.config import load_config
from qsc_swap.crypto import eth_hashlock, eth_to_wei, qsc_to_shor
from qsc_swap.eth_side import (
    CLAIM, EthHTLC, GardenHTLC, build_eth_htlc, claim_data, selector)
from qsc_swap.qsc_side import QscChain, build_qsc_chain
from qsc_swap.state import SwapStore
from qsc_swap.swap import SwapEngine, SwapError

from fakes import Clock, FakeEth, FakeEthKey, FakeQsc, FakeQscKey
from test_eth_side import FakeGardenRpc, FakeRpc, GHTLC, GOWNER, GREDEEMER, GTOKEN
from test_qsc_side import _chain


def _setup(tmp_path):
    cfg = load_config("sepolia")
    clock = Clock()
    qsc = FakeQsc(clock=clock)
    eth = FakeEth(clock)
    taker_qsc, maker_qsc = FakeQscKey(1), FakeQscKey(2)
    taker_eth = FakeEthKey("0x" + "a" * 40)
    maker_eth = FakeEthKey("0x" + "b" * 40)
    for tok in cfg.eth_tokens.values():
        eth.token_balances[(tok.address.lower(),
                            maker_eth.address.lower())] = 10 ** 12
    taker = SwapEngine(qsc, eth, SwapStore(tmp_path / "taker"), cfg,
                       qsc_key=taker_qsc, eth_key=taker_eth, clock=clock)
    maker = SwapEngine(qsc, eth, SwapStore(tmp_path / "maker"), cfg,
                       qsc_key=maker_qsc, eth_key=maker_eth, clock=clock)
    return taker, maker, qsc, eth, clock


def _order(record):
    return dict(
        hash_eth_hex=record.hash_eth_hex, hash_qsc_hex=record.hash_qsc_hex,
        taker_eth=record.taker_eth, taker_qsc=record.taker_qsc,
        amount_eth_wei=record.amount_eth_wei,
        amount_qsc_shor=record.amount_qsc_shor,
        unlock_height=record.qsc_unlock_height,
        refund_height=record.qsc_refund_height,
        trusted_hash_link=True, eth_lock_tx=record.eth_lock_tx)


def _amounts():
    return eth_to_wei("0.01"), qsc_to_shor("10")


# ---- H5: config defaults ----------------------------------------------

def test_config_pin_and_cap_defaults():
    mainnet = load_config("mainnet")
    assert mainnet.eth_expected_chain_id == 1
    assert mainnet.require_htlc_codehash is True
    assert mainnet.require_qsc_chain_pin is True
    assert mainnet.qsc_node == "shorqs.com:443"
    assert mainnet.qsc_grpc_tls is True
    assert mainnet.qsc_allow_insecure_grpc is False
    assert mainnet.require_expected_rate is True
    assert mainnet.require_quote_id is True
    assert mainnet.max_qsc_shor == 100_000 * 10 ** 9
    assert mainnet.eth_tokens["USDC"].max_units == 10_500 * 10 ** 6
    sepolia = load_config("sepolia")
    assert sepolia.eth_expected_chain_id == 11155111
    assert sepolia.require_htlc_codehash is False
    assert sepolia.max_qsc_shor == mainnet.max_qsc_shor


def test_config_malformed_codehash_fails_closed(tmp_path):
    from qsc_swap.config import DEFAULT_CONFIG
    data = json.loads(DEFAULT_CONFIG.read_text())
    data["sepolia"]["eth_htlc_codehash"] = "not-hex"
    path = tmp_path / "networks.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="codehash"):
        load_config("sepolia", path)


# ---- H5: ETH chainId / codehash ----------------------------------------

def test_eth_chain_id_mismatch_fails_closed():
    rpc = FakeRpc()
    rpc.reported_chain_id = 1  # config expects Sepolia
    with pytest.raises(RuntimeError, match="chain id mismatch"):
        rpc.get_swap("0x" + "ab" * 32)


def test_eth_codehash_pin_verified():
    code = bytes.fromhex("60016000")
    rpc = FakeRpc()
    rpc.expected_codehash = keccak(code).hex()
    rpc.verify_chain()  # matches FakeRpc contract_code
    rpc = FakeRpc()
    rpc.expected_codehash = "11" * 32
    with pytest.raises(RuntimeError, match="codehash mismatch"):
        rpc.verify_chain()
    rpc = FakeRpc()
    rpc.contract_code = "0x"
    with pytest.raises(RuntimeError, match="no contract code"):
        rpc.verify_chain()


def test_eth_require_codehash_without_pin_fails_closed(tmp_path):
    cfg = load_config("mainnet")
    eth = build_eth_htlc(cfg, tmp_path)
    assert isinstance(eth, GardenHTLC)
    assert eth.require_codehash is True
    # No Garden HTLC codehash is pinned in the shipped config, so
    # trusting the contracts must fail until the operator pins them.
    rpc = FakeGardenRpc()
    rpc.require_codehash = True
    with pytest.raises(RuntimeError, match="not pinned"):
        rpc.verify_chain()
    rpc.htlc_codehashes = {
        GHTLC.lower(): keccak(bytes.fromhex("60016000")).hex()}
    rpc.verify_chain()


def test_eth_token_decimals_read_on_chain():
    rpc = FakeRpc()
    rpc.decimals = 6
    assert rpc.token_decimals("0x" + "6" * 40) == 6
    rpc.decimals = 18
    rpc._decimals_cache.clear()
    assert rpc.token_decimals("0x" + "6" * 40) == 18


def test_garden_claim_request_no_estimate_with_secret():
    rpc = FakeGardenRpc()
    secret = b"s" * 32
    h = eth_hashlock(secret).hex()
    rpc.lock_request(h, GREDEEMER, 10_000_000, rpc.block_ts + 7200,
                     token=GTOKEN, owner=GOWNER)
    rpc.order_tuple = (GOWNER, GREDEEMER, 200, 600, 10_000_000, 0)
    rpc.block = 300
    estimates = len([1 for m, _p in rpc.calls if m == "eth_estimateGas"])
    req = rpc.claim_request(h, secret.hex(), from_addr=GREDEEMER)
    assert req["gas_limit"] == "500000"
    assert len([1 for m, _p in rpc.calls
                if m == "eth_estimateGas"]) == estimates


def test_eth_check_settle_tx_contents_and_depth():
    rpc = FakeRpc()
    secret = b"s" * 32
    h = eth_hashlock(secret).hex()
    rpc.tx_by_hash = {
        "to": rpc.contract, "from": "0x" + "7" * 40, "value": "0x0",
        "chainId": hex(11155111), "blockNumber": "0xff",
        "input": claim_data(h, secret.hex())}
    info = rpc.check_settle_tx("0x" + "ab" * 32, "0x" + "7" * 40,
                               h, "claim")
    assert info["confirmations"] == 2  # head 0x100, block 0xff
    assert info["block_timestamp"] == 1900000000
    # Wrong preimage, wrong sender, unmined: all rejected.
    rpc.tx_by_hash = dict(rpc.tx_by_hash,
                          input=claim_data(h, (b"x" * 32).hex()))
    with pytest.raises(ValueError, match="preimage"):
        rpc.check_settle_tx("0x" + "ab" * 32, "0x" + "7" * 40, h, "claim")
    rpc.tx_by_hash = dict(rpc.tx_by_hash,
                          input=claim_data(h, secret.hex()),
                          blockNumber=None)
    with pytest.raises(ValueError, match="not mined"):
        rpc.check_settle_tx("0x" + "ab" * 32, "0x" + "7" * 40, h, "claim")


# ---- H5: QSC pins / TLS -------------------------------------------------

def test_qsc_production_insecure_grpc_refused():
    with pytest.raises(ValueError, match="not encrypted"):
        QscChain("node.example.com:19009", keccak512_height=3200,
                 production=True)
    # Explicit same-host opt-in constructs (no connection made).
    QscChain("127.0.0.1:19009", keccak512_height=3200, production=True,
             allow_insecure_grpc=True)


def test_qsc_plaintext_warning_matches_host(caplog):
    # A node on this machine: info only, no scary network warning.
    with caplog.at_level(logging.WARNING, logger="qsc_swap.qsc_side"):
        QscChain("127.0.0.1:19009", keccak512_height=3200,
                 production=True, allow_insecure_grpc=True)
        QscChain("[::1]:19009", keccak512_height=3200,
                 production=True, allow_insecure_grpc=True)
        QscChain("localhost:19009", keccak512_height=3200,
                 production=True, allow_insecure_grpc=True)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    # A remote node: warn that the network path can read/change traffic.
    with caplog.at_level(logging.WARNING, logger="qsc_swap.qsc_side"):
        QscChain("node.example.com:19009", keccak512_height=3200,
                 production=True, allow_insecure_grpc=True)
    warns = [r.getMessage() for r in caplog.records
             if r.levelno >= logging.WARNING]
    assert len(warns) == 1
    assert "not on this host" in warns[0]
    assert "claim secrets" in warns[0]


def test_qsc_tls_channel_used(monkeypatch):
    import qsc_swap.qsc_side as qsc_side
    calls = {}
    class FakeChannel:
        def unary_unary(self, *a, **k):
            return object()
    monkeypatch.setattr(
        qsc_side.grpc, "secure_channel",
        lambda target, creds, options=None: calls.update(
            target=target, options=options) or FakeChannel())
    monkeypatch.setattr(
        qsc_side.grpc, "insecure_channel",
        lambda target: (_ for _ in ()).throw(
            AssertionError("insecure channel used")))
    QscChain("node.example.com:19009", keccak512_height=3200,
             production=True, tls=True,
             tls_server_name="node.example.com")
    assert calls["target"] == "node.example.com:19009"
    assert ("grpc.ssl_target_name_override",
            "node.example.com") in calls["options"]


def test_qsc_chain_pins_verified():
    qsc = _chain()
    qsc._pin_checked = False
    qsc.expected_network_id = "QSC Mainnet"
    qsc.expected_genesis_hash = "01" * 64
    qsc.expected_chain_id = (b"QSC Mainnet" + b"\x01" * 64).hex()
    assert qsc.chain_id() == b"QSC Mainnet" + b"\x01" * 64

    qsc = _chain()
    qsc._pin_checked = False
    qsc._chain_id = None
    qsc.expected_genesis_hash = "02" * 64
    with pytest.raises(RuntimeError, match="genesis hash mismatch"):
        qsc.height()

    qsc = _chain()
    qsc._pin_checked = False
    qsc.require_chain_pin = True
    with pytest.raises(RuntimeError, match="not pinned"):
        qsc.height()


def test_build_qsc_chain_mainnet_fails_closed():
    cfg = load_config("mainnet")
    chain = build_qsc_chain(cfg)  # TLS by default; constructs only
    assert chain.tls is True
    assert chain.require_chain_pin is True
    # Without TLS, plain gRPC is refused unless explicitly allowed.
    cfg.qsc_grpc_tls = False
    with pytest.raises(ValueError, match="not encrypted"):
        build_qsc_chain(cfg)
    cfg.qsc_allow_insecure_grpc = True
    chain = build_qsc_chain(cfg)
    assert chain.tls is False


def test_qsc_check_settle_tx_real_adapter():
    from qsc_swap.crypto import qsc_secret_hash
    from qsc_swap.qsc_side import generate_qsc_key
    sender, other = generate_qsc_key("ml_dsa_44"), generate_qsc_key("ml_dsa_44")
    qsc = _chain()
    secret = b"z" * 32
    lock_id, rec = qsc.create_lock(
        sender, other.address, 1000, 1005, 1050,
        qsc_secret_hash(secret, 1000, keccak512_height=3200))
    claim_tx = qsc.claim_lock(other, lock_id, rec, secret)
    info = qsc.check_settle_tx(claim_tx, lock_id, rec, "claim",
                               other.address.hex())
    assert info["secret_hex"] == secret.hex()
    assert info["confirmations"] >= 1
    with pytest.raises(ValueError, match="sender"):
        qsc.check_settle_tx(claim_tx, lock_id, rec, "claim",
                            sender.address.hex())
    with pytest.raises(ValueError, match="not a refund"):
        qsc.check_settle_tx(claim_tx, lock_id, rec, "refund",
                            other.address.hex())


# ---- M3: settlement marking ---------------------------------------------

def test_mark_eth_claim_wrong_tx_and_shallow_depth(tmp_path):
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(),
                               maker.eth_key.address)
    maker_rec = maker.maker_lock_eth(
        rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
        rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_lock_tx,
        rec.qsc_lock_record_b64)
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    # Browser claim: claim on chain, then mark with the tx hash.
    tx = eth.claim(taker.eth_key, rec.hash_eth_hex, rec.secret_hex)
    with pytest.raises(SwapError, match="does not match"):
        taker.taker_mark_eth_claim(rec, "0x" + "ff" * 32)
    assert rec.status != "complete"
    # Shallow: sepolia needs 6 confirmations.
    eth.tx_info[tx]["confirmations"] = 2
    eth.swaps[rec.hash_eth_hex]["confirmations"] = 2
    out = taker.taker_mark_eth_claim(rec, tx)
    assert out.status != "complete"
    assert out.settle_state == "pending_confirmation"
    assert out.eth_claim_tx == tx
    # At depth the re-mark completes and clears the alert.
    eth.tx_info[tx]["confirmations"] = 6
    eth.swaps[rec.hash_eth_hex]["confirmations"] = 6
    out = taker.taker_mark_eth_claim(rec, tx)
    assert out.status == "complete"
    assert out.settle_state == ""


def test_mark_eth_refund_before_timeout_rejected(tmp_path):
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor, maker.eth_key.address,
                               maker.qsc_key.address.hex())
    clock.now = rec.eth_timeout + 10
    tx = eth.refund(taker.eth_key, rec.hash_eth_hex)
    eth.tx_info[tx]["block_timestamp"] = rec.eth_timeout - 5
    with pytest.raises(SwapError, match="before the swap timeout"):
        taker.taker_mark_eth_refund(rec, tx)
    eth.tx_info[tx]["block_timestamp"] = rec.eth_timeout + 5
    out = taker.taker_mark_eth_refund(rec, tx)
    assert out.status == "refunded"


def test_mark_qsc_claim_fake_tx_shallow_then_deep(tmp_path):
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor, maker.eth_key.address,
                               maker.qsc_key.address.hex())
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    rec.qsc_lock_tx = maker_rec.qsc_lock_tx
    rec.qsc_lock_record_b64 = maker_rec.qsc_lock_record_b64
    rec.qsc_unlock_height = maker_rec.qsc_unlock_height
    rec.qsc_refund_height = maker_rec.qsc_refund_height
    qsc.height_value = maker_rec.qsc_unlock_height
    # An arbitrary confirmed-looking hash must not mark it claimed.
    with pytest.raises(SwapError, match="does not match"):
        taker.taker_mark_qsc_claim(rec, "ab" * 32)
    tx = qsc.claim_lock(taker.qsc_key, maker_rec.qsc_lock_tx,
                        maker_rec.qsc_lock_record_b64, rec.secret)
    qsc.spend_txs[tx]["confirmations"] = 1  # sepolia needs 3
    out = taker.taker_mark_qsc_claim(rec, tx)
    assert out.status != "complete"
    assert out.settle_state == "pending_confirmation"
    qsc.spend_txs[tx]["confirmations"] = 3
    out = taker.taker_mark_qsc_claim(rec, tx)
    assert out.status == "complete"
    assert out.settle_state == ""


def test_mark_qsc_refund_before_refund_height_rejected(tmp_path):
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(),
                               maker.eth_key.address)
    qsc.height_value = rec.qsc_refund_height
    tx = qsc.refund_lock(taker.qsc_key, rec.qsc_lock_tx,
                         rec.qsc_lock_record_b64)
    qsc.spend_txs[tx]["block_number"] = rec.qsc_refund_height - 1
    with pytest.raises(SwapError, match="before the refund height"):
        taker.taker_mark_qsc_refund(rec, tx)
    qsc.spend_txs[tx]["block_number"] = rec.qsc_refund_height
    assert taker.taker_mark_qsc_refund(rec, tx).status == "refunded"


# ---- M4: stuck settle states ---------------------------------------------

def test_settle_a_claimed_no_secret_alerts_then_recovers(tmp_path):
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor, maker.eth_key.address,
                               maker.qsc_key.address.hex())
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    qsc.height_value = maker_rec.qsc_unlock_height
    secret = rec.secret_hex  # wiped from the record on claim (M1)
    taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                          maker_rec.qsc_lock_record_b64)
    # Node index loses the secret: settle must surface, not sit silent.
    qsc.locks[maker_rec.qsc_lock_tx]["secret_hex"] = None
    qsc.spend_txs.clear()
    out = maker.maker_settle_a(maker_rec)
    assert out.status != "complete"
    assert out.settle_state == "claimed_no_secret"
    assert out.settle_attempts == 1
    assert "no secret" in out.settle_alert
    out = maker.maker_settle_a(maker_rec)
    assert out.settle_attempts == 2
    # Secret becomes available again: recovery completes the settle.
    qsc.locks[maker_rec.qsc_lock_tx]["secret_hex"] = secret
    out = maker.maker_settle_a(maker_rec)
    assert out.status == "complete"
    assert out.settle_state == ""


def test_settle_a_unknown_at_refund_retries_and_probes(tmp_path):
    from qsc_swap.qsc_side import QscLockInfo
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor, maker.eth_key.address,
                               maker.qsc_key.address.hex())
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    maker.cfg.stuck_settle_max_attempts = 2
    qsc.height_value = maker_rec.qsc_refund_height
    qsc.lock_status = lambda *a, **k: QscLockInfo("unknown", 0)
    qsc.fetch_create_lock = lambda lock_id: None
    out = maker.maker_settle_a(maker_rec)
    assert out.status != "refunded"
    assert out.settle_state == "unknown_at_refund"
    assert out.settle_attempts == 1
    # Second attempt reaches the threshold: refund probe recovers.
    out = maker.maker_settle_a(maker_rec)
    assert out.status == "refunded"
    assert out.settle_state == ""
    assert qsc.locks[maker_rec.qsc_lock_tx]["status"] == "refunded"


def test_settle_b_claimed_no_secret_alerts_then_recovers(tmp_path):
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(),
                               maker.eth_key.address)
    maker_rec = maker.maker_lock_eth(
        rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
        rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_lock_tx,
        rec.qsc_lock_record_b64)
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    secret = rec.secret_hex  # wiped from the record on claim (M1)
    taker.taker_claim_eth(rec)
    eth.swaps[rec.hash_eth_hex]["preimage"] = "0x" + "0" * 64
    eth.tx_info.clear()
    out = maker.maker_settle_b(maker_rec)
    assert out.status != "complete"
    assert out.settle_state == "claimed_no_secret"
    eth.swaps[rec.hash_eth_hex]["preimage"] = "0x" + secret
    out = maker.maker_settle_b(maker_rec)
    assert out.status == "complete"
    assert out.settle_state == ""


def test_settle_b_unknown_eth_leg_alerts(tmp_path):
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(),
                               maker.eth_key.address)
    maker_rec = maker.maker_lock_eth(
        rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
        rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_lock_tx,
        rec.qsc_lock_record_b64)
    saved = eth.swaps.pop(rec.hash_eth_hex)
    out = maker.maker_settle_b(maker_rec)
    assert out.settle_state == "needs_attention"
    assert out.settle_attempts == 1
    eth.swaps[rec.hash_eth_hex] = saved
    clock.now = maker_rec.eth_timeout + 1
    out = maker.maker_settle_b(maker_rec)
    assert out.status == "refunded"
    assert out.settle_state == ""


# ---- M6: caps, decimals, quote binding, reservation ----------------------

def test_maker_caps_enforced(tmp_path):
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor, maker.eth_key.address,
                               maker.qsc_key.address.hex())
    maker.cfg.max_qsc_shor = qsc_shor - 1
    with pytest.raises(SwapError, match="QSC cap"):
        maker.maker_lock_qsc(**_order(rec))
    assert not qsc.locks
    maker.cfg.max_qsc_shor = 0
    maker.cfg.max_eth_wei = eth_wei - 1
    with pytest.raises(SwapError, match="ETH cap"):
        maker.maker_lock_qsc(**_order(rec))
    assert not qsc.locks


def test_maker_token_cap_enforced(tmp_path):
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    token = maker.cfg.eth_tokens["USDC"].address
    rec = taker.taker_lock_qsc(qsc_to_shor("10"), 25_000_000,
                               maker.qsc_key.address.hex(),
                               maker.eth_key.address, eth_token=token)
    maker.cfg.eth_tokens["USDC"].max_units = 24_000_000
    with pytest.raises(SwapError, match="USDC cap"):
        maker.maker_lock_eth(
            rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth,
            rec.taker_qsc, rec.amount_eth_wei, rec.amount_qsc_shor,
            rec.qsc_lock_tx, rec.qsc_lock_record_b64, eth_token=token)
    assert not eth.swaps


def test_require_expected_rate(tmp_path):
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor, maker.eth_key.address,
                               maker.qsc_key.address.hex())
    maker.cfg.require_expected_rate = True
    with pytest.raises(SwapError, match="expected_rate"):
        maker.maker_lock_qsc(**_order(rec))
    assert not qsc.locks
    order = _order(rec)
    order["expected_rate"] = "0.001"  # 0.01 ETH / 10 QSC
    out = maker.maker_lock_qsc(**order)
    assert out.qsc_lock_tx


def test_token_decimals_mismatch_rejected(tmp_path):
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    token = maker.cfg.eth_tokens["USDC"].address
    eth.decimals_by_token[token.lower()] = 18  # config says 6
    with pytest.raises(SwapError, match="decimals mismatch"):
        taker.taker_lock_eth(25_000_000, qsc_to_shor("10"),
                             maker.eth_key.address,
                             maker.qsc_key.address.hex(), eth_token=token)
    assert not eth.swaps


def test_inventory_reservation_prevents_concurrent_race(tmp_path):
    taker, maker, qsc, eth, clock = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec1 = taker.taker_lock_eth(eth_wei, qsc_shor, maker.eth_key.address,
                                maker.qsc_key.address.hex())
    rec2 = taker.taker_lock_eth(eth_wei, qsc_shor, maker.eth_key.address,
                                maker.qsc_key.address.hex())
    # Maker can fund one and a half swaps: without a reservation both
    # concurrent accepts would pass a balance check and overdraw.
    qsc.balances[maker.qsc_key.address] = qsc_shor * 3 // 2
    entered = threading.Event()
    release = threading.Event()
    real_create = qsc.create_lock

    def blocking_create(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=10)
        return real_create(*args, **kwargs)

    qsc.create_lock = blocking_create
    results, errors = [], []

    def accept(rec):
        try:
            results.append(maker.maker_lock_qsc(**_order(rec)))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    first = threading.Thread(target=accept, args=(rec1,))
    first.start()
    assert entered.wait(timeout=10)
    # Second accept races while the first holds its reservation.
    with pytest.raises(SwapError, match="reserved|inventory"):
        maker.maker_lock_qsc(**_order(rec2))
    release.set()
    first.join(timeout=10)
    assert not first.is_alive()
    assert errors == []
    assert len(results) == 1 and len(qsc.locks) == 1
    # Reservation released after the lock is recorded.
    assert maker.inventory_reserved("qsc") == 0


def test_reservation_store_expiry_and_open_cap(tmp_path):
    store = SwapStore(tmp_path / "maker")
    store.reserve_inventory("aa" * 32, "qsc", 60, 100, 60, now=1000)
    with pytest.raises(ValueError, match="reserved"):
        store.reserve_inventory("bb" * 32, "qsc", 60, 100, 60, now=1000)
    # Expired reservations are pruned, not blocking forever.
    store.reserve_inventory("bb" * 32, "qsc", 60, 100, 60, now=2000)
    assert store.reserved_inventory("qsc", now=2000) == 60
    with pytest.raises(ValueError, match="open swaps"):
        store.reserve_inventory("cc" * 32, "qsc", 1, 100, 60,
                                now=2000, max_open=1)


def test_cli_expected_rate_from_quote(monkeypatch):
    import qsc_swap.cli as cli
    from qsc_swap.maker import make_quote
    quote = make_quote(1000, 1, 100000, "Qmaker", "0x" + "b" * 40)
    monkeypatch.setattr(cli, "fetch_quote", lambda url: quote)

    class Args:
        expected_rate = None
        quote_url = "http://maker/quote"

    order = {"maker_eth": "0x" + "b" * 40,
             "amount_qsc_shor": 10 * 10 ** 9,
             "amount_eth_wei": 10 ** 16}
    assert cli._expected_rate(Args(), order) == cli.Decimal("0.001")
    order["amount_qsc_shor"] = 200000 * 10 ** 9
    with pytest.raises(SystemExit, match="quote limits"):
        cli._expected_rate(Args(), order)
