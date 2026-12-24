"""Local swap record storage. The secret lives here until settlement."""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class SwapRecord:
    id: str                         # hashlock hex (Ethereum SHA-256 hashlock)
    direction: str                  # eth_to_qsc | qsc_to_eth
    role: str                       # initiator | responder
    secret_hex: str
    hash_eth_hex: str
    hash_qsc_hex: str
    amount_eth_wei: int             # base units of the ETH-side asset
    amount_qsc_shor: int
    taker_eth: str
    maker_eth: str
    taker_qsc: str
    maker_qsc: str
    qsc_unlock_height: int
    qsc_refund_height: int
    eth_timeout: int
    eth_token: str = "0x" + "0" * 40  # ERC-20 address, or zero for native ETH
    eth_asset: str = "ETH"
    eth_decimals: int = 18
    status: str = "created"
    qsc_lock_tx: str | None = None
    qsc_lock_record_b64: str | None = None
    qsc_claim_tx: str | None = None
    qsc_refund_tx: str | None = None
    eth_lock_tx: str | None = None
    eth_lock_raw: str | None = None
    eth_lock_rebroadcast_at: int = 0
    eth_lock_checked_at: int = 0
    eth_claim_tx: str | None = None
    eth_refund_tx: str | None = None
    gas_topup_tx: str | None = None
    gas_topup_skipped: bool = False
    qsc_lock_unconfirmed: bool = False
    events: list = field(default_factory=list)
    created_at: int = field(default_factory=lambda: int(time.time()))

    @property
    def secret(self) -> bytes:
        return bytes.fromhex(self.secret_hex)

    def note(self, text: str) -> None:
        self.events.append({"at": int(time.time()), "text": text})


class SwapStore:
    def __init__(self, directory: str | os.PathLike):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass

    def _path(self, swap_id: str) -> Path:
        return self.dir / f"{swap_id}.json"

    def save(self, record: SwapRecord) -> None:
        p = self._path(record.id)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(record), indent=2))
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)

    def load(self, swap_id: str) -> SwapRecord:
        return SwapRecord(**json.loads(self._path(swap_id).read_text()))

    def list(self) -> list[SwapRecord]:
        return [SwapRecord(**json.loads(p.read_text()))
                for p in sorted(self.dir.glob("*.json"))]

    def delete(self, swap_id: str) -> None:
        try:
            self._path(swap_id).unlink()
        except FileNotFoundError:
            pass
