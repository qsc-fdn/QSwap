# QSC ↔ ETH Atomic Swap — Code Audit Report

- Date: 2026-12-19
- Scope: `src/qsc_swap/*.py`, `config/networks.json`, `deploy/*`, web API handlers.
  The vendored JavaScript bundles (`web/vendor/*`) were not reviewed line by line.
- Method: manual source review, plus the unit test suite (52 tests, all pass with
  in-memory chain fakes). No live chain run and no dynamic testing were done.
- Status values: `open` = not fixed, `mitigated` = risk reduced in the current web
  app but still present in the design/CLI, `fixed` = closed.

## Summary

| ID | Severity | Title | Status |
|----|----------|-------|--------|
| C1 | Critical | Responder cannot check that the two hashlocks use the same secret | fixed |
| H1 | High | Server holds taker secrets (custodial); README claim is wrong | fixed (browser taker makes the secret; legacy server wallet/CLI documented as custodial) |
| H2 | High | Long wait inside the global lock (denial of service) | fixed |
| H3 | High | Read endpoints return all users' swaps | fixed |
| H4 | High | Password login gets maker and owner rights | fixed |
| H5 | High | Weak confirmations; Garden status inferred from missing logs | fixed |
| M1 | Medium | Fake transaction hashes stored in swap records | fixed |
| M2 | Medium | Quote and settings disagree; quote not checked on submit | fixed |
| M3 | Medium | QSC fork height taken from two sources | fixed |
| M4 | Medium | `maker_settle_a` accepts either hash, not both | fixed |
| M5 | Medium | Address tx index scan is limited to 5 pages | fixed |
| M6 | Medium | Session cookie can exceed browser size limit | fixed |
| M7 | Medium | `dev_fund` open to any logged-in user; wallet create returns the seed | fixed (dev_fund is maker or loopback only; wallet create is browser-only) |
| M8 | Medium | Pending QSC request popped before submit; RPC calls inside lock; float prices; private QSC fields | fixed |

## Critical

### C1 — Responder cannot check that the two hashlocks use the same secret
- Where: `swap.py` (`maker_lock_qsc`, `maker_lock_eth`), `crypto.py`.
- Problem: the Ethereum lock uses `SHA-256(s)` and the QSC lock uses
  `Keccak-512(s)`. The maker locks second and never sees the secret `s`, so it
  cannot verify that `hash_qsc` and `hash_eth` come from the same secret.
- Attack (direction A, ETH → QSC):
  1. Taker locks ETH with `h_eth = SHA-256(s1)`.
  2. Taker sends `h_qsc = Keccak-512(s2)`, with `s2 != s1`.
  3. `maker_lock_qsc` checks status, recipient and amount, but not the link
     between the hashes. It locks QSC against `Keccak-512(s2)`.
  4. Taker claims QSC with `s2`. Maker cannot claim ETH with `s2`. Taker refunds
     ETH after T1.
  Direction B has the same attack in `maker_lock_eth`.
- Current exposure: `mitigated` in the web app only. The server generates both
  hashes for every taker record (`taker_prepare_eth_lock`,
  `taker_prepare_qsc_lock`). The CLI order-file flow is exposed. Any future
  public maker that accepts user orders is exposed.
- Also in the same functions: the maker does not re-check the quoted price, and
  `maker_lock_eth` does not check that the QSC refund height leaves enough time
  after the ETH timeout (`T1 >= 2 * T2` rule).
- Fix: use one hash function on both chains, or add a check that lets the
  responder verify the link. Until then, do not run a public maker with real
  funds. Re-check price and timeouts from untrusted orders.

## High

### H1 — Server holds taker secrets (custodial)
- Where: `swap.py` (`generate_secret`), `webapp.py` (`create_swap`, `claim`),
  `README.md`.
- Problem: the server creates the secret and stores it in plain JSON (mode
  0600). Browser login still uses the server secret. `taker_prepare_eth_claim`
  and `taker_prepare_qsc_claim` put the secret into the `tx_request.data` sent
  to the browser.
- Effect: users must trust the server. The README line "Secrets stay in the
  state files and are never sent to the browser" is false. PLAN §6 says the
  secret must be generated in WebCrypto and never sent to a server.
