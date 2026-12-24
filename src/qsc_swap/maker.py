"""Simple first-party maker quotes over HTTP (rate, limits, expiry)."""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer


@dataclass
class Quote:
    pair: str
    qsc_per_eth: float
    min_qsc: float
    max_qsc: float
    min_eth: float
    max_eth: float
    expires_at: int
    maker_qsc: str
    maker_eth: str

    @property
    def expired(self) -> bool:
        return int(time.time()) >= int(self.expires_at)

    def qsc_for_eth(self, eth_amount: float) -> float:
        return eth_amount * self.qsc_per_eth

    def eth_for_qsc(self, qsc_amount: float) -> float:
        return qsc_amount / self.qsc_per_eth


def make_quote(qsc_per_eth: float, min_qsc: float, max_qsc: float,
               maker_qsc: str, maker_eth: str, ttl_seconds: int = 300) -> Quote:
    return Quote(
        pair="QSC/ETH", qsc_per_eth=float(qsc_per_eth),
        min_qsc=float(min_qsc), max_qsc=float(max_qsc),
        min_eth=float(min_qsc) / float(qsc_per_eth),
        max_eth=float(max_qsc) / float(qsc_per_eth),
        expires_at=int(time.time()) + int(ttl_seconds),
        maker_qsc=maker_qsc, maker_eth=maker_eth)


def serve_quote(quote: Quote, host: str = "127.0.0.1", port: int = 8095) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.split("?")[0] not in ("/quote", "/"):
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(asdict(quote)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    HTTPServer((host, int(port)), Handler).serve_forever()


def fetch_quote(url: str, timeout: float = 10.0) -> Quote:
    import requests
    res = requests.get(url, timeout=timeout)
    res.raise_for_status()
    data = res.json()
    quote = Quote(**{k: data[k] for k in Quote.__dataclass_fields__})
    if quote.expired:
        raise ValueError("quote expired")
    return quote
