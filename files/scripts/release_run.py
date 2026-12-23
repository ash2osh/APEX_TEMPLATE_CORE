"""`release run`.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from typing import Any

from .release_state import (
    build_partial, clear_partial, partial_has_exact_invalid_names, recorded_execution_plan, write_partial,
)
from .release_base import (
    BundleStep, INTERRUPTED_MESSAGE, PreflightResult, ReleaseError, ReleaseUsageError, _acquire_release_lock,
    _parse_bundle_slug, _read_json_object, _safe_bundle_dir, _unique_run_id, _utc_now, _write_json_lf,
)
from .release_manifest import _load_env, _resolve_env_file
from .release_session import (
    _assert_matching_session_identity, _extract_framed_json, _fetch_schema_objects, _format_source_as_ddl,
    _run_driver, _run_marked_session, _say, _short_error, _source_text_for_hash, _verify_live_identity,
)
from .release_git import _git_create_release_tag, _git_head_sha, _verify_prod_git_clean
from .release_preflight import _plan_lines, _preflight_bundle
from .release_drivers import (
    _invalid_set, _recompile_errors, _recompile_targets, _render_apply_driver, _render_batch_apply_driver,
    _render_before_invalids_driver, _render_post_apply_driver, _render_recompile_driver, _render_verify_driver,
)
from .release_record import _call_app_deployer, _capture_live_hashes, _invoke_app_deploy, _record_run_state


@dataclass
class RunContext:
    """What one `release run` knows: its arguments, the preflight result and the progress the report prints."""

    # arguments and paths
    repo_root: Path
    slug: str
    env: str
    confirm_target: str
    allow_existing: bool
    skip_backup: bool
    allow_unbacked_ords: bool
    values: dict[str, str]
    env_file_path: Path | None
    runner: Callable
    app_deployer: Callable[..., None]
    full: bool
    no_staging_proof: bool
    resume: bool
    scratch_root: Path
    run_id: str
    report_path: Path
    # per-environment state summary for the report; the failed-run record (state/<env>.partial.json) serves --resume
    run_mode: str
    state_rel: str
    partial_rel: str
    partial_status: str
    # set while the run proceeds
    tmp_path: Path = Path()
    pinned_commit: str | None = None
    release_commit: str = "unknown"
    pre: PreflightResult | None = None
    manifest: dict[str, Any] = field(default_factory=lambda: {"status": "draft"})
    manifest_baseline: dict[str, Any] = field(default_factory=dict)
    steps: Sequence[BundleStep] = ()
    schemas: list[str] = field(default_factory=list)
    targets: Mapping[str, Any] = field(default_factory=dict)
    identities: dict[str, dict[str, str]] = field(default_factory=dict)
    fetched_by_schema: Mapping[str, Any] = field(default_factory=dict)
    failures: Sequence[str] = ()
    pinned_step_texts: Mapping[str, str] = field(default_factory=dict)
    materialized_app_dirs: Mapping[int, Path] = field(default_factory=dict)
    patch_sources_by_schema: dict[str, dict[tuple[str, str], str]] = field(default_factory=dict)
    before_invalids: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    after_invalids: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    new_invalids: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    recompiled: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    # ASHARIF 2026-12-23: objects the recompile tried and left invalid, with Oracle's last error (may be empty)
    recompile_failed: dict[str, dict[tuple[str, str], str]] = field(default_factory=dict)
    warnings_by_schema: dict[str, list[Mapping[str, Any]]] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)
    completed_phases: list[str] = field(default_factory=list)
    finished_steps: set[str] = field(default_factory=set)
    deployed_apps: list[int] = field(default_factory=list)
    dev_skipped_apps: list[int] = field(default_factory=list)
    resumed_files: list[str] = field(default_factory=list)
    applied_count: int = 0
    skipped_count: int = 0
    staging_proof: str = "not-applicable"
    backup_label: str = "not-started"
    ords_backup_coverage: str = "unknown"
    ords_backing_objects: str = "unknown"
    ords_metadata_coverage: str = "unknown"
    unbacked_ords_steps: list[str] = field(default_factory=list)
    tag_status: str = "not-applicable"
    state_written: bool = False
    preflight_started: bool = False
    apply_started: bool = False
    outcome: str = "FAILED"
    error_message: str | None = None


def _phase_preflight(ctx: RunContext) -> None:
    """Steps 1-2: read the bundle, check the targets read-only and print the plan."""
    # Step 1-2: Preflight + target confirmation
    ctx.preflight_started = True
    _say(f"Release {ctx.slug} -> {ctx.env} (confirm target {ctx.confirm_target.strip()}, commit {ctx.release_commit[:12]})")
    _say("[Step 1-2/6] Preflight: read bundle files, check target identity and object state (read-only)")
    t0 = time.monotonic()
    try:
        ctx.pre = _preflight_bundle(
            ctx.repo_root,
            ctx.slug,
            ctx.env,
            allow_existing=ctx.allow_existing,
            confirm_target=ctx.confirm_target,
            values=ctx.values,
            runner=ctx.runner,
            work_dir=ctx.tmp_path / "preflight",
            require_deployer=(ctx.app_deployer is _invoke_app_deploy),
            pinned_commit=ctx.pinned_commit,
            env_file_path=ctx.env_file_path,
            full=ctx.full,
            enforce_staging_proof=not ctx.no_staging_proof,
            resume=ctx.resume,
        )
    finally:
        ctx.timings["preflight"] = round(time.monotonic() - t0, 3)
    ctx.resumed_files = list(ctx.pre.resumed)
    for schema_name, ident in ctx.pre.identities.items():
        _say(
            f"  Target {schema_name}: DB_UNIQUE_NAME={ident.get('db_unique_name')} "
            f"CON_NAME={ident.get('con_name')} USER={ident.get('session_user')}"
        )
    for line in _plan_lines(ctx.pre, ctx.slug, ctx.env, resume=ctx.resume):
        _say(line)
    for note in ctx.pre.gate_notes:
        _say(f"  NOTE: {note}")
    ctx.manifest = ctx.pre.manifest
    ctx.manifest_baseline = json.loads(json.dumps(ctx.manifest))
    ctx.steps = ctx.pre.steps
    ctx.schemas = ctx.pre.schemas
    ctx.targets = ctx.pre.targets
    ctx.identities = ctx.pre.identities
    ctx.fetched_by_schema = ctx.pre.fetched_by_schema
    ctx.failures = ctx.pre.failures
    ctx.pinned_step_texts = ctx.pre.pinned_step_texts
    ctx.ords_backup_coverage = ctx.pre.ords_backup_coverage
    ctx.ords_backing_objects = ctx.pre.ords_backing_objects
    ctx.ords_metadata_coverage = ctx.pre.ords_metadata_coverage
    ctx.unbacked_ords_steps = list(ctx.pre.unbacked_ords_steps)
    ctx.materialized_app_dirs = ctx.pre.materialized_app_dirs
    ctx.applied_count = len(ctx.pre.to_apply)
    ctx.skipped_count = len(ctx.pre.skipped)
    ctx.staging_proof = ctx.pre.staging_proof
    if ctx.env == "dev":
        ctx.dev_skipped_apps = list(ctx.pre.apps)
    if ctx.env == "prod" and ctx.no_staging_proof and ctx.staging_proof != "matched staging":
        ctx.staging_proof = "skipped (--no-staging-proof)"
    ctx.before_invalids = dict(ctx.pre.resume_baseline)
    ctx.after_invalids = {schema: set() for schema in ctx.schemas}
    ctx.new_invalids = {schema: [] for schema in ctx.schemas}
    if ctx.failures:
        raise ReleaseError("Preflight refused:\n  - " + "\n  - ".join(ctx.failures))
    ctx.completed_phases.append("preflight")
    _say(f"  Preflight passed in {ctx.timings['preflight']:.1f}s")

    ctx.patch_sources_by_schema = {schema: {} for schema in ctx.schemas}
    for step in ctx.steps:
        if step.section == "code" and step.mode == "patch" and step.object_type and step.object_name:
            obj = ctx.fetched_by_schema[step.schema].get((step.object_type, step.object_name), {})
            ctx.patch_sources_by_schema[step.schema][(step.object_type, step.object_name)] = _source_text_for_hash(
                step.object_type, obj
            )


def _phase_backup(ctx: RunContext) -> None:
    """Step 3: save the current definition of every object this run touches."""
    # Step 3: Backup existing target objects
    _say("[Step 3/6] Backup: save the current definition of every object this run touches")
    t1 = time.monotonic()
    try:
        if ctx.unbacked_ords_steps and not ctx.allow_unbacked_ords:
            raise ReleaseError(
                "03-ords/ step(s) lack ORDS metadata backup coverage: "
                + ", ".join(ctx.unbacked_ords_steps)
                + ". Step 3 does not export ORDS module/route/handler metadata; "
                + "pass --allow-unbacked-ords (even with --skip-backup) when proceeding without an ORDS metadata export."
            )
        if ctx.skip_backup:
            ctx.backup_label = "skipped"
            if any(s.section == "ords" for s in ctx.steps):
                ctx.ords_backing_objects = "skipped"
        else:
            backup_dir = ctx.scratch_root / "backups" / f"{ctx.slug}-{ctx.env}-{ctx.run_id}"
            backup_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
            ctx.backup_label = backup_dir.relative_to(ctx.repo_root).as_posix()
            expected_objects: list[dict[str, str]] = []
            backed_up: list[dict[str, str]] = []
            try:
                for schema in ctx.schemas:
                    existing_items = [
                        key
                        for key, obj in ctx.fetched_by_schema[schema].items()
                        if obj.get("exists") is True
                    ]
                    for obj_type, obj_name in existing_items:
                        expected_objects.append({
                            "schema": schema,
                            "objectType": obj_type,
                            "objectName": obj_name,
                        })
                    if not existing_items:
                        continue
                    backup_identity, backed = _fetch_schema_objects(
                        ctx.runner,
                        ctx.targets[schema],
                        ctx.tmp_path / f"backup-{schema}",
                        existing_items,
                        include_ddl=True,
                        environ=ctx.values,
                    )
                    _assert_matching_session_identity(
                        backup_identity,
                        ctx.identities[schema],
                        schema=schema,
                        phase="backup",
                        confirm_target=ctx.confirm_target,
                    )
                    for obj_type, obj_name in existing_items:
                        obj = backed.get((obj_type, obj_name)) or {}
                        raw_ddl = obj.get("ddl")
                        raw_source = obj.get("source")
                        if isinstance(raw_ddl, str) and raw_ddl.strip():
                            backup_format = "ddl"
                            content = raw_ddl.replace("\r\n", "\n").rstrip("\n") + "\n"
                        elif (
                            obj_type in {"PACKAGE", "PACKAGE BODY", "PROCEDURE", "FUNCTION", "TRIGGER", "TYPE", "TYPE BODY"}
                            and isinstance(raw_source, str)
                            and raw_source.strip()
                        ):
                            backup_format = "source-ddl"
                            content = _format_source_as_ddl(obj_type, obj_name, ctx.targets[schema].schema, raw_source)
                        else:
                            ddl_err = obj.get("ddlError")
                            detail = f" ({ddl_err})" if isinstance(ddl_err, str) and ddl_err.strip() else ""
                            raise ReleaseError(
                                f"Backup failed before apply: existing object {schema}.{obj_name} ({obj_type}) "
                                f"returned empty DDL/source{detail}"
                            )
                        fname = f"{schema}.{obj_type.replace(' ', '_')}.{obj_name}.sql"
                        (backup_dir / fname).write_text(content, encoding="utf-8", newline="\n")
                        backed_up.append({
                            "schema": schema,
                            "objectType": obj_type,
                            "objectName": obj_name,
                            "file": fname,
                            "format": backup_format,
                        })
            finally:
                _write_json_lf(
                    backup_dir / "backup-manifest.json",
                    {
                        "slug": ctx.slug,
                        "environment": ctx.env,
                        "expectedObjects": expected_objects,
                        "objects": backed_up,
                        "ordsBackupCoverage": ctx.ords_backup_coverage,
                        "ordsBackingObjects": ctx.ords_backing_objects,
                        "ordsMetadataCoverage": ctx.ords_metadata_coverage,
                        "unbackedOrdsSteps": ctx.unbacked_ords_steps,
                    },
                )
        ctx.completed_phases.append("backup")
        _say(f"  Backup: {ctx.backup_label}")
    finally:
        ctx.timings["backup"] = round(time.monotonic() - t1, 3)


def _baseline_names_are_exact(ctx: RunContext) -> bool:
    """False when the baseline came from an older partial record, which holds the names in upper case."""
    return not ctx.pre.resume_baseline or partial_has_exact_invalid_names(ctx.pre.partial or {})


def _new_invalid_objects(ctx: RunContext, schema: str, after: set[tuple[str, str]]) -> list[tuple[str, str]]:
    """The objects invalid now that were not invalid before the run."""
    before = ctx.before_invalids[schema]
    if _baseline_names_are_exact(ctx):
        return sorted(after - before)
    # ASHARIF 2026-12-23: an older record cannot tell "my_view" from MY_VIEW, so it is compared without letter case.
    folded = {(obj_type, name.upper()) for obj_type, name in before}
    return sorted(item for item in after if (item[0], item[1].upper()) not in folded)


def _describe_new_invalid(item: tuple[str, str], failed: Mapping[tuple[str, str], str]) -> str:
    """Describe one new invalid object: TYPE NAME, tagged when the recompile tried it and it stayed invalid."""
    text = f"{item[0]} {item[1]}"
    if item not in failed:
        return text
    reason = f"; Oracle: {failed[item]}" if failed[item] else ""
    return f"{text} (still invalid after a recompile{reason})"


def _check_post_apply(ctx: RunContext, schema: str, post_payload: Mapping[str, Any], schema_code_steps: Sequence[BundleStep]) -> None:
    """Refuse compile errors, new invalid objects and code objects that are missing or not VALID."""
    code_errors = post_payload.get("errors") or []
    if code_errors:
        formatted_errs = [
            f"{e.get('objectType')} {e.get('objectName')} L{e.get('line')}:{e.get('position')}: {e.get('text')}"
            for e in code_errors
        ]
        raise ReleaseError(f"Compilation errors in {schema}:\n  - " + "\n  - ".join(formatted_errs))

    code_warnings = post_payload.get("warnings") or []
    if code_warnings:
        ctx.warnings_by_schema[schema] = list(code_warnings)

    after_set = _invalid_set(post_payload.get("invalids") or [])
    delta = _new_invalid_objects(ctx, schema, after_set)
    ctx.after_invalids[schema] = after_set
    ctx.new_invalids[schema] = delta
    if delta:
        failed = ctx.recompile_failed.get(schema, {})
        names = ", ".join(_describe_new_invalid(item, failed) for item in delta)
        raise ReleaseError(f"New invalid objects appeared in {schema}: {names}")

    expected_map = {
        (str(item.get("objectType", "")).upper(), str(item.get("objectName", "")).upper()): str(
            item.get("status", "")
        ).upper()
        for item in (post_payload.get("expectedObjects") or [])
        if isinstance(item, dict)
    }
    unique_expected = list(
        dict.fromkeys((s.object_type, s.object_name) for s in schema_code_steps if s.object_type and s.object_name)
    )
    missing_expected = [
        f"{obj_type} {obj_name}"
        for obj_type, obj_name in unique_expected
        if (obj_type, obj_name) not in expected_map
    ]
    if missing_expected:
        raise ReleaseError(
            f"Expected code object(s) missing in {ctx.targets[schema].schema} after apply: "
            + ", ".join(missing_expected)
        )
    non_valid_expected = [
        f"{obj_type} {obj_name} ({expected_map[(obj_type, obj_name)]})"
        for obj_type, obj_name in unique_expected
        if expected_map[(obj_type, obj_name)] != "VALID"
    ]
    if non_valid_expected:
        raise ReleaseError(
            f"Expected code object(s) not VALID in {ctx.targets[schema].schema} after apply: "
            + ", ".join(non_valid_expected)
        )


def _read_post_apply(ctx: RunContext, schema: str, code_steps: Sequence[BundleStep], run_name: str) -> Mapping[str, Any]:
    """Read ALL_ERRORS and the invalid objects of one schema in a read-only session."""
    driver_sql = _render_post_apply_driver(
        ctx.targets[schema],
        code_steps,
        confirm_target=ctx.confirm_target,
        preflight_con_name=ctx.identities[schema].get("con_name"),
    )
    output = _run_driver(
        ctx.runner,
        ctx.targets[schema],
        ctx.tmp_path / f"{run_name}-{schema}",
        "release-post-apply.sql",
        driver_sql,
        phase="postconditions",
        environ=ctx.values,
    )
    return _extract_framed_json(output, "POST_APPLY")


def _recompile_and_check(
    ctx: RunContext, schema: str, post_payload: Mapping[str, Any], code_steps: Sequence[BundleStep]
) -> None:
    """Check one schema after apply; first recompile, once, the objects this run made invalid.

    ASHARIF 2026-12-22: replacing a package spec leaves its dependents INVALID although they compile. Objects that were
    already invalid before the run are never touched, and an object that does not compile still refuses the run.
    """
    _say(f"  Checking {schema}: compile errors and new invalid objects")
    after_set = _invalid_set(post_payload.get("invalids") or [])
    stale = _new_invalid_objects(ctx, schema, after_set)
    # ASHARIF 2026-12-23: the figures are set before the recompile session, so a failure in it does not report 0
    ctx.after_invalids[schema] = after_set
    ctx.new_invalids[schema] = stale
    # Only the types the recompile statements cover are tried; the others are never named as recompiled.
    tried = _recompile_targets(stale)
    if tried and not post_payload.get("errors"):
        driver_sql = _render_recompile_driver(
            ctx.targets[schema],
            tried,
            confirm_target=ctx.confirm_target,
            preflight_con_name=ctx.identities[schema].get("con_name"),
        )
        _say(f"  {schema}: recompiling {len(tried)} object(s) this run made invalid: "
             + ", ".join(f"{t} {n}" for t, n in tried))
        output = _run_driver(
            ctx.runner,
            ctx.targets[schema],
            ctx.tmp_path / f"recompile-{schema}",
            "release-recompile.sql",
            driver_sql,
            phase="apply",
            environ=ctx.values,
        )
        if "RELEASE_RECOMPILE_DONE" not in set(output.splitlines()):
            raise ReleaseError(f"Recompile did not emit RELEASE_RECOMPILE_DONE for {schema}")
        errors = _recompile_errors(output, tried)
        post_payload = _read_post_apply(ctx, schema, code_steps, "post-recompile")
        still_invalid = _invalid_set(post_payload.get("invalids") or [])
        ctx.recompiled[schema] = [item for item in tried if item not in still_invalid]
        ctx.recompile_failed[schema] = {item: errors.get(item, "") for item in tried if item in still_invalid}
    _check_post_apply(ctx, schema, post_payload, code_steps)
    _say(f"  {schema}: no compile errors, no new invalid objects")


def _capture_before_invalids(ctx: RunContext, schema: str) -> None:
    # ASHARIF 2026-12-03: resume compares against the observation made before the first write.
    if schema in ctx.before_invalids:
        return
    # Read the invalid-object baseline in its own read-only session before any DDL runs (see _render_apply_driver).
    before_sql = _render_before_invalids_driver(
        ctx.targets[schema],
        confirm_target=ctx.confirm_target,
        preflight_con_name=ctx.identities[schema].get("con_name"),
    )
    before_output = _run_driver(
        ctx.runner,
        ctx.targets[schema],
        ctx.tmp_path / f"before-invalids-{schema}",
        "release-before-invalids.sql",
        before_sql,
        phase="preconditions",
        environ=ctx.values,
    )
    before_payload = _extract_framed_json(before_output, "BEFORE_INVALID")
    before_identity = _verify_live_identity(before_payload.get("identity") or {}, ctx.targets[schema])
    _assert_matching_session_identity(
        before_identity,
        ctx.identities[schema],
        schema=schema,
        phase="preconditions",
        confirm_target=ctx.confirm_target,
    )
    ctx.before_invalids[schema] = _invalid_set(before_payload.get("invalids") or [])


def _apply_one_schema(ctx: RunContext, schema: str) -> None:
    """One schema: a read-only baseline session, then one apply session."""
    schema_apply_steps = [s for s in ctx.steps if s.schema == schema and s.section in {"ddl", "code", "ords"}]
    schema_code_steps = [s for s in schema_apply_steps if s.section == "code"]
    _capture_before_invalids(ctx, schema)
    driver_sql = _render_apply_driver(
        ctx.targets[schema],
        schema_apply_steps,
        allow_existing=ctx.allow_existing,
        confirm_target=ctx.confirm_target,
        preflight_con_name=ctx.identities[schema].get("con_name"),
        patch_sources=ctx.patch_sources_by_schema[schema],
        step_texts=ctx.pinned_step_texts,
    )
    positions = {s.rel_file: i for i, s in enumerate(schema_apply_steps, 1)}
    output = _run_marked_session(
        ctx.runner,
        ctx.targets[schema],
        ctx.tmp_path / f"apply-{schema}",
        "release-apply.sql",
        driver_sql,
        phase="apply",
        environ=ctx.values,
        session_steps=schema_apply_steps,
        positions=positions,
        total=len(schema_apply_steps),
        finished=ctx.finished_steps,
    )
    output_lines = set(output.splitlines())
    for sstep in schema_apply_steps:
        marker = f"RELEASE_STEP_END:{sstep.rel_file}"
        if marker not in output_lines:
            raise ReleaseError(f"Apply missing step completion marker {marker} for {schema}")
    _recompile_and_check(ctx, schema, _extract_framed_json(output, "POST_APPLY"), schema_code_steps)


def _apply_schema_batches(ctx: RunContext, apply_schemas: list[str]) -> None:
    """Capture baselines, apply consecutive same-schema batches, then check each touched schema."""
    for schema in apply_schemas:
        _capture_before_invalids(ctx, schema)

    # 4b. Execute strictly by phase (ddl -> code -> ords), grouping consecutive same-schema steps.
    batch_num = 0
    run_order = [s for sec in ("ddl", "code", "ords") for s in ctx.steps if s.section == sec]
    positions = {s.rel_file: i for i, s in enumerate(run_order, 1)}
    for section in ("ddl", "code", "ords"):
        phase_steps = [s for s in ctx.steps if s.section == section]
        for batch_schema, batch_iter in groupby(phase_steps, key=lambda s: s.schema):
            batch_num += 1
            batch_steps = list(batch_iter)
            driver_sql = _render_batch_apply_driver(
                ctx.targets[batch_schema],
                batch_steps,
                allow_existing=ctx.allow_existing,
                confirm_target=ctx.confirm_target,
                preflight_con_name=ctx.identities[batch_schema].get("con_name"),
                patch_sources=ctx.patch_sources_by_schema[batch_schema],
                step_texts=ctx.pinned_step_texts,
            )
            batch_output = _run_marked_session(
                ctx.runner,
                ctx.targets[batch_schema],
                ctx.tmp_path / f"apply-{batch_num:02d}-{section}-{batch_schema}",
                f"release-apply-{section}-{batch_schema}.sql",
                driver_sql,
                phase="apply",
                environ=ctx.values,
                session_steps=batch_steps,
                positions=positions,
                total=len(run_order),
                finished=ctx.finished_steps,
            )
            batch_lines = set(batch_output.splitlines())
            if "RELEASE_BATCH_APPLIED" not in batch_lines:
                raise ReleaseError(
                    f"Batch apply did not emit RELEASE_BATCH_APPLIED for {batch_schema} ({section})"
                )
            for bstep in batch_steps:
                marker = f"RELEASE_STEP_END:{bstep.rel_file}"
                if marker not in batch_lines:
                    raise ReleaseError(
                        f"Batch apply missing step completion marker {marker} for {batch_schema}"
                    )

    # 4c. After all apply phases finish, check ALL_ERRORS and invalid-object delta per schema.
    check_steps = [s for s in ctx.pre.bundle_steps if s.superseded_by is None] if ctx.resume else ctx.steps
    for schema in apply_schemas:
        schema_code_steps = [s for s in check_steps if s.schema == schema and s.section == "code"]
        _recompile_and_check(ctx, schema, _read_post_apply(ctx, schema, schema_code_steps, "post-apply"), schema_code_steps)


def _phase_apply(ctx: RunContext) -> None:
    """Step 4: 01-ddl, then 02-code, then 03-ords, with the invalid-object delta."""
    # Step 4: Execute all 01-ddl -> all 02-code -> all 03-ords (consecutive schema batches) + invalid delta
    _say("[Step 4/6] Apply: 01-ddl, then 02-code, then 03-ords (each 01-ddl file is committed when it finishes)")
    ctx.apply_started = True
    t2 = time.monotonic()
    try:
        touched = {step.schema for step in ctx.pre.bundle_steps}
        check_schemas = [schema for schema in ctx.schemas if schema in touched]
        if len(check_schemas) == 1 and not ctx.resume and any(s.section != "verify" for s in ctx.steps):
            _apply_one_schema(ctx, check_schemas[0])
        elif check_schemas:
            _apply_schema_batches(ctx, check_schemas)
        ctx.completed_phases.append("apply")
    finally:
        ctx.timings["apply"] = round(time.monotonic() - t2, 3)


def _phase_verify(ctx: RunContext) -> None:
    """Step 4b: the 04-verify smoke scripts, read-only."""
    # Step 4b: 04-verify smoke scripts (read-only)
    verify_all = [s for s in ctx.steps if s.section == "verify"]
    if verify_all:
        _say(f"[Step 4b/6] Verify: {len(verify_all)} 04-verify script(s) (read-only)")
    else:
        _say("[Step 4b/6] Verify: no 04-verify scripts in this bundle")
    verify_positions = {s.rel_file: i for i, s in enumerate(verify_all, 1)}
    verify_done: set[str] = set()
    t3 = time.monotonic()
    try:
        for schema in ctx.schemas:
            verify_steps = [s for s in ctx.steps if s.schema == schema and s.section == "verify"]
            if not verify_steps:
                continue
            driver_sql = _render_verify_driver(
                ctx.targets[schema],
                verify_steps,
                confirm_target=ctx.confirm_target,
                preflight_con_name=ctx.identities[schema].get("con_name"),
                step_texts=ctx.pinned_step_texts,
            )
            output = _run_marked_session(
                ctx.runner,
                ctx.targets[schema],
                ctx.tmp_path / f"verify-{schema}",
                "release-verify.sql",
                driver_sql,
                phase="postconditions",
                environ=ctx.values,
                session_steps=verify_steps,
                positions=verify_positions,
                total=len(verify_all),
                finished=verify_done,
                start_prefix="RELEASE_VERIFY_START:",
                end_prefix="RELEASE_VERIFY_END:",
            )
            if "RELEASE_VERIFY_OK" not in output.splitlines():
                raise ReleaseError(f"04-verify smoke scripts did not complete cleanly for {schema}")
        ctx.completed_phases.append("verify")
    finally:
        ctx.timings["verify"] = round(time.monotonic() - t3, 3)


def _phase_apps(ctx: RunContext) -> None:
    """Step 5: deploy the bundle's APEX apps."""
    # Step 5: Optional APEX app deploy
    if ctx.pre.apps:
        _say(f"[Step 5/6] APEX apps: {len(ctx.pre.apps_to_deploy)} to deploy, {len(ctx.pre.apps) - len(ctx.pre.apps_to_deploy)} skipped")
    else:
        _say("[Step 5/6] APEX apps: none in this bundle")
    t4 = time.monotonic()
    try:
        if ctx.env == "dev":
            for app_id in ctx.pre.apps:
                print(f"APEX app {app_id} skipped on DEV (use 'scripts/team.sh publish {app_id} --env dev')")
        for app_id in ctx.pre.apps_to_deploy:
            _say(f"  start    APEX app {app_id} -> {ctx.env}")
            _call_app_deployer(
                ctx.app_deployer,
                ctx.repo_root,
                app_id,
                ctx.env,
                ctx.confirm_target,
                ctx.values,
                ctx.materialized_app_dirs.get(app_id),
            )
            ctx.deployed_apps.append(app_id)
            _say(f"  done     APEX app {app_id}")
        ctx.completed_phases.append("apps")
    finally:
        ctx.timings["apps"] = round(time.monotonic() - t4, 3)