- Fix: generate the secret in the browser, or correct the docs and accept the
  custodial model.
- Update (2026-12-31): browser takers now make the secret in the browser
  (see H-C). The legacy server taker wallet (login off) and the CLI stay
  custodial, and the README says so. Closed as fixed.

### H2 — Long wait inside the global lock (denial of service)
- Where: `webapp.py` (`SwapApp.submitted`).
- Problem: `eth.wait_receipt(tx, timeout=120)` runs while `self.lock` is held.
- Effect: one logged-in user can post an unconfirmed tx hash and block all API
  calls and the maker worker for up to 120 s per request.
- Fix: wait for the receipt outside the lock, or use a shorter timeout.

### H3 — Read endpoints return all users' swaps
- Where: `webapp.py` (`list_views`, `get_view`).
- Problem: any logged-in user can read every swap: amounts, addresses, tx
  hashes, events. Only a `mine` flag tells ownership apart.
- Fix: filter with `_owns` unless `is_maker(user)`.

### H4 — Password login gets maker and owner rights
- Where: `webapp.py` (`api_login`, `_owns`, `is_maker`, `current_user`).
- Problem: a password login sets `session["auth"]` but no `qsc_address`.
  `current_user()` returns `None`. `_owns(t, None)` is `True` and
  `is_maker(None)` is `True`.
- Fix: add an explicit admin role and do not treat `None` as owner.

### H5 — Weak confirmations; Garden status inferred from missing logs
- Where: `config/networks.json`, `eth_side.py` (`GardenHTLC.get_swap`).
- Problem 1: `eth_confirmations` is 1 on Sepolia and 2 on mainnet;
  `qsc_confirmations` is 2. This is thin for the secret-reveal step (PLAN G5).
- Problem 2: an order with `fulfilled_at > 0` is marked `refunded` when the
  `Redeemed` log is not found. A failed or pruned `eth_getLogs` call makes a
  claimed order look refunded.
- Fix: use finality/depth rules from PLAN §5.3; fail closed on RPC errors.

## Medium

### M1 — Fake transaction hashes stored in swap records
- Where: `swap.py` (`maker_lock_qsc` sets `eth_lock_tx = record.id`;
  `taker_claim_eth` and `taker_prepare_eth_claim` set
  `eth_lock_tx = record.hash_eth_hex`).
- Effect: the UI shows a hashlock where a tx hash belongs; explorer links break.
- Fix: pass and store the real lock tx hash.

### M2 — Quote and settings disagree; quote not checked on submit
- Where: `webapp.py` (`quote`, `update_settings`, `create_swap`).
- Problem: `quote()` uses `qsc_per_eth = 1000`, while real prices are
  `usdc_buy_price = 0.105` and `usdt_sell_price = 0.095`. `update_settings`
  does not change `qsc_per_eth`. `create_swap` ignores quote expiry and price
  changes between quote and submit.
- Fix: build the quote from the per-asset prices; bind the order to a quote.

### M3 — QSC fork height taken from two sources
- Where: `qsc_side.py` uses `pos.KECCAK512_ACTIVATION_HEIGHT`; `crypto.py`
  and config use `qsc_keccak512_height` (3200).
- Effect: if the values differ, the escrow address or lock record is wrong.
- Fix: read one value from QSC_node and fail closed if they differ. PLAN §10
  still lists 3200 vs 3100 as an open question.

### M4 — `maker_settle_a` accepts either hash, not both
- Where: `swap.py` (`maker_settle_a`).
- Problem: it checks `qsc_secret_hash(secret, None, ...)` (always Keccak-512)
  first, so a pre-fork SHA-256 swap skips the QSC check. It raises only if the
  ETH hash also fails.
- Fix: always require `eth_hashlock(secret) == hash_eth_hex`.

### M5 — Address tx index scan is limited to 5 pages
- Where: `qsc_side.py` (`_address_txs`, `_find_timelock_spend`).
- Problem: a busy beneficiary or sender address can hide a claim or refund, and
  `lock_status` then reports `open`.
- Fix: stop at the creation height, or page until the creation block.

### M6 — Session cookie can exceed browser size limit
- Where: `webapp.py` (`api_login_challenge`).
- Problem: the Flask default session is a signed cookie. It stores the
  challenge message and the full public key. For ML-DSA-44/65/87 or SLH-DSA the
  cookie can pass 4 KB and browsers will drop it.
