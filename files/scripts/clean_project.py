#!/usr/bin/env python3
"""List, and with --apply remove, what a new project inherited from the template but does not need.

That is the template's own tests, workflows, planning documents, dated change records and shared-core stamp. A file is
removed only when the template's history, up to the commit in .template-lock.json, holds exactly its content at its path.
A file the project wrote or changed stays, and so does an inherited file that one of those uses. Removals are staged,
never committed, so `git restore --staged --worktree .` brings everything back.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.upgrade_template import (
    CLEANUP_PREFIXES,
    LOCK_NAME,
    UpgradeError,
    _normalize_source,
    check_project,
    fetch_template,
    load_manifest,
    read_lock_with_hash,
    run_git,
)

try:
    from scripts.verify_local import is_original_template
except ImportError:
    from scripts.template_drift import is_original_template

DATED_RECORD = re.compile(r"ai_generate/\d{4}-\d{2}-\d{2}/")
# Folders whose own or changed files may use an inherited test helper or fixture.
USER_PREFIXES = (*CLEANUP_PREFIXES, "scripts/", "tools/", "dev-tests/")
REGULAR_MODES = ("100644", "100755")


def _template_history(template_root: Path, commit: str) -> dict[str, set[str]]:
    """Every blob the template ever had at each path, up to the installed commit."""
    listing = run_git(template_root, "-c", "core.quotePath=false", "-c", "log.showRoot=true", "log", "--format=", "--raw",
                      "--no-abbrev", "--no-renames", "-m", commit, "--")
    history: dict[str, set[str]] = {}
    for line in listing.splitlines():
        if line.startswith(":") and "\t" in line:
            meta, path = line.split("\t", 1)
            history.setdefault(path, set()).add(meta.split()[3])
    return history


def _tracked(project_root: Path) -> dict[str, str]:
    """The project's tracked regular files with their blob ids."""
    files = {}
    for entry in run_git(project_root, "ls-files", "-s", "-z").split("\0"):
        if entry:
            meta, path = entry.split("\t", 1)
            mode, blob, _stage = meta.split()
            if mode in REGULAR_MODES:
                files[path] = blob
    return files


def _names(path: str) -> list[str]:
    """What a file that uses this test, helper or fixture would mention."""
    pure = PurePosixPath(path)
    if pure.suffix == ".py":
        return [pure.stem]
    return [pure.name, *(part for part in pure.parts[2:-1] if part)] if len(pure.parts) > 3 else [pure.name]


def _keep_used(project_root: Path, users: list[str], removable: set[str]) -> dict[str, str]:
    """Take the inherited tests/ files that a kept file uses out of `removable`; a kept helper may use more of them."""
    patterns = {path: re.compile("|".join(rf"(?<!\w){re.escape(name)}(?!\w)" for name in _names(path)))
                for path in removable if path.startswith("tests/")}
    kept: dict[str, str] = {}
    waiting = list(users)
    while waiting:
        user = waiting.pop()
        text = (project_root / user).read_bytes().decode("utf-8", errors="replace")
        for path in sorted(patterns):
            if patterns[path].search(text):
                del patterns[path]
                removable.discard(path)
                kept[path] = f"used by {user}"
                waiting.append(path)
    return kept


def plan(project_root: Path, template_root: Path, commit: str) -> tuple[list[str], dict[str, str]]:
    """The inherited files to remove, and the ones that stay with the reason."""
    only = load_manifest(project_root)["_templateOnlyPatterns"]
    history = _template_history(template_root, commit)
    tracked = _tracked(project_root)
    removable: set[str] = set()
    kept: dict[str, str] = {}
    for path, blob in tracked.items():
        if path not in history or not (path.startswith(CLEANUP_PREFIXES) or DATED_RECORD.match(path)
                                       or any(pattern.match(path) for pattern in only)):
            continue
        if blob in history[path]:
            removable.add(path)
        else:
            kept[path] = "changed in this project"
    users = sorted(path for path, blob in tracked.items()
                   if path.startswith(USER_PREFIXES) and blob not in history.get(path, ()))
    kept.update(_keep_used(project_root, users, removable))
    return sorted(removable), kept


def _remove(project_root: Path, paths: list[str]) -> None:
    result = subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(project_root), "rm", "--quiet", "--pathspec-from-file=-", "--pathspec-file-nul"],
        input="\0".join(paths).encode("utf-8"), capture_output=True, check=False)
    if result.returncode != 0:
        raise UpgradeError(f"git rm failed: {result.stderr.decode('utf-8', errors='replace').strip()}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="team clean-project", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project-root", type=Path, required=True, help=argparse.SUPPRESS)
    parser.add_argument("--apply", action="store_true", help="remove the listed files and stage the removal (default: list only)")
    args = parser.parse_args(argv)
    try:
        project_root = Path(run_git(args.project_root, "rev-parse", "--show-toplevel").strip()).resolve()
        lock, lock_hash = read_lock_with_hash(project_root)
        if lock_hash is None:
            raise UpgradeError(f"there is no {LOCK_NAME}: run upgrade-template and commit its result first "
                               "(the template repository itself is never cleaned)")
        manifest = load_manifest(project_root)
        if is_original_template(project_root, manifest):
            raise UpgradeError("refusing to clean the original template repository")
        check_project(project_root)
        source = _normalize_source(lock.get("upstream") or manifest["upstream"])
        with tempfile.TemporaryDirectory(prefix="apex-template-") as temporary:
            template_root = Path(temporary) / "template"
            fetch_template(source, None, template_root)
            try:
                run_git(template_root, "cat-file", "-e", lock["commit"] + "^{commit}")
            except UpgradeError:
                raise UpgradeError(f"the installed commit {lock['commit']} is not in {source}; run upgrade-template first") from None
            removable, kept = plan(project_root, template_root, lock["commit"])
        if args.apply and removable:
            _remove(project_root, removable)
    except (UpgradeError, OSError) as exc:
        print(f"clean-project error: {exc}", file=sys.stderr)
        return 2
    for path in removable:
        print(f"REMOVE {path}")
    for path, reason in sorted(kept.items()):
        print(f"KEEP {path} ({reason})")
    if not removable:
        print("There is nothing to remove.")
    elif args.apply:
        print(f"{len(removable)} inherited file(s) removed and staged, {len(kept)} kept. Review with `git status`, then commit. "
              "Undo before the commit: git restore --staged --worktree .")
    else:
        print(f"{len(removable)} inherited file(s) would be removed, {len(kept)} kept; nothing was removed. "
              "Review the list, then run the command again with --apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
