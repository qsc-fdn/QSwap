"""QSC side: build, sign, submit and read native timelock transactions.

Uses QSC_node's own Python classes for payloads, validation and serialization.
The swap helper only adds client-side chain identity and fee handling, because
the public gRPC API has no timelock methods yet.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import ipaddress
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import grpc

from qsc.core import pos, timelock
from qsc.core.txs.CreateTimelockTransaction import CreateTimelockTransaction
from qsc.core.txs.ClaimTimelockTransaction import ClaimTimelockTransaction
from qsc.core.txs.RefundTimelockTransaction import RefundTimelockTransaction
from qsc.core.txs.Transaction import (
    Transaction, scheme_tag_activation_height, tx_version_at)
from qsc.core.txs.TransferTransaction import TransferTransaction
from qsc.crypto.address import (address_from_pk, address_from_string,
                                address_to_string)
from qsc.crypto.slhdsa import SCHEMES, KeyPair, scheme_id
from qsc.generated import qsc_pb2, qsc_pb2_grpc

from .crypto import keccak512_bytes, qsc_secret_hash, sha256_bytes

log = logging.getLogger(__name__)

# Size bound for one taker ClaimTimelock tx. The largest supported signature
# scheme (SLH-DSA-SHA2-256s) has a 29,792-byte signature.
TAKER_CLAIM_TX_BYTES = 32_000


def generate_qsc_key(scheme: str = "ml_dsa_44") -> KeyPair:
    return KeyPair.generate(scheme)


def save_qsc_key(key: KeyPair, path: str | os.PathLike) -> None:
    """Plain local key file for the CLI MVP. Keep it mode 0600."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"scheme": key.scheme, "pk": key.pk.hex(), "sk": key.sk.hex(),
               "qaddress": key.qaddress}
    p.write_text(json.dumps(payload, indent=2))
    os.chmod(p, 0o600)


def load_qsc_key(path: str | os.PathLike) -> KeyPair:
    data = json.loads(Path(path).read_text())
    return KeyPair.from_keys(bytes.fromhex(data["pk"]), bytes.fromhex(data["sk"]),
                             data["scheme"])


def _fresh_tx(tx: Transaction) -> Transaction:
    """New wrapper over the same protobuf data, with clean hash caches.

    Uses only the public from_pbdata() API instead of resetting private
    cache fields on the QSC_node Transaction object.
    """
    return Transaction.from_pbdata(tx.pbdata)


def sign_tx(tx: Transaction, key: KeyPair, height: int, chain_id: bytes) -> Transaction:
    """Sign a transaction for an explicit next-block height and chain ID."""
    pb = tx.pbdata
    tx.signature_scheme = (scheme_id(key.scheme)
                           if height >= scheme_tag_activation_height() else 0)
    pb.version = tx_version_at(height)
    tx = _fresh_tx(tx)
    pb.signature = key.sign(tx.get_signable_hash(chain_id))
    tx = _fresh_tx(tx)
    pb.transaction_hash = tx.generate_txhash(chain_id)
    return tx


def _build_create(key, beneficiary, amount, unlock_height, refund_height,
                  secret_hash, fee):
    # Built field by field: the node's static create() validates against the
    # default v1 envelope, which rejects 64-byte post-fork lock ids/hashes.
    tx = CreateTimelockTransaction()
    pb = tx.pbdata
    pb.public_key = bytes(key.pk)
    d = pb.create_timelock
    d.beneficiary = bytes(beneficiary)
    d.amount = int(amount)
    d.unlock_height = int(unlock_height)
    d.refund_height = int(refund_height)
    d.secret_hash = bytes(secret_hash or b"")
    pb.fee = int(fee)
    return tx


def _build_claim(key, lock_id, record, secret, fee):
    tx = ClaimTimelockTransaction()
    pb = tx.pbdata
    pb.public_key = bytes(key.pk)
    c = pb.claim_timelock
    c.timelock = bytes(lock_id)
    c.secret = bytes(secret or b"")
    c.record.CopyFrom(record)
    pb.fee = int(fee)
    return tx


def _build_refund(key, lock_id, record, fee):
    tx = RefundTimelockTransaction()
    pb = tx.pbdata
    pb.public_key = bytes(key.pk)
    r = pb.refund_timelock
    r.timelock = bytes(lock_id)
    r.record.CopyFrom(record)
    pb.fee = int(fee)
    return tx


def _build_transfer(key, to_address, amount, fee):
    tx = TransferTransaction()
    pb = tx.pbdata
    pb.public_key = bytes(key.pk)
    pb.transfer.addrs_to.append(bytes(to_address))
    pb.transfer.amounts.append(int(amount))
    pb.fee = int(fee)
    return tx


class QscRejectedError(RuntimeError):
    """The node clearly rejected a tx and it is not known on chain."""

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


@dataclass
class QscLockInfo:
    status: str            # pending | open | claimed | refunded | unknown
    block_number: int
    secret_hex: str | None = None
    tx_hash: str | None = None
    # Depth of the create tx (pending/open) or of the spend tx
    # (claimed/refunded) when known. "open" is only reported once the
    # create tx reaches the configured confirmation depth (H1).
    confirmations: int | None = None


@dataclass
class QscCreateLock:
    """A create_timelock tx read back from the node, as a lock record.

    ``record_b64`` is built locally from the on-chain tx fields (with the
    escrow derived from the lock id), never copied from a caller-supplied
    blob, so it is safe to store and to claim/refund with.
    """
    record_b64: str
    confirmations: int
    block_number: int


def _tx_hash_hex(pb_tx, tx) -> str | None:
    try:
        raw = bytes(getattr(pb_tx, "transaction_hash", b"") or b"")
        if len(raw) not in (32, 64):
            raw = bytes(tx.txhash)
        return raw.hex() if len(raw) in (32, 64) else None
    except Exception:
        return None


