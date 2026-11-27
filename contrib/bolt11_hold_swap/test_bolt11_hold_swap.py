import io
import json
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from electrum import bitcoin
from electrum.bitcoin import script_to_p2wsh
from electrum.crypto import sha256
from electrum.storage import WalletStorage
from electrum.submarine_swaps import _construct_swap_scriptcode
from electrum.transaction import Transaction
from electrum.wallet import Wallet
from electrum.wallet_db import WalletDB
from electrum_ecc import ECPrivkey

import bolt11_hold_swap as swap_script
import bolt11_hold_watcher as watcher


PREIMAGE = bytes(range(32))
PAYMENT_HASH = sha256(PREIMAGE)
CLAIM_PUBKEY = ECPrivkey(bytes([7]) * 32).get_public_key_bytes(compressed=True)
REFUND_PRIVKEY = bytes([9]) * 32
REFUND_PUBKEY = ECPrivkey(REFUND_PRIVKEY).get_public_key_bytes(compressed=True)
REDEEM_SCRIPT = _construct_swap_scriptcode(
    payment_hash=PAYMENT_HASH,
    locktime=600,
    refund_pubkey=REFUND_PUBKEY,
    claim_pubkey=CLAIM_PUBKEY,
)
LOCKUP_ADDRESS = script_to_p2wsh(REDEEM_SCRIPT)
AMOUNT_SAT = 9_900
ONCHAIN_AMOUNT_SAT = 10_050
ONCHAIN_BALANCE_SAT = 50_000
MINT_SETTLE_MARGIN = 22
LOCKTIME = 600
HEIGHT = 500
SETTLE_DEADLINE = 900
FUNDING_TXID = "ff" * 32
CLAIM_TXID = "cc" * 32
DUST_TXID = "ab" * 32
OTHER_TXID = "11" * 32
REFUND_TXID = "dd" * 32
SELF_REFUND_TXID = "ee" * 32
AUTO_SETTLE_MINT_INFO = {
    "nuts": {"4": {"methods": [
        {"method": "bolt11", "unit": "sat", "options": {"description": True}},
        {"method": "bolt11_hold", "unit": "sat", "options": {
            "auto_settle_onchain": True, "settle_margin_blocks": MINT_SETTLE_MARGIN}},
    ]}},
}
NO_AUTO_SETTLE_MINT_INFO = {
    "nuts": {"4": {"methods": [
        {"method": "bolt11_hold", "unit": "sat", "options": {"auto_settle_onchain": False}},
    ]}},
}


class FakePrevout:

    def __init__(self, txid, out_idx):
        self.txid = bytes.fromhex(txid)
        self.out_idx = out_idx


class FakeInput:

    def __init__(self, witness=(), prevout=None):
        self._witness = list(witness)
        self.prevout = prevout

    def witness_elements(self):
        return self._witness


class FakeOutput:

    def __init__(self, address):
        self.address = address


class FakeTx:

    def __init__(self, txid, inputs=(), outputs=()):
        self._txid = txid
        self._inputs = list(inputs)
        self._outputs = list(outputs)

    def txid(self):
        return self._txid

    def inputs(self):
        return self._inputs

    def outputs(self):
        return self._outputs

    def is_complete(self):
        return True


def make_swap():
    return swap_script.make_swap(
        payment_hash=PAYMENT_HASH,
        refund_privkey=REFUND_PRIVKEY,
        redeem_script=REDEEM_SCRIPT,
        locktime=LOCKTIME,
        lockup_address=LOCKUP_ADDRESS,
    )


def claim_tx():
    return FakeTx(CLAIM_TXID, [
        FakeInput([b"sig", PREIMAGE, b"script"], FakePrevout(FUNDING_TXID, 0)),
    ])


def dust_tx():
    return FakeTx(DUST_TXID, [
        FakeInput([], FakePrevout(OTHER_TXID, 1)),
    ])


def recovery_document(**overrides):
    recovery = {
        "payment_hash": PAYMENT_HASH.hex(),
        "refund_privkey": REFUND_PRIVKEY.hex(),
        "redeem_script": REDEEM_SCRIPT.hex(),
        "lockup_address": LOCKUP_ADDRESS,
        "locktime": LOCKTIME,
        "settle_deadline": SETTLE_DEADLINE,
        "funding_txid": FUNDING_TXID,
        "funding_vout": 0,
        "onchain_amount_sat": ONCHAIN_AMOUNT_SAT,
        "lightning_amount_sat": AMOUNT_SAT,
        "quote": "quote-1",
        "mint_url": "http://127.0.0.1:3338",
    }
    recovery.update(overrides)
    return recovery


class SwapConditionTests(unittest.TestCase):

    def test_accepts_deadline_above_both_margins(self):
        swap_script.check_swap_conditions(
            settle_deadline=SETTLE_DEADLINE, locktime=LOCKTIME, current_height=HEIGHT, tip_is_stale=False)

    def test_rejects_stale_tip(self):
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.check_swap_conditions(
                settle_deadline=SETTLE_DEADLINE, locktime=LOCKTIME, current_height=HEIGHT, tip_is_stale=True)

    def test_rejects_locktime_too_close(self):
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.check_swap_conditions(
                settle_deadline=SETTLE_DEADLINE, locktime=LOCKTIME, current_height=550, tip_is_stale=False)

    def test_rejects_locktime_too_far(self):
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.check_swap_conditions(
                settle_deadline=SETTLE_DEADLINE, locktime=LOCKTIME, current_height=450, tip_is_stale=False)

    def test_rejects_deadline_too_close_to_locktime(self):
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.check_swap_conditions(
                settle_deadline=610, locktime=LOCKTIME, current_height=HEIGHT, tip_is_stale=False)

    def test_rejects_deadline_too_close_to_current_height(self):
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.check_swap_conditions(
                settle_deadline=510, locktime=560, current_height=HEIGHT, tip_is_stale=False)

    def test_rejects_missing_deadline(self):
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.check_swap_conditions(
                settle_deadline=None, locktime=LOCKTIME, current_height=HEIGHT, tip_is_stale=False)

    def test_rejects_deadline_that_is_not_an_integer(self):
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.check_swap_conditions(
                settle_deadline="900", locktime=LOCKTIME, current_height=HEIGHT, tip_is_stale=False)


class CostTests(unittest.TestCase):

    PAIRS = {
        "pairs": {
            "BTC/BTC": {
                "fees": {"percentage": 0.5, "minerFees": {"baseAsset": {"mining_fee": 100}}},
                "limits": {"minimal": 100, "max_reverse_amount": 100_000},
            },
        },
    }

    def test_expected_onchain_amount_matches_fee_formula(self):
        expected = swap_script.expected_onchain_amount(amount_sat=AMOUNT_SAT, pairs=self.PAIRS)
        self.assertEqual(10_050, expected)

    def test_rejects_amount_outside_limits(self):
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.expected_onchain_amount(amount_sat=10, pairs=self.PAIRS)

    def test_rejects_malformed_pairs(self):
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.expected_onchain_amount(amount_sat=AMOUNT_SAT, pairs={})

    def test_small_swaps_are_exempt_from_the_cost_check(self):
        swap_script.check_swap_costs(incoming_sat=100, outgoing_sat=9_000)

    def test_rejects_insane_relative_cost(self):
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.check_swap_costs(incoming_sat=20_000, outgoing_sat=30_000)

    def test_rejects_insane_absolute_cost(self):
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.check_swap_costs(incoming_sat=10_000_000, outgoing_sat=12_000_000)

    def test_accepts_a_normal_cost(self):
        swap_script.check_swap_costs(incoming_sat=AMOUNT_SAT, outgoing_sat=ONCHAIN_AMOUNT_SAT)


