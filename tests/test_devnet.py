"""Devnet integration tests for QSwap.

These tests run against real local chains: a QSC devnet node and an anvil
fork of Sepolia with the deployed HTLCv3 contract and tokens. Start them and
run this file with ``python scripts/run_devnet_tests.py``. Without
``QSC_SWAP_DEVNET_CONFIG`` the whole file is skipped, so the normal pytest
run stays fast and offline.
"""
from __future__ import annotations

import os
import threading
import time

import pytest
from eth_account import Account

from qsc_swap.crypto import eth_hashlock, qsc_secret_hash, qsc_to_shor
from qsc_swap.swap import SwapError
from qsc_swap.webapp import create_app

import devnet_support as dn

pytestmark = pytest.mark.skipif(
    not dn.configured(),
    reason="devnet tests need scripts/run_devnet_tests.py "
           "(set QSC_SWAP_DEVNET_CONFIG)")

USDC_AMOUNT = 105_000_000        # 105 USDC -> 1000 QSC at buy price 0.105
USDT_AMOUNT = 95_000_000         # 1000 QSC -> 95 USDT at sell price 0.095
QSC_AMOUNT = qsc_to_shor("1000")


@pytest.fixture(scope="session")
def dev():
    return dn.setup()


def _webapp(dev, tmp_path, *, require_login=True, auto_accept=True):
    app = create_app(
        dev.cfg, tmp_path / "web-state",
        dev.taker_qsc, dev.taker_eth, dev.maker_qsc, dev.maker_eth,
        qsc=dev.qsc, eth=dev.eth,
        settings={"auto_accept": auto_accept},
        start_worker=False, require_login=require_login,
        session_secret="devnet-test-session-secret")
    app.testing = True
    core = app.extensions["qsc_swap"]
    return app, core, app.test_client()


def _login_qsc(client, key):
    body = {"pk": key.pk.hex(), "address": key.qaddress,
            "scheme": key.scheme}
    res = client.post("/api/login/challenge", json=body)
    assert res.status_code == 200, res.get_json()
    message = res.get_json()["message"]
    body["signature"] = key.sign(message.encode()).hex()
    res = client.post("/api/login", json=body)
    assert res.status_code == 200, res.get_json()
    return res.get_json()["token"]


def _direction_a(dev, taker, maker):
    """Taker locks USDC and maker locks QSC; returns both records."""
    rec = taker.taker_lock_eth(USDC_AMOUNT, QSC_AMOUNT,
                               dev.maker_eth.address,
                               dev.maker_qsc.address.hex(),
                               eth_token=dev.token_by_symbol("USDC").address)
    mrec = maker.maker_lock_qsc(**dn.order_from_record(rec))
    return rec, mrec


# ---- engine flows on real chains ------------------------------------

def test_direction_a_happy_path_on_devnet(dev, tmp_path):
    taker, maker = dev.engines(tmp_path)
    token = dev.token_by_symbol("USDC")
    before = dev.balances(token)

    rec = taker.taker_lock_eth(USDC_AMOUNT, QSC_AMOUNT,
                               dev.maker_eth.address,
                               dev.maker_qsc.address.hex(),
                               eth_token=token.address)
    assert dev.eth.get_swap(rec.hash_eth_hex).status == "open"
    # Exact-amount approval: lockToken consumes it all, allowance back to 0.
    assert dev.eth.token_allowance(
        token.address, dev.taker_eth.address,
        dev.eth.contract) == 0

    mrec = maker.maker_lock_qsc(**dn.order_from_record(rec))
    # The devnet taker already holds QSC and base_fee is small, so the maker
    # must not send a gas top-up transaction.
    assert mrec.gas_topup_skipped is True
    assert mrec.gas_topup_tx is None
    qsc_after_lock = dev.balances(token)
    assert qsc_after_lock["taker_qsc"] == before["taker_qsc"]
    assert qsc_after_lock["maker_qsc"] == before["maker_qsc"] - QSC_AMOUNT
    assert qsc_after_lock["taker_token"] == before["taker_token"] - USDC_AMOUNT

    secret_hex = rec.secret_hex
    dev.wait_qsc_height(mrec.qsc_unlock_height)
    rec = taker.store.load(rec.id)
    taker.taker_claim_qsc(rec, mrec.qsc_lock_tx, mrec.qsc_lock_record_b64)
    assert rec.status == "complete"
    info = dev.qsc.lock_status(mrec.qsc_lock_tx,
                               record_b64=mrec.qsc_lock_record_b64)
    assert info.status == "claimed"
    assert info.secret_hex == secret_hex

    settled = maker.maker_settle_a(mrec)
    assert settled.status == "complete"
    swap = dev.eth.get_swap(rec.hash_eth_hex)
    assert swap.status == "claimed"
    assert swap.preimage.removeprefix("0x") == secret_hex

    after = dev.balances(token)
    assert after["taker_qsc"] - before["taker_qsc"] >= QSC_AMOUNT
    assert before["maker_qsc"] - after["maker_qsc"] >= QSC_AMOUNT
    assert before["taker_token"] - after["taker_token"] == USDC_AMOUNT
    assert after["maker_token"] - before["maker_token"] == USDC_AMOUNT


def test_direction_b_happy_path_on_devnet(dev, tmp_path):
    taker, maker = dev.engines(tmp_path)
    token = dev.token_by_symbol("USDT")
    before = dev.balances(token)

    rec = taker.taker_lock_qsc(QSC_AMOUNT, USDT_AMOUNT,
                               dev.maker_qsc.address.hex(),
                               dev.maker_eth.address,
                               eth_token=token.address)
    mrec = maker.maker_lock_eth(
        rec.hash_eth_hex, rec.hash_qsc_hex, rec.taker_eth, rec.taker_qsc,
        rec.amount_eth_wei, rec.amount_qsc_shor, rec.qsc_lock_tx,
        rec.qsc_lock_record_b64, eth_token=token.address,
        trusted_hash_link=True)
    assert mrec.eth_lock_tx
    assert dev.eth.get_swap(rec.hash_eth_hex).status == "open"

    secret_hex = rec.secret_hex
    taker.taker_claim_eth(rec)
    assert rec.status == "complete"
    swap = dev.eth.get_swap(rec.hash_eth_hex)
    assert swap.status == "claimed"
    assert swap.preimage.removeprefix("0x") == secret_hex

    dev.wait_qsc_height(rec.qsc_unlock_height)
    settled = maker.maker_settle_b(mrec)
    assert settled.status == "complete"
    info = dev.qsc.lock_status(rec.qsc_lock_tx,
                               record_b64=rec.qsc_lock_record_b64)
    assert info.status == "claimed"

    after = dev.balances(token)
    assert before["taker_qsc"] - after["taker_qsc"] >= QSC_AMOUNT
    assert after["maker_qsc"] - before["maker_qsc"] >= QSC_AMOUNT
    assert after["taker_token"] - before["taker_token"] == USDT_AMOUNT
    assert before["maker_token"] - after["maker_token"] == USDT_AMOUNT


