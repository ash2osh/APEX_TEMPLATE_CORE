"""`release list`, `status`, `new` and `collect`.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .path_utils import PathReparseError, relative_to_root
from .release_state import effective_status, recorded_databases
from .release_base import (
    BundleStep, CODE_MODES, ENVIRONMENTS, ReleaseError, ReleaseUsageError, SCHEMA_VERSION, SECTION_DIRS,
    _is_reparse_or_symlink, _normalize_object_spec, _parse_bundle_slug, _read_json_object, _safe_bundle_dir,
    _utc_now, _validate_schema_name, _validate_slug, _write_json_lf,
)
from .release_source import compute_source_sha256
from .release_fields import environment_problem, parse_accepts_changes, parse_environments, parse_features
from .release_manifest import _load_and_validate_manifest, _load_env, _resolve_schema_target
from .release_session import _default_code_filename, _fetch_schema_objects, _format_collected_sql, _source_text_for_hash
from .release_gate import (
    _bundle_execution_plan, _bundle_fingerprints, _bundle_is_closed, _latest_deployed_copy, _load_env_state,
    _other_bundle_copies, _status_label, _superseded_json,
)


def _folder_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    """The folder fields for `release list`; a malformed one shows its default (the label says what is wrong)."""
    fields: dict[str, Any] = {}
    for key, parse, default in (
        ("features", parse_features, []),
        ("environments", parse_environments, list(ENVIRONMENTS)),
        ("acceptsChanges", parse_accepts_changes, True),
    ):
        try:
            fields[key] = parse(data)
        except ReleaseError:
            fields[key] = default
    return fields


def _folder_counts(data: Mapping[str, Any]) -> dict[str, int]:
    return {key: len(data[key]) if isinstance(data.get(key), list) else 0 for key in ("ddl", "code", "ords", "verify", "apps")}


def _release_folders(repo_root: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(not deployed, deployed) rows of every folder under releases/, read offline."""
    releases_dir = repo_root / "releases"
    drafts: list[dict[str, Any]] = []
    deployed: list[dict[str, Any]] = []
    if releases_dir.is_dir():
        for child in sorted(releases_dir.iterdir(), key=lambda p: p.name):
            if not child.is_dir() or child.is_symlink():
                continue
            if child.name.startswith("."):
                continue
            manifest_path = child / "release.json"
            # ASHARIF 2026-12-24: this list opens every session, so one bad release.json must not hide the other folders.
            unreadable: str | None = None
            data: dict[str, Any] = {}
            try:
                if manifest_path.is_file():
                    data = _read_json_object(manifest_path, f"releases/{child.name}/release.json")
                else:
                    unreadable = "release.json is missing"
            except ReleaseError as exc:
                unreadable = str(exc)
            schemas = data.get("schemas")
            entry = {
                "slug": child.name,
                "status": data.get("status", "unknown"),
                "createdAt": data.get("createdAt"),
                "deployedAt": data.get("deployedAt"),
                "deployedTarget": data.get("deployedTarget"),
                "deployedCommit": data.get("deployedCommit"),
                "schemas": [str(name) for name in schemas] if isinstance(schemas, list) else [],
                "counts": _folder_counts(data),
                **_folder_fields(data),
                "superseded": False,
                "unreadable": unreadable,
                # Why check and run refuse the folder although release.json itself can be read.
                "problem": unreadable,
            }
            if unreadable is not None:
                drafts.append({**entry, "effectiveStatus": "unknown", "notOnStaging": [], "label": f"unreadable: {unreadable}"})
                continue
            # ASHARIF 2026-11-25: effective status from the files and state/staging.json
            try:
                _m, list_steps, list_schemas, list_apps, _f = _load_and_validate_manifest(child, child.name)
                entry["superseded"] = _bundle_is_closed(data, list_steps)
                current, app_shas = _bundle_fingerprints(repo_root, list_steps, list_apps)
                staging_state = _load_env_state(child, child.name, "staging")
                effective, mismatches = effective_status(
                    data, current, app_shas, staging_state,
                    superseded=[step.rel_file for step in list_steps if step.superseded_by is not None],
                    execution_plan=_bundle_execution_plan(list_steps, list_schemas),
                )
                entry["effectiveStatus"] = effective
                entry["notOnStaging"] = mismatches
                entry["label"] = _status_label(effective, mismatches, len(current) + len(app_shas), staging_state is not None)
            except ReleaseError as exc:
                entry["effectiveStatus"] = "unknown"
                entry["notOnStaging"] = []
                entry["problem"] = str(exc)
                entry["label"] = f"{entry['status']}, unreadable: {exc}"
            if entry["status"] == "deployed":
                deployed.append(entry)
            else:
                drafts.append(entry)
    return drafts, deployed


