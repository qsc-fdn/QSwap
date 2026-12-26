"""Web app for the QSC <-> ETH atomic swap.

Serves a JSON API and a single-page UI. The app holds two local wallets
(taker and maker) and drives the existing SwapEngine state machine.
Login is always on. QSC_SWAP_PASSWORD optionally enables a read-only
password admin login; it must be a strong password (see
_validate_admin_password) or the app refuses to start.

Production (mainnet) guards, all fail-closed:

* Browser-secret swaps rely on a trusted hash link the maker cannot
  verify (review C1): post-fork QSC locks use Keccak-512 and Ethereum
  uses SHA-256 at every height (no node consensus change), so they
  are refused on mainnet unless the operator explicitly sets
  QSC_SWAP_ALLOW_TRUSTED_HASH_LINK=1.
* The app refuses to start on mainnet without a Secure session cookie
  (QSC_SWAP_COOKIE_SECURE=1, i.e. behind HTTPS; review H11).
* Every response carries a strict Content-Security-Policy and the
  usual security headers (review H9); see _content_security_policy.
* Mainnet refuses placeholder endpoints (example.com QSC node, known
  public ETH RPCs) at startup (review M16); see
  _mainnet_placeholder_problems.
* The maker desk can be pinned to a separate admin origin with
  QSC_SWAP_ADMIN_ORIGIN so the maker key is never unlocked on the
  public taker origin (review M15); without it, startup and maker
  login warn loudly. See docs/MAKER_DESK.md.
* Vendored JS can be pinned by web/vendor-manifest.json (SHA-384);
  QSC_SWAP_REQUIRE_VENDOR_MANIFEST=1 makes a missing/mismatched
  manifest refuse startup (review H9). See docs/VENDOR.md.
"""
from __future__ import annotations

import argparse
import base64
from collections import deque
from contextlib import nullcontext
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse

import requests
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from pathlib import Path

from eth_account import Account
from eth_utils import to_checksum_address
from flask import Flask, jsonify, request, send_from_directory, session
from qsc.crypto.address import (address_from_pk, address_from_string,
                                address_to_string)
from qsc.crypto.slhdsa import (scheme_from_public_key,
                               verify as qsc_verify)

from .config import NATIVE_TOKEN, load_config
from .crypto import (
    SHOR_PER_QSC, WEI_PER_ETH, cfg_qsc_hash_rule, qsc_to_shor)
from .eth_side import build_eth_htlc
from .qsc_side import (QscChain, build_qsc_chain, generate_qsc_key,
                       load_qsc_key, save_qsc_key)
from .state import SwapStore
from .swap import SwapEngine, SwapError

log = logging.getLogger(__name__)
WEB_DIR = Path(__file__).resolve().parents[2] / "web"
ONE_SHOR = Decimal("0.000000001")
ONE_WEI = Decimal("0.000000000000000001")
# The minimum swap size in QSC. The maker cannot set a lower value.
MIN_QSC = Decimal("1000")
HEX = set("0123456789abcdefABCDEF")
# A password login is a read-only admin viewer. It is never a taker or the
# maker, so it must not be able to spend the server wallets; the routes
# enforce that, and a weak or default password refuses to start at all
# rather than guarding even the read-only view with a guessable secret.
MIN_ADMIN_PASSWORD_LENGTH = 16
_WEAK_ADMIN_PASSWORDS = {
    "admin", "administrator", "password", "passw0rd", "changeme",
    "change-me", "change-me-to-a-long-password", "letmein", "default",
    "secret", "qswap", "qsc-swap", "qsc_swap", "qscswap",
}


def _validate_admin_password(password):
    """Return the configured admin password, or None when unset.

    Unset disables password login (wallet login still works). A set but
    weak or default password fails closed: create_app raises instead of
    running with a guessable admin credential.
    """
    if password is None:
        return None
    if (not isinstance(password, str)
            or len(password) < MIN_ADMIN_PASSWORD_LENGTH
            or password.strip().lower() in _WEAK_ADMIN_PASSWORDS
            or len(set(password)) < 6
            or password.isdigit()):
        raise ValueError(
            "QSC_SWAP_PASSWORD must be a strong password of at least "
            f"{MIN_ADMIN_PASSWORD_LENGTH} characters, or be left unset "
            "to disable password login")
    return password


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


ALLOW_TRUSTED_HASH_LINK_ENV = "QSC_SWAP_ALLOW_TRUSTED_HASH_LINK"


def _is_production_profile(cfg) -> bool:
    """True for the mainnet profile (real funds), False for test nets.

    The profile is known from the loaded NetworkConfig: its name
    (``mainnet`` in config/networks.json, selected with
    QSC_SWAP_NETWORK / --network) and its Ethereum chain id. Chain id
    1 counts as production even under a renamed profile, so copying
    the mainnet profile cannot quietly drop the guards below. The
    sepolia and devnet profiles (chain id 11155111) are unaffected.
    """
    name = str(getattr(cfg, "name", "") or "").strip().lower()
    try:
        chain_id = int(getattr(cfg, "eth_chain_id", 0) or 0)
    except (TypeError, ValueError):
        chain_id = 0
    return name == "mainnet" or chain_id == 1


def _trusted_hash_link_opt_in() -> bool:
    """Explicit operator opt-in to trusted hash links; only ``1`` counts."""
    return os.environ.get(ALLOW_TRUSTED_HASH_LINK_ENV) == "1"


ADMIN_ORIGIN_ENV = "QSC_SWAP_ADMIN_ORIGIN"
REQUIRE_ADMIN_ORIGIN_ENV = "QSC_SWAP_REQUIRE_ADMIN_ORIGIN"
ALLOW_PUBLIC_RPC_ENV = "QSC_SWAP_ALLOW_PUBLIC_RPC"
REQUIRE_VENDOR_MANIFEST_ENV = "QSC_SWAP_REQUIRE_VENDOR_MANIFEST"
VENDOR_MANIFEST_NAME = "vendor-manifest.json"


def _is_loopback_host(host: str) -> bool:
    host = str(host or "").strip().lower().strip("[]")
    return (host in ("localhost", "::1") or host.startswith("127."))


def _normalize_admin_origin(value):
    """Validate/normalize a maker-desk admin origin (M15).

    Returns ``scheme://host[:port]`` or None when unset. Anything
    else (path, query, userinfo, plain HTTP off loopback) raises
    ValueError: a mis-typed admin origin must fail closed at
    startup, not silently leave the desk on the public origin.
    """
    if value is None or not str(value).strip():
        return None
    text = str(value).strip().rstrip("/")
    parts = urllib.parse.urlsplit(text)
    try:
        _port = parts.port
    except ValueError:
        raise ValueError(f"{ADMIN_ORIGIN_ENV} has an invalid port")
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username or parts.password
            or parts.path.strip("/") or parts.query or parts.fragment):
        raise ValueError(
            f"{ADMIN_ORIGIN_ENV} must be a bare origin like "
            "https://admin.swap.example.com or http://127.0.0.1:8091")
    if parts.scheme == "http" and not _is_loopback_host(parts.hostname):
        raise ValueError(
            f"{ADMIN_ORIGIN_ENV} must use https (http is loopback-only): "
            "the maker key must not be unlocked over plain HTTP")
    return f"{parts.scheme}://{parts.netloc.lower()}"


def _request_on_admin_origin(admin_origin, host, *, forwarded_proto="",
                             is_secure=False, cookie_secure=False) -> bool:
    """True when this request arrived on the admin origin (M15).

    Host must match exactly (including port). For an https admin
    origin the request must also be HTTPS: directly, via the TLS
    proxy's X-Forwarded-Proto, or declared by the Secure-cookie
    deployment flag (same signal HSTS uses).
    """
    if not admin_origin:
        return False
    parts = urllib.parse.urlsplit(admin_origin)
    if str(host or "").strip().lower() != parts.netloc.lower():
        return False
    if parts.scheme == "https":
        proto = str(forwarded_proto or "").split(",")[0].strip().lower()
        return bool(is_secure or cookie_secure or proto == "https")
    return True


# Known keyless public Ethereum RPC hosts. On mainnet these are a
# placeholder, not an operator endpoint: a single public RPC can lie
# about locks, censor claims and see revealed secrets (H5/M16).
_PUBLIC_ETH_RPC_HOSTS = {
    "ethereum-rpc.publicnode.com", "ethereum.publicnode.com",
    "eth.llamarpc.com", "rpc.ankr.com", "cloudflare-eth.com",
    "eth-mainnet.public.blastapi.io", "mainnet.gateway.tenderly.co",
    "rpc.mevblocker.io", "eth.drpc.org", "1rpc.io",
}


def _placeholder_host(host: str) -> bool:
    host = str(host or "").strip().lower().strip("[]")
    return (not host or host in ("example.com", "example.org",
                                 "example.net", "placeholder")
            or host.endswith((".example.com", ".example.org",
                              ".example.net", ".invalid", ".example"))
            or "placeholder" in host or "changeme" in host
            or "your-" in host)


def _mainnet_placeholder_problems(cfg) -> list:
    """Placeholder endpoints that must refuse mainnet startup (M16).

    Empty list off mainnet, so sepolia/devnet keep their shipped
    placeholder QSC node and public RPC. On mainnet (by profile name
    or chain id 1): an example.com/placeholder QSC node always
    refuses; a known public ETH RPC refuses unless the operator
    explicitly sets QSC_SWAP_ALLOW_PUBLIC_RPC=1.
    """
    if not _is_production_profile(cfg):
        return []
    problems = []
    qsc_node = str(getattr(cfg, "qsc_node", "") or "").strip()
    qsc_host = qsc_node.rsplit("@", 1)[-1].split("/")[0]
    qsc_host = qsc_host.rsplit(":", 1)[0] if qsc_host.count(":") == 1 \
        else qsc_host
    if _placeholder_host(qsc_host):
        problems.append(
            f"QSC node {qsc_node or '(unset)'!r} is a placeholder; "
            "set --qsc-node / QSC_SWAP_QSC_NODE to your real node")
    eth_rpc = str(getattr(cfg, "eth_rpc", "") or "").strip()
    rpc_host = (urllib.parse.urlsplit(eth_rpc).hostname or "").lower()
    if _placeholder_host(rpc_host):
        problems.append(
            "ETH RPC is a placeholder; set --eth-rpc / "
            "QSC_SWAP_ETH_RPC to your real endpoint")
    elif (rpc_host in _PUBLIC_ETH_RPC_HOSTS
            and os.environ.get(ALLOW_PUBLIC_RPC_ENV) != "1"):
        problems.append(
            f"ETH RPC host {rpc_host} is a public RPC; use your own "
            f"endpoint, or set {ALLOW_PUBLIC_RPC_ENV}=1 to accept "
            "the public-RPC trust/censorship risk explicitly")
    return problems


def _vendor_manifest_path(web_dir=None) -> Path:
    return Path(web_dir or WEB_DIR) / VENDOR_MANIFEST_NAME


def build_vendor_manifest(web_dir=None) -> dict:
    """SHA-384 manifest of every file under web/vendor/ (H9).

    Generated by scripts/vendor_manifest.py after vendoring; the
    hashes double as Subresource Integrity values for the script
    tags. Returns an empty-files manifest when web/vendor/ is
    absent (it is deployed separately in some checkouts).
    """
    root = Path(web_dir or WEB_DIR)
    vendor = root / "vendor"
    files = {}
    if vendor.is_dir():
        for path in sorted(p for p in vendor.rglob("*") if p.is_file()):
            data = path.read_bytes()
            digest = base64.b64encode(
                hashlib.sha384(data).digest()).decode("ascii")
            files[path.relative_to(root).as_posix()] = {
                "integrity": f"sha384-{digest}",
                "bytes": len(data),
            }
    return {"version": 1, "algorithm": "sha384", "files": files}


def _load_vendor_manifest(web_dir=None):
    path = _vendor_manifest_path(web_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"version": 0, "files": None}
    return data if isinstance(data, dict) else {"version": 0,
                                                 "files": None}


def vendor_manifest_problems(web_dir=None, *, require=False) -> list:
    """Vendor integrity problems (H9); empty means verified/absent-ok.

    A present manifest is always verified (missing file, extra
    unlisted vendor file, hash or size mismatch all fail). With
    ``require`` a missing manifest, or a manifest listing no files
    while the page references vendor scripts, also fails: that is
    the fail-closed deployment option. Without it, no manifest is
    only a startup warning (local dev checkouts without web/vendor/).
    """
    root = Path(web_dir or WEB_DIR)
    manifest = _load_vendor_manifest(root)
    actual = build_vendor_manifest(root)["files"]
    if manifest is None:
        if require:
            return [f"{VENDOR_MANIFEST_NAME} is missing; vendor the "
                    "bundles and run scripts/vendor_manifest.py "
                    "(see docs/VENDOR.md)"]
        return []
    listed = manifest.get("files")
    if not isinstance(listed, dict):
        return [f"{VENDOR_MANIFEST_NAME} is unreadable or malformed"]
    problems = []
    if require and not listed:
        problems.append(
            f"{VENDOR_MANIFEST_NAME} lists no vendor files, but the "
            "page loads /vendor/*.js; vendor the bundles and "
            "regenerate the manifest (see docs/VENDOR.md)")
    for rel in sorted(set(listed) - set(actual)):
        problems.append(f"vendor file {rel} is in the manifest but "
                        "missing on disk")
    for rel in sorted(set(actual) - set(listed)):
        problems.append(f"vendor file {rel} is not in "
                        f"{VENDOR_MANIFEST_NAME}; regenerate it after "
                        "reviewing the new bundle")
    for rel in sorted(set(actual) & set(listed)):
        want = listed[rel] if isinstance(listed[rel], dict) else {}
        if want.get("integrity") != actual[rel]["integrity"]:
            problems.append(f"vendor file {rel} hash mismatch "
                            "(bundle changed since the manifest was "
                            "generated)")
        elif want.get("bytes") != actual[rel]["bytes"]:
            problems.append(f"vendor file {rel} size mismatch")
    return problems


def _vendor_integrity_map(web_dir=None) -> dict:
    manifest = _load_vendor_manifest(web_dir) or {}
    listed = manifest.get("files")
    if not isinstance(listed, dict):
        return {}
    return {"/" + rel: entry["integrity"]
            for rel, entry in listed.items()
            if isinstance(entry, dict) and entry.get("integrity")}


def _rpc_origin(url) -> str:
    """Origin (scheme://host[:port]) of the ETH RPC URL, or "".

    The browser app wallet talks JSON-RPC directly to cfg.eth_rpc
    (ethRpcProvider in web/app.js), so the CSP connect-src must allow
    that one origin. Only the origin is emitted: any path or query
    (which may carry a provider API key) is dropped, and anything
    that is not a plain http(s)/ws(s) URL with a sane host is omitted
    rather than copied into a response header.
    """
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        port = parts.port
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https", "ws", "wss"):
        return ""
    host = (parts.hostname or "").lower()
    if not host or not re.fullmatch(r"[a-z0-9._\-]+|:[0-9a-f:]+", host):
        return ""
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port else "")


def _content_security_policy(cfg, *, https_mode: bool) -> str:
    """Strict CSP for the wallet page (review H9).

    web/index.html and the first-party scripts use no inline script
    or style (all scripts/styles are same-origin files, including
    the dynamically loaded /vendor/coinbase_wallet.js), so neither
    'unsafe-inline' nor 'unsafe-eval' is needed. The allowances
    beyond 'self' are each load-bearing:

    * script-src 'wasm-unsafe-eval': the vendored post-quantum
      signing bundles may compile WebAssembly; this permits WASM
      compilation only, not eval() of strings.
    * connect-src <rpc origin>: the browser app wallet's direct
      JSON-RPC calls (see _rpc_origin). Everything else the page
      fetches is same-origin /api/.
    * frame-src cbwallet:: app.js probes for the Coinbase Wallet
      app with a hidden cbwallet:// iframe. Wallet popups and
      top-level app links are navigations, not governed by CSP.
    * worker-src/img-src/font-src data:/blob:: only reachable from
      the page's own same-origin scripts (no inline script can run
      to create them); kept so vendored bundles that spawn workers
      or render data-URI icons do not break.

    upgrade-insecure-requests is added only in HTTPS mode so local
    http development keeps working.
    """
    connect = "'self'"
    rpc_origin = _rpc_origin(getattr(cfg, "eth_rpc", ""))
    if rpc_origin:
        connect += f" {rpc_origin}"
    directives = [
        "default-src 'none'",
        "script-src 'self' 'wasm-unsafe-eval'",
        "style-src 'self'",
        "img-src 'self' data: blob:",
        "font-src 'self' data:",
        f"connect-src {connect}",
        "frame-src cbwallet:",
        "worker-src 'self' blob:",
        "media-src 'none'",
        "object-src 'none'",
        "base-uri 'none'",
        # Every form in the UI is JS-handled with preventDefault();
        # 'none' also stops a credential form degrading to a GET
        # submission if its script failed to load.
        "form-action 'none'",
        "frame-ancestors 'none'",
    ]
    if https_mode:
        directives.append("upgrade-insecure-requests")
    return "; ".join(directives)


# Sent on every response; see the after_request hook in create_app.
_PERMISSIONS_POLICY = (
    "accelerometer=(), bluetooth=(), camera=(), display-capture=(), "
    "geolocation=(), gyroscope=(), hid=(), magnetometer=(), "
    "microphone=(), midi=(), payment=(), serial=(), usb=(), "
    "clipboard-write=(self)")


