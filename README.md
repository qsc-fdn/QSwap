# QSC ↔ USDC / USDT atomic swap (MVP)

Implements the first phases of [PLAN.md](PLAN.md): one secret, two hashes.

- Ethereum lock: `SHA-256(secret)` in QuantaSwap's `HTLCv3` contract.
- QSC lock: `Keccak-512(secret)` in QSC's native timelock (after the hash
  fork), `SHA-256(secret)` before it. Node consensus is unchanged, so
  post-fork the two hashlocks never match and the maker cannot verify a
  browser taker's hash link: browser-secret swaps are refused on mainnet
  unless the operator explicitly sets `QSC_SWAP_ALLOW_TRUSTED_HASH_LINK=1`
  (trusted, capped takers only).
- No QSC consensus change. The CLI uses a simple quote and out-of-band JSON
  order exchange with one first-party maker.

## Status

- Python package `qsc_swap`: config, crypto, QSC timelock adapter, ETH HTLCv3
  adapter, swap state machine (taker + maker, both directions, refunds), local
  state store, CLI, simple HTTP quote server, and a local web app.
- Tests: roughly 220 offline tests pass with in-memory chain fakes
  (plus 26 devnet integration tests, skipped without local chains),
  including post-fork heights, browser-signed Ethereum flows, QSC
  wallet login, USDC/USDT swaps, and the Garden Finance mainnet HTLC
  adapter. CI is ready to paste in `docs/CI.md` (the workflow file
  itself must be added via the GitHub web editor).
- Live devnet run done (real QSC devnet node + anvil fork of Sepolia with the
  deployed `HTLCv3` code): both directions complete, both refund paths, and one
  swap driven from the browser UI. The devnet was past the Keccak-512 fork
  (height ~4300 > 3200), so the 64-byte post-fork lock ids were exercised.
- Login uses the QSC web wallet flow: create, import or unlock a QSC wallet
  in the browser. The wallet signs a login challenge, and each user is a
  different taker with their own QSC address. QSC lock, claim and refund are
  signed in the browser with the same key. The ETH browser wallet (MetaMask
  or an in-page wallet with ethers.js) is required for wallet logins.
  Server deploy templates are in `deploy/`.

## Web app

```sh
# local app with keys in ./state (old keys stay there); opens http://127.0.0.1:8090
qsc-swap-web --network sepolia

# local devnet demo (QSC devnet + anvil fork of Sepolia)
qsc-swap-web --network devnet --state-dir /tmp/qsc-web \
  --devnet-dir /path/to/qsc-devnet --port 8090
```

- Pages: **Swap** (direction, Ethereum asset USDC / USDT, amount,
  live quote, step timeline with tx hashes, Claim and Refund buttons),
  **Maker desk** (quote rates per asset, auto-accept toggle, incoming orders,
  maker positions, wallets, devnet faucet button), **History**. The
  **Maker desk** tab shows only after login with the maker QSC address
  (`state/keys/maker_qsc.json`). Other users see Swap and their own History.
  The server rejects maker calls (`/api/settings`, `accept`, `settle`) from
  other users with `403 maker only`. For production, pin the desk to a
  separate admin origin (`QSC_SWAP_ADMIN_ORIGIN`, see
  `docs/MAKER_DESK.md`) so the maker key is only ever unlocked there;
  without one, startup and maker login warn that the desk shares the
  public taker origin.
