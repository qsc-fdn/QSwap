// Front-end logic tests. Runs web/i18n.js and web/app.js inside a small DOM
// stub, using API data with the same shapes the Flask server sends (numeric
// settings arrive as text, for example max_qsc: "100000").
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { webcrypto } from "node:crypto";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const WEB = path.join(ROOT, "web");

function makeElement(id) {
  return {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    className: "",
    hidden: false,
    disabled: false,
    dataset: {},
    style: {},
    classList: { add() {}, remove() {}, toggle() {} },
    addEventListener() {},
    appendChild() {},
    remove() {},
    click() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
}

function makeContext() {
  const elements = new Map();
  const getEl = (sel) => {
    if (!elements.has(sel)) elements.set(sel, makeElement(sel));
    return elements.get(sel);
  };
  const store = new Map();
  const document = {
    documentElement: { lang: "en" },
    activeElement: null,
    body: makeElement("body"),
    querySelector: (sel) => getEl(sel),
    querySelectorAll: () => [],
    addEventListener() {},
    createElement: (tag) => makeElement(tag),
  };
  const localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
  const ctx = vm.createContext({
    console,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    document,
    localStorage,
    crypto: webcrypto,
    TextEncoder,
    TextDecoder,
    location: { host: "swap.example.com", hostname: "swap.example.com",
      origin: "https://swap.example.com", protocol: "https:" },
    navigator: { language: "en", clipboard: null },
    addEventListener() {},
    fetch: async () => { throw new Error("fetch is not used in these tests"); },
  });
  ctx.window = ctx;
  ctx.globalThis = ctx;
  vm.runInContext(fs.readFileSync(path.join(WEB, "i18n.js"), "utf8"), ctx,
    { filename: "i18n.js" });
  vm.runInContext(fs.readFileSync(path.join(WEB, "qsc_keys.js"), "utf8"), ctx,
    { filename: "qsc_keys.js" });
  vm.runInContext(fs.readFileSync(path.join(WEB, "app.js"), "utf8"), ctx,
    { filename: "app.js" });
  return { ctx, getEl };
}

function makeWalletContext() {
  const elements = new Map();
  const root = {
    hidden: false,
    innerHTML: "",
    querySelector: (sel) => {
      if (!elements.has(sel)) elements.set(sel, makeElement(sel));
      return elements.get(sel);
    },
  };
  const store = new Map();
  const session = new Map();
  const ctx = vm.createContext({
    console,
    setTimeout,
    clearTimeout,
    TextEncoder,
    root,
    sessionStorage: {
      getItem: (k) => (session.has(k) ? session.get(k) : null),
      setItem: (k, v) => session.set(k, String(v)),
      removeItem: (k) => session.delete(k),
    },
    document: {
      documentElement: { lang: "en" },
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener() {},
      body: makeElement("body"),
    },
    localStorage: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: (k) => store.delete(k),
    },
    navigator: { language: "en" },
    location: { host: "swap.example.com", hostname: "swap.example.com",
      origin: "https://swap.example.com", protocol: "https:" },
    addEventListener() {},
    fetch: async () => { throw new Error("fetch is not used in these tests"); },
  });
  ctx.window = ctx;
  ctx.globalThis = ctx;
  vm.runInContext(fs.readFileSync(path.join(WEB, "i18n.js"), "utf8"), ctx,
    { filename: "i18n.js" });
  vm.runInContext(fs.readFileSync(path.join(WEB, "qsc_wallet.js"), "utf8"), ctx,
    { filename: "qsc_wallet.js" });
  return { ctx, root, elements };
}

function makeStatus(overrides = {}) {
  const asset = (symbol, extra = {}) => ({
    symbol, label: symbol, address: "0x" + "1".repeat(40),
    decimals: 6, min_amount: "0.1", buy_price: "0.105", sell_price: "0.095",
    sell_enabled: true, native: false, ...extra,
  });
  const base = {
    network: "devnet",
    devnet: true,
    auth: true,
    is_maker: false,
    settings: {
      usdc_buy_price: "0.105", usdc_sell_price: "0.095",
      usdt_buy_price: "0.105", usdt_sell_price: "0.095",
      min_qsc: "1000", max_qsc: "100000", auto_accept: true,
    },
    eth_assets: [asset("USDC"), asset("USDT")],
    wallets: {
      taker: {
        qsc: "Qtaker", qsc_balance: "200000",
        eth: "0x" + "a".repeat(40), eth_balance: "1",
        tokens: { USDC: "111.25", USDT: "111.25" },
      },
      maker: {
        qsc: "Qmaker", qsc_balance: "50000",
        eth: "0x" + "b".repeat(40), eth_balance: "5",
        tokens: { USDC: "25086.631", USDT: "25000" },
      },
    },
    t1_seconds: 180,
    t2_seconds: 30,
    qsc: { node: "127.0.0.1:19319", height: 4000 },
    eth: { rpc: "http://127.0.0.1:8547", chain_id: 31337, block: 100 },
    quote: { id: "q1" },
    errors: [],
  };
  return { ...base, ...overrides };
}

function quote(ctx, getEl, { direction, amount, st, asset = "USDC" }) {
  const state = vm.runInContext("state", ctx);
  state.direction = direction;
  state.asset = asset;
  state.status = st;
  state.busy = false;
  getEl("#amountIn").value = amount;
  vm.runInContext("updateQuote()", ctx);
  return {
    disabled: getEl("#startBtn").disabled,
    hint: getEl("#formHint").textContent,
    hintClass: getEl("#formHint").className,
    out: getEl("#amountOut").value,
  };
}

function loginMessage(address, overrides = {}) {
  const now = Math.floor(Date.now() / 1000);
  const f = {
    Domain: "swap.example.com",
    Origin: "https://swap.example.com",
    Network: "sepolia",
    Address: address,
    Nonce: "ab".repeat(16),
    Issued: String(now),
    Expires: String(now + 300),
    ...overrides,
  };
  return ["QSwap login", ...Object.entries(f)
    .map(([k, v]) => `${k}: ${v}`)].join("\n");
}

function seedTerms(ctx, id) {
  vm.runInContext(
    `saveSwapTerms(${JSON.stringify(id)}, { direction: "eth_to_qsc" })`,
    ctx);
}

function browserWallet(ctx, tokens = { USDC: "9940.2745", USDT: "10000" }) {
  const ethWal = vm.runInContext("ethWal", ctx);
  ethWal.mode = "browser";
  ethWal.source = "metamask";
  ethWal.address = "0x" + "c".repeat(40);
  ethWal.signer = {};
  ethWal.balance = "99.999";
  ethWal.tokens = tokens;
}

test("QSC wallet import accepts the QSwap maker key file format", async () => {
  const { ctx, root, elements } = makeWalletContext();
  const sk = "ab".repeat(2560);
  const pk = "cd".repeat(1312);
  const fileData = { scheme: "ml_dsa_44", pk, sk, qaddress: "Qmaker" };
  const fileInput = makeElement("#qscFile");
  fileInput.files = [{ text: async () => JSON.stringify(fileData) }];
  elements.set("#qscFile", fileInput);
  elements.set("#qscSecret", makeElement("#qscSecret"));
  elements.set("#qscFilePass", makeElement("#qscFilePass"));
  const passInput = makeElement("#qscImportPass");
  passInput.value = "test-passphrase";
  elements.set("#qscImportPass", passInput);

  vm.runInContext(`
    QSC_WALLET.encryptSecret = async (secret, pass) => {
      globalThis.__enc = { secret, pass };
      return "ENC";
    };
    QSC_WALLET.post = async (p, body) => {
      globalThis.__post = { p, body };
      return { address: "Qmaker", scheme: "ml_dsa_44" };
    };
    QSC_WALLET.signIn = async () => ({ ok: true });
  `, ctx);
  await vm.runInContext("importWallet(root, null)", ctx);
  const out = vm.runInContext(
    "({ wal: QSC_WALLET.wal, enc: __enc, post: __post })", ctx);
  assert.equal(out.wal.sk, sk);
  assert.equal(out.wal.pk, pk);
  assert.equal(out.post.body.pk, pk);
  assert.equal(out.enc.pass, "test-passphrase");
});

test("QSC wallet import can derive the public key from a bare secret", async () => {
  const { ctx, root, elements } = makeWalletContext();
  const sk = "ef".repeat(2560);
  const fileData = { sk, scheme: "ml_dsa_44" };
  const fileInput = makeElement("#qscFile");
  fileInput.files = [{ text: async () => JSON.stringify(fileData) }];
  elements.set("#qscFile", fileInput);
  elements.set("#qscSecret", makeElement("#qscSecret"));
  elements.set("#qscFilePass", makeElement("#qscFilePass"));
  const passInput = makeElement("#qscImportPass");
  passInput.value = "test-passphrase";
  elements.set("#qscImportPass", passInput);

  vm.runInContext(`
    window.QSCPQ = { publicKey: (scheme, secret) => "12".repeat(1312) };
    QSC_WALLET.encryptSecret = async (secret, pass) => "ENC";
    QSC_WALLET.post = async (p, body) => {
      globalThis.__post = { p, body };
      return { address: "Qmaker", scheme: "ml_dsa_44" };
    };
    QSC_WALLET.signIn = async () => ({ ok: true });
  `, ctx);
  await vm.runInContext("importWallet(root, null)", ctx);
  const out = vm.runInContext("({ wal: QSC_WALLET.wal, post: __post })", ctx);
  assert.equal(out.wal.sk, sk);
  assert.equal(out.wal.pk, "12".repeat(1312));
  assert.equal(out.post.body.pk, "12".repeat(1312));
});

test("encrypted QSC wallet backup asks for its passphrase and decrypts", async () => {
  const { ctx, root, elements } = makeWalletContext();
  vm.runInContext(`
    QSC_WALLET.decryptSecret = (payload, pass) => {
      if (pass !== "file-pass") throw new Error("bad decrypt");
      return "ab".repeat(2560);
    };
    QSC_WALLET.encryptSecret = async () => "ENC";
    QSC_WALLET.post = async () => ({ address: "Qmaker", scheme: "ml_dsa_44" });
    QSC_WALLET.signIn = async () => ({ ok: true });
  `, ctx);
  vm.runInContext("renderQscLogin(root, () => {})", ctx);
  elements.get("#qscGoImport").onclick();
  const fileInput = elements.get("#qscFile");
  const passInput = elements.get("#qscFilePass");
  const newPass = root.querySelector("#qscImportPass");
  const note = elements.get("#qscFileNote");
  const fileData = {
    version: 1, encrypted: true,
    addresses: [{
      address: "Qmaker", pk: "cd".repeat(1312),
      hexseed: "QSCW2" + "A".repeat(80), scheme: "ml_dsa_44",
    }],
  };
  fileInput.files = [{ text: async () => JSON.stringify(fileData) }];
  newPass.value = "device-pass";
  await fileInput.onchange();
  assert.equal(passInput.required, true);
  assert.equal(note.hidden, false);
  assert.match(note.textContent, /This file is encrypted/);

  passInput.value = "";
  await vm.runInContext(
    "importWallet(root, null).catch((e) => { globalThis.__err = e.message; })",
    ctx);
  assert.equal(vm.runInContext("__err", ctx),
    "This file is encrypted. Enter its passphrase.");

  passInput.value = "wrong";
  await vm.runInContext(
    "importWallet(root, null).catch((e) => { globalThis.__err = e.message; })",
    ctx);
  assert.equal(vm.runInContext("__err", ctx),
    "Wrong passphrase or damaged key.");

  passInput.value = "file-pass";
  await vm.runInContext("importWallet(root, null)", ctx);
  assert.equal(vm.runInContext("QSC_WALLET.wal.sk", ctx), "ab".repeat(2560));
});

