#!/usr/bin/env python3
import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from rich.markup import escape
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Button, Footer, Static

CASES = ("happy", "auto", "offline", "held", "abort")

QUIET_EVENTS = {"balances", "height"}

LOCKED = "\U0001f512"
UNLOCKED = "\U0001f513"
CANCELLED = "\u2716"
CHAIN = "\u26d3"

CARD_LINES = 6

CARD_TITLES = {
    "client": "Client (user)",
    "bob": "Swap server (bob)",
    "mint": "Mint",
}

LANE_COLUMNS = {"Client": 0, "bob": 37, "Mint": 70, "watcher": 100}
LANE_WIDTH = 110
BAR_WIDTH = 112


def fmt_sat(value):
    return "unknown" if value is None else f"{value:,} sat"


def fmt_delta(value):
    if value is None:
        return "[dim]no change yet[/dim]"
    if value == 0:
        return "[dim]\u00b10[/dim]"
    color = "green" if value > 0 else "red"
    return f"[{color}]{value:+,}[/{color}]"


def read_records(path):
    out = []
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


class JsonlTail:

    def __init__(self, path):
        self.path = Path(path)
        self.offset = 0
        self.buffer = ""

    def records(self):
        try:
            if self.path.stat().st_size < self.offset:
                self.offset = 0
                self.buffer = ""
            with self.path.open("r", encoding="utf-8") as stream:
                stream.seek(self.offset)
                chunk = stream.read()
                self.offset = stream.tell()
        except (OSError, ValueError):
            return []
        self.buffer += chunk
        lines = self.buffer.split("\n")
        self.buffer = lines.pop()
        out = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                out.append(record)
        return out


class SwapState:

    def __init__(self):
        self.events = []

    def add(self, record):
        if not isinstance(record, dict) or "event" not in record:
            return False
        self.events.append(record)
        return True

    @property
    def names(self):
        return [record.get("event") for record in self.events]

    def find(self, name):
        for record in reversed(self.events):
            if record.get("event") == name:
                return record
        return None

    def all(self, name):
        return [record for record in self.events if record.get("event") == name]

    def balance(self, index):
        values = [
            record.get("onchain_sat" if index == 0 else "ecash_sat")
            for record in self.all("balances")
        ]
        values = [value for value in values if isinstance(value, (int, float))]
        return values[-1] if values else None

    def delta(self, index):
        values = [
            record.get("onchain_sat" if index == 0 else "ecash_sat")
            for record in self.all("balances")
        ]
        values = [value for value in values if isinstance(value, (int, float))]
        return values[-1] - values[0] if len(values) > 1 else None

    def ecash_current(self):
        value = self.balance(1)
        minted = self.find("minted")
        amount = minted.get("amount") if minted else None
        if not isinstance(amount, (int, float)):
            return value
        minted_after_balances = False
        for record in reversed(self.events):
            if record.get("event") == "balances":
                break
            if record.get("event") == "minted":
                minted_after_balances = True
                break
        if not minted_after_balances:
            return value
        return (value or 0) + amount

    def ecash_delta(self):
        current = self.ecash_current()
        values = [
            record.get("ecash_sat")
            for record in self.all("balances")
            if isinstance(record.get("ecash_sat"), (int, float))
        ]
        if current is None or not values:
            return None
        return current - values[0]

    def terminal(self):
        for record in reversed(self.events):
            if record.get("event") in ("aborted", "failed", "minted"):
                return record
        return None

    def phase(self):
        terminal = self.terminal()
        if terminal is None:
            return "running"
        name = terminal.get("event")
        if name == "aborted":
            return "aborted"
        if name == "failed":
            return "failed"
        return "done"

    def settles_by(self):
        offline = self.find("offline")
        return offline.get("settles_by") if offline else None

    def last_event(self):
        for record in reversed(self.events):
            if record.get("event") not in QUIET_EVENTS:
                return record.get("event")
        return None

    def amount_sat(self):
        started = self.find("started")
        amount = started.get("amount_sat") if started else None
        return amount if isinstance(amount, int) else None

    def auto_settle(self):
        started = self.find("started")
        return bool(started.get("auto_settle")) if started else False

    def funded_amount(self):
        funded = self.find("funded")
        amount = funded.get("onchain_sat") if funded else None
        return amount if isinstance(amount, int) else None

    def knows_p(self):
        return "claimed" in self.names and "offline" not in self.names

    def cancelled(self):
        terminal = self.terminal()
        if terminal is None or terminal.get("event") != "failed":
            return False
        return "cancel" in str(terminal.get("error")).lower()

    def tip_height(self):
        heights = [
            record["height"] for record in self.all("height")
            if isinstance(record.get("height"), int)
        ]
        if heights:
            return heights[-1]
        held = self.find("held")
        if held is not None and isinstance(held.get("height"), int):
            return held["height"]
        return None

    def settle_margin(self):
        quote = self.find("quote_created")
        if quote is not None and isinstance(quote.get("settle_margin"), int):
            return quote["settle_margin"]
        accepted = self.find("checks_passed")
        if accepted is not None and isinstance(accepted.get("margin"), int):
            return accepted["margin"]
        return None

    def bar_heights(self):
        locktime = None
        deadline = None
        for record in (self.find("held"), self.find("watch_started")):
            if record is None:
                continue
            if locktime is None and isinstance(record.get("locktime"), int):
                locktime = record["locktime"]
            if deadline is None and isinstance(record.get("settle_deadline"), int):
                deadline = record["settle_deadline"]
        if locktime is None or deadline is None:
            return None
        tip = self.tip_height()
        held = self.find("held")
        start = locktime
        if held is not None and isinstance(held.get("height"), int):
            start = held["height"]
        return {
            "start": start,
            "locktime": locktime,
            "settle_deadline": deadline,
            "tip": locktime if tip is None else tip,
            "margin": self.settle_margin(),
        }


