"""The `needs` of a release bundle: what must already exist on the target, tested read-only before any write.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .db_targets import Target, TargetResolutionError, resolve_target
from .read_only_query import function_hits_query
from .release_base import (
    BundleStep, ReleaseError, _DDL_DROP_RE, _DDL_IDENT_PART, _DDL_QUALIFIED_IDENT, _SQL_COMMENT_OR_STRING_RE, _clean_ddl_ident,
    _extract_ddl_created_objects, _split_ddl_schema_obj, _sql_literal,
)
from .release_fields import Need
from .release_manifest import _step_text
from .release_session import (
    _extract_framed_json, _fetch_schema_objects, _plsql_emit_clob_lines, _plsql_identity_lines, _run_driver,
    _verify_live_identity,
)
from .sqlcl_session import driver_epilogue

# Any object, also with a name built at run time. An ALTER statement with a DROP clause drops no object of its own.
_DROP_RE = re.compile(
    r"(?i)\bDROP\s+(?:TABLE|PACKAGE|VIEW|MATERIALIZED\s+(?:VIEW|ZONEMAP)|SEQUENCE|PROCEDURE|FUNCTION|TRIGGER|TYPE"
    r"|(?:PUBLIC\s+)?(?:SYNONYM|DATABASE\s+LINK)|(?:VECTOR\s+)?INDEX|INDEXTYPE|OPERATOR|LIBRARY|CONTEXT|DIRECTORY"
    r"|JAVA\s+(?:SOURCE|CLASS|RESOURCE)|MLE\s+(?:MODULE|ENV)|PROPERTY\s+GRAPH|DOMAIN|ASSERTION"
    r"|JSON\s+(?:RELATIONAL\s+)?DUALITY\s+VIEW|ANALYTIC\s+VIEW|HIERARCHY|(?:ATTRIBUTE\s+)?DIMENSION|CLUSTER|EDITION"
    r"|USER|ROLE|PROFILE|TABLESPACE|AUDIT\s+POLICY)\b"
)
_STATEMENT_START_RE = re.compile(r"(?m);|'|^[ \t]*/[ \t]*$")
_ALTER_START_RE = re.compile(r"(?im)^\W*ALTER\b")
_ALTER_TABLE_RE = re.compile(rf"(?is)\bALTER\s+TABLE\s+{_DDL_QUALIFIED_IDENT}([^;]*)")
_REMOVED_COLUMN_RE = re.compile(
    rf"(?is)\b(?:DROP|SET\s+UNUSED)\s*(?:\s+COLUMN\s+({_DDL_IDENT_PART})|\(([^)]*)\))|\bRENAME\s+COLUMN\s+({_DDL_IDENT_PART})\s+TO\b"
)
_RENAMED_TABLE_RE = re.compile(rf"(?is)\A\s*RENAME\s+TO\s+{_DDL_IDENT_PART}")
_RENAMED_OTHER_RE = re.compile(rf"(?is)\bALTER\s+(INDEX|TRIGGER)\s+{_DDL_QUALIFIED_IDENT}\s+RENAME\s+TO\b")
_RENAME_STATEMENT_RE = re.compile(rf"(?is)\bRENAME\s+({_DDL_IDENT_PART})\s+TO\s+{_DDL_IDENT_PART}")
_RENAME_STATEMENT_TYPES = ("TABLE", "VIEW", "SEQUENCE", "SYNONYM")  # RENAME a TO b does not say which one it is
_ADD_COLUMN_RE = re.compile(rf"(?is)\bALTER\s+TABLE\s+{_DDL_QUALIFIED_IDENT}\s+ADD\b\s*([^;]*)")
_RENAME_COLUMN_RE = re.compile(
    rf"(?is)\bALTER\s+TABLE\s+{_DDL_QUALIFIED_IDENT}\s+RENAME\s+COLUMN\s+{_DDL_IDENT_PART}\s+TO\s+({_DDL_IDENT_PART})"
)
_NOT_A_COLUMN = {"CONSTRAINT", "PRIMARY", "UNIQUE", "FOREIGN", "CHECK", "SUPPLEMENTAL", "PARTITION", "SUBPARTITION", "PERIOD"}
_RELATION_TYPES = ("TABLE", "VIEW", "MATERIALIZED VIEW")
# A string holds SQL when it begins like a statement and is not the text of a message or a comment.
_SQL_STRING_RE = re.compile(r"(?is)\A(?:N?Q'.|N?')\s*(?:CREATE|ALTER|DROP|BEGIN|DECLARE)\b")
_MESSAGE_CONTEXT_RE = re.compile(r"(?i)(?:\bIS|\bPUT(?:_LINE)?\s*\(|\bRAISE_APPLICATION_ERROR\s*\([^,()]*,)\s*\Z")
_DYNAMIC_RENAME_RE = re.compile(r"(?is)\bEXECUTE\s+IMMEDIATE\s*\Z")
_FUNCTION_ERROR = "the query names a database function"
_LABEL_IN_DRIVER = 200  # characters of a need's label in the driver's marker line


# --- Offline rules ------------------------------------------------------------


def _statement_text(sql_text: str, *, dynamic: bool = True) -> str:
    """The SQL text without comments and strings; with dynamic, strings that hold a statement stay.

    A quoted name with a lower-case letter becomes "": it is another object than the upper-case name a need holds.
    """

    def replace(match: re.Match[str]) -> str:
        if match["comment"]:
            return " "
        if match["string"] is None:
            return match[0] if match[0] == match[0].upper() else '""'
        before = sql_text[max(0, match.start() - 200):match.start()]
        if dynamic and _SQL_STRING_RE.match(match[0]) and not _MESSAGE_CONTEXT_RE.search(before):
            return match[0]
        if dynamic and _DYNAMIC_RENAME_RE.search(before) and _RENAME_STATEMENT_RE.search(match[0]):
            return match[0]
        return "' '"

    return _SQL_COMMENT_OR_STRING_RE.sub(replace, sql_text)


def _added_column_names(body: str) -> list[str]:
    """Column names in the text after ALTER TABLE ... ADD: one definition, or a list in parentheses."""
    parts = [body]
    if body.startswith("("):
        parts, depth, start = [], 0, 1
        for index, char in enumerate(body):
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            if (char == "," and depth == 1) or (char == ")" and depth == 0):
                parts.append(body[start:index])
                start = index + 1
            if depth == 0:
                break
    names: list[str] = []
    for part in parts:
        match = re.match(rf"\s*({_DDL_IDENT_PART})", part)
        name = _clean_ddl_ident(match.group(1)) if match else None
        if name is not None and name not in _NOT_A_COLUMN:
            names.append(name)
    return names


def _bundle_installs(
    steps: Sequence[BundleStep], step_texts: Mapping[str, str] | None
) -> tuple[dict[tuple[str, str, str], str], dict[tuple[str, str, str], str]]:
    """Objects (schema, type, name) and columns (schema, table, column) this bundle creates, with the file."""
    objects: dict[tuple[str, str, str], str] = {}
    columns: dict[tuple[str, str, str], str] = {}
    for step in steps:
        if step.section == "verify":
            continue
        if step.object_type and step.object_name:
            objects.setdefault((step.schema, step.object_type, step.object_name), step.rel_file)
        if step.section == "code":
            continue
        cleaned = _statement_text(_step_text(step, step_texts))
        for key in _extract_ddl_created_objects(cleaned, step.schema):
            objects.setdefault(key, step.rel_file)
        found = [(match, _added_column_names(match.group(3))) for match in _ADD_COLUMN_RE.finditer(cleaned)]
        found += [(match, [_clean_ddl_ident(match.group(3)) or ""]) for match in _RENAME_COLUMN_RE.finditer(cleaned)]
        for match, names in found:
            table = _split_ddl_schema_obj(match.group(1), match.group(2), step.schema)
            if table is not None:
                for name in names:
                    columns.setdefault((*table, name), step.rel_file)
    return objects, columns


def _bundle_drops(
    steps: Sequence[BundleStep], step_texts: Mapping[str, str] | None
) -> tuple[dict[tuple[str, str, str], str], dict[tuple[str, str, str], str]]:
    """Objects (schema, type, name) and columns (schema, table, column) this bundle removes or renames, with the file."""
    objects: dict[tuple[str, str, str], str] = {}
    columns: dict[tuple[str, str, str], str] = {}
    for step in steps:
        if step.section == "verify":
            continue
        cleaned = _statement_text(_step_text(step, step_texts), dynamic=step.section != "code")
        for match in _DDL_DROP_RE.finditer(cleaned):
            name = _split_ddl_schema_obj(match.group(2), match.group(3), step.schema)
            if name is not None:
                objects.setdefault((name[0], " ".join(match.group(1).upper().split()), name[1]), step.rel_file)
        for match in _RENAMED_OTHER_RE.finditer(cleaned):
            name = _split_ddl_schema_obj(match.group(2), match.group(3), step.schema)
            if name is not None:
                objects.setdefault((name[0], match.group(1).upper(), name[1]), step.rel_file)
        for match in _RENAME_STATEMENT_RE.finditer(cleaned):
            renamed = _clean_ddl_ident(match.group(1))
            if renamed is not None:
                for kind in _RENAME_STATEMENT_TYPES:
                    objects.setdefault((step.schema, kind, renamed), step.rel_file)
        for match in _ALTER_TABLE_RE.finditer(cleaned):
            table = _split_ddl_schema_obj(match.group(1), match.group(2), step.schema)
            if table is None:
                continue
            if _RENAMED_TABLE_RE.match(match.group(3)):
                objects.setdefault((table[0], "TABLE", table[1]), step.rel_file)
            for removed in _REMOVED_COLUMN_RE.finditer(match.group(3)):
                for raw in (removed.group(1) or removed.group(2) or removed.group(3) or "").split(","):
                    column = _clean_ddl_ident(raw)
                    if column is not None:
                        columns.setdefault((*table, column), step.rel_file)
    return objects, columns


def _self_installed_needs(
    needs: Sequence[Need], steps: Sequence[BundleStep], step_texts: Mapping[str, str] | None
) -> list[str]:
    """One refusal for each need that names something the bundle's own steps install or drop."""
    if not needs:
        return []
    objects, columns = _bundle_installs(steps, step_texts)
    dropped, dropped_columns = _bundle_drops(steps, step_texts)
    failures: list[str] = []
    for index, need in enumerate(needs):
        candidates: list[str | None] = []
        if need.kind == "object":
            candidates = [objects.get((need.schema, *need.names))]
        elif need.kind == "routine":
            candidates = [objects.get((need.schema, "PACKAGE", need.names[0]))]
        elif need.kind == "column":
            candidates = [columns.get((need.schema, *need.names))]
            candidates += [objects.get((need.schema, relation, need.names[0])) for relation in _RELATION_TYPES]
        file = next((item for item in candidates if item is not None), None)
        if file is not None:
            failures.append(
                f"needs[{index}] lists {need.label}, which this bundle installs itself ({file}); needs is only for what "
                "must exist before the run, so remove the entry"
            )
            continue
        # ASHARIF 2026-12-24: present on the first run, gone on every later one, so a rerun could never pass.
        removed: list[str | None] = []
        if need.kind == "object":
            whole = need.names[0].removesuffix(" BODY")  # DROP PACKAGE and DROP TYPE remove the body too
            removed = [dropped.get((need.schema, kind, need.names[1])) for kind in (need.names[0], whole)]
        elif need.kind == "routine":
            removed = [dropped.get((need.schema, "PACKAGE", need.names[0]))]
        elif need.kind == "column":
            removed = [dropped_columns.get((need.schema, *need.names))]
            removed += [dropped.get((need.schema, relation, need.names[0])) for relation in _RELATION_TYPES]
        file = next((item for item in removed if item is not None), None)
        if file is not None:
            failures.append(
                f"needs[{index}] lists {need.label}, which this bundle drops itself ({file}); a rerun or --resume after the "
                "drop could never pass, so remove the entry"
            )
    return failures


