# CLI Reference

## Overview

Joshu provides several built-in commands for discovering features, viewing examples, and getting help with shell commands.

## Discovery Commands

### examples

Show practical usage examples:

```bash
joshu examples
```

It prints sample requests by kind (everyday tasks, files, code, interactive
mode, safety, configuration).

---

### commands

List available command categories or commands in a category:

```bash
# Show all categories
joshu commands

# Show commands in specific category
joshu commands file
joshu commands system
joshu commands network
```

**Categories**: `file`, `system`, `network`, `process`, `security`, `git`,
`docker`.

---

### explain

Explain a shell command or topic. Runs the agent in read-only (plan) mode, so
it may read files to answer but never runs or changes anything:

```bash
joshu explain "tar -czf backup.tar.gz src/"
joshu explain "what does git rebase --onto do"
```

---

### help

Show general Joshu help:

```bash
joshu --help
joshu run --help
```

## Main Commands

### run

Give the agent a task. It reads, searches, edits and runs commands until the
task is done, asking before edits and shell commands:

```bash
joshu run "add type hints to src/utils.py and run the tests"
joshu "list the largest files in this repo"     # same as `joshu run`
joshu -p "list the TODOs"                       # same as `joshu run -p`
joshu -c                                        # continue the last conversation here
```

Options given without a subcommand go to `interactive` when it takes them all
and there is no prompt (`joshu -c`, `joshu --resume <id>`), otherwise to `run`.

**Options**:
- `--provider <name>` - Model provider for this run (see `joshu providers`)
- `-m, --model <id>` - Model id
- `--permission-mode <mode>` - `default`, `accept_edits`, `auto` (a model reviews actions that would ask), `plan` (read-only) or `bypass`
- `-y, --yes` - Bypass mode: run tools without asking (unsafe commands still ask)
- `-p, --print` - Headless: print only the final answer
- `--output-format json` - Print one JSON object (implies `--print`)
- `--output-format stream-json` - One JSON event per line as things happen (see [SDK and streaming](sdk.md))
- `--input-format stream-json` - Read requests from stdin, one JSON line each, into one conversation
- `-s, --sandbox` - Stricter shell safety check
- `--continue`, `-c` - Continue the most recent session in this directory
- `--resume <id>` - Continue a saved session
- `--image <path>` - Attach an image (repeatable); `@path.png` in the prompt works too
- `--max-budget-usd <usd>` - Stop when the session has cost this much
- `--max-request-tokens <n>` - Stop a request after it has used this many tokens
- `--output-schema <file or JSON>` (also `--json-schema`) - The final answer must be JSON matching this JSON Schema. The JSON is printed; with `--output-format json` it is in `structured_output`. One retry when it doesn't match, then exit code 1 with the errors on stderr. Implies `--print`; not with `stream-json`.
- `--background`, `-b` - Run it as a background job in its own worktree and return at once (`joshu jobs`)
- `--system-prompt <text>` - Replace the system prompt for this run
- `--append-system-prompt <text>` - Add instructions at the end of the system prompt
- `--allowed-tools <rules>` - Tools that run without asking, as permission rules (repeatable or comma-separated; Claude Code names such as `Bash(git log:*)` and `Edit` work)
- `--disallowed-tools <rules>` - Tools that are refused; a bare name isn't offered at all
- `--add-dir <path>` - Let the file tools work in this directory too (repeatable)
- `--max-turns <n>` - Stop the request after this many model turns
- `--mcp-config <file>` - MCP servers from a JSON file (`{"mcpServers": {...}}`, as in `.mcp.json`); repeatable
- `--settings <json | file>` - Settings for this run only
- `--session-id <id>` - Id for the new conversation
- `--fork-session` - With `--resume` / `--continue`: continue in a copy
- `-i, --interactive` - Start interactive mode instead
- `-v, --verbose` - Debug logging

See [Agent](agent.md) for permissions and tools.

---

### interactive

Start interactive mode:

```bash
joshu interactive
joshu interactive --provider ollama --model qwen3-coder
```

Starts a persistent session with conversation history, slash commands
(`/agent`, `/plan`, `/ask`, `/permissions`, `/undo`, `/resume`, `/commands`, `/agents`, `/reset`, ...) and tab completion.
See [Interactive Mode](interactive-mode.md).

---

### providers

List model providers, their API key variable and whether it is set; add or
remove your own:

```bash
joshu providers
joshu providers add <name> --base-url <url> [--api-key-env VAR] [--model <id>]
joshu providers remove <name>
```

---

### models

List the models a provider serves (live), and manage named models:

```bash
joshu models [-p <provider>] [-s <search>] [--tools] [--free] [--all]
joshu models add <name> <model-id> [-p <provider>] [--context-window N] [--check]
joshu models check <model-id|name> [-p <provider>]   # one test request with a tool
joshu models remove <name>
```

---

### use

Make a model (or named model) the default, saved in the user config:

```bash
joshu use <model-id> [-p <provider>] [--check]
joshu use <named-model> [--check]
```

See [Models & Providers](models-and-providers.md).

---

### config

```bash
joshu config --list
joshu config --set provider=openai
joshu config --set model=<model-id>
```

See [Configuration](configuration.md).

---

### status

Show Joshu version, provider, model, permission mode, theme, instruction files, memory, skills, and loaded configuration layers:

```bash
joshu status
```

---

### doctor

Check Python, provider configuration, API key, live model connectivity (including a tool-calling check), external tools (`git`, `rg`, `node`), language servers, and project/managed settings:

```bash
joshu doctor
joshu doctor --offline     # skip the live model connectivity check
```

---

### ide

Manage IDE / VS Code companion integration:

```bash
joshu ide status                                       # show IDE server connection status
joshu ide context                                      # display current IDE editor context
joshu ide enable [--workspace <path>]                  # enable integration and start the local IDE server
joshu ide disable                                      # disable integration and stop the local IDE server
joshu ide install                                      # install the Joshu VS Code companion extension
joshu ide start [--workspace <path>] [--host 127.0.0.1] [--port 0]
joshu ide serve [--workspace <path>] [--host 127.0.0.1] [--port 0]  # run IDE server in the foreground
```

See [IDE Integration](ide-integration.md).

---

### search

Search the web:

```bash
joshu search "Python async best practices"
```

See [Web Search](web-search.md).

---

### trace

The timeline of a saved session: every model call (seconds, tokens in and
out, tool calls, whether it thought first) and tool run (seconds, failed),
then totals (time per call with and without thinking, slowest tools).

```bash
joshu trace              # the latest session in this directory
joshu trace 3f9a1c       # a session by id or prefix
joshu trace --json       # one JSON object per line
```

---

### sessions

List saved agent sessions (resume with `--resume <id>` or `--continue`):

```bash
joshu sessions
joshu sessions --all
joshu sessions --search "oauth callback" --all   # title or messages contain every word
```

---

### history

Show your previous requests:

```bash
joshu history
joshu history --limit 10
```

---

### serve

Run the A2A server so other agents and tools can give Joshu tasks over HTTP
(needs `pip install -e .[a2a]`):

```bash
joshu serve --port 8080
```

See [A2A Server](a2a-server.md).

---

### mcp

Manage MCP servers: `joshu mcp list|add|remove|status|connect|disconnect|discover`.
See [MCP Servers](mcp-servers.md).

---

### skills

Install skills from where they're published, list or remove them:

```bash
joshu skills add <owner/repo> [--skill <name>] [-g]   # also accepts `npx skills add ...`
joshu skills list
joshu skills remove <name>
```

---

### jobs

Background jobs started with `joshu run --background` or `/background`:

```bash
joshu jobs                 # list them
joshu jobs show <id>       # the answer and log
joshu jobs log <id>        # the log only
joshu jobs apply <id>      # put the job's work into the working tree
joshu jobs stop <id>
joshu jobs approve <id>    # or deny: answer a call that waits for approval
```

---

### trust

A project's `.joshu/config.yaml` can run commands (hooks, MCP servers), so it
applies only once the project is trusted:

```bash
joshu trust [path]         # trust this project (or path)
joshu trust --list
joshu trust --remove [path]
```

---

### plugin

Install bundles of skills, commands, output styles, hooks and MCP servers:
`joshu plugin install <git-url | dir> [--yes] [--force]`, `list`, `update <name>`,
`enable <name>`, `disable <name>`, `remove <name>`. See [Plugins](plugins.md).

## Usage Patterns

### update

Upgrade Joshu to its latest release, the way it was installed (`pipx upgrade`,
`uv tool upgrade`, or `pip install --upgrade` with the Python running Joshu);
a source checkout is told to `git pull`. It asks before running the upgrade.

```bash
joshu update --check   # only say whether a newer version exists
joshu update           # upgrade (asks first)
joshu update --yes
```

Interactive mode also says when a newer release exists: once a day it asks
GitHub for the latest release of Joshu's repository, in the background, and
shows the result the next time it starts. `update_check: false` turns that off.

---

### Scripts and CI

```bash
joshu run -p --permission-mode plan "summarize the changes in the last commit"
joshu run --output-format json "list TODO comments in src/" | jq -r .result
```

### Explore Available Commands

```bash
joshu examples
joshu commands file
```

## Tips

1. **Start in plan mode** for unfamiliar repos: `/plan` or `--permission-mode plan`
2. **Use "always"** at an approval prompt to stop being asked for a tool this session
3. **Explain before executing**: `joshu explain "<command>"`
4. **Pick a provider** with `joshu providers`; any OpenAI-compatible endpoint works

## Related Documentation

- [Quick Start](quick-start.md) - Getting started guide
- [Agent](agent.md) - Permissions, tools and headless mode
- [Interactive Mode](interactive-mode.md) - Interactive session features
- [Configuration](configuration.md) - Configure Joshu behavior