def _phase_record(ctx: RunContext) -> None:
    """Step 6: live hashes, the production lock and tag, and the state record."""
    # ASHARIF 2026-11-25: read the live source of the applied code objects (read-only) for drift checks.
    live_hashes = _capture_live_hashes(
        ctx.runner, ctx.pre, ctx.targets, tmp_state_dir=ctx.scratch_root, values=ctx.values
    )

    # Step 6: Report & Prod lock
    _say("[Step 6/6] Record: state file, report" + (", production lock and Git tag" if ctx.env == "prod" else ""))
    if ctx.env == "prod":
        bundle_dir = _safe_bundle_dir(ctx.repo_root, ctx.slug)
        current_disk_manifest = _read_json_object(bundle_dir / "release.json", f"releases/{ctx.slug}/release.json")
        if current_disk_manifest != ctx.manifest_baseline:
            raise ReleaseError(
                f"releases/{ctx.slug}/release.json changed on disk during release run; refusing to lock mismatched manifest"
            )
        ctx.tag_status = _git_create_release_tag(ctx.repo_root, ctx.slug, ctx.release_commit)
        observed_db = next(iter(ctx.identities.values()))["db_unique_name"] if ctx.identities else ctx.confirm_target
        ctx.manifest["status"] = "deployed"
        ctx.manifest["deployedAt"] = _utc_now()
        ctx.manifest["deployedTarget"] = observed_db
        ctx.manifest["deployedCommit"] = ctx.release_commit
        if ctx.no_staging_proof and ctx.pre.staging_proof != "matched staging":
            ctx.manifest["deployedWithoutStagingProof"] = True
        _write_json_lf(bundle_dir / "release.json", ctx.manifest)
        ctx.completed_phases.append("prod-lock")

    # ASHARIF 2026-11-25: record what this environment now holds; staging marks the bundle staged.
    _record_run_state(
        ctx.repo_root,
        ctx.slug,
        ctx.env,
        ctx.pre,
        live_hashes=live_hashes,
        deployed_apps=ctx.deployed_apps,
        identities=ctx.identities,
        before_invalids=ctx.before_invalids,
        after_invalids=ctx.after_invalids,
        new_invalids=ctx.new_invalids,
        timings=ctx.timings,
        mode=ctx.run_mode,
        report_path=ctx.report_path,
        release_commit=ctx.release_commit,
        confirm_target=ctx.confirm_target,
    )
    ctx.state_written = True
    if ctx.env == "staging":
        ctx.manifest["status"] = "staged"
    if clear_partial(_safe_bundle_dir(ctx.repo_root, ctx.slug), ctx.env) if ctx.env != "prod" else False:
        ctx.partial_status = "cleared"
        _say(f"  Removed {ctx.partial_rel}: the release is now fully applied on {ctx.env}")


