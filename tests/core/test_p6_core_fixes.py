"""Phase 6 regression tests: config is_set, JSON decisions, token refresh, _version SCC, and core follow-ups."""

from __future__ import annotations

import ast
import inspect
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest
import yaml
from test_agent_loop import FakeClient, make_agent

import joshu
from joshu import _version
from joshu.core import (
    agent_conversation,
    agent_delegation,
    agent_pipeline,
    agent_tools,
    agent_types,
    auto_mode,
)
from joshu.core import config as config_module
from joshu.core import (
    jobs,
)
from joshu.core import providers as providers_module
from joshu.core import sandbox as sandbox_module
from joshu.core import (
    telemetry,
    updates,
)
from joshu.core.anthropic_client import AnthropicChatClient
from joshu.core.config import ConfigManager, user_config_path
from joshu.core.json_decision import complete_json_decision, extract_json_object
from joshu.core.llm_client import AssistantTurn, OpenAIChatClient, create_chat_client
from joshu.core.openai_responses_client import OpenAIResponsesClient
from joshu.core.permission_rules import PermissionRules
from joshu.core.permissions import ApprovalChoice, PermissionManager, PermissionMode
from joshu.core.sandbox import Sandbox, configure_shell_sandbox
from joshu.core.toml_commands import parse_toml_command
from joshu.hooks import prompt_hooks
from joshu.tools.shell_tool import get_shell_config, set_shell_sandbox