test("the unlocked QSC wallet stays in this tab only", async () => {
  const { ctx } = makeWalletContext();
  const sk = "ab".repeat(2560);
  vm.runInContext(`
    QSC_WALLET.setWallet({ address: "Qmaker", pk: "cd".repeat(1312),
      scheme: "ml_dsa_44" }, "${sk}");
  `, ctx);
  // The secret key is never written to localStorage.
  assert.equal(ctx.localStorage.getItem("qswap.qsc.unlocked.v1"), null);
  const saved = ctx.sessionStorage.getItem("qswap.qsc.session.v1");
  assert.ok(saved);
  // Simulated reload in the same tab: memory is empty, sessionStorage kept.
  const same = makeWalletContext();
  same.ctx.sessionStorage.setItem("qswap.qsc.session.v1", saved);
  assert.equal(vm.runInContext("QSC_WALLET.restoreSession()", same.ctx), true);
  assert.equal(vm.runInContext("QSC_WALLET.wal.sk", same.ctx), sk);
  assert.equal(vm.runInContext("QSC_WALLET.wal.address", same.ctx), "Qmaker");
  // A new tab has its own empty sessionStorage: the key is not restored.
  const other = makeWalletContext();
  assert.equal(vm.runInContext("QSC_WALLET.restoreSession()", other.ctx), false);
  vm.runInContext("QSC_WALLET.clearKey()", ctx);
  assert.equal(ctx.sessionStorage.getItem("qswap.qsc.session.v1"), null);
  assert.equal(vm.runInContext("QSC_WALLET.restoreSession()", ctx), false);
});

test("a saved session for another wallet is not restored", async () => {
  const { ctx } = makeWalletContext();
  vm.runInContext(`
    localStorage.setItem("qswap.qsc.vault.v1", JSON.stringify({
      version: 1, address: "Qother", pk: "cd".repeat(1312),
      scheme: "ml_dsa_44", enc: "QSCW2" + "A".repeat(80),
    }));
    localStorage.setItem("qswap.qsc.unlocked.v1", JSON.stringify({
      address: "Qmaker", pk: "cd".repeat(1312), scheme: "ml_dsa_44",
      sk: "ab".repeat(2560),
    }));
    renderQscLogin(root, () => {});
  `, ctx);
  assert.equal(vm.runInContext("QSC_WALLET.restoreSession()", ctx), false);
});

test("unlock with a wrong passphrase shows a clear error", async () => {
  const { ctx, root, elements } = makeWalletContext();
  vm.runInContext(`
    localStorage.setItem("qswap.qsc.vault.v1", JSON.stringify({
      version: 1, address: "Qmaker", pk: "cd".repeat(1312),
      scheme: "ml_dsa_44", enc: "QSCW2" + "A".repeat(80),
    }));
    QSC_WALLET.decryptSecret = () => { throw new Error("bad decrypt"); };
    renderQscLogin(root, () => {});
  `, ctx);
  root.querySelector("#qscPass").value = "wrong";
  await root.querySelector("#qscUnlockForm").onsubmit({ preventDefault() {} });
  assert.equal(root.querySelector("#qscLoginHint").textContent,
    "Wrong passphrase or damaged key.");
});

test("remote server offers wallet creation and 24-word recovery", () => {
  const { ctx, root } = makeWalletContext();
  ctx.location = { hostname: "203.0.113.10" };
  vm.runInContext("renderQscLogin(root, () => {})", ctx);
  assert.equal(vm.runInContext("QSC_WALLET.isLocalHost()", ctx), false);
  assert.equal(root.innerHTML.includes("qscGoCreate"), true);
  assert.equal(root.innerHTML.includes("qscGoRecover"), true);
});

test("wallet creation makes the key in the browser and shows 24 BIP39 words", async () => {
  const { ctx, root, elements } = makeWalletContext();
  const phrase = ("abandon ".repeat(23)) + "art";
  vm.runInContext(`
    window.QSC_KEYS = {
      createWallet: async (scheme) => {
        globalThis.__made = scheme;
        return { sk: "ab".repeat(2560), pk: "cd".repeat(1312),
          mnemonic: "${phrase}", scheme, index: 0 };
      },
    };
    QSC_WALLET.post = async (p, body) => {
      globalThis.__post = { p, body };
      return { address: "Qnew", scheme: "ml_dsa_44" };
    };
    QSC_WALLET.encryptSecret = async (secret, pass) => {
      globalThis.__enc = { secret, pass };
      return "ENC";
    };
    QSC_WALLET.signIn = async (done) => { await done(); return { ok: true }; };
    renderQscLogin(root, () => { globalThis.__signedIn = true; });
  `, ctx);
  root.querySelector("#qscGoCreate").onclick();
  root.querySelector("#qscScheme").value = "ml_dsa_44";
  root.querySelector("#qscNewPass").value = "device-pass";
  root.querySelector("#qscNewPass2").value = "device-pass";
  await root.querySelector("#qscCreateForm").onsubmit({ preventDefault() {} });
  // Only the public key goes to the server, not the seed or the words.
  assert.equal(vm.runInContext("__post.p", ctx), "/api/wallet/address");
  assert.deepEqual(Object.keys(vm.runInContext("__post.body", ctx)), ["pk"]);
  assert.equal(vm.runInContext("__made", ctx), "ml_dsa_44");
  assert.match(root.innerHTML, /phrase-grid/);
  assert.match(root.innerHTML, /abandon/);
  assert.equal(vm.runInContext("QSC_WALLET.wal.sk", ctx), null);
  root.querySelector("#qscPhraseDone").onclick();
  const positions = [...root.innerHTML.matchAll(
    /id="qscVerifyLabel(\d)" data-pos="(\d+)"/g)]
    .map((m) => Number(m[2]));
  assert.equal(positions.length, 3);
  const words = phrase.split(" ");
  for (let slot = 0; slot < 3; slot += 1) {
    root.querySelector(`#qscVerify${slot}`).value = words[positions[slot]];
  }
  await root.querySelector("#qscVerifyForm").onsubmit({ preventDefault() {} });
  assert.equal(vm.runInContext("__enc.pass", ctx), "device-pass");
  assert.equal(vm.runInContext("QSC_WALLET.wal.address", ctx), "Qnew");
  assert.equal(vm.runInContext("QSC_WALLET.wal.sk", ctx), "ab".repeat(2560));
  assert.equal(vm.runInContext("__signedIn", ctx), true);
  const vault = JSON.parse(ctx.localStorage.getItem("qswap.qsc.vault.v1"));
  assert.equal(vault.address, "Qnew");
  assert.equal(vault.index, 0);
});

test("wallet recovery derives the key in the browser from the 24 words", async () => {
  const { ctx, root, elements } = makeWalletContext();
  const phrase = ("abandon ".repeat(23)) + "art";
  vm.runInContext(`
    window.crypto = { subtle: {} };
    window.QSC_BIP39 = {
      isWord: (w) => ["abandon", "ability", "able", "art"].includes(w),
      candidates: (w) => ["abandon", "ability", "able"].filter((x) => x.startsWith(w)),
      checksumOk: async (list) => list.join(" ") === "${phrase}",
    };
    window.QSC_KEYS = {
      deriveKeys: async (mnemonic, scheme, index, passphrase) => {
        globalThis.__derive = { mnemonic, scheme, index, passphrase };
        return { sk: "ef".repeat(4032), pk: "cd".repeat(1952),
          mnemonic, scheme, index };
      },
    };
    QSC_WALLET.post = async (p, body) => {
      globalThis.__post = { p, body };
      return { address: "Qrestored", scheme: "ml_dsa_65" };
    };
    QSC_WALLET.encryptSecret = async (secret, pass) => "ENC";
    QSC_WALLET.signIn = async (done) => { await done(); return { ok: true }; };
    renderQscLogin(root, () => { globalThis.__signedIn = true; });
  `, ctx);
  root.querySelector("#qscGoRecover").onclick();
  // 24 word boxes, three word suggestions for the active box.
  assert.match(root.innerHTML, /id="qscRecoverWord23"/);
  const box0 = root.querySelector("#qscRecoverWord0");
  box0.value = "zzz";
  box0.oninput();
  assert.equal(root.querySelector("#qscRecoverCount").textContent,
    "Word 1 is not in the BIP39 word list.");
  assert.equal(root.querySelector("#qscRecoverSubmit").disabled, true);
  box0.value = "ab";
  box0.oninput();
  const sug = root.querySelector("#qscRecoverSuggest");
  assert.equal(sug.hidden, false);
  assert.match(sug.innerHTML, /data-word="abandon"/);
  assert.match(sug.innerHTML, /data-word="ability"/);
  sug.onclick({ target: { dataset: { word: "abandon" } } });
  assert.equal(box0.value, "abandon");
  assert.equal(root.querySelector("#qscRecoverCount").textContent,
    "1 of 24 words");
  // Pasting the rest of the words fills the next boxes.
  const words = phrase.split(" ");
  const box1 = root.querySelector("#qscRecoverWord1");
  box1.value = words.slice(1).join(" ");
  box1.oninput();
  assert.equal(root.querySelector("#qscRecoverWord23").value, "art");
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(root.querySelector("#qscRecoverCount").textContent,
    "Phrase is valid.");
  assert.equal(root.querySelector("#qscRecoverSubmit").disabled, false);
  const wordsNow = phrase.split(" ");
  root.querySelector("#qscRecoverScheme").value = "ml_dsa_65";
  root.querySelector("#qscRecoverIndex").value = "7";
  root.querySelector("#qscRecoverPhrase").value = "bip39-pass";
  root.querySelector("#qscRecoverPass").value = "device-pass";
  root.querySelector("#qscRecoverPass2").value = "device-pass";
  await root.querySelector("#qscRecoverForm").onsubmit({ preventDefault() {} });
  const post = vm.runInContext("__post", ctx);
  const derive = vm.runInContext("__derive", ctx);
  assert.equal(wordsNow.length, 24);
  assert.equal(derive.mnemonic, phrase);
  assert.equal(derive.scheme, "ml_dsa_65");
  assert.equal(derive.index, 7);
  assert.equal(derive.passphrase, "bip39-pass");
  // The words stay in the browser; the server gets only the public key.
  assert.equal(post.p, "/api/wallet/address");
  assert.deepEqual(Object.keys(post.body), ["pk"]);
  assert.equal(vm.runInContext("QSC_WALLET.wal.address", ctx), "Qrestored");
  const vault = JSON.parse(ctx.localStorage.getItem("qswap.qsc.vault.v1"));
  assert.equal(vault.index, 7);
  assert.equal(vault.scheme, "ml_dsa_65");
  assert.equal(vm.runInContext("__signedIn", ctx), true);
});

