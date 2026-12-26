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
    for tok in cfg.eth_tokens.values():
        eth.token_balances[(tok.address.lower(),
                            maker_eth.address.lower())] = 10 ** 12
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
    secret = rec.secret_hex
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    assert qsc.locks[maker_rec.qsc_lock_tx]["beneficiary"] == taker.qsc_key.address
    # M7: no top-up before the claim window opens.
    assert qsc.topups == []
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    maker.maker_settle_a(maker_rec)  # poll pays the delayed top-up
    assert qsc.topups and qsc.topups[0][0] == taker.qsc_key.address
    taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                          maker_rec.qsc_lock_record_b64)
    assert qsc.locks[maker_rec.qsc_lock_tx]["status"] == "claimed"
    settled = maker.maker_settle_a(maker_rec)
    assert settled.status == "complete"
    assert eth.get_swap(rec.hash_eth_hex).status == "claimed"
    # M1: terminal records keep the hash, not the secret.
    assert settled.secret_hex == "" and rec.secret_hex == ""
    assert settled.hash_eth_hex == rec.hash_eth_hex
    assert secret not in str(settled.events)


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
    assert settled.secret_hex == ""  # wiped on terminal settle (M1)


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


def test_taker_claim_uses_onchain_record_not_supplied_blob(tmp_path):
    # C2: the supplied record_b64 is only a hint. A tampered blob cannot
    # change the terms: the claim uses the record built from the on-chain
    # create tx, so the taker still claims the full locked amount.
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
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    out = taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx, bad_b64)
    assert out.status == "complete"
    assert qsc.locks[maker_rec.qsc_lock_tx]["status"] == "claimed"
    stored = qsc_pb2.TimelockRecord()
    stored.ParseFromString(base64.b64decode(out.qsc_lock_record_b64))
    assert int(stored.amount) == qsc_shor


def _fabricated_b64(sender, beneficiary, amount, secret_hash_hex,
                    unlock=20, refund=200):
    record = qsc_pb2.TimelockRecord(
        timelock=b"\x09" * 32, sender=sender, beneficiary=beneficiary,
        escrow=b"\x07" * 64, amount=int(amount), unlock_height=unlock,
        refund_height=refund, secret_hash=bytes.fromhex(secret_hash_hex))
    return base64.b64encode(
        record.SerializeToString(deterministic=True)).decode("ascii")


def test_maker_lock_eth_rejects_fabricated_qsc_record(tmp_path):
    # C2 direction B: a fabricated full-amount blob pointing at an unknown
    # or dust on-chain tx must not make the maker lock stablecoins.
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(),
                               maker.eth_key.address)
    # Unknown tx id + fabricated blob with the agreed terms.
    with pytest.raises(SwapError):
        maker.maker_lock_eth(
            rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
            rec.amount_eth_wei, rec.amount_qsc_shor, "ab" * 32,
            rec.qsc_lock_record_b64)
    assert eth.get_swap(rec.hash_eth_hex).status == "none"
    # Real tx id, but the on-chain lock is dust; blob still claims full.
    qsc.locks[rec.qsc_lock_tx]["amount"] = 1
    with pytest.raises(SwapError):
        maker.maker_lock_eth(
            rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
            rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_lock_tx,
            rec.qsc_lock_record_b64)
    assert eth.get_swap(rec.hash_eth_hex).status == "none"
    assert not maker.store.list()


def test_taker_claim_rejects_fake_maker_qsc_lock(tmp_path):
    # C2 direction A: a fake maker record must not make the taker reveal
    # the secret in a claim tx.
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    fake_b64 = _fabricated_b64(maker.qsc_key.address, taker.qsc_key.address,
                               qsc_shor, rec.hash_qsc_hex,
                               rec.qsc_unlock_height, rec.qsc_refund_height)
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    with pytest.raises(SwapError):
        taker.taker_claim_qsc(rec, "cd" * 32, fake_b64)
    assert rec.qsc_claim_tx is None
    assert not qsc.locks
    with pytest.raises(SwapError):
        taker.taker_prepare_qsc_claim(
            rec, "cd" * 32, fake_b64, b"pk".hex(), "ml_dsa_44")
    assert rec.qsc_claim_tx is None


