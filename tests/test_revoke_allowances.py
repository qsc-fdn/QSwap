"""scripts/revoke_allowances.py: dry-run default, fakes only."""
import importlib.util
import sys
from pathlib import Path

import pytest
from eth_account import Account

from qsc_swap.config import load_config

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "revoke_allowances", ROOT / "scripts" / "revoke_allowances.py")
revoke = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = revoke
_spec.loader.exec_module(revoke)

TEST_KEY = "0x" + "11" * 32
OWNER = Account.from_key(TEST_KEY).address


class FakeClient:
    def __init__(self, chain_id, allowances):
        self.chain_id = chain_id
        self.allowances = {(t.lower(), s.lower()): v
                           for (t, s), v in allowances.items()}
        self.approve_calls = []

    def rpc(self, method, params):
        assert method == "eth_chainId"
        return hex(self.chain_id)

    def token_allowance(self, token, owner, spender):
        assert owner.lower() == OWNER.lower()
        return self.allowances[(token.lower(), spender.lower())]

    def approve(self, key, token, spender, amount):
        self.approve_calls.append((key.address, token, spender, amount))
        return "0x" + "ef" * 32


def _allowances(cfg, nonzero_symbol=None):
    out = {}
    for target in revoke.spenders_for_config(cfg):
        out[(target.token, target.spender)] = (
            500 * 10 ** 6 if target.symbol == nonzero_symbol else 0)
    return out


def test_spenders_from_config():
    mainnet = revoke.spenders_for_config(load_config("mainnet"))
    assert [(t.symbol, t.spender_label) for t in mainnet] == [
        ("USDC", "Garden"), ("USDT", "Garden")]
    cfg = load_config("mainnet")
    assert mainnet[0].spender == cfg.eth_tokens["USDC"].htlc
    assert mainnet[1].spender == cfg.eth_tokens["USDT"].htlc
    sepolia = revoke.spenders_for_config(load_config("sepolia"))
    assert [(t.symbol, t.spender_label) for t in sepolia] == [
        ("USDC", "HTLCv3"), ("USDT", "HTLCv3")]
    assert sepolia[0].spender == load_config("sepolia").eth_htlc


def test_plan_rows_requires_every_allowance():
    cfg = load_config("mainnet")
    targets = revoke.spenders_for_config(cfg)
    with pytest.raises(ValueError, match="not read"):
        revoke.plan_rows(targets, {})
    rows = revoke.plan_rows(targets, _allowances(cfg, "USDC"))
    assert [r.action for r in rows] == ["revoke", "already-zero"]
    assert "action=revoke" in revoke.format_row(rows[0])


def test_dry_run_sends_nothing(capsys):
    cfg = load_config("mainnet")
    client = FakeClient(1, _allowances(cfg, "USDT"))
    rc = revoke.main(["--network", "mainnet", "--owner", OWNER],
                     client=client, environ={})
    assert rc == 0
    assert client.approve_calls == []
    out = capsys.readouterr().out
    assert "mode=dry-run" in out
    assert "1 nonzero allowance(s)" in out
    assert TEST_KEY not in out


def test_execute_revokes_only_nonzero(capsys):
    cfg = load_config("mainnet")
    client = FakeClient(1, _allowances(cfg, "USDC"))
    rc = revoke.main(["--network", "mainnet", "--execute"],
                     client=client,
                     environ={"MAKER_ETH_PRIVATE_KEY": TEST_KEY})
    assert rc == 0
    assert len(client.approve_calls) == 1
    _addr, token, spender, amount = client.approve_calls[0]
    assert token == cfg.eth_tokens["USDC"].address
    assert spender == cfg.eth_tokens["USDC"].htlc
    assert amount == 0
    out = capsys.readouterr().out
    assert "revoked USDC -> Garden" in out
    assert TEST_KEY not in out
    assert TEST_KEY[2:] not in out


def test_chain_id_mismatch_refuses_before_sending():
    cfg = load_config("mainnet")
    client = FakeClient(11155111, _allowances(cfg, "USDC"))
    with pytest.raises(SystemExit, match="chain id"):
        revoke.main(["--network", "mainnet", "--execute"],
                    client=client,
                    environ={"MAKER_ETH_PRIVATE_KEY": TEST_KEY})
    assert client.approve_calls == []


def test_execute_needs_key_and_network_is_required(capsys):
    cfg = load_config("sepolia")
    client = FakeClient(11155111, _allowances(cfg))
    with pytest.raises(SystemExit, match="--execute needs"):
        revoke.main(["--network", "sepolia", "--owner", OWNER,
                     "--execute"], client=client, environ={})
    with pytest.raises(SystemExit):  # argparse: --network required
        revoke.main(["--execute"], client=client, environ={})
    with pytest.raises(SystemExit, match="no maker key"):
        revoke.main(["--network", "sepolia"], client=client, environ={})
    assert client.approve_calls == []
