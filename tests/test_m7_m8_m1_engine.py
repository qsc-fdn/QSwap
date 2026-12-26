"""M7 griefing, M8 Garden timeout drift, M1 secret-at-rest (engine)."""
import json

import pytest
from eth_account import Account

from qsc_swap.config import load_config
from qsc_swap.crypto import eth_hashlock, plan_timeouts_eth_to_qsc
from qsc_swap.eth_side import garden_initiate_data
from qsc_swap.state import (STATE_PASSPHRASE_ENV, StatePassphraseError,
                            SwapRecord, SwapStore)
from qsc_swap.swap import SwapEngine, SwapError

from fakes import FakeEthKey, FakeQscKey
from test_eth_side import GHTLC, GOWNER, GREDEEMER, GTOKEN, FakeGardenRpc
from test_swap import _amounts, _order, _setup


def _record(**overrides):
    fields = dict(
        id="ab" * 32, direction="eth_to_qsc", role="initiator",
        secret_hex="cd" * 32, hash_eth_hex="ab" * 32,
        hash_qsc_hex="ab" * 32, amount_eth_wei=100,
        amount_qsc_shor=200, taker_eth="0x" + "a" * 40,
        maker_eth="0x" + "b" * 40, taker_qsc="01" * 64,
        maker_qsc="02" * 64, qsc_unlock_height=10,
        qsc_refund_height=20, eth_timeout=123)
    fields.update(overrides)
    return SwapRecord(**fields)


# ---- M7: per-user open limits ----------------------------------------