def test_exact_approval_each_lock(dev, tmp_path):
    """Each token lock approves exactly its amount; no allowance remains."""
    taker, maker = dev.engines(tmp_path)
    token = dev.token_by_symbol("USDC")
    acct = Account.create()
    dev.eth.rpc("anvil_setBalance", [acct.address, hex(5 * 10 ** 18)])
    dn._fund_token(dev.eth, token.address, "USDC", acct, 500 * 10 ** 6)
    taker.eth_key = acct

    assert dev.eth.token_allowance(token.address, acct.address,
                                   dev.eth.contract) == 0
    n0 = int(dev.eth.rpc("eth_getTransactionCount",
                         [acct.address, "pending"]), 16)
    rec1 = taker.taker_lock_eth(USDC_AMOUNT, QSC_AMOUNT,
                                dev.maker_eth.address,
                                dev.maker_qsc.address.hex(),
                                eth_token=token.address)
    n1 = int(dev.eth.rpc("eth_getTransactionCount",
                         [acct.address, "pending"]), 16)
    # approve(address, exact amount) then lockToken
    assert n1 - n0 == 2
    assert dev.eth.token_allowance(token.address, acct.address,
                                   dev.eth.contract) == 0
    # Finish the first swap so its lock is settled before the second one.
    mrec = maker.maker_lock_qsc(**dn.order_from_record(rec1))
    dev.wait_qsc_height(mrec.qsc_unlock_height)
    rec1 = taker.store.load(rec1.id)
    taker.taker_claim_qsc(rec1, mrec.qsc_lock_tx, mrec.qsc_lock_record_b64)
    maker.maker_settle_a(mrec)

    rec2 = taker.taker_lock_eth(USDC_AMOUNT, QSC_AMOUNT,
                                dev.maker_eth.address,
                                dev.maker_qsc.address.hex(),
                                eth_token=token.address)
    n2 = int(dev.eth.rpc("eth_getTransactionCount",
                         [acct.address, "pending"]), 16)
    # No standing allowance: approve + lock again.
    assert n2 - n1 == 2
    assert dev.eth.token_allowance(token.address, acct.address,
                                   dev.eth.contract) == 0
    mrec2 = maker.maker_lock_qsc(**dn.order_from_record(rec2))
    dev.wait_qsc_height(mrec2.qsc_unlock_height)
    rec2 = taker.store.load(rec2.id)
    taker.taker_claim_qsc(rec2, mrec2.qsc_lock_tx, mrec2.qsc_lock_record_b64)
    assert maker.maker_settle_a(mrec2).status == "complete"


def test_direction_a_refund_paths_on_devnet(dev, tmp_path):
    """Maker QSC refund at the refund block, taker USDC refund at timeout."""
    taker, maker = dev.engines(tmp_path)
    token = dev.token_by_symbol("USDC")
    before = dev.balances(token)

    # A1: maker locks QSC, taker does not claim -> maker refunds QSC.
    rec1, mrec1 = _direction_a(dev, taker, maker)
    # A2: nobody accepts -> taker refunds USDC after the ETH timeout.
    rec2 = taker.taker_lock_eth(USDC_AMOUNT, QSC_AMOUNT,
                                dev.maker_eth.address,
                                dev.maker_qsc.address.hex(),
                                eth_token=token.address)
    locked = dev.balances(token)
    assert locked["taker_token"] == before["taker_token"] - 2 * USDC_AMOUNT
    assert locked["maker_qsc"] == before["maker_qsc"] - QSC_AMOUNT

    dev.wait_qsc_height(mrec1.qsc_refund_height)
    refunded = maker.maker_settle_a(mrec1)
    assert refunded.status == "refunded"
    assert refunded.qsc_refund_tx
    info = dev.qsc.lock_status(mrec1.qsc_lock_tx,
                               record_b64=mrec1.qsc_lock_record_b64)
    assert info.status == "refunded"
    assert dev.balances(token)["maker_qsc"] == before["maker_qsc"]

    dev.wait_eth_deadline(rec1.eth_timeout)
    rec1 = taker.store.load(rec1.id)
    taker.taker_refund_eth(rec1)
    assert rec1.status == "refunded"
    assert rec1.eth_refund_tx
    assert dev.eth.get_swap(rec1.hash_eth_hex).status == "refunded"

    rec2 = taker.store.load(rec2.id)
    dev.wait_eth_deadline(rec2.eth_timeout)
    taker.taker_refund_eth(rec2)
    assert rec2.status == "refunded"
    assert dev.eth.get_swap(rec2.hash_eth_hex).status == "refunded"
    assert dev.balances(token)["taker_token"] == before["taker_token"]


