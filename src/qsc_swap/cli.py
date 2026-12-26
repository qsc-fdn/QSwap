"""Command line for the QSC <-> ETH swap MVP."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from decimal import Decimal

from eth_account import Account

from . import __version__
from .config import load_config
from .crypto import (eth_to_wei, qsc_to_shor, shor_to_qsc, wei_to_eth)
from .eth_side import build_eth_htlc
from .maker import fetch_quote, make_quote, serve_quote
from .qsc_side import (build_qsc_chain, generate_qsc_key,
                       load_qsc_key, save_qsc_key)
from .state import SwapStore
from .swap import SwapEngine


def _state_dir(args) -> str:
    return args.state_dir or os.path.expanduser("~/.qsc_swap/state")


def _qsc_key(args):
    if not getattr(args, "qsc_key", None):
        raise SystemExit("--qsc-key is required")
    return load_qsc_key(args.qsc_key)


ETH_KEY_ENV = "QSC_SWAP_ETH_KEY"


def _eth_key(args):
    """ETH signing key from a key file or the environment (M1).

    There is deliberately no ``--eth-key`` argv option: argv is
    visible in ``ps`` output and shell history. Set
    ``QSC_SWAP_ETH_KEY`` (``ETH_PRIVATE_KEY`` is still accepted for
    compatibility) or pass ``--eth-key-file`` pointing at a JSON
    file with a ``private_key`` field, or a file containing only the
    hex key. The key itself is never printed.
    """
    if getattr(args, "eth_key_file", None):
        text = open(args.eth_key_file).read().strip()
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        raw = data.get("private_key") if isinstance(data, dict) else text
        if not raw:
            raise SystemExit("--eth-key-file has no private_key")
        return Account.from_key(str(raw).strip())
    raw = (os.environ.get(ETH_KEY_ENV)
           or os.environ.get("ETH_PRIVATE_KEY"))
    if not raw:
        raise SystemExit(
            f"{ETH_KEY_ENV} or --eth-key-file is required "
            "(--eth-key on argv was removed: argv leaks via ps/history)")
    return Account.from_key(raw.strip())


def _build(args):
    cfg = load_config(args.network, getattr(args, "config", None))
    if getattr(args, "eth_rpc", None):
        cfg.eth_rpc = args.eth_rpc
    if getattr(args, "qsc_node", None):
        cfg.qsc_node = args.qsc_node
    # H5 operator overrides (config file values are the defaults).
    if getattr(args, "qsc_grpc_tls", False):
        cfg.qsc_grpc_tls = True
    if getattr(args, "qsc_grpc_ca_file", None):
        cfg.qsc_grpc_tls_ca_file = args.qsc_grpc_ca_file
    if getattr(args, "qsc_grpc_server_name", None):
        cfg.qsc_grpc_tls_server_name = args.qsc_grpc_server_name
    if getattr(args, "qsc_allow_insecure_grpc", False):
        cfg.qsc_allow_insecure_grpc = True
    if getattr(args, "qsc_expected_network_id", None):
        cfg.qsc_expected_network_id = args.qsc_expected_network_id
    if getattr(args, "qsc_expected_genesis_hash", None):
        cfg.qsc_expected_genesis_hash = \
            args.qsc_expected_genesis_hash.lower().removeprefix("0x")
    if getattr(args, "qsc_expected_chain_id", None):
        cfg.qsc_expected_chain_id = \
            args.qsc_expected_chain_id.lower().removeprefix("0x")
    if getattr(args, "eth_htlc_codehash", None):
        cfg.eth_htlc_codehash = \
            args.eth_htlc_codehash.lower().removeprefix("0x")
    # M16: same mainnet placeholder guard as the web app, before any
    # chain object (or key) is touched.
    from .webapp import _mainnet_placeholder_problems
    problems = _mainnet_placeholder_problems(cfg)
    if problems:
        raise SystemExit("mainnet config is not ready: "
                         + "; ".join(problems))
    qsc = build_qsc_chain(cfg)
    eth = build_eth_htlc(cfg, _state_dir(args))
    engine = SwapEngine(qsc, eth, SwapStore(_state_dir(args)), cfg,
                        qsc_key=_qsc_key(args), eth_key=_eth_key(args))
    return engine


# Record fields that must never reach stdout/logs (M1): the swap
# secret and the signed raw ETH lock tx. show/settle/refund/claim
# print the record through _print, so redact centrally here.
_REDACTED_FIELDS = {"secret_hex", "secret", "eth_lock_raw",
                    "private_key", "secret_key", "sk", "mnemonic",
                    "seed", "password", "session_secret", "token"}


def _redacted(obj):
    if isinstance(obj, dict):
        return {k: ("<redacted>" if k in _REDACTED_FIELDS and v
                    else _redacted(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redacted(v) for v in obj]
    return obj


def _print(obj) -> None:
    if hasattr(obj, "__dict__") and not isinstance(obj, (dict, list)):
        from dataclasses import asdict
        print(json.dumps(_redacted(asdict(obj)), default=str, indent=2))
    else:
        print(json.dumps(_redacted(obj), default=str, indent=2))


def _order_json(record) -> dict:
    return {
        "hash_eth": record.hash_eth_hex, "hash_qsc": record.hash_qsc_hex,
        "amount_eth_wei": record.amount_eth_wei,
        "amount_qsc_shor": record.amount_qsc_shor,
        "taker_eth": record.taker_eth, "maker_eth": record.maker_eth,
        "taker_qsc": record.taker_qsc, "maker_qsc": record.maker_qsc,
        "qsc_unlock_height": record.qsc_unlock_height,
        "qsc_refund_height": record.qsc_refund_height,
        "eth_timeout": record.eth_timeout,
        "eth_lock_tx": record.eth_lock_tx,
        "qsc_lock_tx": record.qsc_lock_tx,
        "qsc_record_b64": record.qsc_lock_record_b64,
    }


def _write_order(path: str | None, payload: dict) -> None:
    # Orders carry hashlocks only, never the secret; redact anyway so
    # a future field cannot leak it to stdout or the order file (M1).
    text = json.dumps(_redacted(payload), indent=2)
    if path:
        with open(path, "w") as fh:
            fh.write(text)
        print(path)
    else:
        print(text)


def cmd_keygen(args):
    key = generate_qsc_key(args.scheme)
    out = args.out or "qsc_key.json"
    save_qsc_key(key, out)
    _print({"qsc_key": out, "qsc_address": key.qaddress,
            "scheme": key.scheme})


def cmd_address(args):
    key = _qsc_key(args)
    out = {"qsc_address": key.qaddress, "qsc_address_hex": key.address.hex()}
    if (args.eth_key_file or os.environ.get(ETH_KEY_ENV)
            or os.environ.get("ETH_PRIVATE_KEY")):
        out["eth_address"] = _eth_key(args).address
    _print(out)


def cmd_quote(args):
    q = make_quote(args.rate, args.min_qsc, args.max_qsc, args.maker_qsc,
                   args.maker_eth, args.ttl)
    if args.serve:
        host, _, port = args.serve.partition(":")
        _print({"serving": args.serve, "quote": json.loads(json.dumps(q.__dict__))})
        serve_quote(q, host or "127.0.0.1", int(port or 8095))
        return
    _print(q)


def cmd_show_quote(args):
    _print(fetch_quote(args.url))


def cmd_taker_eth(args):
    engine = _build(args)
    record = engine.taker_lock_eth(
        eth_to_wei(args.amount_eth), qsc_to_shor(args.amount_qsc),
        args.maker_eth, args.maker_qsc)
    _write_order(args.order_out, _order_json(record))


def cmd_taker_claim_qsc(args):
    engine = _build(args)
    store = engine.store
    record = store.load(args.swap_id)
    with open(args.record_file) as fh:
        record_b64 = fh.read().strip()
    engine.taker_claim_qsc(record, args.lock_tx, record_b64)
    _print(record)


def _expected_rate(args, order):
    """Quoted ETH-per-QSC price for a maker accept (M6).

    From --expected-rate directly, or derived from a maker quote
    (--quote-url, qsc_per_eth) after checking the quote is for this
    maker and the order is inside its limits. None when neither is
    given; mainnet config then refuses the accept.
    """
    if getattr(args, "expected_rate", None):
        return Decimal(str(args.expected_rate))
    if getattr(args, "quote_url", None):
        quote = fetch_quote(args.quote_url)
        if quote.maker_eth.lower() != str(order.get("maker_eth", "")).lower():
            raise SystemExit("quote maker_eth does not match the order")
        qsc_amount = Decimal(int(order["amount_qsc_shor"])) / Decimal(10 ** 9)
        eth_amount = Decimal(int(order["amount_eth_wei"])) / Decimal(10 ** 18)
        if not (Decimal(str(quote.min_qsc)) <= qsc_amount
                <= Decimal(str(quote.max_qsc))):
            raise SystemExit("order QSC amount is outside the quote limits")
        if not (Decimal(str(quote.min_eth)) <= eth_amount
                <= Decimal(str(quote.max_eth))):
            raise SystemExit("order ETH amount is outside the quote limits")
        if quote.qsc_per_eth <= 0:
            raise SystemExit("quote has an invalid rate")
        return Decimal(1) / Decimal(str(quote.qsc_per_eth))
    return None


def cmd_maker_eth(args):
    engine = _build(args)
    with open(args.order) as fh:
        o = json.load(fh)
    if not args.trust_order_hashes:
        _check_cli_hash_link(o.get("hash_eth"), o.get("hash_qsc"))
    record = engine.maker_lock_qsc(
        o["hash_eth"], o["hash_qsc"], o["taker_eth"], o["taker_qsc"],
        int(o["amount_eth_wei"]), int(o["amount_qsc_shor"]),
        int(o["qsc_unlock_height"]), int(o["qsc_refund_height"]),
        trusted_hash_link=args.trust_order_hashes,
        expected_rate=_expected_rate(args, o),
        eth_lock_tx=o.get("eth_lock_tx"))
    _write_order(args.order_out or f"{record.id}.accept.json", {
        "swap_id": record.id, "qsc_lock_tx": record.qsc_lock_tx,
        "qsc_record_b64": record.qsc_lock_record_b64, **o_readable(record)})


def _check_cli_hash_link(hash_eth_hex, hash_qsc_hex) -> None:
    """Reject untrusted orders whose hashes cannot be linked.

    Equal 32-byte hashes prove one secret (pre-fork orders only).
    Post-fork a CLI maker cannot prove the two hashes share one
    secret (QSC Keccak-512 vs ETH SHA-256 at every height).
    """
    try:
        he = bytes.fromhex(hash_eth_hex)
        hq = bytes.fromhex(hash_qsc_hex)
    except (TypeError, ValueError):
        raise SystemExit("order has invalid hashlocks")
    if not (len(he) == 32 and len(hq) == 32 and he == hq):
        raise SystemExit(
            "cannot verify that the order hashlocks use one secret "
            "(post-fork: QSC Keccak-512 vs ETH SHA-256); pass "
            "--trust-order-hashes only for a taker you trust")


def o_readable(record) -> dict:
    return {"direction": record.direction, "role": record.role,
            "amount_eth_wei": record.amount_eth_wei,
            "amount_qsc_shor": record.amount_qsc_shor}


def cmd_taker_qsc(args):
    engine = _build(args)
    record = engine.taker_lock_qsc(
        qsc_to_shor(args.amount_qsc), eth_to_wei(args.amount_eth),
        args.maker_qsc, args.maker_eth)
    _write_order(args.order_out, _order_json(record))


def cmd_maker_qsc(args):
    engine = _build(args)
    with open(args.order) as fh:
        o = json.load(fh)
    if not args.trust_order_hashes:
        _check_cli_hash_link(o.get("hash_eth"), o.get("hash_qsc"))
    record = engine.maker_lock_eth(
        o["hash_eth"], o["hash_qsc"], o["taker_eth"], o["taker_qsc"],
        int(o["amount_eth_wei"]), int(o["amount_qsc_shor"]),
        o["qsc_lock_tx"], o["qsc_record_b64"],
        trusted_hash_link=args.trust_order_hashes,
        expected_rate=_expected_rate(args, o))
    _print({"swap_id": record.id, "eth_lock_tx": record.eth_lock_tx})


def cmd_claim_eth(args):
    engine = _build(args)
    record = engine.store.load(args.swap_id)
    engine.taker_claim_eth(record)
    _print(record)


def cmd_settle(args):
    engine = _build(args)
    record = engine.store.load(args.swap_id)
    deadline = time.time() + (args.watch or 0)
    while True:
        if record.direction == "eth_to_qsc":
            record = engine.maker_settle_a(record)
        else:
            record = engine.maker_settle_b(record)
        if record.status in ("complete", "refunded") or time.time() >= deadline:
            break
        time.sleep(args.poll)
    _print(record)
    if getattr(record, "settle_state", "") in (
            "needs_attention", "unknown_at_refund", "claimed_no_secret"):
        # M4: a stuck settlement is a visible failure, not success.
        print(f"settlement needs attention: {record.settle_alert}",
              file=sys.stderr)
        raise SystemExit(2)


def cmd_refund(args):
    engine = _build(args)
    record = engine.store.load(args.swap_id)
    if record.direction == "eth_to_qsc":
        record = engine.taker_refund_eth(record)
    else:
        record = engine.taker_refund_qsc(record)
    _print(record)


def cmd_show(args):
    store = SwapStore(_state_dir(args))
    _print(store.load(args.swap_id))


def cmd_list(args):
    store = SwapStore(_state_dir(args))
    rows = [{"id": r.id, "direction": r.direction, "role": r.role,
             "status": r.status, "eth_wei": r.amount_eth_wei,
             "qsc_shor": r.amount_qsc_shor} for r in store.list()]
    _print(rows)


def build_parser() -> argparse.ArgumentParser:
    # allow_abbrev=False everywhere: otherwise "--eth-key <hex>"
    # would still parse as an abbreviation of --eth-key-file (M1).
    p = argparse.ArgumentParser(prog="qsc-swap", allow_abbrev=False,
                                description="QSC <-> ETH atomic swap MVP")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(
        dest="cmd", required=True,
        parser_class=lambda **kw: argparse.ArgumentParser(
            allow_abbrev=False, **kw))

    g = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    g.add_argument("--network", default="sepolia")
    g.add_argument("--config", default=None)
    g.add_argument("--state-dir", default=None)
    g.add_argument("--qsc-node", default=None)
    g.add_argument("--eth-rpc", default=None)
    g.add_argument("--qsc-key", default=None)
    # No --eth-key: a private key on argv leaks via ps/shell history
    # (M1). Use QSC_SWAP_ETH_KEY or --eth-key-file.
    g.add_argument("--eth-key-file", default=None,
                   help="JSON {\"private_key\": ...} or raw hex key file; "
                   "or set QSC_SWAP_ETH_KEY")
    g.add_argument("--qsc-grpc-tls", action="store_true",
                   help="use TLS for the QSC node gRPC channel")
    g.add_argument("--qsc-grpc-ca-file", default=None,
                   help="CA bundle for QSC gRPC TLS (private CA)")
    g.add_argument("--qsc-grpc-server-name", default=None,
                   help="TLS server name override for the QSC node")
    g.add_argument("--qsc-allow-insecure-grpc", action="store_true",
                   help="explicitly allow plain gRPC on mainnet "
                   "(same-host/trusted-network node only)")
    g.add_argument("--qsc-expected-network-id", default=None)
    g.add_argument("--qsc-expected-genesis-hash", default=None)
    g.add_argument("--qsc-expected-chain-id", default=None)
    g.add_argument("--eth-htlc-codehash", default=None,
                   help="keccak256 of the HTLC runtime code to pin")

    s = sub.add_parser("keygen", help="generate a QSC key file")
    s.add_argument("--out", default=None)
    s.add_argument("--scheme", default="ml_dsa_44")
    s.set_defaults(func=cmd_keygen)

    s = sub.add_parser("address", parents=[g])
    s.set_defaults(func=cmd_address)

    s = sub.add_parser("quote", help="print or serve a maker quote")
    s.add_argument("--rate", type=float, required=True,
                   help="QSC per 1 ETH")
    s.add_argument("--min-qsc", type=float, default=1.0)
    s.add_argument("--max-qsc", type=float, default=100000.0)
    s.add_argument("--maker-qsc", required=True)
    s.add_argument("--maker-eth", required=True)
    s.add_argument("--ttl", type=int, default=300)
    s.add_argument("--serve", default=None, help="host:port")
    s.set_defaults(func=cmd_quote)

    s = sub.add_parser("show-quote", parents=[g])
    s.add_argument("--url", required=True)
    s.set_defaults(func=cmd_show_quote)

    s = sub.add_parser("taker-eth", parents=[g],
                       help="ETH -> QSC: lock ETH and print order JSON")
    s.add_argument("--amount-eth", required=True)
    s.add_argument("--amount-qsc", required=True)
    s.add_argument("--maker-eth", required=True)
    s.add_argument("--maker-qsc", required=True)
    s.add_argument("--order-out", default=None)
    s.set_defaults(func=cmd_taker_eth)

    s = sub.add_parser("taker-claim-qsc", parents=[g])
    s.add_argument("--swap-id", required=True)
    s.add_argument("--lock-tx", required=True)
    s.add_argument("--record-file", required=True)
    s.set_defaults(func=cmd_taker_claim_qsc)

    s = sub.add_parser("maker-eth", parents=[g],
                       help="ETH -> QSC: accept taker order and lock QSC")
    s.add_argument("--order", required=True)
    s.add_argument("--order-out", default=None)
    s.add_argument("--trust-order-hashes", action="store_true",
                   help="accept an order whose hashes cannot be linked "
                   "(post-fork Keccak-512 regime; trusted takers only)")
    s.add_argument("--expected-rate", default=None,
                   help="quoted ETH/token per QSC; required on mainnet")
    s.add_argument("--quote-url", default=None,
                   help="maker quote URL to derive the expected rate")
    s.set_defaults(func=cmd_maker_eth)

    s = sub.add_parser("taker-qsc", parents=[g],
                       help="QSC -> ETH: lock QSC and print order JSON")
    s.add_argument("--amount-qsc", required=True)
    s.add_argument("--amount-eth", required=True)
    s.add_argument("--maker-qsc", required=True)
    s.add_argument("--maker-eth", required=True)
    s.add_argument("--order-out", default=None)
    s.set_defaults(func=cmd_taker_qsc)

    s = sub.add_parser("maker-qsc", parents=[g],
                       help="QSC -> ETH: accept taker order and lock ETH")
    s.add_argument("--order", required=True)
    s.add_argument("--trust-order-hashes", action="store_true",
                   help="accept an order whose hashes cannot be linked "
                   "(post-fork Keccak-512 regime; trusted takers only)")
    s.add_argument("--expected-rate", default=None,
                   help="quoted ETH/token per QSC; required on mainnet")
    s.add_argument("--quote-url", default=None,
                   help="maker quote URL to derive the expected rate")
    s.set_defaults(func=cmd_maker_qsc)

    s = sub.add_parser("claim-eth", parents=[g])
    s.add_argument("--swap-id", required=True)
    s.set_defaults(func=cmd_claim_eth)

    s = sub.add_parser("settle", parents=[g])
    s.add_argument("--swap-id", required=True)
    s.add_argument("--watch", type=float, default=0)
    s.add_argument("--poll", type=float, default=2.0)
    s.set_defaults(func=cmd_settle)

    s = sub.add_parser("refund", parents=[g])
    s.add_argument("--swap-id", required=True)
    s.set_defaults(func=cmd_refund)

    s = sub.add_parser("show", parents=[g])
    s.add_argument("--swap-id", required=True)
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("list", parents=[g])
    s.set_defaults(func=cmd_list)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
