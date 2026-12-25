"""Secret and hashlock helpers: one secret, two chain hashes."""
from __future__ import annotations

import hashlib
import math
import os
from dataclasses import dataclass
from decimal import Decimal

from Crypto.Hash import keccak

SHOR_PER_QSC = 10 ** 9
WEI_PER_ETH = 10 ** 18


def generate_secret() -> bytes:
    """32 random bytes, fresh for every swap."""
    return os.urandom(32)


def sha256_bytes(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def keccak512_bytes(data: bytes) -> bytes:
    h = keccak.new(digest_bits=512)
    h.update(data)
    return h.digest()


def eth_hashlock(secret: bytes) -> bytes:
    """Ethereum HTLC hashlock: SHA-256(secret), 32 bytes."""
    return sha256_bytes(secret)


# QSC-Node accepts a 32-byte SHA-256 timelock secret_hash (length-tagged,
# alongside the 64-byte Keccak-512 form) from this activation height
# (SHA256_TIMELOCK_ACTIVATION_HEIGHT on the node side). From then on the
# QSC hashlock can equal the Ethereum SHA-256 hashlock, so the hash link
# is verifiable by equality and no trusted-hash-link opt-in is needed
# (review C1). Config may override/disable it per profile; see config.py.
DEFAULT_SHA256_TIMELOCK_HEIGHT = 12000


def sha256_timelock_active(height: int | None,
                           sha256_timelock_height: int | None,
                           margin_blocks: int = 0) -> bool:
    """True when a lock prepared at ``height`` may use SHA-256.

    The rule is evaluated at lock creation/accept time, not at the
    height the lock eventually lands: heights only move forward, so a
    lock prepared at or above ``activation + margin`` also lands at or
    above activation. The margin (callers pass ``qsc_confirmations``)
    keeps a shallow reorg or a stale height report from putting a
    SHA-256 lock in front of a node that has not activated it yet;
    such a lock would be rejected, never silently mis-hashed. Below
    the threshold callers keep the Keccak-512 rule exactly as before.
    ``None``/0 activation disables the SHA-256 timelock entirely.
    """
    if height is None or not sha256_timelock_height:
        return False
    return int(height) >= int(sha256_timelock_height) + max(
        0, int(margin_blocks))


def qsc_hash_rule(height: int, keccak512_height: int,
                  sha256_timelock_height: int | None = None,
                  margin_blocks: int = 0) -> str:
    """Which hash a QSC lock prepared at ``height`` must carry.

    SHA-256 below the Keccak-512 fork, Keccak-512 from the fork until
    the SHA-256 timelock activation (plus margin), then SHA-256 again
    so it equals the Ethereum hashlock.
    """
    if sha256_timelock_active(height, sha256_timelock_height,
                              margin_blocks):
        return "sha256"
    return "keccak512" if int(height) >= int(keccak512_height) else "sha256"


def cfg_sha256_timelock_height(cfg) -> int | None:
    """Configured SHA-256 timelock activation (default 12000).

    ``None``/0 in the config disables it. A config object without the
    attribute (older test doubles) gets the agreed default.
    """
    value = getattr(cfg, "qsc_sha256_timelock_height",
                    DEFAULT_SHA256_TIMELOCK_HEIGHT)
    if not value:
        return None
    return int(value)


def cfg_qsc_hash_rule(height: int, cfg) -> str:
    """Hash rule at ``height`` for a network config.

    The safety margin is the profile's QSC confirmation depth: the
    SHA-256 rule only starts once activation is that many blocks deep.
    """
    return qsc_hash_rule(
        height, int(cfg.qsc_keccak512_height),
        cfg_sha256_timelock_height(cfg),
        margin_blocks=int(getattr(cfg, "qsc_confirmations", 0) or 0))


def cfg_sha256_timelock_active(height: int | None, cfg) -> bool:
    """True when ``height`` is in the verifiable SHA-256 regime."""
    return sha256_timelock_active(
        height, cfg_sha256_timelock_height(cfg),
        margin_blocks=int(getattr(cfg, "qsc_confirmations", 0) or 0))


def qsc_secret_hash(secret: bytes, height: int | None = None,
                    keccak512_height: int = 0,
                    sha256_timelock_height: int | None = None,
                    margin_blocks: int = 0) -> bytes:
    """QSC timelock secret hash for a lock created at ``height``.

    See qsc_hash_rule for the height regimes. Pass ``height=None``
    only for a post-fork Keccak-512 lock (e.g. checking a revealed
    secret against a stored hash, where callers also accept SHA-256).
    """
    if height is None:
        return keccak512_bytes(secret)
    if qsc_hash_rule(height, keccak512_height, sha256_timelock_height,
                     margin_blocks) == "sha256":
        return sha256_bytes(secret)
    return keccak512_bytes(secret)


def blocks_for_seconds(seconds: int, block_interval: int, margin_blocks: int = 0) -> int:
    if block_interval <= 0:
        raise ValueError("block interval must be positive")
    return int(math.ceil(int(seconds) / float(block_interval))) + int(margin_blocks)


def qsc_to_shor(amount: Decimal | str | float) -> int:
    value = Decimal(str(amount)) * SHOR_PER_QSC
    if value != value.to_integral_value():
        raise ValueError("amount has more than 9 decimal places")
    return int(value)


def shor_to_qsc(shor: int) -> Decimal:
    return Decimal(int(shor)) / SHOR_PER_QSC


def eth_to_wei(amount: Decimal | str | float) -> int:
    value = Decimal(str(amount)) * WEI_PER_ETH
    if value != value.to_integral_value():
        raise ValueError("amount has more than 18 decimal places")
    return int(value)


def wei_to_eth(wei: int) -> Decimal:
    return Decimal(int(wei)) / WEI_PER_ETH


@dataclass
class TimeoutPlan:
    """Heights and unix times for one swap, built from the current QSC height."""
    eth_timeout: int            # unix seconds, Ethereum leg timeout
    qsc_unlock_height: int      # earliest QSC claim height
    qsc_refund_height: int      # QSC sender refund height


def _qsc_unlock_height(qsc_height: int, cfg, t2_seconds: int) -> int:
    """Earliest QSC claim height: about 10 s of blocks, but at least 4 blocks
    and at most half of T2, so the refund window always stays open."""
    interval = cfg.qsc_block_interval
    blocks = max(4, min(
        blocks_for_seconds(10, interval),
        blocks_for_seconds(max(1, int(t2_seconds) // 2), interval)))
    return int(qsc_height) + blocks


def hash_link_rule(height: int, keccak512_height: int,
                   sha256_timelock_height: int | None = None,
                   margin_blocks: int = 0) -> str:
    """How two hashlocks can be linked at the QSC lock height.

    ``"sha256"`` (before the Keccak-512 fork, and again from the
    SHA-256 timelock activation plus margin) means both chains use
    SHA-256, so equal 32-byte hashes prove one secret and the link is
    verifiable. ``"keccak512"`` means QSC uses Keccak-512 while
    Ethereum uses SHA-256; the responder cannot check the link
    without the secret and must not accept it untrusted.
    """
    return qsc_hash_rule(height, keccak512_height,
                         sha256_timelock_height, margin_blocks)


def plan_timeouts_eth_to_qsc(now_unix: int, qsc_height: int, cfg,
                             t2_seconds: int | None = None,
                             t1_seconds: int | None = None) -> TimeoutPlan:
    """User locks ETH first (T1); maker locks QSC second (T2)."""
    t2 = int(t2_seconds or cfg.t2_seconds)
    t1 = int(t1_seconds or cfg.t1_seconds)
    if t1 < 2 * t2:
        raise ValueError("T1 must be at least 2 * T2")
    unlock = _qsc_unlock_height(qsc_height, cfg, t2)
    blocks = blocks_for_seconds(t2, cfg.qsc_block_interval,
                                cfg.qsc_confirm_margin_blocks)
    return TimeoutPlan(
        eth_timeout=int(now_unix) + t1,
        qsc_unlock_height=unlock,
        qsc_refund_height=max(int(qsc_height) + blocks, unlock + 1),
    )


# ---- deadline safety margins (H3) -----------------------------------
# A secret-revealing claim must never be broadcast so close to a deadline
# that it can land (or sit in a mempool, revealing the secret) after the
# counterparty can refund. The margins below are defaults; every one can be
# overridden with an optional config attribute of the same name (read via
# getattr so config.py needs no new fields). Defaults are capped by a
# fraction of the configured timeouts so short-timeout devnet profiles
# (T2=30 s, 1 confirmation) keep working, while production profiles
# (T1=7200 s, T2=3600 s) get at least ten minutes on the ETH side.

ETH_BLOCK_SECONDS = 12


def _cfg_int(cfg, name: str) -> int | None:
    value = getattr(cfg, name, None)
    return None if value is None else int(value)


def slow_qsc_block_seconds(cfg) -> float:
    """Worst-case seconds per QSC block used for deadline estimates.

    QSC blocks can arrive slower than the nominal interval, which stretches
    a height-based claim window in wall-clock time towards (or past) the
    ETH deadline. Default: 1.5x the nominal interval. T1 = 2 * T2 leaves
    limited headroom, so a larger factor must be paired with a larger T1
    or direction-A accepts will (correctly) be refused.
    """
    factor = getattr(cfg, "qsc_block_interval_safety_factor", None)
    factor = 1.5 if factor is None else float(factor)
    if factor < 1.0:
        raise ValueError("qsc_block_interval_safety_factor must be >= 1")
    return float(cfg.qsc_block_interval) * factor


def eth_claim_margin_seconds(cfg) -> int:
    """Refuse an ETH secret-revealing claim this close to the ETH timeout.

    Covers claim inclusion plus the counterparty seeing the reveal and
    settling the other leg. Default max(10 min, 2x the ETH confirmation
    time + 3 min), capped at T2/4 for short-timeout profiles.
    """
    explicit = _cfg_int(cfg, "eth_claim_margin_seconds")
    if explicit is not None:
        return max(0, explicit)
    want = max(600, 2 * int(cfg.eth_confirmations) * ETH_BLOCK_SECONDS + 180)
    cap = max(5, int(getattr(cfg, "t2_seconds", 3600)) // 4)
    return min(want, cap)


def qsc_claim_margin_blocks(cfg) -> int:
    """Refuse a QSC secret-revealing claim this close to the refund height.

    Covers claim inclusion, confirmation depth and a small reorg buffer:
    a claim that only lands at/after the refund height still reveals the
    secret while the counterparty refunds. Default qsc_confirmations + 4
    blocks (at least 5), capped at a quarter of the T2 window in blocks.
    """
    explicit = _cfg_int(cfg, "qsc_claim_margin_blocks")
    if explicit is not None:
        return max(0, explicit)
    want = max(5, int(cfg.qsc_confirmations) + 4)
    window = blocks_for_seconds(int(getattr(cfg, "t2_seconds", 3600)),
                                cfg.qsc_block_interval)
    return min(want, max(2, window // 4))


def eth_settle_margin_seconds(cfg) -> int:
    """Time the counterparty needs to get a settlement claim included on
    Ethereum after seeing a reveal on the QSC side."""
    explicit = _cfg_int(cfg, "eth_settle_margin_seconds")
    if explicit is not None:
        return max(0, explicit)
    want = max(120, int(cfg.eth_confirmations) * ETH_BLOCK_SECONDS)
    cap = max(5, int(getattr(cfg, "t2_seconds", 3600)) // 4)
    return min(want, cap)


def qsc_reveal_eth_margin_seconds(cfg) -> int:
    """Refuse a QSC secret-revealing claim this close to the ETH timeout.

    The QSC claim must be included (up to one slow QSC block) and the maker
    must still be able to claim the ETH leg before it expires. Default at
    least 10 minutes on production profiles, capped at T1/4.
    """
    explicit = _cfg_int(cfg, "qsc_reveal_eth_margin_seconds")
    if explicit is not None:
        return max(0, explicit)
    want = max(600, int(slow_qsc_block_seconds(cfg))
               + eth_settle_margin_seconds(cfg))
    cap = max(5, int(getattr(cfg, "t1_seconds", 7200)) // 4)
    return min(want, cap)


def plan_timeouts_qsc_to_eth(now_unix: int, qsc_height: int, cfg,
                             t2_seconds: int | None = None,
                             t1_seconds: int | None = None) -> TimeoutPlan:
    """User locks QSC first (T1); maker locks ETH second (T2)."""
    t2 = int(t2_seconds or cfg.t2_seconds)
    t1 = int(t1_seconds or cfg.t1_seconds)
    if t1 < 2 * t2:
        raise ValueError("T1 must be at least 2 * T2")
    unlock = _qsc_unlock_height(qsc_height, cfg, t2)
    # One extra minute of blocks: the taker signs the QSC lock after the
    # order is built and the maker needs a worker cycle to accept it. Without
    # it the QSC refund height can fall below the maker's ETH lock check.
    blocks = blocks_for_seconds(t1, cfg.qsc_block_interval,
                                cfg.qsc_confirm_margin_blocks)
    blocks += blocks_for_seconds(60, cfg.qsc_block_interval)
    return TimeoutPlan(
        eth_timeout=int(now_unix) + t2,
        qsc_unlock_height=unlock,
        qsc_refund_height=max(int(qsc_height) + blocks, unlock + 1),
    )
