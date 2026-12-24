/* QSC <-> ETH atomic swap web app. Talks to the local Flask API. */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const state = {
  tab: "swap",
  direction: "eth_to_qsc",
  asset: "USDC",
  status: null,
  swaps: [],
  activeId: null,
  active: null,
  autoTried: new Set(),
  busy: false,
  polling: false,
  lastStatusAt: 0,
  lastEthBalanceAt: 0,
};

const STATUS_META = {
  open: { label: "Waiting for maker", cls: "warn" },
  in_progress: { label: "In progress", cls: "info" },
  settling: { label: "Settling", cls: "info" },
  complete: { label: "Completed", cls: "ok" },
  refunded: { label: "Refunded", cls: "muted" },
  failed: { label: "Failed", cls: "err" },
};

function emptyActiveHtml() {
  return `
  <div class="empty">
    <div class="empty-icon">⇄</div>
    <h3>${t("No active swap")}</h3>
    <p>${t("Pick a direction and an amount. This app locks the funds, shows every on-chain step, and lets you claim or refund.")}</p>
    <ol class="empty-steps">
      <li><span>1</span>${t("You lock funds on the source chain.")}</li>
      <li><span>2</span>${t("The maker locks funds on the other chain.")}</li>
      <li><span>3</span>${t("You claim, and the secret is revealed.")}</li>
      <li><span>4</span>${t("The maker claims with the revealed secret.")}</li>
    </ol>
  </div>`;
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function shortHash(value) {
  if (!value) return "";
  const text = String(value);
  const isHex = text.toLowerCase().startsWith("0x");
  const body = isHex ? text.slice(2) : text;
  if (body.length <= 20) return text;
  return (isHex ? "0x" : "") + body.slice(0, 8) + "…" + body.slice(-6);
}

function floorDec(x, places) {
  const f = Math.pow(10, places);
  return Math.floor(x * f + 1e-6) / f;
}

function fmtNum(n, places = 8) {
  if (!isFinite(n)) return "";
  let s = n.toFixed(places);
  if (s.includes(".")) s = s.replace(/0+$/, "").replace(/\.$/, "");
  return s === "-0" ? "0" : s;
}

function numOr(value, fallback) {
  const n = Number(value);
  return value !== null && value !== undefined && value !== "" && isFinite(n)
    ? n : fallback;
}

function countdown(ts) {
  const left = Math.max(0, Math.floor(Number(ts) - Date.now() / 1000));
  if (left <= 0) return t("expired");
  const m = Math.floor(left / 60);
  const s = left % 60;
  return m > 0 ? `${m}m ${String(s).padStart(2, "0")}s` : `${s}s`;
}

function timeAgo(ts) {
  const d = Math.max(0, Math.floor(Date.now() / 1000) - Number(ts));
  if (d < 5) return t("just now");
  if (d < 60) return t("{n}s ago", { n: d });
  if (d < 3600) return t("{n}m ago", { n: Math.floor(d / 60) });
  if (d < 86400) return t("{n}h ago", { n: Math.floor(d / 3600) });
  return new Date(Number(ts) * 1000).toLocaleDateString();
}

let toastTimer = null;
function toast(message, kind = "ok") {
  const el = $("#toast");
  el.textContent = message;
  el.className = `toast show ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = "toast"; }, 4500);
}

/* Send the QSC login token too. Some wallet app browsers drop cookies. */
function qscSessionToken() {
  try {
    return (typeof QSC_WALLET !== "undefined" && QSC_WALLET.getToken
      && QSC_WALLET.getToken()) || "";
  } catch (e) { return ""; }
}

async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: {} };
  const token = qscSessionToken();
  if (token) init.headers["X-QSwap-Session"] = token;
  if (opts.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  }
  const ms = opts.timeout == null ? 25000 : Number(opts.timeout);
  let ctrl = null;
  let timer = null;
  if (ms > 0 && typeof AbortController !== "undefined") {
    ctrl = new AbortController();
    init.signal = ctrl.signal;
    timer = setTimeout(() => { try { ctrl.abort(); } catch (e) { /* ignore */ } }, ms);
  }
  let res;
  let data = {};
  try {
    res = await fetch(path, init);
    try { data = await res.json(); } catch (e) { /* empty body */ }
  } catch (e) {
    if (ctrl && ctrl.signal && ctrl.signal.aborted) {
      const err = new Error(t("Request timed out. The server did not answer."));
      err.timeout = true;
      throw err;
    }
    throw e;
  } finally {
    if (timer) clearTimeout(timer);
  }
  if (!res.ok) {
    const err = new Error(data.error || t("Request failed ({status})", { status: res.status }));
    err.status = res.status;
    throw err;
  }
  return data;
}

/* ---- browser ETH wallet ------------------------------------------- */
const ETH_STORE = "qswap.eth.";
const ethWal = {
  mode: localStorage.getItem(ETH_STORE + "mode") || "app", // app | browser
  source: localStorage.getItem(ETH_STORE + "source") || null, // local | metamask | coinbase
  address: localStorage.getItem(ETH_STORE + "address") || null,
  signer: null,
  provider: null,
  cbProvider: null,
  balance: null,
  tokens: {},
};

function ethAssets() {
  const st = state.status;
  const list = (st && st.eth_assets) || [];
  return list.length ? list : [{
    symbol: "USDC", label: "USDC", address: "0x" + "0".repeat(40),
    decimals: 6, min_amount: "0.1", buy_price: 0.105, sell_price: 0.095,
    native: false,
  }];
}

function assetMeta(symbol = state.asset) {
  const list = ethAssets();
  return list.find((a) => a.symbol === symbol) || list[0];
}

function ethWalletActive() {
  return ethWal.mode === "browser" && !!ethWal.address && !!ethWal.signer;
}

/* Mobile browsers have no window.ethereum. The Coinbase Wallet SDK links the
   page in this browser to the Coinbase Wallet app on the same phone. */
function isMobileBrowser() {
  const ua = (typeof navigator !== "undefined" && navigator.userAgent) || "";
  return /Android|iPhone|iPad|iPod|Mobile/i.test(ua);
}

/* The page remembers that it runs inside a wallet app browser. Without
   this, a reload can miss the provider and open the app link again, which
   makes a second copy of the swap page. */
const IN_COINBASE_KEY = "qswap.in.coinbase";
const IN_METAMASK_KEY = "qswap.in.metamask";
const IN_COINBASE_PARAM = "incb";
const IN_METAMASK_PARAM = "inmm";
function rememberWalletBrowser(app) {
  try {
    if (app === "coinbase") localStorage.setItem(IN_COINBASE_KEY, "1");
    if (app === "metamask") localStorage.setItem(IN_METAMASK_KEY, "1");
  } catch (e) { /* ignore */ }
}
function walletBrowserRemembered(app) {
  try {
    const key = app === "coinbase" ? IN_COINBASE_KEY : IN_METAMASK_KEY;
    return localStorage.getItem(key) === "1";
  } catch (e) { return false; }
}

/* Coinbase Wallet has its own in-app browser with separate cookies and
   storage. The QSC login saved in Chrome is not there. */
function isCoinbaseBrowser() {
  try {
    if (window.ethereum && (window.ethereum.isCoinbaseBrowser ||
        (Array.isArray(window.ethereum.providers) &&
         window.ethereum.providers.some((p) => p && p.isCoinbaseBrowser)))) {
      rememberWalletBrowser("coinbase");
      return true;
    }
  } catch (e) { /* ignore */ }
  const ua = (typeof navigator !== "undefined" && navigator.userAgent) || "";
  if (/Coinbase/i.test(ua)) {
    rememberWalletBrowser("coinbase");
    return true;
  }
  return walletBrowserRemembered("coinbase");
}

/* MetaMask has its own in-app browser too. It injects window.ethereum
   with isMetaMask. */
function isMetaMaskBrowser() {
  if (isCoinbaseBrowser()) return false;
  try {
    if (window.ethereum && (window.ethereum.isMetaMask ||
        (Array.isArray(window.ethereum.providers) &&
         window.ethereum.providers.some((p) => p && p.isMetaMask)))) {
      rememberWalletBrowser("metamask");
      return true;
    }
  } catch (e) { /* ignore */ }
  const ua = (typeof navigator !== "undefined" && navigator.userAgent) || "";
  if (/MetaMask/i.test(ua)) {
    rememberWalletBrowser("metamask");
    return true;
  }
  return walletBrowserRemembered("metamask");
}
function isWalletBrowser() {
  return isCoinbaseBrowser() || isMetaMaskBrowser();
}

function ethSourceLabel(source = ethWal.source) {
  if (source === "metamask") return "MetaMask";
  if (source === "coinbase") return "Coinbase Wallet";
  return t("Browser wallet");
}

/* Coinbase's mobile app link blocks dapp URLs that use a bare IP address
   (the app.link redirect answers 403). The app button needs a domain name. */
function coinbaseWalletBlockedHost() {
  const host = (typeof location !== "undefined" && location.hostname) || "";
  if (!host) return false;
  return /^\d{1,3}(\.\d{1,3}){3}$/.test(host) || host.includes(":")
    || host === "localhost" || host.endsWith(".local");
}

/* Add a marker query parameter so the page opened in the wallet browser
   knows where it is and never opens a second copy. */
function addMarker(url, param) {
  const hashAt = url.indexOf("#");
  const hash = hashAt >= 0 ? url.slice(hashAt) : "";
  const base = hashAt >= 0 ? url.slice(0, hashAt) : url;
  return base + (base.includes("?") ? "&" : "?") + param + "=1" + hash;
}

/* Open QSwap inside the Coinbase Wallet app's own browser. The app keeps
   its own QSC login there, and the injected wallet connects directly. */
function coinbaseAppUrl() {
  return "https://go.cb-w.com/dapp?cb_url=" +
    encodeURIComponent(addMarker(location.href, IN_COINBASE_PARAM));
}
function openCoinbaseWalletApp() {
  window.open(coinbaseAppUrl(), "_blank", "noopener");
}

/* MetaMask's app link takes the host and path, not a full URL. */
function metamaskAppUrl() {
  const href = String((typeof location !== "undefined" && location.href) || "");
  let target = href.split("#")[0].split("?")[0].replace(/^https?:\/\//i, "");
  if (!target) {
    const host = String((typeof location !== "undefined" && (location.host || location.hostname)) || "");
    const path = String((typeof location !== "undefined" && location.pathname) || "/swap/");
    target = host + path;
  }
  return "https://metamask.app.link/dapp/" +
    addMarker(target, IN_METAMASK_PARAM);
}

/* Remember that this phone has no Coinbase Wallet app. Then the QSC login
   stays in the phone browser and the browser ETH wallet option stays off.
   The flag is kept for one browser tab only, so a later visit detects again. */
const CB_MISSING_KEY = "qswap.phone.cb.missing";
const CB_MISSING_PARAM = "cbmissing";
const MM_MISSING_KEY = "qswap.phone.mm.missing";
const MM_MISSING_PARAM = "mmmissing";
let phoneCbMissing = false;
let phoneMmMissing = false;
function phoneCoinbaseMissing() {
  if (phoneCbMissing) return true;
  try { return sessionStorage.getItem(CB_MISSING_KEY) === "1"; }
  catch (e) { return false; }
}
function markPhoneCoinbaseMissing() {
  phoneCbMissing = true;
  try { sessionStorage.setItem(CB_MISSING_KEY, "1"); } catch (e) { /* ignore */ }
  try { localStorage.removeItem(CB_MISSING_KEY); } catch (e) { /* ignore */ }
}
function clearPhoneCoinbaseMissing() {
  phoneCbMissing = false;
  try { sessionStorage.removeItem(CB_MISSING_KEY); } catch (e) { /* ignore */ }
  try { localStorage.removeItem(CB_MISSING_KEY); } catch (e) { /* ignore */ }
}
function phoneMetaMaskMissing() {
  if (phoneMmMissing) return true;
  try { return sessionStorage.getItem(MM_MISSING_KEY) === "1"; }
  catch (e) { return false; }
}
function markPhoneMetaMaskMissing() {
  phoneMmMissing = true;
  try { sessionStorage.setItem(MM_MISSING_KEY, "1"); } catch (e) { /* ignore */ }
  try { localStorage.removeItem(MM_MISSING_KEY); } catch (e) { /* ignore */ }
}
function clearPhoneMetaMaskMissing() {
  phoneMmMissing = false;
  try { sessionStorage.removeItem(MM_MISSING_KEY); } catch (e) { /* ignore */ }
  try { localStorage.removeItem(MM_MISSING_KEY); } catch (e) { /* ignore */ }
}
function clearPhoneWalletMissing() {
  clearPhoneCoinbaseMissing();
  clearPhoneMetaMaskMissing();
}
function phoneWalletAppsMissing() {
  return phoneCoinbaseMissing() && phoneMetaMaskMissing();
}

/* The Android probe loads this page with ?mmmissing=1 or ?cbmissing=1 when
   the wallet app is not installed. */
function missingParamInUrl(param) {
  const href = String((typeof location !== "undefined" && location.href) || "");
  return new RegExp("[?&]" + param + "=1(&|#|$)").test(href);
}
function cbMissingInUrl() { return missingParamInUrl(CB_MISSING_PARAM); }
function mmMissingInUrl() { return missingParamInUrl(MM_MISSING_PARAM); }
/* Markers set by our wallet app links: remember the wallet browser, then
   remove the marker from the URL. */
function consumeWalletBrowserMarkers() {
  if (missingParamInUrl(IN_METAMASK_PARAM)) {
    rememberWalletBrowser("metamask");
    stripMissingParam(IN_METAMASK_PARAM);
  }
  if (missingParamInUrl(IN_COINBASE_PARAM)) {
    rememberWalletBrowser("coinbase");
    stripMissingParam(IN_COINBASE_PARAM);
  }
}
function stripMissingParam(param) {
  try {
    if (typeof history === "undefined" || !history.replaceState) return;
    const href = String(location.href || "");
    const hashAt = href.indexOf("#");
    const hash = hashAt >= 0 ? href.slice(hashAt) : "";
    const base = (hashAt >= 0 ? href.slice(0, hashAt) : href)
      .replace(new RegExp("([?&])" + param + "=1&?"), "$1")
      .replace(/[?&]$/, "");
    history.replaceState(null, "", base + hash);
  } catch (e) { /* ignore */ }
}
function stripCbMissingParam() { stripMissingParam(CB_MISSING_PARAM); }
function isAndroidBrowser() {
  const ua = (typeof navigator !== "undefined" && navigator.userAgent) || "";
  return /Android/i.test(ua);
}

/* Android Chrome: an intent URL starts the Coinbase Wallet app when it is
   installed. When it is not installed, Chrome loads the fallback URL.
   The app needs the Branch link data that go.cb-w.com creates, so the
   server builds the intent and puts our fallback URL in it. */
/* MetaMask and Coinbase Wallet both use Branch app links. The server builds
   the Android intent and puts our fallback URL in it. */
function makeIntentLoader(apiPath, markerParam) {
  let url = "";
  let at = 0;
  let pending = null;
  return function load() {
    if (url) {
      if (Date.now() - at < 60000) return Promise.resolve(url);
      url = "";
      pending = null;
    }
    if (!pending) {
      let href = String(location.href || "");
      if (markerParam) href = addMarker(href, markerParam);
      pending = fetch(apiPath + "?url=" + encodeURIComponent(href))
        .then((r) => {
          if (!r.ok) throw new Error("wallet app link failed");
          return r.json();
        })
        .then((d) => {
          const u = String((d && d.url) || "");
          if (!/^intent:\/\//.test(u)) throw new Error("wallet app link failed");
          url = u;
          at = Date.now();
          return u;
        })
        .catch((e) => { pending = null; throw e; });
    }
    return pending;
  };
}
const loadCoinbaseIntent = makeIntentLoader("/api/cb-open", IN_COINBASE_PARAM);
const loadMetaMaskIntent = makeIntentLoader("/api/mm-open", IN_METAMASK_PARAM);
function probeCoinbaseAndroid(onReady, onFail) {
  loadCoinbaseIntent().then(onReady).catch(onFail);
}
function probeMetaMaskAndroid(onReady, onFail) {
  loadMetaMaskIntent().then(onReady).catch(onFail);
}

function phoneWalletMissingHint(root) {
  if (!root.querySelector) return;
  const hint = root.querySelector("#qscLoginHint");
  if (!hint) return;
  hint.textContent = t("MetaMask and Coinbase Wallet are not installed. Sign in with your QSC wallet in this browser.");
  hint.className = "hint warn";
  hint.hidden = false;
}

/* Open QSwap inside the MetaMask app browser. On Android, use the intent
   from the server so a missing app returns to our page. */
function openMetaMaskApp() {
  if (isAndroidBrowser()) {
    loadMetaMaskIntent().then((url) => { location.href = url; })
      .catch(() => { location.href = metamaskAppUrl(); });
  } else {
    location.href = metamaskAppUrl();
  }
}

/* Try the Coinbase Wallet app URL scheme. If the app is installed, the phone
   opens it and this page becomes hidden. If the page stays visible, the app
   is not installed. */
function detectCoinbaseWallet(onInstalled, onMissing, ms = 1600) {
  let done = false;
  let timer = null;
  let frame = null;
  const finish = (installed) => {
    if (done) return;
    done = true;
    try { document.removeEventListener("visibilitychange", onHide); } catch (e) { /* ignore */ }
    try { window.removeEventListener("pagehide", onHide); } catch (e) { /* ignore */ }
    if (timer) clearTimeout(timer);
    if (frame && frame.parentNode) frame.parentNode.removeChild(frame);
    if (installed) onInstalled(); else onMissing();
  };
  const onHide = () => { if (document.hidden) finish(true); };
  try { document.addEventListener("visibilitychange", onHide); } catch (e) { /* ignore */ }
  try { window.addEventListener("pagehide", onHide); } catch (e) { /* ignore */ }
  timer = setTimeout(() => finish(false), ms);
  try {
    frame = document.createElement("iframe");
    frame.style.display = "none";
    frame.src = "cbwallet://";
    (document.body || document.documentElement).appendChild(frame);
  } catch (e) { /* ignore */ }
  return () => finish(false);
}

/* Phone entry point: let the user pick a wallet app before the QSC login.
   Both buttons are shown, so the user can select one when both apps are
   installed. If only one app is left (after a failed app link), the page
   tries that app on its own. Installed: open QSwap in the app browser for
   the QSC login. Not installed: log in with QSC in this browser. */
function renderPhoneEntry(root, onSignedIn) {
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const hostOk = !coinbaseWalletBlockedHost();
  const android = isAndroidBrowser();
  const hasMm = !phoneMetaMaskMissing();
  const hasCb = !phoneCoinbaseMissing();
  const first = hasMm ? "metamask" : "coinbase";
  const both = hasMm && hasCb;
  const checking = both ? "Choose a wallet app to open QSwap on this phone."
    : hasMm ? "Checking for MetaMask…" : "Checking for Coinbase Wallet…";
  root._onSignedIn = onSignedIn;
  root.innerHTML = `
    <div class="wallet-form">
      ${hostOk
        ? `<div class="hint" id="phoneEntryHint">${esc(t(checking))}</div>
           ${hasMm ? `<button class="btn primary big" id="phoneOpenMetaMask" type="button">${esc(t("Open in MetaMask"))}</button>` : ""}
           ${hasCb ? `<button class="btn primary big" id="phoneOpenCoinbase" type="button">${esc(t("Open in Coinbase Wallet"))}</button>` : ""}`
        : `<div class="hint warn" id="phoneEntryHint">${esc(t("The MetaMask and Coinbase Wallet app links do not work on a bare IP address. Open this site by its domain name on your phone."))}</div>`}
      <button class="link" id="phoneUseChrome" type="button">${esc(t("Continue in this browser"))}</button>
    </div>`;
  let active = true;
  const appUrl = (app) => (app === "metamask" ? metamaskAppUrl() : coinbaseAppUrl());
  const appIntent = (app) => (app === "metamask" ? loadMetaMaskIntent() : loadCoinbaseIntent());
  const appButton = (app) => (root.querySelector
    ? root.querySelector(app === "metamask" ? "#phoneOpenMetaMask" : "#phoneOpenCoinbase") : null);
  const cleanup = () => {
    active = false;
  };
  const useChrome = () => {
    cleanup();
    root.innerHTML = "";
    renderQscLogin(root, onSignedIn);
  };
  const showButtons = () => {
    if (!active) return;
    const hint = root.querySelector ? root.querySelector("#phoneEntryHint") : null;
    if (hint) {
      hint.textContent = t("QSwap opens inside the MetaMask or Coinbase Wallet app on this phone. Log in with your QSC wallet there once. If the app does not open, install MetaMask or Coinbase Wallet first.");
    }
    for (const app of ["metamask", "coinbase"]) {
      const b = appButton(app);
      if (b) { b.hidden = false; b.disabled = false; }
    }
  };
  const startProbe = (app) => {
    if (!active) return;
    // Already inside a wallet app browser (or a wallet is injected): keep
    // this page and show the QSC login instead of opening a second copy.
    if (isWalletBrowser() || window.ethereum) {
      useChrome();
      return;
    }
    const hint = root.querySelector ? root.querySelector("#phoneEntryHint") : null;
    if (hint) {
      hint.textContent = app === "metamask"
        ? t("Opening MetaMask… If nothing opens, install MetaMask first.")
        : t("Opening Coinbase Wallet… If nothing opens, install Coinbase Wallet first.");
    }
    if (android) {
      // If the app is missing, Chrome loads our fallback URL and this page
      // runs again for the next app.
      appIntent(app).then((url) => {
        if (!active) return;
        location.href = url;
      }).catch(showButtons);
      // If the phone does not open the app, show the buttons as a second try.
      setTimeout(() => {
        const btn = appButton(app);
        if (btn && !btn.hidden) return;
        showButtons();
      }, 1800);
    } else {
      // iPhone and other phones cannot detect an app from the browser.
      // Show the app buttons and open the link when the user taps it.
      showButtons();
    }
  };
  for (const app of ["metamask", "coinbase"]) {
    const btn = appButton(app);
    if (btn) btn.onclick = () => {
      btn.disabled = true;
      if (android) startProbe(app);
      else { clearPhoneWalletMissing(); location.href = appUrl(app); }
    };
  }
  const chromeBtn = root.querySelector ? root.querySelector("#phoneUseChrome") : null;
  if (chromeBtn) chromeBtn.onclick = () => useChrome();
  // With both apps still possible, wait for the user to pick one. When only
  // one app is left, try it directly.
  if (hostOk && android && !both && !isWalletBrowser() && !window.ethereum) {
    startProbe(first);
  }
}

let cbLoader = null;
function loadCoinbaseWallet() {
  const ready = window.QSwapCoinbaseWallet && window.QSwapCoinbaseWallet.createCoinbaseWalletSDK;
  if (ready) return Promise.resolve(ready);
  if (!cbLoader) {
    cbLoader = new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = "/vendor/coinbase_wallet.js";
      s.onload = () => {
        const lib = window.QSwapCoinbaseWallet && window.QSwapCoinbaseWallet.createCoinbaseWalletSDK;
        if (lib) resolve(lib);
        else { cbLoader = null; reject(new Error(t("Coinbase Wallet library did not load."))); }
      };
      s.onerror = () => {
        cbLoader = null;
        reject(new Error(t("Coinbase Wallet library did not load.")));
      };
      (document.head || document.body).appendChild(s);
    });
  }
  return cbLoader;
}

async function coinbaseWalletProvider() {
  if (ethWal.cbProvider) return ethWal.cbProvider;
  if (isCoinbaseBrowser() && window.ethereum) {
    ethWal.cbProvider = window.ethereum;
    return ethWal.cbProvider;
  }
  const createCoinbaseWalletSDK = await loadCoinbaseWallet();
  const chainId = Number(state.status.eth.chain_id);
  const sdk = createCoinbaseWalletSDK({
    appName: "QSwap",
    appChainIds: [chainId],
    preference: { options: "eoaOnly" },
  });
  ethWal.cbProvider = sdk.getProvider();
  return ethWal.cbProvider;
}

function releaseEthSigner() {
  ethWal.signer = null;
  ethWal.provider = null;
  ethWal.balance = null;
  ethWal.tokens = {};
}

function ethRpcProvider() {
  const st = state.status;
  if (!st) throw new Error(t("App status is not loaded."));
  if (typeof ethers === "undefined") throw new Error(t("ethers.js did not load."));
  const provider = new ethers.JsonRpcProvider(st.eth.rpc,
    Number(st.eth.chain_id), { staticNetwork: true, cacheTimeout: -1 });
  provider.pollingInterval = 500;
  return provider;
}

async function refreshEthBalance() {
  ethWal.balance = null;
  ethWal.tokens = {};
  if (!ethWal.address || !ethWal.provider) return;
  try {
    const wei = await ethWal.provider.getBalance(ethWal.address);
    ethWal.balance = fmtNum(Number(ethers.formatEther(wei)), 6);
  } catch (e) { /* balance is shown as – */ }
  for (const a of ethAssets()) {
    if (a.native) continue;
    try {
      const token = new ethers.Contract(a.address,
        ["function balanceOf(address) view returns (uint256)"], ethWal.provider);
      const raw = await token.balanceOf(ethWal.address);
      ethWal.tokens[a.symbol] = fmtNum(Number(ethers.formatUnits(raw, a.decimals)), 6);
    } catch (e) { /* token balance is shown as – */ }
  }
}

async function tryMetaMaskSilent() {
  if (!window.ethereum || typeof ethers === "undefined") return false;
  try {
    const accounts = await window.ethereum.request({ method: "eth_accounts" });
    if (!accounts || !accounts.length) return false;
    const provider = new ethers.BrowserProvider(window.ethereum);
    const network = await provider.getNetwork();
    if (Number(network.chainId) !== Number(state.status.eth.chain_id)) return false;
    ethWal.provider = provider;
    ethWal.signer = await provider.getSigner(accounts[0]);
    ethWal.address = ethers.getAddress(accounts[0]);
    localStorage.setItem(ETH_STORE + "address", ethWal.address);
    await refreshEthBalance();
    return true;
  } catch (e) { return false; }
}

async function requestEthChain(rawProvider, chainId) {
  const hexChain = "0x" + chainId.toString(16);
  try {
    await rawProvider.request({ method: "wallet_switchEthereumChain",
      params: [{ chainId: hexChain }] });
  } catch (err) {
    if (err && err.code === 4902) {
      try {
        await rawProvider.request({
          method: "wallet_addEthereumChain",
          params: [{
            chainId: hexChain,
            chainName: `QSwap Devnet (chain ${chainId})`,
            rpcUrls: [state.status.eth.rpc],
            nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
          }],
        });
      } catch (addErr) {
        if (addErr && addErr.code === 4001) {
          throw new Error(t("Network add rejected in MetaMask."));
        }
        throw new Error(t("Could not add chain {chain} to MetaMask: {msg}", {
          chain: chainId, msg: addErr && addErr.message ? addErr.message : addErr,
        }));
      }
      try {
        await rawProvider.request({ method: "wallet_switchEthereumChain",
          params: [{ chainId: hexChain }] });
      } catch (swErr) {
        if (swErr && swErr.code === 4001) {
          throw new Error(t("Network switch rejected in MetaMask."));
        }
      }
    } else if (err && err.code === 4001) {
      throw new Error(t("Network switch rejected in MetaMask."));
    }
  }
}

async function connectMetaMask() {
  if (!window.ethereum) {
    throw new Error(t("MetaMask is not installed in this browser."));
  }
  if (typeof ethers === "undefined") throw new Error(t("ethers.js did not load."));
  const chainId = Number(state.status.eth.chain_id);
  await requestEthChain(window.ethereum, chainId);
  const accounts = await window.ethereum.request({ method: "eth_requestAccounts" });
  if (!accounts || !accounts.length) throw new Error(t("MetaMask returned no account."));
  const provider = new ethers.BrowserProvider(window.ethereum);
  const network = await provider.getNetwork();
  if (Number(network.chainId) !== chainId) {
    throw new Error(t("Switch MetaMask to chain {chain} and try again.", { chain: chainId }));
  }
  ethWal.provider = provider;
  ethWal.signer = await provider.getSigner(accounts[0]);
  ethWal.source = "metamask";
  ethWal.address = ethers.getAddress(accounts[0]);
  localStorage.setItem(ETH_STORE + "source", "metamask");
  localStorage.setItem(ETH_STORE + "address", ethWal.address);
  await refreshEthBalance();
}

/* Keep the page in this browser and link it to the Coinbase Wallet app on
   the phone. The app opens by the Coinbase Wallet connect link. */
async function attachCoinbaseWallet(raw, account) {
  if (typeof ethers === "undefined") throw new Error(t("ethers.js did not load."));
  const chainId = Number(state.status.eth.chain_id);
  const provider = new ethers.BrowserProvider(raw);
  let network = await provider.getNetwork();
  if (Number(network.chainId) !== chainId) {
    const hexChain = "0x" + chainId.toString(16);
    try {
      await raw.request({ method: "wallet_switchEthereumChain",
        params: [{ chainId: hexChain }] });
    } catch (err) {
      if (err && err.code === 4001) {
        throw new Error(t("Network switch rejected in Coinbase Wallet."));
      }
    }
    network = await provider.getNetwork();
    if (Number(network.chainId) !== chainId) {
      throw new Error(t("Switch Coinbase Wallet to chain {chain} and try again.", { chain: chainId }));
    }
  }
  ethWal.provider = provider;
  ethWal.signer = await provider.getSigner(account);
  ethWal.source = "coinbase";
  ethWal.address = ethers.getAddress(account);
  localStorage.setItem(ETH_STORE + "source", "coinbase");
  localStorage.setItem(ETH_STORE + "address", ethWal.address);
  await refreshEthBalance();
}

async function connectCoinbaseWallet() {
  if (typeof ethers === "undefined") throw new Error(t("ethers.js did not load."));
  const raw = await coinbaseWalletProvider();
  let accounts;
  try {
    accounts = await raw.request({ method: "eth_requestAccounts" });
  } catch (err) {
    if (err && err.code === 4001) {
      throw new Error(t("Connection rejected in Coinbase Wallet."));
    }
    throw new Error(err && err.message ? err.message : t("Could not connect Coinbase Wallet."));
  }
  if (!accounts || !accounts.length) {
    throw new Error(t("Coinbase Wallet returned no account."));
  }
  await attachCoinbaseWallet(raw, accounts[0]);
  stopCoinbaseRetry();
}

async function tryCoinbaseSilent() {
  if (typeof ethers === "undefined") return false;
  try {
    const raw = await coinbaseWalletProvider();
    const accounts = await raw.request({ method: "eth_accounts" });
    if (!accounts || !accounts.length) {
      // The SDK may not have saved the account yet (for example while the
      // Coinbase Wallet app returns to this browser). Drop this provider so
      // the next try reads the SDK state again.
      if (!ethWalletActive()) ethWal.cbProvider = null;
      return false;
    }
    await attachCoinbaseWallet(raw, accounts[0]);
    return true;
  } catch (e) {
    if (!ethWalletActive()) ethWal.cbProvider = null;
    return false;
  }
}

function attachLocalWallet(wallet, provider) {
  ethWal.provider = provider;
  ethWal.signer = wallet.connect(provider);
  ethWal.source = "local";
  ethWal.address = wallet.address;
  localStorage.setItem(ETH_STORE + "source", "local");
  localStorage.setItem(ETH_STORE + "address", wallet.address);
}

async function unlockLocalWallet(password) {
  const ks = localStorage.getItem(ETH_STORE + "keystore");
  if (!ks) throw new Error(t("No browser wallet is saved in this browser."));
  const wallet = await ethers.Wallet.fromEncryptedJson(ks, password);
  attachLocalWallet(wallet, ethRpcProvider());
  await refreshEthBalance();
}

async function createLocalWallet(password) {
  const wallet = ethers.Wallet.createRandom();
  const ks = await wallet.encrypt(password);
  localStorage.setItem(ETH_STORE + "keystore", ks);
  attachLocalWallet(wallet, ethRpcProvider());
  await refreshEthBalance();
}

async function importLocalWallet(jsonText, password) {
  const ks = jsonText.trim();
  const wallet = await ethers.Wallet.fromEncryptedJson(ks, password);
  localStorage.setItem(ETH_STORE + "keystore", ks);
  attachLocalWallet(wallet, ethRpcProvider());
  await refreshEthBalance();
}

function exportKeystore() {
  const ks = localStorage.getItem(ETH_STORE + "keystore");
  if (!ks) return;
  const blob = new Blob([ks], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `qswap-eth-${(ethWal.address || "wallet").slice(2, 10)}.json`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

function removeLocalWallet() {
  releaseEthSigner();
  localStorage.removeItem(ETH_STORE + "keystore");
  if (ethWal.source === "local") {
    ethWal.source = null;
    ethWal.address = null;
    localStorage.removeItem(ETH_STORE + "source");
    localStorage.removeItem(ETH_STORE + "address");
  }
  renderSwapForm();
  renderWalletModal();
  toast(t("Browser wallet removed."), "ok");
}

async function sendEthTx(req, wait = false) {
  if (!ethWalletActive()) throw new Error(t("Unlock the browser ETH wallet first."));
  let tx;
  try {
    const payload = {
      to: req.to, data: req.data, value: BigInt(req.value || 0),
      chainId: Number(req.chain_id),
    };
    if (req.gas_limit) payload.gasLimit = BigInt(req.gas_limit);
    tx = await ethWal.signer.sendTransaction(payload);
    if (wait) await tx.wait();
  } catch (err) {
    if (err && (err.code === "ACTION_REJECTED" || err.code === 4001)) {
      throw new Error(t("Transaction rejected in the wallet."));
    }
    if (err && err.shortMessage) throw new Error(err.shortMessage);
    throw new Error(err && err.message ? err.message : t("Wallet transaction failed."));
  }
  return tx.hash;
}

async function submitTxRetry(view, body) {
  for (let i = 0; ; i += 1) {
    try {
      return await api(`/api/swaps/${view.id}/submitted`, {
        method: "POST", body,
      });
    } catch (e) {
      const wait = /not confirmed yet/i.test(e && e.message ? e.message : "");
      if (!wait || i >= 20) throw e;
      await new Promise((r) => setTimeout(r, 15000));
    }
  }
}

async function completeTxRequest(view, req) {
  let out;
  let body;
  if (String(req.kind || "").endsWith("_qsc")) {
    if (!QSC_WALLET.wal.sk) throw new Error(t("Unlock your QSC wallet to sign this transaction."));
    toast(t("Confirm the QSC transaction in your browser wallet."), "ok");
    const signature = await QSC_WALLET.signHash(req.hash);
    toast(t("Transaction sent. Waiting for the QSC node…"), "ok");
    body = { kind: req.kind, signature };
  } else {
    const approvals = req.approvals || [];
    for (const ap of approvals) {
      toast(t("Approve the token for the swap contract in your wallet."), "ok");
      await sendEthTx(ap, true);
    }
    if (approvals.length) {
      toast(t("Approval confirmed. Confirm the lock transaction in your wallet."), "ok");
    }
    const txHash = await sendEthTx(req);
    toast(t("Transaction sent. Waiting for the network…"), "ok");
    body = { kind: req.kind, tx: txHash };
  }
  try {
    out = await submitTxRetry(view, body);
  } catch (e) {
    // The transaction is already sent. Never cancel the order now.
    if (e && typeof e === "object") e.txSent = true;
    throw e;
  }
  state.active = out;
  state.activeId = out.id;
  renderActive();
  await refreshSwaps();
  if (ethWalletActive()) {
    await refreshEthBalance();
    state.lastEthBalanceAt = Date.now();
  }
  await refreshStatus();
  return out;
}

/* ---- tabs ---------------------------------------------------------- */
function switchTab(tab) {
  if (tab === "maker" && !(state.status && state.status.is_maker)) tab = "swap";
  state.tab = tab;
  $$(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${tab}`));
}

