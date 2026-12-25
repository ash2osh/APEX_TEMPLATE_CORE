import unittest
from unittest import mock

from scripts import compare_schema
from scripts.schema_catalog import ObjectDefinition, ObjectKey, SchemaInventory, SchemaSnapshot
from scripts.compare_schema import (
    Selection,
    compare_snapshots,
    parse_exact_selector,
    render_report,
    select_objects,
    validate_selector_inputs,
)


def identity(owner, db, service="service-a", container="3", edition="ORA$BASE"):
    return {
        "session_user": owner,
        "current_schema": owner,
        "db_name": db,
        "db_unique_name": db + "_UNIQUE",
        "service_name": service,
        "container_id": container,
        "container_name": "APP_PDB",
        "edition": edition,
        "database_version": "19.0",
    }


def inventory(owner, db, objects, service="service-a"):
    rows = {}
    for name, object_type, extra in objects:
        row = {"owner": owner, "name": name, "type": object_type, "status": "VALID", "last_ddl_time": "2026-09-27T00:00:00"}
        row.update(extra or {})
        rows[ObjectKey(owner, name, object_type, row.get("subobject_name") or "")] = row
    return SchemaInventory(
        identity(owner, db, service), rows,
        {"ownerComplete": True, "path": "OWNER_SESSION", "catalogs": ["ALL_OBJECTS"]},
        "2026-09-28T10:00:00Z", "2026-09-28T10:00:02Z",
    )


def table(owner, name, ddl=None, *, columns=None, dependents=(), valid=True):
    return ObjectDefinition(
        ObjectKey(owner, name, "TABLE"),
        {"columns": columns if columns is not None else [{"name": "ID", "data_type": "NUMBER", "nullable": "N", "column_id": 1}]},
        ddl or f"CREATE TABLE {owner}.{name} (ID NUMBER NOT NULL)",
        tuple(dependents), valid,
    )


def snap(inv, definitions):
    return SchemaSnapshot(inv.identity, inv.objects, {item.key: item for item in definitions}, inv.coverage, inv.started_at, inv.completed_at)