- Ethereum side assets: ERC-20 stablecoins from `config/networks.json`
  (`eth_tokens`). Native ETH is not offered for swaps. On Sepolia, USDC is the Circle test
  token (`0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238`) and USDT is QuantaSwap's
  test token tUSDT (`0x027847Dc41C7a3198a28B9c7B27B5a0BC5bD23A0`, `faucet()`
  gives 10,000 per call). Mainnet uses the real USDC and USDT addresses.
  Token locks call `lockToken`; the browser wallet first sends an `approve`
  transaction for exactly the lock amount, so no standing allowance remains.
  If the old allowance is nonzero and too small, it is reset to zero first
  (USDT rule). The maker's wallet must hold the token to lock it, and both
  wallets still need a little ETH for gas. Prices are fixed per 1 QSC: a user
  buys QSC at the buy price (0.105 USDC/USDT) and sells QSC at the sell price
  (0.095 USDC/USDT). The Maker desk edits `usdc_buy_price`, `usdc_sell_price`,
  `usdt_buy_price` and `usdt_sell_price`. The buy price must be larger than
  the sell price; the difference is the fee. The minimum swap is 1000 QSC,
  and the Maker desk cannot set a lower value. QSC → USDC or QSC → USDT is
  disabled for an asset while the maker wallet holds less than 1000 of that
  token. In direction A (ETH → QSC) the maker sends the user only the QSC
  needed for the claim fee. If the user already holds enough QSC, there is no
  top-up transaction. Before a swap starts, the server checks that the maker
  can pay every fee: ETH gas for the claim or the lock (including approvals)
  plus a possible refund, and QSC fees for the lock, top-up and claim. It
  also checks the taker ETH gas (lock and possible refund) and, for QSC →
  token, the taker QSC fees. A swap is refused when either side cannot pay
  its fees. The server repeats the maker check at accept time, and the auto
  worker skips an order when the maker cannot pay. This stops a party from
  locking funds and then losing them because it cannot pay the gas to claim
  or refund the other side.
- Security limits: the unlocked QSC key and the session token stay in the
  browser tab (`sessionStorage`), not in `localStorage`. Login has per-IP
  limits, a table size cap, a 12 h idle and 24 h absolute
  session limit, and a strict CSP/security headers on every response. A browser tx reply
  waits at most 60 s, and only two such waits run at once; other requests
  get `429 try again`. A slow chain call in one swap does not block the
  other swaps or the API. `/api/status` shows the maker wallets only to the
  maker. A browser claim or refund tx hash is checked against the swap
  before it is saved. Unexpected server errors are logged, not shown to the
  user. Browser wallets are made in the browser: the 24 words and the QSC
  key never leave the page, and the server gets only the public key. A
  logged-in browser taker also makes the swap secret in the browser and
  sends only its two hashes with the order; the secret goes to the server
  only with the claim, after the maker has locked. The local server taker
  wallet (login off) and the CLI still make the secret on the server. See
  `docs/AUDIT_REPORT.md` (2026-12-24 review).
- Custody model: the backend holds the maker wallet (hot inventory)
  and a legacy server taker wallet in `<state>/keys` (mode 0600) and
  drives the same `SwapEngine` as the CLI. For local runs `<state>`
  is the project folder `state/` (gitignored), unless `--state-dir`
  or `QSC_SWAP_STATE_DIR` is set. The maker keys are
  `state/keys/maker_qsc.json` and `state/keys/maker_eth.key`.
  A logged-in browser taker is **not** custodial for keys or the
  secret: the QSC/ETH keys stay in the browser, the swap secret is
  generated in the browser (WebCrypto), kept in `localStorage` with a
  7-day expiry for claim/refund recovery, and only its two hashes are
  sent at order time; the secret reaches the server with the claim,
  after the maker has locked, and is then persisted server-side for
  settlement. Because post-fork the maker cannot verify the two
  hashes share one secret, those browser-secret swaps are refused on
  mainnet unless `QSC_SWAP_ALLOW_TRUSTED_HASH_LINK=1` (trusted,
  capped takers only; see the guard note at the top). The legacy
  server taker wallet (login-off local mode) and the CLI still
  generate the secret server-side, which is custodial for that
  flow. The maker is shared by all logged-in users; each QSC wallet
  login is a separate taker with its own history. Maker inventory is
  bounded by the caps below (`max_qsc_shor`, `max_eth_wei`,
  per-token `max_amount`, `max_open_maker_swaps`; sepolia/mainnet
  defaults 100k QSC / 10500 stablecoin / 20 open) and by the wallet
  balance you fund — keep it small.