def _drops_an_object(text: str) -> bool:
    """True when a statement of the text drops an object; a DROP clause of an ALTER statement does not count."""
    for match in _DROP_RE.finditer(text):
        statement = _STATEMENT_START_RE.split(text[:match.start()])[-1]
        if _ALTER_START_RE.search(statement) is None:
            return True
    return False


def _drop_warning(
    needs: Sequence[Need], steps: Sequence[BundleStep], step_texts: Mapping[str, str] | None
) -> list[str]:
    if needs:
        return []
    # A code file is scanned for a DROP statement next to its unit, not for dynamic SQL its unit may run one day.
    files = [
        step.rel_file for step in steps
        if step.section != "verify"
        and _drops_an_object(_statement_text(_step_text(step, step_texts), dynamic=step.section != "code"))
    ]
    if not files:
        return []
    verb = "drops" if len(files) == 1 else "drop"
    return [
        f'{", ".join(files)} {verb} an object, but release.json has no "needs": list what must already exist '
        "on the target, so the run refuses before it drops anything"
    ]


# --- The read-only test on the target -----------------------------------------


def _need_target(values: Mapping[str, str], env: str, need: Need, targets: Mapping[str, Target]) -> Target | None:
    """The target whose login owns or acts as the need's schema, or None when no profile lists that schema."""
    if need.schema in targets:
        return targets[need.schema]
    for operation in ("migration", "read"):
        try:
            return resolve_target(values, env, operation, schema=need.schema)
        except TargetResolutionError:
            continue
    return None


