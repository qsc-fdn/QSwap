import base64
import json

from qsc.core import pos
from qsc.core.txs.Transaction import Transaction
from qsc.crypto.slhdsa import KeyPair, verify
from qsc.generated import qsc_pb2

from qsc_swap.crypto import qsc_secret_hash
from qsc_swap.qsc_side import (QscChain, QscRejectedError, decode_lock_record,
                               sign_tx)
from qsc_swap.qsc_side import generate_qsc_key


class FakeStub:
    def __init__(self, height=1000, base_fee=0):
        self.height = height
        self.base_fee = base_fee
        self.sent = []
        self.nonce = 0
        self.txs = {}

    def GetNodeState(self, req, timeout=None):
        return qsc_pb2.GetNodeStateResp(info=qsc_pb2.NodeInfo(
            block_height=self.height, base_fee=self.base_fee,
            network_id="QSC Mainnet"))

    def GetAddressState(self, req, timeout=None):
        return qsc_pb2.GetAddressStateResp(state=qsc_pb2.AddressState(
            address=req.address, nonce=self.nonce, balance=10 ** 15))

    def GetBlockByNumber(self, req, timeout=None):
        if req.block_number == 0:
            return qsc_pb2.GetBlockByNumberResp(block=qsc_pb2.Block(
                header=qsc_pb2.BlockHeader(
                    hash_header_prev=b"QSC Mainnet", hash_header=b"\x01" * 64)))
        return qsc_pb2.GetBlockByNumberResp(block=qsc_pb2.Block())

    def PushTransaction(self, req, timeout=None):
        self.sent.append(req.transaction_signed)
        tx = Transaction.from_pbdata(req.transaction_signed)
        self.txs[bytes(tx.txhash).hex()] = req.transaction_signed
        self.nonce += 1
        return qsc_pb2.PushTransactionResp(
            error_code=qsc_pb2.PushTransactionResp.SUBMITTED,
            tx_hash=bytes(tx.txhash))

    def GetTransaction(self, req, timeout=None):
        pb_tx = self.txs.get(bytes(req.tx_hash).hex())
        if pb_tx is None:
            return qsc_pb2.GetTransactionResp(confirmations=0,
                                              block_number=0)
        resp = qsc_pb2.GetTransactionResp(confirmations=1,
                                          block_number=self.height)
        resp.tx.CopyFrom(pb_tx)
        return resp


def _chain(height=1000):
    qsc = QscChain("127.0.0.1:1", keccak512_height=3200)
    qsc._stub = FakeStub(height)
    qsc._chain_id = b"QSC Mainnet" + b"\x01" * 64
    return qsc


def test_sign_tx_verifies_and_binds_chain_id():
    key = generate_qsc_key("ml_dsa_44")
    qsc = _chain()
    lock_id, rec = qsc.create_lock(
        key, key.address, 1000, 1005, 1050,
        qsc_secret_hash(b"s" * 32, 1000, keccak512_height=3200))
    assert len(lock_id) == 64
    tx = Transaction.from_pbdata(qsc._stub.sent[0])
    assert tx.type == "create_timelock"
    assert tx.version == 1
    assert tx.nonce == 1
    assert verify(tx.PK, tx.get_signable_hash(qsc.chain_id()), tx.signature)
    record = decode_lock_record(rec)
    assert bytes(record.timelock).hex() == lock_id
    assert bytes(record.sender) == key.address
    assert bytes(record.beneficiary) == key.address
    assert int(record.amount) == 1000
    assert int(record.unlock_height) == 1005
    assert int(record.refund_height) == 1050


