#!/usr/bin/env python3
import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HERE = Path(__file__).resolve().parent
for _path in (_REPO_ROOT, _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from electrum.submarine_swaps import SwapManager
from electrum.util import create_and_start_event_loop

from bolt11_hold_swap import (
    DEFAULT_CLI,
    DEFAULT_CLTV,
    CashuCli,
    EventLog,
    HeightTicker,
    SwapAbort,
    add_common_arguments,
    load_watch_file,
    make_swap,
    start_daemon,
    try_settle,
    watch_files,
)


class Watch:

    def __init__(self, *, watch, chain, cli, log, events=None):
        self.chain = chain
        self.cli = cli
        self.log = log
        self.events = events or EventLog()
        self.heights = HeightTicker(self.events)
        self.payment_hash = bytes.fromhex(watch["payment_hash"])
        self.quote = watch["quote"]
        self.settle_deadline = watch.get("settle_deadline")
        self.funding_txid = watch["funding_txid"]
        self.funding_vout = watch["funding_vout"]
        self.swap = make_swap(
            payment_hash=self.payment_hash,
            redeem_script=bytes.fromhex(watch["redeem_script"]),
            locktime=watch["locktime"],
            lockup_address=watch["lockup_address"],
        )
        self.summary = {
            "payment_hash": self.payment_hash.hex(),
            "quote": self.quote,
            "lockup_address": watch["lockup_address"],
            "locktime": self.swap.locktime,
            "settle_deadline": self.settle_deadline,
        }
        self.claim_txid = None
        self.preimage = None

    def claimed(self):
        claimed = dict(self.summary)
        if self.preimage is not None:
            claimed["claim_txid"] = self.claim_txid
            claimed["preimage"] = self.preimage.hex()
        return claimed

    def expired(self):
        if self.preimage is not None or self.settle_deadline is None:
            return False
        try:
            return self.chain.height() > self.settle_deadline
        except Exception:
            return False

    def settle(self):
        try:
            settled = try_settle(
                cli=self.cli, quote_id=self.quote, preimage=self.preimage, log=self.log,
                chain=self.chain, settle_deadline=self.settle_deadline, heights=self.heights)
        except SwapAbort as e:
            raise SwapAbort(str(e), details=self.claimed(), stage="settle") from e
        if settled is None:
            return None
        return {**self.claimed(), "status": "settled"}

    def poll(self):
        if self.preimage is None:
            spenders = self.chain.spending_txs(
                swap=self.swap, funding_txid=self.funding_txid, funding_vout=self.funding_vout)
            for tx in spenders:
                preimage = SwapManager.extract_preimage(self.swap, tx)
                if preimage is None:
                    continue
                self.preimage = preimage
                self.claim_txid = tx.txid()
                self.events.emit("claimed", claim_txid=self.claim_txid, preimage=preimage.hex())
                self.log(
                    f"claim tx {self.claim_txid} reveals preimage {preimage.hex()}, "
                    f"settling mint quote {self.quote}")
                break
        if self.preimage is not None:
            settled = self.settle()
            if settled is not None:
                self.events.emit("settled", by="watcher", quote=self.quote)
            return settled
        height = self.chain.height()
        self.heights.seen(height)
        if self.settle_deadline is not None and height > self.settle_deadline:
            raise SwapAbort(
                f"settle_deadline {self.settle_deadline} passed at height {height} "
                f"before the lockup claim revealed the preimage",
                details=self.claimed(), stage="claim")
        if spenders and height >= self.swap.locktime:
            raise SwapAbort(
                f"the lockup was spent at height {height} without revealing the preimage, "
                f"so mint quote {self.quote} can no longer be settled",
                details=self.claimed(), stage="claim")
        self.log(
            f"watching the lockup of mint quote {self.quote}, height {height}, "
            f"settle_deadline {self.settle_deadline}")
        return None


def load_watch(path, *, chain, cli_factory, log, events):
    watch = load_watch_file(path)
    watching = Watch(watch=watch, chain=chain, cli=cli_factory(watch), log=log, events=events)
    events.emit("watch_started", file=str(path), **watching.summary)
    return watching


def poll_all(*, sources, chain, cli_factory, log, interval, events=None):
    events = events or EventLog()
    pending = {}
    finished = set()
    results = []
    while True:
        known = watch_files(sources)
        new = [path for path in known if path not in finished and path not in pending]
        if not new and not pending:
            if not results:
                raise SwapAbort(f"no watch files in {sources}")
            return results
        for path in new:
            try:
                pending[path] = load_watch(
                    path, chain=chain, cli_factory=cli_factory, log=log, events=events)
            except Exception as e:
                finished.add(path)
                results.append({"file": str(path), "status": "failed", "error": str(e)})
                log(f"not watching {path}: {e}")
        for path, watch in list(pending.items()):
            try:
                result = watch.poll()
            except SwapAbort as e:
                result = {**e.details, "status": "failed", "error": str(e)}
                events.emit(
                    "failed", quote=watch.quote, stage=getattr(e, "stage", None) or "claim",
                    error=str(e))
            except Exception as e:
                if not watch.expired():
                    log(f"polling {path} failed ({e!r}), retrying")
                    continue
                result = {**watch.claimed(), "status": "failed", "error": str(e)}
                events.emit("failed", quote=watch.quote, stage="claim", error=str(e))
            if result is None:
                continue
            del pending[path]
            finished.add(path)
            results.append({**result, "file": str(path)})
        if pending:
            time.sleep(interval)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description=(
            "Settle bolt11_hold mint quotes from key-less swap watch files. "
            "The watcher extracts the preimage from the swapserver claim tx and settles with the cashu cli."
        ),
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--watch", help="watch json file written by the swap command or export-watch")
    source.add_argument("--watch-dir", help="directory of watch json files, rescanned every pass")
    parser.add_argument("--cli", default=DEFAULT_CLI, help="path to the cashu bolt11_hold cli")
    add_common_arguments(parser)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    def log(message):
        print(message, file=sys.stderr, flush=True)

    daemon = None
    events = EventLog(args.events)
    loop, stopping_fut, loop_thread = create_and_start_event_loop()
    try:
        if args.watch_dir and not Path(args.watch_dir).is_dir():
            raise SwapAbort(f"{args.watch_dir} is not a watch directory")
        daemon, _, chain = start_daemon(args, log, need_wallet=False)
        watches = poll_all(
            sources=args.watch or args.watch_dir,
            chain=chain,
            cli_factory=lambda watch: CashuCli(
                path=args.cli, mint_url=watch["mint_url"], cltv=DEFAULT_CLTV),
            log=log,
            interval=args.poll_interval,
            events=events,
        )
        print(json.dumps({"watches": watches}))
        return 0 if all(watch["status"] == "settled" for watch in watches) else 1
    except Exception as e:
        print(json.dumps({"status": "failed", "error": str(e)}))
        print(f"watcher failed: {e}", file=sys.stderr)
        return 1
    finally:
        events.close()
        try:
            if daemon is not None:
                asyncio.run_coroutine_threadsafe(daemon.stop(), daemon.asyncio_loop).result(timeout=30)
        finally:
            loop.call_soon_threadsafe(stopping_fut.set_result, None)
            loop_thread.join()


if __name__ == "__main__":
    sys.exit(main())
