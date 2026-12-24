import math
from decimal import Decimal

import pytest

from qsc.core import timelock

from qsc_swap.config import load_config
from qsc_swap.crypto import (
    eth_hashlock, eth_to_wei, blocks_for_seconds, generate_secret,
    keccak512_bytes, plan_timeouts_eth_to_qsc, plan_timeouts_qsc_to_eth,
    qsc_secret_hash, qsc_to_shor, sha256_bytes, shor_to_qsc, wei_to_eth)


def test_secret_and_hashes():
    s = generate_secret()
    assert len(s) == 32
    assert eth_hashlock(s) == sha256_bytes(s)
    assert len(qsc_secret_hash(s, height=None)) == 64
    assert qsc_secret_hash(s, height=None) == keccak512_bytes(s)
    assert qsc_secret_hash(s, height=3200, keccak512_height=3200) == keccak512_bytes(s)
    assert qsc_secret_hash(s, height=10, keccak512_height=3200) == sha256_bytes(s)


def test_hashes_match_qsc_node_timelock():
    s = b"test secret"
    assert qsc_secret_hash(s, height=3300, keccak512_height=3200) == \
        timelock.secret_hash(s, height=3300)
    assert qsc_secret_hash(s, height=100, keccak512_height=3200) == \
        timelock.secret_hash(s, height=100)


def test_amount_roundtrips():
    assert qsc_to_shor("1.5") == 1_500_000_000
    assert shor_to_qsc(1_500_000_000) == Decimal("1.5")
    assert eth_to_wei("0.25") == 250_000_000_000_000_000
    assert wei_to_eth(250_000_000_000_000_000) == Decimal("0.25")
    with pytest.raises(ValueError):
        qsc_to_shor("0.0000000001")


def test_timeout_plans_keep_asymmetry():
    cfg = load_config("sepolia")
    plan_a = plan_timeouts_eth_to_qsc(1000, 100, cfg)
    assert plan_a.qsc_unlock_height > 100
    assert plan_a.qsc_refund_height > plan_a.qsc_unlock_height
    assert plan_a.eth_timeout == 1000 + cfg.t1_seconds
    plan_b = plan_timeouts_qsc_to_eth(1000, 100, cfg)
    assert plan_b.eth_timeout == 1000 + cfg.t2_seconds
    assert plan_b.qsc_refund_height == 100 + math.ceil(
        cfg.t1_seconds / cfg.qsc_block_interval) + cfg.qsc_confirm_margin_blocks \
        + math.ceil(60 / cfg.qsc_block_interval)
    with pytest.raises(ValueError):
        plan_timeouts_eth_to_qsc(0, 0, cfg, t1_seconds=100, t2_seconds=100)
