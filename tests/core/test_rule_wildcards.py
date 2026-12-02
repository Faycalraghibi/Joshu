"""Wildcards in a rule's tool name, and mcp__<server>__<tool> names for MCP tools."""

import pytest

from joshu.core.permissions import PermissionRule, PermissionRules
from joshu.core.tool_registry import ToolRegistry, ToolSpec
from joshu.mcp.discovery import DiscoveredMCPTool
from joshu.mcp.schemas import MCPToolDefinition


@pytest.fixture
def mcp_tool():
    """An MCP tool `create_issue` from server `github`, registered as `create_issue`."""
    tool = DiscoveredMCPTool(MCPToolDefinition("create-issue", "x", server_name="github"), None)
    ToolRegistry().register(
        ToolSpec(
            name="create_issue",
            description="x",
            parameters={"type": "object", "properties": {}},
            function=tool,
            requires_approval=True,
            external=True,
        )
    )
    return "create_issue"


def test_glob_in_the_tool_name():
    rule = PermissionRule.parse("read_*")

    assert rule.matches("read_file", {"path": "a"})
    assert rule.matches("read_many_files", {})
    assert not rule.matches("write_file", {"path": "a"})


def test_glob_with_a_pattern():
    rule = PermissionRule.parse("*_file(*.lock)")

    assert rule.matches("write_file", {"path": "poetry.lock"})
    assert rule.matches("read_file", {"path": "x/package.lock"})
    assert not rule.matches("write_file", {"path": "a.py"})


def test_mcp_tools_match_by_server(mcp_tool):
    rules = PermissionRules.from_config({"deny": ["mcp__github__*"], "allow": ["mcp__slack__*"]})

    assert str(rules.denies(mcp_tool, {})) == "mcp__github__*"
    assert rules.allows(mcp_tool, {}) is None


def test_the_full_mcp_name_and_any_mcp_tool(mcp_tool):
    assert PermissionRule.parse("mcp__github__create-issue").matches(mcp_tool, {})
    assert PermissionRule.parse("mcp__*").matches(mcp_tool, {})
    assert not PermissionRule.parse("mcp__*").matches("read_file", {"path": "a"})


def test_plain_names_still_match_exactly(mcp_tool):
    assert PermissionRule.parse("create_issue").matches(mcp_tool, {})
    assert not PermissionRule.parse("read").matches("read_file", {"path": "a"})


def test_invalid_names_still_fail():
    with pytest.raises(ValueError):
        PermissionRule.parse("read file")