- Fix: keep the challenge server-side.

### M7 — `dev_fund` open to any logged-in user; wallet create returns the seed
- Where: `webapp.py` (`api_fund`, `api_wallet_create`).
- Problem: `dev_fund` is devnet only, but any logged-in user can call it.
  `wallet_create` makes the key on the server and returns `hexseed`, and the
  endpoint is unauthenticated.
- Fix: restrict both (maker or loopback); generate keys in the browser.
- Update (2026-12-31): `/api/dev/fund` now allows only the maker or a
  loopback client. `/api/swap-wallet/create` and `recover` are removed; the
  browser makes the key (see H-B). Closed as fixed.

### M8 — Smaller issues
- `submitted` pops the pending QSC request before submit; a bad signature or a
  push error loses the request.
- `_view` and `_tx_dict` call external RPC (`_eth_swap`, `_eth_block_ts`)
  inside the lock on every request.
- Prices are stored as floats; use strings and `Decimal`.
- `qsc_side.py` writes private `tx._data.*` fields; fragile across QSC_node
  versions.

## Low / cleanup

- Unused imports and in-function imports (`swap.py`, `webapp.py`).
- `GardenHTLC.BLOCK_SECONDS = 12` and block-to-time conversion are approximate;
  the refund UI can show "ready" a few seconds early.
- `deploy/nginx-qsc-swap.conf` has no TLS block until certbot runs; set
  `QSC_SWAP_COOKIE_SECURE=1` right after (already documented).

## What is good

- Clean split: adapters, engine, store, web layer, with injectable fakes.
- Secrets come from `os.urandom(32)`.
- Amount checks and rounding use `Decimal`.
- Swap records are written atomically with mode 0600; write actions check
  ownership; `swap_id` is hex-validated before file access.
- QSC nonce handling after a dropped tx is fixed and documented.
- Deploy files are conservative: one worker, loopback bind, systemd hardening,
  login required.

## Suggested order of work

1. C1 — fix before any public maker holds real funds.
2. H1 and H2, then H3 and H4.
3. M1, M2, M3 and H5 before a mainnet launch.
4. PLAN.md gaps G6 (QSC timelock audit) and G7 (swap client audit) are still
   open.

## Re-review (2026-12-19, after dev fixes)

I read the changed code again and ran the test suite: 52 passed.
No live chain was tested.

- **C1 fixed.** `SwapEngine._verify_hash_link` rejects orders whose hashes
  are not equal before the fork. The CLI maker refuses post-fork orders unless
  `--trust-order-hashes` is set. The web app marks its own orders as trusted
  because it generates both hashes. `maker_lock_qsc` and `maker_lock_eth` now
  check the quoted price and the timeout window (`T1 >= 2 * T2`).
- **H1 mitigated.** The README now says the model is custodial and that the
  secret is in `tx_request`. The secret is still made on the server. PLAN §6 is
  still open.
- **H2 fixed.** `submitted` now waits for the receipt outside `self.lock` and
  checks ownership again before it writes.
- **H3 fixed.** `list_views` and `get_view` now filter by owner, unless the
  user is the maker. `get_view` returns 404 for other users' swaps.
- **H4 fixed.** Password login is now an `admin` role. `current_user()` returns
  `None` for it, and `_owns` / `is_maker` treat `None` as owner only when login
  is off.
- **H5 fixed.** `eth_confirmations` / `qsc_confirmations`: Sepolia 6 / 3,
  mainnet 32 / 5. Garden `get_swap`: an RPC error raises, and a settled order
  with no `Redeemed` or `Refunded` log reports `unknown`.
- **M1 fixed.** The engine stores the real values. `maker_lock_qsc` takes
  `eth_lock_tx` from the order or caller. Claim paths no longer write a hashlock
  into `eth_lock_tx`.
- **M2 fixed.** `quote()` is built from the per-asset prices, returns an `id`
  and expiry. `create_swap` rejects an expired quote or a changed price (409).
- **M3 fixed.** `QscChain.__init__` raises if the config fork height differs
  from `pos.KECCAK512_ACTIVATION_HEIGHT`.
