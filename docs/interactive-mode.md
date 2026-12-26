# Interactive Mode

Complete guide to Joshu's interactive mode.

## Starting Interactive Mode

```bash
joshu                     # same as joshu interactive
joshu interactive --model fast --verbose
joshu --continue          # pick up the last conversation here
```

## Interface Overview

```
╭──────────────────────────────────────────────────────────────────────────╮
│     ✦     ✦ Welcome to Joshu  v0.3.0                                     │
│   ╭─┴─╮   /help for commands · ? for shortcuts · shift+tab to switch mode│
│   │•‿•│                                                                  │
│   ╰───╯   cwd    /home/me/project                                        │
│           model  nvidia/nemotron-3.5-lightning-30b-a3b  nvidia           │
╰──────────────────────────────────────────────────────────────────────────╯

──────────────────────────────────────────────────────────────
> fix the failing test in calc.py
──────────────────────────────────────────────────────────────
  ⏵⏵ accept edits on (shift+tab to cycle)        nvidia/nemotron…

● Read(calc.py)
  ⎿  Read 6 lines

● Update(calc.py)
  ⎿  Updated calc.py with 1 addition and 1 removal
     2 -     return a - b
     2 +     return a + b

● Bash(python -m pytest -q)
  ⎿  2 passed in 0.03s

● Fixed: add() subtracted instead of adding.
```

- **Input**: type after `>`; the line below shows the mode and the model.
  `?` lists shortcuts.
- **While the agent works**: a line saying what it's doing, e.g.
  `✦ Running pytest -q… (12s · esc to interrupt)`.
- **Tool calls**: `● Tool(argument)` with the result under `⎿`: line counts
  for reads, a colored diff for edits, the first lines of command output,
  and a checklist for the agent's todos.
- **Replies**: rendered as Markdown.
- **Approvals**: a panel with the diff or command, then a menu (arrow keys,
  a number, or Esc): *Yes*, *Yes, and don't ask again* for that tool (or
  command, e.g. `git status`) this session, or *No, and tell Joshu what to
  do differently*, whose note is passed to the agent.

## Modes

The line under the input shows the mode. **Shift+Tab** cycles through
*default → accept edits → auto → plan* (and *bypass* when the session started
in it); `/permissions <mode>` sets the permission mode and saves it.

| Mode | What runs without asking | Switch |
|---|---|---|
| default | Reads, searches, read-only commands (`ls`, `git status`, ...) | Shift+Tab, `/permissions default` |
| accept edits | Also file edits and memory saves (undo with `/rewind`) | Shift+Tab, `/permissions accept_edits` |
| auto | Edits; other actions that would ask are reviewed by a model against your request | Shift+Tab, `/permissions auto` |
| plan | Nothing that changes anything: the agent investigates and proposes a plan, then asks whether to carry it out | Shift+Tab, `/plan` |
| bypass | Everything except commands flagged unsafe, protected files and edits inside `.git` | `--permission-mode bypass` |

Two more conversation modes:

- **Agent** (`/agent`, the default): the agent reads, edits and runs commands
  to finish the task, within the permission mode above.
- **Ask** (`/ask`): answers directly from the model, without tools.

See [Safety](safety.md) for what always asks, whatever the mode.

## Slash Commands

Type `/` to open the command menu (with descriptions); `/help` shows the same
list. Custom commands (`.joshu/commands/`) and skills appear there too.

**Conversation**

| Command | What it does |
|---|---|
| `/clear` | Start a new conversation; the old one stays saved (also `/reset`, `/new`) |
| `/compact [focus]` | Summarize the conversation to free context, optionally saying what to keep |
| `/rewind [n]` | Go back to an earlier request (a menu; or drop the last n) and restore the files the agent changed since. Also Esc Esc on an empty prompt |
| `/undo` | Revert the file edits of the last request |
| `/resume [id \| words]` | List saved conversations here, continue one, or find the ones mentioning words |
| `/export [file]` | Save the conversation as Markdown |
| `/session [list\|switch <id>\|delete <id>]` | Manage saved sessions |

**Context**