test("phone wallet dialog offers the Coinbase Wallet app in the same browser", () => {
  const { ctx, getEl } = makeContext();
  ctx.ethers = {};
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) " +
    "AppleWebKit/537.36 Chrome/120.0 Mobile Safari/537.36";
  vm.runInContext("state", ctx).status = makeStatus();

  // Coinbase's app link needs a domain name; on a bare IP the button is hidden
  ctx.location = { hostname: "203.0.113.10" };
  vm.runInContext("renderWalletModal()", ctx);
  const ipHtml = getEl("#walletBody").innerHTML;
  assert.equal(ipHtml.includes("ethCoinbaseWallet"), false);
  assert.match(ipHtml, /app links do not work on a bare IP address/);
  assert.equal(ipHtml.includes("id=\"createForm\""), false);
  assert.equal(ipHtml.includes("id=\"importForm\""), false);

  ctx.location = { hostname: "swap.example.com" };
  vm.runInContext("renderWalletModal()", ctx);
  const html = getEl("#walletBody").innerHTML;
  assert.match(html, /id="ethCoinbaseWallet"/);
  assert.match(html, /id="ethMetaMaskApp"/);
  assert.match(html, /Open in Coinbase Wallet/);
  assert.match(html, /Open in MetaMask/);
  assert.match(html, /inside the MetaMask or Coinbase Wallet app/);
  assert.match(html, /install MetaMask or Coinbase Wallet first/);
  // phones must not offer the local browser ETH wallet
  assert.equal(html.includes("id=\"createForm\""), false);
  assert.equal(html.includes("id=\"importForm\""), false);
  assert.equal(html.includes("id=\"unlockForm\""), false);
  assert.equal(html.includes("metamask.app.link"), false);
  assert.equal(html.includes("Open in MetaMask app"), false);
  assert.equal(html.includes("go.cb-w.com"), false);
  assert.equal(html.includes("MetaMask is not installed"), false);
  assert.equal(html.includes("WalletConnect"), false);

  ctx.window.ethereum = {};
  vm.runInContext("renderWalletModal()", ctx);
  const withEth = getEl("#walletBody").innerHTML;
  assert.match(withEth, /id="ethMetaMask"/);
  assert.equal(withEth.includes("ethCoinbaseWallet"), false);
  delete ctx.window.ethereum;

  ctx.navigator.userAgent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)";
  vm.runInContext("renderWalletModal()", ctx);
  const desktop = getEl("#walletBody").innerHTML;
  assert.match(desktop, /MetaMask is not installed in this browser/);
  assert.equal(desktop.includes("ethCoinbaseWallet"), false);
  assert.match(desktop, /id="createForm"/);
  assert.match(desktop, /id="importForm"/);
});

test("phone Coinbase Wallet connect keeps the page in the same browser", async () => {
  const { ctx } = makeContext();
  const account = "0x" + "d".repeat(40);
  const calls = { sdk: null, request: [] };
  const fakeRaw = {
    request: async (args) => {
      calls.request.push(args);
      if (args.method === "eth_requestAccounts") return [account];
      if (args.method === "eth_accounts") return [account];
      throw new Error("unexpected request " + args.method);
    },
  };
  ctx.QSwapCoinbaseWallet = {
    createCoinbaseWalletSDK: (opts) => {
      calls.sdk = opts;
      return { getProvider: () => fakeRaw };
    },
  };
  class FakeProvider {
    constructor(raw) { this.raw = raw; }
    async getNetwork() { return { chainId: 31337n }; }
    async getSigner(addr) { return { address: addr }; }
    async getBalance() { return 0n; }
  }
  ctx.ethers = {
    BrowserProvider: FakeProvider,
    Contract: function Contract() { return { balanceOf: async () => 0n }; },
    getAddress: (a) => a,
    formatEther: () => "0.0",
    formatUnits: () => "0.0",
  };
  vm.runInContext("state", ctx).status = makeStatus();
  await vm.runInContext("connectCoinbaseWallet()", ctx);
  const out = vm.runInContext("ethWal", ctx);
  assert.equal(calls.sdk.appName, "QSwap");
  assert.deepEqual([...calls.sdk.appChainIds], [31337]);
  assert.equal(calls.sdk.preference.options, "eoaOnly");
  assert.equal(calls.request[0].method, "eth_requestAccounts");
  assert.equal(out.source, "coinbase");
  assert.equal(out.address, account);
  assert.equal(out.provider.raw, fakeRaw);
  assert.ok(out.signer);
  assert.equal(ctx.localStorage.getItem("qswap.eth.source"), "coinbase");
  assert.equal(vm.runInContext("ethSourceLabel()", ctx), "Coinbase Wallet");

  // after a page reload in the same browser, reconnect without a new prompt
  vm.runInContext("ethWal.signer = null; ethWal.provider = null; ethWal.address = null;", ctx);
  assert.equal(await vm.runInContext("tryCoinbaseSilent()", ctx), true);
  assert.equal(vm.runInContext("ethWal.address", ctx), account);
  assert.equal(calls.request.filter((r) => r.method === "eth_requestAccounts").length, 1);
  assert.equal(calls.request.some((r) => r.method === "eth_accounts"), true);
});

test("phone Coinbase reconnect retries with a fresh SDK provider", async () => {
  const { ctx } = makeContext();
  const account = "0x" + "e".repeat(40);
  let sdkCount = 0;
  ctx.QSwapCoinbaseWallet = {
    createCoinbaseWalletSDK: () => {
      sdkCount += 1;
      const ready = sdkCount > 1;
      return {
        getProvider: () => ({
          request: async (args) => {
            if (args.method === "eth_accounts") {
              if (!ready) throw new Error("Must call 'eth_requestAccounts' before other methods");
              return [account];
            }
            throw new Error("unexpected request " + args.method);
          },
        }),
      };
    },
  };
  class FakeProvider {
    constructor(raw) { this.raw = raw; }
    async getNetwork() { return { chainId: 31337n }; }
    async getSigner(addr) { return { address: addr }; }
    async getBalance() { return 0n; }
  }
  ctx.ethers = {
    BrowserProvider: FakeProvider,
    Contract: function Contract() { return { balanceOf: async () => 0n }; },
    getAddress: (a) => a,
    formatEther: () => "0.0",
    formatUnits: () => "0.0",
  };
  vm.runInContext("state", ctx).status = makeStatus();
  assert.equal(await vm.runInContext("tryCoinbaseSilent()", ctx), false);
  assert.equal(await vm.runInContext("tryCoinbaseSilent()", ctx), true);
  assert.equal(sdkCount, 2);
  assert.equal(vm.runInContext("ethWal.address", ctx), account);
  assert.equal(vm.runInContext("ethWal.source", ctx), "coinbase");
});

test("a lost server session signs in again with the saved QSC key", async () => {
  const { ctx } = makeContext();
  let restored = 0;
  let signed = 0;
  ctx.QSC_WALLET = {
    restoreSession: () => { restored += 1; return true; },
    signIn: async () => { signed += 1; return { ok: true }; },
    clearKey: () => { throw new Error("clearKey must not run"); },
  };
  assert.equal(await vm.runInContext("reloginWithSavedKey()", ctx), true);
  assert.equal(restored, 1);
  assert.equal(signed, 1);
  ctx.QSC_WALLET.restoreSession = () => false;
  assert.equal(await vm.runInContext("reloginWithSavedKey()", ctx), false);
  assert.equal(signed, 1);
});

test("showing the QSC login screen keeps the saved unlocked key", () => {
  const { ctx, getEl } = makeContext();
  let cleared = 0;
  ctx.QSC_WALLET = { clearKey: () => { cleared += 1; } };
  ctx.renderQscLogin = () => {};
  vm.runInContext("showLogin()", ctx);
  assert.equal(cleared, 0);
  assert.equal(getEl("#loginGate").hidden, false);
});

test("Coinbase Wallet browser shows the normal QSC login", () => {
  const { ctx, getEl } = makeContext();
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile CoinbaseWallet";
  ctx.QSC_WALLET = { clearKey: () => { throw new Error("clearKey must not run"); } };
  let rendered = 0;
  ctx.renderQscLogin = () => { rendered += 1; };
  vm.runInContext("showLogin('no saved QSC key for this wallet')", ctx);
  assert.equal(rendered, 1);
  assert.equal(getEl("#loginGate").hidden, false);
});

test("Coinbase Wallet browser connects with its injected wallet", async () => {
  const { ctx, getEl } = makeContext();
  const account = "0x" + "c".repeat(40);
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile CoinbaseWallet";
  ctx.window.ethereum = {
    isCoinbaseBrowser: true,
    request: async (args) => {
      if (args.method === "eth_requestAccounts") return [account];
      throw new Error("unexpected request " + args.method);
    },
  };
  ctx.QSwapCoinbaseWallet = { createCoinbaseWalletSDK: () => { throw new Error("SDK must not load"); } };
  class FakeProvider {
    constructor(raw) { this.raw = raw; }
    async getNetwork() { return { chainId: 31337n }; }
    async getSigner(addr) { return { address: addr }; }
    async getBalance() { return 0n; }
  }
  ctx.ethers = {
    BrowserProvider: FakeProvider,
    Contract: function Contract() { return { balanceOf: async () => 0n }; },
    getAddress: (a) => a,
    formatEther: () => "0.0",
    formatUnits: () => "0.0",
  };
  vm.runInContext("state", ctx).status = makeStatus();
  vm.runInContext("renderWalletModal()", ctx);
  const html = getEl("#walletBody").innerHTML;
  assert.match(html, /id="ethCoinbaseWallet"/);
  assert.equal(html.includes("ethMetaMask"), false);
  assert.equal(html.includes("id=\"createForm\""), false);
  await vm.runInContext("connectCoinbaseWallet()", ctx);
  const out = vm.runInContext("ethWal", ctx);
  assert.equal(out.source, "coinbase");
  assert.equal(out.address, account);
  assert.equal(out.provider.raw, ctx.window.ethereum);
});