- **M4 fixed.** `maker_settle_a` always requires `SHA-256(secret) == hash_eth`
  before it claims ETH.
- **M5 fixed.** `_address_txs` pages until the lock creation height; the
  5-page stop is gone.
- **M6 fixed.** Login challenges and sessions are kept server-side. The cookie
  holds only a challenge id or session id.
- **M7 partly fixed.** `dev_fund` is maker-or-loopback only. This note was
  wrong about `wallet_create`: the page offers wallet creation to remote users
  too, so the server creates the key and can see the seed. The 2026-12-24
  review below records this as an open finding (H-B).
- **M8 fixed.** The pending QSC request is peeked first and popped only
  after a good submit. Prices are decimal strings with `Decimal` checks.
  Write handlers (`create_swap`, `claim`, `refund`, `settle`, `accept`,
  `cancel`, `submitted`) now load records under `self.lock` and build the view
  (and its RPC calls) after the lock is released. `status` no longer holds the
  global lock; `quote` holds it only for the short in-memory update.
  `qsc_side.py` no longer writes private tx cache fields; it uses the public
  `Transaction.from_pbdata()` to get a fresh wrapper after each mutation.
- **Low items:** README and PLAN status text were updated. `GardenHTLC.BLOCK_SECONDS`
  and the nginx TLS note are unchanged.

## Transaction-loss review (2026-12-20)

Focus: every path that sends a chain transaction and then records or
recovers it. I read `swap.py`, `qsc_side.py`, `eth_side.py`, `webapp.py`,
`state.py`, `cli.py` and the recovery tests. No source file was changed by
this review. No live chain was run.

The app already saves the swap record before it sends a lock, writes records
atomically, and has worker recovery for two cases (`_recover_eth_lock`,
`_recover_qsc_lock`). The gaps below can still lose the link between a sent
transaction and its swap record.

| ID | Severity | Title | Status |
|----|----------|-------|--------|
| T1 | High | Maker record is deleted on any QSC lock exception, including timeouts | fixed (one residual, see R2) |
| T2 | High | Taker QSC lock is marked failed on any exception; no taker recovery | fixed |
| T3 | High | Browser QSC submit re-pushes instead of checking the existing tx; pending is memory-only | fixed |
| T4 | Medium | QSC nonce reservation is dropped on wait timeout and is not saved | fixed (one residual, see R3) |
| T5 | Medium | ETH tx hash is lost when send or receipt wait throws; recovery is Garden-only and taker-only | fixed (one residual, see R1) |
| T6 | Medium | QSC gas top-up is sent once with no retry | fixed |
| T7 | Medium | QSC push retry can treat an accepted tx as an error | fixed |

### T1 — Maker record is deleted on any QSC lock exception, including timeouts
- Where: `swap.py` (`maker_lock_qsc`), around the `create_lock` try block.
- Problem: only `TimeoutError` keeps the record. Every other exception runs
  `self.store.delete(record.id)`. That includes gRPC `DEADLINE_EXCEEDED` or
  `UNAVAILABLE` from `PushTransaction` (the node may have accepted the tx
  before the reply was lost) and `RuntimeError` from a duplicate response on
  a retry.
- Effect: the QSC lock can be on chain with no maker record. `_recover_qsc_lock`
  only scans saved maker records, so the deleted one is never found. The lock
  id is lost; the maker cannot claim ETH or refund QSC. The taker sees "the
  maker has not locked QSC yet".
- Fix: delete the record only on a clear node rejection code. On transport or
  ambiguous errors, keep it as unconfirmed and let `_recover_qsc_lock` find
  the create tx. Also check the chain for the txhash before reporting failure.

### T2 — Taker QSC lock is marked failed on any exception; no taker recovery
- Where: `swap.py` (`taker_lock_qsc`), `webapp.py` (`_worker_cycle`).
- Problem: any exception (including a lost reply after the node accepted the
  tx) sets `status = "failed"` and leaves `qsc_lock_tx` empty. Worker recovery
  runs only for maker records (`_recover_qsc_lock`).
- Effect: QSC is locked, but the taker record has no lock id. Claim and refund
  need `qsc_lock_tx`, so the taker cannot use the app to claim QSC or refund it.
