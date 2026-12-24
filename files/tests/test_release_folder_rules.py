"""Offline tests for the release folder rules: needs, environments, features, acceptsChanges and `release new`.

Uses the fake SQLcl of test_release.py and the bundle helpers of test_release_supersede_order.py; no live database.
"""

from __future__ import annotations

import contextlib
import io
import os
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import _test_subprocess_safety  # noqa: F401
import fake_sqlcl
import test_release as tr
import test_release_supersede_order as so

from scripts import release, release_fields, release_needs
from scripts.db_targets import Target

COLUMN_NEED = {"type": "column", "schema": "APP_CODE", "table": "ORDERS", "column": "PAYMENT_METHOD"}
OBJECT_NEED = {"type": "object", "schema": "APP_CODE", "objectType": "TABLE", "name": "ORDERS"}
ROUTINE_NEED = {"type": "routine", "schema": "APP_CODE", "package": "PAY_PKG", "name": "CAPTURE"}
QUERY_NEED = {
    "type": "query", "schema": "APP_CODE", "sql": "SELECT 1 FROM orders o WHERE o.status = 'PAID'",
    "message": "at least one paid order",
}
ALL_PRESENT = [
    "column APP_CODE.ORDERS.PAYMENT_METHOD", "object APP_CODE.ORDERS (TABLE)", "routine APP_CODE.PAY_PKG.CAPTURE",
    "query at least one paid order",
]
WRITE_MARKERS = ("PROMPT RELEASE_STEP_START", "RELEASE_BEFORE_INVALID_BEGIN", "RELEASE_BATCH_APPLIED")


class _RulesCase(unittest.TestCase):
    """The bundle helpers of the supersede tests, borrowed without re-running those tests."""

    setUp = so.SupersedeOrderTests.setUp
    _read_state = so.SupersedeOrderTests._read_state
    _write_state = so.SupersedeOrderTests._write_state
    _reset_calls = so.SupersedeOrderTests._reset_calls
    _run_cli = so.SupersedeOrderTests._run_cli
    _json = so.SupersedeOrderTests._json
    _bundle = so.SupersedeOrderTests._bundle
    _manifest = so.SupersedeOrderTests._manifest
    _save_manifest = so.SupersedeOrderTests._save_manifest
    _set_link = so.SupersedeOrderTests._set_link
    _run_dev = so.SupersedeOrderTests._run_dev
    _run_staging = so.SupersedeOrderTests._run_staging

    def _set(self, slug: str, **fields: Any) -> None:
        self._save_manifest(slug, {**self._manifest(slug), **fields})

    def _ddl(self, slug: str, files: dict[str, str]) -> None:
        for name, text in files.items():
            (self.root / "releases" / slug / "01-ddl" / name).write_text(text, encoding="utf-8", newline="\n")
        self._set(slug, ddl=[{"schema": "APP_CODE", "file": f"01-ddl/{name}"} for name in files])

    def _env_state(self, env: str, **fields: Any) -> None:
        state = self._read_state()
        state["envs"][env].update(fields)
        self._write_state(state)

    def _drivers(self) -> list[str]:
        return [call["driver"] for call in self._read_state().get("calls", [])]

    def _link(self, older: str, older_file: str, newer: str, newer_file: str) -> None:
        self._set_link(newer, newer_file, "supersedes", [{"bundle": older, "file": f"02-code/{older_file}"}])
        self._set_link(older, older_file, "supersededBy", {"bundle": newer, "file": f"02-code/{newer_file}"})


