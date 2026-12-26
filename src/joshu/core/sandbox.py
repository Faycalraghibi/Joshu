"""
OS-level sandbox for the agent's shell commands.

A sandboxed command can write only inside the working directory (and a
private temp directory), and has no network unless allowed. Backends:

    bubblewrap   Linux (`bwrap`)
    seatbelt     macOS (`sandbox-exec`)
    docker       anywhere Docker runs; commands run in a Linux container with
                 the project mounted at /workspace

Configured in config.yaml:

    shell_sandbox:
      mode: auto          # off | auto | bubblewrap | seatbelt | docker
      network: false      # true: full network; a list of domains: only those,
                          # through a proxy (["github.com", "*.pypi.org"])
      image: python:3.12-slim   # docker only
      auto_allow: true    # sandboxed commands run without asking
                          # (commands flagged unsafe still ask)
      hide: [~/.ssh, ...] # paths sandboxed commands can't read (bubblewrap,
                          # seatbelt); default: common credential locations
      protect: [.git/hooks/, .joshu/, ...]  # read-only inside the workspace
                          # (all backends); default: git hooks and config,
                          # agent settings, shell startup files
      fail_if_unavailable: false  # true: no sandbox here means the agent's
                          # shell commands are refused, not run unsandboxed

`auto` picks the first backend that works on this machine. If the requested
sandbox isn't available, commands run unsandboxed and still need approval.
"""

from __future__ import annotations

import atexit
import logging
import os
import platform
import shlex
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

MODES = ("off", "auto", "bubblewrap", "seatbelt", "docker")
DEFAULT_DOCKER_IMAGE = "python:3.12-slim"
DOCKER_WORKDIR = "/workspace"
# Inside the sandbox: where the proxy socket and the bridge are mounted, and
# the port the bridge listens on
NET_DIR = "/tmp/.joshu-net"
NET_BRIDGE = "/tmp/.joshu-net-bridge.py"
BRIDGE_PORT = 3128
# Credentials sandboxed commands have no reason to read (shell_sandbox.hide)
DEFAULT_HIDDEN = [
    "~/.ssh",
    "~/.aws",
    "~/.gnupg",
    "~/.azure",
    "~/.config/gcloud",
    "~/.kube",
    "~/.docker",
    "~/.netrc",
    "~/.git-credentials",
    "~/.npmrc",
    "~/.pypirc",
    "~/.joshu/config.yaml",
]
# Writable places a command could use to run code later, outside the sandbox
# (git hooks, agent settings, shell startup files): read-only when they are
# inside the workspace (shell_sandbox.protect). Relative to the workspace; a
# trailing slash marks a folder, so it's protected even before it exists.
DEFAULT_PROTECTED = [
    ".git/hooks/",
    ".git/config",
    ".joshu/",
    ".claude/",
    "~/.bashrc",
    "~/.bash_profile",
    "~/.bash_login",
    "~/.profile",
    "~/.zshrc",
    "~/.zprofile",
    "~/.zshenv",
    "~/.zlogin",
    "~/.config/fish/",
]


@dataclass
class SandboxSettings:
    mode: str = "off"
    network: bool = False
    image: str = DEFAULT_DOCKER_IMAGE
    auto_allow: bool = True
    hide: List[str] = field(default_factory=lambda: list(DEFAULT_HIDDEN))
    # Domains reachable through the proxy (network set to a list)
    allowed_domains: List[str] = field(default_factory=list)
    protect: List[str] = field(default_factory=lambda: list(DEFAULT_PROTECTED))
    # No sandbox available: refuse shell commands instead of running them bare
    fail_if_unavailable: bool = False

    @classmethod
    def from_config(cls, data: Optional[Dict[str, Any]]) -> "SandboxSettings":
        data = data or {}
        mode = str(data.get("mode", "off")).strip().lower()
        if mode not in MODES:
            raise ValueError(f"shell_sandbox.mode must be one of {', '.join(MODES)}, not '{mode}'")
        network = data.get("network", False)
        domains: List[str] = []
        if isinstance(network, str) and network.strip().lower() not in (
            "true",
            "false",
            "yes",
            "no",
            "on",
            "off",
            "",
        ):
            network = [part for part in network.replace(",", " ").split()]
        if isinstance(network, (list, tuple)):
            domains = [str(d).strip() for d in network if str(d).strip()]
            network = False
        elif isinstance(network, str):
            network = network.strip().lower() in ("true", "yes", "on")
        return cls(
            mode=mode,
            network=bool(network),
            allowed_domains=domains,
            image=str(data.get("image") or DEFAULT_DOCKER_IMAGE),
            auto_allow=bool(data.get("auto_allow", True)),
            hide=[str(p) for p in data.get("hide", DEFAULT_HIDDEN) or []],
            protect=[str(p) for p in data.get("protect", DEFAULT_PROTECTED) or []],
            fail_if_unavailable=_flag(data.get("fail_if_unavailable", False)),
        )


