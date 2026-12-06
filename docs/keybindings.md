# Keyboard shortcuts

Press `?` on an empty prompt to see these in the terminal.

## At the prompt

| Key | Action |
|-----|--------|
| `Enter` | Send |
| `Alt+Enter`, `\` then `Enter` | New line (`Shift+Enter` after `/terminal-setup`) |
| `Tab` | Complete a `/command` or `@file` |
| `Up` / `Down` | Previous / next input; `Down` on an empty prompt opens the background shells viewer (`Enter` shows one's output, `k` stops it) |
| `Ctrl+R` | Search input history (`Enter` to pick, `Ctrl+G` or `Esc` to cancel) |
| `Ctrl+G` | Write the prompt in your editor (`$VISUAL`, `$EDITOR`, Notepad on Windows) |
| `Alt+V` | Attach the image in the clipboard (also `/paste`) |
| `Shift+Tab` | Cycle modes: default → accept edits → auto → plan |
| `Esc` | Close the menu, or clear the input |
| `Esc` `Esc` | On an empty prompt: go back to an earlier request (rewind menu) |
| `Ctrl+O` | Show the last request's tool output in full (output cut to a few lines is marked "ctrl+o to expand") |
| `Ctrl+L` | Clear the screen, keeping what you typed |
| `Ctrl+C` | Clear the input; twice on an empty prompt to exit |
| `Ctrl+D` | Exit on an empty prompt; otherwise delete the next character |
| `Ctrl+A` / `Ctrl+E` | Start / end of the line |

## While the agent works

| Key | Action |
|-----|--------|
| `Esc`, `Ctrl+C` | Stop the current request |
| `Ctrl+B` | Move the running shell command to the background |
| `Enter` | Queue what you typed for when the task ends (`/btw ...` is answered at once) |
| `Ctrl+O` | Show tool output in full from now on (press again to fold it) |
| typing | Edits the input box under the working line (`←`/`→`, `Home`/`End`, `Ctrl+U`) |

When a request runs 20 seconds or more, you get a desktop notification when it
finishes or needs your approval: the terminal's own in iTerm2, WezTerm, Ghostty
and kitty, and elsewhere the system's (a toast on Windows, Notification Center
on macOS, `notify-send` on Linux). `notifications: terminal`, `system`, `bell`
or `off` changes that, `notify_after_seconds` the time. Windows Terminal, ConEmu, Ghostty and WezTerm also show a
busy indicator on the tab or taskbar while a request runs.

## Vim mode

`/vim` (or `vim_mode: true` in `~/.joshu/config.yaml`) switches the input to
vi editing: `Esc` for NORMAL mode, then the usual motions and edits (`h` `l`
`w` `b` `0` `$`, `x` `dw` `dd` `cw`, `u` to undo, `i` `a` `A` to insert, `v`
to select). The prompt shows `N` in NORMAL mode.

## Changing keys

`~/.joshu/keybindings.json` maps actions to keys, in both the default and the
full-screen interface:

```json
{
  "editor": "ctrl+x ctrl+e",
  "paste_image": ["alt+v", "f6"],
  "clear_screen": null
}
```

| Action | Default | Does |
|---|---|---|
| `newline` | `alt+enter` | Insert a new line |
| `editor` | `ctrl+g` | Write the prompt in your editor |
| `paste_image` | `alt+v` | Attach the image in the clipboard |
| `cycle_mode` | `shift+tab` | Cycle permission modes |
| `show_output` | `ctrl+o` | Show tool output in full |
| `clear_screen` | `ctrl+l` | Clear the screen |
| `background` | `ctrl+b` | Move the running shell command to the background (full-screen interface) |

Write keys as `ctrl+x`, `alt+x`, `shift+tab`, `f1` to `f24`, `pageup`, `home`,
... A space separates the keys of a chord (`ctrl+x ctrl+e`); a list gives an
action several keys; `null` leaves it without one. A mistake in the file is
shown under the prompt and that action keeps its default.

Enter, Ctrl+C, Ctrl+D, Esc and the arrow keys keep their meaning. In the
default interface, Ctrl+B and Ctrl+O while a request runs are read by the
working line and can't be changed.
