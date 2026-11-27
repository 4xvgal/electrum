import asyncio
import sys
import threading
import time
from pathlib import Path

import pytest
from textual.widgets import Static

sys.path.insert(0, str(Path(__file__).resolve().parent))

import app as tui

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "events"
SIZE = (120, 34)


def make_app(case, **kwargs):
    return tui.SwapApp(replay=FIXTURES / f"{case}.jsonl", speed=0, **kwargs)


def text(app, selector):
    return str(app.query_one(selector, Static).content)


def step(app, name):
    return app.query_one(f"#step-{name}")


async def wait_for(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


@pytest.mark.asyncio
async def test_happy_scenario():
    app = make_app("happy")
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert "4,552,500 sat" in text(app, "#onchain")
        assert "-447,500" in text(app, "#onchain")
        assert "400,000 sat" in text(app, "#ecash")
        assert "+400,000" in text(app, "#ecash")
        assert app.state.phase() == "done"
        assert all("done" in row.classes for row in app.query(".step"))
        assert "settled by client" in text(app, "#detail")
        assert "minted 400,000 sat" in text(app, "#detail")
        assert "safe to fund" in text(app, "#held")
        assert "green" in text(app, "#held")
        assert not app.query("#step-watch_started")


@pytest.mark.asyncio
async def test_auto_scenario():
    app = make_app("auto")
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert app.state.settles_by() == "mint"
        assert "the mint settles the lockup" in text(app, "#detail")
        assert "settled by mint" in text(app, "#detail")
        assert "400,000 sat" in text(app, "#ecash")
        assert "done" in step(app, "offline").classes
        assert app.state.phase() == "done"
        assert not app.query("#step-watch_started")


@pytest.mark.asyncio
async def test_offline_scenario():
    app = make_app("offline")
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert app.state.settles_by() == "watcher"
        assert "the watcher settles the lockup" in text(app, "#detail")
        assert "settled by watcher" in text(app, "#detail")
        assert "watcher watches" in text(app, "#detail")
        assert "done" in step(app, "watch_started").classes
        assert "+400,000" in text(app, "#ecash")


@pytest.mark.asyncio
async def test_held_scenario():
    app = make_app("held")
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert app.state.phase() == "failed"
        assert app.state.settles_by() == "watcher"
        assert "failed" in step(app, "settled").classes
        assert "done" in step(app, "offline").classes
        assert "pending" in step(app, "minted").classes
        assert "at stage settle" in text(app, "#detail")
        assert "cancelled" in text(app, "#detail")
        assert "0 sat" in text(app, "#ecash")


@pytest.mark.asyncio
async def test_abort_scenario():
    app = make_app("abort")
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert app.state.phase() == "aborted"
        assert app.state.failed_step() == "checks_passed"
        assert "failed" in step(app, "checks_passed").classes
        assert "pending" in step(app, "funded").classes
        assert "at stage checks" in text(app, "#detail")
        assert "settle_deadline" in text(app, "#detail")
        assert "5,000,000 sat" in text(app, "#onchain")
        assert "\u00b10" in text(app, "#onchain")
        assert "not safe to fund" in text(app, "#held")
        assert not app.query("#step-offline")


@pytest.mark.asyncio
async def test_held_margin_pending_is_yellow(tmp_path):
    events = tmp_path / "pending.jsonl"
    events.write_text(
        '{"event": "started"}\n'
        '{"event": "swap_requested"}\n'
        '{"event": "quote_created"}\n'
        '{"event": "held", "settle_deadline": 1225, "locktime": 843}\n',
        encoding="utf-8",
    )
    app = tui.SwapApp(replay=events, speed=0)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert app.state.phase() == "running"
        held = text(app, "#held")
        assert "+382" in held
        assert "checking" in held
        assert "yellow" in held
        assert "red" not in held
        assert "green" not in held


@pytest.mark.asyncio
async def test_replay_streams_steps():
    app = tui.SwapApp(replay=FIXTURES / "happy.jsonl", speed=400)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert "active" in step(app, "started").classes or "done" in step(app, "started").classes
        assert await wait_for(lambda: app.state.phase() == "done", timeout=30)
        assert "done" in step(app, "minted").classes


@pytest.mark.asyncio
async def test_speed_zero_loads_everything_at_mount():
    app = make_app("auto")
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert len(app.state.events) == len(tui.read_records(FIXTURES / "auto.jsonl"))


def test_snapshot_happy(snap_compare):
    assert snap_compare(make_app("happy"), terminal_size=SIZE)


def test_snapshot_abort(snap_compare):
    assert snap_compare(make_app("abort"), terminal_size=SIZE)


class FakeRunner:

    def __init__(self, fixtures, log_dir):
        self.fixtures = {
            case: Path(path) if path else FIXTURES / f"{case}.jsonl"
            for case, path in fixtures.items()
        }
        self.log_dir = Path(log_dir)
        self.started = []
        self.stops = 0
        self.running = None

    def start(self, case, events_path):
        events_path = Path(events_path)
        events_path.parent.mkdir(parents=True, exist_ok=True)
        events_path.write_text("", encoding="utf-8")
        log_path = self.log_dir / f"{case}.log"
        log_path.write_text("", encoding="utf-8")
        self.started.append(case)
        self.running = threading.Event()
        self.running.set()
        feeder = threading.Thread(
            target=self.feed,
            args=(events_path, log_path, case, self.running),
            daemon=True,
        )
        feeder.start()
        return log_path

    def stop(self):
        if self.running is not None:
            self.running.clear()
            self.running = None
            self.stops += 1

    def feed(self, events_path, log_path, case, running):
        for line in self.fixtures[case].read_text(encoding="utf-8").splitlines():
            if not running.is_set():
                return
            with events_path.open("a", encoding="utf-8") as stream:
                stream.write(line + "\n")
            time.sleep(0.01)
        if not running.is_set():
            return
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(f"RESULT {case} PASS 2s\n")


@pytest.mark.asyncio
async def test_live_mode_uses_the_scenario_runner(tmp_path, monkeypatch):
    monkeypatch.setenv("POC_STACK_STATE", str(tmp_path / "stack"))
    runner = FakeRunner({"auto": None}, tmp_path)
    app = tui.SwapApp(runner=runner)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.press("a")
        assert await wait_for(lambda: "RESULT auto PASS" in text(app, "#result"))
        assert runner.started == ["auto"]
        assert app.state.phase() == "done"
        assert app.state.settles_by() == "mint"
        assert "RESULT auto PASS 2s" in text(app, "#result")
        assert "done" in step(app, "minted").classes


@pytest.mark.asyncio
async def test_live_mode_stops_the_previous_run(tmp_path, monkeypatch):
    monkeypatch.setenv("POC_STACK_STATE", str(tmp_path / "stack"))
    runner = FakeRunner({"auto": None, "offline": None}, tmp_path)
    app = tui.SwapApp(runner=runner)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.press("a")
        assert await wait_for(lambda: "RESULT auto" in text(app, "#result"))
        await pilot.press("o")
        assert await wait_for(lambda: "RESULT offline" in text(app, "#result"))
        assert runner.started == ["auto", "offline"]
        assert runner.stops == 1
        assert app.state.settles_by() == "watcher"
        await pilot.press("q")
    assert runner.stops == 2


@pytest.mark.asyncio
async def test_quit_stops_a_running_scenario(tmp_path, monkeypatch):
    monkeypatch.setenv("POC_STACK_STATE", str(tmp_path / "stack"))
    runner = FakeRunner({"auto": FIXTURES / "happy.jsonl"}, tmp_path)
    app = tui.SwapApp(runner=runner)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.press("a")
        assert await wait_for(lambda: bool(app.state.events))
        await pilot.press("q")
    assert runner.stops == 1


@pytest.mark.asyncio
async def test_follow_reads_appended_lines(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("", encoding="utf-8")
    app = tui.SwapApp(follow=path)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        lines = (FIXTURES / "auto.jsonl").read_text(encoding="utf-8")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(lines)
        assert await wait_for(lambda: app.state.phase() == "done")
        assert app.state.settles_by() == "mint"
        assert "+400,000" in text(app, "#ecash")


@pytest.mark.asyncio
async def test_jsonl_tail_reads_partial_lines(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text('{"event": "started", "amount_sat": 1}\n{"event": "bal', encoding="utf-8")
    tail = tui.JsonlTail(path)
    assert [record["event"] for record in tail.records()] == ["started"]
    with path.open("a", encoding="utf-8") as stream:
        stream.write('ances", "onchain_sat": 10, "ecash_sat": 0}\n')
    assert [record["event"] for record in tail.records()] == ["balances"]


def test_jsonl_tail_survives_truncation(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text('{"event": "started"}\n{"event": "held"}\n', encoding="utf-8")
    tail = tui.JsonlTail(path)
    assert [record["event"] for record in tail.records()] == ["started", "held"]
    path.write_text('{"event": "funded"}\n', encoding="utf-8")
    assert [record["event"] for record in tail.records()] == ["funded"]
    with path.open("a", encoding="utf-8") as stream:
        stream.write('{"event": "settled"}\n')
    assert [record["event"] for record in tail.records()] == ["settled"]


def test_state_marks_optional_steps_hidden():
    state = tui.SwapState()
    state.add({"event": "started"})
    state.add({"event": "swap_requested"})
    assert [row[0] for row in state.steps()] == [
        "started",
        "swap_requested",
        "quote_created",
        "held",
        "checks_passed",
        "funded",
        "claimed",
        "settled",
        "minted",
    ]
    assert [row[2] for row in state.steps()][:2] == ["done", "done"]
    assert [row[2] for row in state.steps()][2] == "active"


def test_read_result_ignores_other_lines(tmp_path):
    path = tmp_path / "run.log"
    path.write_text("[1] start auto\n[2] ok\nRESULT auto PASS 42s\n", encoding="utf-8")
    assert tui.read_result(path) == "RESULT auto PASS 42s"
    assert tui.read_result(tmp_path / "missing.log") is None
