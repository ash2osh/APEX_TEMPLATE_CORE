"""Identity checks and the SQLcl driver and session runners of `release`.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from .db_targets import Target, looks_like_production_identity
from .sqlcl_session import SQLCL_ERROR_RE, SqlclError, SqlclTimeout, driver_epilogue
from .release_base import (
    BundleStep, ReleaseError, _DDL_IDENT_PART, _SQL_COMMENT_OR_STRING_RE, _TRIGGER_DISABLE_TAIL_RE, _TRIGGER_ENABLE_TAIL_RE, _clean_ddl_ident,
    _sql_literal, _utc_stamp,
)
from .release_source import strip_plsql_code_type


def _extract_framed_json(output: str, marker: str) -> dict[str, Any]:
    begin = f"RELEASE_{marker}_BEGIN"
    end = f"RELEASE_{marker}_END"
    verified = f"RELEASE_{marker}_VERIFIED"
    # Split at line feeds only: splitlines() also breaks at U+0085, U+2028 and others, and the join below would lose them.
    lines = output.replace("\r\n", "\n").split("\n")
    try:
        start = lines.index(begin)
        finish = lines.index(end, start + 1)
    except ValueError as exc:
        raise ReleaseError(f"SQLcl output missing {begin}/{end} frame") from exc
    if verified not in lines[finish + 1 :]:
        raise ReleaseError(f"SQLcl output missing {verified} completion sentinel")
    raw_json = "".join(lines[start + 1 : finish])
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ReleaseError(f"SQLcl output {marker} JSON is malformed: {exc.msg}") from exc
    if not isinstance(payload, dict):
        raise ReleaseError(f"SQLcl output {marker} payload must be a JSON object")
    return payload


def _verify_live_identity(identity: Mapping[str, Any], target: Target) -> dict[str, str]:
    fields = ("session_user", "current_schema", "db_name", "db_unique_name", "service_name", "con_name")
    observed = {k: str(identity.get(k, "")).strip() for k in fields}
    if not observed["session_user"] or not observed["db_unique_name"]:
        raise ReleaseError("live target identity is incomplete (missing session_user or db_unique_name)")
    if observed["session_user"].upper() != target.expected_user:
        raise ReleaseError(
            f"target {target.environment} expected session user {target.expected_user}, "
            f"observed {observed['session_user']}"
        )
    if observed["current_schema"].upper() != target.schema:
        raise ReleaseError(
            f"target {target.environment} expected current schema {target.schema}, "
            f"observed {observed['current_schema']}"
        )
    if target.environment != "prod" and looks_like_production_identity(
        observed["db_name"], observed["db_unique_name"], observed["service_name"]
    ):
        raise ReleaseError(
            f"observed database identity ({observed['db_unique_name']}) resembles production "
            f"but --env is {target.environment}"
        )
    return observed


def _assert_matching_session_identity(
    observed: Mapping[str, str],
    expected: Mapping[str, str],
    *,
    schema: str,
    phase: str,
    confirm_target: str | None = None,
) -> None:
    for key, label in (
        ("db_unique_name", "DB_UNIQUE_NAME"),
        ("con_name", "CON_NAME"),
        ("session_user", "USER"),
        ("current_schema", "CURRENT_SCHEMA"),
    ):
        obs_val = str(observed.get(key, "")).strip()
        exp_val = str(expected.get(key, "")).strip()
        if obs_val.upper() != exp_val.upper():
            raise ReleaseError(
                f"Target {label} mismatch in {phase} session for schema {schema} "
                f"(expected {exp_val!r}, observed {obs_val!r})"
            )
    if confirm_target is not None:
        obs_db = str(observed.get("db_unique_name", "")).strip()
        if obs_db.casefold() != confirm_target.strip().casefold():
            raise ReleaseError(
                f"--confirm-target {confirm_target!r} does not match {phase} session DB_UNIQUE_NAME "
                f"{obs_db!r} for schema {schema}"
            )


def _plsql_emit_clob_lines(var_name: str, marker: str) -> list[str]:
    return [
        f"  DBMS_OUTPUT.PUT_LINE('RELEASE_{marker}_BEGIN');",
        "  DECLARE",
        "    l_offset PLS_INTEGER := 1;",
        "    l_chunk  VARCHAR2(32767);",
        "  BEGIN",
        f"    WHILE l_offset <= DBMS_LOB.GETLENGTH({var_name}) LOOP",
        f"      l_chunk := DBMS_LOB.SUBSTR({var_name}, 8000, l_offset);",
        "      DBMS_OUTPUT.PUT_LINE(l_chunk);",
        "      l_offset := l_offset + LENGTH2(l_chunk);",
        "    END LOOP;",
        "  END;",
        f"  DBMS_OUTPUT.PUT_LINE('RELEASE_{marker}_END');",
        f"  DBMS_OUTPUT.PUT_LINE('RELEASE_{marker}_VERIFIED');",
    ]


def _plsql_identity_lines(obj_var: str = "l_id") -> list[str]:
    return [
        f"  {obj_var}.put('session_user', SYS_CONTEXT('USERENV', 'SESSION_USER'));",
        f"  {obj_var}.put('current_schema', SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'));",
        f"  {obj_var}.put('db_name', SYS_CONTEXT('USERENV', 'DB_NAME'));",
        f"  {obj_var}.put('db_unique_name', SYS_CONTEXT('USERENV', 'DB_UNIQUE_NAME'));",
        f"  {obj_var}.put('service_name', NVL(SYS_CONTEXT('USERENV', 'SERVICE_NAME'), '<NO_SERVICE>'));",
        f"  {obj_var}.put('con_name', NVL(SYS_CONTEXT('USERENV', 'CON_NAME'), 'NON-CDB'));",
    ]


def _plsql_read_source_lines(owner: str, object_type: str, name: str, clob_var: str) -> list[str]:
    """Read one object's ALL_SOURCE text into clob_var; needs l_bytes, l_piece, l_dest, l_from, l_lang and l_warn.

    ASHARIF 2026-12-24: a line over 4,000 bytes comes back in pieces cut at byte 4,000, also inside a character. Joined
    as text, both halves become U+FFFD and staging then stores them, so the pieces are joined as bytes.
    """
    return [
        "  DBMS_LOB.CREATETEMPORARY(l_bytes, TRUE);",
        "  FOR r IN (SELECT text FROM ALL_SOURCE",
        f"             WHERE OWNER = {owner} AND TYPE = {object_type} AND NAME = {name}",
        "             ORDER BY line) LOOP",
        "    IF r.text IS NOT NULL THEN",
        "      l_piece := UTL_RAW.CAST_TO_RAW(r.text);",
        "      DBMS_LOB.WRITEAPPEND(l_bytes, UTL_RAW.LENGTH(l_piece), l_piece);",
        "    END IF;",
        "  END LOOP;",
        "  IF DBMS_LOB.GETLENGTH(l_bytes) > 0 THEN",
        "    l_dest := 1; l_from := 1; l_lang := DBMS_LOB.DEFAULT_LANG_CTX;",
        f"    DBMS_LOB.CONVERTTOCLOB({clob_var}, l_bytes, DBMS_LOB.LOBMAXSIZE, l_dest, l_from, DBMS_LOB.DEFAULT_CSID, l_lang, l_warn);",
        "  END IF;",
        "  DBMS_LOB.FREETEMPORARY(l_bytes);",
    ]


_PLSQL_SOURCE_LINE_VARS = [
    "  l_bytes   BLOB;",
    "  l_piece   RAW(32767);",
    "  l_dest    INTEGER;",
    "  l_from    INTEGER;",
    "  l_lang    INTEGER;",
    "  l_warn    INTEGER;",
]


def _render_fetch_objects_driver(
    target: Target,
    items: Sequence[tuple[str, str]],
    *,
    include_ddl: bool = False,
    source_items: Collection[tuple[str, str]] | None = None,
) -> str:
    """Render a read-only SQLcl driver fetching identity, ALL_OBJECTS existence, and source/DDL."""
    lines = [
        "SET ECHO OFF",
        "SET FEEDBACK OFF",
        "SET HEADING OFF",
        "SET VERIFY OFF",
        "SET SERVEROUTPUT ON SIZE UNLIMITED",
        "WHENEVER SQLERROR EXIT FAILURE ROLLBACK",
        "WHENEVER OSERROR EXIT FAILURE ROLLBACK",
    ]
    if target.acts_as_other_schema:
        lines.append(f"ALTER SESSION SET CURRENT_SCHEMA = {target.schema};")
    lines.extend([
        "SET TRANSACTION READ ONLY;",
        "DECLARE",
        "  l_payload JSON_OBJECT_T := JSON_OBJECT_T();",
        "  l_id      JSON_OBJECT_T := JSON_OBJECT_T();",
        "  l_items   JSON_ARRAY_T  := JSON_ARRAY_T();",
        "  l_item    JSON_OBJECT_T;",
        "  l_src     CLOB;",
        "  l_ddl     CLOB;",
        "  l_exists  NUMBER;",
        "  l_out     CLOB;",
        *_PLSQL_SOURCE_LINE_VARS,
        "BEGIN",
        "  DBMS_OUTPUT.ENABLE(NULL);",
        *_plsql_identity_lines("l_id"),
        "  l_payload.put('identity', l_id);",
    ])
    for object_type, object_name in items:
        q_schema = _sql_literal(target.schema)
        q_type = _sql_literal(object_type)
        q_name = _sql_literal(object_name)
        meta_type = object_type.replace(" ", "_")
        q_meta_type = _sql_literal(meta_type)
        want_source = source_items is None or (object_type, object_name) in source_items
        lines.extend([
            "  l_item := JSON_OBJECT_T();",
            f"  l_item.put('objectType', {q_type});",
            f"  l_item.put('objectName', {q_name});",
            "  SELECT COUNT(*) INTO l_exists FROM ALL_OBJECTS",
            f"   WHERE OWNER = {q_schema} AND OBJECT_TYPE = {q_type} AND OBJECT_NAME = {q_name};",
            "  l_item.put('exists', l_exists > 0);",
        ])
        if want_source:
            lines.extend([
                "  l_src := EMPTY_CLOB();",
                "  DBMS_LOB.CREATETEMPORARY(l_src, TRUE);",
                *_plsql_read_source_lines(q_schema, q_type, q_name, "l_src"),
                "  l_item.put('source', l_src);",
                "  DBMS_LOB.FREETEMPORARY(l_src);",
            ])
            if include_ddl or object_type in {"VIEW", "TRIGGER"}:
                lines.extend([
                    "  IF l_exists > 0 THEN",
                    "    BEGIN",
                    "      DBMS_METADATA.SET_TRANSFORM_PARAM(DBMS_METADATA.SESSION_TRANSFORM, 'SQLTERMINATOR', TRUE);",
                    f"      l_ddl := DBMS_METADATA.GET_DDL({q_meta_type}, {q_name}, {q_schema});",
                    "      l_item.put('ddl', l_ddl);",
                    "    EXCEPTION WHEN OTHERS THEN",
                    "      l_item.put('ddlError', SQLERRM);",
                    "    END;",
                    "  END IF;",
                ])
        lines.append("  l_items.append(l_item);")
    lines.extend([
        "  l_payload.put('objects', l_items);",
        "  l_out := l_payload.to_clob();",
        *_plsql_emit_clob_lines("l_out", "FETCH"),
        "END;",
        "/",
        driver_epilogue(False),
        "",
    ])
    return "\n".join(lines)


def _sqlcl_child_env(values: Mapping[str, str] | None) -> dict[str, str] | None:
    if not values:
        return None
    env = dict(os.environ)
    env.pop("SQLCL_RESTRICTED", None)  # only .env may switch the restriction off, never an inherited variable
    for key in ("SQLCL_RESTRICTED", "SQLCL_PERSISTENT_SESSIONS", "SQLCL_POOL_MAX_READERS", "MIGRATION_APPLY_TIMEOUT_SECONDS", "MIGRATION_CHECK_TIMEOUT_SECONDS"):
        if key in values:
            env[key] = str(values[key])
    return env


def _preserve_sqlcl_failure_log(run_dir: Path, exc: BaseException) -> tuple[Path | None, str]:
    """Copy sqlcl-output.log out of TemporaryDirectory and extract key error lines."""
    log_src = run_dir / "sqlcl-output.log"
    output = getattr(exc, "output", None)
    if not isinstance(output, str) and log_src.is_file():
        output = log_src.read_text(encoding="utf-8", errors="replace")
    output_text = output if isinstance(output, str) else ""

    saved_log: Path | None = None
    # Run folders sit at different depths under scratch/ (for example
    # scratch/release-run-*/preflight/preflight-<schema>), so find the nearest scratch/.
    scratch_root = next((parent for parent in run_dir.parents if parent.name == "scratch"), None)
    if scratch_root is not None and (log_src.is_file() or output_text):
        logs_dir = scratch_root / "release-logs"
        logs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        saved_log = logs_dir / f"{_utc_stamp()}-{run_dir.name}-sqlcl-output.log"
        descriptor = os.open(saved_log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(output_text)

    snippet = ""
    if output_text.strip():
        lines = [line.rstrip() for line in output_text.splitlines() if line.strip()]
        interesting = [
            line for line in lines
            if re.search(r"(?:ORA-|PLS-|SP2-|Error starting at line|Error report)", line)
        ]
        excerpt = interesting[:6] if interesting else lines[-6:]
        snippet = "\n  " + "\n  ".join(excerpt)
    return saved_log, snippet


def _run_driver(
    runner: Callable,
    target: Target,
    run_dir: Path,
    driver_name: str,
    driver_sql: str,
    *,
    phase: str,
    environ: Mapping[str, str] | None = None,
) -> str:
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    driver = run_dir / driver_name
    driver.write_text(driver_sql, encoding="utf-8", newline="\n")
    try:
        driver.chmod(0o600)
    except OSError:
        pass
    try:
        result = runner(target, driver, run_dir, environment=_sqlcl_child_env(environ), phase=phase)
    except (SqlclError, SqlclTimeout) as exc:
        saved_log, snippet = _preserve_sqlcl_failure_log(run_dir, exc)
        log_ref = saved_log if saved_log is not None else (run_dir / "sqlcl-output.log")
        raise ReleaseError(f"{exc} (see {log_ref}){snippet}") from exc
    return result.output


def _fetch_schema_objects(
    runner: Callable,
    target: Target,
    run_dir: Path,
    items: Sequence[tuple[str, str]],
    *,
    include_ddl: bool = False,
    source_items: Collection[tuple[str, str]] | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], dict[tuple[str, str], dict[str, Any]]]:
    driver_sql = _render_fetch_objects_driver(target, items, include_ddl=include_ddl, source_items=source_items)
    output = _run_driver(runner, target, run_dir, "release-fetch.sql", driver_sql, phase="inventory", environ=environ)
    payload = _extract_framed_json(output, "FETCH")
    identity = _verify_live_identity(payload.get("identity") or {}, target)
    objects: dict[tuple[str, str], dict[str, Any]] = {}
    for item in payload.get("objects", []):
        if isinstance(item, dict):
            key = (str(item.get("objectType", "")).upper(), str(item.get("objectName", "")).upper())
            objects[key] = item
    return identity, objects


def _format_ddl_owner_relative(text: str, object_type: str, source_schema: str) -> str:
    def _strip_create_owner(match: re.Match[str]) -> str:
        owner = _clean_ddl_ident(match.group(2))
        if owner == source_schema.upper():
            return f"{match.group(1)}{match.group(3)}"
        return match.group(0)

    updated = re.sub(
        rf"(?ims)^([ \t]*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:FORCE|NOFORCE|EDITIONABLE|NONEDITIONABLE)\s+)*{re.escape(object_type)}\s+)({_DDL_IDENT_PART})\s*\.\s*({_DDL_IDENT_PART})",
        _strip_create_owner,
        text,
        count=1,
    )
    if object_type == "TRIGGER":
        def _strip_alter_owner(match: re.Match[str]) -> str:
            owner = _clean_ddl_ident(match.group(2))
            if owner == source_schema.upper():
                return f"{match.group(1)}{match.group(3)}{match.group(4)}"
            return match.group(0)

        updated = re.sub(
            rf"(?is)(\bALTER\s+TRIGGER\s+)({_DDL_IDENT_PART})\s*\.\s*({_DDL_IDENT_PART})(\s+(?:ENABLE|DISABLE)\s*;?\s*\Z)",
            _strip_alter_owner,
            updated,
        )
    return updated


def _ends_with_slash_line(text: str) -> bool:
    """Whether the last line is the '/' that ends a PL/SQL unit; a comment's closing */ is not one."""
    return text.rstrip().rsplit("\n", 1)[-1].strip() == "/"


