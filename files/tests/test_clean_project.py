"""clean-project removes what a clone inherited from the template, and nothing a project wrote or changed."""

from __future__ import annotations

import _test_subprocess_safety  # noqa: F401
import contextlib
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts import clean_project

ROOT = Path(__file__).resolve().parents[1]
INHERITED = {
    "tests/test_one.py": "import unittest\n",
    "tests/_helper.py": "VALUE = 1\n",
    "tests/_deep.py": "DEEP = 1\n",
    "tests/fixtures/data.json": "{}\n",
    ".github/dependabot.yml": "version: 2\n",
    ".github/workflows/template-checks.yml": "on: push\n",
    "docs/superpowers/plans/plan.md": "# Plan\n",
    "docs/superpowers/maintenance-todo.md": "# To do\n",
    ".core-stamp.json": "{}\n",
    "ai_generate/2026-01-02/WALKTHROUGH.md": "# Change\n",
}
KEPT = {
    "ai_generate/.gitkeep": "",
    "scripts/team.sh": "#!/bin/sh\n",
    "docs/GETTING_STARTED.md": "# Start\n",
}


class CleanProjectTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.template = Path(temporary.name).resolve() / "template"
        self.project = Path(temporary.name).resolve() / "project"
        self.template.mkdir()
        self.git(self.template, "init", "-q", "-b", "main")
        self.write(self.template, {**INHERITED, **KEPT})
        shutil.copy2(ROOT / "template-manifest.json", self.template / "template-manifest.json")
        self.commit(self.template, "template")
        subprocess.run(["git", "clone", "-q", str(self.template), str(self.project)], check=True, stdin=subprocess.DEVNULL, capture_output=True)
        self.lock()
        self.commit(self.project, "lock")

    def git(self, root: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
            check=True, capture_output=True, stdin=subprocess.DEVNULL, text=True, encoding="utf-8").stdout.strip()

    def commit(self, root: Path, message: str) -> None:
        self.git(root, "add", "-A")
        self.git(root, "commit", "-q", "-m", message)

    @staticmethod
    def write(root: Path, files: dict[str, str]) -> None:
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8", newline="\n")

    def lock(self) -> None:
        self.write(self.project, {".template-lock.json": json.dumps({
            "schemaVersion": 1, "upstream": str(self.template), "commit": self.git(self.template, "rev-parse", "HEAD"),
            "templateRef": "main", "files": {"scripts/team.sh": "0" * 64}})})

    def run_clean(self, *args: str) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = clean_project.main(["--project-root", str(self.project), *args])
        return code, output.getvalue()

    def files(self) -> set[str]:
        return {path for path in self.git(self.project, "ls-files").splitlines()}

    def test_without_apply_it_only_lists(self) -> None:
        before = self.files()
        code, output = self.run_clean()
        self.assertEqual(0, code, output)
        for path in INHERITED:
            self.assertIn(f"REMOVE {path}\n", output)
        self.assertIn("nothing was removed", output)
        self.assertIn("--apply", output)
        self.assertEqual((before, ""), (self.files(), self.git(self.project, "status", "--porcelain")))

    def test_apply_removes_exactly_the_inherited_files_and_leaves_the_commit_to_the_developer(self) -> None:
        head = self.git(self.project, "rev-parse", "HEAD")
        code, output = self.run_clean("--apply")
        self.assertEqual(0, code, output)
        self.assertEqual({*KEPT, "template-manifest.json", ".template-lock.json"}, self.files())
        self.assertFalse((self.project / "tests").exists())
        self.assertEqual(head, self.git(self.project, "rev-parse", "HEAD"))
        self.assertTrue(all(line.startswith("D  ") for line in subprocess.run(
            ["git", "-C", str(self.project), "status", "--porcelain"], capture_output=True, text=True, encoding="utf-8", check=True, stdin=subprocess.DEVNULL).stdout.splitlines()))
        self.commit(self.project, "clean")
        code, output = self.run_clean("--apply")
        self.assertEqual(0, code)
        self.assertIn("nothing to remove", output)

    def test_files_the_project_wrote_or_changed_stay(self) -> None:
        self.write(self.project, {
            "tests/test_mine.py": "import unittest\nfrom tests import _helper\nDATA = 'data.json'\n",
            "tests/_helper.py": "import _deep\nVALUE = 1\n",
            ".github/workflows/deploy.yml": "on: push\n",
            "docs/superpowers/maintenance-todo.md": "# To do\n- mine\n",
            "docs/superpowers/plans/mine.md": "# Mine\n",
            "ai_generate/2026-01-02/mine.patch": "x\n",
            "ai_generate/2026-03-04/WALKTHROUGH.md": "# Mine\n",
        })
        self.commit(self.project, "own work")
        code, output = self.run_clean("--apply")
        self.assertEqual(0, code, output)
        left = self.files()
        for path in ("tests/test_mine.py", "tests/_helper.py", ".github/workflows/deploy.yml", "docs/superpowers/maintenance-todo.md",
                     "docs/superpowers/plans/mine.md", "ai_generate/2026-01-02/mine.patch", "ai_generate/2026-03-04/WALKTHROUGH.md"):
            self.assertIn(path, left)
        self.assertIn("KEEP docs/superpowers/maintenance-todo.md (changed in this project)", output)
        self.assertIn("KEEP tests/_deep.py (used by tests/_helper.py)", output)
        self.assertIn("KEEP tests/fixtures/data.json (used by tests/test_mine.py)", output)
        self.assertNotIn("tests/test_one.py", left)
        self.assertNotIn("ai_generate/2026-01-02/WALKTHROUGH.md", left)

    def test_an_older_version_from_the_template_is_still_inherited(self) -> None:
        # The project was cloned earlier than the version its lock names.
        self.write(self.template, {"docs/superpowers/maintenance-todo.md": "# To do\n- newer\n"})
        self.commit(self.template, "newer")
        self.lock()
        self.commit(self.project, "upgraded")
        self.run_clean("--apply")
        self.assertNotIn("docs/superpowers/maintenance-todo.md", self.files())

    def test_refusals_change_nothing(self) -> None:
        def dirty() -> None:
            self.write(self.project, {"scripts/team.sh": "changed\n"})

        def conflict() -> None:
            self.write(self.project, {"README.md.template-new": "x\n"})
            self.commit(self.project, "conflict")

        def no_lock() -> None:
            self.git(self.project, "rm", "-q", ".template-lock.json")
            self.commit(self.project, "no lock")

        def other_template() -> None:
            lock = json.loads((self.project / ".template-lock.json").read_text(encoding="utf-8"))
            self.write(self.project, {".template-lock.json": json.dumps({**lock, "commit": "1" * 40})})
            self.commit(self.project, "other commit")

        for change, reason in ((dirty, "uncommitted changes"), (conflict, "README.md.template-new"), (no_lock, "upgrade-template"), (other_template, "installed commit")):
            with self.subTest(case=change.__name__):
                self.setUp()
                change()
                before = (self.files(), self.git(self.project, "status", "--porcelain"))
                code, output = self.run_clean("--apply")
                self.assertEqual(2, code, output)
                self.assertIn(reason, output)
                self.assertEqual(before, (self.files(), self.git(self.project, "status", "--porcelain")))

    def test_names_with_pattern_characters_are_literal(self) -> None:
        self.write(self.template, {"tests/a[1].py": "A = 1\n"})
        self.commit(self.template, "odd name")
        self.write(self.project, {"tests/a[1].py": "A = 1\n", "tests/a1.py": "MINE = 1\n"})
        self.lock()
        self.commit(self.project, "odd name")
        self.run_clean("--apply")
        self.assertIn("tests/a1.py", self.files())
        self.assertNotIn("tests/a[1].py", self.files())

    def test_nested_fixture_tree_is_kept_when_project_test_references_directory(self) -> None:
        self.write(self.template, {
            "tests/fixtures/apex_26_2/canonical_26_2/application.apx": "app\n",
            "tests/fixtures/apex_26_2/canonical_26_2/.apex/apexlang.json": "{}\n",
            "tests/fixtures/apex_26_2/canonical_26_2/pages/p00001.apx": "page\n",
        })
        self.commit(self.template, "nested fixture")
        self.write(self.project, {
            "tests/fixtures/apex_26_2/canonical_26_2/application.apx": "app\n",
            "tests/fixtures/apex_26_2/canonical_26_2/.apex/apexlang.json": "{}\n",
            "tests/fixtures/apex_26_2/canonical_26_2/pages/p00001.apx": "page\n",
            "tests/test_mine.py": 'FIXTURE = "canonical_26_2"\n',
        })
        self.lock()
        self.commit(self.project, "use nested fixture")
        code, output = self.run_clean("--apply")
        self.assertEqual(0, code, output)
        files = self.files()
        for rel in (
            "tests/fixtures/apex_26_2/canonical_26_2/application.apx",
            "tests/fixtures/apex_26_2/canonical_26_2/.apex/apexlang.json",
            "tests/fixtures/apex_26_2/canonical_26_2/pages/p00001.apx",
        ):
            self.assertIn(rel, files)

    def test_refuses_original_template_repo_even_with_lock_and_rejects_credentialed_manifest_upstream(self) -> None:
        import json as _json

        # Relative upstream in lock works via _normalize_source (resolved against cwd).
        import os
        rel_upstream = "../template"
        self.write(self.project, {".template-lock.json": _json.dumps({
            "schemaVersion": 1, "upstream": rel_upstream,
            "commit": self.git(self.template, "rev-parse", "HEAD"),
            "templateRef": "main", "files": {"scripts/team.sh": "0" * 64}})})
        self.commit(self.project, "rel upstream")
        prev_cwd = os.getcwd()
        try:
            os.chdir(self.project)
            code, output = self.run_clean()
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(0, code, output)

        # Credentialed manifest upstream when lock omits upstream is rejected.
        manifest = _json.loads((self.project / "template-manifest.json").read_text(encoding="utf-8"))
        manifest["upstream"] = "https://user:secret@example.invalid/repo.git"
        self.write(self.project, {
            "template-manifest.json": _json.dumps(manifest),
            ".template-lock.json": _json.dumps({
                "schemaVersion": 1,
                "commit": self.git(self.template, "rev-parse", "HEAD"),
                "templateRef": "main", "files": {"scripts/team.sh": "0" * 64}}),
        })
        self.commit(self.project, "cred upstream")
        code, output = self.run_clean()
        self.assertEqual(2, code, output)

        # Original template repo (origin == manifest upstream) refused even with lock.
        # An https pair, as production uses: a local path is stored with escaped backslashes in .git/config on
        # Windows. The refusal comes before any fetch, so nothing goes on the network.
        manifest["upstream"] = "https://example.invalid/template.git"
        self.write(self.project, {"template-manifest.json": _json.dumps(manifest)})
        self.commit(self.project, "orig template")
        remotes = self.git(self.project, "remote").split()
        self.git(self.project, "remote", "set-url" if "origin" in remotes else "add", "origin", manifest["upstream"])
        code, output = self.run_clean()
        self.assertEqual(2, code, output)
        self.assertIn("original template", output)


if __name__ == "__main__":
    unittest.main()