class PacingQueue:

    def __init__(self, *, dwell=1.5, step=False, clock=time.monotonic):
        self.dwell = max(0.0, dwell)
        self.step = step
        self.clock = clock
        self.items = []
        self.shown_at = None
        self.paused = False

    @property
    def queued(self):
        return len(self.items)

    def push(self, record):
        if record.get("event") == "height":
            for index, pending in enumerate(self.items):
                if pending.get("event") == "height":
                    self.items[index] = record
                    return
        self.items.append(record)

    def toggle(self):
        self.paused = not self.paused
        return self.paused

    def due(self):
        return self.shown_at is None or self.clock() - self.shown_at >= self.dwell

    def next(self):
        if self.paused or self.step or not self.items or not self.due():
            return None
        return self.pop()

    def advance(self):
        if self.paused or not self.items or not self.due():
            return None
        return self.pop()

    def pop(self):
        self.shown_at = self.clock()
        return self.items.pop(0)


def client_lines(state):
    onchain = state.balance(0)
    ecash = state.ecash_current()
    lines = [
        f"on-chain {fmt_sat(onchain)} {fmt_delta(state.delta(0))}"
        if onchain is not None else "on-chain \u2014",
        f"ecash {fmt_sat(ecash)} {fmt_delta(state.ecash_delta())}"
        if ecash is not None else "ecash \u2014",
    ]
    if "claimed" in state.names:
        lines.append(f"lockup {UNLOCKED} claimed by bob")
    elif "refunded" in state.names:
        lines.append(f"lockup {UNLOCKED} refunded")
    elif "funded" in state.names:
        lines.append(f"lockup {LOCKED} {fmt_sat(state.funded_amount())}")
    elif state.phase() == "aborted":
        lines.append("lockup \u2014 never funded")
    else:
        lines.append("lockup \u2014 none")
    lines.append(client_knows(state))
    lines.append(client_status(state))
    lines.append(client_note(state))
    return lines


def client_knows(state):
    if "swap_requested" not in state.names:
        return "knows: \u2014"
    return "knows: H, P" if state.knows_p() else "knows: H"


