#!/usr/bin/env python3
import argparse
import asyncio
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from electrum import crandom
from electrum.bitcoin import address_to_scripthash
from electrum.daemon import Daemon
from electrum.fee_policy import FeePolicy
from electrum.simple_config import SimpleConfig
from electrum.submarine_swaps import (
    MAX_LOCKTIME_DELTA,
    MIN_LOCKTIME_DELTA,
    SwapData,
    SwapManager,
    _check_swap_scriptcode,
)
from electrum.transaction import PartialTxInput, PartialTxOutput, Transaction, TxOutpoint
from electrum.util import create_and_start_event_loop
from electrum.wallet import create_new_wallet
from electrum_ecc import ECPrivkey


DEFAULT_SWAPSERVER = "http://127.0.0.1:8000"
DEFAULT_MINT = "http://127.0.0.1:3338"
DEFAULT_CLI = "bolt11-hold-mint"
DEFAULT_CLTV = 432
MINT_INFO_PATH = "/v1/info"
MINT_METHOD = "bolt11_hold"
MINT_AUTO_SETTLE_OPTION = "auto_settle_onchain"
SETTLE_SAFETY_MARGIN_BLOCKS = 22
RECOVERY_DIRNAME = "bolt11_hold_swaps"
WATCH_SUFFIX = ".watch.json"
WATCH_FIELDS = (
    "payment_hash",
    "quote",
    "mint_url",
    "lockup_address",
    "redeem_script",
    "funding_txid",
    "funding_vout",
    "locktime",
)
CLI_TIMEOUT_SECONDS = 120
FOLLOW_BY_CHOICES = ("client", "watcher", "mint")


class SwapAbort(Exception):

    def __init__(self, message, *, details=None, stage=None):
        super().__init__(message)
        self.details = details or {}
        self.stage = stage


class EventLog:

    def __init__(self, path=None, *, clock=time.time):
        self.clock = clock
        self.path = None if not path or path == "-" else Path(path)
        self._stream = sys.stderr if path == "-" else None
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._stream = self.path.open("a", encoding="utf-8")

    @property
    def enabled(self):
        return self._stream is not None

    def emit(self, event, **fields):
        if self._stream is None:
            return
        try:
            line = {"ts": round(self.clock(), 3), "event": event, **fields}
            self._stream.write(json.dumps(line) + "\n")
            self._stream.flush()
        except Exception:
            pass

    def recorded(self, event, **fields):
        if self.path is None:
            return False
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except (OSError, ValueError):
            return False
        for line in lines:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("event") != event:
                continue
            if all(record.get(name) == value for name, value in fields.items()):
                return True
        return False

    def close(self):
        if self._stream is not None and self._stream is not sys.stderr:
            self._stream.close()
            self._stream = None


class HeightTicker:

    def __init__(self, events):
        self.events = events
        self.last = None

    def seen(self, height):
        if not self.events.enabled or not isinstance(height, int) or height == self.last:
            return
        self.last = height
        self.events.emit("height", height=height)


def check_swap_conditions(
    *,
    settle_deadline,
    locktime,
    current_height,
    tip_is_stale,
    margin=SETTLE_SAFETY_MARGIN_BLOCKS,
):
    if tip_is_stale:
        raise SwapAbort("blockchain tip is stale")
    remaining = locktime - current_height
    if not MIN_LOCKTIME_DELTA <= remaining <= MAX_LOCKTIME_DELTA:
        raise SwapAbort(
            f"onchain locktime {locktime} is {remaining} blocks ahead of height {current_height}, "
            f"not within {MIN_LOCKTIME_DELTA}..{MAX_LOCKTIME_DELTA}")
    if not isinstance(settle_deadline, int):
        raise SwapAbort(f"mint quote settle_deadline is not a block height: {settle_deadline!r}")
    if settle_deadline <= current_height + margin:
        raise SwapAbort(
            f"settle_deadline {settle_deadline} is not above height {current_height} + margin {margin}")
    if settle_deadline <= locktime + margin:
        raise SwapAbort(
            f"settle_deadline {settle_deadline} is not above onchain locktime {locktime} + margin {margin}")


def check_swap_costs(*, incoming_sat, outgoing_sat):
    costs_abs = outgoing_sat - incoming_sat
    costs_ratio = 1 - incoming_sat / outgoing_sat
    if costs_abs < 10_000:
        return
    if costs_ratio > 0.25:
        raise SwapAbort(f"total swap costs are insane: {costs_ratio=}, {costs_abs=} sat")
    if costs_abs > 1_000_000 and costs_ratio > 0.15:
        raise SwapAbort(f"total swap costs are insane: {costs_ratio=}, {costs_abs=} sat")


def mint_method_options(mint_info):
    if not isinstance(mint_info, dict):
        return None
    nuts = mint_info.get("nuts")
    settings = nuts.get("4") if isinstance(nuts, dict) else None
    methods = settings.get("methods") if isinstance(settings, dict) else None
    if not isinstance(methods, list):
        return None
    for method in methods:
        if not isinstance(method, dict) or method.get("method") != MINT_METHOD:
            continue
        options = method.get("options")
        return options if isinstance(options, dict) else None
    return None


