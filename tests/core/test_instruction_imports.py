"""Instruction files: @imports, and CLAUDE.md / GEMINI.md read when AGENTS.md is absent."""

from joshu.core.instructions import instruction_files, load_instructions
from joshu.core.paths import joshu_home


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def make_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    return repo


def test_claude_md_is_read_when_there_is_no_agents_md(tmp_path):
    repo = make_repo(tmp_path)
    claude = write(repo / "CLAUDE.md", "claude rules")
    write(repo / "GEMINI.md", "gemini rules")

    assert instruction_files(repo) == [claude]


def test_gemini_md_is_read_when_it_is_the_only_one(tmp_path):
    repo = make_repo(tmp_path)
    gemini = write(repo / "GEMINI.md", "gemini rules")

    assert instruction_files(repo) == [gemini]


def test_agents_md_wins_over_claude_md(tmp_path):
    repo = make_repo(tmp_path)
    agents = write(repo / "AGENTS.md", "agents rules")
    write(repo / "CLAUDE.md", "claude rules")

    assert instruction_files(repo) == [agents]


def test_an_import_is_added_after_the_file(tmp_path):
    repo = make_repo(tmp_path)
    write(repo / "docs" / "style.md", "use tabs")
    write(repo / "AGENTS.md", "rules\nSee @docs/style.md for style.")

    text = load_instructions(repo)

    assert "use tabs" in text
    assert text.index("rules") < text.index("use tabs")


def test_imports_nest_and_cycles_are_read_once(tmp_path):
    repo = make_repo(tmp_path)
    write(repo / "a.md", "A text @b.md")
    write(repo / "b.md", "B text @a.md")
    write(repo / "AGENTS.md", "@a.md")

    text = load_instructions(repo)

    assert text.count("A text") == 1 and text.count("B text") == 1


def test_imports_stop_after_four_levels(tmp_path):
    repo = make_repo(tmp_path)
    for n in range(1, 7):
        write(repo / f"l{n}.md", f"level{n} @l{n + 1}.md")
    write(repo / "AGENTS.md", "@l1.md")

    text = load_instructions(repo)

    assert "level4" in text and "level5" not in text


def test_imports_outside_the_project_are_skipped(tmp_path):
    repo = make_repo(tmp_path)
    write(tmp_path / "secret.md", "outside text")
    write(repo / "AGENTS.md", "@../secret.md")

    assert "outside text" not in load_instructions(repo)


def test_protected_files_are_not_imported(tmp_path):
    repo = make_repo(tmp_path)
    write(repo / ".env", "API_KEY=abc")
    write(repo / "AGENTS.md", "@.env")

    assert "API_KEY" not in load_instructions(repo)


def test_mentions_that_are_not_files_and_code_are_left_alone(tmp_path):
    repo = make_repo(tmp_path)
    write(repo / "notes.md", "imported")
    write(
        repo / "AGENTS.md",
        "mail me@example.com, use @types/node\n`@notes.md`\n```\n@notes.md\n```\n",
    )

    assert "imported" not in load_instructions(repo)


def test_the_user_file_may_import_from_joshu_home(tmp_path):
    repo = make_repo(tmp_path)
    write(joshu_home() / "rules" / "mine.md", "my own rules")
    write(joshu_home() / "AGENTS.md", "@rules/mine.md")

    assert "my own rules" in load_instructions(repo)