def _write_partial_record(ctx: RunContext, error: str) -> None:
    """Keep the 01-ddl steps that finished, so `--resume` can skip them next time (DEV and staging only)."""
    # ASHARIF 2026-11-25: keep the 01-ddl steps that finished, so `--resume` can skip them next time.
    if ctx.apply_started and ctx.pre is not None and ctx.env in ("dev", "staging"):
        ddl_files = {s.rel_file for s in ctx.pre.steps if s.section == "ddl"}
        finished_ddl = [rel for rel in ctx.pre.current_shas if rel in ctx.finished_steps and rel in ddl_files]
        plan = ctx.pre.execution_plan
        if ctx.resumed_files and (
            recorded_execution_plan(ctx.pre.partial) != plan
            or ctx.resumed_files != ctx.pre.ddl_files[:len(ctx.resumed_files)]
        ):
            plan = None
        partial = build_partial(
            slug=ctx.slug,
            env=ctx.env,
            current=ctx.pre.current_shas,
            finished=[*ctx.resumed_files, *finished_ddl],
            previous=None,  # Only steps selected by this run's validated resume can carry forward.
            at=_utc_now(),
            commit=ctx.release_commit,
            error=_short_error(error),
            identities=ctx.identities,
            before_invalids=ctx.before_invalids,
            execution_plan=plan,
            exact_invalid_names=_baseline_names_are_exact(ctx),
        )
        if partial["steps"]:
            try:
                write_partial(_safe_bundle_dir(ctx.repo_root, ctx.slug), ctx.env, partial)
                ctx.partial_status = f"written ({len(partial['steps'])} finished 01-ddl step(s))"
            except OSError as write_exc:
                ctx.partial_status = f"not written ({write_exc})"


