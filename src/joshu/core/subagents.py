"""
User-defined sub-agents the main agent can delegate to with the `task` tool.

Definitions live in `.joshu/agents/` in the project and `~/.joshu/agents/`
(project files win on a name clash). Markdown is the simple format:

    .joshu/agents/reviewer.md
    ---
    description: Reviews a change for bugs and risky patterns
    tools: read_file, glob, search_file_content    # optional; default read-only set
    model: openai/gpt-4.1                          # optional; default: the main model
    max_turns: 15                                  # optional
    permission_mode: accept_edits                  # optional (see below)
    mcp_servers: [github]                          # optional: tools of these servers
    hooks:                                         # optional: only for this agent
      before_tool: [./scripts/check.sh]
    ---
    You are a careful code reviewer. ...           # the sub-agent's system prompt

YAML/JSON agent definitions (joshu.agents format) are also accepted.

A remote A2A agent is a sub-agent too: `kind: remote` with its
`agent_card_url`, and `token_env` naming the environment variable that holds
its bearer token if it needs one. The body is optional (it isn't sent). Remote
agents from an untrusted project aren't used: they would send the task off
the machine.

    ---
    kind: remote
    description: The team's deploy agent
    agent_card_url: https://agents.example.com/.well-known/agent-card.json
    token_env: DEPLOY_AGENT_TOKEN
    ---

`permission_mode` can always make an agent stricter than the main agent; a
looser one (accept_edits with the main agent in default, ...) is honored only
for definitions in ~/.joshu/agents or a trusted project. `hooks` from an
untrusted project are ignored. Claude Code's names (permissionMode,
acceptEdits, bypassPermissions, mcpServers) work too.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

AGENTS_SUBDIR = Path(".joshu") / "agents"
_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.S)
# Model names in joshu.agents definitions that mean "use the main agent's model"
_INHERIT_MODELS = {"", "inherit", "default"}
# permission_mode values, Claude Code's included
_MODES = {
    "default": "default",
    "accept_edits": "accept_edits",
    "acceptedits": "accept_edits",
    "plan": "plan",
    "auto": "auto",
    "bypass": "bypass",
    "bypasspermissions": "bypass",
}


@dataclass
class SubagentSpec:
    """A named sub-agent: its instructions, tools and limits."""

    name: str
    description: str
    system_prompt: str
    tools: Optional[List[str]] = None  # None: the default read-only tools
    model: Optional[str] = None  # None: the main agent's model
    max_turns: Optional[int] = None
    path: Optional[Path] = None
    permission_mode: Optional[str] = None  # None: the main agent's
    hooks: Dict[str, Any] = field(default_factory=dict)  # a `hooks:` mapping
    mcp_servers: List[str] = field(default_factory=list)
    kind: str = "local"  # or "remote": an A2A agent at agent_card_url
    agent_card_url: Optional[str] = None
    token_env: Optional[str] = None  # the variable holding its bearer token

    @property
    def remote(self) -> bool:
        return self.kind == "remote"

    def call_remote(self, prompt: str) -> str:
        """Send `prompt` to the remote agent; "Error: ..." when it can't be done."""
        import os

        from joshu.core.a2a_client import RemoteAgent, RemoteAgentError

        if not self.trusted():
            return (
                f"Error: '{self.name}' is a remote agent defined by an untrusted project: "
                "trust the project to send it tasks"
            )
        token = os.environ.get(self.token_env) if self.token_env else None
        if self.token_env and not token:
            return f"Error: '{self.name}' needs its token in ${self.token_env}"
        try:
            return RemoteAgent(str(self.agent_card_url), token).send(prompt)
        except RemoteAgentError as e:
            return f"Error: {self.name}: {e}"

    @property
    def source(self) -> str:
        """ "user" (~/.joshu/agents), "project" (.joshu/agents) or "plugin"."""
        from joshu.core.sessions import joshu_home

        if self.path is None:
            return "plugin"
        folder = self.path.resolve().parent
        if folder == (joshu_home() / "agents").resolve():
            return "user"
        if folder.parts[-2:] in ((".joshu", "agents"), (".claude", "agents")):
            return "project"
        return "plugin"

    def trusted(self) -> bool:
        """Whether its hooks may run: anything but an untrusted project's definition."""
        if self.source != "project" or self.path is None:
            return True
        from joshu.core.config import _same_path, get_config_manager

        project = self.path.resolve().parent.parent.parent
        trusted = get_config_manager().get("trusted_projects") or []
        return any(_same_path(str(p), project) for p in trusted)


def agent_dirs(cwd: Optional[Path] = None) -> List[Path]:
    """Directories searched for sub-agent definitions, lowest priority first."""
    from joshu.core.claude_compat import claude_project_files
    from joshu.core.plugins import plugin_dirs
    from joshu.core.sessions import joshu_home

    cwd = cwd or Path.cwd()
    claude = [cwd / ".claude" / "agents"] if claude_project_files() else []
    return [*plugin_dirs("agents"), joshu_home() / "agents", *claude, cwd / AGENTS_SUBDIR]