class SelectionTests(unittest.TestCase):
    def test_partition_subobjects_do_not_expand_exact_or_wildcard_roots(self) -> None:
        objects = [
            ("ATTENDANCE", "TABLE", {}),
            ("ATTENDANCE", "TABLE PARTITION", {"subobject_name": "P1"}),
            ("ATTENDANCE", "TABLE PARTITION", {"subobject_name": "P2"}),
            ("ATTENDANCE", "TABLE SUBPARTITION", {"subobject_name": "SP1"}),
            ("ATTENDANCE_I", "INDEX", {}),
            ("ATTENDANCE_I", "INDEX PARTITION", {"subobject_name": "P1"}),
            ("ATTENDANCE_I", "INDEX PARTITION", {"subobject_name": "P2"}),
        ]
        source = inventory("APP_DEV", "DEVDB", objects)
        target = inventory("APP_STAGE", "STAGEDB", objects)
        for exact, patterns, expected in (
            (("ATTENDANCE",), (), (("ATTENDANCE", "TABLE"),)),
            (("ATTENDANCE_I",), (), (("ATTENDANCE_I", "INDEX"),)),
            ((), ("*",), (("ATTENDANCE", "TABLE"), ("ATTENDANCE_I", "INDEX"))),
            ((), ("ATTENDANCE*",), (("ATTENDANCE", "TABLE"), ("ATTENDANCE_I", "INDEX"))),
        ):
            with self.subTest(exact=exact, patterns=patterns):
                selected = select_objects(source, target, exact, patterns)
                self.assertEqual(selected.keys, expected)
                self.assertEqual(selected.errors, ())
        # Selection does not discard the owner's partition evidence used for drift checks.
        self.assertEqual(len(source.objects), 7)
        self.assertEqual(len(target.objects), 7)

    def test_patterns_use_union_and_literal_underscore(self) -> None:
        source = inventory("APP_DEV", "DEVDB", [
            ("HR_DEPARTMENTS", "TABLE", {}), ("HRX_EMPLOYEES", "TABLE", {}), ("GL_CODES", "TABLE", {}),
        ])
        target = inventory("APP_STAGE", "STAGEDB", [
            ("HR_EMPLOYEES", "TABLE", {}), ("HRX_EMPLOYEES", "TABLE", {}), ("GL_CODES", "TABLE", {}),
        ])

        selection = select_objects(source, target, (), ("HR_*", "GL_*"))

        self.assertNotIn(("HRX_EMPLOYEES", "TABLE"), selection.keys)
        self.assertIn(("HR_EMPLOYEES", "TABLE"), selection.keys)
        self.assertEqual(selection.keys, (("GL_CODES", "TABLE"), ("HR_DEPARTMENTS", "TABLE"), ("HR_EMPLOYEES", "TABLE")))

    def test_wildcard_omits_lob_storage_objects_represented_by_table_ddl(self) -> None:
        source = inventory("APP_DEV", "DEVDB", [
            ("HR_USERS", "TABLE", {}), ("SYS_LOB00000101C00001$$", "LOB", {}),
        ])
        target = inventory("APP_STAGE", "STAGEDB", [
            ("HR_USERS", "TABLE", {}), ("SYS_LOB00000202C00001$$", "LOB", {}),
        ])

        selection = select_objects(source, target, (), ("*",))

        self.assertEqual(selection.keys, (("HR_USERS", "TABLE"),))
        self.assertEqual(selection.errors, ())

    def test_wildcard_omits_subobject_rows_as_comparison_roots(self) -> None:
        source = inventory("APP_DEV", "DEVDB", [("HR_USERS", "TABLE", {})])
        target = inventory("APP_STAGE", "STAGEDB", [("HR_USERS", "TABLE", {})])
        for observed in (source, target):
            owner = observed.identity["current_schema"]
            observed.objects[ObjectKey(owner, "HR_USERS_PART1", "TABLE", "HR_USERS_PART1")] = {
                "owner": owner, "name": "HR_USERS_PART1", "type": "TABLE", "status": "VALID",
            }

        selection = select_objects(source, target, (), ("*",))

        self.assertEqual(selection.keys, (("HR_USERS", "TABLE"),))

    def test_exact_selectors_fold_unquoted_preserve_quoted_and_qualify_type(self) -> None:
        self.assertEqual(parse_exact_selector("customers"), ("CUSTOMERS", None))
        self.assertEqual(parse_exact_selector('"Customer Details"'), ("Customer Details", None))
        self.assertEqual(parse_exact_selector("TABLE:hr_employees"), ("HR_EMPLOYEES", "TABLE"))
        self.assertEqual(parse_exact_selector('PACKAGE_BODY:"MiXeD"'), ("MiXeD", "PACKAGE BODY"))

    def test_exact_selectors_union_types_and_report_unmatched_inputs(self) -> None:
        source = inventory("APP_DEV", "DEVDB", [("API", "PACKAGE", {}), ("API", "PACKAGE BODY", {}), ("MixedCase", "TABLE", {})])
        target = inventory("APP_STAGE", "STAGEDB", [("API", "PACKAGE", {}), ("API", "PACKAGE BODY", {}), ("MixedCase", "TABLE", {})])

        selection = select_objects(source, target, ("API", '"MixedCase"', "TABLE:NOT_THERE"), ())

        self.assertIn(("API", "PACKAGE BODY"), selection.keys)
        self.assertIn(("MixedCase", "TABLE"), selection.keys)
        self.assertEqual(selection.errors[0]["code"], "NOT_FOUND")

    def test_selecting_identity_sequence_maps_to_its_table(self) -> None:
        source = inventory("APP_DEV", "DEVDB", [("ISEQ$$_100", "SEQUENCE", {"identity_sequence": True, "identity_table_name": "CUSTOMERS"}), ("CUSTOMERS", "TABLE", {})])
        target = inventory("APP_STAGE", "STAGEDB", [("ISEQ$$_900", "SEQUENCE", {"identity_sequence": True, "identity_table_name": "CUSTOMERS"}), ("CUSTOMERS", "TABLE", {})])

        selection = select_objects(source, target, (), ("ISEQ$$_*",))

        self.assertEqual(selection.keys, (("CUSTOMERS", "TABLE"),))

    def test_selector_syntax_rejects_unsafe_patterns_and_unsupported_quotes(self) -> None:
        for pattern in ("HR_%", "HR_?", "HR_[A-Z]", "APP.HR_*", '"Hr_*"', "HR-*"):
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                validate_selector_inputs((), (pattern,))
        for selector in ("", '"unterminated', "APP.TABLE", "A B"):
            with self.subTest(selector=selector), self.assertRaises(ValueError):
                parse_exact_selector(selector)

    def test_a_refused_selector_is_named_on_one_line(self) -> None:
        # A CR or LF in the value used to split the message into lines a log reader takes for two.
        with self.assertRaises(ValueError) as caught:
            parse_exact_selector("name\r\nvalue")
        self.assertEqual(str(caught.exception), "invalid exact object name: name\\r\\nvalue")

    def test_unsupported_matched_types_are_reported_without_silent_skip(self) -> None:
        source = inventory("APP_DEV", "DEVDB", [("REPORT_MV", "MATERIALIZED VIEW", {})])
        target = inventory("APP_STAGE", "STAGEDB", [])

        selection = select_objects(source, target, (), ("REPORT_*",))

        self.assertIn(("REPORT_MV", "MATERIALIZED VIEW"), selection.keys)
        self.assertTrue(any(error["code"] == "UNSUPPORTED_TYPE" for error in selection.errors))


