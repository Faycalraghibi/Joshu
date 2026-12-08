"""
Configuration management for Joshu Assistant.
Handles user preferences, model settings, and other configurable options.
"""

from __future__ import annotations

import copy
import logging
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

logger = logging.getLogger(__name__)

# Default configuration
DEFAULT_CONFIG = {
    "model": "nvidia/nemotron-3.5-lightning-30b-a3b",
    "max_tokens": 8192,
    "temperature": 0.1,
    "sandbox_enabled": True,
    # interactive mode settings
    "interactive": True,
    "vim_mode": False,
    "theme": "dark",
    "output_style": "default",
    "statusline": "",
    # Desktop notification (or the bell) when a long request finishes or waits
    "notifications": "auto",
    "notify_after_seconds": 20,
    # Look for a newer release once a day (GitHub), shown at interactive start
    "update_check": True,
    "history_limit": 1000,
    # Semantic memory settings
    "semantic_memory_similarity_threshold": 0.3,
    "semantic_memory_max_results": 5,
    "semantic_memory_min_content_length": 10,
    # Attention mechanism settings
    "attention_enabled": True,
    "attention_similarity_weight": 0.8,
    "attention_recency_weight": 0.2,
    "max_context_turns": 10,
    # Web search settings
    "web_search_enabled": True,
    "web_search_max_results": 5,
    "web_search_timeout": 10,
    # auto, duckduckgo, brave, tavily, exa or searxng
    "web_search_provider": "auto",
    "searxng_url": "",
    # MCP Server settings
    "mcp_enabled": True,
    "defer_mcp_tools": "auto",
    "protected_paths": [],
    "allow_paths": [],
    "mask_secrets": True,
    "parallel_tools": True,
    "lsp": {},
    "mcp_discovery_on_startup": True,
    "mcp_servers": {},
    # Model provider settings (see joshu.core.providers)
    "provider": "nvidia",
    "providers": {},
    "fallback_providers": [],
    "auto_memory": True,
    "request_timeout": 120,
    "request_retries": 3,
    # Agent loop settings
    "agent_max_turns": 50,
    # A map of the project's files and definitions in the system prompt:
    # auto (when the project is small enough), always, never
    "repo_map": "auto",
    # Spending limits (0 = none): the session's cost in USD (models without a
    # known price count as free), and the tokens one request may use
    "max_budget_usd": 0.0,
    "max_request_tokens": 0,
    # Ask the agent once to check its work before it finishes a request
    # that edited files or ran commands
    "self_review": True,
    # The project's tests, run before finishing a request that edited code
    # without running them: "" finds the command, "off" turns it off
    "verify_command": "",
    # Model that reviews actions in the auto permission mode ("" = the main one)
    "auto_mode_model": "",
    # Levels of sub-agents below the main agent: 1 = sub-agents can't start
    # their own, 2 = they can start read-only ones (which can't), ...
    "subagent_depth": 2,
    # Seconds a background job waits for `joshu jobs approve|deny` (then denied)
    "job_approval_timeout": 1800,
    # Model for prompt hooks ("" = the configured model)
    "hook_model": "",
    "verify_timeout": 300,
    # Reasoning models' thinking: auto (skip it right after successful reads and
    # searches, where it mostly costs time), on (the model's default), or off
    "thinking": "auto",
    # Reasoning effort sent to the model: "" (the provider's default), low,
    # medium, high, xhigh or max (/effort, --effort)
    "effort": "",
    # Send a broken final reply (a tool call written as text, a few words right
    # after a failed tool call) back to the model, up to twice per request
    "retry_broken_replies": True,
    "permission_mode": "default",
    # False forbids bypass mode (Shift+Tab, --permission-mode bypass, -y); meant
    # for managed settings
    "allow_bypass": True,
    # False forbids auto mode (a model reviews actions); meant for managed settings
    "allow_auto_mode": True,
    # Read the project's .claude/ folder too: agents, skills, commands, and
    # hooks from .claude/settings.json (those only in a trusted project)
    "claude_project_files": True,
    # True in managed settings: only the administrator's permission rules
    # apply (other layers' rules and saved approvals are ignored)
    "managed_rules_only": False,
    # MCP servers that may be added: names, "command:<glob>" (the command
    # line) or "url:<glob>"; None: any. The deny list wins over it.
    "mcp_allowed_servers": None,
    "mcp_denied_servers": None,
    # A2A clients may ask for bypass mode only when the server allows it
    "a2a_allow_bypass": False,
    # web_fetch refuses localhost and private addresses unless this is true
    "web_fetch_allow_private": False,
    "read_images": True,
    "shadow_checkpoints": True,
    "telemetry_otlp_endpoint": "",
    # apply_patch up front: auto (GPT / Codex models), patch (always), replace (on demand)
    "edit_format": "auto",
    # IDE server for the VS Code companion: auto (in VS Code's terminal), true, false
    "ide_integration": "auto",
    "context_window": 128000,
    "compact_threshold": 0.8,
    "tool_output_limit": 16000,
    "clear_tool_results_at": 60000,
    "save_sessions": True,
    "hooks": {},
    "model_pricing": {},
    "trusted_projects": [],
    "models": {},
    "permissions": {"allow": [], "ask": [], "deny": []},
    "diagnostics_enabled": True,
    "diagnostics": {},
    "shell_sandbox": {"mode": "off"},
}


