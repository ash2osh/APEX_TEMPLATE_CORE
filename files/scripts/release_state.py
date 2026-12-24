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

# ASHARIF 2026-12-24: `team.sh export` writes these two into the app folder and the template's .gitignore leaves them
# out of Git. They describe this checkout, not the app: production deploys the commit, which never holds them.
LOCAL_APP_FILES = ("apex-team-export.json", "deployments/default.json")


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
    """Fingerprint of an app's source tree: sorted relative paths and bytes. No source → sha256 of nothing.

    LOCAL_APP_FILES are left out, so an app folder and the commit that production deploys give the same value.
    """
    digest = hashlib.sha256()
    dirs = [app_dir] if app_dir is not None else _app_dirs(repo_root, app_id)
    for base in dirs:
        files = sorted(
            (p for p in base.rglob("*") if p.is_file() and not p.is_symlink()),
            key=lambda p: p.relative_to(base).as_posix(),
        )
        for path in files:
            if path.relative_to(base).as_posix() in LOCAL_APP_FILES:
                continue
            rel = path.relative_to(base).as_posix().encode("utf-8")
            data = path.read_bytes()
            digest.update(len(rel).to_bytes(8, "big") + rel)
            digest.update(len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


# Status displays database names. Reuse of completed work also checks the container.
def recorded_databases(identities: Mapping[str, Any] | None) -> dict[str, str]:
    """{schema: DB_UNIQUE_NAME} from a record's identities map; entries without a name are left out."""
    out: dict[str, str] = {}
    for schema, entry in (identities or {}).items():
        name = entry.get("dbUniqueName") if isinstance(entry, dict) else None
        if isinstance(name, str) and name.strip():
            out[str(schema)] = name.strip()
    return out


def state_identities(identities: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, str]]:
    return {
        schema: {"dbUniqueName": ident.get("db_unique_name", ""), "conName": ident.get("con_name", "")}
        for schema, ident in identities.items()
    }


def legacy_identity_schemas(recorded: Mapping[str, Any] | None, live: Mapping[str, Any]) -> list[str]:
    """Schemas whose recorded identity has no CON_NAME (written before 2026-12-03)."""
    old = recorded if isinstance(recorded, Mapping) else {}
    out = []
    for schema in live:
        entry = old.get(schema)
        container = entry.get("conName") if isinstance(entry, Mapping) else None
        if not (isinstance(container, str) and container.strip()):
            out.append(schema)
    return out


def database_conflicts(
    recorded: Mapping[str, Any] | None, live: Mapping[str, Any], *, legacy_ok: bool = False,
) -> list[tuple[str, str, str]]:
    """(schema, recorded, live) when either database or container is missing or differs.

    legacy_ok (state records only): a recorded entry without CON_NAME is compared on DB_UNIQUE_NAME alone,
    and one with no name at all is accepted, as before 2026-12-03. The next successful run rewrites it.
    """
    def identity(entry: Any) -> tuple[str, str]:
        if not isinstance(entry, Mapping):
            return "", ""
        name, container = entry.get("dbUniqueName"), entry.get("conName")
        return name.strip() if isinstance(name, str) else "", container.strip() if isinstance(container, str) else ""

    def label(name: str, container: str) -> str:
        return f"{name or 'missing DB_UNIQUE_NAME'} ({'CON_NAME=' + container if container else 'missing CON_NAME'})"

    # ASHARIF 2026-12-03: DB_UNIQUE_NAME is shared by PDBs; legacy incomplete records fail closed.
    old = recorded if isinstance(recorded, Mapping) else {}
    out: list[tuple[str, str, str]] = []
    for schema, entry in live.items():
        previous = identity(old.get(schema))
        current = identity(entry)
        if legacy_ok and not previous[1]:
            # ASHARIF 2026-12-03: heal older state records on the next run instead of forcing --full.
            if previous[0] and current[0] and previous[0].casefold() != current[0].casefold():
                out.append((schema, label(*previous), label(*current)))
            continue
        if not all((*previous, *current)) or tuple(v.casefold() for v in previous) != tuple(v.casefold() for v in current):
            out.append((schema, label(*previous), label(*current)))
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


