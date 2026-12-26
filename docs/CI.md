# CI (review H10)

There is no `.github/workflows/` in the repo yet: the GitHub
connector used for these fixes cannot push workflow files, so a
maintainer must add the workflow once through the GitHub web editor
(**Actions → New workflow → set up a workflow yourself**, paste the
YAML below as `.github/workflows/ci.yml`, commit). After that,
workflow changes can go through normal PRs from a local clone.

The workflow runs the offline test suite (devnet integration tests
are excluded; they need local chains) with:

- QSC-Node checked out at the pinned commit `764e177` (the `qsc`
  package is not on PyPI; see README "Setup"). Replace the short SHA
  with the full 40-character SHA when pasting, and bump it together
  with the pin in README/`pyproject.toml`.
- Exact dependency versions from `requirements.lock`, also used as
  constraints for QSC-Node's own requirements (keeps
  `pycryptodome<4` for eth-keyfile; see the lockfile header).
- Node for the front-end tests (`tests/test_frontend.mjs`, driven by
  `tests/test_frontend.py`).
- The vendor-manifest check, when `web/vendor-manifest.json` exists
  (see `docs/VENDOR.md`).

```yaml
name: CI

on:
  push:
    branches: [main]
  pull_request:

permissions:
  contents: read

concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true

jobs:
  offline-tests:
    runs-on: ubuntu-latest
    timeout-minutes: 20
    steps:
      - name: Check out QSwap
        uses: actions/checkout@v4
        with:
          path: QSwap

      - name: Check out QSC-Node (pinned)
        uses: actions/checkout@v4
        with:
          repository: qsc-fdn/QSC-Node
          # Pinned QSC-Node commit; use the full 40-char SHA here.
          ref: 764e177
          path: QSC-Node

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: pip
          cache-dependency-path: QSwap/requirements.lock

      - name: Set up Node (front-end tests)
        uses: actions/setup-node@v4
        with:
          node-version: "20"

      - name: Install pinned dependencies
        working-directory: QSwap
        run: |
          python -m pip install --upgrade pip
          pip install -r requirements.lock
          # QSC-Node runtime deps, constrained by our lockfile.
          pip install -c requirements.lock -r ../QSC-Node/requirements.txt
          pip install --no-deps -e ../QSC-Node
          pip install --no-deps -e .

      - name: Vendor manifest check (when present)
        working-directory: QSwap
        run: |
          if [ -f web/vendor-manifest.json ]; then
            python scripts/vendor_manifest.py --check
          else
            echo "no web/vendor-manifest.json yet (see docs/VENDOR.md)"
          fi

      - name: Offline tests
        working-directory: QSwap
        run: python -m pytest -q tests --ignore=tests/test_devnet.py
```

Notes:

- If the QSC-Node repository name/visibility differs, adjust the
  second checkout (a private repo needs a token with read access;
  the default `GITHUB_TOKEN` only covers this repo).
- `plyvel` (a QSC-Node dependency) may need a wheel for the runner's
  Python; if the install step fails on it, pin Python to a version
  with wheels or install build tools (`build-essential libleveldb-dev`).
- Devnet tests (`scripts/run_devnet_tests.py`) stay a manual/local
  run: they start a QSC devnet node and an anvil fork.