TRI_STATE_KEYS = {"defer_mcp_tools", "repo_map"}


def _coerce_config_value(key: str, value: Any) -> Tuple[bool, Any]:
    """
    Check a value against the type of its default and coerce compatible numbers.

    Returns:
        (is_valid, coerced_value). Keys without a known default pass through unchanged.
    """
    if key not in DEFAULT_CONFIG:
        return True, value

    default = DEFAULT_CONFIG[key]

    if key == "effort":
        text = str(value or "").strip().lower()
        text = "" if text in ("auto", "default", "none") else text
        return text in ("", "low", "medium", "high", "xhigh", "max"), text

    if key in ("mcp_allowed_servers", "mcp_denied_servers"):
        if value is None:
            return True, None
        if isinstance(value, str):
            value = [value]
        return isinstance(value, list), [str(v) for v in value] if isinstance(
            value, list
        ) else value

    # lsp: false, or {language: command}
    if key == "lsp":
        return value is False or value is True or isinstance(value, dict), value

    # auto / always / never settings that also accept true / false
    if key in TRI_STATE_KEYS:
        if isinstance(value, bool):
            return True, "always" if value else "never"
        text = str(value).strip().lower()
        aliases = {"true": "always", "false": "never", "on": "always", "off": "never"}
        text = aliases.get(text, text)
        return text in ("auto", "always", "never"), text

    # Optional[bool] settings (default None)
    if default is None:
        return value is None or isinstance(value, bool), value

    if isinstance(default, bool):
        return isinstance(value, bool), value

    if isinstance(default, int):
        if isinstance(value, bool):
            return False, value
        if isinstance(value, int):
            return True, value
        if isinstance(value, float) and value.is_integer():
            return True, int(value)
        return False, value

    if isinstance(default, float):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return True, float(value)
        return False, value

    return isinstance(value, type(default)), value


