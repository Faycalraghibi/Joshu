# File Operations

## Overview

Joshu includes built-in file system and editing tools accessible through natural language or programmatically. Every file operation is scoped to the workspace root (plus any directories added via `/add-dir` or `--add-dir`), managed by `joshu.tools.workspace`.

## Natural Language Usage

Just ask Joshu for what you need:

```bash
# Find and inspect files
joshu "list all Python files in src/"
joshu "search for TODO comments in src/"
joshu "read lines 1 to 50 of src/app.py"

# Edit files
joshu "replace deprecated_fn with new_fn in src/utils.py"
joshu "delete obsolete_script.py"
```

## Programmatic Usage

### Workspace Root Management

All file tools resolve paths relative to the active workspace root and reject paths outside it:

```python
from joshu.tools.workspace import (
    add_workspace_dir,
    get_workspace_root,
    resolve_path,
    set_workspace_root,
    workspace,
)

# Configure the process-wide workspace root
set_workspace_root("/path/to/project")
print(get_workspace_root())

# Temporarily scope file tools to another directory (e.g. a worktree)
with workspace("/path/to/worktree"):
    resolved = resolve_path("src/app.py")

# Allow file tools to access an additional directory
add_workspace_dir("/path/to/shared-lib")
```

---

### List Directory Contents

List files and subdirectories in a workspace directory (respecting `.gitignore` by default):

```python
from joshu.tools.filesystem_tools import list_directory_tool

result = list_directory_tool(
    path=".",
    ignore_patterns=["*.pyc", "__pycache__"],
    respect_gitignore=True,
    show_hidden=False,
)

if result["success"]:
    for entry in result["entries"]:
        kind = "[DIR] " if entry["is_directory"] else "[FILE]"
        print(f"{kind} {entry['name']} ({entry['size']} bytes)")
```

**Returns**: Dictionary with `success`, `path`, `entries` (list of `FileEntry.to_dict()` dicts with `name`, `path`, `is_directory`, `size`, `modified_at`), and `total_entries`.

---

### Find Files with Glob

Find files matching a glob pattern, sorted by modification time (newest first):

```python
from joshu.tools.filesystem_tools import glob_tool

result = glob_tool(
    pattern="**/*.py",
    path="src",
    case_sensitive=True,
    respect_gitignore=True,
    max_results=100,
)

if result["success"]:
    for match in result["matches"]:
        print(f"{match['path']} ({match['size']} bytes)")
```

**Returns**: Dictionary with `success`, `pattern`, `path`, `matches` (each with `path`, `size`, `modified_at`), `total_matches`, and `truncated`.

---

### Search File Contents

Search file contents with a regular expression (uses ripgrep when installed, falling back to `git grep` or Python search):

```python
from joshu.tools.filesystem_tools import search_file_content_tool

result = search_file_content_tool(
    pattern=r"def\s+\w+",
    path="src",
    file_pattern="*.py",
    case_sensitive=True,
    max_results=50,
    output_mode="content",  # "content", "files", or "count"
    context=2,
    multiline=False,
)
```

---

### Read Files

Read text files (optionally a 1-indexed line range), images (`png`, `jpg`, `gif`, `webp`), or PDFs (20 pages at a time when `pypdf` is installed):

```python
from joshu.tools.filesystem_tools import read_file_tool

# Read a line range from a text file
result = read_file_tool("src/app.py", start_line=1, end_line=40)
if result["success"]:
    print(result["content"])

# Read pages from a PDF
pdf_result = read_file_tool("docs/spec.pdf", pages="1-20")
```

**Returns**: Dictionary with `success`, `path`, `content`, `is_binary`, and line or page metadata (`total_lines`, `start_line`, `end_line`, or `pages`, `total_pages`).

---

### Write and Delete Files

Create or overwrite a file (preserving existing line endings and returning a unified diff on overwrite), or delete a single file:

```python
from joshu.tools.filesystem_tools import delete_file_tool, write_file_tool

write_result = write_file_tool(
    path="notes/todo.txt",
    content="1. Write tests\n2. Run pytest\n",
)
if write_result["success"]:
    print(write_result["message"])

delete_result = delete_file_tool("notes/todo.txt")
```

---

### Exact and Multi-Edit Replacements

Use `replace_tool` for a single replacement (with whitespace/indentation-tolerant fallback) or `multi_edit_tool` / `apply_edits` to apply multiple edits atomically to one file:

```python
from joshu.tools.filesystem_tools import replace_tool
from joshu.tools.edit_tools import apply_edits, multi_edit_tool

# Single replacement with unified diff output
res = replace_tool(
    path="src/app.py",
    old_string="DEBUG = True",
    new_string="DEBUG = False",
)

# Atomic multi-edit: if any edit fails, none is applied
multi_res = multi_edit_tool(
    path="src/app.py",
    edits=[
        {"old_string": "PORT = 8000", "new_string": "PORT = 8080"},
        {"old_string": "HOST = '0.0.0.0'", "new_string": "HOST = '127.0.0.1'"},
    ],
)

# Pure in-memory helper
updated_text = apply_edits(
    "alpha = 1\nbeta = 2\n",
    [{"old_string": "alpha = 1", "new_string": "alpha = 10"}],
)
```

---

### Jupyter Notebook Editing

Replace, insert, or delete cells in `.ipynb` notebooks using `notebook_edit_tool` or the in-memory `edit_notebook` helper:

```python
from joshu.tools.edit_tools import edit_notebook, notebook_edit_tool

res = notebook_edit_tool(
    path="notebooks/analysis.ipynb",
    cell_index=0,
    new_source="import pandas as pd\n",
    edit_mode="replace",  # "replace", "insert", or "delete"
)
```

---

### Multi-File Patching (`apply_patch`)

Edit, add, delete, and move multiple files in one call using the Codex patch format. Every hunk is validated before anything is written:

```python
from joshu.tools.apply_patch import (
    PatchError,
    apply_patch_tool,
    parse_patch,
    patch_paths,
    preview_patch,
)

patch_text = """*** Begin Patch
*** Update File: src/app.py
@@ def greet():
-    return "hi"
+    return "hello"
*** Add File: src/version.py
+VERSION = "1.0.0"
*** End Patch
"""

# Inspect touched paths and preview diffs without modifying disk
paths = patch_paths(patch_text)
diff_preview = preview_patch(patch_text)

# Apply the patch
result = apply_patch_tool(patch_text)
```

---

### Text Editing Helpers

Low-level diffing, line-ending preservation, whitespace-tolerant matching, and fuzzy closest-match diagnostics live in `joshu.tools.text_edit`:

```python
from joshu.tools.text_edit import (
    closest_match,
    detect_line_ending,
    generate_diff,
    tolerant_replace,
    with_line_endings,
)

eol = detect_line_ending("a\r\nb\r\n")  # "\r\n"
normalized = with_line_endings("a\nb\n", eol)
diff = generate_diff("a = 1\n", "a = 2\n", "config.py")
match = tolerant_replace("    x = 1\n", "x = 1", "x = 2")
hint = closest_match("def compute_value():\n    return 1\n", "def compute_val():")
```

## Error Handling

Tool functions (`read_file_tool`, `write_file_tool`, `replace_tool`, `multi_edit_tool`, `apply_patch_tool`, `glob_tool`, `list_directory_tool`, `search_file_content_tool`, `delete_file_tool`) return a dictionary with `{"success": False, "error": "..."}` on failure rather than raising. Lower-level helpers raise `ValueError` or `PatchError`:

```python
from joshu.tools.apply_patch import PatchError, parse_patch
from joshu.tools.filesystem_tools import read_file_tool
from joshu.tools.workspace import resolve_path

result = read_file_tool("missing.txt")
if not result["success"]:
    print(f"Tool error: {result['error']}")

try:
    resolved = resolve_path("../outside-workspace.txt")
except ValueError as e:
    print(f"Blocked path: {e}")

try:
    parse_patch("invalid patch")
except PatchError as e:
    print(f"Malformed patch: {e}")
```

## Best Practices

1. **Set the workspace root explicitly** (or use the `workspace()` context manager) before invoking file tools programmatically.
2. **Read before editing**: inspect target files with `read_file_tool` so `old_string` or patch hunks match accurately.
3. **Prefer targeted edits**: use `replace_tool`, `multi_edit_tool`, or `apply_patch_tool` over `write_file_tool` for existing files.
4. **Preview patches first**: call `preview_patch()` before applying complex multi-file patches.
5. **Check `result["success"]`**: handle returned error messages cleanly when composing tools.

## Related Documentation

- [CLI Reference](cli-reference.md) - Natural language file commands
- [Agent](agent.md) - Tools, permissions, and file edit approvals
- [Configuration](configuration.md) - File operation settings
- [Safety Features](safety.md) - Protected files and workspace boundaries