/* ---- status -------------------------------------------------------- */
async function refreshStatus() {
  state.status = await api("/api/status");
  state.lastStatusAt = Date.now();
  renderStatus();
}

function renderStatus() {
  renderNetBadge();
  renderSwapForm();
  const maker = !!(state.status && state.status.is_maker);
  const makerTab = document.querySelector('.tab[data-tab="maker"]');
  if (makerTab) makerTab.hidden = !maker;
  if (!maker && state.tab === "maker") switchTab("swap");
  if (maker) renderMaker();
}

function renderNetBadge() {
  const el = $("#netBadge");
  const st = state.status;
  if (!st) {
    el.innerHTML = `<span class="dot down"></span>${esc(t("offline"))}`;
    return;
  }
  const q = st.qsc.height != null ? `QSC #${st.qsc.height}` : "QSC –";
  const e = st.eth.block != null ? `ETH #${st.eth.block}` : "ETH –";
  el.innerHTML = `<span class="dot"></span><span class="net-name">${esc(st.network)}</span>
    <span class="net-sep"></span><span>${esc(q)}</span>
    <span class="net-sep"></span><span>${esc(e)}</span>`;
  el.title = (st.errors && st.errors.length) ? st.errors.join("\n") : t("Nodes connected");
  if (st.errors && st.errors.length) el.classList.add("warn");
  else el.classList.remove("warn");
  const logoutBtn = $("#logoutBtn");
  if (logoutBtn) logoutBtn.hidden = !st.auth;
}

