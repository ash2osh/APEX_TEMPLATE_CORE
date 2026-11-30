"""Per-environment release state for Lean release bundles.

ASHARIF 2026-11-25: each bundle records, per environment, what the runner applied there
(releases/<slug>/state/<env>.json). Pure functions only: no database access. The runner in
scripts/release.py decides what to apply from these records and writes them after a fully
successful run. See docs/superpowers/specs/2026-11-25-release-state-design.md.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATE_SCHEMA_VERSION = 1
STATE_DIR = "state"
STATE_ENVIRONMENTS = ("dev", "staging", "prod")


class StateError(Exception):
    """A state file that cannot be trusted (corrupt, wrong bundle or environment)."""


def text_sha256(text: str) -> str:
    """Fingerprint of a bundle file: sha256 of its text with line endings normalised to LF."""
    normalised = text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


def _app_dirs(repo_root: Path, app_id: int) -> list[Path]:
    apps_dir = repo_root / "apps"
    if not apps_dir.is_dir():
        return []
    found = [p for p in apps_dir.glob(f"*/{app_id}") if p.is_dir() and not p.is_symlink()]
    direct = apps_dir / str(app_id)
    if direct.is_dir() and not direct.is_symlink():
        found.append(direct)
    return sorted(found)


# ASHARIF 2026-11-26: an app ID with two source folders (apps/OLD/<id> left behind after the app moved
# schema) would be fingerprinted as one mixed tree. check/run refuse that until the stale folder is removed.
def app_dir_conflict(repo_root: Path, app_id: int) -> str | None:
    """Refusal text when more than one folder holds app_id, else None."""
    dirs = _app_dirs(repo_root, app_id)
    if len(dirs) <= 1:
        return None
    names = ", ".join(d.relative_to(repo_root).as_posix() for d in dirs)
    return (
        f"APEX app {app_id} has more than one source folder ({names}); "
        "remove the stale one (for example the folder left behind after the app moved schema), then rerun"
    )


def app_source_sha256(repo_root: Path, app_id: int, app_dir: Path | None = None) -> str:
    """Fingerprint of an app's source tree: sorted relative paths and bytes. No source → sha256 of nothing."""
    digest = hashlib.sha256()
    dirs = [app_dir] if app_dir is not None else _app_dirs(repo_root, app_id)
    for base in dirs:
        files = sorted(
            (p for p in base.rglob("*") if p.is_file() and not p.is_symlink()),
            key=lambda p: p.relative_to(base).as_posix(),
        )
        for path in files:
            rel = path.relative_to(base).as_posix().encode("utf-8")
            data = path.read_bytes()
            digest.update(len(rel).to_bytes(8, "big") + rel)
            digest.update(len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


# ASHARIF 2026-11-26: state and partial records name the database they were written on, per schema.
# A record with no name (older files) is never refused.
def recorded_databases(identities: Mapping[str, Any] | None) -> dict[str, str]:
    """{schema: DB_UNIQUE_NAME} from a record's identities map; entries without a name are left out."""
    out: dict[str, str] = {}
    for schema, entry in (identities or {}).items():
        name = entry.get("dbUniqueName") if isinstance(entry, dict) else None
        if isinstance(name, str) and name.strip():
            out[str(schema)] = name.strip()
    return out


def database_conflicts(recorded: Mapping[str, str], live: Mapping[str, str]) -> list[tuple[str, str, str]]:
    """(schema, recorded, live) for every schema whose recorded database differs from the live one."""
    out: list[tuple[str, str, str]] = []
    for schema, name in recorded.items():
        now = live.get(schema, "")
        if now and name.casefold() != now.casefold():
            out.append((schema, name, now))
    return out


def state_path(bundle_dir: Path, env: str) -> Path:
    if env not in STATE_ENVIRONMENTS:
        raise ValueError(f"unknown environment for release state: {env!r}")
    return bundle_dir / STATE_DIR / f"{env}.json"


def load_state(bundle_dir: Path, slug: str, env: str) -> dict[str, Any] | None:
    """Read state/<env>.json, or None when the environment never had a successful run."""
    path = state_path(bundle_dir, env)
    label = f"releases/{slug}/{STATE_DIR}/{env}.json"
    for candidate in (path.parent, path):
        if candidate.is_symlink():
            raise StateError(f"{label}: symlinks are not allowed")
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateError(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise StateError(f"{label} must be a JSON object")
    if data.get("schemaVersion") != STATE_SCHEMA_VERSION:
        raise StateError(f"{label} schemaVersion must be {STATE_SCHEMA_VERSION}")
    if data.get("slug") != slug:
        raise StateError(f"{label} slug {data.get('slug')!r} does not match bundle {slug!r}")
    if data.get("env") != env:
        raise StateError(f"{label} env {data.get('env')!r} does not match {env!r}")
    if not isinstance(data.get("steps", {}), dict):
        raise StateError(f"{label} 'steps' must be an object")
    if not isinstance(data.get("apps", {}), dict):
        raise StateError(f"{label} 'apps' must be an object")
    return data


def write_state(bundle_dir: Path, env: str, state: Mapping[str, Any]) -> None:
    """Write state/<env>.json atomically (temp file and rename), keys sorted, LF."""
    path = state_path(bundle_dir, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{env}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _recorded_sha(env_state: Mapping[str, Any] | None, rel_file: str) -> str | None:
    if not env_state:
        return None
    entry = (env_state.get("steps") or {}).get(rel_file)
    return entry.get("sha256") if isinstance(entry, dict) else None


def select_steps(
    current: Mapping[str, str], env_state: Mapping[str, Any] | None, *, full: bool
) -> tuple[list[str], list[str]]:
    """Split bundle files into (to apply, skipped), keeping bundle order."""
    to_apply: list[str] = []
    skipped: list[str] = []
    for rel_file, sha in current.items():
        if not full and _recorded_sha(env_state, rel_file) == sha:
            skipped.append(rel_file)
        else:
            to_apply.append(rel_file)
    return to_apply, skipped


# ASHARIF 2026-11-30: a superseded step is never applied, so it is neither a mismatch nor a drift candidate.
def staging_mismatches(
    current: Mapping[str, str],
    app_shas: Mapping[int, str],
    staging_state: Mapping[str, Any] | None,
    *,
    superseded: Iterable[str] = (),
) -> list[str]:
    """Bundle files and apps whose current fingerprint differs from what staging received."""
    skip = set(superseded)
    out = [rel for rel, sha in current.items() if rel not in skip and _recorded_sha(staging_state, rel) != sha]
    apps = (staging_state or {}).get("apps") or {}
    for app_id, sha in app_shas.items():
        entry = apps.get(str(app_id))
        if not isinstance(entry, dict) or entry.get("sourceSha256") != sha:
            out.append(f"app {app_id}")
    return out


def effective_status(
    manifest: Mapping[str, Any],
    current: Mapping[str, str],
    app_shas: Mapping[int, str],
    staging_state: Mapping[str, Any] | None,
    *,
    superseded: Iterable[str] = (),
) -> tuple[str, list[str]]:
    """Status as the files show it: draft, staged, stale (staged but changed since) or deployed."""
    status = manifest.get("status")
    if status == "deployed":
        return "deployed", []
    mismatches = staging_mismatches(current, app_shas, staging_state, superseded=superseded)
    if status == "staged":
        return ("stale", mismatches) if mismatches else ("staged", [])
    return "draft", mismatches


def merge_state(
    previous: Mapping[str, Any] | None,
    *,
    slug: str,
    env: str,
    current: Mapping[str, str],
    applied: Iterable[str],
    live_hashes: Mapping[str, str],
    app_shas_deployed: Mapping[int, str],
    run: Mapping[str, Any],
    at: str,
    commit: str,
    superseded: Iterable[str] = (),
) -> dict[str, Any]:
    """New state after a successful run: applied files updated, skipped ones kept, removed ones dropped.

    A superseded file (ASHARIF 2026-11-30) is never applied here: its earlier record is kept unchanged and
    no record is added for it.
    """
    applied_set = set(applied)
    old_steps = (previous or {}).get("steps") or {}
    steps: dict[str, Any] = {}
    for rel_file, sha in current.items():
        if rel_file in applied_set:
            entry: dict[str, Any] = {"sha256": sha, "at": at, "commit": commit}
            if rel_file in live_hashes:
                entry["liveSha256"] = live_hashes[rel_file]
            steps[rel_file] = entry
        elif isinstance(old_steps.get(rel_file), dict):
            steps[rel_file] = dict(old_steps[rel_file])
    for rel_file in superseded:
        if rel_file not in steps and isinstance(old_steps.get(rel_file), dict):
            steps[rel_file] = dict(old_steps[rel_file])
    apps = {k: dict(v) for k, v in ((previous or {}).get("apps") or {}).items() if isinstance(v, dict)}
    for app_id, sha in app_shas_deployed.items():
        apps[str(app_id)] = {"sourceSha256": sha, "at": at}
    return {
        "schemaVersion": STATE_SCHEMA_VERSION,
        "slug": slug,
        "env": env,
        "lastRun": dict(run),
        "steps": steps,
        "apps": apps,
    }


# ASHARIF 2026-11-25: a failed DEV/staging run keeps the 01-ddl steps that finished in
# state/<env>.partial.json. state/<env>.json still describes successful runs only; the
# partial record is read only by `release run --resume` and deleted after a successful run.
PARTIAL_KIND = "partial"


def partial_path(bundle_dir: Path, env: str) -> Path:
    if env not in ("dev", "staging"):
        raise ValueError(f"no partial record for environment {env!r} (production always runs the whole bundle)")
    return bundle_dir / STATE_DIR / f"{env}.partial.json"


def load_partial(bundle_dir: Path, slug: str, env: str) -> dict[str, Any] | None:
    """Read state/<env>.partial.json, or None when no failed run left one."""
    path = partial_path(bundle_dir, env)
    label = f"releases/{slug}/{STATE_DIR}/{env}.partial.json"
    for candidate in (path.parent, path):
        if candidate.is_symlink():
            raise StateError(f"{label}: symlinks are not allowed")
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateError(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("kind") != PARTIAL_KIND:
        raise StateError(f"{label} must be a JSON object with kind 'partial'")
    if data.get("schemaVersion") != STATE_SCHEMA_VERSION:
        raise StateError(f"{label} schemaVersion must be {STATE_SCHEMA_VERSION}")
    if data.get("slug") != slug:
        raise StateError(f"{label} slug {data.get('slug')!r} does not match bundle {slug!r}")
    if data.get("env") != env:
        raise StateError(f"{label} env {data.get('env')!r} does not match {env!r}")
    if not isinstance(data.get("steps"), dict):
        raise StateError(f"{label} 'steps' must be an object")
    return data


PARTIAL_STALE_DAYS = 7


def record_age_days(at: Any, now: datetime) -> float | None:
    """Whole-second age in days of an ISO-8601 UTC timestamp ('...Z'), or None when it cannot be read."""
    if not isinstance(at, str):
        return None
    try:
        when = datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return round((now - when).total_seconds() / 86400, 1)


def resumable_steps(
    partial: Mapping[str, Any] | None, current: Mapping[str, str], ddl_files: Iterable[str]
) -> tuple[list[str], list[str]]:
    """Split the partial record into (still finished, changed since): only 01-ddl files whose text is unchanged resume."""
    finished: list[str] = []
    changed: list[str] = []
    steps = (partial or {}).get("steps") or {}
    ddl_set = set(ddl_files)
    for rel_file, sha in current.items():
        entry = steps.get(rel_file)
        if rel_file not in ddl_set or not isinstance(entry, dict):
            continue
        (finished if entry.get("sha256") == sha else changed).append(rel_file)
    return finished, changed


def build_partial(
    *,
    slug: str,
    env: str,
    current: Mapping[str, str],
    finished: Iterable[str],
    previous: Mapping[str, Any] | None,
    at: str,
    commit: str,
    error: str,
    identities: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Partial record after a failed run: earlier finished steps that still match, plus this run's finished steps.

    Earlier steps are carried over only when the earlier record names the same databases: a step finished
    on another database must not be skipped by --resume here.
    """
    live = recorded_databases({schema: {"dbUniqueName": ident.get("db_unique_name", "")} for schema, ident in (identities or {}).items()})
    old = (previous or {}).get("steps") or {}
    if database_conflicts(recorded_databases((previous or {}).get("identities")), live):
        old = {}
    steps: dict[str, Any] = {}
    for rel_file, entry in old.items():
        if isinstance(entry, dict) and current.get(rel_file) == entry.get("sha256"):
            steps[rel_file] = dict(entry)
    for rel_file in finished:
        if rel_file in current:
            steps[rel_file] = {"sha256": current[rel_file], "at": at, "commit": commit}
    return {
        "schemaVersion": STATE_SCHEMA_VERSION,
        "kind": PARTIAL_KIND,
        "slug": slug,
        "env": env,
        "at": at,
        "commit": commit,
        "error": error[:500],
        "identities": {schema: {"dbUniqueName": name} for schema, name in live.items()},
        "steps": steps,
    }


def write_partial(bundle_dir: Path, env: str, partial: Mapping[str, Any]) -> Path:
    path = partial_path(bundle_dir, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(partial, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{env}.partial.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return path


def clear_partial(bundle_dir: Path, env: str) -> bool:
    """Remove state/<env>.partial.json after a successful run; True when one existed."""
    if env not in ("dev", "staging"):
        return False
    path = partial_path(bundle_dir, env)
    if path.is_file() and not path.is_symlink():
        path.unlink()
        return True
    return False