COINBASE_DAPP_LINK = "https://go.cb-w.com/dapp?cb_url="
METAMASK_DAPP_LINK = "https://metamask.app.link/dapp/"
ANDROID_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36")
COINBASE_ANDROID_UA = ANDROID_UA


def _fetch_coinbase_intent(target: str, user_agent: str = COINBASE_ANDROID_UA) -> str:
    """Get the Android intent URI from go.cb-w.com for a dapp URL.

    Coinbase Wallet needs the Branch link data in this intent URI. A raw
    cbwallet://open link only opens the app home screen.
    """
    url = COINBASE_DAPP_LINK + urllib.parse.quote(target, safe="")
    headers = {"User-Agent": user_agent, "Accept": "*/*"}
    for _ in range(6):
        resp = requests.get(url, headers=headers, allow_redirects=False,
                            timeout=10)
        if resp.status_code >= 400:
            break
        loc = resp.headers.get("Location")
        if not loc:
            break
        if loc.startswith("intent://"):
            return loc
        url = urllib.parse.urljoin(url, loc)
        # M13: this unauthenticated endpoint makes the server fetch a
        # URL; only follow redirects that stay on Coinbase's link
        # hosts over HTTPS, never to an arbitrary/internal address.
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or not (
                host == "cb-w.com" or host.endswith(".cb-w.com")):
            break
    raise ApiError("could not get the Coinbase Wallet link", 502)


def _metamask_dapp_url(target: str) -> str:
    """MetaMask's app link takes the host and path, not a full URL."""
    parts = urllib.parse.urlsplit(target)
    return METAMASK_DAPP_LINK + parts.netloc + parts.path


def _fetch_metamask_intent(target: str, user_agent: str = ANDROID_UA) -> str:
    """Build the Android intent URI for the MetaMask app.

    The metamask.app.link Branch link only carries a click ID, so the app
    cannot find the target page. The direct metamask://dapp/<host><path>
    link carries the page URL itself.
    """
    parts = urllib.parse.urlsplit(target)
    dapp = parts.netloc + parts.path
    if parts.query:
        dapp += "?" + parts.query
    return ("intent://dapp/" + dapp + "#Intent;scheme=metamask;"
            "package=io.metamask;end")


def _missing_fallback_url(target: str, param: str) -> str:
    base = str(target).split("#")[0]
    base = re.sub(r"([?&])(?:cbmissing|mmmissing)=1", r"\1", base)
    base = re.sub(r"[?&]+$", "", base)
    return base + ("&" if "?" in base else "?") + param + "=1"


def _coinbase_fallback_url(target: str) -> str:
    return _missing_fallback_url(target, "cbmissing")


def _rewrite_intent_fallback(intent: str, fallback: str) -> str:
    value = urllib.parse.quote(fallback, safe="")
    head, sep, tail = intent.partition("#Intent;")
    if not sep:
        return intent
    tail, n = re.subn(r"S\.browser_fallback_url=[^;]*",
                      "S.browser_fallback_url=" + value, tail, count=1)
    if not n and tail.endswith(";end"):
        tail = tail[:-4] + ";S.browser_fallback_url=" + value + ";end"
    return head + sep + tail


def _bounded_decimal(value) -> Decimal:
    """Parse a user-supplied Decimal with bounded size (M14).

    Decimal("1e1000000") is cheap to parse but _trim()/quantize() on
    it builds a million-digit string. Reject long inputs, many
    digits, and large exponents before any formatting happens.
    Raises InvalidOperation/ValueError like Decimal() does.
    """
    text = str(value).strip()
    if len(text) > 40:
        raise InvalidOperation("number is too long")
    number = Decimal(text)
    if number.is_finite():
        _sign, digits, exponent = number.as_tuple()
        if len(digits) > 30 or not -30 <= exponent <= 18:
            raise InvalidOperation("number is out of range")
    return number


def _trim(d: Decimal) -> str:
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def fmt_eth(wei) -> str:
    return _trim((Decimal(int(wei)) / Decimal(WEI_PER_ETH)).quantize(
        Decimal("0.00000001"), rounding=ROUND_DOWN))


def fmt_eth_exact(wei) -> str:
    return _trim(Decimal(int(wei)) / Decimal(WEI_PER_ETH))


def fmt_qsc(shor) -> str:
    return _trim((Decimal(int(shor)) / Decimal(SHOR_PER_QSC)).quantize(
        ONE_SHOR, rounding=ROUND_DOWN))


def fmt_qsc_exact(shor) -> str:
    return _trim(Decimal(int(shor)) / Decimal(SHOR_PER_QSC))


def fmt_eth_balance(wei) -> str:
    return _trim((Decimal(int(wei)) / Decimal(WEI_PER_ETH)).quantize(
        Decimal("0.000001"), rounding=ROUND_DOWN))


def fmt_units(units, decimals: int) -> str:
    return _trim(Decimal(int(units)) / (Decimal(10) ** int(decimals)))


STATUS_LABEL = {"open": "Waiting for maker", "in_progress": "In progress",
                "settling": "Settling", "complete": "Completed",
                "refunded": "Refunded", "failed": "Failed",
                "needs_attention": "Needs attention"}