def mint_advertises_auto_settle(mint_info):
    options = mint_method_options(mint_info)
    return options is not None and options.get(MINT_AUTO_SETTLE_OPTION) is True


def mint_settle_margin(mint_info):
    options = mint_method_options(mint_info)
    margin = options.get("settle_margin_blocks") if options else None
    return margin if isinstance(margin, int) and not isinstance(margin, bool) else None


def read_balances(*, chain, cli):
    balances = {"onchain_sat": None, "ecash_sat": None}
    try:
        balances["onchain_sat"] = chain.balance_sat()
    except Exception:
        pass
    try:
        balances["ecash_sat"] = cli.balance()
    except Exception:
        pass
    return balances


def require_mint_auto_settle(mint_info):
    if mint_advertises_auto_settle(mint_info):
        return
    raise SwapAbort(
        f"the mint does not advertise {MINT_AUTO_SETTLE_OPTION} true for {MINT_METHOD} in "
        f"{MINT_INFO_PATH}, so it will not settle the quote from the lockup; run without "
        "--mint-auto-settle and settle the quote with bolt11_hold_watcher.py")


def fetch_mint_info(*, network, mint_url):
    url = f"{mint_url.rstrip('/')}{MINT_INFO_PATH}"
    try:
        raw = network.run_from_another_thread(
            network.async_send_http_on_proxy("get", url, timeout=30))
        mint_info = json.loads(raw)
    except Exception as e:
        raise SwapAbort(f"could not read the mint info at {url}: {e}") from e
    if not isinstance(mint_info, dict):
        raise SwapAbort(f"the mint info at {url} is not a JSON object")
    return mint_info


def expected_onchain_amount(*, amount_sat, pairs):
    try:
        pair = pairs["pairs"]["BTC/BTC"]
        percentage = Decimal(str(pair["fees"]["percentage"]))
        mining_fee = pair["fees"]["minerFees"]["baseAsset"]["mining_fee"]
        min_amount = pair["limits"]["minimal"]
        max_amount = pair["limits"]["max_reverse_amount"]
    except (KeyError, TypeError) as e:
        raise SwapAbort(f"swapserver getpairs response is malformed: {e!r}") from e
    if not min_amount <= amount_sat <= max_amount:
        raise SwapAbort(f"amount {amount_sat} sat is outside the swapserver limits {min_amount}..{max_amount}")
    return amount_sat + math.ceil(percentage * amount_sat / 100) + mining_fee


def extract_preimage(swap, claim_tx):
    preimage = SwapManager.extract_preimage(swap, claim_tx)
    if preimage is None:
        raise SwapAbort(f"claim tx {claim_tx.txid()} does not reveal the swap preimage")
    return preimage


def make_swap(*, payment_hash, redeem_script, locktime, lockup_address, refund_privkey=None):
    swap = SwapData(
        is_reverse=False,
        locktime=locktime,
        onchain_amount=0,
        lightning_amount=0,
        redeem_script=redeem_script,
        preimage=None,
        prepay_hash=None,
        privkey=refund_privkey,
        lockup_address=lockup_address,
        claim_to_output=None,
        funding_txid=None,
        spending_txid=None,
        is_redeemed=False,
    )
    swap._payment_hash = payment_hash
    return swap


def recovery_path(*, recovery_dir, payment_hash):
    return Path(recovery_dir) / f"{payment_hash}.json"


def watch_path(*, recovery_dir, payment_hash):
    return Path(recovery_dir) / f"{payment_hash}{WATCH_SUFFIX}"


def watch_file(recovery):
    missing = [field for field in WATCH_FIELDS if field not in recovery]
    if missing:
        raise SwapAbort(f"recovery file lacks the watch fields {missing}")
    return {**{field: recovery[field] for field in WATCH_FIELDS},
            "settle_deadline": recovery.get("settle_deadline")}


def save_watch_file(path, watch):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.write(fd, json.dumps(watch, indent=2).encode())
        os.fsync(fd)
    except Exception:
        os.unlink(tmp)
        raise
    finally:
        os.close(fd)
    os.replace(tmp, path)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def load_watch_file(path):
    watch = load_recovery(path)
    if not isinstance(watch, dict):
        raise SwapAbort(f"{path} is not a watch document")
    if "refund_privkey" in watch:
        raise SwapAbort(f"{path} holds a refund_privkey, so it is a recovery file, not a watch file")
    missing = [field for field in WATCH_FIELDS if field not in watch]
    if missing:
        raise SwapAbort(f"{path} is missing the watch fields {missing}")
    unexpected = sorted(set(watch) - set(WATCH_FIELDS) - {"settle_deadline"})
    if unexpected:
        raise SwapAbort(f"{path} has fields outside the watch whitelist {unexpected}")
    return watch