/* Show that the backend does not answer. The next status reply restores
   the normal badge with the current block heights. */
function markNetOffline() {
  const el = $("#netBadge");
  if (!el) return;
  const st = state.status;
  const name = st && st.network
    ? `<span class="net-name">${esc(st.network)}</span><span class="net-sep"></span>` : "";
  el.innerHTML = `<span class="dot down"></span>${name}<span>${esc(t("offline"))}</span>`;
  el.title = t("The app backend is not reachable.");
  el.classList.add("warn");
}

/* ---- swap form ----------------------------------------------------- */
function renderSwapForm() {
  const st = state.status;
  if (st && st.user && ethWal.mode !== "browser") {
    ethWal.mode = "browser";
    localStorage.setItem(ETH_STORE + "mode", ethWal.mode);
  }
  const dir = state.direction;
  const sendIsEth = dir === "eth_to_qsc";
  fillAssetSelects();
  const asset = assetMeta();
  const assetLabel = asset.label;
  $("#assetIn").hidden = !sendIsEth;
  $("#tokenIn").hidden = sendIsEth;
  $("#assetOut").hidden = sendIsEth;
  $("#tokenOut").hidden = !sendIsEth;
  const w = (st && st.wallets && st.wallets.taker) || {};
  const walletLogin = !!(st && st.user);
  const useBrowser = sendIsEth && ethWalletActive();
  let bal;
  if (sendIsEth) {
    if (walletLogin && !useBrowser) bal = null;
    else if (asset.native) bal = useBrowser ? ethWal.balance : w.eth_balance;
    else bal = useBrowser ? (ethWal.tokens || {})[asset.symbol]
      : (w.tokens || {})[asset.symbol];
  } else {
    bal = w.qsc_balance;
  }
  const balLabel = sendIsEth ? assetLabel : "QSC";
  $("#balIn").textContent = bal != null ? `${bal} ${balLabel}` : "–";
  const s = (st && st.settings) || { min_qsc: 1000, max_qsc: 100000 };
  const buy = asset.buy_price != null ? asset.buy_price : 0.105;
  const sell = asset.sell_price != null ? asset.sell_price : 0.095;
  $("#rateLine").textContent = t("Buy: 1 QSC = {buy} {asset} · Sell: 1 QSC = {sell} {asset}",
    { buy, asset: assetLabel, sell });
  const addrEl = $("#assetAddress");
  if (addrEl) addrEl.innerHTML = ethAssets().filter((a) => !a.native).map((a) =>
    `${esc(t("{asset} contract:", { asset: a.label }))} <code>${esc(a.address)}</code>`).join("<br>");
  $("#limitLine").textContent = t("Limits {min}–{max} QSC", { min: s.min_qsc, max: s.max_qsc });
  $("#timeoutLine").textContent = st ? `T1 ${st.t1_seconds}s · T2 ${st.t2_seconds}s` : "";
  $$("#dirSeg button").forEach((b) => {
    b.classList.toggle("active", b.dataset.dir === dir);
  });
  renderEthWallet();
  updateQuote();
}