def _format_source_as_ddl(object_type: str, object_name: str, schema: str, src: str) -> str:
    if not isinstance(src, str) or not src.strip():
        raise ReleaseError(f"{schema}.{object_name} ({object_type}) was not found or has empty source")
    cleaned = strip_plsql_code_type(src.replace("\r\n", "\n").replace("\r", "\n")).rstrip()
    if not re.match(r"(?is)^\s*CREATE\b", cleaned):
        cleaned = "CREATE OR REPLACE " + cleaned.lstrip()
    if object_type in {"PACKAGE", "PACKAGE BODY", "PROCEDURE", "FUNCTION", "TRIGGER", "TYPE", "TYPE BODY"}:
        if not _ends_with_slash_line(cleaned):
            cleaned += "\n/"
    elif not cleaned.rstrip().endswith(";"):
        cleaned += ";"
    return cleaned + "\n"


def _view_semicolon_outside_comment(text: str) -> str:
    """Move the ';' that DBMS_METADATA puts behind a view to its own line when the view ends in a '--' comment.

    Seen live 2026-12-24: "... -- last;" is all comment, so SQLcl kept waiting for the end and the step failed.
    """
    text = text.rstrip()
    tail = [match[0] for match in _SQL_COMMENT_OR_STRING_RE.finditer(text) if match.end() == len(text)]
    if text.endswith(";") and tail and tail[0].startswith("--"):
        return text[:-1] + "\n;"
    return text