def test_taker_mark_qsc_lock_rejects_unconfirmed_or_unknown_tx(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(),
                               maker.eth_key.address)
    qsc.locks[rec.qsc_lock_tx]["confirmations"] = 0
    with pytest.raises(SwapError):
        taker.taker_mark_qsc_lock(rec, rec.qsc_lock_tx,
                                  rec.qsc_lock_record_b64)


def test_maker_keeps_record_when_qsc_lock_reply_is_lost(tmp_path):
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
    assert saved.qsc_lock_unconfirmed is True
    assert "unconfirmed" in saved.events[-1]["text"]

    # C3: a retry while the submission is unconfirmed and no lock is found
    # on chain must not submit a second lock.
    calls = []
    qsc.create_lock = lambda *a, **k: calls.append(a)
    with pytest.raises(SwapError):
        maker.maker_lock_qsc(**order)
    assert calls == []
    assert maker.store.load(rec.id).qsc_lock_tx is None

    # The lock did land on chain: the retry recovers it, still one lock.
    qsc.find_locks = True
    qsc.create_lock = real_create
    lock_id, _b64 = qsc.create_lock(
        maker.qsc_key, taker.qsc_key.address, qsc_shor,
        order["unlock_height"], order["refund_height"],
        bytes.fromhex(rec.hash_qsc_hex))
    out = maker.maker_lock_qsc(**order)
    assert out.qsc_lock_tx == lock_id
    assert out.qsc_lock_unconfirmed is False
    assert list(qsc.locks) == [lock_id]


def test_maker_lock_qsc_clear_rejection_allows_retry(tmp_path):
    from qsc_swap.qsc_side import QscRejectedError
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    order = _order(rec)
    real_create = qsc.create_lock

    def rejected(*args, **kwargs):
        raise QscRejectedError("QSC node rejected tx: VALIDATION_FAILED",
                               "VALIDATION_FAILED")

    qsc.create_lock = rejected
    with pytest.raises(QscRejectedError):
        maker.maker_lock_qsc(**order)
    assert not maker.store.list()
    qsc.create_lock = real_create
    out = maker.maker_lock_qsc(**order)
    assert out.qsc_lock_tx
    assert list(qsc.locks) == [out.qsc_lock_tx]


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
    qsc.height_value = maker_rec.qsc_unlock_height
    maker.maker_settle_a(maker_rec)
    assert maker_rec.gas_topup_tx is None
    assert "gas top-up pending" in maker_rec.events[-1]["text"]


