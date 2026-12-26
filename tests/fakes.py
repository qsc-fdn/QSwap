"""In-memory chain fakes that enforce the swap rules used by the engine."""
from __future__ import annotations

import base64
import hashlib
import json
from types import SimpleNamespace

from qsc.crypto.address import address_from_pk
from qsc.generated import qsc_pb2

from qsc_swap.crypto import keccak512_bytes, sha256_bytes
from qsc_swap.eth_side import EthSwap
from qsc_swap.qsc_side import QscCreateLock, QscLockInfo


class Clock:
    def __init__(self, now=1_800_000_000):
        self.now = now

    def __call__(self):
        return self.now


class FakeEthKey:
    def __init__(self, address):
        self.address = address
        self.key = b"fake"


class FakeQscKey:
    def __init__(self, address_int):
        self.address = int(address_int).to_bytes(64, "big")
        self.qaddress = f"Q{address_int}"
        self.pk = b"pk"
        self.scheme = "ml_dsa_44"


class _FakePkKey:
    def __init__(self, address, pk=b"pk"):
        self.address = bytes(address)
        self.kind = "PkKey"
        self.pk = bytes(pk)
        self.qaddress = ""
        self.scheme = "ml_dsa_44"


class _PreparedTx:
    def __init__(self, lock_id=None, record_b64=None):
        self.lock_id = lock_id
        self.record_b64 = record_b64


