"""The run lock, signal handling, app deploy, live hashes and the state record.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import contextlib
import inspect
import os
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from .db_targets import Target
from .release_state import (
    database_conflicts, merge_state, plan_extends, recorded_execution_plan, resumed_in_plan_order, staging_mismatches,
    state_identities, write_state,
)
from .sqlcl_session import SqlclError, SqlclTimeout, bash_command
from .release_base import (
    BundleStep, PreflightResult, ReleaseError, _read_json_object, _safe_bundle_dir, _utc_now, _write_json_lf,
)
from .release_git import _staged_order_from_git
from .release_source import compute_source_sha256
from .release_session import _fetch_schema_objects, _source_text_for_hash


@contextlib.contextmanager
def _interrupt_on_signals() -> Iterator[None]:
    """ASHARIF 2026-11-30: during a run, SIGTERM and SIGHUP stop like Ctrl-C, so the run writes its record.

    A signal that is ignored (nohup) stays ignored. Only the main thread can set handlers.
    """

    def interrupt(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    previous: dict[int, Any] = {}
    for name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is None or signal.getsignal(signum) == signal.SIG_IGN:
            continue
        try:
            previous[signum] = signal.signal(signum, interrupt)
        except ValueError:
            break
    try:
        yield
    finally:
        for signum, handler in previous.items():
            if handler is not None:
                signal.signal(signum, handler)


def _invoke_app_deploy(
    repo_root: Path,
    app_id: int,
    env: str,
    confirm_target: str,
    values: Mapping[str, str],
    *,
    app_source_dir: Path | None = None,
) -> None:
    deploy_sh = repo_root / "scripts" / "deploy.sh"
    if not deploy_sh.is_file():
        raise ReleaseError(f"scripts/deploy.sh not found; cannot deploy APEX app {app_id}")
    child_env = {**os.environ, **{k: str(v) for k, v in values.items()}}
    cmd = [
        bash_command(),
        deploy_sh.as_posix(),
        str(app_id),
        "--env",
        env,
        "--yes",
        "--confirm-target",
        confirm_target,
    ]
    if app_source_dir is not None:
        cmd.extend(["--app-source-dir", app_source_dir.as_posix()])
    proc = subprocess.run(
        cmd,
        cwd=repo_root,
        env=child_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise ReleaseError(f"APEX app {app_id} deploy failed: {detail}")


def _call_app_deployer(
    app_deployer: Callable,
    repo_root: Path,
    app_id: int,
    env: str,
    confirm_target: str,
    values: Mapping[str, str],
    app_source_dir: Path | None,
) -> None:
    if app_source_dir is not None:
        try:
            sig = inspect.signature(app_deployer)
            if "app_source_dir" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                app_deployer(repo_root, app_id, env, confirm_target, values, app_source_dir=app_source_dir)
                return
        except (TypeError, ValueError):
            pass
    app_deployer(repo_root, app_id, env, confirm_target, values)


def _capture_live_hashes(
    runner: Callable,
    pre: PreflightResult,
    targets: Mapping[str, Target],
    *,
    tmp_state_dir: Path,
    values: Mapping[str, str],
) -> dict[str, str]:
    """ASHARIF 2026-11-25: live source hash after apply for each applied code step (read-only).

    Best effort: a failed read leaves those steps without liveSha256 (drift checks then skip them)
    instead of failing a run whose database work already succeeded.
    """
    applied = set(pre.to_apply)
    hashes: dict[str, str] = {}
    by_schema: dict[str, list[BundleStep]] = {}
    for step in pre.steps:
        if step.section == "code" and step.rel_file in applied and step.object_type and step.object_name:
            by_schema.setdefault(step.schema, []).append(step)
    for schema, schema_steps in by_schema.items():
        items = list(dict.fromkeys((s.object_type, s.object_name) for s in schema_steps))
        try:
            with tempfile.TemporaryDirectory(prefix="release-live-", dir=tmp_state_dir) as tmp_dir:
                _, fetched = _fetch_schema_objects(
                    runner,
                    targets[schema],
                    Path(tmp_dir),
                    items,
                    include_ddl=any(t in {"VIEW", "TRIGGER"} for t, _ in items),
                    environ=values,
                )
        except (ReleaseError, SqlclError, SqlclTimeout) as exc:
            print(f"release warning: live source not recorded for {schema} ({exc}); drift checks skip it", file=sys.stderr)
            continue
        for step in schema_steps:
            obj = fetched.get((step.object_type, step.object_name)) or {}
            text = _source_text_for_hash(step.object_type, obj) if obj.get("exists") is True else ""
            if text.strip():
                hashes[step.rel_file] = compute_source_sha256(text)
    return hashes


def _plan_notes(
    pre: PreflightResult, plan: Sequence[Mapping[str, str]], recorded: Sequence[Mapping[str, str]] | None, *,
    older_record: bool, in_order: bool,
) -> list[str]:
    """What a staging run that skipped steps did not prove about the order production uses."""
    if not in_order:
        return ["the failed run finished its 01-ddl files in another order than release.json has now, so staging did not "
                "prove this order; production will refuse"]
    if older_record and recorded is None:
        return ["the order staging ran these steps in is not known: the older staging record has none, and Git does not "
                "show it (the steps were not committed when they ran, or that commit is gone); production will refuse"]
    if older_record:
        return ["the older staging record has no step order; it was taken from release.json at the commits staging ran"]
    known = {step["file"] for step in recorded or ()}
    skipped = {step["file"] for step in plan if step["section"] == "code"} - set(pre.to_apply)
    added = [step["file"] for step in plan if step["section"] == "ddl" and step["file"] not in known]
    if not (known and skipped and added):
        return []
    return [f"production runs {', '.join(added)} before the 02-code files; staging already had {len(skipped)} of them"]


def _record_run_state(
    repo_root: Path,
    slug: str,
    env: str,
    pre: PreflightResult,
    *,
    live_hashes: Mapping[str, str],
    deployed_apps: Sequence[int],
    identities: Mapping[str, Mapping[str, str]],
    before_invalids: Mapping[str, set[tuple[str, str]]],
    after_invalids: Mapping[str, set[tuple[str, str]]],
    new_invalids: Mapping[str, Sequence[tuple[str, str]]],
    timings: Mapping[str, float],
    mode: str,
    report_path: Path,
    release_commit: str,
    confirm_target: str,
) -> None:
    """ASHARIF 2026-11-25: write state/<env>.json after a fully successful run; staging marks release.json staged."""
    bundle_dir = _safe_bundle_dir(repo_root, slug)
    at = _utc_now()
    try:
        report_ref = report_path.relative_to(repo_root).as_posix()
    except ValueError:
        report_ref = report_path.as_posix()
    run_info = {
        "at": at,
        "commit": release_commit,
        "mode": mode,
        "applied": len(pre.to_apply),
        "skipped": len(pre.skipped) - len(pre.resumed),
        "resumed": list(pre.resumed),
        "drifted": list(pre.drifted),
        "identities": {
            schema: {
                "dbUniqueName": ident.get("db_unique_name", ""),
                "conName": ident.get("con_name", ""),
                "user": ident.get("session_user", ""),
                "invalidBefore": len(before_invalids.get(schema, ())),
                "invalidAfter": len(after_invalids.get(schema, ())),
                "newInvalid": len(new_invalids.get(schema, ())),
            }
            for schema, ident in identities.items()
        },
        "timings": dict(timings),
        "appsDeployed": list(deployed_apps),
        "report": report_ref,
    }
    if env == "prod" and pre.staging_proof != "matched staging":
        run_info["stagingProof"] = pre.staging_proof
    previous = pre.env_state
    if previous is not None and database_conflicts(
        (previous.get("lastRun") or {}).get("identities"), state_identities(identities), legacy_ok=True,
    ):
        previous = None
    superseded = [step.rel_file for step in pre.superseded]
    plan = pre.execution_plan
    # ASHARIF 2026-12-03: a delta may retain proof, but cannot certify an order it skipped. 2026-12-24: a step added at
    # the end of its section ran after the staged ones, as in production. A record from before the plan existed (or from
    # adopt) gets the order of the commits it names, never the order release.json has now.
    completed = set(pre.to_apply) | set(pre.resumed)
    older_record = previous is not None and "executionPlan" not in previous
    if previous is not None and older_record:
        previous = {**previous, "executionPlan": _staged_order_from_git(repo_root, slug, previous)}
    in_order = not pre.resumed or resumed_in_plan_order(pre.partial, plan, pre.resumed, superseded, pre.skipped)
    if previous is not None and not in_order:
        previous = {**previous, "executionPlan": None}  # the order before this run does not cover the resumed files
    recorded_plan = recorded_execution_plan(previous, superseded)
    completed_plan = in_order and (
        completed == pre.current_shas.keys() or (recorded_plan is not None and plan_extends(recorded_plan, plan))
    )
    if env == "staging":
        older = older_record and completed != pre.current_shas.keys()
        for note in _plan_notes(pre, plan, recorded_plan, older_record=older, in_order=in_order):
            print(f"  NOTE: {note}", flush=True)
    new_state = merge_state(
        previous,
        slug=slug,
        env=env,
        current=pre.current_shas,
        applied=[*pre.to_apply, *pre.resumed],
        live_hashes=live_hashes,
        app_shas_deployed={app_id: pre.app_shas[app_id] for app_id in deployed_apps if app_id in pre.app_shas},
        run=run_info,
        at=at,
        commit=release_commit,
        superseded=superseded,
        execution_plan=plan if completed_plan else None,
    )
    write_state(bundle_dir, env, new_state)
    if env == "staging" and not staging_mismatches(pre.current_shas, pre.app_shas, new_state):
        manifest_path = bundle_dir / "release.json"
        disk_manifest = _read_json_object(manifest_path, f"releases/{slug}/release.json")
        disk_manifest["status"] = "staged"
        disk_manifest["stagedAt"] = at
        disk_manifest["stagedTarget"] = confirm_target.strip().upper()
        disk_manifest["stagedCommit"] = release_commit
        _write_json_lf(manifest_path, disk_manifest)
