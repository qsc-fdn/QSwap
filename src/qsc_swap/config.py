"""Network profile loader."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "networks.json"
NATIVE_TOKEN = "0x" + "0" * 40


@dataclass
class EthToken:
    symbol: str
    address: str
    decimals: int
    min_units: int
    label: str = ""
    htlc: str = ""

    def display(self) -> str:
        return self.label or self.symbol


@dataclass
class NetworkConfig:
    name: str
    eth_chain_id: int
    eth_rpc: str
    eth_htlc: str
    eth_confirmations: int
    qsc_node: str
    qsc_block_interval: int
    qsc_keccak512_height: int
    qsc_confirmations: int
    min_eth_wei: int
    min_qsc_shor: int
    t1_seconds: int
    t2_seconds: int
    qsc_confirm_margin_blocks: int
    gas_topup_shor: int
    eth_tokens: dict[str, EthToken] = field(default_factory=dict)
    eth_adapter: str = "htlc3"
    # Height from which QSC-Node accepts a 32-byte SHA-256 timelock
    # secret_hash (SHA256_TIMELOCK_ACTIVATION_HEIGHT). QSwap only uses
    # the SHA-256 rule once this height is qsc_confirmations deep (see
    # crypto.cfg_qsc_hash_rule); then hash_qsc == hash_eth and the hash
    # link is verifiable. None disables it (Keccak-512 forever, with
    # the trusted-hash-link guard unchanged).
    qsc_sha256_timelock_height: int | None = 12000

    def token_by_symbol(self, symbol: str) -> EthToken | None:
        """Configured ERC-20 for an asset symbol, or None for native ETH."""
        if (symbol or "").upper() == "ETH":
            return None
        return self.eth_tokens.get((symbol or "").upper())

    def eth_asset(self, token: str) -> tuple[str, str, int, int]:
        """(symbol, label, decimals, min_units) for an ETH-side token address."""
        addr = str(token or NATIVE_TOKEN).lower()
        if addr == NATIVE_TOKEN:
            return ("ETH", "ETH", 18, int(self.min_eth_wei))
        for symbol, info in self.eth_tokens.items():
            if info.address.lower() == addr:
                return (symbol, info.display(), info.decimals, int(info.min_units))
        raise ValueError(f"unsupported Ethereum token: {token}")


SHA256_TIMELOCK_HEIGHT_ENV = "QSC_SWAP_SHA256_TIMELOCK_HEIGHT"


def _sha256_timelock_height(raw) -> int | None:
    """Activation height from profile JSON / env override.

    Missing means the agreed default (12000). ``null``/0/"none"/"off"
    disables the SHA-256 timelock. The env var
    QSC_SWAP_SHA256_TIMELOCK_HEIGHT wins over the profile, so an
    operator can disable it (or move it with a node change) without
    editing networks.json. Anything else invalid fails closed.
    """
    value = os.environ.get(SHA256_TIMELOCK_HEIGHT_ENV)
    if value is None:
        value = raw.get("qsc_sha256_timelock_height", 12000)
    if value is None or (isinstance(value, str)
                         and value.strip().lower() in ("", "0", "none",
                                                       "off", "false")):
        return None
    try:
        height = int(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"invalid qsc_sha256_timelock_height: {value!r} "
            "(a positive height, or 0/none to disable)")
    if height < 0:
        raise ValueError(
            f"invalid qsc_sha256_timelock_height: {value!r} "
            "(a positive height, or 0/none to disable)")
    return height or None


def load_config(name: str, path: str | os.PathLike | None = None) -> NetworkConfig:
    cfg_path = Path(path or os.environ.get("QSC_SWAP_CONFIG") or DEFAULT_CONFIG)
    data = json.loads(cfg_path.read_text())
    if name not in data:
        raise ValueError(f"unknown network profile: {name} (have {sorted(data)})")
    raw = data[name]
    tokens = {}
    for symbol, tok in (raw.get("eth_tokens") or {}).items():
        decimals = int(tok.get("decimals", 6))
        min_amount = Decimal(str(tok.get("min_amount", "1")))
        min_units = int((min_amount * (Decimal(10) ** decimals))
                        .to_integral_value(rounding="ROUND_DOWN"))
        tokens[symbol.upper()] = EthToken(
            symbol=symbol.upper(), address=str(tok["address"]),
            decimals=decimals, min_units=min_units,
            label=str(tok.get("label") or symbol),
            htlc=str(tok.get("htlc") or ""))
    return NetworkConfig(
        name=name,
        eth_chain_id=int(raw["eth_chain_id"]),
        eth_rpc=str(raw["eth_rpc"]),
        eth_htlc=str(raw["eth_htlc"]),
        eth_confirmations=int(raw["eth_confirmations"]),
        qsc_node=str(raw["qsc_node"]),
        qsc_block_interval=int(raw["qsc_block_interval"]),
        qsc_keccak512_height=int(raw["qsc_keccak512_height"]),
        qsc_confirmations=int(raw["qsc_confirmations"]),
        min_eth_wei=int(raw["min_eth_wei"]),
        min_qsc_shor=int(raw["min_qsc_shor"]),
        t1_seconds=int(raw["t1_seconds"]),
        t2_seconds=int(raw["t2_seconds"]),
        qsc_confirm_margin_blocks=int(raw["qsc_confirm_margin_blocks"]),
        gas_topup_shor=int(raw["gas_topup_shor"]),
        eth_tokens=tokens,
        eth_adapter=str(raw.get("eth_htlc_adapter") or "htlc3").lower(),
        qsc_sha256_timelock_height=_sha256_timelock_height(raw),
    )
