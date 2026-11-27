"""
Keeping secrets away from the model.

Two layers:

- Protected paths: files that usually hold credentials (.env, private keys,
  ~/.ssh, cloud credentials, ...). Reading or editing one, or a shell command
  that names one or prints the environment, always needs the user's explicit
  approval, whatever the permission mode. Search results skip them. Patterns
  can be added with `protected_paths` and exempted with `allow_paths`.
- Masking: anything that looks like an API key, token or private key in tool
  output is replaced with a marker before the model (or a saved session) sees
  it (`mask_secrets`, on by default).
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
from pathlib import PurePath
from typing import Any, Dict, Iterable, List, Optional

DEFAULT_PROTECTED = [
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.keystore",
    "*.jks",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "_netrc",
    ".git-credentials",
    "credentials",
    "credentials.json",
    "service-account*.json",
]
# Directories whose contents are all protected
PROTECTED_DIRS = {".ssh", ".aws", ".gnupg", ".azure", ".kube", ".docker"}
# Templates that only show which variables exist
DEFAULT_ALLOWED = ["*.example", "*.sample", "*.template", "*.dist", ".env.defaults"]

# Commands that print environment variables (which often hold API keys)
ENV_DUMP_COMMANDS = {
    "env",
    "printenv",
    "set",
    "export",
    "get-childitem env:",
    "gci env:",
    "dir env:",
}

FILE_TOOLS = {"read_file", "write_file", "replace", "multi_edit", "notebook_edit", "delete_file"}
SHELL_TOOL = "run_shell_command"


def _settings() -> tuple:
    try:
        from joshu.core.config import get_config_manager

        config = get_config_manager()
        protected = list(config.get("protected_paths") or [])
        allowed = list(config.get("allow_paths") or [])
    except Exception:
        protected, allowed = [], []
    return DEFAULT_PROTECTED + protected, DEFAULT_ALLOWED + allowed


def is_protected(path: str) -> bool:
    """Whether `path` (any form) is a protected file."""
    protected, allowed = _settings()
    normalized = str(path).replace("\\", "/").strip().strip('"').strip("'")
    if not normalized:
        return False
    parts = [p for p in PurePath(normalized).parts if p not in ("/", "\\")]
    name = parts[-1] if parts else normalized
    if _matches(name, allowed) or _matches(normalized, allowed):
        return False
    if any(part in PROTECTED_DIRS for part in parts[:-1]) or name in PROTECTED_DIRS:
        return True
    return _matches(name, protected) or _matches(normalized, protected)


def _matches(value: str, patterns: Iterable[str]) -> bool:
    lowered = value.lower()
    return any(fnmatch.fnmatchcase(lowered, p.lower()) for p in patterns)


def sensitive_reason(tool_name: str, arguments: Dict[str, Any]) -> Optional[str]:
    """Why this call needs explicit approval because of secrets, or None."""
    if tool_name == "apply_patch":
        from joshu.core.permissions import edit_paths

        for path in edit_paths(tool_name, arguments):
            if is_protected(path):
                return f"{path} is a protected file that may contain secrets"
        return None
    if tool_name in FILE_TOOLS:
        path = str(arguments.get("path", ""))
        if is_protected(path):
            return f"{path} is a protected file that may contain secrets"
        return None
    if tool_name == SHELL_TOOL:
        return _shell_reason(str(arguments.get("command", "")))
    return None


def _shell_reason(command: str) -> Optional[str]:
    lowered = " ".join(command.lower().split())
    for segment in re.split(r"&&|\|\||[;|]", lowered):
        segment = segment.strip()
        if segment in ENV_DUMP_COMMANDS or any(
            segment.startswith(c) and c.endswith(":") for c in ENV_DUMP_COMMANDS
        ):
            return "the command prints environment variables, which may contain secrets"
    for name in _variables_read(command):
        if SECRET_NAME.search(name):
            return f"the command reads {name}, an environment variable that may hold a secret"
    for token in _tokens(command):
        if is_protected(token):
            return f"the command uses {token}, a protected file that may contain secrets"
    return None


# Names of variables that usually hold secrets
SECRET_NAME = re.compile(
    r"(?i)API[_-]?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE[_-]?KEY|ACCESS[_-]?KEY|CREDENTIAL"
)
_NAME = r"([A-Za-z_][A-Za-z0-9_]*)"
# Ways a command reads an environment variable: $X, ${X}, $env:X, %X%,
# printenv X, os.environ["X"], os.getenv("X"), process.env.X / ["X"]
_VARIABLE_READS = [
    re.compile(r"\$\{?" + _NAME),
    re.compile(r"(?i)\$env:" + _NAME),
    re.compile(r"%" + _NAME + r"%"),
    re.compile(r"\bprintenv\s+" + _NAME),
    re.compile(r"environ(?:\.get)?\s*[\[(]\s*[\"']" + _NAME),
    re.compile(r"getenv\(\s*[\"']" + _NAME),
    re.compile(r"process\.env\.([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"process\.env\[\s*[\"']" + _NAME),
]


def _variables_read(command: str) -> List[str]:
    return [m.group(1) for pattern in _VARIABLE_READS for m in pattern.finditer(command)]


# ------------------------------------------------- environment of child commands

# Variables Joshu set from a .env file or saved keys (see note_loaded_variables)
_loaded_variables: set = set()
# Never passed on: the A2A server's own token
ALWAYS_HIDDEN_VARIABLES = {"JOSHU_A2A_TOKEN"}


def note_loaded_variables(before: Dict[str, str]) -> None:
    """Remember the variables set or changed since `before`: Joshu loaded them."""
    for key, value in os.environ.items():
        if before.get(key) != value:
            _loaded_variables.add(key)


def child_environment() -> Dict[str, str]:
    """
    The environment for commands Joshu runs: its own, without the secrets
    Joshu loaded itself (provider keys from .env or /login) and its A2A
    token. What the user's shell already had is passed on unchanged.
    """
    env = dict(os.environ)
    for key in list(env):
        if key in ALWAYS_HIDDEN_VARIABLES or (key in _loaded_variables and SECRET_NAME.search(key)):
            del env[key]
    return env


# ------------------------------------------------- masked text written back

REDACTION_MARKER = "[redacted"
REDACTION_ERROR = (
    "The new text contains a [redacted ...] marker. Secrets are masked in what you "
    "read, so writing the marker would replace the real value in the file. Leave the "
    "lines with secrets out of the edit (edit the lines around them with replace)."
)


def adds_redaction_marker(before: str, after: str) -> bool:
    """Whether `after` has more redaction markers than `before`."""
    return after.count(REDACTION_MARKER) > before.count(REDACTION_MARKER)


def _tokens(command: str) -> List[str]:
    try:
        tokens = shlex.split(command, posix=False)
    except ValueError:
        tokens = command.split()
    found = []
    for token in tokens:
        token = token.strip("\"'")
        # Redirections and options with paths: >.env, --env-file=.env
        for piece in re.split(r"[<>=]", token):
            if piece and not piece.startswith("-"):
                found.append(piece)
    return found


# ------------------------------------------------------------------- masking

_PATTERNS = [
    (
        "private key",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    ),
    ("Anthropic key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("OpenAI-style key", re.compile(r"\bsk-(?:proj-|or-v1-)?[A-Za-z0-9_-]{20,}")),
    ("NVIDIA key", re.compile(r"\bnvapi-[A-Za-z0-9_-]{20,}")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("AWS key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Google key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Hugging Face token", re.compile(r"\bhf_[A-Za-z0-9]{30,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("Stripe key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")),
    ("npm token", re.compile(r"\bnpm_[A-Za-z0-9]{36,}")),
    ("Groq key", re.compile(r"\bgsk_[A-Za-z0-9]{40,}")),
    ("xAI key", re.compile(r"\bxai-[A-Za-z0-9]{40,}")),
    ("Google OAuth token", re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}")),
]
# Secrets masked with the text around them kept: "Bearer <token>",
# "scheme://user:<password>@host"
_KEEP_AROUND = [
    re.compile(r"(?i)(\bBearer\s+)([A-Za-z0-9._~+/-]{16,}=*)()"),
    re.compile(r"(\b[A-Za-z][A-Za-z0-9+.-]*://[^\s:/@]+:)([^\s@/]+)(@)"),
]
_PASSWORD_NAME = re.compile(r"(?i)PASSWORD|PASSWD|SECRET")
# KEY=value / "token": "value" for names that look secret
_ASSIGNMENT = re.compile(
    r"""(?ix)
    \b([A-Z0-9_.-]*(?:API[_-]?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE[_-]?KEY|ACCESS[_-]?KEY)[A-Z0-9_]*)
    (\s*["']?\s*[:=]\s*["']?)
    ([^\s"',}]{8,})
    """
)


def mask_secrets(text: str) -> str:
    """`text` with API keys, tokens and private keys replaced by markers."""
    if not text:
        return text
    for label, pattern in _PATTERNS:
        text = pattern.sub(f"[redacted {label}]", text)
    for pattern in _KEEP_AROUND:
        text = pattern.sub(lambda m: f"{m.group(1)}[redacted]{m.group(3)}", text)

    def assignment(match: "re.Match[str]") -> str:
        value = match.group(3)
        if not _looks_secret(value, password=bool(_PASSWORD_NAME.search(match.group(1)))):
            return match.group(0)
        return f"{match.group(1)}{match.group(2)}[redacted]"

    return _ASSIGNMENT.sub(assignment, text)


def _looks_secret(value: str, password: bool = False) -> bool:
    """
    A literal secret rather than code (`os.environ["KEY"]`) or a number. A
    password can be letters only (`correcthorse`), so for names like PASSWORD
    any such value counts.
    """
    if value.startswith("[redacted") or any(c in value for c in "()[]{}$<>"):
        return False
    if value.isdigit() or value.lower() in ("true", "false", "none", "null", "changeme"):
        return False
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+", value):
        return False  # attribute access such as settings.API_KEY
    if password:
        return True
    has_letter = any(c.isalpha() for c in value)
    has_digit = any(c.isdigit() for c in value)
    return (has_letter and has_digit) or len(value) >= 20


def masking_enabled() -> bool:
    try:
        from joshu.core.config import get_config_manager

        return bool(get_config_manager().get("mask_secrets", True))
    except Exception:
        return True
