#!/usr/bin/env python3
"""Lean 6-step release bundle CLI (list, new, collect, check, run).

Zero interactive prompts: safety is enforced through strict bundle validation,
target identity verification, patch base-hash checks, --confirm-target matching,
pre-apply target backups, and invalid-object delta checks.
"""

# ruff: noqa: F401
from __future__ import annotations

import argparse
import contextlib
import difflib
import fnmatch
import hashlib
import heapq
import importlib
import inspect
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from typing import Any

from .db_targets import (
    ORACLE_IDENTIFIER,
    Target,
    TargetResolutionError,
    looks_like_production_identity,
    resolve_target,
)
from .local_config import ConfigError, read_project_env
from .path_utils import PathReparseError, relative_to_root
from .release_state import (
    PARTIAL_STALE_DAYS,
    STATE_SCHEMA_VERSION,
    StateError,
    app_dir_conflict,
    app_source_sha256,
    build_partial,
    clear_partial,
    database_conflicts,
    effective_status,
    load_partial,
    load_state,
    merge_state,
    record_age_days,
    recorded_databases,
    resumable_steps,
    select_steps,
    staging_mismatches,
    text_sha256,
    write_partial,
    write_state,
)
from .sqlcl_session import SqlclError, SqlclTimeout, bash_command, driver_epilogue, run_sqlcl
from .release_fields import (
    NEED_KEYS, Need, check_fields, environment_problem, parse_accepts_changes, parse_environments, parse_features,
    parse_needs,
)
from .release_base import (
    BACKUP_OBJECT_TYPES, BundleStep, CODE_MODES, ENVIRONMENTS, INTERRUPTED_MESSAGE, PLSQL_CODE_TYPE_ANY_RE,
    PLSQL_CODE_TYPE_RE, PreflightResult, ROOT, ReleaseError, ReleaseUsageError, SCHEMA_VERSION, SECTION_DIRS,
    SHA256_RE, SLUG_RE, SQL_TOKEN_RE, SUPPORTED_OBJECT_TYPES, _DDL_IDENT_PART, _DDL_QUALIFIED_IDENT, _GIT_ENV_DROP,
    _SQL_COMMENT_RE, _TRIGGER_DISABLE_TAIL_RE, _TRIGGER_ENABLE_TAIL_RE, _acquire_release_lock,
    _assert_no_symlinks_in_tree, _clean_ddl_ident, _extract_ddl_candidate_objects, _extract_ddl_created_objects,
    _is_reparse_or_symlink,
    _normalize_object_spec, _parse_bundle_slug, _parse_json_object_bytes, _parse_step_objects, _read_json_object,
    _resolve_section_file, _safe_bundle_dir, _split_ddl_schema_obj, _sql_literal, _unique_run_id, _utc_now,
    _utc_stamp, _validate_schema_name, _validate_slug, _write_json_lf,
)
from .release_source import (
    _ADOPT_ALTER_SESSION_RE, _ADOPT_FILE_TAIL_RE, _ADOPT_IDENT, _ADOPT_LEADING_COMMENT_RE, _ADOPT_PLSQL_END_RE,
    _ADOPT_VIEW_END_RE, _adopt_create_re, _adopt_first_end, _adopt_strip_owner, _adopt_view_query,
    _object_text_from_file, compute_source_sha256, normalize_source_for_hash, strip_plsql_code_type,
)
from .release_manifest import (
    _ALLOWED_COMMAND_RE, _BLOCK_END_LINE_RE, _CONNECT_OR_SCRIPT_RE, _EXPLICIT_CREATE_OWNER_RE, _HEAD_TOKEN_RE, _PLSQL_BLOCK_OPEN_RE,
    _PLSQL_HEAD_RE, _PLSQL_UNIT_TYPES, _Q_QUOTE_PAIRS, _QUERY_STRING_RE, _SQL_HEAD_RE, _SQLCL_NON_SQL_RE, _START_DIRECTIVE_RE,
    _TRANSACTION_END_RE, _VERIFY_DYNAMIC_RE, _VERIFY_HEAD_RE, _check_block_terminators, _check_bundle_contents,
    _check_ddl_statement_terminated, _check_sqlcl_commands, _checked_bundle_name, _find_explicit_create_owners,
    _load_and_validate_manifest, _load_env, _matches_pattern, _parse_supersede_ref, _resolve_env_file,
    _resolve_schema_target, _scan_sql_text, _skip_comment_or_quoted, _split_sqlcl_script, _statement_head,
    _step_text,
)
from .release_session import (
    _assert_matching_session_identity, _default_code_filename, _errored_steps, _extract_framed_json,
    _failed_session_output, _fetch_schema_objects, _format_collected_sql, _format_ddl_owner_relative, _format_source_as_ddl, _marker_sets,
    _plsql_emit_clob_lines, _plsql_identity_lines, _preserve_sqlcl_failure_log, _render_fetch_objects_driver,
    _run_driver, _run_marked_session, _say, _session_log, _short_error, _source_text_for_hash, _sqlcl_child_env,
    _step_desc, _verify_live_identity,
)
from .release_git import (
    _collect_disk_repo_paths, _git_cat_file_blob, _git_cat_file_oid, _git_check_clean_dir,
    _git_check_ignored_paths, _git_create_release_tag, _git_head_sha, _git_ignored_bundle_paths,
    _git_ignored_dir_paths, _git_ls_files, _git_ls_tree_blobs, _git_run, _is_git_repo, _load_pinned_prod_bundle,
    _resolve_and_materialize_prod_apps, _staged_order_from_git, _verify_prod_git_clean,
)
from .release_needs import (
    _bundle_installs, _drop_warning, _render_needs_driver, _self_installed_needs, _test_needs,
)
from .release_gate import (
    BundleGate, ORDER_FILE, _GateRefused, _after_names, _blocked_supersede_chain, _bundle_fingerprints, _bundle_gate, _bundle_is_closed,
    _code_entry, _collect_step_items, _dependency_slugs, _latest_deployed_copy, _linked, _load_env_partial,
    _load_env_state, _load_other_bundles, _object_key, _order_header, _other_bundle_copies, _read_order_file,
    _same_object, _status_label, _supersede_hint, _superseded_json, _superseded_line, _topological_order,
    cmd_order,
)
from .release_commands import (
    _REPORT_HEADER_RE, _REPORT_IDENTITY_RE, _state_database, cmd_collect, cmd_list, cmd_new, cmd_status,
)
from .release_adopt import (
    _ADOPT_CREATE_RE, _ADOPT_DROP_RE, _adopt_drop_create_names, _app_source_at_commit_problem,
    _ddl_objects_missing, _file_at_commit_problem, _git_commit_or_none, _read_run_report, _repo_ref, _report_field,
    _report_identity_problem, cmd_adopt,
)
from .release_preflight import (
    _plan_lines, _preflight_bundle, _print_gate_refusal, _write_preflight_env_file, cmd_check,
)
from .release_drivers import (
    _apply_session_prelude, _before_invalids_lines, _invalid_set, _new_object_guard_lines, _patch_base_guard_lines,
    _post_apply_lines, _render_apply_driver, _render_batch_apply_driver, _render_before_invalids_driver,
    _render_post_apply_driver, _render_recompile_driver, _render_verify_driver, _sql_step_lines, _target_identity_guard_lines,
)
from .release_record import (
    _call_app_deployer, _capture_live_hashes, _interrupt_on_signals, _invoke_app_deploy, _record_run_state,
)
from .release_invalids import _capture_before_invalids, _check_post_apply, _recompile_and_check
from .release_run import (
    cmd_run,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts/team.sh release",
        description="Lean 6-step release bundle workflow (list, new, collect, check, run, status, adopt, order).",
    )
    parser.add_argument("--repo-root", type=Path, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="subcommand", required=True, metavar="SUBCOMMAND")

    p_list = sub.add_parser("list", help="List open draft and deployed release bundles (offline)")
    p_list.add_argument("--format", choices=("text", "json"), default="text")

    p_status = sub.add_parser("status", help="Show what each environment holds of a bundle (offline; --live reads drift)")
    p_status.add_argument("bundle", help="Release slug or releases/<slug>")
    p_status.add_argument("--format", choices=("text", "json"), default="text")
    p_status.add_argument("--live", action="store_true", help="Read-only check of live source against state (needs --env)")
    p_status.add_argument("--env", choices=ENVIRONMENTS)

    p_new = sub.add_parser("new", help="Create a new draft release bundle")
    p_new.add_argument("slug", help="Lowercase slug matching [a-z0-9][a-z0-9._-]*")
    p_new.add_argument("--feature", action="append", default=[], help="Short text for a feature the folder holds (repeatable; required)")
    p_new.add_argument("--environments", help="Comma list of dev, staging, prod: where the folder may run (required)")
    p_new.add_argument(
        "--developer-chose-new", action="store_true",
        help="The developer saw the open folders and chose a new one; without it the folders are listed and nothing is created",
    )

    p_collect = sub.add_parser("collect", help="Collect an object from an environment into 02-code/")
    p_collect.add_argument("bundle", help="Release slug or releases/<slug>")
    p_collect.add_argument("--from", dest="from_env", choices=ENVIRONMENTS, default="dev")
    p_collect.add_argument("--schema", required=True, help="Oracle schema name")
    p_collect.add_argument(
        "--object", dest="object_specs", action="append", required=True,
        help="TYPE:NAME (e.g. PACKAGE_BODY:ORDERS_PKG); repeat for more, in the order they must be created",
    )
    p_collect.add_argument("--mode", choices=sorted(CODE_MODES), required=True)
    p_collect.add_argument("--target-env", choices=ENVIRONMENTS, help="Target environment for --mode patch baseSha256")
    p_collect.add_argument("--file", dest="file_arg", help="Optional relative file path under 02-code/")

    p_check = sub.add_parser("check", help="Read-only preflight check against target environment")
    p_check.add_argument("bundle", help="Release slug or releases/<slug>")
    p_check.add_argument("--env", choices=ENVIRONMENTS, required=True)
    p_check.add_argument("--format", choices=("text", "json"), default="text")
    p_check.add_argument("--allow-existing", action="store_true")
    p_check.add_argument("--full", action="store_true", help="Plan every step, ignoring state/<env>.json")
    p_check.add_argument(
        "--resume", action="store_true", help="Plan as `run --resume` would: skip 01-ddl steps a failed run finished"
    )

    # ASHARIF 2026-11-26: adopt records proven steps for a bundle that ran before state existed.
    p_adopt = sub.add_parser(
        "adopt", help="Record what a DEV or staging database already holds (read-only; applies nothing)"
    )
    p_adopt.add_argument("bundle", help="Release slug or releases/<slug>")
    p_adopt.add_argument("--env", choices=("dev", "staging"), required=True, help="DEV or staging (prod is refused)")
    p_adopt.add_argument("--report", dest="report_arg", help="Successful run report; proves DDL, ORDS and app steps")
    p_adopt.add_argument("--commit", dest="commit_arg", help="Git commit the report's files were at (default: the report's Commit)")
    p_adopt.add_argument("--replace", action="store_true", help="Overwrite an existing state/<env>.json")
    p_adopt.add_argument("--dry-run", action="store_true", help="Print what would be recorded; write nothing")
    p_adopt.add_argument("--format", choices=("text", "json"), default="text")

    # ASHARIF 2026-11-30: bundle order across releases/ (offline; --write rewrites releases/ORDER.txt)
    p_order = sub.add_parser("order", help="Dependency order of release bundles (offline; --write rewrites ORDER.txt)")
    p_order.add_argument("--env", choices=ENVIRONMENTS, help="Only bundles that still need to run on this environment")
    p_order.add_argument("--write", action="store_true", help="Rewrite releases/ORDER.txt with every bundle in order")
    p_order.add_argument("--format", choices=("text", "json"), default="text")

    p_run = sub.add_parser("run", help="Execute a release bundle (zero prompts; requires --confirm-target)")
    p_run.add_argument("bundle", help="Release slug or releases/<slug>")
    p_run.add_argument("--env", choices=ENVIRONMENTS, required=True)
    p_run.add_argument("--confirm-target", required=True, help="Live DB_UNIQUE_NAME of target database")
    p_run.add_argument("--allow-existing", action="store_true")
    p_run.add_argument("--skip-backup", action="store_true")
    p_run.add_argument(
        "--allow-unbacked-ords",
        action="store_true",
        help="Proceed when 03-ords/ steps lack an ORDS metadata backup export (also required with --skip-backup)",
    )
    p_run.add_argument("--report", dest="report_arg", help="Optional custom report path")
    p_run.add_argument("--full", action="store_true", help="Apply every step, ignoring state/<env>.json (DEV/staging)")
    p_run.add_argument(
        "--resume",
        action="store_true",
        help="DEV/staging: skip the 01-ddl steps a failed run finished (state/<env>.partial.json), while unchanged",
    )
    p_run.add_argument(
        "--no-staging-proof",
        action="store_true",
        help="Production only: run without a matching staging record (recorded in the report and release.json)",
    )

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    runner: Callable = run_sqlcl,
    app_deployer: Callable[[Path, int, str, str, Mapping[str, str]], None] = _invoke_app_deploy,
) -> int:
    for stream in (sys.stdout, sys.stderr):
        # A feature or message may hold a character the console code page lacks (Windows): escape it, never fail.
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = (args.repo_root or ROOT).resolve()
    try:
        if args.subcommand == "list":
            return cmd_list(repo_root, args.format)
        if args.subcommand == "new":
            return cmd_new(
                repo_root, args.slug, features=args.feature, environments=args.environments,
                developer_chose_new=args.developer_chose_new,
            )
        if args.subcommand == "order":
            return cmd_order(repo_root, env=args.env, write=args.write, fmt=args.format)
        if args.subcommand == "status":
            return cmd_status(
                repo_root, args.bundle, fmt=args.format, live=args.live, env=args.env, environ=environ, runner=runner
            )
        if args.subcommand == "adopt":
            return cmd_adopt(
                repo_root,
                args.bundle,
                env=args.env,
                report_arg=args.report_arg,
                commit_arg=args.commit_arg,
                replace=args.replace,
                dry_run=args.dry_run,
                fmt=args.format,
                environ=environ,
                runner=runner,
            )
        if args.subcommand == "collect":
            if args.file_arg and len(args.object_specs) > 1:
                raise ReleaseUsageError("--file names one file; leave it out for more than one --object")
            for object_spec in args.object_specs:
                _normalize_object_spec(object_spec)
            for object_spec in args.object_specs:
                cmd_collect(
                    repo_root,
                    args.bundle,
                    from_env=args.from_env,
                    schema_arg=args.schema,
                    object_spec=object_spec,
                    mode=args.mode,
                    target_env=args.target_env,
                    file_arg=args.file_arg,
                    environ=environ,
                    runner=runner,
                )
            return 0
        if args.subcommand == "check":
            return cmd_check(
                repo_root,
                args.bundle,
                env=args.env,
                fmt=args.format,
                allow_existing=args.allow_existing,
                environ=environ,
                runner=runner,
                full=args.full,
                resume=args.resume,
            )
        if args.subcommand == "run":
            with _interrupt_on_signals():
                return cmd_run(
                    repo_root,
                    args.bundle,
                    env=args.env,
                    confirm_target=args.confirm_target,
                    allow_existing=args.allow_existing,
                    skip_backup=args.skip_backup,
                    allow_unbacked_ords=args.allow_unbacked_ords,
                    report_arg=args.report_arg,
                    environ=environ,
                    runner=runner,
                    app_deployer=app_deployer,
                    full=args.full,
                    no_staging_proof=args.no_staging_proof,
                    resume=args.resume,
                )
        raise ReleaseUsageError(f"unknown subcommand: {args.subcommand}")
    except ReleaseUsageError as exc:
        print(f"release error: {exc}", file=sys.stderr)
        return 2
    except ReleaseError as exc:
        print(f"release refused: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        # A folder without write permission or a full disk: name it instead of printing a traceback.
        print(f"release refused: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("release interrupted; see the report if the run had started", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
