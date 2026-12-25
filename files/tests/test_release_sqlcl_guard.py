"""Release bundle files may not leave the confirmed session, hide an error or write from 04-verify."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _test_subprocess_safety  # noqa: F401
from fake_sqlcl import environment as fake_environment, install

from scripts import release
from scripts import release_session
from scripts import sqlcl_session
from scripts.db_targets import Target
from scripts.release_drivers import (
    _render_apply_driver, _render_batch_apply_driver, _render_before_invalids_driver, _render_verify_driver,
)
from scripts.sqlcl_session import RESTRICTED_DRIVER_MARKER, run_sqlcl


def _step(section: str, name: str = "f", object_type: str | None = None) -> release.BundleStep:
    subdir = dict(release.SECTION_DIRS)[section]
    return release.BundleStep(
        section=section, schema="APP", rel_file=f"{subdir}/{name}.sql", path=Path(f"{name}.sql"),
        object_type=object_type, object_name="OBJ" if object_type else None, mode="replace" if object_type else None,
    )


def _check(section: str, sql: str, object_type: str | None = None) -> None:
    step = _step(section, "f", object_type)
    release._check_bundle_contents([step], [], step_texts={step.rel_file: sql})


class ForbiddenCommandTests(unittest.TestCase):
    REFUSED = {
        "host": "HOST touch /tmp/x\n",
        "host_abbreviated": "hos touch /tmp/x\n",
        "bang": "!touch /tmp/x\n",
        "dollar": "$ dir\n",
        "connect": "CONNECT -name prod_alias\nDROP TABLE t;\n",
        "conn": "conn a/b@c\n",
        "disconnect": "DISCONNECT\n",
        "exit": "EXIT SUCCESS\nDROP TABLE t;\n",
        "quit": "quit\n",
        "spool": "SPOOL out.txt\n",
        "script": "SCRIPT x.js\n",
        "alias": "ALIAS x=host ls;\n",
        "exec": "EXEC pkg.run\n",
        "whenever_continue": "WHENEVER SQLERROR CONTINUE\nDROP TABLE t;\n",
        "whenever_oserror_continue": "whenever oserror continue none\n",
        "whenever_exit_success": "WHENEVER SQLERROR EXIT SUCCESS\n",
        "set_terminator": "SET SQLTERMINATOR OFF\n",
        "set_prefix": "set sqlprefix $\n",
        "set_blank_lines_off": "SET SQLBLANKLINES OFF\nSELECT 1\n\nHOST ls\n",
        "set_define_on": "SET DEFINE ON\n",
        "set_two_options": "SET ECHO ON SQLTERMINATOR OFF\n",
        # SQLcl runs what follows a ';' on the same line as a new command.
        "same_line_after_semicolon": "SELECT 1 FROM dual; HOST ls\n",
        "same_line_no_space": "GRANT SELECT ON t TO u;host ls\n",
        "after_block_comment": "/* note */ HOST ls\n",
        "after_multiline_comment": "/*\n x\n*/\nHOST ls\n",
        # A quote inside a command line must not hide the next line.
        "after_prompt_apostrophe": "PROMPT it's here\nHOST ls\n",
        "after_rem_apostrophe": "REM it's here\nHOST ls\n",
        "after_dot_line": "SELECT 1\n.\nHOST ls\n",
        "after_plsql_dot_line": "BEGIN\n  NULL;\nEND;\n.\nHOST ls\n",
        "after_view": "CREATE OR REPLACE VIEW v AS SELECT 1 x FROM dual;\nHOST ls\n",
        # SQLcl ends these at ';' although they name a PL/SQL unit.
        "after_force_procedure": "CREATE OR REPLACE FORCE PROCEDURE p x;\nHOST ls\n",
        "after_slash": "BEGIN NULL; END;\n  /  \nHOST ls\n",
        "sqlprefix_line": "BEGIN\n#HOST ls\n  NULL;\nEND;\n/\n",
        "ambiguous_q_quote": "SELECT xq'[ ' ]'; HOST ls\n",
        # A command line ending in '-' takes the next line with it, so what follows starts a new command.
        "after_continued_prompt": "PROMPT -\nCREATE TYPE t AS OBJECT (x NUMBER);\nHOST ls\n",
        "continued_set": "SET ECHO ON -\nSQLTERMINATOR OFF\n",
        "after_continued_dash_line": "/* c */ -\nBEGIN NULL; END;\nHOST ls\n",
        # Only the line a '-' points at joins the command, even when the command itself ends in '--'.
        "after_continued_rem": "REM a --\n\nHOST ls\n",
        # SQLcl reads a keyword glued to what follows it as a command line, so the next line is a command again.
        "after_glued_commit": "COMMIT/* c */ x\nHOST ls\n",
        "after_glued_begin": "BEGIN/* c */\nHOST ls\n",
        "after_glued_select": "SELECT(1) FROM dual\nHOST ls\n",
        "unterminated_string": "SELECT 'x FROM dual;\n",
        "unterminated_comment": "SELECT 1 FROM dual; /* open\n",
    }

    ACCEPTED = {
        "header": "SET DEFINE OFF\nSET SERVEROUTPUT ON SIZE UNLIMITED\nWHENEVER SQLERROR EXIT FAILURE ROLLBACK\n",
        "settings": "set sqlblanklines on\nset echo off\nSET FEEDBACK 1\nset pagesize 0;\nSET ENCODING UTF-8\nSHOW ERRORS\nsho err\n",
        "text": "PROMPT it's fine; HOST is only text\nREM CONNECT\n-- HOST ls\n/* EXIT */\n",
        "ddl": "CREATE TABLE t (host VARCHAR2(10), spool NUMBER);\nCOMMENT ON TABLE t IS 'a; HOST b';\n",
        "sql_lines": "UPDATE t\nSET host = 'x',\n    spool = 1\nWHERE connect_id != 2;\n",
        "hierarchy": "SELECT 1 FROM dual\nCONNECT BY LEVEL < 3;\n",
        "plsql": "DECLARE\n  host NUMBER;\nBEGIN\n  LOOP\n    host := 1;\n    EXIT;\n  END LOOP;\n$IF TRUE $THEN\n  NULL;\n$END\nEND;\n/\n",
        "unit": "CREATE OR REPLACE EDITIONABLE PACKAGE BODY \"APP\".\"P\" AS\n  host NUMBER;\nEND;\n/\nGRANT EXECUTE ON p TO r;\n",
        "types": "CREATE OR REPLACE TYPE t AS OBJECT (id NUMBER);\n/\n",
        "block_then_sql": "BEGIN NULL; END;\n/\nCOMMIT;\nSET TRANSACTION READ ONLY;\n",
        "with_function": "WITH FUNCTION f RETURN NUMBER IS BEGIN RETURN 1; END;\nSELECT f FROM dual\n/\n",
        "q_quotes": "INSERT INTO t VALUES (q'[a;\nHOST b']', nq'{;}');\n",
        "smtp": "DECLARE\n  conn utl_smtp.connection;\nBEGIN\n  conn := utl_smtp.open_connection('h');\nEND;\n/\n",
        "connect_by_split": "SELECT 1 FROM dual\nCONNECT\nBY LEVEL < 3;\n",
        "script_column": "CREATE TABLE t (\n  script VARCHAR2(10),\n  id NUMBER\n);\n",
    }

    def test_commands_that_leave_the_session_or_hide_errors_are_refused(self) -> None:
        for section in ("ddl", "ords", "verify"):
            for name, sql in self.REFUSED.items():
                with self.subTest(section=section, refused=name), self.assertRaises(release.ReleaseError):
                    _check(section, sql)

    def test_a_code_file_cannot_reconnect_after_its_slash(self) -> None:
        with self.assertRaises(release.ReleaseError) as caught:
            _check("code", "CREATE PROCEDURE p AS BEGIN NULL; END;\n/\nCONNECT -name prod;\n", "PROCEDURE")
        self.assertIn("02-code/f.sql line 3", str(caught.exception))
        self.assertIn("CONNECT", str(caught.exception))

    def test_connect_and_script_are_refused_wherever_the_line_is(self) -> None:
        """These two are not stopped by SQLcl's restricted mode, so they do not depend on how the file is split."""
        for sql in (
            "BEGIN\n  NULL;\nconnect -name prod\nEND;\n/\n",
            "SELECT 1\nCONNECT scott/tiger@db\nFROM dual;\n",
            "BEGIN NULL; END;\n/\n/* c */ conn / as sysdba\n",
            "BEGIN\n  NULL; connect user@db\nEND;\n/\n",
            "BEGIN\nscript\nEND;\n/\n",
            "BEGIN\n  script helper.js\nEND;\n/\n",
        ):
            with self.subTest(sql=sql), self.assertRaises(release.ReleaseError):
                _check("ords", sql)

    def test_a_file_cannot_write_the_runner_markers(self) -> None:
        """An early end marker would let --resume skip a file whose later statement failed."""
        for sql in (
            "PROMPT RELEASE_STEP_END:01-ddl/f.sql\nCREATE TABLE bad (x BADTYPE);\n",
            "PROMPT RELEASE_STEP_START:01-ddl/other.sql\n",
            "BEGIN\n  DBMS_OUTPUT.PUT_LINE('RELEASE_VERIFY_END:04-verify/f.sql');\nEND;\n/\n",
            "PROMPT RELEASE_VERIFY_OK\n",
            "PROMPT RELEASE_BATCH_APPLIED\n",
        ):
            with self.subTest(sql=sql), self.assertRaises(release.ReleaseError) as caught:
                _check("ddl", sql)
            self.assertIn("runner", str(caught.exception))
        _check("ddl", "CREATE TABLE release_step_log (release_verify_ok_count NUMBER);\n")

    def test_the_connect_refusal_says_it_also_covers_strings_and_shows_the_line(self) -> None:
        with self.assertRaises(release.ReleaseError) as caught:
            _check("ddl", "INSERT INTO docs VALUES ('first\r\nconnect a/b@c now');\r\n")
        message = str(caught.exception)
        self.assertIn("01-ddl/f.sql line 2: 'connect a/b@c now');'", message)
        self.assertIn("even inside a string or comment", message)

    def test_ordinary_release_sql_is_accepted(self) -> None:
        for name, sql in self.ACCEPTED.items():
            with self.subTest(accepted=name):
                _check("ddl", sql)