def watch_files(path):
    path = Path(path)
    if not path.is_dir():
        return [path]
    return sorted(path.glob(f"*{WATCH_SUFFIX}"))


def save_recovery(path, recovery):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, json.dumps(recovery, indent=2).encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def load_recovery(path):
    return json.loads(Path(path).read_text())


def funding_output_index(funding_tx, lockup_address):
    for index, txout in enumerate(funding_tx.outputs()):
        if txout.address == lockup_address:
            return index
    raise SwapAbort(f"funding tx {funding_tx.txid()} has no output to {lockup_address}")


class HttpSwapServer:

    def __init__(self, *, network, url):
        self.network = network
        self.url = url.rstrip("/")

    def send(self, method, data):
        try:
            return self.network.run_from_another_thread(self._send(method, data))
        except SwapAbort:
            raise
        except Exception as e:
            raise SwapAbort(f"swapserver {method} failed: {e}") from e

    async def _send(self, method, data):
        raw = await self.network.async_send_http_on_proxy(
            "post" if data else "get", f"{self.url}/{method}", json=data, timeout=30)
        response = json.loads(raw)
        if not isinstance(response, dict):
            raise SwapAbort(f"swapserver returned a non-object for {method}")
        return response


class CashuCli:

    def __init__(self, *, path, mint_url, cltv):
        self.path = path
        self.mint_url = mint_url
        self.cltv = cltv

    def _run(self, *args):
        command = [self.path, *args]
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=CLI_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as e:
            raise SwapAbort(f"cashu cli timed out: {' '.join(command)}") from e
        if result.returncode != 0:
            raise SwapAbort(f"cashu cli failed: {' '.join(command)}: {result.stderr.strip()}")
        return json.loads(result.stdout)

    def quote(self, payment_hash, amount_sat, lockup_script=None):
        args = ["quote", self.mint_url, payment_hash.hex(), str(amount_sat), "--cltv", str(self.cltv)]
        if lockup_script is not None:
            args += ["--lockup-script", lockup_script.hex()]
        return self._run(*args)

    def status(self, quote_id):
        return self._run("status", quote_id)

    def balance(self):
        return self._run("balance", self.mint_url).get("amount")

    def settle(self, quote_id, preimage):
        return self._run("settle", quote_id, preimage.hex())

    def mint(self, quote_id):
        return self._run("mint", quote_id)


class ElectrumChain:

    def __init__(self, *, network, wallet=None, password=None, poll_interval, log):
        self.network = network
        self.wallet = wallet
        self.password = password
        self.poll_interval = poll_interval
        self.log = log
        self._transactions = {}

    def height(self):
        return self.network.get_local_height()

    def balance_sat(self):
        confirmed, unconfirmed, _ = self.wallet.get_balance()
        return confirmed + unconfirmed

    def tip_is_stale(self):
        return self.network.blockchain().is_tip_stale()

    def history(self, address):
        scripthash = address_to_scripthash(address)
        history = self.network.run_from_another_thread(
            self.network.get_history_for_scripthash(scripthash))
        return [item["tx_hash"] for item in history]

    def transaction(self, txid):
        if txid not in self._transactions:
            self._transactions[txid] = Transaction(
                self.network.run_from_another_thread(self.network.get_transaction(txid)))
        return self._transactions[txid]

    def spending_txs(self, *, swap, funding_txid, funding_vout):
        outpoint = (funding_txid, funding_vout)
        spenders = []
        for txid in self.history(swap.lockup_address):
            if txid == funding_txid:
                continue
            tx = self.transaction(txid)
            if any(
                (txin.prevout.txid.hex(), txin.prevout.out_idx) == outpoint
                for txin in tx.inputs()
            ):
                spenders.append(tx)
        return spenders

    def make_funding_tx(self, *, lockup_address, amount_sat):
        tx = self.wallet.make_unsigned_transaction(
            outputs=[PartialTxOutput.from_address_and_value(lockup_address, amount_sat)],
            rbf=True,
            fee_policy=FeePolicy(self.wallet.config.FEE_POLICY),
        )
        self.wallet.sign_transaction(tx, self.password)
        return tx

    def broadcast(self, tx):
        self.network.run_from_another_thread(self.network.broadcast_transaction(tx))
        if self.wallet is not None and self.wallet.adb.add_transaction(tx):
            self.wallet.save_db()

    def build_refund_tx(self, *, swap, recovery):
        funding_txid = recovery["funding_txid"]
        txin = PartialTxInput(
            prevout=TxOutpoint(txid=bytes.fromhex(funding_txid), out_idx=recovery["funding_vout"]))
        txin.utxo = self.transaction(funding_txid)
        txin, locktime = SwapManager.create_claim_txin(txin=txin, swap=swap)
        tx = self.wallet.make_unsigned_transaction(
            coins=[],
            inputs=[txin],
            outputs=[PartialTxOutput.from_address_and_value(self.wallet.get_unused_address(), "!")],
            fee_policy=FeePolicy(self.wallet.config.FEE_POLICY),
            rbf=False,
            locktime=locktime,
        )
        return self.wallet.sign_transaction(tx, self.password)


