#!/usr/bin/env python3
import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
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

    def held_margin(self):
        held = self.find("held")
        if not held:
            return None
        deadline = held.get("settle_deadline")
        locktime = held.get("locktime")
        if isinstance(deadline, int) and isinstance(locktime, int):
            return deadline - locktime
        return None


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
        Binding("q", "quit", "quit"),
    ]

    def __init__(self, *, replay=None, follow=None, speed=1.0, runner=None, poc_root=None):
        super().__init__()
        self.state = SwapState()
        self.replay = Path(replay) if replay else None
        self.follow = Path(follow) if follow else None
        self.speed = speed
        self.runner = runner or PocCaseRunner(poc_root)
        self.case = None
        self.events_path = None

    def compose(self) -> ComposeResult:
        yield Static(f"bolt11_hold demo \u2014 {self.SUB_TITLE}", id="title")
        with Horizontal(id="body"):
            with Vertical(id="onchain-column"):
                yield Static(id="onchain", classes="panel")
            with Vertical(id="middle-column"):
                yield VerticalScroll(id="timeline")
                yield Static(id="detail")
            with Vertical(id="right-column"):
                yield Static(id="ecash", classes="panel")
                yield Static(id="held", classes="panel")
        with Horizontal(id="controls"):
            for case in CASES:
                yield Button(case, id=f"case-{case}")
        yield Static(id="mode")
        yield Static(id="result")
        yield Footer()

    async def on_mount(self):
        if self.replay is not None:
            self.query_one("#mode", Static).update(f"replay {self.replay.stem}")
            if self.speed > 0:
                self.replay_worker(self.replay, self.speed)
            else:
                for record in read_records(self.replay):
                    self.state.add(record)
                await self.refresh_panels()
        elif self.follow is not None:
            self.query_one("#mode", Static).update(f"follow {self.follow.stem}")
            self.follow_worker(self.follow)
        else:
            self.query_one("#mode", Static).update("live: pick a scenario below")
        await self.refresh_panels()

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
            lines.append(f"watcher watches {escape(Path(str(watch.get('file'))).name)}")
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
        self.query_one("#mode", Static).update(escape(text))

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
            self.state.add(record)
            await self.refresh_panels()
            await asyncio.sleep(0)

    @work(exclusive=True, group="stream")
    async def follow_worker(self, path):
        await self.stream(path)

    @work(exclusive=True, group="stream")
    async def live_worker(self, case):
        self.case = case
        self.state = SwapState()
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
                for record in records:
                    self.state.add(record)
                await self.refresh_panels()
            if log_path is not None:
                result = read_result(log_path)
                if result:
                    records = tail.records()
                    if records:
                        for record in records:
                            self.state.add(record)
                        await self.refresh_panels()
                    self.show_result(result)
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
    parser.add_argument("--poc-root", help="POC root holding scripts/poc-case.sh")
    args = parser.parse_args(argv)
    if args.speed < 0:
        parser.error("--speed must not be negative")
    app = SwapApp(
        replay=args.replay,
        follow=args.follow,
        speed=args.speed,
        poc_root=args.poc_root,
    )
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