class SwapApp:
    def __init__(self, cfg, state_dir, taker_qsc, taker_eth, maker_qsc,
                 maker_eth, qsc=None, eth=None, settings=None,
                 devnet_dir=None, allow_trusted_hash_link=None):
        self.cfg = cfg
        # C1 guard: a browser taker supplies only the two hashlocks of
        # its secret. Post-fork the maker cannot verify they share one
        # secret (QSC Keccak-512 vs ETH SHA-256, at every height);
        # accepting such a swap trusts the taker not to lock the two
        # legs under different secrets and drain the maker. On mainnet
        # that is refused unless the operator explicitly opted in with
        # QSC_SWAP_ALLOW_TRUSTED_HASH_LINK=1 (trusted/capped takers
        # only). Sepolia/devnet are unaffected. An explicit argument
        # wins over the environment (tests use it).
        self.production = _is_production_profile(cfg)
        self.allow_trusted_hash_link = (
            _trusted_hash_link_opt_in()
            if allow_trusted_hash_link is None
            else bool(allow_trusted_hash_link))
        if self.production and self.allow_trusted_hash_link:
            log.warning(
                "*** WARNING: %s=1 on mainnet: browser-secret swaps "
                "will be accepted on a TRUSTED hash link the maker "
                "cannot verify. A taker can lock the two legs under "
                "different secrets, claim the maker's leg and refund "
                "its own. Only run this for trusted, capped takers. ***",
                ALLOW_TRUSTED_HASH_LINK_ENV)
        elif self.production:
            log.warning(
                "mainnet: browser-secret swaps are disabled: the "
                "maker cannot verify the ETH/QSC hash link; set "
                "%s=1 only for trusted, capped takers",
                ALLOW_TRUSTED_HASH_LINK_ENV)
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.taker_qsc = taker_qsc
        self.taker_eth = taker_eth
        self.maker_qsc = maker_qsc
        self.maker_eth = maker_eth
        # H5: pins/TLS/production-insecure refusal come from cfg.
        self.qsc = qsc or build_qsc_chain(
            cfg, nonce_path=self.state_dir / "qsc_nonces.json")
        self.eth = eth or build_eth_htlc(cfg, self.state_dir)
        self.taker = SwapEngine(self.qsc, self.eth,
                                SwapStore(self.state_dir / "taker"), cfg,
                                qsc_key=taker_qsc, eth_key=taker_eth)
        self.maker = SwapEngine(self.qsc, self.eth,
                                SwapStore(self.state_dir / "maker"), cfg,
                                qsc_key=maker_qsc, eth_key=maker_eth)
        self.lock = threading.RLock()
        # Chain sends for one key are serialized by the adapters. The app
        # uses one lock per swap, so a slow chain call for one swap does not
        # block other swaps or API calls.
        self._create_lock = threading.RLock()
        self._swap_locks: dict = {}
        self._swap_locks_guard = threading.Lock()
        # Only a few browser tx receipts may be waited for at once. Gunicorn
        # has a small thread pool, so unlimited waits are a denial of service.
        self._chain_wait_slots = threading.BoundedSemaphore(2)
        self.MAX_CHALLENGES = 1000
        self.MAX_SESSIONS = 1000
        # M11: a sliding idle limit plus an absolute cap. Activity can
        # keep a session alive for at most SESSION_ABSOLUTE_TTL from
        # login, however often it is used; then the wallet/password
        # must log in again.
        self.SESSION_TTL = 12 * 3600
        self.SESSION_ABSOLUTE_TTL = 24 * 3600
        self.pending_qsc = {}
        # Server-side login challenges and sessions keep the session cookie
        # small (a post-quantum public key can be several kilobytes).
        self.challenges = {}
        self.sessions = {}
        # M11: password-admin sessions are server-side records too, so
        # logout (or a password change) revokes the cookie instead of
        # leaving a self-contained signed cookie valid until it ages
        # out. The store is persisted (hashed session ids only, mode
        # 0600) so a restart with the same password keeps the absolute
        # expiry honest, while a restart with a changed or removed
        # password revokes every record via the password epoch below.
        self._admin_epoch: str | None = None
        self._admin_sessions: dict = {}
        self._admin_store_path = self.state_dir / "admin_sessions.json"
        self._load_admin_sessions()
        # A password login is a read-only admin viewer only; it is not a
        # maker or a taker and cannot spend the server wallets.
        self.auth_on = True
        self.quotes = {}
        self._quote = None
        self.devnet_dir = Path(devnet_dir) if devnet_dir else None
        self.settings_path = self.state_dir / "settings.json"
        self.settings = self._load_settings(settings)

    @property
    def browser_secret_swaps_enabled(self) -> bool:
        """Whether browser-secret swaps may run.

        Always on test nets; on mainnet only with the explicit
        trusted-hash-link opt-in. No height makes the link verifiable.
        """
        return not self.production or self.allow_trusted_hash_link

    def _check_trusted_hash_link_allowed(self, browser_secret: bool):
        """Fail closed on mainnet for unverifiable browser hashlocks.

        Server-generated secrets are exempt: the server made both
        hashes from one secret, so the link is real, not trusted.
        """
        if browser_secret and not self.browser_secret_swaps_enabled:
            raise ApiError(
                "browser-secret swaps are disabled on mainnet: the "
                "maker cannot verify that the ETH and QSC hashlocks "
                "share one secret, so accepting could drain the "
                "maker. The operator can set "
                f"{ALLOW_TRUSTED_HASH_LINK_ENV}=1 only for trusted, "
                "capped takers.", 403)

    def _swap_lock(self, swap_id: str) -> threading.RLock:
        with self._swap_locks_guard:
            lock = self._swap_locks.get(swap_id)
            if lock is None:
                lock = threading.RLock()
                self._swap_locks[swap_id] = lock
            return lock

    def _session_expired(self, rec: dict, now: float) -> bool:
        # Records from before the absolute cap existed have no "born";
        # treat their last activity as the birth time rather than
        # granting them a fresh absolute window on every check.
        born = float(rec.get("born", rec.get("at", 0)) or 0)
        return (now - float(rec.get("at", 0)) > self.SESSION_TTL
                or now - born > self.SESSION_ABSOLUTE_TTL)

    def new_session(self, user: dict) -> str:
        """Create a server-side session (idle + absolute expiry, M11)."""
        now = time.time()
        with self.lock:
            for sid in [k for k, v in self.sessions.items()
                        if self._session_expired(v, now)]:
                self.sessions.pop(sid, None)
            while len(self.sessions) >= self.MAX_SESSIONS:
                oldest = min(
                    self.sessions,
                    key=lambda k: self.sessions[k].get(
                        "born", self.sessions[k].get("at", 0)))
                self.sessions.pop(oldest, None)
            sid = secrets.token_urlsafe(24)
            self.sessions[sid] = {**user, "at": now, "born": now}
            return sid

    def get_session(self, sid: str | None):
        """Return the user for a live session, or None when expired."""
        if not sid:
            return None
        with self.lock:
            s = self.sessions.get(sid)
            if s is None:
                return None
            now = time.time()
            if self._session_expired(s, now):
                self.sessions.pop(sid, None)
                return None
            s["at"] = now
            return s

    # ---- password-admin sessions (M11 revocation store) --------------
    @staticmethod
    def _admin_sid_hash(sid: str) -> str:
        return hashlib.sha256(str(sid).encode("utf-8")).hexdigest()

    def _load_admin_sessions(self) -> None:
        try:
            data = json.loads(self._admin_store_path.read_text())
            if not isinstance(data, dict):
                raise ValueError("admin session store is not an object")
            self._admin_sessions = {
                str(k): {"born": float(v["born"]), "at": float(v["at"]),
                         "epoch": str(v["epoch"])}
                for k, v in data.items() if isinstance(v, dict)}
        except FileNotFoundError:
            self._admin_sessions = {}
        except Exception:
            # Fail closed: a corrupt store revokes every admin cookie
            # instead of crashing or trusting unparseable records.
            log.warning("admin session store unreadable; revoking all "
                        "password sessions", exc_info=True)
            self._admin_sessions = {}

    def _save_admin_sessions(self) -> None:
        # Caller holds self.lock. Atomic replace, mode 0600.
        try:
            tmp = self._admin_store_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._admin_sessions))
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self._admin_store_path)
        except OSError:
            log.warning("could not persist admin sessions",
                        exc_info=True)

    def set_admin_password(self, password) -> None:
        """Bind admin sessions to the configured password (M11).

        Records minted under a different password (changed or removed
        since) are revoked immediately, so rotating
        QSC_SWAP_PASSWORD and restarting kills every old admin cookie
        even though the Flask signing secret is unchanged.
        """
        epoch = (hashlib.sha256(str(password).encode("utf-8")).hexdigest()
                 if password else None)
        with self.lock:
            self._admin_epoch = epoch
            now = time.time()
            kept = {k: v for k, v in self._admin_sessions.items()
                    if epoch is not None and v.get("epoch") == epoch
                    and not self._session_expired(v, now)}
            if kept != self._admin_sessions:
                self._admin_sessions = kept
                self._save_admin_sessions()

    def new_admin_session(self) -> str:
        """Mint a revocable password-admin session; returns its id."""
        now = time.time()
        with self.lock:
            for key in [k for k, v in self._admin_sessions.items()
                        if self._session_expired(v, now)]:
                self._admin_sessions.pop(key, None)
            while len(self._admin_sessions) >= self.MAX_SESSIONS:
                oldest = min(self._admin_sessions,
                             key=lambda k: self._admin_sessions[k]["born"])
                self._admin_sessions.pop(oldest, None)
            sid = secrets.token_urlsafe(32)
            self._admin_sessions[self._admin_sid_hash(sid)] = {
                "born": now, "at": now, "epoch": self._admin_epoch or ""}
            self._save_admin_sessions()
            return sid

    def check_admin_session(self, sid: str | None) -> bool:
        """True only for a live, unrevoked password-admin session."""
        if not sid or self._admin_epoch is None:
            return False
        with self.lock:
            rec = self._admin_sessions.get(self._admin_sid_hash(sid))
            if rec is None or rec.get("epoch") != self._admin_epoch:
                return False
            now = time.time()
            if self._session_expired(rec, now):
                self._admin_sessions.pop(self._admin_sid_hash(sid), None)
                self._save_admin_sessions()
                return False
            # Slide the idle window; persist at most once a minute so
            # polling does not rewrite the store on every request. The
            # absolute cap is never extended.
            if now - float(rec["at"]) > 60:
                rec["at"] = now
                self._save_admin_sessions()
            else:
                rec["at"] = now
            return True

    def revoke_admin_session(self, sid: str | None) -> None:
        if not sid:
            return
        with self.lock:
            if self._admin_sessions.pop(
                    self._admin_sid_hash(sid), None) is not None:
                self._save_admin_sessions()

    def revoke_all_admin_sessions(self) -> None:
        with self.lock:
            if self._admin_sessions:
                self._admin_sessions = {}
                self._save_admin_sessions()

    # ---- settings ----------------------------------------------------
    NUMERIC_SETTINGS = ("usdc_buy_price", "usdc_sell_price",
                        "usdt_buy_price", "usdt_sell_price",
                        "min_qsc", "max_qsc")

    def _load_settings(self, overrides):
        base = {"usdc_buy_price": "0.105", "usdc_sell_price": "0.095",
                "usdt_buy_price": "0.105", "usdt_sell_price": "0.095",
                "min_qsc": "1000", "max_qsc": "100000",
                "auto_accept": bool(getattr(self.cfg, "auto_accept_enabled", True))}
        if self.settings_path.exists():
            try:
                base.update(json.loads(self.settings_path.read_text()))
            except Exception:
                pass
        if overrides:
            base.update(overrides)
        for key in self.NUMERIC_SETTINGS:
            try:
                base[key] = _trim(_bounded_decimal(base[key]))
            except Exception:
                base[key] = _trim(Decimal(str({
                    "usdc_buy_price": "0.105", "usdc_sell_price": "0.095",
                    "usdt_buy_price": "0.105", "usdt_sell_price": "0.095",
                    "min_qsc": "1000", "max_qsc": "100000"}[key])))
        if Decimal(base["min_qsc"]) < MIN_QSC:
            base["min_qsc"] = _trim(MIN_QSC)
        return base

    def _save_settings(self) -> None:
        tmp = self.settings_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.settings, indent=2))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.settings_path)

    def _quote_terms(self) -> dict:
        s = self.settings
        assets = {}
        for symbol in self.cfg.eth_tokens:
            buy, sell = self._asset_prices(symbol)
            assets[symbol] = {"buy_price": _trim(buy),
                              "sell_price": _trim(sell)}
        return {"pair": "QSC/USDC/USDT",
                "min_qsc": _trim(Decimal(str(s["min_qsc"]))),
                "max_qsc": _trim(Decimal(str(s["max_qsc"]))),
                "assets": assets,
                "maker_qsc": self.maker_qsc.qaddress,
                "maker_eth": self.maker_eth.address}

    def quote(self):
        """Quote built from the per-asset prices and bound to an id."""
        with self.lock:
            now = int(time.time())
            terms = self._quote_terms()
            q = self._quote
            if q is None or now >= int(q["expires_at"]) or q["terms"] != terms:
                qid = secrets.token_hex(12)
                q = {"id": qid, "expires_at": now + 300, "terms": terms}
                self._quote = q
                self.quotes[qid] = {"expires_at": q["expires_at"],
                                    "terms": terms}
                for old in [k for k, v in self.quotes.items()
                            if now >= int(v["expires_at"])]:
                    self.quotes.pop(old, None)
            return {"id": q["id"], "expires_at": q["expires_at"],
                    **q["terms"]}

    def update_settings(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise ApiError("invalid request body", 400)
        with self.lock:
            s = dict(self.settings)
            for key in self.NUMERIC_SETTINGS:
                if key in body and body[key] is not None:
                    try:
                        value = _bounded_decimal(body[key])
                    except (InvalidOperation, ValueError):
                        raise ApiError(f"{key} must be a number")
                    if not value.is_finite() or not value > 0:
                        raise ApiError(f"{key} must be greater than zero")
                    s[key] = _trim(value)
            if "auto_accept" in body:
                s["auto_accept"] = bool(body["auto_accept"])
            if Decimal(s["min_qsc"]) < MIN_QSC:
                raise ApiError(f"min QSC must be at least {_trim(MIN_QSC)}")
            if Decimal(s["min_qsc"]) > Decimal(s["max_qsc"]):
                raise ApiError("min QSC must not be larger than max QSC")
            for sym in ("usdc", "usdt"):
                if Decimal(s[f"{sym}_buy_price"]) <= Decimal(s[f"{sym}_sell_price"]):
                    raise ApiError(f"{sym.upper()} buy price must be larger "
                                   "than the sell price; the difference "
                                   "is the fee")
            self.settings = s
            self._quote = None
            self._save_settings()
            return s

    # ---- helpers -----------------------------------------------------
    def _qsc_height(self):
        try:
            return int(self.qsc.height())
        except Exception:
            return None

    def _eth_swap(self, hashlock_hex):
        try:
            return self.eth.get_swap(hashlock_hex)
        except Exception:
            return None

    def _load(self, store: SwapStore, swap_id: str):
        if not swap_id or any(c not in HEX for c in swap_id):
            return None
        try:
            return store.load(swap_id)
        except Exception:
            return None

    def _taker_has_lock(self, t) -> bool:
        return bool(t.eth_lock_tx) if t.direction == "eth_to_qsc" \
            else bool(t.qsc_lock_tx)

    def _browser_taker(self, t) -> bool:
        return t.taker_eth.lower() != self.taker_eth.address.lower()

    def _browser_qsc(self, t) -> bool:
        return t.taker_qsc.lower() != self.taker_qsc.address.hex().lower()

    def _owns(self, t, user) -> bool:
        """A QSC wallet owns its swaps; login-off local mode owns all."""
        if user is None:
            return not self.auth_on
        return t.taker_qsc.lower() == user["qsc"].lower()

    def is_maker(self, user) -> bool:
        """Only the maker QSC address (or login-off local mode) is the maker."""
        if user is None:
            return not self.auth_on
        return (str(user.get("qsc", "")).lower()
                == self.maker_qsc.address.hex().lower())

    def _rec_asset(self, rec):
        symbol = getattr(rec, "eth_asset", "ETH") or "ETH"
        decimals = int(getattr(rec, "eth_decimals", 18) or 18)
        label = symbol
        if symbol != "ETH":
            tok = self.cfg.token_by_symbol(symbol)
            if tok is not None:
                label = tok.display()
        return symbol, label, decimals

    def _asset_prices(self, symbol: str) -> tuple:
        key = symbol.lower()
        buy = Decimal(str(self.settings.get(f"{key}_buy_price", "0.105")))
        sell = Decimal(str(self.settings.get(f"{key}_sell_price", "0.095")))
        return buy, sell

    def _maker_pool_ok(self, symbol: str) -> bool:
        """The maker needs at least 1000 tokens to lock for QSC -> token swaps."""
        tok = self.cfg.token_by_symbol(symbol)
        if tok is None:
            return False
        try:
            raw = int(self.eth.token_balance(tok.address,
                                             self.maker_eth.address))
        except Exception:
            return False
        return raw >= 1000 * (10 ** tok.decimals)

    # ---- fee and balance checks --------------------------------------
    def _qsc_fee_bound(self) -> int:
        """Upper bound for one QSC tx fee (0 on a zero-fee devnet)."""
        estimator = getattr(self.qsc, "claim_fee_estimate", None)
        if estimator is None:
            return 0
        try:
            return max(0, int(estimator()))
        except Exception:
            return 0

    def _eth_lock_fee(self, token, owner, amount_units) -> int:
        """Upper bound in wei for one lock tx and any approvals."""
        fn = getattr(self.eth, "lock_fee_upper_bound", None)
        if fn is None:
            return 0
        try:
            return int(fn(token, owner, amount_units))
        except Exception:
            return 0

    def _eth_settle_fee(self) -> int:
        """Upper bound in wei for one claim or refund tx."""
        fn = getattr(self.eth, "settlement_fee_upper_bound", None)
        if fn is None:
            return 0
        try:
            return int(fn())
        except Exception:
            return 0

    def _check_payer_eth_fee(self, need_wei: int, payer: str) -> None:
        try:
            bal = int(self.eth.balance(payer))
        except Exception:
            bal = 0
        if bal < int(need_wei):
            raise ApiError(
                "your ETH balance is too low for the network fee "
                f"(need {fmt_eth_balance(need_wei)} ETH)")

    def _check_maker_can_settle(self, direction: str, token: str,
                                asset_label: str, eth_wei: int,
                                qsc_shor: int,
                                swap_id: str | None = None) -> None:
        """Refuse a swap when the maker cannot pay all its fees.

        The maker locks funds first and claims later. If the maker has no
        ETH for the claim gas (direction A) or no QSC for the claim fee
        (direction B), the maker loses the locked funds. Check both chains
        before the taker locks anything.
        """
        fee_qsc = self._qsc_fee_bound()
        if direction == "eth_to_qsc":
            # lock + gas top-up + refund: at most three QSC txs
            topup = min(max(0, int(self.cfg.gas_topup_shor)), fee_qsc)
            need_qsc = int(qsc_shor) + topup + 3 * fee_qsc
            need_eth = self._eth_settle_fee()
        else:
            # The maker claims QSC at the end: one QSC tx fee. The maker
            # also needs ETH for the lock and for a possible refund.
            need_qsc = fee_qsc
            need_eth = (self._eth_lock_fee(token, self.maker_eth.address,
                                           eth_wei)
                        + self._eth_settle_fee())
        try:
            qsc_bal = int(self.qsc.balance(self.maker_qsc.address))
        except Exception:
            qsc_bal = 0
        # M6: inventory already reserved by other in-flight accepts
        # is not available for this swap.
        qsc_bal -= self.maker.inventory_reserved(
            "qsc", exclude_id=swap_id)
        if qsc_bal < need_qsc:
            raise ApiError("the maker QSC balance is too low for this swap")
        try:
            eth_bal = int(self.eth.balance(self.maker_eth.address))
        except Exception:
            eth_bal = 0
        if eth_bal < need_eth:
            raise ApiError(
                "the maker ETH balance is too low for the network fee "
                f"(need {fmt_eth_balance(need_eth)} ETH)")
        if direction == "qsc_to_eth":
            try:
                tok_bal = int(self.eth.token_balance(
                    token, self.maker_eth.address))
            except Exception:
                tok_bal = 0
            tok_bal -= self.maker.inventory_reserved(
                f"eth:{str(token).lower()}", exclude_id=swap_id)
            if tok_bal < int(eth_wei):
                raise ApiError(f"the maker {asset_label} balance is too low "
                               "for this swap")

    def _eth_assets(self) -> list:
        out = []
        for symbol, tok in self.cfg.eth_tokens.items():
            buy, sell = self._asset_prices(symbol)
            out.append({"symbol": symbol, "label": tok.display(),
                        "address": tok.address, "decimals": tok.decimals,
                        "min_amount": _trim(
                            Decimal(tok.min_units) /
                            (Decimal(10) ** tok.decimals)),
                        "buy_price": _trim(buy), "sell_price": _trim(sell),
                        "sell_enabled": self._maker_pool_ok(symbol),
                        # H8: the HTLC contract a browser lock/claim
                        # for this token must target (Garden per-token
                        # HTLC on mainnet, the shared HTLCv3 otherwise),
                        # so the page can refuse a tx_request pointing
                        # anywhere else before signing.
                        "htlc": tok.htlc or self.cfg.eth_htlc,
                        "native": False})
        return out

    # ---- read models -------------------------------------------------
    def status(self, user=None, admin=False) -> dict:
        # Read-only: RPC calls run without the global lock.
        with nullcontext():
            height = self._qsc_height()
            maker_user = self.is_maker(user)
            # The read-only password admin may view both server wallets,
            # but is not the maker (is_maker below stays wallet-based).
            can_view_maker = maker_user or admin
            out = {
                "network": self.cfg.name,
                "devnet": self.devnet_dir is not None,
                "browser_secret_swaps_enabled":
                    self.browser_secret_swaps_enabled,
                "settings": dict(self.settings),
                "quote": self.quote(),
                "eth_assets": self._eth_assets(),
                "t1_seconds": self.cfg.t1_seconds,
                "t2_seconds": self.cfg.t2_seconds,
                "min_eth": fmt_eth_exact(self.cfg.min_eth_wei),
                "min_qsc": fmt_qsc_exact(self.cfg.min_qsc_shor),
                # M12: never hand the raw RPC URL (it may carry a
                # provider API key in its path/query) or the internal
                # QSC node address to every logged-in user. The
                # browser wallet only needs the RPC origin, which is
                # also all the CSP allows; operators must use an RPC
                # endpoint whose origin is usable keylessly from the
                # browser. The node address is maker/admin only.
                "qsc": ({"node": self.cfg.qsc_node}
                        if can_view_maker else {}),
                "eth": {"rpc": _rpc_origin(self.cfg.eth_rpc),
                        "htlc": self.cfg.eth_htlc,
                        "chain_id": self.cfg.eth_chain_id},
                # H8: the maker's public counterparty addresses (they
                # appear in every swap view anyway; balances stay
                # maker/admin-only per M12). The browser captures them
                # before creating a swap and refuses to sign a lock
                # naming a different recipient/beneficiary.
                "maker": {"eth": self.maker_eth.address,
                          "qsc": self.maker_qsc.qaddress,
                          "qsc_hex": self.maker_qsc.address.hex()},
                "wallets": {},
                "errors": [],
            }
            if height is not None:
                out["qsc"]["height"] = height
                # The browser derives hash_qsc from this rule
                # (web/qsc_keys.js secretHashes): SHA-256 pre-fork,
                # Keccak-512 from the fork on at every later height.
                out["qsc"]["hash_rule"] = cfg_qsc_hash_rule(
                    height, self.cfg)
                out["qsc"]["hash_link_verifiable"] = False
            else:
                out["errors"].append("QSC node is not reachable")
            try:
                out["qsc"]["base_fee"] = self.qsc.base_fee()
            except Exception:
                pass
            try:
                out["eth"]["block"] = self.eth.block_number()
            except Exception:
                # Exception text can embed the RPC URL/key (M12).
                log.warning("ETH RPC block_number failed", exc_info=True)
                out["errors"].append("ETH RPC is not reachable")
            for role, qk, ek in (("taker", self.taker_qsc, self.taker_eth),
                                 ("maker", self.maker_qsc, self.maker_eth)):
                if role == "maker" and not can_view_maker:
                    # Other users do not see the maker wallet details.
                    continue
                w = {"qsc": qk.qaddress, "qsc_hex": qk.address.hex(),
                     "eth": ek.address}
                try:
                    w["qsc_balance"] = fmt_qsc_exact(
                        self.qsc.balance(qk.address))
                except Exception:
                    pass
                try:
                    w["eth_balance"] = fmt_eth_balance(
                        self.eth.balance(ek.address))
                except Exception:
                    pass
                tokens = {}
                for symbol, tok in self.cfg.eth_tokens.items():
                    try:
                        raw = self.eth.token_balance(tok.address, ek.address)
                        tokens[symbol] = fmt_units(raw, tok.decimals)
                    except Exception:
                        pass
                w["tokens"] = tokens
                out["wallets"][role] = w
            if user:
                w = dict(out["wallets"]["taker"])
                if not can_view_maker:
                    # M12: a wallet-login taker uses its own browser
                    # ETH wallet; do not expose the server taker
                    # wallet address/balances to every user.
                    for key in ("eth", "eth_balance", "tokens"):
                        w.pop(key, None)
                w["qsc"] = user["qaddress"]
                w["qsc_hex"] = user["qsc"]
                try:
                    w["qsc_balance"] = fmt_qsc_exact(
                        self.qsc.balance(bytes.fromhex(user["qsc"])))
                except Exception:
                    pass
                out["wallets"]["taker"] = w
                out["user"] = {"qsc": user["qaddress"],
                                "qsc_hex": user["qsc"],
                                "scheme": user["scheme"]}
            out["is_maker"] = maker_user
            out["is_admin"] = bool(admin)
            return out

    def list_views(self, user=None, admin=False) -> list:
        # Read-only: no global lock, so a slow RPC cannot block writes.
        now = time.time()
        # The password admin views every swap, like the maker, but the
        # write routes reject it; viewing is all it can do.
        maker = self.is_maker(user) or admin
        height = self._qsc_height()
        tmap = {r.id: r for r in self.taker.store.list()}
        mmap = {r.id: r for r in self.maker.store.list()}
        views = []
        for i in set(tmap) | set(mmap):
            t = tmap.get(i)
            if not maker and (t is None or not self._owns(t, user)):
                continue
            v = self._view(t, mmap.get(i), now, height)
            v["mine"] = bool(t is not None and self._owns(t, user))
            views.append(v)
        views.sort(key=lambda v: -v["created_at"])
        return views

    def get_view(self, swap_id: str, user=None, admin=False) -> dict:
        t = self._load(self.taker.store, swap_id)
        m = self._load(self.maker.store, swap_id)
        if t is None and m is None:
            raise ApiError("swap not found", 404)
        if (not self.is_maker(user) and not admin
                and (t is None or not self._owns(t, user))):
            # Do not disclose that another user's swap exists.
            raise ApiError("swap not found", 404)
        v = self._view(t, m, time.time(), self._qsc_height())
        v["mine"] = bool(t is not None and self._owns(t, user))
        return v

    def _tx_dict(self, t, m) -> dict:
        a_dir = (t or m).direction == "eth_to_qsc"
        return {
            "eth_lock": (t.eth_lock_tx if a_dir else (m.eth_lock_tx if m else None))
                        if t else (m.eth_lock_tx if m else None),
            "qsc_lock": (t.qsc_lock_tx if t else None) or
                        (m.qsc_lock_tx if m else None),
            "qsc_claim": (t.qsc_claim_tx if a_dir and t else
                          (m.qsc_claim_tx if m else None)),
            "eth_claim": (m.eth_claim_tx if a_dir and m else
                          (t.eth_claim_tx if t else None)),
            "qsc_refund": (t.qsc_refund_tx if not a_dir and t else
                           (m.qsc_refund_tx if m else None)),
            "eth_refund": (t.eth_refund_tx if a_dir and t else
                           (m.eth_refund_tx if m else None)),
            "gas_topup": m.gas_topup_tx if m else None,
        }

    def _view(self, t, m, now, qsc_height) -> dict:
        rec = t or m
        a_dir = rec.direction == "eth_to_qsc"
        asset_sym, asset_label, asset_dec = self._rec_asset(rec)
        status_t = t.status if t else None
        status_m = m.status if m else None
        refunded = status_t == "refunded" or status_m == "refunded"
        failed = status_t == "failed" or status_m == "failed"
        complete = status_t == "complete" and status_m == "complete"
        # M4: surface stuck settlement states instead of a plain
        # in-progress/settling that looks like normal waiting.
        settle_rec = None
        for r in (m, t):
            if r is not None and getattr(r, "settle_state", ""):
                settle_rec = r
                break
        settle_state = getattr(settle_rec, "settle_state", "") \
            if settle_rec else ""
        needs_attention = settle_state in (
            "needs_attention", "unknown_at_refund", "claimed_no_secret")
        if failed:
            status = "failed"
        elif refunded:
            status = "refunded"
        elif complete:
            status = "complete"
        elif needs_attention:
            status = "needs_attention"
        elif status_t == "complete" or \
                settle_state == "pending_confirmation":
            status = "settling"
        elif m is not None:
            status = "in_progress"
        else:
            status = "open"
        height = int(qsc_height) if qsc_height is not None else None
        tx = self._tx_dict(t, m)
        eth_amt = (fmt_eth(rec.amount_eth_wei) if asset_dec == 18
                   else fmt_units(rec.amount_eth_wei, asset_dec))
        qsc_amt = fmt_qsc(rec.amount_qsc_shor)
        try:
            eth_human = (Decimal(int(rec.amount_eth_wei)) /
                         (Decimal(10) ** asset_dec))
            qsc_human = Decimal(int(rec.amount_qsc_shor)) / SHOR_PER_QSC
            rate = round(float(eth_human / qsc_human), 6)
        except Exception:
            rate = None
        if a_dir:
            d1 = bool(t and t.eth_lock_tx)
            d2 = bool(m and m.qsc_lock_tx)
            d3 = bool(t and t.qsc_claim_tx)
            d4 = bool(m and status_m == "complete")
            defs = [
                ("lock_eth", f"Lock {asset_label}", "taker", tx["eth_lock"], "eth",
                 f"{eth_amt} {asset_label} locked in the HTLC contract"),
                ("lock_qsc", "Maker locks QSC", "maker", tx["qsc_lock"],
                 "qsc", f"{qsc_amt} QSC locked for you" +
                 (", plus a small gas top-up" if tx["gas_topup"] else "")),
                ("claim_qsc", "Claim QSC", "taker", tx["qsc_claim"], "qsc",
                 "Your claim reveals the secret on QSC"),
                ("claim_eth", f"Maker claims {asset_label}", "maker", tx["eth_claim"],
                 "eth", f"The maker uses the revealed secret to claim {asset_label}"),
            ]
        else:
            d1 = bool(t and t.qsc_lock_tx)
            d2 = bool(m and m.eth_lock_tx)
            d3 = bool(t and t.eth_claim_tx)
            d4 = bool(m and status_m == "complete")
            defs = [
                ("lock_qsc", "Lock QSC", "taker", tx["qsc_lock"], "qsc",
                 f"{qsc_amt} QSC locked for the maker"),
                ("lock_eth", f"Maker locks {asset_label}", "maker", tx["eth_lock"],
                 "eth", f"{eth_amt} {asset_label} locked for you in the HTLC contract"),
                ("claim_eth", f"Claim {asset_label}", "taker", tx["eth_claim"], "eth",
                 "Your claim reveals the secret on Ethereum"),
                ("claim_qsc", "Maker claims QSC", "maker", tx["qsc_claim"],
                 "qsc", "The maker uses the revealed secret to claim QSC"),
            ]
        done = [d1, d2, d3, d4]
        if refunded or failed:
            states = ["done" if d else "skipped" for d in done]
        elif complete:
            states = ["done"] * 4
        else:
            states = []
            for i, d in enumerate(done):
                if d:
                    states.append("done")
                elif i == 0 or done[i - 1]:
                    states.append("active")
                else:
                    states.append("pending")
        steps = [{"key": k, "title": title, "side": side, "detail": detail,
                  "tx": tx_hash, "chain": chain, "state": states[i]}
                 for i, (k, title, side, tx_hash, chain, detail)
                 in enumerate(defs)]
        if refunded:
            if a_dir and status_t == "refunded":
                steps.append({"key": "refund_t", "title": f"Refund {asset_label}",
                              "side": "taker", "chain": "eth",
                              "detail": f"{eth_amt} {asset_label} returned to you",
                              "tx": tx["eth_refund"], "state": "done"})
            if a_dir and status_m == "refunded":
                steps.append({"key": "refund_m", "title": "Maker refunds QSC",
                              "side": "maker", "chain": "qsc",
                              "detail": "QSC returned to the maker",
                              "tx": tx["qsc_refund"], "state": "done"})
            if not a_dir and status_t == "refunded":
                steps.append({"key": "refund_t", "title": "Refund QSC",
                              "side": "taker", "chain": "qsc",
                              "detail": f"{qsc_amt} QSC returned to you",
                              "tx": tx["qsc_refund"], "state": "done"})
            if not a_dir and status_m == "refunded":
                steps.append({"key": "refund_m",
                              "title": f"Maker refunds {asset_label}",
                              "side": "maker", "chain": "eth",
                              "detail": f"{asset_label} returned to the maker",
                              "tx": tx["eth_refund"], "state": "done"})
        swap = self._eth_swap(rec.hash_eth_hex) if t is not None else None
        if swap is not None and swap.status == "none":
            swap = None
        actions = self._actions(t, m, status_t, status_m, a_dir, now,
                                height, swap)
        eth_deadline = int(swap.timeout) if swap is not None \
            else rec.eth_timeout
        events = []
        for side, r in (("taker", t), ("maker", m)):
            if r is None:
                continue
            for e in r.events:
                events.append({"at": e["at"], "text": e["text"],
                               "side": side})
        events.sort(key=lambda e: e["at"])
        return {
            "id": rec.id, "direction": rec.direction, "status": status,
            "status_label": STATUS_LABEL.get(status, status),
            "created_at": rec.created_at,
            "amount_eth": eth_amt, "amount_qsc": qsc_amt,
            "amount_eth_wei": str(rec.amount_eth_wei),
            "amount_qsc_shor": str(rec.amount_qsc_shor), "rate": rate,
            "eth_asset": asset_sym, "eth_asset_label": asset_label,
            "eth_token": getattr(rec, "eth_token", NATIVE_TOKEN),
            "eth_decimals": asset_dec,
            "taker_eth": rec.taker_eth, "maker_eth": rec.maker_eth,
            "taker_qsc": rec.taker_qsc, "maker_qsc": rec.maker_qsc,
            # H8: public hashlocks, so the browser can check the
            # lock/claim/refund it is asked to sign names this swap's
            # hashlock (and that a claim secret really hashes to it).
            "hash_eth": rec.hash_eth_hex, "hash_qsc": rec.hash_qsc_hex,
            "qsc_unlock_height": int(rec.qsc_unlock_height),
            "qsc_refund_height": int(rec.qsc_refund_height),
            "eth_timeout": int(eth_deadline), "qsc_height": height,
            "steps": steps, "tx": tx, "events": events, "actions": actions,
            "needs_attention": bool(needs_attention),
            "settle_state": settle_state,
            "settle_alert": getattr(settle_rec, "settle_alert", "")
            if settle_rec else "",
            "settle_attempts": int(
                getattr(settle_rec, "settle_attempts", 0) or 0)
            if settle_rec else 0,
        }

    def _actions(self, t, m, status_t, status_m, a_dir, now, height, swap):
        actions = {}
        asset_label = self._rec_asset(t or m)[1]
        if t is None:
            accept = {"available": False, "reason": "No taker order"}
        elif m is not None:
            accept = {"available": False, "reason": "Order already accepted"}
        elif status_t == "failed":
            accept = {"available": False, "reason": "Swap failed"}
        elif status_t in ("complete", "refunded"):
            accept = {"available": False, "reason": "Swap is finished"}
        elif not self._taker_has_lock(t):
            accept = {"available": False,
                      "reason": "Waiting for the taker to lock funds"}
        else:
            accept = {"available": True, "reason": ""}
        actions["accept"] = accept
        if t is None:
            claim = {"available": False, "reason": "No taker record"}
        elif status_t == "failed":
            claim = {"available": False, "reason": "Swap failed"}
        elif status_t in ("complete", "refunded"):
            claim = {"available": False,
                     "reason": "Already complete" if status_t == "complete"
                     else "Swap was refunded"}
        elif a_dir:
            if t.qsc_claim_tx:
                claim = {"available": False,
                         "reason": "QSC is already claimed"}
            elif not (m and m.qsc_lock_tx):
                claim = {"available": False,
                         "reason": "Waiting for the maker to lock QSC"}
            elif height is not None and height < t.qsc_unlock_height:
                claim = {"available": False,
                         "reason": f"QSC claim opens at block "
                                   f"{t.qsc_unlock_height} (now {height})"}
            elif height is not None and height >= t.qsc_refund_height:
                claim = {"available": False,
                         "reason": "QSC claim window has closed"}
            elif swap is not None and swap.status != "open":
                claim = {"available": False,
                         "reason": f"{asset_label} lock is {swap.status}"}
            else:
                claim = {"available": True, "reason": ""}
        else:
            if not (m and m.eth_lock_tx):
                claim = {"available": False,
                         "reason": f"Waiting for the maker to lock {asset_label}"}
            elif swap is None:
                claim = {"available": True, "reason": ""}
            elif swap.status == "claimed":
                claim = {"available": False, "reason": "Already claimed"}
            elif swap.status != "open":
                claim = {"available": False,
                         "reason": f"{asset_label} swap is {swap.status}"}
            elif now >= int(swap.timeout):
                claim = {"available": False,
                         "reason": f"{asset_label} lock has timed out"}
            else:
                claim = {"available": True, "reason": ""}
        actions["claim"] = claim
        if t is None:
            refund = {"available": False, "reason": "No taker record"}
        elif status_t == "failed":
            # A failed record can still have a real ETH lock (for example
            # when recording it timed out). Let the taker get the funds back.
            if a_dir and swap is not None and swap.status == "open":
                deadline = int(swap.timeout)
                if now < deadline:
                    refund = {"available": False,
                              "reason": f"{asset_label} refund opens in "
                                        f"{int(deadline - now)}s"}
                else:
                    refund = {"available": True, "reason": ""}
            else:
                refund = {"available": False, "reason": "Swap failed"}
        elif status_t in ("complete", "refunded"):
            refund = {"available": False,
                      "reason": "Already complete" if status_t == "complete"
                      else "Swap was refunded"}
        elif a_dir:
            deadline = int(swap.timeout) if swap is not None \
                else int(t.eth_timeout)
            if swap is not None and swap.status == "claimed":
                refund = {"available": False,
                          "reason": f"{asset_label} already claimed by the maker"}
            elif swap is not None and swap.status == "refunded":
                refund = {"available": False,
                          "reason": f"{asset_label} already refunded"}
            elif now < deadline:
                refund = {"available": False,
                          "reason": f"{asset_label} refund opens in {int(deadline - now)}s"}
            else:
                refund = {"available": True, "reason": ""}
        elif height is None:
            refund = {"available": False, "reason": "QSC height unavailable"}
        elif height >= t.qsc_refund_height:
            refund = {"available": True, "reason": ""}
        else:
            refund = {"available": False,
                      "reason": f"QSC refund opens at block "
                                f"{t.qsc_refund_height} (now {height})"}
        actions["refund"] = refund
        if m is None:
            settle = {"available": False, "reason": "No maker position"}
        elif status_m in ("complete", "refunded"):
            settle = {"available": False, "reason": "Already settled"}
        else:
            settle = {"available": True, "reason": ""}
        actions["settle"] = settle
        return actions

    # ---- actions -----------------------------------------------------
    def _accept_locked(self, t, auto_accept=False):
        # Last line of defence before the maker locks real funds
        # (also covers orders created before the guard, and the
        # auto-accept worker). An empty secret_hex means the taker
        # supplied only hashlocks from the browser: the secret is
        # stored server-side only when the taker later claims, which
        # is after the maker has locked. Server-generated orders
        # carry secret_hex from creation and are genuinely linked.
        # trusted_hash_link=True below is only reached when the guard
        # above allowed it (test net, explicit mainnet opt-in, or a
        # server-generated secret).
        self._check_trusted_hash_link_allowed(
            browser_secret=not getattr(t, "secret_hex", ""))
        symbol, label, _dec = self._rec_asset(t)
        # Re-check the maker fees at accept time: balances can change after
        # the order was created, and the worker auto-accepts without a user.
        self._check_maker_can_settle(
            t.direction, getattr(t, "eth_token", NATIVE_TOKEN), label,
            t.amount_eth_wei, t.amount_qsc_shor, swap_id=t.id)
        buy, sell = self._asset_prices(symbol)
        if t.direction == "eth_to_qsc":
            m = self.maker.maker_lock_qsc(
                hash_eth_hex=t.hash_eth_hex, hash_qsc_hex=t.hash_qsc_hex,
                taker_eth=t.taker_eth, taker_qsc=t.taker_qsc,
                amount_eth_wei=t.amount_eth_wei,
                amount_qsc_shor=t.amount_qsc_shor,
                unlock_height=t.qsc_unlock_height,
                refund_height=t.qsc_refund_height,
                trusted_hash_link=True, expected_rate=buy,
                eth_lock_tx=t.eth_lock_tx, auto_accept=auto_accept)
            if (int(m.qsc_unlock_height) != int(t.qsc_unlock_height)
                    or int(m.qsc_refund_height) != int(t.qsc_refund_height)):
                # The maker moved the QSC window forward (the order waited
                # past its planned heights). Keep the taker record in sync
                # so claim and refund checks use the real lock heights.
                t.qsc_unlock_height = int(m.qsc_unlock_height)
                t.qsc_refund_height = int(m.qsc_refund_height)
                t.note("QSC lock window moved forward")
                self.taker.store.save(t)
            return m
        return self.maker.maker_lock_eth(
            t.hash_eth_hex, t.hash_qsc_hex, t.taker_eth, t.taker_qsc,
            t.amount_eth_wei, t.amount_qsc_shor, t.qsc_lock_tx,
            t.qsc_lock_record_b64,
            eth_token=getattr(t, "eth_token", NATIVE_TOKEN),
            trusted_hash_link=True, expected_rate=sell, auto_accept=auto_accept)

    @staticmethod
    def _tx_terms(rec) -> dict:
        """Agreed swap terms attached to a browser tx_request (H8).

        The page decodes the calldata / QSC transaction it is asked
        to sign and checks every field against these terms, the swap
        view, and the terms it captured locally when the user agreed
        the quote; a mismatch is refused before signing.
        """
        return {
            "direction": rec.direction,
            "amount_eth_wei": str(rec.amount_eth_wei),
            "amount_qsc_shor": str(rec.amount_qsc_shor),
            "eth_token": getattr(rec, "eth_token", NATIVE_TOKEN),
            "eth_asset": getattr(rec, "eth_asset", "ETH"),
            "taker_eth": rec.taker_eth, "maker_eth": rec.maker_eth,
            "taker_qsc": rec.taker_qsc, "maker_qsc": rec.maker_qsc,
            "hash_eth": rec.hash_eth_hex, "hash_qsc": rec.hash_qsc_hex,
            "eth_timeout": int(rec.eth_timeout),
            "qsc_unlock_height": int(rec.qsc_unlock_height),
            "qsc_refund_height": int(rec.qsc_refund_height),
        }

    def create_swap(self, body: dict, user=None) -> dict:
        if not isinstance(body, dict):
            raise ApiError("invalid request body", 400)
        if user is None and self.auth_on:
            # With login on, only a QSC wallet user may create a swap.
            # A password admin session has no wallet user, and falling
            # through here would lock funds from the server taker wallet.
            # (Login-off local mode keeps the server-wallet flow.)
            raise ApiError("log in with a QSC wallet to create a swap; "
                           "the password admin is read-only", 403)
        direction = body.get("direction")
        if direction not in ("eth_to_qsc", "qsc_to_eth"):
            raise ApiError("unknown swap direction")
        # Refuse before any quote/balance work and, crucially, before
        # the taker locks its leg: on mainnet a browser-secret order
        # would otherwise strand the taker's lock until its refund
        # timeout because the maker must not accept it (see
        # _accept_locked).
        if body.get("hash_eth") or body.get("hash_qsc"):
            self._check_trusted_hash_link_allowed(browser_secret=True)
        taker_eth = body.get("taker_eth")
        if taker_eth is not None:
            taker_eth = str(taker_eth).strip()
            if (len(taker_eth) != 42 or not taker_eth.startswith("0x")
                    or any(c not in HEX for c in taker_eth[2:])):
                raise ApiError("invalid taker_eth address")
            taker_eth = to_checksum_address(taker_eth)
        try:
            amount = _bounded_decimal(body.get("amount", ""))
        except (InvalidOperation, ValueError):
            raise ApiError("enter a valid amount")
        if not amount.is_finite() or amount <= 0:
            raise ApiError("amount must be greater than zero")
        s = self.settings
        qid = body.get("quote_id")
        if getattr(self.cfg, "require_quote_id", False) and not qid:
            # M6 mainnet: no unquoted swaps; the browser must carry
            # the live quote it was shown.
            raise ApiError(
                "quote_id is required on this network; refresh the "
                "page and try again", 409)
        if qid:
            q = self.quotes.get(str(qid))
            now = int(time.time())
            if (q is None or now >= int(q["expires_at"])
                    or q["terms"] != self._quote_terms()):
                raise ApiError("quote expired or price changed; refresh "
                               "the page and try again", 409)
        asset = str(body.get("eth_asset") or "").strip().upper()
        if not asset:
            asset = next(iter(self.cfg.eth_tokens), "")
        if asset == "ETH":
            raise ApiError("ETH swaps are not supported; use USDC or USDT")
        tok = self.cfg.token_by_symbol(asset)
        if tok is None:
            raise ApiError(f"{asset or 'That asset'} is not available on this network")
        token = tok.address
        asset_label = tok.display()
        decimals = tok.decimals
        min_units = tok.min_units
        if direction == "qsc_to_eth" and not self._maker_pool_ok(asset):
            raise ApiError(f"QSC → {asset_label} is disabled: the maker "
                           f"{asset_label} pool is below 1000 {asset_label}")
        buy_price, sell_price = (
            Decimal(str(x)) for x in self._asset_prices(asset))
        min_qsc = Decimal(str(s["min_qsc"]))
        max_qsc = Decimal(str(s["max_qsc"]))
        unit = Decimal(10) ** (-decimals)
        if direction == "eth_to_qsc":
            # The user pays stablecoin and buys QSC at the buy price.
            eth_amt = amount.quantize(unit, rounding=ROUND_DOWN)
            qsc_amt = (eth_amt / buy_price).quantize(
                ONE_SHOR, rounding=ROUND_DOWN)
        else:
            # The user sells QSC and receives stablecoin at the sell price.
            qsc_amt = amount.quantize(ONE_SHOR, rounding=ROUND_DOWN)
            eth_amt = (qsc_amt * sell_price).quantize(
                unit, rounding=ROUND_DOWN)
        if eth_amt <= 0 or qsc_amt <= 0:
            raise ApiError("amount is too small")
        if qsc_amt < min_qsc:
            raise ApiError(f"minimum swap is {_trim(min_qsc)} QSC")
        if qsc_amt > max_qsc:
            raise ApiError(f"maximum swap is {_trim(max_qsc)} QSC")
        eth_wei = int((eth_amt * (Decimal(10) ** decimals))
                      .to_integral_value(rounding=ROUND_DOWN))
        qsc_shor = qsc_to_shor(qsc_amt)
        if eth_wei < min_units:
            min_text = _trim(Decimal(min_units) /
                             (Decimal(10) ** decimals))
            raise ApiError(f"minimum {asset_label} amount is "
                           f"{min_text} {asset_label}")
        if qsc_shor < self.cfg.min_qsc_shor:
            raise ApiError("minimum QSC amount is "
                           f"{fmt_qsc_exact(self.cfg.min_qsc_shor)} QSC")
        if direction == "eth_to_qsc":
            payer = taker_eth or self.taker_eth.address
            try:
                payer_bal = int(self.eth.token_balance(token, payer))
            except Exception:
                payer_bal = None
            if payer_bal is not None and payer_bal < eth_wei:
                raise ApiError(f"your {asset_label} balance is too low "
                               "for this swap")
            # The taker needs ETH for the lock and for a possible refund.
            self._check_payer_eth_fee(
                self._eth_lock_fee(token, payer, eth_wei)
                + self._eth_settle_fee(), payer)
        else:
            payer_qsc = user["qsc"] if user else self.taker_qsc.address.hex()
            # The taker locks QSC and may refund it later: two QSC txs.
            need_qsc = qsc_shor + 2 * self._qsc_fee_bound()
            try:
                payer_bal = self.qsc.balance(bytes.fromhex(payer_qsc))
            except Exception:
                payer_bal = None
            if payer_bal is not None and payer_bal < need_qsc:
                raise ApiError("your QSC balance is too low for this swap")
            payer_eth = taker_eth or self.taker_eth.address
            self._check_payer_eth_fee(self._eth_settle_fee(), payer_eth)
        self._check_maker_can_settle(direction, token, asset_label, eth_wei,
                                     qsc_shor)
        # A browser taker can send only the two hashes of its secret, so the
        # server never sees the secret before the claim.
        sec_hashes = None
        h_eth = str(body.get("hash_eth") or "").strip().lower().removeprefix("0x")
        h_qsc = str(body.get("hash_qsc") or "").strip().lower().removeprefix("0x")
        if h_eth or h_qsc:
            # Hash rule at prepare height: SHA-256 (32 bytes) below
            # the Keccak-512 fork; Keccak-512 (64 bytes) from the
            # fork on at every later height. ETH always SHA-256.
            if (len(h_eth) != 64
                    or any(c not in HEX for c in h_eth + h_qsc)):
                raise ApiError("invalid swap secret hash")
            height = self._qsc_height()
            qsc_rule = (cfg_qsc_hash_rule(height, self.cfg)
                        if height is not None else "keccak512")
            if len(h_qsc) != (128 if qsc_rule == "keccak512" else 64):
                raise ApiError("invalid swap secret hash")
            sec_hashes = (h_eth, h_qsc)
        with self._create_lock:
            tx_req = None
            if user:
                if direction == "eth_to_qsc":
                    if not taker_eth:
                        raise ApiError("connect a browser ETH wallet first")
                    rec, req = self.taker.taker_prepare_eth_lock(
                        eth_wei, qsc_shor, self.maker_eth.address,
                        self.maker_qsc.address.hex(), taker_eth,
                        taker_qsc=user["qsc"], eth_token=token,
                        hashes=sec_hashes)
                    tx_req = {"kind": "lock_eth", "chain": "eth", **req}
                else:
                    if not taker_eth:
                        raise ApiError("connect a browser ETH wallet first")
                    rec, req = self.taker.taker_prepare_qsc_lock(
                        qsc_shor, eth_wei, self.maker_qsc.address.hex(),
                        self.maker_eth.address, user["qsc"], taker_eth,
                        user["pk"], user["scheme"], eth_token=token,
                        hashes=sec_hashes)
                    self._store_pending(rec.id, "lock_qsc", req)
                    tx_req = {"kind": "lock_qsc", "chain": "qsc", **req}
            elif direction == "eth_to_qsc":
                if taker_eth:
                    rec, req = self.taker.taker_prepare_eth_lock(
                        eth_wei, qsc_shor, self.maker_eth.address,
                        self.maker_qsc.address.hex(), taker_eth,
                        eth_token=token, hashes=sec_hashes)
                    tx_req = {"kind": "lock_eth", "chain": "eth", **req}
                else:
                    rec = self.taker.taker_lock_eth(
                        eth_wei, qsc_shor, self.maker_eth.address,
                        self.maker_qsc.address.hex(), eth_token=token)
            else:
                rec = self.taker.taker_lock_qsc(
                    qsc_shor, eth_wei, self.maker_qsc.address.hex(),
                    self.maker_eth.address, taker_eth=taker_eth,
                    eth_token=token)
            m = self._load(self.maker.store, rec.id)
        view = self._view(rec, m, time.time(), self._qsc_height())
        if tx_req is not None:
            tx_req["terms"] = self._tx_terms(rec)
            view["tx_request"] = tx_req
        return view

    def accept(self, swap_id: str) -> dict:
        with self._swap_lock(swap_id):
            t = self._load(self.taker.store, swap_id)
            if t is None:
                raise ApiError("taker order not found", 404)
            m = self._load(self.maker.store, swap_id)
            if m is not None:
                raise ApiError("order already accepted")
            if t.status in ("complete", "refunded", "failed"):
                raise ApiError("swap is already finished")
            if not self._taker_has_lock(t):
                raise ApiError("waiting for the taker to lock funds")
            m = self._accept_locked(t)
            t = self._load(self.taker.store, swap_id)
        return self._view(t, m, time.time(), self._qsc_height())

    def claim(self, swap_id: str, user=None, body=None) -> dict:
        if body is not None and not isinstance(body, dict):
            raise ApiError("invalid request body", 400)
        secret = str((body or {}).get("secret") or "").strip()
        if len(secret) > 128:  # a 32-byte secret is 64 hex chars
            raise ApiError("invalid swap secret", 400)
        with self._swap_lock(swap_id):
            t = self._load(self.taker.store, swap_id)
            if t is None:
                raise ApiError("swap not found", 404)
            if not self._owns(t, user):
                raise ApiError("this swap belongs to another wallet", 403)
            asset_label = self._rec_asset(t)[1]
            m = self._load(self.maker.store, swap_id)
            tx_req = None
            if t.status in ("complete", "refunded", "failed"):
                raise ApiError("swap is already finished")
            if t.direction == "eth_to_qsc":
                if m is None or not m.qsc_lock_tx:
                    raise ApiError("the maker has not locked QSC yet")
                if t.qsc_claim_tx:
                    raise ApiError("QSC is already claimed")
                if self._browser_qsc(t):
                    if user is None:
                        raise ApiError("log in with the QSC wallet that owns "
                                       "this swap", 403)
                    req = self.taker.taker_prepare_qsc_claim(
                        t, m.qsc_lock_tx, m.qsc_lock_record_b64,
                        user["pk"], user["scheme"], secret_hex=secret)
                    self._store_pending(swap_id, "claim_qsc", req)
                    tx_req = {"kind": "claim_qsc", "chain": "qsc", **req}
                else:
                    self.taker.taker_claim_qsc(t, m.qsc_lock_tx,
                                               m.qsc_lock_record_b64)
            elif self._browser_taker(t):
                if m is None or not m.eth_lock_tx:
                    raise ApiError(
                        f"the maker has not locked {asset_label} yet")
                swap = self._eth_swap(t.hash_eth_hex)
                if swap is None:
                    raise ApiError(f"{asset_label} swap not found")
                if swap.status == "claimed":
                    raise ApiError(f"{asset_label} is already claimed")
                if swap.status != "open":
                    raise ApiError(f"{asset_label} swap is {swap.status}")
                if time.time() >= int(swap.timeout):
                    raise ApiError(f"{asset_label} lock has timed out")
                req = self.taker.taker_prepare_eth_claim(t, secret_hex=secret)
                tx_req = {"kind": "claim_eth", "chain": "eth", **req}
            else:
                self.taker.taker_claim_eth(t)
            t = self._load(self.taker.store, swap_id)
            m = self._load(self.maker.store, swap_id)
        view = self._view(t, m, time.time(), self._qsc_height())
        if tx_req is not None:
            tx_req["terms"] = self._tx_terms(t)
            view["tx_request"] = tx_req
        return view

    def refund(self, swap_id: str, user=None) -> dict:
        with self._swap_lock(swap_id):
            t = self._load(self.taker.store, swap_id)
            if t is None:
                raise ApiError("swap not found", 404)
            if not self._owns(t, user):
                raise ApiError("this swap belongs to another wallet", 403)
            asset_label = self._rec_asset(t)[1]
            tx_req = None
            if t.direction == "eth_to_qsc":
                if self._browser_taker(t):
                    swap = self._eth_swap(t.hash_eth_hex)
                    if swap is None:
                        raise ApiError(f"{asset_label} swap not found")
                    if swap.status == "claimed":
                        raise ApiError(
                            f"{asset_label} already claimed by the maker")
                    if swap.status == "refunded":
                        raise ApiError(f"{asset_label} already refunded")
                    if swap.status != "open":
                        raise ApiError(f"{asset_label} swap is {swap.status}")
                    if not self.taker._eth_refund_ready(swap):
                        raise ApiError(
                            f"{asset_label} refund timeout not reached")
                    req = self.taker.taker_prepare_eth_refund(t)
                    tx_req = {"kind": "refund_eth", "chain": "eth", **req}
                else:
                    self.taker.taker_refund_eth(t)
            else:
                if self._browser_qsc(t):
                    if user is None:
                        raise ApiError("log in with the QSC wallet that owns "
                                       "this swap", 403)
                    req = self.taker.taker_prepare_qsc_refund(
                        t, user["pk"], user["scheme"])
                    self._store_pending(swap_id, "refund_qsc", req)
                    tx_req = {"kind": "refund_qsc", "chain": "qsc", **req}
                else:
                    self.taker.taker_refund_qsc(t)
            t = self._load(self.taker.store, swap_id)
            m = self._load(self.maker.store, swap_id)
        view = self._view(t, m, time.time(), self._qsc_height())
        if tx_req is not None:
            tx_req["terms"] = self._tx_terms(t)
            view["tx_request"] = tx_req
        return view

    def _check_submitted_owner(self, swap_id: str, user) -> None:
        with self._swap_lock(swap_id):
            t = self._load(self.taker.store, swap_id)
            if t is None:
                raise ApiError("swap not found", 404)
            if not self._owns(t, user):
                raise ApiError("this swap belongs to another wallet", 403)

    def _wait_for_eth_receipt(self, tx: str) -> None:
        # Only a few waits may run at once, so a logged-in user cannot take
        # all gunicorn threads with pending transaction hashes.
        if not self._chain_wait_slots.acquire(blocking=False):
            raise ApiError("too many transactions are waiting for "
                           "confirmation; try again", 429)
        try:
            # Only wait for the tx to be mined here. Mainnet waits for many
            # confirmations before settlement, and that takes longer than
            # the browser waits for this reply.
            self.eth.wait_receipt(tx, timeout=60.0, confirmations=1)
        except TimeoutError:
            raise ApiError("transaction is not confirmed yet; try again",
                           409)
        except Exception:
            log.exception("ETH receipt wait failed")
            raise ApiError("ETH transaction failed")
        finally:
            self._chain_wait_slots.release()

    def _submit_signed_qsc(self, pending: dict, sig: str):
        if not self._chain_wait_slots.acquire(blocking=False):
            raise ApiError("too many transactions are waiting for "
                           "confirmation; try again", 429)
        try:
            # A browser QSC tx only needs one confirmed block to be
            # recorded. The maker waits for more confirmations itself. A
            # full confirmation wait would hold the reply for minutes and
            # make the page look stuck.
            return self.qsc.submit_signed(pending["tx"], sig,
                                          confirmations=1)
        except Exception:
            # Keep the pending request so a bad signature can be retried.
            log.exception("QSC submit failed")
            raise ApiError("QSC transaction failed")
        finally:
            self._chain_wait_slots.release()

    def submitted(self, swap_id: str, body: dict, user=None) -> dict:
        """Record a transaction sent by the taker's browser wallet.

        Network waits run outside the swap lock so one user cannot block the
        app, and only a few waits run at the same time.
        """
        if not isinstance(body, dict):
            raise ApiError("invalid request body", 400)
        kind = body.get("kind")
        if kind not in ("lock_eth", "claim_eth", "refund_eth",
                        "lock_qsc", "claim_qsc", "refund_qsc"):
            raise ApiError("unknown transaction kind")
        if kind.endswith("_eth"):
            tx = str(body.get("tx") or "")
            if (len(tx) != 66 or not tx.startswith("0x")
                    or any(c not in HEX for c in tx[2:])):
                raise ApiError("invalid transaction hash")
            self._check_submitted_owner(swap_id, user)
            self._wait_for_eth_receipt(tx)
            with self._swap_lock(swap_id):
                t = self._load(self.taker.store, swap_id)
                if t is None:
                    raise ApiError("swap not found", 404)
                if not self._owns(t, user):
                    raise ApiError("this swap belongs to another wallet", 403)
                if kind == "lock_eth":
                    self.taker.taker_mark_eth_lock(t, tx)
                elif kind == "claim_eth":
                    self.taker.taker_mark_eth_claim(t, tx)
                else:
                    self.taker.taker_mark_eth_refund(t, tx)
                m = self._load(self.maker.store, swap_id)
            return self._view(t, m, time.time(), self._qsc_height())
        sig = str(body.get("signature") or "").removeprefix("0x")
        if not sig or len(sig) > 131072 or any(c not in HEX for c in sig):
            raise ApiError("invalid transaction signature")
        with self._swap_lock(swap_id):
            t = self._load(self.taker.store, swap_id)
            if t is None:
                raise ApiError("swap not found", 404)
            if not self._owns(t, user):
                raise ApiError("this swap belongs to another wallet", 403)
            pending = self._peek_pending(swap_id, kind)
        txhash, tx = self._submit_signed_qsc(pending, sig)
        with self._swap_lock(swap_id):
            # Check ownership again after the wait, like the ETH branch.
            t = self._load(self.taker.store, swap_id)
            if t is None:
                raise ApiError("swap not found", 404)
            if not self._owns(t, user):
                raise ApiError("this swap belongs to another wallet", 403)
            if kind == "lock_qsc":
                lock_id, rec_b64 = self.qsc.lock_record_from_tx(tx)
                self.taker.taker_mark_qsc_lock(t, lock_id, rec_b64)
                self._pop_pending(swap_id, kind)
            elif kind == "claim_qsc":
                t = self.taker.taker_mark_qsc_claim(t, txhash)
                if t.status == "complete":
                    self._pop_pending(swap_id, kind)
                # else pending_confirmation: keep the pending file
                # so the worker re-marks at confirmation depth (M3).
            else:
                t = self.taker.taker_mark_qsc_refund(t, txhash)
                if t.status == "refunded":
                    self._pop_pending(swap_id, kind)
            m = self._load(self.maker.store, swap_id)
        return self._view(t, m, time.time(), self._qsc_height())

    def cancel(self, swap_id: str, user=None) -> dict:
        """Mark a taker order failed when its lock was never sent."""
        with self._swap_lock(swap_id):
            t = self._load(self.taker.store, swap_id)
            if t is None:
                raise ApiError("swap not found", 404)
            if not self._owns(t, user):
                raise ApiError("this swap belongs to another wallet", 403)
            m = self._load(self.maker.store, swap_id)
            if t.status in ("complete", "refunded", "failed"):
                raise ApiError("swap is already finished")
            if m is not None or self._taker_has_lock(t):
                raise ApiError("funds are already locked; "
                               "the swap cannot be cancelled")
            if t.direction == "eth_to_qsc" and self._browser_taker(t):
                swap = self._eth_swap(t.hash_eth_hex)
                if swap is not None and swap.status != "none":
                    raise ApiError("funds are already locked; "
                                   "the swap cannot be cancelled", 409)
            t.status = "failed"
            t.note("cancelled before lock")
            self.taker.store.save(t)
        return self._view(t, m, time.time(), self._qsc_height())

    def settle(self, swap_id: str) -> dict:
        with self._swap_lock(swap_id):
            m = self._load(self.maker.store, swap_id)
            if m is None:
                raise ApiError("maker position not found", 404)
            if m.direction == "eth_to_qsc":
                self.maker.maker_settle_a(m)
            else:
                self.maker.maker_settle_b(m)
            t = self._load(self.taker.store, swap_id)
            m = self._load(self.maker.store, swap_id)
        return self._view(t, m, time.time(), self._qsc_height())

    def dev_fund(self) -> dict:
        if self.devnet_dir is None:
            raise ApiError("devnet faucet is not enabled")
        if not isinstance(self.qsc, QscChain):
            raise ApiError("devnet faucet needs a real QSC node")
        from qsc.crypto.slhdsa import KeyPair
        vdata = json.loads(
            (self.devnet_dir / "pos-validator.json").read_text())
        validator = KeyPair.from_keys(
            bytes.fromhex(vdata["public_key"]),
            bytes.fromhex(vdata["secret_key"]), vdata["algorithm"])
        result = {"qsc": [], "eth": []}
        with self._create_lock:
            for name, key in (("taker", self.taker_qsc),
                              ("maker", self.maker_qsc)):
                bal = self.qsc.balance(key.address)
                if bal < 20 * SHOR_PER_QSC:
                    txid = self.qsc.transfer(validator, key.address,
                                             50 * SHOR_PER_QSC)
                    result["qsc"].append({"wallet": name, "tx": txid})
            for name, key in (("taker", self.taker_eth),
                              ("maker", self.maker_eth)):
                try:
                    bal = self.eth.balance(key.address)
                except Exception:
                    bal = 0
                if bal < 10 ** 18:
                    try:
                        self.eth.rpc("anvil_setBalance",
                                     [key.address, hex(10 ** 19)])
                        result["eth"].append({"wallet": name, "amount": "10"})
                    except Exception as exc:
                        result["eth"].append({"wallet": name,
                                              "error": str(exc)})
        return result

    # ---- background maker worker ------------------------------------
    def _pending_path(self, swap_id: str, kind: str) -> Path:
        return self.state_dir / "pending" / f"{swap_id}-{kind}.json"

    def _store_pending(self, swap_id: str, kind: str, req: dict) -> None:
        # Persist pending browser requests next to the swap records so a
        # server restart during signing or confirmation loses nothing.
        path = self._pending_path(swap_id, kind)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"tx": req["tx"], "at": time.time()}))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)

    def _pending_exists(self, swap_id: str, kind: str) -> bool:
        return self._pending_path(swap_id, kind).exists()

    def _peek_pending(self, swap_id: str, kind: str,
                      max_age: float = 900):
        path = self._pending_path(swap_id, kind)
        try:
            item = json.loads(path.read_text())
        except (FileNotFoundError, ValueError):
            raise ApiError("transaction request expired; try again")
        if time.time() - float(item.get("at", 0)) > max_age:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            raise ApiError("transaction request expired; try again")
        return item

    def _pop_pending(self, swap_id: str, kind: str, max_age: float = 900):
        item = self._peek_pending(swap_id, kind, max_age)
        try:
            self._pending_path(swap_id, kind).unlink()
        except FileNotFoundError:
            pass
        return item

    # ---- background maker worker ------------------------------------
    def _worker_cycle(self) -> None:
        """Process open swaps one by one, without the global lock.

        Each swap takes only its own lock, so a slow chain call for one
        swap cannot block API calls or the other swaps.
        """
        if self.settings.get("auto_accept"):
            for t0 in self.taker.store.list():
                with self._swap_lock(t0.id):
                    t = self._load(self.taker.store, t0.id)
                    if t is None or t.status in (
                            "complete", "refunded", "failed"):
                        continue
                    if self._load(self.maker.store, t.id) is not None:
                        continue
                    if not self._taker_has_lock(t):
                        continue
                    if t.direction == "eth_to_qsc" and \
                            time.time() >= int(t.eth_timeout):
                        # The ETH lock expired; only the taker can refund now.
                        continue
                    try:
                        self._accept_locked(t, auto_accept=True)
                        log.info("auto-accepted swap %s", t.id[:12])
                    except Exception as exc:
                        log.warning("auto-accept %s failed: %s",
                                    t.id[:12], exc)
        # Recover ETH locks that exist on chain but are missing in a record.
        for t0 in self.taker.store.list():
            if t0.direction != "eth_to_qsc":
                continue
            if t0.eth_lock_tx and not t0.eth_lock_raw:
                continue
            if t0.status != "failed" and not t0.eth_lock_tx:
                continue
            with self._swap_lock(t0.id):
                t = self._load(self.taker.store, t0.id)
                if t is None or t.direction != "eth_to_qsc":
                    continue
                if t.eth_lock_tx and not t.eth_lock_raw:
                    continue
                if t.status != "failed" and not t.eth_lock_tx:
                    continue
                self._recover_eth_lock(t, self.taker, self.taker.store,
                                       t.taker_eth)
        # Recover QSC locks that the taker sent but whose reply was lost.
        for t0 in self.taker.store.list():
            if (t0.direction != "qsc_to_eth" or t0.qsc_lock_tx
                    or not t0.qsc_lock_unconfirmed
                    or t0.status in ("complete", "refunded", "failed")):
                continue
            with self._swap_lock(t0.id):
                t = self._load(self.taker.store, t0.id)
                if (t is None or t.direction != "qsc_to_eth"
                        or t.qsc_lock_tx or not t.qsc_lock_unconfirmed
                        or t.status in ("complete", "refunded", "failed")):
                    continue
                self._recover_taker_qsc_lock(t)
        # Recover taker QSC claims and refunds that landed but were not
        # recorded (for example a server restart while the reply waited).
        for t0 in self.taker.store.list():
            if (t0.status in ("complete", "refunded", "failed")
                    or not t0.qsc_lock_tx or not t0.qsc_lock_record_b64):
                continue
            want_claim = (t0.direction == "eth_to_qsc"
                          and (self._pending_exists(t0.id, "claim_qsc")
                               or (t0.qsc_claim_tx
                                   and t0.settle_state
                                   == "pending_confirmation")))
            want_refund = (t0.direction == "qsc_to_eth"
                           and (self._pending_exists(t0.id, "refund_qsc")
                                or (t0.qsc_refund_tx
                                    and t0.settle_state
                                    == "pending_confirmation")))
            if not (want_claim or want_refund):
                continue
            with self._swap_lock(t0.id):
                t = self._load(self.taker.store, t0.id)
                if t is None or t.status in (
                        "complete", "refunded", "failed"):
                    continue
                self._recover_taker_qsc_spend(t)
        # Re-mark taker ETH claims/refunds that were verified but
        # shallow when submitted, once they reach depth (M3/M4).
        for t0 in self.taker.store.list():
            if t0.status in ("complete", "refunded", "failed"):
                continue
            if t0.settle_state != "pending_confirmation":
                continue
            if not (t0.eth_claim_tx or t0.eth_refund_tx):
                continue
            with self._swap_lock(t0.id):
                t = self._load(self.taker.store, t0.id)
                if t is None or t.status in (
                        "complete", "refunded", "failed"):
                    continue
                try:
                    if t.eth_claim_tx:
                        self.taker.taker_mark_eth_claim(
                            t, t.eth_claim_tx)
                    elif t.eth_refund_tx:
                        self.taker.taker_mark_eth_refund(
                            t, t.eth_refund_tx)
                except Exception as exc:
                    log.warning("eth settle re-mark %s failed: %s",
                                t.id[:12], exc)
        for m0 in self.maker.store.list():
            if m0.status in ("complete", "refunded") and \
                    not m0.settle_state:
                continue
            with self._swap_lock(m0.id):
                m = self._load(self.maker.store, m0.id)
                if m is None or (m.status in ("complete", "refunded")
                                 and not m.settle_state):
                    continue
                if m.status in ("complete", "refunded"):
                    # Terminal but flagged (e.g. claimed leg, refunded
                    # counterleg): surface it, do not settle again.
                    log.warning(
                        "maker swap %s needs attention: %s",
                        m.id[:12], m.settle_alert)
                    continue
                if (m.direction == "qsc_to_eth"
                        and (not m.eth_lock_tx or m.eth_lock_raw)):
                    self._recover_eth_lock(m, self.maker, self.maker.store,
                                           m.maker_eth)
                    m = self._load(self.maker.store, m.id) or m
                if (m.direction == "eth_to_qsc" and not m.qsc_lock_tx
                        and not self._recover_qsc_lock(m)):
                    continue
                if (m.direction == "eth_to_qsc" and m.qsc_lock_tx
                        and not m.gas_topup_tx and not m.gas_topup_skipped):
                    self._ensure_gas_topup(m)
                    m = self._load(self.maker.store, m.id) or m
                try:
                    if m.direction == "eth_to_qsc":
                        m = self.maker.maker_settle_a(m)
                    else:
                        m = self.maker.maker_settle_b(m)
                    if m.settle_state in (
                            "needs_attention", "unknown_at_refund",
                            "claimed_no_secret"):
                        log.warning(
                            "maker swap %s needs attention "
                            "(attempts %s): %s",
                            m.id[:12], m.settle_attempts,
                            m.settle_alert)
                except Exception as exc:
                    log.warning("auto-settle %s failed: %s", m.id[:12], exc)

    def _recover_eth_lock(self, r, engine, store, initiator: str) -> bool:
        """Record an ETH lock that exists on chain but not in the record.

        Covers the taker lock (browser or server key) and the maker lock.
        If the signed raw tx is saved and the lock is not on chain, send it
        again before a block scan. Attempts are rate-limited per record.
        """
        now = int(time.time())
        if now - int(r.eth_lock_checked_at or 0) < 60:
            return False
        r.eth_lock_checked_at = now
        store.save(r)
        swap = self._eth_swap(r.hash_eth_hex)
        if swap is not None and swap.status == "none":
            swap = None
        if swap is not None and swap.initiator.lower() != initiator.lower():
            return False
        tx = r.eth_lock_tx
        if swap is None:
            if (r.eth_lock_raw
                    and now - int(r.eth_lock_rebroadcast_at or 0) >= 60):
                r.eth_lock_rebroadcast_at = now
                store.save(r)
                resend = getattr(self.eth, "resend_raw", None)
                if resend is not None:
                    try:
                        resend(r.eth_lock_raw)
                    except Exception as exc:
                        log.warning("eth rebroadcast %s failed: %s",
                                    r.id[:12], exc)
                swap = self._eth_swap(r.hash_eth_hex)
                if swap is not None and swap.status == "none":
                    swap = None
        if not tx:
            finder = getattr(self.eth, "find_lock_tx", None)
            if finder is not None:
                # Only the blocks since the order was made can hold its lock.
                # A wide scan is slow and blocks the worker for every swap.
                block_seconds = max(
                    1, int(getattr(self.eth, "BLOCK_SECONDS", 12)))
                scan = max(1, int((now - int(r.created_at or now))
                                  / block_seconds) + 4)
                try:
                    try:
                        tx = finder(r.hash_eth_hex, scan_blocks=scan)
                    except TypeError:
                        tx = finder(r.hash_eth_hex)
                except Exception as exc:
                    log.warning("lock lookup %s failed: %s", r.id[:12], exc)
                    return False
        if swap is None or not tx:
            return False
        if r.eth_lock_tx and not r.eth_lock_raw:
            return False
        try:
            if engine is self.maker:
                self.maker.maker_mark_eth_lock(r, tx)
            else:
                if r.status == "failed":
                    r.status = "open"
                    r.note("lock found on chain")
                self.taker.taker_mark_eth_lock(r, tx)
            log.info("found ETH lock for swap %s", r.id[:12])
            return True
        except Exception as exc:
            log.warning("lock recovery %s failed: %s", r.id[:12], exc)
            return False

    def _recover_taker_qsc_lock(self, t) -> bool:
        """Record a taker QSC lock that landed after a lost reply."""
        finder = getattr(self.qsc, "find_create_lock_tx", None)
        if finder is None:
            return False
        try:
            found = finder(bytes.fromhex(t.taker_qsc),
                           bytes.fromhex(t.maker_qsc),
                           int(t.amount_qsc_shor),
                           bytes.fromhex(t.hash_qsc_hex))
        except Exception as exc:
            log.warning("qsc lock lookup %s failed: %s", t.id[:12], exc)
            return False
        if not found:
            return False
        lock_id, rec = found
        try:
            t.qsc_lock_tx = lock_id
            t.qsc_lock_record_b64 = rec
            t.qsc_lock_unconfirmed = False
            t.note("qsc lock found on chain")
            self.taker.store.save(t)
        except Exception as exc:
            log.warning("taker qsc lock recovery %s failed: %s",
                        t.id[:12], exc)
            return False
        log.info("found taker QSC lock for swap %s", t.id[:12])
        return True

    def _ensure_gas_topup(self, m) -> None:
        """Retry a missing QSC gas top-up while the claim window is open."""
        height = self._qsc_height()
        if height is None or height >= int(m.qsc_refund_height):
            return
        if getattr(self.cfg, "gas_topup_delay_until_unlock", False) and \
                height < int(m.qsc_unlock_height):
            return
        taker = bytes.fromhex(m.taker_qsc)
        amount = self.maker.qsc_claim_topup_checked(m.taker_qsc)
        if amount is None:
            return  # unverifiable: defer, do not pay unconditionally
        if amount <= 0:
            m.gas_topup_skipped = True
            m.note("taker has enough QSC for the claim fee")
            self.maker.store.save(m)
            return
        try:
            tx = self.qsc.transfer(self.maker_qsc, taker, amount)
        except Exception as exc:
            log.warning("gas top-up %s failed: %s", m.id[:12], exc)
            return
        m.gas_topup_tx = tx
        m.note("qsc gas top-up sent")
        self.maker.store.save(m)

    def _recover_taker_qsc_spend(self, t) -> bool:
        """Record a taker QSC claim/refund that is already on chain.

        Goes through the verified mark path (M3): contents, height
        window and confirmation depth are checked; a shallow spend
        stays pending_confirmation and is retried by the worker.
        """
        want = "claimed" if t.direction == "eth_to_qsc" else "refunded"
        kind = "claim_qsc" if want == "claimed" else "refund_qsc"
        tx_hash = t.qsc_claim_tx if want == "claimed" else t.qsc_refund_tx
        if not tx_hash:
            try:
                info = self.qsc.lock_status(
                    t.qsc_lock_tx, from_height=1,
                    record_b64=t.qsc_lock_record_b64)
            except Exception:
                return False
            if info.status != want or not info.tx_hash:
                return False
            tx_hash = info.tx_hash
        try:
            if want == "claimed":
                t = self.taker.taker_mark_qsc_claim(t, tx_hash)
            else:
                t = self.taker.taker_mark_qsc_refund(t, tx_hash)
        except Exception as exc:
            log.warning("qsc spend recovery %s failed: %s",
                        t.id[:12], exc)
            return False
        if t.status not in ("complete", "refunded"):
            return False  # pending depth; pending file kept for retry
        try:
            self._pending_path(t.id, kind).unlink()
        except FileNotFoundError:
            pass
        log.info("found QSC %s for swap %s", kind, t.id[:12])
        return True

    def _recover_qsc_lock(self, m) -> bool:
        """Record a maker QSC lock that landed after the reply was lost."""
        finder = getattr(self.qsc, "find_create_lock_tx", None)
        if finder is None:
            return False
        try:
            found = finder(bytes.fromhex(m.maker_qsc),
                           bytes.fromhex(m.taker_qsc),
                           int(m.amount_qsc_shor),
                           bytes.fromhex(m.hash_qsc_hex))
        except Exception as exc:
            log.warning("qsc lock lookup %s failed: %s", m.id[:12], exc)
            return False
        if not found:
            return False
        lock_id, rec = found
        m.qsc_lock_tx = lock_id
        m.qsc_lock_record_b64 = rec
        m.note("qsc lock found on chain")
        self.maker.store.save(m)
        t = self._load(self.taker.store, m.id)
        if t is not None and (int(t.qsc_unlock_height) != int(m.qsc_unlock_height)
                              or int(t.qsc_refund_height) != int(m.qsc_refund_height)):
            t.qsc_unlock_height = int(m.qsc_unlock_height)
            t.qsc_refund_height = int(m.qsc_refund_height)
            t.note("QSC lock window moved forward")
            self.taker.store.save(t)
        log.info("found QSC lock for swap %s", m.id[:12])
        return True

    def start_worker(self, interval: float = 2.0) -> None:
        def loop():
            while True:
                try:
                    self._worker_cycle()
                except Exception as exc:
                    log.warning("worker error: %s", exc)
                time.sleep(interval)
        threading.Thread(target=loop, daemon=True, name="swap-worker").start()