def _write_run_report(ctx: RunContext) -> None:
    """The markdown report of this run, successful or not."""
    ctx.report_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    report_lines = [
        f"# Release Report: {ctx.slug} ({ctx.env})",
        "",
        f"- **Outcome:** {ctx.outcome}",
        f"- **Status:** {ctx.manifest.get('status')}",
        # ASHARIF 2026-11-25: per-environment state summary
        f"- **Mode:** {ctx.run_mode} (applied {ctx.applied_count}, skipped {ctx.skipped_count})",
        f"- **State file:** `{ctx.state_rel}` ({'written' if ctx.state_written else 'not written'})",
        f"- **Failed-run record:** `{ctx.partial_rel}` ({ctx.partial_status})",
        *([f"- **Skipped by --resume:** {', '.join(f'`{r}`' for r in ctx.resumed_files)}"] if ctx.resumed_files else []),
    ]
    if ctx.env == "prod":
        report_lines.append(f"- **Staging proof:** {ctx.staging_proof}")
    if ctx.error_message:
        report_lines.append(f"- **Error:** {ctx.error_message}")
    report_lines.extend([
        f"- **Commit:** `{ctx.release_commit}`",
        f"- **Backup:** `{ctx.backup_label}`",
        f"- **ORDS backup coverage:** `{ctx.ords_backup_coverage}`",
        f"- **ORDS backing objects:** `{ctx.ords_backing_objects}`",
        f"- **ORDS metadata coverage:** `{ctx.ords_metadata_coverage}`",
    ])
    if ctx.unbacked_ords_steps:
        report_lines.append(
            "- **Unbacked ORDS steps:** " + ", ".join(f"`{s}`" for s in ctx.unbacked_ords_steps)
        )
    report_lines.extend([
        f"- **Git tag:** `{ctx.tag_status}`",
        f"- **Completed phases:** {', '.join(ctx.completed_phases) if ctx.completed_phases else 'none'}",
        f"- **Apps deployed:** {', '.join(str(a) for a in ctx.deployed_apps) if ctx.deployed_apps else 'none'}",
        *([f"- **Apps skipped on DEV:** {', '.join(str(a) for a in ctx.dev_skipped_apps)}"] if ctx.dev_skipped_apps else []),
        "",
        "## Target Identities",
        "",
    ])
    for schema in ctx.schemas:
        ident = ctx.identities.get(schema)
        if ident is None:
            report_lines.append(f"- `{schema}`: (preflight identity not captured)")
            continue
        report_lines.append(
            f"- `{schema}`: `DB_UNIQUE_NAME={ident['db_unique_name']}`, `CON_NAME={ident['con_name']}`, "
            f"`USER={ident['session_user']}`, before_invalid={len(ctx.before_invalids.get(schema, ()))}, "
            f"after_invalid={len(ctx.after_invalids.get(schema, ()))}, new_invalid={len(ctx.new_invalids.get(schema, ()))}"
        )
    for schema, items in ctx.recompiled.items():
        if items:
            report_lines.append(f"- `{schema}` recompiled after apply: " + ", ".join(f"`{t} {n}`" for t, n in items))
    if ctx.warnings_by_schema:
        report_lines.extend([
            "",
            "## Compilation Warnings",
            "",
        ])
        for schema, warns in ctx.warnings_by_schema.items():
            for w in warns:
                report_lines.append(
                    f"- `{schema}` `{w.get('objectType')} {w.get('objectName')}` L{w.get('line')}:{w.get('position')}: {w.get('text')}"
                )
    report_lines.extend([
        "",
        "## Phase Timings (seconds)",
        "",
        *(f"- `{phase}`: {secs:.3f}s" for phase, secs in ctx.timings.items()),
        "",
    ])
    ctx.report_path.write_text("\n".join(report_lines), encoding="utf-8", newline="\n")
    if ctx.outcome == "SUCCEEDED":
        print(f"Release {ctx.slug} -> {ctx.env} succeeded. Report: {ctx.report_path}")
        if "prod-lock" in ctx.completed_phases:
            print(
                f"Next: commit releases/{ctx.slug}/release.json and releases/{ctx.slug}/state/prod.json "
                f"(now status 'deployed'); tag release/{ctx.slug} points at the release commit "
                f"{ctx.release_commit[:12]}, so push the tag along with that commit."
            )
        elif ctx.env == "staging":
            print(
                f"Next: commit releases/{ctx.slug}/release.json and releases/{ctx.slug}/state/staging.json "
                "(status 'staged'); production requires them committed."
            )
        else:
            print(f"Next: commit releases/{ctx.slug}/state/{ctx.env}.json")
        if ctx.partial_status == "cleared":
            print(f"Also commit the removal of {ctx.partial_rel} (if it was committed).")
    else:
        print(f"Release {ctx.slug} -> {ctx.env} failed. Report: {ctx.report_path}", file=sys.stderr)
        if ctx.partial_status.startswith("written"):
            print(
                f"Finished 01-ddl steps are recorded in {ctx.partial_rel}. Fix the failing file, then rerun "
                f"with --resume to skip them (without --resume every step runs again).",
                file=sys.stderr,
            )


