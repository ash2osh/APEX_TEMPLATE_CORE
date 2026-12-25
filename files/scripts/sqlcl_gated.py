"""One restricted SQLcl per login for a release whose steps keep switching schemas.

`release run` applies consecutive steps of one schema in one SQLcl session. Steps that alternate between schemas used
to start SQLcl for every switch, and against a remote database most of such a start is the login itself. Here each login
keeps one SQLcl open for the whole apply phase, and its batches run one at a time in the order of the release.

* Restricted SQLcl (`-R 3`) refuses `@file`, so the pool of scripts/sqlcl_pool.py cannot serve it. The batches are known
  before the first one runs, so one script holds all batches of a login with gates between them: `ACCEPT` waits for a
  line on stdin. When this process dies, stdin ends, SQLcl stops at the gate and no later batch runs.
* Before a later batch the session is checked: NLS and PL/SQL compiler settings, roles, contexts and edition are as they
  were at login. Package state is cleared, so a package another login replaced does not raise ORA-04068. After a batch the
  session may not hold rows in a session-duration temporary table, which would block DDL on it.
* A session that fails a check, or lost its connection, is replaced by a new one *before* anything of the batch ran: the
  second gate opens only when the output of the check is clean. After that a failure is the batch's own failure.
* What the checks cannot see is decided by the step text: a step that changes its session is the last one in it.

Windows, SQLCL_PERSISTENT_SESSIONS=0 and a login with a single batch keep one SQLcl per batch.
"""
from __future__ import annotations

import contextlib
import os
import queue
import re
import secrets
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import sqlcl_session
from .sqlcl_pool import _kill_tree
from .sqlcl_session import ALIAS_RE, RESTRICTED_DRIVER_MARKER, SQLCL_ERROR_RE, bash_command

BATCH_END = "EXIT SUCCESS COMMIT"
STATE_CHECK = "-- TEAM_GATE_STATE_CHECK"
ROWS_CHECK = "-- TEAM_GATE_ROWS_CHECK"
MAX_BATCHES = 100  # per SQLcl process; a replaced session writes its remaining batches again
MAX_REPLACEMENTS = 3  # per login; then its remaining batches get a process each
_CLOSE_SECONDS = 5.0

# Session state the checks do not compare, or that only a new login brings back.
_CHANGES_SESSION_RE = re.compile(
    r"(?im)\bALTER\s+SESSION\b|\bSET\s+ROLE\b|\bDBMS_SESSION\b|\bDBMS_LOCK\b|\b(?:GLOBAL|PRIVATE)\s+TEMPORARY\b|^\s*SET\s+ENCODING\b"
)
# SQLcl sets DBMS_METADATA transforms when it connects; clearing the package state loses them.
_NEEDS_NEW_SESSION_RE = re.compile(r"(?i)\bDBMS_METADATA\b")

_READ_STATE = (
    "  SELECT JSON_OBJECT(",
    "           'nls' VALUE (SELECT JSON_ARRAYAGG(parameter || '=' || value ORDER BY parameter RETURNING CLOB) FROM nls_session_parameters),",
    "           'roles' VALUE (SELECT JSON_ARRAYAGG(role ORDER BY role RETURNING CLOB) FROM session_roles),",
    "           'granted' VALUE (SELECT JSON_ARRAYAGG(granted_role || '=' || default_role ORDER BY granted_role RETURNING CLOB) FROM user_role_privs),",
    "           'context' VALUE (SELECT JSON_ARRAYAGG(namespace || '.' || attribute || '=' || value ORDER BY namespace, attribute RETURNING CLOB) FROM session_context)",
    "           RETURNING CLOB) INTO l_state FROM dual;",
    "  l_state := l_state || $$PLSQL_OPTIMIZE_LEVEL || '|' || $$PLSQL_CODE_TYPE || '|' || $$PLSQL_WARNINGS || '|' || $$PLSQL_CCFLAGS",
    "             || '|' || $$PLSCOPE_SETTINGS || '|' || $$NLS_LENGTH_SEMANTICS || '|' || SYS_CONTEXT('USERENV', 'CURRENT_EDITION_NAME');",
    # Hashed in the database: a CLOB bind variable costs several round trips each time.
    "  FOR i IN 0 .. TRUNC(DBMS_LOB.GETLENGTH(l_state) / 900) LOOP",
    "    l_part := l_hash || DBMS_LOB.SUBSTR(l_state, 900, i * 900 + 1);",
    "    SELECT RAWTOHEX(STANDARD_HASH(l_part, 'SHA256')) INTO l_hash FROM dual;",
    "  END LOOP;",
)
_STATE_VARIABLES = ("  l_state CLOB;", "  l_part VARCHAR2(4000);", "  l_hash VARCHAR2(64);")


