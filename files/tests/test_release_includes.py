"""`@file` in release files: allowed only with SQLCL_RESTRICTED=0, and read, checked and hashed as part of the file."""

from __future__ import annotations

import _test_subprocess_safety  # noqa: F401
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import fake_sqlcl
import test_release as harness

from scripts import release_includes
from scripts.db_targets import Target
from scripts.release_base import ReleaseError
from scripts.sqlcl_session import RESTRICTED_DRIVER_MARKER, run_sqlcl

UNRESTRICTED = {**harness.BASE_ENV, "SQLCL_RESTRICTED": "0"}


class ExpandTests(unittest.TestCase):
    def _expand(self, text: str, files: dict[str, str], rel: str = "01-ddl/001.sql") -> str:
        return release_includes.expand(rel, text, files.get)

    def test_every_spelling_is_replaced_by_the_text_of_the_file(self) -> None:
        files = {"01-ddl/parts/a.sql": "CREATE TABLE a (id NUMBER);\n", "shared/b.sql": "CREATE TABLE b (id NUMBER);"}
        for line in ("@parts/a.sql", "@@parts/a.sql", "@parts/a", "  @parts/a.sql  ", '@"parts/a.sql"', "START parts/a.sql", "sta parts/a", "@parts/a.sql;", "@./parts/a.sql"):
            with self.subTest(line=line):
                out = self._expand(f"PROMPT before\n{line}\nPROMPT after\n", files)
                self.assertEqual(
                    f"PROMPT before\n{release_includes.MARK}01-ddl/parts/a.sql\nCREATE TABLE a (id NUMBER);\nPROMPT after\n", out)
        self.assertIn("CREATE TABLE b", self._expand("@shared/b.sql\nPROMPT x\n", files), "also relative to the release folder")
        self.assertIn("(id NUMBER);\nPROMPT x\n", self._expand("@shared/b.sql\nPROMPT x\n", files), "a missing last line end is added")

    def test_includes_nest_and_are_relative_to_the_including_file(self) -> None:
        files = {"01-ddl/parts/a.sql": "@b.sql\n", "01-ddl/parts/b.sql": "CREATE TABLE b (id NUMBER);\n"}
        self.assertIn("CREATE TABLE b", self._expand("@parts/a.sql\n", files))

    def test_trailing_hyphen_include_gets_blank_line_separator(self) -> None:
        files = {"01-ddl/parts/dash.sql": "PROMPT part 1 -\n"}
        out = self._expand("@parts/dash.sql\nCREATE TABLE t (id NUMBER);\n", files)
        self.assertEqual(
            f"{release_includes.MARK}01-ddl/parts/dash.sql\nPROMPT part 1 -\n\nCREATE TABLE t (id NUMBER);\n",
            out,
        )

    def test_text_that_only_looks_like_an_include_stays(self) -> None:
        for text in ("-- @a.sql\n", "/*\n@a.sql\n*/\n", "PROMPT @a.sql\n", "SELECT 1 FROM t\nSTART WITH id = 1\nCONNECT BY PRIOR id = p;\n",
                     "BEGIN\n  p('\n@a.sql\n');\nEND;\n/\n", "SELECT 1 FROM dual;\n"):
            with self.subTest(text=text):
                self.assertEqual(text, self._expand(text, {"01-ddl/a.sql": "PROMPT included\n"}))

    def test_refused_includes_name_the_line_and_the_reason(self) -> None:
        files = {
            "01-ddl/loop.sql": "@loop.sql\n", "01-ddl/open.sql": "CREATE TABLE a (id NUMBER)\n", "01-ddl/block.sql": "BEGIN NULL; END;\n",
            "01-ddl/bom.sql": "\ufeffPROMPT x\n", "01-ddl/comment.sql": "/* never closed\n",
        }
        for line, reason in (
            ("@missing.sql", "not found"), ("@../other/a.sql", "inside the release folder"), ("@/etc/a.sql", "inside the release folder"),
            ("@C:/a.sql", "inside the release folder"), ("@http://host/a.sql", "inside the release folder"), ("@a\\b.sql", "inside the release folder"),
            ("@.", "not a directory"), ("@./", "not a directory"), ("@parts/", "not a directory"),
            ('@"parts/a.sql', "unterminated quoted"), ("@parts/a.sql\targ", "arguments after the file name"),
            ("@loop.sql", "includes itself"), ("@open.sql", "not terminated"), ("@block.sql", "not terminated"), ("@bom.sql", "byte order mark"),
            ("@a.sql one two", "arguments"), ("@", "names no file"), ("@comment.sql", "never closed"),
        ):
            with self.subTest(line=line), self.assertRaisesRegex(ReleaseError, reason) as caught:
                self._expand(f"PROMPT x\n{line}\n", files)
            self.assertIn("01-ddl/", str(caught.exception))
        self.assertIn("01-ddl/001.sql line 2", self._message("PROMPT x\n@missing.sql\n", files))

    def _message(self, text: str, files: dict[str, str]) -> str:
        with self.assertRaises(ReleaseError) as caught:
            self._expand(text, files)
        return str(caught.exception)


