import pytest
from eth_abi import decode, encode
from eth_account import Account

from qsc_swap.config import load_config
from qsc_swap.crypto import generate_secret, eth_hashlock
from qsc_swap.eth_side import (
    ALLOWANCE, APPROVE, BALANCE_OF, CLAIM, CLAIM_GAS_LIMIT, DECIMALS,
    GARDEN_CLAIM_GAS_LIMIT, GARDEN_INITIATE, GARDEN_ORDERS,
    GARDEN_REDEEM, GARDEN_REDEEMED_TOPIC, GARDEN_REFUND, GARDEN_REFUNDED_TOPIC,
    GET_SWAP, LOCK_NATIVE, LOCK_TOKEN, REFUND,
    SETTLEMENT_GAS_BUFFER, EthHTLC, EthTxError, GardenHTLC,
    GardenRegistryError, approve_data, build_eth_htlc, garden_order_id,
    lock_native_data, selector)


def test_selectors_and_calldata_shape():
    assert len(selector(LOCK_NATIVE)) == 4
    assert selector(LOCK_NATIVE) != selector(CLAIM)
    assert selector(REFUND) != selector(GET_SWAP)


class FakeRpc(EthHTLC):
    def __init__(self, **kw):
        super().__init__("http://fake", "0x" + "1" * 40, 11155111, 1)
        self.calls = []
        self.swap_tuple = None
        self.allowance = 0
        self.allowance_error = False
        self.balance = 0

    def rpc(self, method, params):
        self.calls.append((method, params))
        if method == "eth_chainId":
            return hex(getattr(self, "reported_chain_id", 11155111))
        if method == "eth_getCode":
            return getattr(self, "contract_code", "0x60016000")
        if method == "eth_estimateGas":
            return "0x10000"
        if method == "eth_getTransactionCount":
            return "0x5"
        if method == "eth_gasPrice":
            return hex(10 ** 9)
        if method == "eth_sendRawTransaction":
            return "0x" + "ab" * 32
        if method == "eth_call":
            data = params[0].get("data", "")
            if data.startswith("0x" + selector(ALLOWANCE).hex()):
                if self.allowance_error:
                    raise RuntimeError("allowance read failed")
                return "0x" + encode(["uint256"], [self.allowance]).hex()
            if data.startswith("0x" + selector(BALANCE_OF).hex()):
                return "0x" + encode(["uint256"], [self.balance]).hex()
            if data.startswith("0x" + selector(DECIMALS).hex()):
                return "0x" + encode(
                    ["uint256"], [getattr(self, "decimals", 6)]).hex()
            return "0x" + encode(
                ["address", "address", "address", "uint256", "uint256",
                 "uint8", "bytes32"], self.swap_tuple).hex()
        if method == "eth_blockNumber":
            return "0x100"
        if method == "eth_getTransactionReceipt":
            return {"status": "0x1", "blockNumber": "0xff"}
        if method == "eth_getBlockByNumber":
            return {"number": params[0], "timestamp": hex(1900000000),
                    "transactions": []}
        if method == "eth_getTransactionByHash":
            return getattr(self, "tx_by_hash", None)
        raise AssertionError(method)


def _raw_tx_data(rpc):
    """Calldata of the last raw tx sent (no estimateGas involved)."""
    import rlp
    raw = [p[0] for m, p in rpc.calls
           if m == "eth_sendRawTransaction"][-1]
    fields = rlp.decode(bytes.fromhex(raw.removeprefix("0x"))[1:])
    return fields[7], int.from_bytes(fields[4], "big")


def _signed_sent(rpc, fn):
    """Run a write call and decode the raw tx it sent."""
    fn()
    raw = [p[0] for m, p in rpc.calls
           if m == "eth_sendRawTransaction"][-1]
    return raw


UNLIMITED_APPROVAL = (1 << 256) - 1


def _approve_amounts(rpc, token):
    """Amounts of every approve tx sent to ``token``, in order."""
    amounts = []
    for method, params in rpc.calls:
        if method != "eth_estimateGas":
            continue
        call = params[0]
        if call["to"].lower() != token.lower():
            continue
        data = bytes.fromhex(call["data"].removeprefix("0x"))
        assert data[:4] == selector(APPROVE)
        amounts.append(decode(["address", "uint256"], data[4:])[1])
    return amounts