def client_status(state):
    if "started" not in state.names:
        return "\u2014"
    if "offline" in state.names:
        return "[yellow]OFFLINE \U0001f4a4[/yellow]"
    if state.phase() == "done":
        return "[green]DONE[/green]"
    if state.phase() == "failed":
        return "[red]FAILED[/red]"
    return "[green]ONLINE[/green]"


def client_note(state):
    phase = state.phase()
    if phase == "aborted":
        held = state.find("held")
        margin = state.settle_margin()
        deadline = held.get("settle_deadline") if held else None
        locktime = held.get("locktime") if held else None
        if isinstance(deadline, int) and isinstance(locktime, int) and margin is not None:
            if deadline <= locktime + margin:
                return "[red]\u26d4 refuse to fund: D \u2264 T + margin[/red]"
        return "[red]\u26d4 refuse to fund[/red]"
    if phase == "failed":
        lost = state.delta(0)
        if not isinstance(lost, int):
            funded = state.funded_amount()
            lost = -funded if funded is not None else None
        if isinstance(lost, int) and lost < 0:
            return f"[red]{lost:+,} lost[/red]"
        return "[red]funds at risk[/red]"
    return ""


def bob_lines(state):
    amount = state.amount_sat()
    sent = "held" in state.names and amount is not None
    ln_out = fmt_sat(amount) if sent else "\u2014"
    lines = [f"LN out {ln_out}"]
    if "claimed" in state.names:
        lines.append(f"lockup {UNLOCKED} claimed")
    elif "funded" in state.names:
        lines.append(f"lockup {LOCKED} {fmt_sat(state.funded_amount())}")
    else:
        lines.append("lockup \u2014")
    lines.append(
        "knows: P (secret), H" if "swap_requested" in state.names else "knows: \u2014")
    if "started" not in state.names:
        lines.append("\u2014")
    elif state.cancelled():
        lines.append("[red]quote cancelled[/red]")
    elif "claimed" in state.names:
        lines.append("[green]claimed[/green]")
    elif "funded" in state.names:
        lines.append("waiting to claim")
    elif "held" in state.names:
        lines.append("waiting funding")
    else:
        lines.append("waiting swap")
    lines.append("")
    lines.append("")
    return lines


def mint_lines(state):
    minted = state.find("minted")
    held = state.find("held")
    settled = state.find("settled")
    lines = [
        "issued " + (fmt_sat(minted.get("amount")) if minted else "\u2014"),
    ]
    if state.cancelled():
        lines.append(f"HTLC {CANCELLED} CANCELLED")
    elif "settled" in state.names:
        lines.append(f"HTLC {UNLOCKED} SETTLED")
    elif "held" in state.names:
        lines.append(f"HTLC HELD {LOCKED}")
    else:
        lines.append("HTLC \u2014 waiting")
    if "claimed" in state.names or settled is not None:
        by = settled.get("by") if settled else (state.settles_by() or "bob")
        lines.append(f"H \u2192 P \u2713 ({by})")
    elif "quote_created" in state.names:
        lines.append("knows: H")
    else:
        lines.append("knows: \u2014")
    if state.cancelled():
        lines.append("[red]CANCELLED[/red]")
    elif "settled" in state.names:
        lines.append("[green]SETTLED[/green]")
    elif state.phase() == "failed":
        lines.append("[red]settle failed[/red]")
    elif "held" in state.names:
        if state.settles_by() == "mint" and "funded" in state.names:
            lines.append("[yellow]\U0001f441 WATCHING lockup[/yellow]")
        else:
            lines.append(f"HELD, deadline {held.get('settle_deadline')}")
    elif "quote_created" in state.names:
        lines.append("waiting HTLC")
    else:
        lines.append("\u2014")
    lines.append("")
    lines.append("")
    return lines


def acting_cards(state):
    name = state.last_event()
    if name in ("started", "checks_passed", "aborted", "funded", "offline", "refunded"):
        return {"client"}
    if name in ("swap_requested", "claimed"):
        return {"bob"}
    if name == "settled":
        settled = state.find("settled")
        return {"client"} if settled is not None and settled.get("by") == "client" else {"mint"}
    if name is None:
        return set()
    return {"mint"}


