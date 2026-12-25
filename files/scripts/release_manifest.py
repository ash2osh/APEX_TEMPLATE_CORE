"""Target resolution, `release.json` loading and the SQL scanning checks.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from .db_targets import ORACLE_IDENTIFIER, Target, TargetResolutionError, resolve_target
from .local_config import ConfigError, read_project_env
from .release_fields import check_fields
from .release_base import (
    BundleStep, CODE_MODES, PLSQL_CODE_TYPE_ANY_RE, ReleaseError, ReleaseUsageError, SCHEMA_VERSION, SECTION_DIRS,
    SHA256_RE, SQL_TOKEN_RE, SUPPORTED_OBJECT_TYPES, _DDL_IDENT_PART, _clean_ddl_ident, _parse_step_objects,
    _is_reparse_or_symlink, _read_json_object, _resolve_section_file, _validate_slug,
)
from .release_includes import MARK, expand, included_files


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


def sqlcl_unrestricted(values: Mapping[str, str]) -> bool:
    """SQLCL_RESTRICTED=0 in .env: SQLcl runs release files without -R 3, and they may include other files."""
    return str(values.get("SQLCL_RESTRICTED", "1")) == "0"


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
    if not isinstance(status, str) or status not in {"draft", "staged", "deployed"}:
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
                if not isinstance(mode, str) or mode not in CODE_MODES:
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

    check_fields(manifest, inferred_schemas)
    return manifest, steps, inferred_schemas, apps, forbidden_patterns


def _matches_pattern(candidate: str, pattern: str) -> bool:
    upper = candidate.upper()
    if any(ch in pattern for ch in "*?["):
        return fnmatch.fnmatchcase(upper, pattern)
    return upper.startswith(pattern)


_Q_QUOTE_PAIRS = {"[": "]", "{": "}", "(": ")", "<": ">"}
_START_DIRECTIVE_RE = re.compile(r"(?i)^STA(?:R|RT)?[ \t]+(?!(?:WITH\b|[,;)=:<>!+\-*/]))\S+")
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
    command_lines: set[int] | None = None

    def starts_command(number: int) -> bool:
        """Whether SQLcl starts a new command on this line, so it is not inside an open statement or block."""
        nonlocal command_lines
        if command_lines is None:
            try:
                segments = _split_sqlcl_script("release file", text)
            except ReleaseError:
                return True  # fail closed; _check_sqlcl_commands refuses the file under its own name
            command_lines = {line for kind, line, _, _ in segments if kind == "command"}
        return number in command_lines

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
                        elif _START_DIRECTIVE_RE.match(rest) and (
                            # STA and STAR are also ordinary names, such as a column called "star".
                            rest.split(None, 1)[0].upper() == "START" or starts_command(line_no)
                        ):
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
    r"(?i)^(?:PRO(?:M(?:PT?)?)?|REM|REMARK|WHENEVER|SHOW?\s+ERR(?:ORS)?)\b"
    r"|^SET\s+(?:DEFINE|SQLBLANKLINES|SERVEROUTPUT|ECHO|FEEDBACK|VERIFY|TIMING|SQLPROMPT|PAGESIZE|LINESIZE"
    r"|TRIMSPOOL|SQLFORMAT|ENCODING|SQLTERMINATOR|CONCAT|SCAN|HEADING|TERMOUT|SQLCASE|TAB|TRIMOUT|COLSEP|NULL|PAUSE|LONG)\b"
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


# ASHARIF 2026-12-01: what a release file may do. SQLcl splits a script into commands, SQL statements and PL/SQL
# blocks, and these rules follow SQLcl 26.3: a ';' ends a SQL statement anywhere on a line and the rest of the line is
# a new command; a command line is not read for quotes or comments; a '.' or '/' line ends a buffer; FORCE or NOFORCE
# before a unit makes SQLcl end it at ';'. Anything that is not listed here is refused.
_PLSQL_HEAD_RE = re.compile(
    r"(?:BEGIN|DECLARE)\b|<<|WITH (?:FUNCTION|PROCEDURE)\b"
    r"|CREATE(?: OR REPLACE)?(?: AND (?:RESOLVE|COMPILE)(?: NOFORCE)?)?(?: EDITIONABLE| NONEDITIONABLE)?"
    r" (?:MLE MODULE|PACKAGE|PROCEDURE|FUNCTION|TRIGGER|TYPE|LIBRARY|JAVA)\b"
)
_SQL_HEAD_RE = re.compile(
    r"\(|(?:SELECT|WITH|INSERT|UPDATE|DELETE|MERGE|CREATE|ALTER|DROP|GRANT|REVOKE|COMMENT|TRUNCATE|RENAME|COMMIT"
    r"|ROLLBACK|SAVEPOINT|LOCK|CALL|EXPLAIN|ANALYZE|AUDIT|NOAUDIT|ASSOCIATE|DISASSOCIATE|PURGE|FLASHBACK"
    r"|ADMINISTER|SET (?:TRANSACTION|ROLE|CONSTRAINTS?))\b"
)
_ALLOWED_COMMAND_RE = re.compile(
    r"(?i)(?:"
    r"(?:PRO(?:M(?:PT?)?)?|REM(?:ARK)?)(?:\s.*)?"
    r"|(?:"
    r"SHOW?\s+ERR(?:ORS)?(?:\s[^;]*)?"
    r"|WHENEVER\s+(?:SQLERROR|OSERROR)\s+EXIT\s+(?:FAILURE|SQL\.SQLCODE)(?:\s+ROLLBACK)?"
    r"|SET\s+(?:"
    r"(?:DEF(?:INE)?|SCAN)\s+OFF"
    r"|SQLBL(?:ANKLINES)?\s+ON"
    r"|SERVEROUT(?:PUT)?\s+(?:ON|OFF)(?:\s+SIZE\s+(?:UNL(?:IMITED)?|\d+))?(?:\s+FOR(?:MAT)?\s+\w+)?"
    r"|(?:ECHO|FEED(?:BACK)?|VER(?:IFY)?|TIMI(?:NG)?|TIME|TERM(?:OUT)?|HEA(?:DING)?|TRIMS(?:POOL)?|TRIM(?:OUT)?|TAB)"
    r"\s+(?:ON|OFF)"
    r"|(?:PAGES(?:IZE)?|LIN(?:ESIZE)?|LONG|LONGC(?:HUNKSIZE)?|FEED(?:BACK)?)\s+\d+"
    r"|SQLFORMAT(?:\s+\w+)?"
    r"|ENCODING\s+[\w-]+"
    r"))\s*;?(?:\s*--.*)?"
    r")"
)
# SQLcl's restricted mode leaves CONNECT and SCRIPT available, so they are refused on sight, wherever the line is.
_CONNECT_OR_SCRIPT_RE = re.compile(
    r"(?im)(?:^|;|\*/)[ \t]*(?:conn(?:e(?:c(?:t)?)?)?[ \t]+(?!by\b)(?:-|/(?!\*)|[^\s;,()'=:]*[/@])"
    r"|script(?:[ \t]*$|[ \t]+\S+\.js\b))"
)
_HEAD_TOKEN_RE = re.compile(r"<<|\(|[A-Za-z_][A-Za-z0-9_$#]*")
_VERIFY_HEAD_RE = re.compile(r"\(|(?:SELECT|WITH|BEGIN|DECLARE)\b|<<")
# In the masked text a string that begins like a query reads 'Q' and any other string 'S'.
_QUERY_STRING_RE = re.compile(r"(?is)(?:q'.|')\s*(?:SELECT|WITH)\b")
_VERIFY_DYNAMIC_RE = re.compile(
    r"(?i)\bEXECUTE\s+IMMEDIATE\b(?![\s(]*(?:N\s*)?'Q')"
    r"""|\bDBMS_SQL"?\s*\.\s*"?EXECUTE\w*|\bEXEC_DDL_STATEMENT\b"""
)
_TRANSACTION_END_RE = re.compile(
    r'(?i)(?<![\w$#."])(?:COMMIT|ROLLBACK)(?![\w$#"])|\bDBMS_TRANSACTION"?\s*\.\s*"?(?:COMMIT|ROLLBACK)\w*'
)
# A quoted name in upper case is the same object as the bare name, so the 04-verify rules have to see it.
_SAME_AS_BARE_NAME_RE = re.compile(r'"[A-Z][A-Z0-9_$#]*"')
# What `release run` reads in the SQLcl output to tell how far a session got.
_RUNNER_MARKER_RE = re.compile(r"RELEASE_(?:STEP|VERIFY)_(?:START|END):|RELEASE_(?:VERIFY_OK|BATCH_APPLIED)(?!\w)")


def _skip_comment_or_quoted(rel_file: str, text: str, start: int) -> int | None:
    """The offset after the comment, string or quoted name that begins at `start`, or None when none does."""
    if text.startswith("--", start):
        end = text.find("\n", start)
        return len(text) if end < 0 else end
    closing = None
    body = start
    if text.startswith("/*", start):
        closing, body = "*/", start + 2
    elif text[start] in "qQ" and text.startswith("'", start + 1) and start + 2 < len(text):
        before = text[max(start - 2, 0):start]
        word = re.search(r"[\w$#]*\Z", before).group(0)
        if word and word not in ("n", "N"):
            raise ReleaseError(
                f"{rel_file} line {text.count(chr(10), 0, start) + 1}: put a space before this quoted string; "
                "SQLcl and the release check could read it differently"
            )
        delimiter = text[start + 2]
        closing, body = _Q_QUOTE_PAIRS.get(delimiter, delimiter) + "'", start + 3
    elif text[start] in "'\"":
        closing, body = text[start], start + 1
    if closing is None:
        return None
    # A doubled quote inside a string reads as two adjacent strings, which masks the same text.
    end = text.find(closing, body)
    if end < 0:
        raise ReleaseError(
            f"{rel_file} line {text.count(chr(10), 0, start) + 1}: a comment or quoted text is never closed"
        )
    return end + len(closing)


def _statement_head(rel_file: str, text: str, start: int) -> str:
    """The first words of the statement at `start`, upper-cased, comments left out."""
    words: list[str] = []
    index = start
    while index < len(text) and len(words) < 9:
        if text[index].isspace():
            index += 1
        elif text.startswith(("--", "/*"), index):
            index = _skip_comment_or_quoted(rel_file, text, index)
        else:
            token = _HEAD_TOKEN_RE.match(text, index)
            if token is None:
                break
            words.append(token.group(0).upper())
            index = token.end()
    return " ".join(words)


def _split_sqlcl_script(rel_file: str, sql_text: str) -> list[tuple[str, int, str, str]]:
    """(kind, line, head, text) for each command, SQL statement and PL/SQL block, as SQLcl splits a script.

    `kind` is "command" (text is the whole line), "sql" or "plsql" (text has comments and quoted text removed).
    """
    text = sql_text.replace("\r\n", "\n").replace("\r", "\n")
    segments: list[tuple[str, int, str, str]] = []
    index = 0
    while index < len(text):
        if text[index].isspace():
            index += 1
            continue
        if text.startswith(("--", "/*"), index):
            index = _skip_comment_or_quoted(rel_file, text, index)
            continue
        end_of_line = text.find("\n", index)
        end_of_line = len(text) if end_of_line < 0 else end_of_line
        rest = text[index:end_of_line].strip()
        if rest in ("/", "."):
            index = end_of_line
            continue
        line = text.count("\n", 0, index) + 1
        head = _statement_head(rel_file, text, index)
        # SQLcl starts a statement only when its first word stands alone; "commit/*" or "select(" is a command line.
        word = _HEAD_TOKEN_RE.match(text, index)
        glued = (
            word is not None and word.group(0) not in ("(", "<<")
            and re.match(r"\s|;|--|\Z", text[word.end():word.end() + 2]) is None
        )
        if not glued and _PLSQL_HEAD_RE.match(head):
            kind = "plsql"
        elif not glued and _SQL_HEAD_RE.match(head):
            kind = "sql"
        else:
            command = latest = rest
            # SQLcl joins the next line to any command line that ends with '-', and so on while each joined line does.
            while latest.endswith("-") and end_of_line < len(text):
                start = end_of_line + 1
                end_of_line = text.find("\n", start)
                end_of_line = len(text) if end_of_line < 0 else end_of_line
                latest = text[start:end_of_line].strip()
                command = f"{command[:-1]} {latest}".strip()
            segments.append(("command", line, head, command))
            index = end_of_line
            continue
        masked: list[str] = []
        while index < len(text):
            if text[index] == "\n":
                following = text.find("\n", index + 1)
                following = len(text) if following < 0 else following
                next_line = text[index + 1:following].strip()
                if next_line in ("/", "."):
                    index = following
                    break
                if next_line.startswith(("#", "@")):
                    raise ReleaseError(
                        f"{rel_file} line {text.count(chr(10), 0, index) + 2}: '{next_line[:40]}' runs a SQLcl "
                        "command from inside a statement and is not allowed in a release bundle"
                    )
                masked.append("\n")
                index += 1
                continue
            skipped = _skip_comment_or_quoted(rel_file, text, index)
            if skipped is not None:
                quoted = text[index:skipped]
                if quoted.startswith(("'", "q'", "Q'")):
                    stand_in = " 'Q' " if _QUERY_STRING_RE.match(quoted) else " 'S' "
                elif _SAME_AS_BARE_NAME_RE.fullmatch(quoted):
                    stand_in = quoted
                else:
                    stand_in = " "
                masked.append(stand_in + "\n" * quoted.count("\n"))
                index = skipped
                continue
            if kind == "sql" and text[index] == ";":
                index += 1
                break
            masked.append(text[index])
            index += 1
        segments.append((kind, line, head, "".join(masked)))
    return segments


def _check_sqlcl_commands(step: BundleStep, sql_text: str) -> None:
    """Refuse SQLcl commands that could leave the confirmed session or hide a failure; keep 04-verify read-only.

    The target is verified once per session, so a file must not connect elsewhere, run host commands or scripts,
    exit, continue after an error or change how SQLcl splits the script.
    """
    unix_text = sql_text.replace("\r\n", "\n").replace("\r", "\n")
    forced = _CONNECT_OR_SCRIPT_RE.search(unix_text)
    if forced is not None:
        start = forced.start(0)
        shown = unix_text[unix_text.rfind("\n", 0, start) + 1:].split("\n", 1)[0].strip()
        raise ReleaseError(
            f"{step.rel_file} line {unix_text.count(chr(10), 0, start) + 1}: '{shown[:60]}' is not allowed in a "
            "release bundle (SQLcl CONNECT and SCRIPT; a line that starts this way is refused even inside a string "
            "or comment, so reword it)"
        )
    marker = _RUNNER_MARKER_RE.search(unix_text)
    if marker is not None:
        raise ReleaseError(
            f"{step.rel_file} line {unix_text.count(chr(10), 0, marker.start()) + 1}: '{marker.group(0)}' is a "
            "progress marker of the release runner and may not appear in a release file"
        )
    for kind, line, head, text in _split_sqlcl_script(step.rel_file, sql_text):
        if kind == "command":
            if _ALLOWED_COMMAND_RE.fullmatch(text) is None:
                raise ReleaseError(
                    f"{step.rel_file} line {line}: '{text[:60]}' is not allowed in a release bundle. Besides SQL and "
                    "PL/SQL a file may hold PROMPT, REM, SHOW ERRORS, WHENEVER ... EXIT FAILURE and single SET "
                    "options such as SET DEFINE OFF; connecting, host commands, scripts, EXIT, SPOOL, EXEC and "
                    "WHENEVER ... CONTINUE are refused"
                )
            continue
        if step.section != "verify":
            continue
        if _VERIFY_HEAD_RE.match(head) is None:
            raise ReleaseError(
                f"{step.rel_file} line {line}: 04-verify is read-only; only SELECT, WITH and PL/SQL blocks are allowed"
            )
        dynamic = _VERIFY_DYNAMIC_RE.search(text)
        if dynamic is not None:
            raise ReleaseError(
                f"{step.rel_file} line {line + text.count(chr(10), 0, dynamic.start())}: 04-verify is read-only; "
                "dynamic SQL must be a query written as a literal that starts with SELECT or WITH "
                f"(found {' '.join(dynamic.group(0).split()).upper()})"
            )
        ending = _TRANSACTION_END_RE.search(text) if kind == "plsql" else None
        if ending is not None:
            raise ReleaseError(
                f"{step.rel_file} line {line + text.count(chr(10), 0, ending.start())}: 04-verify is read-only; "
                f"{ending.group(0).upper()} ends the read-only transaction"
            )


def _check_bundle_contents(
    steps: Sequence[BundleStep],
    forbidden_patterns: Sequence[str],
    *,
    step_texts: Mapping[str, str] | None = None,
    includes_allowed: bool = False,
) -> None:
    """Refuse a bundle whose files break the rules; includes_allowed is SQLCL_RESTRICTED=0."""
    for step in steps:
        sql_text = _step_text(step, step_texts)
        included = included_files(sql_text)
        if included and not includes_allowed:
            line_no = sql_text.split("\n").index(MARK + included[0]) + 1
            raise ReleaseError(_nested_script_message(step.rel_file, line_no, f"@ {included[0]}"))
        try:
            _check_step_contents(step, sql_text, forbidden_patterns, pinned=step_texts is not None, includes_allowed=includes_allowed)
        except ReleaseError as exc:
            if included:
                raise ReleaseError(f"{exc} (line numbers count the text of the included files: {', '.join(included)})") from None
            raise


def _nested_script_message(rel_file: str, line_no: int, preview: str) -> str:
    return (
        f"{rel_file} line {line_no}: nested SQLcl script-loading directive ({preview}) "
        "is not allowed in release bundles while SQLcl runs restricted; SQLCL_RESTRICTED=0 in .env allows it"
    )


def _check_step_contents(
    step: BundleStep, sql_text: str, forbidden_patterns: Sequence[str], *, pinned: bool, includes_allowed: bool,
) -> None:
    if sql_text.startswith("\ufeff"):
        raise ReleaseError(f"{step.rel_file} starts with a byte order mark (BOM); save the file as UTF-8 without BOM")
    if PLSQL_CODE_TYPE_ANY_RE.search(sql_text):
        raise ReleaseError(
            f"{step.rel_file} contains ALTER SESSION SET PLSQL_CODE_TYPE = INTERPRETED; "
            "strip it (or re-collect) so ADB non-ADMIN logins do not fail with ORA-01031"
        )
    nested, masked = _scan_sql_text(sql_text)
    if nested is not None:
        line_no, preview = nested
        if not includes_allowed:
            raise ReleaseError(_nested_script_message(step.rel_file, line_no, preview))
        if pinned:
            raise ReleaseError(
                f"{step.rel_file} line {line_no}: the file of {preview} cannot be included from the release commit; "
                "commit it inside the release folder and run `release check` on staging"
            )
        _expand_step(step, _read_step_file(step))  # raises with the reason
        raise ReleaseError(f"{step.rel_file} line {line_no}: {preview} cannot be included here")
    _check_sqlcl_commands(step, sql_text)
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
    text = _read_step_file(step)
    try:
        return _expand_step(step, text)
    except ReleaseError:
        return text  # _check_bundle_contents refuses the line that is left, with the reason


def _expand_step(step: BundleStep, text: str) -> str:
    """The text of a release file with the files it includes, read from its release folder."""
    bundle_dir = step.path.parents[len(PurePosixPath(step.rel_file).parts) - 1]

    def read(rel_file: str) -> str | None:
        path = bundle_dir
        for part in PurePosixPath(rel_file).parts:
            path = path / part
            if _is_reparse_or_symlink(path):
                return None
        return _read_step_file(BundleStep(step.section, step.schema, rel_file, path)) if path.is_file() else None

    return expand(step.rel_file, text, read)


def _read_step_file(step: BundleStep) -> str:
    try:
        return step.path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        # The decoder of read_text counts from the start of a chunk, so look for the byte in the whole file.
        raw = step.path.read_bytes()
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            line = raw.count(b"\n", 0, exc.start) + 1
            raise ReleaseError(
                f"cannot read {step.rel_file} as UTF-8: line {line} holds byte 0x{raw[exc.start]:02x}; "
                "save the file as UTF-8 without BOM"
            ) from None
        raise
    except OSError as exc:
        raise ReleaseError(f"cannot read {step.rel_file}: {exc}") from exc
