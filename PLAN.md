# QSC ↔ ETH Atomic Swap — Draft Plan

Status: draft for review. Date: 2026-12-16; status notes updated
2026-12-26. This plan is the original design draft — `README.md` is
the current status source where they disagree.
Implementation: MVP library, CLI, maker quote endpoint, web app
(browser QSC/ETH wallet signing with client-side verification of
server-supplied transactions, browser-generated swap secret) and
tests are in this repo; see `README.md`. Local devnet run done
(both directions and refund paths, post-fork QSC hash rule).
Sepolia/mainnet live runs are not done yet. Post-fork the maker
cannot verify a browser taker's hash link (QSC Keccak-512 vs ETH
SHA-256, no consensus change), so browser-secret swaps are refused
on mainnet unless the operator explicitly opts in for trusted,
capped takers (`QSC_SWAP_ALLOW_TRUSTED_HASH_LINK=1`). The web UI
trades USDC/USDT (Garden HTLCs on mainnet); native ETH is
engine/CLI only. Maker caps, a separate maker-desk admin origin
(`docs/MAKER_DESK.md`), vendor-JS hash pinning (`docs/VENDOR.md`)
and ready-to-paste CI (`docs/CI.md`) are in place.
QSC_node post-fork escrow address fix is in (`fc8d425`); the helper and tests
now cover post-fork locks.
References: `DigitalGuards/QuantaSwap` (README, `docs/ARCHITECTURE.md`, `config/protocol-v2.json`)
and the local peer project `QSC_node` (source, `docs/`, `CHANGELOG.rst`).

## 1. Goal

Let a user swap native QSC against native ETH (or WETH) with no custodian.
A swap either completes on both chains, or both sides refund. This follows the
HTLC model of QuantaSwap and reuses its Ethereum leg.

Scope of this plan:
- Native QSC on QSC mainnet.
- Native ETH on Ethereum mainnet (WETH via the same contract).
- ERC-20 tokens on the QSC side are out of scope (QSC timelocks are native-coin only).

## 2. What each project gives us

### QSC_node (the QSC leg)
- Native timelocks already exist: `CreateTimelockTransaction`, `ClaimTimelockTransaction`,
  `RefundTimelockTransaction` (`src/qsc/core/txs/`, `src/qsc/core/timelock.py`).
- A lock escrows native QSC in a deterministic escrow address (no key controls it)
  and records: sender, beneficiary, amount, `unlock_height`, `refund_height`,
  optional `secret_hash`.
- Claim: signed by **beneficiary**, allowed in `[unlock_height, refund_height)`.
  With a `secret_hash`, the secret preimage must match. Refund: signed by **sender**,
  allowed from `refund_height`.
- Heights, not unix time. Target block interval is 60 s (`pos_block_interval = 60`).
- Units: 1 QSC = 10^9 shor. Addresses are 64 bytes. Signatures are post-quantum
  (ML-DSA-44 daily; SLH-DSA critical).
- Secret-hash rule: SHA-256 (32-byte digest) below `KECCAK512_ACTIVATION_HEIGHT`,
  legacy Keccak-512 (64 bytes) at/above it. Code sets this to 3200 in `pos.py`;
  CHANGELOG and audit report say 3,100 — confirm before coding.
- Limits: `timelock.MAX_TIMELOCKS = 1024` outstanding locks network-wide.
- Current gaps: no timelock RPC in `qsc.proto` PublicAPI, no `qscctl` command,
  wallet web UI only handles transfers, timelocks are not covered by the
  Dec 2026 audit report.

### QuantaSwap (the Ethereum leg and UI model)
- `HTLCv3` contract (Hyperion source, EVM-256 artifact for Ethereum):
  - `lockNative(hashlock, recipient, timeout)` / `lockToken(...)`.
  - `claim(hashlock, preimage)` is **permissionless** and pays the fixed recipient.
  - `refund(hashlock)` after `timeout`.
  - Hashlock is **SHA-256**, preimage is 32 random bytes. Fresh hashlock per lock.
