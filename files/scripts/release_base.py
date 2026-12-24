"""Constants, errors, data classes and the JSON and path helpers of `release`.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import re
import shutil
import stat
import subprocess
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db_targets import ORACLE_IDENTIFIER, Target
from .path_utils import PathReparseError, relative_to_root


ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = 1
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*\Z", re.ASCII)
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z", re.ASCII)
SQL_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$#]*", re.ASCII)
PLSQL_CODE_TYPE_RE = re.compile(
    r"(?im)^[ \t]*ALTER[ \t]+SESSION[ \t]+SET[ \t]+PLSQL_CODE_TYPE[ \t]*=[ \t]*INTERPRETED[ \t]*;?[ \t]*\r?\n?"
)
PLSQL_CODE_TYPE_ANY_RE = re.compile(r"(?is)\bALTER\s+SESSION\s+SET\s+PLSQL_CODE_TYPE\s*=\s*INTERPRETED\b")
_TRIGGER_ENABLE_TAIL_RE = re.compile(
    r"(?is)\n/\s*\n[ \t]*ALTER[ \t]+TRIGGER\b[^\n;]*\bENABLE\s*;?\s*\Z"
)
_TRIGGER_DISABLE_TAIL_RE = re.compile(
    r"(?is)\n/\s*\n[ \t]*ALTER[ \t]+TRIGGER\b[^\n;]*\bDISABLE\s*;?\s*\Z"
)

CODE_MODES = frozenset({"new", "replace", "patch"})
ENVIRONMENTS = ("dev", "staging", "prod")
SUPPORTED_OBJECT_TYPES = {
    "PACKAGE": "PACKAGE",
    "PACKAGE_SPEC": "PACKAGE",
    "PACKAGE SPEC": "PACKAGE",
    "PACKAGE BODY": "PACKAGE BODY",
    "PACKAGE_BODY": "PACKAGE BODY",
    "PROCEDURE": "PROCEDURE",
    "FUNCTION": "FUNCTION",
    "TRIGGER": "TRIGGER",
    "VIEW": "VIEW",
    "TYPE": "TYPE",
    "TYPE_SPEC": "TYPE",
    "TYPE SPEC": "TYPE",
    "TYPE BODY": "TYPE BODY",
    "TYPE_BODY": "TYPE BODY",
}
BACKUP_OBJECT_TYPES = {
    **SUPPORTED_OBJECT_TYPES,
    "TABLE": "TABLE",
    "INDEX": "INDEX",
    "SEQUENCE": "SEQUENCE",
    "SYNONYM": "SYNONYM",
    "MATERIALIZED VIEW": "MATERIALIZED VIEW",
    "MATERIALIZED_VIEW": "MATERIALIZED VIEW",
}
_DDL_IDENT_PART = r'(?:"[A-Za-z0-9_$#]+"|[A-Za-z][A-Za-z0-9_$#]*)'
_DDL_QUALIFIED_IDENT = rf"({_DDL_IDENT_PART})(?:\s*\.\s*({_DDL_IDENT_PART}))?"
# DROP <type> <name>: group 1 is the type, 2 and 3 the (qualified) name.
_DDL_DROP_RE = re.compile(
    rf"(?is)\bDROP\s+(PACKAGE\s+BODY|TYPE\s+BODY|MATERIALIZED\s+VIEW|TABLE|TRIGGER|VIEW|INDEX|SEQUENCE|SYNONYM|PROCEDURE"
    rf"|FUNCTION|PACKAGE|TYPE)\s+(?:IF\s+EXISTS\s+)?{_DDL_QUALIFIED_IDENT}"
)
_SQL_COMMENT_RE = re.compile(r"/\*.*?\*/|--[^\r\n]*", re.DOTALL)
# A comment, a string (plain or q-quoted) or a quoted name. Matching strings too keeps '/*' and '--' inside them.
_SQL_COMMENT_OR_STRING_RE = re.compile(
    r"(?P<comment>/\*.*?\*/|--[^\r\n]*)"
    r"|(?P<string>(?<![A-Za-z0-9_$#])[nN]?[qQ]'(?:\[.*?\]|\{.*?\}|\(.*?\)|<.*?>|(?P<mark>[^\s\[{(<]).*?(?P=mark))'|'(?:[^']|'')*')"
    r'|"[^"]*"',
    re.DOTALL,
)
SECTION_DIRS = (
    ("ddl", "01-ddl"),
    ("code", "02-code"),
    ("ords", "03-ords"),
    ("verify", "04-verify"),
)
_GIT_ENV_DROP = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NAMESPACE"})


INTERRUPTED_MESSAGE = "interrupted (Ctrl-C or a termination signal)"


class ReleaseError(RuntimeError):
    """Refusal or validation error during a release operation (exit 1)."""


class ReleaseUsageError(ValueError):
    """Usage or configuration error (exit 2)."""


@dataclass(frozen=True)
class BundleStep:
    section: str
    schema: str
    rel_file: str
    path: Path
    object_type: str | None = None
    object_name: str | None = None
    mode: str | None = None
    base_sha256: str | None = None
    objects: tuple[tuple[str, str], ...] = ()
    # ASHARIF 2026-11-30: code entries only. supersedes names older (bundle, file) entries this one replaces;
    # superseded_by names the newer (bundle, file) entry that replaces this one (such a step is never applied).
    supersedes: tuple[tuple[str, str], ...] = ()
    superseded_by: tuple[str, str] | None = None


@dataclass(frozen=True)
class PreflightResult:
    manifest: dict[str, Any]
    steps: list[BundleStep]
    schemas: list[str]
    apps: list[int]
    targets: dict[str, Target]
    identities: dict[str, dict[str, str]]
    fetched_by_schema: dict[str, dict[tuple[str, str], dict[str, Any]]]
    failures: list[str]
    pinned_step_texts: dict[str, str] | None
    ords_backup_coverage: str
    ords_backing_objects: str
    ords_metadata_coverage: str
    unbacked_ords_steps: list[str]
    materialized_app_dirs: dict[int, Path]
    # ASHARIF 2026-11-25: per-environment state: what this run applies, skips and re-applies after drift.
    to_apply: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    drifted: list[str] = field(default_factory=list)
    current_shas: dict[str, str] = field(default_factory=dict)
    bundle_steps: list[BundleStep] = field(default_factory=list)
    execution_plan: list[dict[str, str]] = field(default_factory=list)
    resume_baseline: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    app_shas: dict[int, str] = field(default_factory=dict)
    apps_to_deploy: list[int] = field(default_factory=list)
    env_state: dict[str, Any] | None = None
    staging_proof: str = "not-applicable"
    # ASHARIF 2026-11-25: --resume skips 01-ddl steps a failed run already finished (state/<env>.partial.json).
    resumed: list[str] = field(default_factory=list)
    resume_changed: list[str] = field(default_factory=list)
    partial: dict[str, Any] | None = None
    # ASHARIF 2026-11-26: every 01-ddl file of the bundle in order (not only the ones this run applies)
    ddl_files: list[str] = field(default_factory=list)
    # ASHARIF 2026-11-30: superseded code steps (listed, never applied) and the cross-bundle notes
    superseded: list[BundleStep] = field(default_factory=list)
    gate_notes: list[str] = field(default_factory=list)
    duplicate_notes: list[str] = field(default_factory=list)
    # warnings never refuse; needs holds one {"need", "found"} for each entry tested on the target
    warnings: list[str] = field(default_factory=list)
    needs: list[dict[str, Any]] = field(default_factory=list)
    # The record of a failed run that this run repeats without --resume (state/<env>.partial.json, or scratch/ for prod).
    failed_record: dict[str, Any] | None = None
    # Set when a run that asks for the staging proof would refuse; `check` prints it as a warning.
    proof_refusal: str | None = None


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _unique_run_id() -> str:
    return f"{_utc_stamp()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _validate_slug(raw: str) -> str:
    if (
        not isinstance(raw, str)
        or not raw
        or ".." in raw
        or raw.startswith(".")
        or raw.endswith(".")
        or raw.endswith(".lock")
        or "//" in raw
    ):
        raise ReleaseUsageError(f"invalid release slug: {raw!r}")
    if SLUG_RE.fullmatch(raw) is None:
        raise ReleaseUsageError(f"release slug must match [a-z0-9][a-z0-9._-]*: {raw!r}")
    git_exe = shutil.which("git")
    if git_exe:
        proc = subprocess.run(
            [git_exe, "check-ref-format", f"refs/tags/release/{raw}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
        )
        if proc.returncode != 0:
            raise ReleaseUsageError(f"release slug is not valid for a Git release tag: {raw!r}")
    return raw


def _parse_bundle_slug(bundle: str) -> str:
    text = bundle.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if text.startswith("releases/"):
        text = text[len("releases/"):]
    text = text.rstrip("/")
    return _validate_slug(text)


def _normalize_object_spec(
    spec: str,
    *,
    allowed_types: Mapping[str, str] = SUPPORTED_OBJECT_TYPES,
) -> tuple[str, str]:
    if not isinstance(spec, str) or ":" not in spec:
        raise ReleaseUsageError("--object must use TYPE:NAME (for example PACKAGE_BODY:ORDERS_PKG)")
    raw_type, raw_name = spec.split(":", 1)
    norm_type_key = " ".join(raw_type.strip().upper().replace("_", " ").split())
    object_type = allowed_types.get(norm_type_key)
    if object_type is None:
        raise ReleaseUsageError(f"unsupported object type: {raw_type!r}")
    object_name = raw_name.strip().upper()
    if ORACLE_IDENTIFIER.fullmatch(object_name) is None:
        raise ReleaseUsageError(f"object name must be an uppercase Oracle identifier: {raw_name!r}")
    return object_type, object_name


def _parse_step_objects(raw_objects: Any, *, label: str) -> tuple[tuple[str, str], ...]:
    if raw_objects is None:
        return ()
    if not isinstance(raw_objects, list):
        raise ReleaseError(f"{label} must be a list")
    parsed: list[tuple[str, str]] = []
    for item_idx, item in enumerate(raw_objects):
        if isinstance(item, str):
            try:
                pair = _normalize_object_spec(item, allowed_types=BACKUP_OBJECT_TYPES)
            except ReleaseUsageError as exc:
                raise ReleaseError(f"{label}[{item_idx}]: {exc}") from exc
        elif isinstance(item, dict):
            raw_type = item.get("objectType")
            raw_name = item.get("objectName")
            if not isinstance(raw_type, str):
                raise ReleaseError(f"{label}[{item_idx}].objectType is invalid: {raw_type!r}")
            norm_type_key = " ".join(raw_type.strip().upper().replace("_", " ").split())
            object_type = BACKUP_OBJECT_TYPES.get(norm_type_key)
            if object_type is None:
                raise ReleaseError(f"{label}[{item_idx}].objectType is unsupported: {raw_type!r}")
            if not isinstance(raw_name, str):
                raise ReleaseError(f"{label}[{item_idx}].objectName is invalid: {raw_name!r}")
            object_name = raw_name.strip().upper()
            if ORACLE_IDENTIFIER.fullmatch(object_name) is None:
                raise ReleaseError(f"{label}[{item_idx}].objectName must be an uppercase Oracle identifier: {raw_name!r}")
            pair = (object_type, object_name)
        else:
            raise ReleaseError(f"{label}[{item_idx}] must be an object or 'TYPE:NAME' string")
        if pair not in parsed:
            parsed.append(pair)
    return tuple(parsed)


def _strip_sql_comments(sql_text: str) -> str:
    """The SQL text without its comments; a comment mark inside a string is text and stays."""
    return _SQL_COMMENT_OR_STRING_RE.sub(lambda match: " " if match["comment"] else match[0], sql_text)


def _clean_ddl_ident(raw: str | None) -> str | None:
    if not raw:
        return None
    val = raw.strip().strip('"').strip().upper()
    return val if ORACLE_IDENTIFIER.fullmatch(val) is not None else None


def _split_ddl_schema_obj(first: str, second: str | None, default_schema: str) -> tuple[str, str] | None:
    if second is not None:
        schema = _clean_ddl_ident(first)
        obj = _clean_ddl_ident(second)
    else:
        schema = default_schema
        obj = _clean_ddl_ident(first)
    if schema is None or obj is None:
        return None
    return schema, obj


def _extract_ddl_created_objects(sql_text: str, default_schema: str) -> list[tuple[str, str, str]]:
    """(schema, type, name) of every object the SQL text creates, also inside EXECUTE IMMEDIATE."""
    created: list[tuple[str, str, str]] = []
    for match in re.finditer(
        rf"(?is)\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:FORCE|NOFORCE|EDITIONABLE|NONEDITIONABLE|UNIQUE|BITMAP|GLOBAL\s+TEMPORARY|PRIVATE)\s+)*(PACKAGE\s+BODY|TYPE\s+BODY|MATERIALIZED\s+VIEW|VIEW|TRIGGER|INDEX|SEQUENCE|SYNONYM|PROCEDURE|FUNCTION|PACKAGE|TYPE|TABLE)\s+(?:IF\s+NOT\s+EXISTS\s+)?{_DDL_QUALIFIED_IDENT}",
        _strip_sql_comments(sql_text),
    ):
        split = _split_ddl_schema_obj(match.group(2), match.group(3), default_schema)
        if split:
            created.append((split[0], " ".join(match.group(1).upper().split()), split[1]))
    return created


def _extract_ddl_candidate_objects(sql_text: str, default_schema: str) -> list[tuple[str, str, str]]:
    """Extract candidate existing object references from 01-ddl/ SQL for pre-apply backup."""
    cleaned = _strip_sql_comments(sql_text)
    candidates: list[tuple[str, str, str]] = []

    def _add(schema: str, obj_type: str, obj_name: str) -> None:
        item = (schema, obj_type, obj_name)
        if item not in candidates:
            candidates.append(item)

    for match in re.finditer(
        rf"(?is)\bALTER\s+(TABLE|VIEW|TRIGGER|INDEX|SEQUENCE|PACKAGE|PROCEDURE|FUNCTION|TYPE|MATERIALIZED\s+VIEW)\s+{_DDL_QUALIFIED_IDENT}",
        cleaned,
    ):
        obj_type = " ".join(match.group(1).upper().split())
        split = _split_ddl_schema_obj(match.group(2), match.group(3), default_schema)
        if split:
            _add(split[0], obj_type, split[1])

    for match in _DDL_DROP_RE.finditer(cleaned):
        obj_type = " ".join(match.group(1).upper().split())
        split = _split_ddl_schema_obj(match.group(2), match.group(3), default_schema)
        if split:
            _add(split[0], obj_type, split[1])

    for item in _extract_ddl_created_objects(sql_text, default_schema):
        _add(*item)

    for match in re.finditer(
        rf"(?is)\bGRANT\s+([^;]+?)\s+ON\s+(?!DIRECTORY\b){_DDL_QUALIFIED_IDENT}\s+TO\b",
        cleaned,
    ):
        privs = match.group(1).upper()
        split = _split_ddl_schema_obj(match.group(2), match.group(3), default_schema)
        if not split:
            continue
        has_exec = "EXECUTE" in privs
        has_table_priv = any(k in privs for k in ("SELECT", "INSERT", "UPDATE", "DELETE", "ALTER", "INDEX", "REFERENCES", "READ", "WRITE"))
        if has_exec and not has_table_priv:
            cand_types = ("PACKAGE", "PROCEDURE", "FUNCTION", "TYPE")
        elif has_exec:
            cand_types = ("TABLE", "VIEW", "SEQUENCE", "MATERIALIZED VIEW", "PACKAGE", "PROCEDURE", "FUNCTION", "TYPE")
        else:
            cand_types = ("TABLE", "VIEW", "SEQUENCE", "MATERIALIZED VIEW")
        for cand_type in cand_types:
            _add(split[0], cand_type, split[1])

    return candidates


def _validate_schema_name(schema: str) -> str:
    value = schema.strip().upper()
    if ORACLE_IDENTIFIER.fullmatch(value) is None:
        raise ReleaseUsageError(f"schema must be an uppercase Oracle identifier: {schema!r}")
    return value


def _write_json_lf(path: Path, payload: Mapping[str, Any]) -> None:
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")


def _parse_json_object_bytes(raw_bytes: bytes, label: str) -> dict[str, Any]:
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReleaseError(f"cannot read {label}: {exc}") from exc
    if raw.startswith("\ufeff"):
        raise ReleaseError(f"{label} must not contain a UTF-8 BOM")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReleaseError(f"{label} is not valid JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise ReleaseError(f"{label} must be a JSON object")
    return data


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ReleaseError(f"{label} is missing or not a regular file: {path}")
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise ReleaseError(f"cannot read {label}: {exc}") from exc
    return _parse_json_object_bytes(raw_bytes, label)


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ReleaseError(f"cannot inspect path component {path}: {exc}") from exc
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return path.is_symlink() or bool(getattr(metadata, "st_file_attributes", 0) & reparse_flag)


def _assert_no_symlinks_in_tree(root: Path, candidate: Path) -> None:
    current = root
    if _is_reparse_or_symlink(current):
        raise ReleaseError(f"symbolic link or reparse point is not allowed: {current}")
    for part in candidate.relative_to(root).parts:
        current = current / part
        if _is_reparse_or_symlink(current):
            raise ReleaseError(f"symbolic link or reparse point is not allowed: {current}")


def _safe_bundle_dir(repo_root: Path, slug: str) -> Path:
    releases_root = repo_root / "releases"
    candidate = releases_root / slug
    try:
        rel = relative_to_root(candidate, releases_root)
    except (PathReparseError, ValueError) as exc:
        raise ReleaseError(f"unsafe release bundle path for {slug!r}: {exc}") from exc
    if rel.as_posix() != slug:
        raise ReleaseError(f"unsafe release bundle path for {slug!r}")
    if _is_reparse_or_symlink(releases_root) or _is_reparse_or_symlink(candidate):
        raise ReleaseError(f"release bundle directory cannot be a symlink: {candidate}")
    return candidate


def _resolve_section_file(
    bundle_dir: Path,
    subdir: str,
    raw_file: str,
    *,
    require_on_disk: bool = True,
) -> tuple[str, Path]:
    if not isinstance(raw_file, str) or not raw_file.strip() or "\\" in raw_file or raw_file.startswith("/"):
        raise ReleaseError(f"invalid relative bundle file path: {raw_file!r}")
    norm = raw_file.strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if norm.startswith(subdir + "/"):
        inner = norm[len(subdir) + 1 :]
    else:
        inner = norm
    if not inner or inner.startswith("/") or any(part in {"", ".", ".."} for part in inner.split("/")):
        raise ReleaseError(f"invalid file path {raw_file!r} under {subdir}/")
    section_root = bundle_dir / subdir
    candidate = section_root / inner
    try:
        rel = relative_to_root(candidate, section_root)
    except (PathReparseError, ValueError) as exc:
        raise ReleaseError(f"file path escapes {subdir}/: {raw_file!r}") from exc
    if _is_reparse_or_symlink(bundle_dir) or _is_reparse_or_symlink(section_root) or _is_reparse_or_symlink(candidate):
        raise ReleaseError(f"referenced bundle file cannot be a symlink: {subdir}/{rel.as_posix()}")
    if require_on_disk and not candidate.is_file():
        raise ReleaseError(f"referenced bundle file is missing or not a regular file: {subdir}/{rel.as_posix()}")
    return f"{subdir}/{rel.as_posix()}", candidate


@contextlib.contextmanager
def _acquire_release_lock(lock_path: Path, slug: str) -> Iterator[None]:
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ReleaseError(
                    f"Another release run for '{slug}' is already in progress ({lock_path})"
                ) from exc
        else:
            fcntl = importlib.import_module("fcntl")

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise ReleaseError(
                    f"Another release run for '{slug}' is already in progress ({lock_path})"
                ) from exc
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl = importlib.import_module("fcntl")

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)