def _int_field(response, name):
    value = response.get(name)
    if not isinstance(value, int) or isinstance(value, bool):
        raise SwapAbort(f"swapserver response field {name} is not an integer: {value!r}")
    return value


def _hex_field(response, name):
    value = response.get(name)
    if not isinstance(value, str):
        raise SwapAbort(f"swapserver response field {name} is not a hex string: {value!r}")
    try:
        return bytes.fromhex(value)
    except ValueError as e:
        raise SwapAbort(f"swapserver response field {name} is not hex: {value!r}") from e


def wait_for_held(*, cli, quote_id, log, timeout, interval):
    deadline = time.time() + timeout
    while True:
        status = cli.status(quote_id)
        hold_state = status.get("hold_state")
        if hold_state == "HELD":
            return status
        if hold_state in ("CANCELLED", "SETTLED"):
            raise SwapAbort(f"mint quote {quote_id} is {hold_state}, not funding the swap")
        if time.time() > deadline:
            raise SwapAbort(f"timed out waiting for mint quote {quote_id} to be HELD")
        log(f"mint quote {quote_id} hold_state is {hold_state}")
        time.sleep(interval)


def try_settle(*, cli, quote_id, preimage, log, chain, settle_deadline, heights=None):
    try:
        status = cli.settle(quote_id, preimage)
        if status.get("hold_state") == "SETTLED":
            return status
        error = f"mint quote {quote_id} is {status.get('hold_state')}, not SETTLED"
    except SwapAbort as e:
        error = str(e)
    height = chain.height()
    if heights is not None:
        heights.seen(height)
    if settle_deadline is not None and height <= settle_deadline:
        log(f"settling mint quote {quote_id} failed ({error}), retrying")
        return None
    raise SwapAbort(error)


def settle_mint_quote(*, cli, quote_id, preimage, log, chain, settle_deadline, interval, heights=None):
    while True:
        settled = try_settle(
            cli=cli, quote_id=quote_id, preimage=preimage, log=log,
            chain=chain, settle_deadline=settle_deadline, heights=heights)
        if settled is not None:
            return settled
        time.sleep(interval)


def wait_for_claim(*, chain, swap, funding_txid, funding_vout, log, timeout, interval, recovery_file,
                   heights=None):
    deadline = time.time() + timeout
    while True:
        for tx in chain.spending_txs(
            swap=swap, funding_txid=funding_txid, funding_vout=funding_vout
        ):
            try:
                return tx, extract_preimage(swap, tx)
            except SwapAbort:
                continue
        height = chain.height()
        if heights is not None:
            heights.seen(height)
        if height >= swap.locktime:
            return None, None
        if time.time() > deadline:
            raise SwapAbort(
                f"no swapserver claim before the wall-clock limit, current height {height}; "
                f"run 'refund --recovery {recovery_file}' at height >= {swap.locktime}")
        log(f"waiting for the swapserver claim, height {height}, locktime {swap.locktime}")
        time.sleep(interval)


def wait_for_ready(*, network, wallet=None, log, timeout, interval):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if network.is_connected() and (wallet is None or wallet.is_up_to_date()):
            return
        log("waiting for the network and the wallet to sync")
        time.sleep(interval)
    raise SwapAbort("network or wallet did not become ready")