-   Fix: run `find_create_lock_tx` for taker records too (sender = taker,
  beneficiary = maker, amount, secret hash), or store the txhash when known.

### T3 — Browser QSC submit re-pushes instead of checking the existing tx; pending is memory-only
- Where: `qsc_side.py` (`submit_signed`), `webapp.py` (`pending_qsc`,
  `_store_pending`, `submitted`).
- Problem 1: `submit_signed` always calls `_push_confirmed`. If the first
  attempt was accepted but `wait_tx` timed out, the retry pushes the same tx
  again. The node answers with a non-`SUBMITTED` code (duplicate / already in
  pool), `_push` raises, and the swap is never marked. A confirmed tx cannot
  be recorded this way. For `lock_qsc`, the taker record then has no lock id
  and no taker recovery exists (see T2).
- Problem 2: `pending_qsc` is a dict in memory. A restart during signing or
  confirmation loses the prepared request. The browser holds the signed raw
  tx, but `submitted` rejects it with "transaction request expired".
- Fix: check the txhash with `get_transaction` before or after a duplicate
  error and treat an existing/confirmed tx as success. Persist pending QSC
  requests next to the swap records.

### T4 — QSC nonce reservation is dropped on wait timeout and is not saved
- Where: `qsc_side.py` (`_push_confirmed`, `_push`, `_finalize`, `_prepare`).
- Problem: on `wait_tx` timeout, `_push_confirmed` pops `_last_nonce` for the
  sender. The timeout does not prove the node dropped the tx; it can still be
  in the pool. The next tx then uses `state.nonce + 1`, the same nonce as the
  pending tx. `_last_nonce` also lives only in memory, so a restart forgets
  unconfirmed nonces.
- Effect: nonce reuse. A later lock, claim, refund or gas top-up can conflict
  with, or replace, an earlier pending tx from the same key.
- Fix: keep the nonce reserved while the tx is pending (check confirmed nonce
  and the node pool), or re-broadcast the same tx and wait for it. Save the
  reserved nonce with the swap record.

### T5 — ETH tx hash is lost when send or receipt wait throws; recovery is Garden-only and taker-only
- Where: `eth_side.py` (`_send`, `wait_receipt`), `swap.py`
  (`taker_lock_eth`, `maker_lock_eth`), `webapp.py` (`_recover_eth_lock`).
- Problem 1: `_send` discards the signed raw tx if `eth_sendRawTransaction`
  raises after the node accepted it (read timeout, connection reset). No tx
  hash is returned or saved.
- Problem 2: `taker_lock_eth` marks the record failed on any exception and
  keeps no tx hash. `maker_lock_eth` has no `try`: if the send or
  `wait_receipt` raises, the record stays without `eth_lock_tx`.
- Problem 3: `_recover_eth_lock` needs `find_lock_tx`, which only `GardenHTLC`
  has. Devnet and Sepolia use `EthHTLC`, so automatic recovery does nothing
  there. It also runs only for browser taker records; it does not cover the
  server ETH key or the maker's ETH lock.
- Effect: funds are not lost forever (refund still works after the timeout,
  and the worker refunds an open maker ETH lock in `maker_settle_b`). But the
  tx hash is lost, the UI blocks the claim while `eth_lock_tx` is empty, and a
  maker retry can send a second lock or revert and waste gas.
- Fix: add `find_lock_tx` for `EthHTLC` (search the tx index or block range for
  the lock call), recover maker records and server-key taker records, and keep
  the signed raw tx so a timed-out send can be re-broadcast.

### T6 — QSC gas top-up is sent once with no retry
- Where: `swap.py` (`maker_lock_qsc`).
- Problem: after the QSC lock is saved, `qsc.transfer(...)` sends the taker
  gas. If it raises (for example a timeout), the lock record is kept (good),
  but `gas_topup_tx` is not set and the worker never retries the top-up. If the
  top-up did not land, the taker has no QSC to pay the claim fee.
- Effect: the taker cannot send the QSC claim and the swap ends by refund.
- Fix: retry the top-up in the maker worker while the claim window is open,
  and only when the taker balance is below the needed fee.