def recorded_execution_plan(
    state: Mapping[str, Any] | None, superseded: Iterable[str] = (),
) -> list[dict[str, str]] | None:
    plan = (state or {}).get("executionPlan")
    if not isinstance(plan, list) or any(
        not isinstance(step, dict) or not all(isinstance(step.get(key), str) for key in ("file", "schema", "section"))
        for step in plan
    ):
        return None
    skip = set(superseded)
    return [step for step in plan if step["file"] not in skip]


def plan_extends(recorded: list[dict[str, str]], plan: list[dict[str, str]]) -> bool:
    """Whether `plan` keeps the recorded steps in their order and only adds steps at the end of a section.

    04-verify is left out: every run executes all of it.
    """
    for section in dict.fromkeys(step["section"] for step in recorded if step["section"] != "verify"):
        old = [step for step in recorded if step["section"] == section]
        if [step for step in plan if step["section"] == section][: len(old)] != old:
            return False
    return True


def resumed_in_plan_order(
    partial: Mapping[str, Any] | None, plan: list[dict[str, str]], resumed: list[str], superseded: Iterable[str] = (),
    skipped: Iterable[str] = (),
) -> bool:
    """Whether the 01-ddl files a failed run finished are the first ones of `plan`, in the order that run used.

    `skipped` files this run did not finish itself come from an earlier successful run, so before the failed one.
    """
    recorded = recorded_execution_plan(partial, superseded)
    if recorded is None or not (partial or {}).get("steps", {}).keys() <= {step["file"] for step in plan}:
        return False
    finished = set(resumed)
    before = set(skipped) - finished
    earlier = [step["file"] for step in recorded if step["section"] == "ddl" and step["file"] in finished]
    ran = [step["file"] for step in plan if step["section"] == "ddl" and step["file"] not in before]
    return earlier == resumed == ran[: len(resumed)]


# ASHARIF 2026-11-30: a superseded step is never applied, so it is neither a mismatch nor a drift candidate.
def staging_mismatches(
    current: Mapping[str, str],
    app_shas: Mapping[int, str],
    staging_state: Mapping[str, Any] | None,
    *,
    superseded: Iterable[str] = (),
    execution_plan: list[dict[str, str]] | None = None,
) -> list[str]:
    """Bundle files, app fingerprints or execution plan that differ from what staging received."""
    skip = set(superseded)
    out = [rel for rel, sha in current.items() if rel not in skip and _recorded_sha(staging_state, rel) != sha]
    apps = (staging_state or {}).get("apps") or {}
    for app_id, sha in app_shas.items():
        entry = apps.get(str(app_id))
        if not isinstance(entry, dict) or entry.get("sourceSha256") != sha:
            out.append(f"app {app_id}")
    if execution_plan is not None:
        recorded = recorded_execution_plan(staging_state, skip)
        if recorded != execution_plan:
            out.append("missing execution plan" if recorded is None else "execution plan changed")
    return out


def effective_status(
    manifest: Mapping[str, Any],
    current: Mapping[str, str],
    app_shas: Mapping[int, str],
    staging_state: Mapping[str, Any] | None,
    *,
    superseded: Iterable[str] = (),
    execution_plan: list[dict[str, str]] | None = None,
) -> tuple[str, list[str]]:
    """Status as the files show it: draft, staged, stale (staged but changed since) or deployed."""
    status = manifest.get("status")
    if status == "deployed":
        return "deployed", []
    mismatches = staging_mismatches(
        current, app_shas, staging_state, superseded=superseded,
        execution_plan=execution_plan if status == "staged" else None,
    )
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
    execution_plan: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """New state after a successful run: applied files updated, skipped ones kept, removed ones dropped.

    A superseded file (ASHARIF 2026-11-30) is never applied here: its earlier record is kept unchanged and
    no record is added for it. Without a proven execution_plan the order recorded before stays, or null when there is
    none, so a later run cannot take this record for one that is older than the plan itself.
    """
    if execution_plan is None:
        execution_plan = (previous or {}).get("executionPlan")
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
        "executionPlan": execution_plan,
        "steps": steps,
        "apps": apps,
    }


# ASHARIF 2026-11-25: a failed DEV/staging run keeps the 01-ddl steps that finished in
# state/<env>.partial.json. state/<env>.json still describes successful runs only; the
# partial record is read only by `release run --resume` and deleted after a successful run.
PARTIAL_KIND = "partial"
# Production never resumes, but a repeated run must still compare with the invalid objects from before the failed one.
FAILED_PROD_DIR = "release-failed"


