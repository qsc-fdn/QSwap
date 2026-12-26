#!/usr/bin/env python3
"""Generate or check web/vendor-manifest.json (review H9).

The vendored JS bundles under web/vendor/ (ethers, qsc_pq, sphincs,
wallet_crypto, bip39, coinbase_wallet) run with wallet keys in the
page, so they are pinned by SHA-384. The web app verifies a present
manifest at startup, injects the hashes as Subresource Integrity
attributes, and refuses to start on mismatch; with
QSC_SWAP_REQUIRE_VENDOR_MANIFEST=1 a missing/empty manifest also
refuses. See docs/VENDOR.md.

Usage:
    python3 scripts/vendor_manifest.py            # write manifest
    python3 scripts/vendor_manifest.py --check    # verify only
    python3 scripts/vendor_manifest.py --web-dir path/to/web

Run it after vendoring or updating any bundle, review the diff,
and commit web/vendor-manifest.json with the bundles.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from qsc_swap.webapp import (  # noqa: E402
    VENDOR_MANIFEST_NAME, build_vendor_manifest, vendor_manifest_problems)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="verify the manifest instead of writing it")
    parser.add_argument("--web-dir", default=str(ROOT / "web"),
                        help="web root containing vendor/ (default: web/)")
    args = parser.parse_args(argv)
    web_dir = Path(args.web_dir)
    if args.check:
        problems = vendor_manifest_problems(web_dir, require=True)
        if problems:
            for problem in problems:
                print(f"vendor manifest: {problem}", file=sys.stderr)
            return 1
        manifest = build_vendor_manifest(web_dir)
        print(f"vendor manifest OK: {len(manifest['files'])} file(s) "
              f"pinned in {web_dir / VENDOR_MANIFEST_NAME}")
        return 0
    manifest = build_vendor_manifest(web_dir)
    if not manifest["files"]:
        print("vendor manifest: no files under "
              f"{web_dir / 'vendor'}; vendor the bundles first "
              "(see docs/VENDOR.md)", file=sys.stderr)
        return 1
    out = web_dir / VENDOR_MANIFEST_NAME
    out.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    print(f"wrote {out} ({len(manifest['files'])} file(s)); "
          "review and commit it with the bundles")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