### T7 — QSC push retry can treat an accepted tx as an error
- Where: `qsc_side.py` (`_rpc`, `_push`).
- Problem: `_rpc` retries `PushTransaction` on `RESOURCE_EXHAUSTED`. If the
  first call was accepted and the retry returns a duplicate / already-in-pool
  code, `_push` raises `RuntimeError` because the code is not `SUBMITTED`. That
  error feeds T1 (record delete) and T3 (stuck pending request).
- Fix: on a duplicate response, compute the tx hash and wait for it instead of
  raising.

## Test evidence

- Command: `.venv/bin/python -m pytest -q tests`
- Result: 52 passed in 1.41 s (in-memory fakes; no live chain).

## Transaction-loss re-review (2026-12-20, after fixes)

No live chain was run. Unit tests with in-memory fakes: 81 passed
(`pytest tests`). I read the changed code again on 2026-12-20.

- **T1 fixed.** `qsc_side` raises `QscRejectedError` only for a clear node
  rejection whose tx is not known on chain. `maker_lock_qsc` deletes the
  record only on that error. Timeouts and transport errors keep the record
  as unconfirmed for `_recover_qsc_lock`.
- **T2 fixed.** `taker_lock_qsc` marks the record failed only on
  `QscRejectedError`. Other errors keep it open with `qsc_lock_unconfirmed`.
  The worker runs `_recover_taker_qsc_lock` (`find_create_lock_tx` with
  sender = taker, beneficiary = maker, amount and hashlock).
- **T3 fixed.** `submit_signed` checks `get_transaction` before pushing and
  waits for an existing tx. Pending browser requests are stored in
  `state/pending/<swap>-<kind>.json` (mode 0600), not in memory. `_push`
  checks the tx hash before it reports a duplicate error.
- **T4 fixed.** `_push_confirmed` no longer drops the nonce reservation on a
  wait timeout. Nonces are saved to `state/qsc_nonces.json` and reloaded on
  start.
- **T5 fixed.** `EthHTLC._send` keeps the local tx hash and signed raw tx;
  send and receipt errors raise `EthTxError` with `tx_hash`, `raw_hex` and
  `purpose`. `taker_lock_eth` and `maker_lock_eth` save the hash and raw tx
  instead of marking the swap failed. `EthHTLC.find_lock_tx` scans recent
  blocks. The worker recovers taker and maker ETH locks, re-broadcasts the
  saved raw tx (rate-limited) and calls `maker_mark_eth_lock` for maker
  records.
- **T6 fixed.** A failed top-up keeps the lock record. The worker calls
  `_ensure_gas_topup` while the claim window is open and the taker balance
  is below `gas_topup_shor`.
- **T7 fixed.** `_push` on a duplicate or lost reply checks `_tx_known`
  (`get_transaction`); an existing or confirmed tx is treated as accepted
  and waited for.
- Remaining note: the signed raw ETH lock tx is stored in the swap record
  (mode 0600) until the lock is recorded. No live re-broadcast was tested.

### Residual issues found on re-read

| ID | Severity | Title | Status |
|----|----------|-------|--------|
| R1 | Low | Saved ETH lock hash is never marked confirmed by the worker | fixed |
| R2 | Low | Duplicate QSC reply before the index updates is treated as a reject | fixed |
| R3 | Low | QSC nonce is not reserved when a lost reply is not yet visible | fixed |

- **R1.** `webapp.py` (`_recover_eth_lock`): the last check is
  `if swap is None or not tx or r.eth_lock_tx: return False`. When
  `taker_lock_eth` or `maker_lock_eth` saved `eth_lock_tx` and `eth_lock_raw`
  after a lost send reply, `r.eth_lock_tx` is already set. After the lock
  lands on chain, recovery still returns and never calls
  `taker_mark_eth_lock` / `maker_mark_eth_lock`. The record keeps the
  unconfirmed note and the raw tx. Funds are not lost: claim and settle use
  the chain state, and the raw tx is only re-sent while the swap is missing.
  Fix: allow recovery when `r.eth_lock_raw` is set and the lock is on chain.