- Timeouts: initiator (secret holder) locks first with the longer timeout T1;
  responder locks second with T2; `T1 >= 2 * T2` (testnet defaults T2 = 1 h, T1 = 2 h).
- Sponsored claims: because `claim` pays a fixed recipient, a relayer can submit it.
- Order book, frontend (React + Vite), and maker kit exist, but target QRL/QRVM.
  Solver mode is planned, not built.
- License: GPL-3.0 (testnet software; mainnet needs separate review).

## 3. Key design choice: one secret, two hashes

QSC and Ethereum do not need the same hash function. They need the same secret.

- The initiator picks a 32-byte secret `s`.
- The Ethereum lock stores `h_eth = SHA-256(s)`.
- The QSC lock stores `h_qsc = Keccak-512(s)` (the hash QSC uses after its fork).
- Revealing `s` on one chain lets the other side claim on the other chain by
  hashing `s` with that chain's function.

This removes the need for a QSC change to support SHA-256 locks.
Client rule: pick the QSC hash function by block height. Before
`KECCAK512_ACTIVATION_HEIGHT` use SHA-256 (32-byte hash); at/after it use
Keccak-512 (64-byte hash). For the launch, only create QSC locks in the active
rule (confirm that mainnet has passed the fork).

## 4. Remaining gaps (no consensus change needed for MVP)

| # | Gap | Why it matters | Plan |
|---|-----|---------------|------|
| G1 | QSC claim needs beneficiary signature and QSC gas | User swapping ETH→QSC may hold no QSC to pay the claim fee | Maker sends a small QSC top-up to the user's QSC address; loss is bounded if the user walks away |
| G2 | QSC timelock uses block heights, ETH uses unix seconds | Timeouts must align safely | Shared height↔time conversion with 60 s target plus margins |
| G3 | 1024-lock global cap | Dust locks can block new swaps | Accept for launch; monitor; raise cap / add per-sender limits in a later fork if volume grows |
| G4 | No API/wallet support for timelocks | Apps cannot build/sign/read locks through current tools | Helper service uses `QSC_node` Python classes to build txs; read locks from block/tx calls; extend wallet JS to sign timelock txs |
| G5 | Finality/reorg policy | Secret reveal must not be undone | Use QSC finality certificate height and Ethereum `finalized`/depth; size T1/T2 from this |
| G6 | QSC-side audit | Existing timelock code is not audited | Audit timelocks and the swap flow before real-value launch |
| G7 | No audit of swap client | Bugs in secret handling or resume can lock funds | Review and test the swap state machine (happy path + all refund paths) |

## 5. Protocol design

Both directions use one 32-byte secret `s`, with `h_eth = SHA-256(s)` on
Ethereum and `h_qsc = Keccak-512(s)` on QSC.
The initiator (secret holder) locks first and gets the longer timeout.

### 5.1 Direction A — user has ETH, wants QSC
```
1. User picks s
2. User locks ETH: HTLC.lockNative(SHA-256(s), recipient=maker ETH addr, timeout=T1)
3. Maker locks QSC: CreateTimelock(beneficiary=user Q addr, amount,
        unlock_height=soon, refund_height=H2, secret_hash=Keccak-512(s))
4. Maker sends a small QSC gas top-up to the user's QSC address
5. User claims QSC: ClaimTimelock(lock_id, record, s)         # reveals s on QSC
6. Maker claims ETH: HTLC.claim(SHA-256(s), s) before T1       # permissionless
Refunds: Maker refunds QSC at H2 if unclaimed. User refunds ETH after T1.
```