class PreimageTests(unittest.TestCase):

    def test_extracts_preimage_from_claim_tx(self):
        self.assertEqual(PREIMAGE, swap_script.extract_preimage(make_swap(), claim_tx()))

    def test_skips_inputs_without_matching_preimage(self):
        claim = FakeTx(CLAIM_TXID, [
            FakeInput([b"sig", bytes(32), b"script"], FakePrevout(FUNDING_TXID, 0)),
            FakeInput([b"sig", PREIMAGE, b"script"], FakePrevout(FUNDING_TXID, 0)),
        ])
        self.assertEqual(PREIMAGE, swap_script.extract_preimage(make_swap(), claim))

    def test_rejects_claim_tx_without_preimage(self):
        claim = FakeTx(CLAIM_TXID, [
            FakeInput([b"sig", bytes(32), b"script"], FakePrevout(FUNDING_TXID, 0)),
        ])
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.extract_preimage(make_swap(), claim)


class MintInfoTests(unittest.TestCase):

    def test_reads_the_advertised_auto_settle_option(self):
        self.assertTrue(swap_script.mint_advertises_auto_settle(AUTO_SETTLE_MINT_INFO))
        swap_script.require_mint_auto_settle(AUTO_SETTLE_MINT_INFO)

    def test_refuses_a_mint_that_does_not_advertise_auto_settle(self):
        for mint_info in (
                NO_AUTO_SETTLE_MINT_INFO,
                {"nuts": {"4": {"methods": [{"method": "bolt11_hold", "unit": "sat"}]}}},
                {"nuts": {"4": {"methods": [{"method": "bolt11", "options": {"description": True}}]}}},
                {"nuts": {}},
                {},
                None):
            self.assertFalse(swap_script.mint_advertises_auto_settle(mint_info), mint_info)
            with self.assertRaises(swap_script.SwapAbort):
                swap_script.require_mint_auto_settle(mint_info)


    def test_reads_the_advertised_settle_margin(self):
        self.assertEqual(MINT_SETTLE_MARGIN, swap_script.mint_settle_margin(AUTO_SETTLE_MINT_INFO))
        self.assertIsNone(swap_script.mint_settle_margin(NO_AUTO_SETTLE_MINT_INFO))
        self.assertIsNone(swap_script.mint_settle_margin(None))
        self.assertIsNone(swap_script.mint_settle_margin(
            {"nuts": {"4": {"methods": [
                {"method": "bolt11_hold", "options": {"settle_margin_blocks": "22"}}]}}}))


class MockServer:

    def __init__(self, *, pairs, onchain_amount_sat=ONCHAIN_AMOUNT_SAT):
        self.pairs = pairs
        self.onchain_amount_sat = onchain_amount_sat
        self.refund_pubkey = None
        self.calls = []

    def send(self, method, data):
        self.calls.append(method)
        if method == "getpairs":
            return self.pairs
        if method != "createnormalswap":
            return {}
        self.refund_pubkey = bytes.fromhex(data["refundPublicKey"])
        redeem_script = _construct_swap_scriptcode(
            payment_hash=PAYMENT_HASH,
            locktime=LOCKTIME,
            refund_pubkey=self.refund_pubkey,
            claim_pubkey=CLAIM_PUBKEY,
        )
        return {
            "preimageHash": PAYMENT_HASH.hex(),
            "redeemScript": redeem_script.hex(),
            "timeoutBlockHeight": LOCKTIME,
            "expectedAmount": self.onchain_amount_sat,
            "address": script_to_p2wsh(redeem_script),
        }


class MockCli:

    def __init__(self, *, settle_deadline=SETTLE_DEADLINE, settle_failures=0, on_settle_failure=None):
        self.settle_deadline = settle_deadline
        self.settle_failures = settle_failures
        self.on_settle_failure = on_settle_failure
        self.mint_url = "http://127.0.0.1:3338"
        self.ecash_sat = 0
        self.calls = []

    def quote(self, payment_hash, amount_sat, lockup_script=None):
        self.calls.append("quote")
        assert payment_hash == PAYMENT_HASH
        assert amount_sat == AMOUNT_SAT
        self.lockup_script = lockup_script
        return {"quote": "quote-1", "bolt11": "lnbcrt1invoice"}

    def status(self, quote_id):
        self.calls.append("status")
        return {"quote": quote_id, "hold_state": "HELD", "settle_deadline": self.settle_deadline}

    def balance(self):
        self.calls.append("balance")
        return self.ecash_sat

    def settle(self, quote_id, preimage):
        self.calls.append("settle")
        assert preimage == PREIMAGE
        if self.settle_failures:
            self.settle_failures -= 1
            if self.on_settle_failure is not None:
                self.on_settle_failure()
            raise swap_script.SwapAbort("mint is down")
        return {"quote": quote_id, "hold_state": "SETTLED"}

    def mint(self, quote_id):
        self.calls.append("mint")
        self.ecash_sat += AMOUNT_SAT
        return {"quote": quote_id, "amount": AMOUNT_SAT}


class MockChain:

    def __init__(self, *, txs=None, height=HEIGHT, tip_is_stale=False, height_after_first_poll=None,
                 fail_funding=None):
        self.txs = dict(txs or {})
        self.current_height = height
        self.stale = tip_is_stale
        self.height_after_first_poll = height_after_first_poll
        self.fail_funding = dict(fail_funding or {})
        self.on_spending_txs = None
        self.broadcast_txs = []
        self.funding_request = None

    def height(self):
        return self.current_height

    def advance(self, blocks):
        self.current_height += blocks

    def tip_is_stale(self):
        return self.stale

    def balance_sat(self):
        return ONCHAIN_BALANCE_SAT

    def spending_txs(self, *, swap, funding_txid, funding_vout):
        if self.on_spending_txs is not None:
            self.on_spending_txs()
        if funding_txid in self.fail_funding:
            raise self.fail_funding.pop(funding_txid)
        spenders = [
            tx for txid, tx in self.txs.items()
            if txid != funding_txid and any(
                (txin.prevout.txid.hex(), txin.prevout.out_idx) == (funding_txid, funding_vout)
                for txin in tx.inputs())
        ]
        if self.height_after_first_poll is not None:
            self.current_height = self.height_after_first_poll
            self.height_after_first_poll = None
        return spenders

    def make_funding_tx(self, *, lockup_address, amount_sat):
        self.funding_request = {"lockup_address": lockup_address, "amount_sat": amount_sat}
        return FakeTx(FUNDING_TXID, outputs=[FakeOutput(lockup_address)])

    def broadcast(self, tx):
        self.broadcast_txs.append(tx)

    def build_refund_tx(self, *, swap, recovery):
        return FakeTx(REFUND_TXID)


