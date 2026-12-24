"""A production deployment takes committed application source only."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _test_subprocess_safety  # noqa: F401

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_app_committed.py"


class CheckAppCommittedTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.app = self.root / "apps/APP_CODE/100"
        (self.app / "pages").mkdir(parents=True)
        self.page = self.app / "pages/p00001 home.apx"
        self.page.write_text("page 1 ()\n", encoding="utf-8", newline="\n")
        (self.root / ".gitignore").write_text("apex-team-export.json\n", encoding="utf-8", newline="\n")

    def _git(self, *arguments: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments], cwd=self.root,
                       check=True, capture_output=True, stdin=subprocess.DEVNULL)

    def _commit(self) -> None:
        self._git("init", "-q")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "app")

    def _run(self, *arguments: str) -> tuple[int, str]:
        result = subprocess.run([sys.executable, str(SCRIPT), str(self.root), str(self.app), *arguments],
                                capture_output=True, stdin=subprocess.DEVNULL, check=False)
        return result.returncode, result.stderr.decode("utf-8")

    def test_a_copy_outside_the_apps_folder_is_not_checked(self) -> None:
        # release run imports a copy it made from a commit, below scratch/.
        copy = self.root / "scratch/release-run-1/100"
        copy.mkdir(parents=True)
        self._commit()
        (copy / "application.apx").write_text("app\n", encoding="utf-8")
        self.app = copy
        self.assertEqual(self._run("--env", "prod"), (0, ""))

    def test_a_file_git_ignores_is_not_committed_either(self) -> None:
        # The template ignores dist/; the import takes the folder as it is, so production got a file Git never saw.
        (self.root / ".gitignore").write_text("apex-team-export.json\n**/deployments/default.json\ndist/\n",
                                              encoding="utf-8", newline="\n")
        self._commit()
        for name in ("apex-team-export.json", "deployments/default.json"):
            (self.app / name).parent.mkdir(exist_ok=True)
            (self.app / name).write_text("{}", encoding="utf-8")
        self.assertEqual(self._run("--env", "prod"), (0, ""), "export writes these two; they are not part of the app")
        bundle = self.app / "static-files/dist/bundle.js"
        bundle.parent.mkdir(parents=True)
        bundle.write_text("x", encoding="utf-8")
        code, err = self._run("--env", "prod")
        self.assertEqual(code, 2)
        self.assertIn("static-files/dist", err)
        self.assertEqual(self._run("--env", "staging")[0], 0)

    def test_committed_source_passes_and_files_outside_the_app_do_not_matter(self) -> None:
        self._commit()
        (self.root / "notes.txt").write_text("x", encoding="utf-8")
        (self.app / "apex-team-export.json").write_text("{}", encoding="utf-8")
        self.assertEqual(self._run("--env", "prod"), (0, ""))

    def test_a_changed_staged_new_or_deleted_file_is_refused_on_production(self) -> None:
        self._commit()
        new = self.app / "pages/p00002.apx"
        cases = (
            ("changed", lambda: self.page.write_text("page 1 (x)\n", encoding="utf-8", newline="\n"), "p00001 home.apx"),
            ("staged", lambda: self._git("add", "-A"), "p00001 home.apx"),
            ("new", lambda: (self._git("commit", "-q", "-m", "x"), new.write_text("y", encoding="utf-8")), "p00002.apx"),
            ("deleted", lambda: (new.unlink(), self.page.unlink()), "p00001 home.apx"),
        )
        for name, change, expected in cases:
            with self.subTest(name):
                change()
                code, err = self._run("--env", "prod")
                self.assertEqual(code, 2)
                self.assertIn("1 file(s) of apps/APP_CODE/100 are not committed: apps/APP_CODE/100/pages/" + expected, err)
                self.assertIn("commit or stash them first", err)

    def test_staging_and_a_printed_runbook_only_warn(self) -> None:
        self._commit()
        self.page.write_text("page 1 (x)\n", encoding="utf-8", newline="\n")
        for arguments in (("--env", "staging"), ("--env", "prod", "--warn-only")):
            with self.subTest(arguments):
                code, err = self._run(*arguments)
                self.assertEqual(code, 0)
                self.assertIn("WARNING: 1 file(s) of apps/APP_CODE/100 are not committed", err)

    def test_production_is_refused_when_git_cannot_tell_and_staging_gets_a_note(self) -> None:
        # Outside a repository first, then with an index Git cannot read.
        for prepare in (lambda: None, lambda: (self._commit(), (self.root / ".git/index").write_bytes(b"broken"))):
            prepare()
            code, err = self._run("--env", "prod")
            self.assertEqual(code, 2)
            self.assertIn("deploy error: Git cannot tell whether apps/APP_CODE/100 is committed", err)
            for arguments in (("--env", "staging"), ("--env", "prod", "--warn-only")):
                code, err = self._run(*arguments)
                self.assertEqual(code, 0)
                self.assertIn("NOTE: Git cannot tell whether apps/APP_CODE/100 is committed", err)

    # Found in the second review of 2026-12-24: the outer repository does not list what a submodule ignores.
    def test_a_file_a_submodule_ignores_is_found_as_well(self) -> None:
        for name in ("apps/APP_CODE/100", "apps/APP_CODE/100/static-files/lib"):
            with self.subTest(name), tempfile.TemporaryDirectory() as temporary:
                self.root = Path(temporary).resolve()
                self.app = self.root / "apps/APP_CODE/100"
                inner = self.root / name
                inner.mkdir(parents=True)
                (self.app / "application.apx").write_text("app\n", encoding="utf-8", newline="\n")
                (inner / "lib.js").write_text("x\n", encoding="utf-8", newline="\n")
                (inner / ".gitignore").write_text("dist/\n", encoding="utf-8", newline="\n")
                outer, self.root = self.root, inner
                self._commit()
                self.root = outer
                self._commit()
                self.assertEqual(self._run("--env", "prod"), (0, ""))
                self._git("config", "diff.ignoreSubmodules", "all")
                (inner / "lib.js").write_text("changed\n", encoding="utf-8", newline="\n")
                self.assertEqual(self._run("--env", "prod")[0], 2)
                self.root = inner
                self._commit()  # committed in the submodule, but the outer repository still names the commit before
                self.root = outer
                self.assertEqual(self._run("--env", "prod")[0], 2)
                self._git("config", "--unset", "diff.ignoreSubmodules")
                self._commit()
                self.assertEqual(self._run("--env", "prod"), (0, ""))
                (inner / "dist").mkdir()
                (inner / "dist/bundle.js").write_text("x", encoding="utf-8")
                code, err = self._run("--env", "prod")
                self.assertEqual(code, 2)
                self.assertIn("dist", err)

    def test_a_git_hook_that_names_another_repository_does_not_change_the_answer(self) -> None:
        self._commit()
        with tempfile.TemporaryDirectory() as other, mock.patch.dict(
            os.environ, {"GIT_DIR": str(Path(other) / ".git"), "GIT_WORK_TREE": other, "GIT_INDEX_FILE": str(Path(other) / "i")}
        ):
            self.assertEqual(self._run("--env", "prod"), (0, ""))

    def test_a_long_list_is_cut(self) -> None:
        self._commit()
        for number in range(8):
            (self.app / f"n{number}.apx").write_text("x", encoding="utf-8")
        self.assertIn("8 file(s)", self._run("--env", "prod")[1])
        self.assertIn("n4.apx and 3 more", self._run("--env", "prod")[1])


if __name__ == "__main__":
    unittest.main()