def test_lock_native_encodes_and_signs():
    key = Account.from_key(b"\x11" * 32)
    rpc = FakeRpc()
    secret = generate_secret()
    h = "0x" + eth_hashlock(secret).hex()
    tx_hash = rpc.lock_native(key, h, "0x" + "2" * 40, 10 ** 15, 1900000000)
    assert tx_hash == "0x" + "ab" * 32
    estimate = [p[0] for m, p in rpc.calls
                if m == "eth_estimateGas"][0]
    data = bytes.fromhex(estimate["data"].removeprefix("0x"))
    assert data[:4] == selector(LOCK_NATIVE)
    hlock, recipient, timeout = decode(
        ["bytes32", "address", "uint256"], data[4:])
    assert hlock == eth_hashlock(secret)
    assert recipient.lower() == "0x" + "2" * 40
    assert timeout == 1900000000
    assert int(estimate["value"], 16) == 10 ** 15


def test_claim_encodes_preimage():
    key = Account.from_key(b"\x22" * 32)
    rpc = FakeRpc()
    secret = generate_secret()
    h = "0x" + eth_hashlock(secret).hex()
    rpc.claim(key, h, secret.hex())
    # H5: the preimage must not go to eth_estimateGas before broadcast.
    estimates = [p[0] for m, p in rpc.calls if m == "eth_estimateGas"]
    assert estimates == []
    data, gas = _raw_tx_data(rpc)
    assert gas == CLAIM_GAS_LIMIT
    assert data[:4] == selector(CLAIM)
    hlock, pre = decode(["bytes32", "bytes32"], data[4:])
    assert hlock == eth_hashlock(secret)
    assert pre == secret


def test_lock_token_approves_then_locks():
    key = Account.from_key(b"\x33" * 32)
    rpc = FakeRpc()
    rpc.allowance = 0
    token = "0x" + "5" * 40
    recipient = "0x" + "2" * 40
    secret = generate_secret()
    h = "0x" + eth_hashlock(secret).hex()
    rpc.lock_token(key, h, recipient, token, 25_000_000, 1900000000)
    estimates = [p[0] for m, p in rpc.calls if m == "eth_estimateGas"]
    assert len(estimates) == 2
    approve_call, lock_call = estimates
    assert approve_call["to"].lower() == token
    approve_raw = bytes.fromhex(approve_call["data"].removeprefix("0x"))
    assert approve_raw[:4] == selector(APPROVE)
    spender, amount = decode(["address", "uint256"], approve_raw[4:])
    assert spender.lower() == rpc.contract.lower()
    # Exact-amount approval for this lock only, never unlimited.
    assert amount == 25_000_000
    assert amount != UNLIMITED_APPROVAL
    assert lock_call["to"].lower() == rpc.contract.lower()
    lock_raw = bytes.fromhex(lock_call["data"].removeprefix("0x"))
    assert lock_raw[:4] == selector(LOCK_TOKEN)
    hlock, recip, tok, amt, timeout = decode(
        ["bytes32", "address", "address", "uint256", "uint256"],
        lock_raw[4:])
    assert hlock == eth_hashlock(secret)
    assert recip.lower() == recipient
    assert tok.lower() == token
    assert amt == 25_000_000 and timeout == 1900000000
    assert int(lock_call["value"], 16) == 0


def test_lock_token_resets_nonzero_allowance_for_usdt():
    key = Account.from_key(b"\x44" * 32)
    rpc = FakeRpc()
    rpc.allowance = 7
    token = "0x" + "6" * 40
    rpc.lock_token(key, "0x" + "ab" * 32, "0x" + "2" * 40, token,
                   10_000_000, 1900000000)
    approves = [p[0] for m, p in rpc.calls
                if m == "eth_estimateGas" and p[0]["to"].lower() == token]
    amounts = [decode(["address", "uint256"],
                      bytes.fromhex(c["data"].removeprefix("0x"))[4:])[1]
               for c in approves]
    assert amounts == [0, 10_000_000]
    assert UNLIMITED_APPROVAL not in amounts


def test_lock_request_for_token_has_approval_steps():
    rpc = FakeRpc()
    token = "0x" + "6" * 40
    owner = "0x" + "7" * 40
    secret = generate_secret()
    h = "0x" + eth_hashlock(secret).hex()
    req = rpc.lock_request(h, "0x" + "2" * 40, 10_000_000, 1900000000,
                           token=token, owner=owner)
    assert req["value"] == "0"
    assert req["token"].lower() == token
    assert len(req["approvals"]) == 1
    assert req["approvals"][0]["to"].lower() == token
    assert req["approvals"][0]["data"] == approve_data(
        rpc.contract, 10_000_000)
    assert req["approvals"][0]["data"] != approve_data(
        rpc.contract, UNLIMITED_APPROVAL)
    assert req["gas_limit"] == str(0x10000 + 100_000)
    rpc.allowance = 3
    req = rpc.lock_request(h, "0x" + "2" * 40, 10_000_000, 1900000000,
                           token=token, owner=owner)
    assert len(req["approvals"]) == 2
    assert req["approvals"][0]["data"] == approve_data(rpc.contract, 0)
    assert req["approvals"][1]["data"] == approve_data(
        rpc.contract, 10_000_000)
    # An existing allowance covering the lock needs no approve tx.
    rpc.allowance = 10_000_000
    req = rpc.lock_request(h, "0x" + "2" * 40, 10_000_000, 1900000000,
                           token=token, owner=owner)
    assert req["approvals"] == []


