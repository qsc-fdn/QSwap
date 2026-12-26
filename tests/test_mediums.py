"""Quick safe mediums: M1, M2, M12, M13, M14 (see review)."""
import json
import stat
import threading
import time
from urllib.parse import quote

import pytest

from qsc_swap.config import load_config
from qsc_swap.state import SwapRecord, SwapStore
from qsc_swap.webapp import ApiError, _bounded_decimal, create_app

from fakes import Clock, FakeEth, FakeEthKey, FakeQsc, FakeQscKey

BROWSER = "0x" + "c" * 40


def _record(**overrides):
    fields = dict(
        id="ab" * 32, direction="eth_to_qsc", role="initiator",
        secret_hex="cd" * 32, hash_eth_hex="ab" * 32,
        hash_qsc_hex="ab" * 32, amount_eth_wei=100,
        amount_qsc_shor=200, taker_eth="0x" + "a" * 40,
        maker_eth="0x" + "b" * 40, taker_qsc="01" * 64,
        maker_qsc="02" * 64, qsc_unlock_height=10,
        qsc_refund_height=20, eth_timeout=123)
    fields.update(overrides)
    return SwapRecord(**fields)


# ---- M2: state store --------------------------------------------------

def test_store_rejects_traversal_ids(tmp_path):
    store = SwapStore(tmp_path / "state")
    for bad in ("../escape", "..", "a/b", "a\\b", "", "x" * 129,
                "id.json", "id with space"):
        with pytest.raises(ValueError):
            store.load(bad)
        with pytest.raises(ValueError):
            store.save(_record(id=bad))
    store.delete("../escape")  # no-op, names nothing in the store
    assert not (tmp_path / "escape.json").exists()


def test_store_roundtrip_mode_and_secret_preservation(tmp_path):
    store = SwapStore(tmp_path / "state")
    store.save(_record())
    path = tmp_path / "state" / ("ab" * 32 + ".json")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert store.load("ab" * 32).secret_hex == "cd" * 32
    # A responder record without the secret must not destroy it.
    store.save(_record(role="responder", secret_hex=""))
    assert store.load("ab" * 32).secret_hex == "cd" * 32
    assert [r.id for r in store.list()] == ["ab" * 32]
    store.delete("ab" * 32)
    assert store.list() == []


def test_store_rejects_corrupt_or_mismatched_records(tmp_path):
    store = SwapStore(tmp_path / "state")
    path = tmp_path / "state" / ("ab" * 32 + ".json")
    path.write_text(json.dumps({"id": "ef" * 32}))
    with pytest.raises(Exception):
        store.load("ab" * 32)
    store.save(_record())
    data = json.loads(path.read_text())
    data["direction"] = "sideways"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="direction"):
        store.load("ab" * 32)
    path.write_text("[1, 2]")
    with pytest.raises(ValueError, match="not a JSON object"):
        store.load("ab" * 32)