def test_direction_b_refund_paths_on_devnet(dev, tmp_path):
    """Maker USDT refund at timeout; taker QSC refund at the refund block."""
    taker, maker = dev.engines(tmp_path)
    token = dev.token_by_symbol("USDT")
    before = dev.balances(token)

    # B1: maker locks USDT, taker does not claim.
    rec1 = taker.taker_lock_qsc(QSC_AMOUNT, USDT_AMOUNT,
                                dev.maker_qsc.address.hex(),
                                dev.maker_eth.address,
                                eth_token=token.address)
    mrec1 = maker.maker_lock_eth(
        rec1.hash_eth_hex, rec1.hash_qsc_hex, rec1.taker_eth, rec1.taker_qsc,
        rec1.amount_eth_wei, rec1.amount_qsc_shor, rec1.qsc_lock_tx,
        rec1.qsc_lock_record_b64, eth_token=token.address,
        trusted_hash_link=True)
    # B2: nobody locks USDT, so the taker refunds QSC at the refund block.
    rec2 = taker.taker_lock_qsc(QSC_AMOUNT, USDT_AMOUNT,
                                dev.maker_qsc.address.hex(),
                                dev.maker_eth.address,
                                eth_token=token.address)
    locked = dev.balances(token)
    assert locked["taker_qsc"] == before["taker_qsc"] - 2 * QSC_AMOUNT
    assert locked["maker_token"] == before["maker_token"] - USDT_AMOUNT

    dev.wait_eth_deadline(mrec1.eth_timeout)
    refunded = maker.maker_settle_b(mrec1)
    assert refunded.status == "refunded"
    assert refunded.eth_refund_tx
    swap = dev.eth.get_swap(rec1.hash_eth_hex)
    assert swap.status == "refunded"
    assert dev.balances(token)["maker_token"] == before["maker_token"]

    rec1 = taker.store.load(rec1.id)
    rec2 = taker.store.load(rec2.id)
    dev.wait_qsc_height(max(rec1.qsc_refund_height, rec2.qsc_refund_height))
    for rec in (rec1, rec2):
        taker.taker_refund_qsc(rec)
        assert rec.status == "refunded"
        assert rec.qsc_refund_tx
        info = dev.qsc.lock_status(rec.qsc_lock_tx,
                                   record_b64=rec.qsc_lock_record_b64)
        assert info.status == "refunded"
    after = dev.balances(token)
    assert after["taker_qsc"] == before["taker_qsc"]
    assert after["maker_token"] == before["maker_token"]


# ---- limits and negative paths on real chains -----------------------

def test_swap_limits_and_guards_on_devnet(dev, tmp_path):
    taker, maker = dev.engines(tmp_path)
    token = dev.token_by_symbol("USDC")

    # Amount limits come from the real devnet config.
    with pytest.raises(SwapError):
        taker.taker_lock_eth(50_000, QSC_AMOUNT,
                             dev.maker_eth.address,
                             dev.maker_qsc.address.hex(),
                             eth_token=token.address)
    with pytest.raises(SwapError):
        taker.taker_lock_eth(USDC_AMOUNT,
                             int(dev.cfg.min_qsc_shor) - 1,
                             dev.maker_eth.address,
                             dev.maker_qsc.address.hex(),
                             eth_token=token.address)
    assert taker.store.list() == []

    # Direction A: nothing may refund or claim too early.
    rec1, mrec1 = _direction_a(dev, taker, maker)
    with pytest.raises(SwapError, match="refund timeout"):
        taker.taker_refund_eth(rec1)
    early = maker.maker_settle_a(mrec1)
    assert early.qsc_refund_tx is None
    assert dev.qsc.lock_status(
        mrec1.qsc_lock_tx,
        record_b64=mrec1.qsc_lock_record_b64).status == "open"
    # The taker cannot claim before the QSC claim window opens.
    if dev.qsc.height() < mrec1.qsc_unlock_height:
        rec_now = taker.store.load(rec1.id)
        with pytest.raises(SwapError, match="claim window"):
            taker.taker_claim_qsc(rec_now, mrec1.qsc_lock_tx,
                                  mrec1.qsc_lock_record_b64)

    # Direction B: QSC refund is closed before its block, and the maker
    # waits for the timeout while the taker has not claimed.
    rec2 = taker.taker_lock_qsc(QSC_AMOUNT, USDT_AMOUNT,
                                dev.maker_qsc.address.hex(),
                                dev.maker_eth.address,
                                eth_token=dev.token_by_symbol("USDT").address)
    with pytest.raises(SwapError, match="refund height"):
        taker.taker_refund_qsc(rec2)


def test_eth_htlc_contract_rules_on_devnet(dev):
    token = dev.token_by_symbol("USDC")
    acct = Account.create()
    dev.eth.rpc("anvil_setBalance", [acct.address, hex(5 * 10 ** 18)])
    dn._fund_token(dev.eth, token.address, "USDC", acct, 500 * 10 ** 6)
    before = dev.eth.token_balance(token.address, acct.address)
    nonce0 = int(dev.eth.rpc("eth_getTransactionCount",
                             [acct.address, "pending"]), 16)

    # Lock 1: wrong secret and early refund fail, then the right secret
    # claims it. The approval is exactly the lock amount.
    secret1 = os.urandom(32)
    hash1 = eth_hashlock(secret1).hex()
    timeout1 = int(time.time()) + 40
    dev.eth.lock_token(acct, hash1, acct.address, token.address,
                       10_000_000, timeout1)
    nonce1 = int(dev.eth.rpc("eth_getTransactionCount",
                             [acct.address, "pending"]), 16)
    assert nonce1 - nonce0 == 2            # approve + lock
    assert dev.eth.token_allowance(token.address, acct.address,
                                   dev.eth.contract) == 0
    assert dev.eth.token_balance(token.address, acct.address) == \
        before - 10_000_000
    with pytest.raises(Exception):
        dev.eth.claim(acct, hash1, "00" * 32)
    assert dev.eth.get_swap(hash1).status == "open"
    with pytest.raises(Exception):
        dev.eth.refund(acct, hash1)
    assert dev.eth.get_swap(hash1).status == "open"
    dev.eth.claim(acct, hash1, secret1.hex())
    swap = dev.eth.get_swap(hash1)
    assert swap.status == "claimed"
    assert swap.preimage.removeprefix("0x") == secret1.hex()
    with pytest.raises(Exception):
        dev.eth.claim(acct, hash1, secret1.hex())
    with pytest.raises(Exception):
        dev.eth.refund(acct, hash1)
    assert dev.eth.token_balance(token.address, acct.address) == before

    # Lock 2: approves exactly again, then times out. A late
    # claim fails and the sender refunds it.
    secret2 = os.urandom(32)
    hash2 = eth_hashlock(secret2).hex()
    timeout2 = int(time.time()) + 6
    nonce_pre2 = int(dev.eth.rpc("eth_getTransactionCount",
                                 [acct.address, "pending"]), 16)
    dev.eth.lock_token(acct, hash2, acct.address, token.address,
                       5_000_000, timeout2)
    nonce2 = int(dev.eth.rpc("eth_getTransactionCount",
                             [acct.address, "pending"]), 16)
    assert nonce2 - nonce_pre2 == 2        # approve + lock
    dev.wait_eth_deadline(timeout2)
    with pytest.raises(Exception):
        dev.eth.claim(acct, hash2, secret2.hex())
    dev.eth.refund(acct, hash2)
    assert dev.eth.get_swap(hash2).status == "refunded"
    with pytest.raises(Exception):
        dev.eth.refund(acct, hash2)
    with pytest.raises(Exception):
        dev.eth.claim(acct, hash2, secret2.hex())
    assert dev.eth.token_balance(token.address, acct.address) == before


