"""Tests for ToolScheduler output truncation."""

from pathlib import Path

from joshu.core.tool_scheduler import CoreToolScheduler, ToolSchedulerConfig


def test_truncate_output_saves_full_output_and_reports_path():
    scheduler = CoreToolScheduler(ToolSchedulerConfig(max_output_display=20, save_full_output=True))
    full_output = "A" * 50 + "\nend"
    result = scheduler.truncate_output(full_output, call_id="call-123")

    saved = scheduler._output_files.get("call-123")
    assert saved is not None
    saved_path = Path(saved)
    try:
        assert saved_path.is_file(), f"Expected saved output file at {saved_path}"
        assert saved_path.read_text(encoding="utf-8") == full_output
        assert str(saved_path) in result
    finally:
        saved_path.unlink(missing_ok=True)


def test_truncate_output_without_saving_when_disabled():
    scheduler = CoreToolScheduler(
        ToolSchedulerConfig(max_output_display=10, save_full_output=False)
    )
    result = scheduler.truncate_output("0123456789abcdef", call_id="call-456")

    assert result.startswith("0123456789")
    assert "6 chars hidden" in result
    assert "call-456" not in scheduler._output_files
