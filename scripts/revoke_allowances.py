#!/usr/bin/env python3
"""List (and optionally revoke) maker ERC-20 allowances to swap HTLCs.

Exact-amount approvals mean allowances should normally already be
zero or one swap's worth, but older unlimited approvals (review H6)
persist until revoked. This script checks the maker wallet's
USDC/USDT allowances to every spender in the network profile --
the HTLCv3 contract and the per-token Garden HTLCs from
config/networks.json -- and, only with ``--execute``, sends
``approve(spender, 0)`` for each nonzero one.

Dry-run is the default and sends nothing. ``--network`` is always
required, and the RPC's ``eth_chainId`` must match the profile
before anything is read or sent, so a mainnet key can never be used
against the wrong chain by accident.

The maker key is read from ``--key-file`` (a file containing the hex
private key, e.g. ``state/keys/maker_eth.key``), else
``$QSC_SWAP_MAKER_ETH_KEY_FILE``, else ``$MAKER_ETH_PRIVATE_KEY`` /
``$ETH_PRIVATE_KEY``. It is never printed. For a dry run without a
key, pass ``--owner 0x...``.

Usage:
    PYTHONPATH=src python3 scripts/revoke_allowances.py \
        --network mainnet                 # dry run
    PYTHONPATH=src python3 scripts/revoke_allowances.py \
        --network mainnet --execute       # send approve(spender, 0)
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from eth_account import Account  # noqa: E402
from eth_utils import to_checksum_address  # noqa: E402

from qsc_swap.config import load_config  # noqa: E402
from qsc_swap.eth_side import EthHTLC  # noqa: E402

TOKENS = ("USDC", "USDT")


@dataclass(frozen=True)
class AllowanceTarget:
    symbol: str
    token: str          # ERC-20 contract
    spender: str        # HTLC allowed to pull the token
    spender_label: str  # "HTLCv3" | "Garden"


@dataclass
class AllowanceRow:
    target: AllowanceTarget
    allowance: int

    @property
    def action(self) -> str:
        return "revoke" if self.allowance > 0 else "already-zero"


def spenders_for_config(cfg) -> list[AllowanceTarget]:
    """Every (token, spender) pair the profile may have approved.

    Pure function of the config: HTLCv3 (``eth_htlc``, when set) for
    both tokens, plus each token's Garden HTLC (``htlc``) when set.
    Deduplicated, in USDC-then-USDT order.
    """
    targets: list[AllowanceTarget] = []
    seen = set()
    for symbol in TOKENS:
        tok = cfg.eth_tokens.get(symbol)
        if tok is None:
            continue
        candidates = []
        if getattr(cfg, "eth_htlc", ""):
            candidates.append((cfg.eth_htlc, "HTLCv3"))
        if getattr(tok, "htlc", ""):
            candidates.append((tok.htlc, "Garden"))
        for spender, label in candidates:
            key = (tok.address.lower(), spender.lower())
            if key in seen:
                continue
            seen.add(key)
            targets.append(AllowanceTarget(
                symbol=symbol,
                token=to_checksum_address(tok.address),
                spender=to_checksum_address(spender),
                spender_label=label))
    return targets


def plan_rows(targets, allowances) -> list[AllowanceRow]:
    """Pair targets with read allowances. Pure; no network.

    ``allowances`` maps ``(token, spender)`` (any case) to int units.
    A missing entry is an error, not a silent zero: revoking based
    on an unread allowance could leave a real approval in place
    while reporting success.
    """
    rows = []
    for target in targets:
        key = (target.token.lower(), target.spender.lower())
        lookup = {(str(t).lower(), str(s).lower()): int(v)
                  for (t, s), v in allowances.items()}
        if key not in lookup:
            raise ValueError(
                f"allowance not read for {target.symbol} -> "
                f"{target.spender_label} {target.spender}")
        rows.append(AllowanceRow(target=target,
                                 allowance=lookup[key]))
    return rows


def format_row(row: AllowanceRow, decimals: int = 6) -> str:
    amount = row.allowance / (10 ** decimals)
    return (f"{row.target.symbol:4} token={row.target.token} "
            f"spender={row.target.spender} "
            f"({row.target.spender_label}) "
            f"allowance={row.allowance} ({amount:g} {row.target.symbol}) "
            f"action={row.action}")


def check_chain_id(client, cfg) -> int:
    """Refuse to proceed if the RPC is not the profile's chain."""
    actual = int(client.rpc("eth_chainId", []), 16)
    if actual != int(cfg.eth_chain_id):
        raise SystemExit(
            f"RPC chain id {actual} does not match network profile "
            f"{cfg.name!r} (chain id {cfg.eth_chain_id}); refusing")
    return actual


