#!/usr/bin/env python3
"""Run the devnet integration tests against fresh local chains.

The runner starts:

* a fresh QSC devnet node (QSC_node ``Tutorial/devnet.py init`` and ``run``)
  on free ports with a 1 s block interval, and
* an anvil fork of Sepolia (HTLCv3 contract + USDC/USDT state) on a free port,

writes a ``devnet-test`` network profile with short timeouts, funds the test
keys, runs ``pytest tests/test_devnet.py``, then stops both nodes and removes
the temp folder (unless ``--keep`` is given).

Environment overrides:

* ``QSC_DEVNET_PYTHON``: Python that has ``qsc``, ``prometheus_client`` and
  the QSC_node devnet dependencies (default: first working of
  ``~/.qsc-longtest/venv/bin/python``, ``<QSC_node>/.venv/bin/python``,
  this Python).
* ``QSC_NODE_DIR``: QSC_node checkout (default ``../QSC_node``).
* ``ANVIL_BIN``: anvil binary (default: ``anvil`` on PATH or
  ``~/.foundry/bin/anvil``).
* ``QSC_SWAP_FORK_URL``: Sepolia RPC URL for the anvil fork.

Usage::

    .venv/bin/python scripts/run_devnet_tests.py [pytest args...] [--keep]

``--keep`` prints the temp folder and leaves the nodes running (stop them
with Ctrl+C).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FORK_URL = "https://ethereum-sepolia-rpc.publicnode.com"
PROFILE = "devnet-test"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _qsc_base_port() -> int:
    """Find a base port where both the p2p port and base+8 are free.

    Pick a random port in the non-ephemeral range: binding port 0 can return
    a high ephemeral port above the 60000 cap.
    """
    for _ in range(200):
        base = random.randint(20000, 59000)
        if _port_free(base) and _port_free(base + 8):
            return base
    raise RuntimeError("no free QSC devnet port pair found")


def _find_devnet_python(node_src: Path) -> str:
    given = os.environ.get("QSC_DEVNET_PYTHON")
    candidates = [given] if given else []
    candidates += [
        str(Path.home() / ".qsc-longtest" / "venv" / "bin" / "python"),
        str(Path.home() / "QSC_node" / ".venv" / "bin" / "python"),
        sys.executable,
    ]
    seen = set()
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(node_src), env.get("PYTHONPATH", "")])
    for cand in candidates:
        if not cand or cand in seen or not Path(cand).exists():
            continue
        seen.add(cand)
        res = subprocess.run(
            [cand, "-c", "import prometheus_client, qsc"],
            capture_output=True, env=env)
        if res.returncode == 0:
            return cand
    raise SystemExit(
        "no Python with qsc + prometheus_client found; set QSC_DEVNET_PYTHON "
        "to a Python that has the QSC_node devnet requirements "
        "(e.g. ~/.qsc-longtest/venv/bin/python)")


def _find_anvil() -> str:
    candidates = [os.environ.get("ANVIL_BIN"), shutil.which("anvil"),
                  str(Path.home() / ".foundry" / "bin" / "anvil")]
    for cand in candidates:
        if cand and Path(cand).exists():
            return cand
    raise SystemExit(
        "anvil not found; install Foundry or set ANVIL_BIN")


def _http_json(url: str, payload: dict, timeout: float = 5.0):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode())


def _wait_rpc(url: str, what: str, timeout: float = 90.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            out = _http_json(url, {"jsonrpc": "2.0", "id": 1,
                                   "method": "eth_blockNumber", "params": []})
            if "result" in out:
                return
        except Exception as exc:  # noqa: BLE001 - keep polling a fresh node
            last = exc
        time.sleep(0.5)
    raise SystemExit(f"{what} at {url} not ready after {timeout}s: {last}")


class _UnixGrpcBridge:
    """Forward a Unix socket to the devnet node's loopback gRPC port.

    Some sandboxed environments intercept AF_INET6 connects (gRPC's
    dual-stack socket for 127.0.0.1) and answer with non-HTTP/2 bytes,
    while plain AF_INET and Unix sockets pass through. Bridging via a
    Unix socket keeps devnet tests working there and is harmless
    elsewhere.
    """

    def __init__(self, sock_path: Path, host: str, port: int):
        self.sock_path = sock_path
        self.host = host
        self.port = port
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(sock_path))
        self._srv.listen(50)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def target(self) -> str:
        return f"unix://{self.sock_path}"

    def start(self):
        self._thread.start()

    def _serve(self):
        while True:
            try:
                client, _ = self._srv.accept()
            except OSError:
                return
            try:
                upstream = socket.create_connection((self.host, self.port))
            except OSError:
                client.close()
                continue
            for src, dst in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pipe, args=(src, dst),
                                 daemon=True).start()

    @staticmethod
    def _pipe(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for sock in (src, dst):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def close(self):
        try:
            self._srv.close()
        except OSError:
            pass
        self.sock_path.unlink(missing_ok=True)


def _qsc_ready(target: str, timeout: float = 90.0) -> None:
    code = (
        "import sys; from qsc_swap.qsc_side import QscChain; "
        f"q = QscChain({target!r}, keccak512_height=3200, "
        "confirmations=1); print(q.height())")
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        res = subprocess.run([sys.executable, "-c", code],
                             capture_output=True, text=True)
        if res.returncode == 0:
            return
        last = (res.stderr or res.stdout).strip()[-300:]
        time.sleep(0.5)
    raise SystemExit(f"QSC devnet at {target} not ready: {last}")


def _rpc_ok(url: str, method: str, params: list):
    out = _http_json(url, {"jsonrpc": "2.0", "id": 1,
                           "method": method, "params": params})
    if "error" in out:
        raise RuntimeError(out["error"])
    return out.get("result")


def _log_tail(path: Path, lines: int = 20) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run QSwap devnet integration tests.")
    parser.add_argument("--keep", action="store_true",
                        help="keep the devnet folder and nodes running")
    parser.add_argument("--fork-url", default=os.environ.get(
        "QSC_SWAP_FORK_URL", DEFAULT_FORK_URL))
    parser.add_argument("--devnet-dir",
                        default=os.environ.get("QSC_NODE_DIR",
                                               str(ROOT.parent / "QSC_node")))
    # Any other argument goes to pytest (for example -k happy_path).
    args, pytest_extra = parser.parse_known_args()
    args.pytest_args = list(pytest_extra)

    node_dir = Path(args.devnet_dir).expanduser().resolve()
    devnet_py = node_dir / "Tutorial" / "devnet.py"
    if not devnet_py.exists():
        raise SystemExit(
            f"QSC_node devnet script not found: {devnet_py}; "
            "set QSC_NODE_DIR to the QSC_node checkout")
    devnet_python = _find_devnet_python(node_dir / "src")
    wrapper = ROOT / "scripts" / "devnet_node_wrapper.py"
    anvil = _find_anvil()

    workdir = Path(tempfile.mkdtemp(prefix="qswap-devnet-test-"))
    qsc_dir = workdir / "qsc-devnet"
    logs = workdir / "logs"
    logs.mkdir()
    procs: list[tuple[str, subprocess.Popen]] = []
    keep = args.keep
    rc = 1
    try:
        base_port = _qsc_base_port()
        rpc_port = base_port + 8
        rpc_host = "127.0.0.1"
        eth_port = _free_port()

        print(f"[devnet] starting QSC devnet (p2p {base_port}, rpc {rpc_port})",
              flush=True)
        res = subprocess.run(
            [devnet_python, str(devnet_py), "init", "--dir", str(qsc_dir),
             "--block-interval", "1", "--base-port", str(base_port)],
            capture_output=True, text=True, cwd=str(node_dir))
        if res.returncode != 0:
            raise SystemExit(
                "QSC devnet init failed:\n" + res.stderr[-2000:]
                + "\n" + res.stdout[-1000:])
        validator_path = qsc_dir / "pos-validator.json"
        if not validator_path.exists():
            raise SystemExit(f"validator key not found: {validator_path}")
        qsc_log = open(logs / "qsc-devnet.log", "w")
        # The wrapper works around a QSC_node pre-fork claim bug; see
        # scripts/devnet_node_wrapper.py. Set QSC_DEVNET_NO_WRAPPER=1 to run
        # devnet.py directly.
        run_cmd = [devnet_python]
        if os.environ.get("QSC_DEVNET_NO_WRAPPER") != "1":
            run_cmd.append(str(wrapper))
        run_cmd += [str(devnet_py), "run", "--dir", str(qsc_dir),
                    "--mining"]
        qsc_proc = subprocess.Popen(
            run_cmd, stdout=qsc_log, stderr=subprocess.STDOUT)
        procs.append(("QSC devnet", qsc_proc))
        bridge = _UnixGrpcBridge(workdir / "qsc-grpc.sock", rpc_host, rpc_port)
        bridge.start()
        try:
            _qsc_ready(bridge.target)
        except SystemExit as exc:
            raise SystemExit(f"{exc}\n--- QSC devnet log ---\n"
                             f"{_log_tail(logs / 'qsc-devnet.log')}")

        print(f"[devnet] starting anvil Sepolia fork on port {eth_port}",
              flush=True)
        anvil_log = open(logs / "anvil.log", "w")
        anvil_proc = subprocess.Popen(
            [anvil, "--fork-url", args.fork_url, "--port", str(eth_port),
             "--chain-id", "11155111", "--silent"],
            stdout=anvil_log, stderr=subprocess.STDOUT)
        procs.append(("anvil", anvil_proc))
        eth_rpc = f"http://127.0.0.1:{eth_port}"
        try:
            _wait_rpc(eth_rpc, "anvil")
        except SystemExit as exc:
            raise SystemExit(f"{exc}\n--- anvil log ---\n"
                             f"{_log_tail(logs / 'anvil.log')}")

        # Build the devnet-test profile from the devnet profile.
        networks = json.loads((ROOT / "config" / "networks.json").read_text())
        profile = dict(networks["devnet"])
        profile.update({
            "eth_chain_id": 11155111,
            "eth_rpc": eth_rpc,
            "eth_confirmations": 1,
            "qsc_node": bridge.target,
            "qsc_block_interval": 1,
            "qsc_keccak512_height": 3200,
            "qsc_confirmations": 1,
            "qsc_confirm_margin_blocks": 0,
            "t1_seconds": 60,
            "t2_seconds": 20,
            "gas_topup_shor": "1000000000",
        })
        config_path = workdir / "networks.json"
        config_path.write_text(json.dumps({PROFILE: profile}, indent=2))

        # Sanity check: contract code must exist on the fork.
        code = _rpc_ok(eth_rpc, "eth_getCode", [profile["eth_htlc"], "latest"])
        if not code or code == "0x":
            raise SystemExit(
                f"HTLC contract has no code on the fork ({eth_rpc}). "
                "Check network access to the fork URL, or pass --fork-url.")

        env = os.environ.copy()
        env["QSC_SWAP_DEVNET_CONFIG"] = str(config_path)
        env["QSC_SWAP_DEVNET_NETWORK"] = PROFILE
        env["QSC_SWAP_DEVNET_VALIDATOR_KEY"] = str(validator_path)
        env["QSC_SWAP_DEVNET_STATE"] = str(workdir / "state")
        env["PYTHONPATH"] = os.pathsep.join(
            [str(ROOT / "tests"), str(ROOT / "src"),
             env.get("PYTHONPATH", "")])
        cmd = [sys.executable, "-m", "pytest", "tests/test_devnet.py", "-v",
               *args.pytest_args]
        print(f"[devnet] workdir {workdir}", flush=True)
        print(f"[devnet] {' '.join(cmd)}", flush=True)
        rc = subprocess.call(cmd, cwd=str(ROOT), env=env)
    finally:
        if keep:
            print(f"[devnet] kept workdir {workdir}", flush=True)
            for name, proc in procs:
                print(f"[devnet] {name} pid {proc.pid} still running",
                      flush=True)
            print("[devnet] press Ctrl+C to stop the nodes", flush=True)
            try:
                for _name, proc in procs:
                    proc.wait()
            except KeyboardInterrupt:
                for name, proc in procs:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
        else:
            for _name, proc in procs:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            shutil.rmtree(workdir, ignore_errors=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