- **R2.** `qsc_side.py` (`_push`): on a non-`SUBMITTED` reply it calls
  `_tx_known`. If the node already accepted the tx but `get_transaction`
  does not show it yet (index lag or RPC error), `_push` raises
  `QscRejectedError`. `maker_lock_qsc` then deletes the record (T1 path) and
  `taker_lock_qsc` marks it failed (T2 path) while the lock can still land.
  Fix: treat a duplicate / already-in-pool code as accepted and wait on the
  tx hash, or wait briefly and check again before raising `QscRejectedError`.
- **R3.** `qsc_side.py` (`_push`): a nonce is reserved only after a
  `SUBMITTED` reply or when `_tx_known` is true. If the node accepted the tx
  and the reply was lost, but the tx is not visible yet, the nonce is not
  reserved and the next tx from the same key can reuse it. Fix: reserve the
  nonce before `PushTransaction` and drop it only on a clear rejection.

### Residual fixes (2026-12-20)

- **R1 fixed.** `_recover_eth_lock` now runs when `eth_lock_raw` is still
  set and the lock is on chain. `taker_mark_eth_lock` and
  `maker_mark_eth_lock` clear the saved raw tx.
- **R2 fixed.** `_push` treats a duplicate / already-in-pool reply as
  accepted and returns the tx hash, even before the index shows the tx. For
  other error codes it polls `get_transaction` briefly before it raises
  `QscRejectedError`.
- **R3 fixed.** `_push` reserves the nonce before `PushTransaction` and
  drops the reservation only on `QscRejectedError`.
- Tests: 82 passed with in-memory fakes (`pytest tests/test_swap.py
  tests/test_webapp.py tests/test_eth_side.py tests/test_qsc_side.py
  tests/test_crypto.py`). No live chain was run.

## Security review (2026-12-24)

Scope: whole swap app (`src/qsc_swap/*`, `web/*`, `deploy/*`). Review was
read-only; fixes and devnet tests were added after it.

| ID | Severity | Title | Status |
|----|----------|-------|--------|
| H-A | High | QSC secret key and session token saved in `localStorage` | fixed |
| H-B | High | Wallet create runs on the server; the server sees the seed | fixed |
| H-C | High | Server generates and holds the swap secret for logged-in takers | fixed |
| M-A | Medium | Network waits inside one global lock (denial of service) | fixed |
| M-B | Medium | 180 s receipt wait per request can take all server threads | fixed |
| M-C | Medium | No rate limit on login; challenge and session tables grow without limit; sessions never expire | fixed |
| M-D | Medium | nginx sample has no `X-Real-IP`, so per-IP limits see one IP | fixed |
| M-E | Medium | Container runs as root with host network | fixed (runs as user 999:999) |
| L1 | Low | Unexpected errors return internal details | fixed |
| L2 | Low | Submitted claim/refund tx hash was not checked against the swap | fixed |
| L3 | Low | QSC submitted branch did not re-check ownership after the wait | fixed |
| L4 | Low | `/api/status` showed the maker wallets to every user | fixed |
| L5 | Low | Deploy `state` command printed `secret_hex` | fixed |

### H-A — QSC secret key and session token in `localStorage`
- Where: `web/qsc_wallet.js` (`saveSession`, `loadUnlocked`, `saveToken`).
- Problem: the unlocked QSC secret key and the session token were saved in
  `localStorage`, which is readable by any script on the origin and stays after
  the tab closes.
- Fix: the unlocked key and the token now live only in `sessionStorage` (this
  tab, lost on close). Old `localStorage` copies are removed on page load.
- Test: `tests/test_frontend.mjs` (key and token are not in `localStorage`;
  a new tab does not restore the key).

### H-B — Wallet create runs on the server (fixed)
- Where: `webapp.py` (`/api/swap-wallet/create`, `recover`), `web/qsc_wallet.js`.
- Problem: the page asked the server to make the seed and key, so the
  operator could see every wallet made this way. The old audit note said
  this endpoint was loopback only; it was not.
- Fix: the browser makes the 24 words, derives the QSC key and signs with it.
  New file `web/qsc_keys.js` (BIP39 + SHAKE256/Keccak-512 + QSC derivation
  rule). `web/vendor/qsc_pq.js` exposes key generation from a seed. The create
  and recover endpoints are removed. The server now gets only the public key
  (`/api/wallet/address`).
- Test: `tests/test_frontend.mjs` checks the browser derivation and secret
  hashes against the QSC node vectors; `test_webapp.py` checks that the seed
  endpoints are gone.

