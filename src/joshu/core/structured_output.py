"""
Structured output for headless runs (`joshu -p --output-schema schema.json`).

The schema is added to the request; the final answer is parsed as JSON and
validated against it (with the `jsonschema` package when it is installed,
otherwise with a small checker for type, required, properties, items and
enum).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class SchemaError(ValueError):
    """The schema itself can't be used."""


def load_schema(spec: str) -> Dict[str, Any]:
    """A JSON Schema from a file path or an inline JSON object."""
    text = spec.strip()
    if not text.startswith("{"):
        path = Path(spec).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as e:
            raise SchemaError(f"Can't read the schema file {path}: {e}") from e
    try:
        schema = json.loads(text)
    except ValueError as e:
        raise SchemaError(f"The schema is not valid JSON: {e}") from e
    if not isinstance(schema, dict):
        raise SchemaError("The schema must be a JSON object.")
    try:
        import jsonschema

        jsonschema.validators.validator_for(schema).check_schema(schema)
    except ImportError:
        if "type" in schema and not isinstance(schema["type"], (str, list)):
            raise SchemaError("The schema's 'type' must be a string or a list.")
    except Exception as e:  # jsonschema.SchemaError
        raise SchemaError(
            f"The schema is not a valid JSON Schema: {getattr(e, 'message', e)}"
        ) from e
    return schema


def schema_instruction(schema: Dict[str, Any]) -> str:
    """Added to the request: what the final answer must look like."""
    return (
        "When you are done, give your final answer as one JSON value that matches "
        "this JSON Schema, and nothing else (no prose, no code fence):\n"
        + json.dumps(schema, indent=2)
    )


def repair_instruction(errors: List[str]) -> str:
    """Sent when the final answer didn't match."""
    listed = "\n".join(f"- {e}" for e in errors[:10])
    return (
        "Your final answer doesn't match the required JSON Schema:\n"
        f"{listed}\n"
        "Reply with only the corrected JSON value."
    )


def parse_structured(text: str, schema: Dict[str, Any]) -> Tuple[Optional[Any], List[str]]:
    """The JSON value in `text` and the schema errors ([] when it matches)."""
    value, found = _extract_json(text)
    if not found:
        return None, ["the answer is not JSON"]
    return value, validate(value, schema)


def validate(value: Any, schema: Dict[str, Any]) -> List[str]:
    try:
        import jsonschema
    except ImportError:
        return _check(value, schema, "$")
    validator = jsonschema.validators.validator_for(schema)(schema)
    return [
        f"{_where(list(error.absolute_path))}: {error.message}"
        for error in sorted(validator.iter_errors(value), key=lambda e: list(e.absolute_path))
    ]


def _where(path: List[Any]) -> str:
    return "$" + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in path)


def _extract_json(text: str) -> Tuple[Any, bool]:
    """JSON from the whole text, a ```json block, or the outermost {...} / [...]."""
    candidates = [text.strip()]
    candidates += re.findall(r"```(?:json)?\s*\n(.*?)```", text, flags=re.DOTALL)
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = text.find(opener), text.rfind(closer)
        if start != -1 and end > start:
            candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate), True
        except ValueError:
            continue
    return None, False


_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "null": type(None),
}


def _is_type(value: Any, name: str) -> bool:
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    expected = _TYPES.get(name)
    return expected is None or isinstance(value, expected)


def _check(value: Any, schema: Dict[str, Any], where: str) -> List[str]:
    """Minimal checker used without jsonschema."""
    errors: List[str] = []
    wanted = schema.get("type")
    if wanted is not None:
        names = wanted if isinstance(wanted, list) else [wanted]
        if not any(_is_type(value, n) for n in names):
            return [f"{where}: expected {' or '.join(names)}"]
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{where}: must be one of {schema['enum']}")
    if isinstance(value, dict):
        for key in schema.get("required") or []:
            if key not in value:
                errors.append(f"{where}: '{key}' is a required property")
        for key, sub in (schema.get("properties") or {}).items():
            if key in value and isinstance(sub, dict):
                errors += _check(value[key], sub, f"{where}.{key}")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            errors += _check(item, schema["items"], f"{where}[{i}]")
    return errors
