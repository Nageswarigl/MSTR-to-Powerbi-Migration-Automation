"""User mapping overrides (YAML keyed by MSTR object ID or name).

File format::

    # comments are preserved
    "B94CD5C0834E941FC3C4A9A9E1344716":
      mysql_table: "orders"
      mysql_column: "amount"
      note: "confirmed by Bob"

Overrides win over agent guesses. ``save_override`` edits the file at text level
(replacing only the one entry's span, or appending) so existing entries, comments
and ordering survive; writes are atomic. All scalars are read as strings (no YAML
1.1 implicit typing), so keys like ``yes``, ``1e5`` or ``007`` stay strings.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from .models import ColumnRef, Mapping


class OverrideEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mysql_table: str
    mysql_column: str
    note: str | None = None

    @field_validator("mysql_table", "mysql_column")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be empty")
        return v


class _StrLoader(yaml.SafeLoader):
    """SafeLoader that never converts plain scalars to bool/int/float/null."""


_StrLoader.yaml_implicit_resolvers = {}


def _read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def _parse(text: str, path: Path) -> dict[str, OverrideEntry]:
    try:
        data = yaml.load(text, Loader=_StrLoader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        problem = getattr(exc, "problem", None) or "invalid YAML"
        raise ValueError(f"{path}: malformed YAML{where}: {problem}") from None
    except UnicodeError:
        raise ValueError(f"{path}: not valid UTF-8 text") from None
    if data is None or data == "":
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a mapping of MSTR id/name to entries")
    out: dict[str, OverrideEntry] = {}
    for key, raw in data.items():
        if not isinstance(key, str):
            raise ValueError(f"{path}: override keys must be plain strings")
        if not isinstance(raw, dict):
            raise ValueError(
                f"{path}: entry {key!r} must be a mapping with mysql_table and mysql_column"
            )
        try:
            out[key] = OverrideEntry.model_validate(raw)
        except ValidationError as exc:
            problems = "; ".join(
                f"field {'.'.join(str(p) for p in e['loc']) or '?'}: {e['msg']}"
                for e in exc.errors(include_input=False)
            )
            raise ValueError(f"{path}: invalid entry {key!r}: {problems}") from None
    return out


def load_overrides(path: Path) -> dict[str, OverrideEntry]:
    path = Path(path)
    if not path.exists():
        return {}
    try:
        text = _read_text(path)
    except UnicodeError:
        raise ValueError(f"{path}: not valid UTF-8 text") from None
    return _parse(text, path)


def apply_overrides(
    mappings: list[Mapping], overrides: dict[str, OverrideEntry]
) -> list[Mapping]:
    result: list[Mapping] = []
    for m in mappings:
        entry = overrides.get(m.mstr_id)
        if entry is None:
            entry = overrides.get(m.mstr_name)
        if entry is None:
            result.append(m.model_copy(deep=True))
            continue
        evidence = ["user override"] + ([entry.note] if entry.note else [])
        result.append(
            Mapping(
                mstr_id=m.mstr_id,
                mstr_name=m.mstr_name,
                snowflake=m.snowflake.model_copy() if m.snowflake else None,
                mysql=ColumnRef(table=entry.mysql_table, column=entry.mysql_column),
                confidence="high",
                evidence=evidence,
                flags=list(m.flags),
            )
        )
    return result


# ---------- saving ----------
_ESCAPE_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f  ﻿￾￿]")


def _q(s: str) -> str:
    """Double-quoted YAML scalar (JSON-compatible escapes, extra escapes for odd chars)."""
    dumped = json.dumps(s, ensure_ascii=False)
    return _ESCAPE_RE.sub(lambda m: "\\u%04x" % ord(m.group(0)), dumped)


def _render(key: str, entry: OverrideEntry, eol: str) -> str:
    lines = [
        f"{_q(key)}:",
        f"  mysql_table: {_q(entry.mysql_table)}",
        f"  mysql_column: {_q(entry.mysql_column)}",
    ]
    if entry.note is not None:
        lines.append(f"  note: {_q(entry.note)}")
    return eol.join(lines)


def _node_end(node: yaml.Node) -> int:
    """Index just past the last real content of a node (excludes trailing comments)."""
    if isinstance(node, yaml.MappingNode) and not node.flow_style and node.value:
        return _node_end(node.value[-1][1])
    if isinstance(node, yaml.SequenceNode) and not node.flow_style and node.value:
        return _node_end(node.value[-1])
    return node.end_mark.index


def _find_span(text: str, key: str) -> tuple[int, int] | None:
    root = yaml.compose(text, Loader=_StrLoader)
    if not isinstance(root, yaml.MappingNode) or root.flow_style:
        return None
    span = None
    for k, v in root.value:
        if isinstance(k, yaml.ScalarNode) and k.value == key:
            span = (k.start_mark.index, _node_end(v))
    return span


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_override(path: Path, key: str, entry: OverrideEntry) -> None:
    path = Path(path)
    if path.exists():
        text = _read_text(path)
        _parse(text, path)  # refuse to touch a malformed file
    else:
        text = ""
    eol = "\r\n" if "\r\n" in text else "\n"
    block = _render(key, entry, eol)
    span = _find_span(text, key) if text.strip() else None
    if span is not None:
        new_text = text[: span[0]] + block + text[span[1] :]
    else:
        if text and not text.endswith(("\n", "\r")):
            text += eol
        new_text = text + block + eol
    # Verify before writing: the result must parse and hold exactly what we intend.
    expected = {**_parse(text, path), key: entry} if text.strip() else {key: entry}
    got = _parse(new_text, path)
    if got != expected or list(got) != list(expected):
        raise ValueError(f"{path}: cannot safely update this file's layout; edit it by hand")
    _atomic_write(path, new_text)