def _count_lines(source: str, conditions: Sequence[tuple[str, str]]) -> list[str]:
    where = " AND ".join(f"{column} = {_sql_literal(value)}" for column, value in conditions)
    return [
        f"  SELECT COUNT(*) INTO l_count FROM {source}",
        f"   WHERE {where};",
        "  l_item.put('found', l_count > 0);",
    ]


def _query_lines(sql: str, owner: str, session_schema: str) -> list[str]:
    """Run one validated query in its owner's schema; a query that fails counts as missing, so the others still run."""
    run: list[str] = []
    for line in sql.split("\n"):
        # One literal for each source line: SQLcl joins a line that ends in a hyphen to the next one.
        run += [f"      l_sql := l_sql || {_sql_literal(line[at:at + 1000])};" for at in range(0, len(line), 1000)]
        run.append("      l_sql := l_sql || CHR(10);")
    run += [
        "      EXECUTE IMMEDIATE 'SELECT COUNT(*) FROM (' || l_sql || ') WHERE ROWNUM = 1' INTO l_count;",
        "      l_item.put('found', l_count > 0);",
    ]
    hits = function_hits_query(sql)
    lines = ["  BEGIN", "    l_sql := NULL;", "    l_names := NULL;"]
    if owner != session_schema:
        lines.append(f"    EXECUTE IMMEDIATE 'ALTER SESSION SET CURRENT_SCHEMA = {owner}';")
    if hits:
        lines += [
            "    FOR r IN (SELECT n FROM (", hits, "    )) LOOP",
            "      l_names := SUBSTR(l_names || ' ' || r.n, 1, 1000);",
            "    END LOOP;",
        ]
    lines += [
        "    IF l_names IS NOT NULL THEN",
        "      l_item.put('found', FALSE);",
        f"      l_item.put('error', '{_FUNCTION_ERROR}:' || l_names);",
        "    ELSE",
        *run,
        "    END IF;",
        "  EXCEPTION WHEN OTHERS THEN",
        "    l_item.put('found', FALSE);",
        "    l_item.put('error', SQLERRM);",
        "  END;",
    ]
    if owner != session_schema:
        lines.append(f"  EXECUTE IMMEDIATE 'ALTER SESSION SET CURRENT_SCHEMA = {session_schema}';")
    return lines