def test_lock_token_skips_approval_when_allowance_is_enough():
    key = Account.from_key(b"\x45" * 32)
    rpc = FakeRpc()
    rpc.allowance = 25_000_000
    token = "0x" + "6" * 40
    rpc.lock_token(key, "0x" + "ab" * 32, "0x" + "2" * 40, token,
                   25_000_000, 1900000000)
    estimates = [p[0] for m, p in rpc.calls if m == "eth_estimateGas"]
    assert len(estimates) == 1
    assert estimates[0]["to"].lower() == rpc.contract.lower()


def test_allowance_read_failure_fails_closed():
    """An unreadable allowance must not fall back to any approval."""
    key = Account.from_key(b"\x46" * 32)
    token = "0x" + "6" * 40
    rpc = FakeRpc()
    rpc.allowance_error = True
    with pytest.raises(RuntimeError, match="allowance"):
        rpc.lock_token(key, "0x" + "ab" * 32, "0x" + "2" * 40, token,
                       10_000_000, 1900000000)
    # Nothing was approved or locked.
    assert _approve_amounts(rpc, token) == []
    assert not [1 for m, _p in rpc.calls
                if m == "eth_sendRawTransaction"]
    with pytest.raises(RuntimeError, match="allowance"):
        rpc.lock_request("0x" + "ab" * 32, "0x" + "2" * 40, 10_000_000,
                         1900000000, token=token, owner=key.address)
    # Without an owner the allowance cannot be checked at all.
    with pytest.raises(ValueError, match="owner"):
        FakeRpc().lock_request("0x" + "ab" * 32, "0x" + "2" * 40,
                               10_000_000, 1900000000, token=token)


def test_lock_fee_bound_assumes_worst_case_on_allowance_failure():
    token = "0x" + "6" * 40
    owner = "0x" + "7" * 40
    rpc = FakeRpc()
    rpc.allowance = 0
    approve_only = rpc.lock_fee_upper_bound(token, owner, 10_000_000)
    rpc.allowance = 7  # reset to zero, then approve
    reset_and_approve = rpc.lock_fee_upper_bound(token, owner, 10_000_000)
    rpc.allowance_error = True
    unreadable = rpc.lock_fee_upper_bound(token, owner, 10_000_000)
    assert unreadable == reset_and_approve > approve_only


def test_claim_request_sets_settlement_gas_limit():
    rpc = FakeRpc()
    secret = generate_secret()
    h = "0x" + eth_hashlock(secret).hex()
    req = rpc.claim_request(h, secret.hex(), from_addr="0x" + "7" * 40)
    # Explicit gas, and no estimateGas call carrying the secret.
    assert req["gas_limit"] == str(CLAIM_GAS_LIMIT)
    assert not [1 for m, _p in rpc.calls if m == "eth_estimateGas"]
    ref = rpc.refund_request(h, from_addr="0x" + "7" * 40)
    assert ref["gas_limit"] == str(0x10000 + SETTLEMENT_GAS_BUFFER)


def test_eth_tx_error_keeps_hash_and_raw_on_timeout():
    class SlowRpc(FakeRpc):
        def wait_receipt(self, *args, **kwargs):
            raise TimeoutError("slow block")

    rpc = SlowRpc()
    key = Account.from_key(b"\x66" * 32)
    secret = generate_secret()
    h = "0x" + eth_hashlock(secret).hex()
    with pytest.raises(EthTxError) as info:
        rpc.claim(key, h, secret.hex())
    assert info.value.purpose == "claim"
    assert info.value.tx_hash == "0x" + "ab" * 32
    assert info.value.raw_hex and info.value.raw_hex.startswith("0x")
    # A lost send reply still carries the locally computed tx hash.

    class SendFailRpc(FakeRpc):
        def rpc(self, method, params):
            if method == "eth_sendRawTransaction":
                raise RuntimeError("read timeout")
            return super().rpc(method, params)

    rpc2 = SendFailRpc()
    with pytest.raises(EthTxError) as info:
        rpc2.lock_native(key, h, "0x" + "2" * 40, 10 ** 15, 1900000000)
    assert info.value.purpose == "lock"
    assert info.value.tx_hash and info.value.tx_hash.startswith("0x")
    assert info.value.raw_hex and info.value.raw_hex.startswith("0x")