def _session_secret(state_dir, provided=None) -> str:
    if provided:
        return provided
    path = Path(state_dir) / "session_secret"
    if path.exists():
        return path.read_text().strip()
    value = secrets.token_hex(32)
    path.write_text(value)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


def _wallet_identity(body: dict) -> dict:
    pk_hex = str(body.get("pk") or "").removeprefix("0x").strip().lower()
    if len(pk_hex) > 16384:  # M14: PQ public keys are a few KB at most
        raise ApiError("invalid QSC public key")
    addr_in = str(body.get("address") or "").strip()
    if not pk_hex:
        raise ApiError("public key is required")
    try:
        pk = bytes.fromhex(pk_hex)
    except ValueError:
        raise ApiError("invalid QSC public key")
    scheme = scheme_from_public_key(pk)
    if scheme is None:
        raise ApiError("unsupported QSC public key")
    try:
        if addr_in:
            if addr_in[:1] in ("Q", "q"):
                addr = address_from_string("Q" + addr_in[1:])
            else:
                addr = bytes.fromhex(addr_in.removeprefix("0x"))
        else:
            addr = address_from_pk(pk)
    except (ValueError, TypeError):
        raise ApiError("invalid QSC address or public key")
    if address_from_pk(pk) != addr:
        raise ApiError("address does not match the public key")
    return {"qsc": addr.hex(), "pk": pk_hex, "scheme": scheme,
            "qaddress": address_to_string(addr)}