def test_post_fork_lock_claim_refund_use_keccak512():
    fork = pos.KECCAK512_ACTIVATION_HEIGHT
    sender = generate_qsc_key("ml_dsa_44")
    other = generate_qsc_key("ml_dsa_44")
    qsc = _chain(fork + 100)
    secret = b"s" * 32
    hash_qsc = qsc_secret_hash(secret, qsc.height(), keccak512_height=fork)
    assert len(hash_qsc) == 64

    lock_id, rec = qsc.create_lock(
        sender, other.address, 1000,
        qsc.height() + 10, qsc.height() + 100, hash_qsc)
    create = Transaction.from_pbdata(qsc._stub.sent[0])
    assert create.type == "create_timelock"
    assert create.version == 2
    assert len(create.txhash) == 64
    assert verify(create.PK, create.get_signable_hash(qsc.chain_id()),
                  create.signature)
    assert len(lock_id) == 128
    record = decode_lock_record(rec)
    assert bytes(record.timelock).hex() == lock_id
    assert bytes(record.sender) == sender.address
    assert bytes(record.beneficiary) == other.address
    assert bytes(record.secret_hash) == hash_qsc
    assert bytes(record.escrow) == create.escrow
    assert len(bytes(record.escrow)) == 64

    claim_tx = qsc.claim_lock(other, lock_id, rec, secret)
    refund_tx = qsc.refund_lock(sender, lock_id, rec)
    assert len(claim_tx) == len(refund_tx) == 128
    claim = Transaction.from_pbdata(qsc._stub.sent[1])
    assert claim.type == "claim_timelock"
    assert claim.version == 2
    assert verify(claim.PK, claim.get_signable_hash(qsc.chain_id()),
                  claim.signature)
    assert bytes(claim.secret) == secret
    assert bytes(claim.timelock_id) == bytes.fromhex(lock_id)


def test_claim_refund_and_transfer_are_submitted():
    sender = generate_qsc_key("ml_dsa_44")
    other = generate_qsc_key("ml_dsa_44")
    qsc = _chain()
    lock_id, rec = qsc.create_lock(
        sender, other.address, 1000, 1005, 1050,
        qsc_secret_hash(b"z" * 32, 1000, keccak512_height=3200))
    claim_tx = qsc.claim_lock(other, lock_id, rec, b"z" * 32)
    refund_tx = qsc.refund_lock(sender, lock_id, rec)
    topup_tx = qsc.transfer(sender, other.address, 50)
    assert len(claim_tx) == len(refund_tx) == len(topup_tx) == 64
    assert [Transaction.from_pbdata(t).type for t in qsc._stub.sent] == [
        "create_timelock", "claim_timelock", "refund_timelock", "transfer"]


def test_qsc_nonce_is_kept_and_saved_after_timeout(tmp_path):
    key = generate_qsc_key("ml_dsa_44")
    qsc = _chain()
    qsc.nonce_path = tmp_path / "qsc_nonces.json"

    def timeout(*args, **kwargs):
        raise TimeoutError("not confirmed")

    qsc.wait_tx = timeout
    try:
        qsc.create_lock(key, key.address, 1000, 1005, 1050,
                        qsc_secret_hash(b"s" * 32, 1000,
                                        keccak512_height=3200))
        raise AssertionError("create_lock must time out")
    except TimeoutError:
        pass
    addr = bytes(key.address)
    assert qsc._last_nonce[addr] == 1
    saved = json.loads(qsc.nonce_path.read_text())
    assert saved[addr.hex()] == 1
    reloaded = QscChain("127.0.0.1:1", keccak512_height=3200,
                        nonce_path=qsc.nonce_path)
    assert reloaded._last_nonce[addr] == 1


def test_qsc_push_treats_known_duplicate_as_success():
    key = generate_qsc_key("ml_dsa_44")
    qsc = _chain()
    state = {"known": True}

    def get_tx(req, timeout=None):
        resp = qsc_pb2.GetTransactionResp(confirmations=1,
                                          block_number=1000)
        if state["known"]:
            resp.tx.transaction_hash = req.tx_hash
        return resp

    reply = {"desc": "malformed"}

    def reject(req, timeout=None):
        return qsc_pb2.PushTransactionResp(
            error_code=qsc_pb2.PushTransactionResp.VALIDATION_FAILED,
            error_description=reply["desc"])

    qsc._stub.GetTransaction = get_tx
    qsc._stub.PushTransaction = reject
    lock_id, _rec = qsc.create_lock(
        key, key.address, 1000, 1005, 1050,
        qsc_secret_hash(b"s" * 32, 1000, keccak512_height=3200))
    assert lock_id
    # A duplicate reply is accepted even before the index shows the tx.
    state["known"] = False
    reply["desc"] = "already in pool"
    lock_id2, _rec2 = qsc.create_lock(
        key, key.address, 1000, 1005, 1050,
        qsc_secret_hash(b"s" * 32, 1000, keccak512_height=3200))
    assert lock_id2
    # A clear reject with an unknown tx raises and drops the reservation.
    reply["desc"] = "rejected by the pool"
    addr = bytes(key.address)
    before = qsc._last_nonce.get(addr)
    try:
        qsc.create_lock(key, key.address, 1000, 1005, 1050,
                        qsc_secret_hash(b"s" * 32, 1000,
                                        keccak512_height=3200))
        raise AssertionError("unknown rejected tx must fail")
    except QscRejectedError as exc:
        assert exc.code == "VALIDATION_FAILED"
    assert qsc._last_nonce.get(addr) == before