def test_per_user_open_cap_blocks_second_accept(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    maker.cfg.max_open_swaps_per_user = 1
    eth_wei, qsc_shor = _amounts()
    rec1 = taker.taker_lock_eth(
        eth_wei, qsc_shor, maker.eth_key.address,
        maker.qsc_key.address.hex())
    maker.maker_lock_qsc(**_order(rec1))
    rec2 = taker.taker_lock_eth(
        eth_wei, qsc_shor, maker.eth_key.address,
        maker.qsc_key.address.hex())
    with pytest.raises(SwapError, match="per-user cap"):
        maker.maker_lock_qsc(**_order(rec2))
    assert len(qsc.locks) == 1
    # A different taker identity is not blocked by the first taker.
    other = SwapEngine(qsc, eth, SwapStore(tmp_path / "other"),
                       maker.cfg, qsc_key=FakeQscKey(9),
                       eth_key=FakeEthKey("0x" + "c" * 40), clock=clock)
    rec3 = other.taker_lock_eth(
        eth_wei, qsc_shor, maker.eth_key.address,
        maker.qsc_key.address.hex())
    maker.maker_lock_qsc(**_order(rec3))
    assert len(qsc.locks) == 2


def test_per_user_cap_counts_either_address(tmp_path):
    store = SwapStore(tmp_path / "maker")
    store.save(_record(role="responder", secret_hex="",
                       qsc_lock_tx="11" * 32))
    # Same QSC address, rotated ETH address: still counts.
    assert store.open_swaps_for_owner("0x" + "d" * 40, "01" * 64) == 1
    assert store.open_swaps_for_owner("0x" + "a" * 40, "09" * 64) == 1
    assert store.open_swaps_for_owner("0x" + "d" * 40, "09" * 64) == 0
    with pytest.raises(ValueError, match="per-user cap"):
        store.reserve_inventory(
            "ef" * 32, "qsc", 1, 10 ** 18, 60, now=1000,
            owner_eth="0x" + "d" * 40, owner_qsc="01" * 64,
            max_per_owner=1)


# ---- M7: timelock caps + accept expiry + auto-accept ------------------

def test_excessive_timelocks_rejected(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    cfg = maker.cfg
    with pytest.raises(ValueError, match="exceeds the cap"):
        plan_timeouts_eth_to_qsc(clock(), 10, cfg,
                                 t1_seconds=cfg.max_t1_seconds + 2,
                                 t2_seconds=cfg.t2_seconds)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(
        eth_wei, qsc_shor, maker.eth_key.address,
        maker.qsc_key.address.hex())
    # Supplied QSC window far in the future.
    order = _order(rec)
    order["refund_height"] = rec.qsc_refund_height + 100_000
    with pytest.raises(SwapError, match="excessive"):
        maker.maker_lock_qsc(**order)
    # Taker ETH lock with an excessive timeout.
    eth.swaps[rec.hash_eth_hex]["timeout"] = \
        clock() + cfg.max_t1_seconds + 3600
    with pytest.raises(SwapError, match="excessive"):
        maker.maker_lock_qsc(**_order(rec))
    assert not qsc.locks


def test_maker_lock_eth_rejects_excessive_t2(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_qsc(
        qsc_shor, eth_wei, maker.qsc_key.address.hex(),
        maker.eth_key.address)
    with pytest.raises(SwapError, match="exceeds the cap"):
        maker.maker_lock_eth(
            rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth,
            rec.taker_qsc, rec.amount_eth_wei, rec.amount_qsc_shor,
            rec.qsc_lock_tx, rec.qsc_lock_record_b64,
            t2_seconds=maker.cfg.max_t2_seconds + 60)
    assert not eth.swaps


def test_accept_expiry_rejects_stale_lock(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(
        eth_wei, qsc_shor, maker.eth_key.address,
        maker.qsc_key.address.hex())
    maker.cfg.maker_accept_expiry_seconds = 60
    clock.now += 120
    with pytest.raises(SwapError, match="accept expiry"):
        maker.maker_lock_qsc(**_order(rec))
    assert not qsc.locks


def test_auto_accept_default_off_on_mainnet(tmp_path):
    assert load_config("mainnet").auto_accept_enabled is False
    assert load_config("sepolia").auto_accept_enabled is True
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(
        eth_wei, qsc_shor, maker.eth_key.address,
        maker.qsc_key.address.hex())
    maker.cfg.maker_auto_accept = False
    with pytest.raises(SwapError, match="auto-accept is disabled"):
        maker.maker_lock_qsc(**_order(rec), auto_accept=True)
    assert not qsc.locks
    maker.maker_lock_qsc(**_order(rec))  # manual accept still works
    assert len(qsc.locks) == 1


# ---- M7: top-up only when verified/needed -----------------------------

def test_topup_deferred_when_balance_unverifiable(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(
        eth_wei, qsc_shor, maker.eth_key.address,
        maker.qsc_key.address.hex())
    qsc.balances[taker.qsc_key.address] = 0
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    qsc.height_value = maker_rec.qsc_unlock_height
    real_balance = qsc.balance
    qsc.balance = lambda address: (_ for _ in ()).throw(
        RuntimeError("node down"))
    maker.maker_settle_a(maker_rec)
    assert qsc.topups == []
    assert not maker_rec.gas_topup_skipped
    qsc.balance = real_balance
    maker.maker_settle_a(maker_rec)
    assert len(qsc.topups) == 1


def test_topup_not_paid_when_eth_leg_gone_and_capped(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    eth_wei, qsc_shor = _amounts()
    rec = taker.taker_lock_eth(
        eth_wei, qsc_shor, maker.eth_key.address,
        maker.qsc_key.address.hex())
    qsc.balances[taker.qsc_key.address] = 0
    maker_rec = maker.maker_lock_qsc(**_order(rec))
    qsc.height_value = maker_rec.qsc_unlock_height
    eth.swaps[rec.hash_eth_hex]["status"] = "refunded"
    maker.maker_settle_a(maker_rec)
    assert qsc.topups == []
    assert maker_rec.gas_topup_skipped is True
    # Hard cap binds even when the fee estimate is larger.
    maker.cfg.gas_topup_max_shor = 300
    assert maker.qsc_claim_topup_checked(
        taker.qsc_key.address.hex()) == 300


# ---- M8: Garden anchoring / reconstruction / scan ---------------------

def test_garden_lock_request_sign_by_and_caps():
    rpc = FakeGardenRpc()
    h = eth_hashlock(b"\x01" * 32).hex()
    req = rpc.lock_request(h, GREDEEMER, 10_000_000,
                           rpc.block_ts + 7200, token=GTOKEN,
                           owner=GOWNER)
    garden = req["garden"]
    assert garden["prepared_block"] == rpc.block
    assert garden["prepared_timestamp"] == rpc.block_ts
    assert garden["target_timeout_unix"] == rpc.block_ts + 7200
    assert garden["sign_by_unix"] == rpc.block_ts + 900
    entry = rpc.orders[h]
    assert entry["sign_by_unix"] == rpc.block_ts + 900
    assert entry["target_timeout_unix"] == rpc.block_ts + 7200
    with pytest.raises(ValueError, match="already in the past"):
        rpc.lock_request("cd" * 32, GREDEEMER, 1, rpc.block_ts - 1,
                         token=GTOKEN, owner=GOWNER)
    with pytest.raises(ValueError, match="exceeds the cap"):
        rpc.lock_request("ef" * 32, GREDEEMER, 1,
                         rpc.block_ts + 10 * 86_400, token=GTOKEN,
                         owner=GOWNER)


def test_garden_lock_token_anchors_after_approvals():
    rpc = FakeGardenRpc()
    key = Account.from_key(b"\x47" * 32)
    h = eth_hashlock(b"\x02" * 32).hex()
    real_approve = rpc.approve

    def slow_approve(*args, **kwargs):
        rpc.block_ts += 3600  # approval takes an hour of blocks
        rpc.block += 300
        return "0x" + "ab" * 32

    rpc.approve = slow_approve
    rpc.lock_token(key, h, GREDEEMER, GTOKEN, 10_000_000,
                   1900000000 + 7200)
    # Timelock anchored at signing: 3600s left, not the original 7200s.
    assert rpc.orders[h]["timelock_blocks"] == 300
    assert rpc.orders[h]["prepared_timestamp"] == 1900000000 + 3600


def test_garden_registry_reconstruction_from_terms(tmp_path):
    rpc = FakeGardenRpc(tmp_path / "eth_orders.json")
    h = eth_hashlock(b"\x03" * 32).hex()
    rpc.lock_request(h, GREDEEMER, 10_000_000, rpc.block_ts + 7200,
                     token=GTOKEN, owner=GOWNER)
    entry = rpc.export_entry(h)
    record = _record(id=h, hash_eth_hex=h)
    record.set_garden_terms(entry)
    assert record.garden_terms()["order_id"] == entry["order_id"]
    fresh = FakeGardenRpc(tmp_path / "lost" / "eth_orders.json")
    assert fresh.get_swap(h).status == "none"
    fresh.import_entry(h, record.garden_terms())
    fresh.order_tuple = (GOWNER, GREDEEMER, 200, 600, 10_000_000, 0)
    swap = fresh.get_swap(h)
    assert swap.status == "open"
    assert swap.deadline_block == 800
    bad = dict(entry, amount=999)
    with pytest.raises(ValueError, match="do not recompute"):
        fresh.import_entry(h, bad)


def test_garden_find_lock_tx_scans_and_reconstructs():
    rpc = FakeGardenRpc()
    secret = b"\x04" * 32
    h = eth_hashlock(secret).hex()
    data = garden_initiate_data(h, GREDEEMER, 600, 10_000_000)
    rpc.full_block = {"number": hex(rpc.block), "transactions": [{
        "to": GHTLC, "from": GOWNER, "input": data,
        "hash": "0x" + "07" * 32}]}
    rpc.order_tuple = (GOWNER, GREDEEMER, rpc.block, 600, 10_000_000, 0)
    assert rpc.orders == {}
    assert rpc.find_lock_tx(h, scan_blocks=10) == "0x" + "07" * 32
    entry = rpc.orders[h]
    assert entry["initiator"].lower() == GOWNER.lower()
    assert entry["timelock_blocks"] == 600
    assert entry["initiated_block"] == rpc.block
    assert entry["deadline_block"] == rpc.block + 600


def test_engine_restores_garden_entry_from_record(tmp_path):
    taker, maker, qsc, eth, clock, *_ = _setup(tmp_path)
    record = _record()
    record.set_garden_terms({
        "order_id": "11" * 32, "htlc": GHTLC, "token": GTOKEN,
        "initiator": GOWNER, "redeemer": GREDEEMER, "amount": 5,
        "timelock_blocks": 600, "initiated_block": 10,
        "deadline_block": 610})
    imported = {}
    eth.order_terms = lambda h: None
    eth.import_entry = lambda h, entry: imported.update(entry)
    maker._restore_garden_entry(record)
    assert imported["order_id"] == "11" * 32
    assert imported["deadline_block"] == 610


# ---- M1: terminal wipe -------------------------------------------------

def test_terminal_save_wipes_secret_keeps_hash(tmp_path):
    store = SwapStore(tmp_path / "state")
    record = _record(eth_claim_raw="0xdeadbeef")
    store.save(record)
    assert store.load(record.id).secret_hex == "cd" * 32
    record.status = "complete"
    store.save(record)
    loaded = store.load(record.id)
    assert loaded.secret_hex == ""
    assert loaded.eth_claim_raw is None
    assert loaded.hash_eth_hex == "ab" * 32
    assert loaded.secret_wiped_at > 0
    raw = (tmp_path / "state" / f"{record.id}.json").read_text()
    assert "cd" * 32 not in raw and "deadbeef" not in raw
    # A terminal responder record wipes a shared initiator secret too.
    store.save(_record())
    store.save(_record(role="responder", secret_hex="",
                       status="refunded"))
    assert store.load(record.id).secret_hex == ""


def test_old_record_loads_and_unknown_fields_ignored(tmp_path):
    store = SwapStore(tmp_path / "state")
    data = json.loads(json.dumps(_record().__dict__))
    for key in ("garden_order_id", "accept_expires_at",
                "secret_wiped_at", "eth_deadline_block"):
        data.pop(key, None)
    data["future_field"] = {"x": 1}
    path = tmp_path / "state" / ("ab" * 32 + ".json")
    path.write_text(json.dumps(data))
    loaded = store.load("ab" * 32)
    assert loaded.secret_hex == "cd" * 32
    assert loaded.garden_order_id == ""


# ---- M1: at-rest encryption -------------------------------------------

def test_state_encryption_roundtrip_and_migration(tmp_path,
                                                   monkeypatch):
    directory = tmp_path / "state"
    plain = SwapStore(directory)
    plain.save(_record(eth_claim_raw="0xbeef"))
    path = directory / ("ab" * 32 + ".json")
    assert "cd" * 32 in path.read_text()  # pre-passphrase plaintext

    monkeypatch.setenv(STATE_PASSPHRASE_ENV, "correct horse")
    store = SwapStore(directory)
    loaded = store.load("ab" * 32)  # plaintext read compat
    assert loaded.secret_hex == "cd" * 32
    store.save(loaded)  # migrates to encrypted
    raw = path.read_text()
    assert "cd" * 32 not in raw and "beef" not in raw
    assert "enc:v1:" in raw
    assert SwapStore(directory).load("ab" * 32).secret_hex == "cd" * 32
    assert SwapStore(directory).load("ab" * 32).eth_claim_raw == "0xbeef"

    monkeypatch.setenv(STATE_PASSPHRASE_ENV, "wrong")
    with pytest.raises(StatePassphraseError):
        SwapStore(directory).load("ab" * 32)
    monkeypatch.delenv(STATE_PASSPHRASE_ENV)
    with pytest.raises(StatePassphraseError, match="not set"):
        SwapStore(directory).load("ab" * 32)


def test_wrong_passphrase_cannot_reencrypt_plaintext(tmp_path,
                                                     monkeypatch):
    directory = tmp_path / "state"
    monkeypatch.setenv(STATE_PASSPHRASE_ENV, "right")
    store = SwapStore(directory)
    store.save(_record())  # creates the key-check file
    # A plaintext record appears (e.g. restored from backup).
    other = _record(id="ef" * 32, hash_eth_hex="ef" * 32)
    (directory / ("ef" * 32 + ".json")).write_text(
        json.dumps(other.__dict__))
    monkeypatch.setenv(STATE_PASSPHRASE_ENV, "wrong")
    with pytest.raises(StatePassphraseError, match="wrong"):
        SwapStore(directory).load("ef" * 32)
    with pytest.raises(StatePassphraseError, match="wrong"):
        SwapStore(directory).save(other)


def test_empty_passphrase_env_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv(STATE_PASSPHRASE_ENV, "")
    with pytest.raises(StatePassphraseError, match="empty"):
        SwapStore(tmp_path / "state")