class VerifyIsReadOnlyTests(unittest.TestCase):
    def test_statements_that_write_or_end_the_read_only_transaction_are_refused(self) -> None:
        for sql in (
            "COMMIT;\n", "ROLLBACK;\n", "INSERT INTO t VALUES (1);\n", "UPDATE t SET a = 1;\n", "DELETE FROM t;\n",
            "CREATE TABLE t (x NUMBER);\n", "ALTER SESSION SET nls_language = 'ENGLISH';\n", "GRANT SELECT ON t TO u;\n",
            "SET TRANSACTION READ WRITE;\n", "CALL pkg.run();\n",
            "BEGIN\n  COMMIT;\n  DELETE FROM t;\nEND;\n/\n", "DECLARE\nBEGIN\n  ROLLBACK;\nEND;\n/\n",
        ):
            with self.subTest(sql=sql), self.assertRaises(release.ReleaseError) as caught:
                _check("verify", sql)
            self.assertIn("04-verify", str(caught.exception))

    def test_queries_and_assertion_blocks_are_accepted(self) -> None:
        _check("verify", "SELECT COUNT(*) FROM t;\nWITH a AS (SELECT 1 x FROM dual) SELECT x FROM a;\n(SELECT 1 FROM dual);\n")
        _check("verify", "DECLARE\n  n NUMBER;\nBEGIN\n  SELECT COUNT(*) INTO n FROM t;\n  IF n = 0 THEN\n"
                         "    RAISE_APPLICATION_ERROR(-20001, 'commit missing');\n  END IF;\nEND;\n/\n")
        _check("verify", "WHENEVER SQLERROR EXIT FAILURE ROLLBACK\nSET SERVEROUTPUT ON\nSELECT 1 FROM dual\n/\n")

    def test_dynamic_sql_that_is_not_a_query_is_refused(self) -> None:
        """Neither the read-only transaction nor DISABLE COMMIT stops dynamic COMMIT or DDL in a block."""
        for body in (
            "EXECUTE IMMEDIATE 'COMMIT';", "EXECUTE IMMEDIATE 'COM' || 'MIT';", "EXECUTE IMMEDIATE v_sql;",
            "EXECUTE IMMEDIATE 'CREATE TABLE x (a NUMBER)';", "execute immediate q'[DELETE FROM t]';",
            "EXECUTE IMMEDIATE\n  'BEGIN NULL; END;';", "n := DBMS_SQL.EXECUTE(c);", "n := dbms_sql . execute_and_fetch(c);",
            "DBMS_UTILITY.EXEC_DDL_STATEMENT('DROP TABLE t');",
        ):
            with self.subTest(body=body), self.assertRaises(release.ReleaseError) as caught:
                _check("verify", f"BEGIN\n  {body}\nEND;\n/\n")
            self.assertIn("04-verify", str(caught.exception))

    def test_quoted_names_and_dbms_transaction_do_not_get_through(self) -> None:
        for body in (
            'n := "DBMS_SQL"."EXECUTE"(c);', 'n := DBMS_SQL."EXECUTE_AND_FETCH"(c);',
            'n := "SYS"."DBMS_SQL".execute(c);', "DBMS_UTILITY.\"EXEC_DDL_STATEMENT\"('DROP TABLE t');",
            "DBMS_TRANSACTION.COMMIT;", "sys.dbms_transaction . rollback;", '"DBMS_TRANSACTION"."COMMIT_FORCE"(x);',
        ):
            with self.subTest(body=body), self.assertRaises(release.ReleaseError) as caught:
                _check("verify", f"BEGIN\n  {body}\nEND;\n/\n")
            self.assertIn("04-verify", str(caught.exception))

    def test_other_quoted_names_stay_masked(self) -> None:
        """A quoted column or alias that spells a keyword is not that keyword."""
        _check("verify", 'DECLARE n NUMBER;\nBEGIN\n  SELECT "COMMIT", "dbms_sql".execute_count INTO n, n FROM t "dbms_sql";\nEND;\n/\n')

    def test_dynamic_queries_and_parsing_stay_allowed(self) -> None:
        for body in (
            "EXECUTE IMMEDIATE 'select count(*) from ' || r.table_name INTO n;",
            "EXECUTE IMMEDIATE\n  'SELECT COUNT(*) FROM dual' INTO n;", "execute immediate q'[WITH a AS (SELECT 1 x FROM dual) SELECT x FROM a]' into n;",
            "EXECUTE IMMEDIATE ('SELECT 1 FROM dual') INTO n;", "DBMS_SQL.PARSE(c, p_source, DBMS_SQL.NATIVE);",
            "n := 0; -- EXECUTE IMMEDIATE 'COMMIT'",
        ):
            with self.subTest(body=body):
                _check("verify", f"DECLARE n NUMBER; c INTEGER;\nBEGIN\n  {body}\nEND;\n/\n")
        # Only 04-verify is read-only.
        _check("ddl", "BEGIN\n  EXECUTE IMMEDIATE 'CREATE TABLE x (a NUMBER)';\nEND;\n/\n")

    def test_the_verify_session_also_blocks_commit_in_plsql(self) -> None:
        target = Target("dev", "c", "APP", "APP", "development")
        driver = _render_verify_driver(target, [])
        disable = driver.index("ALTER SESSION DISABLE COMMIT IN PROCEDURE;")
        self.assertLess(disable, driver.index("SET TRANSACTION READ ONLY;"))