def test_find_lock_tx_scans_recent_blocks():
    class ScanRpc(FakeRpc):
        def rpc(self, method, params):
            if method == "eth_getBlockByNumber":
                number = int(params[0], 16)
                txs = []
                if number == 0xfe:
                    txs = [
                        {"to": "0x" + "9" * 40, "input": "0x",
                         "hash": "0x" + "01" * 32},
                        {"to": self.contract,
                         "input": "0x" + selector(LOCK_TOKEN).hex()
                         + "ab" * 32 + "00" * 64,
                         "hash": "0x" + "02" * 32},
                    ]
                return {"transactions": txs}
            return super().rpc(method, params)

    rpc = ScanRpc()
    assert rpc.find_lock_tx("0x" + "ab" * 32, scan_blocks=10) == \
        "0x" + "02" * 32
    assert rpc.find_lock_tx("0x" + "cd" * 32, scan_blocks=10) is None
    assert rpc.find_lock_tx("0x" + "ab" * 32, scan_blocks=1) is None


def test_get_swap_decodes_status():
    secret = generate_secret()
    rpc = FakeRpc()
    rpc.swap_tuple = ("0x" + "3" * 40, "0x" + "4" * 40, "0x" + "0" * 40,
                      10 ** 15, 1900000000, 2, eth_hashlock(secret))
    swap = rpc.get_swap("0x" + eth_hashlock(secret).hex())
    assert swap.status == "claimed"
    assert swap.amount == 10 ** 15
    assert swap.timeout == 1900000000
    assert swap.preimage == "0x" + eth_hashlock(secret).hex()


GTOKEN = "0x" + "6" * 40
GHTLC = "0x" + "9" * 40
GOWNER = "0x" + "7" * 40
GREDEEMER = "0x" + "2" * 40


class FakeGardenRpc(GardenHTLC):
    def __init__(self, registry_path=None):
        super().__init__("http://fake", 1, {GTOKEN: GHTLC}, 1,
                         registry_path=registry_path)
        self.calls = []
        self.order_tuple = ("0x" + "0" * 40, "0x" + "0" * 40, 0, 0, 0, 0)
        self.logs = []
        self.refund_logs = []
        self.allowance = 0
        self.allowance_error = False
        self.block = 100
        self.block_ts = 1900000000
        self.full_block = None

    def rpc(self, method, params):
        self.calls.append((method, params))
        if method == "eth_chainId":
            return hex(getattr(self, "reported_chain_id", 1))
        if method == "eth_getCode":
            return getattr(self, "contract_code", "0x60016000")
        if method == "eth_estimateGas":
            return "0x10000"
        if method == "eth_getTransactionCount":
            return "0x1"
        if method == "eth_gasPrice":
            return hex(10 ** 9)
        if method == "eth_sendRawTransaction":
            return "0x" + "ab" * 32
        if method == "eth_blockNumber":
            return hex(self.block)
        if method == "eth_getBlockByNumber":
            if len(params) > 1 and params[1] is True and self.full_block:
                return self.full_block
            return {"number": hex(self.block),
                    "timestamp": hex(self.block_ts)}
        if method == "eth_getTransactionReceipt":
            return {"status": "0x1", "blockNumber": hex(self.block)}
        if method == "eth_getTransactionByHash":
            return getattr(self, "tx_by_hash", None)
        if method == "eth_getLogs":
            topics = (params[0] or {}).get("topics") or []
            if topics and topics[0] == GARDEN_REFUNDED_TOPIC:
                return self.refund_logs
            return self.logs
        if method == "eth_call":
            data = params[0].get("data", "")
            if data.startswith("0x" + selector(ALLOWANCE).hex()):
                if self.allowance_error:
                    raise RuntimeError("allowance read failed")
                return "0x" + encode(
                    ["uint256"], [self.allowance]).hex()
            if data.startswith("0x" + selector(DECIMALS).hex()):
                return "0x" + encode(
                    ["uint256"], [getattr(self, "decimals", 6)]).hex()
            if data.startswith("0x" + selector(GARDEN_ORDERS).hex()):
                return "0x" + encode(
                    ["address", "address", "uint256", "uint256",
                     "uint256", "uint256"], self.order_tuple).hex()
            raise AssertionError(data[:10])
        raise AssertionError(method)