def _flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "on", "1")
    return bool(value)


REFUSAL = (
    "Shell commands are refused: shell_sandbox.fail_if_unavailable is set and no sandbox "
    "can run here. Use the file tools, or ask the user to set up the sandbox."
)


class Sandbox:
    """Wraps a shell command so it runs isolated."""

    name = "none"

    def __init__(
        self,
        workspace: Path,
        network: bool = False,
        hide: Optional[List[str]] = None,
        allowed_domains: Optional[List[str]] = None,
        protect: Optional[List[str]] = None,
    ) -> None:
        self.workspace = workspace.resolve()
        self.network = network
        self.hide = list(DEFAULT_HIDDEN if hide is None else hide)
        self.protect = list(DEFAULT_PROTECTED if protect is None else protect)
        self.allowed_domains = [] if network else list(allowed_domains or [])
        self._proxy: Any = None
        self._proxy_lock = threading.Lock()
        self._atexit_handler: Optional[Callable[[], None]] = None

    def proxy(self) -> Any:
        """The domain proxy (started on first use), or None without an allowlist."""
        if not self.allowed_domains:
            return None
        with self._proxy_lock:
            if self._proxy is None:
                from joshu.core.net_proxy import DomainProxy

                proxy = DomainProxy(self.allowed_domains).start()
                self._proxy = proxy
                self._atexit_handler = self.close
                atexit.register(self._atexit_handler)
            return self._proxy

    def close(self) -> None:
        """Stop the domain proxy if running and unregister its process-exit cleanup."""
        with self._proxy_lock:
            proxy = self._proxy
            self._proxy = None
            handler = self._atexit_handler
            self._atexit_handler = None
        if handler is not None:
            atexit.unregister(handler)
        if proxy is not None:
            try:
                proxy.stop()
            except Exception as e:
                logger.debug(f"Error stopping sandbox proxy: {e}")

    def _network_text(self) -> str:
        if self.network:
            return "network access allowed"
        if self.allowed_domains:
            return "network only to " + ", ".join(self.allowed_domains) + " (through a proxy)"
        return "no network access"

    @staticmethod
    def proxy_exports(url: str) -> str:
        """Shell exports pointing HTTP clients at the proxy."""
        names = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY")
        exports = " ".join(f"{name}={url}" for name in names)
        return f"export {exports} NO_PROXY= no_proxy=; "

    def _bridge_prefix(self, python: str) -> str:
        """Start the in-sandbox bridge to the proxy socket, then set the proxy variables."""
        return (
            f"{shlex.quote(python)} -I {NET_BRIDGE} {BRIDGE_PORT} unix:{NET_DIR}/proxy.sock && "
            + self.proxy_exports(f"http://127.0.0.1:{BRIDGE_PORT}")
        )

    def hidden_paths(self) -> List[Path]:
        """Existing paths to hide, never one that holds the workspace."""
        paths = []
        for entry in self.hide:
            path = Path(entry).expanduser()
            if not path.exists():
                continue
            path = path.resolve()
            try:
                self.workspace.relative_to(path)
                continue  # the project is inside it: hiding it would hide the project
            except ValueError:
                pass
            paths.append(path)
        return paths

    def protected_paths(self) -> List[Tuple[Path, bool]]:
        """
        (path, is a folder) for each protected entry inside the workspace.

        A missing entry counts when its parent exists (a command could create
        it); entries outside the workspace are already read-only.
        """
        found: List[Tuple[Path, bool]] = []
        for entry in self.protect:
            folder = entry.endswith(("/", "\\"))
            path = Path(entry.rstrip("/\\") or entry).expanduser()
            if not path.is_absolute():
                path = self.workspace / path
            path = path.resolve()
            if path == self.workspace:
                continue
            try:
                path.relative_to(self.workspace)
            except ValueError:
                continue
            if path.exists():
                found.append((path, path.is_dir()))
            elif path.parent.is_dir():
                found.append((path, folder))
        return found

    def argv(self, command: str, cwd: Optional[Path] = None) -> List[str]:
        """The program and arguments that run `command` inside the sandbox."""
        raise NotImplementedError

    def wrap(self, command: str, cwd: Optional[Path] = None) -> str:
        """`command` wrapped for the sandbox, as one shell command line."""
        return join_command(self.argv(command, cwd))

    def describe(self) -> str:
        """One line for the system prompt."""
        net = self._network_text()
        hidden = " credential files (~/.ssh, ...) can't be read;" if self.hide else ""
        protected = self._protected_text()
        return (
            f"Shell commands run in a {self.name} sandbox: they can write only inside the "
            f"working directory and temp files;{protected}{hidden} {net}."
        )

    def _protected_text(self) -> str:
        if not self.protect:
            return ""
        return " git hooks, git config and agent settings (.joshu, .claude) are read-only;"

    def _cwd(self, cwd: Optional[Path]) -> Path:
        cwd = (cwd or self.workspace).resolve()
        try:
            cwd.relative_to(self.workspace)
        except ValueError:
            return self.workspace
        return cwd


