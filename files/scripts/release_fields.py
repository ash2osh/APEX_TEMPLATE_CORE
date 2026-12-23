"""The release folder fields of `release.json`: `needs`, `environments`, `features` and `acceptsChanges`.

Part of `scripts.release`. Every field is optional, so a release.json written before them keeps working.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .db_targets import ORACLE_IDENTIFIER
from .read_only_query import QueryError, prepare_query
from .release_base import BACKUP_OBJECT_TYPES, ENVIRONMENTS, ReleaseError

# The keys each type of need takes; every one is required, except the schema of a query.
NEED_KEYS = {
    "object": ("schema", "objectType", "name"),
    "column": ("schema", "table", "column"),
    "routine": ("schema", "package", "name"),
    "query": ("schema", "sql", "message"),
}


@dataclass(frozen=True)
class Need:
    """One thing that must already exist on the target before the bundle runs."""

    kind: str
    schema: str
    label: str
    names: tuple[str, ...] = ()  # object: (type, name); column: (table, column); routine: (package, name)
    sql: str = ""


def parse_environments(manifest: Mapping[str, Any]) -> list[str]:
    """The environments the bundle may run on, in dev, staging, prod order. A missing field means all three."""
    if "environments" not in manifest:
        return list(ENVIRONMENTS)
    raw = manifest["environments"]
    if not isinstance(raw, list) or not raw or any(item not in ENVIRONMENTS for item in raw):
        raise ReleaseError(
            f"release.json 'environments' must be a non-empty list of {', '.join(ENVIRONMENTS)}, got {raw!r}"
        )
    return [env for env in ENVIRONMENTS if env in raw]


def parse_features(manifest: Mapping[str, Any]) -> list[str]:
    raw = manifest.get("features", [])
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item.strip() for item in raw):
        raise ReleaseError("release.json 'features' must be a list of short, non-empty texts")
    return [" ".join(item.split()) for item in raw]


def parse_accepts_changes(manifest: Mapping[str, Any]) -> bool:
    raw = manifest.get("acceptsChanges", True)
    if not isinstance(raw, bool):
        raise ReleaseError(f"release.json 'acceptsChanges' must be true or false, got {raw!r}")
    return raw


def _need_identifier(entry: Mapping[str, Any], key: str, label: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or ORACLE_IDENTIFIER.fullmatch(value) is None:
        raise ReleaseError(f"release.json '{label}.{key}' must be an uppercase Oracle identifier, got {value!r}")
    return value


def _parse_need(entry: Any, label: str, schemas: Sequence[str]) -> Need:
    if not isinstance(entry, dict):
        raise ReleaseError(f"release.json {label} must be an object")
    kind = entry.get("type")
    if not isinstance(kind, str) or kind not in NEED_KEYS:
        raise ReleaseError(f"release.json {label}.type must be one of {', '.join(NEED_KEYS)}, got {kind!r}")
    unknown = sorted(set(entry) - {"type", *NEED_KEYS[kind]})
    if unknown:
        raise ReleaseError(
            f"release.json '{label}' has unknown key(s) {', '.join(unknown)}; a {kind} takes {', '.join(NEED_KEYS[kind])}"
        )
    if kind == "query":
        message = entry.get("message")
        if not isinstance(message, str) or not message.strip():
            raise ReleaseError(f"release.json '{label}.message' must say what the query proves")
        sql = entry.get("sql")
        try:
            prepared = prepare_query(sql if isinstance(sql, str) else "")
        except QueryError as exc:
            raise ReleaseError(f"release.json '{label}.sql' is refused: {exc}") from exc
        if "schema" in entry:
            schema = _need_identifier(entry, "schema", label)
        elif len(schemas) == 1:
            schema = schemas[0]
        else:
            raise ReleaseError(f"release.json '{label}.schema' is required: the bundle does not have exactly one schema")
        return Need(kind, schema, f"query {' '.join(message.split())}", sql=prepared)

    schema = _need_identifier(entry, "schema", label)
    if kind == "object":
        raw_type = entry.get("objectType")
        object_type = BACKUP_OBJECT_TYPES.get(" ".join(raw_type.upper().replace("_", " ").split())) if isinstance(raw_type, str) else None
        if object_type is None:
            supported = ", ".join(sorted(set(BACKUP_OBJECT_TYPES.values())))
            raise ReleaseError(f"release.json '{label}.objectType' must be one of {supported}, got {raw_type!r}")
        name = _need_identifier(entry, "name", label)
        return Need(kind, schema, f"object {schema}.{name} ({object_type})", (object_type, name))
    first, second = (_need_identifier(entry, key, label) for key in NEED_KEYS[kind][1:])
    return Need(kind, schema, f"{kind} {schema}.{first}.{second}", (first, second))


def parse_needs(manifest: Mapping[str, Any], schemas: Sequence[str]) -> list[Need]:
    raw = manifest.get("needs", [])
    if not isinstance(raw, list):
        raise ReleaseError("release.json 'needs' must be a list")
    return [_parse_need(entry, f"needs[{index}]", schemas) for index, entry in enumerate(raw)]


def check_fields(manifest: Mapping[str, Any], schemas: Sequence[str]) -> None:
    """Refuse a malformed field, so that every command that reads the bundle reports it."""
    parse_environments(manifest)
    parse_features(manifest)
    parse_accepts_changes(manifest)
    parse_needs(manifest, schemas)


def environment_problem(slug: str, manifest: Mapping[str, Any], env: str) -> str | None:
    """Why the bundle may not run on this environment, or None when it may."""
    allowed = parse_environments(manifest)
    if env not in allowed:
        return f"{slug} may not run on {env} (environments: {', '.join(allowed)})"
    if env == "prod" and "staging" not in allowed:
        return (
            f"{slug} lists prod without \"staging\" in environments, so production could never get its staging proof; "
            'add "staging" to environments in release.json'
        )
    return None
