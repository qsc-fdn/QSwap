# Devnet / live test setups (read before testing)

How to test the web app by hand on the local devnet-live setup, and the
traps that look like app bugs but are not. **Every AI agent must read this
file before it starts or tests on devnets.** For the automated pytest devnet
suite see README "Devnet integration tests" and `scripts/run_devnet_tests.py`.

## 1. What runs

| Piece | Where | Notes |
| --- | --- | --- |
| QSC devnet node | `127.0.0.1:24108` (p2p 24100) | 1 s blocks, keccak512 at height 3200. Long-running; do not kill. |
| Local ETH node | anvil fork of Sepolia, chain id **11155112** | port `8652`, with a logging relay on `127.0.0.1:8650`. |
| Web app | `http://127.0.0.1:8090` | network `devnet-live`, login on, no password. |

Work folder (`$W`), written by the setup script and kept outside the repo:

```sh
W=$(cat /tmp/qswap-live-dir.txt)      # Windows of this checkout; recreate if /tmp is cleaned
```

Contents of `$W`: `networks.json` (`devnet-live` profile), `funded.json`
(addresses and test keys), `tester_eth.key`, `tester_eth_keystore.json`,
`tester_qsc.json` (QSC keystore for browser login; passphrase is set by the
user), `fund.py`, `fund_addr.py`, `fund_qsc.py`, `rpc_proxy.py`, `ports.json`,
`logs/{web,anvil-rpc,rpc-proxy,qsc}.log`, `web-state/{taker,maker}/<id>.json`,
`qsc-devnet/`.

`devnet-live` profile: `eth_chain_id` 11155112, `eth_rpc`
`http://127.0.0.1:8650`, `qsc_node` `127.0.0.1:24108`, `t1_seconds` 300
(5 min), `t2_seconds` 60, 1 confirmation per chain, 1 s QSC blocks.

Funded accounts (see `$W/funded.json`):

- ETH test accounts: taker `0x0a6E…8ac9` (`0x0a6EB5A6002Ef35467832DEc6C1eC30bCdD18ac9`),
  maker `0x9828bc878ba9847602695eEd6590aB8DAf6Fd369`,
  tester `0xDD287ef188D20438E5DEA7Aef900d0DfED474509` (private key in
  `funded.json`, `tester_eth.key`).
- QSC accounts: taker `QdDE69…bBD76F`, maker `Q2094B…A0b05`, tester
  `Q8A91E…625651` (`tester_qsc.json`); taker 20000 QSC, maker ~21540 QSC.
- User's MetaMask account used in manual tests: `0x8d3925f59848E7e1d72127c1103A9ecdF5FEA382`.
- Contracts/tokens: HTLC `0xCD5Aa74452cC29e73C6e52591b3b54D775C683e4`,
  USDC `0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238`,
  USDT `0x027847Dc41C7a3198a28B9c7B27B5a0BC5bD23A0`.
- `maker_auto_accept` is true for devnet profiles, so an accepted swap moves
  on by itself.

## 2. Start order (manual live test)

Start every long job as a background process (for Freebuff: the `process`
tool with `action:"start"`). **Never start anvil with `&` inside a one-shot
shell**: the shell closes, anvil gets SIGHUP and dies, and the page/MetaMask
later report "connection refused" or "could not fetch chain ID".

```sh
W=$(cat /tmp/qswap-live-dir.txt)

# 1) Local ETH node: anvil fork of Sepolia on 8652, chain id 11155112
~/.foundry/bin/anvil --fork-url https://sepolia.drpc.org --port 8652 \
  --chain-id 11155112 2>&1 | tee "$W/logs/anvil-rpc.log"

# 2) Logging relay 127.0.0.1:8650 -> 8652 (records every JSON-RPC call with its origin)
: > "$W/logs/rpc-proxy.log"
/usr/bin/python3 "$W/rpc_proxy.py" "$W/logs/rpc-proxy.log"

# 3) Fund the test accounts (ETH via anvil_setBalance, USDC via anvil_setStorageAt, USDT via faucet)
cd QSC_swap
PYTHONPATH=src:tests .venv/bin/python "$W/fund.py" "$W"
# fund one more address (e.g. the MetaMask account):
PYTHONPATH=src:tests .venv/bin/python "$W/fund_addr.py" "$W" <address>

# 4) Web app (network devnet-live, login on, no password)
env -u QSC_SWAP_PASSWORD PYTHONPATH=src .venv/bin/python -m qsc_swap.webapp \
  --network devnet-live --config "$W/networks.json" --state-dir "$W/web-state" \
  --devnet-dir "$W/qsc-devnet" --port 8090
```

Checks after start (all must pass before the user tests):