def create_app(cfg, state_dir, taker_qsc, taker_eth, maker_qsc, maker_eth,
               *, qsc=None, eth=None, settings=None, devnet_dir=None,
               start_worker=True, worker_interval=2.0, password=None,
               session_secret=None, cookie_secure=False, require_login=True,
               allow_trusted_hash_link=None, admin_origin=None,
               require_admin_origin=None, require_vendor_manifest=None,
               web_dir=None):
    # Fail closed before touching any state: a weak/default admin
    # password must not run at all. Unset disables password login.
    password = _validate_admin_password(password)
    if _is_production_profile(cfg) and not cookie_secure:
        # H11: on mainnet the wallet page itself must not be
        # MITM-able over plain HTTP. A Secure session cookie is the
        # operator's declaration that the app is behind HTTPS (see
        # deploy/nginx-qsc-swap.conf); without it, refuse to start
        # rather than serve a mainnet wallet insecurely. Sepolia and
        # devnet development over http://127.0.0.1 is unaffected.
        raise ValueError(
            "mainnet requires HTTPS: set QSC_SWAP_COOKIE_SECURE=1 "
            "(and serve the app behind TLS, see "
            "deploy/nginx-qsc-swap.conf); refusing to start a "
            "mainnet wallet with an insecure session cookie")
    # M16: mainnet placeholders fail closed at startup. The shipped
    # mainnet profile points at qsc-node.example.com and a public
    # RPC; running real funds against either is never intended.
    placeholder_problems = _mainnet_placeholder_problems(cfg)
    if placeholder_problems:
        raise ValueError(
            "mainnet config is not ready: "
            + "; ".join(placeholder_problems))
    # M15: maker-desk origin separation. With an admin origin set,
    # maker-only actions are refused on every other origin, so the
    # maker key is only ever unlocked on the admin origin (separate
    # subdomain or loopback port behind its own proxy/auth). Without
    # one the desk shares the public taker origin: warn at startup
    # (and again on maker login), or refuse when the operator set
    # QSC_SWAP_REQUIRE_ADMIN_ORIGIN=1.
    if admin_origin is None:
        admin_origin = os.environ.get(ADMIN_ORIGIN_ENV)
    admin_origin = _normalize_admin_origin(admin_origin)
    if require_admin_origin is None:
        require_admin_origin = (
            os.environ.get(REQUIRE_ADMIN_ORIGIN_ENV) == "1")
    if require_admin_origin and not admin_origin:
        raise ValueError(
            f"{REQUIRE_ADMIN_ORIGIN_ENV}=1 but {ADMIN_ORIGIN_ENV} is "
            "not set; refusing to serve the maker desk on the "
            "public origin (see docs/MAKER_DESK.md)")
    if not admin_origin:
        log.warning(
            "*** WARNING: %s is not set: the maker desk shares the "
            "public taker origin, so unlocking the maker key there "
            "exposes it to any XSS/vendor compromise on that origin "
            "(review M15). Set %s to a separate admin origin (or "
            "http://127.0.0.1:<port> behind SSH/VPN) for production; "
            "see docs/MAKER_DESK.md ***",
            ADMIN_ORIGIN_ENV, ADMIN_ORIGIN_ENV)
    # H9: vendor bundle integrity. A present manifest is always
    # verified; QSC_SWAP_REQUIRE_VENDOR_MANIFEST=1 also refuses a
    # missing/empty one (fail-closed deployment option).
    web_root = Path(web_dir) if web_dir else WEB_DIR
    if require_vendor_manifest is None:
        require_vendor_manifest = (
            os.environ.get(REQUIRE_VENDOR_MANIFEST_ENV) == "1")
    vendor_problems = vendor_manifest_problems(
        web_root, require=bool(require_vendor_manifest))
    if vendor_problems:
        raise ValueError(
            "vendor JS integrity check failed: "
            + "; ".join(vendor_problems))
    if _load_vendor_manifest(web_root) is None:
        log.warning(
            "no %s: vendored JS under web/vendor/ is not pinned by "
            "hash (review H9); generate it with "
            "scripts/vendor_manifest.py and set %s=1 in production "
            "(see docs/VENDOR.md)",
            VENDOR_MANIFEST_NAME, REQUIRE_VENDOR_MANIFEST_ENV)
    core = SwapApp(cfg, state_dir, taker_qsc, taker_eth, maker_qsc, maker_eth,
                   qsc=qsc, eth=eth, settings=settings, devnet_dir=devnet_dir,
                   allow_trusted_hash_link=allow_trusted_hash_link)
    # M11: bind persisted admin sessions to this password; a changed
    # or removed password revokes every previously issued cookie.
    core.set_admin_password(password)
    app = Flask(__name__, static_folder=None)
    app.config["JSON_SORT_KEYS"] = False
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    app.extensions["qsc_swap"] = core
    app.secret_key = _session_secret(state_dir, session_secret)
    app.config.update(SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=bool(cookie_secure),
                      # Cookie lifetime matches the server-side
                      # absolute session cap (M11); the server-side
                      # record is what actually enforces it.
                      PERMANENT_SESSION_LIFETIME=core.SESSION_ABSOLUTE_TTL)
    auth_on = bool(require_login)
    core.auth_on = auth_on
    core.admin_origin = admin_origin
    core.web_dir = web_root
    app.config["QSC_SWAP_ADMIN_ORIGIN"] = admin_origin

    # The Android MetaMask in-app browser does not send the session cookie on
    # some requests. The QSC login also returns a token in the login reply;
    # the page sends it in this header, and the cookie stays as a fallback.
    SESSION_HEADER = "X-QSwap-Session"

    def _header_sid():
        token = (request.headers.get(SESSION_HEADER) or "").strip()
        return token if token and core.get_session(token) else None

    def current_user():
        sid = _header_sid()
        if sid:
            return core.get_session(sid)
        sid = session.get("sid")
        if not sid or session.get("login_kind") != "qsc":
            return None
        return core.get_session(sid)

    def is_admin():
        """True only for a live password login: a read-only viewer.

        M11: the signed cookie alone is not enough; it must name a
        server-side admin session that has not been revoked (logout,
        password change) or hit the idle/absolute expiry.
        """
        return (bool(session.get("auth"))
                and session.get("login_kind") == "password"
                and session.get("role") == "admin"
                and core.check_admin_session(session.get("admin_sid")))

    def _admin_read_only():
        """403 for password-admin writes, or None for other sessions.

        Every action that can spend a server wallet (creating a swap,
        accept/settle from the maker wallet, claim/refund/cancel/submit
        for the taker, settings that reprice the maker, dev funding)
        goes through this check; the admin may only view.
        """
        if is_admin():
            return jsonify({"error": "the password admin is read-only; "
                                     "log in with a QSC wallet for "
                                     "this action"}), 403
        return None

    def on_admin_origin():
        """This request arrived on the maker-desk admin origin (M15)."""
        return _request_on_admin_origin(
            admin_origin, request.host,
            forwarded_proto=request.headers.get("X-Forwarded-Proto", ""),
            is_secure=request.is_secure, cookie_secure=cookie_secure)

    def _maker_desk_denied():
        """403 for maker-only actions off the admin origin, else None.

        No admin origin configured keeps the legacy single-origin
        desk (with the startup/login warnings); with one configured,
        settings/accept/settle/dev-fund only work there, even for a
        valid maker session minted on the public origin.
        """
        if admin_origin and not on_admin_origin():
            return jsonify({
                "error": "the maker desk is only available on the "
                         "admin origin; open it there to unlock the "
                         "maker key"}), 403
        return None

    def is_loopback():
        addr = request.remote_addr or ""
        if addr in ("127.0.0.1", "::1"):
            # Behind the TLS proxy the peer is always loopback. The proxy
            # sets X-Real-IP to the real client address.
            real = (request.headers.get("X-Real-IP") or "").strip()
            if real:
                addr = real
        return addr in ("127.0.0.1", "::1", "localhost") or \
            addr.startswith("127.")

    def _client_ip():
        addr = request.remote_addr or ""
        if addr in ("127.0.0.1", "::1"):
            real = (request.headers.get("X-Real-IP") or "").strip()
            if real:
                addr = real
        return addr

    # M10: sliding-window rate limits. Each (bucket, identity) keeps
    # the timestamps of its hits inside its own window; a bucket is
    # only ever purged by its own window. (The old fixed-window code
    # purged every bucket with the *current call's* window, so a
    # 600 s challenge call silently reset the 900 s password bucket
    # and weakened password throttling.) The table is capped so a
    # flood of distinct identities cannot grow it without bound.
    rate_hits: dict = {}
    rate_hits_lock = threading.Lock()
    MAX_RATE_KEYS = 20000

    def _rate_limited(bucket: str, limit: int = 30,
                      window: float = 600.0,
                      identity: str | None = None) -> bool:
        """True when (bucket, identity or client IP) is over limit."""
        return _rate_limited_multi(
            [(bucket, identity or _client_ip(), limit, window)])

    def _rate_limited_multi(checks) -> bool:
        """Atomically check/record several caps; True if any is hit.

        checks: iterable of (bucket, identity, limit, window). A
        rejected request records nothing, so probing one cap does not
        burn quota on the others.
        """
        now = time.time()
        with rate_hits_lock:
            prepared = []
            for bucket, identity, limit, window in checks:
                key = (bucket, str(identity))
                hits, _old_window = rate_hits.get(key, (deque(), window))
                cutoff = now - float(window)
                while hits and hits[0] <= cutoff:
                    hits.popleft()
                if len(hits) >= int(limit):
                    # Keep the pruned deque so expiry still progresses.
                    if hits:
                        rate_hits[key] = (hits, float(window))
                    else:
                        rate_hits.pop(key, None)
                    return True
                prepared.append((key, hits, float(window)))
            for key, hits, window in prepared:
                hits.append(now)
                rate_hits[key] = (hits, window)
            if len(rate_hits) > MAX_RATE_KEYS:
                # Drop fully-expired buckets first (each by its own
                # window), then the least recently active ones.
                for key in [k for k, (hits, win) in rate_hits.items()
                            if not hits or now - hits[-1] > win]:
                    rate_hits.pop(key, None)
                while len(rate_hits) > MAX_RATE_KEYS:
                    oldest = min(rate_hits,
                                 key=lambda k: rate_hits[k][0][-1]
                                 if rate_hits[k][0] else 0)
                    rate_hits.pop(oldest, None)
        return False

    def _user_identity() -> str:
        """Rate-limit identity: wallet user, else admin, else IP."""
        user = current_user()
        if user and user.get("qsc"):
            return "qsc:" + str(user["qsc"]).lower()
        if session.get("login_kind") == "password":
            return "admin:" + _client_ip()
        return "ip:" + _client_ip()

    def _expensive_limited(bucket: str, user_limit: int,
                           ip_limit: int, window: float = 600.0) -> bool:
        """Per-user and per-IP caps for abusable endpoints (M10).

        The user cap stops one permissionless wallet identity from
        spamming swap creation / chain waits; the looser IP cap stops
        identity rotation from one address while leaving shared-NAT
        and legit polling headroom.
        """
        return _rate_limited_multi([
            (bucket + ":user", _user_identity(), user_limit, window),
            (bucket + ":ip", _client_ip(), ip_limit, window),
        ])

    def _too_many(what: str = "requests"):
        return jsonify({"error":
                        f"too many {what}; try again later"}), 429

    # H9: security headers on every response (page, scripts, API,
    # errors), not just the HTML. The page holds plaintext keys and
    # swap secrets in browser storage, so script injection and
    # framing must be as hard as the UI allows. CSP is precomputed
    # for both modes; HSTS/upgrade-insecure-requests only apply when
    # the deployment is HTTPS (Secure cookie configured, a direct
    # TLS request, or the TLS proxy's X-Forwarded-Proto).
    _csp_http = _content_security_policy(cfg, https_mode=False)
    _csp_https = _content_security_policy(cfg, https_mode=True)

    @app.after_request
    def _security_headers(resp):
        forwarded = (request.headers.get("X-Forwarded-Proto") or "")
        https_mode = bool(cookie_secure or request.is_secure
                          or forwarded.split(",")[0].strip() == "https")
        resp.headers["Content-Security-Policy"] = (
            _csp_https if https_mode else _csp_http)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Permissions-Policy"] = _PERMISSIONS_POLICY
        # same-origin-allow-popups (not same-origin): the Coinbase
        # Wallet SDK talks to its popup via window.opener/postMessage.
        resp.headers["Cross-Origin-Opener-Policy"] = \
            "same-origin-allow-popups"
        resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        if https_mode:
            resp.headers["Strict-Transport-Security"] = \
                "max-age=31536000; includeSubDomains"
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    if auth_on:
        @app.before_request
        def _require_login():
            if not request.path.startswith("/api/") or \
                    request.path in ("/api/login", "/api/login/challenge",
                                     "/api/logout", "/api/swap-wallet/create",
                                     "/api/swap-wallet/recover", "/api/wallet/address",
                                     "/api/cb-open", "/api/mm-open"):
                return None
            if _header_sid():
                return None
            if not session.get("auth"):
                return jsonify({"error": "login required"}), 401
            if (session.get("login_kind") == "qsc"
                    and not core.get_session(session.get("sid"))):
                # Server restart dropped the in-memory wallet session.
                session.clear()
                return jsonify({"error": "login required"}), 401
            if (session.get("login_kind") == "password"
                    and not core.check_admin_session(
                        session.get("admin_sid"))):
                # M11: revoked (logout/password change) or expired
                # admin cookie; the signed cookie alone never suffices.
                session.clear()
                return jsonify({"error": "login required"}), 401
            return None

    @app.post("/api/wallet/address")
    def api_wallet_address():
        # M10: unauthenticated and parses multi-KB public keys.
        if _rate_limited("wallet-address", 60, 600.0):
            return _too_many()
        body = _json_body()
        if body is None:
            return jsonify({"error": "invalid request body"}), 400
        try:
            ident = _wallet_identity(body)
        except ApiError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"address": ident["qaddress"],
                        "scheme": ident["scheme"]})

    @app.post("/api/login/challenge")
    def api_login_challenge():
        if _rate_limited("challenge", 60, 600.0):
            return jsonify({"error":
                            "too many login requests; try again later"}), 429
        body = _json_body()
        if body is None:
            return jsonify({"error": "invalid request body"}), 400
        try:
            ident = _wallet_identity(body)
        except ApiError as exc:
            return jsonify({"error": str(exc)}), 400
        nonce = secrets.token_hex(16)
        now = time.time()
        # H8: bind the signed message to this site and a short
        # expiry. The browser validates Domain/Origin against
        # location, the address against its wallet, and the expiry
        # against its clock before signing, so a challenge minted
        # for another origin (or replayed later) is never signed.
        # The Origin header is only trusted when its host is the
        # Host this request was addressed to; behind the TLS proxy
        # the scheme comes from X-Forwarded-Proto.
        host = (request.host or "").strip().lower()
        origin = (request.headers.get("Origin") or "").strip()
        parts = urllib.parse.urlsplit(origin)
        if not (parts.scheme in ("http", "https")
                and parts.netloc.lower() == host and not parts.path
                .strip("/")):
            forwarded = (request.headers.get("X-Forwarded-Proto") or "")
            scheme = forwarded.split(",")[0].strip().lower()
            if scheme not in ("http", "https"):
                scheme = "https" if (cookie_secure
                                     or request.is_secure) else "http"
            origin = f"{scheme}://{host}"
        issued = int(now)
        expires = issued + 300
        message = (f"QSwap login\nDomain: {host}\nOrigin: {origin}\n"
                   f"Network: {cfg.name}\n"
                   f"Address: {ident['qaddress']}\nNonce: {nonce}\n"
                   f"Issued: {issued}\nExpires: {expires}")
        # Challenges die after 300 s at login; purge on that horizon
        # (not 900 s) and keep at most a few per wallet identity, so
        # the global cap is harder to fill against legit logins (M10).
        for key in [k for k, v in list(core.challenges.items())
                    if now - float(v["at"]) > 300]:
            core.challenges.pop(key, None)
        mine = sorted(
            (k for k, v in core.challenges.items()
             if v.get("qsc") == ident["qsc"]),
            key=lambda k: float(core.challenges[k]["at"]))
        for key in mine[:-2]:
            core.challenges.pop(key, None)
        if len(core.challenges) >= core.MAX_CHALLENGES:
            return jsonify({"error":
                            "too many login requests; try again later"}), 429
        cid = secrets.token_hex(16)
        # Keep the full public key and message server-side; the signed cookie
        # then only holds the challenge id and stays small.
        core.challenges[cid] = {**ident, "message": message, "at": now}
        session["challenge_id"] = cid
        return jsonify({"message": message, "address": ident["qaddress"],
                        "scheme": ident["scheme"],
                        "expires_at": expires})

    @app.post("/api/login")
    def api_login():
        body = _json_body()
        if body is None:
            return jsonify({"error": "invalid request body"}), 400
        if body.get("password") is not None \
                and not body.get("signature"):
            if _rate_limited("password", 10, 900.0):
                return jsonify({"error":
                                "too many login attempts; try again later"}), 429
            if not password:
                # No password configured: password login is disabled,
                # never a fallback that any password can satisfy.
                return jsonify({"error":
                                "password login is not enabled"}), 401
            given = str(body.get("password") or "")
            if hmac.compare_digest(given.encode(), password.encode()):
                old = session.get("sid")
                if old:
                    core.sessions.pop(old, None)
                core.revoke_admin_session(session.get("admin_sid"))
                session.clear()
                session.permanent = True
                session["auth"] = True
                session["login_kind"] = "password"
                session["role"] = "admin"
                # M11: revocable server-side admin session id; the
                # cookie is worthless once this record is revoked
                # or expires (idle/absolute), even if replayed.
                session["admin_sid"] = core.new_admin_session()
                return jsonify({"ok": True})
            time.sleep(0.5)
            return jsonify({"error": "wrong password"}), 401
        if _rate_limited("login", 60, 600.0):
            return jsonify({"error":
                            "too many login requests; try again later"}), 429
        cid = session.get("challenge_id")
        challenge = core.challenges.get(cid) if cid else None
        try:
            if not challenge:
                raise ApiError("request a login challenge first", 400)
            if time.time() - float(challenge["at"]) > 300:
                core.challenges.pop(cid, None)
                session.pop("challenge_id", None)
                raise ApiError("login request expired", 400)
            ident = _wallet_identity(body)
            if any(ident[k] != challenge[k]
                   for k in ("qsc", "pk", "scheme")):
                raise ApiError("login request does not match the challenge",
                               400)
            sig = str(body.get("signature") or "").removeprefix("0x").strip()
            if len(sig) > 131072:  # M14: largest PQ signature, with room
                raise ApiError("invalid signature", 400)
            if not sig:
                raise ApiError("signature is required", 400)
            ok = qsc_verify(bytes.fromhex(ident["pk"]),
                            challenge["message"].encode("utf-8"),
                            bytes.fromhex(sig))
            if not ok:
                raise ApiError("invalid signature", 401)
        except ApiError as exc:
            return jsonify({"error": str(exc)}), exc.status
        except (ValueError, TypeError):
            return jsonify({"error": "invalid signature"}), 401
        core.challenges.pop(cid, None)
        old = session.get("sid")
        if old:
            core.sessions.pop(old, None)
        core.revoke_admin_session(session.get("admin_sid"))
        sid = core.new_session({
            "qsc": ident["qsc"], "pk": ident["pk"],
            "scheme": ident["scheme"], "qaddress": ident["qaddress"]})
        session.clear()
        session.permanent = True
        session["auth"] = True
        session["login_kind"] = "qsc"
        session["sid"] = sid
        if core.is_maker({"qsc": ident["qsc"]}) and not on_admin_origin():
            # M15: the maker key was just unlocked in a browser on
            # an origin that is not the admin origin. With no admin
            # origin configured that is the public taker origin.
            log.warning(
                "*** WARNING: maker key unlocked on a non-admin "
                "origin (host %s); %s. Unlock the maker wallet only "
                "on the admin origin (docs/MAKER_DESK.md) ***",
                request.host,
                ("maker-desk actions will be refused here"
                 if admin_origin else
                 f"{ADMIN_ORIGIN_ENV} is not set, so this is the "
                 "public taker origin"))
        return jsonify({"ok": True, "address": ident["qaddress"],
                        "scheme": ident["scheme"], "token": sid})

    @app.post("/api/logout")
    def api_logout():
        sids = {session.get("sid"),
                (request.headers.get(SESSION_HEADER) or "").strip()}
        for sid in sids:
            if sid:
                core.sessions.pop(sid, None)
        # M11: logout revokes the password-admin session server-side,
        # so replaying the old cookie afterwards does not log back in.
        core.revoke_admin_session(session.get("admin_sid"))
        cid = session.get("challenge_id")
        if cid:
            core.challenges.pop(cid, None)
        session.clear()
        return jsonify({"ok": True})

    def _json_body():
        """Request JSON as a dict, or None for a non-object body.

        A list/string/number body used to reach .get() and 500 (M14);
        callers turn None into a 400. An empty body is {} as before.
        """
        body = request.get_json(silent=True)
        if body is None:
            return {}
        return body if isinstance(body, dict) else None

    def _body_or_400() -> dict:
        body = _json_body()
        if body is None:
            raise ApiError("invalid request body", 400)
        return body

    def run(fn):
        try:
            return jsonify(fn())
        except ApiError as exc:
            return jsonify({"error": str(exc)}), exc.status
        except SwapError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            # Keep RPC URLs, node messages and stack details in the log.
            log.exception("request failed")
            return jsonify({"error": "the server failed to finish the "
                                     "request; try again"}), 500

    @app.get("/")
    def index():
        # H9: inject Subresource Integrity for vendored scripts from
        # web/vendor-manifest.json, so a tampered bundle is refused
        # by the browser even if it was swapped after startup. The
        # manifest is verified at startup (and always when present);
        # without one the page is served as-is for local dev.
        html = (web_root / "index.html").read_text()
        for src, integrity in _vendor_integrity_map(web_root).items():
            html = html.replace(
                f'<script src="{src}"></script>',
                f'<script src="{src}" integrity="{integrity}" '
                'crossorigin="anonymous"></script>')
        return html, 200, {"Content-Type": "text/html; charset=utf-8"}

    @app.get("/" + VENDOR_MANIFEST_NAME)
    def vendor_manifest():
        # Public hashes only; app.js uses this to pin the lazily
        # loaded Coinbase bundle the same way.
        manifest = _load_vendor_manifest(web_root)
        if manifest is None:
            return jsonify({"version": 1, "algorithm": "sha384",
                            "files": {}})
        return jsonify(manifest)

    @app.get("/app.js")
    def app_js():
        return send_from_directory(web_root, "app.js")

    @app.get("/i18n.js")
    def i18n_js():
        return send_from_directory(web_root, "i18n.js")

    @app.get("/qsc_wallet.js")
    def qsc_wallet_js():
        return send_from_directory(web_root, "qsc_wallet.js")

    @app.get("/qsc_keys.js")
    def qsc_keys_js():
        return send_from_directory(web_root, "qsc_keys.js")

    @app.get("/styles.css")
    def styles_css():
        return send_from_directory(web_root, "styles.css")

    @app.get("/vendor/<path:name>")
    def vendor_file(name):
        return send_from_directory(web_root / "vendor", name)

    def wallet_app_open(fetch_intent, param):
        # M13: unauthenticated and (for cb-open) makes an outbound
        # fetch; rate-limit per IP like the login endpoints.
        if _rate_limited("wallet-open", 30, 600.0):
            return jsonify({"error":
                            "too many requests; try again later"}), 429
        target = (request.args.get("url") or "").strip()
        parts = urllib.parse.urlsplit(target)
        host = (request.host or "").lower()
        if (parts.scheme != "https" or parts.netloc.lower() != host
                or not parts.path.startswith("/swap")):
            return jsonify({"error": "bad url"}), 400
        try:
            intent = fetch_intent(target)
        except ApiError as exc:
            return jsonify({"error": str(exc)}), exc.status
        except Exception:
            log.exception("wallet app link fetch failed")
            return jsonify({"error": "could not get the wallet app "
                                     "link"}), 502
        out = _rewrite_intent_fallback(
            intent, _missing_fallback_url(target, param))
        resp = jsonify({"url": out})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/api/cb-open")
    def api_cb_open():
        return wallet_app_open(_fetch_coinbase_intent, "cbmissing")

    @app.get("/api/mm-open")
    def api_mm_open():
        return wallet_app_open(_fetch_metamask_intent, "mmmissing")

    # M10 caps. The page polls swaps/detail every 2 s and status
    # about every 3 s (<=300/300/200 per 600 s per tab), so read caps
    # sit well above legit polling while still bounding RPC-heavy
    # status/list spam; write caps are far tighter because each one
    # can lock maker capital or hold a chain-wait slot.
    @app.get("/api/status")
    def api_status():
        if _expensive_limited("status", 300, 1800):
            return _too_many()
        def status_with_auth():
            out = core.status(current_user(), admin=is_admin())
            out["auth"] = auth_on
            # M15: let the page hide the maker desk (and warn) when
            # it is pinned to a separate admin origin. The origin
            # itself is not disclosed to takers.
            out["maker_desk"] = {
                "separate_origin": bool(admin_origin),
                "on_admin_origin": on_admin_origin(),
            }
            return out
        return run(status_with_auth)

    @app.get("/api/swaps")
    def api_swaps():
        if _expensive_limited("swaps-list", 600, 3600):
            return _too_many()
        return run(lambda: core.list_views(current_user(),
                                           admin=is_admin()))

    @app.post("/api/swaps")
    def api_create_swap():
        denied = _admin_read_only()
        if denied is not None:
            return denied
        # Permissionless wallet login must not become swap-creation /
        # maker-capital-lockup spam (auto-accept is on by default).
        if _expensive_limited("swap-create", 20, 60):
            return _too_many("swap requests")
        return run(lambda: core.create_swap(
            _body_or_400(), current_user()))

    @app.get("/api/swaps/<swap_id>")
    def api_swap(swap_id):
        if _expensive_limited("swap-detail", 600, 3600):
            return _too_many()
        return run(lambda: core.get_view(swap_id, current_user(),
                                         admin=is_admin()))

    @app.post("/api/swaps/<swap_id>/<action>")
    def api_action(swap_id, action):
        denied = _admin_read_only()
        if denied is not None:
            return denied
        if _expensive_limited("swap-action", 60, 180):
            return _too_many("swap actions")
        user = current_user()
        if action in ("accept", "settle"):
            denied = _maker_desk_denied()
            if denied is not None:
                return denied
            if not core.is_maker(user):
                return jsonify({"error": "maker only"}), 403
        handlers = {"accept": core.accept,
                    "claim": lambda i: core.claim(
                        i, user, _body_or_400()),
                    "refund": lambda i: core.refund(i, user),
                    "settle": core.settle,
                    "cancel": lambda i: core.cancel(i, user)}

        fn = handlers.get(action)
        if fn is None:
            return jsonify({"error": "unknown action"}), 404
        return run(lambda: fn(swap_id))

    @app.post("/api/swaps/<swap_id>/submitted")
    def api_submitted(swap_id):
        denied = _admin_read_only()
        if denied is not None:
            return denied
        # Holds a chain-wait slot; the page retries a pending receipt
        # at most ~20 times, well under this cap.
        if _expensive_limited("swap-submitted", 60, 180):
            return _too_many("transaction submissions")
        return run(lambda: core.submitted(
            swap_id, _body_or_400(), current_user()))

    @app.post("/api/settings")
    def api_settings():
        denied = _admin_read_only() or _maker_desk_denied()
        if denied is not None:
            return denied
        if _expensive_limited("settings", 30, 90):
            return _too_many("settings requests")
        if not core.is_maker(current_user()):
            return jsonify({"error": "maker only"}), 403
        return run(lambda: {"settings": core.update_settings(
            _body_or_400())})

    @app.post("/api/dev/fund")
    def api_fund():
        denied = _admin_read_only() or _maker_desk_denied()
        if denied is not None:
            return denied
        if _expensive_limited("dev-fund", 10, 30):
            return _too_many("funding requests")
        if not (core.is_maker(current_user()) or is_loopback()):
            return jsonify({"error": "maker or local only"}), 403
        return run(core.dev_fund)

    if start_worker:
        core.start_worker(worker_interval)
    return app


