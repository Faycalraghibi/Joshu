"""--output-schema: the final answer must be JSON matching a schema."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from joshu.core.structured_output import (
    SchemaError,
    load_schema,
    parse_structured,
    schema_instruction,
)

SCHEMA = {
    "type": "object",
    "properties": {
        "files": {"type": "array", "items": {"type": "string"}},
        "count": {"type": "integer"},
    },
    "required": ["files", "count"],
}


def test_load_schema_from_a_file_or_inline(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps(SCHEMA), encoding="utf-8")

    assert load_schema(str(path)) == SCHEMA
    assert load_schema(json.dumps(SCHEMA)) == SCHEMA


def test_load_schema_errors_are_clear(tmp_path):
    with pytest.raises(SchemaError):
        load_schema(str(tmp_path / "missing.json"))
    with pytest.raises(SchemaError):
        load_schema("{not json")
    with pytest.raises(SchemaError):
        load_schema('{"type": 5}')


def test_parse_takes_json_from_a_code_block():
    value, errors = parse_structured('Here:\n```json\n{"files": ["a"], "count": 1}\n```', SCHEMA)

    assert errors == [] and value == {"files": ["a"], "count": 1}


def test_parse_reports_schema_errors():
    value, errors = parse_structured('{"files": "a"}', SCHEMA)

    assert errors
    assert any("count" in e for e in errors)


def test_parse_reports_text_that_is_not_json():
    value, errors = parse_structured("I could not do it.", SCHEMA)

    assert value is None and errors


def test_instruction_contains_the_schema():
    assert '"required"' in schema_instruction(SCHEMA)


class FakeAgent:
    def __init__(self, answers):
        self.answers = list(answers)
        self.prompts = []
        self.permissions = None

    def run(self, prompt, images=()):
        self.prompts.append(prompt)
        return SimpleNamespace(text=self.answers.pop(0), metadata={"turns": 1})

    def end_session(self):
        pass


class FakeUI:
    def begin_request(self):
        pass

    def end_request(self):
        pass


def run(answers, output_format="json"):
    from joshu.ui.cli import execute_agent_prompt

    agent = FakeAgent(answers)
    with patch("joshu.ui.agent_ui.create_console_agent", return_value=(agent, FakeUI())):
        code = execute_agent_prompt(
            "list files",
            model=None,
            permission_mode=None,
            headless=True,
            output_format=output_format,
            sandbox=False,
            output_schema=SCHEMA,
        )
    return code, agent


def test_valid_answer_is_returned_as_structured_output(capsys):
    code, agent = run(['{"files": ["a.py"], "count": 1}'])

    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["structured_output"] == {"files": ["a.py"], "count": 1}
    assert '"required"' in agent.prompts[0]


def test_an_invalid_answer_gets_one_repair_turn(capsys):
    code, agent = run(["not json", '{"files": [], "count": 0}'])

    assert code == 0 and len(agent.prompts) == 2
    assert json.loads(capsys.readouterr().out)["structured_output"] == {"files": [], "count": 0}


def test_still_invalid_after_the_repair_exits_with_1(capsys):
    code, agent = run(["nope", "still nope"])

    captured = capsys.readouterr()
    assert code == 1
    assert "schema" in captured.err.lower()


def test_text_output_prints_the_json(capsys):
    code, _ = run(['```json\n{"files": ["b"], "count": 1}\n```'], output_format="text")

    assert code == 0
    assert json.loads(capsys.readouterr().out) == {"files": ["b"], "count": 1}
