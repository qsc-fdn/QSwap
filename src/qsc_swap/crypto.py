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


def qsc_secret_hash(secret: bytes, height: int | None = None,
                    keccak512_height: int = 0) -> bytes:
    """QSC timelock secret hash for a lock created at ``height``.

    QSC uses SHA-256 below its Keccak-512 fork height and Keccak-512 at or
    above it. Pass ``height=None`` only for a post-fork lock.
    """
    if height is None or int(height) >= int(keccak512_height):
        return keccak512_bytes(secret)
    return sha256_bytes(secret)


def qsc_hash_rule(height: int, keccak512_height: int) -> str:
    return "keccak512" if int(height) >= int(keccak512_height) else "sha256"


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


def hash_link_rule(height: int, keccak512_height: int) -> str:
    """How two hashlocks can be linked at the QSC lock height.

    Before the Keccak-512 fork both chains use SHA-256, so equal hashes prove
    one secret. After the fork QSC uses Keccak-512 and Ethereum uses SHA-256;
    the responder cannot check the link without the secret.
    """
    return qsc_hash_rule(height, keccak512_height)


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