class BubblewrapSandbox(Sandbox):
    name = "bubblewrap"

    def _hide_args(self) -> List[str]:
        return [arg for path in self.hidden_paths() for arg in _bwrap_hide(path)]

    def _protect_args(self) -> List[str]:
        args: List[str] = []
        for path, folder in self.protected_paths():
            p = str(path)
            if path.exists():
                args += ["--ro-bind", p, p]
            elif folder:
                # Missing: an empty read-only folder in its place, so nothing
                # can be created there (leaves an empty folder in the project)
                args += ["--tmpfs", p, "--remount-ro", p]
        return args

    def argv(self, command: str, cwd: Optional[Path] = None) -> List[str]:
        ws = str(self.workspace)
        args = [
            "bwrap",
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
            "--bind", ws, ws,
            *self._protect_args(),
            *self._hide_args(),
            "--chdir", str(self._cwd(cwd)),
            "--unshare-pid",
            "--die-with-parent",
            # Its own session: no TIOCSTI input pushed into the user's terminal
            "--new-session",
        ]  # fmt: skip
        if not self.network:
            args.append("--unshare-net")
        proxy = self.proxy()
        if proxy is not None and proxy.unix_path:
            # No network but loopback: a bridge forwards a local port to the
            # proxy's socket (bwrap mounts after the /tmp tmpfs)
            args += [
                "--bind", os.path.dirname(proxy.unix_path), NET_DIR,
                "--ro-bind", _bridge_script(), NET_BRIDGE,
            ]  # fmt: skip
            command = self._bridge_prefix(sys.executable) + command
        return args + ["--", "/bin/sh", "-c", command]


def _bwrap_hide(path: Path) -> List[str]:
    """Hide a directory behind an empty tmpfs, a file behind /dev/null."""
    if path.is_dir():
        return ["--tmpfs", str(path)]
    return ["--ro-bind", "/dev/null", str(path)]


