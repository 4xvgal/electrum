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
    DEFAULT_MINT,
    CashuCli,
    SwapAbort,
    add_common_arguments,
    load_recovery,
    make_swap,
    settle_mint_quote,
    start_daemon,
)


def recovery_files(path):
    path = Path(path)
    if not path.is_dir():
        return [path]
    files = sorted(path.glob("*.json"))
    if not files:
        raise SwapAbort(f"no recovery files in {path}")
    return files


def watch_recovery(*, recovery, chain, cli, log, interval):
    payment_hash = bytes.fromhex(recovery["payment_hash"])
    swap = make_swap(
        payment_hash=payment_hash,
        refund_privkey=bytes.fromhex(recovery["refund_privkey"]),
        redeem_script=bytes.fromhex(recovery["redeem_script"]),
        locktime=recovery["locktime"],
        lockup_address=recovery["lockup_address"],
    )
    quote = recovery["quote"]
    settle_deadline = recovery.get("settle_deadline")
    summary = {
        "payment_hash": payment_hash.hex(),
        "quote": quote,
        "lockup_address": recovery["lockup_address"],
        "locktime": swap.locktime,
        "settle_deadline": settle_deadline,
    }

    def abort(message):
        raise SwapAbort(message, details=summary)

    while True:
        spenders = chain.spending_txs(
            swap=swap, funding_txid=recovery["funding_txid"], funding_vout=recovery["funding_vout"])
        for tx in spenders:
            preimage = SwapManager.extract_preimage(swap, tx)
            if preimage is None:
                continue
            log(f"claim tx {tx.txid()} reveals preimage {preimage.hex()}, settling mint quote {quote}")
            settled = {**summary, "claim_txid": tx.txid(), "preimage": preimage.hex()}
            try:
                settle_mint_quote(
                    cli=cli, quote_id=quote, preimage=preimage, log=log,
                    chain=chain, settle_deadline=settle_deadline, interval=interval)
            except SwapAbort as e:
                raise SwapAbort(str(e), details=settled) from e
            return {**settled, "status": "settled"}
        height = chain.height()
        if settle_deadline is not None and height > settle_deadline:
            abort(
                f"settle_deadline {settle_deadline} passed at height {height} "
                f"before the lockup claim revealed the preimage")
        if spenders and height >= swap.locktime:
            abort(
                f"the lockup was spent at height {height} without revealing the preimage, "
                f"so mint quote {quote} can no longer be settled")
        log(
            f"watching the lockup of mint quote {quote}, height {height}, "
            f"settle_deadline {settle_deadline}")
        time.sleep(interval)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description=(
            "Settle bolt11_hold mint quotes from swap recovery files without the onchain wallet keys. "
            "The watcher extracts the preimage from the swapserver claim tx and settles with the cashu cli."
        ),
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--recovery", help="recovery json file written by the swap command")
    source.add_argument("--recovery-dir", help="directory of recovery json files")
    parser.add_argument("--mint", default=DEFAULT_MINT, help="mint base URL")
    parser.add_argument("--cli", default=DEFAULT_CLI, help="path to the cashu bolt11_hold cli")
    add_common_arguments(parser)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    def log(message):
        print(message, file=sys.stderr, flush=True)

    daemon = None
    failed = False
    watches = []
    loop, stopping_fut, loop_thread = create_and_start_event_loop()
    try:
        daemon, _, chain = start_daemon(args, log, need_wallet=False)
        cli = CashuCli(path=args.cli, mint_url=args.mint, cltv=DEFAULT_CLTV)
        for path in recovery_files(args.recovery or args.recovery_dir):
            try:
                watches.append(watch_recovery(
                    recovery=load_recovery(path), chain=chain, cli=cli, log=log,
                    interval=args.poll_interval))
            except SwapAbort as e:
                failed = True
                watches.append({**e.details, "status": "failed", "error": str(e)})
                log(f"watching {path} failed: {e}")
        print(json.dumps({"watches": watches}))
        return 1 if failed else 0
    except Exception as e:
        print(json.dumps({"status": "failed", "error": str(e)}))
        print(f"watcher failed: {e}", file=sys.stderr)
        return 1
    finally:
        try:
            if daemon is not None:
                asyncio.run_coroutine_threadsafe(daemon.stop(), daemon.asyncio_loop).result(timeout=30)
        finally:
            loop.call_soon_threadsafe(stopping_fut.set_result, None)
            loop_thread.join()


if __name__ == "__main__":
    sys.exit(main())