class ComparisonTests(unittest.TestCase):
    def test_missing_extra_and_different_definition_are_actionable(self) -> None:
        source_inv = inventory("APP_DEV", "DEVDB", [("HR_DEPARTMENTS", "TABLE", {}), ("HR_COMMON", "TABLE", {}), ("HRX_EMPLOYEES", "TABLE", {})])
        target_inv = inventory("APP_STAGE", "STAGEDB", [("HR_EMPLOYEES", "TABLE", {}), ("HR_COMMON", "TABLE", {}), ("HRX_EMPLOYEES", "TABLE", {})])
        selection = select_objects(source_inv, target_inv, (), ("HR_*",))
        source_defs = [table("APP_DEV", "HR_DEPARTMENTS"), table("APP_DEV", "HR_COMMON")]
        target_defs = [table("APP_STAGE", "HR_EMPLOYEES"), table("APP_STAGE", "HR_COMMON", "CREATE TABLE APP_STAGE.HR_COMMON (ID NUMBER, STATUS VARCHAR2(8))")]

        report = compare_snapshots(snap(source_inv, source_defs), snap(target_inv, target_defs), selection)

        kinds = [item["kind"] for item in report.differences]
        self.assertIn("MISSING_ON_TARGET", kinds)
        self.assertIn("EXTRA_ON_TARGET", kinds)
        self.assertIn("DIFFERENT_DEFINITION", kinds)
        self.assertNotIn("HRX_EMPLOYEES", [item.get("name") for item in report.differences])
        self.assertEqual(report.exit_code, 1)

    def test_table_dependents_are_compared_even_when_their_names_do_not_match_selector(self) -> None:
        source_inv = inventory("APP_DEV", "DEVDB", [("ORDERS", "TABLE", {})])
        target_inv = inventory("APP_STAGE", "STAGEDB", [("ORDERS", "TABLE", {})])
        selection = select_objects(source_inv, target_inv, ("ORDERS",), ())
        source_root = table("APP_DEV", "ORDERS", dependents=(ObjectKey("APP_DEV", "ORDERS_PK", "CONSTRAINT"),))
        target_root = table("APP_STAGE", "ORDERS")
        source_child = ObjectDefinition(ObjectKey("APP_DEV", "ORDERS_PK", "CONSTRAINT"), {"status": "ENABLED", "validated": "VALIDATED"}, "ALTER TABLE APP_DEV.ORDERS ADD CONSTRAINT ORDERS_PK PRIMARY KEY (ID)", (), True)

        report = compare_snapshots(snap(source_inv, [source_root, source_child]), snap(target_inv, [target_root]), selection)

        self.assertTrue(any(item["kind"] == "MISSING_ON_TARGET" and item["object_type"] == "CONSTRAINT" for item in report.differences))
        self.assertEqual(report.exit_code, 1)

    def test_external_references_do_not_expand_selection(self) -> None:
        source_inv = inventory("APP_DEV", "DEVDB", [("V", "VIEW", {})])
        target_inv = inventory("APP_STAGE", "STAGEDB", [("V", "VIEW", {})])
        selection = select_objects(source_inv, target_inv, ("V",), ())
        self.assertEqual(selection.keys, (("V", "VIEW"),))

    def test_invalid_object_and_incomplete_coverage_use_exit_priority_two(self) -> None:
        source_inv = inventory("APP_DEV", "DEVDB", [("A", "TABLE", {}), ("P", "PROCEDURE", {})])
        target_inv = inventory("APP_STAGE", "STAGEDB", [("B", "TABLE", {}), ("P", "PROCEDURE", {})])
        selection = Selection((("A", "TABLE"), ("B", "TABLE"), ("P", "PROCEDURE")), ({"code": "UNSUPPORTED_TYPE", "name": "M", "type": "MATERIALIZED VIEW"},))
        source_proc = ObjectDefinition(ObjectKey("APP_DEV", "P", "PROCEDURE"), {}, "CREATE PROCEDURE APP_DEV.P AS BEGIN NULL; END;", (), False)
        target_proc = ObjectDefinition(ObjectKey("APP_STAGE", "P", "PROCEDURE"), {}, "CREATE PROCEDURE APP_STAGE.P AS BEGIN NULL; END;", (), True)

        report = compare_snapshots(
            snap(source_inv, [table("APP_DEV", "A"), source_proc]),
            snap(target_inv, [table("APP_STAGE", "B"), target_proc]),
            selection,
        )

        kinds = {item["kind"] for item in report.differences}
        self.assertTrue({"MISSING_ON_TARGET", "EXTRA_ON_TARGET", "INVALID_OBJECT", "UNKNOWN/UNSUPPORTED"}.issubset(kinds))
        self.assertEqual(report.exit_code, 2)

    def test_same_database_aliases_are_rejected_as_self_comparison(self) -> None:
        source_inv = inventory("APP_DEV", "DEVDB", [("T", "TABLE", {})], service="alias-one")
        target_inv = inventory("APP_DEV", "DEVDB", [("T", "TABLE", {})], service="alias-two")
        selection = select_objects(source_inv, target_inv, ("T",), ())

        report = compare_snapshots(snap(source_inv, [table("APP_DEV", "T")]), snap(target_inv, [table("APP_DEV", "T")]), selection)

        self.assertEqual(report.exit_code, 2)
        self.assertTrue(any(item["code"] == "SELF_COMPARISON" for item in report.selection["errors"]))

    def test_a_missing_definition_is_named_and_a_failed_snapshot_is_reported_once(self) -> None:
        source_inv = inventory("APP_DEV", "DEVDB", [("P", "PROCEDURE", {}), ("Q", "PROCEDURE", {})])
        target_inv = inventory("APP_STAGE", "STAGEDB", [("P", "PROCEDURE", {}), ("Q", "PROCEDURE", {})])
        keys = (("P", "PROCEDURE"), ("Q", "PROCEDURE"))
        failed = {"code": "SNAPSHOT_UNAVAILABLE", "side": "source", "message": "ORA-20992"}
        report = compare_snapshots(snap(source_inv, []), snap(target_inv, []), Selection(keys, (failed,)))
        text = render_report(report, "text")
        self.assertIn("UNKNOWN/UNSUPPORTED [SNAPSHOT_UNAVAILABLE] source: ORA-20992", text)
        self.assertIn("UNKNOWN/UNSUPPORTED [MISSING_SELECTED_DEFINITION] target PROCEDURE P: ", text)
        self.assertNotIn("[MISSING_SELECTED_DEFINITION] source", text)
        self.assertEqual(report.exit_code, 2)

    def test_an_object_whose_definition_was_not_read_is_not_called_missing_or_extra(self) -> None:
        source_inv = inventory("APP_DEV", "DEVDB", [("T1", "TABLE", {}), ("T2", "TABLE", {})])
        target_inv = inventory("APP_STAGE", "STAGEDB", [("T1", "TABLE", {}), ("T3", "TABLE", {})])
        keys = (("T1", "TABLE"), ("T2", "TABLE"), ("T3", "TABLE"))
        failed = {"code": "SNAPSHOT_UNAVAILABLE", "side": "source", "message": "ORA-20992"}
        report = compare_snapshots(
            snap(source_inv, []), snap(target_inv, [table("APP_STAGE", "T1"), table("APP_STAGE", "T3")]),
            Selection(keys, (failed,)),
        )
        self.assertEqual([item["name"] for item in report.differences if item["kind"] == "EXTRA_ON_TARGET"], ["T3"])
        self.assertEqual(report.exit_code, 2)

    # ALL_OBJECTS lists no constraint, and a generated index has another name in each database.
    def test_a_constraint_or_generated_index_of_an_unread_table_is_not_called_missing(self) -> None:
        def part(name: str, kind: str, generated: str) -> ObjectDefinition:
            ddl = {"CONSTRAINT": f'ALTER TABLE "APP_DEV"."T1" ADD CONSTRAINT "{name}" PRIMARY KEY ("ID")',
                   "INDEX": f'CREATE UNIQUE INDEX "APP_DEV"."{name}" ON "APP_DEV"."T1" ("ID")'}[kind]
            return ObjectDefinition(ObjectKey("APP_DEV", name, kind), {"table_name": "T1", "generated": generated}, ddl, (), True)

        source_inv = inventory("APP_DEV", "DEVDB", [("T1", "TABLE", {}), ("SYS_C001", "INDEX", {})])
        target_inv = inventory("APP_STAGE", "STAGEDB", [("T1", "TABLE", {}), ("SYS_C009", "INDEX", {})])
        parts = [part("SYS_C001", "INDEX", "Y"), part("SYS_C001", "CONSTRAINT", "GENERATED NAME"), part("T1_PK", "CONSTRAINT", "USER NAME")]
        failed = {"code": "SNAPSHOT_UNAVAILABLE", "side": "target", "message": "ORA-20992"}
        for read, errors, expected in (
            ([], (failed,), []),
            ([table("APP_STAGE", "T1")], (failed,), []),  # the snapshot stopped after the table
            ([], (), []),
            # Everything was read: the parts are missing, and SYS_C009 belongs to a table that was not selected.
            ([table("APP_STAGE", "T1")], (), [("SYS_C001", "CONSTRAINT"), ("SYS_C001", "INDEX"), ("T1_PK", "CONSTRAINT")]),
        ):
            with self.subTest(read=len(read), errors=len(errors)):
                report = compare_snapshots(
                    snap(source_inv, [table("APP_DEV", "T1"), *parts]), snap(target_inv, read), Selection((("T1", "TABLE"),), errors))
                missing = [(item["name"], item["object_type"]) for item in report.differences if item["kind"] == "MISSING_ON_TARGET"]
                self.assertEqual(sorted(missing), expected)

    # Found in the second review of 2026-12-24: every object that was not selected counted as "not read".
    def test_an_index_missing_on_the_target_is_reported_although_another_table_has_one_of_that_name(self) -> None:
        def index(owner: str) -> ObjectDefinition:
            return ObjectDefinition(ObjectKey(owner, "ORDERS_I", "INDEX"), {"table_name": "ORDERS"},
                                    f'CREATE INDEX "{owner}"."ORDERS_I" ON "{owner}"."ORDERS" ("ID")', (), True)

        rows = [("ORDERS", "TABLE", {}), ("ORDERS_I", "INDEX", {}), ("ORDERS_OLD", "TABLE", {})]
        for source_parts, target_parts, kind in (
            ([index("APP_DEV")], [], "MISSING_ON_TARGET"), ([], [index("APP_STAGE")], "EXTRA_ON_TARGET"),
        ):
            with self.subTest(kind):
                report = compare_snapshots(
                    snap(inventory("APP_DEV", "DEVDB", rows), [table("APP_DEV", "ORDERS"), *source_parts]),
                    snap(inventory("APP_STAGE", "STAGEDB", rows), [table("APP_STAGE", "ORDERS"), *target_parts]),
                    Selection((("ORDERS", "TABLE"),), ()),
                )
                self.assertEqual([(item["kind"], item["name"]) for item in report.differences], [(kind, "ORDERS_I")])
                self.assertEqual(report.exit_code, 1)

    def test_self_comparison_does_not_report_missing_selected_definitions(self) -> None:
        source_inv = inventory("APP_DEV", "DEVDB", [("T", "TABLE", {})])
        target_inv = inventory("APP_DEV", "DEVDB", [("T", "TABLE", {})])
        selection = select_objects(source_inv, target_inv, ("T",), ())

        report = compare_snapshots(snap(source_inv, []), snap(target_inv, []), selection)

        self.assertEqual(report.exit_code, 2)
        self.assertFalse(report.coverage["complete"])
        self.assertEqual([item["code"] for item in report.differences], ["SELF_COMPARISON"])
        self.assertFalse(any(item["code"] == "MISSING_SELECTED_DEFINITION" for item in report.differences))


