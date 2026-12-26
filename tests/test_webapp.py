import json
import threading
import time
from urllib.parse import quote

from qsc_swap.config import load_config
from qsc_swap.webapp import create_app

from fakes import Clock, FakeEth, FakeEthKey, FakeQsc, FakeQscKey


def _fund_taker(eth, owner, amount=1000000):
    cfg = load_config("sepolia")
    for tok in cfg.eth_tokens.values():
        key = (tok.address.lower(), owner.lower())
        eth.token_balances[key] = int(amount * 10 ** tok.decimals)


def _client(tmp_path):
    cfg = load_config("sepolia")
    clock = Clock(now=int(time.time()))
    qsc = FakeQsc(clock=clock)
    eth = FakeEth(clock)
    _fund_taker(eth, "0x" + "a" * 40)
    _fund_taker(eth, BROWSER)
    app = create_app(
        cfg, tmp_path / "state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=qsc, eth=eth, start_worker=False, require_login=False)
    app.testing = True
    return app.test_client(), qsc, eth, clock


def _fund_pool(eth, symbol="USDC", amount=1000):
    tok = load_config("sepolia").eth_tokens[symbol]
    eth.token_balances[tok.address.lower()] = int(amount * 10 ** tok.decimals)


def test_status_never_leaks_keys(tmp_path):
    client, *_ = _client(tmp_path)
    res = client.get("/api/status")
    assert res.status_code == 200
    body = res.get_json()
    assert body["network"] == "sepolia"
    assert set(body["wallets"]) == {"taker", "maker"}
    assert "key" not in json.dumps(body).lower().replace("keys stay", "")


def test_direction_a_full_flow_via_api(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    res = client.post("/api/swaps",
                      json={"direction": "eth_to_qsc", "amount": "105",
                            "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    swap_id = view["id"]
    assert view["status"] == "open"
    assert view["eth_asset"] == "USDC"
    assert view["amount_eth"] == "105"
    assert view["amount_qsc"] == "1000"
    assert view["actions"]["accept"]["available"] is True
    assert view["actions"]["claim"]["available"] is False

    res = client.post(f"/api/swaps/{swap_id}/accept")
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["status"] == "in_progress"
    assert view["actions"]["claim"]["available"] is False
    qsc.height_value = view["qsc_unlock_height"]
    view = client.get(f"/api/swaps/{swap_id}").get_json()
    assert view["actions"]["claim"]["available"] is True

    res = client.post(f"/api/swaps/{swap_id}/claim")
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["status"] == "settling"

    res = client.post(f"/api/swaps/{swap_id}/settle")
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["status"] == "complete"
    assert "secret_hex" not in json.dumps(view)
    assert [s["state"] for s in view["steps"]] == ["done"] * 4
    listed = client.get("/api/swaps").get_json()
    assert [v["id"] for v in listed] == [swap_id]


def test_direction_a_accept_after_unlock_height_passed(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    view = client.post("/api/swaps",
                       json={"direction": "eth_to_qsc", "amount": "105",
                             "eth_asset": "USDC"}).get_json()
    swap_id = view["id"]
    # The taker took long to lock ETH, so the planned unlock height passed.
    qsc.height_value = view["qsc_unlock_height"] + 20
    res = client.post(f"/api/swaps/{swap_id}/accept")
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["status"] == "in_progress"
    assert view["qsc_unlock_height"] > qsc.height_value
    assert view["qsc_refund_height"] > view["qsc_unlock_height"]
    assert view["actions"]["claim"]["available"] is False

    taker_rec = json.loads(
        (tmp_path / "state" / "taker" / f"{swap_id}.json").read_text())
    assert taker_rec["qsc_unlock_height"] == view["qsc_unlock_height"]
    assert taker_rec["qsc_refund_height"] == view["qsc_refund_height"]

    qsc.height_value = view["qsc_unlock_height"]
    view = client.get(f"/api/swaps/{swap_id}").get_json()
    assert view["actions"]["claim"]["available"] is True
    res = client.post(f"/api/swaps/{swap_id}/claim")
    assert res.status_code == 200, res.get_json()
    view = client.post(f"/api/swaps/{swap_id}/settle").get_json()
    assert view["status"] == "complete"


def test_direction_b_flow_and_limits(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    _fund_pool(eth)
    res = client.post("/api/swaps",
                      json={"direction": "qsc_to_eth", "amount": "0.0001",
                            "eth_asset": "USDC"})
    assert res.status_code == 400
    res = client.post("/api/swaps",
                      json={"direction": "qsc_to_eth", "amount": "1000",
                            "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    swap_id = view["id"]
    assert view["status"] == "open"
    view = client.post(f"/api/swaps/{swap_id}/accept").get_json()
    assert view["status"] == "in_progress"
    assert view["actions"]["claim"]["available"] is True
    view = client.post(f"/api/swaps/{swap_id}/claim").get_json()
    assert view["status"] == "settling"
    qsc.height_value = view["qsc_unlock_height"]
    view = client.post(f"/api/swaps/{swap_id}/settle").get_json()
    assert view["status"] == "complete"


def test_failed_source_lock_marks_swap_failed(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("rpc down")

    eth.lock_token = boom
    res = client.post("/api/swaps",
                      json={"direction": "eth_to_qsc", "amount": "105",
                            "eth_asset": "USDC"})
    # Internal errors are logged, not sent to the client.
    assert res.status_code == 500
    assert "rpc down" not in res.get_json()["error"]
    assert "server failed" in res.get_json()["error"]
    swaps = client.get("/api/swaps").get_json()
    assert swaps[0]["status"] == "failed"
    assert swaps[0]["actions"]["accept"]["available"] is False


def test_settings_update_validates(tmp_path):
    client, *_ = _client(tmp_path)
    res = client.post("/api/settings", json={"usdc_buy_price": 0.104,
                                             "usdc_sell_price": 0.095,
                                             "min_qsc": 1000, "max_qsc": 1500})
    assert res.status_code == 200
    assert res.get_json()["settings"]["usdc_buy_price"] == "0.104"
    res = client.post("/api/settings", json={"min_qsc": 999})
    assert res.status_code == 400
    assert "at least 1000" in res.get_json()["error"]
    res = client.post("/api/settings", json={"min_qsc": 2000, "max_qsc": 1500})
    assert res.status_code == 400
    res = client.post("/api/settings", json={"usdc_buy_price": 0.9,
                                             "usdc_sell_price": 0.95})
    assert res.status_code == 400
    res = client.post("/api/settings", json={"usdc_buy_price": 0.1,
                                             "usdc_sell_price": 0.1})
    assert res.status_code == 400
    assert "fee" in res.get_json()["error"]


def test_saved_min_qsc_below_floor_is_raised(tmp_path):
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "settings.json").write_text(json.dumps({"min_qsc": "0.1"}))
    client, *_ = _client(tmp_path)
    body = client.get("/api/status").get_json()
    assert body["settings"]["min_qsc"] == "1000"


def test_fixed_price_spread_defaults(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["amount_qsc"] == "1000"
    assert view["rate"] == 0.105
    _fund_pool(eth)
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["amount_eth"] == "95"
    assert view["rate"] == 0.095


def test_qsc_to_token_disabled_when_pool_below_1000(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    _fund_pool(eth, "USDC", 999)
    _fund_pool(eth, "USDT", 1000)
    body = client.get("/api/status").get_json()
    assets = {a["symbol"]: a for a in body["eth_assets"]}
    assert assets["USDC"]["sell_enabled"] is False
    assert assets["USDT"]["sell_enabled"] is True
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "100", "eth_asset": "USDC"})
    assert res.status_code == 400
    assert "QSC → USDC is disabled" in res.get_json()["error"]
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDT"})
    assert res.status_code == 200, res.get_json()


def test_login_gate_protects_api(tmp_path):
    cfg = load_config("sepolia")
    clock = Clock(now=int(time.time()))
    app = create_app(
        cfg, tmp_path / "state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=FakeQsc(clock=clock), eth=FakeEth(clock), start_worker=False,
        password="correct horse battery")
    app.testing = True
    client = app.test_client()
    assert client.get("/api/status").status_code == 401
    assert client.post("/api/settings",
                       json={"usdc_buy_price": 1.05}).status_code == 401
    assert client.get("/api/cb-open?url=bad").status_code == 400
    assert client.post("/api/login",
                       json={"password": "nope"}).status_code == 401
    assert client.get("/api/status").status_code == 401
    assert client.post("/api/login",
                       json={"password": "correct horse battery"}).status_code == 200
    res = client.get("/api/status")
    assert res.status_code == 200
    assert res.get_json()["auth"] is True
    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/status").status_code == 401


def test_cb_open_uses_coinbase_link_with_our_fallback(tmp_path, monkeypatch):
    import qsc_swap.webapp as webapp
    client, *_ = _client(tmp_path)
    seen = {}

    def fake(target, user_agent=webapp.COINBASE_ANDROID_UA):
        seen["target"] = target
        return ("intent://open?_branch_referrer=x&link_click_id=1#Intent;"
                "scheme=cbwallet;package=org.toshi;"
                "S.browser_fallback_url=https%3A%2F%2Fplay.google.com%2Fstore;"
                "B.branch_intent=true;end")

    monkeypatch.setattr(webapp, "_fetch_coinbase_intent", fake)
    target = "https://localhost/swap/"
    res = client.get("/api/cb-open?url=" + quote(target, safe=""),
                     headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14) Mobile"})
    assert res.status_code == 200, res.get_json()
    assert res.headers.get("Cache-Control") == "no-store"
    assert seen["target"] == target
    url = res.get_json()["url"]
    assert "S.browser_fallback_url=" + quote(target + "?cbmissing=1", safe="") + ";" in url
    assert "play.google.com" not in url
    assert url.endswith("B.branch_intent=true;end")
    assert client.get("/api/cb-open?url=" + quote("https://evil.example/swap/", safe="")).status_code == 400
    assert client.get("/api/cb-open?url=" + quote("http://localhost/swap/", safe="")).status_code == 400


def test_cb_open_rewrites_fallback_and_sets_it_when_missing():
    from qsc_swap.webapp import _coinbase_fallback_url, _rewrite_intent_fallback
    target = "https://swap.example.com/swap/?x=1#top"
    assert _coinbase_fallback_url(target) == "https://swap.example.com/swap/?x=1&cbmissing=1"
    fallback = quote("https://swap.example.com/swap/?cbmissing=1", safe="")
    old = "intent://open?_r=1#Intent;scheme=cbwallet;package=org.toshi;B.branch_intent=true;end"
    new = _rewrite_intent_fallback(old, "https://swap.example.com/swap/?cbmissing=1")
    assert new.count("S.browser_fallback_url") == 1
    assert fallback in new
    assert new.endswith(";end")
    old2 = ("intent://open?_r=1#Intent;scheme=cbwallet;"
            "S.browser_fallback_url=https%3A%2F%2Fplay.google.com;end")
    new2 = _rewrite_intent_fallback(old2, "https://swap.example.com/swap/?cbmissing=1")
    assert "play.google.com" not in new2
    assert new2.endswith("S.browser_fallback_url=" + fallback + ";end")


def test_mm_open_uses_direct_metamask_dapp_link_with_our_fallback(tmp_path):
    client, *_ = _client(tmp_path)
    target = "https://localhost/swap/"
    res = client.get("/api/mm-open?url=" + quote(target, safe=""),
                     headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14) Mobile"})
    assert res.status_code == 200, res.get_json()
    assert res.headers.get("Cache-Control") == "no-store"
    url = res.get_json()["url"]
    assert url.startswith(
        "intent://dapp/localhost/swap/#Intent;scheme=metamask;"
        "package=io.metamask;")
    assert "link_click_id" not in url
    assert url.endswith("S.browser_fallback_url=" + quote(
        target + "?mmmissing=1", safe="") + ";end")
    assert client.get("/api/mm-open?url=" + quote(
        "https://evil.example/swap/", safe="")).status_code == 400
    assert client.get("/api/mm-open?url=" + quote(
        "http://localhost/swap/", safe="")).status_code == 400
    # no login is needed for the app link endpoints
    assert client.get("/api/mm-open?url=bad").status_code == 400


def test_mm_open_keeps_query_marker_in_intent(tmp_path):
    client, *_ = _client(tmp_path)
    target = "https://localhost/swap/?inmm=1"
    res = client.get("/api/mm-open?url=" + quote(target, safe=""),
                     headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14) Mobile"})
    assert res.status_code == 200, res.get_json()
    url = res.get_json()["url"]
    assert url.startswith(
        "intent://dapp/localhost/swap/?inmm=1#Intent;scheme=metamask;"
        "package=io.metamask;")


def test_metamask_dapp_url_uses_host_and_path():
    from qsc_swap.webapp import _metamask_dapp_url, _missing_fallback_url
    assert _metamask_dapp_url("https://swap.example.com/swap/?x=1#top") == (
        "https://metamask.app.link/dapp/swap.example.com/swap/")
    assert _missing_fallback_url("https://swap.example.com/swap/?cbmissing=1",
                                 "mmmissing") == (
        "https://swap.example.com/swap/?mmmissing=1")


BROWSER = "0x" + "c" * 40


def test_browser_eth_lock_then_claim_and_settle(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    swap_id = view["id"]
    assert view["taker_eth"].lower() == BROWSER
    assert view["actions"]["accept"]["available"] is False
    req = view["tx_request"]
    assert req["kind"] == "lock_eth"
    assert req["value"] == "0"
    assert req["token"].lower() == load_config("sepolia").eth_tokens["USDC"].address.lower()
    assert eth.get_swap(swap_id).status == "none"
    tx = eth.lock_token(FakeEthKey(BROWSER), swap_id, view["maker_eth"],
                        req["token"], int(view["amount_eth_wei"]),
                        view["eth_timeout"])
    res = client.post(f"/api/swaps/{swap_id}/submitted",
                      json={"kind": "lock_eth", "tx": tx})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["tx"]["eth_lock"] == tx
    assert view["actions"]["accept"]["available"] is True
    view = client.post(f"/api/swaps/{swap_id}/accept").get_json()
    qsc.height_value = view["qsc_unlock_height"]
    view = client.post(f"/api/swaps/{swap_id}/claim").get_json()
    assert "tx_request" not in view
    view = client.post(f"/api/swaps/{swap_id}/settle").get_json()
    assert view["status"] == "complete"


def test_browser_eth_claim_and_cancel(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    _fund_pool(eth)
    view = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    swap_id = view["id"]
    assert view["taker_eth"].lower() == BROWSER
    assert "tx_request" not in view
    view = client.post(f"/api/swaps/{swap_id}/accept").get_json()
    assert view["status"] == "in_progress"
    res = client.post(f"/api/swaps/{swap_id}/claim")
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["tx_request"]["kind"] == "claim_eth"
    rec = tmp_path / "state" / "taker" / f"{swap_id}.json"
    secret = json.loads(rec.read_text())["secret_hex"]
    tx = eth.claim(FakeEthKey(BROWSER), swap_id, secret)
    view = client.post(f"/api/swaps/{swap_id}/submitted",
                       json={"kind": "claim_eth", "tx": tx}).get_json()
    assert view["status"] == "settling"
    qsc.height_value = view["qsc_unlock_height"]
    view = client.post(f"/api/swaps/{swap_id}/settle").get_json()
    assert view["status"] == "complete"

    view = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    res = client.post(f"/api/swaps/{view['id']}/cancel")
    assert res.status_code == 200
    assert res.get_json()["status"] == "failed"


def _login_with(client, key):
    from qsc.crypto.address import address_to_string
    addr = address_to_string(key.address)
    pk = bytes(key.pk).hex()
    res = client.post("/api/login/challenge",
                      json={"address": addr, "pk": pk})
    assert res.status_code == 200, res.get_json()
    msg = res.get_json()["message"]
    sig = key.sign(msg.encode("utf-8")).hex()
    res = client.post("/api/login", json={
        "address": addr, "pk": pk, "scheme": "ml_dsa_44",
        "signature": sig})
    assert res.status_code == 200, res.get_json()
    return addr


def _login_client(tmp_path):
    from qsc.crypto.slhdsa import KeyPair
    cfg = load_config("sepolia")
    clock = Clock(now=int(time.time()))
    qsc = FakeQsc(clock=clock)
    eth = FakeEth(clock)
    _fund_taker(eth, "0x" + "a" * 40)
    _fund_taker(eth, BROWSER)
    maker_key = KeyPair.generate("ml_dsa_44")
    maker_qsc = FakeQscKey(int.from_bytes(maker_key.address, "big"))
    app = create_app(
        cfg, tmp_path / "state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        maker_qsc, FakeEthKey("0x" + "b" * 40),
        qsc=qsc, eth=eth, start_worker=False)
    app.testing = True
    client = app.test_client()
    assert client.get("/api/status").status_code == 401
    key = KeyPair.generate("ml_dsa_44")
    addr = _login_with(client, key)
    maker_client = app.test_client()
    _login_with(maker_client, maker_key)
    return client, qsc, eth, clock, key, addr, maker_client


def test_wallet_login_challenge_and_logout(tmp_path):
    client, qsc, eth, clock, key, addr, _ = _login_client(tmp_path)
    body = client.get("/api/status").get_json()
    assert body["auth"] is True
    assert body["user"]["qsc"] == addr
    res = client.post("/api/login/challenge", json={
        "address": addr, "pk": bytes(key.pk).hex()})
    assert res.status_code == 200
    res = client.post("/api/login", json={
        "address": addr, "pk": bytes(key.pk).hex(),
        "signature": "00" * 10})
    assert res.status_code == 401
    # A server restart drops in-memory sessions: the old cookie must fail.
    client.application.extensions["qsc_swap"].sessions.clear()
    assert client.get("/api/status").status_code == 401
    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/status").status_code == 401


def test_wallet_login_token_header_works_without_cookies(tmp_path):
    from qsc.crypto.slhdsa import KeyPair
    from qsc.crypto.address import address_to_string
    cfg = load_config("sepolia")
    clock = Clock(now=int(time.time()))
    qsc = FakeQsc(clock=clock)
    eth = FakeEth(clock)
    _fund_taker(eth, "0x" + "a" * 40)
    _fund_taker(eth, BROWSER)
    app = create_app(
        cfg, tmp_path / "state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=qsc, eth=eth, start_worker=False)
    app.testing = True
    client = app.test_client()
    key = KeyPair.generate("ml_dsa_44")
    addr = address_to_string(key.address)
    pk = bytes(key.pk).hex()
    res = client.post("/api/login/challenge",
                      json={"address": addr, "pk": pk})
    assert res.status_code == 200
    sig = key.sign(res.get_json()["message"].encode("utf-8")).hex()
    res = client.post("/api/login", json={
        "address": addr, "pk": pk, "scheme": "ml_dsa_44",
        "signature": sig})
    assert res.status_code == 200
    token = res.get_json()["token"]
    assert token
    # A client that keeps no cookie, as in the Android MetaMask browser,
    # is still signed in when it sends the token in the header.
    bare = app.test_client()
    assert bare.get("/api/status").status_code == 401
    assert bare.get("/api/status",
                    headers={"X-QSwap-Session": token}).status_code == 200
    assert bare.get("/api/swaps",
                    headers={"X-QSwap-Session": token}).status_code == 200
    assert bare.get("/api/status",
                    headers={"X-QSwap-Session": "bogus"}).status_code == 401
    assert bare.post("/api/logout",
                     headers={"X-QSwap-Session": token}).status_code == 200
    assert bare.get("/api/status",
                    headers={"X-QSwap-Session": token}).status_code == 401


def test_server_has_no_wallet_seed_endpoints(tmp_path):
    client, *_ = _login_client(tmp_path)
    res = client.post("/api/swap-wallet/create", json={"scheme": "ml_dsa_44"})
    assert res.status_code == 404
    res = client.post("/api/swap-wallet/recover",
                      json={"mnemonic": (("abandon " * 23) + "art")})
    assert res.status_code == 404


def test_browser_swap_secret_never_reaches_the_server_before_claim(tmp_path):
    from qsc_swap.config import load_config
    from qsc_swap.crypto import (eth_hashlock, qsc_hash_rule, qsc_secret_hash,
                                 sha256_bytes)
    client, qsc, eth, clock, key, addr, maker = _login_client(tmp_path)
    _fund_pool(eth)
    cfg = load_config("sepolia")
    secret = "11" * 32
    sec = bytes.fromhex(secret)
    h_eth = eth_hashlock(sec).hex()
    use_k = qsc_hash_rule(qsc.height(), cfg.qsc_keccak512_height) == "keccak512"
    h_qsc = (qsc_secret_hash(sec, None, cfg.qsc_keccak512_height).hex()
             if use_k else sha256_bytes(sec).hex())

    # Direction A: ETH -> QSC from a browser taker.
    body = {"direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
            "taker_eth": BROWSER, "hash_eth": h_eth, "hash_qsc": h_qsc}
    res = client.post("/api/swaps", json=body)
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["id"] == h_eth
    rec = json.loads((tmp_path / "state" / "taker" / f"{h_eth}.json").read_text())
    assert rec["secret_hex"] == ""
    tx = eth.lock_token(FakeEthKey(BROWSER), h_eth, view["maker_eth"],
                        view["tx_request"]["token"],
                        int(view["amount_eth_wei"]), view["eth_timeout"])
    res = client.post(f"/api/swaps/{h_eth}/submitted",
                      json={"kind": "lock_eth", "tx": tx})
    assert res.status_code == 200, res.get_json()
    res = maker.post(f"/api/swaps/{h_eth}/accept")
    assert res.status_code == 200, res.get_json()
    qsc.height_value = res.get_json()["qsc_unlock_height"]
    res = client.post(f"/api/swaps/{h_eth}/claim", json={})
    assert res.status_code == 400
    assert "secret" in res.get_json()["error"]
    res = client.post(f"/api/swaps/{h_eth}/claim",
                      json={"secret": "22" * 32})
    assert res.status_code == 400
    assert "does not match" in res.get_json()["error"]
    res = client.post(f"/api/swaps/{h_eth}/claim",
                      json={"secret": secret})
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["tx_request"]["kind"] == "claim_qsc"
    rec = json.loads((tmp_path / "state" / "taker" / f"{h_eth}.json").read_text())
    assert rec["secret_hex"] == secret

    # Direction B: QSC -> ETH from a browser taker.
    secret2 = "33" * 32
    sec2 = bytes.fromhex(secret2)
    h_eth2 = eth_hashlock(sec2).hex()
    h_qsc2 = (qsc_secret_hash(sec2, None, cfg.qsc_keccak512_height).hex()
              if use_k else sha256_bytes(sec2).hex())
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC",
        "taker_eth": BROWSER, "hash_eth": h_eth2, "hash_qsc": h_qsc2})
    assert res.status_code == 200, res.get_json()
    view2 = res.get_json()
    sid2 = h_eth2
    rec = json.loads((tmp_path / "state" / "taker" / f"{sid2}.json").read_text())
    assert rec["secret_hex"] == ""
    sig = "cd" * 8
    res = client.post(f"/api/swaps/{sid2}/submitted",
                      json={"kind": "lock_qsc", "signature": sig})
    assert res.status_code == 200, res.get_json()
    assert maker.post(f"/api/swaps/{sid2}/accept").status_code == 200
    res = client.post(f"/api/swaps/{sid2}/claim", json={})
    assert res.status_code == 400
    res = client.post(f"/api/swaps/{sid2}/claim", json={"secret": secret2})
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["tx_request"]["kind"] == "claim_eth"


def test_browser_swap_keccak512_hash_full_flow_after_fork(tmp_path):
    from qsc_swap.crypto import eth_hashlock, keccak512_bytes, sha256_bytes
    client, qsc, eth, clock, key, addr, maker = _login_client(tmp_path)
    _fund_pool(eth)
    qsc.height_value = qsc.keccak512_height + 100
    sig = "cd" * 8

    # Direction A: ETH -> QSC from a browser taker at the Keccak-512 rule.
    secret = bytes.fromhex("44" * 32)
    h_eth = eth_hashlock(secret).hex()
    h_qsc = keccak512_bytes(secret).hex()
    assert len(h_qsc) == 128
    body = {"direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
            "taker_eth": BROWSER, "hash_eth": h_eth}
    # A SHA-256 QSC hash (32 bytes) is wrong at or above the fork height.
    res = client.post("/api/swaps", json={
        **body, "hash_qsc": sha256_bytes(secret).hex()})
    assert res.status_code == 400
    assert "secret hash" in res.get_json()["error"]
    res = client.post("/api/swaps", json={**body, "hash_qsc": h_qsc})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["id"] == h_eth
    rec = json.loads((tmp_path / "state" / "taker" / f"{h_eth}.json").read_text())
    assert rec["secret_hex"] == ""
    assert rec["hash_qsc_hex"] == h_qsc
    tx = eth.lock_token(FakeEthKey(BROWSER), h_eth, view["maker_eth"],
                        view["tx_request"]["token"],
                        int(view["amount_eth_wei"]), view["eth_timeout"])
    res = client.post(f"/api/swaps/{h_eth}/submitted",
                      json={"kind": "lock_eth", "tx": tx})
    assert res.status_code == 200, res.get_json()
    res = maker.post(f"/api/swaps/{h_eth}/accept")
    assert res.status_code == 200, res.get_json()
    qsc.height_value = res.get_json()["qsc_unlock_height"]
    lock = qsc.locks[list(qsc.locks)[-1]]
    assert lock["secret_hash"] == keccak512_bytes(secret)
    res = client.post(f"/api/swaps/{h_eth}/claim",
                      json={"secret": secret.hex()})
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["tx_request"]["kind"] == "claim_qsc"
    res = client.post(f"/api/swaps/{h_eth}/submitted",
                      json={"kind": "claim_qsc", "signature": sig})
    assert res.status_code == 200, res.get_json()
    res = maker.post(f"/api/swaps/{h_eth}/settle")
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["status"] == "complete"

    # Direction B: QSC -> ETH from a browser taker at the Keccak-512 rule.
    secret2 = bytes.fromhex("55" * 32)
    h_eth2 = eth_hashlock(secret2).hex()
    h_qsc2 = keccak512_bytes(secret2).hex()
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC",
        "taker_eth": BROWSER, "hash_eth": h_eth2, "hash_qsc": h_qsc2})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    rec = json.loads((tmp_path / "state" / "taker" / f"{h_eth2}.json").read_text())
    assert rec["secret_hex"] == ""
    assert rec["hash_qsc_hex"] == h_qsc2
    res = client.post(f"/api/swaps/{h_eth2}/submitted",
                      json={"kind": "lock_qsc", "signature": sig})
    assert res.status_code == 200, res.get_json()
    lock = qsc.locks[list(qsc.locks)[-1]]
    assert lock["secret_hash"] == keccak512_bytes(secret2)
    assert maker.post(f"/api/swaps/{h_eth2}/accept").status_code == 200
    res = client.post(f"/api/swaps/{h_eth2}/claim",
                      json={"secret": secret2.hex()})
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["tx_request"]["kind"] == "claim_eth"
    tx2 = eth.claim(FakeEthKey(BROWSER), h_eth2, secret2.hex())
    res = client.post(f"/api/swaps/{h_eth2}/submitted",
                      json={"kind": "claim_eth", "tx": tx2})
    assert res.status_code == 200, res.get_json()
    qsc.height_value = res.get_json()["qsc_unlock_height"]
    res = maker.post(f"/api/swaps/{h_eth2}/settle")
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["status"] == "complete"


def test_server_wallet_flows_after_qsc_keccak512_fork(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    _fund_pool(eth)
    qsc.height_value = qsc.keccak512_height + 100

    view = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105",
        "eth_asset": "USDC"}).get_json()
    swap_id = view["id"]
    view = client.post(f"/api/swaps/{swap_id}/accept").get_json()
    assert view["status"] == "in_progress"
    lock = qsc.locks[list(qsc.locks)[-1]]
    assert len(lock["secret_hash"]) == 64
    qsc.height_value = view["qsc_unlock_height"]
    assert client.post(f"/api/swaps/{swap_id}/claim").status_code == 200
    view = client.post(f"/api/swaps/{swap_id}/settle").get_json()
    assert view["status"] == "complete"

    view = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000",
        "eth_asset": "USDC"}).get_json()
    swap_id = view["id"]
    view = client.post(f"/api/swaps/{swap_id}/accept").get_json()
    assert view["status"] == "in_progress"
    assert client.post(f"/api/swaps/{swap_id}/claim").status_code == 200
    qsc.height_value = view["qsc_unlock_height"]
    view = client.post(f"/api/swaps/{swap_id}/settle").get_json()
    assert view["status"] == "complete"


def test_wallet_address_from_pk_only(tmp_path):
    client, *_ = _login_client(tmp_path)
    from qsc.crypto.slhdsa import KeyPair
    from qsc.crypto.address import address_to_string
    key = KeyPair.generate("ml_dsa_44")
    addr = address_to_string(key.address)
    res = client.post("/api/wallet/address", json={"pk": bytes(key.pk).hex()})
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["address"] == addr
    assert res.get_json()["scheme"] == "ml_dsa_44"
    res = client.post("/api/wallet/address", json={"address": addr})
    assert res.status_code == 400


def test_wallet_login_swap_eth_to_qsc(tmp_path):
    client, qsc, eth, clock, key, addr, maker = _login_client(tmp_path)
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    swap_id = view["id"]
    assert view["taker_qsc"].lower() == key.address.hex()
    assert view["tx_request"]["kind"] == "lock_eth"
    req = view["tx_request"]
    tx = eth.lock_token(FakeEthKey(BROWSER), swap_id, view["maker_eth"],
                        req["token"], int(view["amount_eth_wei"]),
                        view["eth_timeout"])
    view = client.post(f"/api/swaps/{swap_id}/submitted",
                       json={"kind": "lock_eth", "tx": tx}).get_json()
    assert view["actions"]["accept"]["available"] is True
    view = maker.post(f"/api/swaps/{swap_id}/accept").get_json()
    qsc.height_value = view["qsc_unlock_height"]
    view = client.post(f"/api/swaps/{swap_id}/claim").get_json()
    assert view["tx_request"]["kind"] == "claim_qsc"
    view = client.post(f"/api/swaps/{swap_id}/submitted",
                       json={"kind": "claim_qsc", "signature": "ab" * 8}).get_json()
    assert view["status"] == "settling"
    view = maker.post(f"/api/swaps/{swap_id}/settle").get_json()
    assert view["status"] == "complete"


def test_usdc_swap_flow_and_asset_view(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    res = client.post("/api/settings",
                      json={"usdt_buy_price": 2, "usdt_sell_price": 1.5})
    assert res.status_code == 200
    body = client.get("/api/status").get_json()
    assets = {a["symbol"]: a for a in body["eth_assets"]}
    assert set(assets) == {"USDC", "USDT"}
    assert assets["USDC"]["sell_enabled"] is False
    assert assets["USDC"]["buy_price"] == "0.105"
    assert assets["USDC"]["sell_price"] == "0.095"
    assert assets["USDT"]["buy_price"] == "2"
    assert assets["USDT"]["sell_price"] == "1.5"
    assert assets["USDT"]["label"] == "USDT (test)"
    assert body["wallets"]["maker"]["tokens"]["USDC"] == "0"
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["eth_asset"] == "USDC"
    assert view["amount_eth"] == "105"
    assert view["amount_qsc"] == "1000"
    assert view["rate"] == 0.105
    assert "USDC" in view["steps"][0]["title"]
    swap_id = view["id"]
    token = load_config("sepolia").eth_tokens["USDC"].address
    assert eth.get_swap(swap_id).token == token
    assert eth.get_swap(swap_id).amount == 105_000_000
    view = client.post(f"/api/swaps/{swap_id}/accept").get_json()
    qsc.height_value = view["qsc_unlock_height"]
    view = client.post(f"/api/swaps/{swap_id}/claim").get_json()
    view = client.post(f"/api/swaps/{swap_id}/settle").get_json()
    assert view["status"] == "complete"
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "104.99", "eth_asset": "USDC"})
    assert res.status_code == 400
    assert "minimum swap is 1000 QSC" in res.get_json()["error"]


def test_browser_eth_lock_uses_one_confirmation(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    view = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    swap_id = view["id"]
    req = view["tx_request"]
    tx = eth.lock_token(FakeEthKey(BROWSER), swap_id, view["maker_eth"],
                        req["token"], int(view["amount_eth_wei"]),
                        view["eth_timeout"])
    res = client.post(f"/api/swaps/{swap_id}/submitted",
                      json={"kind": "lock_eth", "tx": tx})
    assert res.status_code == 200, res.get_json()
    # Mainnet waits for 32 confirmations before settlement, but the lock
    # reply must not wait that long.
    assert eth.last_wait_confirmations == 1


def test_cancel_is_refused_when_eth_lock_exists(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    view = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    swap_id = view["id"]
    req = view["tx_request"]
    eth.lock_token(FakeEthKey(BROWSER), swap_id, view["maker_eth"],
                   req["token"], int(view["amount_eth_wei"]),
                   view["eth_timeout"])
    res = client.post(f"/api/swaps/{swap_id}/cancel")
    assert res.status_code == 409
    assert client.get(f"/api/swaps/{swap_id}").get_json()["status"] == "open"


def test_worker_recovers_eth_lock_for_a_failed_record(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    view = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    swap_id = view["id"]
    req = view["tx_request"]
    tx = eth.lock_token(FakeEthKey(BROWSER), swap_id, view["maker_eth"],
                        req["token"], int(view["amount_eth_wei"]),
                        view["eth_timeout"])
    # The lock is on chain, but the record was marked failed first.
    path = tmp_path / "state" / "taker" / f"{swap_id}.json"
    rec = json.loads(path.read_text())
    rec["status"] = "failed"
    rec["eth_lock_tx"] = None
    rec["events"].append({"at": int(clock()), "text": "cancelled before lock"})
    path.write_text(json.dumps(rec))
    # Before recovery the refund is closed.
    view = client.get(f"/api/swaps/{swap_id}").get_json()
    assert view["status"] == "failed"
    assert view["actions"]["refund"]["available"] is False
    eth.find_lock_tx = lambda hashlock: tx if hashlock == swap_id else None
    core = client.application.extensions["qsc_swap"]
    core._worker_cycle()
    view = client.get(f"/api/swaps/{swap_id}").get_json()
    assert view["status"] == "open"
    assert view["tx"]["eth_lock"] == tx
    assert view["actions"]["accept"]["available"] is True
    eth.swaps[swap_id]["timeout"] = int(time.time()) - 1
    view = client.get(f"/api/swaps/{swap_id}").get_json()
    assert view["actions"]["refund"]["available"] is True
    res = client.post(f"/api/swaps/{swap_id}/refund")
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["tx_request"]["kind"] == "refund_eth"


def test_worker_lock_lookup_only_scans_since_the_order(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    view = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    swap_id = view["id"]
    path = tmp_path / "state" / "taker" / f"{swap_id}.json"
    rec = json.loads(path.read_text())
    rec["status"] = "failed"
    rec["eth_lock_tx"] = None
    rec["created_at"] = int(clock()) - 600
    path.write_text(json.dumps(rec))
    seen = {}

    def finder(hashlock, scan_blocks=2000):
        seen["scan"] = scan_blocks
        return None

    eth.find_lock_tx = finder
    core = client.application.extensions["qsc_swap"]
    core._worker_cycle()
    # 10 minutes of 12 s blocks plus a small margin, not the 2000 default.
    assert 40 <= seen["scan"] <= 70
    # The same record is not scanned again before the 60 s rate limit.
    seen.clear()
    core._worker_cycle()
    assert seen == {}


def test_worker_confirms_eth_lock_with_saved_hash_and_raw(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    view = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    swap_id = view["id"]
    req = view["tx_request"]
    tx = eth.lock_token(FakeEthKey(BROWSER), swap_id, view["maker_eth"],
                        req["token"], int(view["amount_eth_wei"]),
                        view["eth_timeout"])
    # The lock reply was lost: the record has the hash and raw tx, but is
    # still marked unconfirmed.
    path = tmp_path / "state" / "taker" / f"{swap_id}.json"
    rec = json.loads(path.read_text())
    rec["eth_lock_tx"] = tx
    rec["eth_lock_raw"] = "0xdead"
    rec["events"].append({"at": int(clock()), "text":
                          "eth lock submission unconfirmed"})
    path.write_text(json.dumps(rec))
    core = client.application.extensions["qsc_swap"]
    core._worker_cycle()
    rec = json.loads(path.read_text())
    assert rec["eth_lock_tx"] == tx
    assert rec["eth_lock_raw"] is None
    assert rec["events"][-1]["text"] == "eth locked"


def test_worker_recovers_maker_qsc_lock_after_lost_reply(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    view = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    swap_id = view["id"]
    req = view["tx_request"]
    tx = eth.lock_token(FakeEthKey(BROWSER), swap_id, view["maker_eth"],
                        req["token"], int(view["amount_eth_wei"]),
                        view["eth_timeout"])
    client.post(f"/api/swaps/{swap_id}/submitted",
                json={"kind": "lock_eth", "tx": tx})
    core = client.application.extensions["qsc_swap"]
    taker = core._load(core.taker.store, swap_id)
    made = core._accept_locked(taker)
    lock_id, rec = made.qsc_lock_tx, made.qsc_lock_record_b64
    # Mimic a server stop after the maker lock was pushed but before the
    # reply recorded it.
    made.qsc_lock_tx = None
    made.qsc_lock_record_b64 = None
    made.note("qsc lock submission unconfirmed")
    core.maker.store.save(made)
    # No match yet: the worker skips the record without an error.
    core._worker_cycle()
    m = core._load(core.maker.store, swap_id)
    assert m.qsc_lock_tx is None
    # Once the lock is on chain, the worker finds it and goes on.
    qsc.find_create_lock_tx = lambda sender, beneficiary, amount, secret_hash: (
        (lock_id, rec)
        if (bytes.fromhex(made.taker_qsc) == beneficiary
            and int(made.amount_qsc_shor) == amount
            and bytes.fromhex(made.hash_qsc_hex) == secret_hash) else None)
    core._worker_cycle()
    m = core._load(core.maker.store, swap_id)
    assert m.qsc_lock_tx == lock_id
    assert m.qsc_lock_record_b64 == rec
    view = client.get(f"/api/swaps/{swap_id}").get_json()
    assert view["steps"][1]["tx"] == lock_id
    assert view["tx"]["qsc_lock"] == lock_id


def test_browser_usdc_lock_request_has_approval(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    req = view["tx_request"]
    token = load_config("sepolia").eth_tokens["USDC"].address
    assert req["kind"] == "lock_eth"
    assert req["value"] == "0"
    assert req["token"].lower() == token.lower()
    assert len(req["approvals"]) == 1
    assert req["approvals"][0]["to"].lower() == token.lower()
    assert view["steps"][0]["title"] == "Lock USDC"
    tx = eth.lock_token(FakeEthKey(BROWSER), view["id"], view["maker_eth"],
                        req["token"], int(view["amount_eth_wei"]),
                        view["eth_timeout"])
    view = client.post(f"/api/swaps/{view['id']}/submitted",
                       json={"kind": "lock_eth", "tx": tx}).get_json()
    assert view["actions"]["accept"]["available"] is True


def test_wallet_login_qsc_to_usdt(tmp_path):
    client, qsc, eth, clock, key, addr, maker = _login_client(tmp_path)
    _fund_pool(eth, "USDT")
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDT",
        "taker_eth": BROWSER})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    assert view["eth_asset"] == "USDT"
    assert view["amount_eth"] == "95"
    assert view["tx_request"]["kind"] == "lock_qsc"
    swap_id = view["id"]
    view = client.post(f"/api/swaps/{swap_id}/submitted",
                       json={"kind": "lock_qsc",
                             "signature": "cd" * 8}).get_json()
    view = maker.post(f"/api/swaps/{swap_id}/accept").get_json()
    token = load_config("sepolia").eth_tokens["USDT"].address
    assert eth.get_swap(swap_id).token == token
    assert eth.get_swap(swap_id).amount == 95_000_000
    assert view["steps"][1]["title"] == "Maker locks USDT (test)"
    res = client.post(f"/api/swaps/{swap_id}/claim")
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["tx_request"]["kind"] == "claim_eth"


def test_maker_needs_eth_fee_for_direction_a(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    core = client.application.extensions["qsc_swap"]
    eth.settlement_fee = 10 ** 16
    eth.eth_balances[core.maker_eth.address.lower()] = 10 ** 15
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC"})
    assert res.status_code == 400
    assert ("the maker ETH balance is too low for the network fee"
            in res.get_json()["error"])
    eth.eth_balances[core.maker_eth.address.lower()] = 10 ** 16
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()


def test_maker_needs_eth_fee_for_direction_b(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    core = client.application.extensions["qsc_swap"]
    _fund_pool(eth)
    eth.lock_fee = 10 ** 16
    eth.settlement_fee = 10 ** 16
    eth.eth_balances[core.maker_eth.address.lower()] = 10 ** 15
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC"})
    assert res.status_code == 400
    assert ("the maker ETH balance is too low for the network fee"
            in res.get_json()["error"])
    # The lock fee alone is not enough: a possible refund needs gas too.
    eth.eth_balances[core.maker_eth.address.lower()] = 10 ** 16
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC"})
    assert res.status_code == 400
    eth.eth_balances[core.maker_eth.address.lower()] = 2 * 10 ** 16
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()


def test_maker_needs_qsc_fees_for_both_directions(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    core = client.application.extensions["qsc_swap"]
    _fund_pool(eth)
    maker_addr = core.maker_qsc.address
    # Direction A: the maker needs the amount, top-up and QSC tx fees.
    qsc.balances[maker_addr] = 1000 * 10 ** 9
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC"})
    assert res.status_code == 400
    assert "the maker QSC balance is too low for this swap" in res.get_json()["error"]
    # Direction B: the maker needs the QSC fee for its final claim.
    qsc.balances[maker_addr] = 10
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC"})
    assert res.status_code == 400
    assert "the maker QSC balance is too low for this swap" in res.get_json()["error"]
    qsc.balances[maker_addr] = qsc.claim_fee
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()


def test_taker_needs_eth_fee_and_qsc_fee(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    core = client.application.extensions["qsc_swap"]
    _fund_pool(eth)
    # Direction A: the browser taker needs ETH for the lock gas and for a
    # possible refund.
    eth.lock_fee = 10 ** 16
    eth.settlement_fee = 10 ** 16
    eth.eth_balances[BROWSER.lower()] = 10 ** 15
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER})
    assert res.status_code == 400
    assert ("your ETH balance is too low for the network fee"
            in res.get_json()["error"])
    eth.eth_balances[BROWSER.lower()] = 10 ** 16
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER})
    assert res.status_code == 400
    eth.eth_balances[BROWSER.lower()] = 2 * 10 ** 16
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER})
    assert res.status_code == 200, res.get_json()
    # Direction B: the taker needs the amount plus two QSC tx fees.
    qsc.balances[core.taker_qsc.address] = 1000 * 10 ** 9
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC"})
    assert res.status_code == 400
    assert "your QSC balance is too low for this swap" in res.get_json()["error"]
    qsc.balances[core.taker_qsc.address] = 1000 * 10 ** 9 + 2 * qsc.claim_fee
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC"})
    assert res.status_code == 200, res.get_json()


def test_accept_refused_when_maker_loses_eth_fee(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    core = client.application.extensions["qsc_swap"]
    _fund_pool(eth)
    view = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    swap_id = view["id"]
    client.post(f"/api/swaps/{swap_id}/submitted",
                json={"kind": "lock_qsc", "signature": "cd" * 8})
    # The maker ETH balance drops after the order was created.
    eth.lock_fee = 10 ** 17
    eth.eth_balances[core.maker_eth.address.lower()] = 10 ** 15
    res = client.post(f"/api/swaps/{swap_id}/accept")
    assert res.status_code == 400
    assert ("the maker ETH balance is too low for the network fee"
            in res.get_json()["error"])
    assert client.get(f"/api/swaps/{swap_id}").get_json()["status"] == "open"
    # The auto worker also refuses to lock the maker funds.
    core._worker_cycle()
    assert client.get(f"/api/swaps/{swap_id}").get_json()["status"] == "open"
    assert core._load(core.maker.store, swap_id) is None
    # After the maker has enough ETH, accept works.
    eth.eth_balances[core.maker_eth.address.lower()] = 10 ** 18
    res = client.post(f"/api/swaps/{swap_id}/accept")
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["status"] == "in_progress"


def test_unknown_eth_asset_is_rejected(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "10", "eth_asset": "DAI"})
    assert res.status_code == 400
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "1", "eth_asset": "ETH"})
    assert res.status_code == 400
    assert "ETH" in res.get_json()["error"]
    res = client.post("/api/settings", json={"usdt_sell_price": 0})
    assert res.status_code == 400


def test_pending_qsc_request_survives_restart(tmp_path):
    client, qsc, eth, clock, key, addr, maker = _login_client(tmp_path)
    _fund_pool(eth)
    view = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    swap_id = view["id"]
    core = client.application.extensions["qsc_swap"]
    # Simulate a restart: the pending request is on disk, not only in memory.
    core.pending_qsc.clear()
    res = client.post(f"/api/swaps/{swap_id}/submitted",
                      json={"kind": "lock_qsc", "signature": "cd" * 8})
    assert res.status_code == 200, res.get_json()
    assert not (tmp_path / "state" / "pending" /
                f"{swap_id}-lock_qsc.json").exists()


def test_worker_recovers_unconfirmed_taker_qsc_lock(tmp_path):
    client, qsc, eth, clock, key, addr, maker = _login_client(tmp_path)
    _fund_pool(eth)
    view = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    swap_id = view["id"]
    client.post(f"/api/swaps/{swap_id}/submitted",
                json={"kind": "lock_qsc", "signature": "cd" * 8})
    core = client.application.extensions["qsc_swap"]
    t = core._load(core.taker.store, swap_id)
    lock_id, rec_b64 = t.qsc_lock_tx, t.qsc_lock_record_b64
    t.qsc_lock_tx = None
    t.qsc_lock_record_b64 = None
    t.qsc_lock_unconfirmed = True
    core.taker.store.save(t)
    qsc.find_create_lock_tx = lambda sender, beneficiary, amount, secret_hash: (
        (lock_id, rec_b64)
        if bytes.fromhex(t.taker_qsc) == sender
        and bytes.fromhex(t.maker_qsc) == beneficiary
        and int(t.amount_qsc_shor) == amount
        and bytes.fromhex(t.hash_qsc_hex) == secret_hash else None)
    core._worker_cycle()
    t = core._load(core.taker.store, swap_id)
    assert t.qsc_lock_tx == lock_id
    assert t.qsc_lock_unconfirmed is False


def test_worker_retries_missing_qsc_gas_topup(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    view = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    swap_id = view["id"]
    req = view["tx_request"]
    tx = eth.lock_token(FakeEthKey(BROWSER), swap_id, view["maker_eth"],
                        req["token"], int(view["amount_eth_wei"]),
                        view["eth_timeout"])
    client.post(f"/api/swaps/{swap_id}/submitted",
                json={"kind": "lock_eth", "tx": tx})
    core = client.application.extensions["qsc_swap"]
    maker = core._accept_locked(core._load(core.taker.store, swap_id))
    maker.gas_topup_tx = None
    maker.gas_topup_skipped = False
    core.maker.store.save(maker)
    qsc.height_value = maker.qsc_unlock_height
    qsc.balance = lambda address: 0
    before = len(qsc.topups)
    core._worker_cycle()
    maker = core._load(core.maker.store, swap_id)
    assert maker.gas_topup_tx
    assert len(qsc.topups) == before + 1
    assert qsc.topups[-1] == (bytes.fromhex(maker.taker_qsc),
                              qsc.claim_fee)


def test_wallet_login_swap_qsc_to_eth(tmp_path):
    client, qsc, eth, clock, key, addr, maker = _login_client(tmp_path)
    _fund_pool(eth)
    res = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC",
        "taker_eth": BROWSER})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    swap_id = view["id"]
    assert view["taker_qsc"].lower() == key.address.hex()
    assert view["tx_request"]["kind"] == "lock_qsc"
    view = client.post(f"/api/swaps/{swap_id}/submitted",
                       json={"kind": "lock_qsc", "signature": "cd" * 8}).get_json()
    assert view["status"] == "open"
    assert view["actions"]["accept"]["available"] is True
    view = maker.post(f"/api/swaps/{swap_id}/accept").get_json()
    assert view["status"] == "in_progress"
    view = client.post(f"/api/swaps/{swap_id}/claim").get_json()
    assert view["tx_request"]["kind"] == "claim_eth"


def test_maker_role_requires_maker_login(tmp_path):
    client, qsc, eth, clock, key, addr, maker = _login_client(tmp_path)
    body = client.get("/api/status").get_json()
    assert body["is_maker"] is False
    # A taker does not see the maker wallet details.
    assert "maker" not in body["wallets"]
    assert "taker" in body["wallets"]
    assert client.post("/api/settings",
                       json={"min_qsc": 1000}).status_code == 403
    body = maker.get("/api/status").get_json()
    assert body["is_maker"] is True
    assert "maker" in body["wallets"]
    assert maker.post("/api/settings",
                      json={"min_qsc": 1000}).status_code == 200
    res = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER})
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    swap_id = view["id"]
    req = view["tx_request"]
    tx = eth.lock_token(FakeEthKey(BROWSER), swap_id, view["maker_eth"],
                        req["token"], int(view["amount_eth_wei"]),
                        view["eth_timeout"])
    assert client.post(f"/api/swaps/{swap_id}/submitted",
                       json={"kind": "lock_eth", "tx": tx}).status_code == 200
    assert client.post(f"/api/swaps/{swap_id}/accept").status_code == 403
    assert client.post(f"/api/swaps/{swap_id}/settle").status_code == 403
    res = maker.post(f"/api/swaps/{swap_id}/accept")
    assert res.status_code == 200, res.get_json()


def test_slow_claim_does_not_block_other_swaps(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    _fund_pool(eth)
    view = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000",
        "eth_asset": "USDC"}).get_json()
    sid = view["id"]
    client.post(f"/api/swaps/{sid}/accept")
    entered = threading.Event()
    gate = threading.Event()
    real_claim = eth.claim

    def slow_claim(*args, **kwargs):
        entered.set()
        gate.wait(10)
        return real_claim(*args, **kwargs)

    eth.claim = slow_claim
    result = {}

    def run_claim():
        c = client.application.test_client()
        result["res"] = c.post(f"/api/swaps/{sid}/claim")

    thread = threading.Thread(target=run_claim)
    thread.start()
    assert entered.wait(5)
    started = time.time()
    other = client.application.test_client()
    res = other.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105",
        "eth_asset": "USDC"})
    elapsed = time.time() - started
    gate.set()
    thread.join(10)
    assert res.status_code == 200, res.get_json()
    assert elapsed < 3.0
    assert result["res"].status_code == 200, result["res"].get_json()