def test_mainnet_uses_garden_adapter(tmp_path):
    cfg = load_config("mainnet")
    assert cfg.eth_adapter == "garden"
    assert cfg.eth_tokens["USDC"].htlc.lower() == \
        "0x5fa58e4e89c85b8d678ade970bd6afd4311af17e"
    assert cfg.eth_tokens["USDT"].htlc.lower() == \
        "0xcf5e5e28848cfe779f7fb711c57857cb3b144a19"
    eth = build_eth_htlc(cfg, tmp_path)
    assert isinstance(eth, GardenHTLC)
    assert eth._htlc_for(cfg.eth_tokens["USDC"].address) == \
        "0x5fA58e4E89c85B8d678Ade970bD6afD4311aF17E"
    assert eth._htlc_for(cfg.eth_tokens["USDT"].address) == \
        "0xCF5E5e28848cFe779f7Fb711C57857Cb3b144A19"


def test_garden_lock_request_approves_and_registers(tmp_path):
    rpc = FakeGardenRpc(tmp_path / "eth_orders.json")
    secret = generate_secret()
    h = eth_hashlock(secret).hex()
    req = rpc.lock_request(h, GREDEEMER, 10_000_000, rpc.block_ts + 7200,
                           token=GTOKEN, owner=GOWNER)
    entry = rpc.orders[h]
    assert entry["timelock_blocks"] == 600
    assert entry["order_id"] == garden_order_id(
        1, h, GOWNER, GREDEEMER, 600, 10_000_000, GHTLC)
    assert req["to"].lower() == GHTLC.lower()
    assert req["token"].lower() == GTOKEN.lower()
    assert len(req["approvals"]) == 1
    assert req["approvals"][0]["to"].lower() == GTOKEN.lower()
    assert req["approvals"][0]["data"] == approve_data(GHTLC, 10_000_000)
    assert req["approvals"][0]["data"] != approve_data(
        GHTLC, UNLIMITED_APPROVAL)
    init = bytes.fromhex(req["data"].removeprefix("0x"))
    assert init[:4] == selector(GARDEN_INITIATE)
    redeemer, blocks, amount, secret_hash = decode(
        ["address", "uint256", "uint256", "bytes32"], init[4:])
    assert redeemer.lower() == GREDEEMER.lower()
    assert blocks == 600
    assert amount == 10_000_000
    assert secret_hash == eth_hashlock(secret)
    rpc.allowance = 5
    req = rpc.lock_request("0x" + "cd" * 32, GREDEEMER, 10_000_000,
                           rpc.block_ts + 7200, token=GTOKEN, owner=GOWNER)
    assert len(req["approvals"]) == 2
    assert req["approvals"][0]["data"] == approve_data(GHTLC, 0)
    assert req["approvals"][1]["data"] == approve_data(GHTLC, 10_000_000)
    reloaded = GardenHTLC("http://fake", 1, {GTOKEN: GHTLC}, 1,
                          registry_path=tmp_path / "eth_orders.json")
    assert reloaded._entry(h)["order_id"] == entry["order_id"]


def test_garden_lock_token_approves_exact_amount():
    key = Account.from_key(b"\x47" * 32)
    rpc = FakeGardenRpc()
    rpc.allowance = 5  # too small and nonzero: reset, then exact approve
    secret = generate_secret()
    h = eth_hashlock(secret).hex()
    rpc.lock_token(key, h, GREDEEMER, GTOKEN, 10_000_000,
                   rpc.block_ts + 7200)
    amounts = _approve_amounts(rpc, GTOKEN)
    assert amounts == [0, 10_000_000]
    assert UNLIMITED_APPROVAL not in amounts
    estimates = [p[0] for m, p in rpc.calls if m == "eth_estimateGas"]
    spender = decode(
        ["address", "uint256"],
        bytes.fromhex(estimates[-2]["data"].removeprefix("0x"))[4:])[0]
    assert spender.lower() == GHTLC.lower()
    assert estimates[-1]["to"].lower() == GHTLC.lower()
    # An allowance already covering the lock skips the approve entirely.
    rpc = FakeGardenRpc()
    rpc.allowance = 10_000_000
    rpc.lock_token(key, h, GREDEEMER, GTOKEN, 10_000_000,
                   rpc.block_ts + 7200)
    assert _approve_amounts(rpc, GTOKEN) == []


def test_garden_allowance_read_failure_fails_closed():
    """An unreadable allowance approves nothing and registers no order."""
    key = Account.from_key(b"\x48" * 32)
    rpc = FakeGardenRpc()
    rpc.allowance_error = True
    h = "0x" + "ab" * 32
    with pytest.raises(RuntimeError, match="allowance"):
        rpc.lock_token(key, h, GREDEEMER, GTOKEN, 10_000_000,
                       rpc.block_ts + 7200)
    assert _approve_amounts(rpc, GTOKEN) == []
    assert not [1 for m, _p in rpc.calls
                if m == "eth_sendRawTransaction"]
    assert rpc.orders == {}
    with pytest.raises(RuntimeError, match="allowance"):
        rpc.lock_request(h, GREDEEMER, 10_000_000, rpc.block_ts + 7200,
                         token=GTOKEN, owner=GOWNER)
    assert rpc.orders == {}


