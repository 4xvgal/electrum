# Swap progress events (JSONL)

`bolt11_hold_swap.py`, `bolt11_hold_watcher.py` and its `follow` subcommand can
append a UI-independent stream of swap progress to a file. The stream is off by
default; the stdout summary JSON of each command is unaffected.

    bolt11_hold_swap.py swap --amount-sat 400000 --events run/happy.jsonl ...
    bolt11_hold_swap.py follow --quote <id> --by mint --mint-tokens --events run/happy.jsonl
    bolt11_hold_watcher.py --watch-dir <dir> --events run/offline.jsonl ...

`--events -` writes to stderr, where the human-readable progress lines also go,
so a consumer there has to pick the lines that start with `{`. Without
`--events` nothing is written and no balance, mint info or extra cli call is
made. Files are opened in append mode, so several processes of one scenario
(client, watcher, follow) share one file and the file tells the whole story.
Every line is one JSON object, flushed as it is written:

    {"ts": 1795381234.512, "event": "held", "settle_deadline": 910, "locktime": 610, "height": 590}

`ts` is the unix time in seconds when the event was emitted and is the only
volatile field the recorder adds. Readers should not depend on any other
volatile value (txids, hashes, heights).

## Client (`swap`)

| event | fields |
| --- | --- |
| `started` | `amount_sat`, `auto_settle`, `exit_after_broadcast` |
| `balances` | `onchain_sat`, `ecash_sat`; emitted right after `started` and again at exit, a value is `null` when it cannot be read |
| `swap_requested` | `payment_hash`, `locktime`, `lockup_address`, `onchain_amount_sat`, `server_fee_sat` |
| `quote_created` | `quote`, `settle_margin` (the mint's `settle_margin_blocks`, `null` when not advertised) |
| `held` | `settle_deadline`, `locktime`, `height` |
| `checks_passed` | `margin` (the accepted runway: `settle_deadline - locktime`) |
| `funded` | `funding_txid`, `funding_vout`, `onchain_sat` |
| `offline` | `settles_by` (`watcher` or `mint`), the last swap-progress event before the client exits after the funding broadcast |
| `claimed` | `claim_txid`, `preimage` |
| `settled` | `by` (`client`), `quote` |
| `minted` | `amount` |
| `height` | `height`; the tip seen by a chain poll, appended only when it changes |
| `refunded` | `refund_txid`, `locktime` |
| `aborted` | `stage`, `reason`; the swap stopped before the funding broadcast |
| `failed` | `stage`, `error`; the swap stopped after the funding broadcast |

`stage` is the last step the client started: `mint_info`, `fee_estimate`,
`swap_request`, `quote`, `held`, `checks`, `funding`, `claim`, `refund`,
`settle`, `mint`. `settles_by` is the client's expectation at exit, not a
promise: the `held` fixture shows `watcher` and then `failed` once the mint
cancels the quote. A `failed` at stage `funding` means the broadcast itself
raised, so the funding tx may still have reached the network.

`balances` after a funding broadcast reflects the spend because the client adds
its own funding tx to the wallet history before reading again.

## Client (`refund`)

`claimed`, `settled`, `minted`, `refunded` and `failed` (`stage` `claim`,
`refund`), with the same fields as above.

## Client (`follow`)

The poller waits for the quote to become `SETTLED` and then appends what the
client no longer sees when it is offline:

| event | fields |
| --- | --- |
| `settled` | `by` (`client`, `watcher` or `mint`, from `--by`), `quote`; skipped when the file already has a `settled` event for this quote |
| `minted` | `amount`; only with `--mint-tokens` |
| `failed` | `stage` (`settle`), `error`; the quote was cancelled or never settled |

## Watcher

| event | fields |
| --- | --- |
| `watch_started` | `file`, `payment_hash`, `quote`, `lockup_address`, `locktime`, `settle_deadline` |
| `claimed` | `claim_txid`, `preimage` |
| `height` | `height`; the tip seen by a chain poll, appended only when it changes |
| `settled` | `by` (`watcher`), `quote` |
| `failed` | `quote`, `stage` (`claim` or `settle`), `error` |

`height` is best-effort and only written with `--events`: the client pollers
(`claim`, `settle`) and the watcher append it when the tip moved. `follow` does
not poll the chain, so it never emits one. Consumers that need a height without
it can fall back to `held.height`, `held.locktime` or `held.settle_deadline`.

## Recorded fixtures

`fixtures/events/<case>.jsonl` holds one recorded stream per regtest case
(`happy`, `auto`, `offline`, `held`, `abort`), with its volatile values left as
recorded.
