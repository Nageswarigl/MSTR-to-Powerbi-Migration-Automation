"""Deterministic anonymiser for MSTR payloads saved as test fixtures.

``anonymize(obj, seed)`` returns a deep copy where:
  * IDs (32 hex chars, optionally prefixed by up to 3 capital letters, e.g.
    ``W<hex>`` visualization keys) are replaced by a seeded hash of the same form;
    the all-zero sentinel ID is kept. Dict keys that are IDs are hashed the same way,
    so cross references stay consistent.
  * element IDs ``h<value>;<attrId>`` keep their shape (value pseudonymised, ID hashed).
  * formula strings (keys ``f``, ``formula``, ``text``) keep their syntax: bracketed
    object names ``[...]``, quoted literals and bare object names (e.g. level names in
    ``{Region+}``, names compared with ``<``/``=``/``<>``, non-ASCII names, names after
    ``.`` or ``@``) are pseudonymised, embedded IDs hashed; function names (followed by
    ``(`` or by a ``<param=value>`` block), parameter names (``=`` inside that block),
    keywords and numbers are kept.
  * values under known enum/structural keys (types, styles, CSS layout values such as
    ``top: "100px"``), short layout keys like ``K36`` and empty strings are kept.
  * every other string (display names, summaries, sampled values, SQL) is replaced by
    a pseudonym ``s_<hash>``; the same original string always maps to the same
    pseudonym (for a given seed), so names stay consistent across the payload.
Numbers, booleans, None, dict keys and list lengths are unchanged.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

ZERO_ID = "0" * 32
_ID_RE = re.compile(r"^([A-Z]{0,3})([0-9A-Fa-f]{32})$")
_ELEM_RE = re.compile(r"^h(.*);([0-9A-Fa-f]{32})$", re.S)
_SHORT_KEY_RE = re.compile(r"^[A-Z]{1,3}\d{1,6}$")
_FORMULA_KEYS = {"f", "formula", "text"}
_FORMULA_TOKEN_RE = re.compile(
    r"(?P<br>\[[^\]]*\])|(?P<sq>'[^']*')|(?P<dq>\"[^\"]*\")"
    r"|(?P<hex>(?<![0-9A-Za-z_])[0-9A-Fa-f]{32}(?![0-9A-Za-z_]))"
    r"|(?P<ident>(?<!\w)[^\W\d]\w*)"  # Unicode-aware; (?<!\w) skips the e5 in 1e5
)
# Parameter block of a function call: "<" right after the function name, content is a
# comma-separated list of Keyword=Value pairs starting right after "<", and the closing
# ">" is followed by "(". Anything else (e.g. "A < 5 And B = 'x' And C > 3") is a
# comparison. Values: a {...} group, a quoted string or a plain token.
_PARAM_VALUE = r"(?:\{[^{}<>()]*\}|'[^']*'|\"[^\"]*\"|[^,{}<>()'\"\s]+)"
_PARAM_PAIR = rf"[A-Za-z_]\w*\s*=\s*{_PARAM_VALUE}"
_PARAM_BLOCK_RE = re.compile(
    rf"(\s*)<(\s*{_PARAM_PAIR}(?:\s*,\s*{_PARAM_PAIR})*\s*)>(?=\s*\()")
_FORMULA_KEYWORDS = frozenset({
    "and", "or", "not", "in", "between", "like", "is", "null", "true", "false",
    "notin", "notbetween", "notlike", "contains", "beginswith", "endswith",
})

# Keys whose string values are structural enums / formatting, never user content.
KEEP_KEYS = frozenset({
    "type", "subtype", "subType", "visualizationType", "selectorType", "displayStyle",
    "dataType", "baseFormCategory", "baseFormType", "fieldType", "sourceType",
    "selectionStatus", "operator", "axis", "order", "function", "dimtyUnitType",
    "aggregation", "filtering", "category", "displayFormat", "formatString",
    "embedMethod", "subtotalsPosition", "vn", "wcn", "psType", "kind",
    "top", "left", "width", "height", "currentChapter",
})


class _Anon:
    def __init__(self, seed: str):
        self.seed = seed

    def _h(self, s: str, n: int) -> str:
        return hashlib.sha256(f"{self.seed}\x00{s}".encode()).hexdigest()[:n]

    def hash_id(self, hex_id: str) -> str:
        if hex_id == ZERO_ID:
            return hex_id
        return self._h("id:" + hex_id.upper(), 32).upper()

    def pseudo(self, s: str) -> str:
        return "s_" + self._h("str:" + s, 10)

    def id_like(self, s: str) -> str | None:
        m = _ID_RE.match(s)
        if m:
            return m.group(1) + self.hash_id(m.group(2))
        m = _ELEM_RE.match(s)
        if m:
            return "h" + self.pseudo(m.group(1)) + ";" + self.hash_id(m.group(2))
        return None

    def formula(self, s: str, in_params: bool = False) -> str:
        """Anonymise a formula. Kept verbatim: function names (identifier followed by
        ``(`` or by a ``<name=value, ...>`` parameter block), parameter names (followed
        by ``=`` inside such a block), keywords, numbers and operators."""
        out: list[str] = []
        pos = 0
        while (m := _FORMULA_TOKEN_RE.search(s, pos)) is not None:
            out.append(s[pos:m.start()])
            pos = m.end()
            kind = m.lastgroup
            text = m.group(kind)
            if kind == "br":
                out.append(f"[{self.pseudo(text[1:-1])}]")
            elif kind == "sq":
                out.append(f"'{self.pseudo(text[1:-1])}'")
            elif kind == "dq":
                out.append(f'"{self.pseudo(text[1:-1])}"')
            elif kind == "hex":
                out.append(self.hash_id(text))
            elif (pb := _PARAM_BLOCK_RE.match(s, pos)) is not None:
                # Function<param=value, ...>: keep the name, anonymise the block's values
                out.append(text + pb.group(1) + "<" + self.formula(pb.group(2), True) + ">")
                pos = pb.end()
            elif (re.match(r"\s*\(", s[pos:]) or text.lower() in _FORMULA_KEYWORDS
                  or (in_params and re.match(r"\s*=", s[pos:]))):
                out.append(text)
            else:
                out.append(self.pseudo(text))
        out.append(s[pos:])
        return "".join(out)

    def string(self, key: str | None, s: str) -> str:
        if s == "":
            return s
        hashed = self.id_like(s)
        if hashed is not None:
            return hashed
        if key in KEEP_KEYS or _SHORT_KEY_RE.match(s):
            return s
        if key in _FORMULA_KEYS:
            return self.formula(s)
        return self.pseudo(s)

    def key(self, k: str) -> str:
        hashed = self.id_like(k)
        return hashed if hashed is not None else k

    def walk(self, o: Any, key: str | None = None) -> Any:
        if isinstance(o, dict):
            return {self.key(k): self.walk(v, k) for k, v in o.items()}
        if isinstance(o, list):
            return [self.walk(v, key) for v in o]
        if isinstance(o, str):
            return self.string(key, o)
        return o


def anonymize(obj: dict, seed: str) -> dict:
    """Return an anonymised deep copy of ``obj`` (see module docstring)."""
    return _Anon(seed).walk(obj)
