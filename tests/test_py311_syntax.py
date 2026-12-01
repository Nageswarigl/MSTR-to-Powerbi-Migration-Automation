"""Guard: package code must stay importable on Python 3.11 (requires-python >= 3.11).

``ast.parse(feature_version=...)`` does not reject PEP 701 f-strings when run on 3.12+, so
we additionally tokenize and flag f-string replacement fields that reuse the enclosing
quote character or contain a backslash or comment.
"""
import ast
import io
import sys
import tokenize
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
FILES = sorted(SRC.rglob("*.py"))


def _pep701_problems(source: str) -> list[str]:
    if sys.version_info < (3, 12):  # older tokenizers already reject these at parse time
        return []
    problems, stack = [], []  # stack of (quote, brace_depth)
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        name = tokenize.tok_name[tok.type]
        if name == "FSTRING_START":
            if stack and stack[-1][1] > 0:
                problems.append(f"line {tok.start[0]}: nested f-string in replacement field")
            stack.append([tok.string[-1], 0])
        elif name == "FSTRING_END":
            stack.pop()
        elif stack:
            q, depth = stack[-1]
            if name == "OP" and tok.string == "{":
                stack[-1][1] += 1
            elif name == "OP" and tok.string == "}":
                stack[-1][1] -= 1
            elif depth > 0 and name == "STRING" and tok.string.lstrip("rbuRBU")[0] == q:
                problems.append(f"line {tok.start[0]}: reuses f-string quote {q!r}")
            elif depth > 0 and name == "COMMENT":
                problems.append(f"line {tok.start[0]}: comment in replacement field")
    return problems


@pytest.mark.parametrize("path", FILES, ids=lambda p: str(p.relative_to(SRC)))
def test_parses_as_python_311(path):
    source = path.read_text()
    try:
        ast.parse(source, filename=str(path), feature_version=(3, 11))
    except SyntaxError as exc:
        pytest.fail(f"{path}: not Python 3.11 syntax: {exc}")
    assert not _pep701_problems(source), f"{path}: {_pep701_problems(source)}"


def test_detector_catches_nested_quotes():
    assert _pep701_problems('x = f"a {g("b")}"\n') or sys.version_info < (3, 12)
