/* QSC key and swap secret helpers that run in the browser.
   Same rules as qsc.crypto.bip39_derivation and qsc_swap.crypto. */
const QSC_KEYS = (() => {
  const enc = new TextEncoder();
  const MASK = (1n << 64n) - 1n;
  const RC = [
    0x0000000000000001n, 0x0000000000008082n, 0x800000000000808an, 0x8000000080008000n,
    0x000000000000808bn, 0x0000000080000001n, 0x8000000080008081n, 0x8000000000008009n,
    0x000000000000008an, 0x0000000000000088n, 0x0000000080008009n, 0x000000008000000an,
    0x000000008000808bn, 0x800000000000008bn, 0x8000000000008089n, 0x8000000000008003n,
    0x8000000000008002n, 0x8000000000000080n, 0x000000000000800an, 0x800000008000000an,
    0x8000000080008081n, 0x8000000000008080n, 0x0000000080000001n, 0x8000000080008008n,
  ];
  const ROT = [1, 3, 6, 10, 15, 21, 28, 36, 45, 55, 2, 14, 27, 41, 56, 8,
    25, 43, 62, 18, 39, 61, 20, 44];
  const PI = [10, 7, 11, 17, 18, 3, 5, 16, 8, 21, 24, 4, 15, 23, 19, 13,
    12, 2, 20, 14, 22, 9, 6, 1];

  function rotl(x, n) {
    const s = BigInt(n);
    return ((x << s) | (x >> (64n - s))) & MASK;
  }
  function keccakF(s) {
    for (let round = 0; round < 24; round += 1) {
      const c = [0n, 0n, 0n, 0n, 0n];
      for (let x = 0; x < 5; x += 1) {
        c[x] = s[x] ^ s[x + 5] ^ s[x + 10] ^ s[x + 15] ^ s[x + 20];
      }
      for (let x = 0; x < 5; x += 1) {
        const d = c[(x + 4) % 5] ^ rotl(c[(x + 1) % 5], 1);
        for (let y = 0; y < 5; y += 1) s[x + 5 * y] ^= d;
      }
      let t = s[1];
      for (let i = 0; i < 24; i += 1) {
        const j = PI[i];
        const tmp = s[j];
        s[j] = rotl(t, ROT[i]);
        t = tmp;
      }
      for (let y = 0; y < 5; y += 1) {
        const row = [s[5 * y], s[5 * y + 1], s[5 * y + 2], s[5 * y + 3], s[5 * y + 4]];
        for (let x = 0; x < 5; x += 1) {
          s[5 * y + x] = row[x] ^ ((~row[(x + 1) % 5] & MASK) & row[(x + 2) % 5]);
        }
      }
      s[0] ^= RC[round];
    }
  }
  function sponge(rate, domain, input, outLen) {
    const s = new Array(25).fill(0n);
    const padLen = rate - (input.length % rate);
    const msg = new Uint8Array(input.length + padLen);
    msg.set(input);
    msg[input.length] ^= domain;
    msg[msg.length - 1] ^= 0x80;
    for (let off = 0; off < msg.length; off += rate) {
      for (let i = 0; i < rate / 8; i += 1) {
        let v = 0n;
        for (let b = 0; b < 8; b += 1) v |= BigInt(msg[off + i * 8 + b]) << BigInt(8 * b);
        s[i] ^= v;
      }
      keccakF(s);
    }
    const out = new Uint8Array(outLen);
    for (let i = 0; i < outLen; i += 1) {
      out[i] = Number((s[Math.floor(i / 8)] >> BigInt(8 * (i % 8))) & 0xffn);
    }
    return out;
  }
  const hexToBytes = (hex) => {
    const s = String(hex || "").replace(/^0x/i, "");
    const out = new Uint8Array(s.length / 2);
    for (let i = 0; i < out.length; i += 1) out[i] = parseInt(s.slice(i * 2, i * 2 + 2), 16);
    return out;
  };
  const bytesToHex = (b) => [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
  const concat = (...parts) => {
    const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
    let off = 0;
    for (const p of parts) { out.set(p, off); off += p.length; }
    return out;
  };
  const subtle = () => {
    if (typeof crypto === "undefined" || !crypto.subtle) {
      throw new Error("This browser needs HTTPS (or localhost) for key codes.");
    }
    return crypto.subtle;
  };
  const shake256 = (data, len) => sponge(136, 0x1f, data, len);
  const keccak512 = (data) => sponge(72, 0x01, data, 64);
  async function sha256(data) {
    return new Uint8Array(await subtle().digest("SHA-256", data));
  }

  const SCHEME_ID = {
    slh_dsa_256s: 2, slh_dsa_sha2_256s: 2,
    ml_dsa_44: 3, ml_dsa_65: 4, ml_dsa_87: 5,
  };

  function wordList() {
    const lib = window.QSC_BIP39;
    if (!lib) throw new Error("The BIP39 word list did not load.");
    const w = lib.words || "";
    return Array.isArray(w) ? w.map(String)
      : String(w).trim().split(/\s+/);
  }
  async function mnemonicFromEntropy(entropy) {
    const words = wordList();
    const hash = await sha256(entropy);
    const bits = [];
    for (const b of entropy) for (let i = 7; i >= 0; i -= 1) bits.push((b >> i) & 1);
    for (let i = 7; i >= 0; i -= 1) bits.push((hash[0] >> i) & 1);
    const out = [];
    for (let i = 0; i < 24; i += 1) {
      let idx = 0;
      for (let j = 0; j < 11; j += 1) idx = (idx << 1) | bits[i * 11 + j];
      out.push(words[idx]);
    }
    return out.join(" ");
  }
  async function newMnemonic() {
    const entropy = new Uint8Array(32);
    crypto.getRandomValues(entropy);
    return mnemonicFromEntropy(entropy);
  }
  async function mnemonicToSeed(mnemonic, passphrase) {
    const key = await subtle().importKey("raw", enc.encode(mnemonic), "PBKDF2", false,
      ["deriveBits"]);
    const salt = enc.encode("mnemonic" + String(passphrase || ""));
    const bits = await subtle().deriveBits(
      { name: "PBKDF2", salt, iterations: 2048, hash: "SHA-512" }, key, 512);
    return new Uint8Array(bits);
  }
  async function deriveKeys(mnemonic, scheme, index, passphrase) {
    const norm = String(mnemonic || "").trim().toLowerCase().replace(/\s+/g, " ");
    const n = Number(index || 0);
    if (!Number.isInteger(n) || n < 0 || n > 4294967295) {
      throw new Error("Key index must be between 0 and 4294967295.");
    }
    const sid = SCHEME_ID[scheme];
    if (!sid) throw new Error("Unsupported signature scheme.");
    const seed = await mnemonicToSeed(norm, passphrase || "");
    const idx = new Uint8Array(4);
    new DataView(idx.buffer).setUint32(0, n);
    const walletSeed = shake256(concat(enc.encode("QSC-BIP39-SEED-V1"), idx, seed), 48);
    const tag = scheme === "slh_dsa_sha2_256s" ? "QSC-BIP39-SLH-DSA-V1"
      : "QSC-BIP39-ML-DSA-V1";
    const body = concat(enc.encode(tag), new Uint8Array([sid]), walletSeed);
    const keySeed = scheme === "slh_dsa_sha2_256s" ? shake256(body, 96) : await sha256(body);
    if (typeof window.QSCPQ === "undefined") throw new Error("The QSC signer did not load.");
    const kp = window.QSCPQ.keygen(scheme, bytesToHex(keySeed));
    return { sk: kp.sk, pk: kp.pk, mnemonic: norm, scheme, index: n };
  }
  async function createWallet(scheme) {
    const mnemonic = await newMnemonic();
    return deriveKeys(mnemonic, scheme || "ml_dsa_44", 0, "");
  }

  function newSecret() {
    const b = new Uint8Array(32);
    crypto.getRandomValues(b);
    return bytesToHex(b);
  }
  async function secretHashes(secretHex, rule) {
    const secret = hexToBytes(secretHex);
    if (secret.length !== 32) throw new Error("A swap secret must be 32 bytes.");
    const hash_eth = bytesToHex(await sha256(secret));
    const hash_qsc = rule === "sha256" ? hash_eth : bytesToHex(keccak512(secret));
    return { hash_eth, hash_qsc };
  }
  return { newMnemonic, mnemonicToSeed, deriveKeys, createWallet,
           newSecret, secretHashes, keccak512, shake256, sha256 };
})();