def test_submitted_limits_parallel_receipt_waits(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    view = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    sid = view["id"]
    entered = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    waiting = []

    def slow_wait(txhash_hex, timeout=0, poll=0, confirmations=None):
        with lock:
            waiting.append(txhash_hex)
            if len(waiting) >= 2:
                entered.set()
        release.wait(10)
        raise TimeoutError("not mined")

    eth.wait_receipt = slow_wait
    statuses = []

    def post_tx(tx):
        c = client.application.test_client()
        r = c.post(f"/api/swaps/{sid}/submitted",
                   json={"kind": "lock_eth", "tx": tx})
        with lock:
            statuses.append(r.status_code)

    threads = [threading.Thread(target=post_tx, args=("0x" + c * 32,))
               for c in ("11", "22")]
    for t in threads:
        t.start()
    assert entered.wait(5)
    third = client.application.test_client().post(
        f"/api/swaps/{sid}/submitted",
        json={"kind": "lock_eth", "tx": "0x" + "11" * 32})
    assert third.status_code == 429
    assert "too many" in third.get_json()["error"]
    release.set()
    for t in threads:
        t.join(10)
    assert sorted(statuses) == [409, 409]


def test_submitted_eth_claim_tx_must_match(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    _fund_pool(eth)
    view = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    sid = view["id"]
    client.post(f"/api/swaps/{sid}/accept")
    res = client.post(f"/api/swaps/{sid}/claim")
    assert res.get_json()["tx_request"]["kind"] == "claim_eth"
    rec_path = tmp_path / "state" / "taker" / f"{sid}.json"
    secret = json.loads(rec_path.read_text())["secret_hex"]
    good = eth.claim(FakeEthKey(BROWSER), sid, secret)
    bad = "0x" + "cd" * 32
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "claim_eth", "tx": bad})
    assert res.status_code == 400
    assert "does not match this swap" in res.get_json()["error"]
    assert json.loads(rec_path.read_text())["status"] != "complete"
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "claim_eth", "tx": good})
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["status"] == "settling"