```sh
curl -s -X POST http://127.0.0.1:8650 -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"eth_chainId","params":[]}'      # 0xaa36a8
curl -s -X POST http://127.0.0.1:8650 -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"eth_getBalance","params":["0x8d3925f59848E7e1d72127c1103A9ecdF5FEA382","latest"]}'
# expect 0x4563918244f40000 (5 ETH); token balanceOf must be 5000000000 (USDC) / 10000000000 (USDT)
```

Do not touch the user's own processes: QSC devnet on 19319 / dir
`/tmp/qsc-swap-test/qsc-devnet2`, and anvils on ports 8547 and 8601–8624.

## 3. MetaMask on the user's machine

- Network "QSwap local": RPC **`http://127.0.0.1:8650`** (use `127.0.0.1`, not
  `localhost`: anvil listens on IPv4 only), chain id `11155112`, symbol ETH.
- Account `0x8d39…A382` (must be the selected account).
- Login in the app: "Sign in with QSC wallet" with `tester_qsc.json`. Sessions
  are in memory: reload the page after a web app restart.
- Reload the page after any node/funding change so the balance box refreshes.

## 4. Traps seen in real tests (symptom -> cause -> fix)

1. **"Could not fetch chain ID" / balance 0 in MetaMask while the node is up.**
   The relay log shows whether MetaMask calls arrive at all:
   `origin=chrome-extension://…` = MetaMask; `origin=-` = web app/webapp.
   - No extension lines: anvil is down, or MetaMask is on another network or
     another RPC URL.
   - Extension lines show balance at the fork block before funding: restart
     funding ran later than MetaMask's read; re-fund and reload.
   - `http://localhost:8650` in MetaMask: IPv6/::1 fails; use `127.0.0.1`.

2. **"Failed" right after MetaMask confirms / reads return "state not
   available: historical state …".**
   The upstream Sepolia RPC dropped the old state the fork points to
   (publicnode does this after ~25–40 min). `https://sepolia.drpc.org` keeps
   it (tenderly and 1rpc also answered; `rpc.sepolia.org` 404, blastapi is
   dead). Fix: restart anvil on drpc, re-run `fund.py` and `fund_addr.py`.

3. **Swap stuck, MetaMask sent an approve but nothing gets mined, page waits
   forever ("waiting for maker" but the swap is still `created`, no
   `eth_lock_tx`).**
   MetaMask used a nonce the fresh chain does not expect (it still had
   nonce 15 from the old test chain; the new chain starts at nonce 0). Anvil
   keeps the tx in its pool, `eth_getTransactionCount(addr, "latest")` stays
   0, receipts stay `null`. Fixes:
   - In MetaMask: Activity → the pending tx → **Cancel** (or Settings →
     Advanced → **Clear activity tab data**), then reload the app.
   - Or make the chain match: `anvil_setNonce(addr, <MetaMask nonce>)` on
     port 8652. A tx already in the pool was not mined even after
     `evm_mine`; the user action above is the reliable path.
   - Best prevention: after every anvil restart, tell the user to clear the
     MetaMask activity data before starting a new swap, and check the relay
     log for the nonce of the next `eth_sendRawTransaction`.

4. **Swap stuck at `created`, no MetaMask popup, nothing in the logs.**
   Anvil was down when the swap was created (`web.log` shows
   `ConnectionError … 127.0.0.1:8650`). No funds are locked.

5. **Swap expired silently.** `devnet-live` has `t1_seconds` 300: a swap in
   `created` dies 5 min after creation. The UI has no cancel button for
   `created`; old swaps stay in History and do not block new ones. Finish the
   MetaMask steps inside the window.

6. **Tests with `scripts/run_devnet_tests.py`.** It starts its own QSC devnet
   and its own anvil fork (its own ports); see README. The Garden mainnet fork
   test is `scripts/run_garden_fork_tests.py`.

## 5. Where to look when a swap fails

```sh
W=$(cat /tmp/qswap-live-dir.txt)
# swap state (status, eth_lock_tx, qsc_lock_tx, events)
python3 -m json.tool "$W/web-state/taker/<swap-id>.json" | head -60
# web app requests and Python errors
tail -40 "$W/logs/web.log"
# every JSON-RPC call (origin chrome-extension = MetaMask)
tail -40 "$W/logs/rpc-proxy.log"
# anvil errors and mined transactions
grep -n "failed\|Transaction:" "$W/logs/anvil-rpc.log" | tail
curl -s -X POST http://127.0.0.1:8650 -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"eth_getTransactionReceipt","params":["0x<txhash>"]}'
```

Typical healthy manual swap (QSC -> ETH): `created` -> taker QSC lock ->
maker ETH lock (`eth_lock_tx` on maker side) -> taker ETH claim
(`eth_claim_tx`) -> maker QSC claim -> `complete`. Ask the user for the exact
error text on the page if the logs show nothing.