class MockSwap:

    def __init__(self, *, settle_deadline=SETTLE_DEADLINE, settle_failures=0, chain=None, claim_timeout=3600,
                 exit_after_broadcast=False, mint_auto_settle=False, mint_info=None, events=None):
        self.server = MockServer(pairs=CostTests.PAIRS)
        self.cli = MockCli(settle_deadline=settle_deadline, settle_failures=settle_failures)
        self.chain = chain or MockChain(txs={CLAIM_TXID: claim_tx()})
        self.claim_timeout = claim_timeout
        self.exit_after_broadcast = exit_after_broadcast
        self.mint_auto_settle = mint_auto_settle
        self.mint_info = AUTO_SETTLE_MINT_INFO if mint_info is None else mint_info
        self.events = events or swap_script.EventLog()
        self.recovery_dir = Path(tempfile.mkdtemp()) / swap_script.RECOVERY_DIRNAME

    def run(self):
        return swap_script.run_swap(
            amount_sat=AMOUNT_SAT,
            server=self.server,
            cli=self.cli,
            chain=self.chain,
            log=lambda message: None,
            recovery_dir=self.recovery_dir,
            mint_url=self.cli.mint_url,
            hold_timeout=0,
            claim_timeout=self.claim_timeout,
            poll_interval=0,
            exit_after_broadcast=self.exit_after_broadcast,
            mint_auto_settle=self.mint_auto_settle,
            mint_info=self.mint_info,
            events=self.events,
        )

    def recovery_file(self):
        return self.recovery_dir / f"{PAYMENT_HASH.hex()}.json"

    def recovery(self):
        return json.loads(self.recovery_file().read_text())

    def watch_file(self):
        return self.recovery_dir / f"{PAYMENT_HASH.hex()}{swap_script.WATCH_SUFFIX}"

    def watch(self):
        return json.loads(self.watch_file().read_text())


class MockSwapTests(unittest.TestCase):

    def test_mock_swap_end_to_end(self):
        harness = MockSwap()
        summary = harness.run()
        self.assertEqual(["getpairs", "createnormalswap", "addswapinvoice"], harness.server.calls)
        self.assertEqual(["quote", "status", "settle", "mint"], harness.cli.calls)
        self.assertEqual(ONCHAIN_AMOUNT_SAT, harness.chain.funding_request["amount_sat"])
        self.assertEqual([FUNDING_TXID], [tx.txid() for tx in harness.chain.broadcast_txs])
        self.assertEqual("swapped", summary["status"])
        self.assertEqual(PAYMENT_HASH.hex(), summary["payment_hash"])
        self.assertEqual(ONCHAIN_AMOUNT_SAT, summary["onchain_amount_sat"])
        self.assertEqual(AMOUNT_SAT, summary["ecash_amount_sat"])
        self.assertEqual(PREIMAGE.hex(), summary["preimage"])
        self.assertEqual("quote-1", summary["quote"])

    def test_exits_after_the_funding_broadcast(self):
        harness = MockSwap(exit_after_broadcast=True)
        summary = harness.run()
        self.assertEqual("funded", summary["status"])
        self.assertEqual(FUNDING_TXID, summary["funding_txid"])
        self.assertEqual("quote-1", summary["quote"])
        self.assertNotIn("ecash_amount_sat", summary)
        self.assertEqual([FUNDING_TXID], [tx.txid() for tx in harness.chain.broadcast_txs])
        self.assertEqual(["quote", "status"], harness.cli.calls)
        self.assertEqual(str(harness.recovery_file()), summary["recovery_file"])

    def test_passes_the_lockup_script_to_the_quote_when_the_mint_auto_settles(self):
        harness = MockSwap(mint_auto_settle=True)
        harness.run()
        self.assertEqual(bytes.fromhex(harness.recovery()["redeem_script"]), harness.cli.lockup_script)

    def test_omits_the_lockup_script_by_default(self):
        harness = MockSwap()
        harness.run()
        self.assertIsNone(harness.cli.lockup_script)

    def test_refuses_before_any_quote_when_the_mint_does_not_advertise_auto_settle(self):
        harness = MockSwap(
            mint_auto_settle=True, exit_after_broadcast=True, mint_info=NO_AUTO_SETTLE_MINT_INFO)
        with self.assertRaises(swap_script.SwapAbort) as error:
            harness.run()
        self.assertIn("auto_settle_onchain", str(error.exception))
        self.assertEqual([], harness.cli.calls)
        self.assertEqual([], harness.server.calls)
        self.assertEqual([], harness.chain.broadcast_txs)
        self.assertFalse(harness.recovery_file().exists())

    def test_the_user_can_go_offline_when_the_mint_auto_settles(self):
        harness = MockSwap(exit_after_broadcast=True, mint_auto_settle=True)
        summary = harness.run()
        self.assertEqual("funded", summary["status"])
        self.assertEqual(["quote", "status"], harness.cli.calls)
        self.assertIsNotNone(harness.cli.lockup_script)
        self.assertEqual([FUNDING_TXID], [tx.txid() for tx in harness.chain.broadcast_txs])

    def test_persists_refund_material_before_broadcast(self):
        harness = MockSwap()
        summary = harness.run()
        recovery = harness.recovery()
        self.assertEqual(str(harness.recovery_file()), summary["recovery_file"])
        refund_pubkey = ECPrivkey(bytes.fromhex(recovery["refund_privkey"])).get_public_key_bytes(compressed=True)
        self.assertEqual(harness.server.refund_pubkey, refund_pubkey)
        self.assertEqual(
            recovery["lockup_address"], script_to_p2wsh(bytes.fromhex(recovery["redeem_script"])))
        self.assertEqual(FUNDING_TXID, recovery["funding_txid"])
        self.assertEqual(LOCKTIME, recovery["locktime"])
        self.assertEqual(SETTLE_DEADLINE, recovery["settle_deadline"])
        self.assertEqual("quote-1", recovery["quote"])
        self.assertEqual(0o600, harness.recovery_file().stat().st_mode & 0o777)

    def test_writes_a_key_less_watch_file_before_the_funding_broadcast(self):
        harness = MockSwap()
        existed = []
        broadcast = harness.chain.broadcast
        harness.chain.broadcast = lambda tx: (existed.append(harness.watch_file().exists()), broadcast(tx))
        summary = harness.run()
        self.assertEqual([True], existed)
        self.assertEqual(str(harness.watch_file()), summary["watch_file"])
        watch = harness.watch()
        self.assertEqual(sorted([*swap_script.WATCH_FIELDS, "settle_deadline"]), sorted(watch))
        self.assertEqual(PAYMENT_HASH.hex(), watch["payment_hash"])
        self.assertEqual("quote-1", watch["quote"])
        self.assertEqual(harness.cli.mint_url, watch["mint_url"])
        self.assertEqual(harness.recovery()["lockup_address"], watch["lockup_address"])
        self.assertEqual(harness.recovery()["redeem_script"], watch["redeem_script"])
        self.assertEqual(FUNDING_TXID, watch["funding_txid"])
        self.assertEqual(0, watch["funding_vout"])
        self.assertEqual(LOCKTIME, watch["locktime"])
        self.assertEqual(SETTLE_DEADLINE, watch["settle_deadline"])

    def test_aborts_without_broadcasting_when_deadline_is_too_close(self):
        harness = MockSwap(settle_deadline=610)
        with self.assertRaises(swap_script.SwapAbort):
            harness.run()
        self.assertEqual([], harness.chain.broadcast_txs)

    def test_aborts_without_broadcasting_on_stale_tip(self):
        harness = MockSwap(chain=MockChain(txs={CLAIM_TXID: claim_tx()}, tip_is_stale=True))
        with self.assertRaises(swap_script.SwapAbort):
            harness.run()
        self.assertEqual([], harness.chain.broadcast_txs)

    def test_pays_only_the_fee_estimate(self):
        harness = MockSwap()
        harness.server.onchain_amount_sat = ONCHAIN_AMOUNT_SAT * 10
        with self.assertRaises(swap_script.SwapAbort):
            harness.run()
        self.assertEqual([], harness.chain.broadcast_txs)

    def test_ignores_a_dust_decoy_while_waiting_for_the_claim(self):
        chain = MockChain(txs={DUST_TXID: dust_tx(), CLAIM_TXID: claim_tx()})
        summary = MockSwap(chain=chain).run()
        self.assertEqual("swapped", summary["status"])
        self.assertEqual(CLAIM_TXID, summary["claim_txid"])

    def test_refunds_in_process_when_no_claim_arrives_by_locktime(self):
        chain = MockChain(txs={DUST_TXID: dust_tx()}, height_after_first_poll=LOCKTIME)
        summary = MockSwap(chain=chain).run()
        self.assertEqual("refunded", summary["status"])
        self.assertEqual(REFUND_TXID, summary["refund_txid"])
        self.assertEqual([FUNDING_TXID, REFUND_TXID], [tx.txid() for tx in chain.broadcast_txs])

    def test_wall_clock_limit_reports_the_refund_height(self):
        harness = MockSwap(chain=MockChain(txs={}), claim_timeout=0)
        with self.assertRaises(swap_script.SwapAbort) as context:
            harness.run()
        self.assertIn(f"at height >= {LOCKTIME}", str(context.exception))

    def test_settle_is_retried_until_it_succeeds(self):
        harness = MockSwap(settle_failures=1)
        summary = harness.run()
        self.assertEqual(2, harness.cli.calls.count("settle"))
        self.assertEqual("swapped", summary["status"])
        self.assertEqual(AMOUNT_SAT, summary["ecash_amount_sat"])

    def test_settle_retry_stops_when_the_deadline_passes(self):
        harness = MockSwap(settle_failures=10)
        harness.cli.on_settle_failure = lambda: harness.chain.advance(300)
        with self.assertRaises(swap_script.SwapAbort) as context:
            harness.run()
        self.assertEqual(2, harness.cli.calls.count("settle"))
        details = context.exception.details
        self.assertEqual("quote-1", details["quote"])
        self.assertEqual(PREIMAGE.hex(), details["preimage"])