class FakeQsc:
    def __init__(self, clock=None, keccak512_height=3200):
        self.height_value = 10
        self.locks = {}
        self.txs = []
        self.topups = []
        self.balances = {}
        self.claim_fee = 1000
        self.keccak512_height = keccak512_height
        self.clock = clock
        self._seq = 0
        self._pending = {}
        self._prep_seq = 0
        # Opt-in: existing webapp tests model a node index that does not
        # show the lock yet and monkeypatch find_create_lock_tx themselves.
        self.find_locks = False
        # Confirmation depth required before a lock reads as open /
        # fetchable (H1). Locks are deep by default; tests set a lock's
        # "confirmations" (or this) to model a shallow counterparty lock.
        self.required_confirmations = 1
        self.spend_txs = {}

    def height(self):
        return self.height_value

    def balance(self, address):
        return int(self.balances.get(bytes(address), 10 ** 18))

    def claim_fee_estimate(self):
        return int(self.claim_fee)

    def _next_id(self):
        self._seq += 1
        label = f"qsc-tx-{self._seq}".encode()
        if self.height_value >= self.keccak512_height:
            return hashlib.sha512(label).digest().hex()
        return hashlib.sha256(label).digest().hex()

    def _hash(self, secret, at_height, secret_hash=None):
        # A stored 32-byte hash is a pre-fork SHA-256 lock, a 64-byte
        # hash is Keccak-512; claim checks follow the stored length.
        if secret_hash is not None:
            return (sha256_bytes(secret) if len(secret_hash) == 32
                    else keccak512_bytes(secret))
        if at_height >= self.keccak512_height:
            return keccak512_bytes(secret)
        return sha256_bytes(secret)

    def create_lock(self, key, beneficiary, amount, unlock_height,
                    refund_height, secret_hash, fee=0):
        if unlock_height <= self.height_value:
            raise ValueError("unlock not in future")
        if refund_height <= unlock_height:
            raise ValueError("bad window")
        # Node consensus: 32-byte SHA-256 pre-fork, 64-byte
        # Keccak-512 from the fork on, at every later height.
        allowed = (32,) if self.height_value < self.keccak512_height else (64,)
        if secret_hash and len(secret_hash) not in allowed:
            raise ValueError("wrong secret hash rule for this height")
        lock_id = self._next_id()
        self.locks[lock_id] = {
            "sender": key.address, "beneficiary": bytes(beneficiary),
            "amount": int(amount), "unlock_height": int(unlock_height),
            "refund_height": int(refund_height),
            "secret_hash": bytes(secret_hash), "status": "open",
            "escrow": b"\x07" * 64, "confirmations": 100,
            "spend_confirmations": 100,
            "hash_at_height": self.height_value + 1, "secret_hex": None,
        }
        self.txs.append(lock_id)
        sender = bytes(key.address)
        self.balances[sender] = self.balance(sender) - int(amount)
        return lock_id, self._record_b64(lock_id)

    def _record_b64(self, lock_id):
        lock = self.locks[lock_id]
        record = qsc_pb2.TimelockRecord(
            timelock=bytes.fromhex(lock_id), sender=lock["sender"],
            beneficiary=lock["beneficiary"], escrow=lock["escrow"],
            amount=int(lock["amount"]),
            unlock_height=int(lock["unlock_height"]),
            refund_height=int(lock["refund_height"]),
            secret_hash=lock["secret_hash"])
        return base64.b64encode(
            record.SerializeToString(deterministic=True)).decode("ascii")

    def fetch_create_lock(self, lock_id_hex):
        """On-chain truth: built from self.locks, not from any blob."""
        lock = self.locks.get(str(lock_id_hex).lower())
        if lock is None or int(lock.get("confirmations", 100)) < max(
                1, int(self.required_confirmations)):
            return None
        return QscCreateLock(record_b64=self._record_b64(
                                 str(lock_id_hex).lower()),
                             confirmations=int(lock.get("confirmations", 100)),
                             block_number=11)

    def find_create_lock_tx(self, sender, beneficiary, amount, secret_hash):
        if not self.find_locks:
            return None
        for lock_id, lock in self.locks.items():
            if (bytes(lock["sender"]) == bytes(sender)
                    and bytes(lock["beneficiary"]) == bytes(beneficiary)
                    and int(lock["amount"]) == int(amount)
                    and bytes(lock["secret_hash"]) == bytes(secret_hash)):
                return lock_id, self._record_b64(lock_id)
        return None

    def claim_lock(self, key, lock_id_hex, record_b64, secret, fee=0):
        lock = self.locks[lock_id_hex]
        if lock["status"] != "open":
            raise ValueError("not open")
        if key.address != lock["beneficiary"]:
            raise ValueError("only beneficiary may claim")
        if not (lock["unlock_height"] <= self.height_value < lock["refund_height"]):
            raise ValueError("outside claim window")
        if self._hash(secret, lock["hash_at_height"],
                      lock["secret_hash"]) != lock["secret_hash"]:
            raise ValueError("wrong secret")
        lock["status"] = "claimed"
        lock["secret_hex"] = secret.hex()
        tx = self._next_id()
        self.txs.append(tx)
        lock["spend_tx"] = tx
        self.spend_txs[tx] = {
            "kind": "claim", "lock_id": lock_id_hex,
            "from": bytes(key.address).hex(), "secret_hex": secret.hex(),
            "block_number": self.height_value,
            "confirmations": int(lock.get("spend_confirmations", 100))}
        ben = bytes(lock["beneficiary"])
        self.balances[ben] = self.balance(ben) + int(lock["amount"])
        return tx

    def refund_lock(self, key, lock_id_hex, record_b64, fee=0):
        lock = self.locks[lock_id_hex]
        if key.address != lock["sender"]:
            raise ValueError("only sender may refund")
        if self.height_value < lock["refund_height"]:
            raise ValueError("refund height not reached")
        lock["status"] = "refunded"
        tx = self._next_id()
        self.txs.append(tx)
        lock["spend_tx"] = tx
        self.spend_txs[tx] = {
            "kind": "refund", "lock_id": lock_id_hex,
            "from": bytes(key.address).hex(), "secret_hex": None,
            "block_number": self.height_value,
            "confirmations": int(lock.get("spend_confirmations", 100))}
        sender = bytes(lock["sender"])
        self.balances[sender] = self.balance(sender) + int(lock["amount"])
        return tx

    def transfer(self, key, to_address, amount, fee=0):
        self.topups.append((bytes(to_address), int(amount)))
        tx = self._next_id()
        self.txs.append(tx)
        sender = bytes(key.address)
        self.balances[sender] = self.balance(sender) - int(amount)
        ben = bytes(to_address)
        self.balances[ben] = self.balance(ben) + int(amount)
        return tx

    def get_transaction(self, txhash_hex):
        spend = self.spend_txs.get(str(txhash_hex).lower())
        if spend is not None:
            return SimpleNamespace(
                confirmations=int(spend.get("confirmations", 100)),
                block_number=int(spend.get("block_number", 0)), tx=None)
        lock = self.locks.get(str(txhash_hex).lower())
        if lock is not None:
            return SimpleNamespace(
                confirmations=int(lock.get("confirmations", 100)),
                block_number=11, tx=None)
        return SimpleNamespace(confirmations=0, block_number=0, tx=None)

    def check_settle_tx(self, tx_hash, lock_id_hex, record_b64, kind,
                        expected_from_hex):
        spend = self.spend_txs.get(str(tx_hash).lower())
        if spend is None:
            raise ValueError("QSC settle transaction not found")
        if spend["kind"] != kind:
            raise ValueError(f"QSC transaction is not a {kind}")
        if spend["lock_id"].lower() != str(lock_id_hex).lower():
            raise ValueError("QSC settle transaction is for another lock")
        if spend["from"].lower() != str(expected_from_hex).lower():
            raise ValueError("QSC settle transaction sender does not match")
        lock = self.locks.get(str(lock_id_hex).lower())
        if lock is None:
            raise ValueError("QSC lock not found")
        record = qsc_pb2.TimelockRecord()
        record.ParseFromString(base64.b64decode(record_b64))
        if (bytes(record.sender) != bytes(lock["sender"])
                or bytes(record.beneficiary) != bytes(lock["beneficiary"])
                or int(record.amount) != int(lock["amount"])
                or bytes(record.secret_hash) != bytes(lock["secret_hash"])
                or int(record.unlock_height) != int(lock["unlock_height"])
                or int(record.refund_height) != int(lock["refund_height"])):
            raise ValueError("QSC settle transaction record mismatch")
        if kind == "claim":
            secret = bytes.fromhex(spend["secret_hex"] or "")
            if self._hash(secret, lock["hash_at_height"],
                          lock["secret_hash"]) != lock["secret_hash"]:
                raise ValueError(
                    "QSC claim secret does not match the lock hashlock")
        return {"confirmations": int(spend.get("confirmations", 100)),
                "block_number": int(spend.get("block_number", 0)),
                "secret_hex": spend.get("secret_hex")}

    def spend_secret(self, tx_hash, lock_id_hex):
        spend = self.spend_txs.get(str(tx_hash).lower())
        if not spend or spend["kind"] != "claim":
            return None
        if spend["lock_id"].lower() != str(lock_id_hex).lower():
            return None
        return spend.get("secret_hex")

    # ---- browser wallet prepare / submit ----------------------------
    def _hold(self, kind, args):
        self._prep_seq += 1
        token = f"prep-{kind}-{self._prep_seq}"
        self._pending[token] = (kind, args)
        return {"tx": token, "hash": "00" * 32, "chain_id": "00" * 32,
                "nonce": 1, "fee": 0, "size": 100}

    def prepare_create_lock(self, pk, scheme, beneficiary, amount,
                            unlock_height, refund_height, secret_hash,
                            fee=0):
        return self._hold("create", (bytes(pk), bytes(beneficiary), amount,
                                     unlock_height, refund_height,
                                     bytes(secret_hash)))

    def prepare_claim_lock(self, pk, scheme, lock_id_hex, record_b64,
                           secret, fee=0):
        return self._hold("claim", (bytes(pk), lock_id_hex, record_b64,
                                    bytes(secret)))

    def prepare_refund_lock(self, pk, scheme, lock_id_hex, record_b64,
                            fee=0):
        return self._hold("refund", (bytes(pk), lock_id_hex, record_b64))

    def submit_signed(self, tx_b64, signature_hex, confirmations=None):
        self.last_submit_confirmations = confirmations
        kind, args = self._pending.pop(tx_b64)
        if kind == "create":
            pk, beneficiary, amount, unlock, refund, secret_hash = args
            key = _FakePkKey(address_from_pk(pk), pk)
            lock_id, rec = self.create_lock(
                key, beneficiary, amount, unlock, refund, secret_hash)
            return lock_id, _PreparedTx(lock_id, rec)
        pk, lock_id, record_b64 = args[:3]
        key = _FakePkKey(address_from_pk(pk), pk)
        if kind == "claim":
            tx = self.claim_lock(key, lock_id, record_b64, args[3])
        else:
            tx = self.refund_lock(key, lock_id, record_b64)
        return tx, _PreparedTx()

    def lock_record_from_tx(self, tx):
        return tx.lock_id, tx.record_b64

    def lock_status(self, lock_id_hex, from_height=None, record_b64=None):
        lock = self.locks.get(lock_id_hex)
        if lock is None:
            return QscLockInfo("unknown", 0)
        depth = int(lock.get("confirmations", 100))
        if depth < max(1, int(self.required_confirmations)):
            return QscLockInfo("pending", 11, confirmations=depth)
        if lock["status"] in ("claimed", "refunded"):
            spend = self.spend_txs.get(lock.get("spend_tx") or "", {})
            return QscLockInfo(
                lock["status"],
                int(spend.get("block_number", 11)),
                lock.get("secret_hex"), lock.get("spend_tx"),
                confirmations=int(spend.get(
                    "confirmations",
                    lock.get("spend_confirmations", 100))))
        return QscLockInfo(lock["status"], 11, lock.get("secret_hex"),
                           confirmations=depth)


