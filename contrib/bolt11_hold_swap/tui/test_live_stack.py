import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
from textual.widgets import Static

sys.path.insert(0, str(Path(__file__).resolve().parent))

import app as tui

LIVE = os.environ.get("POC_TUI_LIVE") == "1"

pytestmark = pytest.mark.skipif(
    not LIVE, reason="needs the running regtest stack, set POC_TUI_LIVE=1"
)


@pytest.mark.asyncio
async def test_live_auto_case_against_the_stack():
    app = tui.SwapApp(runner=tui.PocCaseRunner())
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.press("a")
        deadline = time.monotonic() + 900
        result = ""
        while time.monotonic() < deadline:
            result = str(app.query_one("#result", Static).content)
            if "RESULT" in result:
                break
            await asyncio.sleep(0.5)
        assert "RESULT auto PASS" in result, result
        assert app.state.settles_by() == "mint"
        assert app.state.phase() == "done"
        assert "SETTLED" in str(app.query_one("#mint", Static).content)
        assert "H \u2192 P \u2713 (mint)" in str(app.query_one("#mint", Static).content)
        assert "+400,000" in str(app.query_one("#client", Static).content)
        assert "mint ecash" in str(app.query_one("#lane-body", Static).content)