### 5.2 Direction B — user has QSC, wants ETH
```
1. User picks s
2. User locks QSC: CreateTimelock(beneficiary=maker Q addr, amount,
        unlock_height=soon, refund_height=H1, secret_hash=Keccak-512(s))
3. Maker locks ETH: HTLC.lockNative(SHA-256(s), recipient=user ETH addr, timeout=T2)
4. User claims ETH: HTLC.claim(SHA-256(s), s) before T2        # reveals s
5. Maker claims QSC: ClaimTimelock(lock_id, record, s) before H1
Refunds: User refunds QSC at H1 if unclaimed. Maker refunds ETH after T2.
```
In step 4 the maker may sponsor the user's ETH claim (permissionless, fixed
recipient) once the user discloses `s`. In step 5 the maker already holds QSC
for gas. If the user has no ETH for gas, the maker submits the claim.

### 5.3 Timeout math
- QSC: `H2` (or `H1`) = current QSC height + `blocks(T2)`. Use the 60 s target
  and add margin for missed slots and finality.
- Ethereum: use `finalized` (or an agreed depth) before revealing or locking;
  measure QSC finality from `GetFinalityCertificate` / `NodeState.finalized_height`.
- Start from QuantaSwap testnet defaults (T2 = 1 h, T1 = 2 h), then raise T1/T2
  to cover both finality latencies. Reuse the QuantaSwap `docs/FINALITY.md` method.
- QSC `unlock_height` = next height after creation (it must be strictly greater
  than the creating block). Enforce a minimum window
  `refund_height - unlock_height` so a claim is always possible.
- Size the maker's QSC gas top-up from current base fee × estimated claim tx size.

### 5.4 Client rules (from QuantaSwap, carried over)
- Fresh CSPRNG secret per swap; never reuse a secret or hashlock.
- Persist secret and swap state locally until claim/refund settles.
- Re-verify the lock record on chain (sender, beneficiary, amount, heights, hash)
  before locking the other leg or revealing the secret.
- The initiator's free option (abandon before secret reveal) is bounded by short
  T2; later add quote expiry in maker mode.
- Minimum swap amount to prevent dust and griefing.

## 6. MVP work

### QSC side (no consensus fork)
- Helper service (Python, uses `QSC_node` classes) to build unsigned
  `CreateTimelock`, `ClaimTimelock`, `RefundTimelock` transactions and read lock
  records from blocks and transactions.
- Extend the browser wallet JS to sign these transaction types. Keys stay local.
- Update `QSC_wallet_web` only as needed for signing and address display.
- Tests on a local devnet (`Tutorial/devnet.py`, short block interval) for create,
  claim, refund, wrong secret, and early/late claim rejection.

### Ethereum side
- Reuse the QuantaSwap `HTLCv3` EVM artifact (or its source, GPL-3.0) unchanged.
  Swap ETH via `lockNative`; WETH via `lockToken` only if needed.
- Deploy on mainnet and Sepolia; record address, runtime hash, license obligations.
- Config `config/networks.json`: ETH chain id + HTLC address; QSC genesis
  hash/chain identity, active hash rule, activation height, block interval,
  API endpoints, decimals, min amounts.

### Client, UI, and matching
- Web swap page: connect an EIP-6963 ETH wallet and a QSC wallet; show both chain
  states; local swap state machine with resume and refund actions.
- Secret generation in WebCrypto, never sent to a server; reveal only on the
  correct chain at the right step.
- Matching: one first-party maker with a simple quote (rate, min/max, expiry).
  No order book, no federation, no solver mode in MVP.
- Maker service: holds inventory on both chains, quotes, sends QSC gas top-up,
  sponsors ETH claims, monitors both chains, refunds on timeout.

## 7. Risks
- **Lock cap griefing (G3):** 1024 outstanding locks network-wide; a dust-lock
  flood can block swaps. Accept for capped launch, monitor, fix in a later fork.
- **Reorg/finality:** mitigated by depth rules and T1 ≥ 2·T2.
- **Free option:** initiator may abandon; limited by short T2 and maker spread.
- **QSC gas top-up:** maker can lose the small top-up if the user walks away.
- **Hash rule by height:** client must choose SHA-256 or Keccak-512 correctly at
  the fork boundary. Fail closed if unsure.