def run_swap(
    *,
    amount_sat,
    server,
    cli,
    chain,
    log,
    recovery_dir,
    mint_url,
    events=None,
    hold_timeout=600,
    claim_timeout=3600,
    poll_interval=5,
    exit_after_broadcast=False,
    mint_auto_settle=False,
    mint_info=None,
):
    events = events or EventLog()
    heights = HeightTicker(events)
    summary = {}
    stage = "mint_info"
    funded = False
    events.emit(
        "started", amount_sat=amount_sat, auto_settle=mint_auto_settle,
        exit_after_broadcast=exit_after_broadcast)
    if events.enabled:
        events.emit("balances", **read_balances(chain=chain, cli=cli))
    try:
        if mint_auto_settle:
            require_mint_auto_settle(mint_info)

        refund_privkey = crandom.get_rand_bytes(32)
        refund_pubkey = ECPrivkey(refund_privkey).get_public_key_bytes(compressed=True)

        stage = "fee_estimate"
        log("requesting the swapserver fee estimate")
        expected_amount = expected_onchain_amount(amount_sat=amount_sat, pairs=server.send("getpairs", None))

        stage = "swap_request"
        log("requesting the payment hash and the lockup details from the swapserver")
        response = server.send(
            "createnormalswap",
            {"invoiceAmount": amount_sat, "refundPublicKey": refund_pubkey.hex()},
        )
        payment_hash = _hex_field(response, "preimageHash")
        redeem_script = _hex_field(response, "redeemScript")
        locktime = _int_field(response, "timeoutBlockHeight")
        onchain_amount_sat = _int_field(response, "expectedAmount")
        lockup_address = response.get("address")
        if len(payment_hash) != 32:
            raise SwapAbort(f"swapserver payment hash is {len(payment_hash)} bytes, not 32")
        if not isinstance(lockup_address, str):
            raise SwapAbort(f"swapserver lockup address is not a string: {lockup_address!r}")
        summary["payment_hash"] = payment_hash.hex()
        summary["locktime"] = locktime
        summary["onchain_amount_sat"] = onchain_amount_sat
        events.emit(
            "swap_requested",
            payment_hash=payment_hash.hex(),
            locktime=locktime,
            lockup_address=lockup_address,
            onchain_amount_sat=onchain_amount_sat,
            server_fee_sat=onchain_amount_sat - amount_sat,
        )

        try:
            _check_swap_scriptcode(
                redeem_script=redeem_script,
                lockup_address=lockup_address,
                payment_hash=payment_hash,
                locktime=locktime,
                refund_pubkey=refund_pubkey,
                claim_pubkey=None,
            )
        except Exception as e:
            raise SwapAbort(f"swap redeem script check failed: {e}") from e

        if not expected_amount - 1 <= onchain_amount_sat <= expected_amount:
            raise SwapAbort(
                f"swapserver expects {onchain_amount_sat} sat onchain, not the {expected_amount} sat fee estimate")
        check_swap_costs(incoming_sat=amount_sat, outgoing_sat=onchain_amount_sat)

        swap = make_swap(
            payment_hash=payment_hash,
            refund_privkey=refund_privkey,
            redeem_script=redeem_script,
            locktime=locktime,
            lockup_address=lockup_address,
        )

        quote = cli.quote(
            payment_hash, amount_sat, lockup_script=redeem_script if mint_auto_settle else None)
        quote_id = quote["quote"]
        summary["quote"] = quote_id
        events.emit("quote_created", quote=quote_id, settle_margin=mint_settle_margin(mint_info))
        if mint_auto_settle:
            log(f"created mint quote {quote_id} for {amount_sat} sat with the lockup script, "
                "so the mint settles it from the onchain claim")
        else:
            log(f"created mint quote {quote_id} for {amount_sat} sat, sending the invoice to the swapserver")
        server.send("addswapinvoice", {"invoice": quote["bolt11"], "refundPublicKey": refund_pubkey.hex()})

        stage = "held"
        status = wait_for_held(cli=cli, quote_id=quote_id, log=log, timeout=hold_timeout, interval=poll_interval)
        settle_deadline = status.get("settle_deadline")
        summary["settle_deadline"] = settle_deadline
        current_height = chain.height()
        events.emit(
            "held", settle_deadline=settle_deadline, locktime=locktime, height=current_height)
        stage = "checks"
        check_swap_conditions(
            settle_deadline=settle_deadline,
            locktime=locktime,
            current_height=current_height,
            tip_is_stale=chain.tip_is_stale(),
        )
        events.emit("checks_passed", margin=settle_deadline - locktime)
        log(
            f"swap conditions ok: settle_deadline {settle_deadline}, onchain locktime {locktime}, "
            f"height {current_height}, funding {onchain_amount_sat} sat")

        stage = "funding"
        funding_tx = chain.make_funding_tx(lockup_address=lockup_address, amount_sat=onchain_amount_sat)
        funding_txid = funding_tx.txid()
        recovery = {
            "payment_hash": payment_hash.hex(),
            "refund_privkey": refund_privkey.hex(),
            "redeem_script": redeem_script.hex(),
            "lockup_address": lockup_address,
            "locktime": locktime,
            "settle_deadline": settle_deadline,
            "funding_txid": funding_txid,
            "funding_vout": funding_output_index(funding_tx, lockup_address),
            "onchain_amount_sat": onchain_amount_sat,
            "lightning_amount_sat": amount_sat,
            "quote": quote_id,
            "mint_url": mint_url,
        }
        recovery_file = recovery_path(recovery_dir=recovery_dir, payment_hash=payment_hash.hex())
        save_recovery(recovery_file, recovery)
        watch_file_path = watch_path(recovery_dir=recovery_dir, payment_hash=payment_hash.hex())
        save_watch_file(watch_file_path, watch_file(recovery))
        summary["recovery_file"] = str(recovery_file)
        summary["watch_file"] = str(watch_file_path)
        summary["funding_txid"] = funding_txid
        swap.funding_txid = funding_txid
        funded = True
        chain.broadcast(funding_tx)
        events.emit(
            "funded", funding_txid=funding_txid, funding_vout=recovery["funding_vout"],
            onchain_sat=onchain_amount_sat)
        log(f"broadcast funding tx {funding_txid}, refund material in {recovery_file}")

        if exit_after_broadcast:
            summary["status"] = "funded"
            events.emit("offline", settles_by="mint" if mint_auto_settle else "watcher")
            if mint_auto_settle:
                log(
                    f"exiting after the funding broadcast; the mint settles mint quote {quote_id} "
                    "from the lockup, mint it later with the cashu cli")
            else:
                log(
                    f"exiting after the funding broadcast; settle mint quote {quote_id} with "
                    "bolt11_hold_watcher.py, then mint it with the cashu cli")
            return summary

        stage = "claim"
        claim_tx, preimage = wait_for_claim(
            chain=chain, swap=swap, funding_txid=funding_txid,
            funding_vout=recovery["funding_vout"], log=log,
            timeout=claim_timeout, interval=poll_interval, recovery_file=recovery_file,
            heights=heights)
        if claim_tx is None:
            stage = "refund"
            refund_tx = chain.build_refund_tx(swap=swap, recovery=recovery)
            if refund_tx is None or not refund_tx.is_complete():
                raise SwapAbort("could not sign the refund tx")
            summary["status"] = "refunded"
            summary["refund_txid"] = refund_tx.txid()
            log(f"no claim by locktime {locktime}, broadcasting refund tx {refund_tx.txid()}")
            chain.broadcast(refund_tx)
            events.emit("refunded", refund_txid=refund_tx.txid(), locktime=locktime)
            return summary

        swap.spending_txid = claim_tx.txid()
        swap.preimage = preimage
        summary["status"] = "swapped"
        summary["claim_txid"] = swap.spending_txid
        summary["preimage"] = preimage.hex()
        events.emit("claimed", claim_txid=swap.spending_txid, preimage=preimage.hex())
        log(f"claim tx {swap.spending_txid} reveals preimage {preimage.hex()}, settling the mint quote")

        stage = "settle"
        settle_mint_quote(
            cli=cli, quote_id=quote_id, preimage=preimage, log=log,
            chain=chain, settle_deadline=settle_deadline, interval=poll_interval,
            heights=heights)
        events.emit("settled", by="client", quote=quote_id)
        stage = "mint"
        minted = cli.mint(quote_id)
        summary["ecash_amount_sat"] = minted.get("amount")
        events.emit("minted", amount=minted.get("amount"))
        return summary
    except Exception as e:
        if funded:
            events.emit("failed", stage=stage, error=str(e))
        else:
            events.emit("aborted", stage=stage, reason=str(e))
        raise SwapAbort(str(e), details=summary) from e
    finally:
        if events.enabled:
            events.emit("balances", **read_balances(chain=chain, cli=cli))