### H-C — Server holds the swap secret (fixed for browser takers)
- Where: `swap.py` (`taker_prepare_*`), `webapp.py` (`create_swap`, `claim`),
  `web/app.js` (`startSwap`, `doAction`).
- Problem: the server made the swap secret and kept it in the taker record.
  A malicious operator could claim the other side before locking its own.
- Fix: for a logged-in browser taker the browser makes the 32-byte secret,
  keeps it in the browser and sends only `hash_eth` and `hash_qsc` with the
  order. The taker record has `secret_hex = ""`. The browser sends the secret
  with the claim, after the maker lock exists; the server checks it against
  both hashes before it builds the claim tx. Secrets are kept in the browser
  (`localStorage` key `qswap.secrets.v1`) until the swap ends, so a reload
  keeps the claim possible. The local server taker wallet (login off) and the
  CLI still make the secret on the server.
- Test: `test_browser_swap_secret_never_reaches_the_server_before_claim`
  (offline) and `test_api_browser_secret_stays_out_of_server` (devnet).

### M-A — Global lock held during chain calls (fixed)
- Where: `webapp.py` (`accept`, `claim`, `refund`, `cancel`, `settle`,
  `create_swap`, `dev_fund`, `_worker_cycle`, `start_worker`).
- Problem: a slow ETH or QSC call in one swap held `self.lock`, so every write
  API and the worker waited for it.
- Fix: one lock per swap; a separate lock for server taker sends; the worker
  takes a per-swap lock instead of the global lock. ETH and QSC adapters have
  their own send lock, so nonces never collide when two swaps send at once.
- Test: `test_slow_claim_does_not_block_other_swaps` (offline) and
  `test_api_slow_claim_does_not_block_other_requests` (devnet; also emulates
  the old global lock and shows the request blocks there).

### M-B — Receipt waits can take all threads (fixed)
- Where: `webapp.py` (`submitted`).
- Problem: every logged-in user could start a 180 s wait for any tx hash.
  With 8 gunicorn threads, a few requests stall the whole app.
- Fix: the reply waits at most 60 s and only two waits run at once for the
  whole app; a third gets `429 too many transactions are waiting for
  confirmation`. The QSC signed submit also uses a wait slot.
- Test: `test_submitted_limits_parallel_receipt_waits` (offline) and
  `test_api_submitted_wait_limit_on_devnet`.

### M-C — Login limits, table caps and session expiry (fixed)
- Where: `webapp.py` (`api_login_challenge`, `api_login`, `SwapApp`).
- Fix: per-IP limits (60 login/challenge requests per 10 min, 10 password
  tries per 15 min), `MAX_CHALLENGES` and `MAX_SESSIONS` caps (1000), and a
  12 h session idle time limit with sliding refresh.
- Test: `test_login_rate_limits_caps_and_session_expiry`,
  `test_password_login_is_rate_limited` (offline) and
  `test_api_login_limits_and_session_expiry_on_devnet` (devnet).

### M-D — nginx sample and container (fixed)
- `deploy/nginx-qsc-swap.conf`: adds `proxy_set_header X-Real-IP $remote_addr`.
- The deployment runner runs the container as `--user 999:999` with
  `--security-opt no-new-privileges:true` and no bytecode writes.

### L1-L5 (fixed)
- L1: `run()` returns `400` only for `SwapError`/`ApiError` messages; other
  exceptions are logged and reply `500 the server failed to finish the
  request; try again`.
- L2: `taker_mark_eth_claim`/`taker_mark_eth_refund` check the tx sender,
  contract, selector and hashlock (or Garden order id) before saving.
  Devnet test: `test_api_claim_tx_must_match_on_devnet`.
- L3: QSC submit checks ownership again after the wait.
- L4: `/api/status` shows `wallets.maker` only to the maker login (or when
  login is off). Devnet test: `test_api_status_hides_maker_wallet_on_devnet`.
- L5: the deployment `state` action filters `secret_hex` through `sed`.

Tests after fixes: offline `pytest -q tests` 99 passed, 26 skipped;
`node --test tests/test_frontend.mjs` 46 passed; devnet suite 26 tests
(`scripts/run_devnet_tests.py`).
