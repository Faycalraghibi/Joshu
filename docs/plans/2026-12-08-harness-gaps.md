# Harness gaps: plan (2026-12-08)

An audit compared Joshu with Claude Code, OpenCode, Codex CLI, Gemini CLI,
Aider and Cline. This plan covers the high and medium gaps it found. Low
items are listed at the end and are not planned.

Each item is one branch from `main` (`feat/<name>` or `fix/<name>`), a failing
test first, docs and a CHANGELOG bullet (`### Added` or `### Fixed` under
`## [Unreleased]`), merged with `--no-ff`.

## Status (2026-12-08)

All high items and all medium items except M5 and M13 are done and on `main`.

| Item | Commit | Item | Commit |
|---|---|---|---|
| H1 | `4595ea8` | M6 | `5be3a6c` |
| H2 | `7764848` | M7 | `68074a1` |
| H3 | `719de47` | M8 | `55dc070` |
| H4 | `b4c3d93` | M9 | `fadd7b4` |
| H5 | `c9ec602` | M10 | `2d82d5c` |
| H6 | `9c9975b` | M11 | `b07921d` |
| H7 | `2159d25` | M12 | `31a74e0` |
| H8 | `e4c76ff` | M14 | `ba20b3e` |
| H9 | `0c612a2` | M15 | `07687a8` |
| H10 | `540d227` | M16 | `a12d36a` |
| H11 | `dbbbed9` | M17 | `23f9e63` |
| H12 | `f13209a` | M18 | `c0fb743` |
| H13 | `3386bda` | M19, M20 | `b247c53` |
| M1 | `5823787` | M21 | `58b5590` |
| M2 | `0f2899c` | M22 | `bbcef07` |
| M3 | `65b0bde` | M23 | `cc0712e` |
| M4 | `241d6e2` | M24 | `57727c8` |
| | | M25 | `7a8f7aa` |

Not done, waiting on the owner:

- **M5** (Windows sandbox): designed in `2026-12-09-windows-sandbox.md`,
  waiting on the owner's decision.
- **M13** (ChatGPT / Copilot subscription login): terms checked in the same
  file; recommendation is not to build it now.

Known gaps in what was done:

- M15: the PTY path for interactive commands on Linux and macOS has no test
  run yet (its test is skipped on Windows).
- M25: background remote agents are now tested (`69d2f03`).
- M10: built-in prices now cover Claude, OpenAI and Gemini (`02453e9`);
  DeepSeek, Mistral and Gemini models with a dated price change are left to
  `model_pricing`.
- The two tests that failed only in full runs shared one cause: two threads
  building embedding models at once. Fixed in `493dff8`.
- M23 reads releases from GitHub, not PyPI: the check only trusts the
  project's own repository, and finds nothing until a release is published
  there.

## High (in implementation order)

### H1. `ask` permission rules and saved approvals (`feat/ask-rules`)
- `permissions` gets an `ask` list next to `allow` and `deny`. Order: deny,
  then ask, then allow. An `ask` match asks even in `accept_edits`, `auto` and
  for read-only commands; bypass still skips it.
- "Always allow" in the approval prompt can be saved: session (today),
  project (`.joshu/settings.local.json` style file under the project) or user.
  Saved as an `allow` rule built from `command_key`.
- Files: `core/permissions.py`, `core/config.py`, approval prompt in `ui/`.
- Tests: ask rule beats allow; ask in accept_edits; saved rule reloads in a
  new `PermissionManager`.

### H2. Instruction files (`feat/instruction-imports`)
- `@path` lines in AGENTS.md / JOSHU.md import a file (relative to the file,
  `~` expanded), up to 4 levels, cycles skipped, only files inside the project
  or home.
- Also read `CLAUDE.md` and `GEMINI.md` when no AGENTS.md/JOSHU.md exists in
  that directory; setting `instruction_files` (list of names) to override.
- A2A `/init` writes AGENTS.md, not GEMINI.md.
- Files: `core/instructions.py`, `commands/handlers.py`, `core/config.py`.

### H3. Context window per model (`fix/model-context-window`)
- Known model families get their real window (Claude 200K / 1M variants,
  GPT-4.1/5, Gemini 1M ...) from `model_catalog.py`; the 128K default only
  for unknown models. Anthropic client stops starting at `None`.
- Compaction threshold and `/context` use it.

### H4. `--output-schema` for headless runs (`feat/output-schema`)
- `joshu -p --output-schema schema.json`: the final answer must be JSON that
  validates (jsonschema if installed, else a minimal type/required check).
  One repair turn on failure, then exit code 1 with the errors.
- `structured_output` field in `--output-format json`.

### H5. MCP transport: headers, protocol, session (`feat/mcp-http-headers`)
- `headers` in server config (values expand `${VAR}`), plus
  `headers_helper` command whose JSON output is merged.
- Protocol version `2025-06-18` with fallback to the server's answer; send
  `Mcp-Session-Id` once the server returns one; `MCP-Protocol-Version` header.
- `type: sse`: real legacy SSE transport (GET stream + POST endpoint event).

### H6. Images and PDFs in `read_file` (`feat/read-media`)
- Images (png/jpg/gif/webp) are returned as an image part the model sees
  (same path as `@image` attachments) when the model supports vision.