def test_store_concurrent_saves(tmp_path):
    store = SwapStore(tmp_path / "state")
    errors = []

    def save_many(n):
        try:
            for i in range(20):
                store.save(_record(id=f"{n:02x}" * 32,
                                   amount_eth_wei=i))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=save_many, args=(n,))
               for n in range(1, 5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(store.list()) == 4


# ---- M1: CLI secret redaction -----------------------------------------

def test_cli_print_redacts_secret(capsys):
    from qsc_swap.cli import _print
    record = _record(eth_lock_raw="0xdeadbeef")
    _print(record)
    out = capsys.readouterr().out
    assert "cd" * 32 not in out
    assert "deadbeef" not in out
    assert "<redacted>" in out
    assert "ab" * 32 in out  # hashlock/id still shown
    _print({"nested": [{"secret_hex": "cd" * 32}]})
    assert "cd" * 32 not in capsys.readouterr().out


# ---- webapp harness ----------------------------------------------------

def _app(tmp_path, cfg=None):
    cfg = cfg or load_config("sepolia")
    clock = Clock(now=int(time.time()))
    qsc = FakeQsc(clock=clock)
    eth = FakeEth(clock)
    app = create_app(
        cfg, tmp_path / "state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=qsc, eth=eth, start_worker=False, require_login=False)
    app.testing = True
    return app, qsc, eth


# ---- M12: status redaction ---------------------------------------------

def test_status_redacts_rpc_url_node_and_server_taker(tmp_path):
    cfg = load_config("sepolia")
    cfg.eth_rpc = "https://rpc.example.com:8443/v2/SECRETKEY?x=1"
    cfg.qsc_node = "internal-node.example.com:19009"
    app, _qsc, eth = _app(tmp_path, cfg)
    core = app.extensions["qsc_swap"]
    user = {"qaddress": "Quser", "qsc": "03" * 64, "scheme": "ml_dsa_44"}
    status = core.status(user)
    assert status["eth"]["rpc"] == "https://rpc.example.com:8443"
    assert "SECRETKEY" not in json.dumps(status)
    assert "node" not in status["qsc"]
    assert "internal-node" not in json.dumps(status)
    # Server taker ETH wallet is not exposed to an ordinary user.
    assert "eth" not in status["wallets"]["taker"]
    assert status["wallets"]["taker"]["qsc"] == "Quser"
    # Maker/admin still see the node address.
    assert core.status(admin=True)["qsc"]["node"] == cfg.qsc_node
    # RPC exception text (which can embed the URL) is not returned.
    def boom():
        raise RuntimeError("failed https://rpc.example.com/v2/SECRETKEY")
    eth.block_number = boom
    status = core.status(user)
    assert "ETH RPC is not reachable" in status["errors"]
    assert "SECRETKEY" not in json.dumps(status)


# ---- M13: cb-open rate limit + redirect allowlist ----------------------

def test_cb_open_rate_limited(tmp_path, monkeypatch):
    import qsc_swap.webapp as webapp
    monkeypatch.setattr(webapp, "_fetch_coinbase_intent",
                        lambda target: "intent://open#Intent;scheme="
                                       "cbwallet;end")
    app, _qsc, _eth = _app(tmp_path)
    client = app.test_client()
    url = "/api/cb-open?url=" + quote("https://example.com/swap/",
                                      safe="")
    for _ in range(30):
        res = client.get(url, base_url="https://example.com")
        assert res.status_code == 200, res.get_json()
    res = client.get(url, base_url="https://example.com")
    assert res.status_code == 429


def test_coinbase_redirect_allowlist(monkeypatch):
    import qsc_swap.webapp as webapp

    class Resp:
        def __init__(self, location):
            self.status_code = 302
            self.headers = {"Location": location}

    def run(locations):
        calls = iter(locations)
        monkeypatch.setattr(
            webapp.requests, "get",
            lambda *a, **k: Resp(next(calls)))
        return webapp._fetch_coinbase_intent("https://example.com/swap/")

    assert run(["intent://open#Intent;end"]).startswith("intent://")
    assert run(["https://link.cb-w.com/abc",
                "intent://open#Intent;end"]).startswith("intent://")
    for evil in ("https://169.254.169.254/latest/meta-data/",
                 "http://go.cb-w.com/abc",
                 "https://cb-w.com.evil.example/abc",
                 "https://evil.example/abc"):
        with pytest.raises(ApiError):
            run([evil, "intent://open#Intent;end"])


# ---- M14: JSON / Decimal / hex bounds ----------------------------------

def test_bounded_decimal():
    assert _bounded_decimal("105.5") == _bounded_decimal("105.5")
    for bad in ("1e1000000", "1e19", "0." + "0" * 40 + "1",
                "9" * 41, "1" + "0" * 40):
        with pytest.raises(Exception):
            _bounded_decimal(bad)


def test_api_rejects_non_object_json_and_huge_amounts(tmp_path):
    app, _qsc, _eth = _app(tmp_path)
    client = app.test_client()
    for path in ("/api/swaps", "/api/login", "/api/login/challenge",
                 "/api/wallet/address", "/api/settings"):
        res = client.post(path, json=["not", "an", "object"])
        assert res.status_code == 400, (path, res.status_code)
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "1e1000000",
        "eth_asset": "USDC"})
    assert res.status_code == 400
    res = client.post("/api/wallet/address", json={"pk": "ab" * 9000})
    assert res.status_code == 400
    core = app.extensions["qsc_swap"]
    with pytest.raises(ApiError):
        core.update_settings({"usdc_buy_price": "1e100000"})
    with pytest.raises(ApiError):
        core.create_swap(["not-a-dict"])
