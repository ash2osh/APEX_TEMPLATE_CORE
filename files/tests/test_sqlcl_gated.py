"""One restricted SQLcl per login for a release that keeps switching schemas (scripts/sqlcl_gated.py).

The fake `sql` below reads its script line by line like SQLcl: PROMPT prints, ACCEPT waits for a line on stdin and the
end of stdin ends the process. Everything else is ignored, except these test-only lines:

    FAKE_ERROR;      print an ORA- error and exit 2        FAKE_SLEEP <s>;  sleep
    FAKE_CHANGE;     the next state check fails            FAKE_ROWS;       the check after the batch fails
    FAKE_LOSE;       the connection is lost: the next state check prints an error and SQLcl goes on
"""
from __future__ import annotations

import _test_subprocess_safety  # noqa: F401
import _no_real_sqlcl  # noqa: F401  (keeps tests away from a real SQLcl)
import functools
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

import fake_sqlcl
from scripts import sqlcl_gated
from scripts.db_targets import Target
from scripts.sqlcl_session import RESTRICTED_DRIVER_MARKER, SqlclError, SqlclTimeout, run_sqlcl

FAKE = r'''#!/usr/bin/env python3
import json, os, sys, time
alias = sys.argv[sys.argv.index("-name") + 1]
def log(event, **more):
    with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(more, event=event, alias=alias, pid=os.getpid())) + "\n")
log("start", restricted="-R" in sys.argv)
if os.environ.get("FAKE_START_FAIL") == alias:
    print("ORA-01017: invalid credential", flush=True); sys.exit(1)
changed = lost = rows = False
for line in open(sys.argv[-1][1:], encoding="utf-8").read().splitlines():
    word = line.strip()
    if word.startswith("PROMPT "):
        print(word[7:], flush=True)
        if word.startswith("PROMPT ran "): log("ran", text=word[11:])
    elif word.startswith("ACCEPT "):
        if not sys.stdin.readline(): log("end-of-input"); sys.exit(0)
    elif word == "FAKE_ERROR;": print("ORA-00942: table or view does not exist", flush=True); sys.exit(2)
    elif word.startswith("FAKE_SLEEP "): time.sleep(float(word[11:].rstrip(";")))
    elif word == "FAKE_CHANGE;": changed = True
    elif word == "FAKE_LOSE;": lost = True
    elif word == "FAKE_ROWS;": rows = True
    elif word == "-- TEAM_GATE_STATE_CHECK":
        if changed: print("ORA-20971: the session changed", flush=True); sys.exit(2)
        if lost: print("ORA-03113: end-of-file on communication channel", flush=True)
    elif word == "-- TEAM_GATE_ROWS_CHECK" and rows: print("ORA-20971: rows left", flush=True); sys.exit(2)
    elif word.startswith("EXIT"): sys.exit(0)
'''