def test_qsc_nonce_is_reserved_before_push(tmp_path):
    key = generate_qsc_key("ml_dsa_44")
    qsc = _chain()
    qsc.nonce_path = tmp_path / "qsc_nonces.json"

    def lost(req, timeout=None):
        raise RuntimeError("connection reset")

    qsc._stub.PushTransaction = lost
    try:
        qsc.create_lock(key, key.address, 1000, 1005, 1050,
                        qsc_secret_hash(b"s" * 32, 1000,
                                        keccak512_height=3200))
        raise AssertionError("lost push must raise")
    except RuntimeError:
        pass
    addr = bytes(key.address)
    assert qsc._last_nonce[addr] == 1
    saved = json.loads(qsc.nonce_path.read_text())
    assert saved[addr.hex()] == 1


def test_fetch_create_lock_reads_onchain_tx():
    sender = generate_qsc_key("ml_dsa_44")
    other = generate_qsc_key("ml_dsa_44")
    qsc = _chain()
    secret_hash = qsc_secret_hash(b"s" * 32, 1000, keccak512_height=3200)
    lock_id, _rec = qsc.create_lock(sender, other.address, 1000, 1005, 1050,
                                    secret_hash)
    found = qsc.fetch_create_lock(lock_id)
    assert found is not None
    assert found.confirmations >= 1
    record = decode_lock_record(found.record_b64)
    assert bytes(record.timelock).hex() == lock_id
    assert bytes(record.sender) == sender.address
    assert bytes(record.beneficiary) == other.address
    assert int(record.amount) == 1000
    assert int(record.unlock_height) == 1005
    assert int(record.refund_height) == 1050
    assert bytes(record.secret_hash) == secret_hash
    assert len(bytes(record.escrow)) == 64


def test_fetch_create_lock_fails_closed():
    key = generate_qsc_key("ml_dsa_44")
    qsc = _chain()
    # Unknown tx id.
    assert qsc.fetch_create_lock("ab" * 32) is None
    # Malformed id.
    assert qsc.fetch_create_lock("not-hex") is None
    assert qsc.fetch_create_lock("ab" * 10) is None
    # A confirmed non-create tx (transfer) is not a lock.
    transfer_id = qsc.transfer(key, key.address, 50)
    assert qsc.fetch_create_lock(transfer_id) is None
    # An unconfirmed create tx is not a lock yet.
    lock_id, _rec = qsc.create_lock(
        key, key.address, 1000, 1005, 1050,
        qsc_secret_hash(b"s" * 32, 1000, keccak512_height=3200))
    real_get = qsc._stub.GetTransaction

    def unconfirmed(req, timeout=None):
        resp = real_get(req, timeout=timeout)
        resp.confirmations = 0
        return resp

    qsc._stub.GetTransaction = unconfirmed
    assert qsc.fetch_create_lock(lock_id) is None


def test_fetch_and_lock_status_require_confirmation_depth():
    sender = generate_qsc_key("ml_dsa_44")
    other = generate_qsc_key("ml_dsa_44")
    qsc = _chain()
    secret_hash = qsc_secret_hash(b"s" * 32, 1000, keccak512_height=3200)
    lock_id, rec = qsc.create_lock(sender, other.address, 1000, 1005, 1050,
                                   secret_hash)
    # Create tx has 1 confirmation (FakeStub); requiring 5 makes the lock
    # pending / unfetchable instead of open (H1).
    qsc.confirmations = 5
    assert qsc.fetch_create_lock(lock_id) is None
    info = qsc.lock_status(lock_id, record_b64=rec)
    assert info.status == "pending"
    assert info.confirmations == 1
    # Deep enough: fetchable and open again.
    real_get = qsc._stub.GetTransaction

    def deep(req, timeout=None):
        resp = real_get(req, timeout=timeout)
        resp.confirmations = 5
        return resp

    qsc._stub.GetTransaction = deep
    found = qsc.fetch_create_lock(lock_id)
    assert found is not None and found.confirmations == 5
    info = qsc.lock_status(lock_id, record_b64=rec)
    assert info.status == "open"
    assert info.confirmations == 5