def seatbelt_string(text: str) -> str:
    """`text` as a string literal in a seatbelt profile (quotes and backslashes escaped)."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


class SeatbeltSandbox(Sandbox):
    name = "seatbelt"

    def profile(self) -> str:
        rules = [
            "(version 1)",
            "(allow default)",
            "(deny file-write*)",
            "(allow file-write*"
            f" (subpath {seatbelt_string(str(self.workspace))})"
            ' (subpath "/private/tmp") (subpath "/private/var/folders")'
            ' (literal "/dev/null") (literal "/dev/tty") (literal "/dev/zero"))',
        ]
        # After the allow rule: the last matching rule wins
        for path, folder in self.protected_paths():
            kind = "subpath" if folder else "literal"
            rules.append(f"(deny file-write* ({kind} {seatbelt_string(str(path))}))")
        if not self.network:
            rules.append("(deny network*)")
            proxy = self.proxy()
            if proxy is not None:
                rules.append(f'(allow network-outbound (remote ip "localhost:{proxy.port}"))')
        for path in self.hidden_paths():
            kind = "subpath" if path.is_dir() else "literal"
            rules.append(f"(deny file-read* ({kind} {seatbelt_string(str(path))}))")
        return "\n".join(rules)

    def argv(self, command: str, cwd: Optional[Path] = None) -> List[str]:
        profile = self.profile()  # starts the proxy when there is an allowlist
        proxy = self.proxy()
        exports = self.proxy_exports(f"http://127.0.0.1:{proxy.port}") if proxy else ""
        inner = f"cd {shlex.quote(str(self._cwd(cwd)))} && {exports}{command}"
        return ["sandbox-exec", "-p", profile, "/bin/sh", "-c", inner]


class DockerSandbox(Sandbox):
    name = "docker"

    def __init__(
        self,
        workspace: Path,
        network: bool = False,
        image: str = "",
        allowed_domains: Optional[List[str]] = None,
        protect: Optional[List[str]] = None,
    ) -> None:
        super().__init__(workspace, network, allowed_domains=allowed_domains, protect=protect)
        self.image = image or DEFAULT_DOCKER_IMAGE
        # The bridge needs a Unix socket mounted from the host (Linux)
        if self.allowed_domains and (os.name == "nt" or platform.system() != "Linux"):
            logger.warning(
                "shell_sandbox.network domains need the Docker sandbox on Linux; "
                "commands get no network"
            )
            self.allowed_domains = []

    def argv(self, command: str, cwd: Optional[Path] = None) -> List[str]:
        relative = self._cwd(cwd).relative_to(self.workspace)
        workdir = str(PurePosixPath(DOCKER_WORKDIR, *relative.parts))
        args = ["docker", "run", "--rm", "-v", f"{self.workspace}:{DOCKER_WORKDIR}", "-w", workdir]
        for path, _ in self.protected_paths():
            # Only existing ones: Docker would create a missing one as root
            if path.exists():
                inside = PurePosixPath(DOCKER_WORKDIR, *path.relative_to(self.workspace).parts)
                args += ["-v", f"{path}:{inside}:ro"]
        if hasattr(os, "getuid"):
            # Not root: files it writes belong to the user, and it can't do
            # what only root can in the container
            args += ["--user", f"{os.getuid()}:{os.getgid()}"]
        if not self.network:
            args += ["--network", "none"]
        proxy = self.proxy()
        if proxy is not None and proxy.unix_path:
            args += [
                "-v", f"{os.path.dirname(proxy.unix_path)}:{NET_DIR}",
                "-v", f"{_bridge_script()}:{NET_BRIDGE}:ro",
            ]  # fmt: skip
            command = self._bridge_prefix("python3") + command
        return args + [self.image, "sh", "-c", command]

    def describe(self) -> str:
        net = self._network_text()
        return (
            f"Shell commands run in a Linux Docker container ({self.image}) with the working "
            f"directory mounted at {DOCKER_WORKDIR}: use POSIX shell syntax and relative paths; "
            f"only files under {DOCKER_WORKDIR} persist;{self._protected_text()} {net}."
        )


def _bridge_script() -> str:
    """Path of joshu/core/net_bridge.py, mounted into the sandbox."""
    return str(Path(__file__).with_name("net_bridge.py").resolve())


def join_command(argv: List[str]) -> str:
    """Quote an argument list as one command line for the platform's shell."""
    if platform.system() == "Windows":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def resolve_sandbox(
    settings: SandboxSettings, workspace: Path
) -> Tuple[Optional[Sandbox], Optional[str]]:
    """
    The sandbox to use, and a warning when the requested one isn't available.

    Returns:
        (sandbox or None, warning or None)
    """
    if settings.mode == "off":
        return None, None

    candidates = {
        "bubblewrap": lambda: BubblewrapSandbox(
            workspace, settings.network, settings.hide, settings.allowed_domains, settings.protect
        ),
        "seatbelt": lambda: SeatbeltSandbox(
            workspace, settings.network, settings.hide, settings.allowed_domains, settings.protect
        ),
        "docker": lambda: DockerSandbox(
            workspace, settings.network, settings.image, settings.allowed_domains, settings.protect
        ),
    }
    order = list(candidates) if settings.mode == "auto" else [settings.mode]
    for name in order:
        if _available(name):
            return candidates[name](), None

    wanted = (
        "any sandbox (bubblewrap, seatbelt or docker)" if settings.mode == "auto" else settings.mode
    )
    return None, (
        f"Shell sandbox unavailable: {wanted} can't run on this machine. "
        "Commands run unsandboxed and need approval."
    )


