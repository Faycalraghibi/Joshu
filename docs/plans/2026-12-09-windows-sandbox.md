# Windows sandbox (M5) and subscription login (M13)

Status: design only. Nothing here is built. Both need the owner's decision.

## M5: a native Windows sandbox

### Where Joshu is now

On Windows the only sandbox is `docker` (commands run in a Linux image, so
Windows tools such as `py`, `dotnet` or PowerShell scripts don't work inside it).
Without Docker, commands run unsandboxed and need approval, or are refused when
`shell_sandbox.fail_if_unavailable` is set (`src/joshu/core/sandbox.py:463`).

### What the others do

- Claude Code: no native Windows sandbox (WSL2 only).
- Codex CLI: a native one, described in
  <https://openai.com/index/building-codex-windows-sandbox/> (May 2026). It is
  the only worked example, and this design follows it.

Codex rejected:

- AppContainer: strong isolation, but for a single app, not for shells, git,
  package managers and build tools.
- Windows Sandbox: a separate throwaway desktop, absent on Home editions, and the
  agent has to work on the real checkout.
- Low integrity labels: any low-integrity process on the machine could then write
  to the checkout.

### Proposal: two stages

**Stage 1, no admin rights (write protection only).**

1. A synthetic SID for Joshu, from `DeriveCapabilitySidsFromName("joshu-sandbox-write")`
   (a capability SID: usable in ACLs and restricted SID lists, owned by no account).
2. Grant that SID write, execute and delete on the workspace and any
   `shell_sandbox.writable` paths, as one inheritable ACE (`SetNamedSecurityInfoW`
   with `SUB_CONTAINERS_AND_OBJECTS_INHERIT`). Deny it write on `.git/hooks`,
   `.git/config`, `.joshu`, `.claude` (the paths M1 protects on Linux and macOS).
3. Run each command with a write-restricted token:
   `CreateRestrictedToken(token, WRITE_RESTRICTED | DISABLE_MAX_PRIVILEGE, ...)`
   with restricted SIDs `[Everyone, logon session SID, joshu SID]`. A write then
   needs both the user and one restricted SID to be allowed, so writes outside the
   granted paths fail; reads work as the user.
4. Put the process in a job object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, so
   no child outlives the command.
5. Network: advisory only at this stage. Reuse the existing domain proxy
   (`HTTPS_PROXY`/`ALL_PROXY` to it, `GIT_SSH_COMMAND` that fails). Programs with
   their own network stack get past it, and the status line must say so.

Costs and open questions:

- The ACE is a real, lasting change to the user's files. It only names Joshu's
  SID, but it needs an undo: `joshu sandbox reset` removes it, and a list of
  granted roots kept in `~/.joshu/sandbox-acl.json`.
- Applying an inheritable ACE walks the whole tree once (slow on a large
  `node_modules`). Do it once per workspace, not per command, and show progress.
- `CreateProcessAsUserW` with a restricted token of the same user needs no
  special privilege; Codex hit a privilege wall only when switching users (stage 2).
- Python can do all of this with `ctypes` (or `pywin32`, which is not a
  dependency today). Expect about 400-600 lines plus tests that only run on
  Windows.

**Stage 2, one admin setup (real network blocking).**

Windows Firewall can't match a restricted token, so Codex runs commands as a
local sandbox user (`...Offline`, blocked outbound by a firewall rule), starts a
runner with `CreateProcessWithLogonW`, and has the runner make the restricted
token. That needs an elevated setup step that creates users, stores their
passwords with DPAPI and adds firewall rules, plus read ACLs for the sandbox user
on the user's profile and program folders. It is a much larger and more
invasive change; do stage 1 first and decide on stage 2 from use.

### Decision needed

1. Build stage 1? (Recommended: yes, behind `shell_sandbox.mode: windows`, off in
   `auto` until it has been used for a while.)
2. Is a lasting ACL change on the workspace acceptable, with `joshu sandbox reset`
   as the undo?
3. Stage 2 now, later, or never?

## M13: logging in with a ChatGPT or Copilot subscription

Findings (2026-12-09):

- **GitHub Copilot.** GitHub announced official support for using a Copilot Pro,
  Pro+, Business or Enterprise subscription with OpenCode
  (<https://github.blog/changelog/2026-01-16-github-copilot-now-supports-opencode/>).
  That is a named partnership: OpenCode signs in with its own registered GitHub
  app. Joshu would need the same arrangement with GitHub; borrowing another
  tool's client id is not allowed and risks the user's account.
- **ChatGPT.** OpenAI documents "Sign in with ChatGPT" for its own Codex apps
  (<https://developers.openai.com/codex/auth>). It does not document the login for
  third-party tools. Some tools reuse the Codex CLI's OAuth client; OpenAI can
  change or block that, and the user's plan terms govern the use.
- **Claude.** Anthropic's terms don't allow subscription logins in third-party
  tools; API keys only. Joshu already does this.

Recommendation: don't build M13 now. If wanted, ask GitHub about Copilot
support for Joshu (as OpenCode did); keep ChatGPT to API keys until OpenAI offers
third-party sign-in.