def test_garden_get_swap_decodes_open_claimed_refunded():
    rpc = FakeGardenRpc()
    secret = generate_secret()
    h = eth_hashlock(secret).hex()
    rpc.lock_request(h, GREDEEMER, 10_000_000, rpc.block_ts + 7200,
                     token=GTOKEN, owner=GOWNER)
    rpc.order_tuple = (GOWNER, GREDEEMER, 200, 600, 10_000_000, 0)
    swap = rpc.get_swap(h)
    assert swap.status == "open"
    assert swap.initiator.lower() == GOWNER.lower()
    assert swap.recipient.lower() == GREDEEMER.lower()
    assert swap.token.lower() == GTOKEN.lower()
    assert swap.amount == 10_000_000
    # M8: anchored to the initiated block, not now + remaining.
    assert swap.timeout == rpc.block_ts + 600 * 12
    assert swap.deadline_block == 800
    assert swap.timelock_blocks == 600
    rpc.order_tuple = (GOWNER, GREDEEMER, 200, 600, 10_000_000, 250)
    rpc.logs = [{"data": "0x" + encode(["bytes"], [secret]).hex()}]
    swap = rpc.get_swap(h)
    assert swap.status == "claimed"
    assert swap.preimage == "0x" + secret.hex()
    # No Redeemed or Refunded log: fail closed with an unknown status.
    rpc.logs = []
    swap = rpc.get_swap(h)
    assert swap.status == "unknown"
    # A Refunded log makes the order refunded.
    rpc.logs = []
    rpc.refund_logs = [{"topics": []}]
    swap = rpc.get_swap(h)
    assert swap.status == "refunded"
    assert rpc.get_swap("0x" + "cd" * 32).status == "none"


def test_garden_find_lock_tx_looks_in_initiate_block():
    rpc = FakeGardenRpc()
    secret = generate_secret()
    h = eth_hashlock(secret).hex()
    rpc.lock_request(h, GREDEEMER, 10_000_000, rpc.block_ts + 7200,
                     token=GTOKEN, owner=GOWNER)
    rpc.order_tuple = (GOWNER, GREDEEMER, 200, 600, 10_000_000, 0)
    rpc.full_block = {
        "number": hex(200),
        "transactions": [
            {"to": GTOKEN, "from": GOWNER, "input": "0x",
             "hash": "0x" + "01" * 32},
            {"to": GHTLC, "from": GOWNER,
             "input": "0x" + selector(GARDEN_INITIATE).hex() + "00" * 10,
             "hash": "0x" + "02" * 32},
        ],
    }
    assert rpc.find_lock_tx(h) == "0x" + "02" * 32
    rpc.full_block = {"number": hex(200), "transactions": []}
    assert rpc.find_lock_tx(h) is None
    assert rpc.find_lock_tx("0x" + "ee" * 32) is None


def test_garden_claim_and_refund_guards_and_calldata():
    rpc = FakeGardenRpc()
    key = Account.from_key(b"\x55" * 32)
    secret = generate_secret()
    h = eth_hashlock(secret).hex()
    rpc.lock_request(h, GREDEEMER, 10_000_000, rpc.block_ts + 7200,
                     token=GTOKEN, owner=key.address)
    order_id = rpc.orders[h]["order_id"]
    rpc.order_tuple = (key.address, GREDEEMER, 200, 600, 10_000_000, 0)
    rpc.block = 700
    estimates_before = len(
        [1 for m, _p in rpc.calls if m == "eth_estimateGas"])
    rpc.claim(key, h, secret.hex())
    # H5: redeem uses explicit gas; no estimateGas with the secret.
    assert len([1 for m, _p in rpc.calls
                if m == "eth_estimateGas"]) == estimates_before
    data, gas = _raw_tx_data(rpc)
    assert gas == GARDEN_CLAIM_GAS_LIMIT
    assert data[:4] == selector(GARDEN_REDEEM)
    oid, pre = decode(["bytes32", "bytes"], data[4:])
    assert oid.hex() == order_id
    assert pre == secret
    rpc.block = 801
    try:
        rpc.claim(key, h, secret.hex())
        raise AssertionError("claim after deadline must fail")
    except RuntimeError as exc:
        assert "timed out" in str(exc)
    rpc.block = 800
    try:
        rpc.refund(key, h)
        raise AssertionError("refund at deadline must fail")
    except RuntimeError as exc:
        assert "not reached" in str(exc)
    rpc.block = 801
    rpc.refund(key, h)
    est = [p[0] for m, p in rpc.calls if m == "eth_estimateGas"][-1]
    assert est["to"].lower() == GHTLC.lower()
    data = bytes.fromhex(est["data"].removeprefix("0x"))
    assert data[:4] == selector(GARDEN_REFUND)
    assert decode(["bytes32"], data[4:])[0].hex() == order_id
    req = rpc.refund_request(h, from_addr=key.address)
    assert req["to"].lower() == GHTLC.lower()
    assert req["gas_limit"] == str(0x10000 + SETTLEMENT_GAS_BUFFER)