function fillAssetSelects() {
  const assets = ethAssets();
  if (!assets.some((a) => a.symbol === state.asset)) state.asset = assets[0] ? assets[0].symbol : "";
  const sig = assets.map((a) => `${a.symbol}:${a.sell_enabled === false ? 0 : 1}`).join(",");
  for (const id of ["#assetIn", "#assetOut"]) {
    const sel = $(id);
    if (!sel) continue;
    if (sel.dataset.sig !== sig) {
      sel.innerHTML = assets.map((a) => {
        const off = id === "#assetOut" && a.sell_enabled === false;
        return `<option value="${esc(a.symbol)}"${off ? " disabled" : ""}>${esc(a.label)}${off ? esc(t(" (pool below 1000)")) : ""}</option>`;
      }).join("");
      sel.dataset.sig = sig;
    }
    sel.value = state.asset;
  }
}

function updateQuote() {
  const st = state.status;
  const s = (st && st.settings) || { min_qsc: 1000, max_qsc: 100000 };
  const raw = $("#amountIn").value.trim();
  const amt = Number(raw);
  const hint = $("#formHint");
  const btn = $("#startBtn");
  let out = "";
  let ok = false;
  let msg = "";
  const isEth = state.direction === "eth_to_qsc";
  const asset = assetMeta();
  const assetLabel = asset.label;
  const outDisabled = !isEth && asset.sell_enabled === false;
  if (outDisabled) {
    msg = t("QSC → {asset} is disabled: the maker {asset} pool is below 1000 {asset}.", { asset: assetLabel });
  } else if (!raw) {
    msg = t("Enter an amount to get a quote.");
  } else if (!isFinite(amt) || amt <= 0) {
    msg = t("Enter a positive number.");
  } else {
    const buyPrice = Number(asset.buy_price != null ? asset.buy_price : 0.105);
    const sellPrice = Number(asset.sell_price != null ? asset.sell_price : 0.095);
    const dec = Number(asset.decimals) || 6;
    const ethIn = isEth ? floorDec(amt, dec) : null;
    const qscIn = isEth ? null : floorDec(amt, 9);
    const qsc = isEth ? floorDec(ethIn / buyPrice, 9) : qscIn;
    const ethAmt = isEth ? ethIn : floorDec(qsc * sellPrice, dec);
    const outPlaces = asset.native ? 12 : Math.min(dec, 8);
    out = isEth ? fmtNum(qsc, 9) : fmtNum(ethAmt, outPlaces);
    const minAsset = Number(asset.min_amount || 0);
    const minAssetText = `${asset.min_amount} ${assetLabel}`;
    const dirPrice = isEth ? buyPrice : sellPrice;
    const minQsc = numOr(s.min_qsc, 1000);
    const maxQsc = numOr(s.max_qsc, 100000);
    const maxAssetText = `${fmtNum(maxQsc * dirPrice, outPlaces)} ${assetLabel}`;
    const minAssetOut = `${fmtNum(minQsc * dirPrice, outPlaces)} ${assetLabel}`;
    const maker = (st && st.wallets && st.wallets.maker) || {};
    const tk = (st && st.wallets && st.wallets.taker) || {};
    const walletLogin = !!(st && st.user);
    let have = null;
    if (isEth) {
      if (!walletLogin || ethWalletActive()) {
        have = ethWalletActive() ? (ethWal.tokens || {})[asset.symbol]
          : (tk.tokens || {})[asset.symbol];
      }
    } else {
      have = tk.qsc_balance;
    }
    const need = isEth ? ethIn : qscIn;
    const haveLabel = isEth ? assetLabel : "QSC";
    if (walletLogin && !ethWalletActive()) {
      msg = t("Connect and unlock a browser ETH wallet first.");
    } else if (qsc < minQsc - 1e-12) {
      msg = t("Minimum swap is {min} QSC ({out}).", { min: minQsc, out: minAssetOut });
    } else if (qsc > maxQsc + 1e-12) {
      msg = t("Maximum swap is {max} QSC ({out}).", { max: maxQsc, out: maxAssetText });
    } else if (isEth && amt < minAsset - 1e-12) {
      msg = t("Minimum {asset} amount is {min}.", { asset: assetLabel, min: minAssetText });
    } else if (!isEth && ethAmt < minAsset - 1e-12) {
      msg = t("Minimum {asset} amount is {min}.", { asset: assetLabel, min: minAssetText });
    } else if (have != null && isFinite(Number(have))
        && need > Number(have) + 1e-9) {
      msg = t("Your {asset} balance is too low. You have {bal} {asset}.",
        { asset: haveLabel, bal: fmtNum(Number(have), isEth ? outPlaces : 9) });
    } else if (isEth && maker && maker.qsc_balance != null
        && qsc > Number(maker.qsc_balance) + 1e-12) {
      msg = t("The maker does not have enough QSC for this swap. Maximum is {max} QSC.",
        { max: fmtNum(Number(maker.qsc_balance)) });
    } else if (!isEth && maker && maker.tokens && maker.tokens[asset.symbol] != null
        && ethAmt > Number(maker.tokens[asset.symbol]) + 1e-12) {
      msg = t("The maker does not have enough {asset} for this swap. Maximum is {max} {asset}.",
        { asset: assetLabel, max: fmtNum(Number(maker.tokens[asset.symbol]), outPlaces) });
    } else {
      msg = isEth
        ? t("You lock {amt} {asset} first. The maker locks {out} QSC after that.",
          { amt: fmtNum(amt, 12), asset: assetLabel, out })
        : t("You lock {amt} QSC first. The maker locks {out} {asset} after that.",
          { amt: fmtNum(amt), out, asset: assetLabel });
      ok = true;
    }
  }
  $("#amountOut").value = out;
  hint.textContent = msg;
  hint.className = "hint" + ((raw || outDisabled) && !ok ? " warn" : "");
  btn.disabled = !ok || state.busy;
  btn.textContent = state.busy ? t("Starting swap…") : t("Start swap");
  renderTakerAddrs();
}