class EnvironmentReportTextTests(unittest.TestCase):
    # Seen live 2026-12-24: 14,204 of the 14,304 lines of a compare-env report were identical public synonyms.
    def test_identical_records_are_counted_in_text_and_listed_in_json(self) -> None:
        side = {"environment": "dev", "schema": "APP"}
        identical = [{"classification": "identical", "section": "synonyms", "name": f"PUBLIC.S{n}"} for n in range(1200)]
        report = {
            "source": side, "target": side, "readiness": "ready", "exit_code": 0, "blockers": [], "notCompared": [],
            "differences": [{"classification": "different", "section": "tables", "name": "T1", "fields": ["status"]}],
            "identical": [{"classification": "identical", "section": "roles", "name": "R1"}, *identical],
        }
        text = compare_schema.render_environment_report(report, "text")
        self.assertIn("  different: tables T1 (fields: status)", text)
        self.assertIn("  roles: 1\n  synonyms: 1200\n  (--format json lists each one)", text)
        self.assertNotIn("PUBLIC.S1", text)
        self.assertIn("- synonyms: 1200", compare_schema.render_environment_report(report, "markdown"))
        self.assertIn("PUBLIC.S1199", compare_schema.render_environment_report(report, "json"))

    def test_emit_dba_script_uses_ptype_db_for_role_network_aces(self) -> None:
        report = {
            "source": {"environment": "dev", "schema": "APP_DEV"},
            "target": {"environment": "prod", "schema": "APP_PROD"},
            "differences": [
                {
                    "section": "network-aces",
                    "name": "api.example.com",
                    "classification": "missing on target",
                    "source": {
                        "host": "api.example.com",
                        "principal": "APP_ROLE",
                        "principal_type": "ROLE",
                        "grant_type": "GRANT",
                        "inverted_principal": "NO",
                        "privilege": "connect",
                    },
                }
            ],
            "blockers": [],
            "notCompared": [],
        }
        script = compare_schema.emit_dba_script(report)
        self.assertIn("principal_type => XS_ACL.PTYPE_DB", script)
        self.assertNotIn("PTYPE_ROLE", script)

    def test_run_compare_env_passes_scope_prefixes_to_dba_capture_and_deduplicates_identity_blocker(self) -> None:
        calls: list[tuple[bool, dict]] = []

        def fake_capture(target, env, sections, run_dir, **kwargs):
            calls.append((bool(kwargs.get("dba_capture")), dict(kwargs)))
            return {
                "environment": env,
                "schema": target.schema,
                "identity": {
                    "db_unique_name": "DB1",
                    "container_id": "1",
                    "container_name": "PDB1",
                    "schema": target.schema,
                    "current_schema": target.schema,
                    "edition": "ORA$BASE",
                },
                "sections": {},
            }

        env = {
            "DB_ENVIRONMENT": "development",
            "CODE_SQLCL_CONNECTION": "dev_conn",
            "CODE_SCHEMA": "APP",
            "CODE_EXPECTED_USER": "APP",
            "DEV_DBA_SQLCL_CONNECTION": "dev_dba",
            "STAGING_SQLCL_CONNECTION": "stg_conn",
            "STAGING_SCHEMA": "APP",
            "STAGING_EXPECTED_USER": "APP",
            "TABLES_PREFIXES": "XX_",
            "CODE_PREFIXES": "PKG_",
        }
        with mock.patch.object(compare_schema, "require_sqlcl_26_3", return_value=None):
            code = compare_schema.main_compare_env(
                ["--from", "dev", "--to", "staging", "--section", "object-grants", "--format", "json"],
                environ=env,
                capture_environment_fn=fake_capture,
            )
        self.assertEqual(code, 2)
        dba_calls = [kw for is_dba, kw in calls if is_dba]
        self.assertEqual(len(dba_calls), 1)
        self.assertEqual(dba_calls[0].get("scope_prefixes"), ("XX_", "PKG_"))


if __name__ == "__main__":
    unittest.main()