- A background worker auto-accepts new orders (toggle in the Maker desk),
  claims the maker's side after the secret is revealed, and refunds at timeout.
- The taker claim and refund start by themselves. On each poll the page
  checks the swap and posts the claim or refund as soon as the server says it
  is ready. The buttons stay as a retry after a wallet reject or an error. A
  browser wallet still asks the user to confirm the transaction. An unlocked
  in-page wallet signs without a prompt. The browser QSC wallet must be
  unlocked for QSC-side transactions (claim in ETH → QSC, refund in
  QSC → stablecoin). The browser ETH wallet must be connected for Ethereum-side
  transactions (refund in ETH → QSC, claim in QSC → stablecoin). If both a
  claim and a refund are available, the page refunds first.
- A taker refund is needed only when the swap cannot finish. In ETH → QSC the
  user gets the stablecoin back after the ETH lock timeout, when the maker did
  not claim it. In QSC → stablecoin the user gets the QSC back at the QSC
  refund block, when the maker did not lock the token or the user did not
  claim it. The maker side refunds by itself in the same worker loop: QSC at
  the QSC refund block in ETH → QSC, and the stablecoin at the ETH timeout in
  QSC → stablecoin.
- Each swap shows its status and available actions. A swap whose source lock
  fails is marked `failed` instead of staying open.
- QSC wallet login: the page keeps an encrypted QSC vault in `localStorage`
  (`qswap.qsc.vault.v1`) in the same QSCW2 format as the QSC web wallet. Wallet
  creation makes a BIP39 24-word English phrase and derives the key with the
  same rule as `QSC_wallet_android` and QSC_node (`bip39_derivation.py`). The
  page shows the phrase and checks three words before it saves the wallet.
  Recovery takes the 24 words, signature scheme, key index and optional BIP39
  passphrase. The restore form shows 24 word boxes (like `QSC_wallet_web`):
  typing shows up to three BIP39 word suggestions, a word fills itself when
  only one matches, pasted words fill the next boxes, and the checksum is
  checked as soon as all 24 words are valid. The phrase and key are returned to the browser and are not
  stored on the server. The signing code (`qsc_pq.js`, `sphincs.js`,
  `wallet_crypto.js`, `bip39.js`) is vendored at `web/vendor/` and
  pinned by SHA-384 in `web/vendor-manifest.json` when generated
  (Subresource Integrity; see `docs/VENDOR.md`). The login is
  `POST /api/login/challenge` then `POST /api/login` with a signature
  from the wallet key; the browser first verifies the challenge
  message's domain/origin, address and expiry against the page
  before signing, and likewise decodes and verifies every
  server-supplied QSC/ETH transaction request (recipient, amount,
  hashlock, timeout, contract) against the terms captured at swap
  creation before signing — a mismatch is refused, never signed
  blind. Signing in chooses the browser ETH wallet (see below). The
  unlocked key is kept only in `sessionStorage`
  (`qswap.qsc.session.v1`), so it survives a same-tab reload but not
  a tab close or browser restart; logging out clears it. It is not
  encrypted while stored; anyone who can use this browser profile
  and tab can use the wallet.
- Ethereum wallet choice on the Swap page: **App wallet** (server taker key, the
  default before login) or **Browser wallet**. The browser wallet can be MetaMask
  (`window.ethereum`) or an in-page wallet created or imported from an
  ethers keystore file. The browser holds the encrypted key in `localStorage`
  (`qswap.eth.keystore`) and signs the Ethereum lock, claim and refund there.
  ethers.js 6.17.0 (MIT) is vendored at `web/vendor/ethers.umd.min.js`.
