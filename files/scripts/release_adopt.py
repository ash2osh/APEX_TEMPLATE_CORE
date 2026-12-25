"""`release adopt`.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from .release_state import STATE_SCHEMA_VERSION, write_state
from .release_base import (
    ReleaseError, ReleaseUsageError, SCHEMA_VERSION, _DDL_QUALIFIED_IDENT, _acquire_release_lock,
    _parse_bundle_slug, _safe_bundle_dir, _split_ddl_schema_obj, _strip_sql_comments, _utc_now,
)
from .release_source import _object_text_from_file, compute_source_sha256
from .release_manifest import (
    _check_bundle_contents, _load_and_validate_manifest, _load_env, _resolve_schema_target, _step_text, sqlcl_unrestricted,
)
from .release_session import _fetch_schema_objects, _source_text_for_hash
from .release_git import _git_head_sha, _git_run, _step_text_at_commit
from .release_gate import _bundle_fingerprints, _collect_step_items, _load_env_state
from .release_commands import _REPORT_HEADER_RE, _REPORT_IDENTITY_RE


def _report_field(text: str, label: str) -> str | None:
    match = re.search(rf"(?m)^- \*\*{re.escape(label)}:\*\* (.*)$", text)
    return match.group(1).strip() if match else None


def _read_run_report(path: Path, *, slug: str, env: str) -> dict[str, Any]:
    """ASHARIF 2026-11-26: parse a run report for this bundle and environment; refuse anything else."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReleaseError(f"cannot read run report {path}: {exc}") from exc
    header = _REPORT_HEADER_RE.search(text)
    if header is None:
        raise ReleaseError(f"{path.name} is not a release run report (no '# Release Report:' heading)")
    if header.group(1) != slug:
        raise ReleaseError(f"run report {path.name} is for bundle {header.group(1)!r}, not {slug!r}")
    if header.group(2) != env:
        raise ReleaseError(f"run report {path.name} is for --env {header.group(2)}, not {env}")
    outcome = _report_field(text, "Outcome") or "missing"
    if outcome != "SUCCEEDED":
        raise ReleaseError(f"run report {path.name} has outcome {outcome}; only a SUCCEEDED run can be adopted")
    commit = (_report_field(text, "Commit") or "").strip("`")
    apps_text = _report_field(text, "Apps deployed") or "none"
    apps: list[int] = []
    if apps_text != "none":
        try:
            apps = [int(part) for part in apps_text.split(",") if part.strip()]
        except ValueError as exc:
            raise ReleaseError(f"run report {path.name} has an unreadable 'Apps deployed' line: {apps_text}") from exc
    identities: dict[str, dict[str, str]] = {}
    _, _, identity_section = text.partition("## Target Identities")
    for schema, db_unique, con_name, user in _REPORT_IDENTITY_RE.findall(identity_section):
        identities[schema.upper()] = {"dbUniqueName": db_unique, "conName": con_name, "user": user}
    return {"outcome": outcome, "commit": commit, "apps": apps, "identities": identities}