def run_refund(*, recovery, chain, cli, log, interval, events=None):
    events = events or EventLog()
    payment_hash = bytes.fromhex(recovery["payment_hash"])
    swap = make_swap(
        payment_hash=payment_hash,
        refund_privkey=bytes.fromhex(recovery["refund_privkey"]),
        redeem_script=bytes.fromhex(recovery["redeem_script"]),
        locktime=recovery["locktime"],
        lockup_address=recovery["lockup_address"],
    )
    summary = {
        "payment_hash": payment_hash.hex(),
        "funding_txid": recovery["funding_txid"],
        "locktime": swap.locktime,
        "quote": recovery["quote"],
    }
    spenders = chain.spending_txs(
        swap=swap, funding_txid=recovery["funding_txid"], funding_vout=recovery["funding_vout"])
    for tx in spenders:
        preimage = SwapManager.extract_preimage(swap, tx)
        if preimage is None:
            continue
        summary["claim_txid"] = tx.txid()
        summary["preimage"] = preimage.hex()
        events.emit("claimed", claim_txid=tx.txid(), preimage=preimage.hex())
        log(f"the lockup output was claimed by {tx.txid()}, settling mint quote {recovery['quote']}")
        settle_mint_quote(
            cli=cli, quote_id=recovery["quote"], preimage=preimage, log=log,
            chain=chain, settle_deadline=recovery.get("settle_deadline"), interval=interval)
        events.emit("settled", by="client", quote=recovery["quote"])
        summary["status"] = "claimed"
        summary["ecash_amount_sat"] = cli.mint(recovery["quote"]).get("amount")
        events.emit("minted", amount=summary["ecash_amount_sat"])
        return summary
    if spenders:
        summary["status"] = "spent"
        summary["spent_by"] = [tx.txid() for tx in spenders]
        events.emit(
            "failed", stage="claim",
            error=f"the lockup was spent without revealing the preimage: {summary['spent_by']}")
        log(f"the lockup output was already spent without revealing the preimage: {summary['spent_by']}")
        return summary
    current_height = chain.height()
    if current_height < swap.locktime:
        raise SwapAbort(
            f"onchain locktime {swap.locktime} not reached, current height {current_height}, "
            f"refund is possible in {swap.locktime - current_height} blocks")
    refund_tx = chain.build_refund_tx(swap=swap, recovery=recovery)
    if refund_tx is None or not refund_tx.is_complete():
        raise SwapAbort("could not sign the refund tx")
    summary["status"] = "refunded"
    summary["refund_txid"] = refund_tx.txid()
    summary["height"] = current_height
    log(f"broadcasting refund tx {refund_tx.txid()} for swap {payment_hash.hex()}")
    chain.broadcast(refund_tx)
    events.emit("refunded", refund_txid=refund_tx.txid(), locktime=swap.locktime)
    return summary


