"""Phase 6 regression tests for web_fetch deduplication, ide_install(), and VS Code companion."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from joshu.commands import ide as ide_commands
from joshu.commands.types import ErrorActionReturn, MessageActionReturn
from joshu.tools import web_fetch

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPANION_DIR = REPO_ROOT / "packages" / "vscode-joshu-companion"
EXTENSION_TS = COMPANION_DIR / "src" / "extension.ts"
PACKAGE_JSON = COMPANION_DIR / "package.json"


# ------------------------------------------------------------ web_fetch unified loop


def _patch_streaming_client(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    """Route web_fetch's streaming httpx.Client through an in-memory MockTransport."""
    transport = httpx.MockTransport(handler)
    real_client = httpx.Client

    def client_with_mock(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(web_fetch.httpx, "Client", client_with_mock)


class TestWebFetchUnifiedLoop:
    """Verify redirect, SSRF, size limit, and HTTP errors in both streaming and patched modes."""

    def test_streaming_follows_public_redirect_and_blocks_private_redirect(self, monkeypatch):
        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            if request.url.path == "/step1":
                return httpx.Response(302, headers={"location": "/step2"})
            if request.url.path == "/step2":
                return httpx.Response(200, headers={"content-type": "text/plain"}, text="reached")
            if request.url.path == "/evil":
                return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})
            return httpx.Response(404, text="missing")

        _patch_streaming_client(monkeypatch, handler)
        monkeypatch.setattr(web_fetch, "_resolves_to_private", lambda h: h != "example.com")

        ok = web_fetch.fetch_url("https://example.com/step1")
        assert ok["success"] is True
        assert ok["content"] == "reached"
        assert seen_urls == ["https://example.com/step1", "https://example.com/step2"]

        seen_urls.clear()
        blocked = web_fetch.fetch_url("https://example.com/evil")
        assert blocked["success"] is False
        assert "private" in blocked["error"].lower() or "local" in blocked["error"].lower()
        assert seen_urls == ["https://example.com/evil"]

    def test_streaming_blocks_non_http_redirect_scheme(self, monkeypatch):
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": "ftp://example.com/secret"})

        _patch_streaming_client(monkeypatch, handler)
        monkeypatch.setattr(web_fetch, "_resolves_to_private", lambda _h: False)

        result = web_fetch.fetch_url("https://example.com/start")
        assert result["success"] is False
        assert "invalid" in result["error"].lower()

    def test_streaming_enforces_max_redirects(self, monkeypatch):
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(302, headers={"location": f"/hop-{calls}"})

        _patch_streaming_client(monkeypatch, handler)
        monkeypatch.setattr(web_fetch, "_resolves_to_private", lambda _h: False)

        result = web_fetch.fetch_url("https://example.com/start")
        assert result["success"] is False
        assert "too many redirects" in result["error"].lower()
        assert calls == web_fetch.MAX_REDIRECTS + 1

    def test_streaming_http_error_returns_bounded_preview(self, monkeypatch):
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                502,
                headers={"content-type": "text/plain"},
                content=b"Bad Gateway: " + (b"x" * 1000),
            )

        _patch_streaming_client(monkeypatch, handler)
        monkeypatch.setattr(web_fetch, "_resolves_to_private", lambda _h: False)

        result = web_fetch.fetch_url("https://example.com/err")
        assert result["success"] is False
        assert result["error"].startswith("HTTP 502: Bad Gateway:")
        assert len(result["error"]) <= len("HTTP 502: ") + 200

    def test_streaming_refuses_declared_oversized_content_length(self, monkeypatch):
        body_iterated = False

        class GuardStream(httpx.SyncByteStream):
            def __iter__(self):
                nonlocal body_iterated
                body_iterated = True
                yield b"never read"

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/plain", "content-length": "99999"},
                stream=GuardStream(),
            )

        _patch_streaming_client(monkeypatch, handler)
        monkeypatch.setattr(web_fetch, "MAX_DOWNLOAD_BYTES", 1024)
        monkeypatch.setattr(web_fetch, "_resolves_to_private", lambda _h: False)

        result = web_fetch.fetch_url("https://example.com/huge")
        assert result["success"] is False
        assert "too large" in result["error"].lower()
        assert body_iterated is False

    def test_patched_httpx_get_enforces_max_download_bytes_without_content_length(
        self, monkeypatch
    ):
        monkeypatch.setattr(web_fetch, "MAX_DOWNLOAD_BYTES", 128)
        monkeypatch.setattr(web_fetch, "_resolves_to_private", lambda _h: False)

        # Case 1: MagicMock response with oversized .text and no Content-Length header
        mock_text_resp = MagicMock(
            status_code=200,
            headers={"content-type": "text/plain"},
            text="a" * 200,
        )
        with patch("joshu.tools.web_fetch.httpx.get", return_value=mock_text_resp):
            res_text = web_fetch.fetch_url("https://example.com/big-text")
        assert res_text["success"] is False
        assert "too large" in res_text["error"].lower()

        # Case 2: Real httpx.Response with oversized raw bytes and no Content-Length header
        real_resp = httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            content=b"b" * 200,
        )
        # Strip auto-added content-length so body-size check is exercised
        real_resp.headers.pop("content-length", None)
        with patch("joshu.tools.web_fetch.httpx.get", return_value=real_resp):
            res_bytes = web_fetch.fetch_url("https://example.com/big-bytes")
        assert res_bytes["success"] is False
        assert "too large" in res_bytes["error"].lower()

    def test_patched_httpx_get_enforces_max_redirects(self, monkeypatch):
        monkeypatch.setattr(web_fetch, "_resolves_to_private", lambda _h: False)
        redirect = MagicMock(status_code=302, headers={"location": "https://example.com/loop"})
        with patch("joshu.tools.web_fetch.httpx.get", return_value=redirect) as mock_get:
            result = web_fetch.fetch_url("https://example.com/start")
        assert result["success"] is False
        assert "too many redirects" in result["error"].lower()
        assert mock_get.call_count == web_fetch.MAX_REDIRECTS + 1


