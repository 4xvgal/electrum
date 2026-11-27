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
    return tui.SwapApp(replay=FIXTURES / f"{case}.jsonl", speed=0, pace=0, **kwargs)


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
    app = tui.SwapApp(replay=events, speed=0, pace=0)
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
    app = tui.SwapApp(replay=FIXTURES / "happy.jsonl", speed=400, pace=0)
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
    app = tui.SwapApp(runner=runner, pace=0)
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
    app = tui.SwapApp(runner=runner, pace=0)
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
    app = tui.SwapApp(runner=runner, pace=0)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.press("a")
        assert await wait_for(lambda: bool(app.state.events))
        await pilot.press("q")
    assert runner.stops == 1


@pytest.mark.asyncio
async def test_follow_reads_appended_lines(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("", encoding="utf-8")
    app = tui.SwapApp(follow=path, pace=0)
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


def state_of(case, upto=None):
    state = tui.SwapState()
    records = tui.read_records(FIXTURES / f"{case}.jsonl")
    for record in records if upto is None else records[:upto]:
        state.add(record)
    return state


EDGE_STATES = {
    "happy": {"htlc": "done", "lockup": "done", "claim": "done", "settle": "done", "ecash": "done"},
    "auto": {"htlc": "done", "lockup": "done", "claim": "future", "settle": "done", "ecash": "done"},
    "offline": {"htlc": "done", "lockup": "done", "claim": "done", "settle": "done", "ecash": "done"},
    "held": {"htlc": "cancelled", "lockup": "done", "claim": "future", "settle": "blocked",
             "ecash": "future"},
    "abort": {"htlc": "done", "lockup": "blocked", "claim": "future", "settle": "future",
              "ecash": "future"},
}


@pytest.mark.parametrize("case", tui.CASES)
def test_fixture_edge_states(case):
    assert state_of(case).edge_states() == EDGE_STATES[case]


@pytest.mark.parametrize("case,color,status", [
    ("happy", "green", "safe"),
    ("auto", "green", "safe"),
    ("offline", "green", "safe"),
    ("held", "red", "unsafe"),
    ("abort", "red", "unsafe"),
])
def test_fixture_height_bar(case, color, status):
    rows = tui.heightbar_rows(state_of(case))
    assert len(rows) == 3
    assert f"[{color}]" in rows[1]
    assert status in rows[2]
    assert "CANCELLED" not in rows[2]


def test_height_bar_waits_for_held():
    state = state_of("abort", upto=1)
    assert "waiting for HELD" in tui.heightbar_rows(state)[1]


def test_height_bar_marks_cancelled_after_the_deadline():
    state = state_of("held")
    state.add({"event": "height", "height": 1000})
    rows = tui.heightbar_rows(state)
    assert "CANCELLED" in rows[2]
    assert "now 1000" in rows[2]
    assert "\u25b2" in rows[0]


def test_height_bar_moves_the_now_marker_past_the_deadline():
    state = state_of("held")
    scale = tui.heightbar_rows(state)[0]
    start = scale.index("\u25b2")
    state.add({"event": "height", "height": 900})
    scale = tui.heightbar_rows(state)[0]
    middle = scale.index("\u25b2")
    state.add({"event": "height", "height": 1000})
    rows = tui.heightbar_rows(state)
    scale = rows[0]
    after = scale.index("\u25b2")
    assert start < middle < after
    assert len({scale.index("T"), scale.index("D"), after}) == 3
    assert "CANCELLED" in rows[2]
    assert "now 1000" in rows[2]


def test_flow_marks_the_settled_edges_and_locks():
    rows = "\n".join(tui.flow_rows(state_of("happy")))
    assert "bob \u2500\u2500\u2500 HTLC 400,000 HELD \u2500\u2500\u25b6 Mint" in rows
    assert f"Mint {tui.UNLOCKED}" in rows
    assert f"Lockup {tui.UNLOCKED}" in rows
    assert "client \u2500\u2500\u2500 settle(P)" in rows
    assert "CANCELLED" not in rows


def test_flow_crosses_the_lockup_when_aborted():
    rows = "\n".join(tui.flow_rows(state_of("abort")))
    assert "User \u2500\u2500\u2500 BTC lockup \u2500\u2500\u2717 Lockup" in rows


def test_flow_shows_the_cancelled_mint_and_the_lost_user():
    rows = "\n".join(tui.flow_rows(state_of("held")))
    assert "CANCELLED" in rows
    assert "bob claimed, user lost" in rows
    assert "watcher \u2500\u2500\u2500 settle(P) \u2500\u2500\u2717 Mint" in rows


def test_flow_shows_the_watcher_while_waiting():
    records = tui.read_records(FIXTURES / "offline.jsonl")
    upto = [index for index, record in enumerate(records) if record["event"] == "offline"][0] + 1
    rows = "\n".join(tui.flow_rows(state_of("offline", upto=upto)))
    assert "watching lockup (watcher)" in rows
    assert "done" not in rows


def test_flow_animates_only_the_active_edge():
    rows = tui.flow_rows(state_of("held", upto=6))
    active = [row for row in rows if "bold yellow" in row]
    assert len(active) == 1
    assert tui.DASH_FRAMES[0] in active[0]
    moved = [row for row in tui.flow_rows(state_of("held", upto=6), frame=1) if "bold yellow" in row]
    assert tui.DASH_FRAMES[1] in moved[0]


def test_pacing_queue_holds_each_step_for_the_dwell():
    now = [100.0]
    queue = tui.PacingQueue(dwell=1.5, clock=lambda: now[0])
    queue.push({"event": "started"})
    assert queue.next()["event"] == "started"
    queue.push({"event": "held"})
    assert queue.next() is None
    now[0] += 1.4
    assert queue.next() is None
    now[0] += 0.1
    assert queue.next()["event"] == "held"


def test_pacing_queue_step_mode_needs_space():
    now = [0.0]
    queue = tui.PacingQueue(dwell=1.5, step=True, clock=lambda: now[0])
    queue.push({"event": "started"})
    assert queue.next() is None
    assert queue.advance()["event"] == "started"
    queue.push({"event": "held"})
    assert queue.advance() is None
    now[0] += 1.5
    assert queue.advance()["event"] == "held"


def test_pacing_queue_pauses():
    queue = tui.PacingQueue(dwell=0, clock=lambda: 0.0)
    queue.push({"event": "started"})
    assert queue.toggle()
    assert queue.next() is None
    assert queue.advance() is None
    assert not queue.toggle()
    assert queue.next()["event"] == "started"


def test_pacing_queue_coalesces_heights():
    queue = tui.PacingQueue(dwell=0, clock=lambda: 0.0)
    queue.push({"event": "height", "height": 10})
    queue.push({"event": "height", "height": 11})
    queue.push({"event": "settled"})
    queue.push({"event": "height", "height": 12})
    assert [record["height"] for record in queue.items if record["event"] == "height"] == [12]
    assert [record["event"] for record in queue.items] == ["height", "settled"]
    assert queue.queued == 2


@pytest.mark.asyncio
async def test_app_renders_the_flow_and_the_height_bar():
    app = make_app("happy")
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert "HTLC 400,000 HELD" in text(app, "#flow")
        assert f"Lockup {tui.UNLOCKED}" in text(app, "#flow")
        assert "1185" in text(app, "#heightbar")
        assert "green" in text(app, "#heightbar")


@pytest.mark.asyncio
async def test_paced_stream_drains_before_the_result(tmp_path, monkeypatch):
    monkeypatch.setenv("POC_STACK_STATE", str(tmp_path / "stack"))
    runner = FakeRunner({"auto": None}, tmp_path)
    app = tui.SwapApp(runner=runner, pace=0.1)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.press("a")
        assert await wait_for(lambda: bool(app.state.events))
        assert await wait_for(lambda: "queued" in text(app, "#mode"))
        assert await wait_for(lambda: "RESULT auto" in text(app, "#result"), timeout=30)
        assert app.queue.queued == 0
        assert len(app.state.events) == len(tui.read_records(FIXTURES / "auto.jsonl"))


@pytest.mark.asyncio
async def test_step_mode_advances_with_space_and_pauses_with_p(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("", encoding="utf-8")
    app = tui.SwapApp(follow=path, pace=0, step=True)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        lines = (FIXTURES / "happy.jsonl").read_text(encoding="utf-8").splitlines()[:4]
        with path.open("a", encoding="utf-8") as stream:
            stream.write("\n".join(lines) + "\n")
        assert await wait_for(lambda: app.queue.queued == 4)
        assert app.state.events == []
        await pilot.press("space")
        assert len(app.state.events) == 1
        await pilot.press("space")
        assert len(app.state.events) == 2
        await pilot.press("p")
        await pilot.press("space")
        assert len(app.state.events) == 2
        assert "paused" in text(app, "#mode")


@pytest.mark.parametrize("case", tui.CASES)
@pytest.mark.asyncio
async def test_fixture_widgets_show_the_final_state(case):
    app = make_app(case)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        flow = text(app, "#flow")
        bar = text(app, "#heightbar")
        assert "HTLC 400,000" in flow
        assert ("CANCELLED" in flow) == (case == "held")
        assert "watching lockup" not in flow
        assert "waiting for HELD" not in bar
        assert "\n".join(tui.heightbar_rows(app.state)) == bar
        assert len(flow.splitlines()) <= 6
