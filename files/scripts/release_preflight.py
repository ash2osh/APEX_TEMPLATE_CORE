"""The read-only preflight and `release check`.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db_targets import Target
from .release_state import (
    LOCAL_APP_FILES, PARTIAL_STALE_DAYS, StateError, database_conflicts, effective_status, legacy_identity_schemas,
    load_failed_prod, partial_invalid_baseline, record_age_days, recorded_execution_plan, resumable_steps, select_steps, state_identities,
)
from .sqlcl_session import bash_command
from .release_base import (
    PreflightResult, ReleaseError, SCHEMA_VERSION, _is_reparse_or_symlink, _parse_bundle_slug, _safe_bundle_dir,
)
from .release_source import _object_text_from_file, compute_source_sha256, normalize_source_for_hash
from .release_fields import parse_features, parse_needs
from .release_manifest import (
    _check_bundle_contents, _load_and_validate_manifest, _load_env, _resolve_env_file, _resolve_schema_target,
    _step_text, sqlcl_unrestricted,
)
from .release_session import _fetch_schema_objects, _source_text_for_hash
from .release_git import (
    _git_check_clean_dir, _git_ignored_bundle_paths, _git_ignored_dir_paths, _is_git_repo, _load_pinned_prod_bundle,
    _resolve_and_materialize_prod_apps, _verify_prod_git_clean,
)
from .release_needs import _drop_warning, _self_installed_needs, _test_needs
from .release_gate import (
    _GateRefused, _bundle_execution_plan, _bundle_fingerprints, _bundle_gate, _collect_step_items, _load_env_partial, _load_env_state,
    _superseded_json, _superseded_line,
)


def _write_preflight_env_file(work_dir: Path, values: Mapping[str, str]) -> Path:
    work_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    env_path = work_dir / "preflight.env"
    lines: list[str] = []
    for key, val in values.items():
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", str(key)) is None:
            continue
        text = str(val)
        if "\n" in text or "\r" in text:
            continue
        lines.append(f"{key}={text}")
    descriptor = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(("\n".join(lines) + "\n") if lines else "")
    return env_path


def _preflight_bundle(
    repo_root: Path,
    slug: str,
    env: str,
    *,
    allow_existing: bool,
    confirm_target: str | None,
    values: Mapping[str, str],
    runner: Callable,
    work_dir: Path,
    require_deployer: bool = True,
    pinned_commit: str | None = None,
    env_file_path: Path | None = None,
    full: bool = False,
    enforce_staging_proof: bool = False,
    resume: bool = False,
) -> PreflightResult:
    bundle_dir = _safe_bundle_dir(repo_root, slug)
    if not bundle_dir.is_dir():
        raise ReleaseError(f"release bundle not found: releases/{slug}")
    if pinned_commit is not None:
        manifest, steps, schemas, apps, forbidden_patterns, pinned_step_texts = _load_pinned_prod_bundle(
            repo_root, bundle_dir, slug, pinned_commit
        )
    else:
        manifest, steps, schemas, apps, forbidden_patterns = _load_and_validate_manifest(bundle_dir, slug)
        pinned_step_texts = None
    if manifest.get("status") == "deployed":
        raise ReleaseError(f"release bundle '{slug}' is already deployed and locked")
    unrestricted = sqlcl_unrestricted(values)
    _check_bundle_contents(steps, forbidden_patterns, step_texts=pinned_step_texts, includes_allowed=unrestricted)
    # ASHARIF 2026-11-30: cross-bundle checks read release.json files only; they run before any database session.
    superseded_steps = [s for s in steps if s.superseded_by is not None]
    gate = _bundle_gate(repo_root, slug, env, manifest, steps)
    # A superseded step is never applied: it leaves the apply set, drift candidates, fingerprints and checks.
    all_steps = [s for s in steps if s.superseded_by is None]
    needs = parse_needs(manifest, schemas)
    gate.failures.extend(_self_installed_needs(needs, all_steps, pinned_step_texts))
    gate.warnings.extend(_drop_warning(needs, all_steps, pinned_step_texts))
    if unrestricted:
        gate.warnings.append("SQLCL_RESTRICTED=0: SQLcl applies the release files without its own command restriction; only the file checks refuse HOST, SPOOL and the like")
    if not parse_features(manifest):
        gate.warnings.append('release.json has no "features": add a short text for each feature this folder holds')
    if gate.failures:
        raise _GateRefused(gate, superseded_steps)
    superseded_files = [s.rel_file for s in superseded_steps]
    ddl_files = [s.rel_file for s in all_steps if s.section == "ddl"]
    env_state = None if env == "prod" else _load_env_state(bundle_dir, slug, env)
    staging_state = env_state if env == "staging" else _load_env_state(bundle_dir, slug, "staging")

    targets: dict[str, Target] = {}
    identities: dict[str, dict[str, str]] = {}
    fetched_by_schema: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    failures: list[str] = []
    materialized_app_dirs: dict[int, Path] = {}

    if env == "prod" and pinned_commit is None and _is_git_repo(repo_root):
        rel_paths = [f"releases/{slug}/release.json", *(f"releases/{slug}/{s.rel_file}" for s in steps)]
        ignored = _git_ignored_bundle_paths(repo_root, slug, rel_paths)
        if ignored:
            failures.append(f"--env prod refuses Git-ignored paths in releases/{slug}: {', '.join(ignored)}")
        else:
            # ASHARIF 2026-12-24: check runs before the commit too, so what only the run refuses is a warning here.
            try:
                _verify_prod_git_clean(repo_root, slug)
            except ReleaseError as exc:
                gate.warnings.append(f"release run would refuse now: {exc}")

    if apps and env == "prod" and pinned_commit is not None:
        materialized_app_dirs, mat_failures = _resolve_and_materialize_prod_apps(
            repo_root, apps, pinned_commit, work_dir / "prod-apps"
        )
        if mat_failures:
            raise ReleaseError("Preflight refused:\n  - " + "\n  - ".join(mat_failures))

    for schema in schemas:
        targets[schema] = _resolve_schema_target(values, env, schema, operation="migration")

    # ASHARIF 2026-11-25: per-environment state decides which steps run (DEV/staging delta, prod all).
    current_shas, app_shas = _bundle_fingerprints(
        repo_root, all_steps, apps, step_texts=pinned_step_texts, app_dirs=materialized_app_dirs
    )
    execution_plan = _bundle_execution_plan(all_steps, schemas)
    to_apply, skipped = select_steps(current_shas, env_state, full=full or env == "prod")
    # ASHARIF 2026-11-25: --resume skips the 01-ddl steps a failed run finished, while their text is unchanged.
    partial = _load_env_partial(bundle_dir, slug, env)
    try:
        failed_record = load_failed_prod(repo_root, slug) if env == "prod" else partial
    except StateError as exc:
        raise ReleaseError(str(exc)) from exc
    resumed: list[str] = []
    resume_baseline: dict[str, set[tuple[str, str]]] = {}
    resume_changed: list[str] = []
    if resume:
        if env == "prod":
            raise ReleaseError("--resume is not allowed with --env prod: production always runs the whole bundle")
        if full:
            raise ReleaseError("--resume and --full cannot be combined")
        if partial is None:
            raise ReleaseError(
                f"--resume: no failed-run record releases/{slug}/state/{env}.partial.json "
                "(only a failed DEV or staging run writes one)"
            )
        finished, resume_changed = resumable_steps(partial, current_shas, ddl_files)
        resumed = [rel for rel in finished if rel in to_apply]
        to_apply = [rel for rel in to_apply if rel not in set(resumed)]
    # ASHARIF 2026-12-03: an unchanged file routed to a different schema cannot be reused.
    routes = {step["file"]: step for step in execution_plan}
    for record, reused in ((env_state, skipped), (partial, resumed)):
        previous_plan = recorded_execution_plan(record)
        if previous_plan is not None:
            moved = [step["file"] for step in previous_plan if step["file"] in reused and routes[step["file"]] != step]
            if moved:
                raise ReleaseError("schema or section changed for completed steps: " + ", ".join(moved)
                                   + "; rerun with --full or move the record aside")
    recorded_steps = (env_state or {}).get("steps") or {}
    drift_candidates = {
        s.rel_file: s
        for s in all_steps
        if s.rel_file in skipped
        and s.section == "code"
        and s.object_type
        and s.object_name
        and isinstance(recorded_steps.get(s.rel_file), dict)
        and recorded_steps[s.rel_file].get("liveSha256")
    }
    candidate_set = set(to_apply) | set(drift_candidates)
    steps = [s for s in all_steps if s.section == "verify" or s.rel_file in candidate_set]
    drifted: list[str] = []
    items_by_schema = _collect_step_items(steps, targets, schemas, pinned_step_texts, failures)

    for schema in schemas:
        target = targets[schema]
        schema_code_steps = [s for s in steps if s.schema == schema and s.section == "code"]
        items = items_by_schema[schema]
        patch_items = {
            (s.object_type, s.object_name)
            for s in schema_code_steps
            if s.mode == "patch" and s.object_type and s.object_name
        }
        drift_items = {(s.object_type, s.object_name) for s in drift_candidates.values() if s.schema == schema}
        source_items = patch_items | drift_items
        need_ddl = any(obj_type in {"VIEW", "TRIGGER"} for obj_type, _ in source_items)
        identity, fetched = _fetch_schema_objects(
            runner,
            target,
            work_dir / f"preflight-{schema}",
            items,
            include_ddl=need_ddl,
            source_items=source_items,
            environ=values,
        )
        identities[schema] = identity
        fetched_by_schema[schema] = fetched

        if confirm_target is not None:
            if identity["db_unique_name"].casefold() != confirm_target.strip().casefold():
                raise ReleaseError(
                    f"--confirm-target {confirm_target!r} does not match live DB_UNIQUE_NAME "
                    f"{identity['db_unique_name']!r} for schema {schema}"
                )

        # ASHARIF 2026-11-25: a skipped object whose live source changed since our apply runs again.
        for rel_file, dstep in drift_candidates.items():
            if dstep.schema != schema:
                continue
            dobj = fetched.get((dstep.object_type, dstep.object_name), {})
            live_now = (
                compute_source_sha256(_source_text_for_hash(dstep.object_type, dobj))
                if dobj.get("exists") is True
                else None
            )
            if live_now != recorded_steps[rel_file].get("liveSha256"):
                drifted.append(rel_file)
        schema_code_steps = [s for s in schema_code_steps if s.rel_file not in drift_candidates or s.rel_file in drifted]

        for step in schema_code_steps:
            assert step.object_type and step.object_name
            obj = fetched.get((step.object_type, step.object_name), {})
            exists = obj.get("exists") is True
            if step.mode == "new" and exists and not allow_existing:
                failures.append(
                    f"{schema}.{step.object_name} ({step.object_type}) already exists in {env} "
                    f"(pass --allow-existing or change mode)"
                )
            elif step.mode == "patch":
                assert step.base_sha256 is not None
                if not exists:
                    failures.append(f"{schema}.{step.object_name} ({step.object_type}) does not exist in {env} for patch")
                    continue
                live_text = _source_text_for_hash(step.object_type, obj)
                live_sha = compute_source_sha256(live_text)
                recorded_live = (recorded_steps.get(step.rel_file) or {}).get("liveSha256") if env != "prod" else None
                if live_sha != step.base_sha256 and live_sha != recorded_live:
                    diff_dir = repo_root / "scratch" / "release-diffs"
                    diff_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    type_slug = step.object_type.lower().replace(" ", "_")
                    diff_path = diff_dir / f"{slug}-{env}-{schema}-{type_slug}-{step.object_name}.diff"
                    proposed_text = _step_text(step, pinned_step_texts)
                    diff_lines = difflib.unified_diff(
                        normalize_source_for_hash(live_text).splitlines(keepends=True),
                        normalize_source_for_hash(proposed_text).splitlines(keepends=True),
                        fromfile=f"live:{env}/{schema}.{step.object_name}",
                        tofile=f"bundle:{step.rel_file}",
                    )
                    diff_path.write_text("".join(diff_lines) or "(source whitespace/content differs)\n", encoding="utf-8", newline="\n")
                    # ASHARIF 2026-12-24: on the DEV where the edit was made the new version is already live.
                    stored = [
                        compute_source_sha256(_object_text_from_file(step.object_type, schema, text)) for text in (live_text, proposed_text)
                    ]
                    hint = (
                        f"; {env} already holds this bundle's version, so nothing is left to install"
                        + ("" if env == "prod" else f": record it with scripts/team.sh release adopt {slug} --env {env}")
                    ) if stored[0] == stored[1] else ""
                    failures.append(
                        f"patch baseSha256 mismatch for {schema}.{step.object_name} ({step.object_type}): "
                        f"expected {step.base_sha256[:12]}..., live {live_sha[:12]}... (diff: {diff_path.relative_to(repo_root).as_posix()})"
                        + hint
                    )

    # What must already exist is tested on every check, run and --resume, before the backup and before any DDL.
    needs_report: list[dict[str, Any]] = []
    if needs:
        needs_report, missing_needs = _test_needs(
            needs, env=env, values=values, targets=targets, identities=identities, confirm_target=confirm_target,
            runner=runner, work_dir=work_dir,
        )
        failures.extend(missing_needs)

    # ASHARIF 2026-11-26: a state or partial record written on another database (or PDB) is refused, unless
    # --full (which replaces the state record). Never applied to prod: its gate compares files, not databases.
    live_targets = state_identities(identities)
    if env != "prod" and env_state is not None and not full:
        recorded_targets = (env_state.get("lastRun") or {}).get("identities")
        legacy = legacy_identity_schemas(recorded_targets, live_targets)
        if legacy:
            gate.notes.append(
                f"releases/{slug}/state/{env}.json has no CON_NAME for {', '.join(legacy)} (older record); "
                "matched on DB_UNIQUE_NAME only. This run records the container."
            )
        for schema, recorded, now in database_conflicts(recorded_targets, live_targets, legacy_ok=True):
            raise ReleaseError(
                f"releases/{slug}/state/{env}.json was recorded on database {recorded} (schema {schema}); "
                f"this target is {now}. Rerun with --full to apply every step (the record is then replaced), "
                "or move the state file aside."
            )
    if resume and partial is not None:
        for schema, recorded, now in database_conflicts(partial.get("identities"), live_targets):
            raise ReleaseError(
                f"--resume: releases/{slug}/state/{env}.partial.json was recorded on database {recorded} "
                f"(schema {schema}); this target is {now}. Rerun with --full or move the partial record aside."
            )
        try:
            resume_baseline = partial_invalid_baseline(partial, dict.fromkeys(
                step.schema for step in all_steps
            ))
        except StateError as exc:
            raise ReleaseError(str(exc)) from exc
        # A schema without a step is read when the run starts, and compared with this record there (failed_record).

    run_set = set(to_apply) | set(drifted)
    steps = [s for s in all_steps if s.section == "verify" or s.rel_file in run_set]
    run_files = [rel for rel in current_shas if rel in run_set]
    skipped_files = [rel for rel in current_shas if rel not in run_set]
    drifted = [rel for rel in current_shas if rel in set(drifted)]
    keep_items = _collect_step_items(steps, targets, schemas, pinned_step_texts, [])
    fetched_by_schema = {
        schema: {key: obj for key, obj in fetched.items() if key in keep_items.get(schema, [])}
        for schema, fetched in fetched_by_schema.items()
    }
    if env == "staging" and not full:
        recorded_apps = (env_state or {}).get("apps") or {}
        apps_to_deploy = [
            app_id for app_id in apps
            if (recorded_apps.get(str(app_id)) or {}).get("sourceSha256") != app_shas.get(app_id)
        ]
    elif env == "dev":
        apps_to_deploy = []
    else:
        apps_to_deploy = list(apps)
    staging_proof = "not-applicable"
    proof_refusal: str | None = None
    if env == "prod":
        effective, mismatches = effective_status(
            manifest, current_shas, app_shas, staging_state,
            superseded=superseded_files, execution_plan=execution_plan,
        )
        if effective == "staged":
            staging_proof = "matched staging"
        else:
            staging_proof = "missing"
            proof_refusal = _staging_refusal(slug, manifest, staging_state, mismatches, execution_plan, superseded_files)
            if enforce_staging_proof:
                failures.append(proof_refusal)

    ords_steps = [s for s in steps if s.section == "ords"]
    missing_ords_backing_steps: list[str] = []
    for step in ords_steps:
        schema_fetched = fetched_by_schema.get(step.schema, {})
        has_all_backed = bool(step.objects) and all(
            (schema_fetched.get(pair) or {}).get("exists") is True
            for pair in step.objects
        )
        if not has_all_backed:
            missing_ords_backing_steps.append(step.rel_file)
    if not ords_steps:
        ords_backing_objects = "not-applicable"
        ords_metadata_coverage = "not-applicable"
        ords_backup_coverage = "not-applicable"
        unbacked_ords_steps: list[str] = []
    else:
        ords_backing_objects = "missing" if missing_ords_backing_steps else "covered"
        ords_metadata_coverage = "unbacked"
        ords_backup_coverage = "unbacked"
        unbacked_ords_steps = [s.rel_file for s in ords_steps]

    if apps:
        if env == "dev":
            # ASHARIF 2026-11-25: DEV apps go through publish; a DEV run applies the SQL and skips the apps.
            pass
        else:
            if require_deployer and not (repo_root / "scripts" / "deploy.sh").is_file():
                failures.append(
                    "scripts/deploy.sh not found; cannot deploy APEX app(s): "
                    + ", ".join(str(a) for a in apps)
                )
            apps_dir = repo_root / "apps"
            publish_app_sh = repo_root / "scripts" / "publish_app.sh"
            if require_deployer and not publish_app_sh.is_file():
                failures.append(
                    "scripts/publish_app.sh not found; cannot validate APEX app(s) for --env "
                    + env
                    + ": "
                    + ", ".join(str(a) for a in apps)
                )
            describe_env_file = env_file_path
            if require_deployer and publish_app_sh.is_file() and describe_env_file is None:
                describe_env_file = _write_preflight_env_file(work_dir, values)
            if apps_dir.is_dir() or require_deployer or materialized_app_dirs:
                for app_id in apps:
                    mat_dir = materialized_app_dirs.get(app_id)
                    if mat_dir is not None:
                        matches = [mat_dir / "deployments" / f"{env}.json"]
                        matches = [p for p in matches if p.is_file() and not _is_reparse_or_symlink(p)]
                    elif env == "prod" and pinned_commit is not None:
                        # Resolution/materialization already recorded the failure for this app_id.
                        continue
                    else:
                        matches = []
                        if apps_dir.is_dir():
                            matches = [
                                p
                                for p in (*apps_dir.glob(f"*/{app_id}/deployments/{env}.json"), apps_dir / str(app_id) / "deployments" / f"{env}.json")
                                if p.is_file() and not _is_reparse_or_symlink(p)
                            ]
                            if env == "prod" and _is_git_repo(repo_root):
                                for m in matches:
                                    app_rel = m.parent.parent.relative_to(repo_root).as_posix()
                                    local = {f"{app_rel}/{name}" for name in LOCAL_APP_FILES}
                                    ignored_app = [p for p in _git_ignored_dir_paths(repo_root, app_rel) if p not in local]
                                    if ignored_app:
                                        failures.append(
                                            f"--env prod refuses Git-ignored paths in {app_rel}: {', '.join(ignored_app)}"
                                        )
                                        continue
                                    try:
                                        _git_check_clean_dir(repo_root, app_rel, app_rel, local_files=LOCAL_APP_FILES)
                                    except ReleaseError as exc:
                                        gate.warnings.append(f"release run would refuse now: {exc}")
                    if not matches:
                        failures.append(
                            f"APEX app {app_id} deployment descriptor not found under "
                            f"apps/*/{app_id}/deployments/{env}.json"
                        )
                        continue
                    if not require_deployer or not publish_app_sh.is_file():
                        continue
                    child_env = {**os.environ, **{k: str(v) for k, v in values.items()}}
                    if describe_env_file is not None:
                        child_env["PROJECT_ENV_FILE"] = str(describe_env_file)
                    describe_cmd = [bash_command(), publish_app_sh.as_posix(), str(app_id), "--env", env]
                    if mat_dir is not None:
                        describe_cmd.extend(["--app-source-dir", mat_dir.as_posix()])
                    describe_cmd.append("--describe")
                    proc = subprocess.run(
                        describe_cmd,
                        cwd=repo_root,
                        env=child_env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                        check=False,
                    )
                    if proc.returncode != 0:
                        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
                        failures.append(f"APEX app {app_id} descriptor validation failed for --env {env}: {detail}")
                        continue
                    desc_lines = proc.stdout.splitlines()
                    if len(desc_lines) != 6:
                        failures.append(
                            f"APEX app {app_id} --describe returned {len(desc_lines)} lines, expected 6"
                        )
                    elif not desc_lines[3].strip() or not desc_lines[4].strip():
                        failures.append(
                            f"APEX app {app_id} target connection/user is not configured for --env {env}"
                        )

    return PreflightResult(
        manifest=manifest,
        steps=steps,
        schemas=schemas,
        apps=apps,
        targets=targets,
        identities=identities,
        fetched_by_schema=fetched_by_schema,
        failures=failures,
        pinned_step_texts=pinned_step_texts,
        ords_backup_coverage=ords_backup_coverage,
        ords_backing_objects=ords_backing_objects,
        ords_metadata_coverage=ords_metadata_coverage,
        unbacked_ords_steps=unbacked_ords_steps,
        materialized_app_dirs=materialized_app_dirs,
        to_apply=run_files,
        skipped=skipped_files,
        drifted=drifted,
        current_shas=current_shas,
        bundle_steps=all_steps,
        execution_plan=execution_plan,
        resume_baseline=resume_baseline,
        app_shas=app_shas,
        apps_to_deploy=apps_to_deploy,
        env_state=env_state,
        staging_proof=staging_proof,
        resumed=resumed,
        resume_changed=resume_changed,
        partial=partial,
        ddl_files=ddl_files,
        superseded=superseded_steps,
        gate_notes=gate.notes,
        duplicate_notes=gate.duplicate_notes,
        warnings=gate.warnings,
        needs=needs_report,
        # --full on staging or DEV is for a restored database, where the failed run never happened. Production always
        # runs every step, so --full changes nothing there and must not drop the record either.
        failed_record=None if full and env != "prod" else failed_record,
        proof_refusal=proof_refusal,
    )


def _staging_refusal(
    slug: str, manifest: Mapping[str, Any], staging_state: Mapping[str, Any] | None, mismatches: list[str],
    plan: list[dict[str, str]], superseded: list[str],
) -> str:
    """Why production refuses a bundle without a matching staging record, and the step that solves it."""
    override = ", or pass --no-staging-proof"
    if manifest.get("status") != "staged":
        return f"release '{slug}' is not staged (status {manifest.get('status')!r}); run it on staging first{override}"
    if staging_state is None:
        return (f"releases/{slug}/state/staging.json is missing although release.json says 'staged'; restore that file "
                f"or run the release on staging again{override}")
    text = "bundle differs from what staging received: " + ", ".join(mismatches)
    recorded = recorded_execution_plan(staging_state, superseded)
    files = {step["file"] for step in plan}
    removed = [step["file"] for step in recorded or () if step["file"] not in files and step["section"] != "verify"]
    if removed:
        return (f"{text}; {', '.join(removed)} ran on staging and is no longer in the bundle, so production would not get "
                f"the same result: put it back, or re-run staging with --full on a fresh copy{override}")
    if "execution plan changed" in mismatches:
        return (f"{text}; staging ran the steps in another order: put them back in that order (new steps go at the end of "
                f"their list in release.json) and run it on staging once more, or re-run staging with --full if every step "
                f"can run twice{override}")
    if "missing execution plan" in mismatches and "executionPlan" in staging_state:
        return (f"{text}; the order staging ran the steps in is not proven (a failed run whose steps were moved in between, "
                f"or an older record that Git cannot complete): re-run staging with --full if every step can run twice{override}")
    return f"{text}; run it on staging once more{override}"


def cmd_check(
    repo_root: Path,
    bundle_arg: str,
    *,
    env: str,
    fmt: str,
    allow_existing: bool,
    environ: Mapping[str, str] | None,
    runner: Callable,
    full: bool = False,
    resume: bool = False,
) -> int:
    slug = _parse_bundle_slug(bundle_arg)
    values = _load_env(repo_root, environ)
    env_file_path = _resolve_env_file(repo_root, environ)
    scratch_root = repo_root / "scratch"
    scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="release-check-", dir=scratch_root) as tmp_dir:
        try:
            pre = _preflight_bundle(
                repo_root,
                slug,
                env,
                allow_existing=allow_existing,
                confirm_target=None,
                values=values,
                runner=runner,
                work_dir=Path(tmp_dir),
                env_file_path=env_file_path,
                full=full,
                resume=resume,
            )
        except _GateRefused as refusal:
            return _print_gate_refusal(slug, env, fmt, refusal)
    steps = pre.steps
    schemas = pre.schemas
    apps = pre.apps
    targets = pre.targets
    identities = pre.identities
    failures = pre.failures
    plan = {
        "schemaVersion": SCHEMA_VERSION,
        "slug": slug,
        "environment": env,
        "passed": not failures,
        "schemas": schemas,
        "targets": {
            schema: {
                "connection": targets[schema].connection,
                "expectedUser": targets[schema].expected_user,
                "schema": targets[schema].schema,
                "identity": identities[schema],
            }
            for schema in schemas
        },
        "steps": [
            {
                "section": s.section,
                "schema": s.schema,
                "file": s.rel_file,
                **({"objectType": s.object_type, "objectName": s.object_name, "mode": s.mode} if s.section == "code" else {}),
            }
            for s in steps
        ],
        "apps": apps,
        "ordsBackupCoverage": pre.ords_backup_coverage,
        "ordsBackingObjects": pre.ords_backing_objects,
        "ordsMetadataCoverage": pre.ords_metadata_coverage,
        "unbackedOrdsSteps": pre.unbacked_ords_steps,
        "apply": pre.to_apply,
        "skipped": pre.skipped,
        "drifted": pre.drifted,
        "superseded": _superseded_json(pre.superseded),
        "notes": pre.gate_notes,
        "duplicateNotes": pre.duplicate_notes,
        "warnings": pre.warnings,
        "needs": pre.needs,
        "resumed": pre.resumed,
        "resumeChanged": pre.resume_changed,
        "appsToDeploy": pre.apps_to_deploy,
        "stagingProof": pre.staging_proof,
        "stagingProofRefusal": pre.proof_refusal,
        "failures": failures,
    }
    if fmt == "json":
        print(json.dumps(plan, indent=2))
    else:
        print(f"Release check: {slug} -> {env}")
        for schema in schemas:
            ident = identities[schema]
            print(
                f"  Target {schema}: DB_UNIQUE_NAME={ident['db_unique_name']} "
                f"CON_NAME={ident['con_name']} USER={ident['session_user']}"
            )
        print(f"  Execution plan: {len(steps)} SQL step(s), {len(apps)} app deploy(s)")
        for s in steps:
            extra = f" [{s.mode} {s.object_type}:{s.object_name}]" if s.section == "code" else ""
            print(f"    - {s.schema}: {s.rel_file}{extra}")
        for app_id in apps:
            if env == "dev":
                note = " (skipped on DEV: use publish)"
            else:
                note = "" if app_id in pre.apps_to_deploy else " (unchanged since last run, skipped)"
            print(f"    - APEX app deploy: {app_id}{note}")
        # ASHARIF 2026-11-25: what this environment already holds (state/<env>.json)
        for line in _plan_lines(pre, slug, env, resume=resume):
            print(line)
        for note in pre.gate_notes:
            print(f"  NOTE: {note}")
        if env == "prod":
            print(f"  Staging proof: {pre.staging_proof}")
            if pre.proof_refusal:
                print(f"  WARNING: release run would refuse now: {pre.proof_refusal}")
        if pre.unbacked_ords_steps:
            print(
                "  WARNING: ORDS backup coverage: unbacked steps: "
                + ", ".join(pre.unbacked_ords_steps)
                + f" (ORDS metadata coverage={pre.ords_metadata_coverage}, backingObjects={pre.ords_backing_objects}; "
                + "release run requires --allow-unbacked-ords)"
            )
        if failures:
            print("  FAILURES:")
            for msg in failures:
                print(f"    * {msg}")
        else:
            print("  Preflight checks passed.")
    return 1 if failures else 0


def _print_gate_refusal(slug: str, env: str, fmt: str, refusal: _GateRefused) -> int:
    """check output when the cross-bundle gate refuses: same keys as a plan, nothing planned, no database."""
    gate = refusal.gate
    if fmt == "json":
        print(json.dumps({
            "schemaVersion": SCHEMA_VERSION,
            "slug": slug,
            "environment": env,
            "passed": False,
            "schemas": [],
            "targets": {},
            "steps": [],
            "apps": [],
            "apply": [],
            "skipped": [],
            "drifted": [],
            "superseded": _superseded_json(refusal.superseded),
            "notes": gate.notes,
            "duplicateNotes": gate.duplicate_notes,
            "warnings": gate.warnings,
            "needs": [],
            "failures": gate.failures,
        }, indent=2))
        return 1
    print(f"Release check: {slug} -> {env}")
    for note in gate.notes:
        print(f"  NOTE: {note}")
    for text in gate.warnings:
        print(f"  WARNING: {text}")
    for step in refusal.superseded:
        print(_superseded_line(step))
    print("  FAILURES:")
    for msg in gate.failures:
        print(f"    * {msg}")
    return 1


def _plan_lines(pre: PreflightResult, slug: str, env: str, *, resume: bool) -> list[str]:
    """ASHARIF 2026-11-25: what this run applies and skips, and why, for check and run output."""
    resumed_set = set(pre.resumed)
    plain_skipped = [rel for rel in pre.skipped if rel not in resumed_set]
    lines = [
        f"  State for {env}: apply {len(pre.to_apply)}, skip {len(plain_skipped)}, "
        f"resume-skip {len(pre.resumed)}, drift {len(pre.drifted)}"
    ]
    lines.extend(f"  WARNING: {text}" for text in pre.warnings)
    if pre.needs:
        missing = sum(1 for item in pre.needs if not item["found"])
        lines.append(f"  Needs on {env}: {len(pre.needs)} checked, {missing} missing")
        lines.extend(f"    {'found  ' if item['found'] else 'MISSING'} {item['need']}" for item in pre.needs)
    # ASHARIF 2026-11-30: superseded steps are listed, never applied
    for step in pre.superseded:
        lines.append(_superseded_line(step))
    drifted_set = set(pre.drifted)
    for rel in pre.to_apply:
        if rel in drifted_set:
            lines.append(f"    drift: {rel} (changed on {env} since our apply)")
        elif rel in set(pre.resume_changed):
            lines.append(f"    apply: {rel} (finished by the failed run, but edited since; runs again)")
        else:
            lines.append(f"    apply: {rel}")
    for rel in pre.resumed:
        lines.append(f"    resume: {rel} (finished by the failed run; skipped by --resume)")
    for rel in plain_skipped:
        lines.append(f"    skip:  {rel} (already applied on {env}, unchanged)")
    if pre.partial is not None:
        # ASHARIF 2026-11-26: the file the failed run stopped in runs again in full, and old records get a warning
        finished_now, _changed = resumable_steps(pre.partial, pre.current_shas, pre.ddl_files)
        first_open = next((rel for rel in pre.ddl_files if rel not in set(finished_now)), None)
        if first_open is not None:
            lines.append(
                f"    first unfinished 01-ddl: {first_open} (runs again in full, from its first statement)"
            )
    if pre.partial is not None and not resume:
        done = len(pre.partial.get("steps") or {})
        at = pre.partial.get("at")
        age = record_age_days(at, datetime.now(timezone.utc))
        age_text = f", {age:g} day(s) old" if age is not None else ""
        lines.append(
            f"  NOTE: a failed run left releases/{slug}/state/{env}.partial.json ({done} finished 01-ddl step(s), "
            f"at {at}{age_text}). " + ("Add --resume to skip them; without it every step runs again." if done else
                                       "An object it left invalid still counts as new in this run.")
        )
        if done and age is not None and age > PARTIAL_STALE_DAYS:
            lines.append(
                f"  WARNING: that failed-run record is older than {PARTIAL_STALE_DAYS} days; confirm the target "
                "still holds the finished files before using --resume"
            )
    return lines
