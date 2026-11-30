"""`release run`.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from itertools import groupby
from pathlib import Path
from typing import Any

from .release_state import build_partial, clear_partial, write_partial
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
    _invalid_set, _render_apply_driver, _render_batch_apply_driver, _render_before_invalids_driver,
    _render_post_apply_driver, _render_verify_driver,
)
from .release_record import _call_app_deployer, _capture_live_hashes, _invoke_app_deploy, _record_run_state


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

    manifest: dict[str, Any] = {"status": "draft"}
    schemas: list[str] = []
    identities: dict[str, dict[str, str]] = {}
    before_invalids: dict[str, set[tuple[str, str]]] = {}
    after_invalids: dict[str, set[tuple[str, str]]] = {}
    new_invalids: dict[str, list[tuple[str, str]]] = {}
    warnings_by_schema: dict[str, list[Mapping[str, Any]]] = {}
    timings: dict[str, float] = {}
    completed_phases: list[str] = []
    backup_label = "not-started"
    ords_backup_coverage = "unknown"
    ords_backing_objects = "unknown"
    ords_metadata_coverage = "unknown"
    unbacked_ords_steps: list[str] = []
    tag_status = "not-applicable"
    deployed_apps: list[int] = []
    outcome = "FAILED"
    error_message: str | None = None
    preflight_started = False
    release_commit = "unknown"
    # ASHARIF 2026-11-25: per-environment state summary for the report
    run_mode = "full" if (full or env == "prod") else "delta"
    applied_count = 0
    skipped_count = 0
    staging_proof = "not-applicable"
    state_rel = f"releases/{slug}/state/{env}.json"
    state_written = False
    dev_skipped_apps: list[int] = []
    # ASHARIF 2026-11-25: failed-run record (state/<env>.partial.json) for --resume
    pre_ref: PreflightResult | None = None
    apply_started = False
    finished_steps: set[str] = set()
    partial_rel = f"releases/{slug}/state/{env}.partial.json"
    partial_status = "not-applicable" if env == "prod" else "none"
    resumed_files: list[str] = []

    try:
        with _acquire_release_lock(scratch_root / f".release-{slug}.lock", slug):
            pinned_commit = _verify_prod_git_clean(repo_root, slug) if env == "prod" else None
            release_commit = pinned_commit if pinned_commit is not None else _git_head_sha(repo_root)

            with tempfile.TemporaryDirectory(prefix="release-run-", dir=scratch_root) as tmp_dir:
                tmp_path = Path(tmp_dir)

                # Step 1-2: Preflight + target confirmation
                preflight_started = True
                _say(f"Release {slug} -> {env} (confirm target {confirm_target.strip()}, commit {release_commit[:12]})")
                _say("[Step 1-2/6] Preflight: read bundle files, check target identity and object state (read-only)")
                t0 = time.monotonic()
                try:
                    pre = _preflight_bundle(
                        repo_root,
                        slug,
                        env,
                        allow_existing=allow_existing,
                        confirm_target=confirm_target,
                        values=values,
                        runner=runner,
                        work_dir=tmp_path / "preflight",
                        require_deployer=(app_deployer is _invoke_app_deploy),
                        pinned_commit=pinned_commit,
                        env_file_path=env_file_path,
                        full=full,
                        enforce_staging_proof=not no_staging_proof,
                        resume=resume,
                    )
                finally:
                    timings["preflight"] = round(time.monotonic() - t0, 3)
                pre_ref = pre
                resumed_files = list(pre.resumed)
                for schema_name, ident in pre.identities.items():
                    _say(
                        f"  Target {schema_name}: DB_UNIQUE_NAME={ident.get('db_unique_name')} "
                        f"CON_NAME={ident.get('con_name')} USER={ident.get('session_user')}"
                    )
                for line in _plan_lines(pre, slug, env, resume=resume):
                    _say(line)
                for note in pre.gate_notes:
                    _say(f"  NOTE: {note}")
                manifest = pre.manifest
                manifest_baseline = json.loads(json.dumps(manifest))
                steps = pre.steps
                schemas = pre.schemas
                targets = pre.targets
                identities = pre.identities
                fetched_by_schema = pre.fetched_by_schema
                failures = pre.failures
                pinned_step_texts = pre.pinned_step_texts
                ords_backup_coverage = pre.ords_backup_coverage
                ords_backing_objects = pre.ords_backing_objects
                ords_metadata_coverage = pre.ords_metadata_coverage
                unbacked_ords_steps = list(pre.unbacked_ords_steps)
                materialized_app_dirs = pre.materialized_app_dirs
                applied_count = len(pre.to_apply)
                skipped_count = len(pre.skipped)
                staging_proof = pre.staging_proof
                if env == "dev":
                    dev_skipped_apps = list(pre.apps)
                if env == "prod" and no_staging_proof and staging_proof != "matched staging":
                    staging_proof = "skipped (--no-staging-proof)"
                before_invalids = {schema: set() for schema in schemas}
                after_invalids = {schema: set() for schema in schemas}
                new_invalids = {schema: [] for schema in schemas}
                if failures:
                    raise ReleaseError("Preflight refused:\n  - " + "\n  - ".join(failures))
                completed_phases.append("preflight")
                _say(f"  Preflight passed in {timings['preflight']:.1f}s")

                patch_sources_by_schema: dict[str, dict[tuple[str, str], str]] = {schema: {} for schema in schemas}
                for step in steps:
                    if step.section == "code" and step.mode == "patch" and step.object_type and step.object_name:
                        obj = fetched_by_schema[step.schema].get((step.object_type, step.object_name), {})
                        patch_sources_by_schema[step.schema][(step.object_type, step.object_name)] = _source_text_for_hash(
                            step.object_type, obj
                        )

                # Step 3: Backup existing target objects
                _say("[Step 3/6] Backup: save the current definition of every object this run touches")
                t1 = time.monotonic()
                try:
                    if unbacked_ords_steps and not allow_unbacked_ords:
                        raise ReleaseError(
                            "03-ords/ step(s) lack ORDS metadata backup coverage: "
                            + ", ".join(unbacked_ords_steps)
                            + ". Step 3 does not export ORDS module/route/handler metadata; "
                            + "pass --allow-unbacked-ords (even with --skip-backup) when proceeding without an ORDS metadata export."
                        )
                    if skip_backup:
                        backup_label = "skipped"
                        if any(s.section == "ords" for s in steps):
                            ords_backing_objects = "skipped"
                    else:
                        backup_dir = scratch_root / "backups" / f"{slug}-{env}-{run_id}"
                        backup_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
                        backup_label = backup_dir.relative_to(repo_root).as_posix()
                        expected_objects: list[dict[str, str]] = []
                        backed_up: list[dict[str, str]] = []
                        try:
                            for schema in schemas:
                                existing_items = [
                                    key
                                    for key, obj in fetched_by_schema[schema].items()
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
                                    runner,
                                    targets[schema],
                                    tmp_path / f"backup-{schema}",
                                    existing_items,
                                    include_ddl=True,
                                    environ=values,
                                )
                                _assert_matching_session_identity(
                                    backup_identity,
                                    identities[schema],
                                    schema=schema,
                                    phase="backup",
                                    confirm_target=confirm_target,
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
                                        content = _format_source_as_ddl(obj_type, obj_name, targets[schema].schema, raw_source)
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
                                    "slug": slug,
                                    "environment": env,
                                    "expectedObjects": expected_objects,
                                    "objects": backed_up,
                                    "ordsBackupCoverage": ords_backup_coverage,
                                    "ordsBackingObjects": ords_backing_objects,
                                    "ordsMetadataCoverage": ords_metadata_coverage,
                                    "unbackedOrdsSteps": unbacked_ords_steps,
                                },
                            )
                    completed_phases.append("backup")
                    _say(f"  Backup: {backup_label}")
                finally:
                    timings["backup"] = round(time.monotonic() - t1, 3)

                # Step 4: Execute all 01-ddl -> all 02-code -> all 03-ords (consecutive schema batches) + invalid delta
                _say("[Step 4/6] Apply: 01-ddl, then 02-code, then 03-ords (each 01-ddl file is committed when it finishes)")
                apply_started = True
                t2 = time.monotonic()
                try:
                    apply_schemas = [
                        schema for schema in schemas
                        if any(s.schema == schema and s.section in {"ddl", "code", "ords"} for s in steps)
                    ]

                    def _check_post_apply(
                        schema: str,
                        post_payload: Mapping[str, Any],
                        schema_code_steps: Sequence[BundleStep],
                    ) -> None:
                        code_errors = post_payload.get("errors") or []
                        if code_errors:
                            formatted_errs = [
                                f"{e.get('objectType')} {e.get('objectName')} L{e.get('line')}:{e.get('position')}: {e.get('text')}"
                                for e in code_errors
                            ]
                            raise ReleaseError(f"Compilation errors in {schema}:\n  - " + "\n  - ".join(formatted_errs))

                        code_warnings = post_payload.get("warnings") or []
                        if code_warnings:
                            warnings_by_schema[schema] = list(code_warnings)

                        before_set = before_invalids[schema]
                        after_set = _invalid_set(post_payload.get("invalids") or [])
                        delta = sorted(after_set - before_set)
                        after_invalids[schema] = after_set
                        new_invalids[schema] = delta
                        if delta:
                            names = ", ".join(f"{t} {n}" for t, n in delta)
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
                                f"Expected code object(s) missing in {targets[schema].schema} after apply: "
                                + ", ".join(missing_expected)
                            )
                        non_valid_expected = [
                            f"{obj_type} {obj_name} ({expected_map[(obj_type, obj_name)]})"
                            for obj_type, obj_name in unique_expected
                            if expected_map[(obj_type, obj_name)] != "VALID"
                        ]
                        if non_valid_expected:
                            raise ReleaseError(
                                f"Expected code object(s) not VALID in {targets[schema].schema} after apply: "
                                + ", ".join(non_valid_expected)
                            )

                    if len(apply_schemas) == 1:
                        schema = apply_schemas[0]
                        schema_apply_steps = [s for s in steps if s.schema == schema and s.section in {"ddl", "code", "ords"}]
                        schema_code_steps = [s for s in schema_apply_steps if s.section == "code"]
                        # Read the invalid-object baseline in its own read-only session before any DDL runs (see _render_apply_driver).
                        before_sql = _render_before_invalids_driver(
                            targets[schema],
                            confirm_target=confirm_target,
                            preflight_con_name=identities[schema].get("con_name"),
                        )
                        before_output = _run_driver(
                            runner,
                            targets[schema],
                            tmp_path / f"before-invalids-{schema}",
                            "release-before-invalids.sql",
                            before_sql,
                            phase="preconditions",
                            environ=values,
                        )
                        before_payload = _extract_framed_json(before_output, "BEFORE_INVALID")
                        before_identity = _verify_live_identity(before_payload.get("identity") or {}, targets[schema])
                        _assert_matching_session_identity(
                            before_identity,
                            identities[schema],
                            schema=schema,
                            phase="preconditions",
                            confirm_target=confirm_target,
                        )
                        before_invalids[schema] = _invalid_set(before_payload.get("invalids") or [])
                        driver_sql = _render_apply_driver(
                            targets[schema],
                            schema_apply_steps,
                            allow_existing=allow_existing,
                            confirm_target=confirm_target,
                            preflight_con_name=identities[schema].get("con_name"),
                            patch_sources=patch_sources_by_schema[schema],
                            step_texts=pinned_step_texts,
                        )
                        positions = {s.rel_file: i for i, s in enumerate(schema_apply_steps, 1)}
                        output = _run_marked_session(
                            runner,
                            targets[schema],
                            tmp_path / f"apply-{schema}",
                            "release-apply.sql",
                            driver_sql,
                            phase="apply",
                            environ=values,
                            session_steps=schema_apply_steps,
                            positions=positions,
                            total=len(schema_apply_steps),
                            finished=finished_steps,
                        )
                        output_lines = set(output.splitlines())
                        for sstep in schema_apply_steps:
                            marker = f"RELEASE_STEP_END:{sstep.rel_file}"
                            if marker not in output_lines:
                                raise ReleaseError(f"Apply missing step completion marker {marker} for {schema}")
                        post_payload = _extract_framed_json(output, "POST_APPLY")
                        _say(f"  Checking {schema}: compile errors and new invalid objects")
                        _check_post_apply(schema, post_payload, schema_code_steps)
                        _say(f"  {schema}: no compile errors, no new invalid objects")
                    elif len(apply_schemas) > 1:
                        # 4a. Capture before invalid-object baselines for all touched schemas before any DDL runs.
                        for schema in apply_schemas:
                            driver_sql = _render_before_invalids_driver(
                                targets[schema],
                                confirm_target=confirm_target,
                                preflight_con_name=identities[schema].get("con_name"),
                            )
                            output = _run_driver(
                                runner,
                                targets[schema],
                                tmp_path / f"before-invalids-{schema}",
                                "release-before-invalids.sql",
                                driver_sql,
                                phase="preconditions",
                                environ=values,
                            )
                            before_payload = _extract_framed_json(output, "BEFORE_INVALID")
                            before_identity = _verify_live_identity(before_payload.get("identity") or {}, targets[schema])
                            _assert_matching_session_identity(
                                before_identity,
                                identities[schema],
                                schema=schema,
                                phase="preconditions",
                                confirm_target=confirm_target,
                            )
                            before_invalids[schema] = _invalid_set(before_payload.get("invalids") or [])

                        # 4b. Execute strictly by phase (ddl -> code -> ords), grouping consecutive same-schema steps.
                        batch_num = 0
                        run_order = [s for sec in ("ddl", "code", "ords") for s in steps if s.section == sec]
                        positions = {s.rel_file: i for i, s in enumerate(run_order, 1)}
                        for section in ("ddl", "code", "ords"):
                            phase_steps = [s for s in steps if s.section == section]
                            for batch_schema, batch_iter in groupby(phase_steps, key=lambda s: s.schema):
                                batch_num += 1
                                batch_steps = list(batch_iter)
                                driver_sql = _render_batch_apply_driver(
                                    targets[batch_schema],
                                    batch_steps,
                                    allow_existing=allow_existing,
                                    confirm_target=confirm_target,
                                    preflight_con_name=identities[batch_schema].get("con_name"),
                                    patch_sources=patch_sources_by_schema[batch_schema],
                                    step_texts=pinned_step_texts,
                                )
                                batch_output = _run_marked_session(
                                    runner,
                                    targets[batch_schema],
                                    tmp_path / f"apply-{batch_num:02d}-{section}-{batch_schema}",
                                    f"release-apply-{section}-{batch_schema}.sql",
                                    driver_sql,
                                    phase="apply",
                                    environ=values,
                                    session_steps=batch_steps,
                                    positions=positions,
                                    total=len(run_order),
                                    finished=finished_steps,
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
                        for schema in apply_schemas:
                            schema_code_steps = [s for s in steps if s.schema == schema and s.section == "code"]
                            driver_sql = _render_post_apply_driver(
                                targets[schema],
                                schema_code_steps,
                                confirm_target=confirm_target,
                                preflight_con_name=identities[schema].get("con_name"),
                            )
                            output = _run_driver(
                                runner,
                                targets[schema],
                                tmp_path / f"post-apply-{schema}",
                                "release-post-apply.sql",
                                driver_sql,
                                phase="postconditions",
                                environ=values,
                            )
                            post_payload = _extract_framed_json(output, "POST_APPLY")
                            _say(f"  Checking {schema}: compile errors and new invalid objects")
                            _check_post_apply(schema, post_payload, schema_code_steps)
                            _say(f"  {schema}: no compile errors, no new invalid objects")
                    completed_phases.append("apply")
                finally:
                    timings["apply"] = round(time.monotonic() - t2, 3)

                # Step 4b: 04-verify smoke scripts (read-only)
                verify_all = [s for s in steps if s.section == "verify"]
                if verify_all:
                    _say(f"[Step 4b/6] Verify: {len(verify_all)} 04-verify script(s) (read-only)")
                else:
                    _say("[Step 4b/6] Verify: no 04-verify scripts in this bundle")
                verify_positions = {s.rel_file: i for i, s in enumerate(verify_all, 1)}
                verify_done: set[str] = set()
                t3 = time.monotonic()
                try:
                    for schema in schemas:
                        verify_steps = [s for s in steps if s.schema == schema and s.section == "verify"]
                        if not verify_steps:
                            continue
                        driver_sql = _render_verify_driver(
                            targets[schema],
                            verify_steps,
                            confirm_target=confirm_target,
                            preflight_con_name=identities[schema].get("con_name"),
                            step_texts=pinned_step_texts,
                        )
                        output = _run_marked_session(
                            runner,
                            targets[schema],
                            tmp_path / f"verify-{schema}",
                            "release-verify.sql",
                            driver_sql,
                            phase="postconditions",
                            environ=values,
                            session_steps=verify_steps,
                            positions=verify_positions,
                            total=len(verify_all),
                            finished=verify_done,
                            start_prefix="RELEASE_VERIFY_START:",
                            end_prefix="RELEASE_VERIFY_END:",
                        )
                        if "RELEASE_VERIFY_OK" not in output.splitlines():
                            raise ReleaseError(f"04-verify smoke scripts did not complete cleanly for {schema}")
                    completed_phases.append("verify")
                finally:
                    timings["verify"] = round(time.monotonic() - t3, 3)

                # Step 5: Optional APEX app deploy
                if pre.apps:
                    _say(f"[Step 5/6] APEX apps: {len(pre.apps_to_deploy)} to deploy, {len(pre.apps) - len(pre.apps_to_deploy)} skipped")
                else:
                    _say("[Step 5/6] APEX apps: none in this bundle")
                t4 = time.monotonic()
                try:
                    if env == "dev":
                        for app_id in pre.apps:
                            print(f"APEX app {app_id} skipped on DEV (use 'scripts/team.sh publish {app_id} --env dev')")
                    for app_id in pre.apps_to_deploy:
                        _say(f"  start    APEX app {app_id} -> {env}")
                        _call_app_deployer(
                            app_deployer,
                            repo_root,
                            app_id,
                            env,
                            confirm_target,
                            values,
                            materialized_app_dirs.get(app_id),
                        )
                        deployed_apps.append(app_id)
                        _say(f"  done     APEX app {app_id}")
                    completed_phases.append("apps")
                finally:
                    timings["apps"] = round(time.monotonic() - t4, 3)

            # ASHARIF 2026-11-25: read the live source of the applied code objects (read-only) for drift checks.
            live_hashes = _capture_live_hashes(
                runner, pre, targets, tmp_state_dir=scratch_root, values=values
            )

            # Step 6: Report & Prod lock
            _say("[Step 6/6] Record: state file, report" + (", production lock and Git tag" if env == "prod" else ""))
            if env == "prod":
                bundle_dir = _safe_bundle_dir(repo_root, slug)
                current_disk_manifest = _read_json_object(bundle_dir / "release.json", f"releases/{slug}/release.json")
                if current_disk_manifest != manifest_baseline:
                    raise ReleaseError(
                        f"releases/{slug}/release.json changed on disk during release run; refusing to lock mismatched manifest"
                    )
                tag_status = _git_create_release_tag(repo_root, slug, release_commit)
                observed_db = next(iter(identities.values()))["db_unique_name"] if identities else confirm_target
                manifest["status"] = "deployed"
                manifest["deployedAt"] = _utc_now()
                manifest["deployedTarget"] = observed_db
                manifest["deployedCommit"] = release_commit
                if no_staging_proof and pre.staging_proof != "matched staging":
                    manifest["deployedWithoutStagingProof"] = True
                _write_json_lf(bundle_dir / "release.json", manifest)
                completed_phases.append("prod-lock")

            # ASHARIF 2026-11-25: record what this environment now holds; staging marks the bundle staged.
            _record_run_state(
                repo_root,
                slug,
                env,
                pre,
                live_hashes=live_hashes,
                deployed_apps=deployed_apps,
                identities=identities,
                before_invalids=before_invalids,
                after_invalids=after_invalids,
                new_invalids=new_invalids,
                timings=timings,
                mode=run_mode,
                report_path=report_path,
                release_commit=release_commit,
                confirm_target=confirm_target,
            )
            state_written = True
            if env == "staging":
                manifest["status"] = "staged"
            if clear_partial(_safe_bundle_dir(repo_root, slug), env) if env != "prod" else False:
                partial_status = "cleared"
                _say(f"  Removed {partial_rel}: the release is now fully applied on {env}")

            outcome = "SUCCEEDED"
    except BaseException as exc:
        error_message = INTERRUPTED_MESSAGE if isinstance(exc, KeyboardInterrupt) else str(exc)
        # ASHARIF 2026-11-25: keep the 01-ddl steps that finished, so `--resume` can skip them next time.
        if apply_started and pre_ref is not None and env in ("dev", "staging"):
            ddl_files = {s.rel_file for s in pre_ref.steps if s.section == "ddl"}
            finished_ddl = [rel for rel in pre_ref.current_shas if rel in finished_steps and rel in ddl_files]
            partial = build_partial(
                slug=slug,
                env=env,
                current=pre_ref.current_shas,
                finished=[*resumed_files, *finished_ddl],
                previous=pre_ref.partial,
                at=_utc_now(),
                commit=release_commit,
                error=_short_error(error_message),
                identities=identities,
            )
            if partial["steps"]:
                try:
                    write_partial(_safe_bundle_dir(repo_root, slug), env, partial)
                    partial_status = f"written ({len(partial['steps'])} finished 01-ddl step(s))"
                except OSError as write_exc:
                    partial_status = f"not written ({write_exc})"
        raise
    finally:
        if preflight_started:
            report_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            report_lines = [
                f"# Release Report: {slug} ({env})",
                "",
                f"- **Outcome:** {outcome}",
                f"- **Status:** {manifest.get('status')}",
                # ASHARIF 2026-11-25: per-environment state summary
                f"- **Mode:** {run_mode} (applied {applied_count}, skipped {skipped_count})",
                f"- **State file:** `{state_rel}` ({'written' if state_written else 'not written'})",
                f"- **Failed-run record:** `{partial_rel}` ({partial_status})",
                *([f"- **Skipped by --resume:** {', '.join(f'`{r}`' for r in resumed_files)}"] if resumed_files else []),
            ]
            if env == "prod":
                report_lines.append(f"- **Staging proof:** {staging_proof}")
            if error_message:
                report_lines.append(f"- **Error:** {error_message}")
            report_lines.extend([
                f"- **Commit:** `{release_commit}`",
                f"- **Backup:** `{backup_label}`",
                f"- **ORDS backup coverage:** `{ords_backup_coverage}`",
                f"- **ORDS backing objects:** `{ords_backing_objects}`",
                f"- **ORDS metadata coverage:** `{ords_metadata_coverage}`",
            ])
            if unbacked_ords_steps:
                report_lines.append(
                    "- **Unbacked ORDS steps:** " + ", ".join(f"`{s}`" for s in unbacked_ords_steps)
                )
            report_lines.extend([
                f"- **Git tag:** `{tag_status}`",
                f"- **Completed phases:** {', '.join(completed_phases) if completed_phases else 'none'}",
                f"- **Apps deployed:** {', '.join(str(a) for a in deployed_apps) if deployed_apps else 'none'}",
                *([f"- **Apps skipped on DEV:** {', '.join(str(a) for a in dev_skipped_apps)}"] if dev_skipped_apps else []),
                "",
                "## Target Identities",
                "",
            ])
            for schema in schemas:
                ident = identities.get(schema)
                if ident is None:
                    report_lines.append(f"- `{schema}`: (preflight identity not captured)")
                    continue
                report_lines.append(
                    f"- `{schema}`: `DB_UNIQUE_NAME={ident['db_unique_name']}`, `CON_NAME={ident['con_name']}`, "
                    f"`USER={ident['session_user']}`, before_invalid={len(before_invalids.get(schema, ()))}, "
                    f"after_invalid={len(after_invalids.get(schema, ()))}, new_invalid={len(new_invalids.get(schema, ()))}"
                )
            if warnings_by_schema:
                report_lines.extend([
                    "",
                    "## Compilation Warnings",
                    "",
                ])
                for schema, warns in warnings_by_schema.items():
                    for w in warns:
                        report_lines.append(
                            f"- `{schema}` `{w.get('objectType')} {w.get('objectName')}` L{w.get('line')}:{w.get('position')}: {w.get('text')}"
                        )
            report_lines.extend([
                "",
                "## Phase Timings (seconds)",
                "",
                *(f"- `{phase}`: {secs:.3f}s" for phase, secs in timings.items()),
                "",
            ])
            report_path.write_text("\n".join(report_lines), encoding="utf-8", newline="\n")
            if outcome == "SUCCEEDED":
                print(f"Release {slug} -> {env} succeeded. Report: {report_path}")
                if "prod-lock" in completed_phases:
                    print(
                        f"Next: commit releases/{slug}/release.json and releases/{slug}/state/prod.json "
                        f"(now status 'deployed'); tag release/{slug} points at the release commit "
                        f"{release_commit[:12]}, so push the tag along with that commit."
                    )
                elif env == "staging":
                    print(
                        f"Next: commit releases/{slug}/release.json and releases/{slug}/state/staging.json "
                        "(status 'staged'); production requires them committed."
                    )
                else:
                    print(f"Next: commit releases/{slug}/state/{env}.json")
                if partial_status == "cleared":
                    print(f"Also commit the removal of {partial_rel} (if it was committed).")
            else:
                print(f"Release {slug} -> {env} failed. Report: {report_path}", file=sys.stderr)
                if partial_status.startswith("written"):
                    print(
                        f"Finished 01-ddl steps are recorded in {partial_rel}. Fix the failing file, then rerun "
                        f"with --resume to skip them (without --resume every step runs again).",
                        file=sys.stderr,
                    )

    return 0
