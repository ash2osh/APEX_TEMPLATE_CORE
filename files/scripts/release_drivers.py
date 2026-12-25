"""The SQL driver scripts of a release run.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .db_targets import Target
from .sqlcl_session import RESTRICTED_DRIVER_MARKER, driver_epilogue
from .release_base import BundleStep, _sql_literal
from .release_source import compute_source_sha256, normalize_source_for_hash
from .release_manifest import _step_text
from .release_session import (
    _PLSQL_SOURCE_LINE_VARS, _plsql_emit_clob_lines, _plsql_identity_lines, _plsql_read_source_lines,
)


def _apply_session_prelude(target: Target) -> list[str]:
    lines = [
        "SET ECHO OFF",
        "SET FEEDBACK OFF",
        "SET HEADING OFF",
        "SET VERIFY OFF",
        "SET SQLBLANKLINES ON",
        "SET SERVEROUTPUT ON SIZE UNLIMITED",
        "WHENEVER SQLERROR EXIT FAILURE ROLLBACK",
        "WHENEVER OSERROR EXIT FAILURE ROLLBACK",
    ]
    if target.acts_as_other_schema:
        lines.append(f"ALTER SESSION SET CURRENT_SCHEMA = {target.schema};")
    return lines


def _before_invalids_lines(target: Target) -> list[str]:
    q_schema = _sql_literal(target.schema)
    return [
        "DECLARE",
        "  l_payload JSON_OBJECT_T := JSON_OBJECT_T();",
        "  l_id      JSON_OBJECT_T := JSON_OBJECT_T();",
        "  l_arr     JSON_ARRAY_T  := JSON_ARRAY_T();",
        "  l_obj     JSON_OBJECT_T;",
        "  l_out     CLOB;",
        "BEGIN",
        "  DBMS_OUTPUT.ENABLE(NULL);",
        *_plsql_identity_lines("l_id"),
        "  l_payload.put('identity', l_id);",
        f"  FOR r IN (SELECT object_type, object_name FROM ALL_OBJECTS WHERE owner = {q_schema} AND status <> 'VALID' ORDER BY object_type, object_name) LOOP",
        "    l_obj := JSON_OBJECT_T();",
        "    l_obj.put('objectType', r.object_type);",
        "    l_obj.put('objectName', r.object_name);",
        "    l_arr.append(l_obj);",
        "  END LOOP;",
        "  l_payload.put('invalids', l_arr);",
        "  l_out := l_payload.to_clob();",
        *_plsql_emit_clob_lines("l_out", "BEFORE_INVALID"),
        "END;",
        "/",
    ]


def _target_identity_guard_lines(
    target: Target,
    *,
    confirm_target: str | None = None,
    preflight_con_name: str | None = None,
    check_schema: bool = True,
) -> list[str]:
    q_user = _sql_literal(target.expected_user)
    q_schema = _sql_literal(target.schema)
    lines = [
        "WHENEVER SQLERROR EXIT FAILURE ROLLBACK",
        "BEGIN",
    ]
    if confirm_target and confirm_target.strip():
        q_db = _sql_literal(confirm_target.strip())
        lines.extend([
            f"  IF SYS_CONTEXT('USERENV','DB_UNIQUE_NAME') IS NULL OR UPPER(SYS_CONTEXT('USERENV','DB_UNIQUE_NAME')) <> UPPER({q_db}) THEN",
            f"    RAISE_APPLICATION_ERROR(-20901, 'Target DB_UNIQUE_NAME mismatch in apply session (expected ' || {q_db} || ', observed ' || NVL(SYS_CONTEXT('USERENV','DB_UNIQUE_NAME'), '<NULL>') || ')');",
            "  END IF;",
        ])
    if preflight_con_name and preflight_con_name.strip():
        q_con = _sql_literal(preflight_con_name.strip())
        lines.extend([
            f"  IF UPPER(NVL(SYS_CONTEXT('USERENV','CON_NAME'), 'NON-CDB')) <> UPPER({q_con}) THEN",
            f"    RAISE_APPLICATION_ERROR(-20901, 'Target CON_NAME mismatch in apply session (expected ' || {q_con} || ', observed ' || NVL(SYS_CONTEXT('USERENV','CON_NAME'), 'NON-CDB') || ')');",
            "  END IF;",
        ])
    lines.extend([
        f"  IF UPPER(USER) <> UPPER({q_user}) THEN",
        f"    RAISE_APPLICATION_ERROR(-20901, 'Target USER mismatch in apply session (expected ' || {q_user} || ', observed ' || USER || ')');",
        "  END IF;",
        *([
            f"  IF UPPER(SYS_CONTEXT('USERENV','CURRENT_SCHEMA')) <> UPPER({q_schema}) THEN",
            f"    RAISE_APPLICATION_ERROR(-20901, 'Target CURRENT_SCHEMA mismatch in apply session (expected ' || {q_schema} || ', observed ' || SYS_CONTEXT('USERENV','CURRENT_SCHEMA') || ')');",
            "  END IF;",
        ] if check_schema else []),
        "END;",
        "/",
    ])
    return lines


def _patch_base_guard_lines(target: Target, step: BundleStep, expected_source: str) -> list[str]:
    assert step.object_type and step.object_name
    q_schema = _sql_literal(target.schema)
    q_type = _sql_literal(step.object_type)
    q_name = _sql_literal(step.object_name)
    q_meta_type = _sql_literal(step.object_type.replace(" ", "_"))
    expected_norm = normalize_source_for_hash(expected_source)
    # ASHARIF 2026-11-25: name the source the guard compares (equals baseSha256 except on a staging rerun).
    expected_sha = compute_source_sha256(expected_source) if expected_norm else step.base_sha256

    append_lines: list[str] = []
    if expected_norm:
        for line in expected_norm.split("\n")[:-1]:
            if not line:
                append_lines.append("  DBMS_LOB.APPEND(l_expected, TO_CLOB(CHR(10)));")
                continue
            for idx in range(0, len(line), 1500):
                chunk = line[idx : idx + 1500]
                append_lines.append(f"  DBMS_LOB.APPEND(l_expected, TO_CLOB({_sql_literal(chunk)}));")
            append_lines.append("  DBMS_LOB.APPEND(l_expected, TO_CLOB(CHR(10)));")

    lines = [
        "SET DEFINE OFF",
        "WHENEVER SQLERROR EXIT FAILURE ROLLBACK",
        f"-- RELEASE_PATCH_GUARD objectType={step.object_type} objectName={step.object_name} baseSha256={expected_sha}",
        "DECLARE",
        "  l_raw            CLOB;",
        "  l_ddl            CLOB;",
        "  l_live           CLOB;",
        "  l_expected       CLOB;",
        "  l_pos            PLS_INTEGER := 1;",
        "  l_total          PLS_INTEGER;",
        "  l_nl             PLS_INTEGER;",
        "  l_len            PLS_INTEGER;",
        "  l_next           PLS_INTEGER;",
        "  l_off            PLS_INTEGER;",
        "  l_chunk          VARCHAR2(32767);",
        "  l_line           VARCHAR2(32767);",
        "  l_started        BOOLEAN := FALSE;",
        "  l_pending_blanks PLS_INTEGER := 0;",
        *_PLSQL_SOURCE_LINE_VARS,
        "  l_code_type_re   CONSTANT VARCHAR2(200) := '^[[:space:]]*ALTER[[:space:]]+SESSION[[:space:]]+SET[[:space:]]+PLSQL_' || 'CODE_TYPE[[:space:]]*=[[:space:]]*INTERPRETED[[:space:]]*;?[[:space:]]*$';",
        "  PROCEDURE cleanup_lobs IS",
        "  BEGIN",
        "    IF l_raw IS NOT NULL AND DBMS_LOB.ISTEMPORARY(l_raw) = 1 THEN DBMS_LOB.FREETEMPORARY(l_raw); END IF;",
        "    IF l_live IS NOT NULL AND DBMS_LOB.ISTEMPORARY(l_live) = 1 THEN DBMS_LOB.FREETEMPORARY(l_live); END IF;",
        "    IF l_expected IS NOT NULL AND DBMS_LOB.ISTEMPORARY(l_expected) = 1 THEN DBMS_LOB.FREETEMPORARY(l_expected); END IF;",
        "  END;",
        "BEGIN",
        "  DBMS_LOB.CREATETEMPORARY(l_raw, TRUE);",
        "  DBMS_LOB.CREATETEMPORARY(l_live, TRUE);",
        "  DBMS_LOB.CREATETEMPORARY(l_expected, TRUE);",
        *append_lines,
        *_plsql_read_source_lines(q_schema, q_type, q_name, "l_raw"),
    ]
    if step.object_type in {"VIEW", "TRIGGER"}:
        lines.extend([
            "  IF DBMS_LOB.GETLENGTH(l_raw) = 0 THEN",
            "    BEGIN",
            "      DBMS_METADATA.SET_TRANSFORM_PARAM(DBMS_METADATA.SESSION_TRANSFORM, 'SQLTERMINATOR', TRUE);",
            f"      l_ddl := DBMS_METADATA.GET_DDL({q_meta_type}, {q_name}, {q_schema});",
            "      IF l_ddl IS NOT NULL THEN",
            "        DBMS_LOB.APPEND(l_raw, l_ddl);",
            "      END IF;",
            "    EXCEPTION WHEN OTHERS THEN",
            "      NULL;",
            "    END;",
            "  END IF;",
        ])
    lines.extend([
        "  l_total := DBMS_LOB.GETLENGTH(l_raw);",
        "  WHILE l_pos <= l_total LOOP",
        "    l_nl := DBMS_LOB.INSTR(l_raw, CHR(10), l_pos);",
        "    IF l_nl = 0 THEN",
        "      l_len := l_total - l_pos + 1;",
        "      l_next := l_total + 1;",
        "    ELSE",
        "      l_len := l_nl - l_pos;",
        "      l_next := l_nl + 1;",
        "    END IF;",
        "    l_line := '';",
        "    IF l_len > 0 THEN",
        "      l_off := 0;",
        "      WHILE l_off < l_len LOOP",
        "        l_chunk := DBMS_LOB.SUBSTR(l_raw, LEAST(8000, l_len - l_off), l_pos + l_off);",
        "        IF l_chunk IS NULL OR LENGTH2(l_chunk) = 0 THEN",
        "          EXIT;",
        "        END IF;",
        "        l_line := l_line || l_chunk;",
        "        l_off := l_off + LENGTH2(l_chunk);",
        "      END LOOP;",
        "    END IF;",
        "    l_line := REPLACE(l_line, CHR(13), '');",
        "    IF l_line IS NULL OR NOT REGEXP_LIKE(l_line, l_code_type_re, 'i') THEN",
        "      IF l_line IS NOT NULL THEN",
        "        l_line := REGEXP_REPLACE(l_line, '[[:space:]]+$', '');",
        "      END IF;",
        "      IF l_line IS NULL THEN",
        "        IF l_started THEN",
        "          l_pending_blanks := l_pending_blanks + 1;",
        "        END IF;",
        "      ELSE",
        "        l_started := TRUE;",
        "        WHILE l_pending_blanks > 0 LOOP",
        "          DBMS_LOB.APPEND(l_live, TO_CLOB(CHR(10)));",
        "          l_pending_blanks := l_pending_blanks - 1;",
        "        END LOOP;",
        "        DBMS_LOB.APPEND(l_live, TO_CLOB(l_line || CHR(10)));",
        "      END IF;",
        "    END IF;",
        "    l_pos := l_next;",
        "  END LOOP;",
        "  IF DBMS_LOB.COMPARE(l_live, l_expected) <> 0 THEN",
        "    cleanup_lobs;",
        f"    RAISE_APPLICATION_ERROR(-20902, 'Patch base source changed between preflight and apply for ' || {q_schema} || '.' || {q_name} || ' (' || {q_type} || ')');",
        "  END IF;",
        "  cleanup_lobs;",
        "EXCEPTION",
        "  WHEN OTHERS THEN",
        "    cleanup_lobs;",
        "    RAISE;",
        "END;",
        "/",
    ])
    return lines


def _new_object_guard_lines(target: Target, step: BundleStep) -> list[str]:
    assert step.object_type and step.object_name
    q_schema = _sql_literal(target.schema)
    q_type = _sql_literal(step.object_type)
    q_name = _sql_literal(step.object_name)
    return [
        "SET DEFINE OFF",
        "WHENEVER SQLERROR EXIT FAILURE ROLLBACK",
        f"-- RELEASE_NEW_GUARD objectType={step.object_type} objectName={step.object_name}",
        "DECLARE",
        "  l_exists PLS_INTEGER := 0;",
        "BEGIN",
        "  SELECT COUNT(*) INTO l_exists FROM ALL_OBJECTS",
        f"   WHERE OWNER = {q_schema} AND OBJECT_TYPE = {q_type} AND OBJECT_NAME = {q_name};",
        "  IF l_exists > 0 THEN",
        f"    RAISE_APPLICATION_ERROR(-20904, 'Object ' || {q_schema} || '.' || {q_name} || ' (' || {q_type} || ') already exists at apply time (--mode new without --allow-existing)');",
        "  END IF;",
        "END;",
        "/",
    ]


def _sql_step_lines(
    target: Target,
    section_steps: Sequence[BundleStep],
    *,
    allow_existing: bool = False,
    patch_sources: Mapping[tuple[str, str], str] | None = None,
    step_texts: Mapping[str, str] | None = None,
    confirm_target: str | None = None,
    preflight_con_name: str | None = None,
) -> list[str]:
    # ASHARIF 2026-12-01: repeated after each file, so a file that changed the database or user stops the run.
    recheck = _target_identity_guard_lines(
        target, confirm_target=confirm_target, preflight_con_name=preflight_con_name, check_schema=False
    )
    lines: list[str] = []
    for step in section_steps:
        if step.section == "code" and step.mode == "new" and not allow_existing and step.object_type and step.object_name:
            lines.extend(_new_object_guard_lines(target, step))
        elif step.section == "code" and step.mode == "patch" and step.object_type and step.object_name:
            if patch_sources is not None and (step.object_type, step.object_name) in patch_sources:
                lines.extend(_patch_base_guard_lines(target, step, patch_sources[(step.object_type, step.object_name)]))
        text = _step_text(step, step_texts).replace("\r\n", "\n").replace("\r", "\n")
        lines.extend([
            "SET DEFINE OFF",
            "SET SQLBLANKLINES ON",
            "WHENEVER SQLERROR EXIT FAILURE ROLLBACK",
            f"PROMPT RELEASE_STEP_START:{step.rel_file}",
            text.rstrip("\n"),
            # SQLcl joins the next line to a command that ends with '-'; an empty one takes that join.
            "",
            *recheck,
        ])
        if step.section == "ddl":
            # ASHARIF 2026-11-25: a finished 01-ddl step is saved before its END marker, so a later
            # failure cannot roll it back and the partial record (--resume) tells the truth.
            lines.append("COMMIT;")
        lines.extend([
            "SET TERMOUT ON",
            "SET ECHO OFF",
            f"PROMPT RELEASE_STEP_END:{step.rel_file}",
        ])
    return lines


def _post_apply_lines(target: Target, code_steps: Sequence[BundleStep]) -> list[str]:
    q_schema = _sql_literal(target.schema)
    lines = [
        "SET DEFINE OFF",
        "SET TERMOUT ON",
        "SET ECHO OFF",
        "SET FEEDBACK OFF",
        "SET SERVEROUTPUT ON SIZE UNLIMITED",
        "WHENEVER SQLERROR EXIT FAILURE ROLLBACK",
        "DECLARE",
        "  l_payload JSON_OBJECT_T := JSON_OBJECT_T();",
        "  l_errs    JSON_ARRAY_T  := JSON_ARRAY_T();",
        "  l_warns   JSON_ARRAY_T  := JSON_ARRAY_T();",
        "  l_invals  JSON_ARRAY_T  := JSON_ARRAY_T();",
        "  l_exp     JSON_ARRAY_T  := JSON_ARRAY_T();",
        "  l_row     JSON_OBJECT_T;",
        "  l_out     CLOB;",
        "BEGIN",
        "  DBMS_OUTPUT.ENABLE(NULL);",
    ]
    unique_code = list(dict.fromkeys((s.object_type, s.object_name) for s in code_steps if s.object_type and s.object_name))
    if unique_code:
        pairs = ", ".join(f"({_sql_literal(t)}, {_sql_literal(n)})" for t, n in unique_code)
        lines.extend([
            "  FOR r IN (SELECT type, name, line, position, text FROM ALL_ERRORS",
            f"             WHERE owner = {q_schema} AND (type, name) IN ({pairs})",
            "               AND attribute = 'ERROR'",
            "             ORDER BY type, name, sequence) LOOP",
            "    l_row := JSON_OBJECT_T();",
            "    l_row.put('objectType', r.type);",
            "    l_row.put('objectName', r.name);",
            "    l_row.put('line', r.line);",
            "    l_row.put('position', r.position);",
            "    l_row.put('text', r.text);",
            "    l_errs.append(l_row);",
            "  END LOOP;",
            "  FOR r IN (SELECT type, name, line, position, text FROM ALL_ERRORS",
            f"             WHERE owner = {q_schema} AND (type, name) IN ({pairs})",
            "               AND attribute <> 'ERROR'",
            "             ORDER BY type, name, sequence) LOOP",
            "    l_row := JSON_OBJECT_T();",
            "    l_row.put('objectType', r.type);",
            "    l_row.put('objectName', r.name);",
            "    l_row.put('line', r.line);",
            "    l_row.put('position', r.position);",
            "    l_row.put('text', r.text);",
            "    l_warns.append(l_row);",
            "  END LOOP;",
            "  FOR r IN (SELECT object_type, object_name, status FROM ALL_OBJECTS",
            f"             WHERE owner = {q_schema} AND (object_type, object_name) IN ({pairs})",
            "             ORDER BY object_type, object_name) LOOP",
            "    l_row := JSON_OBJECT_T();",
            "    l_row.put('objectType', r.object_type);",
            "    l_row.put('objectName', r.object_name);",
            "    l_row.put('status', r.status);",
            "    l_exp.append(l_row);",
            "  END LOOP;",
        ])
    lines.extend([
        f"  FOR r IN (SELECT object_type, object_name FROM ALL_OBJECTS WHERE owner = {q_schema} AND status <> 'VALID' ORDER BY object_type, object_name) LOOP",
        "    l_row := JSON_OBJECT_T();",
        "    l_row.put('objectType', r.object_type);",
        "    l_row.put('objectName', r.object_name);",
        "    l_invals.append(l_row);",
        "  END LOOP;",
        "  l_payload.put('errors', l_errs);",
        "  l_payload.put('warnings', l_warns);",
        "  l_payload.put('expectedObjects', l_exp);",
        "  l_payload.put('invalids', l_invals);",
        "  l_out := l_payload.to_clob();",
        *_plsql_emit_clob_lines("l_out", "POST_APPLY"),
        "END;",
        "/",
    ])
    return lines


def _render_apply_driver(
    target: Target,
    schema_steps: Sequence[BundleStep],
    *,
    allow_existing: bool = False,
    confirm_target: str | None = None,
    preflight_con_name: str | None = None,
    patch_sources: Mapping[tuple[str, str], str] | None = None,
    step_texts: Mapping[str, str] | None = None,
    check_steps: Sequence[BundleStep] | None = None,
) -> str:
    """Render 1 SQLcl driver for single-schema bundles: target guard, 01-ddl -> 02-code -> 03-ords, ALL_ERRORS, after-invalids.

    check_steps are the code steps the last part looks at; without them it is the applied ones.

    The before-invalids baseline is read in its own read-only session first (_render_before_invalids_driver), as for
    multi-schema bundles: SQLcl 26.3 was seen dropping DBMS_OUTPUT printed before a package-body compile in the same
    session, which lost the baseline frame after the steps had already been applied.
    """
    ddl_steps = [s for s in schema_steps if s.section == "ddl"]
    code_steps = [s for s in schema_steps if s.section == "code"]
    ords_steps = [s for s in schema_steps if s.section == "ords"]

    lines = [RESTRICTED_DRIVER_MARKER, *_apply_session_prelude(target)]
    lines.extend(_target_identity_guard_lines(target, confirm_target=confirm_target, preflight_con_name=preflight_con_name))
    if ddl_steps:
        lines.extend(_sql_step_lines(target, ddl_steps, confirm_target=confirm_target, preflight_con_name=preflight_con_name, allow_existing=allow_existing, patch_sources=patch_sources, step_texts=step_texts))
    if code_steps:
        lines.extend(_sql_step_lines(target, code_steps, confirm_target=confirm_target, preflight_con_name=preflight_con_name, allow_existing=allow_existing, patch_sources=patch_sources, step_texts=step_texts))
    if ords_steps:
        lines.extend(_sql_step_lines(target, ords_steps, confirm_target=confirm_target, preflight_con_name=preflight_con_name, allow_existing=allow_existing, patch_sources=patch_sources, step_texts=step_texts))
    lines.extend(_post_apply_lines(target, code_steps if check_steps is None else check_steps))
    lines.extend([driver_epilogue(True), ""])
    return "\n".join(lines)


def _render_before_invalids_driver(
    target: Target,
    *,
    confirm_target: str | None = None,
    preflight_con_name: str | None = None,
) -> str:
    """Render the read-only invalid-object baseline driver, run before any apply session (single- and multi-schema bundles)."""
    lines = _apply_session_prelude(target)
    lines.extend(_target_identity_guard_lines(target, confirm_target=confirm_target, preflight_con_name=preflight_con_name))
    lines.append("SET TRANSACTION READ ONLY;")
    lines.extend(_before_invalids_lines(target))
    lines.extend([driver_epilogue(False), ""])
    return "\n".join(lines)


def _render_batch_apply_driver(
    target: Target,
    batch_steps: Sequence[BundleStep],
    *,
    allow_existing: bool = False,
    confirm_target: str | None = None,
    preflight_con_name: str | None = None,
    patch_sources: Mapping[tuple[str, str], str] | None = None,
    step_texts: Mapping[str, str] | None = None,
) -> str:
    """Render 1 SQLcl apply driver for one consecutive schema batch within a phase."""
    lines = [RESTRICTED_DRIVER_MARKER, *_apply_session_prelude(target)]
    lines.extend(_target_identity_guard_lines(target, confirm_target=confirm_target, preflight_con_name=preflight_con_name))
    lines.extend(_sql_step_lines(target, batch_steps, confirm_target=confirm_target, preflight_con_name=preflight_con_name, allow_existing=allow_existing, patch_sources=patch_sources, step_texts=step_texts))
    lines.extend(["SET TERMOUT ON", "SET ECHO OFF", "PROMPT RELEASE_BATCH_APPLIED", driver_epilogue(True), ""])
    return "\n".join(lines)


def _render_post_apply_driver(
    target: Target,
    code_steps: Sequence[BundleStep],
    *,
    confirm_target: str | None = None,
    preflight_con_name: str | None = None,
) -> str:
    """Render read-only ALL_ERRORS and after-invalids check driver for multi-schema bundles."""
    lines = _apply_session_prelude(target)
    lines.extend(_target_identity_guard_lines(target, confirm_target=confirm_target, preflight_con_name=preflight_con_name))
    lines.append("SET TRANSACTION READ ONLY;")
    lines.extend(_post_apply_lines(target, code_steps))
    lines.extend([driver_epilogue(False), ""])
    return "\n".join(lines)


# ASHARIF 2026-12-22: the statement that recompiles each object type; REUSE SETTINGS keeps the PL/SQL compiler settings.
_RECOMPILE_SQL = {
    "PACKAGE": "ALTER PACKAGE {name} COMPILE SPECIFICATION REUSE SETTINGS",
    "PACKAGE BODY": "ALTER PACKAGE {name} COMPILE BODY REUSE SETTINGS",
    "TYPE": "ALTER TYPE {name} COMPILE SPECIFICATION REUSE SETTINGS",
    "TYPE BODY": "ALTER TYPE {name} COMPILE BODY REUSE SETTINGS",
    "PROCEDURE": "ALTER PROCEDURE {name} COMPILE REUSE SETTINGS",
    "FUNCTION": "ALTER FUNCTION {name} COMPILE REUSE SETTINGS",
    "TRIGGER": "ALTER TRIGGER {name} COMPILE REUSE SETTINGS",
    "VIEW": "ALTER VIEW {name} COMPILE",
    "MATERIALIZED VIEW": "ALTER MATERIALIZED VIEW {name} COMPILE",
    "SYNONYM": "ALTER SYNONYM {name} COMPILE",
}


# ASHARIF 2026-12-23: the objects the recompile statements cover, in order; other types are never tried.
def _recompile_targets(objects: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(obj_type, obj_name) for obj_type, obj_name in objects if obj_type in _RECOMPILE_SQL]


def _render_recompile_driver(
    target: Target,
    objects: Sequence[tuple[str, str]],
    *,
    confirm_target: str | None = None,
    preflight_con_name: str | None = None,
) -> str:
    """Render the driver that recompiles the objects this run made invalid; "" when none of them can be recompiled.

    Replacing a package spec marks its dependents INVALID until something compiles them. A failing statement does not
    stop the driver: the post-apply check that follows decides whether an object is still invalid, and Oracle's error
    is printed as RELEASE_RECOMPILE_ERROR|<index>|<message> (see _recompile_errors).
    """
    def quoted(name: str) -> str:
        return '"' + name.replace('"', '""') + '"'

    targets = _recompile_targets(objects)
    if not targets:
        return ""
    statements = [
        _RECOMPILE_SQL[obj_type].format(name=f"{quoted(target.schema)}.{quoted(obj_name)}")
        for obj_type, obj_name in targets
    ]
    lines = [RESTRICTED_DRIVER_MARKER, *_apply_session_prelude(target)]
    lines.extend(_target_identity_guard_lines(target, confirm_target=confirm_target, preflight_con_name=preflight_con_name))
    lines.extend([
        "SET DEFINE OFF",
        "SET LINESIZE 32767",
        "DECLARE",
        "  l_report BOOLEAN := FALSE;",
        "  PROCEDURE recompile(p_index IN PLS_INTEGER, p_sql IN VARCHAR2) IS",
        "  BEGIN",
        "    EXECUTE IMMEDIATE p_sql;",
        "  EXCEPTION WHEN OTHERS THEN",
        "    IF l_report THEN",
        "      -- ASHARIF 2026-12-23: the line starts with RELEASE_, so the runner does not read Oracle's text as a SQLcl error",
        "      DBMS_OUTPUT.PUT_LINE('RELEASE_RECOMPILE_ERROR|' || p_index || '|' || REPLACE(REPLACE(SQLERRM, CHR(10), ' '), CHR(13), ' '));",
        "    END IF;",
        "  END;",
        "BEGIN",
        "  -- Two passes: compiling one object can invalidate another that was compiled before it.",
        "  FOR pass IN 1 .. 2 LOOP",
        "    l_report := (pass = 2);",
        *(f"    recompile({index}, {_sql_literal(statement)});" for index, statement in enumerate(statements)),
        "  END LOOP;",
        "END;",
        "/",
        "PROMPT RELEASE_RECOMPILE_DONE",
        driver_epilogue(True),
        "",
    ])
    return "\n".join(lines)


def _recompile_errors(output: str, objects: Sequence[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Oracle's last error message per object, from the RELEASE_RECOMPILE_ERROR lines of a recompile session."""
    targets = _recompile_targets(objects)
    errors: dict[tuple[str, str], str] = {}
    for raw in output.splitlines():
        parts = raw.strip().split("|", 2)
        if len(parts) == 3 and parts[0] == "RELEASE_RECOMPILE_ERROR" and parts[1].isascii() and parts[1].isdigit() and int(parts[1]) < len(targets):
            errors[targets[int(parts[1])]] = parts[2]
    return errors