@dataclass(frozen=True)
class GatedBatch:
    """One apply driver of the release, in run order; step_text is the text of the release files in it."""

    connection: str
    driver_sql: str
    step_text: str

    @property
    def ends_session(self) -> bool:
        return _CHANGES_SESSION_RE.search(self.step_text) is not None

    @property
    def needs_new_session(self) -> bool:
        return _NEEDS_NEW_SESSION_RE.search(self.driver_sql) is not None

    def body(self) -> str | None:
        """The driver without its first and last line, or None when it does not have the expected shape."""
        lines = self.driver_sql.rstrip("\n").split("\n")
        if len(lines) < 2 or lines[0] != RESTRICTED_DRIVER_MARKER or lines[-1] != BATCH_END:
            return None
        return "\n".join(lines[1:-1])


def _gate(word: str, declarations: Sequence[str] = (), statements: Sequence[str] = ()) -> list[str]:
    """Wait for a line on stdin, and run `statements` only when it is `word`; one database call."""
    return [
        "ACCEPT team_gate CHAR",
        "SET DEFINE ON VERIFY OFF",
        "WHENEVER SQLERROR EXIT FAILURE ROLLBACK",
        *(["DECLARE", *declarations] if declarations else []),
        "BEGIN",
        f"  IF NVL('&team_gate', '-') <> '{word}' THEN RAISE_APPLICATION_ERROR(-20970, 'the release did not open this gate'); END IF;",
        *statements,
        "END;",
        "/",
        "SET DEFINE OFF",
    ]


def render_session(batches: Sequence[GatedBatch], word: str) -> str:
    """The script of one SQLcl process: read the state of the new session, then each batch behind its gates."""
    lines = [
        RESTRICTED_DRIVER_MARKER,
        "SET ECHO OFF FEEDBACK OFF HEADING OFF VERIFY OFF DEFINE OFF",
        "WHENEVER SQLERROR EXIT FAILURE ROLLBACK",
        "WHENEVER OSERROR EXIT FAILURE ROLLBACK",
        "VARIABLE team_state VARCHAR2(64)",
        "VARIABLE team_schema VARCHAR2(128)",
        "DECLARE", *_STATE_VARIABLES, "BEGIN", *_READ_STATE,
        "  :team_state := l_hash;",
        "  :team_schema := SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA');",
        "END;", "/",
    ]
    for number, batch in enumerate(batches):
        if number:
            lines += [
                ROWS_CHECK,
                "DECLARE", "  l_rows PLS_INTEGER;", "BEGIN",
                "  FOR r IN (SELECT owner, table_name FROM all_tables WHERE temporary = 'Y' AND duration = 'SYS$SESSION'",
                "               AND owner IN (USER, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'))) LOOP",
                "    EXECUTE IMMEDIATE 'SELECT COUNT(*) FROM \"' || r.owner || '\".\"' || r.table_name || '\" WHERE ROWNUM = 1' INTO l_rows;",
                "    IF l_rows > 0 THEN RAISE_APPLICATION_ERROR(-20971, 'the session holds rows in a temporary table'); END IF;",
                "  END LOOP;", "END;", "/",
                f"PROMPT {word}:READY:{number}",
                *_gate(word, _STATE_VARIABLES, [
                    *_READ_STATE,
                    "  IF NVL(:team_state, '-') <> l_hash THEN RAISE_APPLICATION_ERROR(-20971, 'the session changed'); END IF;",
                    "  EXECUTE IMMEDIATE 'ALTER SESSION SET CURRENT_SCHEMA = ' || DBMS_ASSERT.ENQUOTE_NAME(:team_schema, FALSE);",
                    "  DBMS_SESSION.RESET_PACKAGE;",
                ]),
                STATE_CHECK,
            ]
        lines += [
            f"PROMPT {word}:CHECKED:{number}",
            *_gate(word),
            batch.body() or "",
            "WHENEVER SQLERROR EXIT FAILURE ROLLBACK",
            # With SERVEROUTPUT on, SQLcl adds round trips after every statement; each batch switches it on for itself.
            "SET SERVEROUTPUT OFF",
            "COMMIT;",
            "SET TERMOUT ON ECHO OFF",
            f"PROMPT {word}:DONE:{number}",
        ]
    return "\n".join([*lines, "EXIT SUCCESS ROLLBACK", ""])


