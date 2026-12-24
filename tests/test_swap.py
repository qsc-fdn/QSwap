import copy

import pytest

import base64

from qsc.generated import qsc_pb2

from qsc_swap.config import load_config
from qsc_swap.crypto import eth_to_wei, qsc_to_shor
from qsc_swap.state import SwapStore
from qsc_swap.swap import SwapEngine, SwapError

from fakes import Clock, FakeEth, FakeEthKey, FakeQsc, FakeQscKey


def _setup(tmp_path):
    cfg = load_config("sepolia")
    clock = Clock()
    qsc = FakeQsc(clock=clock)
    eth = FakeEth(clock)
    taker_qsc = FakeQscKey(1)
    maker_qsc = FakeQscKey(2)
    taker_eth = FakeEthKey("0x" + "a" * 40)
    maker_eth = FakeEthKey("0x" + "b" * 40)
    taker = SwapEngine(qsc, eth, SwapStore(tmp_path / "taker"), cfg,
                       qsc_key=taker_qsc, eth_key=taker_eth, clock=clock)
    maker = SwapEngine(qsc, eth, SwapStore(tmp_path / "maker"), cfg,
                       qsc_key=maker_qsc, eth_key=maker_eth, clock=clock)
    return taker, maker, qsc, eth, clock, taker_qsc, maker_qsc, taker_eth, maker_eth


def _amounts():
    return eth_to_wei("0.01"), qsc_to_shor("10")


def _order(record):
    # Tests act as the web app: the two hashes come from one secret.
    return dict(
        hash_eth_hex=record.hash_eth_hex, hash_qsc_hex=record.hash_qsc_hex,
        taker_eth=record.taker_eth, taker_qsc=record.taker_qsc,
        amount_eth_wei=record.amount_eth_wei,
        amount_qsc_shor=record.amount_qsc_shor,
        unlock_height=record.qsc_unlock_height,
        refund_height=record.qsc_refund_height,
        trusted_hash_link=True, eth_lock_tx=record.eth_lock_tx)


def test_direction_a_happy_path(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    assert eth.get_swap(rec.hash_eth_hex).status == "open"
    qsc.balances[taker.qsc_key.address] = 0
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    assert qsc.locks[maker_rec.qsc_lock_tx]["beneficiary"] == taker.qsc_key.address
    assert qsc.topups and qsc.topups[0][0] == taker.qsc_key.address
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                          maker_rec.qsc_lock_record_b64)
    assert qsc.locks[maker_rec.qsc_lock_tx]["status"] == "claimed"
    settled = maker.maker_settle_a(maker_rec)
    assert settled.status == "complete"
    assert eth.get_swap(rec.hash_eth_hex).status == "claimed"
    assert settled.secret_hex == rec.secret_hex


def test_direction_a_accept_after_planned_unlock_moves_window(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    # The taker locked ETH late; the QSC chain is past the planned height.
    qsc.height_value = rec.qsc_unlock_height + 20
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    assert maker_rec.qsc_unlock_height > qsc.height_value
    assert maker_rec.qsc_refund_height > maker_rec.qsc_unlock_height
    assert maker_rec.qsc_refund_height >= qsc.height_value + 60
    rec.qsc_unlock_height = maker_rec.qsc_unlock_height
    rec.qsc_refund_height = maker_rec.qsc_refund_height
    qsc.height_value = maker_rec.qsc_unlock_height
    taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                          maker_rec.qsc_lock_record_b64)
    settled = maker.maker_settle_a(maker_rec)
    assert settled.status == "complete"
    assert eth.get_swap(rec.hash_eth_hex).status == "claimed"


def test_taker_claim_accepts_moved_window_and_syncs_record(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    qsc.height_value = rec.qsc_unlock_height + 20
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    # The taker record still holds the old plan (lost-reply recovery path).
    old_unlock, old_refund = rec.qsc_unlock_height, rec.qsc_refund_height
    assert maker_rec.qsc_unlock_height > old_unlock
    assert maker_rec.qsc_refund_height > old_refund
    qsc.height_value = maker_rec.qsc_unlock_height
    taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                          maker_rec.qsc_lock_record_b64)
    assert rec.qsc_unlock_height == maker_rec.qsc_unlock_height
    assert rec.qsc_refund_height == maker_rec.qsc_refund_height
    assert qsc.locks[maker_rec.qsc_lock_tx]["status"] == "claimed"