def _write_yaml(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


# ------------------------------------ 1. config.is_set("context_window") fix


def test_is_set_ignores_install_defaults_so_large_models_are_not_capped(tmp_path, monkeypatch):
    install = tmp_path / "install" / "config.yaml"
    _write_yaml(install, {"context_window": 128000, "model": "install-default"})
    monkeypatch.setattr(config_module, "install_config_path", lambda: install)
    monkeypatch.setattr(config_module, "find_project_config", lambda start=None: None)
    monkeypatch.setattr(config_module, "managed_settings_path", lambda: tmp_path / "none.yaml")

    manager = ConfigManager()
    assert ("install", install) in manager.layers
    assert manager.is_set("context_window") is False
    assert manager.is_set("model") is False

    monkeypatch.setattr(config_module, "_config_manager_instance", manager)

    class LargeModelClient(FakeClient):
        def __init__(self, model: str):
            super().__init__([])
            self.model = model

    agent = make_agent(LargeModelClient("claude-opus-5-5"))
    assert agent.context_window == 1_000_000


def test_is_set_true_for_user_project_and_managed_layers(tmp_path, monkeypatch):
    install = tmp_path / "install" / "config.yaml"
    _write_yaml(install, {"context_window": 128000})
    project = tmp_path / "project"
    managed = tmp_path / "managed-settings.yaml"
    monkeypatch.setattr(config_module, "install_config_path", lambda: install)
    monkeypatch.setattr(config_module, "managed_settings_path", lambda: managed)
    monkeypatch.chdir(tmp_path)

    # 1. User layer
    _write_yaml(user_config_path(), {"context_window": 128000})
    assert ConfigManager().is_set("context_window") is True

    # 2. Trusted project layer
    _write_yaml(user_config_path(), {"trusted_projects": [str(project)]})
    _write_yaml(project / ".joshu" / "config.yaml", {"context_window": 96000})
    monkeypatch.chdir(project)
    mgr_proj = ConfigManager()
    assert mgr_proj.is_set("context_window") is True
    assert mgr_proj.get("context_window") == 96000

    # 3. Managed layer
    _write_yaml(project / ".joshu" / "config.yaml", {})
    _write_yaml(managed, {"context_window": 64000})
    mgr_managed = ConfigManager()
    assert mgr_managed.is_set("context_window") is True
    assert mgr_managed.get("context_window") == 64000


# ----------------------------- 2. Non-greedy JSON extraction + shared helper


@pytest.mark.parametrize(
    "text, expected",
    [
        ('Checking {path}: {"ok": true}', {"ok": True}),
        ('{"ok": true} (see {note})', {"ok": True}),
        (
            'Evaluating {tool}: {"decision": "allow", "reason": "safe"} for {cwd}',
            {"decision": "allow", "reason": "safe"},
        ),
        ("no json here {not valid}", None),
        ("", None),
    ],
)
def test_extract_json_object_handles_braces_in_prose(text, expected):
    assert extract_json_object(text) == expected


def test_extract_json_object_predicate_skips_unrelated_and_nested_objects():
    # Skips an earlier valid JSON object that does not match the predicate
    text = 'Event {"tool": "Bash"} -> {"ok": false, "reason": "blocked"}'
    result = extract_json_object(text, predicate=lambda d: isinstance(d.get("ok"), bool))
    assert result == {"ok": False, "reason": "blocked"}

    # Does not pull a nested sub-object out of a rejected outer JSON object
    nested = '{"outer": {"ok": true}}'
    assert extract_json_object(nested, predicate=lambda d: isinstance(d.get("ok"), bool)) is None


def test_auto_mode_and_prompt_hooks_parse_prose_with_braces():
    review = auto_mode.parse_review(
        'Checking {command}: {"decision": "block", "reason": "deletes files"} in {cwd}'
    )
    assert review == auto_mode.Review(False, "deletes files")

    dec = prompt_hooks.decision('Inspecting {path}: {"ok": false, "reason": "unsafe"} {tail}')
    assert dec == {"ok": False, "reason": "unsafe"}


def test_complete_json_decision_kwargs_fallback_and_usage():
    seen_kwargs: List[Dict[str, Any]] = []
    seen_usage: List[Dict[str, int]] = []

    class ModernClient:
        def complete(self, messages, **kwargs):
            seen_kwargs.append(kwargs)
            return AssistantTurn(content='{"ok": true}', usage={"prompt_tokens": 12})

    reply = complete_json_decision(
        ModernClient(),
        [{"role": "user", "content": "check"}],
        max_tokens=300,
        timeout=15.0,
        on_usage=seen_usage.append,
    )
    assert reply == '{"ok": true}'
    assert seen_kwargs == [
        {"max_tokens": 300, "temperature": 0.0, "thinking": False, "timeout": 15}
    ]
    assert seen_usage == [{"prompt_tokens": 12}]

    # Legacy client without thinking/timeout kwargs triggers clean TypeError fallback
    fallback_calls: List[Dict[str, Any]] = []

    class MinimalClient:
        def complete(self, messages, *, max_tokens=100, temperature=0.1):
            fallback_calls.append({"max_tokens": max_tokens, "temperature": temperature})
            return AssistantTurn(content='{"decision": "allow", "reason": "ok"}')

    reply2 = complete_json_decision(
        MinimalClient(),
        [{"role": "user", "content": "check"}],
        max_tokens=250,
        timeout=10.0,
    )
    assert reply2 == '{"decision": "allow", "reason": "ok"}'
    assert fallback_calls == [{"max_tokens": 250, "temperature": 0.0}]


# ------------------ 3. api_key_command refresh across all 3 protocols + cleanup


def _echo_cmd(text: str) -> str:
    return f'"{sys.executable}" -c "print({text!r})"'


@pytest.mark.parametrize(
    "protocol, expected_cls",
    [
        ("anthropic", AnthropicChatClient),
        ("openai_responses", OpenAIResponsesClient),
        ("openai", OpenAIChatClient),
    ],
)
def test_api_key_command_wires_refresh_provider_for_all_protocols(protocol, expected_cls):
    providers_module._COMMAND_KEYS.clear()
    config = config_module.get_config_manager()
    config.set(
        "providers",
        {
            f"dyn-{protocol}": {
                "base_url": "https://gw.example.com/v1",
                "protocol": protocol,
                "api_key_command": _echo_cmd("tok-1"),
            }
        },
    )
    client = create_chat_client(model="test-model", provider=f"dyn-{protocol}")
    assert isinstance(client, expected_cls)
    assert client.api_key_provider is not None


def test_openai_responses_client_refreshes_token_each_request():
    tokens = iter(["tok-first", "tok-second", None])
    seen_auth: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers["authorization"])
        body = (
            'event: response.output_text.delta\ndata: {"type": "response.output_text.delta", "delta": "hi"}\n\n'
            'event: response.completed\ndata: {"type": "response.completed", "response": {"usage": {}}}\n\n'
        ).encode("utf-8")
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    client = OpenAIResponsesClient(
        "https://api.openai.com/v1",
        "tok-initial",
        "gpt-5",
        transport=httpx.MockTransport(handler),
        max_retries=0,
        api_key_provider=lambda: next(tokens),
    )
    client.complete([{"role": "user", "content": "1"}])
    client.complete([{"role": "user", "content": "2"}])
    client.complete([{"role": "user", "content": "3"}])

    assert seen_auth == ["Bearer tok-first", "Bearer tok-second", "Bearer tok-second"]


def test_openai_chat_client_refreshes_api_key_before_complete():
    tokens = iter(["fresh-1", "", None, "fresh-2"])
    seen_keys: List[str] = []

    client = OpenAIChatClient(
        base_url="https://api.example.com/v1",
        api_key="initial-key",
        model="gpt-4.1",
        api_key_provider=lambda: next(tokens),
    )

    def fake_create(**kwargs):
        seen_keys.append(client._client.api_key)
        chunk = SimpleNamespace(
            usage=None,
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    delta=SimpleNamespace(content="ok", tool_calls=None),
                )
            ],
        )
        return iter([chunk])

    client._client.chat.completions.create = fake_create  # type: ignore[method-assign]
    for _ in range(4):
        turn = client.complete([{"role": "user", "content": "hi"}])
        assert turn.content == "ok"

    assert seen_keys == ["fresh-1", "fresh-1", "fresh-1", "fresh-2"]


def test_unused_http_error_wrappers_removed():
    assert not hasattr(AnthropicChatClient, "_http_error")
    assert not hasattr(OpenAIResponsesClient, "_http_error")