def test_qsc_timelock_lock_claim_refund_on_devnet(dev):
    """QSC lock create, claim at unlock height, refund at refund height."""
    sender, receiver = dev.taker_qsc, dev.maker_qsc
    fork = dev.cfg.qsc_keccak512_height
    height = dev.qsc.height()
    qsc_before = (dev.qsc.balance(sender.address),
                  dev.qsc.balance(receiver.address))

    secret1 = os.urandom(32)
    hash1 = qsc_secret_hash(secret1, height + 1, keccak512_height=fork)
    lock1, rec1 = dev.qsc.create_lock(
        sender, receiver.address, 1 * 10 ** 9,
        height + 4, height + 30, hash1)
    height2 = dev.qsc.height()
    secret2 = os.urandom(32)
    hash2 = qsc_secret_hash(secret2, height2 + 1, keccak512_height=fork)
    lock2, rec2 = dev.qsc.create_lock(
        sender, receiver.address, 2 * 10 ** 9,
        height2 + 4, height2 + 9, hash2)

    info = dev.qsc.lock_status(lock1, record_b64=rec1)
    assert info.status == "open"

    dev.wait_qsc_height(height + 5)
    claim_tx = dev.qsc.claim_lock(receiver, lock1, rec1, secret1)
    assert claim_tx
    info = dev.qsc.lock_status(lock1, record_b64=rec1)
    assert info.status == "claimed"
    assert info.secret_hex == secret1.hex()

    dev.wait_qsc_height(height + 10)
    refund_tx = dev.qsc.refund_lock(sender, lock2, rec2)
    assert refund_tx
    info = dev.qsc.lock_status(lock2, record_b64=rec2)
    assert info.status == "refunded"

    # Lock 1 moved 1 QSC to the receiver; lock 2 returned its 2 QSC.
    assert dev.qsc.balance(receiver.address) - qsc_before[1] == 1 * 10 ** 9
    assert qsc_before[0] - dev.qsc.balance(sender.address) == 1 * 10 ** 9


# ---- web app API on real chains -------------------------------------

def test_api_direction_a_auto_worker(dev, tmp_path):
    _app, core, client = _webapp(dev, tmp_path, require_login=False)
    res = client.post("/api/swaps",
                      json={"direction": "eth_to_qsc", "amount": "105",
                            "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    sid = view["id"]
    assert view["status"] == "open"
    assert view["actions"]["accept"]["available"] is True

    core._worker_cycle()                  # auto-accept and lock QSC
    view = client.get(f"/api/swaps/{sid}").get_json()
    assert view["steps"][0]["state"] == "done"
    assert view["steps"][1]["state"] == "done"

    view = dev.wait_claim_ready(
        lambda: client.get(f"/api/swaps/{sid}").get_json())
    res = client.post(f"/api/swaps/{sid}/claim")
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["status"] == "settling"

    core._worker_cycle()                  # maker claims USDC
    view = client.get(f"/api/swaps/{sid}").get_json()
    assert view["status"] == "complete"
    assert [s["state"] for s in view["steps"]] == ["done"] * 4
    assert view["tx"]["eth_lock"] and view["tx"]["qsc_lock"]
    assert view["tx"]["qsc_claim"] and view["tx"]["eth_claim"]
    assert "secret_hex" not in str(view)


def test_api_direction_b_auto_worker(dev, tmp_path):
    _app, core, client = _webapp(dev, tmp_path, require_login=False)
    res = client.post("/api/swaps",
                      json={"direction": "qsc_to_eth", "amount": "1000",
                            "eth_asset": "USDT"})
    assert res.status_code == 200, res.get_json()
    sid = res.get_json()["id"]
    core._worker_cycle()                  # auto-accept and lock USDT

    view = client.get(f"/api/swaps/{sid}").get_json()
    assert view["steps"][1]["state"] == "done"      # maker locked USDT
    assert view["actions"]["claim"]["available"] is True
    res = client.post(f"/api/swaps/{sid}/claim")
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["status"] == "settling"

    deadline = time.time() + 60
    while time.time() < deadline:
        dev.wait_qsc_height(view["qsc_unlock_height"])
        core._worker_cycle()              # maker claims QSC
        view = client.get(f"/api/swaps/{sid}").get_json()
        if view["status"] == "complete":
            break
        time.sleep(0.5)
    assert view["status"] == "complete"
    assert [s["state"] for s in view["steps"]] == ["done"] * 4


def test_api_refund_after_timeout(dev, tmp_path):
    _app, _core, client = _webapp(dev, tmp_path, require_login=False,
                                  auto_accept=False)
    res = client.post("/api/swaps",
                      json={"direction": "eth_to_qsc", "amount": "105",
                            "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    sid = view["id"]
    res = client.post(f"/api/swaps/{sid}/claim")
    assert res.status_code == 400            # maker has not locked yet

    dev.wait_eth_deadline(view["eth_timeout"])
    res = client.post(f"/api/swaps/{sid}/refund")
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["status"] == "refunded"
    assert view["tx"]["eth_refund"]
    assert any(s["key"] == "refund_t" and s["state"] == "done"
               for s in view["steps"])


def test_api_browser_wallet_direction_a(dev, tmp_path):
    _app, core, client = _webapp(dev, tmp_path, require_login=True)
    _login_qsc(client, dev.browser_qsc)
    token = dev.token_by_symbol("USDC")
    before = dev.balances(token)

    res = client.post("/api/swaps",
                      json={"direction": "eth_to_qsc", "amount": "105",
                            "eth_asset": "USDC",
                            "taker_eth": dev.browser_eth.address})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    sid = view["id"]
    req = view["tx_request"]
    assert req["kind"] == "lock_eth"
    assert req["approvals"]                  # first lock needs an approve
    tx = dev.send_eth_request(dev.browser_eth, req, "lock")
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "lock_eth", "tx": tx})
    assert res.status_code == 200, res.get_json()

    core._worker_cycle()                     # maker locks QSC
    view = dev.wait_claim_ready(
        lambda: client.get(f"/api/swaps/{sid}").get_json())
    res = client.post(f"/api/swaps/{sid}/claim")
    assert res.status_code == 200, res.get_json()
    req = res.get_json()["tx_request"]
    assert req["kind"] == "claim_qsc"
    sig = dev.sign_qsc_request(dev.browser_qsc, req)
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "claim_qsc", "signature": sig})
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["status"] in ("settling", "complete")

    core._worker_cycle()                     # maker claims USDC
    view = client.get(f"/api/swaps/{sid}").get_json()
    assert view["status"] == "complete"
    assert [s["state"] for s in view["steps"]] == ["done"] * 4
    after = dev.balances(token)
    assert after["browser_qsc"] - before["browser_qsc"] >= QSC_AMOUNT
    assert before["browser_token"] - after["browser_token"] == USDC_AMOUNT