class _PubKey:
    """A public key that can fill the builders but cannot sign."""

    def __init__(self, pk: bytes):
        self.pk = bytes(pk)


_GRPC_MAX_MESSAGE_BYTES = 64 * 1024 * 1024


def _target_host(target: str) -> str:
    host = str(target).strip()
    if "://" in host:
        host = host.split("://", 1)[1]
    host = host.split("/", 1)[0]
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if ":" in host else host


def _is_loopback_target(target: str) -> bool:
    """True when the node target is on this machine (loopback)."""
    host = _target_host(target)
    if host.lower() in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _channel_options(target: str):
    """gRPC channel options for a node target.

    Loopback targets must never go through an HTTP proxy: environments
    that export http_proxy for egress (CI sandboxes, corporate hosts)
    otherwise route 127.0.0.1 gRPC through the proxy, which answers
    with non-HTTP/2 bytes and breaks the channel. gRPC's own
    no_proxy handling is not reliable across builds, so disable the
    proxy explicitly for loopback only; remote targets keep the
    ambient proxy behaviour.
    """
    loopback = _is_loopback_target(target)
    # GetAddressState for a busy address grows with its history (a
    # long-running devnet validator already returns ~10 MB).  The gRPC
    # default 4 MB receive limit then fails with RESOURCE_EXHAUSTED,
    # which looks like a rate limit.  Allow large replies on every
    # target (loopback and remote).
    options = [("grpc.max_receive_message_length", _GRPC_MAX_MESSAGE_BYTES),
               ("grpc.max_send_message_length", _GRPC_MAX_MESSAGE_BYTES)]
    if loopback:
        options.append(("grpc.enable_http_proxy", 0))
    return options