def test_submitted_qsc_rechecks_owner_after_wait(tmp_path):
    client, qsc, eth, clock, key, addr, maker = _login_client(tmp_path)
    _fund_pool(eth)
    view = client.post("/api/swaps", json={
        "direction": "qsc_to_eth", "amount": "1000", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    sid = view["id"]
    rec_path = tmp_path / "state" / "taker" / f"{sid}.json"
    real = qsc.submit_signed

    def submit_and_change_owner(tx_b64, sig, confirmations=None):
        out = real(tx_b64, sig, confirmations=confirmations)
        rec = json.loads(rec_path.read_text())
        rec["taker_qsc"] = "00" * 64
        rec_path.write_text(json.dumps(rec))
        return out

    qsc.submit_signed = submit_and_change_owner
    res = client.post(f"/api/swaps/{sid}/submitted",
                      json={"kind": "lock_qsc", "signature": "cd" * 8})
    assert res.status_code == 403
    assert json.loads(rec_path.read_text()).get("qsc_lock_tx") is None


def test_login_rate_limits_caps_and_session_expiry(tmp_path):
    from qsc.crypto.slhdsa import KeyPair
    from qsc.crypto.address import address_to_string
    client, qsc, eth, clock, key, addr, maker = _login_client(tmp_path)
    core = client.application.extensions["qsc_swap"]
    ip1 = {"X-Real-IP": "203.0.113.7"}
    body = {"address": addr, "pk": bytes(key.pk).hex()}
    for _ in range(60):
        res = client.post("/api/login/challenge", json=body, headers=ip1)
        assert res.status_code == 200, res.get_json()
    res = client.post("/api/login/challenge", json=body, headers=ip1)
    assert res.status_code == 429
    assert "too many" in res.get_json()["error"]
    # Another IP is not blocked.
    res = client.post("/api/login/challenge", json=body,
                      headers={"X-Real-IP": "203.0.113.8"})
    assert res.status_code == 200, res.get_json()
    # The challenge table has a hard cap.
    core.challenges.clear()
    core.MAX_CHALLENGES = 2
    key2 = KeyPair.generate("ml_dsa_44")
    body2 = {"address": address_to_string(key2.address),
             "pk": bytes(key2.pk).hex()}
    ip2 = {"X-Real-IP": "203.0.113.9"}
    for _ in range(2):
        assert client.post("/api/login/challenge", json=body2,
                           headers=ip2).status_code == 200
    res = client.post("/api/login/challenge", json=body2, headers=ip2)
    assert res.status_code == 429
    # Sessions expire after the idle time limit and the table has a cap.
    assert maker.get("/api/status").status_code == 200
    core.SESSION_TTL = -1
    assert maker.get("/api/status").status_code == 401
    core.SESSION_TTL = 12 * 3600
    core.MAX_SESSIONS = 2
    for _ in range(5):
        core.new_session({"qsc": "aa"})
    assert len(core.sessions) <= 2


def test_password_login_is_rate_limited(tmp_path, monkeypatch):
    import qsc_swap.webapp as webapp
    cfg = load_config("sepolia")
    clock = Clock(now=int(time.time()))
    app = create_app(
        cfg, tmp_path / "state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=FakeQsc(clock=clock), eth=FakeEth(clock), start_worker=False,
        password="correct horse battery")
    app.testing = True
    client = app.test_client()
    monkeypatch.setattr(webapp.time, "sleep", lambda _s: None)
    headers = {"X-Real-IP": "203.0.113.20"}
    for _ in range(10):
        res = client.post("/api/login", json={"password": "wrong"},
                          headers=headers)
        assert res.status_code == 401
    res = client.post("/api/login", json={"password": "correct horse battery"},
                      headers=headers)
    assert res.status_code == 429
    other = app.test_client().post(
        "/api/login", json={"password": "correct horse battery"},
        headers={"X-Real-IP": "203.0.113.21"})
    assert other.status_code == 200, other.get_json()


def test_password_session_is_read_only_and_cannot_spend_server_wallets(
        tmp_path):
    from qsc.crypto.slhdsa import KeyPair
    cfg = load_config("sepolia")
    clock = Clock(now=int(time.time()))
    qsc = FakeQsc(clock=clock)
    eth = FakeEth(clock)
    _fund_taker(eth, "0x" + "a" * 40)
    _fund_taker(eth, BROWSER)
    _fund_pool(eth)
    app = create_app(
        cfg, tmp_path / "state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=qsc, eth=eth, start_worker=False,
        password="correct horse battery staple")
    app.testing = True
    # A wallet taker creates a swap the admin may view but not touch.
    taker = app.test_client()
    _login_with(taker, KeyPair.generate("ml_dsa_44"))
    res = taker.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER})
    assert res.status_code == 200, res.get_json()
    swap_id = res.get_json()["id"]

    admin = app.test_client()
    res = admin.post("/api/login",
                     json={"password": "correct horse battery staple"})
    assert res.status_code == 200, res.get_json()
    # Legitimate admin viewing still works, for every swap.
    body = admin.get("/api/status").get_json()
    assert body["is_admin"] is True
    assert body["is_maker"] is False
    assert "maker" in body["wallets"]
    assert [v["id"] for v in admin.get("/api/swaps").get_json()] == [swap_id]
    view = admin.get(f"/api/swaps/{swap_id}").get_json()
    assert view["status"] == "open"
    assert view["mine"] is False

    # Creating a swap must not fall through to the server taker wallet,
    # in either direction, with or without a browser ETH address.
    for payload in (
            {"direction": "eth_to_qsc", "amount": "105",
             "eth_asset": "USDC"},
            {"direction": "qsc_to_eth", "amount": "1000",
             "eth_asset": "USDC"},
            {"direction": "eth_to_qsc", "amount": "105",
             "eth_asset": "USDC", "taker_eth": BROWSER}):
        res = admin.post("/api/swaps", json=payload)
        assert res.status_code == 403, res.get_json()
        assert "read-only" in res.get_json()["error"]
    # Nor may it drive an existing swap or reprice the maker.
    for action in ("accept", "claim", "refund", "settle", "cancel"):
        res = admin.post(f"/api/swaps/{swap_id}/{action}", json={})
        assert res.status_code == 403, (action, res.get_json())
    res = admin.post(f"/api/swaps/{swap_id}/submitted",
                     json={"kind": "lock_eth", "tx": "0x" + "0" * 64})
    assert res.status_code == 403
    assert admin.post("/api/settings",
                      json={"min_qsc": 1000}).status_code == 403
    assert admin.post("/api/dev/fund").status_code == 403

    # Nothing was created or changed, and the wallet taker still works.
    assert [v["id"] for v in admin.get("/api/swaps").get_json()] == [swap_id]
    assert admin.get(f"/api/swaps/{swap_id}").get_json()["status"] == "open"
    assert taker.post(f"/api/swaps/{swap_id}/cancel").status_code == 200