def test_api_browser_wallet_direction_b(dev, tmp_path):
    _app, core, client = _webapp(dev, tmp_path, require_login=True)
    _login_qsc(client, dev.browser_qsc)
    token = dev.token_by_symbol("USDT")
    before = dev.balances(token)

    res = client.post("/api/swaps",
                      json={"direction": "qsc_to_eth", "amount": "1000",
                            "eth_asset": "USDT",
                            "taker_eth": dev.browser_eth.address})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    sid = view["id"]
    req = view["tx_request"]
    assert req["kind"] == "lock_qsc"
    sig = dev.sign_qsc_request(dev.browser_qsc, req)
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "lock_qsc", "signature": sig})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["steps"][0]["state"] == "done"

    core._worker_cycle()                     # maker locks USDT
    res = client.get(f"/api/swaps/{sid}")
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["actions"]["claim"]["available"] is True
    res = client.post(f"/api/swaps/{sid}/claim")
    assert res.status_code == 200, res.get_json()
    req = res.get_json()["tx_request"]
    assert req["kind"] == "claim_eth"
    tx = dev.send_eth_request(dev.browser_eth, req, "claim")
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "claim_eth", "tx": tx})
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["status"] in ("settling", "complete")

    dev.wait_qsc_height(view["qsc_unlock_height"])
    core._worker_cycle()                     # maker claims QSC
    view = client.get(f"/api/swaps/{sid}").get_json()
    assert view["status"] == "complete"
    assert [s["state"] for s in view["steps"]] == ["done"] * 4
    after = dev.balances(token)
    assert after["browser_token"] - before["browser_token"] == USDT_AMOUNT
    assert before["browser_qsc"] - after["browser_qsc"] >= QSC_AMOUNT