def _format_collected_sql(object_type: str, object_name: str, schema: str, item: Mapping[str, Any]) -> str:
    if object_type in {"VIEW", "TRIGGER"} and isinstance(item.get("ddl"), str) and item["ddl"].strip():
        text = strip_plsql_code_type(item["ddl"])
        text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if object_type == "TRIGGER":
            # DBMS_METADATA appends ALTER TRIGGER ... ENABLE; which fails ORA-01031
            # without ALTER ANY TRIGGER and caused a stray trailing slash after ';'.
            text = _TRIGGER_ENABLE_TAIL_RE.sub("\n/", text)
            if _TRIGGER_DISABLE_TAIL_RE.search(text):
                if not text.endswith(";"):
                    text += ";"
            elif not _ends_with_slash_line(text):
                text += "\n/"
        elif object_type == "VIEW":
            text = _view_semicolon_outside_comment(text if text.endswith((";", "/")) else text + ";")
        text = _format_ddl_owner_relative(text, object_type, schema)
        return text + "\n"
    src = item.get("source")
    return _format_source_as_ddl(object_type, object_name, schema, src if isinstance(src, str) else "")


def _source_text_for_hash(object_type: str, item: Mapping[str, Any]) -> str:
    src = item.get("source")
    if isinstance(src, str) and src.strip():
        return src
    ddl = item.get("ddl")
    if isinstance(ddl, str) and ddl.strip():
        return ddl
    return ""