def run_follow(*, cli, quote_id, by, mint_tokens, log, events, timeout, interval):
    deadline = time.time() + timeout
    while True:
        status = cli.status(quote_id)
        hold_state = status.get("hold_state")
        if hold_state == "SETTLED":
            break
        if hold_state == "CANCELLED":
            raise SwapAbort(f"mint quote {quote_id} was cancelled, so it never settled")
        if time.time() > deadline:
            raise SwapAbort(f"mint quote {quote_id} stayed {hold_state} for {timeout} s")
        log(f"mint quote {quote_id} hold_state is {hold_state}")
        time.sleep(interval)
    summary = {"quote": quote_id, "hold_state": hold_state, "amount_paid": status.get("amount_paid")}
    if not events.recorded("settled", quote=quote_id):
        events.emit("settled", by=by, quote=quote_id)
    if mint_tokens:
        try:
            summary["amount"] = cli.mint(quote_id).get("amount")
        except Exception as e:
            raise SwapAbort(str(e), stage="mint") from e
        events.emit("minted", amount=summary["amount"])
    return summary


def add_events_arguments(parser):
    parser.add_argument(
        "--events",
        help="append JSONL progress events to this path ('-' for stderr), off by default")


def add_common_arguments(parser):
    add_events_arguments(parser)
    parser.add_argument("--electrum-path", help="electrum datadir (default: the electrum default)")
    parser.add_argument("--wallet", help="onchain wallet path (default: the datadir default wallet)")
    parser.add_argument("--password", default=None, help="wallet password")
    parser.add_argument("--swapper", default=DEFAULT_SWAPSERVER, help="swapserver base URL")
    parser.add_argument("--poll-interval", type=float, default=5, help="seconds between polls")
    parser.add_argument("--ready-timeout", type=float, default=120, help="seconds to wait for network and wallet sync")
    network = parser.add_mutually_exclusive_group()
    network.add_argument("--regtest", action="store_true", help="use regtest (default)")
    network.add_argument("--testnet", action="store_true", help="use testnet")
    network.add_argument("--mainnet", action="store_true", help="use mainnet")