class RestrictionTests(unittest.TestCase):
    def test_the_setting_decides_whether_sqlcl_gets_the_restriction(self) -> None:
        for value, restricted in ((None, True), ("1", True), ("0", False)):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                bin_dir = fake_sqlcl.install(root / "bin", 'printf "%s\\n" "$@"\n')
                driver = root / "run" / "driver.sql"
                driver.parent.mkdir()
                driver.write_text(RESTRICTED_DRIVER_MARKER + "\nEXIT\n", encoding="utf-8")
                extra = {} if value is None else {"SQLCL_RESTRICTED": value}
                output = run_sqlcl(Target("dev", "conn", "A", "A", ""), driver, driver.parent,
                                   environment=fake_sqlcl.environment(bin_dir, SQLCL_PERSISTENT_SESSIONS="0", **extra)).output
                self.assertEqual(restricted, "-R" in output.split())


class ReleaseIncludeTests(unittest.TestCase):
    """The harness of test_release, without running its tests again."""

    setUp = harness.ReleaseBundleTests.setUp
    _env = harness.ReleaseBundleTests._env
    _write_state = harness.ReleaseBundleTests._write_state
    _read_state = harness.ReleaseBundleTests._read_state
    _run_cli = harness.ReleaseBundleTests._run_cli

    def _bundle(self, slug: str = "inc-rel") -> Path:
        self.assertEqual(self._run_cli(["new", slug, *harness.NEW_ARGS])[0], 0)
        bundle = self.root / "releases" / slug
        manifest = json.loads((bundle / "release.json").read_text(encoding="utf-8"))
        manifest["ddl"] = [{"schema": "APP_CODE", "file": "01-ddl/001.sql"}]
        manifest["schemas"] = ["APP_CODE"]
        (bundle / "release.json").write_text(json.dumps(manifest), encoding="utf-8", newline="\n")
        (bundle / "01-ddl" / "parts").mkdir()
        (bundle / "01-ddl" / "001.sql").write_text("@parts/a.sql\n", encoding="utf-8", newline="\n")
        self._part(bundle, "CREATE TABLE inc_a (id NUMBER);\n")
        return bundle

    def _part(self, bundle: Path, text: str) -> None:
        (bundle / "01-ddl" / "parts" / "a.sql").write_text(text, encoding="utf-8", newline="\n")

    RUN = ("run", "inc-rel", "--env", "staging", "--confirm-target", "STAGEDB_UNQ", "--skip-backup")

    def test_restricted_mode_refuses_the_include_and_names_the_setting(self) -> None:
        self._bundle()
        for environ in (None, {**harness.BASE_ENV, "SQLCL_RESTRICTED": "1"}):
            code, _, err = self._run_cli(["check", "inc-rel", "--env", "staging"], environ=environ)
            self.assertEqual(code, 1)
            self.assertIn("01-ddl/001.sql line 1: nested SQLcl script-loading directive", err)
            self.assertIn("SQLCL_RESTRICTED=0", err)

    def test_unrestricted_run_applies_the_included_text_and_says_so(self) -> None:
        self._bundle()
        code, out, err = self._run_cli(list(self.RUN), environ=UNRESTRICTED)
        self.assertEqual(code, 0, out + err)
        self.assertIn("SQLCL_RESTRICTED=0", out)
        applied = [call["driver"] for call in self._read_state()["calls"] if "PROMPT RELEASE_STEP_START" in call["driver"]]
        self.assertEqual(1, len(applied))
        self.assertIn("CREATE TABLE inc_a (id NUMBER);", applied[0])
        self.assertNotIn("\n@parts", applied[0])

    def test_a_changed_include_changes_the_step(self) -> None:
        bundle = self._bundle()
        self.assertEqual(self._run_cli(list(self.RUN), environ=UNRESTRICTED)[0], 0)
        first = json.loads((bundle / "state" / "staging.json").read_text(encoding="utf-8"))["steps"]["01-ddl/001.sql"]["sha256"]
        self._part(bundle, "CREATE TABLE inc_b (id NUMBER);\n")
        code, out, err = self._run_cli(["status", "inc-rel", "--format", "json"], environ=UNRESTRICTED)
        self.assertEqual(code, 0, out + err)
        code, out, err = self._run_cli(list(self.RUN), environ=UNRESTRICTED)
        self.assertNotIn("skip     01-ddl/001.sql", out)
        second = json.loads((bundle / "state" / "staging.json").read_text(encoding="utf-8"))["steps"]["01-ddl/001.sql"]["sha256"]
        self.assertTrue(first != second or code != 0, "the changed include may not pass as unchanged")

    def test_the_rules_for_release_files_hold_for_included_text(self) -> None:
        bundle = self._bundle()
        for text, reason in (("HOST ls\n", "is not allowed in a release bundle"), ("CONNECT a/b@c\n", "CONNECT"), ("SPOOL x\n", "is not allowed"),
                             ("CREATE TABLE a (id NUMBER)\n", "not terminated"), ("@missing.sql\n", "not found")):
            with self.subTest(text=text):
                self._part(bundle, text)
                code, _, err = self._run_cli(["check", "inc-rel", "--env", "staging"], environ=UNRESTRICTED)
                self.assertEqual(code, 1)
                self.assertRegex(err, reason)

    @unittest.skipIf(harness.os.name == "nt", "symbolic links need a privilege on Windows")
    def test_a_symbolic_link_is_refused(self) -> None:
        bundle = self._bundle()
        outside = self.root / "outside.sql"
        outside.write_text("CREATE TABLE x (id NUMBER);\n", encoding="utf-8")
        (bundle / "01-ddl" / "parts" / "a.sql").unlink()
        (bundle / "01-ddl" / "parts" / "a.sql").symlink_to(outside)
        code, _, err = self._run_cli(["check", "inc-rel", "--env", "staging"], environ=UNRESTRICTED)
        self.assertEqual(code, 1)
        self.assertIn("not found", err)

    def test_production_reads_the_include_from_the_release_commit(self) -> None:
        from scripts import release_git

        bundle = self._bundle()
        git = lambda *args: subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True, stdin=subprocess.DEVNULL, text=True, encoding="utf-8").stdout.strip()  # noqa: E731
        git("init", "-q")
        git("config", "user.name", "t")
        git("config", "user.email", "t@example.invalid")
        git("config", "commit.gpgsign", "false")
        (bundle / "01-ddl" / "parts" / "a.sql").rename(bundle / "01-ddl" / "parts" / "kept.sql")
        git("add", "releases")
        git("commit", "-q", "-m", "without the include")
        self._part(bundle, "CREATE TABLE inc_a (id NUMBER);\n")
        *_, texts = release_git._load_pinned_prod_bundle(self.root, bundle, "inc-rel", git("rev-parse", "HEAD"))
        self.assertEqual("@parts/a.sql\n", texts["01-ddl/001.sql"], "a file that is only on disk is not part of the release")
        git("add", "releases")
        git("commit", "-q", "-m", "with the include")
        self._part(bundle, "CREATE TABLE edited_later (id NUMBER);\n")
        *_, texts = release_git._load_pinned_prod_bundle(self.root, bundle, "inc-rel", git("rev-parse", "HEAD"))
        self.assertIn("CREATE TABLE inc_a", texts["01-ddl/001.sql"])

    def test_sta_and_star_directives_report_include_errors(self) -> None:
        from scripts import release_manifest

        for keyword in ("sta", "star"):
            with self.subTest(keyword=keyword):
                first, _ = release_manifest._scan_sql_text(f"{keyword} missing.sql\n")
                self.assertIsNotNone(first)
                self.assertEqual(first[0], 1)


if __name__ == "__main__":
    unittest.main()