# ---- H1: confirmation depth on open locks -----------------------------

class DepthRpc(FakeRpc):
    """FakeRpc with a controllable head, lock tx and historical state."""

    def __init__(self, confirmations=6):
        super().__init__()
        self.confirmations = confirmations
        self.head = 0x100
        self.lock_block = None
        self.historical_tuple = None
        self.lock_tx_data = None

    def rpc(self, method, params):
        if method == "eth_blockNumber":
            self.calls.append((method, params))
            return hex(self.head)
        if method == "eth_getTransactionByHash":
            self.calls.append((method, params))
            return {"to": self.contract, "input": self.lock_tx_data,
                    "blockNumber": (hex(self.lock_block)
                                    if self.lock_block is not None else None)}
        if method == "eth_call" and params[1] != "latest" \
                and self.historical_tuple is not None:
            self.calls.append((method, params))
            return "0x" + encode(
                ["address", "address", "address", "uint256", "uint256",
                 "uint8", "bytes32"], self.historical_tuple).hex()
        if method == "eth_getBlockByNumber":
            self.calls.append((method, params))
            return {"transactions": []}
        return super().rpc(method, params)


def _open_tuple(secret):
    return ("0x" + "3" * 40, "0x" + "4" * 40, "0x" + "0" * 40,
            10 ** 15, 1900000000, 1, eth_hashlock(secret))


def test_get_swap_open_lock_pending_until_confirmation_depth():
    secret = generate_secret()
    h = "0x" + eth_hashlock(secret).hex()
    rpc = DepthRpc(confirmations=6)
    rpc.swap_tuple = _open_tuple(secret)
    rpc.lock_tx_data = lock_native_data(h, "0x" + "4" * 40, 1900000000)
    rpc.lock_block = rpc.head - 2  # 3 confirmations
    swap = rpc.get_swap(h, lock_tx="0x" + "ab" * 32)
    assert swap.status == "pending"
    assert swap.confirmations == 3
    rpc.lock_block = rpc.head - 5  # 6 confirmations
    swap = rpc.get_swap(h, lock_tx="0x" + "ab" * 32)
    assert swap.status == "open"
    assert swap.confirmations == 6
    # An unrelated tx cannot fake depth for this lock.
    rpc.lock_tx_data = lock_native_data(
        "0x" + "cd" * 32, "0x" + "4" * 40, 1900000000)
    with pytest.raises(RuntimeError, match="does not match"):
        rpc.get_swap(h, lock_tx="0x" + "ab" * 32)


def test_get_swap_depth_proven_at_confirmed_height_without_lock_tx():
    secret = generate_secret()
    h = "0x" + eth_hashlock(secret).hex()
    rpc = DepthRpc(confirmations=6)
    rpc.swap_tuple = _open_tuple(secret)
    # Already open at head-(6-1): deep enough, no block scan needed.
    rpc.historical_tuple = _open_tuple(secret)
    swap = rpc.get_swap(h)
    assert swap.status == "open"
    assert swap.confirmations >= 6
    assert not [1 for m, _p in rpc.calls if m == "eth_getBlockByNumber"]
    # Not open at the confirmed height and lock tx not found: pending.
    rpc.historical_tuple = ("0x" + "0" * 40, "0x" + "0" * 40,
                            "0x" + "0" * 40, 0, 0, 0, b"\x00" * 32)
    swap = rpc.get_swap(h)
    assert swap.status == "pending"


def test_garden_get_swap_pending_until_confirmation_depth():
    rpc = FakeGardenRpc()
    rpc.confirmations = 32
    secret = generate_secret()
    h = eth_hashlock(secret).hex()
    rpc.lock_request(h, GREDEEMER, 10_000_000, rpc.block_ts + 7200,
                     token=GTOKEN, owner=GOWNER)
    rpc.order_tuple = (GOWNER, GREDEEMER, 200, 600, 10_000_000, 0)
    rpc.block = 230  # 31 confirmations
    swap = rpc.get_swap(h)
    assert swap.status == "pending"
    assert swap.confirmations == 31
    rpc.block = 231  # 32 confirmations
    swap = rpc.get_swap(h)
    assert swap.status == "open"
    assert swap.confirmations == 32