def test_api_worker_recovers_lost_qsc_lock_record(dev, tmp_path):
    _app, core, client = _webapp(dev, tmp_path, require_login=False)
    res = client.post("/api/swaps",
                      json={"direction": "eth_to_qsc", "amount": "105",
                            "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()
    sid = res.get_json()["id"]
    core._worker_cycle()
    record = core.maker.store.load(sid)
    lock_tx = record.qsc_lock_tx
    assert lock_tx and record.qsc_lock_record_b64
    record.qsc_lock_tx = None
    record.qsc_lock_record_b64 = None
    core.maker.store.save(record)

    core._worker_cycle()                     # recovery runs before settle
    reloaded = core.maker.store.load(sid)
    assert reloaded.qsc_lock_tx == lock_tx
    assert reloaded.qsc_lock_record_b64


def _set_eth_balance(dev, address, wei):
    dev.eth.rpc("anvil_setBalance", [address, hex(int(wei))])


def test_api_refuses_swap_when_maker_eth_is_low(dev, tmp_path):
    """A maker without ETH for the network fee blocks the order."""
    _app, core, client = _webapp(dev, tmp_path, require_login=False,
                                  auto_accept=False)
    usdt = dev.token_by_symbol("USDT")
    before_tok = dev.eth.token_balance(usdt.address, dev.maker_eth.address)
    before_qsc = (dev.qsc.balance(dev.taker_qsc.address),
                  dev.qsc.balance(dev.maker_qsc.address))
    maker_eth_before = dev.eth.balance(dev.maker_eth.address)
    _set_eth_balance(dev, dev.maker_eth.address, 1)

    # Direction B: the maker must lock USDT and pay ETH gas later.
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDT"})
    assert res.status_code == 400, res.get_json()
    assert ("the maker ETH balance is too low for the network fee"
            in res.get_json()["error"])
    # Direction A: the maker must claim USDT with ETH gas.
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDT"})
    assert res.status_code == 400, res.get_json()
    assert ("the maker ETH balance is too low for the network fee"
            in res.get_json()["error"])

    # No swap was stored and no funds moved.
    assert client.get("/api/swaps").get_json() == []
    assert dev.eth.token_balance(usdt.address,
                                 dev.maker_eth.address) == before_tok
    assert (dev.qsc.balance(dev.taker_qsc.address),
            dev.qsc.balance(dev.maker_qsc.address)) == before_qsc

    # With enough ETH the same order is accepted.
    _set_eth_balance(dev, dev.maker_eth.address, maker_eth_before)
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDT"})
    assert res.status_code == 200, res.get_json()


def test_api_refuses_swap_when_taker_eth_is_low(dev, tmp_path):
    """A browser taker without ETH for lock and refund is refused."""
    _app, core, client = _webapp(dev, tmp_path, require_login=True)
    _login_qsc(client, dev.browser_qsc)
    usdc = dev.token_by_symbol("USDC")
    before_tok = dev.eth.token_balance(usdc.address, dev.browser_eth.address)
    eth_before = dev.eth.balance(dev.browser_eth.address)
    lock_fee = dev.eth.lock_fee_upper_bound(
        usdc.address, dev.browser_eth.address, USDC_AMOUNT)
    settle_fee = dev.eth.settlement_fee_upper_bound()
    assert settle_fee > 0

    _set_eth_balance(dev, dev.browser_eth.address, 1)
    for body in (
            {"direction": "eth_to_qsc", "amount": "105",
             "eth_asset": "USDC", "taker_eth": dev.browser_eth.address},
            {"direction": "qsc_to_eth", "amount": "1000",
             "eth_asset": "USDT", "taker_eth": dev.browser_eth.address}):
        res = client.post("/api/swaps", json=body)
        assert res.status_code == 400, res.get_json()
        assert ("your ETH balance is too low for the network fee"
                in res.get_json()["error"])
    assert client.get("/api/swaps").get_json() == []
    assert dev.eth.token_balance(usdc.address,
                                 dev.browser_eth.address) == before_tok

    # Enough for the lock gas but not for a possible refund is refused too.
    _set_eth_balance(dev, dev.browser_eth.address, lock_fee)
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": dev.browser_eth.address})
    assert res.status_code == 400, res.get_json()
    assert ("your ETH balance is too low for the network fee"
            in res.get_json()["error"])

    _set_eth_balance(dev, dev.browser_eth.address, lock_fee + settle_fee)
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": dev.browser_eth.address})
    assert res.status_code == 200, res.get_json()
    _set_eth_balance(dev, dev.browser_eth.address, eth_before)


def test_api_refuses_swap_when_taker_token_is_low(dev, tmp_path):
    """A taker without the token amount is refused before any lock."""
    _app, core, client = _webapp(dev, tmp_path, require_login=True)
    _login_qsc(client, dev.browser_qsc)
    token = dev.token_by_symbol("USDC")
    acct = Account.create()
    _set_eth_balance(dev, acct.address, 5 * 10 ** 18)
    body = {"direction": "eth_to_qsc", "amount": "105",
            "eth_asset": "USDC", "taker_eth": acct.address}
    res = client.post("/api/swaps", json=body)
    assert res.status_code == 400, res.get_json()
    assert "your USDC balance is too low for this swap" in res.get_json()["error"]
    assert client.get("/api/swaps").get_json() == []

    dn._fund_token(dev.eth, token.address, "USDC", acct, 500 * 10 ** 6)
    res = client.post("/api/swaps", json=body)
    assert res.status_code == 200, res.get_json()
    req = res.get_json()["tx_request"]
    assert req["kind"] == "lock_eth"
    assert dev.eth.token_balance(token.address, acct.address) == 500 * 10 ** 6


def test_api_accept_refused_when_maker_eth_drops_on_devnet(dev, tmp_path):
    """If the maker ETH balance drops after the order, accept is refused."""
    _app, core, client = _webapp(dev, tmp_path, require_login=False)
    usdt = dev.token_by_symbol("USDT")
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDT"})
    assert res.status_code == 200, res.get_json()
    sid = res.get_json()["id"]
    maker_before = dev.eth.balance(dev.maker_eth.address)
    tok_before = dev.eth.token_balance(usdt.address, dev.maker_eth.address)

    _set_eth_balance(dev, dev.maker_eth.address, 1)
    res = client.post(f"/api/swaps/{sid}/accept")
    assert res.status_code == 400, res.get_json()
    assert ("the maker ETH balance is too low for the network fee"
            in res.get_json()["error"])
    # The auto worker also refuses to lock the maker USDT.
    core._worker_cycle()
    assert client.get(f"/api/swaps/{sid}").get_json()["status"] == "open"
    assert core._load(core.maker.store, sid) is None
    assert dev.eth.token_balance(usdt.address,
                                 dev.maker_eth.address) == tok_before

    # With enough ETH, accept works and the maker locks USDT.
    _set_eth_balance(dev, dev.maker_eth.address, maker_before)
    res = client.post(f"/api/swaps/{sid}/accept")
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["status"] == "in_progress"
    assert view["steps"][1]["state"] == "done"
    assert dev.eth.token_balance(usdt.address, dev.maker_eth.address) == \
        tok_before - USDT_AMOUNT

    # Finish the swap so no funds stay locked.
    res = client.post(f"/api/swaps/{sid}/claim")
    assert res.status_code == 200, res.get_json()
    dev.wait_qsc_height(view["qsc_unlock_height"])
    core._worker_cycle()
    assert client.get(f"/api/swaps/{sid}").get_json()["status"] == "complete"


def test_api_refuses_swap_when_server_taker_eth_is_low(dev, tmp_path):
    """The server taker wallet also needs ETH for the fees."""
    _app, core, client = _webapp(dev, tmp_path, require_login=False)
    taker_before = dev.eth.balance(dev.taker_eth.address)
    _set_eth_balance(dev, dev.taker_eth.address, 1)
    for body in (
            {"direction": "eth_to_qsc", "amount": "105",
             "eth_asset": "USDC"},
            {"direction": "qsc_to_eth", "amount": "1000",
             "eth_asset": "USDT"}):
        res = client.post("/api/swaps", json=body)
        assert res.status_code == 400, res.get_json()
        assert ("your ETH balance is too low for the network fee"
                in res.get_json()["error"])
    assert client.get("/api/swaps").get_json() == []

    _set_eth_balance(dev, dev.taker_eth.address, taker_before)
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDT"})
    assert res.status_code == 200, res.get_json()


def test_api_slow_claim_does_not_block_other_requests(dev, tmp_path):
    """A slow chain call in one swap must not lock the whole app."""
    _app, core, client = _webapp(dev, tmp_path, require_login=False,
                                  auto_accept=False)
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDT"})
    assert res.status_code == 200, res.get_json()
    sid = res.get_json()["id"]
    res = client.post(f"/api/swaps/{sid}/accept")
    assert res.status_code == 200, res.get_json()

    entered = threading.Event()
    gate = threading.Event()
    real_claim = dev.eth.claim

    def slow_claim(*args, **kwargs):
        entered.set()
        gate.wait(30)
        return real_claim(*args, **kwargs)

    dev.eth.claim = slow_claim
    result = {}
    old_result = {}
    # Emulate the old global lock before the claim starts. The claim then
    # holds core.lock, so the old app blocked every write request.
    saved_swap_lock = core._swap_lock
    saved_create_lock = core._create_lock
    core._swap_lock = lambda _sid: core.lock
    core._create_lock = core.lock
    # A claim on an unknown swap takes the swap lock before it checks.
    probe_id = "0" * 32
    old_thread = threading.Thread(
        target=lambda: old_result.__setitem__("status", _app.test_client(
            ).post(f"/api/swaps/{probe_id}/claim").status_code))
    thread = None
    try:
        def run_claim():
            c = _app.test_client()
            r = c.post(f"/api/swaps/{sid}/claim")
            result["status"] = r.status_code

        thread = threading.Thread(target=run_claim)
        thread.start()
        assert entered.wait(10)
        old_thread.start()
        old_thread.join(3.0)
        assert old_thread.is_alive(), "old lock did not block"
        # With the fixed per-swap locks, the same request is served quickly.
        core._swap_lock = saved_swap_lock
        core._create_lock = saved_create_lock
        started = time.time()
        other = _app.test_client()
        res = other.post(f"/api/swaps/{probe_id}/claim")
        elapsed = time.time() - started
        assert res.status_code == 404, res.get_json()
        assert "not found" in res.get_json()["error"]
        assert elapsed < 8.0, elapsed
    finally:
        core._swap_lock = saved_swap_lock
        core._create_lock = saved_create_lock
        gate.set()
        dev.eth.claim = real_claim
    thread.join(60)
    old_thread.join(60)
    assert old_result.get("status") == 404, old_result
    assert result.get("status") == 200, result
    view = client.get(f"/api/swaps/{sid}").get_json()
    dev.wait_qsc_height(view["qsc_unlock_height"])
    core._worker_cycle()                     # maker claims the QSC
    assert client.get(f"/api/swaps/{sid}").get_json()["status"] == "complete"


def test_api_submitted_wait_limit_on_devnet(dev, tmp_path):
    """Only two pending tx waits run at once; a third gets 429."""
    _app, core, client = _webapp(dev, tmp_path, require_login=True)
    token = _login_qsc(client, dev.browser_qsc)
    auth = {"X-QSwap-Session": token}
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": dev.browser_eth.address})
    assert res.status_code == 200, res.get_json()
    sid = res.get_json()["id"]
    entered = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    waiting = []
    real_wait = dev.eth.wait_receipt

    def slow_wait(txhash_hex, timeout=0.0, poll=0.0, confirmations=None):
        with lock:
            waiting.append(txhash_hex)
            if len(waiting) >= 2:
                entered.set()
        release.wait(30)
        raise TimeoutError("not mined")

    dev.eth.wait_receipt = slow_wait
    statuses = []
    threads = []
    try:
        def post_tx(tx):
            c = _app.test_client()
            r = c.post(f"/api/swaps/{sid}/submitted",
                       json={"kind": "lock_eth", "tx": tx}, headers=auth)
            with lock:
                statuses.append(r.status_code)

        for ch in ("11", "22"):
            t = threading.Thread(target=post_tx, args=("0x" + ch * 32,))
            t.start()
            threads.append(t)
        assert entered.wait(10)
        third = _app.test_client().post(
            f"/api/swaps/{sid}/submitted",
            json={"kind": "lock_eth", "tx": "0x" + "11" * 32},
            headers=auth)
        assert third.status_code == 429, third.get_json()
        assert "too many" in third.get_json()["error"]
    finally:
        release.set()
        dev.eth.wait_receipt = real_wait
    for t in threads:
        t.join(60)
    assert sorted(statuses) == [409, 409], statuses


def test_api_login_limits_and_session_expiry_on_devnet(dev, tmp_path):
    _app, core, client = _webapp(dev, tmp_path, require_login=True)
    body = {"pk": dev.browser_qsc.pk.hex(),
            "address": dev.browser_qsc.qaddress,
            "scheme": dev.browser_qsc.scheme}
    headers = {"X-Real-IP": "198.51.100.5"}
    for _ in range(60):
        res = client.post("/api/login/challenge", json=body, headers=headers)
        assert res.status_code == 200, res.get_json()
    res = client.post("/api/login/challenge", json=body, headers=headers)
    assert res.status_code == 429, res.get_json()
    res = client.post("/api/login/challenge", json=body,
                      headers={"X-Real-IP": "198.51.100.6"})
    assert res.status_code == 200, res.get_json()

    core.challenges.clear()
    core.MAX_CHALLENGES = 2
    ip2 = {"X-Real-IP": "198.51.100.7"}
    for _ in range(2):
        assert client.post("/api/login/challenge", json=body,
                           headers=ip2).status_code == 200
    res = client.post("/api/login/challenge", json=body, headers=ip2)
    assert res.status_code == 429, res.get_json()
    core.challenges.clear()
    core.MAX_CHALLENGES = 1000

    _login_qsc(client, dev.browser_qsc)
    assert client.get("/api/status").status_code == 200
    core.SESSION_TTL = -1
    assert client.get("/api/status").status_code == 401
    core.SESSION_TTL = 12 * 3600


def test_api_status_hides_maker_wallet_on_devnet(dev, tmp_path):
    _app, _core, client = _webapp(dev, tmp_path, require_login=True)
    _login_qsc(client, dev.browser_qsc)
    body = client.get("/api/status").get_json()
    assert "taker" in body["wallets"]
    assert "maker" not in body["wallets"]
    maker_client = _app.test_client()
    _login_qsc(maker_client, dev.maker_qsc)
    body = maker_client.get("/api/status").get_json()
    assert "maker" in body["wallets"]


def test_api_claim_tx_must_match_on_devnet(dev, tmp_path):
    _app, core, client = _webapp(dev, tmp_path, require_login=True)
    _login_qsc(client, dev.browser_qsc)
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDT",
        "taker_eth": dev.browser_eth.address})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    sid = view["id"]
    sig = dev.sign_qsc_request(dev.browser_qsc, view["tx_request"])
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "lock_qsc", "signature": sig})
    assert res.status_code == 200, res.get_json()
    core._worker_cycle()                     # maker locks USDT
    res = client.post(f"/api/swaps/{sid}/claim")
    assert res.status_code == 200, res.get_json()
    req = res.get_json()["tx_request"]
    assert req["kind"] == "claim_eth"

    # A confirmed tx that is not the claim of this swap is refused.
    unrelated = dev.eth._send(dev.browser_eth, b"", to=dev.browser_eth.address,
                              purpose="test")
    dev.eth.wait_receipt(unrelated, timeout=60.0, confirmations=1)
    claim_tx = dev.send_eth_request(dev.browser_eth, req, "claim")
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "claim_eth", "tx": unrelated})
    assert res.status_code == 400, res.get_json()
    assert "does not match this swap" in res.get_json()["error"]
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "claim_eth", "tx": claim_tx})
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["status"] == "settling"
    view = client.get(f"/api/swaps/{sid}").get_json()
    dev.wait_qsc_height(view["qsc_unlock_height"])
    core._worker_cycle()                     # maker claims QSC
    assert client.get(f"/api/swaps/{sid}").get_json()["status"] == "complete"