class RestrictedSessionTests(unittest.TestCase):
    """SQLcl itself refuses HOST, SPOOL and nested scripts while a release file runs (-R 3)."""

    TARGET = Target("dev", "alias", "APP", "APP", "development")

    def test_every_driver_that_holds_bundle_sql_asks_for_restricted_mode(self) -> None:
        step = _step("ddl", "001")
        texts = {step.rel_file: "CREATE TABLE t (id NUMBER);\n"}
        drivers = (
            _render_apply_driver(self.TARGET, [step], patch_sources={}, step_texts=texts),
            _render_batch_apply_driver(self.TARGET, [step], patch_sources={}, step_texts=texts),
            _render_verify_driver(self.TARGET, []),
        )
        for driver in drivers:
            self.assertEqual(driver.splitlines()[0], RESTRICTED_DRIVER_MARKER)
        self.assertNotIn(RESTRICTED_DRIVER_MARKER, _render_before_invalids_driver(self.TARGET))

    def _arguments(self, driver_text: str) -> list[str]:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            echo = root / "echo.py"
            echo.write_text("import sys\nprint('ARGS ' + '|'.join(sys.argv[1:]))\n", encoding="utf-8")
            binary = install(root / "bin", f'exec "{Path(sys.executable).as_posix()}" "{echo.as_posix()}" "$@"\n')
            run_dir = root / "run"
            run_dir.mkdir()
            driver = run_dir / "driver.sql"
            driver.write_text(driver_text, encoding="utf-8", newline="\n")
            with mock.patch.dict(os.environ, fake_environment(binary)):
                output = run_sqlcl(self.TARGET, driver, run_dir, phase="apply").output
        return next(line for line in output.splitlines() if line.startswith("ARGS "))[5:].split("|")

    def test_the_identity_is_checked_again_after_every_file(self) -> None:
        """-R 3 still allows CONNECT, so a switch of database or user fails the run before the next file."""
        steps = [_step("ddl", "001"), _step("ddl", "002")]
        texts = {step.rel_file: "CREATE TABLE t (id NUMBER);\n" for step in steps}
        driver = _render_apply_driver(
            self.TARGET, steps, confirm_target="DEVDB", preflight_con_name="PDB1", patch_sources={}, step_texts=texts
        )
        for step in steps:
            part = driver.split(f"PROMPT RELEASE_STEP_START:{step.rel_file}")[1].split(
                f"PROMPT RELEASE_STEP_END:{step.rel_file}")[0]
            for needle in ("DB_UNIQUE_NAME", "CON_NAME", "Target USER mismatch"):
                self.assertIn(needle, part)
            self.assertNotIn("CURRENT_SCHEMA mismatch", part)
            self.assertLess(part.index("Target USER mismatch"), part.index("COMMIT;"))

    def test_a_file_that_ends_in_a_continuation_cannot_swallow_the_runner_lines(self) -> None:
        """SQLcl joins the next line to a command line that ends with '-', also across the end of the file."""
        for section, render in (("ddl", _render_apply_driver), ("verify", _render_verify_driver)):
            step = _step(section, "001")
            texts = {step.rel_file: "SELECT 1 FROM dual;\nPROMPT done -\n"}
            _check(section, texts[step.rel_file])
            keywords = {"patch_sources": {}} if section == "ddl" else {}
            driver = render(self.TARGET, [step], step_texts=texts, **keywords)
            with self.subTest(section=section):
                self.assertIn("\nPROMPT done -\n\n", driver)

    # -R 4 also stops SQLcl from reading the saved password, so a session could not even connect.
    def test_a_marked_driver_runs_with_restriction_level_3(self) -> None:
        arguments = self._arguments(RESTRICTED_DRIVER_MARKER + "\nEXIT\n")
        self.assertEqual(arguments[arguments.index("-R") + 1], "3")

    def test_a_restricted_driver_never_goes_to_a_pooled_session(self) -> None:
        """A pooled SQLcl is started without -R 3."""
        pool = mock.Mock()
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(sqlcl_session, "_active_pool", pool):
            driver = Path(temporary) / "driver.sql"
            driver.write_text(f"{RESTRICTED_DRIVER_MARKER}\n{sqlcl_session.driver_epilogue(True)}\n", encoding="utf-8")
            result = sqlcl_session._run_pooled(
                self.TARGET, driver, Path(temporary), phase="apply", timeout_seconds=1, environment={},
                output_limit_bytes=None, cancel_event=None, deadline=0.0, telemetry={},
            )
        self.assertIsNone(result)
        pool.run_driver.assert_not_called()

    def test_other_drivers_run_unrestricted(self) -> None:
        self.assertNotIn("-R", self._arguments("EXIT\n-- " + RESTRICTED_DRIVER_MARKER + "\n"))


