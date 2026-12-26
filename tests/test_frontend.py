"""Run the Node front-end tests as part of the pytest suite."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
FIRST_PARTY_JS = ("app.js", "i18n.js", "qsc_keys.js", "qsc_wallet.js")


def test_frontend_js_logic():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    res = subprocess.run(
        [node, "--test", str(ROOT / "tests" / "test_frontend.mjs")],
        capture_output=True, text=True, cwd=ROOT, timeout=60)
    assert res.returncode == 0, res.stdout + res.stderr


def _csp_directives(cfg, https_mode=False):
    from qsc_swap.webapp import _content_security_policy
    csp = _content_security_policy(cfg, https_mode=https_mode)
    out = {}
    for part in csp.split(";"):
        tokens = part.strip().split()
        if tokens:
            out[tokens[0]] = tokens[1:]
    return out


def test_csp_covers_first_party_frontend_usage():
    """CSP must allow exactly what web/ uses, and nothing unsafe (H9).

    First-party audit (web/index.html + web/*.js; vendor bundles are
    same-origin files under web/vendor/ and are not in every
    checkout): no inline script/style, no inline event handlers, no
    eval/Function, dynamically loaded script is same-origin
    (/vendor/coinbase_wallet.js), fetches are same-origin /api plus
    the ETH RPC origin, the only iframe is cbwallet://, and the only
    external https origins are top-level navigations (Coinbase /
    MetaMask app links), which CSP does not govern.
    """
    from qsc_swap.config import load_config

    index = (WEB / "index.html").read_text()
    js = {name: (WEB / name).read_text() for name in FIRST_PARTY_JS}
    all_js = "\n".join(js.values())

    # No inline script/style or inline handlers in the page, so the
    # CSP needs no 'unsafe-inline'.
    for tag in re.findall(r"<script\b[^>]*>", index):
        assert "src=" in tag, tag
    assert "<style" not in index
    assert not re.search(r"\son\w+\s*=", index)
    assert "style=" not in index
    # Scripts/styles referenced by the page are same-origin paths.
    for src in re.findall(r'<(?:script|link)\b[^>]*(?:src|href)="([^"]+)"',
                          index):
        assert src.startswith("/"), src
    # No eval-like constructs or inline style attributes built in JS
    # (CSSOM assignments such as frame.style.display are not governed
    # by style-src and are fine).
    assert not re.search(r"\beval\s*\(", all_js)
    assert "new Function" not in all_js
    assert not re.search(r"""["'`]\s*style\s*=""", all_js)
    assert not re.search(r"""innerHTML[^;]*\son\w+\s*=""", all_js)
    # Dynamically loaded scripts are same-origin.
    for src in re.findall(r"""\.src\s*=\s*"([^"]+)\"""", all_js):
        assert src.startswith("/") or src == "cbwallet://", src
    # External https origins in JS: navigation-only app links.
    origins = set(re.findall(r"https://([a-z0-9.-]+)", all_js))
    assert origins <= {"go.cb-w.com", "metamask.app.link"}, origins
    assert 'frame.src = "cbwallet://"' in all_js

    for profile, rpc_origin in (
            ("sepolia", "https://ethereum-sepolia-rpc.publicnode.com"),
            ("mainnet", "https://ethereum-rpc.publicnode.com")):
        cfg = load_config(profile)
        d = _csp_directives(cfg)
        assert d["default-src"] == ["'none'"]
        # 'wasm-unsafe-eval' is for vendored PQ bundles; plain
        # 'unsafe-eval'/'unsafe-inline' must not appear anywhere.
        assert d["script-src"] == ["'self'", "'wasm-unsafe-eval'"]
        assert d["style-src"] == ["'self'"]
        assert "'unsafe-inline'" not in str(d)
        assert "'unsafe-eval'" not in d["script-src"]
        # connect-src: same-origin API + exactly the RPC origin.
        assert d["connect-src"] == ["'self'", rpc_origin]
        assert d["frame-src"] == ["cbwallet:"]
        assert d["object-src"] == ["'none'"]
        assert d["base-uri"] == ["'none'"]
        assert d["form-action"] == ["'none'"]
        assert d["frame-ancestors"] == ["'none'"]
        assert d["media-src"] == ["'none'"]
    # upgrade-insecure-requests only in HTTPS mode.
    cfg = load_config("mainnet")
    assert "upgrade-insecure-requests" not in _csp_directives(cfg)
    assert "upgrade-insecure-requests" in _csp_directives(
        cfg, https_mode=True)
