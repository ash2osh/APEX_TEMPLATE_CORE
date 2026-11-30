"""Target resolution, `release.json` loading and the SQL scanning checks.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .db_targets import ORACLE_IDENTIFIER, Target, TargetResolutionError, resolve_target
from .local_config import ConfigError, read_project_env
from .release_base import (
    BundleStep, CODE_MODES, PLSQL_CODE_TYPE_ANY_RE, ReleaseError, ReleaseUsageError, SCHEMA_VERSION, SECTION_DIRS,
    SHA256_RE, SQL_TOKEN_RE, SUPPORTED_OBJECT_TYPES, _DDL_IDENT_PART, _clean_ddl_ident, _parse_step_objects,
    _read_json_object, _resolve_section_file, _validate_slug,
)


def _resolve_env_file(repo_root: Path, environ: Mapping[str, str] | None) -> Path | None:
    if environ is not None:
        return None
    env_override = os.environ.get("PROJECT_ENV_FILE")
    return Path(env_override) if env_override else repo_root / ".env"


def _load_env(repo_root: Path, environ: Mapping[str, str] | None) -> dict[str, str]:
    if environ is not None:
        return dict(environ)
    env_override = os.environ.get("PROJECT_ENV_FILE")
    env_path = Path(env_override) if env_override else repo_root / ".env"
    if not env_path.is_file():
        raise ReleaseUsageError(f"configuration file not found: {env_path}")
    try:
        return read_project_env(env_path)
    except ConfigError as exc:
        raise ReleaseUsageError(str(exc)) from exc


def _resolve_schema_target(values: Mapping[str, str], environment: str, schema: str, *, operation: str = "migration") -> Target:
    try:
        return resolve_target(values, environment, operation, schema=schema)
    except TargetResolutionError as exc:
        raise ReleaseUsageError(str(exc)) from exc


# ASHARIF 2026-11-30: a bundle name written in release.json (after, supersedes, supersededBy) must be a valid slug
# and must not be this bundle. Whether the named bundle exists is checked by the cross-bundle gate.
def _checked_bundle_name(raw: Any, *, label: str, bundle_slug: str) -> str:
    if not isinstance(raw, str):
        raise ReleaseError(f"{label} must be a release slug string, got {raw!r}")
    try:
        name = _validate_slug(raw)
    except ReleaseUsageError as exc:
        raise ReleaseError(f"{label}: {exc}") from exc
    if name == bundle_slug:
        raise ReleaseError(f"{label} cannot name this bundle ({name})")
    return name


def _parse_supersede_ref(raw: Any, *, label: str, bundle_dir: Path, bundle_slug: str) -> tuple[str, str]:
    """(bundle, 02-code/<file>) from {"bundle": ..., "file": ...}; the file is normalised like the code entries."""
    if not isinstance(raw, dict):
        raise ReleaseError(f"{label} must be an object with 'bundle' and 'file'")
    name = _checked_bundle_name(raw.get("bundle"), label=f"{label}.bundle", bundle_slug=bundle_slug)
    raw_file = raw.get("file")
    if not isinstance(raw_file, str):
        raise ReleaseError(f"{label}.file must be a string path under 02-code/")
    rel, _path = _resolve_section_file(bundle_dir, "02-code", raw_file, require_on_disk=False)
    return name, rel


def _load_and_validate_manifest(
    bundle_dir: Path,
    expected_slug: str,
    *,
    manifest_override: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[BundleStep], list[str], list[int], list[str]]:
    manifest_path = bundle_dir / "release.json"
    if manifest_override is not None:
        manifest = manifest_override
        require_on_disk = False
    else:
        manifest = _read_json_object(manifest_path, f"releases/{expected_slug}/release.json")
        require_on_disk = True
    if type(manifest.get("schemaVersion")) is not int or manifest["schemaVersion"] != SCHEMA_VERSION:
        raise ReleaseError(f"release.json schemaVersion must be {SCHEMA_VERSION}")
    slug = manifest.get("slug")
    if not isinstance(slug, str) or slug != expected_slug:
        raise ReleaseError(f"release.json slug {slug!r} does not match directory {expected_slug!r}")
    status = manifest.get("status")
    # ASHARIF 2026-11-25: 'staged' is set by a successful staging run (see release_state.py).
    if status not in {"draft", "staged", "deployed"}:
        raise ReleaseError(f"release.json status must be 'draft', 'staged' or 'deployed', got {status!r}")

    declared_schemas: list[str] = []
    raw_schemas = manifest.get("schemas")
    if raw_schemas is not None:
        if not isinstance(raw_schemas, list):
            raise ReleaseError("release.json 'schemas' must be a list")
        for item in raw_schemas:
            if not isinstance(item, str) or ORACLE_IDENTIFIER.fullmatch(item) is None:
                raise ReleaseError(f"release.json contains invalid schema name: {item!r}")
            if item not in declared_schemas:
                declared_schemas.append(item)

    forbidden_patterns: list[str] = []
    raw_forbidden = manifest.get("forbiddenPatterns", [])
    if raw_forbidden is not None:
        if not isinstance(raw_forbidden, list):
            raise ReleaseError("release.json 'forbiddenPatterns' must be a list")
        for pat in raw_forbidden:
            if not isinstance(pat, str) or not pat.strip():
                raise ReleaseError("release.json 'forbiddenPatterns' entries must be non-empty strings")
            forbidden_patterns.append(pat.strip().upper())

    apps: list[int] = []
    raw_apps = manifest.get("apps", [])
    if raw_apps is not None:
        if not isinstance(raw_apps, list):
            raise ReleaseError("release.json 'apps' must be a list")
        for app_id in raw_apps:
            if isinstance(app_id, bool) or not isinstance(app_id, int) or app_id <= 0:
                raise ReleaseError(f"release.json 'apps' must contain positive integer IDs, got {app_id!r}")
            if app_id not in apps:
                apps.append(app_id)

    # ASHARIF 2026-11-30: optional bundle order (after). Unknown names are refused by the cross-bundle gate.
    raw_after = manifest.get("after")
    if raw_after is not None:
        if not isinstance(raw_after, list):
            raise ReleaseError("release.json 'after' must be a list of release slugs")
        seen_after: list[str] = []
        for item in raw_after:
            name = _checked_bundle_name(item, label="release.json 'after' entry", bundle_slug=expected_slug)
            if name in seen_after:
                raise ReleaseError(f"release.json 'after' lists {name!r} twice")
            seen_after.append(name)

    steps: list[BundleStep] = []
    inferred_schemas: list[str] = list(declared_schemas)
    seen_files: set[str] = set()

    for section, subdir in SECTION_DIRS:
        entries = manifest.get(section, [])
        if entries is None:
            entries = []
        if not isinstance(entries, list):
            raise ReleaseError(f"release.json '{section}' must be a list")
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise ReleaseError(f"release.json '{section}[{idx}]' must be an object")
            schema = entry.get("schema")
            if not isinstance(schema, str) or ORACLE_IDENTIFIER.fullmatch(schema) is None:
                raise ReleaseError(f"release.json '{section}[{idx}].schema' must be an uppercase Oracle identifier")
            raw_file = entry.get("file")
            rel_file, file_path = _resolve_section_file(bundle_dir, subdir, str(raw_file or ""), require_on_disk=require_on_disk)
            rel_key = rel_file.casefold()
            if rel_key in seen_files:
                raise ReleaseError(f"duplicate bundle file reference in release.json: {rel_file}")
            seen_files.add(rel_key)
            if section != "code" and ("supersedes" in entry or "supersededBy" in entry):
                raise ReleaseError(f"release.json '{section}[{idx}]': supersedes and supersededBy are allowed only on code entries")
            if section == "code":
                raw_type = entry.get("objectType")
                raw_name = entry.get("objectName")
                mode = entry.get("mode")
                if not isinstance(raw_type, str) or raw_type.upper() not in set(SUPPORTED_OBJECT_TYPES.values()):
                    supported = ", ".join(sorted(set(SUPPORTED_OBJECT_TYPES.values())))
                    raise ReleaseError(
                        f"release.json 'code[{idx}].objectType' is invalid: {raw_type!r}. A code entry is one of "
                        f"{supported}. Put GRANT statements after the closing '/' of the object's code file, "
                        'or in a 01-ddl file listed under "ddl".'
                    )
                if not isinstance(raw_name, str) or ORACLE_IDENTIFIER.fullmatch(raw_name) is None:
                    raise ReleaseError(f"release.json 'code[{idx}].objectName' is invalid: {raw_name!r}")
                if mode not in CODE_MODES:
                    raise ReleaseError(f"release.json 'code[{idx}].mode' must be new, replace, or patch")
                base_sha = entry.get("baseSha256")
                if mode == "patch":
                    if not isinstance(base_sha, str) or SHA256_RE.fullmatch(base_sha) is None:
                        raise ReleaseError(f"release.json 'code[{idx}]' mode 'patch' requires a 64-char hex baseSha256")
                elif base_sha is not None and (not isinstance(base_sha, str) or SHA256_RE.fullmatch(base_sha) is None):
                    raise ReleaseError(f"release.json 'code[{idx}].baseSha256' must be 64-char hex when present")
                # ASHARIF 2026-11-30: supersedes (one object or a list) and supersededBy (one object), shape only
                supersedes_raw = entry.get("supersedes")
                supersedes_refs: list[tuple[str, str]] = []
                if supersedes_raw is not None:
                    items = [supersedes_raw] if isinstance(supersedes_raw, dict) else supersedes_raw
                    if not isinstance(items, list) or not items:
                        raise ReleaseError(
                            f"release.json 'code[{idx}].supersedes' must be an object or a non-empty list of objects"
                        )
                    for item in items:
                        ref = _parse_supersede_ref(
                            item, label=f"release.json 'code[{idx}].supersedes'", bundle_dir=bundle_dir, bundle_slug=expected_slug
                        )
                        if ref in supersedes_refs:
                            raise ReleaseError(f"release.json 'code[{idx}].supersedes' lists {ref[0]}/{ref[1]} twice")
                        supersedes_refs.append(ref)
                superseded_by_raw = entry.get("supersededBy")
                superseded_by = None
                if superseded_by_raw is not None:
                    superseded_by = _parse_supersede_ref(
                        superseded_by_raw,
                        label=f"release.json 'code[{idx}].supersededBy'",
                        bundle_dir=bundle_dir,
                        bundle_slug=expected_slug,
                    )
                steps.append(BundleStep(
                    section=section,
                    schema=schema,
                    rel_file=rel_file,
                    path=file_path,
                    object_type=raw_type.upper(),
                    object_name=raw_name,
                    mode=mode,
                    base_sha256=base_sha,
                    supersedes=tuple(supersedes_refs),
                    superseded_by=superseded_by,
                ))
            else:
                step_objects: tuple[tuple[str, str], ...] = ()
                if section in {"ddl", "ords"} and "objects" in entry:
                    step_objects = _parse_step_objects(entry.get("objects"), label=f"release.json '{section}[{idx}].objects'")
                steps.append(BundleStep(
                    section=section,
                    schema=schema,
                    rel_file=rel_file,
                    path=file_path,
                    objects=step_objects,
                ))
            if schema not in inferred_schemas:
                inferred_schemas.append(schema)

    return manifest, steps, inferred_schemas, apps, forbidden_patterns


def _matches_pattern(candidate: str, pattern: str) -> bool:
    upper = candidate.upper()
    if any(ch in pattern for ch in "*?["):
        return fnmatch.fnmatchcase(upper, pattern)
    return upper.startswith(pattern)


_Q_QUOTE_PAIRS = {"[": "]", "{": "}", "(": ")", "<": ">"}
_START_DIRECTIVE_RE = re.compile(r"(?i)^START[ \t]+(?!(?:WITH\b|[,;)=:<>!+\-*/]))\S+")
_EXPLICIT_CREATE_OWNER_RE = re.compile(
    rf"(?is)\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:FORCE|NOFORCE|EDITIONABLE|NONEDITIONABLE)\s+)*"
    rf"(PACKAGE\s+BODY|TYPE\s+BODY|PACKAGE|TYPE|VIEW|TRIGGER|PROCEDURE|FUNCTION)\s+"
    rf"({_DDL_IDENT_PART})\s*\.\s*({_DDL_IDENT_PART})"
)


def _scan_sql_text(sql_text: str) -> tuple[tuple[int, str] | None, str]:
    """Scan SQL/PLSQL text outside comments and string literals.

    Returns (first_nested_directive, masked_sql) where first_nested_directive
    is (1-based line_no, preview) for @, @@, or START <file>, and masked_sql
    replaces comments and string literals with spaces while preserving newlines.
    """
    text = sql_text.replace("\r\n", "\n").replace("\r", "\n")
    n = len(text)
    i = 0
    line_no = 1
    state = "NORMAL"
    q_end = ""
    directive: tuple[int, str] | None = None
    out: list[str] = []
    at_line_start = True

    while i < n:
        ch = text[i]
        if state == "NORMAL":
            if at_line_start:
                if ch in " \t":
                    out.append(ch)
                    i += 1
                    continue
                at_line_start = False
                if ch != "\n" and not text.startswith("--", i) and not text.startswith("/*", i):
                    line_end = text.find("\n", i)
                    rest = text[i:] if line_end == -1 else text[i:line_end]
                    if directive is None:
                        if rest.startswith("@"):
                            directive = (line_no, rest.split()[0])
                        elif _START_DIRECTIVE_RE.match(rest):
                            directive = (line_no, rest.split(None, 1)[0] + " ...")
            if ch == "\n":
                out.append("\n")
                line_no += 1
                at_line_start = True
                i += 1
            elif text.startswith("--", i):
                state = "LINE_COMMENT"
                out.append("  ")
                i += 2
            elif text.startswith("/*", i):
                state = "BLOCK_COMMENT"
                out.append("  ")
                i += 2
            elif ch in ("q", "Q") and i + 2 < n and text[i + 1] == "'" and text[i + 2] != "\n":
                delim = text[i + 2]
                q_end = _Q_QUOTE_PAIRS.get(delim, delim) + "'"
                state = "Q_STRING"
                out.append("   ")
                i += 3
            elif ch == "'":
                state = "SQ_STRING"
                out.append(" ")
                i += 1
            elif ch == '"':
                state = "DQ_IDENT"
                out.append(ch)
                i += 1
            else:
                out.append(ch)
                i += 1
        elif state == "LINE_COMMENT":
            if ch == "\n":
                out.append("\n")
                line_no += 1
                at_line_start = True
                state = "NORMAL"
            else:
                out.append(" ")
            i += 1
        elif state == "BLOCK_COMMENT":
            if text.startswith("*/", i):
                out.append("  ")
                state = "NORMAL"
                i += 2
            else:
                if ch == "\n":
                    out.append("\n")
                    line_no += 1
                else:
                    out.append(" ")
                i += 1
        elif state == "SQ_STRING":
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    out.append("  ")
                    i += 2
                else:
                    out.append(" ")
                    state = "NORMAL"
                    i += 1
            else:
                if ch == "\n":
                    out.append("\n")
                    line_no += 1
                else:
                    out.append(" ")
                i += 1
        elif state == "Q_STRING":
            if text.startswith(q_end, i):
                out.append("  ")
                state = "NORMAL"
                i += 2
            else:
                if ch == "\n":
                    out.append("\n")
                    line_no += 1
                else:
                    out.append(" ")
                i += 1
        elif state == "DQ_IDENT":
            out.append(ch)
            if ch == '"':
                state = "NORMAL"
            elif ch == "\n":
                line_no += 1
            i += 1

    return directive, "".join(out)


def _find_explicit_create_owners(sql_text: str) -> list[tuple[str, str, str]]:
    _, masked = _scan_sql_text(sql_text)
    found: list[tuple[str, str, str]] = []
    for match in _EXPLICIT_CREATE_OWNER_RE.finditer(masked):
        obj_type = " ".join(match.group(1).upper().split())
        owner = _clean_ddl_ident(match.group(2))
        name = _clean_ddl_ident(match.group(3))
        if owner and name:
            found.append((obj_type, owner, name))
    return found


_PLSQL_UNIT_TYPES = frozenset({"PACKAGE", "PACKAGE BODY", "PROCEDURE", "FUNCTION", "TRIGGER", "TYPE", "TYPE BODY"})
_BLOCK_END_LINE_RE = re.compile(r'(?i)^\s*END(?:\s+[A-Za-z_"][A-Za-z0-9_$#".]*)?\s*;\s*\Z')
_PLSQL_BLOCK_OPEN_RE = re.compile(
    r"(?is)\b(?:BEGIN|DECLARE)\b"
    r"|\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:EDITIONABLE|NONEDITIONABLE)\s+)?"
    r"(?:PACKAGE|PROCEDURE|FUNCTION|TRIGGER|TYPE)\b"
)


def _check_block_terminators(step: BundleStep, masked_sql: str) -> None:
    """Refuse PL/SQL that is not closed by a '/' line.

    The apply driver concatenates every step into one SQLcl script. An unterminated
    block absorbs the next step's PROMPT marker and SQL, and CREATE OR REPLACE then
    stores the broken unit with only a compilation warning, so the damage happens
    before the step markers are checked. Checked on comment- and string-masked text.
    """
    lines = masked_sql.split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return
    slash_idx = next((idx for idx in range(len(lines) - 1, -1, -1) if lines[idx].strip() == "/"), None)
    open_segment = "\n".join(lines[(slash_idx + 1) if slash_idx is not None else 0 :])
    if _BLOCK_END_LINE_RE.match(lines[-1]) and _PLSQL_BLOCK_OPEN_RE.search(open_segment):
        raise ReleaseError(
            f"{step.rel_file} line {len(lines)}: PL/SQL block ends with END; but is not followed by a '/' line"
        )
    if step.section != "code" or step.object_type not in _PLSQL_UNIT_TYPES:
        return
    if slash_idx is None:
        raise ReleaseError(
            f"{step.rel_file}: {step.object_type} {step.object_name} must be terminated by a line containing only '/'"
        )
    tail = "\n".join(lines[slash_idx + 1 :]).strip()
    if tail and (not tail.endswith(";") or _PLSQL_BLOCK_OPEN_RE.search(tail)):
        raise ReleaseError(
            f"{step.rel_file} line {slash_idx + 2}: content after the closing '/' must be plain SQL statements "
            "ending with ';' (another PL/SQL unit needs its own '/' line)"
        )


# ASHARIF 2026-11-26: SQL*Plus / SQLcl lines that are not SQL statements and may follow the last statement.
_SQLCL_NON_SQL_RE = re.compile(
    r"(?i)^(?:PROMPT|REM|REMARK|WHENEVER)\b"
    r"|^SET\s+(?:DEFINE|SQLBLANKLINES|SERVEROUTPUT|ECHO|FEEDBACK|VERIFY|TIMING|SQLPROMPT|PAGESIZE|LINESIZE"
    r"|TRIMSPOOL|SQLFORMAT|SQLTERMINATOR|CONCAT|SCAN|HEADING|TERMOUT|SQLCASE|TAB|TRIMOUT|COLSEP|NULL|PAUSE|LONG)\b"
)


def _check_ddl_statement_terminated(step: BundleStep, masked_sql: str) -> None:
    """Refuse a 01-ddl file whose last SQL statement has no ';' or closing '/' line.

    The apply driver appends COMMIT; after every 01-ddl file. Without a terminator the COMMIT
    joins the last statement, so the file fails inside SQLcl instead of at preflight.
    Checked on comment- and string-masked text.
    """
    if step.section != "ddl":
        return
    candidates = [
        (number, line.strip())
        for number, line in enumerate(masked_sql.split("\n"), 1)
        if line.strip() and not _SQLCL_NON_SQL_RE.match(line.strip())
    ]
    if not candidates:
        return
    number, last = candidates[-1]
    if last == "/" or last.endswith(";"):
        return
    raise ReleaseError(
        f"{step.rel_file} line {number}: the last SQL statement is not terminated by ';' "
        "(the runner's COMMIT would join it; add the ';' or a '/' line)"
    )


def _check_bundle_contents(
    steps: Sequence[BundleStep],
    forbidden_patterns: Sequence[str],
    *,
    step_texts: Mapping[str, str] | None = None,
) -> None:
    for step in steps:
        if step_texts is not None:
            if step.rel_file not in step_texts:
                raise ReleaseError(f"missing commit-pinned content for {step.rel_file}")
            sql_text = step_texts[step.rel_file]
        else:
            try:
                sql_text = step.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise ReleaseError(f"cannot read {step.rel_file} as UTF-8: {exc}") from exc
        if PLSQL_CODE_TYPE_ANY_RE.search(sql_text):
            raise ReleaseError(
                f"{step.rel_file} contains ALTER SESSION SET PLSQL_CODE_TYPE = INTERPRETED; "
                "strip it (or re-collect) so ADB non-ADMIN logins do not fail with ORA-01031"
            )
        nested, masked = _scan_sql_text(sql_text)
        if nested is not None:
            line_no, preview = nested
            raise ReleaseError(
                f"{step.rel_file} line {line_no}: nested SQLcl script-loading directive ({preview}) "
                "is not allowed in release bundles"
            )
        _check_block_terminators(step, masked)
        _check_ddl_statement_terminated(step, masked)
        if forbidden_patterns:
            name_candidates = [step.rel_file, step.path.name]
            if step.object_name:
                name_candidates.append(step.object_name)
            for pattern in forbidden_patterns:
                for cand in name_candidates:
                    if _matches_pattern(cand, pattern):
                        raise ReleaseError(f"forbidden pattern {pattern!r} matched {cand!r} in {step.rel_file}")
                for token in SQL_TOKEN_RE.findall(sql_text):
                    if _matches_pattern(token, pattern):
                        raise ReleaseError(f"forbidden pattern {pattern!r} matched SQL identifier {token!r} in {step.rel_file}")


def _step_text(step: BundleStep, step_texts: Mapping[str, str] | None) -> str:
    if step_texts is not None:
        if step.rel_file not in step_texts:
            raise ReleaseError(f"missing commit-pinned content for {step.rel_file}")
        return step_texts[step.rel_file]
    return step.path.read_text(encoding="utf-8")
