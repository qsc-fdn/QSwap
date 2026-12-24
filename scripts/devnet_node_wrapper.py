"""Start QSC_node's Tutorial/devnet.py with a pre-fork claim workaround.

Current QSC_node calls ``timelock.secret_hash(secret, height=None)`` from
``ClaimTimelockTransaction._validate_extended`` for a version-1 (pre-fork)
claim. ``secret_hash`` now requires an explicit height or version, so it
raises ``ValueError`` and the node drops every pre-fork claim. A fresh devnet
starts below ``KECCAK512_ACTIVATION_HEIGHT`` (3200), so no claim can land.

This launcher treats ``height=None, version=None`` as version 1 (the pre-fork
SHA-256 rule the node means to use) while it runs devnet.py. Remove it once
QSC_node passes the version/height at that call.

Usage: python devnet_node_wrapper.py <path/to/QSC_node/Tutorial/devnet.py> [args]
"""
from __future__ import annotations

import runpy
import sys
from pathlib import Path


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("usage: devnet_node_wrapper.py <devnet.py> [args]")
    devnet_py = Path(sys.argv[1]).resolve()
    node_src = devnet_py.parents[1] / "src"
    if str(node_src) not in sys.path:
        sys.path.insert(0, str(node_src))

    from qsc.core import timelock

    original = timelock.secret_hash

    def patched(secret, height=None, version=None):
        if height is None and version is None:
            version = 1
        return original(secret, height=height, version=version)

    timelock.secret_hash = patched

    sys.argv = [str(devnet_py), *sys.argv[2:]]
    runpy.run_path(str(devnet_py), run_name="__main__")


if __name__ == "__main__":
    main()
