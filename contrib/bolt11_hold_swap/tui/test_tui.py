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


async def wait_for(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


def state_of(case, upto=None):
    state = tui.SwapState()
    records = tui.read_records(FIXTURES / f"{case}.jsonl")
    for record in records if upto is None else records[:upto]:
        state.add(record)
    return state


def cards_of(case, upto=None):
    return {
        panel["id"]: "\n".join(panel["lines"])
        for panel in tui.card_panels(state_of(case, upto))
    }


def lane_of(case, upto=None):
    return tui.lane_rows(state_of(case, upto))


def test_happy_cards():
    cards = cards_of("happy")
    assert "4,552,500 sat" in cards["client"]
    assert "-447,500" in cards["client"]
    assert "400,000 sat" in cards["client"]
    assert "+400,000" in cards["client"]
    assert f"lockup {tui.UNLOCKED} claimed by bob" in cards["client"]
    assert "knows: H, P" in cards["client"]
    assert "DONE" in cards["client"]
    assert "LN out 400,000 sat" in cards["bob"]
    assert f"lockup {tui.UNLOCKED} claimed" in cards["bob"]
    assert "knows: P (secret)" in cards["bob"]
    assert "claimed" in cards["bob"]
    assert "issued 400,000 sat" in cards["mint"]
    assert f"HTLC {tui.UNLOCKED} SETTLED" in cards["mint"]
    assert "H \u2192 P \u2713 (client)" in cards["mint"]
    assert "SETTLED" in cards["mint"]


def test_happy_lane():
    rows = lane_of("happy")
    assert [row["event"] for row in rows] == [
        "started", "swap_requested", "quote_created", "held", "checks_passed",
        "funded", "claimed", "settled", "minted",
    ]
    assert rows[0]["text"].startswith("Client")
    assert "swap request" in rows[0]["text"]
    assert "H + lockup script" in rows[1]["text"]
    assert "quote(H)" in rows[2]["text"]
    assert "pay HTLC \u2192 HELD" in rows[3]["text"]
    assert "checks ok" in rows[4]["text"]
    assert "fund lockup" in rows[5]["text"] and tui.CHAIN in rows[5]["text"]
    assert "claim, P revealed" in rows[6]["text"] and tui.CHAIN in rows[6]["text"]
    assert "settle(P) by client" in rows[7]["text"]
    assert "mint ecash" in rows[8]["text"]
    assert rows[8]["current"] and not any(row["current"] for row in rows[:-1])
    assert not any(row["bad"] for row in rows)


def test_lane_renders_past_dim_and_current_bold():
    rendered = tui.lane_text(state_of("happy"))
    lines = rendered.splitlines()
    assert len(lines) == 9
    assert all(line.startswith("[dim]  ") for line in lines[:-1])
    assert lines[-1].startswith("[bold]\u25b6 ")


def test_lane_hides_future_rows():
    rows = lane_of("happy", upto=5)
    assert [row["event"] for row in rows] == [
        "started", "swap_requested", "quote_created", "held"]
    assert rows[-1]["current"]


def test_auto_cards_and_lane():
    cards = cards_of("auto")
    assert f"OFFLINE \U0001f4a4" in cards["client"]
    assert "knows: H" in cards["client"]
    assert "knows: H, P" not in cards["client"]
    assert f"lockup {tui.LOCKED} 424,500 sat" in cards["client"]
    assert f"HTLC {tui.UNLOCKED} SETTLED" in cards["mint"]
    assert "H \u2192 P \u2713 (mint)" in cards["mint"]
    assert "SETTLED" in cards["mint"]
    rows = lane_of("auto")
    assert "quote(H, lockup)" in rows[2]["text"]
    assert "settle(P) by mint" in rows[-2]["text"]
    assert "mint ecash" in rows[-1]["text"]


def test_offline_cards_and_lane():
    cards = cards_of("offline")
    assert f"OFFLINE \U0001f4a4" in cards["client"]
    assert f"lockup {tui.UNLOCKED} claimed by bob" in cards["client"]
    assert "knows: H" in cards["client"]
    assert "H \u2192 P \u2713 (watcher)" in cards["mint"]
    assert "SETTLED" in cards["mint"]
    rows = lane_of("offline")
    texts = [row["text"] for row in rows]
    assert any("watching lockup" in row for row in texts)
    assert any("settle(P) by watcher" in row for row in texts)
    assert any(row.count("watcher") == 1 for row in texts)
    watch = [row for row in rows if row["event"] == "watch_started"][0]
    assert "watching lockup" in watch["text"]
    assert tui.CHAIN in watch["text"]


def test_held_cards_and_lane():
    cards = cards_of("held")
    assert f"OFFLINE \U0001f4a4" in cards["client"]
    assert f"lockup {tui.LOCKED} 424,500 sat" in cards["client"]
    assert "-447,500 lost" in cards["client"]
    assert "quote cancelled" in cards["bob"]
    assert f"HTLC {tui.CANCELLED} CANCELLED" in cards["mint"]
    assert "CANCELLED" in cards["mint"]
    assert "knows: H" in cards["mint"]
    assert "issued \u2014" in cards["mint"]
    rows = lane_of("held")
    assert rows[-1]["event"] == "failed"
    assert rows[-1]["bad"] and rows[-1]["current"]
    assert "cancelled" in rows[-1]["text"]
    assert not any("settle(P)" in row["text"] for row in rows)


def test_abort_cards_and_lane():
    cards = cards_of("abort")
    assert "5,000,000 sat" in cards["client"]
    assert "\u00b10" in cards["client"]
    assert "lockup \u2014 never funded" in cards["client"]
    assert "\u26d4 refuse to fund: D \u2264 T + margin" in cards["client"]
    assert "ONLINE" in cards["client"]
    assert "LN out 400,000 sat" in cards["bob"]
    assert "waiting funding" in cards["bob"]
    assert "HELD, deadline 825" in cards["mint"]
    rows = lane_of("abort")
    assert [row["event"] for row in rows] == [
        "started", "swap_requested", "quote_created", "held", "aborted"]
    assert "\u26d4 refuse to fund" in rows[-1]["text"]
    assert rows[-1]["bad"]
    assert tui.lane_text(state_of("abort")).splitlines()[-1].startswith("[bold red]\u25b6 ")


def test_acting_cards_follow_the_current_event():
    assert tui.acting_cards(state_of("abort")) == {"client"}
    assert tui.acting_cards(state_of("held")) == {"mint"}
    assert tui.acting_cards(state_of("happy")) == {"mint"}
    assert tui.acting_cards(tui.SwapState()) == set()
    assert tui.acting_cards(state_of("happy", upto=3)) == {"bob"}
    assert tui.acting_cards(state_of("happy", upto=4)) == {"mint"}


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


@pytest.mark.asyncio
async def test_app_renders_cards_lane_and_height_bar():
    app = make_app("happy")
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert "Client (user)" in str(app.query_one("#client", Static).border_title)
        assert "4,552,500 sat" in text(app, "#client")
        assert "LN out 400,000 sat" in text(app, "#bob")
        assert "SETTLED" in text(app, "#mint")
        assert app.query_one("#mint", Static).has_class("acting")
        assert not app.query_one("#client", Static).has_class("acting")
        assert "mint ecash" in text(app, "#lane-body")
        assert "1185" in text(app, "#heightbar")
        assert "green" in text(app, "#heightbar")


@pytest.mark.parametrize("case", tui.CASES)
@pytest.mark.asyncio
async def test_fixture_widgets_show_the_final_state(case):
    app = make_app(case)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        for panel in tui.card_panels(app.state):
            assert text(app, f"#{panel['id']}") == "\n".join(panel["lines"])
        assert text(app, "#lane-body") == tui.lane_text(app.state)
        assert "\n".join(tui.heightbar_rows(app.state)) == text(app, "#heightbar")
        rows = tui.lane_rows(app.state)
        assert rows[-1]["current"]
        assert sum(line.startswith("[bold") for line in text(app, "#lane-body").splitlines()) == 1


@pytest.mark.asyncio
async def test_replay_streams_lane_rows():
    app = tui.SwapApp(replay=FIXTURES / "happy.jsonl", speed=400, pace=0)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert await wait_for(lambda: bool(app.state.events))
        assert await wait_for(lambda: app.state.phase() == "done", timeout=30)
        assert "mint ecash" in text(app, "#lane-body")
        assert "DONE" in text(app, "#client")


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
        assert "mint ecash" in text(app, "#lane-body")
        assert f"HTLC {tui.UNLOCKED} SETTLED" in text(app, "#mint")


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
        assert "+400,000" in text(app, "#client")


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


def test_read_result_ignores_other_lines(tmp_path):
    path = tmp_path / "run.log"
    path.write_text("[1] start auto\n[2] ok\nRESULT auto PASS 42s\n", encoding="utf-8")
    assert tui.read_result(path) == "RESULT auto PASS 42s"
    assert tui.read_result(tmp_path / "missing.log") is None


@pytest.mark.asyncio
async def test_paced_events_highlight_and_flash_the_acting_card(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("", encoding="utf-8")
    app = tui.SwapApp(follow=path, pace=0, step=True)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        with path.open("a", encoding="utf-8") as stream:
            stream.write('{"event": "started", "amount_sat": 400000}\n')
        assert await wait_for(lambda: app.queue.queued == 1)
        assert not app.query_one("#client", Static).has_class("acting")
        await pilot.press("space")
        assert app.query_one("#client", Static).has_class("acting")
        assert app.query_one("#client", Static).has_class("flash")
        assert not app.query_one("#bob", Static).has_class("acting")
        assert "LN out \u2014" in text(app, "#bob")
        assert "knows: \u2014" in text(app, "#bob")


def test_auto_mint_watches_the_lockup_while_it_waits():
    cards = cards_of("auto", upto=9)
    assert "\U0001f441 WATCHING lockup" in cards["mint"]
    assert "SETTLED" not in cards["mint"]
    assert "waiting to claim" in cards["bob"]


def refunded_state():
    state = tui.SwapState()
    for record in tui.read_records(FIXTURES / "happy.jsonl")[:6]:
        state.add(record)
    state.add({"event": "refunded", "refund_txid": "dd" * 32, "locktime": 845})
    return state


def test_refunded_row_is_a_chain_hop_for_the_client():
    state = refunded_state()
    rows = tui.lane_rows(state)
    assert rows[-1]["event"] == "refunded"
    assert rows[-1]["current"]
    assert "refund lockup" in rows[-1]["text"]
    assert tui.CHAIN in rows[-1]["text"]
    assert tui.acting_cards(state) == {"client"}
    assert f"lockup {tui.UNLOCKED} refunded" in "\n".join(tui.client_lines(state))


def started_only():
    state = tui.SwapState()
    state.add({"event": "started", "amount_sat": 400000, "auto_settle": False,
               "exit_after_broadcast": False})
    return state


def card_text(state, name):
    return next(panel["lines"] for panel in tui.card_panels(state) if panel["id"] == name)


def test_cards_after_only_started_know_and_hold_nothing():
    state = started_only()
    client = card_text(state, "client")
    bob = card_text(state, "bob")
    mint = card_text(state, "mint")
    assert client[0] == "on-chain \u2014"
    assert client[1] == "ecash \u2014"
    assert client[2] == "lockup \u2014 none"
    assert client[3] == "knows: \u2014"
    assert client[4] == "[green]ONLINE[/green]"
    assert bob[0] == "LN out \u2014"
    assert bob[1] == "lockup \u2014"
    assert bob[2] == "knows: \u2014"
    assert bob[3] == "waiting swap"
    assert mint[0] == "issued \u2014"
    assert mint[1] == "HTLC \u2014 waiting"
    assert mint[2] == "knows: \u2014"
    assert mint[3] == "\u2014"


def test_cards_before_the_first_event_are_idle():
    cards = {panel["id"]: panel["lines"] for panel in tui.card_panels(tui.SwapState())}
    assert cards["client"][3:] == ["knows: \u2014", "\u2014", ""]
    assert cards["bob"][0] == "LN out \u2014"
    assert cards["mint"][3] == "\u2014"


def test_knowledge_follows_the_events():
    assert card_text(started_only(), "client")[3] == "knows: \u2014"
    after_request = state_of("happy", upto=3)
    assert card_text(after_request, "client")[3] == "knows: H"
    assert card_text(after_request, "bob")[2] == "knows: P (secret), H"
    assert card_text(after_request, "mint")[2] == "knows: \u2014"
    after_quote = state_of("happy", upto=4)
    assert card_text(after_quote, "mint")[2] == "knows: H"
    final = state_of("happy")
    assert card_text(final, "client")[3] == "knows: H, P"
    assert card_text(final, "mint")[2] == "H \u2192 P \u2713 (client)"