def _render_verify_driver(
    target: Target,
    verify_steps: Sequence[BundleStep],
    *,
    confirm_target: str | None = None,
    preflight_con_name: str | None = None,
    step_texts: Mapping[str, str] | None = None,
) -> str:
    lines = [
        RESTRICTED_DRIVER_MARKER,
        "SET ECHO OFF",
        "SET FEEDBACK OFF",
        "SET HEADING OFF",
        "SET VERIFY OFF",
        "SET SQLBLANKLINES ON",
        "SET SERVEROUTPUT ON SIZE UNLIMITED",
        "WHENEVER SQLERROR EXIT FAILURE ROLLBACK",
        "WHENEVER OSERROR EXIT FAILURE ROLLBACK",
    ]
    if target.acts_as_other_schema:
        lines.append(f"ALTER SESSION SET CURRENT_SCHEMA = {target.schema};")
    lines.extend(_target_identity_guard_lines(target, confirm_target=confirm_target, preflight_con_name=preflight_con_name))
    # ASHARIF 2026-12-01: a COMMIT inside PL/SQL would end the read-only transaction below.
    lines.append("ALTER SESSION DISABLE COMMIT IN PROCEDURE;")
    lines.append("SET TRANSACTION READ ONLY;")
    for step in verify_steps:
        text = _step_text(step, step_texts).replace("\r\n", "\n").replace("\r", "\n")
        lines.extend([
            "SET DEFINE OFF",
            f"PROMPT RELEASE_VERIFY_START:{step.rel_file}",
            text.rstrip("\n"),
            "",
            *_target_identity_guard_lines(
                target, confirm_target=confirm_target, preflight_con_name=preflight_con_name, check_schema=False
            ),
            "SET TERMOUT ON",
            "SET ECHO OFF",
            f"PROMPT RELEASE_VERIFY_END:{step.rel_file}",
        ])
    lines.extend(["SET TERMOUT ON", "SET ECHO OFF", "PROMPT RELEASE_VERIFY_OK", driver_epilogue(False), ""])
    return "\n".join(lines)


# ASHARIF 2026-12-23: the name keeps its case as ALL_OBJECTS has it (a quoted mixed-case name is another object); only the type is folded.
def _invalid_set(items: Sequence[Mapping[str, Any]]) -> set[tuple[str, str]]:
    return {(str(i.get("objectType", "")).upper(), str(i.get("objectName", ""))) for i in items}