def failed_prod_path(repo_root: Path, slug: str) -> Path:
    """The Git-ignored record a failed production run leaves; it holds no step to resume."""
    return repo_root / "scratch" / FAILED_PROD_DIR / f"{slug}-prod.json"


def partial_path(bundle_dir: Path, env: str) -> Path:
    if env not in ("dev", "staging"):
        raise ValueError(f"no partial record for environment {env!r} (production always runs the whole bundle)")
    return bundle_dir / STATE_DIR / f"{env}.partial.json"


def load_partial(bundle_dir: Path, slug: str, env: str) -> dict[str, Any] | None:
    """Read state/<env>.partial.json, or None when no failed run left one."""
    return _load_failed_record(partial_path(bundle_dir, env), f"releases/{slug}/{STATE_DIR}/{env}.partial.json", slug, env)


def load_failed_prod(repo_root: Path, slug: str) -> dict[str, Any] | None:
    path = failed_prod_path(repo_root, slug)
    return _load_failed_record(path, path.relative_to(repo_root).as_posix(), slug, "prod")


def _load_failed_record(path: Path, label: str, slug: str, env: str) -> dict[str, Any] | None:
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
    before_invalids: Mapping[str, set[tuple[str, str]]] | None = None,
    execution_plan: list[dict[str, str]] | None = None,
    exact_invalid_names: bool = True,
) -> dict[str, Any]:
    """Partial record after a failed run: earlier finished steps that still match, plus this run's finished steps.

    Earlier steps are carried over only when the earlier record names the same database and PDB per schema.
    """
    live = state_identities(identities or {})
    previous_targets = (previous or {}).get("identities")
    old = {}
    if live and isinstance(previous_targets, Mapping) and live.keys() == previous_targets.keys():
        if not database_conflicts(previous_targets, live):
            old = (previous or {}).get("steps") or {}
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
        "identities": live,
        "beforeInvalids": {schema: sorted(objects) for schema, objects in (before_invalids or {}).items()},
        **({"beforeInvalidsNames": EXACT_INVALID_NAMES} if exact_invalid_names else {}),
        **({"executionPlan": execution_plan} if execution_plan is not None else {}),
        "steps": steps,
    }


# ASHARIF 2026-12-23: marks a baseline whose names keep their letter case; older records hold them in upper case.
EXACT_INVALID_NAMES = "exact"


def partial_has_exact_invalid_names(partial: Mapping[str, Any]) -> bool:
    return partial.get("beforeInvalidsNames") == EXACT_INVALID_NAMES


def partial_invalid_baseline(partial: Mapping[str, Any], schemas: Iterable[str]) -> dict[str, set[tuple[str, str]]]:
    raw = partial.get("beforeInvalids")
    result = {}
    for schema in schemas:
        rows = raw.get(schema) if isinstance(raw, dict) else None
        if not isinstance(rows, list) or any(
            not isinstance(row, list) or len(row) != 2 or not all(isinstance(item, str) and item for item in row)
            for row in rows
        ):
            raise StateError(
                f"--resume: original invalid-object baseline missing or invalid for {schema}; "
                "rerun with --full or move the partial record aside"
            )
        result[schema] = {(obj_type, name) for obj_type, name in rows}
    return result


def failed_run_baseline(
    record: Mapping[str, Any] | None, live: Mapping[str, Mapping[str, str]]
) -> dict[str, set[tuple[str, str]]]:
    """The invalid objects from before a failed run, for each schema whose record names the same live database."""
    if record is None:
        return {}
    recorded = record.get("identities")
    result: dict[str, set[tuple[str, str]]] = {}
    for schema, identity in live.items():
        if database_conflicts(recorded, {schema: identity}):
            continue
        try:
            result.update(partial_invalid_baseline(record, [schema]))
        except StateError:
            continue
    return result


def write_partial(bundle_dir: Path, env: str, partial: Mapping[str, Any]) -> Path:
    return write_failed_record(partial_path(bundle_dir, env), env, partial)


def write_failed_record(path: Path, env: str, partial: Mapping[str, Any]) -> Path:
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