def collect_rows(client, cfg, owner: str) -> list[AllowanceRow]:
    targets = spenders_for_config(cfg)
    if not targets:
        raise SystemExit(
            f"network profile {cfg.name!r} has no HTLC spenders "
            "configured for USDC/USDT")
    allowances = {}
    for target in targets:
        allowances[(target.token, target.spender)] = int(
            client.token_allowance(target.token, owner, target.spender))
    return plan_rows(targets, allowances)


def execute_revocations(client, key, rows) -> list[tuple[AllowanceRow, str]]:
    """Send approve(spender, 0) for each nonzero row; return tx hashes."""
    sent = []
    for row in rows:
        if row.allowance <= 0:
            continue
        tx = client.approve(key, row.target.token, row.target.spender, 0)
        sent.append((row, tx))
    return sent


def load_maker_key(args, environ=None):
    """Maker account from key file / environment, or None.

    The key material is only handed to eth_account; nothing here
    prints or logs it.
    """
    environ = os.environ if environ is None else environ
    key_file = (getattr(args, "key_file", None)
                or environ.get("QSC_SWAP_MAKER_ETH_KEY_FILE"))
    if key_file:
        return Account.from_key(Path(key_file).read_text().strip())
    raw = (environ.get("MAKER_ETH_PRIVATE_KEY")
           or environ.get("ETH_PRIVATE_KEY"))
    if raw:
        return Account.from_key(raw.strip())
    return None


def make_client(cfg, rpc_url: str | None = None):
    """EthHTLC used only for its generic ERC-20 allowance/approve RPC.

    The profile's HTLCv3 address is empty on Garden profiles, so the
    first configured spender stands in as the contract address; it
    is never called -- allowance reads and approve() address the
    token contract directly.
    """
    targets = spenders_for_config(cfg)
    contract = cfg.eth_htlc or (targets[0].spender if targets else "")
    return EthHTLC(rpc_url or cfg.eth_rpc, contract, cfg.eth_chain_id,
                   confirmations=cfg.eth_confirmations)


def main(argv=None, client=None, environ=None) -> int:
    parser = argparse.ArgumentParser(
        description="List/revoke maker USDC/USDT allowances to the "
                    "swap HTLC contracts (dry-run by default)")
    parser.add_argument("--network", required=True,
                        help="network profile from config/networks.json "
                             "(required, also for --execute)")
    parser.add_argument("--config", default=None,
                        help="networks.json path (default: repo config)")
    parser.add_argument("--rpc", default=None,
                        help="ETH RPC URL override (chain id is still "
                             "checked against the profile)")
    parser.add_argument("--owner", default=None,
                        help="maker address to inspect (dry-run "
                             "without a key)")
    parser.add_argument("--key-file", default=None,
                        help="file containing the maker ETH private "
                             "key hex (never printed)")
    parser.add_argument("--execute", action="store_true",
                        help="actually send approve(spender, 0) for "
                             "nonzero allowances (default: dry run)")
    args = parser.parse_args(argv)

    cfg = load_config(args.network, args.config)
    key = load_maker_key(args, environ)
    if args.owner:
        owner = to_checksum_address(args.owner)
        if key is not None and key.address.lower() != owner.lower():
            raise SystemExit(
                "--owner does not match the maker key address; "
                "refusing to inspect/revoke for a different wallet")
    elif key is not None:
        owner = key.address
    else:
        raise SystemExit(
            "no maker key found: pass --key-file, set "
            "MAKER_ETH_PRIVATE_KEY/ETH_PRIVATE_KEY, or pass --owner "
            "for a dry run")
    if args.execute and key is None:
        raise SystemExit("--execute needs the maker key (--key-file "
                         "or MAKER_ETH_PRIVATE_KEY)")

    client = client or make_client(cfg, args.rpc)
    check_chain_id(client, cfg)
    rows = collect_rows(client, cfg, owner)
    print(f"network={cfg.name} chain_id={cfg.eth_chain_id} "
          f"owner={owner} mode={'execute' if args.execute else 'dry-run'}")
    for row in rows:
        tok = cfg.eth_tokens[row.target.symbol]
        print(format_row(row, tok.decimals))
    nonzero = [r for r in rows if r.allowance > 0]
    if not args.execute:
        print(f"dry run: {len(nonzero)} nonzero allowance(s); "
              "re-run with --execute to revoke")
        return 0
    for row, tx in execute_revocations(client, key, rows):
        print(f"revoked {row.target.symbol} -> "
              f"{row.target.spender_label} {row.target.spender}: {tx}")
    print(f"sent {len(nonzero)} approve(spender, 0) transaction(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