def add_cashu_arguments(parser):
    parser.add_argument("--mint", default=DEFAULT_MINT, help="mint base URL")
    parser.add_argument("--cli", default=DEFAULT_CLI, help="path to the cashu bolt11_hold cli")
    parser.add_argument("--cltv", type=int, default=DEFAULT_CLTV, help="invoice min_final_cltv_expiry_delta")


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description=(
            "Send onchain BTC to an Electrum swapserver and receive Cashu ecash. "
            "The mint creates a bolt11_hold invoice for the swap payment hash and settles it "
            "with the preimage revealed by the swapserver claim transaction."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    swap = commands.add_parser("swap", help="run a swap")
    swap.add_argument("--amount-sat", type=int, required=True, help="invoice amount in sat")
    swap.add_argument("--hold-timeout", type=float, default=600, help="seconds to wait for HELD")
    swap.add_argument("--claim-timeout", type=float, default=3600, help="wall-clock limit for the claim wait")
    swap.add_argument(
        "--exit-after-broadcast", action="store_true",
        help="exit after broadcasting the funding tx, leaving the settle to bolt11_hold_watcher.py")
    swap.add_argument(
        "--mint-auto-settle", action="store_true",
        help="send the lockup script to the mint, which settles the quote from the onchain claim")
    add_cashu_arguments(swap)
    add_common_arguments(swap)
    refund = commands.add_parser(
        "refund", help="settle a claim or refund a funded swap at its locktime")
    refund.add_argument("--recovery", required=True, help="recovery json file written by the swap command")
    add_cashu_arguments(refund)
    add_common_arguments(refund)
    export = commands.add_parser(
        "export-watch", help="derive a key-less watch file from a recovery file")
    export.add_argument("--recovery", required=True, help="recovery json file written by the swap command")
    export.add_argument("--out", help=f"output path (default: the recovery file path with {WATCH_SUFFIX})")
    follow = commands.add_parser(
        "follow", help="poll a mint quote and record the settled and minted events")
    follow.add_argument("--quote", required=True, help="mint quote id to follow")
    follow.add_argument("--by", choices=FOLLOW_BY_CHOICES, default="mint", help="who settles the quote")
    follow.add_argument(
        "--mint-tokens", action="store_true",
        help="mint the ecash of the settled quote and record a minted event")
    follow.add_argument("--timeout", type=float, default=600, help="seconds to wait for the quote to settle")
    follow.add_argument("--poll-interval", type=float, default=5, help="seconds between polls")
    add_events_arguments(follow)
    add_cashu_arguments(follow)
    return parser.parse_args(argv)


def start_daemon(args, log, need_wallet=True):
    if args.mainnet:
        chain_name = "mainnet"
    elif args.testnet:
        chain_name = "testnet"
    else:
        chain_name = "regtest"
    options = {chain_name: True}
    if args.electrum_path:
        options["electrum_path"] = args.electrum_path
    config = SimpleConfig(options)
    config.get_selected_chain().set_as_network()
    daemon = Daemon(config, listen_jsonrpc=False)
    chain = ElectrumChain(network=daemon.network, poll_interval=args.poll_interval, log=log)
    if not need_wallet:
        wait_for_ready(
            network=daemon.network, log=log,
            timeout=args.ready_timeout, interval=args.poll_interval)
        return daemon, None, chain
    wallet_path = args.wallet or config.get_fallback_wallet_path()
    if not Path(wallet_path).exists():
        log(f"creating onchain wallet {wallet_path}")
        create_new_wallet(path=wallet_path, config=config, password=args.password)
    wallet = daemon.load_wallet(wallet_path, password=args.password, upgrade=True)
    if wallet is None:
        raise SwapAbort(f"could not open wallet {wallet_path}")
    wait_for_ready(
        network=daemon.network, wallet=wallet, log=log,
        timeout=args.ready_timeout, interval=args.poll_interval)
    chain.wallet = wallet
    chain.password = args.password
    return daemon, wallet_path, chain


def export_watch(args, log):
    try:
        recovery = load_recovery(args.recovery)
        watch = watch_file(recovery)
        path = Path(args.out) if args.out else Path(args.recovery).with_name(
            f"{recovery['payment_hash']}{WATCH_SUFFIX}")
        if path.resolve() == Path(args.recovery).resolve():
            raise SwapAbort(f"refusing to overwrite the recovery file {args.recovery} with a watch file")
        save_watch_file(path, watch)
    except Exception as e:
        print(json.dumps({"status": "failed", "error": str(e)}))
        print(f"export-watch failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps({"watch_file": str(path), **watch}))
    return 0


def follow(args, log, events):
    try:
        summary = run_follow(
            cli=CashuCli(path=args.cli, mint_url=args.mint, cltv=args.cltv),
            quote_id=args.quote,
            by=args.by,
            mint_tokens=args.mint_tokens,
            log=log,
            events=events,
            timeout=args.timeout,
            interval=args.poll_interval,
        )
    except Exception as e:
        events.emit("failed", stage=getattr(e, "stage", None) or "settle", error=str(e))
        print(json.dumps({"status": "failed", "error": str(e)}))
        print(f"follow failed: {e}", file=sys.stderr)
        return 1
    finally:
        events.close()
    print(json.dumps(summary))
    return 0


def main(argv=None):
    args = parse_args(argv)

    def log(message):
        print(message, file=sys.stderr, flush=True)

    if args.command == "export-watch":
        return export_watch(args, log)

    events = EventLog(args.events)
    if args.command == "follow":
        return follow(args, log, events)

    daemon = None
    loop, stopping_fut, loop_thread = create_and_start_event_loop()
    try:
        daemon, wallet_path, chain = start_daemon(args, log)
        cli = CashuCli(path=args.cli, mint_url=args.mint, cltv=args.cltv)
        if args.command == "refund":
            try:
                summary = run_refund(
                    recovery=load_recovery(args.recovery), chain=chain, cli=cli, log=log,
                    interval=args.poll_interval, events=events)
            except Exception as e:
                events.emit("failed", stage="refund", error=str(e))
                raise
        else:
            mint_info = None
            if args.mint_auto_settle:
                mint_info = fetch_mint_info(network=daemon.network, mint_url=cli.mint_url)
            elif args.events:
                try:
                    mint_info = fetch_mint_info(network=daemon.network, mint_url=cli.mint_url)
                except SwapAbort as e:
                    log(f"reading the mint info for the settle margin failed, recording none: {e}")
            summary = run_swap(
                amount_sat=args.amount_sat,
                server=HttpSwapServer(network=daemon.network, url=args.swapper),
                cli=cli,
                chain=chain,
                log=log,
                recovery_dir=Path(wallet_path).parent / RECOVERY_DIRNAME,
                mint_url=cli.mint_url,
                hold_timeout=args.hold_timeout,
                claim_timeout=args.claim_timeout,
                poll_interval=args.poll_interval,
                exit_after_broadcast=args.exit_after_broadcast,
                mint_auto_settle=args.mint_auto_settle,
                mint_info=mint_info,
                events=events,
            )
        print(json.dumps(summary))
    except Exception as e:
        if getattr(e, "details", None):
            print(json.dumps({**e.details, "status": "failed", "error": str(e)}))
        print(f"swap failed: {e}", file=sys.stderr)
        return 1
    finally:
        events.close()
        try:
            if daemon is not None:
                asyncio.run_coroutine_threadsafe(daemon.stop(), daemon.asyncio_loop).result(timeout=30)
        finally:
            loop.call_soon_threadsafe(stopping_fut.set_result, None)
            loop_thread.join()
    return 0


if __name__ == "__main__":
    sys.exit(main())