def test_api_browser_secret_stays_out_of_server(dev, tmp_path):
    """The browser taker makes the secret; the server gets only hashes."""
    _app, core, client = _webapp(dev, tmp_path, require_login=True)
    _login_qsc(client, dev.browser_qsc)
    secret = os.urandom(32)
    h_eth = eth_hashlock(secret).hex()
    h_qsc = qsc_secret_hash(secret, dev.qsc.height(),
                            dev.cfg.qsc_keccak512_height).hex()
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDT",
        "taker_eth": dev.browser_eth.address,
        "hash_eth": h_eth, "hash_qsc": h_qsc})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    sid = view["id"]
    assert sid == h_eth
    rec = core._load(core.taker.store, sid)
    assert rec.secret_hex == ""
    sig = dev.sign_qsc_request(dev.browser_qsc, view["tx_request"])
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "lock_qsc", "signature": sig})
    assert res.status_code == 200, res.get_json()
    core._worker_cycle()                     # maker locks USDT
    res = client.post(f"/api/swaps/{sid}/claim", json={})
    assert res.status_code == 400, res.get_json()
    assert "secret" in res.get_json()["error"]
    res = client.post(f"/api/swaps/{sid}/claim", json={"secret": "22" * 32})
    assert res.status_code == 400, res.get_json()
    res = client.post(f"/api/swaps/{sid}/claim",
                      json={"secret": secret.hex()})
    assert res.status_code == 200, res.get_json()
    req = res.get_json()["tx_request"]
    assert req["kind"] == "claim_eth"
    tx = dev.send_eth_request(dev.browser_eth, req, "claim")
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "claim_eth", "tx": tx})
    assert res.status_code == 200, res.get_json()
    view = client.get(f"/api/swaps/{sid}").get_json()
    dev.wait_qsc_height(view["qsc_unlock_height"])
    core._worker_cycle()                     # maker claims QSC
    assert client.get(f"/api/swaps/{sid}").get_json()["status"] == "complete"