def test_terminal_status_cached_only_once_deep():
    from qsc_swap.qsc_side import QscLockInfo
    qsc = _chain(height=1000)
    qsc.confirmations = 5
    info = QscLockInfo("claimed", 1000, "ab" * 32, "cd" * 32)
    out = qsc._terminal("lock1", info)
    assert out.status == "claimed" and out.confirmations == 1
    assert "lock1" not in qsc._status_cache  # reorg still visible
    qsc._stub.height = 1004
    out = qsc._terminal("lock1", QscLockInfo("claimed", 1000, "ab" * 32,
                                             "cd" * 32))
    assert out.confirmations == 5
    assert qsc._status_cache["lock1"].status == "claimed"


def test_qsc_wait_tx_does_not_block_other_sends():
    import threading
    key = generate_qsc_key("ml_dsa_44")
    qsc = _chain()
    wait_started = threading.Event()
    release_wait = threading.Event()
    waits = {"n": 0}
    real_wait = qsc.wait_tx

    def blocking_wait(txhash_hex, timeout=900.0, poll=1.0,
                      confirmations=None):
        waits["n"] += 1
        if waits["n"] == 1:
            wait_started.set()
            assert release_wait.wait(timeout=10)
            return qsc.height()
        return real_wait(txhash_hex, timeout=timeout, poll=poll,
                         confirmations=confirmations)

    qsc.wait_tx = blocking_wait
    errors = []

    def first_lock():
        try:
            qsc.create_lock(
                key, key.address, 1000, 1005, 1050,
                qsc_secret_hash(b"s" * 32, 1000, keccak512_height=3200))
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    thread = threading.Thread(target=first_lock)
    thread.start()
    assert wait_started.wait(timeout=10)
    # While the lock waits for confirmation, another tx from the same key
    # must still be pushed (previously _tx_lock blocked it for the whole
    # wait), with the next nonce.
    qsc.transfer(key, key.address, 50)
    release_wait.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert errors == []
    sent = [Transaction.from_pbdata(t) for t in qsc._stub.sent]
    assert [t.type for t in sent] == ["create_timelock", "transfer"]
    assert [int(t.nonce) for t in sent] == [1, 2]


def test_loopback_grpc_disables_http_proxy():
    from qsc_swap.qsc_side import _GRPC_MAX_MESSAGE_BYTES, _channel_options
    sizes = [("grpc.max_receive_message_length", _GRPC_MAX_MESSAGE_BYTES),
             ("grpc.max_send_message_length", _GRPC_MAX_MESSAGE_BYTES)]
    assert _GRPC_MAX_MESSAGE_BYTES >= 64 * 1024 * 1024
    for target in ("127.0.0.1:19509", "localhost:19509", "[::1]:19509",
                   "127.0.0.5:1"):
        assert _channel_options(target) == sizes + [
            ("grpc.enable_http_proxy", 0)]
    for target in ("node.example.com:19509", "203.0.113.7:19509"):
        assert _channel_options(target) == sizes


def test_browser_prepare_fee_covers_signed_tx_size():
    # After PARAMETER_FIX_ACTIVATION_HEIGHT the base fee is at least 1 shor
    # per byte and the miner skips a tx whose fee is below base_fee * size.
    # submit_signed adds a 32-byte transaction_hash after signing, so the
    # prepared fee must cover that size too or the tx never gets mined
    # (it sits in the pool until the stale check drops it).
    key = generate_qsc_key("ml_dsa_44")
    qsc = _chain()
    qsc._stub = FakeStub(height=6100, base_fee=1)
    qsc._chain_id = b"QSC Mainnet" + b"\x01" * 64
    req = qsc.prepare_create_lock(
        key.pk, key.scheme, key.address, 1000, 6200, 6300,
        qsc_secret_hash(b"s" * 32, 6200, keccak512_height=3200))
    pb = qsc_pb2.Transaction()
    pb.ParseFromString(base64.b64decode(req["tx"]))
    pb.signature = key.sign(bytes.fromhex(req["hash"]))
    pb.transaction_hash = b"\x11" * 64   # QSC tx hash is 64 bytes
    tx = Transaction.from_pbdata(pb)
    assert int(tx.fee) >= 1 * int(tx.size)