def load_or_create_keys(state_dir):
    keys_dir = Path(state_dir) / "keys"
    keys_dir.mkdir(parents=True, exist_ok=True)

    def qsc_key(name):
        path = keys_dir / f"{name}_qsc.json"
        if path.exists():
            return load_qsc_key(path)
        key = generate_qsc_key("ml_dsa_44")
        save_qsc_key(key, path)
        return key

    def eth_key(name):
        path = keys_dir / f"{name}_eth.key"
        if path.exists():
            return Account.from_key(path.read_text().strip())
        acct = Account.create()
        path.write_text(acct.key.hex())
        os.chmod(path, 0o600)
        return acct

    return (qsc_key("taker"), eth_key("taker"),
            qsc_key("maker"), eth_key("maker"))


def default_state_dir() -> str:
    """State folder: QSC_SWAP_STATE_DIR, or ./state in the project."""
    env_dir = os.environ.get("QSC_SWAP_STATE_DIR")
    if env_dir:
        return env_dir
    root = Path(__file__).resolve().parents[2]
    if (root / "pyproject.toml").is_file():
        return str(root / "state")
    return os.path.expanduser("~/.qsc_swap/web")


def _apply_env_overrides(cfg, env) -> None:
    """Operator overrides for H5 pins/transport (config file is the
    primary source; env wins so deploy secrets/paths stay out of it).
    """
    if env.get("QSC_SWAP_QSC_NODE"):
        cfg.qsc_node = env["QSC_SWAP_QSC_NODE"]
    if env.get("QSC_SWAP_ETH_RPC"):
        cfg.eth_rpc = env["QSC_SWAP_ETH_RPC"]
    if env.get("QSC_SWAP_QSC_GRPC_TLS") == "1":
        cfg.qsc_grpc_tls = True
    if env.get("QSC_SWAP_QSC_GRPC_CA_FILE"):
        cfg.qsc_grpc_tls_ca_file = env["QSC_SWAP_QSC_GRPC_CA_FILE"]
    if env.get("QSC_SWAP_QSC_GRPC_SERVER_NAME"):
        cfg.qsc_grpc_tls_server_name = \
            env["QSC_SWAP_QSC_GRPC_SERVER_NAME"]
    if env.get("QSC_SWAP_QSC_ALLOW_INSECURE_GRPC") == "1":
        cfg.qsc_allow_insecure_grpc = True
    if env.get("QSC_SWAP_QSC_EXPECTED_NETWORK_ID"):
        cfg.qsc_expected_network_id = \
            env["QSC_SWAP_QSC_EXPECTED_NETWORK_ID"]
    if env.get("QSC_SWAP_QSC_EXPECTED_GENESIS_HASH"):
        cfg.qsc_expected_genesis_hash = \
            env["QSC_SWAP_QSC_EXPECTED_GENESIS_HASH"].lower() \
            .removeprefix("0x")
    if env.get("QSC_SWAP_QSC_EXPECTED_CHAIN_ID"):
        cfg.qsc_expected_chain_id = \
            env["QSC_SWAP_QSC_EXPECTED_CHAIN_ID"].lower() \
            .removeprefix("0x")
    if env.get("QSC_SWAP_ETH_HTLC_CODEHASH"):
        cfg.eth_htlc_codehash = env["QSC_SWAP_ETH_HTLC_CODEHASH"] \
            .lower().removeprefix("0x")