- **Audit:** existing QSC timelock code and the new swap client are unaudited
  until G6/G7 are done.
- **Ethereum leg inherits Ethereum trust assumptions** (ECDSA, validator set),
  same as QuantaSwap.
- **License:** reuse of QuantaSwap code/artifact brings GPL-3.0 obligations.

## 8. Phases and exit criteria
| Phase | Work | Exit |
|-------|------|------|
| 0 | Confirm active QSC hash fork height and mainnet status; set T1/T2, depth, min amount | Spec signed off |
| 1 | QSC helper (build/read timelock txs) + wallet signing + devnet tests | Local QSC devnet creates/claims/refunds locks with Keccak-512 secret hash |
| 2 | Deploy HTLCv3 EVM artifact to anvil + Sepolia; client library and CLI swap against QSC devnet | Both directions complete and refund on local chains |
| 3 | Web UI + first-party maker; public testnet run (QSC testnet + Sepolia) | 100 test swaps incl. refund paths, restart/resume, gas top-up |
| 4 | Audit timelocks and swap client; mainnet contract deploy; capped launch | Audit findings closed; mainnet swap with small limits and one maker |
| 5 | If volume grows: QSC fork for sponsored claim, larger/per-sender lock limits, node RPCs; then order book / solver mode | Network limits lifted; multimaker operation |

## 9. Deferred upgrades (only when needed)
- QSC consensus fork for a sponsored-claim transaction (payer signs, payout to
  fixed beneficiary). Removes the gas top-up.
- Raise `MAX_TIMELOCKS` or add per-sender bounds, min lock amount, max duration.
- Node RPCs to prepare timelock txs and read lock state.
- Order book federation and solver/TEE mode from QuantaSwap.

## 9.1 Implementation status (2026-12-17)
- Done: secret/hash helpers, QSC timelock adapter (build/sign/push via
  `QSC_node` classes, chain ID from `QSC_node` network id + genesis hash), ETH
  `HTLCv3` adapter (`lockNative`, `claim`, `refund`, `getSwap`), swap engine for
  both directions and both roles, refunds, local secret storage, CLI, simple
  quote endpoint, local Flask web app (swap page, maker desk, history), 26
  passing unit tests with in-memory fakes, including post-fork heights.
- QSC_node fix: commit `fc8d425` makes `escrow_address()` return a deterministic
  64-byte address at and after the Keccak-512 fork. Post-fork QSC-side tests
  added (lock, claim, refund with 64-byte Keccak-512 hash and lock id).
- Live devnet run (2026-12-17, base port 19311, anvil fork of Sepolia at
  127.0.0.1:8546, QSC height past the fork): direction A and B complete,
  maker QSC refund and taker ETH refund, taker QSC refund and maker ETH
  refund, and a swap started from the browser UI. Fixes found live: QSC lock
  status via the address transaction index instead of rate-limited block
  scans, QSC claims wait for `unlock_height`, nonce reset after a dropped QSC
  tx, ETH refund waits for the latest block timestamp, failed source locks
  marked `failed`.
- Not done at that date: browser wallet signing for timelock
  transactions (since implemented, with client-side verification),
  Sepolia public testnet run, audits (G6/G7 still open).

## 10. Open decisions
1. Confirm the active Keccak-512 fork height (3200 in `pos.py` vs 3100 in docs)
   and whether mainnet has passed it.
2. Use native ETH or WETH on the Ethereum leg? (QuantaSwap supports both.)
3. Target launch caps, timeouts T1/T2, confirmation depths, min swap amount.
4. Repo license for `QSC_swap`: GPL-3.0 if reusing QuantaSwap code/artifact.
5. Top-up amount formula and who pays the claim fee in each direction.
