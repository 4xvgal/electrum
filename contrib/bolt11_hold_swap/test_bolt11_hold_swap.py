import json
import struct
import sys
import tempfile
import unittest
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
LOCKTIME = 600
HEIGHT = 500
SETTLE_DEADLINE = 900
FUNDING_TXID = "ff" * 32
CLAIM_TXID = "cc" * 32
DUST_TXID = "ab" * 32
OTHER_TXID = "11" * 32
REFUND_TXID = "dd" * 32
SELF_REFUND_TXID = "ee" * 32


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
        self.calls = []

    def quote(self, payment_hash, amount_sat):
        self.calls.append("quote")
        assert payment_hash == PAYMENT_HASH
        assert amount_sat == AMOUNT_SAT
        return {"quote": "quote-1", "bolt11": "lnbcrt1invoice"}

    def status(self, quote_id):
        self.calls.append("status")
        return {"quote": quote_id, "hold_state": "HELD", "settle_deadline": self.settle_deadline}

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
        return {"quote": quote_id, "amount": AMOUNT_SAT}


class MockChain:

    def __init__(self, *, txs=None, height=HEIGHT, tip_is_stale=False, height_after_first_poll=None):
        self.txs = dict(txs or {})
        self.current_height = height
        self.stale = tip_is_stale
        self.height_after_first_poll = height_after_first_poll
        self.broadcast_txs = []
        self.funding_request = None

    def height(self):
        return self.current_height

    def advance(self, blocks):
        self.current_height += blocks

    def tip_is_stale(self):
        return self.stale

    def spending_txs(self, *, swap, funding_txid, funding_vout):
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
                 exit_after_broadcast=False):
        self.server = MockServer(pairs=CostTests.PAIRS)
        self.cli = MockCli(settle_deadline=settle_deadline, settle_failures=settle_failures)
        self.chain = chain or MockChain(txs={CLAIM_TXID: claim_tx()})
        self.claim_timeout = claim_timeout
        self.exit_after_broadcast = exit_after_broadcast
        self.recovery_dir = Path(tempfile.mkdtemp()) / swap_script.RECOVERY_DIRNAME

    def run(self):
        return swap_script.run_swap(
            amount_sat=AMOUNT_SAT,
            server=self.server,
            cli=self.cli,
            chain=self.chain,
            log=lambda message: None,
            recovery_dir=self.recovery_dir,
            hold_timeout=0,
            claim_timeout=self.claim_timeout,
            poll_interval=0,
            exit_after_broadcast=self.exit_after_broadcast,
        )

    def recovery_file(self):
        return self.recovery_dir / f"{PAYMENT_HASH.hex()}.json"

    def recovery(self):
        return json.loads(self.recovery_file().read_text())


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


class RefundTests(unittest.TestCase):

    def recovery(self):
        return {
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
        }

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


class WatcherTests(unittest.TestCase):

    def recovery(self, **overrides):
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
        }
        recovery.update(overrides)
        return recovery

    def watch(self, chain, cli=None, **overrides):
        return watcher.watch_recovery(
            recovery=self.recovery(**overrides), chain=chain, cli=cli or MockCli(),
            log=lambda message: None, interval=0)

    def test_settles_when_the_claim_reveals_the_preimage(self):
        chain = MockChain(txs={DUST_TXID: dust_tx(), CLAIM_TXID: claim_tx()})
        cli = MockCli()
        summary = self.watch(chain, cli=cli)
        self.assertEqual("settled", summary["status"])
        self.assertEqual(CLAIM_TXID, summary["claim_txid"])
        self.assertEqual(PREIMAGE.hex(), summary["preimage"])
        self.assertEqual("quote-1", summary["quote"])
        self.assertEqual(["settle"], cli.calls)
        self.assertEqual([], chain.broadcast_txs)

    def test_retries_the_settle_until_the_mint_accepts_it(self):
        chain = MockChain(txs={CLAIM_TXID: claim_tx()})
        cli = MockCli(settle_failures=1)
        summary = self.watch(chain, cli=cli)
        self.assertEqual("settled", summary["status"])
        self.assertEqual(2, cli.calls.count("settle"))

    def test_keeps_the_recovery_material_when_the_settle_gives_up(self):
        chain = MockChain(txs={CLAIM_TXID: claim_tx()})
        cli = MockCli(settle_failures=5)
        with self.assertRaises(swap_script.SwapAbort) as context:
            self.watch(chain, cli=cli, settle_deadline=HEIGHT - 1)
        details = context.exception.details
        self.assertEqual("quote-1", details["quote"])
        self.assertEqual(CLAIM_TXID, details["claim_txid"])
        self.assertEqual(PREIMAGE.hex(), details["preimage"])
        self.assertEqual(1, cli.calls.count("settle"))

    def test_stops_when_the_deadline_passes_without_a_claim(self):
        chain = MockChain(txs={DUST_TXID: dust_tx()}, height=SETTLE_DEADLINE + 1)
        cli = MockCli()
        with self.assertRaises(swap_script.SwapAbort) as context:
            self.watch(chain, cli=cli)
        self.assertIn("settle_deadline", str(context.exception))
        self.assertEqual("quote-1", context.exception.details["quote"])
        self.assertEqual([], cli.calls)

    def test_stops_when_the_lockup_was_refunded_without_a_preimage(self):
        chain = MockChain(
            txs={SELF_REFUND_TXID: FakeTx(SELF_REFUND_TXID, [FakeInput([], FakePrevout(FUNDING_TXID, 0))])},
            height=LOCKTIME,
        )
        cli = MockCli()
        with self.assertRaises(swap_script.SwapAbort) as context:
            self.watch(chain, cli=cli)
        self.assertIn("without revealing the preimage", str(context.exception))
        self.assertEqual([], cli.calls)

    def test_reads_every_recovery_file_in_a_directory(self):
        directory = Path(tempfile.mkdtemp())
        for name in ("b", "a"):
            (directory / f"{name}.json").write_text("{}")
        self.assertEqual(
            [directory / "a.json", directory / "b.json"], watcher.recovery_files(directory))
        single = directory / "a.json"
        self.assertEqual([single], watcher.recovery_files(single))

    def test_rejects_a_directory_without_recovery_files(self):
        with self.assertRaises(swap_script.SwapAbort):
            watcher.recovery_files(Path(tempfile.mkdtemp()))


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