def test_maker_lock_qsc_skips_topup_when_taker_has_claim_fee(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    qsc.balances[taker.qsc_key.address] = qsc.claim_fee
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    qsc.height_value = maker_rec.qsc_unlock_height
    maker.maker_settle_a(maker_rec)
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
    assert qsc.topups == []  # delayed until unlock (M7)
    qsc.height_value = maker_rec.qsc_unlock_height
    maker.maker_settle_a(maker_rec)
    assert maker_rec.gas_topup_tx
    assert qsc.topups[-1] == (taker.qsc_key.address, 600)


def _maker_eth_args(rec):
    return (rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
            rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_lock_tx,
            rec.qsc_lock_record_b64)


def test_maker_lock_qsc_double_accept_locks_once(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    qsc.balances[taker.qsc_key.address] = 0
    first = maker.maker_lock_qsc(**_order(rec))
    second = maker.maker_lock_qsc(**_order(rec))
    assert second.qsc_lock_tx == first.qsc_lock_tx
    assert list(qsc.locks) == [first.qsc_lock_tx]
    qsc.height_value = first.qsc_unlock_height
    maker.maker_settle_a(first)
    maker.maker_settle_a(first)
    assert len(qsc.topups) == 1


def test_maker_lock_eth_double_accept_locks_once(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(),
                               maker.eth_key.address)
    first = maker.maker_lock_eth(*_maker_eth_args(rec))
    second = maker.maker_lock_eth(*_maker_eth_args(rec))
    assert second.eth_lock_tx == first.eth_lock_tx
    assert list(eth.swaps) == [rec.hash_eth_hex]


def test_maker_lock_eth_recovers_after_lost_reply(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(),
                               maker.eth_key.address)
    real_lock = eth.lock_native

    def lost(*args, **kwargs):
        real_lock(*args, **kwargs)
        raise TimeoutError("reply lost")

    eth.lock_native = lost
    with pytest.raises(TimeoutError):
        maker.maker_lock_eth(*_maker_eth_args(rec))
    eth.lock_native = real_lock
    out = maker.maker_lock_eth(*_maker_eth_args(rec))
    assert out.eth_lock_tx == eth.swaps[rec.hash_eth_hex]["lock_tx"]
    assert list(eth.swaps) == [rec.hash_eth_hex]


def test_maker_lock_qsc_recovers_lock_after_store_loss(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    first = maker.maker_lock_qsc(**_order(rec))
    maker.store.delete(rec.id)
    qsc.find_locks = True
    out = maker.maker_lock_qsc(**_order(rec))
    assert out.qsc_lock_tx == first.qsc_lock_tx
    assert list(qsc.locks) == [first.qsc_lock_tx]


def test_maker_lock_eth_recovers_lock_after_store_loss(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(),
                               maker.eth_key.address)
    first = maker.maker_lock_eth(*_maker_eth_args(rec))
    maker.store.delete(rec.id)
    out = maker.maker_lock_eth(*_maker_eth_args(rec))
    assert out.eth_lock_tx == first.eth_lock_tx
    assert list(eth.swaps) == [rec.hash_eth_hex]


def test_maker_reaccept_with_different_terms_is_rejected(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    maker.maker_lock_qsc(**_order(rec))
    order = _order(rec)
    order["amount_qsc_shor"] = qsc_shor * 2
    with pytest.raises(SwapError):
        maker.maker_lock_qsc(**order)
    assert len(qsc.locks) == 1


def test_maker_accept_does_not_overwrite_initiator_record(tmp_path):
    # Shared store: the responder record (secret_hex="") must not destroy
    # the initiator's secret for the same hashlock.
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    maker.store = taker.store
    with pytest.raises(SwapError):
        maker.maker_lock_qsc(**_order(rec))
    assert taker.store.load(rec.id).secret_hex == rec.secret_hex
    assert not qsc.locks


def test_maker_lock_qsc_concurrent_double_accept_locks_once(tmp_path):
    import threading
    import time as time_module
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    real_create = qsc.create_lock

    def slow_create(*args, **kwargs):
        time_module.sleep(0.2)
        return real_create(*args, **kwargs)

    qsc.create_lock = slow_create
    results, errors = [], []

    def accept():
        try:
            results.append(maker.maker_lock_qsc(**_order(rec)))
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=accept) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(qsc.locks) == 1
    assert results[0].qsc_lock_tx == results[1].qsc_lock_tx


def test_maker_lock_eth_concurrent_double_accept_locks_once(tmp_path):
    import threading
    import time as time_module
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(),
                               maker.eth_key.address)
    real_lock = eth.lock_native

    def slow_lock(*args, **kwargs):
        time_module.sleep(0.2)
        return real_lock(*args, **kwargs)

    eth.lock_native = slow_lock
    results, errors = [], []

    def accept():
        try:
            results.append(maker.maker_lock_eth(*_maker_eth_args(rec)))
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=accept) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(eth.swaps) == 1
    assert results[0].eth_lock_tx == results[1].eth_lock_tx


# ---- H1: confirmation depth on counterparty locks --------------------

def test_maker_lock_qsc_waits_for_eth_confirmation_depth(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)  # sepolia: 6 conf
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    eth.swaps[rec.hash_eth_hex]["confirmations"] = 2
    with pytest.raises(SwapError, match="confirmations"):
        maker.maker_lock_qsc(**_order(rec))
    assert not qsc.locks  # no counterleg against a reorg-able lock
    eth.swaps[rec.hash_eth_hex]["confirmations"] = 6
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    assert maker_rec.qsc_lock_tx


def test_maker_lock_eth_waits_for_qsc_confirmation_depth(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)  # sepolia: 3 conf
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(), maker.eth_key.address)
    qsc.locks[rec.qsc_lock_tx]["confirmations"] = 1
    with pytest.raises(SwapError, match="confirmations"):
        maker.maker_lock_eth(*_maker_eth_args(rec))
    assert eth.get_swap(rec.hash_eth_hex).status == "none"
    qsc.locks[rec.qsc_lock_tx]["confirmations"] = 3
    maker_rec = maker.maker_lock_eth(*_maker_eth_args(rec))
    assert maker_rec.eth_lock_tx


