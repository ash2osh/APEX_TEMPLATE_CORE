"""Offline tests for bundle order, supersedes links, duplicate objects and `release order` (scripts/release.py).

ASHARIF 2026-11-30: uses the fake SQLcl and BASE_ENV from test_release.py; no live database.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

import _test_subprocess_safety  # noqa: F401
import fake_sqlcl
import test_release as tr

from scripts import release, release_state


def _package(name: str, value: str) -> str:
    """A package body the fake SQLcl records under its name (CREATE OR REPLACE + END + slash)."""
    return (
        f"CREATE OR REPLACE PACKAGE BODY {name} AS\n"
        f"  FUNCTION get_count RETURN NUMBER IS BEGIN RETURN {value}; END;\n"
        f"END {name};\n/\n"
    )


# (file under 02-code, package name, source). B2 is the same object as B with different content.
PKG_A = ("a.sql", "PKG_A", _package("PKG_A", "1"))
PKG_B = ("b.sql", "PKG_B", _package("PKG_B", "2"))
PKG_C = ("c.sql", "PKG_C", _package("PKG_C", "3"))
PKG_B2 = ("b2.sql", "PKG_B", _package("PKG_B", "20"))
PKG_D = ("d.sql", "PKG_D", _package("PKG_D", "4"))


def _default_state() -> dict[str, Any]:
    def env(db: str, user: str, con: str) -> dict[str, Any]:
        return {
            "identity": {
                "session_user": user,
                "current_schema": "APP_CODE",
                "db_name": db,
                "db_unique_name": f"{db}_UNQ",
                "service_name": f"{db.lower()}_svc",
                "con_name": con,
            },
            "objects": {},
            "beforeInvalids": [],
            "afterInvalids": [],
            "codeErrors": [],
        }

    dev = env("DEVDB", "APP_CODE", "DEVPDB")
    dev["replaceOnApply"] = True
    return {
        "connMap": {"dev_conn": "dev", "stage_conn": "staging", "prod_conn": "prod"},
        "envs": {"dev": dev, "staging": env("STAGEDB", "APP_LOGIN", "STAGEPDB"), "prod": env("PRODDB", "APP_LOGIN", "PRODPDB")},
    }


class SupersedeOrderTests(unittest.TestCase):
    """Two or three bundles in one temp repo; every CLI call goes through release.main with the fake SQLcl."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / "scripts").mkdir()
        self.bin_dir = self.root / "fake_bin"
        self.state_file = self.root / "fake_state.json"
        self.state_file.write_text(json.dumps(_default_state()), encoding="utf-8", newline="\n")
        tr._write_fake_sqlcl(self.bin_dir, self.state_file)

    # ---- helpers -------------------------------------------------------------------------------

    def _read_state(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def _write_state(self, state: dict[str, Any]) -> None:
        self.state_file.write_text(json.dumps(state), encoding="utf-8", newline="\n")

    def _reset_calls(self) -> None:
        state = self._read_state()
        state["calls"] = []
        state["appliedSteps"] = []
        self._write_state(state)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        proc_env = fake_sqlcl.environment(self.bin_dir, SQLCL_PERSISTENT_SESSIONS="0")
        with (
            mock.patch.dict(os.environ, proc_env, clear=False),
            mock.patch("builtins.input", side_effect=AssertionError("release must never call input()")),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = release.main(["--repo-root", str(self.root), *argv], environ=dict(tr.BASE_ENV))
        return code, out.getvalue(), err.getvalue()

    def _json(self, argv: list[str]) -> dict[str, Any]:
        code, out, err = self._run_cli([*argv, "--format", "json"])
        self.assertIn(code, (0, 1), err)
        return json.loads(out)

    def _bundle(
        self,
        slug: str,
        codes: Sequence[tuple[str, str, str]],
        *,
        status: str = "draft",
        after: Sequence[str] | None = None,
    ) -> Path:
        """Write releases/<slug> with one code entry per (file, package, source); all are APP_CODE PACKAGE BODY."""
        bundle = self.root / "releases" / slug
        for sub in ("01-ddl", "02-code", "03-ords", "04-verify"):
            (bundle / sub).mkdir(parents=True, exist_ok=True)
        entries: list[dict[str, Any]] = []
        for rel, name, text in codes:
            (bundle / "02-code" / rel).write_text(text, encoding="utf-8", newline="\n")
            entries.append({
                "schema": "APP_CODE",
                "file": f"02-code/{rel}",
                "objectType": "PACKAGE BODY",
                "objectName": name,
                "mode": "replace",
            })
        manifest: dict[str, Any] = {
            "schemaVersion": 1,
            "slug": slug,
            "status": status,
            "createdAt": "2026-11-30T00:00:00Z",
            "schemas": ["APP_CODE"],
            "ddl": [],
            "code": entries,
            "ords": [],
            "verify": [],
            "apps": [],
            "forbiddenPatterns": [],
        }
        if after is not None:
            manifest["after"] = list(after)
        (bundle / "release.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8", newline="\n")
        return bundle

    def _manifest(self, slug: str) -> dict[str, Any]:
        return json.loads((self.root / "releases" / slug / "release.json").read_text(encoding="utf-8"))

    def _save_manifest(self, slug: str, manifest: Mapping[str, Any]) -> None:
        (self.root / "releases" / slug / "release.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8", newline="\n")

    def _set_status(self, slug: str, status: str) -> None:
        manifest = self._manifest(slug)
        manifest["status"] = status
        self._save_manifest(slug, manifest)

    def _set_link(self, slug: str, rel: str, key: str, value: Any) -> None:
        """Set (value) or remove (None) supersedes / supersededBy on the code entry whose file is 02-code/<rel>."""
        manifest = self._manifest(slug)
        for entry in manifest["code"]:
            if entry["file"] == f"02-code/{rel}":
                if value is None:
                    entry.pop(key, None)
                else:
                    entry[key] = value
                break
        else:
            raise AssertionError(f"no code entry 02-code/{rel} in {slug}")
        self._save_manifest(slug, manifest)

    def _run_dev(self, slug: str) -> tuple[int, str, str]:
        return self._run_cli(["run", slug, "--env", "dev", "--confirm-target", "DEVDB_UNQ"])

    def _run_staging(self, slug: str) -> tuple[int, str, str]:
        return self._run_cli(["run", slug, "--env", "staging", "--confirm-target", "STAGEDB_UNQ"])

    def _state_record(self, slug: str, env: str) -> dict[str, Any]:
        return json.loads((self.root / "releases" / slug / "state" / f"{env}.json").read_text(encoding="utf-8"))

    def _write_env_state(self, slug: str, env: str) -> None:
        """A minimal state record, enough for the order gate and `release order --env`."""
        release_state.write_state(
            self.root / "releases" / slug,
            env,
            {"schemaVersion": 1, "slug": slug, "env": env, "lastRun": {}, "steps": {}, "apps": {}},
        )

    def _write_order(self, lines: Sequence[str]) -> None:
        (self.root / "releases").mkdir(exist_ok=True)
        (self.root / "releases" / "ORDER.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    def _link_example(self) -> None:
        """rel-new B2 supersedes rel-old B, and rel-old B is superseded by rel-new B2 (both sides)."""
        self._set_link("rel-new", "b2.sql", "supersedes", [{"bundle": "rel-old", "file": "02-code/b.sql"}])
        self._set_link("rel-old", "b.sql", "supersededBy", {"bundle": "rel-new", "file": "02-code/b2.sql"})

    def _example_bundles(self) -> None:
        self._bundle("rel-old", [PKG_A, PKG_B, PKG_C])
        self._bundle("rel-new", [PKG_B2, PKG_D])

    # ---- 1. the example from the spec ----------------------------------------------------------

    def test_example_supersedes_applies_older_then_newer(self) -> None:
        self._example_bundles()
        for slug in ("rel-old", "rel-new"):
            code, out, _ = self._run_cli(["check", slug, "--env", "dev"])
            self.assertEqual(code, 1, out)
            self.assertIn("APP_CODE.PKG_B (PACKAGE BODY) is also installed by", out)
        code, out, _ = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertIn("rel-new/02-code/b2.sql with different content", out)
        code, out, _ = self._run_cli(["check", "rel-new", "--env", "dev"])
        self.assertIn("rel-old/02-code/b.sql with different content", out)

        self._link_example()
        code, out, err = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("superseded  02-code/b.sql  (by rel-new/02-code/b2.sql)", out)
        plan = self._json(["check", "rel-old", "--env", "dev"])
        self.assertEqual(plan["apply"], ["02-code/a.sql", "02-code/c.sql"])
        self.assertEqual(plan["superseded"], [{"file": "02-code/b.sql", "by": {"bundle": "rel-new", "file": "02-code/b2.sql"}}])

        # Review of #45: supersedes does not gate the run order (the superseded step never applies).
        code, out, err = self._run_cli(["check", "rel-new", "--env", "dev"])
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("must run on dev", out)

        self._reset_calls()
        code, out, err = self._run_dev("rel-old")
        self.assertEqual(code, 0, out + err)
        self.assertIn("superseded  02-code/b.sql  (by rel-new/02-code/b2.sql)", out)
        state = self._read_state()
        self.assertEqual(state["appliedSteps"], ["02-code/a.sql", "02-code/c.sql"])
        self.assertNotIn("PACKAGE BODY:PKG_B", state["envs"]["dev"]["objects"])
        self.assertNotIn("02-code/b.sql", self._state_record("rel-old", "dev")["steps"])

        self._reset_calls()
        code, out, err = self._run_dev("rel-new")
        self.assertEqual(code, 0, out + err)
        state = self._read_state()
        self.assertEqual(state["appliedSteps"], ["02-code/b2.sql", "02-code/d.sql"])
        self.assertIn("RETURN 20", state["envs"]["dev"]["objects"]["PACKAGE BODY:PKG_B"]["source"])

    # ---- 2. one side only, and a deployed older bundle ------------------------------------------

    def test_one_sided_link_is_refused_with_hint_and_deployed_older_accepts_supersedes(self) -> None:
        self._example_bundles()
        self._set_link("rel-new", "b2.sql", "supersedes", {"bundle": "rel-old", "file": "02-code/b.sql"})
        code, out, _ = self._run_cli(["check", "rel-new", "--env", "dev"])
        self.assertEqual(code, 1)
        self.assertIn("both sides are required while releases/rel-old is not deployed", out)
        self.assertIn(
            'add this line to the code entry for "02-code/b.sql" in releases/rel-old/release.json: '
            '"supersededBy": {"bundle": "rel-new", "file": "02-code/b2.sql"}',
            out,
        )
        code, out, _ = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertEqual(code, 1)
        self.assertIn("rel-new/02-code/b2.sql supersedes 02-code/b.sql here", out)

        # The older bundle is locked (deployed): its B entry needs no supersededBy, the newer side is enough.
        self._set_status("rel-old", "deployed")
        code, out, err = self._run_cli(["check", "rel-new", "--env", "dev"])
        self.assertEqual(code, 0, out + err)
        plan = self._json(["check", "rel-new", "--env", "dev"])
        self.assertEqual(plan["apply"], ["02-code/b2.sql", "02-code/d.sql"])
        self.assertEqual(plan["failures"], [])

    # ---- 3. identical duplicate content is a note only -----------------------------------------

    def test_identical_duplicate_is_a_note_not_a_failure(self) -> None:
        self._bundle("rel-old", [PKG_A, PKG_B, PKG_C])
        self._bundle("rel-new", [("a2.sql", "PKG_A", PKG_A[2]), PKG_D])
        code, out, err = self._run_cli(["check", "rel-new", "--env", "dev"])
        self.assertEqual(code, 0, out + err)
        self.assertIn(
            "NOTE: APP_CODE.PKG_A (PACKAGE BODY) is also installed by rel-old/02-code/a.sql with identical content",
            out,
        )
        plan = self._json(["check", "rel-new", "--env", "dev"])
        self.assertEqual(plan["failures"], [])
        self.assertEqual(
            plan["duplicateNotes"],
            ["APP_CODE.PKG_A (PACKAGE BODY) is also installed by rel-old/02-code/a.sql with identical content"],
        )
        code, _, err = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertEqual(code, 0, err)

    # ---- 4. superseded steps: state, staging proof and drift -----------------------------------

    def test_superseded_step_keeps_its_record_and_is_never_drift_checked(self) -> None:
        # rel-old applies B before rel-new exists; rel-new is added afterwards and then links to it
        self._bundle("rel-old", [PKG_A, PKG_B, PKG_C])
        self.assertEqual(self._run_dev("rel-old")[0], 0)
        before = self._state_record("rel-old", "dev")["steps"]["02-code/b.sql"]
        self.assertIn("liveSha256", before)

        self._bundle("rel-new", [PKG_B2, PKG_D])
        self._link_example()
        # rel-new installed a different body for PKG_B; the old bundle must not treat that as drift
        state = self._read_state()
        state["envs"]["dev"]["objects"]["PACKAGE BODY:PKG_B"]["source"] = "CHANGED BY REL-NEW"
        self._write_state(state)
        plan = self._json(["check", "rel-old", "--env", "dev"])
        self.assertEqual(plan["drifted"], [])
        self.assertEqual(plan["apply"], [])

        # a changed sibling runs; the superseded B record stays exactly as it was
        (self.root / "releases" / "rel-old" / "02-code" / "a.sql").write_text(_package("PKG_A", "9"), encoding="utf-8", newline="\n")
        self._reset_calls()
        code, out, err = self._run_dev("rel-old")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self._read_state()["appliedSteps"], ["02-code/a.sql"])
        self.assertEqual(self._state_record("rel-old", "dev")["steps"]["02-code/b.sql"], before)

        # status shows the marker in every environment column
        code, out, err = self._run_cli(["status", "rel-old"])
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r"02-code/b\.sql\s+superseded\s+superseded\s+superseded")
        doc = self._json(["status", "rel-old"])
        self.assertEqual(doc["superseded"][0]["file"], "02-code/b.sql")

    def test_superseded_step_does_not_make_a_staged_bundle_stale(self) -> None:
        self._example_bundles()
        self._link_example()
        code, out, err = self._run_staging("rel-old")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self._manifest("rel-old")["status"], "staged")
        listed = self._json(["list"])
        entry = next(item for item in listed["draft"] if item["slug"] == "rel-old")
        self.assertEqual(entry["effectiveStatus"], "staged")
        self.assertEqual(entry["notOnStaging"], [])

    # ---- 5. release order -------------------------------------------------------------------------

    def test_order_is_topological_and_ties_follow_slug_then_order_file(self) -> None:
        self._bundle("b-base", [PKG_A])
        self._bundle("a-app", [PKG_B])
        self._bundle("c-extra", [PKG_C], after=["a-app"])
        doc = self._json(["order"])
        self.assertEqual([row["slug"] for row in doc["order"]], ["a-app", "b-base", "c-extra"])
        self.assertEqual(doc["order"][2]["dependsOn"], ["a-app"])
        code, out, err = self._run_cli(["order"])
        self.assertEqual(code, 0, err)
        self.assertIn("  1- a-app [draft] (depends on: -)", out)
        self.assertIn("  3- c-extra [draft] (depends on: a-app)", out)

        # ORDER.txt breaks ties: b-base is listed first, so it runs before a-app
        self._write_order(["b-base", "c-extra", "a-app"])
        self.assertEqual([row["slug"] for row in self._json(["order"])["order"]], ["b-base", "a-app", "c-extra"])

    def test_order_refuses_a_cycle_and_names_its_bundles(self) -> None:
        self._bundle("x-one", [("one.sql", "PKG_E", _package("PKG_E", "5"))], after=["x-two"])
        self._bundle("x-two", [("two.sql", "PKG_F", _package("PKG_F", "6"))], after=["x-one"])
        code, out, err = self._run_cli(["order"])
        self.assertEqual(code, 1)
        self.assertIn("cycle", err)
        self.assertIn("x-one", err)
        self.assertIn("x-two", err)

    def test_order_env_filter_write_and_check_against_order_file(self) -> None:
        self._bundle("b-base", [PKG_A])
        self._bundle("a-app", [PKG_B])
        self._bundle("c-extra", [PKG_C], after=["a-app"])
        self._write_env_state("a-app", "dev")

        # --env dev: only bundles without a dev state record
        doc = self._json(["order", "--env", "dev"])
        self.assertEqual([row["slug"] for row in doc["order"]], ["b-base", "c-extra"])

        # check refuses a bundle missing from ORDER.txt, and one listed before its dependency
        self._write_order(["b-base", "a-app"])
        code, out, _ = self._run_cli(["check", "c-extra", "--env", "dev"])
        self.assertEqual(code, 1)
        self.assertIn("releases/ORDER.txt does not list c-extra; add it with: release order --write", out)
        self._write_order(["b-base", "c-extra", "a-app"])
        code, out, _ = self._run_cli(["check", "c-extra", "--env", "dev"])
        self.assertEqual(code, 1)
        self.assertIn("releases/ORDER.txt lists c-extra before its dependency a-app", out)

        # --write keeps the comment header and rewrites every bundle in order
        self._write_order(["# team order", "c-extra", "b-base", "a-app"])
        code, out, err = self._run_cli(["order", "--write"])
        self.assertEqual(code, 0, err)
        text = (self.root / "releases" / "ORDER.txt").read_text(encoding="utf-8")
        self.assertEqual(text, "# team order\n\nb-base\na-app\nc-extra\n")
        self.assertIn("releases/ORDER.txt written with 3 bundle(s)", out)
        self.assertIn("moved c-extra: line 1 -> 3", out)
        self.assertEqual(self._run_cli(["check", "c-extra", "--env", "dev"])[0], 0)

    # ---- 6. validation errors ----------------------------------------------------------------------

    def test_supersedes_must_name_an_existing_bundle_file_and_object(self) -> None:
        self._example_bundles()
        self._set_link("rel-new", "b2.sql", "supersedes", {"bundle": "nope", "file": "02-code/b.sql"})
        code, out, _ = self._run_cli(["check", "rel-new", "--env", "dev"])
        self.assertEqual(code, 1)
        self.assertIn("releases/nope does not exist", out)

        self._set_link("rel-new", "b2.sql", "supersedes", {"bundle": "rel-old", "file": "02-code/zzz.sql"})
        code, out, _ = self._run_cli(["check", "rel-new", "--env", "dev"])
        self.assertIn("releases/rel-old/release.json has no code entry 02-code/zzz.sql", out)

        self._set_link("rel-new", "b2.sql", "supersedes", {"bundle": "rel-old", "file": "02-code/c.sql"})
        code, out, _ = self._run_cli(["check", "rel-new", "--env", "dev"])
        self.assertIn("that entry is APP_CODE.PKG_C (PACKAGE BODY), not APP_CODE.PKG_B (PACKAGE BODY)", out)

    def test_superseded_by_must_point_back(self) -> None:
        self._example_bundles()
        self._set_link("rel-old", "b.sql", "supersededBy", {"bundle": "rel-new", "file": "02-code/b2.sql"})
        code, out, _ = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertEqual(code, 1)
        self.assertIn("is superseded by rel-new/02-code/b2.sql, but that entry's supersedes does not name rel-old/02-code/b.sql", out)

    def test_after_names_must_exist_and_not_be_this_bundle(self) -> None:
        self._bundle("rel-old", [PKG_A], after=["nope"])
        code, out, _ = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertEqual(code, 1)
        self.assertIn("after names nope, but releases/nope does not exist", out)

        self._bundle("rel-self", [PKG_B], after=["rel-self"])
        code, _, err = self._run_cli(["check", "rel-self", "--env", "dev"])
        self.assertEqual(code, 1)
        self.assertIn("cannot name this bundle (rel-self)", err)

    def test_unreadable_bundle_is_a_note_and_duplicate_after_entries_are_refused(self) -> None:
        self._bundle("rel-old", [PKG_A])
        broken = self.root / "releases" / "rel-broken"
        broken.mkdir(parents=True)
        # Review of #45: valid JSON that fails validation is a note unless it names one of this bundle's objects.
        bad = {"slug": "rel-broken", "status": "bogus", "code": [{"schema": "APP_CODE", "file": "02-code/z.sql",
                                                                 "objectType": "PACKAGE BODY", "objectName": "PKG_Z"}]}
        (broken / "release.json").write_text(json.dumps(bad), encoding="utf-8", newline="\n")
        code, out, err = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("NOTE: releases/rel-broken was skipped by the cross-bundle checks", out)

        bad["code"][0]["objectName"] = "pkg_a"
        (broken / "release.json").write_text(json.dumps(bad), encoding="utf-8", newline="\n")
        code, out, _ = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertEqual(code, 1, out)
        self.assertIn("releases/rel-broken (unreadable) also lists APP_CODE.PKG_A (PACKAGE BODY) in 02-code/z.sql", out)

        # JSON that cannot be parsed cannot be compared at all: refuse.
        (broken / "release.json").write_text("{not json", encoding="utf-8", newline="\n")
        code, out, _ = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertEqual(code, 1, out)
        self.assertIn("releases/rel-broken/release.json cannot be parsed, so it cannot be checked for duplicates", out)
        broken.joinpath("release.json").write_text(json.dumps({**bad, "code": []}), encoding="utf-8", newline="\n")

        manifest = self._manifest("rel-old")
        manifest["after"] = ["x-a", "x-a"]
        self._save_manifest("rel-old", manifest)
        code, _, err = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertEqual(code, 1)
        self.assertIn("lists 'x-a' twice", err)

    def test_order_leaves_out_an_unreadable_bundle_and_refuses_to_write(self) -> None:
        self._bundle("rel-old", [PKG_A])
        broken = self.root / "releases" / "rel-broken"
        broken.mkdir(parents=True)
        (broken / "release.json").write_text("{not json", encoding="utf-8", newline="\n")
        code, out, err = self._run_cli(["order"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("NOTE: releases/rel-broken left out of the order", err)
        self.assertIn("rel-old", out)
        code, _, err = self._run_cli(["order", "--write"])
        self.assertEqual(code, 1)
        self.assertIn("not written: fix the unreadable bundle(s) first (rel-broken)", err)
        self.assertFalse((self.root / "releases" / "ORDER.txt").exists())

        manifest = self._manifest("rel-old")
        manifest["after"] = ["rel-broken"]
        self._save_manifest("rel-old", manifest)
        code, _, err = self._run_cli(["order"])
        self.assertEqual(code, 1)
        self.assertIn("depends on rel-broken, whose release.json is unreadable", err)

    def test_supersedes_cannot_name_its_own_bundle(self) -> None:
        self._bundle("rel-old", [PKG_A, PKG_B])
        self._set_link("rel-old", "a.sql", "supersedes", {"bundle": "rel-old", "file": "02-code/b.sql"})
        code, _, err = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertEqual(code, 1)
        self.assertIn("cannot name this bundle (rel-old)", err)

    # ---- 7. collect warns, never refuses ---------------------------------------------------------

    def test_collect_warns_when_another_open_bundle_installs_the_object(self) -> None:
        state = self._read_state()
        state["envs"]["dev"]["objects"]["PACKAGE BODY:PKG_B"] = {"source": tr.DEV_PKG_SOURCE.replace("ORDERS_PKG", "PKG_B")}
        self._write_state(state)
        self._bundle("rel-old", [PKG_A, PKG_B])
        self._bundle("rel-new", [])
        code, out, err = self._run_cli([
            "collect", "rel-new", "--from", "dev", "--schema", "APP_CODE",
            "--object", "PACKAGE_BODY:PKG_B", "--mode", "replace",
        ])
        self.assertEqual(code, 0, err)
        self.assertIn("WARNING: APP_CODE.PKG_B (PACKAGE BODY) is also in rel-old/02-code/b.sql", err)
        self.assertIn("supersedes/supersededBy", err)
        self.assertEqual(len(self._manifest("rel-new")["code"]), 1)


    # ---- 8. review of #45: deployed copies, abandoned drafts, after gate ----------------------

    def _deploy(self, slug: str, at: str) -> None:
        manifest = self._manifest(slug)
        manifest["status"] = "deployed"
        manifest["deployedAt"] = at
        self._save_manifest(slug, manifest)

    def test_older_draft_copy_is_refused_once_the_newer_bundle_is_deployed(self) -> None:
        self._bundle("rel-new", [PKG_B2])
        self._deploy("rel-new", "2026-11-29T10:00:00Z")
        self._bundle("rel-old", [PKG_A, PKG_B])
        self._reset_calls()
        plan = self._json(["check", "rel-old", "--env", "dev"])
        self.assertFalse(plan["passed"])
        self.assertTrue(any(
            "APP_CODE.PKG_B (PACKAGE BODY) differs from the latest deployed copy rel-new/02-code/b2.sql" in f
            and '"supersedes": [{"bundle": "rel-new", "file": "02-code/b2.sql"}]' in f
            for f in plan["failures"]
        ), plan["failures"])
        self.assertEqual(self._read_state().get("calls", []), [], "a gate refusal must not open a database session")
        code, _, err = self._run_dev("rel-old")
        self.assertEqual(code, 1)
        self.assertIn("differs from the latest deployed copy", err)

    def test_a_newer_copy_must_supersede_the_latest_deployed_copy(self) -> None:
        self._bundle("rel-v1", [PKG_B])
        self._deploy("rel-v1", "2026-11-20T10:00:00Z")
        self._bundle("rel-v2", [PKG_B2])
        self._deploy("rel-v2", "2026-11-25T10:00:00Z")
        self._bundle("rel-v3", [("b3.sql", "PKG_B", _package("PKG_B", "30"))])
        # Naming only the older deployed copy is not enough.
        self._set_link("rel-v3", "b3.sql", "supersedes", [{"bundle": "rel-v1", "file": "02-code/b.sql"}])
        plan = self._json(["check", "rel-v3", "--env", "dev"])
        self.assertFalse(plan["passed"])
        self.assertTrue(any("latest deployed copy rel-v2/02-code/b2.sql" in f for f in plan["failures"]), plan["failures"])
        self._set_link("rel-v3", "b3.sql", "supersedes", [{"bundle": "rel-v2", "file": "02-code/b2.sql"}])
        code, out, err = self._run_cli(["check", "rel-v3", "--env", "dev"])
        self.assertEqual(code, 0, out + err)

    def test_identical_to_the_deployed_copy_is_a_note(self) -> None:
        self._bundle("rel-v1", [PKG_B])
        self._deploy("rel-v1", "2026-11-20T10:00:00Z")
        self._bundle("rel-again", [("again.sql", "PKG_B", PKG_B[2])])
        plan = self._json(["check", "rel-again", "--env", "dev"])
        self.assertTrue(plan["passed"], plan["failures"])
        self.assertIn("APP_CODE.PKG_B (PACKAGE BODY) is identical to the deployed copy rel-v1/02-code/b.sql", plan["duplicateNotes"])

    def test_superseding_an_abandoned_draft_does_not_block_and_order_shows_it_closed(self) -> None:
        self._bundle("rel-old", [PKG_B])
        self._bundle("rel-new", [PKG_B2])
        self._link_example()
        code, out, err = self._run_cli(["check", "rel-new", "--env", "staging"])
        self.assertEqual(code, 0, out + err)
        data = self._json(["order", "--env", "staging"])
        self.assertEqual([row["slug"] for row in data["order"]], ["rel-new"])
        data = self._json(["order"])
        self.assertEqual([row["slug"] for row in data["order"]], ["rel-new"])
        code, out, _ = self._run_cli(["check", "rel-old", "--env", "dev"])
        self.assertEqual(code, 0, out)
        self.assertIn("superseded steps are not applied from this bundle", out)

    def test_after_still_gates_the_run(self) -> None:
        self._bundle("rel-old", [PKG_A])
        self._bundle("rel-new", [PKG_D], after=["rel-old"])
        code, out, _ = self._run_cli(["check", "rel-new", "--env", "dev"])
        self.assertEqual(code, 1, out)
        self.assertIn("rel-old must run on dev before rel-new (after in release.json)", out)
        self._write_env_state("rel-old", "dev")
        code, out, err = self._run_cli(["check", "rel-new", "--env", "dev"])
        self.assertEqual(code, 0, out + err)

    def _closed_dependency(self) -> None:
        """rel-later needs rel-old, whose only step was replaced by rel-new, so rel-old has nothing to run."""
        self._bundle("rel-old", [PKG_B])
        self._bundle("rel-new", [PKG_B2])
        self._link_example()
        self._bundle("rel-later", [PKG_D], after=["rel-old"])

    def test_after_a_closed_bundle_waits_for_the_bundle_that_replaced_it(self) -> None:
        self._closed_dependency()
        code, out, _ = self._run_cli(["check", "rel-later", "--env", "staging"])
        self.assertEqual(code, 1, out)
        self.assertIn("rel-new must run on staging before rel-later (it replaces rel-old, which after names)", out)
        self.assertNotIn("releases/rel-old/state/staging.json not found", out)
        self.assertEqual(self._run_staging("rel-new")[0], 0)
        code, out, err = self._run_cli(["check", "rel-later", "--env", "staging"])
        self.assertEqual(code, 0, out + err)

    def test_after_a_closed_bundle_is_met_when_it_ran_before_it_was_closed(self) -> None:
        self._closed_dependency()
        self._write_env_state("rel-old", "dev")
        code, out, err = self._run_cli(["check", "rel-later", "--env", "dev"])
        self.assertEqual(code, 0, out + err)

    def test_running_the_closed_bundle_itself_does_not_stand_in_for_its_replacement(self) -> None:
        # Seen live: the closed bundle ran, applied nothing and wrote its record; rel-later then passed without rel-new.
        self._closed_dependency()
        self.assertEqual(self._run_staging("rel-old")[0], 0)
        code, out, _ = self._run_cli(["check", "rel-later", "--env", "staging"])
        self.assertEqual(code, 1, out)
        self.assertIn("rel-new must run on staging before rel-later (it replaces rel-old, which after names)", out)

    def test_after_a_closed_bundle_that_this_bundle_replaces_is_met(self) -> None:
        self._bundle("rel-old", [PKG_B])
        self._bundle("rel-new", [PKG_B2], after=["rel-old"])
        self._link_example()
        code, out, err = self._run_cli(["check", "rel-new", "--env", "staging"])
        self.assertEqual(code, 0, out + err)

    def test_order_puts_the_replacing_bundle_before_a_bundle_after_the_closed_one(self) -> None:
        self._closed_dependency()
        self.assertEqual([row["slug"] for row in self._json(["order", "--env", "staging"])["order"]], ["rel-new", "rel-later"])
        self._run_cli(["order", "--write"])
        self.assertEqual(self._run_staging("rel-new")[0], 0)
        code, out, err = self._run_cli(["check", "rel-later", "--env", "staging"])
        self.assertEqual(code, 0, out + err)

    def test_a_replacing_bundle_that_itself_waits_for_this_one_makes_no_circle(self) -> None:
        self._closed_dependency()
        manifest = self._manifest("rel-new")
        self._save_manifest("rel-new", {**manifest, "after": ["rel-later"]})
        self.assertEqual([row["slug"] for row in self._json(["order", "--env", "staging"])["order"]], ["rel-later", "rel-new"])
        code, out, err = self._run_cli(["check", "rel-later", "--env", "staging"])
        self.assertEqual(code, 0, out + err)

    def test_collect_names_the_latest_deployed_copy(self) -> None:
        state = self._read_state()
        state["envs"]["dev"]["objects"]["PACKAGE BODY:PKG_B"] = {"source": tr.DEV_PKG_SOURCE.replace("ORDERS_PKG", "PKG_B")}
        self._write_state(state)
        self._bundle("rel-v1", [PKG_B])
        self._deploy("rel-v1", "2026-11-20T10:00:00Z")
        self._bundle("rel-new", [])
        code, _, err = self._run_cli([
            "collect", "rel-new", "--from", "dev", "--schema", "APP_CODE",
            "--object", "PACKAGE_BODY:PKG_B", "--mode", "replace",
        ])
        self.assertEqual(code, 0, err)
        self.assertIn("NOTE: APP_CODE.PKG_B (PACKAGE BODY) was last deployed by rel-v1/02-code/b.sql", err)
        self.assertIn('"supersedes": [{"bundle": "rel-v1", "file": "02-code/b.sql"}]', err)

    def test_collect_preserves_supersedes_and_superseded_by_links(self) -> None:
        state = self._read_state()
        state["envs"]["dev"]["objects"]["PACKAGE BODY:PKG_B"] = {"source": tr.DEV_PKG_SOURCE.replace("ORDERS_PKG", "PKG_B")}
        self._write_state(state)
        self._bundle("rel-old", [PKG_B])
        self._bundle("rel-mid", [PKG_B])
        self._bundle("rel-new", [PKG_B])
        mid_path = self.root / "releases" / "rel-mid" / "release.json"
        mid = json.loads(mid_path.read_text(encoding="utf-8"))
        mid["code"][0]["supersedes"] = [{"bundle": "rel-old", "file": "02-code/b.sql"}]
        mid["code"][0]["supersededBy"] = {"bundle": "rel-new", "file": "02-code/b.sql"}
        mid_path.write_text(json.dumps(mid, indent=2) + "\n", encoding="utf-8")
        code, _, err = self._run_cli([
            "collect", "rel-mid", "--from", "dev", "--schema", "APP_CODE",
            "--object", "PACKAGE_BODY:PKG_B", "--mode", "replace",
        ])
        self.assertEqual(code, 0, err)
        updated = json.loads(mid_path.read_text(encoding="utf-8"))
        self.assertEqual(updated["code"][0]["supersedes"], [{"bundle": "rel-old", "file": "02-code/b.sql"}])
        self.assertEqual(updated["code"][0]["supersededBy"], {"bundle": "rel-new", "file": "02-code/b.sql"})

    def test_adopt_skips_superseded_code_step(self) -> None:
        state = self._read_state()
        pkg_src = tr.DEV_PKG_SOURCE.replace("ORDERS_PKG", "PKG_B")
        state["envs"]["dev"]["objects"]["PACKAGE BODY:PKG_B"] = {"source": pkg_src}
        state["envs"]["staging"]["objects"]["PACKAGE BODY:PKG_B"] = {"source": pkg_src}
        self._write_state(state)
        self._bundle("rel-old", [PKG_B])
        self._bundle("rel-new", [PKG_B])
        old_path = self.root / "releases" / "rel-old" / "release.json"
        old = json.loads(old_path.read_text(encoding="utf-8"))
        old["code"][0]["supersededBy"] = {"bundle": "rel-new", "file": "02-code/b.sql"}
        old_path.write_text(json.dumps(old, indent=2) + "\n", encoding="utf-8")
        code, out, err = self._run_cli(["adopt", "rel-old", "--env", "staging"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("skipped (superseded by rel-new/02-code/b.sql)", out)
        self.assertNotIn("not proven: 02-code/b.sql", out)

if __name__ == "__main__":
    unittest.main()
