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
    # Optional per-swap cap in base units (0 = no token-specific cap).
    max_units: int = 0
    # Optional keccak256(runtime code) pins (H5). Empty = not pinned;
    # a configured pin is verified fail-closed before the token/HTLC
    # is trusted. Mainnet profiles set require_htlc_codehash, so an
    # operator must fill these in before real funds move.
    codehash: str = ""
    htlc_codehash: str = ""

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
    # ---- H5: chain identity pinning -------------------------------
    # Expected eth_chainId; 0/None defaults to eth_chain_id at load.
    eth_expected_chain_id: int = 0
    # keccak256(HTLC runtime code) for the htlc3 adapter.
    eth_htlc_codehash: str = ""
    # Mainnet: refuse to trust an HTLC whose codehash is not pinned.
    require_htlc_codehash: bool = False
    # QSC node identity pins. Any subset may be set; every set value
    # is verified against the node. require_qsc_chain_pin (mainnet)
    # refuses to trust a node when none of them is configured.
    qsc_expected_network_id: str = ""
    qsc_expected_genesis_hash: str = ""
    qsc_expected_chain_id: str = ""
    require_qsc_chain_pin: bool = False
    # TLS for the QSC gRPC channel. On a production profile plain
    # gRPC is refused unless qsc_allow_insecure_grpc is explicitly
    # set (e.g. a node on the same host / private network).
    qsc_grpc_tls: bool = False
    qsc_grpc_tls_ca_file: str = ""
    qsc_grpc_tls_server_name: str = ""
    qsc_allow_insecure_grpc: bool = False
    # ---- M6: caps / quote binding ---------------------------------
    # Per-swap caps for maker accepts (0 = uncapped). Defaults in
    # networks.json mirror the web maker's 100k QSC max.
    max_qsc_shor: int = 0
    max_eth_wei: int = 0
    max_open_maker_swaps: int = 0
    # Maker accepts must carry an expected_rate (quoted price).
    require_expected_rate: bool = False
    # Web swap creation must carry a live quote_id.
    require_quote_id: bool = False
    inventory_reservation_ttl_seconds: int = 1800
    # ---- M4: stuck settlement escalation --------------------------
    # Attempts (settle polls that cannot progress) before a recovery
    # probe (e.g. a refund attempt against an "unknown" lock) and
    # before the alert is treated as escalated in logs/views.
    stuck_settle_max_attempts: int = 5

    @property
    def production(self) -> bool:
        """Mainnet profile (real funds), however it was renamed."""
        return (str(self.name or "").strip().lower() == "mainnet"
                or int(self.eth_chain_id or 0) == 1)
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


def _norm_hash(value, what: str, lengths=(32,)) -> str:
    """Normalize a configured hash pin to lowercase hex, or "".

    A malformed pin fails closed at load time instead of being
    silently ignored (which would quietly drop the H5 pin).
    """
    text = str(value or "").strip().lower().removeprefix("0x")
    if not text:
        return ""
    try:
        raw = bytes.fromhex(text)
    except ValueError:
        raise ValueError(f"{what} is not valid hex")
    if len(raw) not in lengths or not any(raw):
        raise ValueError(
            f"{what} must be {'/'.join(str(n) for n in lengths)} "
            "non-zero bytes of hex")
    return text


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
        max_amount = tok.get("max_amount")
        max_units = 0
        if max_amount is not None and str(max_amount) != "":
            max_units = int((Decimal(str(max_amount)) *
                             (Decimal(10) ** decimals))
                            .to_integral_value(rounding="ROUND_DOWN"))
        tokens[symbol.upper()] = EthToken(
            symbol=symbol.upper(), address=str(tok["address"]),
            decimals=decimals, min_units=min_units,
            label=str(tok.get("label") or symbol),
            htlc=str(tok.get("htlc") or ""),
            max_units=max_units,
            codehash=_norm_hash(tok.get("codehash"),
                                f"{symbol} codehash"),
            htlc_codehash=_norm_hash(tok.get("htlc_codehash"),
                                     f"{symbol} htlc_codehash"))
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
        eth_expected_chain_id=int(
            raw.get("eth_expected_chain_id") or raw["eth_chain_id"]),
        eth_htlc_codehash=_norm_hash(raw.get("eth_htlc_codehash"),
                                     "eth_htlc_codehash"),
        require_htlc_codehash=bool(raw.get("require_htlc_codehash")),
        qsc_expected_network_id=str(
            raw.get("qsc_expected_network_id") or ""),
        qsc_expected_genesis_hash=_norm_hash(
            raw.get("qsc_expected_genesis_hash"),
            "qsc_expected_genesis_hash", lengths=(32, 64)),
        qsc_expected_chain_id=_norm_hash(
            raw.get("qsc_expected_chain_id"), "qsc_expected_chain_id",
            lengths=(32, 64, 96, 128)),
        require_qsc_chain_pin=bool(raw.get("require_qsc_chain_pin")),
        qsc_grpc_tls=bool(raw.get("qsc_grpc_tls")),
        qsc_grpc_tls_ca_file=str(raw.get("qsc_grpc_tls_ca_file") or ""),
        qsc_grpc_tls_server_name=str(
            raw.get("qsc_grpc_tls_server_name") or ""),
        qsc_allow_insecure_grpc=bool(raw.get("qsc_allow_insecure_grpc")),
        max_qsc_shor=int(raw.get("max_qsc_shor") or 0),
        max_eth_wei=int(raw.get("max_eth_wei") or 0),
        max_open_maker_swaps=int(raw.get("max_open_maker_swaps") or 0),
        require_expected_rate=bool(raw.get("require_expected_rate")),
        require_quote_id=bool(raw.get("require_quote_id")),
        inventory_reservation_ttl_seconds=int(
            raw.get("inventory_reservation_ttl_seconds") or 1800),
        stuck_settle_max_attempts=max(
            1, int(raw.get("stuck_settle_max_attempts") or 5)),
    )
