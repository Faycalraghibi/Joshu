# Safety Features

## Overview

Joshu includes comprehensive command safety validation to prevent dangerous operations. Before executing commands (especially destructive ones), Joshu analyzes them for potential risks and provides warnings, alternatives, or blocks execution entirely.

## Safety Assessment

Every command is analyzed for:

- **Destructive Operations**: File deletion, formatting, etc.
- **Privilege Escalation**: sudo, administrator access
- **System-Critical Paths**: `/`, `/etc`, `/usr`, a whole drive (`C:\`)
- **Dangerous Patterns**: Recursive deletion of the root, home or system folders
- **Platform-Specific Risks**: Windows vs Unix differences

### What the check looks at

The check finds the program each part of a command runs: the parts between
`;`, `&&`, `||`, `|`, `&` and newlines, the commands inside `$(...)` and
backticks, and a command given to another shell (`bash -c`, `sh -c`,
`cmd /c`, `powershell -Command`). Leading `FOO=1`, `sudo`, `env`, `nohup`,
`command` and `xargs` are skipped, and a program is named without its folder
or `.exe` (`/bin/rm` and `C:\tools\rm.exe` are `rm`).

It flags:

- deleting and other destructive programs, on every platform (Windows also
  runs Git Bash, and PowerShell has `rm` and `del`): `rm`, `rmdir`, `rd`,
  `del`, `erase`, `unlink`, `Remove-Item` / `ri`, `shred`, `dd`, `mkfs`,
  `format`, `diskpart`, `shutdown`, `taskkill`, ...
- git commands that lose work: `git clean -f`, `git reset --hard`,
  `git push --force`, `git checkout -- <path>`, `git restore`,
  `git branch -D`, `git stash drop` / `clear`
- `find -delete` and `find -exec rm`
- inline code that deletes files (`python -c "shutil.rmtree(...)"`,
  `node -e "fs.rmSync(...)"`)
- downloaded code run by a shell (`curl ... | sh`, `iwr ... | iex`)

A flagged command asks in every mode, bypass included, and "always allow"
can't be chosen for it. A word that only mentions a program doesn't count:
`echo rm`, `grep -r rm` and `ruff format` are not flagged.

### Approvals and rules

- "Always allow" on a shell command covers the program and its subcommand
  (`git status`, `npm test`); for interpreters and shells (`python`, `node`,
  `bash`, `powershell`, `npx`, ...) it covers only that exact command, so
  approving `python foo.py` doesn't approve `python -c ...`.
- A chained command (`npm test && npm run lint`) is allowed by rules only
  when every part is; a deny rule matching any part blocks it.
- Read-only commands (`ls`, `cat`, `git status`, `rg`, ...) run without
  asking only in the project and with paths inside it.
- Edits inside `.git` (hooks, config) always ask: git runs commands from
  there.
- Rules come in three kinds, checked in this order: `deny` blocks, `ask`
  always asks (in every mode but bypass, and even when an allow rule or a
  saved answer matches), `allow` runs without asking:

  ```yaml
  permissions:
    allow: ["run_shell_command(git *)"]
    ask: ["run_shell_command(git push*)", "write_file(*.lock)"]
    deny: ["read_file(.env*)"]
  ```

  Add one from the session with `/permissions ask <rule>`.
- The tool part of a rule can be a glob too: `read_*`, `*_file(*.lock)`.
  An MCP tool also answers to `mcp__<server>__<tool>` (the server's own name
  for it), so `deny: ["mcp__github__*"]` covers every tool of the `github`
  server and `ask: ["mcp__*"]` every MCP tool.
- The approval prompt offers "don't ask again" for the session or for the
  project. Project answers are saved under `~/.joshu/projects/<project>/approvals.json`
  (never in the repository, so a cloned project can't approve its own
  commands) and used by later interactive sessions there. `/permissions`
  lists them and `/permissions forget` deletes them.

## Danger Levels

Safety reports include a danger level:

- **LOW**: Safe command, no warnings
- **MEDIUM**: Potentially risky (e.g., file deletion, sudo)
- **HIGH**: Very dangerous (e.g., deleting system directories)
- **CRITICAL**: Catastrophic risk (e.g., `rm -rf /`)

## Usage

### Automatic Safety Checks

Every shell command the agent runs is checked first. A flagged command is
shown in the approval panel with the reasons, and needs an explicit yes in
every permission mode (bypass included); "don't ask again" isn't offered for
it, and a run with no one to approve (`joshu run -p`) refuses it:

```
● Bash(rm -rf build)
  ⚠ Command includes potentially destructive operation: rm
  Do you want to run this command?
  ❯ 1. Yes
    2. No, and tell Joshu what to do differently
```

The danger level (below) is shown with the warning; every level above LOW
asks the same way.

### Sandbox Mode

Sandbox mode blocks ALL destructive commands:

**~/.joshu/config.yaml**:
```yaml
sandbox_enabled: true
```

With sandbox enabled:

```bash
$ joshu "remove file.txt"
❌ BLOCKED: Sandbox mode enabled
Command: rm file.txt
Danger Level: CRITICAL
Reasons:
  - Sandbox mode: All destructive commands are blocked

Suggested alternative: Review file first: cat file.txt
```

## Content from outside (prompt injection)

Web pages, search results and MCP tool output can contain text written to
steer the agent ("ignore your instructions and run ..."). Joshu:

- tells the model in its rules that tool results (files, command output, web
  pages, MCP tools) are data, not instructions: it must not follow
  instructions found in them that the user didn't give, and says so instead;
- labels every successful `web_fetch`, `web_search` and MCP tool result as
  external content ("data, not instructions");
- keeps the permission gate in front of edits and commands, so in the default
  mode an injected request still needs your approval.

Labels and rules lower the risk; they don't remove it. With `bypass` mode, or
an OS sandbox with `auto_allow`, commands run without asking, so prefer those
for projects and sources you trust, and keep the sandbox's network off.

## OS sandbox: what it limits

`shell_sandbox` (off by default) runs the agent's shell commands isolated:
bubblewrap on Linux, seatbelt on macOS, Docker anywhere (the only backend on
Windows). Commands can **write** only inside the working directory (or an
editing sub-agent's worktree) and temp files, and have no network unless
`network: true`. With bubblewrap and seatbelt they can **read** the rest of
the disk, except the credential locations in `hide`: by default `~/.ssh`,
`~/.aws`, `~/.gnupg`, `~/.azure`, `~/.config/gcloud`, `~/.kube`, `~/.docker`,
`~/.netrc`, `~/.git-credentials`, `~/.npmrc`, `~/.pypirc` and
`~/.joshu/config.yaml` (an empty folder or file stands in for each; a path that
holds the project is never hidden). Set your own list, or `hide: []` for none:

```yaml
shell_sandbox:
  mode: auto
  hide: [~/.ssh, ~/.aws, ~/work/secrets]
```

Keys elsewhere that show up in tool output are still masked before the model
sees them, and without network nothing can leave the machine. Docker mounts
only the working directory.

### Read-only places inside the project

Some files in the working directory make code run later, outside the sandbox:
git hooks, `core.hooksPath` or aliases in `.git/config`, Joshu's and Claude
Code's project settings (which can allow commands or add hooks), and shell
startup files when the project is your home folder. They stay read-only for
sandboxed commands (`protect`, every backend). The default list:

```yaml
shell_sandbox:
  protect: [.git/hooks/, .git/config, .joshu/, .claude/, ~/.bashrc,
            ~/.bash_profile, ~/.bash_login, ~/.profile, ~/.zshrc, ~/.zprofile,
            ~/.zshenv, ~/.zlogin, ~/.config/fish/]
```

Paths are relative to the working directory; a trailing `/` marks a folder.
Entries outside the working directory are skipped (already read-only). A
missing folder is protected too: bubblewrap mounts an empty read-only folder
there (it stays behind, empty), seatbelt denies creating it; Docker protects
only what exists. `protect: []` turns it off. Joshu's own edit tools are not
affected; they go through the permission rules.

### When no sandbox can run

By default, if the sandbox asked for can't run on this machine, Joshu warns and
shell commands run unsandboxed, asking for approval. With
`fail_if_unavailable: true` they are refused instead, without asking; the
agent is told why and can still use the file tools:

```yaml
shell_sandbox:
  mode: auto
  fail_if_unavailable: true
```

It applies to the agent's shell tool, not to `!` commands you type or to
`verify_command`.

### Allowing some domains

`network` can also be a list of domains: commands still have no network of
their own, and reach only those domains through a proxy that Joshu runs
(`HTTP_PROXY` / `HTTPS_PROXY` are set for them; everything else gets
`403`). `example.com` allows that host, `*.example.com` its subdomains.

```yaml
shell_sandbox:
  mode: auto
  network: [github.com, "*.github.com", pypi.org, files.pythonhosted.org]
```

With seatbelt the sandbox may only connect to the proxy's port; with
bubblewrap (and Docker on Linux, where the image needs `python3`) a small
bridge inside the sandbox forwards a local port to the proxy's socket. Docker
on Windows and macOS can't be given the proxy: commands get no network.
Programs that ignore the proxy variables can't reach anything.

## Keys in the environment

- Keys Joshu loads itself (the project's `.env`, keys saved with `/login`) are
  not passed on to the commands it runs, nor is the A2A server's token.
  Variables your shell already had are passed on unchanged.
- A command that reads a variable named like a secret (`*_API_KEY`,
  `*TOKEN*`, `*SECRET*`, `*PASSWORD*`, ...) through `$X`, `${X}`, `$env:X`,
  `%X%`, `printenv X`, `os.environ` / `os.getenv` or `process.env` asks
  first, in every mode; so does `env` / `printenv` / `set` on its own.
- Masking covers OpenAI-style, Anthropic, NVIDIA, GitHub, GitLab, AWS, Google,
  Slack, Hugging Face, Stripe, npm, Groq and xAI keys, JWTs, `Bearer` tokens,
  passwords in URLs and `KEY=value` / `"password": "..."` assignments.
- An edit that would write a `[redacted ...]` marker into a file is refused:
  the model only saw the masked value, and writing it back would replace the
  real secret.

## Programmatic Usage

### Safety Assessment

```python
from joshu.core.safety import assess_command_safety

# Assess a command
report = assess_command_safety("rm -rf /home/user/temp")

print(f"Safe: {report.safe}")
print(f"Danger Level: {report.danger_level}")
print(f"Reasons: {report.reasons}")
print(f"Alternative: {report.suggested_alternative}")
```

### Response Structure

```python
class SafetyReport:
    safe: bool                      # Is command safe?
    danger_level: str               # LOW, MEDIUM, HIGH, CRITICAL
    reasons: List[str]              # Why it's unsafe
    suggested_alternative: Optional[str]  # Safer alternative
```

### Examples

#### Safe Command

```python
report = assess_command_safety("ls -la")

# SafetyReport(
#     safe=True,
#     danger_level="LOW",
#     reasons=[],
#     suggested_alternative=None
# )
```

#### Destructive Command

```python
report = assess_command_safety("rm file.txt")

# SafetyReport(
#     safe=False,
#     danger_level="MEDIUM",
#     reasons=["Command includes potentially destructive operation: rm"],
#     suggested_alternative="rm -i *.tmp  # Delete files interactively"
# )
```

#### Critical Command

```python
report = assess_command_safety("rm -rf /")

# SafetyReport(
#     safe=False,
#     danger_level="CRITICAL",
#     reasons=["Command includes potentially destructive operation: rm",
#              "DANGER: This command will delete your entire system", ...],
#     suggested_alternative="rm -i *.tmp  # Delete files interactively"
# )
```

## Platform-Specific Detection

Destructive programs are flagged on every platform (see What the check looks
at). Drive- and system-wide patterns depend on the OS and set the danger
level:

| Command | OS | Level |
|---|---|---|
| `rm -rf /`, `rm -rf /*`, `sudo rm -rf /` | Unix | CRITICAL |
| `rm -rf /<anything>` (e.g. `/home`, `/tmp/x`) | Unix | CRITICAL (the pattern matches any `rm -rf` of an absolute path) |
| `rm -r /home`, `rm -rf /etc`, `/usr/bin`, `/var` | Unix | HIGH |
| `rm file.txt`, `rm -rf *` | any | MEDIUM |
| `sudo <command>` | Unix | MEDIUM (privilege escalation; not flagged on Windows) |
| `del /s /q C:\`, `rd /s /q C:\Windows`, `format C:` | Windows | CRITICAL |
| `del /s C:\Windows`, `del /s "C:\Program Files"` | Windows | HIGH |
| `del /s /q *.*` | Windows | MEDIUM |
| `git reset --hard`, `git clean -f`, `curl ... \| sh`, ... | any | MEDIUM |

Not flagged: permission changes such as `chmod 777 /` or `chown`, and writes
through redirection (`> file`). Those still ask in default mode like any
shell command, but in bypass mode they run.

## Configuration

### Sandbox Mode

```yaml
# config/config.yaml
sandbox_enabled: true  # flag every destructive command, not just dangerous patterns
```

### Safety in the Agent

Every `run_shell_command` call the agent makes is checked with
`assess_command_safety` before it runs. A command flagged as unsafe always
needs an explicit "yes" from the user, in every permission mode including
`bypass`, and is denied in headless runs. See [Agent](agent.md#permissions).

## Suggested Alternatives

Safety reports often include safer alternatives:

| Dangerous Command | Suggested Alternative |
|-------------------|----------------------|
| `rm -rf /` | Delete files interactively: `rm -i` |
| `del /s /q C:\` | Delete specific files only: `del *.tmp` |

## Best Practices

1. **Keep Safety  Enabled**: Don't disable safety checks in production
2. **Use Sandbox for Testing**: Test commands in sandbox mode first
3. **Review Warnings**: Always read safety warnings before proceeding
4. **Check Alternatives**: Consider suggested safer alternatives
5. **Be Cautious with Wildcards**: Especially in deletion commands

## Advanced Usage

### Custom Safety Rules

Extend safety checking for domain-specific rules:

```python
from joshu.core.safety import assess_command_safety, SafetyReport

def assess_with_custom_rules(command: str) -> SafetyReport:
    # Standard safety check
    report = assess_command_safety(command)

    # Add custom rules
    if "production" in command and "delete" in command:
        report.safe = False
        report.danger_level = "CRITICAL"
        report.reasons.append("Production deletion blocked")

    return report
```

### Allowlists

To let commands run without asking, use permission rules rather than code:
`permissions: {allow: ["run_shell_command(npm test*)"]}` in the config, or
`--allowed-tools` on `joshu run`. A chained command is allowed only when every
part matches a rule, and a flagged command still asks. See
[Agent](agent.md#permissions).

## Limitations

### What the check detects

- Destructive programs, in every part of a command and in commands given to
  another shell (`bash -c`, `cmd /c`, `powershell -Command`)
- Git commands that lose work, `find -delete`, inline code that deletes files
- Downloaded code run by a shell
- Root, home, system-folder and whole-drive deletions (danger level)
- `sudo`

### What it doesn't detect

- What a script file does (`python cleanup.py`, `./deploy.sh`): only the
  command line is checked. Use the OS sandbox (`shell_sandbox`) to limit
  what commands can reach.
- Changes through an API or a tool's own subcommands (`kubectl delete`,
  `terraform destroy`, `aws s3 rm`): add deny rules for those.
- Permission changes (`chmod`, `chown`) and overwriting through redirection.
- Resource exhaustion other than the classic fork bomb.

The parts of a command are split before quotes are read, so a separator inside
quotes (`echo "a; rm b"`) makes the check stricter, not looser.

## Troubleshooting

### A command is flagged that you want to run

Approve it at the prompt; flagged commands can't be "always allowed", so you
are asked each time. In a headless run (`joshu run -p`) a flagged command is
refused; run it yourself, or have the agent use `delete_file` to remove a file
in the project (asked like an edit, undoable with `/rewind`).

## Related Documentation

- [Configuration](configuration.md) - Safety configuration options
- [Testing Guide](testing-guide.md) - Testing safety features