@dataclass
class JoshuConfig:
    """Joshu Configuration Data Class"""

    model: str = "nvidia/nemotron-3.5-lightning-30b-a3b"
    max_tokens: int = 8192
    temperature: float = 0.1
    sandbox_enabled: bool = True
    # interactive mode settings
    interactive: bool = True
    vim_mode: bool = False
    theme: str = "dark"
    output_style: str = "default"
    statusline: str = ""
    notifications: str = "auto"
    notify_after_seconds: int = 20
    update_check: bool = True
    history_limit: int = 1000
    # Semantic memory settings
    semantic_memory_similarity_threshold: float = 0.3
    semantic_memory_max_results: int = 5
    semantic_memory_min_content_length: int = 10
    # Attention mechanism settings
    attention_enabled: bool = True
    attention_similarity_weight: float = 0.8
    attention_recency_weight: float = 0.2
    max_context_turns: int = 10
    # Web search settings
    web_search_enabled: bool = True
    web_search_max_results: int = 5
    web_search_timeout: int = 10
    web_search_provider: str = "auto"
    searxng_url: str = ""
    # MCP Server settings
    mcp_enabled: bool = True
    defer_mcp_tools: str = "auto"
    protected_paths: List[str] = field(default_factory=list)
    allow_paths: List[str] = field(default_factory=list)
    mask_secrets: bool = True
    parallel_tools: bool = True
    lsp: Any = field(default_factory=dict)
    mcp_discovery_on_startup: bool = True
    mcp_servers: Dict[str, Any] = field(default_factory=dict)
    # Model provider settings (see joshu.core.providers)
    provider: str = "nvidia"
    providers: Dict[str, Any] = field(default_factory=dict)
    fallback_providers: List[str] = field(default_factory=list)
    auto_memory: bool = True
    request_timeout: float = 120
    request_retries: int = 3
    # Agent loop settings
    agent_max_turns: int = 50
    repo_map: str = "auto"
    max_budget_usd: float = 0.0
    max_request_tokens: int = 0
    self_review: bool = True
    verify_command: str = ""
    subagent_depth: int = 2
    auto_mode_model: str = ""
    job_approval_timeout: int = 1800
    hook_model: str = ""
    verify_timeout: int = 300
    thinking: str = "auto"
    effort: str = ""
    allow_bypass: bool = True
    allow_auto_mode: bool = True
    claude_project_files: bool = True
    managed_rules_only: bool = False
    mcp_allowed_servers: Optional[List[str]] = None
    mcp_denied_servers: Optional[List[str]] = None
    a2a_allow_bypass: bool = False
    web_fetch_allow_private: bool = False
    read_images: bool = True
    shadow_checkpoints: bool = True
    telemetry_otlp_endpoint: str = ""
    edit_format: str = "auto"
    ide_integration: Any = "auto"
    retry_broken_replies: bool = True
    permission_mode: str = "default"
    context_window: int = 128000
    compact_threshold: float = 0.8
    tool_output_limit: int = 16000
    clear_tool_results_at: int = 60000
    save_sessions: bool = True
    hooks: Dict[str, Any] = field(default_factory=dict)
    model_pricing: Dict[str, Any] = field(default_factory=dict)
    trusted_projects: List[str] = field(default_factory=list)
    models: Dict[str, Any] = field(default_factory=dict)
    permissions: Dict[str, Any] = field(
        default_factory=lambda: {"allow": [], "ask": [], "deny": []}
    )
    diagnostics_enabled: bool = True
    diagnostics: Dict[str, Any] = field(default_factory=dict)
    shell_sandbox: Dict[str, Any] = field(default_factory=lambda: {"mode": "off"})

    @classmethod
    def from_dict(cls, config_dict: Dict[str, Any]) -> "JoshuConfig":
        """Create JoshuConfig from dictionary, using defaults for missing values."""
        # Use defaults for missing keys
        for key, default_value in DEFAULT_CONFIG.items():
            if key not in config_dict:
                config_dict[key] = copy.deepcopy(default_value)
                continue

            is_valid, coerced = _coerce_config_value(key, config_dict[key])
            if is_valid:
                config_dict[key] = coerced
            else:
                logger.warning(
                    f"Invalid value for '{key}': {config_dict[key]!r}; "
                    f"using default {default_value!r}"
                )
                config_dict[key] = copy.deepcopy(default_value)

        return cls(**{key: config_dict[key] for key in DEFAULT_CONFIG})

    def to_dict(self) -> Dict[str, Any]:
        """Convert JoshuConfig to dictionary."""
        return asdict(self)


PROJECT_CONFIG = Path(".joshu") / "config.yaml"
# Settings a project config may not change, whether trusted or not
USER_ONLY_KEYS = {"trusted_projects"}


def install_config_path() -> Path:
    """config/config.yaml in a source checkout (absent in a regular pip install)."""
    return Path(__file__).resolve().parents[3] / "config" / "config.yaml"


def managed_settings_path() -> Path:
    """
    The administrator's managed-settings.yaml ($JOSHU_MANAGED_SETTINGS, else
    %ProgramData%\\joshu on Windows, /Library/Application Support/joshu on
    macOS, /etc/joshu elsewhere).
    """
    override = os.environ.get("JOSHU_MANAGED_SETTINGS")
    if override:
        return Path(override)
    if os.name == "nt":
        base = Path(os.environ.get("ProgramData") or r"C:\ProgramData")
    elif sys.platform == "darwin":
        base = Path("/Library/Application Support")
    else:
        base = Path("/etc")
    return base / "joshu" / "managed-settings.yaml"


def _union_rules(*rule_sets: Any) -> Dict[str, List[str]]:
    """permissions mappings combined: every allow, ask and deny rule of each, once."""
    combined: Dict[str, List[str]] = {"allow": [], "ask": [], "deny": []}
    for rules in rule_sets:
        if not isinstance(rules, dict):
            continue
        for kind in ("allow", "ask", "deny"):
            for rule in rules.get(kind) or []:
                if rule not in combined[kind]:
                    combined[kind].append(rule)
    return combined


def user_config_path() -> Path:
    from joshu.core.paths import joshu_home

    return joshu_home() / "config.yaml"


def find_project_config(start: Optional[Path] = None) -> Optional[Path]:
    """The nearest .joshu/config.yaml at or above `start` (not the user config)."""
    user_config = user_config_path().resolve()
    home = Path.home().resolve()
    current = (start or Path.cwd()).resolve()
    for directory in [current, *current.parents]:
        if directory == home:
            # ~/.joshu is Joshu's default data directory, never a project
            return None
        candidate = directory / PROJECT_CONFIG
        if candidate.is_file():
            if candidate.resolve() == user_config:
                return None
            return candidate
    return None