/* Taker addresses in use: QSC wallet (browser login or app taker) and the
   Ethereum wallet (browser wallet or app taker). */
function renderTakerAddrs() {
  const el = $("#takerAddrs");
  if (!el) return;
  const st = state.status;
  const w = (st && st.wallets && st.wallets.taker) || {};
  const qsc = w.qsc || "";
  let eth = "";
  if (ethWalletActive()) eth = ethWal.address || "";
  else if (!(st && st.user)) eth = w.eth || "";
  const item = (label, addr) => (addr
    ? `<span class="taker-addr"><span class="k">${esc(label)}</span><code title="${esc(addr)}">${esc(shortHash(addr))}</code></span>`
    : "");
  el.innerHTML = item(t("Taker QSC"), qsc) + item(t("Taker ETH"), eth);
  el.hidden = !el.innerHTML;
}

/* Browser taker swap secrets: made here and kept in this browser until the
   claim, so the server never sees the secret before the claim. */
const SECRET_KEY = "qswap.secrets.v1";
function loadSecrets() {
  try { return JSON.parse(localStorage.getItem(SECRET_KEY) || "{}") || {}; }
  catch (e) { return {}; }
}
function saveSwapSecret(id, secret) {
  try {
    const all = loadSecrets();
    all[id] = secret;
    localStorage.setItem(SECRET_KEY, JSON.stringify(all));
  } catch (e) { /* storage is blocked */ }
}
function getSwapSecret(id) { return loadSecrets()[id] || ""; }
function dropSwapSecret(id) {
  try {
    const all = loadSecrets();
    if (all[id]) {
      delete all[id];
      localStorage.setItem(SECRET_KEY, JSON.stringify(all));
    }
  } catch (e) { /* ignore */ }
}

async function startSwap() {
  if (state.busy) return;
  const raw = $("#amountIn").value.trim();
  state.busy = true;
  updateQuote();
  try {
    const walletLogin = !!(state.status && state.status.user);
    const useBrowser = ethWalletActive() && (state.direction === "eth_to_qsc" || walletLogin);
    if (walletLogin && !ethWalletActive()) {
      throw new Error(t("Connect and unlock a browser ETH wallet first."));
    }
    const body = { direction: state.direction, amount: raw,
      eth_asset: state.asset };
    if (state.status && state.status.quote && state.status.quote.id) {
      body.quote_id = state.status.quote.id;
    }
    if (useBrowser) body.taker_eth = ethWal.address;
    let swapSecret = "";
    if (walletLogin && typeof QSC_KEYS !== "undefined") {
      swapSecret = QSC_KEYS.newSecret();
      const rule = (state.status && state.status.qsc
        && state.status.qsc.hash_rule) || "keccak512";
      const hashes = await QSC_KEYS.secretHashes(swapSecret, rule);
      body.hash_eth = hashes.hash_eth;
      body.hash_qsc = hashes.hash_qsc;
    }
    const view = await api("/api/swaps", { method: "POST", body });
    if (swapSecret) saveSwapSecret(view.id, swapSecret);
    state.activeId = view.id;
    state.active = view;
    $("#amountIn").value = "";
    switchTab("swap");
    if (view.tx_request) {
      const isQsc = String(view.tx_request.kind || "").endsWith("_qsc");
      toast(isQsc ? t("Confirm the QSC lock in your browser wallet.") : t("Confirm the lock in your Ethereum wallet."), "ok");
      try {
        await completeTxRequest(view, view.tx_request);
        toast(isQsc ? t("QSC locked. The maker is next.") : t("Locked. The maker is next."), "ok");
      } catch (err) {
        if (!(err && err.txSent)) {
          try {
            state.active = await api(`/api/swaps/${view.id}/cancel`, { method: "POST" });
          } catch (e2) { /* the order stays open without a lock */ }
        }
        toast(err.message, "error");
      }
    } else {
      toast(t("Swap started. Watch the steps on the right."), "ok");
    }
    renderActive();
    await refreshSwaps();
    await refreshStatus();
  } catch (e) {
    toast(e.message, "error");
  } finally {
    state.busy = false;
    updateQuote();
  }
}

/* ---- wallet UI ----------------------------------------------------- */
function renderEthWallet() {
  const box = $("#ethWalletBox");
  if (!box) return;
  $$("#ethModeSeg button").forEach((b) => {
    b.classList.toggle("active", b.dataset.ethmode === ethWal.mode);
  });
  const st = state.status;
  if (ethWal.mode === "app") {
    const w = (st && st.wallets && st.wallets.taker) || {};
    box.innerHTML = `<div class="wallet-box-line"><span class="muted">${esc(t("Signs with the app taker wallet"))}</span></div>`;
    return;
  }
  if (typeof ethers === "undefined") {
    box.innerHTML = `<div class="hint warn">${esc(t("The browser wallet library did not load. Check your connection and reload."))}</div>`;
    return;
  }
  if (ethWalletActive()) {
    const src = ethSourceLabel();
    box.innerHTML = `<div class="wallet-box-line">
      <span class="pill ok">${esc(src)}</span>
      <span class="bal">${esc(ethWal.balance ?? "–")} ETH</span>
      <button class="link" id="ethWalletOpen" type="button">${esc(t("Manage"))}</button></div>`;
    $("#ethWalletOpen").onclick = openWalletModal;
    return;
  }
  const hasLocal = !!localStorage.getItem(ETH_STORE + "keystore");
  const unlockable = hasLocal || (ethWal.source === "metamask" && !!window.ethereum)
    || (ethWal.source === "coinbase" && isMobileBrowser());
  const label = unlockable ? t("Unlock wallet") : t("Connect Ethereum wallet");
  box.innerHTML = `<div class="wallet-box-line">
    <span class="muted">${hasLocal ? esc(t("Wallet saved in this browser. It is locked.")) : esc(t("No browser wallet connected."))}</span>
    <button class="btn ghost sm" id="ethWalletOpen" type="button">${esc(label)}</button></div>`;
  $("#ethWalletOpen").onclick = openWalletModal;
}

function openWalletModal() {
  const gate = $("#walletGate");
  if (!gate) return;
  gate.hidden = false;
  renderWalletModal();
}

function closeWalletModal() {
  const gate = $("#walletGate");
  if (gate) gate.hidden = true;
}

function walletError(message) {
  const hint = $("#ethHint");
  if (!hint) { toast(message, "error"); return; }
  hint.textContent = message;
  hint.hidden = false;
}