def main(argv=None) -> int:
    env = os.environ
    parser = argparse.ArgumentParser(
        prog="qsc-swap-web",
        description="Web app for QSC <-> ETH atomic swaps")
    parser.add_argument("--network", default=env.get("QSC_SWAP_NETWORK", "sepolia"))
    parser.add_argument("--config", default=None)
    parser.add_argument("--state-dir", default=default_state_dir())
    parser.add_argument("--qsc-node", default=env.get("QSC_SWAP_QSC_NODE"))
    parser.add_argument("--eth-rpc", default=env.get("QSC_SWAP_ETH_RPC"))
    parser.add_argument("--devnet-dir",
                        default=env.get("QSC_DEVNET_DIR") or None)
    parser.add_argument("--host", default=env.get("QSC_SWAP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int,
                        default=int(env.get("QSC_SWAP_PORT", "8090")))
    parser.add_argument("--no-auto-maker", action="store_true",
                        help="the maker desk does not accept orders by itself")
    parser.add_argument(
        "--admin-origin", default=env.get(ADMIN_ORIGIN_ENV),
        help="separate maker-desk origin, e.g. "
             "https://admin.swap.example.com or http://127.0.0.1:8091 "
             "(M15; see docs/MAKER_DESK.md)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = load_config(args.network, args.config)
    _apply_env_overrides(cfg, env)
    if args.qsc_node:
        cfg.qsc_node = args.qsc_node
    if args.eth_rpc:
        cfg.eth_rpc = args.eth_rpc
    password = env.get("QSC_SWAP_PASSWORD") or None
    cookie_secure = env.get("QSC_SWAP_COOKIE_SECURE") == "1"
    tq, te, mq, me = load_or_create_keys(args.state_dir)
    overrides = {"auto_accept": False} if args.no_auto_maker else None
    app = create_app(cfg, args.state_dir, tq, te, mq, me,
                     settings=overrides, devnet_dir=args.devnet_dir,
                     password=password, cookie_secure=cookie_secure,
                     allow_trusted_hash_link=_trusted_hash_link_opt_in(),
                     admin_origin=args.admin_origin)
    print(f"QSC <-> ETH swap app: http://{args.host}:{args.port} "
          f"(network {cfg.name}, login on)", flush=True)
    app.run(host=args.host, port=args.port, threaded=True, use_reloader=False)
    return 0


def create_app_from_env():
    """WSGI factory for gunicorn. Reads QSC_SWAP_* variables."""
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    env = os.environ
    cfg = load_config(env.get("QSC_SWAP_NETWORK", "sepolia"))
    _apply_env_overrides(cfg, env)
    state_dir = default_state_dir()
    tq, te, mq, me = load_or_create_keys(state_dir)
    return create_app(cfg, state_dir, tq, te, mq, me,
                      password=env.get("QSC_SWAP_PASSWORD") or None,
                      cookie_secure=env.get("QSC_SWAP_COOKIE_SECURE") == "1",
                      allow_trusted_hash_link=_trusted_hash_link_opt_in(),
                      admin_origin=env.get(ADMIN_ORIGIN_ENV))


if __name__ == "__main__":
    raise SystemExit(main())