class _Ended(Exception):
    """SQLcl ended before the line that was waited for."""


class _GatedProcess:
    """One SQLcl that holds several batches of one login."""

    def __init__(self, alias: str, batches: Sequence[GatedBatch], run_dir: Path, environment: Mapping[str, str]) -> None:
        self.word = f"TEAM_GATE_{secrets.token_hex(12)}"
        self.count = len(batches)
        self.next = 0
        self._lines: queue.Queue[str | None] = queue.Queue()
        run_dir.mkdir(mode=0o700, parents=True)
        script = run_dir / "release-session.sql"
        descriptor = os.open(script, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(render_session(batches, self.word))
        bridge = Path(__file__).with_name("sqlcl_session.sh").resolve(strict=True)
        restricted = sqlcl_session.restriction_argument(script, environment)
        self.process = subprocess.Popen(
            [bash_command(), bridge.as_posix(), run_dir.as_posix(), alias, script.as_posix(), *restricted],
            cwd=run_dir, env=dict(environment), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=True,
        )
        threading.Thread(target=self._pump, name="sqlcl-gated", daemon=True).start()

    def _pump(self) -> None:
        assert self.process.stdout is not None
        with contextlib.suppress(OSError, ValueError):
            for raw in iter(self.process.stdout.readline, b""):
                self._lines.put(raw.decode("utf-8", errors="replace"))
        self._lines.put(None)
        self.process.stdout.close()

    def _wait_for(self, marker: str, deadline: float, collected: list[str]) -> None:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired("sqlcl", 0)
            try:
                line = self._lines.get(timeout=min(remaining, 0.1))
            except queue.Empty:
                continue
            if line is None:
                self._lines.put(None)
                raise _Ended()
            if line.strip() == marker:
                return
            collected.append(line)

    def _open_gate(self) -> None:
        assert self.process.stdin is not None
        try:
            self.process.stdin.write(f"{self.word}\n".encode("ascii"))
            self.process.stdin.flush()
        except (OSError, ValueError):
            raise _Ended() from None

    def ready(self, deadline: float) -> bool:
        """True when the session passed its checks, so the next batch may start; nothing of that batch ran yet."""
        output: list[str] = []
        try:
            if self.next:
                self._open_gate()
            self._wait_for(f"{self.word}:CHECKED:{self.next}", deadline, output)
        except _Ended:
            return False
        # SQLcl goes on after a lost connection, so a clean output is part of the check.
        return SQLCL_ERROR_RE.search("".join(output)) is None

    def run_next(self, deadline: float, output: list[str]) -> int:
        """Run the next batch; its output goes to `output`. Returns the exit status, 0 when the batch was committed."""
        number = self.next
        self.next += 1
        try:
            self._open_gate()
            self._wait_for(f"{self.word}:DONE:{number}", deadline, output)
        except _Ended:
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=_CLOSE_SECONDS)
            return self.process.returncode or 1
        # The batch is committed. Its session must be idle and clean, or gone, before another login goes on.
        try:
            self._wait_for(f"{self.word}:READY:{self.next}", deadline, [])
        except (_Ended, subprocess.TimeoutExpired):
            self.close()
        return 0

    @property
    def usable(self) -> bool:
        return self.next < self.count and self.process.poll() is None

    def close(self) -> None:
        """End SQLcl. Without the word of a gate it cannot start another batch."""
        with contextlib.suppress(OSError, ValueError):
            assert self.process.stdin is not None
            self.process.stdin.close()
        if self.next >= self.count:
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=_CLOSE_SECONDS)
        if self.process.poll() is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                _kill_tree(self.process)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=_CLOSE_SECONDS)