class FinishedStepTests(unittest.TestCase):
    """A step whose own output holds an error did not finish, even when its end marker was printed."""

    def _run(self, output: str) -> tuple[set[str], str]:
        steps = [_step("ddl", "001"), _step("ddl", "002")]
        failure = release.ReleaseError("session failed")
        failure.__cause__ = type("Cause", (Exception,), {"output": output})()
        finished: set[str] = set()
        printed = io.StringIO()
        with tempfile.TemporaryDirectory() as run_dir, \
                mock.patch.object(release_session, "_run_driver", side_effect=failure), \
                contextlib.redirect_stdout(printed), self.assertRaises(release.ReleaseError):
            release_session._run_marked_session(
                lambda *a, **k: None, Target("dev", "c", "APP", "APP", "development"), Path(run_dir), "d.sql", "",
                phase="apply", environ=None, session_steps=steps,
                positions={s.rel_file: i for i, s in enumerate(steps, 1)}, total=2, finished=finished,
            )
        return finished, printed.getvalue()

    def test_an_error_between_the_markers_keeps_the_step_unfinished(self) -> None:
        finished, printed = self._run(
            "RELEASE_STEP_START:01-ddl/001.sql\nRELEASE_STEP_END:01-ddl/001.sql\n"
            "RELEASE_STEP_START:01-ddl/002.sql\nError starting at line : 3\nORA-00902: invalid datatype\n"
            "RELEASE_STEP_END:01-ddl/002.sql\n"
        )
        self.assertEqual(finished, {"01-ddl/001.sql"})
        self.assertIn("FAILED   01-ddl/002.sql", printed)

    def test_a_client_error_counts_as_an_error(self) -> None:
        finished, _ = self._run(
            "RELEASE_STEP_START:01-ddl/001.sql\nSP2-0042: unknown command\nRELEASE_STEP_END:01-ddl/001.sql\n"
        )
        self.assertEqual(finished, set())

    def test_drivers_restore_termout_echo_and_serveroutput_before_markers(self) -> None:
        from scripts import release_base, release_drivers
        from scripts.db_targets import Target

        target = Target("staging", "STG_CONN", "APP", "APP", "staging")
        with tempfile.TemporaryDirectory() as tmp:
            step_path = Path(tmp) / "001.sql"
            step_path.write_text("SET TERMOUT OFF\nSET SERVEROUTPUT OFF\nCREATE TABLE t (id NUMBER);\n", encoding="utf-8")
            step = release_base.BundleStep("ddl", "APP", "01-ddl/001.sql", step_path)
            batch_sql = release_drivers._render_batch_apply_driver(target, [step])
            self.assertIn("SET TERMOUT ON\nSET ECHO OFF\nPROMPT RELEASE_STEP_END:01-ddl/001.sql", batch_sql)
            self.assertIn("SET TERMOUT ON\nSET ECHO OFF\nPROMPT RELEASE_BATCH_APPLIED", batch_sql)
            post_sql = "\n".join(release_drivers._post_apply_lines(target, []))
            self.assertIn("SET TERMOUT ON\nSET ECHO OFF\nSET FEEDBACK OFF\nSET SERVEROUTPUT ON SIZE UNLIMITED", post_sql)
            vpath = Path(tmp) / "v.sql"
            vpath.write_text("SET TERMOUT OFF\nSELECT 1 FROM DUAL;\n", encoding="utf-8")
            vstep = release_base.BundleStep("verify", "APP", "04-verify/v.sql", vpath)
            verify_sql = release_drivers._render_verify_driver(target, [vstep])
            self.assertIn("SET TERMOUT ON\nSET ECHO OFF\nPROMPT RELEASE_VERIFY_END:04-verify/v.sql", verify_sql)
            self.assertIn("SET TERMOUT ON\nSET ECHO OFF\nPROMPT RELEASE_VERIFY_OK", verify_sql)

    def test_patch_base_guard_uses_length2_for_clob_slicing(self) -> None:
        from scripts import release_base, release_drivers
        from scripts.db_targets import Target

        target = Target("staging", "STG_CONN", "APP", "APP", "staging")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "p.sql"
            p.write_text("CREATE OR REPLACE PROCEDURE p AS BEGIN NULL; END;\n/\n", encoding="utf-8")
            step = release_base.BundleStep("code", "APP", "02-code/p.sql", p, "PROCEDURE", "P", "patch")
            guard = "\n".join(release_drivers._patch_base_guard_lines(target, step, "CREATE OR REPLACE PROCEDURE p AS BEGIN NULL; END;\n"))
            self.assertIn("DBMS_LOB.SUBSTR(l_raw, LEAST(8000, l_len - l_off), l_pos + l_off);", guard)
            self.assertIn("LENGTH2(l_chunk)", guard)
            self.assertNotIn("LENGTH(l_chunk)", guard)
            self.assertNotIn("SUBSTR(l_chunk, 1, l_take)", guard)
            self.assertNotIn("l_take", guard)