def test_weak_or_default_password_config_fails_closed(tmp_path):
    import pytest
    cfg = load_config("sepolia")
    clock = Clock(now=int(time.time()))
    for weak in ("admin", "password", "changeme", "short", "",
                 "change-me-to-a-long-password", "a" * 24,
                 "adminadminadminadmin", "1234567890123456"):
        with pytest.raises(ValueError, match="QSC_SWAP_PASSWORD"):
            create_app(
                cfg, tmp_path / "state",
                FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
                FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
                qsc=FakeQsc(clock=clock), eth=FakeEth(clock),
                start_worker=False, password=weak)


def test_unset_password_login_fails_closed(tmp_path):
    cfg = load_config("sepolia")
    clock = Clock(now=int(time.time()))
    app = create_app(
        cfg, tmp_path / "state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=FakeQsc(clock=clock), eth=FakeEth(clock), start_worker=False)
    app.testing = True
    client = app.test_client()
    for guess in ("admin", "correct horse battery staple", ""):
        res = client.post("/api/login", json={"password": guess})
        assert res.status_code == 401, res.get_json()
    assert client.get("/api/status").status_code == 401
    assert client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105",
        "eth_asset": "USDC"}).status_code == 401


# ---- C1 / H9 / H11 guards -------------------------------------------
# Browser-secret swaps trust an unverifiable hash link; on mainnet
# they need an explicit operator opt-in. Every response carries
# security headers, and mainnet refuses an insecure session cookie.