class QscChain:
    """Adapter over a QSC node's public gRPC API plus QSC_node tx classes."""

    def __init__(self, target: str, keccak512_height: int = 0,
                 confirmations: int = 1, timeout: float = 20.0,
                 nonce_path=None, expected_network_id: str = "",
                 expected_genesis_hash: str = "",
                 expected_chain_id: str = "",
                 require_chain_pin: bool = False,
                 tls: bool = False, tls_ca_file: str = "",
                 tls_server_name: str = "",
                 allow_insecure_grpc: bool = False,
                 production: bool = False):
        node_fork = int(pos.KECCAK512_ACTIVATION_HEIGHT)
        if int(keccak512_height) != node_fork:
            raise ValueError(
                "qsc_keccak512_height %s does not match QSC_node "
                "KECCAK512_ACTIVATION_HEIGHT %s; update config/networks.json"
                % (keccak512_height, node_fork))
        self.target = target
        self.keccak512_height = node_fork
        self.confirmations = int(confirmations)
        self.timeout = timeout
        # H5 pins / transport. A production profile refuses plain
        # gRPC unless the operator explicitly allows it (same-host or
        # private-network node); otherwise a MITM node endpoint can
        # lie about locks and sees claim secrets in relayed txs.
        self.expected_network_id = str(expected_network_id or "")
        self.expected_genesis_hash = str(
            expected_genesis_hash or "").strip().lower().removeprefix("0x")
        self.expected_chain_id = str(
            expected_chain_id or "").strip().lower().removeprefix("0x")
        self.require_chain_pin = bool(require_chain_pin)
        self.tls = bool(tls)
        self.production = bool(production)
        if self.production and not self.tls and not allow_insecure_grpc:
            raise ValueError(
                "mainnet QSC gRPC is not encrypted: set "
                "qsc_grpc_tls=true (with qsc_grpc_tls_ca_file if the "
                "node uses a private CA) in the network config, or "
                "explicitly set qsc_allow_insecure_grpc=true only "
                "for a node on the same host / trusted private "
                "network. Refusing to start with plain gRPC.")
        if self.production and not self.tls:
            if _is_loopback_target(target):
                # Same-host node: the plaintext traffic never leaves
                # this machine, so a network attacker cannot read or
                # change it. Other local processes still can.
                log.info(
                    "mainnet QSC gRPC is plaintext to the node on this "
                    "host (%s): the traffic stays on this machine "
                    "(qsc_allow_insecure_grpc=true). Other local "
                    "processes can still read it; set qsc_grpc_tls=true "
                    "to encrypt it.", target)
            else:
                log.warning(
                    "*** WARNING: mainnet QSC gRPC is not encrypted "
                    "(qsc_allow_insecure_grpc=true) and the node %s is "
                    "not on this host: a host on the network path can "
                    "read or change the traffic, including claim "
                    "secrets. Use TLS, or a node on this host. ***",
                    target)
        if self.tls:
            root_certs = None
            if tls_ca_file:
                root_certs = Path(tls_ca_file).read_bytes()
            credentials = grpc.ssl_channel_credentials(
                root_certificates=root_certs)
            options = _channel_options(target)
            if tls_server_name:
                options.append(
                    ("grpc.ssl_target_name_override", tls_server_name))
            self._channel = grpc.secure_channel(
                target, credentials, options=options or None)
        else:
            self._channel = grpc.insecure_channel(
                target, options=_channel_options(target) or None)
        self._pin_checked = False
        self._pin_lock = threading.Lock()
        self._stub = qsc_pb2_grpc.PublicAPIStub(self._channel)
        self._chain_id: bytes | None = None
        self._last_nonce: dict[bytes, int] = {}
        self.nonce_path = Path(nonce_path) if nonce_path else None
        if self.nonce_path and self.nonce_path.exists():
            try:
                saved = json.loads(self.nonce_path.read_text())
                self._last_nonce = {
                    bytes.fromhex(k): int(v) for k, v in saved.items()}
            except Exception:
                self._last_nonce = {}
        self._scan_next: dict[str, int] = {}
        self._status_cache: dict[str, QscLockInfo] = {}
        self._records: dict[str, "qsc_pb2.TimelockRecord"] = {}
        self._cache_lock = threading.Lock()
        # Held only while a nonce is assigned/reserved and the tx is
        # pushed, never across the confirmation wait (H4), so one stuck
        # tx does not block settlements for other swaps from this key.
        self._tx_lock = threading.RLock()

    # ---- node state -------------------------------------------------
    def _rpc(self, method, request):
        """Call one public RPC and retry when the node rate-limits us."""
        for attempt in range(6):
            try:
                return method(request, timeout=self.timeout)
            except grpc.RpcError as exc:
                if (exc.code() != grpc.StatusCode.RESOURCE_EXHAUSTED
                        or attempt == 5):
                    raise
                time.sleep(0.3 * (attempt + 1))

    def _raw_node_info(self):
        return self._rpc(self._stub.GetNodeState,
                         qsc_pb2.GetNodeStateReq()).info

    def _ensure_chain_pinned(self) -> None:
        """Verify configured genesis/network/chain pins (H5).

        Runs once, before any node answer is trusted, when a pin is
        configured or required. With no pin and no requirement
        (devnet/sepolia defaults) this is a no-op and chain_id()
        keeps its previous node-derived behaviour.
        """
        if self._pin_checked:
            return
        pinned = (self.expected_network_id
                  or self.expected_genesis_hash
                  or self.expected_chain_id)
        if not pinned and not self.require_chain_pin:
            self._pin_checked = True
            return
        with self._pin_lock:
            if self._pin_checked:
                return
            if not pinned:
                raise RuntimeError(
                    "QSC chain identity is not pinned in config "
                    "(qsc_expected_network_id / "
                    "qsc_expected_genesis_hash / "
                    "qsc_expected_chain_id); refusing to trust a "
                    "mainnet node whose genesis was never pinned. "
                    "Fill at least one pin from a trusted source.")
            info = self._raw_node_info()
            block = self._rpc(
                self._stub.GetBlockByNumber,
                qsc_pb2.GetBlockByNumberReq(block_number=0)).block
            network_id = getattr(info, "network_id", b"") or b""
            network_text = (network_id if isinstance(network_id, str)
                            else bytes(network_id).decode(
                                "utf-8", "replace"))
            genesis_hash = bytes(block.header.hash_header)
            prev = (network_id.encode()
                    if isinstance(network_id, str)
                    else bytes(network_id))
            if not prev:
                prev = bytes(block.header.hash_header_prev)
            chain_id = prev + genesis_hash
            if self.expected_network_id and \
                    network_text != self.expected_network_id:
                raise RuntimeError(
                    "QSC node network_id mismatch: config pins "
                    f"{self.expected_network_id!r}, node reports "
                    f"{network_text!r}; refusing to trust it")
            if self.expected_genesis_hash and \
                    genesis_hash.hex() != self.expected_genesis_hash:
                raise RuntimeError(
                    "QSC genesis hash mismatch: config pins "
                    f"{self.expected_genesis_hash}, node reports "
                    f"{genesis_hash.hex()}; refusing to trust it")
            if self.expected_chain_id and \
                    chain_id.hex() != self.expected_chain_id:
                raise RuntimeError(
                    "QSC chain id mismatch: config pins "
                    f"{self.expected_chain_id}, node reports "
                    f"{chain_id.hex()}; refusing to trust it")
            self._chain_id = chain_id
            self._pin_checked = True

    def node_info(self):
        self._ensure_chain_pinned()
        return self._raw_node_info()

    def height(self) -> int:
        return int(self.node_info().block_height)

    def base_fee(self) -> int:
        return int(getattr(self.node_info(), "base_fee", 0) or 0)

    def claim_fee_estimate(self) -> int:
        """QSC fee upper bound for one taker ClaimTimelock tx."""
        return max(0, self.base_fee() * TAKER_CLAIM_TX_BYTES)

    def chain_id(self) -> bytes:
        self._ensure_chain_pinned()
        if self._chain_id is None:
            # Same rule as qsc.core.chainid: network id (genesis prev hash from
            # config) + genesis block hash. The node reports the config value as
            # network_id; the genesis block field can differ on a devnet.
            # When a pin is configured _ensure_chain_pinned has already
            # verified this value against it; unpinned profiles derive
            # it from the node as before.
            info = self._raw_node_info()
            block = self._rpc(
                self._stub.GetBlockByNumber,
                qsc_pb2.GetBlockByNumberReq(block_number=0)).block
            network_id = getattr(info, "network_id", b"") or b""
            prev = (network_id.encode() if isinstance(network_id, str)
                    else bytes(network_id))
            if not prev:
                prev = bytes(block.header.hash_header_prev)
            self._chain_id = prev + bytes(block.header.hash_header)
        return self._chain_id

    def address_state(self, address: bytes):
        self._ensure_chain_pinned()
        return self._rpc(
            self._stub.GetAddressState,
            qsc_pb2.GetAddressStateReq(address=bytes(address))).state

    def balance(self, address: bytes) -> int:
        return int(self.address_state(address).balance)

    # ---- build / sign / push ---------------------------------------
    def _save_nonces(self) -> None:
        if not self.nonce_path:
            return
        try:
            self.nonce_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.nonce_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(
                {addr.hex(): nonce
                 for addr, nonce in self._last_nonce.items()}, indent=2))
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.nonce_path)
        except OSError:
            pass

    def _reserve_nonce(self, address: bytes, nonce: int) -> None:
        """Keep the highest nonce sent from an address, also across restarts."""
        old = self._last_nonce.get(address)
        if old is None or int(nonce) > old:
            self._last_nonce[address] = int(nonce)
            self._save_nonces()

    def _release_nonce(self, address: bytes, old: int | None) -> None:
        """Drop a nonce reservation after a clear node rejection."""
        if old is None:
            self._last_nonce.pop(address, None)
        else:
            self._last_nonce[address] = old
        self._save_nonces()

    def _tx_known(self, txhash_hex: str, wait: float = 0.0) -> bool:
        """True when the node has this tx in its pool or in a block.

        With ``wait`` > 0, poll for that many seconds: the node can accept a
        tx before the transaction index shows it.
        """
        deadline = time.time() + max(0.0, float(wait))
        while True:
            try:
                resp = self.get_transaction(txhash_hex)
                tx = getattr(resp, "tx", None)
                if tx is not None and bytes(tx.transaction_hash):
                    return True
            except Exception:
                pass
            if time.time() >= deadline:
                return False
            time.sleep(min(0.2, max(0.05, deadline - time.time())))

    def _push(self, tx: Transaction) -> str:
        txhash = bytes(tx.txhash).hex()
        addr = bytes(tx.addr_from)
        nonce = int(tx.pbdata.nonce)
        # Reserve the nonce before sending: a lost reply does not prove the
        # node dropped the tx. Drop the reservation only on a clear reject.
        old_nonce = self._last_nonce.get(addr)
        self._reserve_nonce(addr, nonce)
        try:
            resp = self._rpc(
                self._stub.PushTransaction,
                qsc_pb2.PushTransactionReq(transaction_signed=tx.pbdata))
        except grpc.RpcError:
            # The node may have accepted the tx before the reply was lost.
            if self._tx_known(txhash, wait=1.0):
                return txhash
            raise
        code = qsc_pb2.PushTransactionResp.ResponseCode.Name(resp.error_code)
        if code != "SUBMITTED":
            # A retry can replay an accepted tx; the node then answers with a
            # duplicate / already-in-pool error. Treat that as accepted even
            # if the index does not show the tx yet. Other errors wait briefly
            # and check the tx hash once more before rejecting.
            desc = str(getattr(resp, "error_description", "") or "").lower()
            duplicate = any(word in desc for word in (
                "already", "duplicate", "in pool", "known"))
            if duplicate or self._tx_known(txhash, wait=1.0):
                return txhash
            self._release_nonce(addr, old_nonce)
            raise QscRejectedError(
                f"QSC node rejected tx: {code}: {resp.error_description}",
                code)
        return txhash

    def _push_confirmed(self, tx: Transaction,
                        confirmations: int | None = None) -> str:
        """Push a tx (nonce reserved under _tx_lock) and wait for depth.

        The wait happens outside _tx_lock (H4): txs are pushed in nonce
        order under the lock, so the pool never sees a later nonce ahead
        of an earlier one from this client, but a slow confirmation does
        not block other swaps' settlements.
        """
        with self._tx_lock:
            txhash = self._push(tx)
        return self._wait_pushed(txhash, confirmations=confirmations)

    def _wait_pushed(self, txhash: str,
                     confirmations: int | None = None) -> str:
        """Wait for a pushed tx to confirm; never holds _tx_lock (H4)."""
        try:
            self.wait_tx(txhash, confirmations=confirmations)
        except TimeoutError:
            # The timeout does not prove the node dropped the tx: it can
            # still be in the pool. Keep the nonce reserved so the next tx
            # from this key does not reuse it. Callers recover the tx by hash.
            raise
        return txhash

    def _prepare(self, build_fn, pk: bytes, scheme: str,
                 user_fee: int = 0):
        """Build one unsigned tx and its signable hash for a browser wallet."""
        if scheme not in SCHEMES:
            raise ValueError("unsupported signature scheme: %s" % scheme)
        info = self.node_info()
        height = int(info.block_height) + 1
        base_fee = int(getattr(info, "base_fee", 0) or 0)
        address = address_from_pk(pk)
        state = self.address_state(address)
        nonce = max(int(state.nonce), self._last_nonce.get(bytes(address), 0)) + 1
        chain_id = self.chain_id()
        fee = int(user_fee)
        sig_len = SCHEMES[scheme].SIGNATURE_SIZE
        tx = None
        for _ in range(4):
            tx = build_fn(_PubKey(pk), fee)
            pb = tx.pbdata
            pb.nonce = nonce
            tx.signature_scheme = (scheme_id(scheme)
                                   if height >= scheme_tag_activation_height()
                                   else 0)
            pb.version = tx_version_at(height)
            # Size the fee with a placeholder signature of the real length
            # and the 64-byte transaction hash that submit_signed adds after
            # signing. Both fields count toward tx.size, and after
            # PARAMETER_FIX_ACTIVATION_HEIGHT the miner skips any tx whose
            # fee is below base_fee * size (as "free"), so a fee sized
            # without them never gets mined.
            pb.signature = b"\x00" * sig_len
            pb.transaction_hash = b"\x00" * 64
            tx = _fresh_tx(tx)
            needed = base_fee * int(tx.size)
            if fee >= needed:
                break
            fee = needed
        tx.pbdata.signature = b""
        tx.pbdata.transaction_hash = b""
        tx = _fresh_tx(tx)
        return tx, tx.get_signable_hash(chain_id), chain_id

    @staticmethod
    def _request(tx, signable, chain_id=b"") -> dict:
        # H8: chain_id lets the browser recompute the signable hash
        # from the decoded transaction and refuse to sign a hash that
        # does not commit to exactly that transaction. A wrong
        # chain_id only makes the signature invalid on the real
        # chain; it cannot redirect the signed payload.
        return {
            "tx": base64.b64encode(
                tx.pbdata.SerializeToString()).decode("ascii"),
            "hash": signable.hex(),
            "chain_id": bytes(chain_id).hex(),
            "nonce": int(tx.nonce),
            "fee": int(tx.fee),
            "size": int(tx.size),
        }

    def prepare_create_lock(self, pk: bytes, scheme: str, beneficiary: bytes,
                            amount: int, unlock_height: int,
                            refund_height: int, secret_hash: bytes,
                            fee: int = 0) -> dict:
        tx, signable, chain_id = self._prepare(
            lambda k, f: _build_create(k, beneficiary, amount, unlock_height,
                                       refund_height, secret_hash, f),
            pk, scheme, fee)
        return self._request(tx, signable, chain_id)

    def prepare_claim_lock(self, pk: bytes, scheme: str, lock_id_hex: str,
                           record_b64: str, secret: bytes,
                           fee: int = 0) -> dict:
        record = qsc_pb2.TimelockRecord()
        record.ParseFromString(base64.b64decode(record_b64))
        lock_id = bytes.fromhex(lock_id_hex)
        tx, signable, chain_id = self._prepare(
            lambda k, f: _build_claim(k, lock_id, record, secret, f),
            pk, scheme, fee)
        return self._request(tx, signable, chain_id)

    def prepare_refund_lock(self, pk: bytes, scheme: str, lock_id_hex: str,
                            record_b64: str, fee: int = 0) -> dict:
        record = qsc_pb2.TimelockRecord()
        record.ParseFromString(base64.b64decode(record_b64))
        lock_id = bytes.fromhex(lock_id_hex)
        tx, signable, chain_id = self._prepare(
            lambda k, f: _build_refund(k, lock_id, record, f),
            pk, scheme, fee)
        return self._request(tx, signable, chain_id)

    def submit_signed(self, tx_b64: str, signature_hex: str,
                      confirmations: int | None = None
                      ) -> tuple[str, Transaction]:
        """Attach a browser signature to a prepared tx, push and confirm it.

        Only the known-check/nonce-reserve/push runs under _tx_lock; the
        confirmation wait is outside it (H4).
        """
        pb = qsc_pb2.Transaction()
        pb.ParseFromString(base64.b64decode(tx_b64))
        tx = Transaction.from_pbdata(pb)
        pb.signature = bytes.fromhex(signature_hex)
        tx = _fresh_tx(tx)
        pb.transaction_hash = tx.generate_txhash(self.chain_id())
        tx = _fresh_tx(tx)
        txhash = bytes(tx.txhash).hex()
        with self._tx_lock:
            if self._tx_known(txhash):
                # An earlier attempt already delivered this tx. Wait for it
                # instead of pushing a second copy.
                self._reserve_nonce(bytes(tx.addr_from), int(tx.pbdata.nonce))
            else:
                txhash = self._push(tx)
        self._wait_pushed(txhash, confirmations=confirmations)
        return txhash, tx

    def find_create_lock_tx(self, sender: bytes, beneficiary: bytes,
                            amount: int, secret_hash: bytes
                            ) -> tuple[str, str] | None:
        """Find a create_timelock tx of this sender in the node index.

        Returns (lock_id_hex, record_b64) or None. Used to recover a QSC lock
        that landed on chain after its reply was lost.
        """
        self._ensure_chain_pinned()
        try:
            for item in self._address_txs(bytes(sender)):
                tx = Transaction.from_pbdata(item.tx)
                if getattr(tx, "type", None) != "create_timelock":
                    continue
                if bytes(tx.beneficiary) != bytes(beneficiary):
                    continue
                if int(tx.amount) != int(amount):
                    continue
                if bytes(tx.secret_hash) != bytes(secret_hash):
                    continue
                if len(bytes(tx.txhash)) != 32:
                    tx.pbdata.transaction_hash = tx.generate_txhash()
                return self.lock_record_from_tx(tx)
        except Exception:
            return None
        return None

    def fetch_create_lock(self, lock_id_hex: str) -> QscCreateLock | None:
        """Fetch and parse the on-chain create_timelock tx for a lock id.

        Returns None (fail closed) when the tx is unknown, shallower than
        the configured confirmation depth, is not a create_timelock, or
        its stored hash does not match the requested id. Callers must verify the returned record
        fields against the agreed swap instead of trusting a record blob
        supplied by the counterparty.
        """
        try:
            lock_id = bytes.fromhex(str(lock_id_hex).strip().lower())
        except (ValueError, TypeError):
            return None
        if len(lock_id) not in (32, 64):
            return None
        resp = self.get_transaction(lock_id.hex())
        confirmations = int(getattr(resp, "confirmations", 0) or 0)
        if confirmations < max(1, int(self.confirmations)):
            # Counterparty lock not deep enough yet (H1): callers must
            # wait, not lock a counterleg or reveal a secret against it.
            return None
        pb_tx = getattr(resp, "tx", None)
        if pb_tx is None or not bytes(getattr(pb_tx, "transaction_hash",
                                              b"") or b""):
            return None
        tx = Transaction.from_pbdata(pb_tx)
        if getattr(tx, "type", None) != "create_timelock":
            return None
        if bytes(tx.txhash) != lock_id:
            return None
        found_id, record_b64 = self.lock_record_from_tx(tx)
        if found_id != lock_id.hex():
            return None
        return QscCreateLock(record_b64=record_b64,
                             confirmations=confirmations,
                             block_number=int(
                                 getattr(resp, "block_number", 0) or 0))

    def lock_record_from_tx(self, tx) -> tuple[str, str]:
        """Build the lock id and serialized record for a confirmed create tx."""
        escrow_height = (pos.KECCAK512_ACTIVATION_HEIGHT
                         if int(tx.version) >= 2 else None)
        escrow = timelock.escrow_address(bytes(tx.txhash), height=escrow_height)
        if len(escrow) != 64:
            raise RuntimeError(
                "QSC_node timelock.escrow_address() returned %d bytes; "
                "expected a 64-byte address. Update QSC_node." % len(escrow))
        record = qsc_pb2.TimelockRecord(
            timelock=bytes(tx.txhash), sender=tx.addr_from,
            beneficiary=bytes(tx.beneficiary), escrow=bytes(escrow),
            amount=int(tx.amount), unlock_height=int(tx.unlock_height),
            refund_height=int(tx.refund_height),
            secret_hash=bytes(tx.secret_hash))
        return bytes(tx.txhash).hex(), base64.b64encode(
            record.SerializeToString(deterministic=True)).decode("ascii")

    def _finalize(self, build_fn, key: KeyPair, user_fee: int = 0) -> Transaction:
        info = self.node_info()
        height = int(info.block_height) + 1
        base_fee = int(getattr(info, "base_fee", 0) or 0)
        state = self.address_state(key.address)
        address = bytes(key.address)
        # The node's address state changes only after a tx is mined. Count our
        # own pushed txs so a second tx (e.g. lock then gas top-up) gets the
        # next nonce instead of colliding with the first.
        nonce = max(int(state.nonce), self._last_nonce.get(address, 0)) + 1
        chain_id = self.chain_id()
        fee = int(user_fee)
        tx = None
        for _ in range(4):
            tx = build_fn(fee)
            tx.pbdata.nonce = nonce
            tx = sign_tx(tx, key, height, chain_id)
            needed = base_fee * int(tx.size)
            if fee >= needed:
                return tx
            fee = needed
        return tx

    def _finalize_push(self, build_fn, key: KeyPair, user_fee: int = 0,
                       check=None):
        """Assign a nonce, sign and push atomically; return (tx, txhash).

        _finalize reads the reserved-nonce table, so it must run under
        _tx_lock together with _push (which reserves the nonce) or two
        concurrent swaps could take the same nonce. The confirmation wait
        is the caller's job, outside the lock (H4).
        """
        with self._tx_lock:
            tx = self._finalize(build_fn, key, user_fee)
            if check is not None:
                check(tx)
            txhash = self._push(tx)
        return tx, txhash

    def create_lock(self, key: KeyPair, beneficiary: bytes, amount: int,
                    unlock_height: int, refund_height: int, secret_hash: bytes,
                    fee: int = 0) -> tuple[str, str]:
        """Create a timelock. Returns (lock_txhash_hex, record_b64)."""
        escrow_box = {}

        def check_escrow(tx):
            # The escrow must be a normal 64-byte account address at every
            # height; check before pushing so a bad lock is never sent.
            escrow_height = (pos.KECCAK512_ACTIVATION_HEIGHT
                             if int(tx.version) >= 2 else None)
            escrow = timelock.escrow_address(bytes(tx.txhash),
                                             height=escrow_height)
            if len(escrow) != 64:
                raise RuntimeError(
                    "QSC_node timelock.escrow_address() returned %d bytes; "
                    "expected a 64-byte address. Update QSC_node." % len(escrow))
            escrow_box["escrow"] = escrow

        tx, lock_id = self._finalize_push(
            lambda f: _build_create(key, beneficiary, amount, unlock_height,
                                    refund_height, secret_hash, f),
            key, fee, check=check_escrow)
        self._wait_pushed(lock_id)
        record = qsc_pb2.TimelockRecord(
            timelock=bytes(tx.txhash), sender=tx.addr_from,
            beneficiary=bytes(tx.beneficiary), escrow=escrow_box["escrow"],
            amount=int(tx.amount), unlock_height=int(tx.unlock_height),
            refund_height=int(tx.refund_height),
            secret_hash=bytes(tx.secret_hash))
        return lock_id, base64.b64encode(
            record.SerializeToString(deterministic=True)).decode("ascii")

    def claim_lock(self, key: KeyPair, lock_id_hex: str, record_b64: str,
                   secret: bytes, fee: int = 0) -> str:
        record = qsc_pb2.TimelockRecord()
        record.ParseFromString(base64.b64decode(record_b64))
        lock_id = bytes.fromhex(lock_id_hex)
        _tx, txhash = self._finalize_push(
            lambda f: _build_claim(key, lock_id, record, secret, f),
            key, fee)
        return self._wait_pushed(txhash)

    def refund_lock(self, key: KeyPair, lock_id_hex: str, record_b64: str,
                    fee: int = 0) -> str:
        record = qsc_pb2.TimelockRecord()
        record.ParseFromString(base64.b64decode(record_b64))
        lock_id = bytes.fromhex(lock_id_hex)
        _tx, txhash = self._finalize_push(
            lambda f: _build_refund(key, lock_id, record, f), key, fee)
        return self._wait_pushed(txhash)

    def transfer(self, key: KeyPair, to_address: bytes, amount: int,
                 fee: int = 0) -> str:
        _tx, txhash = self._finalize_push(
            lambda f: _build_transfer(key, to_address, amount, f), key, fee)
        return self._wait_pushed(txhash)

    # ---- reads ------------------------------------------------------
    def get_transaction(self, txhash_hex: str):
        self._ensure_chain_pinned()
        return self._rpc(
            self._stub.GetTransaction,
            qsc_pb2.GetTransactionReq(tx_hash=bytes.fromhex(txhash_hex)))

    def check_settle_tx(self, tx_hash: str, lock_id_hex: str,
                        record_b64: str, kind: str,
                        expected_from_hex: str) -> dict:
        """Verify a QSC claim/refund tx's contents (M3), or raise.

        The tx must be mined, be a claim_timelock/refund_timelock for
        exactly this lock, be signed by the expected party
        (beneficiary for a claim, sender for a refund), embed a lock
        record identical to the canonical one, and (claim) carry a
        secret hashing to the lock's secret_hash. Returns
        confirmations/block_number/secret_hex; depth is reported for
        the engine to enforce, not enforced here.
        """
        try:
            lock_id = bytes.fromhex(str(lock_id_hex).strip().lower())
            expected_from = bytes.fromhex(
                str(expected_from_hex).strip().lower())
        except (ValueError, TypeError):
            raise ValueError("invalid QSC lock or address")
        record = decode_lock_record(record_b64)
        if bytes(record.timelock) != lock_id:
            raise ValueError("QSC lock record does not match the lock id")
        resp = self.get_transaction(tx_hash)
        pb_tx = getattr(resp, "tx", None)
        if pb_tx is None or not bytes(
                getattr(pb_tx, "transaction_hash", b"") or b""):
            raise ValueError("QSC settle transaction not found")
        if bytes(pb_tx.transaction_hash).hex() != \
                str(tx_hash).strip().lower().removeprefix("0x"):
            raise ValueError("QSC settle transaction hash does not match")
        tx = Transaction.from_pbdata(pb_tx)
        want_type = "claim_timelock" if kind == "claim" \
            else "refund_timelock"
        if getattr(tx, "type", None) != want_type:
            raise ValueError(f"QSC transaction is not a {kind}")
        if bytes(tx.timelock_id) != lock_id:
            raise ValueError("QSC settle transaction is for another lock")
        if bytes(tx.addr_from) != expected_from:
            raise ValueError("QSC settle transaction sender does not match")
        embedded = tx.record
        for field in ("timelock", "sender", "beneficiary", "escrow",
                      "secret_hash"):
            if bytes(getattr(embedded, field)) != \
                    bytes(getattr(record, field)):
                raise ValueError(
                    f"QSC settle transaction record {field} mismatch")
        for field in ("amount", "unlock_height", "refund_height"):
            if int(getattr(embedded, field)) != int(getattr(record, field)):
                raise ValueError(
                    f"QSC settle transaction record {field} mismatch")
        secret_hex = None
        if kind == "claim":
            secret = bytes(tx.secret)
            want_hash = bytes(record.secret_hash)
            actual = (sha256_bytes(secret) if len(want_hash) == 32
                      else keccak512_bytes(secret))
            if not secret or actual != want_hash:
                raise ValueError(
                    "QSC claim secret does not match the lock hashlock")
            secret_hex = secret.hex()
        return {
            "confirmations": int(getattr(resp, "confirmations", 0) or 0),
            "block_number": int(getattr(resp, "block_number", 0) or 0),
            "secret_hex": secret_hex,
        }

    def spend_secret(self, tx_hash: str,
                     lock_id_hex: str) -> str | None:
        """Secret revealed by a claim tx, or None (M4 recovery)."""
        try:
            resp = self.get_transaction(tx_hash)
            pb_tx = getattr(resp, "tx", None)
            if pb_tx is None:
                return None
            tx = Transaction.from_pbdata(pb_tx)
            if getattr(tx, "type", None) != "claim_timelock":
                return None
            if bytes(tx.timelock_id).hex() != \
                    str(lock_id_hex).strip().lower():
                return None
            secret = bytes(tx.secret)
            return secret.hex() if secret else None
        except Exception:
            return None

    def wait_tx(self, txhash_hex: str, timeout: float = 900.0,
                poll: float = 1.0,
                confirmations: int | None = None) -> int:
        need = self.confirmations if confirmations is None \
            else int(confirmations)
        deadline = time.time() + timeout
        while True:
            resp = self.get_transaction(txhash_hex)
            if resp.confirmations >= max(1, need):
                return int(resp.block_number)
            if time.time() >= deadline:
                raise TimeoutError(f"QSC tx {txhash_hex} not confirmed in {timeout}s")
            time.sleep(poll)

    def _address_txs(self, address: bytes, stop_height: int | None = None,
                     per_page: int = 100):
        """Yield address transactions until the creation height or the end.

        Pages are newest first. Do not stop at a fixed page count: a busy
        address can push a claim or refund to a later page.
        """
        page = 1
        while True:
            resp = self._rpc(
                self._stub.GetTransactionsByAddress,
                qsc_pb2.GetTransactionsByAddressReq(
                    address=bytes(address), item_per_page=per_page,
                    page_number=page))
            detail = list(resp.transactions_detail)
            if not detail:
                return
            for item in detail:
                if stop_height is not None and \
                        int(item.block_number) < int(stop_height):
                    return
                yield item
            if len(detail) < per_page:
                return
            page += 1

    def _find_timelock_spend(self, lock_id: bytes, sender: bytes,
                             beneficiary: bytes, creation_height: int = 0):
        """Find a claim (under the beneficiary) or refund (under the sender).

        The node indexes timelock spends by address, so this needs no block
        scan and does not use the rate-limited block endpoints.
        """
        stop = int(creation_height) or None
        bad_index = False
        for address in (beneficiary, sender):
            try:
                for item in self._address_txs(address, stop_height=stop):
                    tx = Transaction.from_pbdata(item.tx)
                    kind = getattr(tx, "type", None)
                    if kind == "claim_timelock" and \
                            bytes(tx.timelock_id) == lock_id:
                        return QscLockInfo("claimed", int(item.block_number),
                                           bytes(tx.secret).hex(),
                                           _tx_hash_hex(item.tx, tx))
                    if kind == "refund_timelock" and \
                            bytes(tx.timelock_id) == lock_id:
                        return QscLockInfo("refunded", int(item.block_number),
                                           None, _tx_hash_hex(item.tx, tx))
            except Exception:
                # One address index can miss a tx entry. Check the other
                # address, then scan blocks below.
                bad_index = True
                continue
        if bad_index and creation_height:
            return self._scan_spend(lock_id, int(creation_height))
        return None

    def _scan_spend(self, lock_id: bytes, creation_height: int):
        """Find a claim or refund of a lock by scanning blocks."""
        start = max(1, int(creation_height))
        tip = self.height()
        for number in range(start, tip + 1):
            block = self._rpc(
                self._stub.GetBlockByNumber,
                qsc_pb2.GetBlockByNumberReq(block_number=number)).block
            for pbtx in block.transactions:
                tx = Transaction.from_pbdata(pbtx)
                kind = getattr(tx, "type", None)
                if kind == "claim_timelock" and \
                        bytes(tx.timelock_id) == lock_id:
                    return QscLockInfo("claimed", number,
                                       bytes(tx.secret).hex(),
                                       _tx_hash_hex(pbtx, tx))
                if kind == "refund_timelock" and \
                        bytes(tx.timelock_id) == lock_id:
                    return QscLockInfo("refunded", number, None,
                                       _tx_hash_hex(pbtx, tx))
        return None

    def _terminal(self, key: str, info: QscLockInfo) -> QscLockInfo:
        """Report a claimed/refunded spend with its confirmation depth.

        The status is reported immediately (settlement must not wait: the
        secret is already revealed), but it is only cached once the spend
        reaches the configured depth, so a reorg before then is seen on
        the next poll instead of a stale terminal status being served
        forever.
        """
        try:
            tip = self.height()
            info.confirmations = max(0, tip - int(info.block_number) + 1)
        except Exception:
            info.confirmations = None
        if info.confirmations is not None and \
                info.confirmations >= max(1, int(self.confirmations)):
            with self._cache_lock:
                self._status_cache[key] = info
        return info

    def lock_status(self, lock_id_hex: str, from_height: int | None = None,
                    record_b64: str | None = None) -> QscLockInfo:
        """Return the lock status and, for a claim, the revealed secret.

        With the lock record (the normal case) this uses the node's address
        transaction index. Without it, blocks are scanned from the creation
        block, once per lock, with the scan position cached between calls.
        The public block endpoints are rate-limited, so avoid that path.

        "open" requires the create tx to have reached the configured
        confirmation depth; shallower is "pending" (H1), so no caller
        locks a counterleg or reveals a secret against a reorg-able lock.
        """
        self._ensure_chain_pinned()
        key = lock_id_hex.lower()
        with self._cache_lock:
            cached = self._status_cache.get(key)
        if cached is not None:
            return cached
        lock_id = bytes.fromhex(lock_id_hex)
        create = self.get_transaction(lock_id_hex)
        create_depth = int(getattr(create, "confirmations", 0) or 0)
        if create_depth < max(1, int(self.confirmations)):
            return QscLockInfo("pending", int(create.block_number or 0),
                               confirmations=create_depth)
        with self._cache_lock:
            record = self._records.get(key)
        if record is None and record_b64:
            record = decode_lock_record(record_b64)
            with self._cache_lock:
                self._records[key] = record
        if record is not None:
            info = self._find_timelock_spend(
                lock_id, bytes(record.sender), bytes(record.beneficiary),
                int(create.block_number))
            if info is not None:
                return self._terminal(key, info)
            return QscLockInfo("open", int(create.block_number),
                               confirmations=create_depth)
        # A claim or refund can only land at or after the creation block.
        start = max(int(create.block_number), int(from_height or 0))
        if start <= 0:
            start = 1
        with self._cache_lock:
            start = max(start, self._scan_next.get(key, start))
        tip = self.height()
        for number in range(start, tip + 1):
            block = self._rpc(
                self._stub.GetBlockByNumber,
                qsc_pb2.GetBlockByNumberReq(block_number=number)).block
            for pbtx in block.transactions:
                tx = Transaction.from_pbdata(pbtx)
                if getattr(tx, "type", None) == "claim_timelock" and \
                        bytes(tx.timelock_id) == lock_id:
                    return self._terminal(key, QscLockInfo(
                        "claimed", number, bytes(tx.secret).hex(),
                        _tx_hash_hex(pbtx, tx)))
                if getattr(tx, "type", None) == "refund_timelock" and \
                        bytes(tx.timelock_id) == lock_id:
                    return self._terminal(key, QscLockInfo(
                        "refunded", number, None, _tx_hash_hex(pbtx, tx)))
        with self._cache_lock:
            self._scan_next[key] = tip + 1
        return QscLockInfo("open", int(create.block_number),
                           confirmations=create_depth)