class ShortStartDirectiveTests(unittest.TestCase):
    """STA and STAR are commands only where SQLcl starts a new command; inside a statement they are names."""

    NAMES = (
        "CREATE TABLE t (\n  id NUMBER,\n  star NUMBER(1)\n);\n",
        "CREATE TABLE t (\r\n  id NUMBER,\r\n  sta VARCHAR2(10),\r\n  star NUMBER\r\n);\r\n",
        "SELECT id,\n  star rating\nFROM t;\n",
        "BEGIN\n  UPDATE t SET\n  star = 1;\nEND;\n/\n",
        "DECLARE\n  sta NUMBER;\nBEGIN\n  sta := 1;\nEND;\n/\n",
    )
    COMMANDS = (
        "star file.sql\n",
        "sta file.sql\n",
        "  STAR file.sql\n",
        "CREATE TABLE t (id NUMBER);\nstar file.sql\n",
        "BEGIN NULL; END;\n/\nsta file.sql\n",
        "-- note\n/* note */\nsta file.sql\n",
        "CREATE TABLE t (id NUMBER);\nstart file.sql\n",
    )

    def test_column_and_variable_names_are_accepted(self) -> None:
        for includes_allowed in (False, True):
            for sql in self.NAMES:
                with self.subTest(sql=sql, includes_allowed=includes_allowed):
                    step = _step("ddl")
                    release._check_bundle_contents(
                        [step], [], step_texts={step.rel_file: sql}, includes_allowed=includes_allowed)

    def test_short_script_commands_are_still_refused(self) -> None:
        for includes_allowed in (False, True):
            for sql in self.COMMANDS:
                with self.subTest(sql=sql, includes_allowed=includes_allowed):
                    step = _step("ddl")
                    with self.assertRaises(release.ReleaseError) as caught:
                        release._check_bundle_contents(
                            [step], [], step_texts={step.rel_file: sql}, includes_allowed=includes_allowed)
                    self.assertIn("cannot be included" if includes_allowed else "nested SQLcl", str(caught.exception))

    def test_a_file_the_splitter_cannot_read_is_refused_under_its_own_name(self) -> None:
        from scripts.release_manifest import _scan_sql_text

        sql = "CREATE TABLE t (\n  star NUMBER,\n@x\n);\n"
        _scan_sql_text(sql)
        step = _step("ddl")
        for includes_allowed in (False, True):
            with self.subTest(includes_allowed=includes_allowed), self.assertRaises(release.ReleaseError) as caught:
                release._check_bundle_contents(
                    [step], [], step_texts={step.rel_file: sql}, includes_allowed=includes_allowed)
            self.assertIn(step.rel_file, str(caught.exception))
            self.assertNotIn("release file line", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