class FakeEth:
    def __init__(self, clock):
        self.clock = clock
        self.swaps = {}
        self.token_balances = {}
        self.eth_balances = {}
        self.lock_fee = 0
        self.settlement_fee = 0
        self.tx_info = {}
        self._seq = 0
        # Confirmation depth required before an open lock reads as open
        # (H1); swaps are deep by default, tests lower a swap's
        # "confirmations" to model a shallow counterparty lock.
        self.required_confirmations = 1
        self.confirmations = 1
        self.decimals_by_token = {}

    def balance(self, address):
        return int(self.eth_balances.get(str(address).lower(), 10 ** 19))

    def token_decimals(self, token):
        return int(self.decimals_by_token.get(str(token).lower(), 6))

    def _token_key(self, token, owner):
        key = (str(token).lower(), str(owner).lower())
        if key in self.token_balances:
            return key
        if str(token).lower() in self.token_balances:
            return str(token).lower()
        return None

    def _debit_token(self, token, owner, amount):
        key = self._token_key(token, owner)
        if key is not None:
            self.token_balances[key] = int(self.token_balances[key]) - int(amount)

    def _credit_token(self, token, owner, amount):
        if str(token).lower() == "0x" + "0" * 40:
            addr = str(owner).lower()
            self.eth_balances[addr] = self.balance(owner) + int(amount)
            return
        key = self._token_key(token, owner) or \
            (str(token).lower(), str(owner).lower())
        self.token_balances[key] = int(
            self.token_balances.get(key, 0)) + int(amount)

    def lock_fee_upper_bound(self, token, owner, amount_units):
        return int(self.lock_fee)

    def settlement_fee_upper_bound(self):
        return int(self.settlement_fee)

    def _next_id(self):
        self._seq += 1
        return "0x" + hashlib.sha256(f"eth-tx-{self._seq}".encode()).hexdigest()

    def lock_native(self, key, hashlock_hex, recipient, amount_wei,
                    timeout_unix):
        if hashlock_hex in self.swaps:
            raise ValueError("hashlock reuse")
        self.swaps[hashlock_hex] = {
            "initiator": key.address, "recipient": recipient,
            "token": "0x" + "0" * 40,
            "amount": int(amount_wei), "timeout": int(timeout_unix),
            "status": "open", "preimage": "0x" + "0" * 64,
            "confirmations": 100,
        }
        tx = self._next_id()
        self.swaps[hashlock_hex]["lock_tx"] = tx
        addr = str(key.address).lower()
        self.eth_balances[addr] = self.balance(key.address) - int(amount_wei)
        return tx

    def lock_token(self, key, hashlock_hex, recipient, token, amount_units,
                   timeout_unix):
        if hashlock_hex in self.swaps:
            raise ValueError("hashlock reuse")
        self.swaps[hashlock_hex] = {
            "initiator": key.address, "recipient": recipient,
            "token": token, "amount": int(amount_units),
            "timeout": int(timeout_unix), "status": "open",
            "preimage": "0x" + "0" * 64, "confirmations": 100,
        }
        tx = self._next_id()
        self.swaps[hashlock_hex]["lock_tx"] = tx
        self._debit_token(token, key.address, amount_units)
        return tx

    def find_lock_tx(self, hashlock_hex):
        swap = self.swaps.get(hashlock_hex)
        return swap.get("lock_tx") if swap else None

    def get_swap(self, hashlock_hex, lock_tx=None):
        s = self.swaps.get(hashlock_hex)
        if s is None:
            return EthSwap("", "", "0x" + "0" * 40, 0, 0, "none", "0x" + "0" * 64)
        depth = int(s.get("confirmations", 100))
        status = s["status"]
        if status == "open" and depth < max(
                1, int(self.required_confirmations)):
            status = "pending"
        return EthSwap(s["initiator"], s["recipient"],
                       s.get("token", "0x" + "0" * 40),
                       s["amount"], s["timeout"], status, s["preimage"],
                       confirmations=depth)

    def claim(self, key, hashlock_hex, preimage_hex):
        s = self.swaps[hashlock_hex]
        if s["status"] != "open":
            raise ValueError("not open")
        if self.clock() >= s["timeout"]:
            raise ValueError("timed out")
        pre = bytes.fromhex(preimage_hex.removeprefix("0x"))
        if sha256_bytes(pre).hex() != hashlock_hex:
            raise ValueError("wrong preimage")
        s["status"] = "claimed"
        s["preimage"] = "0x" + pre.hex()
        tx = self._next_id()
        self.tx_info[tx] = {"kind": "claim",
                            "from": str(key.address).lower(),
                            "hashlock": str(hashlock_hex).lower().removeprefix("0x"),
                            "secret_hex": pre.hex(),
                            "block_timestamp": int(self.clock()),
                            "confirmations": int(s.get("confirmations", 100))}
        self._credit_token(s.get("token", "0x" + "0" * 40),
                           s["recipient"], s["amount"])
        return tx

    def refund(self, key, hashlock_hex):
        s = self.swaps[hashlock_hex]
        if s["status"] != "open" or self.clock() < s["timeout"]:
            raise ValueError("refund not allowed")
        s["status"] = "refunded"
        tx = self._next_id()
        self.tx_info[tx] = {"kind": "refund",
                            "from": str(key.address).lower(),
                            "hashlock": str(hashlock_hex).lower().removeprefix("0x"),
                            "block_timestamp": int(self.clock()),
                            "confirmations": int(s.get("confirmations", 100))}
        self._credit_token(s.get("token", "0x" + "0" * 40),
                           s["initiator"], s["amount"])
        return tx

    def check_settle_tx(self, tx_hash, expected_from, hashlock_hex, kind):
        info = self.tx_info.get(tx_hash)
        if info is None:
            raise ValueError("ETH transaction not found")
        if info["kind"] != kind:
            raise ValueError(f"ETH transaction is not a {kind}")
        if info["from"] != str(expected_from).lower():
            raise ValueError("ETH transaction sender does not match")
        if info["hashlock"] != str(hashlock_hex).lower().removeprefix("0x"):
            raise ValueError("ETH transaction hashlock does not match")
        if kind == "claim":
            secret = bytes.fromhex(info.get("secret_hex") or "")
            if sha256_bytes(secret).hex() != info["hashlock"]:
                raise ValueError(
                    "ETH claim preimage does not match the hashlock")
        return {"confirmations": int(info.get("confirmations", 100)),
                "block_number": 1,
                "block_timestamp": info.get("block_timestamp"),
                "preimage": info.get("secret_hex")}

    def find_claim_secret(self, hashlock_hex, scan_blocks=None):
        want = str(hashlock_hex).lower().removeprefix("0x")
        for info in self.tx_info.values():
            if info.get("kind") == "claim" and info.get("hashlock") == want:
                return info.get("secret_hex")
        return None

    def token_balance(self, token, owner):
        key = (str(token).lower(), str(owner).lower())
        if key in self.token_balances:
            return int(self.token_balances[key])
        return int(self.token_balances.get(str(token).lower(), 0))

    # ---- unsigned requests for a browser wallet ----------------------
    def _request(self, data_hex, value=0, **kwargs):
        return {"to": "0x" + "0" * 40, "data": data_hex,
                "value": str(int(value)), "chain_id": 11155111}

    def lock_request(self, hashlock_hex, recipient, amount_wei, timeout_unix,
                     token=None, owner=None):
        if token and token.lower() != "0x" + "0" * 40:
            req = self._request("0x" + "11" * 4, 0)
            req["token"] = token
            req["approvals"] = [
                {"to": token, "data": "0x" + "44" * 4,
                 "value": "0", "chain_id": 11155111}]
            return req
        return self._request("0x" + "11" * 4, amount_wei)

    def claim_request(self, hashlock_hex, preimage_hex, from_addr=None):
        return self._request("0x" + "22" * 4)

    def refund_request(self, hashlock_hex, from_addr=None):
        return self._request("0x" + "33" * 4)

    def wait_receipt(self, txhash_hex, timeout=300.0, poll=1.0,
                     confirmations=None):
        self.last_wait_confirmations = confirmations
        return {"status": "0x1", "blockNumber": "0x1"}