# ---- H2: Garden registry durability -----------------------------------

def test_garden_registry_corrupt_fails_closed_and_preserves_copy(tmp_path):
    path = tmp_path / "eth_orders.json"
    path.write_text("{not json")
    with pytest.raises(GardenRegistryError, match="corrupt"):
        GardenHTLC("http://fake", 1, {GTOKEN: GHTLC}, 1,
                   registry_path=path)
    # Original untouched, corrupt copy preserved for manual recovery.
    assert path.read_text() == "{not json"
    preserved = tmp_path / "eth_orders.json.corrupt"
    assert preserved.read_text() == "{not json"
    # Valid JSON with the wrong shape is corrupt too, never silently {}.
    path.write_text('["not", "a", "registry"]')
    with pytest.raises(GardenRegistryError, match="corrupt"):
        GardenHTLC("http://fake", 1, {GTOKEN: GHTLC}, 1,
                   registry_path=path)
    path.write_text('{"abc": {"order_id": "x"}}')  # missing fields
    with pytest.raises(GardenRegistryError, match="corrupt"):
        GardenHTLC("http://fake", 1, {GTOKEN: GHTLC}, 1,
                   registry_path=path)


def test_garden_registry_atomic_0600_and_concurrent_registers(tmp_path):
    import json as json_module
    import os as os_module
    import stat
    import threading
    path = tmp_path / "eth_orders.json"
    rpc = FakeGardenRpc(path)
    hashes = ["%064x" % i for i in range(1, 17)]

    def register(h):
        rpc._register(h, GTOKEN, GHTLC, GOWNER, GREDEEMER, 1000, 600)

    threads = [threading.Thread(target=register, args=(h,))
               for h in hashes]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    data = json_module.loads(path.read_text())
    assert sorted(data) == sorted(hashes)
    assert stat.S_IMODE(os_module.stat(path).st_mode) == 0o600
    assert not list(tmp_path.glob("*.tmp"))
    reloaded = GardenHTLC("http://fake", 1, {GTOKEN: GHTLC}, 1,
                          registry_path=path)
    assert sorted(reloaded.orders) == sorted(hashes)


def test_garden_registry_two_instances_do_not_overwrite_each_other(tmp_path):
    import json as json_module
    path = tmp_path / "eth_orders.json"
    a = FakeGardenRpc(path)
    b = FakeGardenRpc(path)
    ha, hb = "aa" * 32, "bb" * 32
    a._register(ha, GTOKEN, GHTLC, GOWNER, GREDEEMER, 1000, 600)
    b._register(hb, GTOKEN, GHTLC, GOWNER, GREDEEMER, 2000, 600)
    data = json_module.loads(path.read_text())
    assert ha in data and hb in data


# ---- H4: receipt waits do not block other settlements ------------------

def test_eth_wait_receipt_does_not_block_other_sends():
    import threading
    import rlp

    class BlockingRpc(FakeRpc):
        def __init__(self):
            super().__init__()
            self.wait_started = threading.Event()
            self.release_wait = threading.Event()
            self.waits = 0

        def wait_receipt(self, txhash_hex, timeout=1200.0, poll=1.0,
                         confirmations=None):
            self.waits += 1
            if self.waits == 1:
                self.wait_started.set()
                assert self.release_wait.wait(timeout=10)
            return {"status": "0x1", "blockNumber": "0xff"}

    rpc = BlockingRpc()
    key = Account.from_key(b"\x77" * 32)
    secret = generate_secret()
    h = "0x" + eth_hashlock(secret).hex()
    errors = []

    def first_claim():
        try:
            rpc.claim(key, h, secret.hex())
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    thread = threading.Thread(target=first_claim)
    thread.start()
    assert rpc.wait_started.wait(timeout=10)
    # While the first claim waits for its receipt, a refund from the same
    # key must still send (previously _send_lock blocked it for the whole
    # wait) and must get the next nonce, not collide.
    rpc.refund(key, h)
    rpc.release_wait.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert errors == []
    raws = [p[0] for m, p in rpc.calls if m == "eth_sendRawTransaction"]
    assert len(raws) == 2
    nonces = []
    for raw in raws:
        fields = rlp.decode(bytes.fromhex(raw.removeprefix("0x"))[1:])
        nonces.append(int.from_bytes(fields[1], "big") if fields[1] else 0)
    assert nonces == [5, 6]  # pending count was 5 for both reads
