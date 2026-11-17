"""The project map in the system prompt."""

from joshu.core import repo_map
from joshu.core.repo_map import build_repo_map, definitions


def write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def test_definitions_by_language(tmp_path):
    write(
        tmp_path,
        {
            "a.py": "import os\nX = 1\nclass Shop:\n    def __init__(self): ...\n"
            "    def total(self): ...\n    def _hidden(self): ...\nasync def fetch(): ...\n",
            "b.ts": "export function load() {}\nexport class Store {}\n"
            "export const save = async (x) => x\nexport interface Item {}\n",
            "c.go": "package x\nfunc (s *Shop) Total() int {}\nfunc main() {}\ntype Shop struct{}\n",
            "broken.py": "def (:\n",
        },
    )
    assert definitions(tmp_path / "a.py") == ["Shop(__init__, total)", "fetch"]
    assert definitions(tmp_path / "b.ts") == ["load", "Store", "save", "Item"]
    assert definitions(tmp_path / "c.go") == ["Total", "main", "Shop"]
    assert definitions(tmp_path / "broken.py") == []


def test_map_groups_files_by_directory_and_skips_noise(tmp_path):
    tmp_path = tmp_path / "project"  # the test home's config.yaml is in tmp_path
    write(
        tmp_path,
        {
            "README.md": "x",
            "app/models.py": "class User: ...\n",
            "app/api/routes.py": "def index(): ...\n",
            "node_modules/lib/index.js": "function x() {}\n",
            "app/__pycache__/models.cpython-313.pyc": "",
            ".env": "SECRET=1",
        },
    )
    text = build_repo_map(tmp_path)
    assert text.splitlines()[1:] == [
        "README.md",
        "app/",
        "  models.py: User",
        "app/api/",
        "  routes.py: index",
    ]
    assert build_repo_map(tmp_path, "never") is None


def test_big_projects(tmp_path, monkeypatch):
    write(tmp_path, {f"pkg/mod{i}.py": f"def function_number_{i}(): ...\n" for i in range(30)})
    # Over the size: auto keeps the layout without definitions, always cuts
    assert "function_number" not in build_repo_map(tmp_path, max_chars=400)
    assert build_repo_map(tmp_path, max_chars=100) is None
    cut = build_repo_map(tmp_path, "always", max_chars=200)
    assert cut is not None and "more lines" in cut
    monkeypatch.setattr(repo_map, "MAX_FILES", 10)
    overview = build_repo_map(tmp_path)
    assert overview is not None and "directory overview" in overview
    assert build_repo_map(tmp_path, "always") is not None


def test_definitions_are_cached_until_the_file_changes(tmp_path):
    path = tmp_path / "m.py"
    path.write_text("def one(): ...\n", encoding="utf-8")
    assert definitions(path) == ["one"]
    path.write_text("def one(): ...\ndef two(): ...\n", encoding="utf-8")
    assert definitions(path) == ["one", "two"]


def test_agent_puts_the_map_in_its_system_prompt(tmp_path):
    from joshu.core.agent import Agent
    from joshu.core.config import get_config_manager
    from joshu.core.permissions import PermissionManager, PermissionMode

    write(tmp_path, {"shop.py": "def checkout(): ...\n"})

    class Client:
        model = "fake"

    def prompt():
        agent = Agent(
            client=Client(), permissions=PermissionManager(PermissionMode.DEFAULT), cwd=tmp_path
        )
        return agent.messages[0]["content"]

    assert "shop.py: checkout" in prompt()
    get_config_manager().set("repo_map", "never")
    assert "Project map" not in prompt()


def test_auto_mode_skips_parsing_when_layout_or_file_count_exceeds_limits(tmp_path, monkeypatch):
    write(tmp_path, {f"pkg/mod{i}.py": f"def fn_{i}(): ...\n" for i in range(25)})
    called = []

    def tracking_defs(path):
        called.append(path)
        return ["fn"]

    monkeypatch.setattr(repo_map, "definitions", tracking_defs)
    # Bare layout alone exceeds max_chars=50 -> should bail before parsing any file
    assert build_repo_map(tmp_path, mode="auto", max_chars=50) is None
    assert called == []

    # File count exceeds MAX_FILES -> returns directory overview without parsing any file
    monkeypatch.setattr(repo_map, "MAX_FILES", 10)
    overview = build_repo_map(tmp_path, mode="auto")
    assert overview is not None and "directory overview" in overview
    assert called == []