def test_maker_refuses_qsc_lock_when_eth_lock_expires_too_soon(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    # The order waited until only 1 QSC block remains before the ETH timeout.
    clock.now = rec.eth_timeout - 60
    with pytest.raises(SwapError):
        maker.maker_lock_qsc(**_order(rec))
    assert not qsc.locks
    assert not maker.store.list()


def test_taker_claim_rejects_too_short_moved_window(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    # A dishonest maker narrows the claim window to one block.
    rec.qsc_unlock_height = maker_rec.qsc_refund_height - 1
    rec.qsc_refund_height = maker_rec.qsc_refund_height
    qsc.height_value = rec.qsc_unlock_height
    with pytest.raises(SwapError):
        taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                              maker_rec.qsc_lock_record_b64)


def test_taker_claim_rejects_window_moved_back(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    rec.qsc_refund_height = maker_rec.qsc_refund_height + 10
    qsc.height_value = max(qsc.height_value, maker_rec.qsc_unlock_height)
    with pytest.raises(SwapError):
        taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                              maker_rec.qsc_lock_record_b64)


def test_direction_a_happy_path_after_qsc_hash_fork(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    qsc.height_value = 3300
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    assert len(bytes.fromhex(rec.hash_qsc_hex)) == 64
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    assert len(bytes.fromhex(maker_rec.qsc_lock_tx)) == 64
    assert bytes.fromhex(maker_rec.hash_qsc_hex) == \
        qsc.locks[maker_rec.qsc_lock_tx]["secret_hash"]
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                          maker_rec.qsc_lock_record_b64)
    settled = maker.maker_settle_a(maker_rec)
    assert settled.status == "complete"
    assert eth.get_swap(rec.hash_eth_hex).status == "claimed"


def test_direction_a_taker_refunds_eth(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    with pytest.raises(SwapError):
        taker.taker_refund_eth(rec)
    clock.now = rec.eth_timeout + 1
    out = taker.taker_refund_eth(rec)
    assert out.status == "refunded"
    assert eth.get_swap(rec.hash_eth_hex).status == "refunded"


def test_direction_a_maker_refunds_qsc(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    qsc.height_value = maker_rec.qsc_refund_height
    settled = maker.maker_settle_a(maker_rec)
    assert settled.status == "refunded"
    assert qsc.locks[maker_rec.qsc_lock_tx]["status"] == "refunded"


def test_direction_b_happy_path(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(), maker.eth_key.address)
    maker_rec = maker.maker_lock_eth(
        rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
        rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_lock_tx,
        rec.qsc_lock_record_b64)
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    taker.taker_claim_eth(rec)
    assert eth.get_swap(rec.hash_eth_hex).status == "claimed"
    settled = maker.maker_settle_b(maker_rec)
    assert settled.status == "complete"
    assert qsc.locks[rec.qsc_lock_tx]["status"] == "claimed"
    assert settled.secret_hex == rec.secret_hex


def test_direction_b_maker_refunds_eth(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(), maker.eth_key.address)
    maker_rec = maker.maker_lock_eth(
        rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
        rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_lock_tx,
        rec.qsc_lock_record_b64)
    clock.now = maker_rec.eth_timeout + 1
    settled = maker.maker_settle_b(maker_rec)
    assert settled.status == "refunded"
    assert eth.get_swap(rec.hash_eth_hex).status == "refunded"


def test_direction_b_taker_refunds_qsc(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(), maker.eth_key.address)
    with pytest.raises(SwapError):
        taker.taker_refund_qsc(rec)
    qsc.height_value = rec.qsc_refund_height
    out = taker.taker_refund_qsc(rec)
    assert out.status == "refunded"
    assert qsc.locks[rec.qsc_lock_tx]["status"] == "refunded"


def test_direction_b_settle_waits_for_qsc_unlock_height(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(), maker.eth_key.address)
    maker_rec = maker.maker_lock_eth(
        rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
        rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_lock_tx,
        rec.qsc_lock_record_b64)
    taker.taker_claim_eth(rec)
    out = maker.maker_settle_b(maker_rec)
    assert out.status == "created"
    assert qsc.locks[rec.qsc_lock_tx]["status"] == "open"
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    out = maker.maker_settle_b(maker_rec)
    assert out.status == "complete"
    assert qsc.locks[rec.qsc_lock_tx]["status"] == "claimed"


def test_taker_claim_qsc_rejects_before_unlock(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    with pytest.raises(SwapError):
        taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                              maker_rec.qsc_lock_record_b64)


def test_direction_a_usdc_swap(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    cfg = load_config("sepolia")
    token = cfg.eth_tokens["USDC"].address
    usdc = 25_000_000
    qsc_shor = qsc_to_shor("10")
    rec = taker.taker_lock_eth(
        usdc, qsc_shor, maker.eth_key.address,
        maker.qsc_key.address.hex(), eth_token=token)
    assert rec.eth_asset == "USDC" and rec.eth_decimals == 6
    swap = eth.get_swap(rec.hash_eth_hex)
    assert swap.token == token and swap.amount == usdc
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    assert maker_rec.eth_asset == "USDC" and maker_rec.eth_token == token
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                          maker_rec.qsc_lock_record_b64)
    settled = maker.maker_settle_a(maker_rec)
    assert settled.status == "complete"
    assert eth.get_swap(rec.hash_eth_hex).status == "claimed"


def test_direction_b_usdt_swap(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    cfg = load_config("sepolia")
    token = cfg.eth_tokens["USDT"].address
    usdt = 5_000_000
    qsc_shor = qsc_to_shor("10")
    rec = taker.taker_lock_qsc(
        qsc_shor, usdt, maker.qsc_key.address.hex(),
        maker.eth_key.address, eth_token=token)
    assert rec.eth_asset == "USDT" and rec.eth_decimals == 6
    maker_rec = maker.maker_lock_eth(
        rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
        rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_lock_tx,
        rec.qsc_lock_record_b64, eth_token=rec.eth_token)
    swap = eth.get_swap(rec.hash_eth_hex)
    assert swap.token == token and swap.amount == usdt
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    taker.taker_claim_eth(rec)
    settled = maker.maker_settle_b(maker_rec)
    assert settled.status == "complete"
    assert settled.eth_asset == "USDT"


def test_usdc_minimum_amount_is_enforced(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    token = load_config("sepolia").eth_tokens["USDC"].address
    with pytest.raises(SwapError):
        taker.taker_lock_eth(50_000, qsc_to_shor("10"),
                             maker.eth_key.address,
                             maker.qsc_key.address.hex(), eth_token=token)
    # 0.1 USDC is the minimum and is accepted.
    rec = taker.taker_lock_eth(100_000, qsc_to_shor("10"),
                               maker.eth_key.address,
                               maker.qsc_key.address.hex(), eth_token=token)
    assert rec.amount_eth_wei == 100_000


def test_mark_eth_lock_rejects_wrong_token(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    token = load_config("sepolia").eth_tokens["USDC"].address
    rec, req = taker.taker_prepare_eth_lock(
        10_000_000, qsc_to_shor("10"), maker.eth_key.address,
        maker.qsc_key.address.hex(), "0x" + "c" * 40, eth_token=token)
    assert req["token"] == token and req["approvals"]
    tx = eth.lock_native(FakeEthKey("0x" + "c" * 40), rec.hash_eth_hex,
                         rec.maker_eth, rec.amount_eth_wei, rec.eth_timeout)
    with pytest.raises(SwapError):
        taker.taker_mark_eth_lock(rec, tx)


def test_taker_rejects_tampered_qsc_lock(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    record = qsc_pb2.TimelockRecord()
    record.ParseFromString(base64.b64decode(maker_rec.qsc_lock_record_b64))
    record.amount = int(record.amount) // 2
    bad_b64 = base64.b64encode(
        record.SerializeToString(deterministic=True)).decode("ascii")
    with pytest.raises(SwapError):
        taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx, bad_b64)


def test_maker_keeps_record_when_qsc_lock_reply_is_lost(tmp_path):
    from qsc_swap.qsc_side import QscRejectedError
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    order = _order(rec)

    def lost(*args, **kwargs):
        raise TimeoutError("reply lost")

    real_create = qsc.create_lock
    qsc.create_lock = lost
    with pytest.raises(TimeoutError):
        maker.maker_lock_qsc(**order)
    saved = maker.store.load(rec.id)
    assert saved.qsc_lock_tx is None
    assert "unconfirmed" in saved.events[-1]["text"]

    def rejected(*args, **kwargs):
        raise QscRejectedError("QSC node rejected tx: VALIDATION_FAILED",
                               "VALIDATION_FAILED")

    qsc.create_lock = rejected
    with pytest.raises(QscRejectedError):
        maker.maker_lock_qsc(**order)
    with pytest.raises(Exception):
        maker.store.load(rec.id)
    qsc.create_lock = real_create


def test_taker_qsc_lock_keeps_unconfirmed_record(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()

    def lost(*args, **kwargs):
        raise TimeoutError("reply lost")

    qsc.create_lock = lost
    with pytest.raises(TimeoutError):
        taker.taker_lock_qsc(qsc_shor, eth_wei,
                             maker.qsc_key.address.hex(),
                             maker.eth_key.address)
    saved = taker.store.list()[0]
    assert saved.status != "failed"
    assert saved.qsc_lock_unconfirmed is True
    assert saved.qsc_lock_tx is None


def test_maker_lock_qsc_keeps_record_when_gas_topup_fails(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())

    def boom(*args, **kwargs):
        raise TimeoutError("top-up timeout")

    qsc.balances[taker.qsc_key.address] = 0
    qsc.transfer = boom
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    assert maker_rec.qsc_lock_tx
    assert maker_rec.gas_topup_tx is None
    assert "gas top-up pending" in maker_rec.events[-1]["text"]


def test_maker_lock_qsc_skips_topup_when_taker_has_claim_fee(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    qsc.balances[taker.qsc_key.address] = qsc.claim_fee
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    assert maker_rec.gas_topup_tx is None
    assert maker_rec.gas_topup_skipped is True
    assert qsc.topups == []


def test_maker_lock_qsc_tops_up_only_the_claim_fee_shortfall(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    qsc.balances[taker.qsc_key.address] = 400
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    assert maker_rec.gas_topup_tx
    assert qsc.topups[-1] == (taker.qsc_key.address, 600)