test("MetaMask browser logs in with QSC and connects its injected wallet", async () => {
  const { ctx, getEl } = makeContext();
  const account = "0x" + "f".repeat(40);
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile MetaMask";
  ctx.window.ethereum = {
    isMetaMask: true,
    request: async (args) => {
      if (args.method === "eth_requestAccounts") return [account];
      if (args.method === "wallet_switchEthereumChain") return null;
      throw new Error("unexpected request " + args.method);
    },
  };
  // the app browser starts at the normal QSC login, not the app entry check
  let rendered = 0;
  ctx.renderPhoneEntry = () => { throw new Error("entry must not run in the app"); };
  ctx.renderQscLogin = () => { rendered += 1; };
  vm.runInContext("showLogin()", ctx);
  assert.equal(rendered, 1);
  class FakeProvider {
    constructor(raw) { this.raw = raw; }
    async getNetwork() { return { chainId: 31337n }; }
    async getSigner(addr) { return { address: addr }; }
    async getBalance() { return 0n; }
  }
  ctx.ethers = {
    BrowserProvider: FakeProvider,
    Contract: function Contract() { return { balanceOf: async () => 0n }; },
    getAddress: (a) => a,
    formatEther: () => "0.0",
    formatUnits: () => "0.0",
  };
  vm.runInContext("state", ctx).status = makeStatus();
  vm.runInContext("renderWalletModal()", ctx);
  const html = getEl("#walletBody").innerHTML;
  assert.match(html, /id="ethMetaMask"/);
  assert.equal(html.includes("ethCoinbaseWallet"), false);
  assert.equal(html.includes("id=\"createForm\""), false);
  await vm.runInContext("connectMetaMask()", ctx);
  const out = vm.runInContext("ethWal", ctx);
  assert.equal(out.source, "metamask");
  assert.equal(out.address, account);
  assert.equal(out.provider.raw, ctx.window.ethereum);
});

test("MetaMask browser connects its injected wallet on boot without a tap", async () => {
  const { ctx } = makeContext();
  const account = "0x" + "a".repeat(40);
  const calls = [];
  ctx.window.ethereum = {
    isMetaMask: true,
    request: async (args) => {
      calls.push(args.method);
      if (args.method === "wallet_switchEthereumChain") return null;
      if (args.method === "eth_requestAccounts") return [account];
      throw new Error("unexpected request " + args.method);
    },
  };
  class FakeProvider {
    constructor(raw) { this.raw = raw; }
    async getNetwork() { return { chainId: 31337n }; }
    async getSigner(addr) { return { address: addr }; }
    async getBalance() { return 0n; }
  }
  ctx.ethers = {
    BrowserProvider: FakeProvider,
    Contract: function Contract() { return { balanceOf: async () => 0n }; },
    getAddress: (a) => a,
    formatEther: () => "0.0",
    formatUnits: () => "0.0",
  };
  ctx.renderSwapForm = () => {};
  ctx.renderWalletModal = () => {};
  vm.runInContext("state", ctx).status = makeStatus();
  vm.runInContext("ethWal.mode = 'browser'", ctx);
  const ok = await vm.runInContext("ensureEthWallet()", ctx);
  assert.equal(ok, true);
  assert.equal(calls.filter((m) => m === "eth_requestAccounts").length, 1);
  const out = vm.runInContext("ethWal", ctx);
  assert.equal(out.source, "metamask");
  assert.equal(out.address, account);
});

test("MetaMask browser asks for the account only once when the user rejects", async () => {
  const { ctx } = makeContext();
  let asked = 0;
  ctx.window.ethereum = {
    isMetaMask: true,
    request: async (args) => {
      if (args.method === "wallet_switchEthereumChain") return null;
      if (args.method === "eth_requestAccounts") {
        asked += 1;
        const err = new Error("User rejected");
        err.code = 4001;
        throw err;
      }
      throw new Error("unexpected request " + args.method);
    },
  };
  class FakeProvider {
    constructor(raw) { this.raw = raw; }
    async getNetwork() { return { chainId: 31337n }; }
    async getSigner(addr) { return { address: addr }; }
    async getBalance() { return 0n; }
  }
  ctx.ethers = {
    BrowserProvider: FakeProvider,
    Contract: function Contract() { return { balanceOf: async () => 0n }; },
    getAddress: (a) => a,
    formatEther: () => "0.0",
    formatUnits: () => "0.0",
  };
  vm.runInContext("state", ctx).status = makeStatus();
  vm.runInContext("ethWal.mode = 'browser'", ctx);
  assert.equal(await vm.runInContext("ensureEthWallet()", ctx), false);
  assert.equal(await vm.runInContext("ensureEthWallet()", ctx), false);
  assert.equal(asked, 1);
});

test("phone opener button sends QSwap into the Coinbase Wallet browser", async () => {
  const { ctx, getEl } = makeContext();
  let opened = null;
  ctx.window.open = (url) => { opened = url; return null; };
  ctx.ethers = {};
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) " +
    "AppleWebKit/537.36 Chrome/120.0 Mobile Safari/537.36";
  ctx.location = { hostname: "swap.example.com", href: "https://swap.example.com/swap/" };
  vm.runInContext("state", ctx).status = makeStatus();
  vm.runInContext("renderWalletModal()", ctx);
  await getEl("#ethCoinbaseWallet").onclick();
  assert.equal(opened, "https://go.cb-w.com/dapp?cb_url=" +
    encodeURIComponent("https://swap.example.com/swap/?incb=1"));
  assert.match(getEl("#ethHint").textContent, /If nothing opens/);
});

test("phone login screen stays in the browser", () => {
  const { ctx, root } = makeWalletContext();
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14) Mobile";
  ctx.location = {
    hostname: "203.0.113.10", host: "203.0.113.10",
    pathname: "/swap/", search: "",
  };
  vm.runInContext("renderQscLogin(root, () => {})", ctx);
  assert.equal(root.innerHTML.includes("metamask.app.link"), false);
  assert.equal(root.innerHTML.includes("Open in MetaMask app"), false);
  assert.match(root.innerHTML, /id="qscGoImport"/);
});

test("105 USDC buys 1000 QSC when limits arrive as strings", () => {
  const { ctx, getEl } = makeContext();
  const r = quote(ctx, getEl, {
    direction: "eth_to_qsc", amount: "105", st: makeStatus(),
  });
  assert.equal(r.disabled, false);
  assert.equal(r.out, "1000");
  assert.equal(r.hintClass, "hint");
  assert.match(r.hint, /You lock 105 USDC first/);
});

test("QSC -> USDC works with string limits and prices", () => {
  const { ctx, getEl } = makeContext();
  const r = quote(ctx, getEl, {
    direction: "qsc_to_eth", amount: "1000", st: makeStatus(),
  });
  assert.equal(r.disabled, false);
  assert.equal(r.out, "95");
});

test("max QSC limit is enforced at the right value", () => {
  const { ctx, getEl } = makeContext();
  const low = makeStatus();
  low.wallets.maker.qsc_balance = "900";
  const atMax = quote(ctx, getEl, {
    direction: "eth_to_qsc", amount: "105", st: low,
  });
  assert.equal(atMax.disabled, true);
  assert.match(atMax.hint, /maker does not have enough QSC/);

  const over = quote(ctx, getEl, {
    direction: "eth_to_qsc", amount: "20000", st: makeStatus(),
  });
  assert.equal(over.disabled, true);
  assert.match(over.hint, /Maximum swap is 100000 QSC/);

  const ok = quote(ctx, getEl, {
    direction: "qsc_to_eth", amount: "100000",
    st: makeStatus(),
  });
  assert.equal(ok.hint.includes("Maximum swap"), false);
});

test("minimum swap 1000 QSC is enforced", () => {
  const { ctx, getEl } = makeContext();
  const minQsc = quote(ctx, getEl, {
    direction: "eth_to_qsc", amount: "104", st: makeStatus(),
  });
  assert.equal(minQsc.disabled, true);
  assert.match(minQsc.hint, /Minimum swap is 1000 QSC/);

  const minSell = quote(ctx, getEl, {
    direction: "qsc_to_eth", amount: "999", st: makeStatus(),
  });
  assert.equal(minSell.disabled, true);
  assert.match(minSell.hint, /Minimum swap is 1000 QSC/);

  const ok = quote(ctx, getEl, {
    direction: "eth_to_qsc", amount: "105", st: makeStatus(),
  });
  assert.equal(ok.disabled, false);
});

test("minimum token amount is enforced", () => {
  const { ctx, getEl } = makeContext();
  const st = makeStatus();
  st.settings.min_qsc = "0.1";
  const minAsset = quote(ctx, getEl, {
    direction: "eth_to_qsc", amount: "0.09", st,
  });
  assert.equal(minAsset.disabled, true);
  assert.match(minAsset.hint, /Minimum USDC amount is 0.1 USDC/);
});

test("swap page shows the taker QSC and ETH addresses in use", () => {
  const { ctx, getEl } = makeContext();
  const st = makeStatus();
  vm.runInContext("state", ctx).status = st;
  vm.runInContext("renderTakerAddrs()", ctx);
  let html = getEl("#takerAddrs").innerHTML;
  assert.match(html, /Taker QSC/);
  assert.match(html, /Qtaker/);
  assert.match(html, /Taker ETH/);
  assert.match(html, /0xaaaaaaaa/);
  assert.equal(getEl("#takerAddrs").hidden, false);

  // With a browser login and no browser ETH wallet, the app taker ETH
  // wallet is not the taker, so no ETH address is shown.
  st.user = { qsc: "Q" + "1".repeat(10), qsc_hex: "aa", scheme: "ml_dsa_44" };
  st.wallets.taker.qsc = "Q" + "1".repeat(10);
  vm.runInContext("renderTakerAddrs()", ctx);
  html = getEl("#takerAddrs").innerHTML;
  assert.match(html, /Q1111111111/);
  assert.equal(html.includes("Taker ETH"), false);

  // A connected browser ETH wallet is shown instead.
  browserWallet(ctx);
  vm.runInContext("renderTakerAddrs()", ctx);
  html = getEl("#takerAddrs").innerHTML;
  assert.match(html, /Taker ETH/);
  assert.match(html, /0xcccccccc/);
});

test("maker balance caps a token -> QSC swap", () => {
  const { ctx, getEl } = makeContext();
  const st = makeStatus();
  st.wallets.maker.qsc_balance = "521.861904767";
  const r = quote(ctx, getEl, {
    direction: "eth_to_qsc", amount: "105", st,
  });
  assert.equal(r.disabled, true);
  assert.match(r.hint, /maker does not have enough QSC/);
  assert.match(r.hint, /521\.86/);
});

test("taker balance below the amount blocks the swap", () => {
  const { ctx, getEl } = makeContext();
  const st = makeStatus();
  st.wallets.taker.tokens.USDC = "0.4";
  const buy = quote(ctx, getEl, {
    direction: "eth_to_qsc", amount: "105", st,
  });
  assert.equal(buy.disabled, true);
  assert.match(buy.hint, /Your USDC balance is too low/);

  st.wallets.taker.qsc_balance = "0.5";
  const sell = quote(ctx, getEl, {
    direction: "qsc_to_eth", amount: "1000", st,
  });
  assert.equal(sell.disabled, true);
  assert.match(sell.hint, /Your QSC balance is too low/);
});

