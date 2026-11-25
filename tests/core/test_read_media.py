"""read_file on images (shown to the model) and PDFs (text, when pypdf is installed)."""

import sys
import types

from test_agent_loop import FakeClient, call, make_agent, text, workspace  # noqa: F401

from joshu.core.config import get_config_manager
from joshu.tools.filesystem_tools import read_file_tool

PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00"
    b"\x00\x00\x00IEND\xaeB`\x82"
)


def image_parts(messages):
    parts = []
    for m in messages:
        if m.get("role") == "user" and isinstance(m.get("content"), list):
            parts += [p for p in m["content"] if p.get("type") == "image_url"]
    return parts


def test_read_file_on_an_image_says_it_is_attached(workspace):  # noqa: F811
    (workspace / "shot.png").write_bytes(PNG)

    result = read_file_tool("shot.png")

    assert result["success"] and result["is_image"]
    assert "attached" in result["content"]


def test_the_image_is_sent_to_the_model_after_the_tool_results(workspace):  # noqa: F811
    (workspace / "shot.png").write_bytes(PNG)
    client = FakeClient([call("read_file", path="shot.png"), text("A red pixel.")])
    agent = make_agent(client)

    agent.run("what is in shot.png?")

    second = client.requests[1]
    tool_at = max(i for i, m in enumerate(second) if m.get("role") == "tool")
    after = second[tool_at + 1 :]
    parts = image_parts(after)
    assert len(parts) == 1
    assert parts[0]["image_url"]["url"].startswith("data:image/png;base64,")


def test_images_are_not_attached_when_turned_off(workspace):  # noqa: F811
    (workspace / "shot.png").write_bytes(PNG)
    get_config_manager().set("read_images", False)
    client = FakeClient([call("read_file", path="shot.png"), text("ok")])

    make_agent(client).run("look")

    assert image_parts(client.requests[1]) == []


def test_a_denied_read_attaches_nothing(workspace):  # noqa: F811
    (workspace / ".env.png").write_bytes(PNG)  # protected name: asks, and nobody can approve
    client = FakeClient([call("read_file", path=".env.png"), text("ok")])

    make_agent(client).run("look")

    assert image_parts(client.requests[1]) == []


def test_a_too_large_image_is_not_attached(workspace, monkeypatch):  # noqa: F811
    from joshu.core import images

    monkeypatch.setattr(images, "MAX_IMAGE_BYTES", 10)
    (workspace / "big.png").write_bytes(PNG)

    result = read_file_tool("big.png")

    assert result["success"] and not result.get("is_image")
    assert "too large" in result["content"]


def fake_pypdf(pages):
    module = types.ModuleType("pypdf")

    class Page:
        def __init__(self, text):
            self._text = text

        def extract_text(self):
            return self._text

    class PdfReader:
        def __init__(self, path):
            self.pages = [Page(t) for t in pages]

    module.PdfReader = PdfReader
    return module


def test_pdf_text_is_read_by_page(workspace, monkeypatch):  # noqa: F811
    monkeypatch.setitem(sys.modules, "pypdf", fake_pypdf([f"page {n}" for n in range(1, 31)]))
    (workspace / "doc.pdf").write_bytes(b"%PDF-1.4 fake")

    first = read_file_tool("doc.pdf")
    later = read_file_tool("doc.pdf", pages="25-26")

    assert "page 1" in first["content"] and "page 20" in first["content"]
    assert "page 21" not in first["content"]
    assert "pages=" in first.get("note", "")
    assert "page 25" in later["content"] and "page 24" not in later["content"]
    assert first["total_pages"] == 30


def test_pdf_without_pypdf_says_how_to_read_it(workspace, monkeypatch):  # noqa: F811
    monkeypatch.setitem(sys.modules, "pypdf", None)
    (workspace / "doc.pdf").write_bytes(b"%PDF-1.4\x00binary")

    result = read_file_tool("doc.pdf")

    assert result["success"]
    assert "pypdf" in result["content"]