def _same_path(a: str, b: Path) -> bool:
    try:
        return Path(a).expanduser().resolve() == b.resolve()
    except (OSError, ValueError):
        return False


class ConfigManager:
    """
    Loads and saves Joshu configuration.

    With an explicit path, that single file is the whole configuration (the
    original behaviour, used by tests and tools). Otherwise settings are
    layered, later layers winning:

        1. built-in defaults
        2. config/config.yaml in a source checkout (read-only)
        3. ~/.joshu/config.yaml, the user config; `joshu config --set` writes here
        4. .joshu/config.yaml in the project (nearest one above the current
           directory), only if the project is trusted (`joshu trust`), because
           a project config can run commands (hooks, diagnostics) and choose
           where code and API keys are sent (providers)
        5. managed-settings.yaml set by an administrator (managed_settings_path):
           its settings win and can't be changed (`set` refuses them), except
           `permissions`, whose rules are added to everyone's
    """

    def __init__(self, config_path: Optional[str] = None):
        """
        Args:
            config_path: Use this single file instead of the layered setup.
        """
        self.layered = config_path is None
        self.config_path = user_config_path() if self.layered else Path(config_path)
        self.layers: List[Tuple[str, Path]] = []
        self.untrusted_project_config: Optional[Path] = None
        self._layer_data: List[Dict[str, Any]] = []
        self._user_data: Dict[str, Any] = {}
        self._project_data: Dict[str, Any] = {}
        self._managed_data: Dict[str, Any] = {}
        self.config: JoshuConfig = JoshuConfig()
        self.load_config()

    # ---------------------------------------------------------------- load

    def load_config(self) -> bool:
        """Load configuration. Returns False if a file couldn't be read."""
        if not self.layered:
            return self._load_single_file()

        ok = True
        self.layers = []
        self._layer_data = []
        self.untrusted_project_config = None

        install = install_config_path()
        if install.is_file():
            data, read_ok = self._read(install)
            ok &= read_ok
            self._layer_data.append(data)
            self.layers.append(("install", install))

        user_data, read_ok = (
            self._read(self.config_path) if self.config_path.is_file() else ({}, True)
        )
        ok &= read_ok
        self._user_data = user_data
        if self.config_path.is_file():
            self.layers.append(("user", self.config_path))

        project = find_project_config()
        if project is not None:
            trusted = self._effective_value("trusted_projects") or []
            if any(_same_path(str(p), project.parent.parent) for p in trusted):
                data, read_ok = self._read(project)
                ok &= read_ok
                self._project_data = {k: v for k, v in data.items() if k not in USER_ONLY_KEYS}
                self.layers.append(("project", project))
            else:
                self._project_data = {}
                self.untrusted_project_config = project
        else:
            self._project_data = {}

        self._managed_data = {}
        managed = managed_settings_path()
        if managed.is_file():
            data, read_ok = self._read(managed)
            ok &= read_ok
            self._managed_data = data
            self.layers.append(("managed", managed))

        self._rebuild()
        return ok

    def is_set(self, key: str) -> bool:
        """Whether a settings file (or set()) gives `key` a value, rather than the default."""
        if not self.layered:
            return getattr(self.config, key, None) != DEFAULT_CONFIG.get(key)
        sources = [*self._layer_data, self._user_data, self._project_data, self._managed_data]
        return any(key in data for data in sources)

    def locked_keys(self) -> List[str]:
        """Settings fixed by managed settings (permissions rules only add, so not listed)."""
        return sorted(k for k in self._managed_data if k != "permissions")

    def locked_reason(self, key: str, value: Any = None) -> Optional[str]:
        """Why `set(key, value)` is refused by managed settings, or None."""
        if not self.layered:
            return None
        if key in self.locked_keys():
            return f"{key} is set by your administrator ({managed_settings_path()})"
        if key == "permissions" and self.get("managed_rules_only", False):
            return f"only your administrator's permission rules apply ({managed_settings_path()})"
        mode = str(value).strip().lower()
        if key == "permission_mode" and mode == "bypass":
            if not self.get("allow_bypass", True):
                return "bypass mode is turned off by your administrator"
        if key == "permission_mode" and mode == "auto":
            if not self.get("allow_auto_mode", True):
                return "auto mode is turned off by your administrator"
        return None

    def _effective_value(self, key: str) -> Any:
        value = DEFAULT_CONFIG.get(key)
        for data in [*self._layer_data, self._user_data]:
            if key in data:
                value = data[key]
        return value

    def _rebuild(self) -> None:
        merged: Dict[str, Any] = {}
        for data in [*self._layer_data, self._user_data, self._project_data]:
            merged.update(data)
        if self._managed_data:
            merged.update({k: v for k, v in self._managed_data.items() if k != "permissions"})
            if "permissions" in self._managed_data:
                merged["permissions"] = _union_rules(
                    merged.get("permissions"), self._managed_data["permissions"]
                )
            if self._managed_data.get("managed_rules_only"):
                merged["permissions"] = self._managed_data.get("permissions") or {}
            if merged.get("allow_bypass") is False and merged.get("permission_mode") == "bypass":
                merged["permission_mode"] = "default"
            if merged.get("allow_auto_mode") is False and merged.get("permission_mode") == "auto":
                merged["permission_mode"] = "default"
        self.config = JoshuConfig.from_dict(merged)

    def _read(self, path: Path) -> Tuple[Dict[str, Any], bool]:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception as e:
            logger.warning(f"Could not read {path}: {e}")
            return {}, False
        if not isinstance(data, dict):
            logger.warning(f"{path} must contain a mapping of settings")
            return {}, False
        return data, True

    def _load_single_file(self) -> bool:
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            if not self.config_path.exists():
                self.save_config()
                return True
            with open(self.config_path, "r", encoding="utf-8") as f:
                config_data = yaml.safe_load(f) or {}
            self.config = JoshuConfig.from_dict(config_data)
            logger.info(f"Configuration loaded from {self.config_path}")
            return True
        except Exception as e:
            logger.warning(f"Failed to load configuration: {e}")
            self.config = JoshuConfig()
            return False

    # ---------------------------------------------------------------- save

    def save_config(self) -> bool:
        """
        Save configuration. In layered mode only the settings set in the user
        config are written, so defaults and other layers aren't frozen in.
        """
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            data = self._user_data if self.layered else self.config.to_dict()
            with open(self.config_path, "w", encoding="utf-8") as f:
                yaml.dump(data, f, default_flow_style=False, sort_keys=False, allow_unicode=True)
            logger.info(f"Configuration saved to {self.config_path}")
            return True
        except Exception as e:
            logger.error(f"Failed to save configuration: {e}")
            return False

    # ------------------------------------------------------------- access

    def get(self, key: str, default: Any = None) -> Any:
        """Configuration value by key, or `default` for unknown keys."""
        return getattr(self.config, key, default)

    def set(self, key: str, value: Any) -> bool:
        """
        Set a configuration value (for this process; save_config persists it).

        Returns:
            True if value was set successfully, False if the key is unknown
            or the value has the wrong type.
        """
        if not hasattr(self.config, key):
            return False

        is_valid, coerced = _coerce_config_value(key, value)
        if not is_valid:
            return False
        reason = self.locked_reason(key, coerced)
        if reason is not None:
            logger.warning(f"Not changed: {reason}")
            return False

        setattr(self.config, key, coerced)
        if self.layered:
            self._user_data[key] = coerced
            if key == "permissions" and "permissions" in self._managed_data:
                self._rebuild()  # the administrator's rules stay
        return True

    def reset_to_defaults(self) -> None:
        """Forget the user's settings (other layers still apply)."""
        if self.layered:
            self._user_data = {}
            self._rebuild()
        else:
            self.config = JoshuConfig()

    def get_config_path(self) -> Path:
        """The file `save_config` writes (the user config in layered mode)."""
        return self.config_path

    # -------------------------------------------------------------- trust

    def trust_project(self, directory: Path) -> None:
        """Let `directory`'s .joshu/config.yaml apply (persisted in the user config)."""
        trusted = [str(p) for p in (self.get("trusted_projects") or [])]
        if not any(_same_path(p, directory) for p in trusted):
            trusted.append(str(directory.resolve()))
        self.set("trusted_projects", trusted)

    def untrust_project(self, directory: Path) -> bool:
        trusted = [str(p) for p in (self.get("trusted_projects") or [])]
        kept = [p for p in trusted if not _same_path(p, directory)]
        self.set("trusted_projects", kept)
        return len(kept) != len(trusted)


def get_config_manager() -> ConfigManager:
    """
    Get the global configuration manager instance.

    Returns:
        ConfigManager instance.
    """
    global _config_manager_instance
    if _config_manager_instance is None:
        _config_manager_instance = ConfigManager()
    return _config_manager_instance


# Module-level variable to store the singleton instance
_config_manager_instance: ConfigManager | None = None