# ------------------------------------ 4. _version.py extraction & SCC break


def test_version_module_is_leaf_and_core_modules_do_not_import_top_level_joshu():
    assert _version.__version__ == joshu.__version__ == "0.4.0"
    assert updates.current_version() == "0.4.0"

    version_ast = ast.parse(Path(_version.__file__).read_text(encoding="utf-8"))
    version_imports = [
        n for n in ast.walk(version_ast) if isinstance(n, (ast.Import, ast.ImportFrom))
    ]
    assert version_imports == []

    for mod in (jobs, telemetry, updates):
        tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
        top_joshu_imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "joshu":
                        top_joshu_imports.append(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module == "joshu":
                top_joshu_imports.append(node.module)
        assert top_joshu_imports == [], f"{mod.__name__} still imports top-level joshu"

    # jobs.py package_root matches joshu.__file__ parent
    assert Path(jobs.__file__).resolve().parents[2] == Path(joshu.__file__).resolve().parents[1]


# ------------------------------------------------ 5. Phase 0-5 follow-ups


def test_configure_shell_sandbox_closes_previous_sandbox(tmp_path, monkeypatch):
    closed: List[str] = []

    class TrackedSandbox(Sandbox):
        def __init__(self, label: str, workspace: Path):
            super().__init__(workspace)
            self.label = label

        def close(self) -> None:
            closed.append(self.label)
            super().close()

    first = TrackedSandbox("first", tmp_path)
    second = TrackedSandbox("second", tmp_path)
    try:
        set_shell_sandbox(first)

        # Replacing with same instance does NOT close it
        monkeypatch.setattr(sandbox_module, "resolve_sandbox", lambda s, ws: (first, None))
        configure_shell_sandbox({"mode": "auto"}, tmp_path)
        assert closed == []

        # Replacing with a new sandbox closes the previous one
        monkeypatch.setattr(sandbox_module, "resolve_sandbox", lambda s, ws: (second, None))
        configure_shell_sandbox({"mode": "auto"}, tmp_path)
        assert closed == ["first"]
        assert get_shell_config().sandbox is second

        # Invalid config closes the active sandbox before setting None
        configure_shell_sandbox({"mode": "invalid-mode"}, tmp_path)
        assert closed == ["first", "second"]
        assert get_shell_config().sandbox is None
    finally:
        set_shell_sandbox(None)


def test_permission_rules_asks_matches_write_file_rules_for_apply_patch():
    patch = "*** Begin Patch\n*** Update File: foo.py\n@@\n-a\n+b\n*** End Patch\n"
    rules = PermissionRules.from_config({"ask": ["write_file(foo.py)"]})

    assert rules.asks("apply_patch", {"patch": patch}) is not None
    other_patch = "*** Begin Patch\n*** Update File: bar.py\n@@\n-a\n+b\n*** End Patch\n"
    assert rules.asks("apply_patch", {"patch": other_patch}) is None

    # End-to-end through PermissionManager in ACCEPT_EDITS mode
    asked: List[str] = []
    manager = PermissionManager(
        PermissionMode.ACCEPT_EDITS,
        approver=lambda req: (asked.append(req.tool_name), ApprovalChoice.YES)[1],
        rules=rules,
    )
    assert manager.check("apply_patch", {"patch": patch}, True).allowed
    assert asked == ["apply_patch"]
    assert manager.check("apply_patch", {"patch": other_patch}, True).allowed
    assert asked == ["apply_patch"]


def test_parse_toml_command_coerces_non_string_prompt(tmp_path):
    toml_int = tmp_path / "num.toml"
    toml_int.write_text("description = 42\nprompt = 12345\n", encoding="utf-8")
    cmd_int = parse_toml_command(toml_int)
    assert cmd_int is not None
    assert cmd_int.prompt == "12345"
    assert cmd_int.prompt.strip() == "12345"
    assert cmd_int.description == "42"

    toml_false = tmp_path / "empty.toml"
    toml_false.write_text("prompt = false\n", encoding="utf-8")
    cmd_false = parse_toml_command(toml_false)
    assert cmd_false is not None
    assert cmd_false.prompt == ""
    assert cmd_false.prompt.strip() == ""


def test_agent_host_declares_measured_context_and_mixins_have_no_redundant_type_checking():
    assert "_measured_context" in agent_types.AgentHost.__annotations__

    for mod in (agent_conversation, agent_delegation, agent_pipeline, agent_tools):
        tree = ast.parse(inspect.getsource(mod))
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name.endswith("Mixin"):
                class_type_checking = [
                    stmt
                    for stmt in node.body
                    if isinstance(stmt, ast.If)
                    and isinstance(stmt.test, ast.Name)
                    and stmt.test.id == "TYPE_CHECKING"
                ]
                msg = f"{mod.__name__}.{node.name} still has class-level `if TYPE_CHECKING:` block"
                assert class_type_checking == [], msg
