import json, re
from pathlib import Path
CFG=json.loads((Path(__file__).parents[1]/"config/networks.json").read_text())
HEX64=re.compile(r"^[0-9a-f]{64}$")
def test_mainnet_pins_present():
    m=CFG["mainnet"]
    assert m["eth_expected_chain_id"]==1 and m["require_htlc_codehash"]
    for tok in m["eth_tokens"].values():
        assert HEX64.match(tok["codehash"]) and HEX64.match(tok["htlc_codehash"])
    assert HEX64.match(m["qsc_expected_genesis_hash"])
def test_sepolia_pins_present():
    s=CFG["sepolia"]
    assert s["eth_expected_chain_id"]==11155111
    assert HEX64.match(s["eth_htlc_codehash"])
    for tok in s["eth_tokens"].values():
        assert HEX64.match(tok["codehash"])
