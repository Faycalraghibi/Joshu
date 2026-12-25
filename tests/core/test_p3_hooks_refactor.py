"""Phase 3 hook refactor tests: singleton, prompt on_failure, schemas, and env stripping."""

from __future__ import annotations

import json
import os
import sys
import threading

import pytest

import joshu.hooks as hooks_pkg
from joshu.core import secrets
from joshu.core.config import get_config_manager
from joshu.core.llm_client import AssistantTurn
from joshu.hooks import dispatcher as dispatcher_mod
from joshu.hooks import prompt_hooks
from joshu.hooks.dispatcher import (
    HookDispatcher,
    configure_hooks_from_settings,
    dispatch_before_tool,
    get_hook_dispatcher,
    reset_hook_dispatcher,
)
from joshu.hooks.events import HookEvent
from joshu.hooks.schemas import HookPayload, HookResponse


@pytest.fixture(autouse=True)
def clean_hook_state(monkeypatch):
    reset_hook_dispatcher()
    prompt_hooks.reset()
    monkeypatch.setattr(secrets, "_loaded_variables", set())
    yield
    reset_hook_dispatcher()
    prompt_hooks.reset()


# -------------------------------------------------------- 1. unified singleton


def test_unified_singleton_and_reset():
    first = get_hook_dispatcher()
    second = get_hook_dispatcher()
    assert first is second

    first.register_python_hook(HookEvent.BEFORE_TOOL, lambda p: HookResponse())
    reset_hook_dispatcher()

    third = get_hook_dispatcher()
    assert third is not first
    assert third._python_hooks == {}
    assert hasattr(hooks_pkg, "reset_hook_dispatcher")


def test_direct_dispatcher_construction_is_isolated():
    global_d = get_hook_dispatcher()
    local_a = HookDispatcher()
    local_b = HookDispatcher(enabled=False, timeout=5)

    assert local_a is not global_d
    assert local_a is not local_b
    assert local_b.enabled is False and local_b.timeout == 5

    local_a.register_python_hook(
        HookEvent.BEFORE_TOOL, lambda p: HookResponse(action="block", message="local only")
    )
    payload = HookPayload(event=HookEvent.BEFORE_TOOL, session_id="s1", data={})
    assert local_a.dispatch(HookEvent.BEFORE_TOOL, payload).should_block
    assert not global_d.dispatch(HookEvent.BEFORE_TOOL, payload).should_block
    assert not local_b.dispatch(HookEvent.BEFORE_TOOL, payload).should_block


def test_dead_code_removed_from_dispatcher_and_events():
    assert not hasattr(dispatcher_mod, "HookConfig")
    assert not hasattr(HookDispatcher, "unregister_hook")
    assert not hasattr(HookDispatcher, "_instance")
    for removed in ("BEFORE_MODEL", "AFTER_MODEL", "BEFORE_TOOL_SELECTION"):
        assert not hasattr(HookEvent, removed)
    with pytest.raises(ValueError):
        HookEvent.from_string("before_model")


# -------------------------------------------- 2. prompt hooks on_failure: block


class FakePromptClient:
    def __init__(self, reply=None, error=None):
        self.reply = reply
        self.error = error

    def complete(self, messages, **kwargs):
        if self.error is not None:
            raise self.error
        return AssistantTurn(content=self.reply)


@pytest.mark.parametrize(
    "reply,error,expected_fragment",
    [
        (None, RuntimeError("model unreachable"), "model unreachable"),
        (None, TimeoutError("request timed out"), "request timed out"),
        ("I cannot decide right now", None, "no decision"),
        ('{"other": 1}', None, "no decision"),
        ('{"ok": "maybe"}', None, "no decision"),
    ],
)
def test_prompt_hook_on_failure_block_stops_on_error_or_bad_reply(
    monkeypatch, reply, error, expected_fragment
):
    fake = FakePromptClient(reply=reply, error=error)
    monkeypatch.setattr(prompt_hooks, "_hook_client", lambda: fake)

    problems = configure_hooks_from_settings(
        {"before_tool": [{"prompt": "Check safety", "on_failure": "block"}]}
    )
    assert problems == []

    result = dispatch_before_tool("s1", "read_file", {"path": "a.txt"})
    assert result.should_block
    assert not result.allowed
    assert not result.success
    assert result.response is not None
    assert result.response.action == "block"
    assert expected_fragment in (result.response.message or "")


def test_prompt_hook_on_failure_block_still_allows_ok_true(monkeypatch):
    fake = FakePromptClient(reply='{"ok": true}')
    monkeypatch.setattr(prompt_hooks, "_hook_client", lambda: fake)

    assert (
        configure_hooks_from_settings(
            {"before_tool": [{"prompt": "Check safety", "on_failure": "block"}]}
        )
        == []
    )
    result = dispatch_before_tool("s1", "read_file", {"path": "a.txt"})
    assert result.success and result.allowed and not result.should_block


def test_prompt_hook_invalid_on_failure_is_reported():
    problems = configure_hooks_from_settings(
        {"before_tool": [{"prompt": "Check safety", "on_failure": "panic"}]}
    )
    assert problems and "on_failure" in problems[0]
    assert get_hook_dispatcher().list_hooks() == {}