- QSC login returns a session token. The page keeps it in
  `sessionStorage` (`qswap.qsc.token.v1`, cleared on logout) and
  sends it in the `X-QSwap-Session` header on every
  API call. The session cookie still works too. This keeps the login working in
  the Android MetaMask in-app browser, which does not always send cookies.
  On phones, the swap entry point shows a choice before the QSC login: an
  "Open in MetaMask" button and an "Open in Coinbase Wallet" button. If both
  apps are installed, the user picks one. After an app link fails, the page
  marks that app and tries the remaining app on its own. Android Chrome asks
  `GET /api/mm-open` or `GET /api/cb-open` for an `intent://` URL. For
  MetaMask the server builds the intent from the direct
  `metamask://dapp/<host><path>` link and sets its fallback URL to our page
  (`?mmmissing=1`); the `metamask.app.link` Branch link carries only a click
  ID, so the app cannot find the page from it. When the user comes back to
  the browser, the page does not open the app again; the app buttons stay
  ready for another try. For Coinbase Wallet the
  server requests `go.cb-w.com/dapp?cb_url=<page>` with an Android user
  agent, gets the app's Branch intent URI (the app needs this Branch link
  data to open the dapp browser), and sets its fallback URL to our page
  (`?cbmissing=1`). If the app is installed, QSwap opens inside the app
  browser and connects its injected provider there (MetaMask's `isMetaMask`
  provider or Coinbase Wallet's injected provider). Inside the MetaMask
  browser the page asks for the ETH account on its own after the QSC login
  (one time, then the Connect button stays as the fallback). If the app is not
  installed, Chrome loads the fallback URL and the page tries the next app.
  When no app opens, the QSC login stays in the phone browser, and the
  Ethereum wallet dialog does not offer the browser wallet. On iPhone the
  entry page shows buttons for both apps because the browser cannot detect
  them. The "not installed" flags last for one browser tab only, so a later
  visit checks again. The in-page browser wallet (create/import/unlock) is
  not offered on phones.
- With a browser ETH wallet, the API returns an unsigned `tx_request`
  (`to`, `data`, `value`, `chain_id`, `kind`) instead of signing. For QSC
  browser actions the `tx_request` has `kind` `lock_qsc`, `claim_qsc` or
  `refund_qsc` and a signable `hash`; the page signs it with the QSC wallet
  and posts `{kind, signature}`. For ETH the page posts `{kind, tx}`. The
  server waits for confirmation and checks the on-chain state.
  `POST /api/swaps/<id>/cancel` marks an order failed when its lock was never
  sent.
- API: `GET /api/status`, `GET /api/swaps`, `POST /api/swaps`,
  `GET /api/swaps/<id>`,
  `POST /api/swaps/<id>/{accept,claim,refund,settle,cancel,submitted}`,
  `POST /api/login/challenge`, `POST /api/login`, `POST /api/logout`,
  `POST /api/swap-wallet/create`, `POST /api/swap-wallet/recover`,
  `POST /api/wallet/address`, `GET /api/cb-open?url=<swap page>`,
  `GET /api/mm-open?url=<swap page>`,
  `POST /api/settings`, `POST /api/dev/fund` (devnet only, maker or loopback).
- Access: a QSC wallet login owns only its own swaps; the maker QSC login sees
  all swaps. A password login is an admin role only: it is not the maker and
  owns no swaps. Login challenges and sessions are kept server-side, so the
  session cookie stays small even with large post-quantum public keys.
- Quotes: `GET /api/status` returns a quote built from the per-asset prices
  with an `id` and a 300 s expiry. `POST /api/swaps` checks `quote_id` from the
  browser and rejects an expired quote or a price change with `409`.
- Review fixes (2026-12-19): the audit report is in `docs/AUDIT_REPORT.md`.
  - Responder orders: the maker re-checks the quoted price, the QSC timeout
    window and the hashlock link. `qsc-swap maker-eth` / `maker-qsc` refuse
    post-fork orders whose two hashes cannot be linked to one secret unless
    `--trust-order-hashes` is given; a browser taker generates both
    hashes from its own secret, which the maker cannot link-verify
    post-fork, so mainnet refuses those swaps without the explicit
    `QSC_SWAP_ALLOW_TRUSTED_HASH_LINK=1` opt-in (above).
  - `submitted` waits for receipts outside the global lock; the pending QSC
    request is popped only after a successful submit.
  - Chain confirmations: Sepolia 6 ETH / 3 QSC blocks; mainnet 32 ETH /
    5 QSC blocks. Garden orders fail closed: an RPC error raises, and a
    settled order with no `Redeemed` or `Refunded` log reports `unknown`.
  - `QscChain` fails closed if `qsc_keccak512_height` differs from QSC_node's
    `KECCAK512_ACTIVATION_HEIGHT`. Address transaction scan pages until the
    lock creation height (no 5-page limit).
  - Real ETH lock tx hashes are stored (no fake hashlock values in tx
    records).
  - Settings prices and limits are stored as decimal strings and checked with
    `Decimal`.
- `qsc-swap-web` uses Flask's built-in threaded server bound to
  `127.0.0.1` for local runs. For deployment use the gunicorn unit
  and TLS proxy in `deploy/` (mainnet refuses an insecure cookie),
  a separate maker-desk admin origin (`docs/MAKER_DESK.md`), and
  `QSC_SWAP_REQUIRE_VENDOR_MANIFEST=1` (`docs/VENDOR.md`).

### Deployment

Server deployment settings and access details are kept outside this repository. The `deploy/` folder has templates for the service, proxy, and environment file.

### Live-run fixes found while testing the web app

- QSC `lock_status` now finds a claim or refund through the node's address
  transaction index (`GetTransactionsByAddress`), using the sender and
  beneficiary from the lock record. The old block scan used the rate-limited
  block endpoints (120 calls per IP per minute) and could stall the app.
  Without a record it still scans blocks, with the scan position cached.
- QSC claims wait for the lock `unlock_height` before sending. The node
  accepts a too-early claim into its pool and then drops it, so the client
  waited for a confirmation that never came.
- A dropped QSC tx now clears the client's nonce counter, so later txs do not
  leave a nonce gap.
- ETH refunds also check the latest block timestamp. The contract uses block
  time, which can be behind the local clock, and `estimateGas` reverted.
- The status endpoint keeps wallet balances short (6 decimals) for the UI.
- Browser ETH lock: the `submitted` reply waits for one mined block, not the
  32 mainnet confirmations (that wait timed out after 120 s). A timeout made
  the page call `/cancel` while the USDC was already locked. The page now
  retries `/submitted` and never cancels after it sends a transaction. The
  server refuses `/cancel` when an ETH lock exists, and the worker looks for
  a lock on chain to recover a record marked failed.

### QSC_node post-fork fix

QSC_node commit `fc8d425` makes `timelock.escrow_address()` fold the 128-byte
post-fork seed back to 64 bytes, so escrows stay normal 64-byte account
addresses. The helper now only checks that the escrow address is 64 bytes, and
the QSC-side tests cover post-fork lock, claim and refund with a 64-byte
Keccak-512 hash.

### Revoking old ERC-20 allowances

Approvals are exact-amount, but an older unlimited approval persists
until revoked. `scripts/revoke_allowances.py` lists the maker
wallet's USDC/USDT allowances to the HTLCv3 and Garden spender
contracts from `config/networks.json` (dry-run by default) and sends
`approve(spender, 0)` only with `--execute`; `--network` is required
and the RPC chain id is checked against the profile first:

```sh
PYTHONPATH=src python3 scripts/revoke_allowances.py --network mainnet
PYTHONPATH=src python3 scripts/revoke_allowances.py --network mainnet --execute
```

The maker key comes from `--key-file` or `MAKER_ETH_PRIVATE_KEY` /
`ETH_PRIVATE_KEY` and is never printed; `--owner 0x...` allows a
keyless dry run. Note `/api/status` only exposes the ETH RPC origin
(never a keyed URL), so the browser wallet needs an RPC endpoint
whose origin works keylessly.

## Setup

Requires Python >= 3.10 and a QSC_node checkout (pinned commit `764e177`)
that is importable. The `qsc` package is not on PyPI (its distribution name
is `QSC_jimhe`), so it is not declared in `pyproject.toml`; install it from
the checkout. Exact dependency versions are pinned in `requirements.lock`:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock
# QSC_node's own runtime deps; requirements.lock as constraints keeps
# pycryptodome <4 (eth-keyfile's cap) instead of QSC_node's 4.x lock pin.
# plyvel may need a wheel.
.venv/bin/pip install -c requirements.lock -r ../QSC_node/requirements.txt
.venv/bin/pip install --no-deps -e ../QSC_node
.venv/bin/pip install --no-deps -e .
# or: PYTHONPATH=src .venv/bin/python -m qsc_swap.cli ...
```

For development without the lockfile, `pip install -e '.[dev]'` installs
the ranges from `pyproject.toml` plus pytest (the `qsc` checkout install
above is still required).

Config profiles are in `config/networks.json`. `sepolia` points at the
QuantaSwap `HTLCv3` Sepolia address, the public Sepolia RPC
(`https://ethereum-sepolia-rpc.publicnode.com`), and a placeholder QSC node address. Set `--qsc-node` or `QSC_SWAP_QSC_NODE` for a live node.
`devnet` points at a local QSC devnet gRPC port (`127.0.0.1:19319`) and an
anvil fork of Sepolia (`http://127.0.0.1:8546`) with short timeouts.
`mainnet` ships with a public Ethereum RPC
(`https://ethereum-rpc.publicnode.com`) and the QSC mainnet node at
`shorqs.com:443` over TLS (`qsc_grpc_tls: true`; the node's genesis
hash is pinned). The Ethereum RPC is a placeholder, and the app and
CLI **refuse to start on mainnet** until it is replaced
(`--eth-rpc`/`QSC_SWAP_ETH_RPC`; a public RPC needs the explicit
`QSC_SWAP_ALLOW_PUBLIC_RPC=1` opt-in). `--qsc-node`/`QSC_SWAP_QSC_NODE`
still overrides the QSC node if needed. It has the real USDC/USDT
addresses. It
uses Garden Finance's audited per-token HTLC contracts
(`eth_htlc_adapter: garden`): USDC `0x5fA58e4E89c85B8d678Ade970bD6afD4311aF17E`,
USDT `0xCF5E5e28848cFe779f7Fb711C57857Cb3b144A19`. Garden timelocks are in
Ethereum blocks; the adapter converts them and keeps the hashlock-to-order map
in `<state>/eth_orders.json`. The adapter does not support native ETH.

### Chain pinning, caps and stuck settlements (H5/M3/M4/M6)

- **Ethereum identity:** the adapter verifies `eth_chainId` against
  `eth_expected_chain_id` (defaults to `eth_chain_id`) and, when pinned,
  the keccak256 of HTLC/token runtime code (`eth_htlc_codehash`, per-token
  `codehash`/`htlc_codehash`) before trusting a lock or sending a tx.
  Mainnet sets `require_htlc_codehash`; the shipped Garden/token
  codehashes were read via `eth_getProof` codeHash from public RPC on
  2026-12-26 (see docs/OPERATOR-PINS.md for provenance and the
  unverified-address caveat); a mismatch or missing pin fails closed. Token `decimals()` is
  verified on-chain against config before pricing a swap. Secret-revealing
  ETH claims use an explicit gas limit, never `eth_estimateGas`, so the
  preimage is not sent to the RPC before broadcast.
- **QSC identity/transport:** pin the node with any of
  `qsc_expected_network_id`, `qsc_expected_genesis_hash`,
  `qsc_expected_chain_id` (mainnet requires at least one). Mainnet refuses
  plain gRPC: set `qsc_grpc_tls` (plus `qsc_grpc_tls_ca_file` /
  `qsc_grpc_tls_server_name` for a private CA), or explicitly set
  `qsc_allow_insecure_grpc` only for a node on the same host (loopback).
  Plain gRPC to a loopback node logs an info line; plain gRPC to any
  other host logs a warning, because the network path can read or
  change the traffic.
  Web env equivalents: `QSC_SWAP_QSC_GRPC_TLS=1`,
  `QSC_SWAP_QSC_GRPC_CA_FILE`, `QSC_SWAP_QSC_ALLOW_INSECURE_GRPC=1`,
  `QSC_SWAP_QSC_EXPECTED_*`, `QSC_SWAP_ETH_HTLC_CODEHASH`. CLI flags:
  `--qsc-grpc-tls`, `--qsc-allow-insecure-grpc`, `--qsc-expected-*`,
  `--eth-htlc-codehash`.
- **Maker caps/quote binding:** maker accepts enforce `max_qsc_shor`,
  `max_eth_wei`, per-token `max_amount` and `max_open_maker_swaps`
  (sepolia/mainnet default: 100k QSC, 10500 stablecoin, 20 open), and
  atomically reserve inventory in the maker store so concurrent accepts
  cannot race the same balance. Mainnet also requires a quoted price:
  web swaps must carry a live `quote_id`, CLI maker accepts need
  `--expected-rate` or `--quote-url`.
- **Settlement marking/stuck states:** browser claim/refund marks verify
  tx contents, height/timeout window and confirmation depth; a shallow
  verified tx is `pending_confirmation` and the worker re-marks it at
  depth. Maker settlement never silently stalls: claimed-without-secret,
  unknown-at-refund-height and failed claims/refunds set
  `settle_state`/`settle_alert` on the record (view status
  `needs_attention`), keep retrying recovery (secret recovery, refund/
  claim probes after `stuck_settle_max_attempts`), and CLI `settle`
  exits non-zero while flagged.

## CLI

Common options on swap commands: `--network sepolia|mainnet`, `--qsc-node`,
`--eth-rpc`, `--qsc-key FILE`, `--eth-key-file FILE` (or the
`QSC_SWAP_ETH_KEY` environment variable; there is no `--eth-key`
argv option — argv leaks via `ps`/history — and the CLI never
prints the swap secret or private keys; `show`/`settle`/etc.
redact them),
`--state-dir DIR` (default `~/.qsc_swap/state`).

```sh
# keys and quote
qsc-swap keygen --out qsc_key.json
QSC_SWAP_ETH_KEY=0x... qsc-swap address --qsc-key qsc_key.json
qsc-swap quote --rate 1000 --min-qsc 1 --max-qsc 100 --maker-qsc Q... --maker-eth 0x...
qsc-swap quote --serve 127.0.0.1:8095 ...      # HTTP GET /quote

# Direction A: user has ETH, wants QSC
qsc-swap taker-eth   --amount-eth 0.01 --amount-qsc 10 --maker-eth 0x.. --maker-qsc Q.. --order-out a.json
# maker reads a.json and locks QSC (plus a small gas top-up to the user)
qsc-swap maker-eth   --order a.json --order-out accept.json
# user claims QSC using maker's lock tx and record from accept.json
qsc-swap taker-claim-qsc --swap-id <hash> --lock-tx <tx> --record-file record.b64
# maker watches for the revealed secret and claims ETH (or refunds QSC)
qsc-swap settle --swap-id <hash> --watch 600

# Direction B: user has QSC, wants ETH
qsc-swap taker-qsc   --amount-qsc 10 --amount-eth 0.01 --maker-qsc Q.. --maker-eth 0x.. --order-out b.json
qsc-swap maker-qsc   --order b.json
qsc-swap claim-eth   --swap-id <hash>
qsc-swap settle      --swap-id <hash> --watch 600

# recovery
qsc-swap refund --swap-id <hash>     # taker refund (ETH for A, QSC for B)
qsc-swap list
qsc-swap show --swap-id <hash>
```

## Test

pytest comes from the `dev` extra / `requirements.lock` (see Setup):

```sh
.venv/bin/python -m pytest -q tests
```

### Devnet integration tests

Before starting or testing on a devnet (manual devnet-live web app, MetaMask,
funded test accounts), read `docs/DEVNET_TESTING.md`.

`tests/test_devnet.py` runs the swap engine and the web API against two real
local chains:

- a fresh QSC devnet node (`QSC_node/Tutorial/devnet.py`, 1 s blocks, short
  timeouts), and
- an anvil fork of Sepolia with the deployed `HTLCv3` contract, USDC and USDT.

The file is skipped in a normal pytest run. The runner starts the chains, funds
the test keys (QSC from the devnet validator, ETH with `anvil_setBalance`, USDC
with `anvil_setStorageAt`, USDT with `faucet()`), runs pytest, then stops the
nodes and removes its temp folder:

```sh
.venv/bin/python scripts/run_devnet_tests.py            # about 4 minutes
.venv/bin/python scripts/run_devnet_tests.py -k api -q
.venv/bin/python scripts/run_devnet_tests.py --keep     # leave nodes up
```

The runner needs:

- a Python with `prometheus_client` for the QSC devnet
  (`QSC_DEVNET_PYTHON`, default `~/.qsc-longtest/venv/bin/python`),
- the `QSC_node` checkout next to this repo (`QSC_NODE_DIR` or `--devnet-dir`),
- `anvil` (`ANVIL_BIN`, or `anvil` on PATH / `~/.foundry/bin/anvil`), and
- network access to a Sepolia RPC for the fork (`QSC_SWAP_FORK_URL` or
  `--fork-url`, default the publicnode Sepolia RPC).

The runner writes a `devnet-test` profile: a copy of `devnet` with
`t1_seconds` 26, `t2_seconds` 13, one confirmation per chain and 1 s QSC
blocks. The tests cover:

- both directions end to end: ETH lock, QSC lock, claim, maker settle, with
  balance changes and on-chain status checks;
- exact-amount approval per lock (nonce delta 2 each time, allowance back to 0) and the
  skipped QSC gas top-up when the taker already holds QSC;
- refund paths both ways: maker QSC refund at the refund block, taker ETH
  refund at timeout, maker token refund at timeout, taker QSC refund at the
  refund block (also for orders nobody accepts);
- swap engine limits and early-call guards;
- ETH HTLC contract rules: wrong secret, early refund, late claim, double
  claim or refund, timed-out lock refund;
- QSC timelock lock, claim at the unlock height, refund at the refund height;
- web API with the server taker key: auto worker, claim, refund, recovery of
  a lost QSC lock record;
- web API with browser wallets: QSC wallet login challenge, ETH lock with
  approvals, QSC lock and claim signed by the QSC key, ETH claim, owner checks
  and input validation.

**QSC_node pre-fork claim bug.** A fresh devnet starts below
`KECCAK512_ACTIVATION_HEIGHT` (3200). In the current `QSC_node`,
`ClaimTimelockTransaction._validate_extended` calls
`timelock.secret_hash(secret, height=None)` for a version-1 claim. That call
now raises `ValueError('secret_hash needs an explicit height or transaction
version')`, so the node drops every pre-fork claim. The runner starts the node
through `scripts/devnet_node_wrapper.py`, which treats that call as version 1
(the pre-fork SHA-256 rule) until `QSC_node` passes the version or height
itself. Set `QSC_DEVNET_NO_WRAPPER=1` to run `devnet.py` directly.

To run against chains you started yourself, set `QSC_SWAP_DEVNET_CONFIG` (a
networks JSON file), `QSC_SWAP_DEVNET_NETWORK` (default `devnet-test`),
`QSC_SWAP_DEVNET_VALIDATOR_KEY` (path to `pos-validator.json`) and
`QSC_SWAP_DEVNET_STATE` (temp folder for the QSC nonce file), then run
`PYTHONPATH=tests:src .venv/bin/python -m pytest tests/test_devnet.py`.
