"""read_file: binary files aren't dumped, other encodings are readable, every read is capped."""

import pytest

from joshu.tools import filesystem_tools
from joshu.tools.filesystem_tools import READ_MAX_CHARS, read_file_tool


@pytest.fixture
def workspace(tmp_path):
    filesystem_tools.set_workspace_root(tmp_path)
    yield tmp_path
    filesystem_tools._workspace_root = None


def test_a_binary_file_is_described_not_dumped(workspace):
    (workspace / "app.bin").write_bytes(b"\x00\x01\x02" * 500_000)

    result = read_file_tool("app.bin")

    assert result["success"] and result["is_binary"]
    assert len(result["content"]) < 1000
    assert "1500000 bytes" in result["content"]


def test_text_in_another_encoding_is_read_as_text(workspace):
    (workspace / "notes.txt").write_bytes("caf\xe9 cr\xe8me\n".encode("latin-1"))

    result = read_file_tool("notes.txt")

    assert result["success"] and not result["is_binary"]
    assert "caf" in result["content"] and "cr" in result["content"]
    assert "UTF-8" in result.get("note", "")


def test_one_huge_line_is_cut(workspace):
    (workspace / "min.js").write_text("x" * (READ_MAX_CHARS * 3), encoding="utf-8")

    result = read_file_tool("min.js")

    assert len(result["content"]) <= READ_MAX_CHARS + 200
    assert "note" in result


def test_a_line_range_is_capped_too(workspace):
    (workspace / "big.txt").write_text(("y" * 1000 + "\n") * 200, encoding="utf-8")

    result = read_file_tool("big.txt", start_line=1, end_line=200)

    assert len(result["content"]) <= READ_MAX_CHARS + 200
    assert "start_line=" in result.get("note", "")
