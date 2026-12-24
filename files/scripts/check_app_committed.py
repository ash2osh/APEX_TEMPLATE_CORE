#!/usr/bin/env python3
"""Refuse a production deployment of application source that is not committed; warn for staging.

ASHARIF 2026-12-24: `release run --env prod` already refuses uncommitted files, but a direct `deploy --env prod` sent
them without a word, and Git then had no record of what production runs. Reads Git only; changes nothing.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

SHOWN = 5
# The two Git-ignored files `team.sh export` writes in an app folder; they are no part of the application.
LOCAL_APP_FILES = ("apex-team-export.json", "deployments/default.json")


def _git(root: Path, *arguments: str) -> subprocess.CompletedProcess[bytes] | None:
    # A Git hook sets these for its own repository, and they would win over -C.
    env = {key: value for key, value in os.environ.items()
           if key not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NAMESPACE"}}
    try:
        return subprocess.run(["git", "-C", str(root), *arguments], stdin=subprocess.DEVNULL, capture_output=True, env=env,
                              check=False)
    except OSError:
        return None  # git is not installed


def uncommitted_files(root: Path, app_dir: Path) -> list[str] | None:
    """Changed, untracked or ignored files of the application folder, or None when Git cannot tell.

    An import takes the folder as it is, so a file that .gitignore hides is installed as well. Git lists the ignored
    files of a submodule only from inside it.
    """
    result = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching", "--no-renames",
                  "--ignore-submodules=none", "--", str(app_dir))
    top = _git(root, "rev-parse", "--show-toplevel")
    index = _git(root, "ls-files", "-z", "--stage", "--full-name", "--", str(app_dir))
    if result is None or top is None or index is None or result.returncode or top.returncode or index.returncode:
        return None
    base = Path(top.stdout.decode("utf-8", "surrogateescape").rstrip("\r\n"))
    inner: list[str] = []
    for entry in index.stdout.decode("utf-8", "surrogateescape").split("\0"):
        module = base / entry.partition("\t")[2]
        if entry.startswith("160000 ") and (module / ".git").exists():
            files = uncommitted_files(module, module)
            if files is None:
                return None
            inner.extend(f"{module.relative_to(base).as_posix()}/{name}" for name in files)
    local = {(app_dir / name).resolve() for name in LOCAL_APP_FILES}
    entries = [entry for entry in result.stdout.decode("utf-8", "backslashreplace").split("\0") if entry]
    return sorted([*inner, *(
        "".join(char if char.isprintable() else ascii(char)[1:-1] for char in entry[3:])
        for entry in entries if not (entry.startswith("!!") and (base / entry[3:]).resolve() in local)
    )])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo_root", type=Path)
    parser.add_argument("app_dir", type=Path)
    parser.add_argument("--env", required=True, choices=("staging", "prod"))
    parser.add_argument("--warn-only", action="store_true", help="for a printed runbook: never refuse")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")

    root, app_dir = args.repo_root.resolve(), args.app_dir.resolve()
    # A folder outside apps/ (--app-source-dir) is the copy release run made from a commit; one inside is the source itself.
    if not any(path.is_relative_to(base / "apps") for path, base in (
            (app_dir, root), (Path(os.path.abspath(args.app_dir)), Path(os.path.abspath(args.repo_root))))):
        return 0
    label = app_dir.relative_to(root).as_posix() if app_dir.is_relative_to(root) else str(app_dir)
    changed = uncommitted_files(root, app_dir)
    if changed is None:
        if args.env == "prod" and not args.warn_only:
            print(f"deploy error: Git cannot tell whether {label} is committed; production gets committed source only, so run "
                  f"'git status -- {label}' and solve what it reports first", file=sys.stderr)
            return 2
        print(f"NOTE: Git cannot tell whether {label} is committed, so this was not checked", file=sys.stderr)
        return 0
    if not changed:
        return 0
    names = ", ".join(changed[:SHOWN]) + (f" and {len(changed) - SHOWN} more" if len(changed) > SHOWN else "")
    text = f"{len(changed)} file(s) of {label} are not committed: {names}"
    if args.env == "prod" and not args.warn_only:
        print(f"deploy error: {text}; production gets committed source only, so commit or stash them first", file=sys.stderr)
        return 2
    print(f"WARNING: {text}; Git has no record of what this deployment installs", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
