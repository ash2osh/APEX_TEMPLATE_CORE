"""The objects a `release run` leaves invalid: the baseline from before the run, the recompile and the check after it.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from .db_targets import TargetResolutionError, configured_migration_schemas
from .release_state import failed_prod_path, failed_run_baseline, partial_has_exact_invalid_names, state_identities
from .release_base import BundleStep, ReleaseError, ReleaseUsageError
from .release_manifest import _resolve_schema_target
from .release_session import (
    _assert_matching_session_identity, _extract_framed_json, _run_driver, _say, _short_error, _verify_live_identity,
)
from .release_drivers import (
    _invalid_set, _recompile_errors, _recompile_targets, _render_before_invalids_driver, _render_post_apply_driver,
    _render_recompile_driver,
)

if TYPE_CHECKING:
    from .release_run import RunContext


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
        hint = ""
        if schema not in {step.schema for step in ctx.pre.bundle_steps}:
            hint = f". This bundle has no step for {schema}, but what it changed broke them: add their corrected code"
        left = [item for item in delta if item in ctx.left_invalid.get(schema, ())]
        if left:
            record = ctx.pre.failed_record or {}
            hint += (
                f". {', '.join(f'{t} {n}' for t, n in left)}: valid before the failed run of {record.get('at')} "
                f"({_failed_record_rel(ctx)}); if this release did not break it, move that file aside and run again"
            )
        raise ReleaseError(f"New invalid objects appeared in {schema}: {names}{hint}")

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
            f"Expected code object(s) missing in {ctx.target_of(schema).schema} after apply: "
            + ", ".join(missing_expected)
        )
    non_valid_expected = [
        f"{obj_type} {obj_name} ({expected_map[(obj_type, obj_name)]})"
        for obj_type, obj_name in unique_expected
        if expected_map[(obj_type, obj_name)] != "VALID"
    ]
    if non_valid_expected:
        raise ReleaseError(
            f"Expected code object(s) not VALID in {ctx.target_of(schema).schema} after apply: "
            + ", ".join(non_valid_expected)
        )


def _read_post_apply(ctx: RunContext, schema: str, code_steps: Sequence[BundleStep], run_name: str) -> Mapping[str, Any]:
    """Read ALL_ERRORS and the invalid objects of one schema in a read-only session."""
    driver_sql = _render_post_apply_driver(
        ctx.target_of(schema),
        code_steps,
        confirm_target=ctx.confirm_target,
        preflight_con_name=ctx.con_name_of(schema),
    )
    output = _run_driver(
        ctx.runner,
        ctx.target_of(schema),
        ctx.tmp_path / f"{run_name}-{schema}",
        "release-post-apply.sql",
        driver_sql,
        phase="postconditions",
        environ=ctx.values,
    )
    return _extract_framed_json(output, "POST_APPLY")


def _has_errors_of_this_run(ctx: RunContext, post_payload: Mapping[str, Any]) -> bool:
    """True when code this run applied has errors, so a recompile cannot help.

    ASHARIF 2026-12-26: a skipped step can still show the errors a failed run gave it; only a recompile clears them.
    """
    applied = {(step.object_type, step.object_name) for step in ctx.steps if step.section == "code"}
    return any(
        (str(error.get("objectType", "")).upper(), str(error.get("objectName", "")).upper()) in applied
        for error in post_payload.get("errors") or []
    )


def _recompile_and_check(
    ctx: RunContext, schema: str, post_payload: Mapping[str, Any], code_steps: Sequence[BundleStep]
) -> None:
    """Check one schema after apply; first recompile, once, the objects this run made invalid.

    ASHARIF 2026-12-22: replacing a package spec leaves its dependents INVALID although they compile. Objects that were
    already invalid before the run are never touched, except the bundle's own (a skipped step must be VALID too), and an
    object that does not compile still refuses the run.
    """
    has_steps = schema in {step.schema for step in ctx.pre.bundle_steps}
    _say(f"  Checking {schema}: " + ("compile errors and new invalid objects" if has_steps
                                     else "new invalid objects (this bundle has no step for it)"))
    after_set = _invalid_set(post_payload.get("invalids") or [])
    stale = _new_invalid_objects(ctx, schema, after_set)
    # ASHARIF 2026-12-23: the figures are set before the recompile session, so a failure in it does not report 0
    ctx.after_invalids[schema] = after_set
    ctx.new_invalids[schema] = stale
    # Only the types the recompile statements cover are tried; the others are never named as recompiled.
    own = {(step.object_type, step.object_name) for step in code_steps}
    tried = _recompile_targets([*stale, *sorted(item for item in after_set & own if item not in stale)])
    if tried and not _has_errors_of_this_run(ctx, post_payload):
        driver_sql = _render_recompile_driver(
            ctx.target_of(schema),
            tried,
            confirm_target=ctx.confirm_target,
            preflight_con_name=ctx.con_name_of(schema),
        )
        _say(f"  {schema}: recompiling {len(tried)} object(s) this run made invalid: "
             + ", ".join(f"{t} {n}" for t, n in tried))
        output = _run_driver(
            ctx.runner,
            ctx.target_of(schema),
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
    _say(f"  {schema}: " + ("no compile errors, no new invalid objects" if has_steps
                            else "no new invalid objects (this bundle has no step for it)"))


def _failed_record_rel(ctx: RunContext) -> str:
    if ctx.env == "prod":
        return failed_prod_path(ctx.repo_root, ctx.slug).relative_to(ctx.repo_root).as_posix()
    return ctx.partial_rel


def _leave_out_what_a_failed_run_broke(ctx: RunContext, schema: str, identity: Mapping[str, Any]) -> None:
    """Count an object that a failed run of this release made invalid as new, not as invalid all along."""
    record = ctx.pre.failed_record
    earlier = failed_run_baseline(record, state_identities({schema: identity})).get(schema)
    if earlier is None:
        return
    if partial_has_exact_invalid_names(record or {}):
        left = ctx.before_invalids[schema] - earlier
    else:
        folded = {(obj_type, name.upper()) for obj_type, name in earlier}
        left = {item for item in ctx.before_invalids[schema] if (item[0], item[1].upper()) not in folded}
    if left:
        ctx.left_invalid[schema] = left
        ctx.before_invalids[schema] -= left
        _say(f"  {schema}: the failed run left {len(left)} object(s) invalid; this run must make them valid: "
             + ", ".join(f"{t} {n}" for t, n in sorted(left)))


def _capture_other_schemas(ctx: RunContext) -> None:
    """Read the invalid objects of the profile's other schemas: DDL in one schema can break code in the next.

    Seen live 2026-12-24: a dropped column in the data schema left the code schema's package INVALID, and the run
    reported success. A schema that cannot be read is named and does not stop the run.
    """
    if not any(step.section != "verify" for step in ctx.pre.bundle_steps):
        return
    try:
        names = configured_migration_schemas(ctx.values, ctx.env)
    except TargetResolutionError:
        return
    known = {target.schema for target in ctx.targets.values()}
    for schema in names:
        try:
            target = _resolve_schema_target(ctx.values, ctx.env, schema, operation="migration")
            if schema in ctx.targets or target.schema in known:
                continue
            ctx.other_targets[schema] = target
            _capture_before_invalids(ctx, schema)
        except (ReleaseError, ReleaseUsageError) as exc:
            ctx.other_targets.pop(schema, None)
            ctx.before_invalids.pop(schema, None)
            ctx.unchecked_schemas[schema] = _short_error(str(exc))
            _say(f"  NOTE: {schema} is not checked for objects this run may break: {ctx.unchecked_schemas[schema]}")


def _check_other_schemas(ctx: RunContext) -> None:
    for schema in ctx.other_targets:
        _recompile_and_check(ctx, schema, _read_post_apply(ctx, schema, [], "post-apply"), [])


def _capture_before_invalids(ctx: RunContext, schema: str) -> None:
    # ASHARIF 2026-12-03: resume compares against the observation made before the first write.
    if schema in ctx.before_invalids:
        return
    # Read the invalid-object baseline in its own read-only session before any DDL runs (see _render_apply_driver).
    before_sql = _render_before_invalids_driver(
        ctx.target_of(schema),
        confirm_target=ctx.confirm_target,
        preflight_con_name=ctx.con_name_of(schema),
    )
    before_output = _run_driver(
        ctx.runner,
        ctx.target_of(schema),
        ctx.tmp_path / f"before-invalids-{schema}",
        "release-before-invalids.sql",
        before_sql,
        phase="preconditions",
        environ=ctx.values,
    )
    before_payload = _extract_framed_json(before_output, "BEFORE_INVALID")
    before_identity = _verify_live_identity(before_payload.get("identity") or {}, ctx.target_of(schema))
    if schema in ctx.other_targets:
        ctx.other_identities[schema] = before_identity
    else:
        _assert_matching_session_identity(
            before_identity,
            ctx.identities[schema],
            schema=schema,
            phase="preconditions",
            confirm_target=ctx.confirm_target,
        )
    ctx.before_invalids[schema] = _invalid_set(before_payload.get("invalids") or [])
    _leave_out_what_a_failed_run_broke(ctx, schema, before_identity)


def _code_steps_to_check(ctx: RunContext, schema: str) -> list[BundleStep]:
    """Every code step of the bundle in this schema, also one a delta run skipped: production will require it VALID."""
    return [s for s in ctx.pre.bundle_steps if s.superseded_by is None and s.schema == schema and s.section == "code"]