def cmd_run(
    repo_root: Path,
    bundle_arg: str,
    *,
    env: str,
    confirm_target: str,
    allow_existing: bool,
    skip_backup: bool,
    allow_unbacked_ords: bool = False,
    report_arg: str | None,
    environ: Mapping[str, str] | None,
    runner: Callable,
    app_deployer: Callable[..., None] = _invoke_app_deploy,
    full: bool = False,
    no_staging_proof: bool = False,
    resume: bool = False,
) -> int:
    if not isinstance(confirm_target, str) or not confirm_target.strip():
        raise ReleaseUsageError("--confirm-target <db_unique_name> is required and must be non-empty")
    slug = _parse_bundle_slug(bundle_arg)
    values = _load_env(repo_root, environ)
    env_file_path = _resolve_env_file(repo_root, environ)
    scratch_root = repo_root / "scratch"
    scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    run_id = _unique_run_id()
    if report_arg:
        report_path = Path(report_arg)
        if not report_path.is_absolute():
            report_path = repo_root / report_path
    else:
        report_path = scratch_root / "release-reports" / f"{slug}-{env}-{run_id}.md"

    ctx = RunContext(
        repo_root=repo_root, slug=slug, env=env, confirm_target=confirm_target, allow_existing=allow_existing,
        skip_backup=skip_backup, allow_unbacked_ords=allow_unbacked_ords, values=values, env_file_path=env_file_path,
        runner=runner, app_deployer=app_deployer, full=full, no_staging_proof=no_staging_proof, resume=resume,
        scratch_root=scratch_root, run_id=run_id, report_path=report_path,
        run_mode="full" if (full or env == "prod") else "delta",
        state_rel=f"releases/{slug}/state/{env}.json",
        partial_rel=f"releases/{slug}/state/{env}.partial.json",
        partial_status="not-applicable" if env == "prod" else "none",
    )

    try:
        with _acquire_release_lock(scratch_root / f".release-{slug}.lock", slug):
            ctx.pinned_commit = _verify_prod_git_clean(repo_root, slug) if env == "prod" else None
            ctx.release_commit = ctx.pinned_commit if ctx.pinned_commit is not None else _git_head_sha(repo_root)

            with tempfile.TemporaryDirectory(prefix="release-run-", dir=scratch_root) as tmp_dir:
                ctx.tmp_path = Path(tmp_dir)
                _phase_preflight(ctx)
                _phase_backup(ctx)
                _phase_apply(ctx)
                _phase_verify(ctx)
                _phase_apps(ctx)

            _phase_record(ctx)
            ctx.outcome = "SUCCEEDED"
    except BaseException as exc:
        ctx.error_message = INTERRUPTED_MESSAGE if isinstance(exc, KeyboardInterrupt) else str(exc)
        _write_partial_record(ctx, ctx.error_message)
        raise
    finally:
        if ctx.preflight_started:
            _write_run_report(ctx)

    return 0
