# Operator pin provenance (2026-12-26)

Codehashes in `config/networks.json` were read as `eth_getProof`
`codeHash` (= keccak256 of runtime code) from
`ethereum-rpc.publicnode.com` (mainnet, chainId 1) and
`ethereum-sepolia-rpc.publicnode.com` (sepolia, chainId 11155111) on
2026-12-26. A second RPC cross-check was attempted but public
endpoints rate-limited/blocked the queries, so treat these as
single-source until re-verified from a trusted node/explorer.

| Network | Contract | Address | Codehash |
|---|---|---|---|
| mainnet | USDC | 0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48 | d80d4b7c890cb9d6a4893e6b52bc34b56b25335cb13716e0d1d31383e6b41505 |
| mainnet | USDT | 0xdAC17F958D2ee523a2206206994597C13D831ec7 | b44fb4e949d0f78f87f79ee46428f23a2a5713ce6fc6e0beb3dda78c2ac1ea55 |
| mainnet | Garden USDC HTLC | 0x5fA58e4E89c85B8d678Ade970bD6afD4311aF17E | 74231b7204fba51d191d11d01a47cc98749bd623ab397aafe5916be85bb36ab5 |
| mainnet | Garden USDT HTLC | 0xCF5E5e28848cFe779f7Fb711C57857Cb3b144A19 | 1504dc3380dec7ed8aee4aa262b415ba2de05b5630d6612ce2d39f4427640e74 |
| sepolia | HTLCv3 | 0xCD5Aa74452cC29e73C6e52591b3b54D775C683e4 | d7c01470dda439ba7cc27db2c0a8a1e6dfc34cf7047f9d59eceeeff2b394a216 |
| sepolia | USDC | 0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238 | cd3f29e2ea9c61dadd48bfeaf8b2884b6de9dfee7bf45329452c4c33d0868ceb |
| sepolia | USDT (test) | 0x027847Dc41C7a3198a28B9c7B27B5a0BC5bD23A0 | a00a60e823da8e767c96c1a315974b67ad784f05aed76cd9f0d5de5b24028ca7 |

Caveats:
- USDC/USDT mainnet addresses are the canonical token contracts.
- Garden HTLC addresses come from this repo's README/config only;
  they were NOT independently verified against Garden's official
  documentation in this pass. Verify before real funds. Note token
  contracts are proxies: codehash pins the proxy, implementation can
  change behind it.
- QSC mainnet `qsc_expected_genesis_hash` =
  d87c255152c7100a42ede40210c61c94574087fe48ec18e3dc7778af7a0977f7,
  from the packaged genesis in QSC-Node (pinned in its config as
  `genesis_header_hash`). `qsc_expected_network_id` /
  `qsc_expected_chain_id` left empty: node-reported network_id format
  was not verified against a live node in this pass; genesis pin
  alone satisfies `require_qsc_chain_pin`.
- Sepolia QSC pins left empty (qsc_node is still a placeholder).

## Vendor bundles
`web/vendor/` does not exist in the repo. Operator must vendor these
files (referenced by web/index.html) from trusted sources, then run
`python3 scripts/vendor_manifest.py` and commit
`web/vendor-manifest.json` with them:
ethers.umd.min.js, qsc_pq.js, sphincs.js, wallet_crypto.js, bip39.js
(plus any coinbase bundle referenced by app.js at runtime).
