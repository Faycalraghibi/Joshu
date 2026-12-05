"""The running foreground command's latest output shows under the spinner."""

import io
import sys
import threading
import time

from rich.console import Console

from joshu.tools import shell_tool
from joshu.ui.agent_ui import _Working

SCRIPT = (
    "import sys, time\n"
    "for i in range(6):\n"
    "    print(f'\\x1b[32mstep {i}\\x1b[0m', flush=True)\n"
    "    time.sleep(0.05)\n"
    "time.sleep(1.5)\n"
)


def render(working):
    out = io.StringIO()
    Console(file=out, width=80, color_system=None).print(working)
    return out.getvalue()


def test_latest_lines_show_while_running_and_clear_after(tmp_path):
    script = tmp_path / "steps.py"
    script.write_text(SCRIPT, encoding="utf-8")
    result = {}
    runner = threading.Thread(
        target=lambda: result.update(
            shell_tool.run_detachable(f'"{sys.executable}" "{script}"', timeout=20)
        )
    )
    runner.start()
    deadline = time.monotonic() + 10
    while "step 5" not in shell_tool.foreground_tail() and time.monotonic() < deadline:
        time.sleep(0.05)

    tail = shell_tool.foreground_tail()
    shown = render(_Working("Running"))
    runner.join(20)

    assert tail == ["step 2", "step 3", "step 4", "step 5"]  # colors stripped, last 4
    assert "│ step 5" in shown and "│ step 1" not in shown
    assert result["success"] and "step 0" in result["stdout"]  # the model still gets it all
    assert shell_tool.foreground_tail() == []
    assert "│" not in render(_Working("Thinking"))


def test_long_lines_are_cut():
    shell_tool._show_live("x" * 1000 + "\n")
    try:
        assert len(shell_tool.foreground_tail()[-1]) == shell_tool.LIVE_LINE_CHARS
    finally:
        shell_tool._live_tail.clear()
