"""Git reads, production commit pinning and the release tag.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .release_base import (
    BundleStep, ReleaseError, SECTION_DIRS, _GIT_ENV_DROP, _is_reparse_or_symlink, _parse_json_object_bytes, _resolve_section_file,
)
from .release_includes import expand
from .release_manifest import _load_and_validate_manifest
from .release_state import LOCAL_APP_FILES, text_sha256


def _git_run(repo_root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    return subprocess.run(
        ["git", "-C", str(repo_root), "-c", "core.quotepath=false", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=env,
        check=False,
        timeout=10,
    )


def _is_git_repo(repo_root: Path) -> bool:
    try:
        return _git_run(repo_root, "rev-parse", "--git-dir").returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _git_head_sha(repo_root: Path) -> str:
    try:
        proc = _git_run(repo_root, "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    out = proc.stdout.decode("utf-8", "replace").strip()
    if proc.returncode == 0 and out:
        return out
    return "unknown"


def _git_cat_file_blob(repo_root: Path, commit: str, repo_rel: str) -> bytes:
    proc = _git_run(repo_root, "cat-file", "blob", f"{commit}:{repo_rel}")
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip() or f"exit {proc.returncode}"
        raise ReleaseError(f"cannot read {repo_rel} from Git commit {commit[:12]}: {detail}")
    return proc.stdout


def _step_text_at_commit(repo_root: Path, commit: str, slug: str, rel_file: str) -> str:
    """A release file as `commit` holds it, with the files it includes read from the same commit.

    An include that cannot be used stays in the text; _check_bundle_contents refuses it.
    """
    def read(name: str) -> str | None:
        repo_rel = f"releases/{slug}/{name}"
        listed = _git_run(repo_root, "ls-tree", "-z", commit, "--", f":(literal){repo_rel}")
        # Only a regular file: a committed symbolic link holds a path, not SQL.
        if listed.returncode != 0 or not listed.stdout.startswith((b"100644 ", b"100755 ")):
            return None
        try:
            return _git_cat_file_blob(repo_root, commit, repo_rel).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ReleaseError(f"cannot decode {repo_rel} at {commit[:12]} as UTF-8: {exc}") from exc

    repo_rel = f"releases/{slug}/{rel_file}"
    try:
        text = _git_cat_file_blob(repo_root, commit, repo_rel).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReleaseError(f"cannot decode {repo_rel} at {commit[:12]} as UTF-8: {exc}") from exc
    try:
        return expand(rel_file, text, read)
    except ReleaseError:
        return text


def _staged_order_from_git(repo_root: Path, slug: str, state: Mapping[str, Any]) -> list[dict[str, str]] | None:
    """The order staging ran the recorded steps in, read from release.json at the commits the record names.

    ASHARIF 2026-12-24: for a record without a step order (older than that rule, or written by adopt). None when Git
    cannot show it: a commit is gone, or a file was not committed yet when it ran.
    """
    runs: dict[tuple[str, bool], tuple[str, dict[str, str]]] = {}
    for rel_file, entry in (state.get("steps") or {}).items():
        commit, at, sha = (entry.get(key) if isinstance(entry, dict) else None for key in ("commit", "at", "sha256"))
        if not (isinstance(at, str) and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40,64}", str(commit))):
            return None
        run = (str(commit), "adopted" in entry)
        first, files = runs.get(run, (at, {}))
        runs[run] = (min(first, at), {**files, rel_file: sha})
    order: list[dict[str, str]] = []
    for (commit, adopted), (_, files) in sorted(runs.items(), key=lambda run: run[1][0]):
        rel = f"releases/{slug}/release.json"
        try:
            manifest = _parse_json_object_bytes(_git_cat_file_blob(repo_root, commit, rel), rel)
            for rel_file, sha in files.items():
                if text_sha256(_step_text_at_commit(repo_root, commit, slug, rel_file)) != sha:
                    return None
            # The same rules as for a bundle on disk: a file may leave out its folder, a superseded step does not run,
            # and 04-verify runs one schema after the other.
            plan = [
                {"file": _resolve_section_file(repo_root / "releases" / slug, subdir, step["file"], require_on_disk=False)[0],
                 "schema": step["schema"], "section": section}
                for section, subdir in SECTION_DIRS for step in manifest.get(section) or () if step.get("supersededBy") is None
            ]
            schemas = list(dict.fromkeys([*(manifest.get("schemas") or ()), *(step["schema"] for step in plan)]))
            plan.sort(key=lambda step: schemas.index(step["schema"]) if step["section"] == "verify" else -1)
        except (ReleaseError, OSError, subprocess.SubprocessError, UnicodeDecodeError, KeyError, TypeError, AttributeError):
            return None
        if not files.keys() <= {step["file"] for step in plan}:
            return None
        # A staging run applied every step release.json had then; adopt recorded only the steps it could prove.
        known = {step["file"] for step in order}
        order.extend(step for step in plan if step["file"] not in known and (not adopted or step["file"] in files))
    return order


def _collect_disk_repo_paths(repo_root: Path, rel_dir: str) -> list[str]:
    base = repo_root / rel_dir
    if _is_reparse_or_symlink(base):
        raise ReleaseError(f"symbolic link or reparse point is not allowed: {rel_dir}")
    if not base.exists():
        return []
    if not base.is_dir():
        return [rel_dir]
    paths: list[str] = []

    def _on_error(exc: OSError) -> None:
        raise ReleaseError(f"cannot inspect {rel_dir}: {exc}") from exc

    for current, dirnames, filenames in os.walk(base, topdown=True, onerror=_on_error, followlinks=False):
        cur_path = Path(current)
        for dname in dirnames:
            dpath = cur_path / dname
            if _is_reparse_or_symlink(dpath):
                rel = dpath.relative_to(repo_root).as_posix()
                raise ReleaseError(f"symbolic link or reparse point is not allowed: {rel}")
        for fname in filenames:
            fpath = cur_path / fname
            rel = fpath.relative_to(repo_root).as_posix()
            if _is_reparse_or_symlink(fpath):
                raise ReleaseError(f"symbolic link or reparse point is not allowed: {rel}")
            paths.append(rel)
    return sorted(paths)


def _git_ls_files(repo_root: Path, rel_dir: str) -> list[str]:
    proc = _git_run(repo_root, "ls-files", "-z", "--", rel_dir)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip() or f"exit {proc.returncode}"
        raise ReleaseError(f"git ls-files failed for {rel_dir}: {detail}")
    return [p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p]


def _git_check_ignored_paths(repo_root: Path, rel_paths: Sequence[str]) -> list[str]:
    unique = sorted({p for p in rel_paths if p})
    if not unique:
        return []
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    payload = b"\x00".join(p.encode("utf-8") for p in unique) + b"\x00"
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "-c", "core.quotepath=false", "check-ignore", "--no-index", "-z", "--stdin"],
        input=payload,
        capture_output=True,
        env=env,
        check=False,
        timeout=10,
    )
    if proc.returncode == 1:
        return []
    if proc.returncode == 0:
        return sorted({p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p})
    detail = proc.stderr.decode("utf-8", "replace").strip() or f"exit {proc.returncode}"
    raise ReleaseError(f"git check-ignore failed (exit {proc.returncode}): {detail}")


def _git_ignored_dir_paths(repo_root: Path, rel_dir: str, extra_paths: Sequence[str] = ()) -> list[str]:
    ignored: list[str] = []
    status_proc = _git_run(
        repo_root,
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--ignored=matching",
        "--",
        rel_dir,
    )
    if status_proc.returncode != 0:
        detail = status_proc.stderr.decode("utf-8", "replace").strip() or f"exit {status_proc.returncode}"
        raise ReleaseError(f"git status failed for {rel_dir}: {detail}")
    for line in status_proc.stdout.decode("utf-8", "replace").splitlines():
        if line.startswith("!! "):
            path_text = line[3:].strip()
            if path_text and path_text not in ignored:
                ignored.append(path_text)
    all_paths = sorted({*extra_paths, *_collect_disk_repo_paths(repo_root, rel_dir), *_git_ls_files(repo_root, rel_dir)})
    for path_text in _git_check_ignored_paths(repo_root, all_paths):
        if path_text not in ignored:
            ignored.append(path_text)
    return ignored


def _git_ignored_bundle_paths(repo_root: Path, slug: str, rel_paths: Sequence[str] = ()) -> list[str]:
    return _git_ignored_dir_paths(repo_root, f"releases/{slug}", rel_paths)


def _git_check_clean_dir(repo_root: Path, rel_dir: str, label: str, *, local_files: Sequence[str] = ()) -> None:
    """Refuse modified, untracked and Git-ignored files under rel_dir; local_files (relative) may be there, ignored."""
    allowed = {f"{rel_dir}/{name}" for name in local_files}
    status_proc = _git_run(
        repo_root,
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--ignored=matching",
        "--",
        rel_dir,
    )
    if status_proc.returncode != 0:
        detail = status_proc.stderr.decode("utf-8", "replace").strip() or f"exit {status_proc.returncode}"
        raise ReleaseError(f"git status failed for {rel_dir}: {detail}")
    status_out = "\n".join(
        line for line in status_proc.stdout.decode("utf-8", "replace").splitlines()
        if not (line.startswith("!! ") and line[3:].strip().strip('"') in allowed)
    )
    if status_out.strip():
        raise ReleaseError(
            f"--env prod requires a clean Git working tree for {label} "
            f"(no modified, untracked, or Git-ignored files); commit or remove changes first:\n{status_out.rstrip()}"
        )
    ignored = [path for path in _git_ignored_dir_paths(repo_root, rel_dir) if path.strip('"') not in allowed]
    if ignored:
        raise ReleaseError(f"--env prod refuses Git-ignored paths in {label}: {', '.join(ignored)}")


def _git_ls_tree_blobs(repo_root: Path, commit: str, rel_dir: str) -> list[tuple[str, str, str]]:
    proc = _git_run(repo_root, "ls-tree", "-r", "-z", commit, "--", rel_dir)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip() or f"exit {proc.returncode}"
        raise ReleaseError(f"git ls-tree failed for {rel_dir} at {commit[:12]}: {detail}")
    entries: list[tuple[str, str, str]] = []
    for record in proc.stdout.decode("utf-8", "replace").split("\0"):
        if not record:
            continue
        meta, path_text = record.split("\t", 1)
        mode, kind, oid = meta.split()
        if kind != "blob" or mode not in {"100644", "100755"}:
            raise ReleaseError(
                f"unsupported Git tree entry {path_text!r} (mode={mode}, kind={kind}) at {commit[:12]}"
            )
        entries.append((mode, oid, path_text))
    return entries


def _git_cat_file_oid(repo_root: Path, oid: str, label: str) -> bytes:
    proc = _git_run(repo_root, "cat-file", "blob", oid)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip() or f"exit {proc.returncode}"
        raise ReleaseError(f"cannot read {label} from Git blob {oid[:12]}: {detail}")
    return proc.stdout


def _verify_prod_git_clean(repo_root: Path, slug: str) -> str:
    try:
        if not _is_git_repo(repo_root):
            raise ReleaseError("--env prod requires a Git repository with a committed release bundle")
        head_sha = _git_head_sha(repo_root)
        if re.fullmatch(r"[0-9a-fA-F]{40}", head_sha) is None:
            raise ReleaseError(f"--env prod requires a valid 40-character Git HEAD commit SHA, got {head_sha!r}")
        tag = f"release/{slug}"
        tag_check = _git_run(repo_root, "rev-parse", "-q", "--verify", f"refs/tags/{tag}")
        if tag_check.returncode == 0:
            existing_sha = tag_check.stdout.decode("utf-8", "replace").strip()
            raise ReleaseError(
                f"Git tag {tag} already exists (points to {existing_sha[:12]}); refusing to run production release"
            )
        if tag_check.returncode != 1:
            detail = tag_check.stderr.decode("utf-8", "replace").strip() or f"exit {tag_check.returncode}"
            raise ReleaseError(f"failed checking Git tag {tag}: {detail}")
        rel_manifest = f"releases/{slug}/release.json"
        tracked = _git_run(repo_root, "ls-files", "--error-unmatch", "--", rel_manifest)
        if tracked.returncode != 0:
            raise ReleaseError(f"--env prod requires {rel_manifest} to be tracked in Git before release")
        in_commit = _git_run(repo_root, "cat-file", "-e", f"{head_sha}:{rel_manifest}")
        if in_commit.returncode != 0:
            raise ReleaseError(f"--env prod requires {rel_manifest} to be committed at HEAD ({head_sha[:12]})")
        _git_check_clean_dir(repo_root, f"releases/{slug}", f"releases/{slug}")
        return head_sha
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError(f"Git verification for --env prod failed: {exc}") from exc


def _load_pinned_prod_bundle(
    repo_root: Path,
    bundle_dir: Path,
    slug: str,
    release_commit: str,
) -> tuple[dict[str, Any], list[BundleStep], list[str], list[int], list[str], dict[str, str]]:
    rel_manifest = f"releases/{slug}/release.json"
    try:
        ignored = _git_ignored_bundle_paths(repo_root, slug, [rel_manifest])
        if ignored:
            raise ReleaseError(f"--env prod refuses Git-ignored paths in releases/{slug}: {', '.join(ignored)}")
        manifest_bytes = _git_cat_file_blob(repo_root, release_commit, rel_manifest)
        pinned_manifest = _parse_json_object_bytes(manifest_bytes, f"{release_commit[:12]}:{rel_manifest}")
        manifest, steps, schemas, apps, forbidden_patterns = _load_and_validate_manifest(
            bundle_dir, slug, manifest_override=pinned_manifest
        )
        step_repo_paths = [f"releases/{slug}/{step.rel_file}" for step in steps]
        ignored_steps = _git_ignored_bundle_paths(repo_root, slug, step_repo_paths)
        if ignored_steps:
            raise ReleaseError(
                f"--env prod refuses Git-ignored bundle files: {', '.join(ignored_steps)}"
            )
        pinned_step_texts: dict[str, str] = {}
        for step in steps:
            repo_rel = f"releases/{slug}/{step.rel_file}"
            if _git_run(repo_root, "ls-files", "--error-unmatch", "--", repo_rel).returncode != 0:
                raise ReleaseError(f"--env prod requires {repo_rel} to be tracked in Git before release")
            if _git_run(repo_root, "cat-file", "-e", f"{release_commit}:{repo_rel}").returncode != 0:
                raise ReleaseError(f"--env prod requires {repo_rel} to be committed at HEAD ({release_commit[:12]})")
            pinned_step_texts[step.rel_file] = _step_text_at_commit(repo_root, release_commit, slug, step.rel_file)
        return manifest, steps, schemas, apps, forbidden_patterns, pinned_step_texts
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError(f"Git verification for --env prod failed: {exc}") from exc


def _resolve_and_materialize_prod_apps(
    repo_root: Path,
    apps: Sequence[int],
    release_commit: str,
    dest_root: Path,
) -> tuple[dict[int, Path], list[str]]:
    """Verify each prod app tree is clean/committed in release_commit and extract its exact commit snapshot."""
    failures: list[str] = []
    materialized: dict[int, Path] = {}
    if not apps:
        return materialized, failures

    all_app_blobs = _git_ls_tree_blobs(repo_root, release_commit, "apps")
    apps_dir = repo_root / "apps"

    for app_id in apps:
        app_id_str = str(app_id)
        commit_roots: set[str] = set()
        for _, _, path_text in all_app_blobs:
            parts = path_text.split("/")
            if len(parts) >= 3 and parts[0] == "apps" and parts[1] == app_id_str:
                commit_roots.add(f"apps/{app_id_str}")
            elif len(parts) >= 4 and parts[0] == "apps" and parts[2] == app_id_str:
                commit_roots.add(f"apps/{parts[1]}/{app_id_str}")

        disk_roots: set[str] = set()
        if apps_dir.is_dir():
            for p in (apps_dir / app_id_str, *apps_dir.glob(f"*/{app_id_str}")):
                if p.exists() or _is_reparse_or_symlink(p):
                    if _is_reparse_or_symlink(p):
                        failures.append(f"symbolic link or reparse point is not allowed in APEX app path: {p}")
                        continue
                    if p.is_dir():
                        disk_roots.add(p.relative_to(repo_root).as_posix())

        all_roots = sorted(commit_roots | disk_roots)
        if not commit_roots:
            if disk_roots:
                failures.append(
                    f"APEX app {app_id} exists on disk ({', '.join(sorted(disk_roots))}) "
                    f"but is not committed at HEAD ({release_commit[:12]})"
                )
            else:
                failures.append(
                    f"APEX app {app_id} source directory not found in Git commit {release_commit[:12]} "
                    f"under apps/<schema>/{app_id} or apps/{app_id}"
                )
            continue
        if len(all_roots) > 1:
            failures.append(
                f"APEX app {app_id} resolves to multiple directories ({', '.join(all_roots)}); keep it unique"
            )
            continue

        app_rel = next(iter(commit_roots))
        try:
            _git_check_clean_dir(repo_root, app_rel, app_rel, local_files=LOCAL_APP_FILES)
        except ReleaseError as exc:
            failures.append(str(exc))
            continue

        app_blobs = [entry for entry in all_app_blobs if entry[2].startswith(app_rel + "/")]
        ignored = _git_check_ignored_paths(repo_root, [p for _, _, p in app_blobs])
        if ignored:
            failures.append(f"--env prod refuses Git-ignored paths in {app_rel}: {', '.join(ignored)}")
            continue

        app_dest = dest_root / app_rel
        app_dest.mkdir(parents=True, exist_ok=True)
        for mode, oid, path_text in app_blobs:
            inner = path_text[len(app_rel) + 1 :]
            if not inner or "\\" in inner or inner.startswith("/") or any(part in {"", ".", ".."} for part in inner.split("/")):
                raise ReleaseError(f"unsafe app path in Git tree: {path_text!r}")
            target_file = app_dest / inner
            target_file.parent.mkdir(parents=True, exist_ok=True)
            data = _git_cat_file_oid(repo_root, oid, path_text)
            target_file.write_bytes(data)
            try:
                target_file.chmod(0o755 if mode == "100755" else 0o644)
            except OSError:
                pass
        materialized[app_id] = app_dest

    return materialized, failures


def _git_create_release_tag(repo_root: Path, slug: str, target_commit: str | None = None) -> str:
    tag = f"release/{slug}"
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    try:
        check_repo = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-dir"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
            timeout=10,
        )
        if check_repo.returncode != 0:
            return "skipped (not a Git repository)"
        exists = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
            timeout=10,
        )
        if exists.returncode == 0:
            existing_sha = exists.stdout.strip()
            raise ReleaseError(
                f"Git tag {tag} already exists on commit {existing_sha[:12]}; refusing to overwrite or replay"
            )
        if exists.returncode != 1:
            detail = exists.stderr.strip() or f"exit {exists.returncode}"
            raise ReleaseError(f"failed checking Git tag {tag}: {detail}")
        tag_cmd = ["git", "-C", str(repo_root), "tag", tag]
        if target_commit:
            tag_cmd.append(target_commit)
        created = subprocess.run(
            tag_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
            timeout=10,
        )
        if created.returncode != 0:
            detail = created.stderr.strip() or f"exit {created.returncode}"
            raise ReleaseError(f"failed to create Git tag {tag}: {detail}")
        return f"created ({tag})"
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError(f"Git tag check/creation failed: {exc}") from exc