def _mainnet_client(tmp_path, monkeypatch, *, allow_env=None,
                    cookie_secure=True):
    if allow_env is None:
        monkeypatch.delenv("QSC_SWAP_ALLOW_TRUSTED_HASH_LINK",
                           raising=False)
    else:
        monkeypatch.setenv("QSC_SWAP_ALLOW_TRUSTED_HASH_LINK", allow_env)
    cfg = load_config("mainnet")
    # M16: shipped mainnet placeholders (example.com node, public
    # RPC) refuse startup; point the profile at operator endpoints.
    cfg.qsc_node = "qsc-node.qsc-foundation.org:19009"
    cfg.eth_rpc = "https://eth-rpc.qsc-foundation.org"
    clock = Clock(now=int(time.time()))
    qsc = FakeQsc(clock=clock)
    eth = FakeEth(clock)
    for tok in cfg.eth_tokens.values():
        for owner in ("0x" + "a" * 40, BROWSER):
            eth.token_balances[(tok.address.lower(), owner.lower())] = \
                int(1000000 * 10 ** tok.decimals)
        eth.token_balances[tok.address.lower()] = \
            int(1000000 * 10 ** tok.decimals)
    app = create_app(
        cfg, tmp_path / "state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=qsc, eth=eth, start_worker=False, require_login=False,
        cookie_secure=cookie_secure)
    app.testing = True
    return app.test_client(), qsc, eth, app


