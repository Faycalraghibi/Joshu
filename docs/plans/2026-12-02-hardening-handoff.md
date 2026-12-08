# Hardening: status and remaining work (2026-12-02)

An audit of the whole codebase (core loop, tools and safety, UI, extensions,
tests) found security holes, broken entry points, wrong docs and correctness
bugs. Most are fixed; this page says what is done, what is left, and how the
work is done in this repository.

## Done (merged into `main`)

Each line is a branch merged with `--no-ff`; details are in the commit
messages and in `CHANGELOG.md` under `[Unreleased]` → `### Fixed`.

| Branch | What it fixed |
|---|---|
| `fix/search-arg-injection` | `search_file_content`: git grep arguments, untracked files, scoping, Windows paths |
| `fix/shell-safety` | Safety check reads the programs a command runs; allow rules, "always allow" keys, read-only commands and `.git` edits |
| `fix/secret-leaks` | Joshu's own keys kept out of commands, logs and edited files; more masking; project `.env` found from the cwd |
| `fix/prompt-injection` | Memory saves ask like edits; `web_fetch` refuses private addresses; URL rules match the host |
| `fix/auto-mode-ide-plugins` | Auto mode reviews the whole action; IDE reads need the token; `git clone --` |
| `fix/cli-basics` | `joshu -c` / `-p` without a subcommand; `/permissions` saves; ask mode follows `/model` |
| `fix/edit-correctness` | Line endings kept on write; replace preview shows tolerant edits |
| `fix/test-isolation` | Startup 10.8 s → 0.4 s with `[use]`; tool registry restored per test; `testpaths` |
| `docs/drift` | interactive-mode, keybindings, cli-reference, safety docs match the code |
| `fix/agent-loop` | Notes aren't requests; failed summary and context overflow survived; temperature; retry heuristics; reset; fallback double text; A2A approval timeout; UTF-8 config |
| `fix/concurrency` | A2A workspace per task; locks on checkpoints, fallback order, auto client, LSP; Ctrl+C and SDK stream close don't wait |
| `fix/sandbox` | Windows multi-line sandboxed commands; bwrap `--new-session`; seatbelt escaping; Docker non-root; `web_search` asks; A2A bypass gated |
| `fix/tools` | Process trees stopped; timeout cap; `read_file` binary/encoding/long lines; batched gitignore; memory file kept; `web_fetch` size cap |
| `fix/plugins-misc` (part 1) | Plugin paths confined; inline hooks read in memory; plugin root quoted |

Last full-suite results: every group's own tests pass, and the directories
each change touches were run after it (for example `tests/core` 847 passed,
core + a2a + mcp + sdk 1,052 passed). **A complete run of the whole suite on
the final `main` has not been done yet** (an earlier attempt was stopped by
the machine running low on memory): that is step 1 below.

## Status (updated 2026-12-08)

Steps 1 and 2 below are done:

- **1. Verify `main`**: done. The last full run (2026-12-08, three chunks run
  one after another) gave `tests/core` 1233 passed, tools + mcp + ide +
  interactive 691 passed, the rest 428 passed. The one failure,
  `test_attention_context.py::test_attention_mechanism_initialization`, passes
  when its file runs alone (a known flaky torch test, as is
  `test_async_semantic_memory`).
- **2. Plugins / misc group**: done in `fix/plugins-misc-2` (merge
  `78c9f54`): skill install skips links outside the skill, truncated tool
  output is saved to a real file, the A2A card lists the configured model, the
  IDE token file is created 0o600 and `config.port` is used, the benchmark
  check uses a raw string, and the shell viewer asks before stopping a
  process.

Since then the harness-gap plan (`2026-12-08-harness-gaps.md`) has been
implemented; see its status table.

## Left to do

Run the suite one chunk at a time (chunks in parallel run the machine out of
memory):

```bash
.joshuvenv/Scripts/python.exe -m pytest tests/core -q -p no:cacheprovider
.joshuvenv/Scripts/python.exe -m pytest tests/tools tests/mcp tests/ide tests/interactive -q -p no:cacheprovider
.joshuvenv/Scripts/python.exe -m pytest tests --ignore=tests/core --ignore=tests/tools --ignore=tests/mcp --ignore=tests/ide --ignore=tests/interactive -q -p no:cacheprovider
```

About 1.5, 2.5 and 3 minutes.