def test_run_prompt_hook_direct_on_failure_block(monkeypatch):
    fake = FakePromptClient(error=RuntimeError("boom"))
    monkeypatch.setattr(prompt_hooks, "_hook_client", lambda: fake)

    allow_res = prompt_hooks.run_prompt_hook("Check", "{}", on_failure="allow")
    assert not allow_res.success and allow_res.allowed and not allow_res.should_block

    block_res = prompt_hooks.run_prompt_hook("Check", "{}", on_failure="block")
    assert not block_res.success and not block_res.allowed and block_res.should_block
    assert block_res.response is not None and "boom" in (block_res.response.message or "")


# ------------------------------------ 3. prompt_hooks._client lock & invalidation


def test_prompt_hook_client_invalidates_on_config_change_and_is_thread_safe(monkeypatch):
    created: list[tuple[object, object]] = []
    create_lock = threading.Lock()
    barrier = threading.Barrier(4)

    def fake_create_chat_client(model=None, **kwargs):
        with create_lock:
            token = object()
            created.append((model, token))
            return token

    import joshu.core.llm_client as llm_client

    monkeypatch.setattr(llm_client, "create_chat_client", fake_create_chat_client)

    cfg = get_config_manager()
    orig_hook_model = cfg.get("hook_model")
    try:
        cfg.set("hook_model", "model-a")
        prompt_hooks.reset()

        results: list[object] = []

        def worker():
            barrier.wait()
            results.append(prompt_hooks._hook_client())

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(created) == 1
        assert created[0][0] == "model-a"
        assert len(set(results)) == 1

        # Changing hook_model invalidates the cached client automatically
        cfg.set("hook_model", "model-b")
        second = prompt_hooks._hook_client()
        assert len(created) == 2
        assert created[1][0] == "model-b"
        assert second is not results[0]
    finally:
        cfg.set("hook_model", orig_hook_model)
        prompt_hooks.reset()


# -------------------------------------------------- 4. HookResponse.to_dict()


def test_hook_response_to_dict_preserves_base_and_includes_optional_fields():
    default = HookResponse()
    assert default.to_dict() == {
        "action": "allow",
        "modified_data": None,
        "message": None,
    }

    rich = HookResponse(
        action="allow",
        modified_data={"k": "v"},
        message="audited",
        additional_context="branch: main",
        permission="ask",
        updated_input={"path": "b.txt"},
    )
    serialized = rich.to_dict()
    assert serialized == {
        "action": "allow",
        "modified_data": {"k": "v"},
        "message": "audited",
        "additional_context": "branch: main",
        "permission": "ask",
        "updated_input": {"path": "b.txt"},
    }
    round_tripped = HookResponse.from_dict(serialized)
    assert round_tripped == rich


# ---------------------------------------- 5. command hook env secret stripping


def test_command_hook_strips_a2a_token_and_loaded_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("USER_HOOK_VAR", "visible-user-value")
    monkeypatch.setenv("JOSHU_A2A_TOKEN", "a2a-super-secret")
    before = dict(os.environ)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-loaded-by-joshu-1234567890")
    monkeypatch.setenv("JOSHU_MODEL", "fast-model")
    secrets.note_loaded_variables(before)

    out_file = tmp_path / "env_seen.json"
    script = tmp_path / "inspect_env.py"
    script.write_text(
        "import json, os, sys\n"
        "sys.stdin.read()\n"
        "keys = ['USER_HOOK_VAR', 'JOSHU_A2A_TOKEN', 'OPENAI_API_KEY', 'JOSHU_MODEL']\n"
        f"open(r'{out_file}', 'w', encoding='utf-8').write(\n"
        "    json.dumps({k: os.environ.get(k) for k in keys})\n"
        ")\n",
        encoding="utf-8",
    )

    # Test command hook
    assert configure_hooks_from_settings({"before_tool": [f'"{sys.executable}" "{script}"']}) == []
    res = dispatch_before_tool("s1", "read_file", {"path": "a.txt"})
    assert res.success and res.allowed
    seen = json.loads(out_file.read_text(encoding="utf-8"))
    assert seen["USER_HOOK_VAR"] == "visible-user-value"
    assert seen["JOSHU_MODEL"] == "fast-model"
    assert seen["JOSHU_A2A_TOKEN"] is None
    assert seen["OPENAI_API_KEY"] is None

    # Test script_path hook (.py) too
    out_file.unlink()
    reset_hook_dispatcher()
    assert get_hook_dispatcher().register_hook(HookEvent.BEFORE_TOOL, script)
    res2 = dispatch_before_tool("s1", "read_file", {"path": "a.txt"})
    assert res2.success and res2.allowed
    seen2 = json.loads(out_file.read_text(encoding="utf-8"))
    assert seen2["JOSHU_A2A_TOKEN"] is None
    assert seen2["OPENAI_API_KEY"] is None
    assert seen2["USER_HOOK_VAR"] == "visible-user-value"
