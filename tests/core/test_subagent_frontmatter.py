"""Sub-agent definitions: permission_mode, hooks and mcp_servers in the front matter."""

import sys

import pytest
from test_subagents import FakeClient, call, text, write

from joshu.core.agent import Agent
from joshu.core.config import get_config_manager
from joshu.core.permissions import ApprovalChoice, PermissionManager, PermissionMode
from joshu.core.sessions import joshu_home
from joshu.core.subagents import load_subagents
from joshu.core.tool_registry import ToolRegistry, ToolSpec
from joshu.hooks.dispatcher import get_hook_dispatcher
from joshu.mcp.discovery import DiscoveredMCPTool
from joshu.mcp.schemas import MCPToolDefinition
from joshu.tools import filesystem_tools


@pytest.fixture
def workspace(tmp_path):
    filesystem_tools.set_workspace_root(tmp_path)
    get_hook_dispatcher().clear()
    yield tmp_path
    get_hook_dispatcher().clear()
    filesystem_tools._workspace_root = None


def trust(directory):
    get_config_manager().set("trusted_projects", [str(directory)])


WRITER = """---
description: Writes files
tools: [write_file, read_file]
permission_mode: accept_edits
---
Write what you are told.
"""


def run_writer(workspace, parent_mode=PermissionMode.DEFAULT, approver=None):
    client = FakeClient(
        [
            call("task", description="write", prompt="create out.txt", agent="writer"),
            call("write_file", call_id="s1", path="out.txt", content="x"),
            text("written"),
            text("done"),
        ]
    )
    agent = Agent(
        client=client,
        permissions=PermissionManager(parent_mode, approver=approver),
        system_prompt="main",
        cwd=workspace,
    )
    agent.run("go")
    return agent


# --------------------------------------------------------------- parsing


def test_yaml_front_matter_and_claude_names(tmp_path):
    path = write(
        tmp_path / "a.md",
        """---
description: "Has: a colon"
tools: Read, Bash
permissionMode: acceptEdits
mcpServers: [github]
hooks:
  before_tool:
    - command: echo hi
---
Prompt.
""",
    )

    [spec] = load_subagents(path)

    assert spec.description == "Has: a colon"
    assert spec.tools == ["read_file", "run_shell_command"]
    assert spec.permission_mode == "accept_edits"
    assert spec.mcp_servers == ["github"]
    assert spec.hooks == {"before_tool": [{"command": "echo hi"}]}


def test_old_line_style_front_matter_still_reads(tmp_path):
    [spec] = load_subagents(
        write(tmp_path / "r.md", "---\ndescription: x # note\ntools: read_file\n---\nP.")
    )

    assert spec.description == "x" and spec.tools == ["read_file"]


def test_bad_permission_mode_is_ignored(tmp_path):
    [spec] = load_subagents(write(tmp_path / "r.md", "---\npermission_mode: godmode\n---\nP."))

    assert spec.permission_mode is None


# ------------------------------------------------------- permission_mode


def test_a_user_agent_can_accept_edits(workspace):
    write(joshu_home() / "agents" / "writer.md", WRITER)

    run_writer(workspace, approver=lambda r: pytest.fail("asked the user"))

    assert (workspace / "out.txt").read_text(encoding="utf-8") == "x"


def test_an_untrusted_project_agent_cant_loosen_the_mode(workspace):
    write(workspace / ".joshu" / "agents" / "writer.md", WRITER)
    asked = []

    run_writer(workspace, approver=lambda r: asked.append(r.tool_name) or ApprovalChoice.NO)

    assert asked == ["write_file"] and not (workspace / "out.txt").exists()


def test_a_trusted_project_agent_can(workspace):
    write(workspace / ".joshu" / "agents" / "writer.md", WRITER)
    trust(workspace)

    run_writer(workspace, approver=lambda r: pytest.fail("asked the user"))

    assert (workspace / "out.txt").exists()


def test_any_agent_can_tighten_the_mode(workspace):
    write(
        workspace / ".joshu" / "agents" / "writer.md",
        WRITER.replace("accept_edits", "plan"),
    )

    run_writer(workspace, parent_mode=PermissionMode.BYPASS)

    assert not (workspace / "out.txt").exists()


# ------------------------------------------------------------------ hooks


HOOKED = """---
description: Hooked
tools: read_file
hooks:
  before_tool:
    - command: '"{python}" "{script}"'
---
Read files.
"""


def hooked(tmp_path):
    script = tmp_path / "block.py"
    script.write_text(
        "import sys\nsys.stdin.read()\nsys.stderr.write('sub hook')\nsys.exit(2)\n",
        encoding="utf-8",
    )
    return HOOKED.replace("{python}", sys.executable).replace("{script}", str(script))


def run_hooked(workspace):
    (workspace / "a.txt").write_text("alpha", encoding="utf-8")
    client = FakeClient(
        [
            call("task", description="read", prompt="read a.txt", agent="hooked"),
            call("read_file", call_id="s1", path="a.txt"),
            text("sub done"),
            call("read_file", call_id="m1", path="a.txt"),
            text("done"),
        ]
    )
    agent = Agent(client=client, system_prompt="main", cwd=workspace)
    agent.run("go")
    return client


def test_agent_hooks_apply_to_that_agent_only(workspace):
    write(joshu_home() / "agents" / "hooked.md", hooked(workspace))

    client = run_hooked(workspace)

    sub_tool = [m for m in client.requests[2] if m["role"] == "tool"][-1]["content"]
    main_tool = [m for m in client.requests[4] if m["role"] == "tool"][-1]["content"]
    assert "sub hook" in sub_tool
    assert "alpha" in main_tool


def test_untrusted_project_agent_hooks_dont_run(workspace):
    write(
        workspace / ".joshu" / "agents" / "hooked.md",
        hooked(workspace),
    )

    client = run_hooked(workspace)

    sub_tool = [m for m in client.requests[2] if m["role"] == "tool"][-1]["content"]
    assert "alpha" in sub_tool


# ------------------------------------------------------------ mcp_servers


@pytest.fixture
def mcp_tools():
    registry = ToolRegistry()
    for server, name in (("github", "create_issue"), ("slack", "post_message")):
        registry.register(
            ToolSpec(
                name=name,
                description=name,
                parameters={"type": "object", "properties": {}},
                function=DiscoveredMCPTool(MCPToolDefinition(name, name, server_name=server), None),
                requires_approval=True,
                external=True,
            )
        )


def test_mcp_servers_add_that_servers_tools(workspace, mcp_tools):
    write(
        joshu_home() / "agents" / "triager.md",
        "---\ndescription: Triage\ntools: read_file\nmcp_servers: [github]\n---\nTriage.",
    )
    client = FakeClient(
        [
            call("task", description="t", prompt="triage", agent="triager"),
            text("triaged"),
            text("done"),
        ]
    )
    Agent(client=client, system_prompt="main", cwd=workspace).run("go")

    assert client.tools_offered[1] == {"read_file", "create_issue"}