function renderWalletModal() {
  const body = $("#walletBody");
  if (!body || $("#walletGate").hidden) return;
  if (typeof ethers === "undefined") {
    body.innerHTML = `<div class="hint warn">${esc(t("The browser wallet library did not load. Reload the page and try again."))}</div>`;
    return;
  }
  if (ethWalletActive()) {
    const local = ethWal.source === "local";
    body.innerHTML = `
      <div class="wallet-modal-addr">
        <span class="field-label">${esc(t("Connected wallet"))}</span>
        <span class="muted">${local ? esc(t("Browser wallet, encrypted with your password")) : esc(ethSourceLabel())} · ${esc(ethWal.balance ?? "–")} ETH</span>
      </div>
      <div class="wallet-modal-actions">
        ${local ? `<button class="btn ghost sm" id="ethExport" type="button">${esc(t("Export keystore"))}</button>
          <button class="btn ghost sm" id="ethLock" type="button">${esc(t("Lock"))}</button>
          <button class="btn ghost sm danger" id="ethRemove" type="button">${esc(t("Remove wallet"))}</button>`
          : `<button class="btn ghost sm" id="ethDisconnect" type="button">${esc(t("Disconnect"))}</button>`}
      </div>`;
    if ($("#ethExport")) $("#ethExport").onclick = exportKeystore;
    if ($("#ethLock")) $("#ethLock").onclick = () => {
      releaseEthSigner();
      toast(t("Browser wallet locked."), "ok");
      renderSwapForm();
      renderWalletModal();
    };
    if ($("#ethRemove")) $("#ethRemove").onclick = removeLocalWallet;
    if ($("#ethDisconnect")) $("#ethDisconnect").onclick = async () => {
      stopCoinbaseRetry();
      const cb = ethWal.cbProvider;
      ethWal.cbProvider = null;
      releaseEthSigner();
      ethWal.source = null;
      ethWal.address = null;
      localStorage.removeItem(ETH_STORE + "source");
      localStorage.removeItem(ETH_STORE + "address");
      renderSwapForm();
      renderWalletModal();
      if (cb && typeof cb.disconnect === "function") {
        try { await cb.disconnect(); } catch (e) { /* already closed */ }
      }
    };
    return;
  }
  // On phones, the local browser wallet is off. The Coinbase Wallet app
  // browser is the only Ethereum wallet. On a computer it stays available.
  const mobile = isMobileBrowser();
  const hasLocal = !mobile && !!localStorage.getItem(ETH_STORE + "keystore");
  const parts = [];
  if (hasLocal) {
    parts.push(`<form id="unlockForm" class="wallet-form">
      <div class="field-label">${esc(t("Unlock the wallet saved in this browser"))}</div>
      <input class="login-input" id="ethPass" type="password" placeholder="${esc(t("Wallet password"))}" autocomplete="current-password" required>
      <div class="wallet-modal-actions"><button class="btn primary sm" type="submit">${esc(t("Unlock"))}</button>
        <button class="btn ghost sm danger" id="ethRemoveLocked" type="button">${esc(t("Remove wallet"))}</button></div>
    </form>`);
  }
  parts.push(`<div class="wallet-section-title">${hasLocal ? esc(t("Or use another wallet")) : esc(t("Choose an Ethereum wallet"))}</div>`);
  if (!mobile) {
    parts.push(`<div class="muted small">${esc(t("On a computer, use MetaMask in Chrome. On a phone, use the MetaMask or Coinbase Wallet app."))}</div>`);
  }
  if (isCoinbaseBrowser()) {
    parts.push(`<div class="muted small">${esc(t("Connect your Coinbase Wallet in this browser."))}</div>
      <button class="btn primary sm" id="ethCoinbaseWallet" type="button">${esc(t("Connect Coinbase Wallet"))}</button>`);
  } else if (isMetaMaskBrowser()) {
    parts.push(`<div class="muted small">${esc(t("Connect your MetaMask in this browser."))}</div>
      <button class="btn primary sm" id="ethMetaMask" type="button">${esc(t("Connect MetaMask"))}</button>`);
  } else if (window.ethereum) {
    parts.push(`<button class="btn primary sm" id="ethMetaMask" type="button">${esc(t("Connect MetaMask"))}</button>`);
  } else if (isMobileBrowser()) {
    const mmMissing = phoneMetaMaskMissing();
    const cbMissing = phoneCoinbaseMissing();
    if (coinbaseWalletBlockedHost()) {
      parts.push(`<div class="muted small">${esc(t("The MetaMask and Coinbase Wallet app links do not work on a bare IP address. Open this site by its domain name on your phone."))}</div>`);
    } else if (mmMissing && cbMissing) {
      parts.push(`<div class="muted small">${esc(t("MetaMask and Coinbase Wallet are not installed. Install one to connect an Ethereum wallet on this phone."))}</div>`);
    } else {
      parts.push(`<div class="muted small">${esc(t("QSwap opens inside the MetaMask or Coinbase Wallet app on this phone. Log in with your QSC wallet there once. If the app does not open, install MetaMask or Coinbase Wallet first."))}</div>`);
      if (!mmMissing) parts.push(`<button class="btn primary sm" id="ethMetaMaskApp" type="button">${esc(t("Open in MetaMask"))}</button>`);
      if (!cbMissing) parts.push(`<button class="btn primary sm" id="ethCoinbaseWallet" type="button">${esc(t("Open in Coinbase Wallet"))}</button>`);
    }
  } else {
    parts.push(`<div class="muted small">${esc(t("MetaMask is not installed in this browser."))}</div>`);
  }
  if (mobile) {
    parts.push(`<div class="hint warn" id="ethHint" hidden></div>`);
  } else parts.push(`<form id="createForm" class="wallet-form">
      <div class="field-label">${esc(t("Create a new browser wallet (encrypted with a password)"))}</div>
      <input class="login-input" id="newPass" type="password" placeholder="${esc(t("New password (at least 8 characters)"))}" autocomplete="new-password" minlength="8" required>
      <input class="login-input" id="newPass2" type="password" placeholder="${esc(t("Repeat password"))}" autocomplete="new-password" minlength="8" required>
      <button class="btn ghost sm" type="submit">${esc(t("Create wallet"))}</button>
    </form>
    <form id="importForm" class="wallet-form">
      <div class="field-label">${esc(t("Import an encrypted keystore file (ethers JSON)"))}</div>
      <input class="login-input file-input" id="importFile" type="file" accept=".json,application/json" required>
      <input class="login-input" id="importPass" type="password" placeholder="${esc(t("Keystore password"))}" autocomplete="off" required>
      <button class="btn ghost sm" type="submit">${esc(t("Import wallet"))}</button>
    </form>
    <div class="hint warn" id="ethHint" hidden></div>`);
  body.innerHTML = parts.join("");
  const unlockForm = $("#unlockForm");
  if (unlockForm) unlockForm.onsubmit = async (e) => {
    e.preventDefault();
    try {
      await unlockLocalWallet($("#ethPass").value);
      toast(t("Browser wallet unlocked."), "ok");
      renderSwapForm();
      renderWalletModal();
    } catch (err) {
      walletError(t("Wrong password or bad keystore file."));
    }
  };
  if ($("#ethRemoveLocked")) $("#ethRemoveLocked").onclick = removeLocalWallet;
  if ($("#ethMetaMask")) $("#ethMetaMask").onclick = async () => {
    try {
      await connectMetaMask();
      toast(t("MetaMask connected."), "ok");
      renderSwapForm();
      renderWalletModal();
    } catch (err) {
      walletError(err.message);
    }
  };
  if ($("#ethMetaMaskApp")) $("#ethMetaMaskApp").onclick = () => {
    openMetaMaskApp();
    const hint = $("#ethHint");
    if (hint) {
      hint.textContent = t("Opening MetaMask… If nothing opens, install MetaMask first.");
      hint.className = "hint";
      hint.hidden = false;
    }
  };
  if ($("#ethCoinbaseWallet")) $("#ethCoinbaseWallet").onclick = async () => {
    const btn = $("#ethCoinbaseWallet");
    const hint = $("#ethHint");
    if (!isCoinbaseBrowser()) {
      openCoinbaseWalletApp();
      if (hint) {
        hint.textContent = t("Opening Coinbase Wallet… If nothing opens, install Coinbase Wallet first.");
        hint.className = "hint";
        hint.hidden = false;
      }
      return;
    }
    btn.disabled = true;
    if (hint) {
      hint.textContent = t("Approve the connection in the Coinbase Wallet app, then return to this browser.");
      hint.className = "hint";
      hint.hidden = false;
    }
    try {
      await connectCoinbaseWallet();
      toast(t("Coinbase Wallet connected."), "ok");
      renderSwapForm();
      renderWalletModal();
    } catch (err) {
      walletError(err.message || t("Could not connect Coinbase Wallet."));
      btn.disabled = false;
    }
  };
  const createForm = $("#createForm");
  if (createForm) createForm.onsubmit = async (e) => {
    e.preventDefault();
    const p1 = $("#newPass").value;
    const p2 = $("#newPass2").value;
    if (p1.length < 8) return walletError(t("Use at least 8 characters for the password."));
    if (p1 !== p2) return walletError(t("The passwords do not match."));
    try {
      await createLocalWallet(p1);
      toast(t("Browser wallet created. Export the keystore file to back it up."), "ok");
      renderSwapForm();
      renderWalletModal();
    } catch (err) {
      walletError(err.message || t("Could not create the wallet."));
    }
  };
  const importForm = $("#importForm");
  if (importForm) importForm.onsubmit = async (e) => {
    e.preventDefault();
    const file = $("#importFile").files[0];
    if (!file) return walletError(t("Choose a keystore file first."));
    try {
      const text = await file.text();
      await importLocalWallet(text, $("#importPass").value);
      toast(t("Browser wallet imported and unlocked."), "ok");
      renderSwapForm();
      renderWalletModal();
    } catch (err) {
      walletError(t("Wrong password or invalid keystore file."));
    }
  };
}

function syncEthSource() {
  if (!ethWal.source) {
    const saved = localStorage.getItem(ETH_STORE + "source");
    if (saved === "metamask" || saved === "coinbase" || saved === "local") {
      ethWal.source = saved;
    }
  }
  return ethWal.source;
}

function hasCoinbaseState() {
  try {
    if (typeof localStorage.length === "number" && typeof localStorage.key === "function") {
      for (let i = 0; i < localStorage.length; i += 1) {
        const k = localStorage.key(i) || "";
        if (k.includes("walletlink") || k.startsWith("-CBWSDK")) return true;
      }
    }
  } catch (e) { /* ignore */ }
  return false;
}

/* Inside the MetaMask browser, connect the injected wallet without a tap.
   Ask MetaMask for the account once per page load. If MetaMask rejects the
   request, the Connect button in the wallet modal stays as the fallback. */
let mmAutoTried = false;
async function autoConnectMetaMaskInApp() {
  if (mmAutoTried) return false;
  if (!isMetaMaskBrowser() || ethWal.mode !== "browser" || ethWalletActive()) return false;
  if (!window.ethereum || typeof ethers === "undefined") return false;
  mmAutoTried = true;
  try {
    await connectMetaMask();
    toast(t("MetaMask connected."), "ok");
    renderSwapForm();
    renderWalletModal();
    return true;
  } catch (e) { return false; }
}

async function ensureEthWallet() {
  if (ethWal.mode !== "browser" || ethWalletActive()) return ethWalletActive();
  const src = syncEthSource();
  if (src === "metamask" && await tryMetaMaskSilent()) return true;
  if (src === "coinbase" && isMobileBrowser()
      && await tryCoinbaseSilent()) return true;
  if (await autoConnectMetaMaskInApp()) return true;
  return false;
}

/* After a phone returns from the Coinbase Wallet app, the page can load
   before the SDK has saved the connected account. Keep trying for a short
   time, and try again when the page becomes active. */
let cbRetryTimer = null;
function stopCoinbaseRetry() {
  if (cbRetryTimer) { clearInterval(cbRetryTimer); cbRetryTimer = null; }
}
function coinbaseNeedsReconnect() {
  if (ethWal.mode !== "browser" || ethWalletActive() || !isMobileBrowser()) return false;
  const src = syncEthSource();
  if (src === "coinbase") return true;
  if (!src) return hasCoinbaseState();
  return false;
}
function startCoinbaseRetry(seconds = 45) {
  if (cbRetryTimer || !coinbaseNeedsReconnect()) return;
  let left = seconds;
  cbRetryTimer = setInterval(async () => {
    left -= 1;
    if (!coinbaseNeedsReconnect()) { stopCoinbaseRetry(); return; }
    if (await tryCoinbaseSilent()) {
      stopCoinbaseRetry();
      toast(t("Coinbase Wallet connected."), "ok");
      renderSwapForm();
      renderWalletModal();
    } else if (left <= 0) {
      stopCoinbaseRetry();
    }
  }, 1000);
}
async function wakeCoinbaseWallet() {
  if (document.hidden || !state.status || !state.status.user) return;
  if (!coinbaseNeedsReconnect()) return;
  if (await tryCoinbaseSilent()) {
    stopCoinbaseRetry();
    toast(t("Coinbase Wallet connected."), "ok");
    renderSwapForm();
    renderWalletModal();
  } else {
    startCoinbaseRetry(15);
  }
}

/* ---- active swap --------------------------------------------------- */
function txRow(label, hash) {
  if (!hash) return "";
  return `<div class="tx-row"><span class="tx-label">${esc(label)}</span>
    <code title="${esc(hash)}">${esc(shortHash(hash))}</code>
    <button class="copy-btn" data-copy="${esc(hash)}" type="button">${esc(t("Copy"))}</button></div>`;
}

function stepHtml(step) {
  const icon = step.state === "done" ? "✓" : step.state === "active" ? "●"
    : step.state === "skipped" ? "–" : "○";
  const who = step.side === "maker" ? t("Maker") : t("You");
  return `<li class="step ${esc(step.state)}">
    <span class="dot">${icon}</span>
    <div class="step-body">
      <div class="step-line"><span class="step-title">${esc(tr(step.title))}</span>
        <span class="who ${esc(step.side)}">${esc(who)}</span></div>
      <div class="step-detail">${esc(tr(step.detail))}</div>
      ${step.tx ? txRow(step.chain === "eth" ? t("ETH tx") : t("QSC tx"), step.tx) : ""}
    </div>
  </li>`;
}