# ------------------------------------------------------------ ide_install()


class TestIdeInstallVsixHandling:
    """Verify ide_install() installs a packaged .vsix and refuses raw source dirs."""

    def test_installs_vsix_from_extension_root(self, tmp_path, monkeypatch):
        vsix = tmp_path / "joshu-ide-companion-0.1.0.vsix"
        vsix.write_bytes(b"fake vsix")
        monkeypatch.setattr(ide_commands, "_get_extension_dir", lambda: tmp_path)

        version_ok = MagicMock(returncode=0, stdout="1.90.0", stderr="")
        install_ok = MagicMock(returncode=0, stdout="Installed", stderr="")

        with patch(
            "joshu.commands.ide.subprocess.run", side_effect=[version_ok, install_ok]
        ) as mock_run:
            result = ide_commands.ide_install()

        assert isinstance(result, MessageActionReturn)
        assert result.message_type == "success"
        assert vsix.name in result.message
        assert mock_run.call_args_list[1].args[0] == ["code", "--install-extension", str(vsix)]

    def test_installs_newest_vsix_including_dist_dir(self, tmp_path, monkeypatch):
        old_vsix = tmp_path / "joshu-ide-companion-0.1.0.vsix"
        old_vsix.write_bytes(b"old")
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        new_vsix = dist_dir / "joshu-ide-companion-0.2.0.vsix"
        new_vsix.write_bytes(b"new")
        os.utime(old_vsix, (1000, 1000))
        os.utime(new_vsix, (2000, 2000))
        monkeypatch.setattr(ide_commands, "_get_extension_dir", lambda: tmp_path)

        version_ok = MagicMock(returncode=0, stdout="1.90.0", stderr="")
        install_ok = MagicMock(returncode=0, stdout="Installed", stderr="")

        with patch(
            "joshu.commands.ide.subprocess.run", side_effect=[version_ok, install_ok]
        ) as mock_run:
            result = ide_commands.ide_install()

        assert isinstance(result, MessageActionReturn)
        assert result.message_type == "success"
        assert mock_run.call_args_list[1].args[0] == ["code", "--install-extension", str(new_vsix)]

    def test_unbuilt_source_dir_returns_packaging_instructions_without_calling_install(
        self, tmp_path, monkeypatch
    ):
        (tmp_path / "package.json").write_text("{}", encoding="utf-8")
        monkeypatch.setattr(ide_commands, "_get_extension_dir", lambda: tmp_path)

        version_ok = MagicMock(returncode=0, stdout="1.90.0", stderr="")
        with patch("joshu.commands.ide.subprocess.run", return_value=version_ok) as mock_run:
            result = ide_commands.ide_install()

        assert isinstance(result, MessageActionReturn)
        assert result.message_type == "warning"
        assert ".vsix" in result.message
        assert "npm install && npx vsce package" in result.message
        # Only `code --version` ran; never `code --install-extension <raw_dir>`
        assert mock_run.call_count == 1
        assert mock_run.call_args.args[0] == ["code", "--version"]

    def test_vsix_install_failure_returns_error_action(self, tmp_path, monkeypatch):
        vsix = tmp_path / "joshu-ide-companion-0.1.0.vsix"
        vsix.write_bytes(b"corrupt")
        monkeypatch.setattr(ide_commands, "_get_extension_dir", lambda: tmp_path)

        version_ok = MagicMock(returncode=0, stdout="1.90.0", stderr="")
        install_fail = MagicMock(returncode=1, stdout="", stderr="corrupt vsix")

        with patch("joshu.commands.ide.subprocess.run", side_effect=[version_ok, install_fail]):
            result = ide_commands.ide_install()

        assert isinstance(result, ErrorActionReturn)
        assert result.error_code == "INSTALL_FAILED"
        assert "corrupt vsix" in result.error_message


# ------------------------------------------------------------ VS Code extension.ts


class TestVscodeCompanionExtensionStatic:
    """Static regression assertions on packages/vscode-joshu-companion/src/extension.ts."""

    def test_clears_server_info_on_401(self):
        source = EXTENSION_TS.read_text(encoding="utf-8")
        pattern = re.compile(
            r"if\s*\(\s*res\.statusCode\s*===\s*401\s*\)\s*\{\s*serverInfo\s*=\s*null\s*;\s*\}",
            re.MULTILINE,
        )
        assert pattern.search(source), "request() must reset serverInfo = null on HTTP 401"

    def test_reads_all_declared_package_json_settings_via_get_configuration(self):
        source = EXTENSION_TS.read_text(encoding="utf-8")
        pkg = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))
        declared_props = pkg["contributes"]["configuration"]["properties"]
        setting_names = [key.removeprefix("joshu.") for key in declared_props]

        assert "vscode.workspace.getConfiguration('joshu')" in source
        assert set(setting_names) == {
            "autoConnect",
            "serverPort",
            "contextLimit",
            "recentFilesLimit",
        }
        for name in setting_names:
            assert f"'{name}'" in source, f"Setting joshu.{name} is not read in extension.ts"

        # Ensure old hardcoded caps are gone
        assert "MAX_SELECTED_TEXT" not in source
        assert "MAX_RECENT_FILES" not in source