def _git_commit_or_none(repo_root: Path, rev: str | None) -> str | None:
    if not rev or re.fullmatch(r"[0-9a-fA-F]{4,40}", rev) is None:
        return None
    try:
        proc = _git_run(repo_root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    except (OSError, subprocess.SubprocessError):
        return None
    out = proc.stdout.decode("utf-8", "replace").strip()
    return out if proc.returncode == 0 and out else None


def _file_at_commit_problem(repo_root: Path, commit: str, slug: str, rel_file: str, text: str) -> str | None:
    """None when the release file at `commit` has the same text as today's file (included files too), else why it is not proven."""
    try:
        committed = _step_text_at_commit(repo_root, commit, slug, rel_file)
    except (ReleaseError, OSError, subprocess.SubprocessError):
        return f"file not in Git commit {commit[:12]}"
    if committed.replace("\r\n", "\n") != text.replace("\r\n", "\n"):
        return f"file differs from Git commit {commit[:12]}"
    return None


def _app_source_at_commit_problem(repo_root: Path, app_id: int, commit: str) -> str | None:
    """None when the app's source on disk is what `commit` holds: no edits and no untracked files.

    Git-ignored local files (for example an export or a local deployment file) do not count.
    """
    apps_dir = repo_root / "apps"
    candidates = [*apps_dir.glob(f"*/{app_id}"), apps_dir / str(app_id)] if apps_dir.is_dir() else []
    dirs = sorted({p for p in candidates if p.is_dir() and not p.is_symlink()})
    if not dirs:
        return "no app source on disk"
    paths = [p.relative_to(repo_root).as_posix() for p in dirs]
    try:
        diff = _git_run(repo_root, "diff", "--quiet", commit, "--", *paths)
        status = _git_run(
            repo_root, "status", "--porcelain", "--untracked-files=all", "--", *paths
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git unavailable ({exc})"
    if diff.returncode == 1 or status.stdout.strip():
        return f"app source differs from Git commit {commit[:12]}"
    if diff.returncode != 0:
        return f"git diff failed for app {app_id} (exit {diff.returncode})"
    return None


def _report_identity_problem(report: Mapping[str, Any], schema: str, live: Mapping[str, str]) -> str | None:
    recorded = report["identities"].get(schema.upper())
    if recorded is None:
        return f"report has no identity for {schema}"
    observed = (live.get("db_unique_name", ""), live.get("con_name", ""), live.get("session_user", ""))
    expected = (recorded["dbUniqueName"], recorded["conName"], recorded["user"])
    if tuple(v.upper() for v in observed) != tuple(v.upper() for v in expected):
        return f"report identity differs from live {schema}"
    return None


# ASHARIF 2026-11-26: a step that drops an object must find it absent live (the staging dry run's
# TRG_AUD_* trigger, dropped inside PL/SQL). These scans run only in the adopt path; the backup and apply
# candidates are unchanged. Names are (schema, name) pairs; an unqualified name takes the step's schema.
_ADOPT_DROP_RE = re.compile(
    rf"(?is)\bDROP\s+(?:PACKAGE\s+BODY|TYPE\s+BODY|MATERIALIZED\s+VIEW|TABLE|TRIGGER|VIEW|INDEX|SEQUENCE"
    rf"|SYNONYM|PROCEDURE|FUNCTION|PACKAGE|TYPE)\s+(?:IF\s+EXISTS\s+)?{_DDL_QUALIFIED_IDENT}"
)
_ADOPT_CREATE_RE = re.compile(
    rf"(?is)\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:FORCE|NOFORCE|EDITIONABLE|NONEDITIONABLE|UNIQUE|BITMAP"
    rf"|GLOBAL\s+TEMPORARY|PRIVATE)\s+)*(?:PACKAGE\s+BODY|TYPE\s+BODY|MATERIALIZED\s+VIEW|VIEW|TRIGGER|INDEX"
    rf"|SEQUENCE|SYNONYM|PROCEDURE|FUNCTION|PACKAGE|TYPE|TABLE)\s+(?:IF\s+NOT\s+EXISTS\s+)?{_DDL_QUALIFIED_IDENT}"
)


def _adopt_drop_create_names(sql_text: str, default_schema: str) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """(dropped, created) object names the step text drops and creates, whatever their type."""
    cleaned = _strip_sql_comments(sql_text)
    dropped: set[tuple[str, str]] = set()
    created: set[tuple[str, str]] = set()
    for pattern, found in ((_ADOPT_DROP_RE, dropped), (_ADOPT_CREATE_RE, created)):
        for match in pattern.finditer(cleaned):
            split = _split_ddl_schema_obj(match.group(1), match.group(2), default_schema)
            if split is not None:
                found.add(split)
    return dropped, created


# ASHARIF 2026-11-26: returns (missing, still_present). With exact=True (explicit release.json objects) each
# TYPE:NAME must exist as that type. Otherwise a parsed name is present when any candidate type exists, and a
# name the step drops without also creating it must be absent (still_present lists the ones that are not).
def _ddl_objects_missing(
    named: Mapping[str, Sequence[tuple[str, str]]],
    fetched_by_schema: Mapping[str, Mapping[tuple[str, str], Mapping[str, Any]]],
    *,
    exact: bool,
    dropped: Collection[tuple[str, str]] = (),
    created: Collection[tuple[str, str]] = (),
) -> tuple[list[str], list[str]]:
    if exact:
        missing = [
            f"{schema}.{name} ({obj_type})"
            for schema, pairs in named.items()
            for obj_type, name in pairs
            if fetched_by_schema[schema].get((obj_type, name), {}).get("exists") is not True
        ]
        return missing, []
    types_by_name: dict[tuple[str, str], list[str]] = {}
    for schema, pairs in named.items():
        for obj_type, name in pairs:
            types_by_name.setdefault((schema, name), []).append(obj_type)
    missing: list[str] = []
    still_present: list[str] = []
    for (schema, name), obj_types in types_by_name.items():
        live = any(fetched_by_schema[schema].get((t, name), {}).get("exists") is True for t in obj_types)
        if (schema, name) in dropped and (schema, name) not in created:
            if live:
                still_present.append(f"{schema}.{name}")
        elif not live:
            missing.append(f"{schema}.{name}")
    return missing, still_present


def _repo_ref(repo_root: Path, path: Path) -> str:
    try:
        return path.relative_to(repo_root).as_posix()
    except ValueError:
        return path.as_posix()


def cmd_adopt(
    repo_root: Path,
    bundle_arg: str,
    *,
    env: str,
    report_arg: str | None,
    commit_arg: str | None,
    replace: bool,
    dry_run: bool,
    fmt: str,
    environ: Mapping[str, str] | None,
    runner: Callable,
) -> int:
    """ASHARIF 2026-11-26: record what a DEV or staging database already holds for a bundle that ran before
    release state existed. One read-only fetch per schema. A step is recorded only when it is proven; anything
    else is printed as not proven and the next `release run` applies it. release.json is never changed."""
    if env not in ("dev", "staging"):
        raise ReleaseUsageError("release adopt supports --env dev or staging only (production records come from the locking run)")
    slug = _parse_bundle_slug(bundle_arg)
    bundle_dir = _safe_bundle_dir(repo_root, slug)
    if not bundle_dir.is_dir():
        raise ReleaseError(f"release bundle not found: releases/{slug}")
    manifest, steps, schemas, apps, forbidden = _load_and_validate_manifest(bundle_dir, slug)
    if manifest.get("status") == "deployed":
        raise ReleaseError(f"release bundle '{slug}' is already deployed and locked; nothing to adopt")
    values = _load_env(repo_root, environ)
    _check_bundle_contents(steps, forbidden, includes_allowed=sqlcl_unrestricted(values))
    state_rel = f"releases/{slug}/state/{env}.json"
    if _load_env_state(bundle_dir, slug, env) is not None and not replace:
        raise ReleaseError(f"{state_rel} already exists; adopt fills an empty record (use --replace to overwrite it)")

    report: dict[str, Any] | None = None
    report_ref: str | None = None
    if report_arg:
        report_path = Path(report_arg)
        if not report_path.is_absolute():
            report_path = repo_root / report_path
        report = _read_run_report(report_path, slug=slug, env=env)
        report_ref = _repo_ref(repo_root, report_path)
    head = _git_head_sha(repo_root)
    requested = commit_arg or (report or {}).get("commit") or ""
    commit: str | None = None
    if commit_arg is not None and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/~^@{}-]*", commit_arg):
        # A branch, a tag or HEAD~1 is as good as the hash it stands for; the record keeps the hash.
        found = _git_run(repo_root, "rev-parse", "--verify", "--quiet", f"{commit_arg}^{{commit}}")
        commit_arg = found.stdout.decode("utf-8", "replace").strip() or commit_arg
        requested = commit_arg
    if commit_arg is not None and _git_commit_or_none(repo_root, commit_arg) is None:
        raise ReleaseError(f"--commit {commit_arg} is not a commit in this repository")
    if report is not None or commit_arg is not None:
        commit = _git_commit_or_none(repo_root, requested)

    targets = {schema: _resolve_schema_target(values, env, schema, operation="migration") for schema in schemas}
    active_steps = [step for step in steps if step.superseded_by is None]
    failures: list[str] = []
    items_by_schema = _collect_step_items(active_steps, targets, schemas, None, failures)
    if failures:
        raise ReleaseError("Adopt refused:\n  - " + "\n  - ".join(failures))

    scratch_root = repo_root / "scratch"
    scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    identities: dict[str, dict[str, str]] = {}
    fetched_by_schema: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    with _acquire_release_lock(scratch_root / f".release-{slug}.lock", slug):
        with tempfile.TemporaryDirectory(prefix="release-adopt-", dir=scratch_root) as tmp_dir:
            for schema in schemas:
                identity, fetched = _fetch_schema_objects(
                    runner,
                    targets[schema],
                    Path(tmp_dir) / f"adopt-{schema}",
                    items_by_schema[schema],
                    environ=values,
                )
                identities[schema] = identity
                fetched_by_schema[schema] = fetched

    at = _utc_now()
    current, app_shas = _bundle_fingerprints(repo_root, steps, apps)
    adopted_steps: dict[str, dict[str, Any]] = {}
    adopted_apps: dict[str, dict[str, Any]] = {}
    adopted_rows: list[dict[str, str]] = []
    app_rows: list[dict[str, Any]] = []
    not_proven: list[dict[str, str]] = []
    lines: list[str] = []
    identity_problem = {
        schema: (_report_identity_problem(report, schema, identities[schema]) if report is not None else None)
        for schema in schemas
    }

    def _not_proven(label: str, reason: str) -> None:
        not_proven.append({"file": label, "reason": reason})
        lines.append(f"  not proven: {label} ({reason})")

    for step in steps:
        if step.section == "verify":
            continue
        if step.superseded_by is not None:
            lines.append(f"  skipped (superseded by {step.superseded_by[0]}/{step.superseded_by[1]}): {step.rel_file}")
            continue
        rel = step.rel_file
        target = targets[step.schema]
        fetched = fetched_by_schema[step.schema]
        if step.section == "code":
            obj = fetched.get(((step.object_type or "").upper(), (step.object_name or "").upper()), {})
            live_raw = _source_text_for_hash(step.object_type or "", obj) if obj.get("exists") is True else ""
            file_text = _step_text(step, None)
            if obj.get("exists") is not True:
                _not_proven(rel, f"object {step.object_name} ({step.object_type}) does not exist on {env}")
            elif not live_raw.strip():
                _not_proven(rel, "live source is empty")
            elif compute_source_sha256(_object_text_from_file(step.object_type or "", target.schema, file_text)) != (
                compute_source_sha256(_object_text_from_file(step.object_type or "", target.schema, live_raw))
            ):
                _not_proven(rel, "live source differs from the bundle file")
            else:
                adopted_steps[rel] = {
                    "sha256": current[rel],
                    "liveSha256": compute_source_sha256(live_raw),
                    "at": at,
                    "commit": commit or head,
                    "adopted": {"by": "live-source", "at": at},
                }
                adopted_rows.append({"file": rel, "by": "live-source"})
                lines.append(f"  adopted (live-source): {rel}")
            continue
        # ASHARIF 2026-11-26: 01-ddl and 03-ords steps need the run report and every object they name.
        reason: str | None
        object_check = "none"
        if report is None:
            reason = "no run report: DDL and ORDS steps need --report"
        elif identity_problem.get(step.schema):
            reason = identity_problem[step.schema]
        elif commit is None:
            reason = f"report commit {requested or 'missing'} is not in this repository"
        else:
            reason = _file_at_commit_problem(repo_root, commit, slug, rel, _step_text(step, None))
            if reason is None:
                step_failures: list[str] = []
                named = _collect_step_items([step], targets, schemas, None, step_failures)
                if step_failures:
                    reason = "names an object outside the bundle schemas"
                elif not any(named.values()):
                    # ASHARIF 2026-11-26: a step that names no object (INSERT/MERGE seed data) is proven by the report alone.
                    object_check = "none"
                else:
                    # ASHARIF 2026-11-26: explicit release.json objects keep their type; parsed candidates
                    # (one GRANT names several types) count as present when any candidate type exists.
                    object_check = "exact" if step.objects else "any-type"
                    # ASHARIF 2026-11-26: names the step drops (and does not re-create) must be absent live.
                    dropped, created = _adopt_drop_create_names(_step_text(step, None), step.schema)
                    missing, still_present = _ddl_objects_missing(
                        named, fetched_by_schema, exact=bool(step.objects), dropped=dropped, created=created
                    )
                    problems: list[str] = []
                    if missing:
                        problems.append(f"object missing on {env}: " + ", ".join(missing))
                    if still_present:
                        problems.append(
                            f"object still present on {env} although the step drops it: " + ", ".join(still_present)
                        )
                    if problems:
                        reason = "; ".join(problems)
        if reason is not None:
            _not_proven(rel, reason)
            continue
        adopted_steps[rel] = {
            "sha256": current[rel],
            "at": at,
            "commit": commit,
            "adopted": {"by": "report", "objectCheck": object_check, "at": at, "report": report_ref},
        }
        adopted_rows.append({"file": rel, "by": "report", "objectCheck": object_check})
        label = "adopted (report, no object to check)" if object_check == "none" else "adopted (report)"
        lines.append(f"  {label}: {rel}")

    # ASHARIF 2026-11-26: DEV refuses app deploys, so only staging records apps.
    if env == "staging":
        for app_id in apps:
            label = f"app {app_id}"
            if report is None:
                reason = "no run report: apps need --report"
            elif app_id not in report["apps"]:
                reason = "not in the report's Apps deployed"
            elif commit is None:
                reason = f"report commit {requested or 'missing'} is not in this repository"
            else:
                reason = _app_source_at_commit_problem(repo_root, app_id, commit)
            if reason is not None:
                _not_proven(label, reason)
                continue
            adopted_apps[str(app_id)] = {
                "sourceSha256": app_shas[app_id],
                "at": at,
                "adopted": {"by": "report", "at": at, "report": report_ref},
            }
            app_rows.append({"app": app_id, "by": "report"})
            lines.append(f"  adopted app {app_id} (report)")

    run_info = {
        "at": at,
        "commit": head,
        "mode": "adopt",
        "report": report_ref,
        "reportCommit": commit,
        "adopted": len(adopted_steps) + len(adopted_apps),
        "notProven": len(not_proven),
        "identities": {
            schema: {
                "dbUniqueName": ident.get("db_unique_name", ""),
                "conName": ident.get("con_name", ""),
                "user": ident.get("session_user", ""),
            }
            for schema, ident in identities.items()
        },
    }
    state = {
        "schemaVersion": STATE_SCHEMA_VERSION,
        "slug": slug,
        "env": env,
        "lastRun": run_info,
        "steps": adopted_steps,
        "apps": adopted_apps,
    }
    if not dry_run:
        write_state(bundle_dir, env, state)
    if fmt == "json":
        print(json.dumps({
            "schemaVersion": SCHEMA_VERSION,
            "slug": slug,
            "environment": env,
            "adopted": adopted_rows,
            "apps": app_rows,
            "notProven": not_proven,
            "stateFile": state_rel,
            "dryRun": dry_run,
            "lastRun": run_info,
        }, indent=2))
        return 0
    print(f"Release adopt: {slug} -> {env}{' (dry run: nothing written)' if dry_run else ''}")
    for schema in schemas:
        ident = identities[schema]
        print(
            f"  Target {schema}: DB_UNIQUE_NAME={ident['db_unique_name']} "
            f"CON_NAME={ident['con_name']} USER={ident['session_user']}"
        )
    for line in lines:
        print(line)
    print(
        f"Adopted {len(adopted_steps)} step(s) and {len(adopted_apps)} app(s); "
        f"not proven: {len(not_proven)}."
    )
    if dry_run:
        print(f"Dry run: {state_rel} not written.")
    else:
        print(f"State file: {state_rel} (written)")
        print(f"Next: commit {state_rel}")
    return 0