class NeedsTests(_RulesCase):
    def _needing(self, *needs: dict[str, Any]) -> None:
        self._bundle("rel-a", [so.PKG_A])
        self._set("rel-a", features=["Payments"], needs=list(needs))

    def test_present_needs_pass_check_and_run(self) -> None:
        self._needing(COLUMN_NEED, OBJECT_NEED, ROUTINE_NEED, QUERY_NEED)
        self._env_state("staging", needsPresent=ALL_PRESENT)
        code, out, err = self._run_cli(["check", "rel-a", "--env", "staging"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("Needs on staging: 4 checked, 0 missing", out)
        plan = self._json(["check", "rel-a", "--env", "staging"])
        self.assertEqual([item["found"] for item in plan["needs"]], [True] * 4)
        code, out, err = self._run_staging("rel-a")
        self.assertEqual(code, 0, out + err)

    def test_every_missing_need_is_reported_before_backup_and_ddl(self) -> None:
        self._needing(COLUMN_NEED, OBJECT_NEED, ROUTINE_NEED, QUERY_NEED)
        self._ddl("rel-a", {"001-drop.sql": "DROP TABLE orders_old;\n"})
        self._env_state("staging", needsPresent=["object APP_CODE.ORDERS (TABLE)"])
        missing = ("column APP_CODE.ORDERS.PAYMENT_METHOD", "routine APP_CODE.PAY_PKG.CAPTURE", "at least one paid order")
        code, out, _ = self._run_cli(["check", "rel-a", "--env", "staging"])
        self.assertEqual(code, 1, out)
        for text in missing:
            self.assertIn(text, out.split("FAILURES:")[1])
        self.assertNotIn("APP_CODE.ORDERS (TABLE)", out.split("FAILURES:")[1])
        self._reset_calls()
        code, _, err = self._run_staging("rel-a")
        self.assertEqual(code, 1)
        for text in missing:
            self.assertIn(text, err)
        self.assertFalse((self.root / "scratch" / "backups").exists())
        self.assertFalse([d for d in self._drivers() if any(marker in d for marker in WRITE_MARKERS)])

    def test_a_query_that_fails_is_reported_as_missing_with_the_oracle_error(self) -> None:
        self._needing(QUERY_NEED, COLUMN_NEED)
        self._env_state("staging", needErrors={"query at least one paid order": "ORA-00942: table or view does not exist"})
        code, out, _ = self._run_cli(["check", "rel-a", "--env", "staging"])
        self.assertEqual(code, 1)
        self.assertIn("ORA-00942", out)
        self.assertIn("ORDERS.PAYMENT_METHOD", out)

    def test_a_name_that_is_also_a_function_says_how_to_correct_the_query(self) -> None:
        self._needing(QUERY_NEED)
        self._env_state("staging", needErrors={"query at least one paid order": "the query names a database function: V"})
        out = self._run_cli(["check", "rel-a", "--env", "staging"])[1]
        self.assertIn("database function: V; a table alias with the name of a function counts too, so rename it", out)

    def test_resume_tests_the_needs_again(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        self._ddl("rel-a", {"001-a.sql": "ALTER TABLE t1 ADD (a NUMBER);\n", "002-b.sql": "ALTER TABLE t1 ADD (b NUMBER);\n"})
        self._set("rel-a", needs=[COLUMN_NEED])
        self._env_state("staging", needsPresent=ALL_PRESENT, failAtStep="01-ddl/002-b.sql")
        self.assertEqual(self._run_staging("rel-a")[0], 1)
        resume = ["run", "rel-a", "--env", "staging", "--confirm-target", "STAGEDB_UNQ", "--resume"]
        self._env_state("staging", needsPresent=[], failAtStep=None)
        self._reset_calls()
        code, _, err = self._run_cli(resume)
        self.assertEqual(code, 1)
        self.assertIn("APP_CODE.ORDERS.PAYMENT_METHOD", err)
        self.assertEqual(self._read_state()["appliedSteps"], [])
        self._env_state("staging", needsPresent=ALL_PRESENT)
        code, out, err = self._run_cli(resume)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self._read_state()["appliedSteps"], ["01-ddl/002-b.sql", "02-code/a.sql"])

    def test_a_need_the_bundle_installs_itself_is_refused_before_any_session(self) -> None:
        body = {"type": "object", "schema": "APP_CODE", "objectType": "PACKAGE_BODY", "name": "PKG_A"}
        table = {"type": "object", "schema": "APP_CODE", "objectType": "TABLE", "name": "NEW_T"}
        new_column = {"type": "column", "schema": "APP_CODE", "table": "ORDERS", "column": "NOTE"}
        dynamic = {"type": "column", "schema": "APP_CODE", "table": "ORDERS", "column": "RATE"}
        table_column = {"type": "column", "schema": "APP_CODE", "table": "NEW_T", "column": "ID"}
        cases = ((body, "02-code/a.sql"), (table, "01-ddl/001.sql"), (new_column, "01-ddl/001.sql"),
                 (dynamic, "01-ddl/001.sql"), (table_column, "01-ddl/001.sql"))
        self._bundle("rel-a", [so.PKG_A])
        self._ddl("rel-a", {"001.sql": (
            "CREATE TABLE new_t (id NUMBER);\n"
            "ALTER TABLE orders ADD (amount NUMBER(10,2) DEFAULT 0, note VARCHAR2(20));\n"
            "BEGIN EXECUTE IMMEDIATE 'ALTER TABLE orders ADD rate NUMBER'; END;\n/\n"
        )})
        for need, file in cases:
            with self.subTest(need=need):
                self._set("rel-a", needs=[need])
                code, out, _ = self._run_cli(["check", "rel-a", "--env", "staging"])
                self.assertEqual(code, 1, out)
                self.assertIn("this bundle installs itself", out)
                self.assertIn(file, out)
        self.assertEqual(self._drivers(), [])

    def test_a_need_on_an_existing_object_the_bundle_only_changes_is_allowed(self) -> None:
        # The bundle adds NOTE to ORDERS; the table and its other columns must already exist.
        self._needing(COLUMN_NEED, OBJECT_NEED)
        self._ddl("rel-a", {"001.sql": "ALTER TABLE orders ADD (note VARCHAR2(20));\n"})
        self._env_state("staging", needsPresent=ALL_PRESENT)
        code, out, err = self._run_cli(["check", "rel-a", "--env", "staging"])
        self.assertEqual(code, 0, out + err)

    def test_a_superseded_step_does_not_count_as_installed_here(self) -> None:
        self._bundle("rel-old", [so.PKG_A, so.PKG_B])
        self._bundle("rel-new", [so.PKG_B2])
        self._link("rel-old", "b.sql", "rel-new", "b2.sql")
        self._set("rel-old", needs=[{"type": "object", "schema": "APP_CODE", "objectType": "PACKAGE BODY", "name": "PKG_B"}])
        self._env_state("staging", needsPresent=["object APP_CODE.PKG_B (PACKAGE BODY)"])
        code, out, err = self._run_cli(["check", "rel-old", "--env", "staging"])
        self.assertEqual(code, 0, out + err)

    def test_drop_without_needs_warns_and_with_needs_does_not(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        for statement in ("DROP TABLE old_t;\n", "DROP PACKAGE old_pkg;\n", "BEGIN EXECUTE IMMEDIATE 'DROP TABLE old_t'; END;\n/\n"):
            with self.subTest(statement=statement):
                self._ddl("rel-a", {"001.sql": statement})
                self._set("rel-a", needs=[])
                code, out, err = self._run_cli(["check", "rel-a", "--env", "staging"])
                self.assertEqual(code, 0, out + err)
                self.assertIn('WARNING: 01-ddl/001.sql drops an object, but release.json has no "needs"', out)
        self._set("rel-a", needs=[OBJECT_NEED])
        self._env_state("staging", needsPresent=ALL_PRESENT)
        self.assertNotIn("drops an object", self._run_cli(["check", "rel-a", "--env", "staging"])[1])
        self._ddl("rel-a", {"001.sql": "-- DROP TABLE old_t\nALTER TABLE t1 ADD (a NUMBER);\n"})
        self._set("rel-a", needs=[])
        self.assertNotIn("drops an object", self._run_cli(["check", "rel-a", "--env", "staging"])[1])

    def test_dropping_any_object_type_without_needs_warns(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        for object_type in ("VIEW", "MATERIALIZED VIEW", "SEQUENCE", "PROCEDURE", "FUNCTION", "TRIGGER", "TYPE", "SYNONYM",
                            "PUBLIC SYNONYM", "INDEX", "PACKAGE BODY", "CONTEXT", "DATABASE LINK", "PUBLIC DATABASE LINK",
                            "LIBRARY", "INDEXTYPE", "OPERATOR", "JAVA SOURCE", "MLE MODULE", "MLE ENV", "PROPERTY GRAPH",
                            "DOMAIN", "DIRECTORY", "USER", "ROLE", "CLUSTER", "DIMENSION", "TABLESPACE", "ASSERTION",
                            "JSON RELATIONAL DUALITY VIEW", "VECTOR INDEX", "EDITION", "ANALYTIC VIEW", "HIERARCHY",
                            "ATTRIBUTE DIMENSION", "PROFILE", "AUDIT POLICY", "MATERIALIZED VIEW LOG ON"):
            with self.subTest(object_type=object_type):
                self._ddl("rel-a", {"001.sql": f"DROP {object_type} old_x;\n"})
                code, out, err = self._run_cli(["check", "rel-a", "--env", "staging"])
                self.assertEqual(code, 0, out + err)
                self.assertIn('WARNING: 01-ddl/001.sql drops an object, but release.json has no "needs"', out)
        self._ddl("rel-a", {"001.sql": "ALTER TABLE t1 ADD (a NUMBER)\n/\nDROP DOMAIN old_d\n/\n"})
        self.assertIn("drops an object", self._run_cli(["check", "rel-a", "--env", "staging"])[1])
        for statement in (
            "ALTER TABLE t1 DROP COLUMN old_c;\n", "ALTER TABLE t1 DROP CONSTRAINT old_ck;\n",
            "ALTER TABLE t1 DROP CONSTRAINT old_ck DROP INDEX;\n", "ALTER TABLE t1\n  MODIFY (c DROP DOMAIN);\n",
            "ALTER DIMENSION d1\n  DROP HIERARCHY h1;\n",
            "BEGIN EXECUTE IMMEDIATE q'[ALTER TABLE t1 DROP PRIMARY KEY DROP INDEX]'; END;\n/\n",
        ):
            with self.subTest(statement=statement):
                self._ddl("rel-a", {"001.sql": statement})
                self.assertNotIn("drops an object", self._run_cli(["check", "rel-a", "--env", "staging"])[1])

    def test_a_need_the_bundle_drops_itself_is_refused_before_any_session(self) -> None:
        def need(object_type: str, name: str) -> dict[str, Any]:
            return {"type": "object", "schema": "APP_CODE", "objectType": object_type, "name": name}

        cases = (
            ("DROP TABLE orders;\n", OBJECT_NEED),
            ("DROP TABLE IF EXISTS app_code.orders PURGE;\n", OBJECT_NEED),
            ("BEGIN EXECUTE IMMEDIATE 'DROP TABLE orders'; END;\n/\n", OBJECT_NEED),
            ("DROP TABLE orders;\n", COLUMN_NEED),
            ("ALTER TABLE orders DROP COLUMN payment_method;\n", COLUMN_NEED),
            ("ALTER TABLE orders DROP (note, payment_method);\n", COLUMN_NEED),
            ("ALTER TABLE orders RENAME COLUMN payment_method TO pay_method;\n", COLUMN_NEED),
            ("DROP PACKAGE pay_pkg;\n", ROUTINE_NEED),
            ("DROP PACKAGE pay_pkg;\n", need("PACKAGE BODY", "PAY_PKG")),
            ("DROP VIEW v_orders;\n", need("VIEW", "V_ORDERS")),
            ('DROP TABLE "ORDERS";\n', OBJECT_NEED),
            ("RENAME orders TO orders_old;\n", OBJECT_NEED),
            ("RENAME orders TO orders_old;\n", COLUMN_NEED),
            ("BEGIN EXECUTE IMMEDIATE 'RENAME orders TO orders_old'; END;\n/\n", OBJECT_NEED),
            ("RENAME order_seq TO order_seq_old;\n", need("SEQUENCE", "ORDER_SEQ")),
            ("ALTER INDEX orders_i RENAME TO orders_i2;\n", need("INDEX", "ORDERS_I")),
            ("ALTER TRIGGER app_code.orders_t RENAME TO orders_t2;\n", need("TRIGGER", "ORDERS_T")),
        )
        self._bundle("rel-a", [so.PKG_A])
        for statement, entry in cases:
            with self.subTest(statement=statement, need=entry):
                self._ddl("rel-a", {"001-drop.sql": statement})
                self._set("rel-a", needs=[entry])
                code, out, _ = self._run_cli(["check", "rel-a", "--env", "staging"])
                self.assertEqual(code, 1, out)
                self.assertIn("this bundle drops itself (01-ddl/001-drop.sql)", out)
        self.assertEqual(self._drivers(), [])

    def test_a_need_that_the_bundle_does_not_drop_is_allowed_next_to_a_drop(self) -> None:
        self._needing(COLUMN_NEED, OBJECT_NEED, ROUTINE_NEED)
        self._ddl("rel-a", {"001-drop.sql": (
            "DROP TABLE orders_old;\nDROP PACKAGE BODY pay_pkg;\nDROP TABLE other.orders;\n"
            "ALTER TABLE orders DROP COLUMN note;\nALTER TABLE orders DROP CONSTRAINT payment_method;\n"
            # A quoted name in lower case is another object.
            'DROP TABLE "orders";\nDROP PACKAGE "pay_pkg";\nALTER TABLE orders DROP COLUMN "payment_method";\n'
            'CREATE TABLE "Orders" (payment_method NUMBER);\nALTER TABLE orders ADD ("payment_method" NUMBER);\n'
            "ALTER TABLE orders RENAME CONSTRAINT orders TO orders_ck;\nALTER INDEX orders REBUILD;\n"
            "INSERT INTO notes VALUES ('Rename orders to invoices');\n"
        )})
        self._set("rel-a", schemas=["APP_CODE"])
        self._env_state("staging", needsPresent=ALL_PRESENT)
        out = self._run_cli(["check", "rel-a", "--env", "staging"])[1]
        self.assertNotIn("this bundle drops itself", out)
        self.assertNotIn("this bundle installs itself", out)

    def test_invalid_needs_are_refused(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        cases = [
            ({}, "'needs' must be a list"),
            (["x"], "needs[0] must be an object"),
            ([{"type": "grant"}], "type must be one of"),
            ([{**COLUMN_NEED, "column": "payment"}], "uppercase Oracle identifier"),
            ([{k: v for k, v in COLUMN_NEED.items() if k != "table"}], "needs[0].table"),
            ([{**COLUMN_NEED, "colunm": "X"}], "unknown key"),
            ([{**OBJECT_NEED, "objectType": "GRANT"}], "objectType"),
            ([{**QUERY_NEED, "message": " "}], "needs[0].message"),
            ([{**QUERY_NEED, "sql": "DELETE FROM orders"}], "needs[0].sql"),
            ([{**QUERY_NEED, "sql": "SELECT pay_pkg.capture(1) FROM dual"}], "needs[0].sql"),
            ([{**QUERY_NEED, "sql": "SELECT 1 FROM dual; DROP TABLE orders"}], "needs[0].sql"),
        ]
        for needs, expected in cases:
            with self.subTest(expected=expected):
                self._set("rel-a", needs=needs)
                code, _, err = self._run_cli(["check", "rel-a", "--env", "staging"])
                self.assertEqual(code, 1)
                self.assertIn(expected, err)
        self.assertEqual(self._drivers(), [])

    def test_a_query_without_schema_uses_the_only_bundle_schema_and_is_refused_with_several(self) -> None:
        need = {key: value for key, value in QUERY_NEED.items() if key != "schema"}
        self._needing(need)
        self._env_state("staging", needsPresent=ALL_PRESENT)
        self.assertEqual(self._run_cli(["check", "rel-a", "--env", "staging"])[0], 0)
        self._set("rel-a", schemas=["APP_CODE", "APP_DATA"])
        code, _, err = self._run_cli(["check", "rel-a", "--env", "staging"])
        self.assertEqual(code, 1)
        self.assertIn("needs[0].schema", err)

    def test_a_need_in_an_unconfigured_schema_is_read_through_the_bundle_login(self) -> None:
        self._needing({**OBJECT_NEED, "schema": "OTHER_APP"})
        self._env_state("staging", needsPresent=["object OTHER_APP.ORDERS (TABLE)"])
        self.assertEqual(self._run_cli(["check", "rel-a", "--env", "staging"])[0], 0)
        self._env_state("staging", needsPresent=[])
        code, out, _ = self._run_cli(["check", "rel-a", "--env", "staging"])
        self.assertEqual(code, 1)
        self.assertIn("APP_LOGIN", out.split("FAILURES:")[1])  # the login that could not see it

    def test_needs_are_tested_on_production_too(self) -> None:
        self._needing(COLUMN_NEED)
        code, out, _ = self._run_cli(["check", "rel-a", "--env", "prod"])
        self.assertEqual(code, 1, out)
        self.assertIn("APP_CODE.ORDERS.PAYMENT_METHOD does not exist on prod", out)
        self._env_state("prod", needsPresent=ALL_PRESENT)
        self.assertEqual(self._run_cli(["check", "rel-a", "--env", "prod"])[0], 0)

    def test_text_in_a_message_is_not_something_the_bundle_installs(self) -> None:
        self._needing(OBJECT_NEED, COLUMN_NEED)
        self._env_state("staging", needsPresent=ALL_PRESENT)
        for text in (
            "BEGIN RAISE_APPLICATION_ERROR(-20001, 'did not create table ORDERS yet'); END;\n/\n",
            "BEGIN RAISE_APPLICATION_ERROR(-20001, 'Create table orders first'); END;\n/\n",
            "COMMENT ON TABLE t1 IS 'alter table orders add payment_method';\n",
            "BEGIN DBMS_OUTPUT.PUT_LINE(q'[create table orders]'); END;\n/\n",
        ):
            with self.subTest(text=text):
                self._ddl("rel-a", {"001.sql": text})
                code, out, err = self._run_cli(["check", "rel-a", "--env", "staging"])
                self.assertEqual(code, 0, out + err)

    def test_dynamic_sql_still_counts_as_installed(self) -> None:
        self._needing(OBJECT_NEED)
        for text in (
            "BEGIN EXECUTE IMMEDIATE q'[CREATE TABLE orders (id NUMBER)]'; END;\n/\n",
            "DECLARE\n  v VARCHAR2(99) := 'create table orders (id number)';\nBEGIN\n  EXECUTE IMMEDIATE v;\nEND;\n/\n",
            "INSERT INTO cfg VALUES ('/*'); CREATE TABLE orders (id NUMBER); /* end */\nSELECT 1 FROM dual;\n",
        ):
            with self.subTest(text=text):
                self._ddl("rel-a", {"001.sql": text})
                code, out, _ = self._run_cli(["check", "rel-a", "--env", "staging"])
                self.assertEqual(code, 1, out)
                self.assertIn("this bundle installs itself", out)

    def test_drop_next_to_comment_marks_in_strings_still_warns(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        for text in (
            "INSERT INTO cfg VALUES ('/*');\nDROP TABLE old_t;\nUPDATE cfg SET v = '*/';\n",
            "UPDATE cfg SET v = '--'; DROP TABLE old_t;\n",
        ):
            with self.subTest(text=text):
                self._ddl("rel-a", {"001.sql": text})
                self.assertIn("001.sql drops an object", self._run_cli(["check", "rel-a", "--env", "staging"])[1])

    def test_drop_after_the_unit_in_a_code_file_warns_and_one_inside_the_unit_does_not(self) -> None:
        self._bundle("rel-a", [("a.sql", "PKG_A", so.PKG_A[2] + "DROP PACKAGE old_pkg;\n")])
        self.assertIn("02-code/a.sql drops an object", self._run_cli(["check", "rel-a", "--env", "staging"])[1])
        inside = so.PKG_A[2].replace("BEGIN RETURN 1;", "BEGIN EXECUTE IMMEDIATE 'DROP TABLE tmp_t'; RETURN 1;")
        self.assertIn("DROP TABLE", inside)
        self._bundle("rel-a", [("a.sql", "PKG_A", inside)])
        self.assertNotIn("drops an object", self._run_cli(["check", "rel-a", "--env", "staging"])[1])

    def _two_logins(self, other: dict[str, Any]) -> dict[str, str]:
        """A staging profile that also lists OTHER_APP, reached through its own login."""
        state = self._read_state()
        base = state["envs"]["staging"]
        state["connMap"]["other_conn"] = "other"
        state["envs"]["other"] = {**base, "identity": {**base["identity"], "session_user": "OTHER_APP", "current_schema": "OTHER_APP", **other}}
        self._write_state(state)
        return {"STAGING_SCHEMA": "APP_CODE,OTHER_APP", "STAGING_SQLCL_CONNECTION": "stage_conn,other_conn",
                "STAGING_EXPECTED_USER": "APP_LOGIN,OTHER_APP"}

    def test_a_need_is_read_with_the_login_of_its_schema_on_the_same_database(self) -> None:
        self._needing({**OBJECT_NEED, "schema": "OTHER_APP"})
        with mock.patch.dict(tr.BASE_ENV, self._two_logins({})):
            state = self._read_state()
            state["envs"]["other"]["needsPresent"] = ["object OTHER_APP.ORDERS (TABLE)"]
            self._write_state(state)
            code, out, err = self._run_cli(["check", "rel-a", "--env", "staging"])
        self.assertEqual(code, 0, out + err)
        with mock.patch.dict(tr.BASE_ENV, self._two_logins({"db_unique_name": "ANOTHER_DB"})):
            code, out, err = self._run_cli(["check", "rel-a", "--env", "staging"])
        self.assertEqual(code, 1)
        self.assertIn("ANOTHER_DB", err)

    def test_a_query_runs_in_its_own_schema(self) -> None:
        target = Target("staging", "stage_conn", "APP_LOGIN", "APP_CODE", "staging")
        needs = release_fields.parse_needs({"needs": [{**QUERY_NEED, "schema": "OTHER_APP"}, QUERY_NEED]}, ["APP_CODE"])
        sql = release_needs._render_needs_driver(target, [(0, needs[0], "OTHER_APP"), (1, needs[1], "APP_CODE")])
        first, second = sql.split("-- RELEASE_NEED 1 ")
        to_other = first.index("'ALTER SESSION SET CURRENT_SCHEMA = OTHER_APP'")
        self.assertLess(to_other, first.index("SELECT COUNT(*) FROM ('"))
        self.assertGreater(first.rindex("'ALTER SESSION SET CURRENT_SCHEMA = APP_CODE'"), first.index("WHEN OTHERS"))
        self.assertNotIn("OTHER_APP", second)

    def test_a_line_that_ends_in_a_hyphen_is_not_joined_to_the_next_one(self) -> None:
        target = Target("staging", "stage_conn", "APP_LOGIN", "APP_CODE", "staging")
        need = {**QUERY_NEED, "sql": "SELECT 1 FROM orders o WHERE o.total -\n o.paid > 0", "message": "x" * 5000 + " -"}
        parsed = release_fields.parse_needs({"needs": [need]}, ["APP_CODE"])
        sql = release_needs._render_needs_driver(target, [(0, parsed[0], "APP_CODE")])
        self.assertFalse([line for line in sql.split("\n") if line.rstrip().endswith("-")])
        self.assertLess(max(map(len, sql.split("\n"))), 2400)

    def test_the_needs_driver_only_reads(self) -> None:
        target = Target("staging", "stage_conn", "APP_LOGIN", "STAGE_OWNER", "staging")
        needs = release_fields.parse_needs({"needs": [COLUMN_NEED, OBJECT_NEED, ROUTINE_NEED, QUERY_NEED]}, ["APP_CODE"])
        sql = release_needs._render_needs_driver(target, [(i, need, "STAGE_OWNER") for i, need in enumerate(needs)])
        self.assertIn("SET TRANSACTION READ ONLY;", sql)
        self.assertIn("ALTER SESSION SET CURRENT_SCHEMA = STAGE_OWNER;", sql)
        self.assertIn("WHERE owner = 'STAGE_OWNER' AND table_name = 'ORDERS' AND column_name = 'PAYMENT_METHOD'", sql)
        self.assertIn("status = ''PAID''", sql)
        for word in ("INSERT ", "UPDATE ", "DELETE ", "DROP ", "COMMIT;"):
            self.assertNotIn(word, sql)


class EnvironmentTests(_RulesCase):
    def test_listed_environment_runs_and_unlisted_is_refused_without_a_session(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        self._set("rel-a", environments=["dev"])
        code, out, err = self._run_dev("rel-a")
        self.assertEqual(code, 0, out + err)
        self._reset_calls()
        for argv in (["check", "rel-a", "--env", "staging"], ["run", "rel-a", "--env", "staging", "--confirm-target", "STAGEDB_UNQ"]):
            code, out, err = self._run_cli(argv)
            self.assertEqual(code, 1)
            self.assertIn("rel-a may not run on staging (environments: dev)", out + err)
        self.assertEqual(self._drivers(), [])

    def test_missing_environments_means_all_three(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        for env in ("dev", "staging", "prod"):
            with self.subTest(env=env):
                code, out, err = self._run_cli(["check", "rel-a", "--env", env])
                self.assertEqual(code, 0, out + err)

    def test_prod_needs_staging_in_the_list(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        self._set("rel-a", environments=["dev", "prod"])
        code, out, _ = self._run_cli(["check", "rel-a", "--env", "prod"])
        self.assertEqual(code, 1)
        self.assertIn('without "staging"', out)
        self._set("rel-a", environments=["staging", "prod"])
        self.assertEqual(self._run_cli(["check", "rel-a", "--env", "prod"])[0], 0)

    def test_invalid_environments_are_refused(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        for value in ("dev", [], None, ["test"], [1], ["DEV"]):
            with self.subTest(value=value):
                self._set("rel-a", environments=value)
                code, _, err = self._run_cli(["check", "rel-a", "--env", "dev"])
                self.assertEqual(code, 1)
                self.assertIn("'environments'", err)

    def test_superseded_by_a_dev_only_bundle_is_refused_on_prod_and_skipped_on_dev(self) -> None:
        self._bundle("rel-old", [so.PKG_A, so.PKG_B])
        self._bundle("rel-new", [so.PKG_B2])
        self._link("rel-old", "b.sql", "rel-new", "b2.sql")
        self._set("rel-new", environments=["dev"])
        code, out, err = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertEqual(code, 0, out + err)
        self._reset_calls()
        for env in ("staging", "prod"):
            with self.subTest(env=env):
                code, out, _ = self._run_cli(["check", "rel-old", "--env", env])
                self.assertEqual(code, 1, out)
                self.assertIn("releases/rel-old/02-code/b.sql", out)
                self.assertIn("releases/rel-new/02-code/b2.sql", out)
                self.assertIn(f"may not run on {env} (environments: dev)", out)
        self.assertEqual(self._drivers(), [])

    def _chain(self) -> None:
        self._bundle("rel-1", [so.PKG_A, so.PKG_B])
        self._bundle("rel-2", [so.PKG_B2])
        self._bundle("rel-3", [("b3.sql", "PKG_B", so._package("PKG_B", "300"))])
        self._link("rel-1", "b.sql", "rel-2", "b2.sql")
        self._link("rel-2", "b2.sql", "rel-3", "b3.sql")

    def test_two_step_chain_that_ends_in_a_dev_only_bundle_is_refused(self) -> None:
        self._chain()
        code, out, err = self._run_cli(["check", "rel-1", "--env", "staging"])
        self.assertEqual(code, 0, out + err)
        self._set("rel-3", environments=["dev"])
        code, out, _ = self._run_cli(["check", "rel-1", "--env", "staging"])
        self.assertEqual(code, 1, out)
        self.assertIn("releases/rel-1/02-code/b.sql", out)
        self.assertIn("releases/rel-3/02-code/b3.sql", out)
        code, _, err = self._run_staging("rel-1")
        self.assertEqual(code, 1)
        self.assertIn("releases/rel-3/02-code/b3.sql", err)
        self.assertEqual(self._run_cli(["check", "rel-1", "--env", "dev"])[0], 0)

    def test_superseded_by_a_bundle_that_lists_prod_without_staging_is_refused_on_prod(self) -> None:
        self._bundle("rel-old", [so.PKG_A, so.PKG_B])
        self._bundle("rel-new", [so.PKG_B2])
        self._link("rel-old", "b.sql", "rel-new", "b2.sql")
        self._set("rel-new", environments=["dev", "prod"])
        code, out, _ = self._run_cli(["check", "rel-old", "--env", "prod"])
        self.assertEqual(code, 1, out)
        self.assertIn("releases/rel-old/02-code/b.sql", out)
        self.assertIn("releases/rel-new/02-code/b2.sql", out)
        self.assertIn('without "staging"', out)
        payload = self._json(["order", "--env", "prod"])
        self.assertEqual(([r["slug"] for r in payload["order"]], payload["mayNotRun"]), (["rel-old"], ["rel-new"]))

    def test_a_broken_or_circular_chain_is_refused(self) -> None:
        self._chain()
        self._set_link("rel-2", "b2.sql", "supersededBy", {"bundle": "rel-gone", "file": "02-code/x.sql"})
        code, out, _ = self._run_cli(["check", "rel-1", "--env", "staging"])
        self.assertEqual(code, 1)
        self.assertIn("releases/rel-gone/02-code/x.sql does not exist", out)
        self._set_link("rel-2", "b2.sql", "supersededBy", {"bundle": "rel-1", "file": "02-code/b.sql"})
        code, out, _ = self._run_cli(["check", "rel-1", "--env", "staging"])
        self.assertEqual(code, 1)
        self.assertIn("circle", out)

    def test_order_leaves_out_bundles_that_may_not_run(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        self._bundle("rel-d", [so.PKG_D])
        self._set("rel-d", environments=["dev"])
        self.assertEqual([r["slug"] for r in self._json(["order", "--env", "dev"])["order"]], ["rel-a", "rel-d"])
        for env in ("staging", "prod"):
            payload = self._json(["order", "--env", env])
            self.assertEqual([r["slug"] for r in payload["order"]], ["rel-a"])
            self.assertEqual(payload["mayNotRun"], ["rel-d"])
        self.assertEqual([r["slug"] for r in self._json(["order"])["order"]], ["rel-a", "rel-d"])

    def test_order_does_not_call_a_bundle_closed_when_its_successor_may_not_run_there(self) -> None:
        self._bundle("rel-old", [so.PKG_B])
        self._bundle("rel-new", [so.PKG_B2])
        self._link("rel-old", "b.sql", "rel-new", "b2.sql")
        self.assertEqual([r["slug"] for r in self._json(["order", "--env", "prod"])["order"]], ["rel-new"])
        self._set("rel-new", environments=["dev"])
        self.assertEqual([r["slug"] for r in self._json(["order", "--env", "prod"])["order"]], ["rel-old"])

    def test_after_a_bundle_that_may_not_run_says_why(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        self._bundle("rel-d", [so.PKG_D], after=["rel-a"])
        self._set("rel-a", environments=["dev"])
        code, out, _ = self._run_cli(["check", "rel-d", "--env", "staging"])
        self.assertEqual(code, 1)
        self.assertIn("rel-a may not run on staging (environments: dev)", out)


class SplitEnvironmentTests(_RulesCase):
    """One object with a DEV-only variant and a staging/production variant, each in its own bundle."""

    def _split(self) -> None:
        self._bundle("rel-dev", [so.PKG_B])
        self._set("rel-dev", features=["Mail test double"], environments=["dev"])
        self._bundle("rel-live", [so.PKG_B2])
        self._set("rel-live", features=["Mail"], environments=["staging", "prod"])

    def test_bundles_that_share_no_environment_may_hold_different_copies(self) -> None:
        self._split()
        for slug, env in (("rel-dev", "dev"), ("rel-live", "staging")):
            with self.subTest(slug=slug):
                code, out, err = self._run_cli(["check", slug, "--env", env])
                self.assertEqual(code, 0, out + err)
        self.assertEqual(self._run_dev("rel-dev")[0], 0)
        self.assertEqual(self._run_staging("rel-live")[0], 0)

    def test_a_deployed_copy_of_another_environment_does_not_block_the_dev_variant(self) -> None:
        self._split()
        self._set("rel-live", status="deployed", deployedAt="2026-12-01T10:00:00Z")
        code, out, err = self._run_cli(["check", "rel-dev", "--env", "dev"])
        self.assertEqual(code, 0, out + err)

    def test_a_shared_environment_still_refuses_different_copies(self) -> None:
        self._split()
        self._set("rel-dev", environments=["dev", "staging"])
        for slug in ("rel-dev", "rel-live"):
            with self.subTest(slug=slug):
                code, out, _ = self._run_cli(["check", slug, "--env", "staging"])
                self.assertEqual(code, 1, out)
                self.assertIn("with different content", out)
        self._set("rel-live", status="deployed", deployedAt="2026-12-01T10:00:00Z")
        code, out, _ = self._run_cli(["check", "rel-dev", "--env", "staging"])
        self.assertEqual(code, 1, out)
        self.assertIn("differs from the latest deployed copy", out)

    def test_collect_is_silent_about_a_bundle_that_shares_no_environment(self) -> None:
        self._split()
        source = {"PACKAGE BODY:PKG_B": {"source": tr.DEV_PKG_SOURCE.replace("ORDERS_PKG", "PKG_B")}}
        self._env_state("dev", objects=source)
        argv = ["collect", "rel-dev", "--from", "dev", "--schema", "APP_CODE", "--object", "PACKAGE_BODY:PKG_B",
                "--mode", "replace", "--file", "b.sql"]
        code, out, err = self._run_cli(argv)
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("rel-live", err)
        self._set("rel-live", status="deployed", deployedAt="2026-12-01T10:00:00Z")
        self.assertNotIn("rel-live", self._run_cli(argv)[2])
        self._set("rel-live", environments=["dev", "staging", "prod"])
        self.assertIn("was last deployed by rel-live", self._run_cli(argv)[2])


class BrokenFolderTests(_RulesCase):
    """`release list` is the first command of every session: one bad release.json must not hide the other folders."""

    CASES = (
        ('{"slug": "rel-bad", }', "not valid JSON"),
        ("[1, 2]", "must be a JSON object"),
        ("\ufeff{}", "BOM"),
    )

    def test_list_shows_the_other_folders_and_names_the_broken_one(self) -> None:
        self._bundle("rel-good", [so.PKG_A])
        self._set("rel-good", features=["Payments"])
        self._bundle("rel-bad", [so.PKG_B])
        for text, reason in self.CASES:
            with self.subTest(reason=reason):
                (self.root / "releases" / "rel-bad" / "release.json").write_text(text, encoding="utf-8", newline="\n")
                code, out, err = self._run_cli(["list"])
                self.assertEqual(code, 0, out + err)
                self.assertIn("1- rel-good", out)
                self.assertNotIn("2- ", out)
                self.assertIn("Unreadable, correct release.json first:", out)
                self.assertIn("- rel-bad: ", out)
                self.assertIn(reason, out)
                rows = {row["slug"]: row for row in self._json(["list"])["draft"]}
                self.assertEqual(rows["rel-bad"]["effectiveStatus"], "unknown")
                self.assertIn(reason, rows["rel-bad"]["unreadable"])
                self.assertIsNone(rows["rel-good"]["unreadable"])

    def test_list_names_a_folder_with_a_file_that_is_not_utf8_or_without_release_json(self) -> None:
        # Seen live 2026-12-24: one Windows-1256 file ended `release list` with a traceback.
        self._bundle("rel-good", [so.PKG_A])
        self._bundle("rel-odd", [so.PKG_B])
        (self.root / "releases" / "rel-empty" / "01-ddl").mkdir(parents=True)
        (self.root / "releases" / ".cache").mkdir()
        step = next((self.root / "releases" / "rel-odd" / "02-code").glob("*.sql"))
        step.write_bytes(b"-- first\n-- \xd8\xc8\n" + step.read_bytes())
        code, out, err = self._run_cli(["list"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("1- rel-good [draft]", out)
        self.assertIn(f"cannot read 02-code/{step.name} as UTF-8: line 2 holds byte 0xd8; save the file as UTF-8 without BOM", out)
        self.assertIn("- rel-empty: release.json is missing", out)
        self.assertNotIn(".cache", out)
        rows = {row["slug"]: row for row in self._json(["list"])["draft"]}
        self.assertIn("as UTF-8", rows["rel-odd"]["problem"])
        self.assertIsNone(rows["rel-good"]["problem"])
        code, _, err = self._run_cli(["check", "rel-odd", "--env", "staging"])
        self.assertEqual(code, 1)
        self.assertIn("line 2 holds byte 0xd8", err)

    def test_a_sql_file_with_a_byte_order_mark_is_named(self) -> None:
        self._bundle("rel-bom", [so.PKG_A])
        folder = self.root / "releases" / "rel-bom"
        (folder / "01-ddl" / "001.sql").write_bytes(b"\xef\xbb\xbfCREATE TABLE T1 (ID NUMBER);\n")
        self._set("rel-bom", ddl=[{"schema": "APP_CODE", "file": "01-ddl/001.sql"}])
        code, _, err = self._run_cli(["check", "rel-bom", "--env", "staging"])
        self.assertEqual(code, 1)
        self.assertIn("01-ddl/001.sql starts with a byte order mark (BOM); save the file as UTF-8 without BOM", err)

    def test_a_folder_that_cannot_be_written_is_an_error_line_not_a_traceback(self) -> None:
        self._bundle("rel-good", [so.PKG_A])
        with mock.patch.object(Path, "mkdir", side_effect=PermissionError(13, "Permission denied", str(self.root / "releases" / "rel-x"))):
            code, _, err = self._run_cli(["new", "rel-x", "--feature", "x", "--environments", "dev", "--developer-chose-new"])
        self.assertEqual(code, 1)
        self.assertIn("release refused: ", err)
        self.assertIn("Permission denied", err)

    def test_list_survives_wrong_types_in_a_field(self) -> None:
        self._bundle("rel-good", [so.PKG_A])
        self._bundle("rel-odd", [so.PKG_B])
        for fields in ({"schemas": [1, None]}, {"schemas": "APP_CODE"}, {"schemas": 5}, {"ddl": 3}, {"code": "x"},
                       {"apps": True}, {"status": ["draft"]}, {"slug": 7},
                       {"code": [{**self._manifest("rel-odd")["code"][0], "mode": ["replace"]}]}):
            with self.subTest(fields=fields):
                before = self._manifest("rel-odd")
                self._save_manifest("rel-odd", {**before, **fields})
                for argv in (["list"], ["list", "--format", "json"]):
                    code, out, err = self._run_cli(argv)
                    self.assertEqual(code, 0, out + err)
                    self.assertIn("rel-good", out)
                    self.assertIn("rel-odd", out)
                self._save_manifest("rel-odd", before)

    def test_new_without_a_choice_also_survives_a_broken_folder(self) -> None:
        self._bundle("rel-good", [so.PKG_A])
        self._bundle("rel-bad", [so.PKG_B])
        (self.root / "releases" / "rel-bad" / "release.json").write_text("{", encoding="utf-8", newline="\n")
        code, out, err = self._run_cli(["new", "rel-x"])
        self.assertEqual(code, 1)
        self.assertIn("1- rel-good", out)
        self.assertIn("rel-bad", out)
        self.assertIn("ask the developer which folder to use", err)


class FeatureTests(_RulesCase):
    def test_list_shows_features_environments_and_the_closed_group(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        self._bundle("rel-b", [so.PKG_D])
        self._bundle("rel-c", [so.PKG_C])
        self._set("rel-a", features=["Payment methods", "Refunds"], environments=["dev", "staging"])
        self._set("rel-b", features=["Old idea"], acceptsChanges=False)
        code, out, err = self._run_cli(["list"])
        self.assertEqual(code, 0, err)
        open_group, rest = out.split("Closed, do not add code:")
        self.assertIn("1- rel-a", open_group)
        self.assertIn("features: Payment methods; Refunds", open_group)
        self.assertIn("environments: dev, staging\n", open_group)
        self.assertIn("2- rel-c", open_group)
        self.assertIn('WARNING: no "features"', open_group)
        self.assertNotIn("rel-b", open_group)
        self.assertIn("- rel-b", rest.split("Deployed")[0])
        self.assertIn("features: Old idea", rest)

    def test_list_does_not_offer_a_folder_whose_every_step_is_superseded(self) -> None:
        self._bundle("rel-old", [so.PKG_B])
        self._bundle("rel-new", [so.PKG_B2])
        self._link("rel-old", "b.sql", "rel-new", "b2.sql")
        open_group, closed = self._run_cli(["list"])[1].split("Closed, do not add code:")
        self.assertNotIn("rel-old", open_group)
        self.assertIn("1- rel-new", open_group)
        self.assertIn("- rel-old [draft; every step is superseded]", closed)
        rows = {row["slug"]: row["superseded"] for row in self._json(["list"])["draft"]}
        self.assertEqual(rows, {"rel-old": True, "rel-new": False})

    def test_list_json_returns_the_new_fields(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        self._bundle("rel-b", [so.PKG_D])
        self._set("rel-a", features=["Refunds"], environments=["dev"], acceptsChanges=False)
        rows = {row["slug"]: row for row in self._json(["list"])["draft"]}
        self.assertEqual((rows["rel-a"]["features"], rows["rel-a"]["environments"], rows["rel-a"]["acceptsChanges"]),
                         (["Refunds"], ["dev"], False))
        self.assertEqual((rows["rel-b"]["features"], rows["rel-b"]["environments"], rows["rel-b"]["acceptsChanges"]),
                         ([], ["dev", "staging", "prod"], True))

    def test_invalid_features_and_accepts_changes_are_refused(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        for field, value in (("features", "x"), ("features", [""]), ("features", [3]), ("acceptsChanges", "no"), ("acceptsChanges", 0)):
            with self.subTest(field=field, value=value):
                self._bundle("rel-a", [so.PKG_A])
                self._set("rel-a", **{field: value})
                code, _, err = self._run_cli(["check", "rel-a", "--env", "dev"])
                self.assertEqual(code, 1)
                self.assertIn(f"'{field}'", err)

    def test_a_bad_field_in_a_deployed_bundle_does_not_switch_off_its_protection(self) -> None:
        self._bundle("rel-old", [so.PKG_B2], status="deployed")
        self._bundle("rel-a", [so.PKG_B])
        self.assertEqual(self._run_cli(["check", "rel-a", "--env", "dev"])[0], 1)
        for field, value in (("features", "Orders"), ("environments", []), ("needs", {}), ("acceptsChanges", "no")):
            with self.subTest(field=field):
                self._bundle("rel-old", [so.PKG_B2], status="deployed")
                self._set("rel-old", **{field: value})
                code, out, _ = self._run_cli(["check", "rel-a", "--env", "dev"])
                self.assertEqual(code, 1, out)
                self.assertIn("releases/rel-old", out.split("FAILURES:")[1])

    def test_text_the_console_cannot_show_does_not_stop_the_command(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        self._set("rel-a", features=["Orders \u2192 \u0637\u0644\u0628"])
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="cp1252")
        with (
            mock.patch.dict(os.environ, fake_sqlcl.environment(self.bin_dir, SQLCL_PERSISTENT_SESSIONS="0")),
            contextlib.redirect_stdout(out),
        ):
            code = release.main(["--repo-root", str(self.root), "list"], environ=dict(tr.BASE_ENV))
            out.flush()
        self.assertEqual(code, 0)
        self.assertIn(rb"Orders \u2192", raw.getvalue())

    def test_collect_refuses_a_closed_folder_and_fills_an_open_one(self) -> None:
        self._bundle("rel-a", [])
        self._env_state("dev", objects={"PACKAGE BODY:PKG_A": {"source": "PACKAGE BODY PKG_A AS\nEND PKG_A;\n"}})
        argv = ["collect", "rel-a", "--schema", "APP_CODE", "--object", "PACKAGE_BODY:PKG_A", "--mode", "replace"]
        self._set("rel-a", acceptsChanges=False, features=["Old idea"])
        code, _, err = self._run_cli(argv)
        self.assertEqual(code, 1)
        self.assertIn("does not accept changes", err)
        self.assertEqual(self._drivers(), [])
        self.assertEqual(self._manifest("rel-a")["code"], [])
        self._set("rel-a", acceptsChanges=True)
        code, _, err = self._run_cli(argv)
        self.assertEqual(code, 0, err)
        self.assertNotIn("WARNING", err)

    def test_a_folder_without_features_warns_but_still_runs(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        code, out, err = self._run_dev("rel-a")
        self.assertEqual(code, 0, out + err)
        self.assertIn('WARNING: release.json has no "features"', out)
        self._set("rel-a", features=["Orders"])
        self.assertNotIn("WARNING", self._run_cli(["check", "rel-a", "--env", "dev"])[1])

    def test_a_closed_folder_can_still_be_checked(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        self._set("rel-a", acceptsChanges=False)
        self.assertEqual(self._run_cli(["check", "rel-a", "--env", "dev"])[0], 0)


class NewFolderTests(_RulesCase):
    FLAGS = ("--feature", "Refunds", "--feature", "Payment methods", "--environments", "staging,dev")

    def test_new_writes_the_fields(self) -> None:
        code, out, err = self._run_cli(["new", "rel-a", *self.FLAGS, "--developer-chose-new"])
        self.assertEqual(code, 0, out + err)
        manifest = self._manifest("rel-a")
        self.assertEqual(manifest["features"], ["Refunds", "Payment methods"])
        self.assertEqual(manifest["environments"], ["dev", "staging"])
        self.assertIs(manifest["acceptsChanges"], True)
        self.assertEqual(manifest["needs"], [])
        release._load_and_validate_manifest(self.root / "releases" / "rel-a", "rel-a")

    def test_new_without_the_developers_choice_lists_the_open_folders_and_refuses(self) -> None:
        self._bundle("rel-open", [so.PKG_A])
        self._set("rel-open", features=["Payment methods"])
        self._bundle("rel-closed", [so.PKG_D])
        self._set("rel-closed", acceptsChanges=False)
        for argv in (["new", "rel-a"], ["new", "rel-a", *self.FLAGS]):
            with self.subTest(argv=argv):
                code, out, err = self._run_cli(argv)
                self.assertEqual(code, 1)
                self.assertIn("1- rel-open", out)
                self.assertIn("features: Payment methods", out)
                self.assertNotIn("rel-closed", out)
                self.assertIn("ask the developer which folder to use", err)
                self.assertFalse((self.root / "releases" / "rel-a").exists())

    def test_new_requires_a_feature_and_valid_environments(self) -> None:
        cases = (
            (("--environments", "dev"), "--feature"),
            (("--feature", " ", "--environments", "dev"), "--feature"),
            (("--feature", "x"), "--environments"),
            (("--feature", "x", "--environments", "dev,test"), "--environments"),
            (("--feature", "x", "--environments", "dev,prod"), 'without "staging"'),
        )
        for flags, expected in cases:
            with self.subTest(flags=flags):
                code, _, err = self._run_cli(["new", "rel-a", *flags, "--developer-chose-new"])
                self.assertEqual(code, 2)
                self.assertIn(expected, err)
                self.assertFalse((self.root / "releases" / "rel-a").exists())


class CompatibilityTests(_RulesCase):
    def test_an_old_release_json_and_its_state_files_keep_working(self) -> None:
        self._bundle("rel-old", [so.PKG_A, so.PKG_B])
        self.assertFalse({"needs", "environments", "features", "acceptsChanges"} & set(self._manifest("rel-old")))
        self.assertEqual(self._run_dev("rel-old")[0], 0)
        self.assertEqual(self._run_staging("rel-old")[0], 0)
        self.assertFalse([d for d in self._drivers() if "RELEASE_NEEDS_BEGIN" in d])
        # Adding the fields later leaves the recorded runs valid: nothing is applied again and prod still sees staging.
        self._set("rel-old", features=["Orders"], environments=["dev", "staging", "prod"], acceptsChanges=True, needs=[])
        plan = self._json(["check", "rel-old", "--env", "staging"])
        self.assertEqual((plan["passed"], plan["apply"]), (True, []))
        self.assertEqual(self._json(["check", "rel-old", "--env", "prod"])["stagingProof"], "matched staging")

    def test_the_refusal_json_has_the_keys_of_a_plan(self) -> None:
        self._bundle("rel-a", [so.PKG_A])
        passed = self._json(["check", "rel-a", "--env", "dev"])
        self._set("rel-a", environments=["staging"])
        refused = self._json(["check", "rel-a", "--env", "dev"])
        self.assertEqual(refused["passed"], False)
        for key in ("needs", "warnings", "failures", "notes"):
            self.assertIn(key, passed)
            self.assertIn(key, refused)


if __name__ == "__main__":
    unittest.main()