def _open_folders(drafts: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Folders to offer for new work: a folder whose every step is superseded has nothing left to run."""
    return [item for item in drafts if item["acceptsChanges"] and not item["superseded"] and item["unreadable"] is None]


def _unreadable_folder_lines(drafts: Sequence[Mapping[str, Any]]) -> list[str]:
    bad = [item for item in drafts if item["unreadable"] is not None]
    return ["Unreadable, correct release.json first:", *(f"  - {item['slug']}: {item['unreadable']}" for item in bad)] if bad else []


def _folder_detail_lines(item: Mapping[str, Any]) -> list[str]:
    features = "; ".join(item["features"])
    if not features:
        features = "-" if item["status"] == "deployed" else 'WARNING: no "features" in release.json; add a short text for each'
    return [f"       features: {features}", f"       environments: {', '.join(item['environments'])}"]


def _open_folder_lines(items: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = ["Open draft releases:"]
    for index, item in enumerate(items, start=1):
        schemas = ", ".join(item["schemas"]) if item["schemas"] else "-"
        counts = item["counts"]
        lines.append(
            f"  {index}- {item['slug']} [{item['label']}] (schemas: {schemas}; "
            f"ddl={counts['ddl']}, code={counts['code']}, ords={counts['ords']}, verify={counts['verify']}, apps={counts['apps']})"
        )
        lines.extend(_folder_detail_lines(item))
    return lines if items else [*lines, "  (none)"]


def cmd_list(repo_root: Path, fmt: str) -> int:
    drafts, deployed = _release_folders(repo_root)
    if fmt == "json":
        print(json.dumps({"schemaVersion": SCHEMA_VERSION, "draft": drafts, "deployed": deployed}, indent=2))
        return 0
    print("\n".join([*_open_folder_lines(_open_folders(drafts)), *_unreadable_folder_lines(drafts)]))
    # A closed folder can still be checked and run; it only takes no new code. A deployed one is locked anyway.
    closed = [item for item in drafts if item["unreadable"] is None and (not item["acceptsChanges"] or item["superseded"])]
    closed += [item for item in deployed if not item["acceptsChanges"]]
    print("Closed, do not add code:")
    for item in closed:
        reason = "; every step is superseded" if item["superseded"] else ""
        print("\n".join([f"  - {item['slug']} [{item['label']}{reason}]", *_folder_detail_lines(item)]))
    if not closed:
        print("  (none)")
    print("Deployed (locked) releases:")
    locked = [item for item in deployed if item["acceptsChanges"]]
    for item in locked:
        print(f"  - {item['slug']} (deployedAt={item['deployedAt'] or '-'}, target={item['deployedTarget'] or '-'})")
        print("\n".join(_folder_detail_lines(item)))
    if not locked:
        print("  (none)")
    return 0


def _state_database(state: Mapping[str, Any] | None) -> str | None:
    names = sorted(set(recorded_databases(((state or {}).get("lastRun") or {}).get("identities")).values()))
    return ", ".join(names) if names else None


def cmd_status(
    repo_root: Path,
    bundle_arg: str,
    *,
    fmt: str,
    live: bool,
    env: str | None,
    environ: Mapping[str, str] | None,
    runner: Callable,
) -> int:
    """ASHARIF 2026-11-25: one row per step and app, one column per environment (offline unless --live)."""
    if live and not env:
        raise ReleaseUsageError("--live requires --env <dev|staging|prod>")
    slug = _parse_bundle_slug(bundle_arg)
    bundle_dir = _safe_bundle_dir(repo_root, slug)
    if not bundle_dir.is_dir():
        raise ReleaseError(f"release bundle not found: releases/{slug}")
    manifest, steps, schemas, apps, _forbidden = _load_and_validate_manifest(bundle_dir, slug)
    current, app_shas = _bundle_fingerprints(repo_root, steps, apps)
    states = {name: _load_env_state(bundle_dir, slug, name) for name in ENVIRONMENTS}
    superseded_steps = [s for s in steps if s.superseded_by is not None]
    superseded_files = [s.rel_file for s in superseded_steps]
    effective, _mismatches = effective_status(
        manifest, current, app_shas, states["staging"], superseded=superseded_files,
        execution_plan=_bundle_execution_plan(steps, schemas),
    )

    def mark(recorded: Any, sha: str, key: str) -> str:
        if not isinstance(recorded, dict):
            return "-"
        return "ok" if recorded.get(key) == sha else "old"

    rows: list[dict[str, str]] = []
    for rel, sha in current.items():
        rows.append({"item": rel, **{name: mark(((st or {}).get("steps") or {}).get(rel), sha, "sha256") for name, st in states.items()}})
    for app_id, sha in app_shas.items():
        rows.append({
            "item": f"app {app_id}",
            **{name: mark(((st or {}).get("apps") or {}).get(str(app_id)), sha, "sourceSha256") for name, st in states.items()},
        })
    # ASHARIF 2026-11-30: a superseded step shows the same marker in every environment column
    for step in superseded_steps:
        rows.append({"item": step.rel_file, **{name: "superseded" for name in states}})

    drift: dict[str, list[str]] = {}
    if live and env:
        env_state = states.get(env) or {}
        recorded_steps = env_state.get("steps") or {}
        values = _load_env(repo_root, environ)
        scratch_root = repo_root / "scratch"
        scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        by_schema: dict[str, list[BundleStep]] = {}
        for step in steps:
            entry = recorded_steps.get(step.rel_file)
            if step.superseded_by is None and step.section == "code" and isinstance(entry, dict) and entry.get("liveSha256"):
                by_schema.setdefault(step.schema, []).append(step)
        drifted: list[str] = []
        for schema, schema_steps in by_schema.items():
            target = _resolve_schema_target(values, env, schema, operation="migration")
            items = list(dict.fromkeys((s.object_type, s.object_name) for s in schema_steps))
            with tempfile.TemporaryDirectory(prefix="release-status-", dir=scratch_root) as tmp_dir:
                _, fetched = _fetch_schema_objects(
                    runner,
                    target,
                    Path(tmp_dir),
                    items,
                    include_ddl=any(t in {"VIEW", "TRIGGER"} for t, _ in items),
                    environ=values,
                )
            for step in schema_steps:
                obj = fetched.get((step.object_type, step.object_name)) or {}
                live_now = (
                    compute_source_sha256(_source_text_for_hash(step.object_type, obj))
                    if obj.get("exists") is True
                    else None
                )
                if live_now != recorded_steps[step.rel_file].get("liveSha256"):
                    drifted.append(step.rel_file)
        drift[env] = drifted

    last_runs = {name: ((st or {}).get("lastRun") or {}).get("at") for name, st in states.items()}
    # ASHARIF 2026-11-26: the database each environment's record was written on (blank = never run)
    databases = {name: _state_database(st) for name, st in states.items()}
    if fmt == "json":
        print(json.dumps({
            "schemaVersion": SCHEMA_VERSION,
            "slug": slug,
            "status": manifest.get("status"),
            "effectiveStatus": effective,
            "lastRuns": last_runs,
            "databases": databases,
            "rows": rows,
            "superseded": _superseded_json(superseded_steps),
            "drift": drift,
        }, indent=2))
        return 0
    print(f"{slug}   status: {manifest.get('status')} (effective: {effective})")
    print("last runs: " + ", ".join(f"{name} {last_runs[name] or '-'}" for name in ENVIRONMENTS))
    print("databases: " + ", ".join(f"{name} {databases[name] or '-'}" for name in ENVIRONMENTS))
    width = max([len("STEP")] + [len(r["item"]) for r in rows]) + 2
    print("STEP".ljust(width) + "DEV".ljust(12) + "STAGING".ljust(12) + "PROD")
    for row in rows:
        print(row["item"].ljust(width) + row["dev"].ljust(12) + row["staging"].ljust(12) + row["prod"])
    print("legend: ok = current version applied, old = an older version applied, - = never applied")
    if superseded_steps:
        print("superseded = a newer bundle replaces this step; it is never applied from this bundle")
    for name, files in drift.items():
        if files:
            for rel in files:
                print(f"drift on {name}: {rel} (changed since our apply)")
        else:
            print(f"drift on {name}: none")
    return 0


# ASHARIF 2026-11-26: release adopt reads the run report that proves DDL, ORDS and app steps. The layout
# is the one cmd_run writes in its finally block.
_REPORT_HEADER_RE = re.compile(r"(?m)^# Release Report: (\S+) \((\w+)\)[ \t]*$")
_REPORT_IDENTITY_RE = re.compile(r"(?m)^- `([^`]+)`: `DB_UNIQUE_NAME=([^`]*)`, `CON_NAME=([^`]*)`, `USER=([^`]*)`")


def _new_folder_fields(features: Sequence[str], environments: str | None) -> dict[str, Any]:
    if not features or any(not item.strip() for item in features):
        raise ReleaseUsageError('release new needs --feature "<text>" (repeat it for each feature the folder holds)')
    names = [item.strip() for item in (environments or "").split(",") if item.strip()]
    if not names or any(name not in ENVIRONMENTS for name in names):
        raise ReleaseUsageError(
            "release new needs --environments with a comma list of " + ", ".join(ENVIRONMENTS)
            + " (for example --environments dev,staging,prod)"
        )
    fields = {"features": list(features), "environments": names}
    problem = environment_problem("the new folder", fields, "prod") if "prod" in names else None
    if problem is not None:
        raise ReleaseUsageError(problem)
    return {"features": parse_features(fields), "environments": parse_environments(fields)}


def cmd_new(
    repo_root: Path,
    raw_slug: str,
    *,
    features: Sequence[str] = (),
    environments: str | None = None,
    developer_chose_new: bool = False,
) -> int:
    slug = _validate_slug(raw_slug)
    if not developer_chose_new:
        drafts = _release_folders(repo_root)[0]
        print("\n".join([*_open_folder_lines(_open_folders(drafts)), *_unreadable_folder_lines(drafts)]))
        raise ReleaseError(
            f"releases/{slug} was not created: ask the developer which folder to use. Show the numbered list above and "
            "wait for the number; add --developer-chose-new only when the developer chose a new folder"
        )
    folder_fields = _new_folder_fields(features, environments)
    bundle_dir = _safe_bundle_dir(repo_root, slug)
    if bundle_dir.exists():
        raise ReleaseError(f"release bundle already exists: releases/{slug}")
    bundle_dir.mkdir(parents=True, exist_ok=False)
    for _, subdir in SECTION_DIRS:
        (bundle_dir / subdir).mkdir(parents=True, exist_ok=True)
    manifest = {
        "schemaVersion": SCHEMA_VERSION,
        "slug": slug,
        "status": "draft",
        "createdAt": _utc_now(),
        **folder_fields,
        "acceptsChanges": True,
        "needs": [],
        "schemas": [],
        "ddl": [],
        "code": [],
        "ords": [],
        "verify": [],
        "apps": [],
        "forbiddenPatterns": [],
    }
    _write_json_lf(bundle_dir / "release.json", manifest)
    print(f"Created draft release bundle: releases/{slug}")
    return 0


def cmd_collect(
    repo_root: Path,
    bundle_arg: str,
    *,
    from_env: str,
    schema_arg: str,
    object_spec: str,
    mode: str,
    target_env: str | None,
    file_arg: str | None,
    environ: Mapping[str, str] | None,
    runner: Callable,
) -> int:
    slug = _parse_bundle_slug(bundle_arg)
    bundle_dir = _safe_bundle_dir(repo_root, slug)
    if not bundle_dir.is_dir():
        raise ReleaseError(f"release bundle not found: releases/{slug}")
    manifest_path = bundle_dir / "release.json"
    manifest = _read_json_object(manifest_path, f"releases/{slug}/release.json")
    if manifest.get("status") == "deployed":
        raise ReleaseError(f"release bundle '{slug}' is deployed and locked")
    if not parse_accepts_changes(manifest):
        raise ReleaseError(
            f"releases/{slug} does not accept changes (acceptsChanges is false in release.json): ask the developer which "
            "open folder to use (scripts/team.sh release list)"
        )
    if not parse_features(manifest):
        print(f'WARNING: releases/{slug}/release.json has no "features": add a short text for each', file=sys.stderr)

    schema = _validate_schema_name(schema_arg)
    object_type, object_name = _normalize_object_spec(object_spec)
    if mode not in CODE_MODES:
        raise ReleaseUsageError(f"unsupported mode {mode!r}; use new, replace, or patch")
    if mode == "patch" and not target_env:
        raise ReleaseUsageError("--mode patch requires --target-env <dev|staging|prod> to compute baseSha256")

    values = _load_env(repo_root, environ)
    source_target = _resolve_schema_target(values, from_env, schema, operation="read")

    scratch_root = repo_root / "scratch"
    scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="release-collect-", dir=scratch_root) as tmp_dir:
        tmp_path = Path(tmp_dir)
        _, fetched = _fetch_schema_objects(
            runner,
            source_target,
            tmp_path / "source",
            [(object_type, object_name)],
            include_ddl=object_type in {"VIEW", "TRIGGER"},
            environ=values,
        )
        item = fetched.get((object_type, object_name))
        if not item or item.get("exists") is not True:
            raise ReleaseError(f"{schema}.{object_name} ({object_type}) does not exist in {from_env}")
        sql_text = _format_collected_sql(object_type, object_name, schema, item)

        base_sha256: str | None = None
        if mode == "patch":
            assert target_env is not None
            patch_target = _resolve_schema_target(values, target_env, schema, operation="migration")
            _, target_fetched = _fetch_schema_objects(
                runner,
                patch_target,
                tmp_path / "target",
                [(object_type, object_name)],
                include_ddl=object_type in {"VIEW", "TRIGGER"},
                environ=values,
            )
            target_item = target_fetched.get((object_type, object_name))
            if not target_item or target_item.get("exists") is not True:
                raise ReleaseError(f"{schema}.{object_name} ({object_type}) does not exist in {target_env} for patch")
            target_source = _source_text_for_hash(object_type, target_item)
            if not target_source.strip():
                raise ReleaseError(f"{schema}.{object_name} ({object_type}) returned empty source in {target_env}")
            base_sha256 = compute_source_sha256(target_source)

    code_dir = bundle_dir / "02-code"
    code_dir.mkdir(parents=True, exist_ok=True)
    raw_rel = file_arg if file_arg else _default_code_filename(schema, object_type, object_name)
    norm_rel = raw_rel.replace("\\", "/").strip()
    while norm_rel.startswith("./"):
        norm_rel = norm_rel[2:]
    if norm_rel.startswith("02-code/"):
        norm_rel = norm_rel[len("02-code/") :]
    if not norm_rel or norm_rel.startswith("/") or any(p in {"", ".", ".."} for p in norm_rel.split("/")):
        raise ReleaseUsageError(f"invalid --file path under 02-code/: {raw_rel!r}")
    dest_path = code_dir / norm_rel
    try:
        checked_rel = relative_to_root(dest_path, code_dir)
    except (PathReparseError, ValueError) as exc:
        raise ReleaseUsageError(f"invalid --file path under 02-code/: {exc}") from exc
    if _is_reparse_or_symlink(code_dir) or _is_reparse_or_symlink(dest_path):
        raise ReleaseError(f"destination cannot be a symlink: {dest_path}")

    rel_entry_file = f"02-code/{checked_rel.as_posix()}"
    code_list = list(manifest.get("code") or [])
    for existing in code_list:
        if not isinstance(existing, dict):
            continue
        same_obj = (
            existing.get("schema") == schema
            and existing.get("objectType") == object_type
            and existing.get("objectName") == object_name
        )
        if same_obj:
            continue
        existing_file = str(existing.get("file") or "").strip().replace("\\", "/")
        while existing_file.startswith("./"):
            existing_file = existing_file[2:]
        if existing_file and not existing_file.startswith("02-code/"):
            existing_file = f"02-code/{existing_file}"
        same_path = existing_file.casefold() == rel_entry_file.casefold()
        if not same_path and dest_path.exists():
            existing_disk = bundle_dir / existing_file
            try:
                same_path = existing_disk.exists() and os.path.samefile(existing_disk, dest_path)
            except OSError:
                same_path = False
        if same_path:
            raise ReleaseError(
                f"bundle file {rel_entry_file} is already used by "
                f"{existing.get('schema')}.{existing.get('objectName')} ({existing.get('objectType')})"
            )

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_text(sql_text, encoding="utf-8", newline="\n")

    new_entry: dict[str, Any] = {
        "schema": schema,
        "file": rel_entry_file,
        "objectType": object_type,
        "objectName": object_name,
        "mode": mode,
    }
    if base_sha256 is not None:
        new_entry["baseSha256"] = base_sha256

    replaced = False
    for idx, existing in enumerate(code_list):
        if (
            isinstance(existing, dict)
            and existing.get("schema") == schema
            and existing.get("objectType") == object_type
            and existing.get("objectName") == object_name
        ):
            for link_key in ("supersedes", "supersededBy"):
                if link_key in existing:
                    new_entry[link_key] = existing[link_key]
            code_list[idx] = new_entry
            replaced = True
            break
    if not replaced:
        code_list.append(new_entry)
    manifest["code"] = code_list
    schemas = list(manifest.get("schemas") or [])
    if schema not in schemas:
        schemas.append(schema)
    manifest["schemas"] = schemas
    # ASHARIF 2026-11-25: a change after staging returns the bundle to draft.
    returned_to_draft = manifest.get("status") == "staged"
    if returned_to_draft:
        manifest["status"] = "draft"
        for key in ("stagedAt", "stagedTarget", "stagedCommit"):
            manifest.pop(key, None)
    _write_json_lf(manifest_path, manifest)

    # ASHARIF 2026-11-30: the same object in another open bundle is a warning here; check and run refuse it.
    # A bundle that shares no environment with this one never meets it, so it is left out.
    environments = parse_environments(manifest)
    for other_slug, other_file in _other_bundle_copies(repo_root, slug, schema, object_type, object_name, environments):
        print(
            f"WARNING: {schema}.{object_name} ({object_type}) is also in {other_slug}/{other_file} (not deployed); "
            "if both bundles install it, add supersedes/supersededBy to their code entries or remove one copy",
            file=sys.stderr,
        )
    deployed_copy = _latest_deployed_copy(repo_root, slug, schema, object_type, object_name, environments)
    if deployed_copy is not None:
        print(
            f"NOTE: {schema}.{object_name} ({object_type}) was last deployed by {deployed_copy[0]}/{deployed_copy[1]}; "
            "check and run refuse a different copy until its code entry names it: "
            f'"supersedes": [{{"bundle": "{deployed_copy[0]}", "file": "{deployed_copy[1]}"}}]',
            file=sys.stderr,
        )
    msg = f"Collected {schema}.{object_name} ({object_type}, mode={mode}) -> releases/{slug}/{rel_entry_file}"
    if base_sha256:
        msg += f" (baseSha256={base_sha256[:12]}...)"
    print(msg)
    if returned_to_draft:
        print(f"releases/{slug}/release.json status returned to draft (changed after staging); rerun staging before production")
    return 0