def test_subagent_reuses_parent_repo_map_without_rebuilding(tmp_path, monkeypatch):
    from joshu.core.agent import Agent
    from joshu.core.permissions import PermissionManager, PermissionMode

    write(tmp_path, {"shop.py": "def checkout(): ...\n"})
    calls = []
    real_build = repo_map.build_repo_map

    def counting_build(*args, **kwargs):
        calls.append(args)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(repo_map, "build_repo_map", counting_build)

    class Client:
        model = "fake"

    parent = Agent(
        client=Client(), permissions=PermissionManager(PermissionMode.DEFAULT), cwd=tmp_path
    )
    assert len(calls) == 1
    sub = parent._make_subagent(PermissionManager(PermissionMode.PLAN), "research", 10)
    assert len(calls) == 1  # reused from parent without rebuilding
    assert "shop.py: checkout" in sub.messages[0]["content"]


def test_git_branch_reads_head_without_spawning_git(tmp_path, monkeypatch):
    import subprocess

    from joshu.core.system_prompt import _git_branch

    def fail_run(*args, **kwargs):
        raise AssertionError("should not spawn git when .git/HEAD is readable or absent")

    monkeypatch.setattr(subprocess, "run", fail_run)
    # Non-git directory returns None without spawning git
    assert _git_branch(tmp_path) is None

    # Normal git directory with symbolic HEAD
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/feature/fast\n", encoding="utf-8")
    assert _git_branch(tmp_path) == "feature/fast"

    # Detached HEAD
    (git_dir / "HEAD").write_text("a" * 40 + "\n", encoding="utf-8")
    assert _git_branch(tmp_path) == ""


def test_worktrees_repo_root_skips_git_outside_repo_and_caches(tmp_path, monkeypatch):
    import subprocess

    from joshu.core import worktrees

    worktrees._clear_repo_root_cache()
    calls = []

    def fail_run(*args, **kwargs):
        calls.append(args)
        raise AssertionError("should not spawn git outside a git repository")

    monkeypatch.setattr(subprocess, "run", fail_run)
    assert worktrees.repo_root(tmp_path) is None
    assert calls == []


def test_monorepo_over_max_files_returns_compact_directory_overview(tmp_path, monkeypatch):
    project = tmp_path / "monorepo"
    files = {
        "README.md": "# Mono\n",
        "pyproject.toml": "[project]\nname='mono'\n",
    }
    for i in range(150):
        files[f"services/auth/mod_{i}.py"] = f"def auth_{i}(): pass\n"
    for i in range(150):
        files[f"services/billing/mod_{i}.py"] = f"def bill_{i}(): pass\n"
    for i in range(120):
        files[f"packages/ui/comp_{i}.ts"] = f"export function comp{i}() {{}}\n"
    write(project, files)

    parsed = []
    monkeypatch.setattr(repo_map, "definitions", lambda p: parsed.append(p) or [])

    overview = build_repo_map(project, mode="auto")
    assert overview is not None
    assert "directory overview" in overview
    assert "422 files" in overview
    assert "README.md" in overview
    assert "pyproject.toml" in overview
    assert "services/ (300 files)" in overview
    assert "services/auth/ (150 files)" in overview
    assert "services/billing/ (150 files)" in overview
    assert "packages/ (120 files)" in overview
    assert "packages/ui/ (120 files)" in overview
    assert len(overview) <= repo_map.MAX_CHARS
    assert parsed == []  # zero ast.parse / definitions calls

    # Respects tighter max_chars cap
    capped = build_repo_map(project, mode="auto", max_chars=220)
    assert capped is not None and len(capped) <= 260

    # mode="never" still returns None
    assert build_repo_map(project, mode="never") is None
