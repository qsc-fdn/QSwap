/* QSC browser wallet: keys stay in this browser, same vault format as the
   QSC web wallet. Signs the login challenge and swap transactions. */
const QSC_WALLET = (() => {
  const VAULT_KEY = "qswap.qsc.vault.v1";
  const UNLOCKED_KEY = "qswap.qsc.unlocked.v1";
  const SESSION_KEY = "qswap.qsc.session.v1";
  const TOKEN_KEY = "qswap.qsc.token.v1";
  const SK_LEN = {
    ml_dsa_44: 5120, ml_dsa_65: 8064, ml_dsa_87: 9792,
    slh_dsa_sha2_256s: 256,
  };
  const SCHEMES = ["ml_dsa_44", "ml_dsa_65", "ml_dsa_87", "slh_dsa_sha2_256s"];
  const LABEL = {
    ml_dsa_44: "ML-DSA-44 (recommended)", // translated in render via t()
    ml_dsa_65: "ML-DSA-65",
    ml_dsa_87: "ML-DSA-87",
    slh_dsa_sha2_256s: "SLH-DSA-SHA2-256s",
  };
  const wal = { sk: null, address: null, pk: null, scheme: null };

  const hexToBytes = (hex) => {
    const s = String(hex || "").replace(/^0x/i, "");
    const out = new Uint8Array(s.length / 2);
    for (let i = 0; i < out.length; i += 1) {
      out[i] = parseInt(s.slice(i * 2, i * 2 + 2), 16);
    }
    return out;
  };
  const bytesToHex = (b) => [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
  const b64encode = (b) => btoa([...b].map((x) => String.fromCharCode(x)).join(""));

  function loadVault() {
    try { return JSON.parse(localStorage.getItem(VAULT_KEY) || "null"); }
    catch (e) { return null; }
  }
  function saveVault(vault) {
    localStorage.setItem(VAULT_KEY, JSON.stringify(vault));
  }
  function removeVault() {
    localStorage.removeItem(VAULT_KEY);
  }
  function sessionStore() {
    return typeof sessionStorage !== "undefined" ? sessionStorage : null;
  }
  /* Server session token. Some wallet app browsers drop cookies, so the
     page sends this token in the X-QSwap-Session header too. The token and
     the unlocked key stay in sessionStorage: they are lost when the tab
     closes and are never written to localStorage. */
  function saveToken(token) {
    const store = sessionStore();
    if (store) {
      try {
        if (token) store.setItem(TOKEN_KEY, String(token));
        else store.removeItem(TOKEN_KEY);
      } catch (e) { /* storage is full or blocked */ }
    }
    try { localStorage.removeItem(TOKEN_KEY); } catch (e) { /* ignore */ }
  }
  function getToken() {
    const store = sessionStore();
    try { return (store && store.getItem(TOKEN_KEY)) || ""; }
    catch (e) { return ""; }
  }
  function saveSession() {
    const store = sessionStore();
    try { localStorage.removeItem(UNLOCKED_KEY); } catch (e) { /* ignore */ }
    if (!store) return;
    try {
      if (!wal.sk) { store.removeItem(SESSION_KEY); return; }
      store.setItem(SESSION_KEY, JSON.stringify({
        address: wal.address, pk: wal.pk, scheme: wal.scheme, sk: wal.sk,
      }));
    } catch (e) { /* storage is full or blocked */ }
  }
  function loadUnlocked() {
    const store = sessionStore();
    if (!store) return null;
    try { return JSON.parse(store.getItem(SESSION_KEY) || "null"); }
    catch (e) { return null; }
  }
  function restoreSession() {
    try {
      const saved = loadUnlocked();
      if (!saved || !saved.sk || !saved.address || !saved.scheme) return false;
      const vault = loadVault();
      if (vault && vault.address && vault.address !== saved.address) return false;
      const sk = String(saved.sk).replace(/^0x/i, "").toLowerCase();
      if (SK_LEN[saved.scheme] && sk.length !== SK_LEN[saved.scheme]) return false;
      wal.address = saved.address;
      wal.pk = saved.pk || null;
      wal.scheme = saved.scheme;
      wal.sk = sk;
      return true;
    } catch (e) { return false; }
  }
  function clearKey() {
    wal.sk = null;
    wal.address = null;
    wal.pk = null;
    wal.scheme = null;
    try { localStorage.removeItem(UNLOCKED_KEY); } catch (e) { /* ignore */ }
    saveToken(null);
    const store = sessionStore();
    if (store) {
      try { store.removeItem(SESSION_KEY); } catch (e) { /* ignore */ }
    }
  }
  function setWallet(vault, sk) {
    wal.address = vault.address;
    wal.pk = vault.pk;
    wal.scheme = vault.scheme;
    wal.sk = String(sk || "").replace(/^0x/i, "").toLowerCase();
    saveSession();
  }
  function isLocalHost() {
    if (typeof location === "undefined") return true;
    const h = String(location.hostname || "").toLowerCase();
    return h === "localhost" || h === "127.0.0.1" || h === "::1" ||
      h === "[::1]";
  }
  function shortAddr(text) {
    const s = String(text || "");
    return s.length > 24 ? `${s.slice(0, 10)}…${s.slice(-8)}` : s;
  }

  async function post(path, body) {
    const headers = { "Content-Type": "application/json" };
    const token = getToken();
    if (token) headers["X-QSwap-Session"] = token;
    const res = await fetch(path, {
      method: "POST",
      headers,
      body: JSON.stringify(body || {}),
    });
    let data = {};
    try { data = await res.json(); } catch (e) { /* empty */ }
    if (!res.ok) {
      const err = new Error(data.error || t("Request failed ({status})", { status: res.status }));
      err.status = res.status;
      throw err;
    }
    return data;
  }

  /* QSCW2 AES-GCM vault, same layout as the QSC web wallet. */
  async function deriveKey(passphrase, salt) {
    const material = await crypto.subtle.importKey(
      "raw", new TextEncoder().encode(passphrase), "PBKDF2", false,
      ["deriveKey"]);
    return crypto.subtle.deriveKey(
      { name: "PBKDF2", salt, iterations: 200000, hash: "SHA-256" },
      material, { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
  }
  async function encryptSecret(hexSecret, passphrase) {
    if (!window.crypto || !crypto.subtle) throw new Error(t("This page needs HTTPS for WebCrypto."));
    const magic = new TextEncoder().encode("QSCW2");
    const salt = crypto.getRandomValues(new Uint8Array(16));
    const nonce = crypto.getRandomValues(new Uint8Array(12));
    const key = await deriveKey(passphrase, salt);
    const body = await crypto.subtle.encrypt(
      { name: "AES-GCM", iv: nonce, additionalData: magic },
      key, new TextEncoder().encode(hexSecret));
    const out = new Uint8Array(magic.length + salt.length + nonce.length + body.byteLength);
    out.set(magic, 0);
    out.set(salt, magic.length);
    out.set(nonce, magic.length + salt.length);
    out.set(new Uint8Array(body), magic.length + salt.length + nonce.length);
    return b64encode(out);
  }
  function decryptSecret(payload, passphrase) {
    if (window.QSCWalletCrypto && typeof window.QSCWalletCrypto.decrypt === "function") {
      return window.QSCWalletCrypto.decrypt(payload, passphrase);
    }
    throw new Error(t("Unlock helper did not load. Reload the page."));
  }

  async function signBytes(bytes) {
    if (!wal.sk) throw new Error(t("Unlock your QSC wallet first."));
    if (wal.scheme === "slh_dsa_sha2_256s") {
      if (!window.sphincs) throw new Error(t("The SLH-DSA signer did not load."));
      let full = await window.sphincs.signDetached(bytes, hexToBytes(wal.sk));
      if (full.length === 29794) full = full.subarray(2);
      return bytesToHex(full);
    }
    if (!window.QSCPQ) throw new Error(t("The QSC signer did not load."));
    return window.QSCPQ.sign(wal.scheme, bytesToHex(bytes), wal.sk);
  }
  async function signHash(hashHex) {
    return signBytes(hexToBytes(hashHex));
  }

  /* H8: never blind-sign a server-supplied login message. The
     challenge must be exactly the QSwap login form, bound to this
     page's domain and origin, naming this wallet, with a fresh
     nonce and an expiry a few minutes out. Anything else (another
     site's challenge relayed here, an expired or far-future one, a
     message for a different address, extra lines) is refused
     before the key is used. */
  function verifyLoginMessage(message, opts = {}) {
    const fail = (why) => {
      throw new Error(t("Refusing to sign the login request: {why}",
        { why }));
    };
    const loc = opts.location
      || (typeof location !== "undefined" ? location : null);
    const address = opts.address || wal.address;
    const now = opts.now != null ? Number(opts.now)
      : Math.floor(Date.now() / 1000);
    if (!loc || !loc.host || !loc.origin) fail("unknown page origin");
    if (typeof message !== "string") fail("missing message");
    const lines = message.split("\n");
    const want = ["Domain", "Origin", "Network", "Address", "Nonce",
      "Issued", "Expires"];
    if (lines.length !== want.length + 1 || lines[0] !== "QSwap login") {
      fail("unexpected message form");
    }
    const fields = {};
    for (let i = 0; i < want.length; i += 1) {
      const prefix = `${want[i]}: `;
      if (!lines[i + 1].startsWith(prefix)) fail("unexpected message form");
      fields[want[i]] = lines[i + 1].slice(prefix.length);
      if (!fields[want[i]] || fields[want[i]].trim() !== fields[want[i]]) {
        fail("unexpected message form");
      }
    }
    if (fields.Domain.toLowerCase() !== String(loc.host).toLowerCase()) {
      fail("domain does not match this site");
    }
    if (fields.Origin !== loc.origin) {
      fail("origin does not match this site");
    }
    if (!/^[a-z0-9][a-z0-9_-]*$/i.test(fields.Network)) {
      fail("unexpected network");
    }
    if (!address || fields.Address !== address) {
      fail("address does not match this wallet");
    }
    if (!/^[0-9a-f]{32}$/.test(fields.Nonce)) fail("bad nonce");
    const issued = Number(fields.Issued);
    const expires = Number(fields.Expires);
    if (!Number.isInteger(issued) || !Number.isInteger(expires)
        || String(issued) !== fields.Issued
        || String(expires) !== fields.Expires) {
      fail("bad expiry");
    }
    // Five-minute challenge, small clock-skew allowance both ways.
    if (expires <= issued || expires - issued > 300
        || now > expires + 30 || issued > now + 60) {
      fail("login request is expired or not yet valid");
    }
    return fields;
  }

  async function signIn(onDone) {
    const challenge = await post("/api/login/challenge", {
      address: wal.address, pk: wal.pk,
    });
    verifyLoginMessage(challenge && challenge.message);
    const message = new TextEncoder().encode(challenge.message);
    const signature = await signBytes(message);
    const out = await post("/api/login", {
      address: wal.address, pk: wal.pk, scheme: wal.scheme, signature,
    });
    if (out && out.token) saveToken(out.token);
    if (onDone) onDone(out);
    return out;
  }
  /* Remove old copies left in localStorage by earlier versions. */
  try {
    localStorage.removeItem(UNLOCKED_KEY);
    localStorage.removeItem(TOKEN_KEY);
  } catch (e) { /* storage is blocked */ }
  return { wal, loadVault, saveVault, removeVault, clearKey, setWallet,
           restoreSession, saveSession, getToken,
           isLocalHost, shortAddr, post, encryptSecret, decryptSecret,
           signHash, signIn, verifyLoginMessage, SK_LEN, SCHEMES, LABEL };
})();

/* Login gate UI: create, recover, import or unlock a QSC wallet and sign in. */
/* Restore form: 24 word boxes with 3 BIP39 word suggestions and an
automatic checksum check, like the QSC wallet web app. */
function qscRecoverSetup(root, esc) {
  const rec = { words: new Array(24).fill(""), active: 0, ready: false, token: 0 };
  const lib = () => window.QSC_BIP39 || null;
  const input = (i) => root.querySelector(`#qscRecoverWord${i}`);
  const status = root.querySelector("#qscRecoverCount");
  const submit = root.querySelector("#qscRecoverSubmit");
  const suggest = root.querySelector("#qscRecoverSuggest");
  function setStatus(text, state) {
    if (!status) return;
    status.textContent = text;
    if (status.dataset) status.dataset.state = state || "";
  }
  function renderSuggest() {
    if (!suggest) return;
    const L = lib();
    const pos = rec.active;
    const word = pos >= 0 && pos < 24 ? rec.words[pos] : "";
    const list = L && word ? L.candidates(word) : [];
    suggest.innerHTML = list.map((w) => `<button type="button" class="chip" data-word="${esc(w)}">${esc(w)}</button>`).join("");
    suggest.hidden = !list.length;
  }
  function update() {
    const L = lib();
    let filled = 0;
    let firstInvalid = -1;
    for (let i = 0; i < 24; i += 1) {
      const word = rec.words[i] || "";
      if (word) filled += 1;
      if (firstInvalid < 0 && word && (!L || !L.isWord(word))) firstInvalid = i;
    }
    for (let i = 0; i < 24; i += 1) {
      const word = rec.words[i] || "";
      const el = input(i);
      const box = el && el.parentElement;
      if (!box || !box.classList) continue;
      box.classList.toggle("active", rec.active === i);
      box.classList.toggle("valid", !!L && !!word && L.isWord(word));
      box.classList.toggle("invalid", !!word && (!L || !L.isWord(word)));
    }
    renderSuggest();
    const allValid = filled === 24 && firstInvalid < 0;
    const token = (rec.token += 1);
    rec.ready = false;
    if (submit && !allValid) submit.disabled = true;
    if (!L) {
      setStatus(t("Recovery word list did not load. Reload the page."), "error");
    } else if (firstInvalid >= 0) {
      setStatus(t("Word {n} is not in the BIP39 word list.", { n: firstInvalid + 1 }), "error");
    } else if (filled < 24) {
      setStatus(t("{count} of 24 words", { count: filled }), "muted");
    } else {
      if (submit) submit.disabled = true;
      setStatus(t("Checking…"), "muted");
      Promise.resolve(L.checksumOk(rec.words)).then((ok) => {
        if (token !== rec.token) return;
        rec.ready = !!ok;
        setStatus(ok ? t("Phrase is valid.") : t("The recovery phrase checksum is not valid."),
          ok ? "success" : "error");
        if (submit) submit.disabled = !ok;
      });
    }
  }
  function focusBox(i) {
    if (i < 0 || i > 23) return;
    rec.active = i;
    const el = input(i);
    if (el && typeof el.focus === "function") el.focus();
    update();
  }
  function advance(from) {
    let next = -1;
    for (let i = from + 1; i < 24; i += 1) {
      if (!rec.words[i]) { next = i; break; }
    }
    if (next < 0 && from + 1 < 24) next = from + 1;
    if (next >= 0) focusBox(next);
  }
  function setWord(i, word) {
    rec.words[i] = word;
    const el = input(i);
    if (el && el.value !== word) el.value = word;
  }
  function onInput(pos, raw) {
    const text = String(raw || "");
    if (/\s/.test(text)) {
      const parts = text.toLowerCase().split(/\s+/).filter(Boolean);
      if (parts.length > 1) {
        let slot = pos;
        for (let i = 0; i < parts.length && slot < 24; i += 1, slot += 1) {
          setWord(slot, parts[i].replace(/[^a-z]/g, ""));
        }
        rec.active = Math.min(slot, 23);
        advance(rec.active - 1);
        update();
        return;
      }
    }
    const L = lib();
    const word = text.toLowerCase().replace(/[^a-z]/g, "").slice(0, 16);
    setWord(pos, word);
    rec.active = pos;
    const matches = L && word ? L.candidates(word) : [];
    if (word && matches.length === 1) {
      setWord(pos, matches[0]);
      advance(pos);
    }
    update();
  }
  function commit(pos) {
    const L = lib();
    const word = rec.words[pos];
    if (!L || !word) return;
    if (L.isWord(word)) {
      advance(pos);
    } else {
      const matches = L.candidates(word);
      if (matches.length === 1) {
        setWord(pos, matches[0]);
        advance(pos);
      }
    }
    update();
  }
  if (suggest) {
    suggest.onclick = (ev) => {
      const target = ev && ev.target;
      const w = target && target.dataset ? target.dataset.word : "";
      if (!w || rec.active < 0 || rec.active >= 24) return;
      setWord(rec.active, w);
      advance(rec.active);
      update();
    };
  }
  for (let i = 0; i < 24; i += 1) {
    const el = input(i);
    if (!el) continue;
    el.oninput = () => onInput(i, el.value);
    el.onfocus = () => { rec.active = i; update(); };
    el.onkeydown = (ev) => {
      const key = ev && ev.key;
      if (key === "Enter") {
        if (ev.preventDefault) ev.preventDefault();
        commit(i);
      } else if (key === "Backspace" && !el.value && i > 0) {
        focusBox(i - 1);
      }
    };
  }
  update();
  return rec;
}

function renderQscLogin(root, onSignedIn) {
  const Q = QSC_WALLET;
  root._onSignedIn = onSignedIn;
  const vault = Q.loadVault();
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const hint = (msg, ok) => {
    const el = root.querySelector("#qscLoginHint");
    if (!el) return;
    el.textContent = msg || "";
    el.hidden = !msg;
    el.className = "hint" + (ok ? " " : " warn");
  };
  let pendingCreate = null;
  let verifyPositions = [];
  const finish = async () => {
    await Q.signIn(async () => {
      root.hidden = true;
      root.innerHTML = "";
      if (onSignedIn) await onSignedIn();
    });
  };
  const saveWallet = async (made, pass, index) => {
    const enc = await Q.encryptSecret(made.hexseed, pass);
    const v = { version: 1, address: made.address, pk: made.pk,
      scheme: made.scheme, enc, index: Number(index || 0),
      created: new Date().toISOString() };
    Q.saveVault(v);
    Q.setWallet(v, made.hexseed);
    await finish();
  };
  const unlockSaved = async (pass) => {
    if (!vault) throw new Error(t("No saved wallet in this browser."));
    let sk = null;
    try { sk = Q.decryptSecret(vault.enc, pass); }
    catch (e) { throw new Error(t("Wrong passphrase or damaged key.")); }
    if (Q.SK_LEN[vault.scheme] && String(sk).length !== Q.SK_LEN[vault.scheme]) {
      throw new Error(t("Wrong passphrase or damaged key."));
    }
    Q.setWallet(vault, sk);
    await finish();
  };
  const screen = (mode) => {
    if (mode === "unlock" && vault) {
      root.innerHTML = `
        <div class="wallet-modal-addr">
          <span class="field-label">${esc(t("Saved QSC wallet"))}</span>
          <code title="${esc(vault.address)}">${esc(Q.shortAddr(vault.address))}</code>
          <span class="muted">${esc(t(Q.LABEL[vault.scheme] || vault.scheme))}</span>
        </div>
        <form class="wallet-form" id="qscUnlockForm">
          <input class="login-input" id="qscPass" type="password" placeholder="${esc(t("Passphrase"))}" autocomplete="current-password" required>
          <button class="btn primary big" type="submit">${esc(t("Unlock and sign in"))}</button>
        </form>
        <button class="link" id="qscOther" type="button">${esc(t("Use another wallet"))}</button>
        <div class="hint warn" id="qscLoginHint" hidden></div>`;
      root.querySelector("#qscUnlockForm").onsubmit = async (e) => {
        e.preventDefault(); hint("");
        try { await unlockSaved(root.querySelector("#qscPass").value); }
        catch (err) { hint(err.message || t("Wrong passphrase.")); }
      };
      root.querySelector("#qscOther").onclick = () => screen("welcome");
      return;
    }
    if (mode === "create") {
      root.innerHTML = `
        <form class="wallet-form" id="qscCreateForm">
          <label class="field-label">${esc(t("Signature scheme"))}
            <select class="login-input" id="qscScheme">${Q.SCHEMES.map((s) => `<option value="${s}">${esc(t(Q.LABEL[s]))}</option>`).join("")}</select>
          </label>
          <input class="login-input" id="qscNewPass" type="password" placeholder="${esc(t("New passphrase (at least 8 characters)"))}" autocomplete="new-password" minlength="8" required>
          <input class="login-input" id="qscNewPass2" type="password" placeholder="${esc(t("Repeat passphrase"))}" autocomplete="new-password" minlength="8" required>
          <button class="btn primary big" type="submit">${esc(t("Create wallet and sign in"))}</button>
        </form>
        <button class="link" id="qscBack" type="button">${esc(t("Back"))}</button>
        <div class="hint warn" id="qscLoginHint" hidden></div>`;
      root.querySelector("#qscBack").onclick = () => screen(vault ? "unlock" : "welcome");
      root.querySelector("#qscCreateForm").onsubmit = async (e) => {
        e.preventDefault(); hint("");
        const p1 = root.querySelector("#qscNewPass").value;
        const p2 = root.querySelector("#qscNewPass2").value;
        if (p1.length < 8) return hint(t("Use a passphrase of at least 8 characters."));
        if (p1 !== p2) return hint(t("The passphrases do not match."));
        if (vault && !window.confirm(t("This browser already holds a wallet. Replace it?"))) return;
        try {
          if (typeof QSC_KEYS === "undefined") {
            throw new Error(t("The key helper did not load. Reload the page."));
          }
          // The seed and key are made in this browser, not on the server.
          const scheme = root.querySelector("#qscScheme").value || "ml_dsa_44";
          const made = await QSC_KEYS.createWallet(scheme);
          made.hexseed = made.sk;
          const derived = await Q.post("/api/wallet/address", { pk: made.pk });
          if (!derived.address || !String(derived.address).startsWith("Q")) {
            throw new Error(t("Could not derive the QSC address."));
          }
          made.address = derived.address;
          pendingCreate = { made, pass: p1 };
          screen("phrase");
        } catch (err) { hint(err.message || t("Could not create the wallet.")); }
      };
      return;
    }
    if (mode === "phrase") {
      if (!pendingCreate) { screen("welcome"); return; }
      const words = String(pendingCreate.made.mnemonic || "").trim().split(/\s+/);
      root.innerHTML = `
        <div class="field-label">${esc(t("Your 24-word recovery phrase"))}</div>
        <div class="hint warn">${esc(t("Write these words on paper and keep them offline. Anyone with these words can take your coins."))}</div>
        <div class="phrase-grid">${words.map((w, i) => `<span class="phrase-word"><b>${i + 1}</b> ${esc(w)}</span>`).join("")}</div>
        <button class="btn primary big" id="qscPhraseDone" type="button">${esc(t("I wrote the words down"))}</button>
        <button class="link" id="qscBack" type="button">${esc(t("Back"))}</button>
        <div class="hint warn" id="qscLoginHint" hidden></div>`;
      root.querySelector("#qscPhraseDone").onclick = () => {
        const pool = Array.from({ length: 24 }, (_, i) => i);
        for (let j = pool.length - 1; j > 0; j -= 1) {
          const r = Math.floor(Math.random() * (j + 1));
          const tmp = pool[j]; pool[j] = pool[r]; pool[r] = tmp;
        }
        verifyPositions = pool.slice(0, 3).sort((a, b) => a - b);
        screen("verify");
      };
      root.querySelector("#qscBack").onclick = () => { pendingCreate = null; screen("create"); };
      return;
    }
    if (mode === "verify") {
      if (!pendingCreate) { screen("welcome"); return; }
      const words = String(pendingCreate.made.mnemonic || "").trim().split(/\s+/);
      root.innerHTML = `
        <form class="wallet-form" id="qscVerifyForm">
          <div class="field-label">${esc(t("Check your recovery phrase"))}</div>
          <div class="hint">${esc(t("Enter the words at these positions from your recovery phrase."))}</div>
          ${verifyPositions.map((pos, slot) => `
            <label class="field-label" id="qscVerifyLabel${slot}" data-pos="${pos}">${esc(t("Word {n}", { n: pos + 1 }))}</label>
            <input class="login-input" id="qscVerify${slot}" type="text" autocomplete="off" spellcheck="false" required>`).join("")}
          <button class="btn primary big" type="submit">${esc(t("Confirm and sign in"))}</button>
        </form>
        <button class="link" id="qscBack" type="button">${esc(t("Back to the words"))}</button>
        <div class="hint warn" id="qscLoginHint" hidden></div>`;
      root.querySelector("#qscBack").onclick = () => screen("phrase");
      root.querySelector("#qscVerifyForm").onsubmit = async (e) => {
        e.preventDefault(); hint("");
        const ok = verifyPositions.every((pos, slot) =>
          String(root.querySelector(`#qscVerify${slot}`).value || "").trim().toLowerCase()
            === words[pos]);
        if (!ok) return hint(t("The words do not match. Check your paper and try again."));
        try {
          await saveWallet(pendingCreate.made, pendingCreate.pass, pendingCreate.made.index || 0);
          pendingCreate = null;
        } catch (err) { hint(err.message || t("Could not create the wallet.")); }
      };
      return;
    }
    if (mode === "recover") {
      root.innerHTML = `
        <form class="wallet-form" id="qscRecoverForm">
          <div class="field-label">${esc(t("Recovery phrase"))}</div>
          <div class="hint">${esc(t("Type each word or pick one of the three suggestions."))}</div>
          <div class="word-inputs" id="qscRecoverGrid">${Array.from({ length: 24 }, (_, i) => `<label class="word-box" data-pos="${i}"><span class="num">${i + 1}</span><input id="qscRecoverWord${i}" type="text" autocomplete="off" spellcheck="false" autocapitalize="off" autocorrect="off" aria-label="${esc(t("Word {n}", { n: i + 1 }))}"></label>`).join("")}</div>
          <div class="suggest" id="qscRecoverSuggest" hidden></div>
          <span class="hint" id="qscRecoverCount" data-state=""></span>
          <label class="field-label">${esc(t("Signature scheme"))}
            <select class="login-input" id="qscRecoverScheme">${Q.SCHEMES.map((s) => `<option value="${s}">${esc(t(Q.LABEL[s]))}</option>`).join("")}</select>
          </label>
          <label class="field-label">${esc(t("Key index"))}
            <input class="login-input" id="qscRecoverIndex" type="number" min="0" max="4294967295" step="1" value="0" inputmode="numeric">
          </label>
          <input class="login-input" id="qscRecoverPhrase" type="password" placeholder="${esc(t("BIP39 passphrase (optional)"))}" autocomplete="off">
          <input class="login-input" id="qscRecoverPass" type="password" placeholder="${esc(t("New passphrase for this device (at least 8 characters)"))}" autocomplete="new-password" minlength="8" required>
          <input class="login-input" id="qscRecoverPass2" type="password" placeholder="${esc(t("Repeat passphrase"))}" autocomplete="new-password" minlength="8" required>
          <button class="btn primary big" id="qscRecoverSubmit" type="submit" disabled>${esc(t("Restore wallet and sign in"))}</button>
        </form>
        <button class="link" id="qscBack" type="button">${esc(t("Back"))}</button>
        <div class="hint warn" id="qscLoginHint" hidden></div>`;
      const rec = qscRecoverSetup(root, esc);
      root.querySelector("#qscBack").onclick = () => screen(vault ? "unlock" : "welcome");
      root.querySelector("#qscRecoverForm").onsubmit = async (e) => {
        e.preventDefault(); hint("");
        const p1 = root.querySelector("#qscRecoverPass").value;
        const p2 = root.querySelector("#qscRecoverPass2").value;
        if (p1.length < 8) return hint(t("Use a passphrase of at least 8 characters."));
        if (p1 !== p2) return hint(t("The passphrases do not match."));
        const indexText = String(root.querySelector("#qscRecoverIndex").value || "").trim() || "0";
        if (!/^\d+$/.test(indexText) || Number(indexText) > 4294967295) {
          return hint(t("Key index must be between 0 and 4294967295."));
        }
        try {
          const lib = window.QSC_BIP39;
          if (!lib) throw new Error(t("Recovery word list did not load. Reload the page."));
          const bad = rec.words.findIndex((w) => w && !lib.isWord(w));
          if (bad >= 0) throw new Error(t("Word {n} is not in the BIP39 word list.", { n: bad + 1 }));
          if (rec.words.some((w) => !w)) throw new Error(t("A recovery phrase must have 24 words."));
          if (!rec.ready) throw new Error(t("The recovery phrase checksum is not valid."));
          const phrase = rec.words.join(" ");
          if (vault && !window.confirm(t("This browser already holds a wallet. Replace it?"))) return;
          if (typeof QSC_KEYS === "undefined") {
            throw new Error(t("The key helper did not load. Reload the page."));
          }
          // The words stay in this browser; only the public key goes out.
          const made = await QSC_KEYS.deriveKeys(
            phrase,
            root.querySelector("#qscRecoverScheme").value || "ml_dsa_44",
            Number(indexText),
            root.querySelector("#qscRecoverPhrase").value || "");
          made.hexseed = made.sk;
          const derived = await Q.post("/api/wallet/address", { pk: made.pk });
          if (!derived.address || !String(derived.address).startsWith("Q")) {
            throw new Error(t("Could not derive the QSC address."));
          }
          made.address = derived.address;
          await saveWallet(made, p1, made.index != null ? made.index : Number(indexText));
        } catch (err) { hint(err.message || t("Could not recover the wallet.")); }
      };
      return;
    }
    if (mode === "import") {
      root.innerHTML = `
        <form class="wallet-form" id="qscImportForm">
          <div class="field-label">${esc(t("Wallet file (wallet.json)"))}</div>
          <input class="login-input file-input" id="qscFile" type="file" accept=".json,application/json">
          <input class="login-input" id="qscFilePass" type="password" placeholder="${esc(t("Passphrase of the file (if encrypted)"))}" autocomplete="off">
          <div class="hint" id="qscFileNote" hidden></div>
          <div class="field-label">${esc(t("Or paste the secret key (hex)"))}</div>
          <input class="login-input" id="qscSecret" type="password" placeholder="${esc(t("Secret key"))}" autocomplete="off" spellcheck="false">
          <input class="login-input" id="qscImportPass" type="password" placeholder="${esc(t("New passphrase for this device (at least 8 characters)"))}" autocomplete="new-password" minlength="8" required>
          <button class="btn primary big" type="submit">${esc(t("Import and sign in"))}</button>
        </form>
        <button class="link" id="qscBack" type="button">${esc(t("Back"))}</button>
        <div class="hint warn" id="qscLoginHint" hidden></div>`;
      root.querySelector("#qscBack").onclick = () => screen(vault ? "unlock" : "welcome");
      const fileEl = root.querySelector("#qscFile");
      const passEl = root.querySelector("#qscFilePass");
      const note = root.querySelector("#qscFileNote");
      const setNote = (msg) => {
        if (!note) return;
        note.textContent = msg || "";
        note.hidden = !msg;
      };
      fileEl.onchange = async () => {
        passEl.required = false;
        setNote("");
        const f = fileEl.files && fileEl.files[0];
        if (!f) return;
        let item = null;
        try {
          const data = JSON.parse(await f.text());
          const items = Array.isArray(data) ? data : (data.addresses || [data]);
          item = items[0] || null;
        } catch (e) { return; }
        const secret = qscSecretOf(item).replace(/\s+/g, "");
        if (secret && !/^[0-9a-fA-F]+$/.test(secret)) {
          passEl.required = true;
          setNote(t("This file is encrypted. Enter its passphrase."));
        }
      };
      root.querySelector("#qscImportForm").onsubmit = (e) => {
        e.preventDefault(); hint("");
        importWallet(root, vault).catch((err) => hint(err.message || t("Import failed.")));
      };
      return;
    }
    root.innerHTML = `
      <div class="wallet-form">
        ${vault ? `<button class="btn primary big" id="qscGoUnlock" type="button">${esc(t("Open saved wallet"))}</button>` : ""}
        <button class="btn ${vault ? "ghost" : "primary"} big" id="qscGoCreate" type="button">${esc(t("Create a new QSC wallet"))}</button>
        <button class="btn ghost big" id="qscGoRecover" type="button">${esc(t("Restore from 24 words"))}</button>
        <button class="btn ghost big" id="qscGoImport" type="button">${esc(t("Import a QSC wallet"))}</button>
      </div>
      <div class="hint warn" id="qscLoginHint" hidden></div>`;
    if (root.querySelector("#qscGoUnlock")) root.querySelector("#qscGoUnlock").onclick = () => screen("unlock");
    if (root.querySelector("#qscGoCreate")) root.querySelector("#qscGoCreate").onclick = () => screen("create");
    root.querySelector("#qscGoRecover").onclick = () => screen("recover");
    root.querySelector("#qscGoImport").onclick = () => screen("import");
  };
  screen(vault ? "unlock" : "welcome");
}

/* Find the secret text of a wallet file entry: plain hex or encrypted. */
function qscSecretOf(item) {
  const secretKeys = ["hexseed", "sk", "secret", "secret_key", "secretKey",
    "private_key", "privateKey", "seed"];
  for (const key of secretKeys) {
    const value = item && item[key];
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return "";
}

async function importWallet(root, vault) {
  const Q = QSC_WALLET;
  const hint = (msg) => {
    const el = root.querySelector("#qscLoginHint");
    if (el) { el.textContent = msg; el.hidden = !msg; }
  };
  const file = root.querySelector("#qscFile").files[0];
  const rawKey = root.querySelector("#qscSecret").value.trim().replace(/^0x/i, "").replace(/\s+/g, "");
  const newPass = root.querySelector("#qscImportPass").value;
  if (newPass.length < 8) return hint(t("Use a passphrase of at least 8 characters."));
  let item = null;
  if (file) {
    const data = JSON.parse(await file.text());
    const items = Array.isArray(data) ? data : (data.addresses || [data]);
    if (!items.length) throw new Error(t("No address in this file."));
    item = items[0];
  } else if (rawKey) {
    const bytes = rawKey.length / 2;
    let scheme = null;
    if (bytes === 2560) scheme = "ml_dsa_44";
    else if (bytes === 4032) scheme = "ml_dsa_65";
    else if (bytes === 4896) scheme = "ml_dsa_87";
    else if (bytes === 128) scheme = "slh_dsa_sha2_256s";
    if (!scheme) throw new Error(tr(`Unrecognised secret key length (${bytes} bytes).`));
    const pk = scheme === "slh_dsa_sha2_256s" ? rawKey.slice(0, 128)
      : window.QSCPQ.publicKey(scheme, rawKey);
    item = { pk, hexseed: rawKey, scheme };
  } else {
    throw new Error(t("Choose a wallet file or paste a secret key."));
  }
  let secret = qscSecretOf(item);
  if (!secret) throw new Error(t("This entry has no secret key."));
  secret = secret.replace(/\s+/g, "");
  if (!/^[0-9a-fA-F]+$/.test(secret)) {
    const passEl = root.querySelector("#qscFilePass");
    const pass = passEl.value;
    if (!pass) {
      if (passEl.focus) passEl.focus();
      throw new Error(t("This file is encrypted. Enter its passphrase."));
    }
    try { secret = String(Q.decryptSecret(secret, pass)).replace(/\s+/g, ""); }
    catch (e) { throw new Error(t("Wrong passphrase or damaged key.")); }
    if (!/^[0-9a-fA-F]+$/.test(secret)) {
      throw new Error(t("Wrong passphrase or damaged key."));
    }
  }
  secret = String(secret).replace(/^0x/i, "").toLowerCase();
  const byLen = { 64: "slh_dsa_sha2_256s", 1312: "ml_dsa_44", 1952: "ml_dsa_65", 2592: "ml_dsa_87" };
  const bySk = { 256: "slh_dsa_sha2_256s", 5120: "ml_dsa_44", 8064: "ml_dsa_65", 9792: "ml_dsa_87" };
  let pkHex = String(item.pk || "").replace(/^0x/i, "").toLowerCase();
  const scheme = bySk[secret.length] || byLen[pkHex.length / 2]
    || item.scheme || item.hashFunction || "";
  if (!Q.SK_LEN[scheme]) throw new Error(t("Cannot read the signature scheme of this wallet."));
  if (secret.length !== Q.SK_LEN[scheme]) throw new Error(t("Wrong passphrase or damaged key."));
  if (!pkHex) {
    if (scheme === "slh_dsa_sha2_256s") pkHex = secret.slice(0, 128);
    else {
      if (!window.QSCPQ) throw new Error(t("The QSC signer did not load."));
      pkHex = window.QSCPQ.publicKey(scheme, secret).toLowerCase();
    }
  }
  const derived = await Q.post("/api/wallet/address", { pk: pkHex });
  if (!derived.address || !derived.address.startsWith("Q")) throw new Error(t("Could not derive the QSC address."));
  if (vault && !window.confirm(t("This browser already holds a wallet. Replace it?"))) return;
  const enc = await Q.encryptSecret(secret, newPass);
  const v = { version: 1, address: derived.address, pk: pkHex,
    scheme: derived.scheme || scheme, enc, created: new Date().toISOString() };
  Q.saveVault(v);
  Q.setWallet(v, secret);
  const out = await Q.signIn(() => {});
  root.hidden = true;
  root.innerHTML = "";
  if (root._onSignedIn) await root._onSignedIn(out);
}
