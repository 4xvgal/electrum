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
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Footer, Static

CASES = ("happy", "auto", "offline", "held", "abort")

STEP_ORDER = (
    "started",
    "swap_requested",
    "quote_created",
    "held",
    "checks_passed",
    "funded",
    "offline",
    "watch_started",
    "claimed",
    "settled",
    "minted",
)

QUIET_EVENTS = {"balances", "height"}

EVENT_EDGES = {
    "held": "htlc",
    "checks_passed": "htlc",
    "funded": "lockup",
    "offline": "claim",
    "watch_started": "claim",
    "claimed": "claim",
    "settled": "settle",
    "minted": "ecash",
}

DASH_FRAMES = ("\u2500\u2500\u25b6", "\u2500\u254c\u25b6", "\u254c\u25b6\u2500", "\u254c\u2500\u25b6")

FLOW_STYLES = {
    "future": "dim",
    "done": "green",
    "active": "bold yellow",
    "blocked": "bold red",
    "cancelled": "bold red",
}

FLOW_ARROWS = {
    "future": "\u2504\u2504\u25b6",
    "done": "\u2500\u2500\u25b6",
    "blocked": "\u2500\u2500\u2717",
    "cancelled": "\u2500\u2500\u2717",
}

LOCKED = "\U0001f512"
UNLOCKED = "\U0001f513"
BAR_WIDTH = 28

STEP_LABELS = {
    "started": "swap started",
    "swap_requested": "swap requested",
    "quote_created": "mint quote",
    "held": "HELD",
    "checks_passed": "deadline check",
    "funded": "funding broadcast",
    "offline": "client offline",
    "watch_started": "watcher watching",
    "claimed": "lockup claimed",
    "settled": "quote settled",
    "minted": "ecash minted",
}

OPTIONAL_STEPS = {"offline", "watch_started"}

STAGE_STEPS = {
    "mint_info": "started",
    "fee_estimate": "started",
    "swap_request": "swap_requested",
    "quote": "quote_created",
    "held": "held",
    "checks": "checks_passed",
    "funding": "funded",
    "claim": "claimed",
    "refund": "claimed",
    "settle": "settled",
    "mint": "minted",
}

ICONS = {"pending": "\u00b7", "active": "\u25b8", "done": "\u2714", "failed": "\u2718"}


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

    def failed_step(self):
        terminal = self.terminal()
        if terminal is None or terminal.get("event") not in ("aborted", "failed"):
            return None
        return STAGE_STEPS.get(terminal.get("stage"))

    def steps(self):
        seen = set(self.names)
        shown = [step for step in STEP_ORDER if step in seen or step not in OPTIONAL_STEPS]
        failed = self.failed_step()
        active = None
        if self.phase() == "running":
            for step in shown:
                if step not in seen:
                    active = step
                    break
        rows = []
        for step in shown:
            if step == failed:
                status = "failed"
            elif step in seen:
                status = "done"
            elif step == active:
                status = "active"
            else:
                status = "pending"
            rows.append((step, STEP_LABELS[step], status))
        return rows

    def settles_by(self):
        offline = self.find("offline")
        return offline.get("settles_by") if offline else None

    def last_event(self):
        for record in reversed(self.events):
            if record.get("event") not in QUIET_EVENTS:
                return record.get("event")
        return None

    def cancelled(self):
        terminal = self.terminal()
        if terminal is None or terminal.get("event") != "failed":
            return False
        return "cancel" in str(terminal.get("error")).lower()

    def edge_states(self):
        seen = set(self.names)
        states = {
            "htlc": "done" if "held" in seen else "future",
            "lockup": "done" if "funded" in seen else "future",
            "claim": "done" if "claimed" in seen else "future",
            "settle": "done" if "settled" in seen else "future",
            "ecash": "done" if "minted" in seen else "future",
        }
        phase = self.phase()
        if phase == "aborted":
            states["lockup"] = "blocked"
        elif self.cancelled():
            states["htlc"] = "cancelled"
            states["settle"] = "blocked"
        elif phase == "failed":
            states["settle"] = "blocked"
        if phase == "running":
            active = EVENT_EDGES.get(self.last_event())
            if active is not None:
                states[active] = "active"
        return states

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

    def held_margin(self):
        held = self.find("held")
        if not held:
            return None
        deadline = held.get("settle_deadline")
        locktime = held.get("locktime")
        if isinstance(deadline, int) and isinstance(locktime, int):
            return deadline - locktime
        return None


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