function renderActive() {
  const el = $("#activeSwap");
  const v = state.active;
  if (!v) {
    el.innerHTML = emptyActiveHtml();
    return;
  }
  const meta = STATUS_META[v.status] || { label: v.status, cls: "muted" };
  const isA = v.direction === "eth_to_qsc";
  const aLabel = v.eth_asset_label || "ETH";
  const amountSend = isA ? `${v.amount_eth} ${aLabel}` : `${v.amount_qsc} QSC`;
  const amountRecv = isA ? `${v.amount_qsc} QSC` : `${v.amount_eth} ${aLabel}`;
  const claim = v.actions.claim;
  const refund = v.actions.refund;
  const final = v.status === "complete" || v.status === "refunded"
    || v.status === "failed";
  const claimLabel = isA ? t("Claim QSC") : t("Claim {asset}", { asset: aLabel });
  const refundLabel = isA ? t("Refund {asset}", { asset: aLabel }) : t("Refund QSC");
  const events = (v.events || []).slice().reverse().map((e) =>
    `<li><span class="ev-side ${esc(e.side)}">${e.side === "maker" ? esc(t("Maker")) : esc(t("You"))}</span>
      <span class="ev-text">${esc(tr(e.text))}</span>
      <span class="ev-time">${esc(timeAgo(e.at))}</span></li>`).join("");
  const rateText = v.rate != null ? String(v.rate) : "–";
  const actionHtml = final ? "" : `
    <div class="actions">
      <button class="btn primary" id="claimBtn" type="button"
        ${claim.available && !state.busy ? "" : "disabled"}>${claimLabel}</button>
      <button class="btn ghost" id="refundBtn" type="button"
        title="${esc(tr(refund.reason || ""))}"
        ${refund.available && !state.busy ? "" : "disabled"}>${refundLabel}</button>
    </div>
    <div class="hint">${esc(claim.available
      ? t("Claim starts automatically. Use the button only if it does not start.")
      : refund.available
        ? t("Refund starts automatically. Use the button only if it does not start.")
      : tr(claim.reason || ""))}</div>`;

  el.innerHTML = `
    <div class="swap-head">
      <div>
        <div class="eyebrow">${esc(t("Swap"))} <span class="mono">${esc(shortHash(v.id))}</span>
          <button class="copy-btn" data-copy="${esc(v.id)}" type="button">${esc(t("Copy"))}</button></div>
        <h2>${isA ? `${esc(aLabel)} → QSC` : `QSC → ${esc(aLabel)}`}</h2>
      </div>
      <span class="pill ${meta.cls}">${esc(t(meta.label))}</span>
    </div>
    <div class="swap-amounts">
      <div class="amt"><span class="lbl">${esc(t("You send"))}</span><strong>${esc(amountSend)}</strong></div>
      <div class="amt-arrow">→</div>
      <div class="amt"><span class="lbl">${esc(t("You receive"))}</span><strong class="accent">${esc(amountRecv)}</strong></div>
    </div>
    <ol class="steps">${v.steps.map(stepHtml).join("")}</ol>
    ${actionHtml}
    <div class="meta-grid">
      <div class="meta"><div class="k">${esc(t("QSC block"))}</div>
        <div class="v">${v.qsc_height != null ? v.qsc_height : "–"}
          <span class="sub">${esc(t("claim {claim} · refund {refund}", { claim: v.qsc_unlock_height, refund: v.qsc_refund_height }))}</span></div></div>
      <div class="meta"><div class="k">${esc(t("ETH timeout"))}</div>
        <div class="v">${final ? "–" : esc(countdown(v.eth_timeout))}</div></div>
      <div class="meta"><div class="k">${esc(t("Price"))}</div>
        <div class="v">1 QSC = ${esc(rateText)} ${esc(aLabel)}</div></div>
    </div>
    ${events ? `<div class="events"><div class="events-title">${esc(t("Activity"))}</div><ul>${events}</ul></div>` : ""}`;
  const claimBtn = $("#claimBtn");
  if (claimBtn) claimBtn.onclick = () => doAction("claim");
  const refundBtn = $("#refundBtn");
  if (refundBtn) refundBtn.onclick = () => doAction("refund");
}

/* Claim and refund start on their own as soon as the server says they are
   available. The buttons stay as a retry after a wallet reject or error. */
function canAutoAction(v, action) {
  if (!v || !v.mine || !v.actions || !v.actions[action]
      || !v.actions[action].available || state.busy) return false;
  if (typeof document !== "undefined" && document.hidden) return false;
  const loggedIn = !!(state.status && state.status.user);
  if (!loggedIn) return true;
  // ETH -> QSC: claim is on QSC, refund is on Ethereum. QSC -> token is
  // the other way round.
  const isQsc = (v.direction === "eth_to_qsc") === (action === "claim");
  if (isQsc) {
    return typeof QSC_WALLET !== "undefined" && !!QSC_WALLET.wal
      && !!QSC_WALLET.wal.sk;
  }
  return ethWalletActive();
}

function maybeAutoAction() {
  const v = state.active;
  if (!v) return false;
  // Refund wins over claim. After a timeout the swap has failed, even if
  // the other chain's claim window is still open. Wait for the refund
  // wallet; do not claim instead.
  const refundReady = !!(v.actions && v.actions.refund
    && v.actions.refund.available);
  for (const action of (refundReady ? ["refund"] : ["claim"])) {
    const key = `${v.id}:${action}`;
    if (state.autoTried.has(key) || !canAutoAction(v, action)) continue;
    // One automatic try per swap and action. A wallet reject must not
    // open a wallet popup again on every poll.
    state.autoTried.add(key);
    doAction(action);
    return true;
  }
  return false;
}

async function doAction(action) {
  const v = state.active;
  if (!v || state.busy) return;
  state.busy = true;
  renderActive();
  try {
    const body = {};
    if (action === "claim") {
      const secret = getSwapSecret(v.id);
      if (secret) body.secret = secret;
    }
    const out = await api(`/api/swaps/${v.id}/${action}`, { method: "POST", body });
    state.active = out;
    if (out.tx_request) {
      const isQsc = String(out.tx_request.kind || "").endsWith("_qsc");
      toast(isQsc ? t("Confirm the QSC transaction in your browser wallet.")
        : t("Confirm the Ethereum transaction in your wallet."), "ok");
      await completeTxRequest(out, out.tx_request);
      toast(action === "claim" ? t("Claim confirmed.") : t("Refund confirmed."), "ok");
    } else {
      toast(action === "claim" ? t("Claim submitted.") : t("Refund submitted."), "ok");
      await refreshSwaps();
      if (ethWalletActive()) {
        await refreshEthBalance();
        state.lastEthBalanceAt = Date.now();
      }
      await refreshStatus();
    }
  } catch (e) {
    toast(e.message, "error");
  } finally {
    state.busy = false;
    renderActive();
  }
}

/* ---- maker desk ---------------------------------------------------- */
function renderMaker() {
  const st = state.status;
  if (!st) return;
  const s = st.settings;
  const set = (sel, val) => {
    const el = $(sel);
    if (el && document.activeElement !== el) el.value = val;
  };
  set("#setUsdcBuy", s.usdc_buy_price != null ? s.usdc_buy_price : 0.105);
  set("#setUsdcSell", s.usdc_sell_price != null ? s.usdc_sell_price : 0.095);
  set("#setUsdtBuy", s.usdt_buy_price != null ? s.usdt_buy_price : 0.105);
  set("#setUsdtSell", s.usdt_sell_price != null ? s.usdt_sell_price : 0.095);
  set("#setMin", s.min_qsc);
  set("#setMax", s.max_qsc);
  const aa = $("#autoAccept");
  if (aa && document.activeElement !== aa) aa.checked = !!s.auto_accept;
  renderWallets();
}

function walletsHtml() {
  const st = state.status;
  if (!st) return "";
  return [[t("You (taker)"), st.wallets.taker, true], [t("Maker"), st.wallets.maker, false]].map(([label, w, isYou]) => {
    if (!w) return "";
    const browserUser = isYou && !!st.user;
    const useBrowser = browserUser && ethWalletActive();
    const ethBal = useBrowser ? ethWal.balance
      : (browserUser ? null : w.eth_balance);
    const ethAddr = browserUser ? (ethWal.address || "") : (w.eth || "");
    const tokenRows = ethAssets().filter((a) => !a.native).map((a) => {
      const bal = useBrowser ? (ethWal.tokens || {})[a.symbol]
        : (browserUser ? null : ((w.tokens || {})[a.symbol]));
      return `<div class="wallet-row"><span class="k">${esc(a.symbol)}</span>
        <code title="${esc(a.address)}">${esc(shortHash(a.address))}</code>
        <span class="bal">${esc(bal != null ? bal : "–")}</span></div>`;
    }).join("");
    return `
    <div class="wallet">
      <div class="wallet-role">${esc(label)}</div>
      <div class="wallet-row"><span class="k">QSC</span>
        <code title="${esc(w.qsc)}">${esc(shortHash(w.qsc))}</code>
        <span class="bal">${esc(w.qsc_balance ?? "–")}</span></div>
      <div class="wallet-row"><span class="k">ETH</span>
        <code title="${esc(ethAddr)}">${esc(shortHash(ethAddr))}</code>
        <span class="bal">${esc(ethBal != null ? ethBal : "–")}</span></div>
      ${tokenRows}
    </div>`;
  }).join("");
}

function renderWallets() {
  const st = state.status;
  if (!st) return;
  $("#wallets").innerHTML = walletsHtml();
  $("#fundBtn").hidden = !st.devnet;
}

function renderMakerRequests() {
  const el = $("#makerRequests");
  if (!el || !state.status) return;
  const auto = !!state.status.settings.auto_accept;
  const incoming = state.swaps.filter((v) => v.actions.accept.available);
  const positions = state.swaps.filter((v) => v.actions.settle.available);
  const rowMain = (v) => {
    const aLabel = v.eth_asset_label || "ETH";
    return `<div class="req-main">
      <strong>${esc(v.direction === "eth_to_qsc" ? `${aLabel} → QSC` : `QSC → ${aLabel}`)}</strong>
      <span class="muted">${esc(v.amount_eth)} ${esc(aLabel)} ↔ ${esc(v.amount_qsc)} QSC</span>
      <span class="pill ${(STATUS_META[v.status] || { cls: "muted" }).cls}">${esc(tr(v.status_label || v.status))}</span>
    </div>`;
  };
  let html = `<div class="req-group">
    <div class="req-title">${esc(t("Incoming orders"))} ${incoming.length ? `<span class="count">${incoming.length}</span>` : ""}</div>`;
  if (!incoming.length) html += `<div class="req-empty">${esc(t("No open orders."))}</div>`;
  for (const v of incoming) {
    const lockSym = v.direction === "eth_to_qsc" ? "QSC" : (v.eth_asset_label || "ETH");
    html += `<div class="req-row">${rowMain(v)}
      <div class="req-actions"><button class="btn primary sm" type="button" data-accept="${esc(v.id)}">
        ${esc(t("Accept & lock {asset}", { asset: lockSym }))}</button></div></div>`;
  }
  html += `</div><div class="req-group">
    <div class="req-title">${esc(t("Maker positions"))} ${positions.length ? `<span class="count">${positions.length}</span>` : ""}</div>`;
  if (!positions.length) html += `<div class="req-empty">${esc(t("No open maker positions."))}</div>`;
  for (const v of positions) {
    html += `<div class="req-row">${rowMain(v)}
      <div class="req-actions"><span class="muted small">${auto ? esc(t("Auto-settling")) : esc(t("Manual settle"))}</span>
        <button class="btn ghost sm" type="button" data-settle="${esc(v.id)}">${esc(t("Settle"))}</button></div></div>`;
  }
  html += `</div>`;
  el.innerHTML = html;
  $$("[data-accept]", el).forEach((b) => {
    b.onclick = () => makerAction(b.dataset.accept, "accept", b);
  });
  $$("[data-settle]", el).forEach((b) => {
    b.onclick = () => makerAction(b.dataset.settle, "settle", b);
  });
}

async function makerAction(swapId, action, button) {
  if (state.busy) return;
  state.busy = true;
  button.disabled = true;
  button.textContent = t("Working…");
  try {
    const out = await api(`/api/swaps/${swapId}/${action}`, { method: "POST" });
    if (state.activeId === swapId) state.active = out;
    toast(action === "accept" ? t("Order accepted. Funds locked.") : t("Maker settled."), "ok");
    await refreshSwaps();
    await refreshStatus();
    if (state.activeId === swapId) renderActive();
  } catch (e) {
    toast(e.message, "error");
  } finally {
    state.busy = false;
    renderMakerRequests();
    renderActive();
  }
}

