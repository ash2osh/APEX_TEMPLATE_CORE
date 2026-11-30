"""Stored-source normalization, fingerprints and the text parsing `release adopt` needs.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence

from .release_base import PLSQL_CODE_TYPE_RE, _clean_ddl_ident


def strip_plsql_code_type(sql_text: str) -> str:
    """Remove ALTER SESSION SET PLSQL_CODE_TYPE = INTERPRETED lines for ADB compatibility."""
    return PLSQL_CODE_TYPE_RE.sub("", sql_text)


def normalize_source_for_hash(text: str) -> str:
    """Normalize Oracle ALL_SOURCE / DDL text deterministically for SHA-256 comparison."""
    cleaned = strip_plsql_code_type(text.replace("\r\n", "\n").replace("\r", "\n"))
    lines = [line.rstrip() for line in cleaned.split("\n")]
    while lines and lines[0] == "":
        lines.pop(0)
    while lines and lines[-1] == "":
        lines.pop()
    return ("\n".join(lines) + "\n") if lines else ""


def compute_source_sha256(text: str) -> str:
    return hashlib.sha256(normalize_source_for_hash(text).encode("utf-8")).hexdigest()


# ASHARIF 2026-11-26: release adopt compares a bundle file with live source. Both sides are reduced to the
# text Oracle keeps (see _object_text_from_file) before hashing.
_ADOPT_IDENT = r'(?:"[^"\n]+"|[A-Za-z][A-Za-z0-9_$#]*)'
_ADOPT_ALTER_SESSION_RE = re.compile(r"(?im)^[ \t]*ALTER[ \t]+SESSION\b[^\n]*(?:\n|\Z)")
_ADOPT_PLSQL_END_RE = re.compile(r"(?m)^[ \t]*/[ \t]*$")
_ADOPT_FILE_TAIL_RE = re.compile(r"(?m)^(?:GRANT|CREATE\s+(?:OR\s+REPLACE\s+)?(?:PUBLIC\s+)?SYNONYM|ALTER\s+TRIGGER)\b")
_ADOPT_VIEW_END_RE = re.compile(r"(?m);[ \t]*$")


def _adopt_create_re(object_type: str) -> re.Pattern[str]:
    type_pattern = r"\s+".join(re.escape(word) for word in object_type.split())
    return re.compile(
        rf"(?im)^[ \t]*CREATE[ \t]+(?:OR[ \t]+REPLACE[ \t]+)?(?:(?:EDITIONABLE|NONEDITIONABLE|FORCE|NOFORCE)[ \t]+)*"
        rf"{type_pattern}[ \t]+(?:({_ADOPT_IDENT})[ \t]*\.[ \t]*)?({_ADOPT_IDENT})"
    )


def _adopt_view_query(rest: str) -> str:
    """Text after the view's own AS (the one outside any column list parentheses)."""
    start = 0
    depth = 0
    for token in re.finditer(r"[()]|\bAS\b", rest, re.IGNORECASE):
        if token.group(0) == "(":
            depth += 1
        elif token.group(0) == ")":
            depth -= 1
        elif depth == 0:
            start = token.end()
            break
    return rest[start:]


def _adopt_first_end(text: str, patterns: Sequence[re.Pattern[str]]) -> int:
    starts = [m.start() for m in (p.search(text) for p in patterns) if m is not None]
    return min(starts) if starts else len(text)


_ADOPT_LEADING_COMMENT_RE = re.compile(r"\A(?:\s+|--[^\n]*|/\*.*?\*/)*", re.DOTALL)


def _adopt_strip_owner(kind: str, schema: str, first_line: str) -> str:
    """Remove the own-schema owner from the first line, directly before the object name (quoted or not).

    `TRIGGER "APP_CODE"."T1"` and `TRIGGER APP_CODE.T1` both become `TRIGGER "T1"` / `TRIGGER T1`; the name
    keeps its quoting as written. A different owner, and every other line, is left alone.
    """
    kind_pattern = r"\s+".join(re.escape(word) for word in kind.split())
    owner_pattern = re.compile(
        rf'(?i)^{kind_pattern}[ \t]+(?:"{re.escape(schema)}"|{re.escape(schema)})[ \t]*\.[ \t]*'
    )
    return owner_pattern.sub(lambda _m: kind + " ", first_line, count=1)


def _object_text_from_file(object_type: str, schema: str, text: str) -> str:
    """ASHARIF 2026-11-26: the text Oracle keeps for a bundle file, so it can be hashed against live source.

    Drops ALTER SESSION lines and the CREATE OR REPLACE prefix, cuts a PL/SQL unit at its terminating '/'
    line (GRANT and synonym lines after it are dropped), and keeps only a VIEW's query: leading comments
    removed, cut at the first ';' at a line end. The owner is removed from the first line in every case
    (see _adopt_strip_owner), so a live `TRIGGER "SCHEMA"."T1"` matches a file `CREATE OR REPLACE TRIGGER T1`.
    ALL_SOURCE has no view rows, so a view's live text is DBMS_METADATA DDL; running it through this function
    gives the same query text. Live ALL_SOURCE text has no header or terminator and passes through.
    """
    kind = " ".join(object_type.upper().split())
    body = _ADOPT_ALTER_SESSION_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    head = _adopt_create_re(kind).search(body)
    if kind == "VIEW":
        query = _adopt_view_query(body[head.end():]) if head is not None else body
        query = query[_ADOPT_LEADING_COMMENT_RE.match(query).end():]
        cut = _adopt_first_end(query, (_ADOPT_VIEW_END_RE, _ADOPT_PLSQL_END_RE))
        out = query[:cut].strip()
    else:
        if head is not None:
            owner, name = head.group(1), head.group(2)
            keep_owner = owner is not None and _clean_ddl_ident(owner) != schema.upper()
            header = f"{kind} {owner}.{name}" if keep_owner else f"{kind} {name}"
            body = header + body[head.end():]
        cut = _adopt_first_end(body, (_ADOPT_PLSQL_END_RE, _ADOPT_FILE_TAIL_RE))
        out = body[:cut].strip()
    first, sep, rest = out.partition("\n")
    first = _adopt_strip_owner(kind, schema, re.sub(r"[ \t]+", " ", first))
    return first + sep + rest + "\n"