def discover_subagents(cwd: Optional[Path] = None) -> Dict[str, SubagentSpec]:
    """All sub-agent definitions by name; project definitions override user ones."""
    specs: Dict[str, SubagentSpec] = {}
    for directory in agent_dirs(cwd):
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            for spec in load_subagents(path):
                specs[spec.name] = spec
    return specs


def load_subagents(path: Path) -> List[SubagentSpec]:
    """Parse one definition file; an empty list for other or invalid files."""
    if not path.is_file():
        return []
    if path.suffix == ".md":
        spec = _load_markdown(path)
        return [spec] if spec else []
    if path.suffix in (".yaml", ".yml", ".json"):
        return _load_definitions(path)
    return []


def _load_markdown(path: Path) -> Optional[SubagentSpec]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        logger.warning(f"Could not read agent {path}: {e}")
        return None

    fields: Dict[str, Any] = {}
    match = _FRONT_MATTER.match(text)
    if match:
        fields = _front_matter(match.group(1))
        text = text[match.end() :]

    name = str(fields.get("name") or path.stem)
    if not _NAME_PATTERN.match(name):
        logger.warning(f"Skipping agent {path}: invalid name '{name}'")
        return None
    if str(fields.get("kind") or "").strip().lower() == "remote":
        card_url = str(fields.get("agent_card_url") or fields.get("url") or "").strip()
        if not card_url.startswith(("http://", "https://")):
            logger.warning(f"Skipping agent {path}: a remote agent needs an http(s) agent_card_url")
            return None
        return SubagentSpec(
            name=name,
            description=str(fields.get("description") or f"The {name} remote agent"),
            system_prompt=text.strip(),
            path=path,
            kind="remote",
            agent_card_url=card_url,
            token_env=str(fields.get("token_env") or "").strip() or None,
        )
    if not text.strip():
        logger.warning(f"Skipping agent {path}: empty system prompt")
        return None

    from joshu.core.claude_compat import MODEL_ALIASES, joshu_tool

    tools = None
    if fields.get("tools"):
        # Claude Code names (Read, Bash, ...) work too
        tools = [joshu_tool(t) for t in _names(fields["tools"])]
    model = str(fields.get("model") or "") or None
    if model and model.lower() in MODEL_ALIASES:
        model = None  # a Claude Code alias (sonnet, opus, ...): the main model

    max_turns = None
    if str(fields.get("max_turns", "")).isdigit():
        max_turns = int(fields["max_turns"]) or None

    mode_text = str(fields.get("permission_mode") or fields.get("permissionMode") or "")
    mode = _MODES.get(mode_text.strip().lower().replace("-", "_")) if mode_text else None
    if mode_text and mode is None:
        logger.warning(f"Agent {path}: unknown permission_mode '{mode_text}', ignored")
    hooks = fields.get("hooks")
    servers = fields.get("mcp_servers", fields.get("mcpServers"))

    return SubagentSpec(
        name=name,
        description=str(fields.get("description") or f"The {name} sub-agent"),
        system_prompt=text.strip(),
        tools=tools,
        model=model,
        max_turns=max_turns,
        path=path,
        permission_mode=mode,
        hooks=hooks if isinstance(hooks, dict) else {},
        mcp_servers=_names(servers) if servers else [],
    )


def _names(value: Any) -> List[str]:
    """A list from a YAML list or a comma / space separated string."""
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [t for t in re.split(r"[,\s]+", str(value)) if t.strip()]


def _front_matter(block: str) -> Dict[str, Any]:
    """YAML front matter; simple `key: value` lines when it isn't valid YAML."""
    import yaml

    try:
        data = yaml.safe_load(block)
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items()}
    except yaml.YAMLError:
        pass
    fields: Dict[str, Any] = {}
    for line in block.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip()] = value.split(" #")[0].strip().strip("\"'")
    return fields


def _load_definitions(path: Path) -> List[SubagentSpec]:
    from joshu.agents.loader import load_agents_from_path

    try:
        definitions = load_agents_from_path(path)
    except Exception as e:
        logger.warning(f"Could not load agent definitions from {path}: {e}")
        return []

    specs = []
    for definition in definitions:
        if not definition.enabled:
            continue
        model = definition.model_config.model_name.strip()
        specs.append(
            SubagentSpec(
                name=definition.name,
                description=definition.description,
                system_prompt=definition.prompt_config.system_prompt,
                tools=list(definition.tool_config.allowed_tools) or None,
                model=None if model.lower() in _INHERIT_MODELS else model,
                max_turns=definition.run_config.max_turns,
                path=path,
            )
        )
    return specs