def _render_needs_driver(target: Target, items: Sequence[tuple[int, Need, str]]) -> str:
    """A read-only driver that tests each (index, need, live owner) and prints one result for each."""
    lines = [
        "SET ECHO OFF",
        "SET FEEDBACK OFF",
        "SET HEADING OFF",
        "SET VERIFY OFF",
        "SET DEFINE OFF",
        "SET SQLBLANKLINES ON",
        "SET SERVEROUTPUT ON SIZE UNLIMITED",
        "WHENEVER SQLERROR EXIT FAILURE ROLLBACK",
        "WHENEVER OSERROR EXIT FAILURE ROLLBACK",
    ]
    if target.acts_as_other_schema:
        lines.append(f"ALTER SESSION SET CURRENT_SCHEMA = {target.schema};")
    lines += [
        "ALTER SESSION DISABLE COMMIT IN PROCEDURE;",
        "SET TRANSACTION READ ONLY;",
        "DECLARE",
        "  l_payload JSON_OBJECT_T := JSON_OBJECT_T();",
        "  l_id      JSON_OBJECT_T := JSON_OBJECT_T();",
        "  l_items   JSON_ARRAY_T  := JSON_ARRAY_T();",
        "  l_item    JSON_OBJECT_T;",
        "  l_count   NUMBER;",
        "  l_sql     CLOB;",
        "  l_names   VARCHAR2(1000);",
        "  l_out     CLOB;",
        "BEGIN",
        "  DBMS_OUTPUT.ENABLE(NULL);",
        *_plsql_identity_lines("l_id"),
        "  l_payload.put('identity', l_id);",
    ]
    for index, need, owner in items:
        lines += [
            f"  -- RELEASE_NEED {index} {need.label[:_LABEL_IN_DRIVER].rstrip(' -')}",
            "  l_item := JSON_OBJECT_T();",
            f"  l_item.put('index', {index});",
        ]
        if need.kind == "object":
            lines += _count_lines("ALL_OBJECTS", (("owner", owner), ("object_type", need.names[0]), ("object_name", need.names[1])))
        elif need.kind == "column":
            lines += _count_lines("ALL_TAB_COLUMNS", (("owner", owner), ("table_name", need.names[0]), ("column_name", need.names[1])))
        elif need.kind == "routine":
            lines += _count_lines("ALL_PROCEDURES", (
                ("owner", owner), ("object_type", "PACKAGE"), ("object_name", need.names[0]), ("procedure_name", need.names[1]),
            ))
        else:
            lines += _query_lines(need.sql, owner, target.schema)
        lines.append("  l_items.append(l_item);")
    lines += [
        "  l_payload.put('needs', l_items);",
        "  l_out := l_payload.to_clob();",
        *_plsql_emit_clob_lines("l_out", "NEEDS"),
        "END;",
        "/",
        "ALTER SESSION ENABLE COMMIT IN PROCEDURE;",
        driver_epilogue(False),
        "",
    ]
    return "\n".join(lines)