def _default_code_filename(schema: str, object_type: str, object_name: str) -> str:
    type_slug = object_type.lower().replace(" ", "_")
    return f"{schema.lower()}_{object_name.lower()}_{type_slug}.sql"


def _say(message: str = "") -> None:
    """ASHARIF 2026-11-25: progress line for `release run`; flushed so it shows while SQLcl works."""
    print(message, flush=True)


def _step_desc(step: BundleStep) -> str:
    if step.section == "code":
        return f"  [{step.schema}, {step.mode} {step.object_type} {step.object_name}]"
    return f"  [{step.schema}, {step.section.upper()}]"


def _marker_sets(output: str, start_prefix: str, end_prefix: str) -> tuple[set[str], set[str]]:
    started: set[str] = set()
    ended: set[str] = set()
    for raw in output.splitlines():
        line = raw.strip()
        if line.startswith(start_prefix):
            started.add(line[len(start_prefix):])
        elif line.startswith(end_prefix):
            ended.add(line[len(end_prefix):])
    return started, ended


def _errored_steps(output: str, start_prefix: str, end_prefix: str) -> set[str]:
    """Steps whose own part of the output holds a database or client error."""
    errored: set[str] = set()
    current: str | None = None
    for raw in output.splitlines():
        line = raw.strip()
        if line.startswith(start_prefix):
            current = line[len(start_prefix):]
        elif line.startswith(end_prefix):
            current = None
        elif current is not None and SQLCL_ERROR_RE.match(line):
            errored.add(current)
    return errored