def flow_actor(state, name):
    if name == "Mint":
        if "settled" in state.names:
            return f"Mint {UNLOCKED}"
        if "held" in state.names:
            return f"Mint {LOCKED}"
    if name == "Lockup":
        if "claimed" in state.names or "refunded" in state.names:
            return f"Lockup {UNLOCKED}"
        if "funded" in state.names:
            return f"Lockup {LOCKED}"
    return name


def flow_rows(state, frame=0):
    states = state.edge_states()
    phase = state.phase()
    seen = set(state.names)
    cancelled = state.cancelled()
    started = state.find("started")
    amount = started.get("amount_sat") if started else None
    htlc_label = f"HTLC {amount:,}" if isinstance(amount, int) else "HTLC"
    if not cancelled:
        htlc_label += " HELD"
    settled = state.find("settled")
    actor = str(settled.get("by")) if settled and settled.get("by") else (
        state.settles_by() or "client")
    lockup_label = "bob claimed, user lost" if cancelled else "BTC lockup"
    rows = []
    for edge, src, label, dst in (
        ("htlc", "bob", htlc_label, "Mint"),
        ("lockup", "User", lockup_label, "Lockup"),
        ("claim", "Lockup", "claim, P revealed", "bob"),
        ("settle", actor, "settle(P)", "Mint"),
        ("ecash", "Mint", "ecash", "User"),
    ):
        status = states[edge]
        if cancelled and edge == "lockup":
            status = "blocked"
        style = FLOW_STYLES[status]
        arrow = DASH_FRAMES[frame % len(DASH_FRAMES)] if status == "active" else FLOW_ARROWS[status]
        note = "  [red]CANCELLED[/red]" if cancelled and edge == "htlc" else ""
        rows.append(f"[{style}]{src} \u2500\u2500\u2500 {label} {arrow} {flow_actor(state, dst)}[/{style}]{note}")
    if phase == "running" and "offline" in seen and "settled" not in seen:
        rows.append(f"[yellow]\u00b7 watching lockup ({escape(str(actor))})[/yellow]")
    return rows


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
    #body { height: 1fr; }
    #onchain-column { width: 30; }
    #middle-column { width: 1fr; }
    #right-column { width: 38; }
    .panel { height: auto; border: round $primary; padding: 0 1; margin: 0 1 1 1; }
    #flow { height: auto; border: round $primary; padding: 0 1; margin: 0 1 1 1; }
    #timeline { height: 1fr; border: round $primary; padding: 0 1; margin: 0 1 1 1; }
    .step { height: 1; }
    .step.pending { color: $text-disabled; }
    .step.active { color: $warning; text-style: bold; }
    .step.done { color: $success; }
    .step.failed { color: $error; text-style: bold; }
    #detail { height: auto; padding: 0 1; margin: 0 1 1 1; }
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
        self.flow_frame = 0

    def compose(self) -> ComposeResult:
        yield Static(f"bolt11_hold demo \u2014 {self.SUB_TITLE}", id="title")
        with Horizontal(id="body"):
            with Vertical(id="onchain-column"):
                yield Static(id="onchain", classes="panel")
            with Vertical(id="middle-column"):
                yield Static(id="flow")
                yield VerticalScroll(id="timeline")
                yield Static(id="detail")
            with Vertical(id="right-column"):
                yield Static(id="ecash", classes="panel")
                yield Static(id="held", classes="panel")
                yield Static(id="heightbar", classes="panel")
        with Horizontal(id="controls"):
            for case in CASES:
                yield Button(case, id=f"case-{case}")
        yield Static(id="mode")
        yield Static(id="result")
        yield Footer()

    async def on_mount(self):
        self.set_interval(0.05, self.tick)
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
        self.flow_frame += 1
        if "active" in self.state.edge_states().values():
            self.query_one("#flow", Static).update("\n".join(flow_rows(self.state, self.flow_frame)))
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
        self.query_one("#onchain", Static).update(self.onchain_text())
        self.query_one("#ecash", Static).update(self.ecash_text())
        self.query_one("#held", Static).update(self.held_text())
        self.query_one("#detail", Static).update(self.detail_text())
        self.query_one("#flow", Static).update("\n".join(flow_rows(self.state, self.flow_frame)))
        self.query_one("#heightbar", Static).update("\n".join(heightbar_rows(self.state)))
        timeline = self.query_one("#timeline", VerticalScroll)
        await timeline.remove_children()
        rows = [
            Static(
                f"{ICONS[status]} {label}",
                id=f"step-{step}",
                classes=f"step {status}",
            )
            for step, label, status in self.state.steps()
        ]
        if rows:
            await timeline.mount_all(rows)

    def onchain_text(self):
        return "\n".join(
            [
                "[b]on-chain[/b]",
                fmt_sat(self.state.balance(0)),
                fmt_delta(self.state.delta(0)),
            ]
        )

    def ecash_text(self):
        return "\n".join(
            [
                "[b]ecash[/b]",
                fmt_sat(self.state.ecash_current()),
                fmt_delta(self.state.ecash_delta()),
            ]
        )

    def held_text(self):
        held = self.state.find("held")
        if held is None:
            return "[b]HELD[/b]\n[dim]waiting for the mint[/dim]"
        margin = self.state.held_margin()
        accepted = self.state.find("checks_passed")
        pending = accepted is None and self.state.phase() not in ("aborted", "failed")
        color = "yellow" if pending else ("green" if accepted is not None else "red")
        margin_text = "unknown" if margin is None else f"{margin:+d}"
        label = " checking" if pending else ""
        lines = [
            "[b]HELD[/b]",
            f"settle_deadline {held.get('settle_deadline')}",
            f"locktime        {held.get('locktime')}",
            f"margin          [{color}]{margin_text}{label}[/{color}]",
        ]
        if accepted is not None:
            lines.append(f"[{color}]safe to fund, accepted margin {accepted.get('margin'):+d}[/{color}]")
        elif self.state.phase() in ("aborted", "failed"):
            lines.append(f"[{color}]not safe to fund[/{color}]")
        return "\n".join(lines)

    def detail_text(self):
        phase = self.state.phase()
        terminal = self.state.terminal()
        lines = []
        settles_by = self.state.settles_by()
        if settles_by:
            lines.append(f"[yellow]client offline[/yellow]: the {escape(settles_by)} settles the lockup")
        watch = self.state.find("watch_started")
        if watch is not None:
            lines.append("watcher watches the lockup")
        if phase == "aborted":
            lines.append(
                f"[bold red]aborted[/bold red] at stage {escape(str(terminal.get('stage')))}"
            )
            lines.append(f"[red]{escape(str(terminal.get('reason')))}[/red]")
        elif phase == "failed":
            lines.append(
                f"[bold red]failed[/bold red] at stage {escape(str(terminal.get('stage')))}"
            )
            lines.append(f"[red]{escape(str(terminal.get('error')))}[/red]")
        else:
            settled = self.state.find("settled")
            if settled is not None:
                lines.append(f"[green]settled by {escape(str(settled.get('by')))}[/green]")
            minted = self.state.find("minted")
            if minted is not None:
                lines.append(f"[green]minted {fmt_sat(minted.get('amount'))}[/green]")
            if not lines:
                lines.append(f"[dim]waiting for the next step ({phase})[/dim]")
        return "\n".join(lines)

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