def test_taker_claim_eth_waits_for_maker_lock_depth(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(), maker.eth_key.address)
    maker.maker_lock_eth(*_maker_eth_args(rec))
    eth.swaps[rec.hash_eth_hex]["confirmations"] = 1
    with pytest.raises(SwapError, match="confirmations"):
        taker.taker_claim_eth(rec)  # must not reveal secret yet
    assert eth.get_swap(rec.hash_eth_hex).status == "open"
    eth.swaps[rec.hash_eth_hex]["confirmations"] = 6
    taker.taker_claim_eth(rec)
    assert eth.get_swap(rec.hash_eth_hex).status == "claimed"


def test_taker_claim_qsc_waits_for_maker_lock_depth(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    qsc.locks[maker_rec.qsc_lock_tx]["confirmations"] = 1
    with pytest.raises(SwapError, match="confirmations"):
        taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                              maker_rec.qsc_lock_record_b64)
    assert qsc.locks[maker_rec.qsc_lock_tx]["status"] == "open"
    qsc.locks[maker_rec.qsc_lock_tx]["confirmations"] = 3
    taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                          maker_rec.qsc_lock_record_b64)
    assert qsc.locks[maker_rec.qsc_lock_tx]["status"] == "claimed"


# ---- H3: deadline safety margins on secret-revealing claims ----------