- PDFs: text extracted with `pypdf` if installed (pages param, max 20 pages per
  call), otherwise a clear message.

### H7. Effort levels (`feat/effort-levels`)
- `effort: auto|low|medium|high|xhigh|max` setting, `/effort` command,
  `--effort` flag. Mapped per provider: Anthropic thinking budget
  (low 4K ... max 64K, under max_tokens), OpenAI `reasoning_effort`,
  OpenRouter `reasoning.effort`. "think hard"/"ultrathink" still raise it.

### H8. Persistent undo with a hidden git repo (`feat/shadow-checkpoints`)
- Per project a bare repo under `~/.joshu/checkpoints/<hash>`; a snapshot
  (`git add -A` with the project's ignore rules, `commit-tree`) before each
  request. `/rewind` restores files including shell changes, survives resume.
- Memory checkpoints stay as the fast path; shadow repo is the fallback.

### H9. OpenTelemetry export (`feat/otel`)
- Optional extra `[otel]`. When `OTEL_EXPORTER_OTLP_ENDPOINT` or setting
  `telemetry.otlp_endpoint` is set: spans per request / model call / tool,
  metrics for tokens and cost, log events for permission decisions.
- No-op and no import cost when unset.

### H10. `apply_patch` tool (`feat/apply-patch`)
- Codex patch format (`*** Begin Patch`, Add/Update/Delete/Move File, `@@`
  context hunks). All or nothing, same permission and checks as edits.
- Offered instead of `replace` for GPT-family models (setting
  `edit_format: auto|replace|patch`).

### H11. MCP OAuth (`feat/mcp-oauth`)
- OAuth 2.1 with PKCE for HTTP servers that answer 401 with
  `WWW-Authenticate`: discovery, dynamic client registration, browser login
  with local callback, token refresh. Tokens stored with the credentials store.
- `joshu mcp login <server>` / `logout`, `/mcp` shows auth status.

### H12. IDE diff review (`feat/ide-diff-review`)
- When an IDE is connected, edits call `propose_diff` and wait for
  accept/reject in the editor; selection and open file go into context.
- Confirm current state first (IDE CLI was wired on 2026-12-05).

### H13. Sandbox network allowlist (`feat/sandbox-network-allowlist`)
- `sandbox.network: allow|deny|[domains]`. A local HTTP(S) CONNECT proxy
  that only lets listed hosts through; the sandbox gets `HTTP(S)_PROXY` and no
  other network (bwrap `--unshare-net` + socket, seatbelt allow localhost
  port only, docker network none + proxy).

## Medium

### Safety
- M1. Protect `.git/hooks`, `.git/config`, `.joshu/`, shell rc files as
  read-only inside the sandbox (bwrap `--ro-bind`, seatbelt deny write).
- M2. `sandbox.fail_if_unavailable`: refuse to run commands instead of falling
  back to no sandbox.
- M3. Wildcards in rule tool names (`mcp__server__*`).
- M4. Managed settings: MCP server allowlist, `disable_auto_mode`,
  `managed_rules_only`.
- M5. Windows sandbox (restricted token / AppContainer). Large; design first.

### Hooks and agents
- M6. `before_tool` answers `ask` and `updated_input`; `on_failure: block`.
- M7. Events `permission_request`, `after_tool_failure`; hook type `http`.
- M8. Sub-agent frontmatter: `permission_mode`, `hooks`, `mcp_servers`.
- M9. Read `.claude/agents`, `.claude/skills`, `.claude/commands` and
  `.claude/settings.json` hooks from the project.

### Context and cost
- M10. Built-in price table for common models; cached tokens at cache price.
- M11. Compaction from the provider's reported usage, estimate only as a
  fallback.
- M12. Bedrock and Vertex (Anthropic) providers; Azure OpenAI.
- M13. ChatGPT / Copilot subscription login. Check terms first.

### Tools
- M14. LSP: document/workspace symbols, implementations, rename; more servers
  (C/C++, Java, C#, Ruby, PHP) detected on PATH.
- M15. Interactive shell (PTY) for commands that need input.
- M16. Live output of foreground shell commands in the UI.
- M17. Grep: context lines, output modes (content/files/count), multiline,
  ripgrep when installed.
- M18. Web search providers (Brave, Tavily, Exa, SearXNG) by setting.

### Interface
- M19. Keybindings file (`~/.joshu/keybindings.json`) for both UIs.
- M20. Alt+V image paste in the default TUI.
- M21. Search across past sessions (`/resume <text>`, `joshu sessions --search`).
- M22. Desktop notification for Windows Terminal and other terminals (toast via
  PowerShell on Windows, `notify-send`, `osascript`), configurable.
- M23. Update check (PyPI, once a day, off by setting) and `joshu update`.

### A2A
- M24. JSON-RPC `message/send` / `message/stream` alongside current routes.
- M25. A2A client: remote agents as sub-agents (`kind: remote`,
  `agent_card_url`).

## Low (not planned)

Cloud/scheduled agents, desktop/web/mobile apps, voice, share links, export
formats, custom themes, ranked repo map, code index, plan-mode effort, task
dependencies.