def test_api_validation_and_ownership(dev, tmp_path):
    _app, _core, client = _webapp(dev, tmp_path, require_login=True)
    token = _login_qsc(client, dev.browser_qsc)

    res = client.post("/api/swaps",
                      json={"direction": "qsc_to_eth", "amount": "999",
                            "eth_asset": "USDT",
                            "taker_eth": dev.browser_eth.address})
    assert res.status_code == 400
    assert "minimum swap is 1000 QSC" in res.get_json()["error"]
    res = client.post("/api/swaps",
                      json={"direction": "eth_to_qsc", "amount": "105",
                            "eth_asset": "NOPE",
                            "taker_eth": dev.browser_eth.address})
    assert res.status_code == 400
    res = client.post("/api/swaps",
                      json={"direction": "qsc_to_eth", "amount": "1000",
                            "eth_asset": "USDT",
                            "taker_eth": dev.browser_eth.address})
    assert res.status_code == 200, res.get_json()
    sid = res.get_json()["id"]

    # The owner can read the swap with the session header token.
    res = client.get(f"/api/swaps/{sid}",
                     headers={"X-QSwap-Session": token})
    assert res.status_code == 200
    # Another QSC wallet on the same server must not see or touch it.
    other = _app.test_client()
    _login_qsc(other, dev.taker_qsc)
    res = other.get(f"/api/swaps/{sid}")
    assert res.status_code == 404
    res = other.post(f"/api/swaps/{sid}/claim")
    assert res.status_code == 403


def test_api_browser_post_fork_keccak512_swap_on_devnet(dev, tmp_path):
    """Browser-secret swap on a devnet at/after the Keccak-512 fork.

    A fresh devnet from ``run_devnet_tests.py`` starts at height 0, so
    the other devnet tests only see the SHA-256 rule and this one skips.
    Point the env at a devnet past ``qsc_keccak512_height`` (for example
    a long-running one) to run it: the browser hash rule is Keccak-512
    (128 hex) and an old 32-byte hash_qsc must be refused.
    """
    fork = int(dev.cfg.qsc_keccak512_height)
    height = dev.qsc.height()
    if height < fork:
        pytest.skip(f"devnet height {height} is before the Keccak-512 "
                    f"fork {fork}")
    _app, core, client = _webapp(dev, tmp_path, require_login=True)
    _login_qsc(client, dev.browser_qsc)
    token = dev.token_by_symbol("USDT")
    before = dev.balances(token)
    secret = os.urandom(32)
    h_eth = eth_hashlock(secret).hex()
    h_qsc = qsc_secret_hash(secret, height, fork).hex()
    h_qsc_old = qsc_secret_hash(secret, height, height + 1).hex()
    assert len(h_qsc) == 128 and len(h_qsc_old) == 64

    # The pre-fork SHA-256 QSC hash is refused at this height.
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDT",
        "taker_eth": dev.browser_eth.address,
        "hash_eth": h_eth, "hash_qsc": h_qsc_old})
    assert res.status_code == 400, res.get_json()
    assert "invalid swap secret hash" in res.get_json()["error"]

    # The Keccak-512 browser flow completes both legs.
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDT",
        "taker_eth": dev.browser_eth.address,
        "hash_eth": h_eth, "hash_qsc": h_qsc})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    sid = view["id"]
    rec = core._load(core.taker.store, sid)
    assert rec.secret_hex == ""
    sig = dev.sign_qsc_request(dev.browser_qsc, view["tx_request"])
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "lock_qsc", "signature": sig})
    assert res.status_code == 200, res.get_json()
    core._worker_cycle()                     # maker locks USDT
    res = client.post(f"/api/swaps/{sid}/claim",
                      json={"secret": secret.hex()})
    assert res.status_code == 200, res.get_json()
    req = res.get_json()["tx_request"]
    assert req["kind"] == "claim_eth"
    tx = dev.send_eth_request(dev.browser_eth, req, "claim")
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "claim_eth", "tx": tx})
    assert res.status_code == 200, res.get_json()
    view = client.get(f"/api/swaps/{sid}").get_json()
    dev.wait_qsc_height(view["qsc_unlock_height"])
    core._worker_cycle()                     # maker claims QSC
    view = client.get(f"/api/swaps/{sid}").get_json()
    assert view["status"] == "complete"
    after = dev.balances(token)
    assert after["browser_token"] - before["browser_token"] == USDT_AMOUNT
    assert before["browser_qsc"] - after["browser_qsc"] >= QSC_AMOUNT