test("QSC -> token is off when the maker pool is below 1000", () => {
  const { ctx, getEl } = makeContext();
  const st = makeStatus();
  st.eth_assets[0].sell_enabled = false;
  const r = quote(ctx, getEl, {
    direction: "qsc_to_eth", amount: "1000", st,
  });
  assert.equal(r.disabled, true);
  assert.match(r.hint, /pool is below 1000/);
});

test("QSC wallet login needs an unlocked browser ETH wallet", () => {
  const { ctx, getEl } = makeContext();
  const user = { qsc: "Quser", qsc_hex: "00", scheme: "ml_dsa_44" };
  const st = makeStatus({ user });
  st.wallets.taker.tokens = { USDC: "9940.2745", USDT: "10000" };

  const locked = quote(ctx, getEl, {
    direction: "eth_to_qsc", amount: "105", st,
  });
  assert.equal(locked.disabled, true);
  assert.match(locked.hint, /Connect and unlock a browser ETH wallet/);

  browserWallet(ctx);
  const ready = quote(ctx, getEl, {
    direction: "eth_to_qsc", amount: "105", st,
  });
  assert.equal(ready.disabled, false);
  assert.equal(ready.out, "1000");
});

test("phone entry point checks for Coinbase Wallet before the QSC login", () => {
  const { ctx: c2, getEl } = makeContext();
  c2.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile";
  c2.location = { hostname: "swap.example.com", href: "https://swap.example.com/swap/" };
  let entry = 0;
  let login = 0;
  c2.renderPhoneEntry = () => { entry += 1; };
  c2.renderQscLogin = () => { login += 1; };
  vm.runInContext("showLogin()", c2);
  assert.equal(entry, 1);
  assert.equal(login, 0);
  assert.equal(getEl("#loginGate").hidden, false);

  // a saved QSC wallet in Chrome does not skip the check
  const { ctx: c3 } = makeContext();
  c3.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile";
  c3.localStorage.setItem("qswap.qsc.vault.v1", "{}");
  let entry3 = 0;
  let login3 = 0;
  c3.renderPhoneEntry = () => { entry3 += 1; };
  c3.renderQscLogin = () => { login3 += 1; };
  vm.runInContext("showLogin()", c3);
  assert.equal(entry3, 1);
  assert.equal(login3, 0);

  // a stale "not installed" flag from an older visit does not skip the check
  const { ctx: c4 } = makeContext();
  c4.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile";
  c4.localStorage.setItem("qswap.phone.cb.missing", "1");
  let entry4 = 0;
  let login4 = 0;
  c4.renderPhoneEntry = () => { entry4 += 1; };
  c4.renderQscLogin = () => { login4 += 1; };
  vm.runInContext("showLogin()", c4);
  assert.equal(entry4, 1);
  assert.equal(login4, 0);

  // with only Coinbase marked missing, the entry check still tries MetaMask
  const { ctx: c5 } = makeContext();
  c5.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile";
  c5.sessionStorage = {
    getItem: (k) => (k === "qswap.phone.cb.missing" ? "1" : null),
    setItem() {}, removeItem() {},
  };
  let entry5 = 0;
  c5.renderPhoneEntry = () => { entry5 += 1; };
  vm.runInContext("showLogin()", c5);
  assert.equal(entry5, 1);

  // after both app checks fail in this tab, the login stays in Chrome
  const { ctx: c5b } = makeContext();
  c5b.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile";
  c5b.sessionStorage = {
    getItem: (k) => (k === "qswap.phone.cb.missing" || k === "qswap.phone.mm.missing" ? "1" : null),
    setItem() {}, removeItem() {},
  };
  let entry5b = 0;
  let login5b = 0;
  c5b.renderPhoneEntry = () => { entry5b += 1; };
  c5b.renderQscLogin = () => { login5b += 1; };
  vm.runInContext("showLogin()", c5b);
  assert.equal(entry5b, 0);
  assert.equal(login5b, 1);
});

test("phone entry shows both app buttons and opens the picked MetaMask intent", async () => {
  const { ctx } = makeContext();
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile";
  ctx.location = { hostname: "swap.example.com", href: "https://swap.example.com/swap/" };
  ctx.sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };
  const els = {};
  const el = (sel) => (els[sel] || (els[sel] = makeElement(sel)));
  const root = { innerHTML: "", querySelector: (sel) => el(sel) };
  let login = 0;
  ctx.renderQscLogin = () => { login += 1; };
  let asked = "";
  const intent = "intent://open?link_click_id=1#Intent;scheme=metamask;" +
    "package=io.metamask;B.branch_intent=true;S.browser_fallback_url=" +
    encodeURIComponent("https://swap.example.com/swap/?mmmissing=1") + ";end";
  ctx.fetch = async (url) => {
    asked = url;
    return { ok: true, json: async () => ({ url: intent }) };
  };
  vm.runInContext("renderPhoneEntry(__root, () => {})", Object.assign(ctx, { __root: root }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.match(root.innerHTML, /phoneOpenMetaMask/);
  assert.match(root.innerHTML, /phoneOpenCoinbase/);
  assert.match(root.innerHTML, /Choose a wallet app/);
  assert.match(root.innerHTML, /Continue in this browser/);
  // both apps are possible: wait for the user to pick one
  assert.equal(asked, "");
  assert.equal(ctx.location.href, "https://swap.example.com/swap/");
  els["#phoneOpenMetaMask"].onclick();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(login, 0);
  assert.equal(asked, "/api/mm-open?url=" +
    encodeURIComponent("https://swap.example.com/swap/?inmm=1"));
  assert.equal(ctx.location.href, intent);
});

test("phone entry opens the picked Coinbase Wallet intent after the choice", async () => {
  const { ctx } = makeContext();
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile";
  ctx.location = { hostname: "swap.example.com", href: "https://swap.example.com/swap/" };
  ctx.sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };
  const els = {};
  const el = (sel) => (els[sel] || (els[sel] = makeElement(sel)));
  const root = { innerHTML: "", querySelector: (sel) => el(sel) };
  let asked = "";
  const intent = "intent://open?_branch_referrer=x&link_click_id=1#Intent;" +
    "scheme=cbwallet;package=org.toshi;S.browser_fallback_url=" +
    encodeURIComponent("https://swap.example.com/swap/?cbmissing=1") +
    ";B.branch_intent=true;end";
  ctx.fetch = async (url) => {
    asked = url;
    return { ok: true, json: async () => ({ url: intent }) };
  };
  vm.runInContext("renderPhoneEntry(__root, () => {})", Object.assign(ctx, { __root: root }));
  els["#phoneOpenCoinbase"].onclick();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(asked, "/api/cb-open?url=" +
    encodeURIComponent("https://swap.example.com/swap/?incb=1"));
  assert.equal(ctx.location.href, intent);
});