def test_taker_claim_eth_refused_too_close_to_eth_timeout(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(qsc_shor, eth_wei,
                               maker.qsc_key.address.hex(), maker.eth_key.address)
    maker_rec = maker.maker_lock_eth(*_maker_eth_args(rec))
    clock.now = maker_rec.eth_timeout - 60  # inside the 600s margin
    with pytest.raises(SwapError, match="too close"):
        taker.taker_claim_eth(rec)
    with pytest.raises(SwapError, match="too close"):
        taker.taker_prepare_eth_claim(rec)
    assert eth.get_swap(rec.hash_eth_hex).status == "open"  # secret safe
    # An operator-configured smaller margin re-allows the claim.
    taker.cfg.eth_claim_margin_seconds = 30
    taker.taker_claim_eth(rec)
    assert eth.get_swap(rec.hash_eth_hex).status == "claimed"


def test_taker_claim_qsc_refused_too_close_to_refund_height(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    qsc.height_value = maker_rec.qsc_refund_height - 3  # margin is 7 blocks
    with pytest.raises(SwapError, match="too close"):
        taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                              maker_rec.qsc_lock_record_b64)
    assert qsc.locks[maker_rec.qsc_lock_tx]["status"] == "open"


def test_taker_claim_qsc_refused_too_close_to_eth_deadline(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    qsc.height_value = max(qsc.height_value, rec.qsc_unlock_height)
    clock.now = rec.eth_timeout - 60  # maker could not settle ETH in time
    with pytest.raises(SwapError, match="too (close|late)"):
        taker.taker_claim_qsc(rec, maker_rec.qsc_lock_tx,
                              maker_rec.qsc_lock_record_b64)
    assert qsc.locks[maker_rec.qsc_lock_tx]["status"] == "open"


def test_taker_claim_rejects_qsc_window_too_late_vs_eth_deadline(tmp_path):
    # A maker window whose refund height is far beyond what the ETH
    # deadline can support if QSC blocks run slow must be rejected
    # before the secret is revealed, even though it only moved forward.
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(eth_wei, qsc_shor,
                               maker.eth_key.address, maker.qsc_key.address.hex())
    lock_id, lock_b64 = qsc.create_lock(
        maker.qsc_key, taker.qsc_key.address, qsc_shor,
        rec.qsc_unlock_height, rec.qsc_refund_height + 500,
        bytes.fromhex(rec.hash_qsc_hex))
    qsc.height_value = rec.qsc_unlock_height
    with pytest.raises(SwapError, match="too late"):
        taker.taker_claim_qsc(rec, lock_id, lock_b64)
    assert qsc.locks[lock_id]["status"] == "open"
    assert rec.qsc_claim_tx is None


def _mainnet_direction_a_after_confirmations(tmp_path, t1_seconds):
    """Mainnet direction A with the maker's 32-ETH-confirmation wait."""
    from dataclasses import replace
    from decimal import Decimal

    cfg = replace(load_config("mainnet"), t1_seconds=t1_seconds)
    clock = Clock()
    qsc = FakeQsc(clock=clock)
    eth = FakeEth(clock)
    taker_qsc, maker_qsc = FakeQscKey(1), FakeQscKey(2)
    taker_eth = FakeEthKey("0x" + "a" * 40)
    maker_eth = FakeEthKey("0x" + "b" * 40)
    for tok in cfg.eth_tokens.values():
        eth.token_balances[(tok.address.lower(),
                            maker_eth.address.lower())] = 10 ** 12
        eth.token_balances[(tok.address.lower(),
                            taker_eth.address.lower())] = 10 ** 12
    taker = SwapEngine(qsc, eth, SwapStore(tmp_path / "taker"), cfg,
                       qsc_key=taker_qsc, eth_key=taker_eth, clock=clock)
    maker = SwapEngine(qsc, eth, SwapStore(tmp_path / "maker"), cfg,
                       qsc_key=maker_qsc, eth_key=maker_eth, clock=clock)
    usdc = cfg.eth_tokens["USDC"].address
    rec = taker.taker_lock_eth(105_000_000, 1_000_000_000_000,
                               maker_eth.address, maker_qsc.address.hex(),
                               eth_token=usdc)
    # The maker only locks QSC once the taker's ETH lock has 32
    # confirmations: 31 more 12 s blocks after the block that holds it.
    eth.swaps[rec.hash_eth_hex]["confirmations"] = cfg.eth_confirmations
    clock.now += 32 * 12
    qsc.height_value += (32 * 12) // cfg.qsc_block_interval
    order = _order(rec)
    order["expected_rate"] = Decimal("0.105")
    return maker.maker_lock_qsc(**order)


def test_mainnet_direction_a_accepts_after_eth_confirmations(tmp_path):
    # Shipped mainnet T1 fits the 32-confirmation wait plus the slow-block
    # QSC window: the maker locks QSC after the ETH lock is final.
    maker_rec = _mainnet_direction_a_after_confirmations(tmp_path, 9000)
    assert maker_rec.status != "failed"


def test_mainnet_old_t1_refused_after_eth_confirmations(tmp_path):
    # 7200 s T1 left less room than 32 ETH confirmations need: the maker
    # refused every order ("ETH lock expires too soon"). Pin that reason.
    with pytest.raises(SwapError, match="expires too soon"):
        _mainnet_direction_a_after_confirmations(tmp_path, 7200)