def _need_failure(need: Need, env: str, result: Mapping[str, Any], login: str) -> str:
    error = " ".join(str(result.get("error") or "").split())
    if need.kind == "query":
        if error.startswith(_FUNCTION_ERROR):
            error += "; a table alias with the name of a function counts too, so rename it"
        reason = f"the query failed on {env}: {error}" if error else f"the query returned no row on {env}"
        return f"needs: {need.label.removeprefix('query ')} ({reason})"
    return f"needs: {need.label} does not exist on {env}, or {login} cannot see it"


def _test_needs(
    needs: Sequence[Need],
    *,
    env: str,
    values: Mapping[str, str],
    targets: Mapping[str, Target],
    identities: Mapping[str, Mapping[str, str]],
    confirm_target: str | None,
    runner: Callable,
    work_dir: Path,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Test every need in one read-only session per login; returns the results and one failure per missing item."""
    fallback = next(iter(targets.values()), None)
    grouped: dict[Target, list[tuple[int, Need, str]]] = {}
    for index, need in enumerate(needs):
        own = _need_target(values, env, need, targets)
        target = own or fallback
        if target is None:
            raise ReleaseError(f"needs[{index}]: no {env} connection is configured for schema {need.schema}")
        grouped.setdefault(target, []).append((index, need, own.schema if own else need.schema))

    known = {(ident["db_unique_name"].upper(), ident["con_name"].upper()) for ident in identities.values()}
    results: dict[int, Mapping[str, Any]] = {}
    logins: dict[int, str] = {}
    for number, (target, items) in enumerate(grouped.items(), start=1):
        run_dir = work_dir / f"needs-{number}"
        if target not in targets.values():
            # A schema the bundle does not touch: prove its login reaches the same database before running a query there.
            identity, _objects = _fetch_schema_objects(runner, target, run_dir / "identity", [], environ=values)
            where = (identity["db_unique_name"].upper(), identity["con_name"].upper())
            if (known and where not in known) or (
                confirm_target is not None and where[0] != confirm_target.strip().upper()
            ):
                raise ReleaseError(
                    f"needs: the {env} login for schema {target.schema} reaches database {identity['db_unique_name']} "
                    f"(CON_NAME={identity['con_name']}), not the database of this release"
                )
        output = _run_driver(
            runner, target, run_dir, "release-needs.sql", _render_needs_driver(target, items), phase="inventory", environ=values
        )
        payload = _extract_framed_json(output, "NEEDS")
        _verify_live_identity(payload.get("identity") or {}, target)
        for item in payload.get("needs") or []:
            if isinstance(item, dict) and isinstance(item.get("index"), int):
                results[item["index"]] = item
        logins.update((index, target.expected_user) for index, _need, _owner in items)

    report: list[dict[str, Any]] = []
    failures: list[str] = []
    for index, need in enumerate(needs):
        result = results.get(index)
        if result is None:
            raise ReleaseError(f"needs[{index}]: the target returned no result for {need.label}")
        found = result.get("found") is True
        report.append({"need": need.label, "found": found})
        if not found:
            failures.append(_need_failure(need, env, result, logins[index]))
    return report, failures