test("phone entry tries Coinbase Wallet after MetaMask is missing", async () => {
  const { ctx } = makeContext();
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile";
  ctx.location = { hostname: "swap.example.com", href: "https://swap.example.com/swap/" };
  ctx.sessionStorage = {
    getItem: (k) => (k === "qswap.phone.mm.missing" ? "1" : null),
    setItem() {}, removeItem() {},
  };
  const els = {};
  const el = (sel) => (els[sel] || (els[sel] = makeElement(sel)));
  const root = { innerHTML: "", querySelector: (sel) => el(sel) };
  let asked = "";
  const intent = "intent://open?_branch_referrer=x&link_click_id=1#Intent;" +
    "scheme=cbwallet;package=org.toshi;S.browser_fallback_url=" +
    encodeURIComponent("https://swap.example.com/swap/?cbmissing=1") +
    ";B.branch_intent=true;end";
  ctx.fetch = async (url) => {
    asked = url;
    return { ok: true, json: async () => ({ url: intent }) };
  };
  vm.runInContext("renderPhoneEntry(__root, () => {})", Object.assign(ctx, { __root: root }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(root.innerHTML.includes("phoneOpenMetaMask"), false);
  assert.match(root.innerHTML, /phoneOpenCoinbase/);
  assert.equal(asked, "/api/cb-open?url=" +
    encodeURIComponent("https://swap.example.com/swap/?incb=1"));
  assert.equal(ctx.location.href, intent);
});

test("phone entry keeps the QSC login when a wallet app link fails", async () => {
  const { ctx } = makeContext();
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile";
  ctx.location = { hostname: "swap.example.com", href: "https://swap.example.com/swap/" };
  const els = {};
  const el = (sel) => (els[sel] || (els[sel] = makeElement(sel)));
  const root = { innerHTML: "", querySelector: (sel) => el(sel) };
  let login = 0;
  ctx.renderQscLogin = () => { login += 1; };
  ctx.fetch = async () => ({ ok: false, json: async () => ({}) });
  vm.runInContext("renderPhoneEntry(__root, () => {})", Object.assign(ctx, { __root: root }));
  els["#phoneOpenMetaMask"].onclick();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(ctx.location.href, "https://swap.example.com/swap/");
  assert.equal(login, 0);
  assert.equal(vm.runInContext("phoneMetaMaskMissing()", ctx), false);
  assert.equal(vm.runInContext("phoneCoinbaseMissing()", ctx), false);
  assert.match(els["#phoneEntryHint"].textContent, /QSwap opens inside the MetaMask or Coinbase Wallet app/);
  // the button works again, so the user can retry after closing the wallet app
  assert.equal(els["#phoneOpenMetaMask"].disabled, false);
});

test("phone entry logs in with QSC in Chrome when both apps are missing", () => {
  // MetaMask and Coinbase Wallet fallbacks return with ?mmmissing=1&cbmissing=1
  const { ctx } = makeContext();
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile";
  ctx.location = {
    hostname: "swap.example.com",
    href: "https://swap.example.com/swap/?mmmissing=1&cbmissing=1",
  };
  let login = 0;
  ctx.renderQscLogin = () => { login += 1; };
  ctx.renderPhoneEntry = () => { throw new Error("entry must not run again"); };
  vm.runInContext("showLogin()", ctx);
  assert.equal(login, 1);
  assert.equal(vm.runInContext("phoneMetaMaskMissing()", ctx), true);
  assert.equal(vm.runInContext("phoneCoinbaseMissing()", ctx), true);
  // no Ethereum browser wallet option in the phone dialog
  ctx.ethers = {};
  vm.runInContext("state", ctx).status = makeStatus();
  vm.runInContext("renderWalletModal()", ctx);
  const html = ctx.document.querySelector("#walletBody").innerHTML;
  assert.match(html, /MetaMask and Coinbase Wallet are not installed/);
  assert.equal(html.includes("id=\"ethCoinbaseWallet\""), false);
  assert.equal(html.includes("id=\"ethMetaMaskApp\""), false);
  assert.equal(html.includes("id=\"createForm\""), false);
  assert.equal(html.includes("id=\"importForm\""), false);
  assert.equal(html.includes("id=\"unlockForm\""), false);

  // iPhone shows the app buttons and opens the MetaMask app link
  const { ctx: ios } = makeContext();
  ios.navigator.userAgent = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) Mobile";
  ios.location = { hostname: "swap.example.com", href: "https://swap.example.com/swap/" };
  const els = {};
  const el = (sel) => (els[sel] || (els[sel] = makeElement(sel)));
  const root = { innerHTML: "", querySelector: (sel) => el(sel) };
  let loginIos = 0;
  ios.renderQscLogin = () => { loginIos += 1; };
  vm.runInContext("renderPhoneEntry(__root, () => {})", Object.assign(ios, { __root: root }));
  assert.equal(loginIos, 0);
  assert.match(root.innerHTML, /phoneOpenMetaMask/);
  assert.match(root.innerHTML, /phoneOpenCoinbase/);
  els["#phoneOpenMetaMask"].onclick();
  assert.equal(ios.location.href, "https://metamask.app.link/dapp/swap.example.com/swap/?inmm=1");
});

test("MetaMask browser does not open a second copy of the swap page", () => {
  const { ctx } = makeContext();
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile";
  ctx.location = {
    hostname: "swap.example.com",
    href: "https://swap.example.com/swap/?inmm=1",
  };
  ctx.window.ethereum = { isMetaMask: true };
  let entry = 0;
  let login = 0;
  ctx.renderPhoneEntry = () => { entry += 1; };
  ctx.renderQscLogin = () => { login += 1; };
  vm.runInContext("showLogin()", ctx);
  assert.equal(entry, 0);
  assert.equal(login, 1);
  assert.equal(ctx.localStorage.getItem("qswap.in.metamask"), "1");
});

test("wallet browser marker survives a reload without the provider", () => {
  const { ctx } = makeContext();
  ctx.navigator.userAgent = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile";
  ctx.localStorage.setItem("qswap.in.metamask", "1");
  ctx.location = {
    hostname: "swap.example.com", href: "https://swap.example.com/swap/",
  };
  let entry = 0;
  let login = 0;
  ctx.renderPhoneEntry = () => { entry += 1; };
  ctx.renderQscLogin = () => { login += 1; };
  vm.runInContext("showLogin()", ctx);
  assert.equal(entry, 0);
  assert.equal(login, 1);
  assert.equal(vm.runInContext("isMetaMaskBrowser()", ctx), true);
});

test("QSC login saves the session token and api() sends it in a header", async () => {
  const { ctx } = makeWalletContext();
  vm.runInContext(`
    QSC_WALLET.setWallet({ address: "Qmaker", pk: "cd".repeat(1312),
      scheme: "ml_dsa_44" }, "ab".repeat(2560));
  `, ctx);
  ctx.QSCPQ = { sign: () => "00" };
  ctx.fetch = async (p) => ({
    ok: true,
    json: async () => (p === "/api/login/challenge"
      ? { message: loginMessage("Qmaker") }
      : { ok: true, token: "tok-1" }),
  });
  await vm.runInContext("QSC_WALLET.signIn()", ctx);
  assert.equal(ctx.sessionStorage.getItem("qswap.qsc.token.v1"), "tok-1");
  assert.equal(ctx.localStorage.getItem("qswap.qsc.token.v1"), null);
  assert.equal(vm.runInContext("QSC_WALLET.getToken()", ctx), "tok-1");
  vm.runInContext("QSC_WALLET.clearKey()", ctx);
  assert.equal(ctx.sessionStorage.getItem("qswap.qsc.token.v1"), null);
  assert.equal(vm.runInContext("QSC_WALLET.getToken()", ctx), "");
});

test("api() sends the saved QSC session token in the X-QSwap-Session header", async () => {
  const { ctx } = makeContext();
  let seen = null;
  ctx.QSC_WALLET = { getToken: () => "tok-1" };
  ctx.fetch = async (path, init) => {
    seen = init;
    return { ok: true, json: async () => ({ ok: 1 }) };
  };
  await vm.runInContext('api("/api/status")', ctx);
  assert.equal(seen.headers["X-QSwap-Session"], "tok-1");
  ctx.QSC_WALLET = { getToken: () => "" };
  await vm.runInContext('api("/api/status")', ctx);
  assert.equal(seen.headers["X-QSwap-Session"], undefined);
});

test("claim runs automatically when it is available, and only once", () => {
  const { ctx } = makeContext();
  const state = vm.runInContext("state", ctx);
  state.status = makeStatus({ user: { qsc: "Qtaker", qsc_hex: "aa", scheme: "ml_dsa_44" } });
  ctx.QSC_WALLET = { wal: { sk: "ab".repeat(2560) }, getToken: () => "" };
  const calls = [];
  ctx.doAction = (action, opts) => { calls.push([action, !!(opts && opts.auto)]); };
  state.active = {
    id: "0x" + "a".repeat(64), direction: "eth_to_qsc", mine: true,
    status: "in_progress",
    actions: { claim: { available: true, reason: "" }, refund: { available: false, reason: "" } },
  };
  // H8: without locally stored agreed terms nothing auto-signs.
  assert.equal(vm.runInContext("maybeAutoAction()", ctx), false);
  assert.deepEqual(calls, []);
  seedTerms(ctx, state.active.id);
  assert.equal(vm.runInContext("maybeAutoAction()", ctx), true);
  assert.deepEqual(calls, [["claim", true]]);
  // the same swap does not start a second claim, for example after a wallet reject
  assert.equal(vm.runInContext("maybeAutoAction()", ctx), false);
  assert.deepEqual(calls, [["claim", true]]);
});

test("auto claim skips swaps that are not mine or need a locked wallet", () => {
  const { ctx } = makeContext();
  const state = vm.runInContext("state", ctx);
  state.status = makeStatus({ user: { qsc: "Qtaker", qsc_hex: "aa", scheme: "ml_dsa_44" } });
  ctx.QSC_WALLET = { wal: { sk: "" }, getToken: () => "" };
  const calls = [];
  ctx.doAction = (action) => { calls.push(action); };
  const view = {
    id: "0x" + "b".repeat(64), direction: "eth_to_qsc", mine: true,
    actions: { claim: { available: true, reason: "" } },
  };
  // locked QSC wallet: wait until the wallet is unlocked
  state.active = { ...view };
  assert.equal(vm.runInContext("maybeAutoAction()", ctx), false);
  // maker view of a taker swap: never claim for another wallet
  ctx.QSC_WALLET.wal.sk = "ab".repeat(2560);
  state.active = { ...view, mine: false };
  assert.equal(vm.runInContext("maybeAutoAction()", ctx), false);
  // QSC -> token needs the browser ETH wallet
  state.active = { ...view, direction: "qsc_to_eth" };
  assert.equal(vm.runInContext("maybeAutoAction()", ctx), false);
  // a swap without an available claim does nothing
  state.active = { ...view, direction: "eth_to_qsc", actions: { claim: { available: false } } };
  assert.equal(vm.runInContext("maybeAutoAction()", ctx), false);
  assert.deepEqual(calls, []);
});

test("refund runs automatically, and wins over claim after a timeout", () => {
  const { ctx } = makeContext();
  const state = vm.runInContext("state", ctx);
  state.status = makeStatus({ user: { qsc: "Qtaker", qsc_hex: "aa", scheme: "ml_dsa_44" } });
  ctx.QSC_WALLET = { wal: { sk: "ab".repeat(2560) }, getToken: () => "" };
  const calls = [];
  ctx.doAction = (action) => { calls.push(action); };
  const ethWal = vm.runInContext("ethWal", ctx);
  const view = {
    id: "0x" + "c".repeat(64), direction: "eth_to_qsc", mine: true,
    actions: {
      claim: { available: true, reason: "" },
      refund: { available: true, reason: "" },
    },
  };
  // ETH -> QSC refund is on Ethereum: wait for the browser ETH wallet
  state.active = { ...view };
  seedTerms(ctx, view.id);
  assert.equal(vm.runInContext("maybeAutoAction()", ctx), false);
  ethWal.mode = "browser";
  ethWal.address = "0x" + "a".repeat(40);
  ethWal.signer = {};
  assert.equal(vm.runInContext("maybeAutoAction()", ctx), true);
  assert.deepEqual(calls, ["refund"]);
  // no second refund for the same swap, for example after a wallet reject
  assert.equal(vm.runInContext("maybeAutoAction()", ctx), false);
  assert.deepEqual(calls, ["refund"]);
});

test("QSC -> token refund needs the unlocked QSC wallet", () => {
  const { ctx } = makeContext();
  const state = vm.runInContext("state", ctx);
  state.status = makeStatus({ user: { qsc: "Qtaker", qsc_hex: "aa", scheme: "ml_dsa_44" } });
  ctx.QSC_WALLET = { wal: { sk: "" }, getToken: () => "" };
  const calls = [];
  ctx.doAction = (action) => { calls.push(action); };
  state.active = {
    id: "0x" + "d".repeat(64), direction: "qsc_to_eth", mine: true,
    actions: { refund: { available: true, reason: "" } },
  };
  seedTerms(ctx, state.active.id);
  assert.equal(vm.runInContext("maybeAutoAction()", ctx), false);
  ctx.QSC_WALLET.wal.sk = "ab".repeat(2560);
  assert.equal(vm.runInContext("maybeAutoAction()", ctx), true);
  assert.deepEqual(calls, ["refund"]);
});

test("history shows one current step line, including a maker step", () => {
  const { ctx, getEl } = makeContext();
  const state = vm.runInContext("state", ctx);
  state.status = makeStatus();
  state.swaps = [{
    id: "0x" + "a".repeat(64), direction: "eth_to_qsc", status: "in_progress",
    created_at: Math.floor(Date.now() / 1000), amount_eth: "105",
    amount_qsc: "1000", eth_asset_label: "USDC", mine: true,
    steps: [
      { key: "lock_eth", title: "Lock USDC", state: "done" },
      { key: "lock_qsc", title: "Maker locks QSC", state: "active" },
      { key: "claim_qsc", title: "Claim QSC", state: "pending" },
    ],
  }];
  vm.runInContext("renderHistory()", ctx);
  const html = getEl("#historyBody").innerHTML;
  assert.match(html, /Maker locks QSC/);
  assert.ok(!html.includes("Claim QSC"));
});

test("browser key derivation and swap secret hashes match the QSC node", async (t) => {
  // web/vendor/ is not in every checkout (it is deployed separately);
  // skip rather than fail when the bundles are absent.
  for (const f of ["vendor/qsc_pq.js", "vendor/bip39.js"]) {
    if (!fs.existsSync(path.join(WEB, f))) {
      t.skip(`web/${f} not present in this checkout`);
      return;
    }
  }
  const ctx = vm.createContext({
    crypto: webcrypto, TextEncoder, TextDecoder, console,
  });
  ctx.window = ctx;
  ctx.globalThis = ctx;
  for (const f of ["vendor/qsc_pq.js", "vendor/bip39.js", "qsc_keys.js"]) {
    vm.runInContext(fs.readFileSync(path.join(WEB, f), "utf8"), ctx,
      { filename: f });
  }
  const phrase = ("abandon ".repeat(23)) + "art";
  const k = await vm.runInContext(
    `QSC_KEYS.deriveKeys("${phrase}", "ml_dsa_44", 0, "")`, ctx);
  assert.equal(k.sk.slice(0, 32), "58961efb04771c2abc96695866d61c6d");
  assert.equal(k.sk.length, 5120);
  assert.equal(k.pk.length, 2624);
  const k2 = await vm.runInContext(
    `QSC_KEYS.deriveKeys("${phrase}", "ml_dsa_44", 3, "bip39-pass")`, ctx);
  assert.equal(k2.sk.slice(0, 32), "ae1d6a660d5af3a1a7e1ffca54a2913e");
  const secret = "000102030405060708090a0b0c0d0e0f" +
    "101112131415161718191a1b1c1d1e1f";
  const hashes = await vm.runInContext(
    `QSC_KEYS.secretHashes("${secret}", "keccak512")`, ctx);
  assert.equal(hashes.hash_eth,
    "630dcd2966c4336691125448bbb25b4ff412a49c732db2c8abc1b8581bd710dd");
  assert.equal(hashes.hash_qsc,
    "1414d219f4863f278acca4a4b5149298e2ec4f001d83f5f6e09fb14d7b47732e9" +
    "ee6aaccbebedf2092b9cb209694b7eb8e7e36bbec9f9866a031d8901f891099");
  const pre = await vm.runInContext(
    `QSC_KEYS.secretHashes("${secret}", "sha256")`, ctx);
  assert.equal(pre.hash_qsc, hashes.hash_eth);
  const m = await vm.runInContext("QSC_KEYS.newMnemonic()", ctx);
  assert.equal(m.split(" ").length, 24);
  const ok = await vm.runInContext(
    `QSC_BIP39.checksumOk(${JSON.stringify(m)}.split(" "))`, ctx);
  assert.equal(ok, true);
});

test("sha256 hash rule makes hash_qsc equal hash_eth (pre-fork)", async () => {
  // qsc_keys.js alone (no vendor bundles): when the server reports
  // hash_rule "sha256" (pre-Keccak-fork heights only), the browser
  // sends identical hashlocks. Post-fork the server always reports
  // "keccak512" and the mainnet guard applies.
  const ctx = vm.createContext({
    crypto: webcrypto, TextEncoder, TextDecoder, console,
  });
  ctx.window = ctx;
  ctx.globalThis = ctx;
  vm.runInContext(fs.readFileSync(path.join(WEB, "qsc_keys.js"), "utf8"),
    ctx, { filename: "qsc_keys.js" });
  const secret = "000102030405060708090a0b0c0d0e0f" +
    "101112131415161718191a1b1c1d1e1f";
  const sha = await vm.runInContext(
    `QSC_KEYS.secretHashes("${secret}", "sha256")`, ctx);
  assert.equal(sha.hash_qsc, sha.hash_eth);
  assert.equal(sha.hash_qsc.length, 64);
  const kec = await vm.runInContext(
    `QSC_KEYS.secretHashes("${secret}", "keccak512")`, ctx);
  assert.equal(kec.hash_qsc.length, 128);
  assert.notEqual(kec.hash_qsc, kec.hash_eth);
});

/* ---- H8 signing-intent verification ------------------------------- */
test("login challenge must match this origin, wallet and expiry", async () => {
  const { ctx } = makeWalletContext();
  vm.runInContext(`
    QSC_WALLET.setWallet({ address: "Qmaker", pk: "cd".repeat(1312),
      scheme: "ml_dsa_44" }, "ab".repeat(2560));
  `, ctx);
  const verify = (msg) => vm.runInContext(
    `QSC_WALLET.verifyLoginMessage(${JSON.stringify(msg)})`, ctx);
  assert.equal(verify(loginMessage("Qmaker")).Address, "Qmaker");
  const now = Math.floor(Date.now() / 1000);
  for (const bad of [
    loginMessage("Qmaker", { Domain: "evil.example.com" }),
    loginMessage("Qmaker", { Origin: "https://evil.example.com" }),
    loginMessage("Qother"),
    loginMessage("Qmaker", { Issued: String(now - 1000),
      Expires: String(now - 700) }),
    loginMessage("Qmaker", { Expires: String(now + 100000) }),
    loginMessage("Qmaker") + "\nExtra: line",
    "hello",
  ]) {
    assert.throws(() => verify(bad), /Refusing to sign/);
  }
  // signIn refuses before the signer is ever called.
  let signed = 0;
  ctx.QSCPQ = { sign: () => { signed += 1; return "00"; } };
  ctx.fetch = async () => ({
    ok: true,
    json: async () => ({
      message: loginMessage("Qmaker",
        { Origin: "https://evil.example.com" }) }),
  });
  await assert.rejects(vm.runInContext("QSC_WALLET.signIn()", ctx),
    /Refusing to sign/);
  assert.equal(signed, 0);
});

const word = (hex) => String(hex).replace(/^0x/, "").padStart(64, "0");
const addrWord = (a) => "0".repeat(24) + a.slice(2).toLowerCase();
const uintWord = (n) => BigInt(n).toString(16).padStart(64, "0");

function ethView(overrides = {}) {
  return {
    id: "swap1", direction: "eth_to_qsc", eth_asset: "USDC",
    eth_asset_label: "USDC", amount_eth: "105", amount_qsc: "1000",
    amount_eth_wei: "105000000", amount_qsc_shor: "1000000000000",
    eth_token: "0x" + "1".repeat(40),
    taker_eth: "0x" + "c".repeat(40), maker_eth: "0x" + "b".repeat(40),
    taker_qsc: "aa".repeat(32), maker_qsc: "bb".repeat(32),
    hash_eth: "11".repeat(32), hash_qsc: "22".repeat(64),
    eth_timeout: 1900000000, qsc_unlock_height: 100,
    qsc_refund_height: 200, ...overrides,
  };
}
function ethStatus(ctx, view) {
  const state = vm.runInContext("state", ctx);
  state.status = makeStatus({
    t1_seconds: 7200, t2_seconds: 3600,
    user: { qsc: "Qtaker", qsc_hex: view.taker_qsc, scheme: "ml_dsa_44" },
    eth: { rpc: "http://127.0.0.1:8547", chain_id: 31337, block: 100,
      htlc: "0x" + "9".repeat(40) },
    eth_assets: [{
      symbol: "USDC", label: "USDC", address: view.eth_token, decimals: 6,
      min_amount: "0.1", buy_price: "0.105", sell_price: "0.095",
      sell_enabled: true, native: false, htlc: "0x" + "9".repeat(40),
    }],
  });
  return state;
}
function lockRequest(view, overrides = {}) {
  const htlc = "0x" + "9".repeat(40);
  return {
    kind: "lock_eth", chain: "eth", to: htlc, value: "0",
    chain_id: 31337, token: view.eth_token,
    data: "0xecac467d" + word(view.hash_eth) + addrWord(view.maker_eth)
      + addrWord(view.eth_token) + uintWord(view.amount_eth_wei)
      + uintWord(view.eth_timeout),
    approvals: [{
      to: view.eth_token, value: "0", chain_id: 31337,
      data: "0x095ea7b3" + addrWord(htlc)
        + uintWord(view.amount_eth_wei),
    }],
    terms: { ...view },
    ...overrides,
  };
}

test("ETH lock calldata is verified against the agreed terms", async () => {
  const { ctx } = makeContext();
  const view = ethView();
  ethStatus(ctx, view);
  ctx.QSC_WALLET = { wal: { sk: "ab" }, getToken: () => "" };
  const verify = (req, opts = {}) => vm.runInContext(
    `verifyTxRequest(${JSON.stringify(view)}, ${JSON.stringify(req)}, `
    + `${JSON.stringify(opts)})`, ctx);
  // No stored terms: manual confirmation, never automatic.
  const manual = await verify(lockRequest(view));
  assert.equal(manual.needsConfirm, true);
  await assert.rejects(verify(lockRequest(view), { auto: true }),
    /Refusing to sign/);
  seedTerms(ctx, view.id);
  vm.runInContext(`saveSwapTerms(${JSON.stringify(view.id)}, `
    + `${JSON.stringify(view)})`, ctx);
  const ok = await verify(lockRequest(view), { auto: true });
  assert.equal(ok.needsConfirm, false);

  const htlc = "0x" + "9".repeat(40);
  const evil = "0x" + "e".repeat(40);
  const tampered = [
    // recipient redirected
    lockRequest(view, { data: "0xecac467d" + word(view.hash_eth)
      + addrWord(evil) + addrWord(view.eth_token)
      + uintWord(view.amount_eth_wei) + uintWord(view.eth_timeout) }),
    // amount inflated
    lockRequest(view, { data: "0xecac467d" + word(view.hash_eth)
      + addrWord(view.maker_eth) + addrWord(view.eth_token)
      + uintWord("999000000") + uintWord(view.eth_timeout) }),
    // approval spender redirected
    lockRequest(view, { approvals: [{ to: view.eth_token, value: "0",
      chain_id: 31337, data: "0x095ea7b3" + addrWord(evil)
        + uintWord(view.amount_eth_wei) }] }),
    // unlimited approval
    lockRequest(view, { approvals: [{ to: view.eth_token, value: "0",
      chain_id: 31337, data: "0x095ea7b3" + addrWord(htlc)
        + "f".repeat(64) }] }),
    // unknown selector (transfer)
    lockRequest(view, { data: "0xa9059cbb" + addrWord(evil)
      + uintWord(view.amount_eth_wei) }),
    // wrong contract / chain / value
    lockRequest(view, { to: evil }),
    lockRequest(view, { chain_id: 1 }),
    lockRequest(view, { value: "1000" }),
    // hashlock swapped
    lockRequest(view, { data: "0xecac467d" + word("33".repeat(32))
      + addrWord(view.maker_eth) + addrWord(view.eth_token)
      + uintWord(view.amount_eth_wei) + uintWord(view.eth_timeout) }),
  ];
  for (const req of tampered) {
    await assert.rejects(verify(req, { auto: true }), /Refusing to sign/);
  }
});

test("ETH claim secret and refund hashlock are verified", async () => {
  const { ctx } = makeContext();
  const secret = "42".repeat(32);
  const hashes = await vm.runInContext(
    `QSC_KEYS.secretHashes("${secret}", "keccak512")`, ctx);
  const view = ethView({ direction: "qsc_to_eth",
    hash_eth: hashes.hash_eth, hash_qsc: hashes.hash_qsc });
  ethStatus(ctx, view);
  ctx.QSC_WALLET = { wal: { sk: "ab" }, getToken: () => "" };
  vm.runInContext(`saveSwapTerms(${JSON.stringify(view.id)}, `
    + `${JSON.stringify(view)})`, ctx);
  const htlc = "0x" + "9".repeat(40);
  const claim = {
    kind: "claim_eth", to: htlc, value: "0", chain_id: 31337,
    data: "0x84cc9dfb" + word(view.hash_eth) + word(secret),
    terms: { ...view },
  };
  const verify = (v, req) => vm.runInContext(
    `verifyTxRequest(${JSON.stringify(v)}, ${JSON.stringify(req)}, `
    + `{ auto: true })`, ctx);
  assert.equal((await verify(view, claim)).needsConfirm, false);
  const badSecret = { ...claim,
    data: "0x84cc9dfb" + word(view.hash_eth) + word("43".repeat(32)) };
  await assert.rejects(verify(view, badSecret), /Refusing to sign/);

  const refundView = ethView();
  ethStatus(ctx, refundView);
  vm.runInContext(`saveSwapTerms(${JSON.stringify(refundView.id)}, `
    + `${JSON.stringify(refundView)})`, ctx);
  const refund = {
    kind: "refund_eth", to: htlc, value: "0", chain_id: 31337,
    data: "0x7249fbb6" + word(refundView.hash_eth),
    terms: { ...refundView },
  };
  assert.equal((await verify(refundView, refund)).needsConfirm, false);
  const badRefund = { ...refund,
    data: "0x7249fbb6" + word("33".repeat(32)) };
  await assert.rejects(verify(refundView, badRefund), /Refusing to sign/);
});

/* Minimal protobuf encoder + signable-hash builder mirroring
   QSC_node, to build a genuine QSC claim request in the test. */
function protoVarint(n) {
  let v = BigInt(n);
  const out = [];
  do {
    let b = Number(v & 0x7fn);
    v >>= 7n;
    if (v) b |= 0x80;
    out.push(b);
  } while (v);
  return Buffer.from(out);
}
function protoBytes(num, bytes) {
  return Buffer.concat([protoVarint((num << 3) | 2),
    protoVarint(bytes.length), bytes]);
}
function protoUint(num, n) {
  return Buffer.concat([protoVarint(num << 3), protoVarint(n)]);
}
const u64be = (n) => {
  const b = Buffer.alloc(8);
  b.writeBigUInt64BE(BigInt(n));
  return b;
};
const u32be = (n) => {
  const b = Buffer.alloc(4);
  b.writeUInt32BE(n);
  return b;
};

test("QSC claim is decoded, hash-checked and terms-checked", async () => {
  const { ctx } = makeContext();
  const secret = Buffer.from("42".repeat(32), "hex");
  const hashes = await vm.runInContext(
    `QSC_KEYS.secretHashes("${secret.toString("hex")}", "keccak512")`, ctx);
  const pk = "cd".repeat(1312);
  const view = ethView({ hash_eth: hashes.hash_eth,
    hash_qsc: hashes.hash_qsc });
  ethStatus(ctx, view);
  ctx.QSC_WALLET = { wal: { sk: "ab", pk, scheme: "ml_dsa_44" },
    getToken: () => "" };
  vm.runInContext(`saveSwapTerms(${JSON.stringify(view.id)}, `
    + `${JSON.stringify(view)})`, ctx);

  const chainId = Buffer.from("77".repeat(64), "hex");
  const lockId = Buffer.from("55".repeat(64), "hex");
  const buildClaim = (beneficiaryHex, amount) => {
    const record = Buffer.concat([
      protoBytes(1, lockId),
      protoBytes(2, Buffer.from(view.maker_qsc, "hex")),
      protoBytes(3, Buffer.from(beneficiaryHex, "hex")),
      protoBytes(4, Buffer.from("99".repeat(32), "hex")),
      protoUint(5, amount),
      protoUint(6, view.qsc_unlock_height),
      protoUint(7, view.qsc_refund_height),
      protoBytes(8, Buffer.from(view.hash_qsc, "hex")),
    ]);
    const body = Buffer.concat([
      protoBytes(1, lockId), protoBytes(2, secret),
      protoBytes(3, record),
    ]);
    const fee = 1000;
    const nonce = 7;
    const tx = Buffer.concat([
      protoUint(2, fee),
      protoBytes(3, Buffer.from(pk, "hex")),
      protoUint(5, nonce),
      protoBytes(30, body),
      protoUint(32, 3),
      protoUint(33, 2),
    ]);
    const payload = Buffer.concat([
      Buffer.from("QSC-CLAIM-TIMELOCK-V1"), chainId, lockId, secret,
      record, u64be(fee),
    ]);
    const keccak = (b) => Buffer.from(vm.runInContext(
      `QSC_KEYS.keccak512(new Uint8Array(${JSON.stringify([...b])}))`, ctx));
    const payloadHash = keccak(payload);
    const signable = Buffer.concat([
      Buffer.from("QSC-TX-V2"), chainId, Buffer.from([22]), u32be(2),
      u64be(nonce), payloadHash, u32be(3),
    ]);
    return {
      kind: "claim_qsc", chain: "qsc",
      tx: tx.toString("base64"), hash: keccak(signable).toString("hex"),
      chain_id: chainId.toString("hex"), nonce, fee, size: tx.length,
      terms: { ...view },
    };
  };
  const verify = (req) => vm.runInContext(
    `verifyTxRequest(${JSON.stringify(view)}, ${JSON.stringify(req)}, `
    + `{ auto: true })`, ctx);
  const good = buildClaim(view.taker_qsc, view.amount_qsc_shor);
  assert.equal((await verify(good)).needsConfirm, false);
  // Hash that does not commit to the decoded tx (blind-signing bait).
  await assert.rejects(verify({ ...good, hash: "00".repeat(64) }),
    /Refusing to sign/);
  // Beneficiary redirected, with a correctly recomputed hash.
  await assert.rejects(verify(buildClaim("ee".repeat(32),
    view.amount_qsc_shor)), /Refusing to sign/);
  // Amount inflated, correctly recomputed hash.
  await assert.rejects(verify(buildClaim(view.taker_qsc, "999000000000")),
    /Refusing to sign/);
  // Undecodable / missing transaction fails closed.
  await assert.rejects(verify({ ...good, tx: "not-base64!!" }),
    /Refusing to sign/);
  await assert.rejects(verify({ ...good, tx: "", chain_id: "" }),
    /Refusing to sign/);
});

test("Garden redeem order id is recomputed from its terms", async () => {
  const { ctx } = makeContext();
  const secret = "42".repeat(32);
  const hashes = await vm.runInContext(
    `QSC_KEYS.secretHashes("${secret}", "keccak512")`, ctx);
  const view = ethView({ direction: "qsc_to_eth",
    hash_eth: hashes.hash_eth, hash_qsc: hashes.hash_qsc });
  ethStatus(ctx, view);
  ctx.QSC_WALLET = { wal: { sk: "ab" }, getToken: () => "" };
  vm.runInContext(`saveSwapTerms(${JSON.stringify(view.id)}, `
    + `${JSON.stringify(view)})`, ctx);
  const htlc = "0x" + "9".repeat(40);
  const garden = {
    initiator: view.maker_eth, redeemer: view.taker_eth,
    amount: view.amount_eth_wei, timelock_blocks: 300,
    htlc, token: view.eth_token,
  };
  // Independent order-id computation: sha256(abi.encode(chainId,
  // secretHash, initiator, redeemer, timelockBlocks, amount, htlc)).
  const { createHash } = await import("node:crypto");
  const enc = Buffer.concat([
    Buffer.from(uintWord(31337), "hex"),
    Buffer.from(view.hash_eth, "hex"),
    Buffer.from(addrWord(garden.initiator), "hex"),
    Buffer.from(addrWord(garden.redeemer), "hex"),
    Buffer.from(uintWord(garden.timelock_blocks), "hex"),
    Buffer.from(uintWord(garden.amount), "hex"),
    Buffer.from(addrWord(htlc), "hex"),
  ]);
  garden.order_id = createHash("sha256").update(enc).digest("hex");
  const req = {
    kind: "claim_eth", to: htlc, value: "0", chain_id: 31337,
    data: "0xf7ff7207" + word(garden.order_id) + uintWord(64)
      + uintWord(32) + word(secret) + "0".repeat(64),
    garden, terms: { ...view },
  };
  const verify = (r) => vm.runInContext(
    `verifyTxRequest(${JSON.stringify(view)}, ${JSON.stringify(r)}, `
    + `{ auto: true })`, ctx);
  assert.equal((await verify(req)).needsConfirm, false);
  // Redeemer redirected in the terms: order id no longer matches.
  await assert.rejects(verify({ ...req,
    garden: { ...garden, redeemer: "0x" + "e".repeat(40) } }),
  /Refusing to sign/);
  // No Garden terms: cannot verify recipient/amount, never automatic.
  const bare = { ...req };
  delete bare.garden;
  await assert.rejects(verify(bare), /Refusing to sign/);
  const manual = await vm.runInContext(
    `verifyTxRequest(${JSON.stringify(view)}, ${JSON.stringify(bare)}, {})`,
    ctx);
  assert.equal(manual.needsConfirm, true);
});

test("swap secrets expire, legacy entries still recover (H9)", () => {
  const { ctx } = makeContext();
  const secret = "ab".repeat(32);
  vm.runInContext(`saveSwapSecret("s1", "${secret}")`, ctx);
  assert.equal(vm.runInContext(`getSwapSecret("s1")`, ctx), secret);
  const stored = JSON.parse(ctx.localStorage.getItem("qswap.secrets.v1"));
  assert.equal(stored.s1.secret, secret);
  assert.ok(Math.abs(Date.now() - stored.s1.at) < 60000);
  // Legacy plain-string entry (pre-hardening) is still readable.
  ctx.localStorage.setItem("qswap.secrets.v1",
    JSON.stringify({ old: secret }));
  assert.equal(vm.runInContext(`getSwapSecret("old")`, ctx), secret);
  // Entries older than 7 days are pruned on load.
  ctx.localStorage.setItem("qswap.secrets.v1", JSON.stringify({
    stale: { secret, at: Date.now() - 8 * 24 * 3600 * 1000 },
    fresh: { secret, at: Date.now() },
  }));
  assert.equal(vm.runInContext(`getSwapSecret("stale")`, ctx), "");
  assert.equal(vm.runInContext(`getSwapSecret("fresh")`, ctx), secret);
  assert.deepEqual(
    Object.keys(JSON.parse(ctx.localStorage.getItem("qswap.secrets.v1"))),
    ["fresh"]);
});

test("maker desk hidden off the admin origin (M15)", () => {
  const { ctx } = makeContext();
  const allowed = () => vm.runInContext("makerDeskAllowed()", ctx);
  vm.runInContext("state.status = { is_maker: true }", ctx);
  assert.equal(allowed(), true); // single-origin legacy desk
  vm.runInContext(`state.status = { is_maker: true, maker_desk:
    { separate_origin: true, on_admin_origin: false } }`, ctx);
  assert.equal(allowed(), false);
  vm.runInContext(`state.status = { is_maker: true, maker_desk:
    { separate_origin: true, on_admin_origin: true } }`, ctx);
  assert.equal(allowed(), true);
});