def card_panels(state):
    acting = acting_cards(state)
    panels = []
    for widget_id, builder in (
        ("client", client_lines),
        ("bob", bob_lines),
        ("mint", mint_lines),
    ):
        lines = builder(state)
        lines = (lines + [""] * CARD_LINES)[:CARD_LINES]
        panels.append({
            "id": widget_id,
            "title": CARD_TITLES[widget_id],
            "lines": lines,
            "acting": widget_id in acting,
        })
    return panels


def lane_diagram(src, dst, label, *, chain=False):
    canvas = [" "] * LANE_WIDTH
    for column in LANE_COLUMNS.values():
        canvas[column] = "\u2502"

    def put(index, text):
        for offset, char in enumerate(text):
            if 0 <= index + offset < LANE_WIDTH:
                canvas[index + offset] = char

    put(LANE_COLUMNS[src], src)
    if src == dst:
        put(LANE_COLUMNS[src] + len(src) + 1, f"\u27f2 {label}")
        return "".join(canvas).rstrip()
    put(LANE_COLUMNS[dst], dst)
    left, right = sorted((src, dst), key=lambda name: LANE_COLUMNS[name])
    x0 = LANE_COLUMNS[left] + len(left) + 1
    x1 = LANE_COLUMNS[right] - 2
    if chain:
        if left == src:
            put(x0, CHAIN)
            x0 += 2
        else:
            put(x1, CHAIN)
            x1 -= 2
    if dst == right:
        head_at = x1
        start, end = x0, x1 - 1
    else:
        head_at = x0
        start, end = x0 + 1, x1
    for index in range(start, end + 1):
        canvas[index] = "\u2500"
    canvas[head_at] = "\u25b6" if dst == right else "\u25c0"
    room = max(0, end - start + 1)
    put(start + max(0, (room - len(label)) // 2), label[:room])
    return "".join(canvas).rstrip()


def lane_event(state, record):
    name = record.get("event")
    if name == "started":
        return lane_diagram("Client", "bob", "swap request")
    if name == "swap_requested":
        return lane_diagram("bob", "Client", "H + lockup script")
    if name == "quote_created":
        label = "quote(H, lockup)" if state.auto_settle() else "quote(H)"
        return lane_diagram("Client", "Mint", label)
    if name == "held":
        return lane_diagram("bob", "Mint", "pay HTLC \u2192 HELD")
    if name == "checks_passed":
        return lane_diagram("Client", "Client", "checks ok")
    if name == "aborted":
        return lane_diagram("Client", "Client", "\u26d4 refuse to fund")
    if name == "funded":
        return lane_diagram("Client", "bob", "fund lockup", chain=True)
    if name == "offline":
        return lane_diagram("Client", "Client", "offline \U0001f4a4")
    if name == "watch_started":
        return lane_diagram("watcher", "Mint", "watching lockup", chain=True)
    if name == "claimed":
        return lane_diagram("bob", "Mint", "claim, P revealed", chain=True)
    if name == "settled":
        by = str(record.get("by"))
        if by == "mint":
            return lane_diagram("Mint", "Mint", "settle(P) by mint")
        if by == "watcher":
            return lane_diagram("watcher", "Mint", "settle(P) by watcher")
        return lane_diagram("Client", "Mint", f"settle(P) by {by}")
    if name == "minted":
        return lane_diagram("Mint", "Client", "mint ecash")
    if name == "refunded":
        return lane_diagram("bob", "Client", "refund lockup", chain=True)
    if name == "failed":
        if state.cancelled():
            return lane_diagram("Mint", "Mint", "cancelled")
        return lane_diagram("Mint", "Mint", f"failed at {record.get('stage')}")
    return None


def lane_rows(state):
    rows = []
    for record in state.events:
        if record.get("event") in QUIET_EVENTS:
            continue
        text = lane_event(state, record)
        if text is None:
            continue
        name = record.get("event")
        bad = name in ("aborted", "failed")
        rows.append({"text": text, "event": name, "bad": bad, "current": False})
    if rows:
        rows[-1]["current"] = True
    return rows


def lane_text(state):
    rows = lane_rows(state)
    lines = []
    for row in rows:
        if row["current"]:
            style = "bold red" if row["bad"] else "bold"
            lines.append(f"[{style}]\u25b6 {escape(row['text'])}[/{style}]")
        else:
            lines.append(f"[dim]  {escape(row['text'])}[/dim]")
    return "\n".join(lines)


def heightbar_rows(state, width=BAR_WIDTH):
    bar = state.bar_heights()
    if bar is None:
        return ["[b]height[/b]", "[dim]waiting for HELD[/dim]"]
    low = bar["start"]
    high = bar["settle_deadline"] + max(10, (bar["settle_deadline"] - low) // 8)

    def position(value):
        if high <= low:
            return 0
        return max(0, min(width - 1, round((value - low) / (high - low) * (width - 1))))

    scale = ["\u2500"] * width
    scale[position(bar["locktime"])] = "T"
    scale[position(bar["settle_deadline"])] = "D"
    now = position(bar["tip"])
    scale[now] = "\u25b2"
    safe = bar["settle_deadline"] > bar["locktime"] + (bar["margin"] or 0)
    color = "green" if safe else "red"
    crossed = bar["tip"] > bar["settle_deadline"]
    status = "safe" if safe else "unsafe"
    if crossed:
        status += "  [bold red]CANCELLED[/bold red]"
    margin = "?" if bar["margin"] is None else bar["margin"]
    return [
        "".join(scale),
        f"[b]T[/b] {bar['locktime']}  [b]D[/b] {bar['settle_deadline']}  "
        f"[{color}]margin {margin}[/{color}]",
        f"now {bar['tip']}  [{color}]{status}[/{color}]",
    ]


class SwapApp(App):

    TITLE = "bolt11_hold demo"
    SUB_TITLE = "onchain BTC to Cashu ecash over a held invoice"

    CSS = """
    Screen { layout: vertical; }
    #title { height: 1; background: $primary; color: $text; padding: 0 1; text-style: bold; }
    #cards { height: 8; }
    .card { width: 1fr; height: 8; border: round $primary; padding: 0 1; }
    .card.acting { border: round $warning; }
    .card.flash { background: $warning 25%; }
    #lane { height: 1fr; border: round $primary; padding: 0 1; }
    #heightbar { height: 5; border: round $primary; padding: 0 1; margin: 0 1; }
    #controls { height: 3; padding: 0 1; }
    #controls Button { margin: 0 1 0 0; min-width: 12; }
    #mode { height: 1; padding: 0 1; color: $text-muted; }
    #result { height: 1; padding: 0 1; }
    """

    BINDINGS = [
        Binding("h", "run_case('happy')", "happy"),
        Binding("a", "run_case('auto')", "auto"),
        Binding("o", "run_case('offline')", "offline"),
        Binding("d", "run_case('held')", "held"),
        Binding("x", "run_case('abort')", "abort"),
        Binding("space", "advance", "step", priority=True),
        Binding("p", "pause", "pause"),
        Binding("q", "quit", "quit"),
    ]

    def __init__(self, *, replay=None, follow=None, speed=1.0, runner=None, poc_root=None,
                 pace=1.5, step=False):
        super().__init__()
        self.state = SwapState()
        self.replay = Path(replay) if replay else None
        self.follow = Path(follow) if follow else None
        self.speed = speed
        self.runner = runner or PocCaseRunner(poc_root)
        self.case = None
        self.events_path = None
        self.pace = pace
        self.step = step
        self.queue = PacingQueue(dwell=pace, step=step)
        self.paced = step or pace > 0
        self.pending_result = None
        self.mode_text = ""
        self.mode_displayed = None
        self.card_cache = {}

    def compose(self) -> ComposeResult:
        yield Static(f"bolt11_hold demo \u2014 {self.SUB_TITLE}", id="title")
        with Horizontal(id="cards"):
            yield Static(id="client", classes="card")
            yield Static(id="bob", classes="card")
            yield Static(id="mint", classes="card")
        with VerticalScroll(id="lane"):
            yield Static(id="lane-body")
        yield Static(id="heightbar")
        with Horizontal(id="controls"):
            for case in CASES:
                yield Button(case, id=f"case-{case}")
        yield Static(id="mode")
        yield Static(id="result")
        yield Footer()

    async def on_mount(self):
        self.set_interval(0.05, self.tick)
        self.query_one("#lane", VerticalScroll).border_title = "messages"
        if self.replay is not None:
            self.show_mode(f"replay {self.replay.stem}")
            if self.speed > 0:
                self.replay_worker(self.replay, self.speed)
            else:
                self.accept(read_records(self.replay))
                await self.refresh_panels()
        elif self.follow is not None:
            self.show_mode(f"follow {self.follow.stem}")
            self.follow_worker(self.follow)
        else:
            self.show_mode("live: pick a scenario below")
        await self.refresh_panels()

    async def tick(self):
        if not self.is_running:
            return
        if self.paced:
            record = self.queue.next()
            if record is not None:
                self.state.add(record)
                self.show_queued()
                await self.refresh_panels()
        self.show_queued()
        if self.pending_result is not None and not self.queue.queued:
            line, self.pending_result = self.pending_result, None
            self.show_result(line)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id and event.button.id.startswith("case-"):
            self.action_run_case(event.button.id.removeprefix("case-"))

    def action_run_case(self, case: str) -> None:
        self.live_worker(case)

    async def refresh_panels(self) -> None:
        self.render_cards()
        self.query_one("#lane-body", Static).update(lane_text(self.state))
        self.query_one("#heightbar", Static).update("\n".join(heightbar_rows(self.state)))
        self.query_one("#lane", VerticalScroll).scroll_end(animate=False)

    def render_cards(self):
        for panel in card_panels(self.state):
            card = self.query_one(f"#{panel['id']}", Static)
            card.border_title = panel["title"]
            text = "\n".join(panel["lines"])
            card.set_class(panel["acting"], "acting")
            if text != self.card_cache.get(panel["id"]):
                self.card_cache[panel["id"]] = text
                card.update(text)
                if self.paced:
                    card.set_class(True, "flash")
                    self.set_timer(0.4, lambda widget=card: widget.set_class(False, "flash"))

    def show_result(self, line):
        self.query_one("#result", Static).update(f"[b]{escape(line)}[/b]")

    def show_mode(self, text):
        self.mode_text = text
        self.show_queued()

    def show_queued(self):
        text = self.mode_text
        if self.queue.queued:
            text = f"{text} \u00b7 {self.queue.queued} queued"
        if self.queue.paused:
            text = f"{text} \u00b7 paused"
        if text != self.mode_displayed:
            self.mode_displayed = text
            self.query_one("#mode", Static).update(escape(text))

    def accept(self, records):
        for record in records:
            if not isinstance(record, dict) or "event" not in record:
                continue
            if self.paced:
                self.queue.push(record)
            else:
                self.state.add(record)

    async def action_advance(self):
        record = self.queue.advance()
        if record is None:
            return
        self.state.add(record)
        await self.refresh_panels()
        self.show_queued()

    def action_pause(self):
        self.queue.toggle()
        self.show_queued()

    def live_events_path(self, case):
        state = Path(os.environ.get("POC_STACK_STATE", "/tmp/poc-stack")) / "run"
        state.mkdir(parents=True, exist_ok=True)
        return state / f"tui-{case}-{os.getpid()}.jsonl"

    @work(exclusive=True, group="stream")
    async def replay_worker(self, path, speed):
        last = None
        for record in read_records(path):
            ts = record.get("ts")
            if last is not None and isinstance(ts, (int, float)):
                delay = min(max(0.0, ts - last), 5.0) / speed
                if delay > 0:
                    await asyncio.sleep(delay)
            if isinstance(ts, (int, float)):
                last = ts
            self.accept([record])
            if not self.paced:
                await self.refresh_panels()
            await asyncio.sleep(0)

    @work(exclusive=True, group="stream")
    async def follow_worker(self, path):
        await self.stream(path)

    @work(exclusive=True, group="stream")
    async def live_worker(self, case):
        self.case = case
        self.state = SwapState()
        self.queue = PacingQueue(dwell=self.pace, step=self.step)
        self.pending_result = None
        self.mode_displayed = None
        self.card_cache = {}
        path = self.live_events_path(case)
        self.events_path = path
        self.show_mode(f"live {case}: starting scripts/poc-case.sh {case}")
        self.query_one("#result", Static).update("")
        await self.refresh_panels()
        try:
            await asyncio.to_thread(self.runner.stop)
            log_path = await asyncio.to_thread(self.runner.start, case, path)
        except Exception as error:
            self.show_mode(f"live {case}: the scenario did not start")
            self.show_result(f"live {case} did not start: {error}")
            return
        self.show_mode(f"live {case}: events {path}, run log {log_path}")
        await self.stream(path, log_path=Path(log_path), timeout=900)

    async def on_unmount(self):
        await asyncio.to_thread(self.runner.stop)

    async def stream(self, path, *, log_path=None, timeout=None):
        tail = JsonlTail(path)
        loop = asyncio.get_running_loop()
        start = loop.time()
        while True:
            records = tail.records()
            if records:
                self.accept(records)
                if not self.paced:
                    await self.refresh_panels()
            if log_path is not None:
                result = read_result(log_path)
                if result:
                    self.accept(tail.records())
                    if not self.paced:
                        await self.refresh_panels()
                        self.show_result(result)
                        return
                    self.pending_result = result
                    while self.pending_result is not None:
                        await asyncio.sleep(0.05)
                    return
            if timeout is not None and loop.time() - start > timeout:
                self.show_result(f"no RESULT for {path.name} after {timeout}s")
                return
            await asyncio.sleep(0.2)


def read_result(path):
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("RESULT "):
            return line.strip()
    return None


def default_poc_root():
    return Path(__file__).resolve().parents[4]


class PocCaseRunner:

    def __init__(self, root=None):
        self.root = Path(root) if root else default_poc_root()
        self.process = None
        self.log_path = None

    def start(self, case, events_path):
        events_path = Path(events_path)
        events_path.parent.mkdir(parents=True, exist_ok=True)
        events_path.write_text("", encoding="utf-8")
        self.log_path = events_path.with_suffix(".log")
        env = dict(os.environ)
        env.pop("POC_RUN_LOG", None)
        env["POC_EVENTS_FILE"] = str(events_path)
        env["POC_RUN_LOG_FILE"] = str(self.log_path)
        env["POC_STACK_STATE"] = env.get("POC_STACK_STATE", "/tmp/poc-stack")
        self.process = subprocess.Popen(
            ["bash", str(self.root / "scripts" / "poc-case.sh"), case],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return self.log_path

    def stop(self):
        process = self.process
        self.process = None
        if process is None or process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                process.kill()
            process.wait()


def main(argv=None):
    parser = argparse.ArgumentParser(description="bolt11_hold demo TUI")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--replay", help="replay a recorded events JSONL file")
    source.add_argument("--follow", help="follow an events JSONL file as it is appended")
    parser.add_argument("--speed", type=float, default=1.0, help="replay speed factor, 0 for instant")
    parser.add_argument(
        "--pace", type=float, default=1.5, help="seconds each event stays on screen, 0 for no pacing")
    parser.add_argument("--step", action="store_true", help="advance with space and pause with p")
    parser.add_argument("--poc-root", help="POC root holding scripts/poc-case.sh")
    args = parser.parse_args(argv)
    if args.speed < 0:
        parser.error("--speed must not be negative")
    if args.pace < 0:
        parser.error("--pace must not be negative")
    app = SwapApp(
        replay=args.replay,
        follow=args.follow,
        speed=args.speed,
        pace=args.pace,
        step=args.step,
        poc_root=args.poc_root,
    )
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