def backend_available(name: str) -> bool:
    """Whether the sandbox backend `name` can run on this machine."""
    return _available(name)


def _available(name: str) -> bool:
    system = platform.system()
    if name == "bubblewrap":
        return system == "Linux" and _runs(["bwrap", "--ro-bind", "/", "/", "true"])
    if name == "seatbelt":
        return system == "Darwin" and shutil.which("sandbox-exec") is not None
    if name == "docker":
        # Commands run in a Linux image; an engine in Windows-container mode can't run it
        return _output(["docker", "info", "--format", "{{.OSType}}"]) == "linux"
    return False


def _runs(argv: List[str]) -> bool:
    return _output(argv) is not None


def _output(argv: List[str]) -> Optional[str]:
    """The command's stripped stdout if it exits 0, else None."""
    if shutil.which(argv[0]) is None:
        return None
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def configure_shell_sandbox(
    data: Optional[Dict[str, Any]], workspace: Path
) -> Tuple[Optional[Sandbox], bool, Optional[str]]:
    """
    Set up the shell sandbox from the `shell_sandbox` setting.

    Returns:
        (active sandbox or None, whether sandboxed commands skip approval,
        warning for the user or None)
    """
    from joshu.tools.shell_tool import (
        get_shell_config,
        set_shell_refusal,
        set_shell_sandbox,
    )

    prev = get_shell_config().sandbox
    try:
        settings = SandboxSettings.from_config(data)
    except ValueError as e:
        if prev is not None:
            close_fn = getattr(prev, "close", None)
            if callable(close_fn):
                close_fn()
        set_shell_sandbox(None)
        required = _flag((data or {}).get("fail_if_unavailable", False))
        set_shell_refusal(REFUSAL if required else None)
        refused = " Shell commands are refused." if required else ""
        return None, False, f"Invalid shell_sandbox setting: {e}.{refused}"

    sandbox, warning = resolve_sandbox(settings, workspace)
    if prev is not None and prev is not sandbox:
        close_fn = getattr(prev, "close", None)
        if callable(close_fn):
            close_fn()
    set_shell_sandbox(sandbox)
    if sandbox is None and settings.mode != "off" and settings.fail_if_unavailable:
        set_shell_refusal(REFUSAL)
        warning = (warning or "").split(" Commands run unsandboxed")[0] + (
            " Shell commands are refused (shell_sandbox.fail_if_unavailable)."
        )
    else:
        set_shell_refusal(None)
    return sandbox, sandbox is not None and settings.auto_allow, warning