| Command | What it does |
|---|---|
| `/context` | How much of the context window is used: system prompt, tools, conversation |
| `/cost` | Tokens and cost so far |
| `/todos` | The agent's current todo list |
| `/memory` | The agent's saved memories (`/memory add <text> [--user]` saves one, `/memory forget <name> [user]` deletes one) |
| `/init [notes]` | Have the agent write or update AGENTS.md |

**Model & mode**

| Command | What it does |
|---|---|
| `/model [id]` | Show or switch the model for this conversation |
| `/models [search]` | List the provider's models |
| `/agent`, `/plan`, `/ask` | Switch mode (Shift+Tab cycles default / accept edits / auto / plan; see Modes) |
| `/permissions [mode]` | Show or set the permission mode and rules |

**Project**

| Command | What it does |
|---|---|
| `/review [focus]` | Have the agent review the current changes for bugs |
| `/security-review [focus]` | Review the current changes for security issues (injection, auth, secrets, ...) |
| `/pr-comments [number]` | Bring a pull request's review comments into the chat (uses `gh`) |
| `/add-dir <path>` | Let the agent read and edit files in another directory this session |
| `/bashes [list \| kill <id>]` | Commands the agent started in the background and their live output; stop one |
| `/hooks [add <event> <command> \| remove <event> <n>]` | Show, add or remove hooks |
| `/skills`, `/agents`, `/commands` | List skills, sub-agents, custom commands (`/agents new <name> <what it does>` creates a sub-agent) |
| `/subagent <name> <task>` | Run a sub-agent yourself: `research` (read-only), `editor` (edits in its own worktree) or one of yours |
| `/copy` | Copy the last reply to the clipboard (OS clipboard tool, or the terminal's OSC 52) |
| `/rename <title>` | Give the conversation a title, shown in `/resume` |
| `/fork` | Continue in a copy of the conversation; the original stays saved (`/resume <id>` goes back) |
| `/login [provider]` / `/logout [provider]` | Save or remove a provider's API key (asked without echo, stored in `~/.joshu/.env`, used at once) |
| `/install-github-action` | Write `.github/workflows/joshu.yml` for the `@joshu` GitHub Action |
| `/feedback [text]` (`/bug`) | Open a pre-filled GitHub issue (version, Python, OS, model) |
| `/btw <question>` | A side question, answered from the conversation without tools and not added to it; also while a task runs (type it and press Enter) |
| `/loop [interval] <prompt>` | Run the prompt now, then again an interval after each run ends (`30s` to `24h`, default `10m`; e.g. `/loop 5m check the CI and fix what broke`). The waiting prompt is interrupted when a run is due, keeping what you typed; the bar shows when the next run is. `/loop` shows it, `/loop stop` ends it. One loop at a time, this session only |
| `/plugin [install <src> \| marketplace add <src> \| ...]` | Plugins and marketplaces, Joshu or Claude Code format (see [Plugins](plugins.md)); what you install works in the session at once, its MCP servers included |
| `/background <request>` (`/bg`) | Run a request as a background job in its own worktree, after the terminal closes too (see `joshu jobs`) |
| `/jobs [show\|log\|apply\|stop\|approve\|deny <id>]` | Background jobs: list them, see one's answer and log, apply its work, stop it, or answer what it waits for |
| `/team [<name> <message>]` | The agent team: its members and shared tasks, or send a teammate a message |
| `/mcp` | MCP servers, whether they're connected and how many tools each has |
| `/ide [status\|context\|enable\|disable\|install]` | IDE integration: check status, inspect editor context, enable/disable the local IDE server, or install the VS Code companion extension (see [IDE Integration](ide-integration.md)) |
| `/search <query>` | Search the web |

**Settings**

| Command | What it does |
|---|---|
| `/status` | Version, directory, session, provider, model, mode, theme, loaded config |
| `/doctor` | Check the setup: provider, API key, a live model check, git / rg / node |
| `/config [key [value]]` | Show or set a setting |
| `/theme [name]` | Choose the color theme (dark, light, colorblind, plain) |
| `/vim` | Toggle vim keys in the input |
| `/effort [level]` | Reasoning effort: `low`, `medium`, `high`, `xhigh`, `max`, or `auto` (the provider's default); saved |
| `/output-style [name]` | How replies are written: `default`, `concise`, `explanatory`, `learning`, or your own |
| `/statusline [command\|off]` | Show a command's output under the input |
| `/sandbox [mode]` | Show or set the shell sandbox (`off`, `auto`, `bubblewrap`, `seatbelt`, `docker`) |
| `/terminal-setup` | How to make Shift+Enter insert a new line in your terminal |

**Other**: `/help`, `/history [clear]`, `/release-notes`, `/exit` (or `/quit`).

### Output styles

Custom styles are Markdown files in `.joshu/output-styles/` or
`~/.joshu/output-styles/`; the file name is the style name, an optional first
line `description: ...` describes it, and the rest is added to the system
prompt.

### Status line

`/statusline <command>` runs the command (at most every 5 seconds, 1 second
timeout) with the session as JSON on stdin (`model`, `cwd`, `mode`,
`session_id`, `theme`) and shows its first output line at the right of the
line under the input, e.g.:

```
/statusline git branch --show-current
```

### Questions with choices

When a decision is yours (an unclear requirement, several reasonable designs),
the agent asks instead of guessing: up to four questions, each with two to six
choices. Pick one with the arrows and Enter (or its number); a question that
allows several answers shows checkboxes (Space or numbers toggle, Enter
confirms). "Other" lets you type your own answer, and Esc skips the question
so the agent chooses and says which. Questions are only asked in interactive
sessions; `joshu run` and `--quiet` never stop to ask.

### Typing while a task runs

What you type while Joshu works shows under the working line:

- `/btw <question>` and Enter asks a side question right away: answered from
  the conversation so far, without tools, and not added to it, while the task
  keeps running.
- Anything else and Enter is **queued**: it is sent by itself as soon as the
  task ends (the working line and the bar count what's queued). Text without
  Enter is kept as the start of your next prompt.
- While a shell command runs, its last four lines of output show under the
  working line as it prints them (colors removed); the model still gets the
  whole output when the command ends.
- **Ctrl+B** while a shell command runs moves it to the background: it keeps
  running, `/bashes` and ↓ show it, and Joshu reads its output with
  `bash_output`.

The bar under the input shows how full the context window is once it passes
50% (`context 72%`), and suggests `/compact` from 80%.

### Background commands

The agent can start long-running commands (dev servers, watchers, long test
runs) with `background: true`, read their output while they run
(`bash_output`) and stop them (`kill_bash`). While one runs, the bar under
the prompt says so (`1 shell · ↓ to view`) and so does the working line during
a request. Down on an empty prompt (or `/bashes`) opens the viewer: arrows
pick a command, Enter shows its output as it is written, `k` stops it, Esc
goes back and closes. `/bashes list` prints the list instead.

`/rewind` removes the requests and everything the agent did for them from the
conversation, restores files the agent edited meanwhile, and puts the first
removed request back in the prompt so you can edit and resend it. Requests
already summarized by compaction can't be rewound.

In a git repository, Joshu also records the project's files before each
request in a hidden repository under `~/.joshu/checkpoints/` (never in the
project or its `.git`; `.gitignore` rules apply). `/rewind` restores that
snapshot, so changes made by shell commands are undone too, and it works
after `--resume`. Anything changed since, by you as well, goes back to the
snapshot: the state just before the rewind is kept as a snapshot whose id
`/rewind` prints. Turn it off with `shadow_checkpoints: false`. Without a
snapshot (outside a git repository, or off), only the agent's own file edits
are restored and shell changes stay. `/undo` restores only the agent's file
edits.

## Special Commands

### Execute Bash Commands

```
!ls -la                # Execute command
!!                     # Repeat last command
!3                     # Execute 3rd command from history
```

### Attaching files

`@path` anywhere in a request (also at the start) attaches the file to it, so
the agent sees it without a tool call:

```
@src/app.py what does this do?      # the whole file
explain @src/app.py:10-40           # lines 10 to 40
what is in @src/utils               # a listing of the directory
compare @"docs/old notes.md" and @README.md
@screenshot.png why is this red?    # images are sent as images
```

Files are attached up to 40,000 characters each (100,000 per request); larger
ones are cut with a note, and the agent can read the rest with `read_file`.
Protected files (`.env`, keys, credentials) are never attached, and secrets in
attached text are masked. `@server:uri` attaches an MCP resource.

## Keyboard Shortcuts

See [Keyboard shortcuts](keybindings.md) for the full list. The most used:

| Shortcut | Action |
|----------|--------|
| `Esc` | Interrupt the agent (while it works); clear the input (at the prompt) |
| `Shift+Tab` | Cycle modes: default → accept edits → auto → plan |
| `Alt+Enter`, `\` + `Enter` | New line (Shift+Enter after `/terminal-setup`) |
| `Ctrl+G` | Write the prompt in your editor |
| `Ctrl+R` | Search input history |
| `Ctrl+O` | Show the last request's tool output in full |
| `Alt+V` | Attach the image in the clipboard (also `/paste`; needs `pip install pillow`) |
| `?` | Show shortcuts |

### While the agent works

`Esc` (or `Ctrl+C`) stops the current request. The conversation stays usable:
send a follow-up, or `/rewind` to drop the interrupted request.

The reply appears as it is written, and the line under it shows the elapsed
time and output tokens so far (or the task in progress from the todo list).
Models that stream their reasoning show it as dim text while they think; it
then folds to one line ("Thought for 3s"). Tool output is cut to a few lines; `Ctrl+O` shows it in full from then on.
Anything you type while the agent works is kept
and appears in the prompt when it finishes, ready to edit and send.

## Vim Mode

Toggle with `/vim`, or set in `~/.joshu/config.yaml`:

```yaml
vim_mode: true
```

The input then uses vi editing: `Esc` for NORMAL mode (the prompt shows `N`),
the usual motions and edits, and `i` / `a` to insert again.

## Auto-Completion

Typing `/` opens a menu of commands with descriptions; `@` completes file
paths in the project (skipping `.git`, `node_modules` and build folders):

```
> /re
  /reset              same as /clear
  /resume [id]        List saved conversations, or continue one
  /review [focus]     Review the current changes for bugs
  /rewind [n]         Go back to an earlier request and restore its files

> explain @cal
  src/calc.py
```

## Themes

`/theme` opens a picker with a preview; the choice is saved as `theme` in your
user config.

| Theme | |
|---|---|
| `dark` | Default |
| `light` | For light terminal backgrounds |
| `colorblind` | Blue / orange instead of green / red for diffs and status |
| `plain` | No colors |

## Multiline Input

`Alt+Enter`, or `\` then `Enter`, inserts a new line; `Enter` sends.
`/terminal-setup` explains how to make `Shift+Enter` insert a new line in your
terminal. Pasted text keeps its lines. For a long prompt, `Ctrl+G` opens your
editor.

## History

### View History

```
> /history

Command History:
1: create a Python script
2: /memory search Docker
3: /session new
```

### Search History

`Ctrl+R` then type search term

### Clear History

```
> /history clear
Input history cleared.
```

## Configuration in Session

```
> /config
[Shows all configuration]

> /config model
model: nvidia/nemotron-3.5-lightning-30b-a3b

> /config model llama-3-70b
Set model = llama-3-70b
```

## Session Persistence

### Automatic Save

- Sessions saved automatically
- History persists across sessions
- Semantic memories preserved

### Manual Session Management

```
> /session new
New session: 7f3a2b1c9d0e

> /session list
[Saved sessions in this directory, newest first]

> /session switch 7f3a2b
Resumed session 7f3a2b1c9d0e (12 messages): set up development environment
```

## Examples

### Development Workflow

```
> /agent
> create a REST API with Flask validation and error handling
[Generates and executes plan]

> /ask
> explain the error handling approach
[Gets explanation]

> /memory search Flask error handling
[Recalls past discussions]
```

### Multi-Session Work

```
# Session 1: Setup
> /session new
> set up development environment

# Session 2: Development
> /session new
> work on feature X

# Return to Session 1
> /session list
> /session switch [first-id]
```

## Next Steps

- **[Keyboard shortcuts](keybindings.md)**: every key
- **[CLI reference](cli-reference.md)**: `joshu run`, sessions and the other commands
- **[Agent](agent.md)**: tools, permissions, memory and sub-agents