def _browser_hash_body(direction="eth_to_qsc"):
    from qsc_swap.crypto import eth_hashlock, sha256_bytes
    secret = bytes.fromhex("66" * 32)
    body = {"direction": direction, "eth_asset": "USDC",
            "taker_eth": BROWSER,
            "hash_eth": eth_hashlock(secret).hex(),
            "hash_qsc": sha256_bytes(secret).hex()}
    body["amount"] = "105" if direction == "eth_to_qsc" else "1000"
    return body


def _with_quote(client, body):
    # Mainnet requires a live quote_id (M6), as the browser sends.
    body = dict(body)
    body["quote_id"] = client.get("/api/status").get_json()["quote"]["id"]
    return body


def test_mainnet_browser_secret_swap_refused_without_opt_in(
        tmp_path, monkeypatch):
    # Only the exact value "1" opts in; anything else stays closed.
    from qsc_swap.webapp import _trusted_hash_link_opt_in
    for value in ("", "0", "true", "yes", " 1"):
        monkeypatch.setenv("QSC_SWAP_ALLOW_TRUSTED_HASH_LINK", value)
        assert _trusted_hash_link_opt_in() is False
    client, qsc, eth, _app = _mainnet_client(tmp_path, monkeypatch)
    status = client.get("/api/status").get_json()
    assert status["network"] == "mainnet"
    assert status["browser_secret_swaps_enabled"] is False
    for direction in ("eth_to_qsc", "qsc_to_eth"):
        res = client.post("/api/swaps", json=_browser_hash_body(direction))
        assert res.status_code == 403, res.get_json()
        assert "disabled on mainnet" in res.get_json()["error"]
        assert "QSC_SWAP_ALLOW_TRUSTED_HASH_LINK=1" in \
            res.get_json()["error"]
    # Nothing was created, so no taker leg can be stranded either.
    assert client.get("/api/swaps").get_json() == []
    # Server-generated secrets are genuinely linked, not trusted:
    # that flow still works on mainnet without the opt-in.
    res = client.post("/api/swaps", json=_with_quote(client, {
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC"}))
    assert res.status_code == 200, res.get_json()
    swap_id = res.get_json()["id"]
    res = client.post(f"/api/swaps/{swap_id}/accept")
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["status"] == "in_progress"


def test_mainnet_browser_secret_swap_allowed_with_env_opt_in(
        tmp_path, monkeypatch, caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="qsc_swap.webapp"):
        client, qsc, eth, _app = _mainnet_client(
            tmp_path, monkeypatch, allow_env="1")
    # Enabling it on mainnet must be loud at startup.
    assert "WARNING" in caplog.text
    assert "QSC_SWAP_ALLOW_TRUSTED_HASH_LINK=1 on mainnet" in caplog.text
    assert client.get("/api/status").get_json()[
        "browser_secret_swaps_enabled"] is True
    body = _browser_hash_body()
    res = client.post("/api/swaps", json=_with_quote(client, body))
    assert res.status_code == 200, res.get_json()
    view = res.get_json()
    tx = eth.lock_token(FakeEthKey(BROWSER), body["hash_eth"],
                        view["maker_eth"], view["tx_request"]["token"],
                        int(view["amount_eth_wei"]), view["eth_timeout"])
    res = client.post(f"/api/swaps/{body['hash_eth']}/submitted",
                      json={"kind": "lock_eth", "tx": tx})
    assert res.status_code == 200, res.get_json()
    res = client.post(f"/api/swaps/{body['hash_eth']}/accept")
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["status"] == "in_progress"


def test_mainnet_accept_refuses_browser_order_after_restart_without_opt_in(
        tmp_path, monkeypatch):
    # Order created while the opt-in was set, taker leg locked; then
    # the app restarts without it. The maker must not accept, by hand
    # or via the auto-accept worker.
    client, qsc, eth, _app = _mainnet_client(
        tmp_path, monkeypatch, allow_env="1")
    body = _browser_hash_body()
    view = client.post(
        "/api/swaps", json=_with_quote(client, body)).get_json()
    tx = eth.lock_token(FakeEthKey(BROWSER), body["hash_eth"],
                        view["maker_eth"], view["tx_request"]["token"],
                        int(view["amount_eth_wei"]), view["eth_timeout"])
    assert client.post(f"/api/swaps/{body['hash_eth']}/submitted",
                       json={"kind": "lock_eth", "tx": tx}
                       ).status_code == 200
    client2, _qsc, _eth, app2 = _mainnet_client(tmp_path, monkeypatch)
    # Same state dir, but the fakes were rebuilt; reuse the chains
    # that hold the taker lock by pointing the new core at them is
    # unnecessary: the guard fires before any chain call.
    res = client2.post(f"/api/swaps/{body['hash_eth']}/accept")
    assert res.status_code == 403, res.get_json()
    assert "disabled on mainnet" in res.get_json()["error"]
    core2 = app2.extensions["qsc_swap"]
    core2._worker_cycle()
    assert core2._load(core2.maker.store, body["hash_eth"]) is None
    assert qsc.locks == {}


def test_mainnet_guard_holds_at_any_height(tmp_path, monkeypatch):
    # No SHA-256 timelock activation: far past the old proposed
    # height the link is still unverifiable and the guard still
    # refuses browser-secret swaps without the explicit opt-in.
    client, qsc, eth, _app = _mainnet_client(tmp_path, monkeypatch)
    qsc.height_value = 10 ** 9
    status = client.get("/api/status").get_json()
    assert status["browser_secret_swaps_enabled"] is False
    assert status["qsc"]["hash_rule"] == "keccak512"
    assert status["qsc"]["hash_link_verifiable"] is False
    assert "sha256_timelock_height" not in status["qsc"]
    res = client.post("/api/swaps", json=_browser_hash_body())
    assert res.status_code == 403, res.get_json()


def test_sepolia_and_devnet_browser_secret_swaps_unaffected(tmp_path):
    client, qsc, eth, clock = _client(tmp_path)
    assert client.get("/api/status").get_json()[
        "browser_secret_swaps_enabled"] is True
    res = client.post("/api/swaps", json=_browser_hash_body())
    assert res.status_code == 200, res.get_json()

    cfg = load_config("devnet")
    clock = Clock(now=int(time.time()))
    app = create_app(
        cfg, tmp_path / "devnet-state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=FakeQsc(clock=clock), eth=FakeEth(clock),
        start_worker=False, require_login=False, cookie_secure=False)
    app.testing = True
    res = app.test_client().get("/api/status")
    assert res.status_code == 200
    assert res.get_json()["browser_secret_swaps_enabled"] is True
    # The devnet browser RPC origin is allowed by the CSP.
    assert "connect-src 'self' http://127.0.0.1:8546" in \
        res.headers["Content-Security-Policy"]


def test_mainnet_requires_secure_cookie(tmp_path, monkeypatch):
    import pytest
    with pytest.raises(ValueError, match="QSC_SWAP_COOKIE_SECURE"):
        _mainnet_client(tmp_path, monkeypatch, cookie_secure=False)
    # A renamed profile on Ethereum mainnet (chain id 1) is still
    # production: neither guard can be dropped by renaming.
    cfg = load_config("sepolia")
    cfg.name = "custom"
    cfg.eth_chain_id = 1
    cfg.qsc_node = "qsc-node.qsc-foundation.org:19009"
    cfg.eth_rpc = "https://eth-rpc.qsc-foundation.org"
    clock = Clock(now=int(time.time()))
    with pytest.raises(ValueError, match="QSC_SWAP_COOKIE_SECURE"):
        create_app(
            cfg, tmp_path / "state2",
            FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
            FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
            qsc=FakeQsc(clock=clock), eth=FakeEth(clock),
            start_worker=False, require_login=False)
    monkeypatch.delenv("QSC_SWAP_ALLOW_TRUSTED_HASH_LINK", raising=False)
    app = create_app(
        cfg, tmp_path / "state3",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=FakeQsc(clock=clock), eth=FakeEth(clock),
        start_worker=False, require_login=False, cookie_secure=True)
    app.testing = True
    assert app.test_client().get("/api/status").get_json()[
        "browser_secret_swaps_enabled"] is False


def _assert_security_headers(res):
    csp = res.headers["Content-Security-Policy"]
    assert "default-src 'none'" in csp
    assert "script-src 'self'" in csp
    assert "style-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "object-src 'none'" in csp
    assert "base-uri 'none'" in csp
    assert "'unsafe-inline'" not in csp
    assert "'unsafe-eval'" not in csp
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    assert res.headers["X-Frame-Options"] == "DENY"
    assert res.headers["Referrer-Policy"] == "no-referrer"
    assert "camera=()" in res.headers["Permissions-Policy"]
    assert "microphone=()" in res.headers["Permissions-Policy"]
    assert "geolocation=()" in res.headers["Permissions-Policy"]
    return csp


def test_security_headers_on_all_responses(tmp_path):
    client, *_ = _client(tmp_path)  # sepolia over plain http
    for res in (client.get("/"), client.get("/styles.css"),
                client.get("/app.js"), client.get("/api/status"),
                client.get("/no-such-page"),
                client.post("/api/login", json={"password": "x"})):
        csp = _assert_security_headers(res)
        # Plain-http development: no HSTS, no upgrade directive.
        assert "Strict-Transport-Security" not in res.headers
        assert "upgrade-insecure-requests" not in csp
    # The browser app wallet's direct JSON-RPC origin is the one
    # connect-src allowance beyond 'self'.
    csp = client.get("/").headers["Content-Security-Policy"]
    assert "connect-src 'self' " \
        "https://ethereum-sepolia-rpc.publicnode.com" in csp
    assert client.get("/api/status").headers["Cache-Control"] == "no-store"


def test_security_headers_hsts_in_https_mode(tmp_path, monkeypatch):
    client, *_ = _mainnet_client(tmp_path, monkeypatch)  # cookie_secure
    res = client.get("/")
    csp = _assert_security_headers(res)
    assert res.headers["Strict-Transport-Security"] == \
        "max-age=31536000; includeSubDomains"
    assert "upgrade-insecure-requests" in csp
    assert "connect-src 'self' https://eth-rpc.qsc-foundation.org" in csp
    # Behind the TLS proxy the forwarded proto also turns HSTS on.
    dev, *_ = _client(tmp_path / "dev")
    res = dev.get("/", headers={"X-Forwarded-Proto": "https"})
    assert "Strict-Transport-Security" in res.headers


def test_csp_rpc_origin_strips_path_and_rejects_junk():
    from qsc_swap.webapp import _content_security_policy
    cfg = load_config("sepolia")
    cfg.eth_rpc = "https://rpc.example.com:8443/v2/dummy-key?x=1"
    csp = _content_security_policy(cfg, https_mode=True)
    assert "connect-src 'self' https://rpc.example.com:8443;" in csp
    assert "dummy-key" not in csp
    for junk in ("javascript:alert(1)", "https://exa mple.com",
                 "https://example.com\r\nX-Injected: 1", "", None):
        cfg.eth_rpc = junk
        csp = _content_security_policy(cfg, https_mode=False)
        assert "connect-src 'self';" in csp, junk
        assert "X-Injected" not in csp


def test_deploy_templates_require_tls():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    nginx = (root / "deploy" / "nginx-qsc-swap.conf").read_text()
    assert "return 301 https://$host$request_uri;" in nginx
    assert "listen 443 ssl" in nginx
    assert "ssl_certificate" in nginx
    assert "Strict-Transport-Security" in nginx
    assert "proxy_set_header X-Real-IP $remote_addr;" in nginx
    env = (root / "deploy" / "web.env.example").read_text()
    assert "\nQSC_SWAP_COOKIE_SECURE=1\n" in env
    # The trusted-hash-link opt-in ships commented out (off).
    assert "\n# QSC_SWAP_ALLOW_TRUSTED_HASH_LINK=1\n" in env
    assert "\nQSC_SWAP_ALLOW_TRUSTED_HASH_LINK" not in env


# ---- H8 / M10 / M11 ---------------------------------------------------

def _password_app(tmp_path, password="correct horse battery staple"):
    cfg = load_config("sepolia")
    clock = Clock(now=int(time.time()))
    qsc = FakeQsc(clock=clock)
    eth = FakeEth(clock)
    _fund_taker(eth, "0x" + "a" * 40)
    _fund_taker(eth, BROWSER)
    app = create_app(
        cfg, tmp_path / "state",
        FakeQscKey(1), FakeEthKey("0x" + "a" * 40),
        FakeQscKey(2), FakeEthKey("0x" + "b" * 40),
        qsc=qsc, eth=eth, start_worker=False, password=password)
    app.testing = True
    return app


def _session_cookie_value(client):
    cookie = client.get_cookie("session")
    assert cookie is not None and cookie.value
    return cookie.value


def _replay_cookie(app, value):
    client = app.test_client()
    client.set_cookie("session", value)
    return client


def test_login_challenge_binds_domain_origin_and_expiry(tmp_path):
    from qsc.crypto.slhdsa import KeyPair
    from qsc.crypto.address import address_to_string
    client, *_ = _login_client(tmp_path)
    key = KeyPair.generate("ml_dsa_44")
    body = {"address": address_to_string(key.address),
            "pk": bytes(key.pk).hex()}
    res = client.post("/api/login/challenge", json=body,
                      headers={"Origin": "https://swap.example.com",
                               "Host": "swap.example.com"})
    assert res.status_code == 200, res.get_json()
    msg = res.get_json()["message"]
    lines = msg.splitlines()
    assert lines[0] == "QSwap login"
    assert "Domain: swap.example.com" in lines
    assert "Origin: https://swap.example.com" in lines
    assert f"Address: {body['address']}" in lines
    issued = int([ln for ln in lines
                  if ln.startswith("Issued: ")][0].split()[1])
    expires = int([ln for ln in lines
                   if ln.startswith("Expires: ")][0].split()[1])
    assert 0 < expires - issued <= 300
    assert abs(issued - int(time.time())) < 60
    assert res.get_json()["expires_at"] == expires
    # A forged Origin for another host is not copied into the signed
    # message; the origin falls back to this request's own host.
    res = client.post("/api/login/challenge", json=body,
                      headers={"Origin": "https://evil.example.com",
                               "Host": "swap.example.com",
                               "X-Forwarded-Proto": "https"})
    msg = res.get_json()["message"]
    assert "Origin: https://swap.example.com" in msg
    assert "evil.example.com" not in msg


def test_tx_request_carries_terms_and_status_maker_htlc(tmp_path):
    client, *_ = _login_client(tmp_path)
    status = client.get("/api/status").get_json()
    assert status["maker"]["eth"].lower() == "0x" + "b" * 40
    assert status["maker"]["qsc_hex"]
    for asset in status["eth_assets"]:
        assert asset["htlc"].lower() == \
            load_config("sepolia").eth_htlc.lower()
    view = client.post("/api/swaps", json={
        "direction": "eth_to_qsc", "amount": "105", "eth_asset": "USDC",
        "taker_eth": BROWSER}).get_json()
    assert view["hash_eth"] and view["hash_qsc"]
    terms = view["tx_request"]["terms"]
    for key in ("direction", "amount_eth_wei", "amount_qsc_shor",
                "eth_token", "taker_eth", "maker_eth", "taker_qsc",
                "maker_qsc", "hash_eth", "hash_qsc", "eth_timeout",
                "qsc_unlock_height", "qsc_refund_height"):
        assert str(terms[key]) == str(view[key]), key


def test_swap_creation_rate_limited_per_user_and_ip(tmp_path):
    client, *_ = _login_client(tmp_path)
    body = {"direction": "eth_to_qsc", "amount": "105",
            "eth_asset": "USDC", "taker_eth": BROWSER}
    for _ in range(20):
        res = client.post("/api/swaps", json=body)
        assert res.status_code == 200, res.get_json()
    # The 21st creation in the window is refused, even from a new IP:
    # the cap follows the wallet identity, not just the address.
    res = client.post("/api/swaps", json=body,
                      headers={"X-Real-IP": "203.0.113.99"})
    assert res.status_code == 429
    # Legit polling is not throttled by the write cap.
    for _ in range(30):
        assert client.get("/api/status").status_code == 200
        assert client.get("/api/swaps").status_code == 200


def test_swap_action_rate_limited(tmp_path):
    client, *_ = _client(tmp_path)
    for _ in range(60):
        res = client.post("/api/swaps/" + "ab" * 32 + "/cancel")
        assert res.status_code in (400, 404)
    res = client.post("/api/swaps/" + "ab" * 32 + "/cancel")
    assert res.status_code == 429


def test_rate_limit_purge_uses_each_buckets_own_window(
        tmp_path, monkeypatch):
    # Regression: a 600 s-window call used to purge the 900 s
    # password bucket, resetting password throttling early.
    import qsc_swap.webapp as webapp
    app = _password_app(tmp_path)
    client = app.test_client()
    monkeypatch.setattr(webapp.time, "sleep", lambda _s: None)
    real_time = time.time
    now = [real_time()]
    monkeypatch.setattr(webapp.time, "time", lambda: now[0])
    headers = {"X-Real-IP": "203.0.113.30"}
    for _ in range(10):
        res = client.post("/api/login", json={"password": "wrong"},
                          headers=headers)
        assert res.status_code == 401
    assert client.post("/api/login",
                       json={"password": "correct horse battery staple"},
                       headers=headers).status_code == 429
    # 700 s later a challenge call (600 s window) must not reset the
    # password bucket (900 s window).
    now[0] += 700
    from qsc.crypto.slhdsa import KeyPair
    from qsc.crypto.address import address_to_string
    key = KeyPair.generate("ml_dsa_44")
    res = client.post("/api/login/challenge", headers=headers, json={
        "address": address_to_string(key.address),
        "pk": bytes(key.pk).hex()})
    assert res.status_code == 200, res.get_json()
    assert client.post("/api/login",
                       json={"password": "correct horse battery staple"},
                       headers=headers).status_code == 429
    # After the full 900 s window the bucket really does expire.
    now[0] += 201
    assert client.post("/api/login",
                       json={"password": "correct horse battery staple"},
                       headers=headers).status_code == 200


def test_wallet_session_absolute_expiry(tmp_path):
    client, *_ = _login_client(tmp_path)
    core = client.application.extensions["qsc_swap"]
    sid = core.new_session({"qsc": "aa"})
    assert core.get_session(sid) is not None
    # Activity slides the idle window but never the absolute cap.
    rec = core.sessions[sid]
    rec["born"] = time.time() - core.SESSION_ABSOLUTE_TTL - 1
    rec["at"] = time.time()
    assert core.get_session(sid) is None
    assert sid not in core.sessions


def test_password_logout_revokes_cookie(tmp_path):
    app = _password_app(tmp_path)
    client = app.test_client()
    res = client.post("/api/login",
                      json={"password": "correct horse battery staple"})
    assert res.status_code == 200
    cookie = _session_cookie_value(client)
    assert client.get("/api/status").status_code == 200
    assert client.post("/api/logout").status_code == 200
    # Replaying the exact pre-logout cookie does not log back in.
    replay = _replay_cookie(app, cookie)
    assert replay.get("/api/status").status_code == 401


def test_password_change_and_removal_revoke_admin_cookies(tmp_path):
    app = _password_app(tmp_path)
    client = app.test_client()
    assert client.post(
        "/api/login",
        json={"password": "correct horse battery staple"}
    ).status_code == 200
    cookie = _session_cookie_value(client)
    # Restart with the same password: the persisted revocation store
    # keeps the session (absolute expiry still applies).
    same = _password_app(tmp_path)
    assert _replay_cookie(same, cookie).get(
        "/api/status").status_code == 200
    # Restart with a changed password: every old admin cookie dies,
    # even though the Flask signing secret is unchanged.
    changed = _password_app(tmp_path, password="a different strong password!")
    assert _replay_cookie(changed, cookie).get(
        "/api/status").status_code == 401
    # Removing the password also revokes.
    app2 = _password_app(tmp_path)
    client2 = app2.test_client()
    assert client2.post(
        "/api/login",
        json={"password": "correct horse battery staple"}
    ).status_code == 200
    cookie2 = _session_cookie_value(client2)
    removed = _password_app(tmp_path, password=None)
    assert _replay_cookie(removed, cookie2).get(
        "/api/status").status_code == 401


def test_password_session_absolute_expiry(tmp_path):
    app = _password_app(tmp_path)
    client = app.test_client()
    assert client.post(
        "/api/login",
        json={"password": "correct horse battery staple"}
    ).status_code == 200
    assert client.get("/api/status").status_code == 200
    core = app.extensions["qsc_swap"]
    # Backdate the birth time past the absolute cap while keeping the
    # session recently active: it must still expire.
    for rec in core._admin_sessions.values():
        rec["born"] = time.time() - core.SESSION_ABSOLUTE_TTL - 1
        rec["at"] = time.time()
    assert client.get("/api/status").status_code == 401
