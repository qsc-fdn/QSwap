#!/usr/bin/env python3
"""Run the Garden mainnet-adapter tests on a local anvil fork of mainnet.

Starts ``anvil --fork-url <mainnet>`` on a free port (chain id 1), runs
``pytest tests/test_garden_fork.py`` with the fork RPC in
``QSC_SWAP_GARDEN_FORK_RPC``, then stops anvil.  No real funds are used:
the Garden HTLC contracts, USDC and USDT are the real deployed code, and
test balances are written into the fork's storage.

Usage::

    .venv/bin/python scripts/run_garden_fork_tests.py [pytest args...]

Environment overrides: ``ANVIL_BIN``, ``QSC_SWAP_MAINNET_FORK_URL``.
"""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FORK_URL = "https://ethereum-rpc.publicnode.com"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _find_anvil() -> str:
    candidates = [os.environ.get("ANVIL_BIN"), shutil.which("anvil"),
                  str(Path.home() / ".foundry" / "bin" / "anvil")]
    for cand in candidates:
        if cand and Path(cand).exists():
            return cand
    raise SystemExit(
        "anvil not found; install Foundry or set ANVIL_BIN")


def _wait_rpc(url: str, timeout: float = 90.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            import json
            req = urllib.request.Request(
                url, data=json.dumps({"jsonrpc": "2.0", "id": 1,
                                      "method": "eth_chainId",
                                      "params": []}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as out:
                body = json.loads(out.read().decode())
            if int(body["result"], 16) == 1:
                return
        except Exception as exc:  # noqa: BLE001 - keep polling fresh fork
            last = exc
        time.sleep(0.5)
    raise SystemExit(f"mainnet fork at {url} not ready after {timeout}s: "
                     f"{last}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run Garden fork tests on a local mainnet anvil fork.")
    parser.add_argument("--fork-url", default=os.environ.get(
        "QSC_SWAP_MAINNET_FORK_URL", DEFAULT_FORK_URL))
    parser.add_argument("--keep", action="store_true",
                        help="leave anvil running for manual use")
    args, pytest_extra = parser.parse_known_args()

    anvil = _find_anvil()
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    print(f"[fork] starting mainnet fork on {url}", flush=True)
    proc = subprocess.Popen(
        [anvil, "--fork-url", args.fork_url, "--port", str(port),
         "--chain-id", "1", "--silent"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _wait_rpc(url)
        env = os.environ.copy()
        env["QSC_SWAP_GARDEN_FORK_RPC"] = url
        env["PYTHONPATH"] = os.pathsep.join(
            [str(ROOT / "tests"), str(ROOT / "src"),
             env.get("PYTHONPATH", "")])
        cmd = [sys.executable, "-m", "pytest", "tests/test_garden_fork.py",
               "-v", *pytest_extra]
        rc = subprocess.call(cmd, cwd=str(ROOT), env=env)
    finally:
        if args.keep:
            print(f"[fork] anvil pid {proc.pid} still running at {url}",
                  flush=True)
        else:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
