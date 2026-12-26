# Vendored JS integrity (review H9)

The page loads vendored bundles from `web/vendor/` — `ethers.umd.min.js`,
`qsc_pq.js`, `sphincs.js`, `wallet_crypto.js`, `bip39.js`, and lazily
`coinbase_wallet.js`. They run with wallet keys and swap secrets in
the page, so they are the highest-value supply-chain surface. They
are pinned by SHA-384 in `web/vendor-manifest.json`.

Note: `web/vendor/` is not present in every checkout (it is deployed
separately). Until the bundles are vendored into the repo, there is
no manifest to commit — generate one as soon as they land.

## Generate / update

After vendoring or updating any bundle, in the project venv:

```sh
.venv/bin/python scripts/vendor_manifest.py
.venv/bin/python scripts/vendor_manifest.py --check
```

Review the `web/vendor-manifest.json` diff like a dependency update
(where did each bundle come from, what version, does the hash match
the upstream release?) and commit it together with the bundles.
Never regenerate the manifest just to make a mismatch go away
without answering that question first.

## What the app does with it

- A present manifest is **always verified at startup**: a missing,
  extra, resized or hash-mismatched vendor file refuses startup.
- The index page is served with Subresource Integrity attributes
  (`integrity="sha384-…" crossorigin="anonymous"`) injected for the
  vendored script tags, so the browser itself refuses a bundle that
  was swapped after startup. The lazily loaded Coinbase bundle is
  pinned the same way via `GET /vendor-manifest.json`.
- With no manifest (local dev without `web/vendor/`), startup warns
  and the page loads unpinned.

## Fail-closed deployment

Production should require the manifest:

```sh
# deploy/web.env
QSC_SWAP_REQUIRE_VENDOR_MANIFEST=1
```

Then a missing manifest — or one listing no files while the page
references `/vendor/*.js` — refuses startup instead of serving an
unpinned wallet page. CI also checks the manifest when present
(see `docs/CI.md`).
