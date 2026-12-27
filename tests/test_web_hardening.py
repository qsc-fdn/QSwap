"""M15/M16/H9 (web) and M1 (CLI) hardening tests.

Maker-desk origin separation, mainnet placeholder fail-closed,
vendor-manifest integrity, and the CLI private-key surface.
"""
import json
import logging
import time
from types import SimpleNamespace

import pytest

from qsc_swap import cli
from qsc_swap.config import load_config
from qsc_swap.webapp import (
    _mainnet_placeholder_problems, _normalize_admin_origin,
    _request_on_admin_origin, build_vendor_manifest, create_app,
    vendor_manifest_problems)

from fakes import Clock, FakeEth, FakeEthKey, FakeQsc, FakeQscKey

TEST_ETH_KEY = "0x" + "11" * 32


def _app(tmp_path, profile="sepolia", **kwargs):
    cfg = load_config(profile)
    clock = Clock(now=int(time.time()))
    kwargs.setdefault("start_worker", False)
    kwargs.setdefault("require_login", False)
    app = create_app(
        cfg, tmp_path / "state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=FakeQsc(clock=clock), eth=FakeEth(clock), **kwargs)
    app.testing = True
    return app


# ---- M15: maker-desk origin separation -----------------------------

def test_admin_origin_normalization():
    assert _normalize_admin_origin(None) is None
    assert _normalize_admin_origin("") is None
    assert _normalize_admin_origin(
        "https://Admin.Swap.Example.com/") == \
        "https://admin.swap.example.com"
    assert _normalize_admin_origin("http://127.0.0.1:8091") == \
        "http://127.0.0.1:8091"
    for bad in ("admin.example.com", "https://a.example.com/path",
                "https://user@a.example.com", "http://a.example.com",
                "https://a.example.com?x=1", "ftp://a.example.com"):
        with pytest.raises(ValueError):
            _normalize_admin_origin(bad)


def test_request_on_admin_origin():
    admin = "https://admin.swap.example.com"
    assert _request_on_admin_origin(
        admin, "admin.swap.example.com", forwarded_proto="https")
    assert _request_on_admin_origin(
        admin, "admin.swap.example.com", cookie_secure=True)
    assert not _request_on_admin_origin(
        admin, "swap.example.com", forwarded_proto="https")
    assert not _request_on_admin_origin(admin, "admin.swap.example.com")
    assert _request_on_admin_origin(
        "http://127.0.0.1:8091", "127.0.0.1:8091")
    assert not _request_on_admin_origin(
        "http://127.0.0.1:8091", "127.0.0.1:8090")
    assert not _request_on_admin_origin(None, "127.0.0.1:8091")


def test_maker_desk_refused_off_admin_origin(tmp_path):
    app = _app(tmp_path, admin_origin="https://admin.swap.example.com")
    client = app.test_client()
    # Public origin: status reports the separation, desk actions 403
    # even though login-off local mode is the maker.
    status = client.get(
        "/api/status", headers={"Host": "swap.example.com"}).get_json()
    assert status["maker_desk"] == {"separate_origin": True,
                                    "on_admin_origin": False}
    for path in ("/api/settings", "/api/swaps/nope/accept",
                 "/api/swaps/nope/settle", "/api/dev/fund"):
        res = client.post(path, json={},
                          headers={"Host": "swap.example.com"})
        assert res.status_code == 403, (path, res.get_json())
        assert "admin origin" in res.get_json()["error"]
    # Admin origin (behind the TLS proxy): desk actions pass the gate.
    admin_headers = {"Host": "admin.swap.example.com",
                     "X-Forwarded-Proto": "https"}
    status = client.get("/api/status", headers=admin_headers).get_json()
    assert status["maker_desk"]["on_admin_origin"] is True
    res = client.post("/api/settings", json={}, headers=admin_headers)
    assert res.status_code == 200, res.get_json()


def test_no_admin_origin_warns_at_startup(tmp_path, caplog, monkeypatch):
    monkeypatch.delenv("QSC_SWAP_ADMIN_ORIGIN", raising=False)
    monkeypatch.delenv("QSC_SWAP_REQUIRE_ADMIN_ORIGIN", raising=False)
    with caplog.at_level(logging.WARNING, logger="qsc_swap.webapp"):
        _app(tmp_path)
    assert "QSC_SWAP_ADMIN_ORIGIN is not set" in caplog.text
    assert "maker desk shares the public taker origin" in caplog.text


def test_require_admin_origin_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("QSC_SWAP_ADMIN_ORIGIN", raising=False)
    with pytest.raises(ValueError, match="QSC_SWAP_REQUIRE_ADMIN_ORIGIN"):
        _app(tmp_path, require_admin_origin=True)


# ---- M16: mainnet placeholders fail closed -------------------------

def test_mainnet_placeholder_detection(monkeypatch):
    monkeypatch.delenv("QSC_SWAP_ALLOW_PUBLIC_RPC", raising=False)
    cfg = load_config("mainnet")  # shipped: real QSC node, public RPC
    problems = _mainnet_placeholder_problems(cfg)
    assert not any("QSC node" in p for p in problems)
    assert any("public RPC" in p for p in problems)
    # Real operator endpoints pass.
    cfg.qsc_node = "qsc-node.qsc-foundation.org:19009"
    cfg.eth_rpc = "https://eth-rpc.qsc-foundation.org"
    assert _mainnet_placeholder_problems(cfg) == []
    # Public RPC alone: explicit opt-in only.
    cfg.eth_rpc = "https://ethereum-rpc.publicnode.com"
    assert _mainnet_placeholder_problems(cfg)
    monkeypatch.setenv("QSC_SWAP_ALLOW_PUBLIC_RPC", "1")
    assert _mainnet_placeholder_problems(cfg) == []
    # example.com node is never opt-in-able.
    cfg.qsc_node = "qsc-node.example.com:19009"
    assert _mainnet_placeholder_problems(cfg)
    # Sepolia/devnet placeholders are unaffected.
    assert _mainnet_placeholder_problems(load_config("sepolia")) == []
    assert _mainnet_placeholder_problems(load_config("devnet")) == []


def test_mainnet_app_refuses_placeholder_config(tmp_path, monkeypatch):
    monkeypatch.delenv("QSC_SWAP_ALLOW_PUBLIC_RPC", raising=False)
    with pytest.raises(ValueError, match="mainnet config is not ready"):
        _app(tmp_path, profile="mainnet", cookie_secure=True)


# ---- H9: vendor manifest -------------------------------------------

def _web_dir(tmp_path, files):
    web = tmp_path / "web"
    (web / "vendor").mkdir(parents=True)
    (web / "index.html").write_text(
        '<script src="/vendor/ethers.umd.min.js"></script>\n'
        '<script src="/app.js"></script>\n')
    for name, data in files.items():
        (web / "vendor" / name).write_bytes(data)
    return web


def test_vendor_manifest_round_trip_and_tamper(tmp_path):
    web = _web_dir(tmp_path, {"ethers.umd.min.js": b"ethers-v1",
                              "coinbase_wallet.js": b"cb-v1"})
    manifest = build_vendor_manifest(web)
    assert set(manifest["files"]) == {
        "vendor/ethers.umd.min.js", "vendor/coinbase_wallet.js"}
    assert manifest["files"]["vendor/ethers.umd.min.js"][
        "integrity"].startswith("sha384-")
    (web / "vendor-manifest.json").write_text(json.dumps(manifest))
    assert vendor_manifest_problems(web, require=True) == []
    # Tampered bundle, extra bundle, missing bundle all fail.
    (web / "vendor" / "ethers.umd.min.js").write_bytes(b"evil")
    assert any("hash mismatch" in p
               for p in vendor_manifest_problems(web))
    (web / "vendor" / "ethers.umd.min.js").write_bytes(b"ethers-v1")
    (web / "vendor" / "extra.js").write_bytes(b"x")
    assert any("not in" in p for p in vendor_manifest_problems(web))
    (web / "vendor" / "extra.js").unlink()
    (web / "vendor" / "coinbase_wallet.js").unlink()
    assert any("missing on disk" in p
               for p in vendor_manifest_problems(web))


def test_vendor_manifest_absent_is_option_gated(tmp_path):
    web = _web_dir(tmp_path, {})
    assert vendor_manifest_problems(web) == []
    assert vendor_manifest_problems(web, require=True)
    # An empty manifest satisfies dev but not the fail-closed option.
    (web / "vendor-manifest.json").write_text(
        json.dumps({"version": 1, "algorithm": "sha384", "files": {}}))
    assert vendor_manifest_problems(web) == []
    assert vendor_manifest_problems(web, require=True)


def test_app_injects_vendor_integrity_and_refuses_tamper(tmp_path):
    web = _web_dir(tmp_path, {"ethers.umd.min.js": b"ethers-v1"})
    manifest = build_vendor_manifest(web)
    (web / "vendor-manifest.json").write_text(json.dumps(manifest))
    integrity = manifest["files"]["vendor/ethers.umd.min.js"]["integrity"]
    app = _app(tmp_path / "ok", web_dir=web,
               require_vendor_manifest=True)
    html = app.test_client().get("/").get_data(as_text=True)
    assert f'integrity="{integrity}"' in html
    served = app.test_client().get("/vendor-manifest.json").get_json()
    assert served["files"]["vendor/ethers.umd.min.js"][
        "integrity"] == integrity
    (web / "vendor" / "ethers.umd.min.js").write_bytes(b"evil")
    with pytest.raises(ValueError, match="vendor JS integrity"):
        _app(tmp_path / "bad", web_dir=web)


# ---- M1: CLI key surface --------------------------------------------

def test_cli_has_no_eth_key_argv():
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(
            ["address", "--qsc-key", "k.json", "--eth-key", TEST_ETH_KEY])


def test_cli_eth_key_from_env_and_file(tmp_path, monkeypatch):
    monkeypatch.setenv("QSC_SWAP_ETH_KEY", TEST_ETH_KEY)
    monkeypatch.delenv("ETH_PRIVATE_KEY", raising=False)
    acct = cli._eth_key(SimpleNamespace(eth_key_file=None))
    assert acct.address.startswith("0x")
    monkeypatch.delenv("QSC_SWAP_ETH_KEY")
    key_file = tmp_path / "eth.json"
    key_file.write_text(json.dumps({"private_key": TEST_ETH_KEY}))
    assert cli._eth_key(
        SimpleNamespace(eth_key_file=str(key_file))).address == \
        acct.address
    raw_file = tmp_path / "eth.key"
    raw_file.write_text(TEST_ETH_KEY + "\n")
    assert cli._eth_key(
        SimpleNamespace(eth_key_file=str(raw_file))).address == \
        acct.address
    with pytest.raises(SystemExit, match="QSC_SWAP_ETH_KEY"):
        cli._eth_key(SimpleNamespace(eth_key_file=None))


def test_cli_print_redacts_secrets(capsys):
    cli._print({"id": "x", "secret_hex": "ab" * 32,
                "nested": [{"private_key": TEST_ETH_KEY}],
                "hash_eth": "cd" * 32})
    out = capsys.readouterr().out
    assert "ab" * 32 not in out
    assert TEST_ETH_KEY not in out
    assert "<redacted>" in out
    assert "cd" * 32 in out  # hashlocks stay visible
    cli._write_order(None, {"secret_hex": "ef" * 32, "hash_qsc": "12"})
    out = capsys.readouterr().out
    assert "ef" * 32 not in out


def test_gitignore_covers_secrets():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1]
            / ".gitignore").read_text()
    for pattern in ("*.key", "session_secret", "web.env", "*.env",
                    "state/", "keystore"):
        assert pattern in text, pattern