class GatedSessions:
    """The kept sessions of one apply phase; pass it to run_sqlcl(session=...) with each driver of the plan in order."""

    def __init__(self, batches: Sequence[GatedBatch], root: Path) -> None:
        self._root = Path(root)
        self._waiting: dict[str, list[GatedBatch]] = {}
        for batch in batches:
            self._waiting.setdefault(batch.connection, []).append(batch)
        self._processes: dict[str, _GatedProcess] = {}
        self._replaced: dict[str, int] = {}
        self._started = 0

    def __enter__(self) -> GatedSessions:
        return self

    def __exit__(self, *_exc: object) -> None:
        for process in self._processes.values():
            process.close()
        self._processes.clear()

    def run_driver(
        self, connection: str, driver: Path, *, deadline: float, timeout_seconds: float,
        environment: Mapping[str, str], telemetry: dict,
    ) -> subprocess.CompletedProcess | None:
        """Run this driver in the kept session of its login. None means that nothing of it ran: start SQLcl for it."""
        waiting = self._waiting.get(connection)
        if not waiting:
            return None
        if waiting[0].driver_sql != driver.read_text(encoding="utf-8"):
            self._forget(connection)  # not the plan this session was made for
            return None
        batch = waiting.pop(0)
        output: list[str] = []
        try:
            process = self._session_for(connection, batch, waiting, deadline, environment, telemetry)
            if process is None:
                return None
            telemetry.update(mode="gated", dispatched=True)
            started = time.monotonic()
            returncode = process.run_next(deadline, output)
            telemetry["scriptSeconds"] = round(time.monotonic() - started, 3)
        except subprocess.TimeoutExpired:
            self._forget(connection)
            raise subprocess.TimeoutExpired("sqlcl", timeout_seconds, output="".join(output)) from None
        except BaseException as error:
            self._forget(connection)
            error.sqlcl_output = "".join(output)  # type: ignore[attr-defined]
            raise
        return subprocess.CompletedProcess(["sqlcl-gated", connection], returncode, "".join(output), None)

    def _session_for(
        self, connection: str, batch: GatedBatch, waiting: Sequence[GatedBatch], deadline: float,
        environment: Mapping[str, str], telemetry: dict,
    ) -> _GatedProcess | None:
        current = self._processes.get(connection)
        if current is not None:
            if current.usable and current.ready(deadline):
                return current
            if current.next < current.count:
                self._replaced[connection] = self._replaced.get(connection, 0) + 1
                telemetry["replacementReason"] = "the kept session changed or ended"
            current.close()
            del self._processes[connection]
        held = self._held_together(batch, waiting)
        if len(held) < 2 or self._replaced.get(connection, 0) >= MAX_REPLACEMENTS:
            return None
        self._started += 1
        telemetry["processStarts"] += 1
        telemetry["connectionAttempts"] += 1
        startup_started = time.monotonic()
        process = _GatedProcess(connection, held, self._root / f"session-{self._started:03d}", environment)
        self._processes[connection] = process
        if process.ready(deadline):
            telemetry["sessionsEstablished"] = telemetry.get("sessionsEstablished", 0) + 1
            telemetry["startupSeconds"] = round(
                telemetry.get("startupSeconds", 0.0) + max(0.0, time.monotonic() - startup_started), 3
            )
            return process
        self._forget(connection)
        return None

    @staticmethod
    def _held_together(batch: GatedBatch, waiting: Sequence[GatedBatch]) -> list[GatedBatch]:
        held: list[GatedBatch] = []
        for candidate in (batch, *waiting):
            if candidate.body() is None or (held and candidate.needs_new_session) or len(held) == MAX_BATCHES:
                break
            held.append(candidate)
            if candidate.ends_session:
                break
        return held

    def _forget(self, connection: str) -> None:
        """End the session of a login; its remaining batches get a process each."""
        self._waiting.pop(connection, None)
        process = self._processes.pop(connection, None)
        if process is not None:
            process.close()


def available(environment: Mapping[str, str], batches: Sequence[GatedBatch]) -> bool:
    """Whether keeping sessions open can save a start: POSIX, not switched off, and a login that comes back."""
    if os.name == "nt" or str(environment.get("SQLCL_PERSISTENT_SESSIONS", "1")) == "0":
        return False
    logins = [batch.connection for batch in batches]
    return len(logins) > len(set(logins)) and all(ALIAS_RE.fullmatch(login) for login in logins)