async function saveSettings() {
  const body = {
    usdc_buy_price: Number($("#setUsdcBuy").value),
    usdc_sell_price: Number($("#setUsdcSell").value),
    usdt_buy_price: Number($("#setUsdtBuy").value),
    usdt_sell_price: Number($("#setUsdtSell").value),
    min_qsc: Number($("#setMin").value),
    max_qsc: Number($("#setMax").value),
  };
  try {
    await api("/api/settings", { method: "POST", body });
    await refreshStatus();
    toast(t("Quote saved."), "ok");
  } catch (e) {
    toast(e.message, "error");
  }
}

async function fundWallets() {
  const btn = $("#fundBtn");
  btn.disabled = true;
  btn.textContent = t("Funding…");
  try {
    await api("/api/dev/fund", { method: "POST" });
    toast(t("Test wallets funded."), "ok");
    await refreshStatus();
  } catch (e) {
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = t("Fund test wallets");
  }
}

/* ---- history ------------------------------------------------------- */
async function refreshSwaps() {
  state.swaps = await api("/api/swaps");
  for (const v of state.swaps || []) {
    if (v && (v.status === "complete" || v.status === "refunded"
        || v.status === "failed")) {
      dropSwapSecret(v.id);
    }
  }
  renderHistory();
  renderMakerRequests();
}

function renderHistory() {
  const body = $("#historyBody");
  if (!body) return;
  const mine = (state.status && state.status.user)
    ? state.swaps.filter((v) => v.mine) : state.swaps;
  if (!mine.length) {
    body.innerHTML = `<tr><td colspan="5" class="req-empty">${esc(t("No swaps yet."))}</td></tr>`;
    return;
  }
  body.innerHTML = mine.map((v) => {
    const meta = STATUS_META[v.status] || { label: v.status, cls: "muted" };
    const aLabel = v.eth_asset_label || "ETH";
    const active = (v.steps || []).find((s) => s.state === "active");
    const now = active
      ? `<div class="muted small">${esc(tr(active.title))}</div>` : "";
    return `<tr data-id="${esc(v.id)}">
      <td>${esc(timeAgo(v.created_at))}</td>
      <td><strong>${esc(v.direction === "eth_to_qsc" ? `${aLabel} → QSC` : `QSC → ${aLabel}`)}</strong></td>
      <td>${esc(v.amount_eth)} ${esc(aLabel)} ↔ ${esc(v.amount_qsc)} QSC</td>
      <td><span class="pill ${meta.cls}">${esc(t(meta.label))}</span>${now}</td>
      <td class="mono">${esc(shortHash(v.id))}</td></tr>`;
  }).join("");
  $$("tr[data-id]", body).forEach((tr) => {
    tr.onclick = () => selectSwap(tr.dataset.id);
  });
}

async function selectSwap(swapId) {
  try {
    state.activeId = swapId;
    state.active = await api(`/api/swaps/${swapId}`);
    switchTab("swap");
    renderActive();
    maybeAutoAction();
  } catch (e) {
    toast(e.message, "error");
  }
}

/* ---- polling ------------------------------------------------------- */
async function handleAuthError(e) {
  if (!e || e.status !== 401) return;
  if (await reloginWithSavedKey()) {
    try {
      state.status = null;
      await refreshStatus();
      renderNetBadge();
      renderSwapForm();
    } catch (e2) {
      if (e2 && e2.status === 401) showLogin();
      else markNetOffline();
    }
  } else {
    showLogin();
  }
}

async function poll() {
  if (state.polling) return;
  state.polling = true;
  try {
    /* Each step has its own catch: a failing swap list or swap detail
       must not stop the block height and status refresh. */
    try {
      await refreshSwaps();
    } catch (e) {
      if (e && e.status === 401) await handleAuthError(e);
    }
    if (state.activeId) {
      try {
        state.active = await api(`/api/swaps/${state.activeId}`);
        renderActive();
        maybeAutoAction();
      } catch (e) {
        if (e && e.status === 401) await handleAuthError(e);
      }
    }
    if (ethWalletActive() && Date.now() - state.lastEthBalanceAt > 3000) {
      try {
        await refreshEthBalance();
        state.lastEthBalanceAt = Date.now();
        if (state.status) renderSwapForm();
      } catch (e) { /* try again on the next poll */ }
    }
    if (Date.now() - state.lastStatusAt > 3000) {
      try {
        await refreshStatus();
      } catch (e) {
        if (e && e.status === 401) await handleAuthError(e);
        else markNetOffline();
      }
    }
  } finally {
    state.polling = false;
  }
}

/* ---- events and boot ----------------------------------------------- */
function bindEvents() {
  $$(".tab").forEach((b) => { b.onclick = () => switchTab(b.dataset.tab); });
  $$("#dirSeg button").forEach((b) => {
    b.onclick = () => {
      state.direction = b.dataset.dir;
      renderSwapForm();
    };
  });
  $("#amountIn").addEventListener("input", updateQuote);
  $("#startBtn").onclick = startSwap;
  $("#maxBtn").onclick = () => {
    const st = state.status;
    if (!st) return;
    const w = st.wallets.taker;
    const isEth = state.direction === "eth_to_qsc";
    const walletLogin = !!st.user;
    const useBrowser = isEth && ethWalletActive();
    let bal;
    if (isEth) {
      const asset = assetMeta();
      if (walletLogin && !useBrowser) bal = null;
      else if (asset.native) bal = useBrowser ? ethWal.balance : w.eth_balance;
      else bal = useBrowser ? (ethWal.tokens || {})[asset.symbol]
        : (w.tokens || {})[asset.symbol];
    } else {
      bal = w.qsc_balance;
    }
    if (bal != null) {
      $("#amountIn").value = String(bal);
      updateQuote();
    } else if (isEth && walletLogin && !useBrowser) {
      toast(t("Connect and unlock a browser ETH wallet first."), "error");
    }
  };
  for (const id of ["#assetIn", "#assetOut"]) {
    const sel = $(id);
    if (!sel) continue;
    sel.onchange = async () => {
      state.asset = sel.value;
      await refreshEthBalance();
      renderSwapForm();
    };
  }
  $("#saveSettings").onclick = saveSettings;
  $("#autoAccept").onchange = async (e) => {
    try {
      await api("/api/settings", { method: "POST", body: { auto_accept: e.target.checked } });
      await refreshStatus();
      toast(t("Settings saved."), "ok");
    } catch (err) {
      toast(err.message, "error");
      await refreshStatus();
    }
  };
  $("#logoutBtn").onclick = logout;
  $$("#ethModeSeg button").forEach((b) => {
    b.onclick = async () => {
      ethWal.mode = b.dataset.ethmode;
      localStorage.setItem(ETH_STORE + "mode", ethWal.mode);
      if (ethWal.mode === "browser" && !ethWal.signer) {
        await ensureEthWallet();
      }
      renderSwapForm();
    };
  });
  $("#walletClose").onclick = closeWalletModal;
  $("#walletGate").addEventListener("click", (e) => {
    if (e.target === $("#walletGate")) closeWalletModal();
  });
  $("#fundBtn").onclick = fundWallets;
  document.addEventListener("visibilitychange", wakeCoinbaseWallet);
  window.addEventListener("focus", wakeCoinbaseWallet);
  /* Browsers slow down timers in a hidden tab. Refresh at once when the
     page comes back so the block height is current. */
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.status) poll();
  });
  window.addEventListener("focus", () => { if (state.status) poll(); });
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-copy]");
    if (!btn) return;
    const text = btn.dataset.copy;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(
        () => toast(t("Copied to clipboard."), "ok"),
        () => toast(t("Copy failed."), "error"));
    }
  });
}

/* ---- login and boot ------------------------------------------------ */
let pollTimer = null;

function showLogin() {
  stopCoinbaseRetry();
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  consumeWalletBrowserMarkers();
  markNetOffline();
  const gate = $("#loginGate");
  if (!gate) return;
  gate.hidden = false;
  const root = $("#qscLoginBody");
  root.innerHTML = "";
  const onSignedIn = async () => {
    gate.hidden = true;
    await boot();
  };
  if (isMobileBrowser() && !isWalletBrowser() && !window.ethereum) {
    if (mmMissingInUrl()) {
      markPhoneMetaMaskMissing();
      stripMissingParam(MM_MISSING_PARAM);
    }
    if (cbMissingInUrl()) {
      markPhoneCoinbaseMissing();
      stripMissingParam(CB_MISSING_PARAM);
    }
    if (phoneWalletAppsMissing()) {
      renderQscLogin(root, onSignedIn);
      phoneWalletMissingHint(root);
      return;
    }
    renderPhoneEntry(root, onSignedIn);
    return;
  }
  renderQscLogin(root, onSignedIn);
}

/* If the server dropped the session (for example after a restart), sign in
   again with the QSC key already saved in this browser. */
let reloginBusy = false;
async function reloginWithSavedKey() {
  if (reloginBusy) return false;
  reloginBusy = true;
  try {
    if (!QSC_WALLET.restoreSession()) return false;
    await QSC_WALLET.signIn();
    const gate = $("#loginGate");
    if (gate) gate.hidden = true;
    return true;
  } catch (e) {
    return false;
  } finally {
    reloginBusy = false;
  }
}

async function logout() {
  try { await api("/api/logout", { method: "POST" }); } catch (e) { /* ignore */ }
  stopCoinbaseRetry();
  releaseEthSigner();
  if (ethWal.source === "metamask" || ethWal.source === "coinbase") ethWal.address = null;
  QSC_WALLET.clearKey();
  closeWalletModal();
  state.status = null;
  state.swaps = [];
  state.active = null;
  state.activeId = null;
  $("#logoutBtn").hidden = true;
  renderNetBadge();
  showLogin();
}

async function boot() {
  try {
    await refreshStatus();
  } catch (e) {
    if (e.status === 401) {
      if (!(await reloginWithSavedKey())) { showLogin(); return; }
      try {
        await refreshStatus();
      } catch (e2) {
        if (e2.status === 401) { showLogin(); return; }
        markNetOffline();
        toast(t("The app backend is not reachable: ") + e2.message, "error");
      }
    } else {
      markNetOffline();
      toast(t("The app backend is not reachable: ") + e.message, "error");
    }
  }
  if (state.status) {
    if (state.status.user && !QSC_WALLET.wal.sk) {
      const u = state.status.user;
      const restored = QSC_WALLET.restoreSession()
        && (!u.qsc || !QSC_WALLET.wal.address || QSC_WALLET.wal.address === u.qsc);
      if (!restored) {
        QSC_WALLET.clearKey();
        showLogin();
        return;
      }
    }
    await ensureEthWallet();
    if (coinbaseNeedsReconnect()) startCoinbaseRetry();
    renderSwapForm();
  }
  try {
    await refreshSwaps();
  } catch (e) { /* shown above */ }
  if (!pollTimer) pollTimer = setInterval(poll, 2000);
}

function rerenderAll() {
  renderNetBadge();
  if (state.status) {
    renderSwapForm();
    if (state.status.is_maker) renderMaker();
    renderMakerRequests();
    renderHistory();
    renderActive();
  } else {
    renderActive();
  }
  renderWalletModal();
  const loginGate = $("#loginGate");
  if (loginGate && !loginGate.hidden) showLogin();
}

I18N.onChange = () => {
  rerenderAll();
};

async function init() {
  consumeWalletBrowserMarkers();
  bindEvents();
  renderActive();
  await boot();
}

window.addEventListener("DOMContentLoaded", init);