def build_qsc_chain(cfg, nonce_path=None) -> QscChain:
    """QscChain from a network profile, with H5 pins/TLS applied."""
    production = bool(getattr(cfg, "production", False)) or \
        str(getattr(cfg, "name", "")).lower() == "mainnet" or \
        int(getattr(cfg, "eth_chain_id", 0) or 0) == 1
    return QscChain(
        cfg.qsc_node, cfg.qsc_keccak512_height, cfg.qsc_confirmations,
        nonce_path=nonce_path,
        expected_network_id=getattr(cfg, "qsc_expected_network_id", ""),
        expected_genesis_hash=getattr(
            cfg, "qsc_expected_genesis_hash", ""),
        expected_chain_id=getattr(cfg, "qsc_expected_chain_id", ""),
        require_chain_pin=bool(
            getattr(cfg, "require_qsc_chain_pin", False)),
        tls=bool(getattr(cfg, "qsc_grpc_tls", False)),
        tls_ca_file=getattr(cfg, "qsc_grpc_tls_ca_file", ""),
        tls_server_name=getattr(cfg, "qsc_grpc_tls_server_name", ""),
        allow_insecure_grpc=bool(
            getattr(cfg, "qsc_allow_insecure_grpc", False)),
        production=production)


def decode_lock_record(record_b64: str) -> qsc_pb2.TimelockRecord:
    record = qsc_pb2.TimelockRecord()
    record.ParseFromString(base64.b64decode(record_b64))
    return record


def qsc_address(text: str) -> bytes:
    return address_from_string(text)


def qsc_address_text(address: bytes) -> str:
    return address_to_string(address)