def _session_log(run_dir: Path) -> str:
    log = run_dir / "sqlcl-output.log"
    try:
        return log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    except OSError:
        return ""


def _failed_session_output(exc: BaseException) -> str:
    """SQLcl output of a failed driver: from the SqlclError, else its log file."""
    cause = exc.__cause__
    output = getattr(cause, "output", None)
    if isinstance(output, str) and output:
        return output
    run_dir = getattr(cause, "run_dir", None)
    if isinstance(run_dir, Path):
        log = run_dir / "sqlcl-output.log"
        if log.is_file():
            return log.read_text(encoding="utf-8", errors="replace")
    return ""


def _short_error(message: str) -> str:
    """The Oracle error lines of a failure, without local paths (the partial record may be committed)."""
    lines = [ln.strip() for ln in message.splitlines() if re.search(r"\b(?:ORA|PLS|SP2)-\d+", ln)]
    if lines:
        return "\n".join(lines[:6])
    first = message.strip().splitlines()[0] if message.strip() else ""
    return re.sub(r"(?:[A-Za-z]:)?[\\/][^\s;()]+", "<path>", first)


def _run_marked_session(
    runner: Callable,
    target: Target,
    run_dir: Path,
    driver_name: str,
    driver_sql: str,
    *,
    phase: str,
    environ: Mapping[str, str] | None,
    session_steps: Sequence[BundleStep],
    positions: Mapping[str, int],
    total: int,
    finished: set[str],
    start_prefix: str = "RELEASE_STEP_START:",
    end_prefix: str = "RELEASE_STEP_END:",
) -> str:
    """ASHARIF 2026-11-25: run one SQLcl session and print a before and an after line for each file in it.

    SQLcl runs the whole session before the runner sees its output, so the "start" lines list what the
    session is about to run and the result lines follow when it ends (done / FAILED / not run).
    """
    _say(f"    SQLcl session as {target.schema}: {len(session_steps)} file(s)")
    for step in session_steps:
        _say(f"      [{positions[step.rel_file]}/{total}] start    {step.rel_file}{_step_desc(step)}")
    started_at = time.monotonic()
    failure: BaseException | None = None
    try:
        output = _run_driver(runner, target, run_dir, driver_name, driver_sql, phase=phase, environ=environ)
    except ReleaseError as exc:
        failure = exc
        output = _failed_session_output(exc)
    except BaseException as exc:
        # ASHARIF 2026-11-30: an interrupted session still says which files finished (run_sqlcl keeps the log).
        failure = exc
        output = _session_log(run_dir)
    started, ended = _marker_sets(output, start_prefix, end_prefix)
    if failure is not None:
        # ASHARIF 2026-12-01: an end marker after an error does not make the step finished (--resume would skip it).
        ended -= _errored_steps(output, start_prefix, end_prefix)
    finished.update(ended & {s.rel_file for s in session_steps})
    for step in session_steps:
        if step.rel_file in ended:
            status = "done    "
        elif step.rel_file in started:
            status = "FAILED  "
        else:
            status = "not run " if failure is not None else "no end marker"
        _say(f"      [{positions[step.rel_file]}/{total}] {status} {step.rel_file}")
    _say(f"    Session {'failed' if failure is not None else 'finished'} after {time.monotonic() - started_at:.1f}s")
    if failure is not None:
        raise failure
    return output