### 3. Left as they are on purpose (don't change without asking the owner)

- Hooks let the action run when the hook itself fails (timeout, error):
  Claude Code's hooks behave the same way.
- A block from an after-tool hook is ignored.
- File and shell output aren't labeled as untrusted (only web and MCP
  results are); the system prompt says tool results are data.
- `web_fetch`'s `instruction` is returned with the page, not applied by a
  second model.
- `_wait_for_team` polls every 0.2 s.
- Parallel tool calls report "tool start" when each result is shown (the UI
  pairs a start line with its result).
- One LSP manager for the session (a manager per worktree would start a
  language server per editing sub-agent).

### 4. Bigger work and decisions (not fixes; ask the owner before starting)

Done since this list was written:

- Release 0.4.0 (tag `v0.4.0`).
- Native Anthropic provider with prompt caching and thinking
  (`anthropic_client.py`).
- `agent.py` split into loop / pipeline / delegation / tools / conversation
  modules (now about 630 lines); slash command handlers grouped by topic.
- IDE: `joshu ide` and `/ide` wired, edits reviewed as VS Code diffs.

Still open:

- **Next release**: everything under `## [Unreleased]` in `CHANGELOG.md`
  (57 commits since `v0.4.0`). Bump the version in `pyproject.toml` and
  `src/joshu/__init__.py`, date the heading, push the tag (the release
  workflow publishes to PyPI). Needs the owner's go-ahead: it publishes.
- **VS Code extension**: `packages/vscode-joshu-companion` has never been
  compiled here (`npm install` + build not run).
- **Hard-benchmark pass rate** (7/16 at best with Nemotron Lightning):
  rerun `benchmarks/run.py --tier hard --repeat 3`, triage, and compare with
  `benchmarks/compare.py`.
- **Leftovers**: the `src/joshu/commands/` package (still used by the A2A
  `init` and `restore` commands) and the overlapping memory and history
  systems.
- Untracked files in the repository root (`poster-template.html`,
  `render_poster.py`, `input.png`, `card_check.png`, `joshu-poster.webp`,
  `skills-lock.json`, `.agents/`, `.claude/`), the `backup/*` branches and
  the other stale local branches: the owner decides.

## How work is done here

- **Environment**: Windows 10, Git Bash and PowerShell. Python is
  `.joshuvenv/Scripts/python.exe` (3.13). `core.autocrlf` is true.
- **One branch per group**, from `main`: `git checkout -b fix/<name>`.
- **Test first**: write the test, run it, see it fail for the right reason,
  then fix. Tests go next to related ones (`tests/core`, `tests/tools`,
  `tests/interactive`, ...). Use the helpers in `tests/core/test_agent_loop.py`
  (`FakeClient`, `call`, `text`, `make_agent`, `tool_messages`) for agent tests.
- **Lint**: `ruff format`, `ruff check --fix`, `mypy` on changed source files.
- **Commit**: Conventional Commits (`fix(area): ...`), a body that says what
  was wrong and what changed. **No AI attribution** of any kind (no
  Co-Authored-By, no "generated with"). The pre-commit hooks (ruff, isort,
  mypy) may rewrite files and fail the commit: `git add -u` and commit again,
  and **check the commit exists before switching branches**.
- **Merge**: `git checkout main && git merge --no-ff <branch> -m "Merge branch '<branch>'"`.
  Never push, tag or publish without the owner asking.
- **CHANGELOG**: one bullet per group at the top of the **first**
  `### Fixed` heading (under `## [Unreleased]`; later headings belong to
  released versions). Say what was wrong, then what happens now, in plain
  words. Update the docs in `docs/` when behavior changes.
- **Pitfalls seen in this work**:
  - Text with backslashes (`\n`, Windows paths) passed through shell
    heredocs or `sed` gets mangled; edit files with an editor tool or a
    Python script written to a file.
  - A setting must exist both in `DEFAULT_CONFIG` and in the `JoshuConfig`
    dataclass (`src/joshu/core/config.py`), or `config.set` refuses it and
    reading it always gives the default.
  - Harness notes to the model are made with `note_message()`
    (`joshu.core.llm_client`), never as plain `{"role": "user"}` messages.
  - Tests that start processes can leave children running; check for and
    stop them after a hung or failed run.
  - Running several pytest processes at once can exhaust memory.