@unittest.skipIf(os.name == "nt", "Windows runs one SQLcl per batch")
class GatedSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.log = self.root / "events.jsonl"
        bin_dir = fake_sqlcl.install(self.root / "bin", FAKE.replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1))
        self.environment = fake_sqlcl.environment(bin_dir, SQLCL_PERSISTENT_SESSIONS="1", FAKE_LOG=str(self.log))

    def _run(self, batches: list[tuple[str, str]], *, steps: dict[int, str] | None = None, timeout: float = 20) -> list:
        """Run (login, body) batches in order; each result is the output, or the exception that ended the run."""
        plan = [
            sqlcl_gated.GatedBatch(
                login, f"{RESTRICTED_DRIVER_MARKER}\nPROMPT ran {number}\n{body}\nEXIT SUCCESS COMMIT\n", (steps or {}).get(number, ""),
            )
            for number, (login, body) in enumerate(batches)
        ]
        results: list = []
        with sqlcl_gated.GatedSessions(plan, self.root / f"sessions-{time.monotonic_ns()}") as sessions:
            runner = functools.partial(run_sqlcl, session=sessions)
            for number, batch in enumerate(plan):
                run_dir = self.root / f"run-{number}"
                run_dir.mkdir()
                driver = run_dir / "driver.sql"
                driver.write_text(batch.driver_sql, encoding="utf-8")
                try:
                    results.append(runner(
                        Target("staging", batch.connection, "APP", "APP", "service"), driver, run_dir,
                        environment=self.environment, phase="apply", timeout_seconds=timeout,
                    ).output)
                except SqlclError as error:
                    results.append(error)
                    break
        return results

    def _events(self, kind: str) -> list[dict]:
        lines = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return [event for event in map(json.loads, lines) if event["event"] == kind]

    def _ran(self) -> list[str]:
        return [event["text"] for event in self._events("ran")]

    def test_alternating_logins_share_one_restricted_process_each_and_keep_the_order(self) -> None:
        results = self._run([("data", ""), ("code", "")] * 4)
        self.assertEqual([str(number) for number in range(8)], self._ran())
        self.assertEqual(["data", "code"], [event["alias"] for event in self._events("start")])
        self.assertTrue(all(event["restricted"] for event in self._events("start")))
        for number, output in enumerate(results):
            self.assertEqual([f"ran {number}"], [line for line in output.splitlines() if line.strip()])

    def test_a_login_with_one_batch_and_a_disabled_setting_use_a_process_per_batch(self) -> None:
        self._run([("data", ""), ("code", ""), ("data", "")])
        self.assertEqual(["data", "code"], [event["alias"] for event in self._events("start")])
        self.log.unlink()
        for path in self.root.glob("run-*"):
            path.rename(path.with_name("old-" + path.name))
        self.environment["SQLCL_PERSISTENT_SESSIONS"] = "0"
        self._run([("data", ""), ("code", "")] * 2)
        self.assertEqual(4, len(self._events("start")))

    def test_a_failed_batch_stops_and_no_later_batch_runs(self) -> None:
        results = self._run([("data", ""), ("code", ""), ("data", "FAKE_ERROR;"), ("code", ""), ("data", "")])
        self.assertIsInstance(results[-1], SqlclError)
        self.assertIn("ORA-00942", results[-1].output)
        self.assertEqual(["0", "1", "2"], self._ran())

    def test_a_changed_or_lost_session_is_replaced_before_the_batch_starts(self) -> None:
        for body in ("FAKE_CHANGE;", "FAKE_LOSE;", "FAKE_ROWS;"):
            with self.subTest(body=body):
                if self.log.exists():
                    self.log.unlink()
                for path in self.root.glob("run-*"):
                    path.rename(path.with_name(f"{time.monotonic_ns()}-{path.name}"))
                results = self._run([("data", body), ("code", ""), ("data", ""), ("code", ""), ("data", "")])
                self.assertEqual(["0", "1", "2", "3", "4"], self._ran(), "each batch runs exactly once, in order")
                self.assertEqual(5, len(results))
                self.assertNotIn("ORA-", "".join(results), "the replaced session is not a failure of the release")
                self.assertEqual(2, len([e for e in self._events("start") if e["alias"] == "data"]))

    def test_a_step_that_changes_its_session_is_the_last_one_in_it(self) -> None:
        for text in ("ALTER SESSION SET NLS_DATE_FORMAT='YYYY';", "alter\n session enable parallel dml;", "SET ENCODING UTF-8",
                     "BEGIN DBMS_SESSION.SET_IDENTIFIER('x'); END;", "CREATE GLOBAL TEMPORARY TABLE t (n NUMBER);"):
            with self.subTest(text=text):
                self.assertTrue(sqlcl_gated.GatedBatch("data", "", text).ends_session)
        self.assertFalse(sqlcl_gated.GatedBatch("data", "", "UPDATE t\nSET status = 'X';").ends_session)
        self._run([("data", ""), ("code", "")] * 3, steps={2: "ALTER SESSION SET NLS_DATE_FORMAT='YYYY';"})
        self.assertEqual(["data", "code", "data"], [event["alias"] for event in self._events("start")])

    def test_a_batch_that_reads_metadata_gets_a_new_session(self) -> None:
        self._run([("data", ""), ("code", ""), ("data", "-- DBMS_METADATA.GET_DDL"), ("code", ""), ("data", "")])
        self.assertEqual(["0", "1", "2", "3", "4"], self._ran())
        self.assertEqual(2, len([e for e in self._events("start") if e["alias"] == "data"]))

    def test_a_login_that_cannot_be_kept_open_falls_back_to_a_process_per_batch(self) -> None:
        self.environment["FAKE_START_FAIL"] = "code"
        results = self._run([("data", ""), ("code", ""), ("data", "")])
        self.assertIsInstance(results[-1], SqlclError)
        self.assertIn("ORA-01017", results[-1].output)
        self.assertEqual(["0"], self._ran())

    def test_the_time_limit_covers_one_batch_and_ends_the_process(self) -> None:
        started = time.monotonic()
        results = self._run([("data", ""), ("code", ""), ("data", "FAKE_SLEEP 30;"), ("data", "")], timeout=2)
        self.assertIsInstance(results[-1], SqlclTimeout)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(["0", "1", "2"], self._ran())

    def test_an_interrupt_keeps_the_output_and_ends_every_process(self) -> None:
        plan = [sqlcl_gated.GatedBatch(login, f"{RESTRICTED_DRIVER_MARKER}\nPROMPT ran {n}\n{body}\nEXIT SUCCESS COMMIT\n", "")
                for n, (login, body) in enumerate([("data", ""), ("code", ""), ("data", "FAKE_SLEEP 30;"), ("code", "")])]
        run_dirs = []
        with self.assertRaises(KeyboardInterrupt):
            with sqlcl_gated.GatedSessions(plan, self.root / "sessions") as sessions:
                for number, batch in enumerate(plan):
                    run_dirs.append(self.root / f"run-{number}")
                    run_dirs[-1].mkdir()
                    driver = run_dirs[-1] / "driver.sql"
                    driver.write_text(batch.driver_sql, encoding="utf-8")
                    if number == 2:
                        import _thread
                        import threading
                        threading.Timer(1.5, _thread.interrupt_main).start()
                    run_sqlcl(Target("staging", batch.connection, "APP", "APP", "service"), driver, run_dirs[-1],
                              environment=self.environment, phase="apply", timeout_seconds=20, session=sessions)
        self.assertIn("ran 2", (run_dirs[2] / "sqlcl-output.log").read_text(encoding="utf-8"))
        deadline = time.monotonic() + 5
        pids = {event["pid"] for event in self._events("start")}
        while time.monotonic() < deadline and any(Path(f"/proc/{pid}").exists() for pid in pids):
            time.sleep(0.05)
        self.assertEqual([], [pid for pid in pids if Path(f"/proc/{pid}/cmdline").exists()
                              and Path(f"/proc/{pid}/cmdline").read_bytes()])
        self.assertEqual(["0", "1", "2"], self._ran())

    def test_session_dispatch_stats_records_gated_mode_and_sessions(self) -> None:
        from scripts.sqlcl_session import SessionDispatchStats

        stats = SessionDispatchStats()
        stats.record({
            "mode": "gated",
            "dispatched": True,
            "success": True,
            "processStarts": 1,
            "connectionAttempts": 1,
            "sessionsEstablished": 1,
            "startupSeconds": 0.125,
        })
        stats.record({
            "mode": "gated",
            "dispatched": True,
            "success": True,
            "processStarts": 0,
            "connectionAttempts": 0,
            "sessionsEstablished": 0,
            "startupSeconds": 0.0,
        })
        snap = stats.snapshot()
        self.assertEqual(snap["mode"], "gated")
        self.assertEqual(snap["gatedDrivers"], 2)
        self.assertEqual(snap["oneShotDrivers"], 0)
        self.assertEqual(snap["sessionsEstablished"], 1)
        self.assertEqual(snap["databaseSessions"], 1)
        self.assertEqual(snap["startupSeconds"], 0.125)


if __name__ == "__main__":
    unittest.main()