def read_events(path):
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def event_names(events):
    return [event["event"] for event in events]


def pick(event, *fields):
    return {field: event[field] for field in fields}


class EventLogTests(unittest.TestCase):

    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "nested" / "events.jsonl"

    def log(self, **kwargs):
        events = swap_script.EventLog(self.path, **kwargs)
        self.addCleanup(events.close)
        return events

    def test_emits_nothing_without_a_path(self):
        events = swap_script.EventLog()
        events.emit("started", amount_sat=AMOUNT_SAT)
        self.assertFalse(self.path.exists())
        self.assertFalse(events.recorded("started"))

    def test_writes_one_flushed_json_object_per_line(self):
        events = self.log(clock=lambda: 1000.0)
        events.emit("started", amount_sat=AMOUNT_SAT, auto_settle=True)
        events.emit("minted", amount=AMOUNT_SAT)
        self.assertEqual(
            [
                {"ts": 1000.0, "event": "started", "amount_sat": AMOUNT_SAT, "auto_settle": True},
                {"ts": 1000.0, "event": "minted", "amount": AMOUNT_SAT},
            ],
            read_events(self.path))

    def test_appends_to_an_existing_file_and_finds_recorded_events(self):
        first = self.log()
        first.emit("funded", funding_txid=FUNDING_TXID)
        second = self.log()
        self.assertTrue(second.recorded("funded"))
        self.assertFalse(second.recorded("settled"))
        second.emit("settled", by="client", quote="quote-1")
        self.assertEqual(["funded", "settled"], event_names(read_events(self.path)))

    def test_tolerates_a_malformed_line(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{"ts": 1, "event": "settled"}\n{"ts": 2, "eve')
        events = self.log()
        self.assertTrue(events.recorded("settled"))
        self.assertFalse(events.recorded("minted"))

    def test_records_the_tip_only_when_it_changes(self):
        heights = swap_script.HeightTicker(self.log())
        heights.seen(HEIGHT)
        heights.seen(HEIGHT)
        heights.seen(HEIGHT + 1)
        heights.seen("not a height")
        heights.seen(None)
        self.assertEqual(
            [{"height": HEIGHT}, {"height": HEIGHT + 1}],
            [pick(event, "height") for event in read_events(self.path)])
        self.assertFalse(swap_script.HeightTicker(swap_script.EventLog()).events.enabled)

    def test_writes_to_stderr_for_a_dash(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            events = swap_script.EventLog("-", clock=lambda: 1000.0)
            events.emit("started", amount_sat=AMOUNT_SAT)
            events.close()
        self.assertEqual(
            [{"ts": 1000.0, "event": "started", "amount_sat": AMOUNT_SAT}],
            [json.loads(line) for line in stderr.getvalue().splitlines()])


class SwapEventTests(unittest.TestCase):

    def tearDown(self):
        self.events.close()

    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "events.jsonl"
        self.events = swap_script.EventLog(self.path)

    def run_swap(self, *, events_disabled=False, **kwargs):
        events = swap_script.EventLog() if events_disabled else self.events
        harness = MockSwap(events=events, **kwargs)
        try:
            return harness, harness.run()
        except swap_script.SwapAbort as error:
            return harness, {"error": str(error)}

    def recorded(self):
        return read_events(self.path)

    def event(self, name):
        return next(event for event in self.recorded() if event["event"] == name)

    def balances(self):
        return [event for event in self.recorded() if event["event"] == "balances"]

    def test_records_the_happy_path_in_order(self):
        harness, summary = self.run_swap()
        self.assertEqual("swapped", summary["status"])
        self.assertEqual(
            ["started", "balances", "swap_requested", "quote_created", "held", "checks_passed",
             "funded", "claimed", "settled", "minted", "balances"],
            event_names(self.recorded()))
        self.assertEqual(
            {"amount_sat": AMOUNT_SAT, "auto_settle": False, "exit_after_broadcast": False},
            pick(self.event("started"), "amount_sat", "auto_settle", "exit_after_broadcast"))
        self.assertEqual(
            {"payment_hash": PAYMENT_HASH.hex(), "locktime": LOCKTIME,
             "onchain_amount_sat": ONCHAIN_AMOUNT_SAT, "server_fee_sat": ONCHAIN_AMOUNT_SAT - AMOUNT_SAT},
            pick(self.event("swap_requested"), "payment_hash", "locktime",
                 "onchain_amount_sat", "server_fee_sat"))
        self.assertEqual(
            harness.recovery()["lockup_address"], self.event("swap_requested")["lockup_address"])
        self.assertEqual(
            {"quote": "quote-1", "settle_margin": MINT_SETTLE_MARGIN},
            pick(self.event("quote_created"), "quote", "settle_margin"))
        self.assertEqual(
            {"settle_deadline": SETTLE_DEADLINE, "locktime": LOCKTIME, "height": HEIGHT},
            pick(self.event("held"), "settle_deadline", "locktime", "height"))
        self.assertEqual(SETTLE_DEADLINE - LOCKTIME, self.event("checks_passed")["margin"])
        self.assertEqual(
            {"funding_txid": FUNDING_TXID, "funding_vout": 0, "onchain_sat": ONCHAIN_AMOUNT_SAT},
            pick(self.event("funded"), "funding_txid", "funding_vout", "onchain_sat"))
        self.assertEqual(
            {"claim_txid": CLAIM_TXID, "preimage": PREIMAGE.hex()},
            pick(self.event("claimed"), "claim_txid", "preimage"))
        self.assertEqual("client", self.event("settled")["by"])
        self.assertEqual(AMOUNT_SAT, self.event("minted")["amount"])
        self.assertEqual(
            [{"onchain_sat": ONCHAIN_BALANCE_SAT, "ecash_sat": 0},
             {"onchain_sat": ONCHAIN_BALANCE_SAT, "ecash_sat": AMOUNT_SAT}],
            [pick(event, "onchain_sat", "ecash_sat") for event in self.balances()])

    def test_a_failing_event_stream_does_not_change_the_swap(self):
        class BrokenStream:

            def write(self, line):
                raise OSError("the event disk is full")

            def flush(self):
                raise OSError("the event disk is full")

        events = swap_script.EventLog()
        events._stream = BrokenStream()
        harness = MockSwap(events=events)
        summary = harness.run()
        self.assertEqual("swapped", summary["status"])
        self.assertEqual(
            ["balance", "quote", "status", "settle", "mint", "balance"], harness.cli.calls)
        self.assertEqual(AMOUNT_SAT, summary["ecash_amount_sat"])

    def test_reads_no_balance_without_an_event_stream(self):
        harness, summary = self.run_swap(events_disabled=True)
        self.assertEqual("swapped", summary["status"])
        self.assertEqual(["quote", "status", "settle", "mint"], harness.cli.calls)

    def test_records_an_abort_before_the_funding_broadcast(self):
        harness, summary = self.run_swap(settle_deadline=610)
        self.assertIn("settle_deadline", summary["error"])
        self.assertEqual(
            ["started", "balances", "swap_requested", "quote_created", "held", "aborted", "balances"],
            event_names(self.recorded()))
        self.assertEqual("checks", self.event("aborted")["stage"])
        self.assertIn("settle_deadline", self.event("aborted")["reason"])
        self.assertEqual([], harness.chain.broadcast_txs)

    def test_records_a_failure_after_the_funding_broadcast(self):
        _, summary = self.run_swap(chain=MockChain(txs={}), claim_timeout=0)
        self.assertIn("wall-clock", summary["error"])
        self.assertEqual(
            ["started", "balances", "swap_requested", "quote_created", "held", "checks_passed",
             "funded", "height", "failed", "balances"],
            event_names(self.recorded()))
        self.assertEqual("claim", self.event("failed")["stage"])
        self.assertIn("wall-clock", self.event("failed")["error"])

    def test_records_who_settles_when_the_user_goes_offline(self):
        for auto_settle, settles_by in ((True, "mint"), (False, "watcher")):
            with self.subTest(settles_by=settles_by):
                self.events.close()
                self.setUp()
                self.run_swap(exit_after_broadcast=True, mint_auto_settle=auto_settle)
                self.assertEqual(
                    ["started", "balances", "swap_requested", "quote_created", "held",
                     "checks_passed", "funded", "offline", "balances"],
                    event_names(self.recorded()))
                self.assertEqual(settles_by, self.event("offline")["settles_by"])

    def test_records_the_refund_of_an_unclaimed_lockup(self):
        self.run_swap(chain=MockChain(txs={}, height_after_first_poll=LOCKTIME))
        self.assertEqual(REFUND_TXID, self.event("refunded")["refund_txid"])
        self.assertEqual(
            ["started", "balances", "swap_requested", "quote_created", "held", "checks_passed",
             "funded", "height", "refunded", "balances"],
            event_names(self.recorded()))


class WatcherEventTests(unittest.TestCase):

    def tearDown(self):
        self.events.close()

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.path = self.directory / "events.jsonl"
        self.events = swap_script.EventLog(self.path)
        self.watch_path = self.directory / f"{PAYMENT_HASH.hex()}{swap_script.WATCH_SUFFIX}"
        self.watch_path.write_text(json.dumps(swap_script.watch_file(recovery_document())))

    def recorded(self):
        return read_events(self.path)

    def test_records_the_watch_the_claim_and_the_settle(self):
        results = watcher.poll_all(
            sources=self.watch_path.parent, chain=MockChain(txs={CLAIM_TXID: claim_tx()}),
            cli_factory=lambda watch: MockCli(), log=lambda message: None, interval=0,
            events=self.events)
        self.assertEqual(["settled"], [result["status"] for result in results])
        self.assertEqual(["watch_started", "claimed", "settled"], event_names(self.recorded()))
        self.assertEqual(
            {"file": str(self.watch_path), "quote": "quote-1", "payment_hash": PAYMENT_HASH.hex(),
             "locktime": LOCKTIME, "settle_deadline": SETTLE_DEADLINE},
            pick(self.recorded()[0], "file", "quote", "payment_hash", "locktime", "settle_deadline"))
        self.assertEqual(
            {"claim_txid": CLAIM_TXID, "preimage": PREIMAGE.hex()},
            pick(self.recorded()[1], "claim_txid", "preimage"))
        self.assertEqual("watcher", self.recorded()[2]["by"])

    def test_records_a_failed_watch(self):
        self.watch_path.write_text(json.dumps(swap_script.watch_file(
            recovery_document(settle_deadline=HEIGHT - 1))))
        results = watcher.poll_all(
            sources=self.watch_path.parent, chain=MockChain(txs={}),
            cli_factory=lambda watch: MockCli(), log=lambda message: None, interval=0,
            events=self.events)
        self.assertEqual(["failed"], [result["status"] for result in results])
        self.assertEqual(["watch_started", "height", "failed"], event_names(self.recorded()))
        self.assertIn("settle_deadline", self.recorded()[2]["error"])
        self.assertEqual("quote-1", self.recorded()[2]["quote"])
        self.assertEqual("claim", self.recorded()[2]["stage"])


class FakeQuoteCli:

    def __init__(self, states, amount=AMOUNT_SAT):
        self.states = list(states)
        self.amount = amount
        self.calls = []

    def status(self, quote_id):
        self.calls.append("status")
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {"quote": quote_id, "hold_state": state, "settle_deadline": SETTLE_DEADLINE,
                "amount_paid": self.amount}

    def mint(self, quote_id):
        self.calls.append("mint")
        return {"quote": quote_id, "amount": self.amount}


class FollowTests(unittest.TestCase):

    def tearDown(self):
        self.events.close()

    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "events.jsonl"
        self.events = swap_script.EventLog(self.path)

    def follow(self, cli, *, by="mint", mint_tokens=True, timeout=0):
        return swap_script.run_follow(
            cli=cli, quote_id="quote-1", by=by, mint_tokens=mint_tokens, log=lambda message: None,
            events=self.events, timeout=timeout, interval=0)

    def test_records_the_settle_of_the_mint_and_the_mint(self):
        summary = self.follow(FakeQuoteCli(["HELD", "SETTLED"]), timeout=30)
        self.assertEqual(["settled", "minted"], event_names(read_events(self.path)))
        self.assertEqual("mint", read_events(self.path)[0]["by"])
        self.assertEqual(AMOUNT_SAT, summary["amount"])

    def test_does_not_record_a_second_settle(self):
        self.events.emit("settled", by="watcher", quote="quote-1")
        cli = FakeQuoteCli(["SETTLED"])
        summary = self.follow(cli, by="watcher", mint_tokens=False)
        self.assertEqual(["settled"], event_names(read_events(self.path)))
        self.assertNotIn("amount", summary)
        self.assertEqual(["status"], cli.calls)

    def test_records_the_settle_of_another_quote(self):
        self.events.emit("settled", by="watcher", quote="quote-0")
        self.follow(FakeQuoteCli(["SETTLED"]), mint_tokens=False)
        self.assertEqual(["settled", "settled"], event_names(read_events(self.path)))
        self.assertEqual("quote-1", read_events(self.path)[1]["quote"])

    def test_reports_a_failed_mint_after_the_settle(self):
        class BrokenMintCli(FakeQuoteCli):

            def mint(self, quote_id):
                raise RuntimeError("the mint refused the ecash")

        with self.assertRaises(swap_script.SwapAbort) as context:
            self.follow(BrokenMintCli(["SETTLED"]))
        self.assertEqual("mint", context.exception.stage)
        self.assertEqual(["settled"], event_names(read_events(self.path)))

    def test_refuses_a_cancelled_quote(self):
        with self.assertRaises(swap_script.SwapAbort) as context:
            self.follow(FakeQuoteCli(["CANCELLED"]))
        self.assertIn("cancelled", str(context.exception))
        self.assertEqual([], read_events(self.path))

    def test_gives_up_after_the_timeout(self):
        with self.assertRaises(swap_script.SwapAbort) as context:
            self.follow(FakeQuoteCli(["HELD"]), mint_tokens=False)
        self.assertIn("stayed HELD", str(context.exception))


class RefundTests(unittest.TestCase):

    def recovery(self, **overrides):
        return recovery_document(**overrides)

    def run_refund(self, chain, cli=None):
        return swap_script.run_refund(
            recovery=self.recovery(), chain=chain, cli=cli or MockCli(),
            log=lambda message: None, interval=0)

    def test_refunds_after_locktime(self):
        chain = MockChain(txs={}, height=LOCKTIME)
        summary = self.run_refund(chain)
        self.assertEqual("refunded", summary["status"])
        self.assertEqual(REFUND_TXID, summary["refund_txid"])
        self.assertEqual([REFUND_TXID], [tx.txid() for tx in chain.broadcast_txs])

    def test_ignores_a_dust_decoy_at_the_lockup_address(self):
        chain = MockChain(txs={DUST_TXID: dust_tx()}, height=LOCKTIME)
        summary = self.run_refund(chain)
        self.assertEqual("refunded", summary["status"])
        self.assertEqual([REFUND_TXID], [tx.txid() for tx in chain.broadcast_txs])

    def test_settles_and_mints_when_the_outpoint_was_claimed(self):
        chain = MockChain(txs={CLAIM_TXID: claim_tx()}, height=LOCKTIME)
        cli = MockCli()
        summary = self.run_refund(chain, cli=cli)
        self.assertEqual("claimed", summary["status"])
        self.assertEqual(PREIMAGE.hex(), summary["preimage"])
        self.assertEqual(CLAIM_TXID, summary["claim_txid"])
        self.assertEqual("quote-1", summary["quote"])
        self.assertEqual(AMOUNT_SAT, summary["ecash_amount_sat"])
        self.assertEqual(["settle", "mint"], cli.calls)
        self.assertEqual([], chain.broadcast_txs)

    def test_reports_an_outpoint_spent_without_a_preimage(self):
        chain = MockChain(
            txs={SELF_REFUND_TXID: FakeTx(SELF_REFUND_TXID, [FakeInput([], FakePrevout(FUNDING_TXID, 0))])},
            height=LOCKTIME,
        )
        cli = MockCli()
        summary = self.run_refund(chain, cli=cli)
        self.assertEqual("spent", summary["status"])
        self.assertEqual([SELF_REFUND_TXID], summary["spent_by"])
        self.assertEqual([], cli.calls)
        self.assertEqual([], chain.broadcast_txs)

    def test_refuses_before_locktime(self):
        chain = MockChain(txs={}, height=LOCKTIME - 1)
        with self.assertRaises(swap_script.SwapAbort):
            self.run_refund(chain)
        self.assertEqual([], chain.broadcast_txs)


class WatchDocumentTests(unittest.TestCase):

    def write(self, document):
        path = Path(tempfile.mkdtemp()) / f"{PAYMENT_HASH.hex()}.json"
        path.write_text(document if isinstance(document, str) else json.dumps(document))
        return path

    def test_derives_the_watch_document_from_a_recovery_document(self):
        watch = swap_script.watch_file(recovery_document())
        self.assertEqual(sorted([*swap_script.WATCH_FIELDS, "settle_deadline"]), sorted(watch))
        self.assertEqual(SETTLE_DEADLINE, watch["settle_deadline"])
        self.assertNotIn("refund_privkey", watch)

    def test_accepts_a_watch_document_without_private_keys(self):
        path = self.write(swap_script.watch_file(recovery_document()))
        self.assertEqual(PAYMENT_HASH.hex(), swap_script.load_watch_file(path)["payment_hash"])

    def test_rejects_a_recovery_document_with_a_refund_privkey(self):
        path = self.write(recovery_document())
        with self.assertRaises(swap_script.SwapAbort) as context:
            swap_script.load_watch_file(path)
        self.assertIn("refund_privkey", str(context.exception))

    def test_rejects_a_watch_document_with_missing_fields(self):
        watch = swap_script.watch_file(recovery_document())
        del watch["lockup_address"]
        with self.assertRaises(swap_script.SwapAbort) as context:
            swap_script.load_watch_file(self.write(watch))
        self.assertIn("lockup_address", str(context.exception))

    def test_rejects_a_malformed_watch_document(self):
        with self.assertRaises(ValueError):
            swap_script.load_watch_file(self.write("{not json"))

    def test_rejects_a_watch_document_with_fields_outside_the_whitelist(self):
        watch = swap_script.watch_file(recovery_document())
        watch["nut20_privkey"] = "00"
        with self.assertRaises(swap_script.SwapAbort) as context:
            swap_script.load_watch_file(self.write(watch))
        self.assertIn("nut20_privkey", str(context.exception))

    def test_rejects_a_document_that_is_not_an_object(self):
        with self.assertRaises(swap_script.SwapAbort):
            swap_script.load_watch_file(self.write("[1, 2, 3]"))

    def test_writes_atomically(self):
        directory = Path(tempfile.mkdtemp())
        path = directory / f"{PAYMENT_HASH.hex()}{swap_script.WATCH_SUFFIX}"
        swap_script.save_watch_file(path, swap_script.watch_file(recovery_document()))
        swap_script.save_watch_file(path, swap_script.watch_file(recovery_document()))
        self.assertEqual([path], sorted(directory.iterdir()))
        self.assertEqual(swap_script.watch_file(recovery_document()), json.loads(path.read_text()))

    def test_removes_the_temp_file_when_the_write_fails(self):
        directory = Path(tempfile.mkdtemp())
        path = directory / f"{PAYMENT_HASH.hex()}{swap_script.WATCH_SUFFIX}"
        with self.assertRaises(TypeError):
            swap_script.save_watch_file(path, {"unserializable": object()})
        self.assertEqual([], list(directory.iterdir()))

    def test_finds_only_watch_files_in_a_directory(self):
        directory = Path(tempfile.mkdtemp())
        for name in (f"b{swap_script.WATCH_SUFFIX}", f"a{swap_script.WATCH_SUFFIX}", "b.json"):
            (directory / name).write_text("{}")
        self.assertEqual(
            [directory / f"a{swap_script.WATCH_SUFFIX}", directory / f"b{swap_script.WATCH_SUFFIX}"],
            swap_script.watch_files(directory))
        single = directory / f"a{swap_script.WATCH_SUFFIX}"
        self.assertEqual([single], swap_script.watch_files(single))


class ExportWatchTests(unittest.TestCase):

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.recovery_file = self.directory / f"{PAYMENT_HASH.hex()}.json"
        self.recovery_file.write_text(json.dumps(recovery_document()))

    def export_watch(self, *args):
        with redirect_stdout(io.StringIO()):
            return swap_script.main(["export-watch", "--recovery", str(self.recovery_file), *args])

    def test_derives_the_watch_file_next_to_the_recovery_file(self):
        self.assertEqual(0, self.export_watch())
        path = self.directory / f"{PAYMENT_HASH.hex()}{swap_script.WATCH_SUFFIX}"
        self.assertEqual(swap_script.watch_file(recovery_document()), json.loads(path.read_text()))

    def test_writes_the_watch_file_to_the_requested_path(self):
        out = self.directory / "elsewhere" / "watch.json"
        self.assertEqual(0, self.export_watch("--out", str(out)))
        self.assertEqual(swap_script.watch_file(recovery_document()), json.loads(out.read_text()))

    def test_overwrites_an_existing_watch_file(self):
        path = self.directory / f"{PAYMENT_HASH.hex()}{swap_script.WATCH_SUFFIX}"
        path.write_text("{}")
        self.assertEqual(0, self.export_watch())
        self.assertEqual(swap_script.watch_file(recovery_document()), json.loads(path.read_text()))

    def test_refuses_to_overwrite_the_recovery_file(self):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(
                1, swap_script.main(
                    ["export-watch", "--recovery", str(self.recovery_file),
                     "--out", str(self.recovery_file)]))
        self.assertEqual(recovery_document(), json.loads(self.recovery_file.read_text()))

    def test_refuses_a_recovery_document_without_the_watch_fields(self):
        document = recovery_document()
        del document["mint_url"]
        self.recovery_file.write_text(json.dumps(document))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(1, swap_script.main(["export-watch", "--recovery", str(self.recovery_file)]))
        self.assertFalse((self.directory / f"{PAYMENT_HASH.hex()}{swap_script.WATCH_SUFFIX}").exists())


class WatcherTests(unittest.TestCase):

    def watch_document(self, **overrides):
        return swap_script.watch_file(recovery_document(**overrides))

    def watch(self, chain, cli=None, **overrides):
        return watcher.Watch(
            watch=self.watch_document(**overrides),
            chain=chain, cli=cli or MockCli(), log=lambda message: None)

    def poll(self, chain, cli=None, **overrides):
        return self.watch(chain, cli=cli, **overrides).poll()

    def test_settles_when_the_claim_reveals_the_preimage(self):
        chain = MockChain(txs={DUST_TXID: dust_tx(), CLAIM_TXID: claim_tx()})
        cli = MockCli()
        summary = self.poll(chain, cli=cli)
        self.assertEqual("settled", summary["status"])
        self.assertEqual(CLAIM_TXID, summary["claim_txid"])
        self.assertEqual(PREIMAGE.hex(), summary["preimage"])
        self.assertEqual("quote-1", summary["quote"])
        self.assertEqual(["settle"], cli.calls)
        self.assertEqual([], chain.broadcast_txs)

    def test_retries_the_settle_until_the_mint_accepts_it(self):
        chain = MockChain(txs={CLAIM_TXID: claim_tx()})
        cli = MockCli(settle_failures=1)
        watch = self.watch(chain, cli=cli)
        self.assertIsNone(watch.poll())
        self.assertEqual("settled", watch.poll()["status"])
        self.assertEqual(2, cli.calls.count("settle"))

    def test_keeps_the_recovery_material_when_the_settle_gives_up(self):
        chain = MockChain(txs={CLAIM_TXID: claim_tx()})
        cli = MockCli(settle_failures=5)
        with self.assertRaises(swap_script.SwapAbort) as context:
            self.poll(chain, cli=cli, settle_deadline=HEIGHT - 1)
        details = context.exception.details
        self.assertEqual("quote-1", details["quote"])
        self.assertEqual(CLAIM_TXID, details["claim_txid"])
        self.assertEqual(PREIMAGE.hex(), details["preimage"])
        self.assertEqual(1, cli.calls.count("settle"))

    def test_stops_when_the_deadline_passes_without_a_claim(self):
        chain = MockChain(txs={DUST_TXID: dust_tx()}, height=SETTLE_DEADLINE + 1)
        cli = MockCli()
        with self.assertRaises(swap_script.SwapAbort) as context:
            self.poll(chain, cli=cli)
        self.assertIn("settle_deadline", str(context.exception))
        self.assertEqual("quote-1", context.exception.details["quote"])
        self.assertNotIn("preimage", context.exception.details)
        self.assertEqual([], cli.calls)

    def test_stops_when_the_lockup_was_refunded_without_a_preimage(self):
        chain = MockChain(
            txs={SELF_REFUND_TXID: FakeTx(SELF_REFUND_TXID, [FakeInput([], FakePrevout(FUNDING_TXID, 0))])},
            height=LOCKTIME,
        )
        cli = MockCli()
        with self.assertRaises(swap_script.SwapAbort) as context:
            self.poll(chain, cli=cli)
        self.assertIn("without revealing the preimage", str(context.exception))
        self.assertEqual([], cli.calls)

    def test_settles_without_asking_for_spenders_once_the_preimage_is_cached(self):
        chain = MockChain(txs={CLAIM_TXID: claim_tx()})
        cli = MockCli(settle_failures=1)
        watch = self.watch(chain, cli=cli)
        self.assertIsNone(watch.poll())

        def no_spenders(**kwargs):
            raise AssertionError("the chain must not be asked for spenders again")

        chain.spending_txs = no_spenders
        self.assertEqual("settled", watch.poll()["status"])
        self.assertEqual(CLAIM_TXID, watch.claim_txid)

    def test_needs_no_private_key(self):
        watch = self.watch(MockChain(txs={CLAIM_TXID: claim_tx()}))
        self.assertIsNone(watch.swap.privkey)
        self.assertEqual("settled", watch.poll()["status"])


class PollAllTests(unittest.TestCase):

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())

    def write(self, name, **overrides):
        path = self.directory / f"{name}{swap_script.WATCH_SUFFIX}"
        path.write_text(json.dumps(swap_script.watch_file(recovery_document(**overrides))))
        return path

    def poll_all(self, chain, *, cli=None, mint_urls=None):
        cli = cli or MockCli()

        def factory(watch):
            if mint_urls is not None:
                mint_urls.append(watch["mint_url"])
            return cli

        return watcher.poll_all(
            sources=self.directory, chain=chain, cli_factory=factory,
            log=lambda message: None, interval=0)

    def test_polls_every_watch_file_and_reports_each_result(self):
        self.write("a")
        self.write("b")
        chain = MockChain(txs={CLAIM_TXID: claim_tx()})
        cli = MockCli()
        results = self.poll_all(chain, cli=cli)
        self.assertEqual(["settled", "settled"], [result["status"] for result in results])
        self.assertEqual(2, cli.calls.count("settle"))
        self.assertEqual(2, len(results))
        for result in results:
            self.assertEqual(PREIMAGE.hex(), result["preimage"])
            self.assertEqual(CLAIM_TXID, result["claim_txid"])

    def test_keeps_a_failing_file_out_of_the_way_of_the_others(self):
        self.write("a", funding_txid=OTHER_TXID, settle_deadline=HEIGHT - 1)
        self.write("b")
        chain = MockChain(txs={CLAIM_TXID: claim_tx()})
        results = self.poll_all(chain)
        self.assertEqual(["failed", "settled"], [result["status"] for result in results])
        self.assertIn("settle_deadline", results[0]["error"])
        self.assertEqual("quote-1", results[1]["quote"])

    def test_isolates_a_malformed_file(self):
        (self.directory / f"broken{swap_script.WATCH_SUFFIX}").write_text("{not json")
        self.write("b")
        chain = MockChain(txs={CLAIM_TXID: claim_tx()})
        results = self.poll_all(chain)
        self.assertEqual(["failed", "settled"], [result["status"] for result in results])
        self.assertIn("broken", results[0]["file"])

    def test_isolates_a_file_with_missing_fields(self):
        path = self.directory / f"partial{swap_script.WATCH_SUFFIX}"
        document = swap_script.watch_file(recovery_document())
        del document["redeem_script"]
        path.write_text(json.dumps(document))
        self.write("b")
        chain = MockChain(txs={CLAIM_TXID: claim_tx()})
        results = self.poll_all(chain)
        self.assertEqual(["failed", "settled"], [result["status"] for result in results])
        self.assertIn("redeem_script", results[0]["error"])

    def test_retries_a_transient_network_error(self):
        self.write("a")
        chain = MockChain(
            txs={CLAIM_TXID: claim_tx()},
            fail_funding={FUNDING_TXID: ConnectionError("network is down")})
        results = self.poll_all(chain)
        self.assertEqual(["settled"], [result["status"] for result in results])

    def test_picks_up_a_watch_file_that_appears_during_the_run(self):
        self.write("a")
        write = self.write
        created = []
        chain = MockChain(txs={})

        def publish():
            if not created:
                created.append(write("b"))
                chain.txs[CLAIM_TXID] = claim_tx()

        chain.on_spending_txs = publish
        results = self.poll_all(chain)
        self.assertEqual(["settled", "settled"], [result["status"] for result in results])
        self.assertIn(str(created[0]), [result["file"] for result in results])

    def test_isolates_a_file_with_a_wrong_typed_field(self):
        path = self.directory / f"typed{swap_script.WATCH_SUFFIX}"
        document = swap_script.watch_file(recovery_document())
        document["payment_hash"] = 123
        path.write_text(json.dumps(document))
        self.write("b")
        results = self.poll_all(MockChain(txs={CLAIM_TXID: claim_tx()}))
        self.assertEqual(["failed", "settled"], [result["status"] for result in results])
        self.assertIn("typed", results[0]["file"])

    def test_fails_a_file_whose_poll_keeps_failing_after_the_deadline(self):
        self.write("a")
        chain = MockChain(txs={}, height=SETTLE_DEADLINE + 1)

        def broken(**kwargs):
            raise RuntimeError("the electrum server is unusable")

        chain.spending_txs = broken
        results = self.poll_all(chain)
        self.assertEqual(["failed"], [result["status"] for result in results])
        self.assertIn("unusable", results[0]["error"])

    def test_uses_the_mint_url_of_each_watch_file(self):
        self.write("a", mint_url="https://mint.example")
        mint_urls = []
        self.poll_all(MockChain(txs={CLAIM_TXID: claim_tx()}), mint_urls=mint_urls)
        self.assertEqual(["https://mint.example"], mint_urls)

    def test_rejects_a_directory_without_watch_files(self):
        with self.assertRaises(swap_script.SwapAbort):
            self.poll_all(MockChain(txs={}))
        (self.directory / f"a{swap_script.WATCH_SUFFIX}").write_text("{not json")
        self.assertEqual(1, len(self.poll_all(MockChain(txs={}))))


class RefundTxTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.loop, cls.stopping_fut, cls.loop_thread = swap_script.create_and_start_event_loop()
        cls.config = swap_script.SimpleConfig(
            {"regtest": True, "offline": True, "fee_policy.default": "feerate:1000"})
        cls.config.get_selected_chain().set_as_network()
        cls.wallet_path = str(Path(tempfile.mkdtemp()) / "wallet")
        swap_script.create_new_wallet(path=cls.wallet_path, config=cls.config)
        storage = WalletStorage(cls.wallet_path)
        cls.wallet = Wallet(
            WalletDB(storage.read(), storage=storage, upgrade=True), config=cls.config)

    @classmethod
    def tearDownClass(cls):
        cls.loop.call_soon_threadsafe(cls.stopping_fut.set_result, None)
        cls.loop_thread.join()

    def funding_tx(self):
        script = bitcoin.address_to_script(script_to_p2wsh(REDEEM_SCRIPT))
        raw = (
            b"\x02\x00\x00\x00\x01" + bytes(32) + struct.pack("<I", 0) + b"\x00\xff\xff\xff\xff"
            + b"\x01" + struct.pack("<Q", ONCHAIN_AMOUNT_SAT) + bytes([len(script)]) + script
            + b"\x00\x00\x00\x00"
        ).hex()
        return Transaction(raw)

    def test_builds_and_signs_the_refund_tx(self):
        funding_tx = self.funding_tx()
        chain = swap_script.ElectrumChain(
            network=None, wallet=self.wallet, password=None,
            poll_interval=0, log=lambda message: None)
        chain.transaction = lambda txid: funding_tx
        refund_tx = chain.build_refund_tx(
            swap=make_swap(),
            recovery={"funding_txid": funding_tx.txid(), "funding_vout": 0},
        )
        self.assertTrue(refund_tx.is_complete())
        self.assertEqual(LOCKTIME, refund_tx.locktime)
        self.assertEqual(0xFFFFFFFD, refund_tx.inputs()[0].nsequence)
        self.assertEqual(funding_tx.txid(), refund_tx.inputs()[0].prevout.txid.hex())
        self.assertEqual(1, len(refund_tx.outputs()))
        self.assertTrue(self.wallet.is_mine(refund_tx.outputs()[0].address))
        self.assertGreater(refund_tx.get_fee(), 0)
        self.assertLess(refund_tx.outputs()[0].value, ONCHAIN_AMOUNT_SAT)


if __name__ == "__main__":
    unittest.main()
