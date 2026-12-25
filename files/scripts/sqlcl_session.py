#!/usr/bin/env python3
"""Run a prepared SQLcl driver through the repository's isolated launcher."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import selectors
import signal
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable, Mapping

from . import windows_job
from .local_config import ConfigError, validate_sqlcl_pool_settings


def safe_rmtree(
    path: Path | str,
    *,
    retries: int = 25,
    delay: float = 0.1,
    is_windows: bool | None = None,
) -> None:
    """Remove a directory tree reliably, retrying on Windows while file locks release."""
    target = Path(path)
    if not target.exists():
        return
    if not (is_windows if is_windows is not None else (os.name == "nt")):
        shutil.rmtree(target, ignore_errors=True)
        return
    for _ in range(retries):
        try:
            shutil.rmtree(target)
            return
        except OSError:
            time.sleep(delay)
    shutil.rmtree(target, ignore_errors=True)


ALIAS_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z", re.ASCII)
# `Error starting at line` and `Error report -` head every error SQLcl prints. A
# client error such as "Unknown Command" is not a SQL error, so WHENEVER SQLERROR
# does not stop the script and SQLcl still exits 0; only the report shows it.
SQLCL_ERROR_RE = re.compile(r"(?m)^(?:(?:ORA-\d{5}|SP2-\d{4}|SQLcl Error):|Error starting at line\b|Error report -)")

# A persistent SQLcl session pool (scripts/sqlcl_pool.py) registers itself here while a deployment runs.
# Drivers generated while it is active end without EXIT, so the long-lived SQLcl keeps running; a driver
# generated without it keeps today's EXIT line. A failure still ends SQLcl through WHENEVER ... EXIT.
POOLED_EPILOGUE_MARKER = "-- TEAM_POOLED_EPILOGUE"
# ASHARIF 2026-12-01: a driver that holds release files starts with this line and runs under `sql -R 3`, which
# makes SQLcl refuse HOST, SPOOL, SAVE and nested scripts whatever the file text looks like. (-R 4 would also stop
# SQLcl reading the saved password.)
RESTRICTED_DRIVER_MARKER = "-- TEAM_SQLCL_RESTRICTED"
_active_pool: object | None = None
_active_dispatch_stats: SessionDispatchStats | None = None


def _set_active_pool(pool: object | None) -> None:
    global _active_pool
    _active_pool = pool


def active_pool() -> object | None:
    """The session pool of the running deployment command, or None (one SQLcl launch per script)."""
    return _active_pool


class SessionDispatchStats:
    """Thread-safe command totals for pooled and one-shot SQLcl dispatches."""

    _TIME_FIELDS = ("acquisitionSeconds", "startupSeconds", "resetSeconds", "scriptSeconds", "elapsedSeconds")

    def __init__(self, fallback_reason: str | None = None) -> None:
        self._lock = threading.Lock()
        self._totals = {
            "fallbackReason": fallback_reason,
            "drivers": 0,
            "dispatchedDrivers": 0,
            "pooledDrivers": 0,
            "gatedDrivers": 0,
            "oneShotDrivers": 0,
            "successfulDrivers": 0,
            "failedDrivers": 0,
            "processStarts": 0,
            "connectionAttempts": 0,
            "sessionsEstablished": 0,
            "poolFallbacks": 0,
            "resetAttempts": 0,
            "replacements": 0,
            **{field: 0.0 for field in self._TIME_FIELDS},
        }

    def record(self, evidence: Mapping) -> None:
        mode = evidence.get("mode")
        with self._lock:
            self._totals["drivers"] += 1
            if evidence.get("dispatched") is True:
                self._totals["dispatchedDrivers"] += 1
                if mode == "pooled":
                    self._totals["pooledDrivers"] += 1
                elif mode == "gated":
                    self._totals["gatedDrivers"] += 1
                else:
                    self._totals["oneShotDrivers"] += 1
            successful = evidence.get("success") is True
            self._totals["successfulDrivers" if successful else "failedDrivers"] += 1
            for field in ("processStarts", "connectionAttempts", "sessionsEstablished", "resetAttempts"):
                value = evidence.get(field)
                if type(value) is int and value >= 0:
                    self._totals[field] += value
            if evidence.get("poolFallback") is True:
                self._totals["poolFallbacks"] += 1
                if self._totals["fallbackReason"] is None:
                    self._totals["fallbackReason"] = evidence.get("fallbackReason")
            if evidence.get("replacementReason"):
                self._totals["replacements"] += 1
            for field in self._TIME_FIELDS:
                value = evidence.get(field)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
                    self._totals[field] = round(self._totals[field] + float(value), 3)

    def snapshot(self) -> dict:
        with self._lock:
            result = dict(self._totals)
        active_modes = [
            name
            for name, count in (
                ("pooled", result["pooledDrivers"]),
                ("gated", result["gatedDrivers"]),
                ("one-shot", result["oneShotDrivers"]),
            )
            if count
        ]
        if len(active_modes) > 1:
            result["mode"] = "mixed"
        elif active_modes:
            result["mode"] = active_modes[0]
        else:
            result["mode"] = "none"
        result["processesStarted"] = result["processStarts"]
        result["scripts"] = result["dispatchedDrivers"]
        result["databaseSessions"] = (
            result["sessionsEstablished"]
            if (result["pooledDrivers"] or result["gatedDrivers"]) and not result["oneShotDrivers"]
            else None
        )
        return result


def _set_active_dispatch_stats(stats: SessionDispatchStats | None) -> SessionDispatchStats | None:
    global _active_dispatch_stats
    previous = _active_dispatch_stats
    _active_dispatch_stats = stats
    return previous


def active_dispatch_stats() -> SessionDispatchStats | None:
    """Return the active deployment's mutable dispatch counter, if any."""
    return _active_dispatch_stats


def session_dispatch_stats() -> dict | None:
    """Return a snapshot of dispatch totals inside a deployment context, or None outside one."""
    stats = _active_dispatch_stats
    return None if stats is None else stats.snapshot()


def safe_pool_reason(reason: object) -> str:
    """Map pool internals to a sanitized diagnostic suitable for reports."""
    value = str(reason).casefold()
    if "windows-pipes" in value:
        return "windows-pipes"
    if "closed" in value:
        return "pool closed"
    if "reset" in value:
        return "persistent SQLcl session reset failed"
    if "alias" in value or "unsupported" in value:
        return "persistent SQLcl session configuration refused"
    if any(token in value for token in ("start", "connect", "baseline", "session")):
        return "persistent SQLcl session startup failed"
    return "persistent SQLcl session unavailable"


def _add_dispatch_seconds(evidence: dict, field: str, started: float) -> None:
    evidence[field] = round(float(evidence.get(field, 0.0)) + max(0.0, time.monotonic() - started), 3)


def _write_dispatch_evidence(run_dir: Path, evidence: Mapping) -> None:
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(prefix=".sqlcl-session-", dir=run_dir)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(dict(evidence), handle, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, run_dir / "sqlcl-session.json")
    except OSError:
        pass
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                Path(temporary).unlink(missing_ok=True)


def _new_dispatch_evidence(driver: Path, phase: str | None, alias: str) -> dict:
    return {
        "alias": alias,
        "entryDriver": Path(driver).name,
        "phase": phase or "sqlcl",
        "role": "writer" if phase == "apply" else "reader",
        "mode": None,
        "dispatched": False,
        "success": False,
        "status": "failed",
        "processStarts": 0,
        "connectionAttempts": 0,
        "sessionsEstablished": 0,
        "resetAttempts": 0,
        "acquisitionSeconds": 0.0,
        "startupSeconds": 0.0,
        "resetSeconds": 0.0,
        "scriptSeconds": 0.0,
        "dispatchSeconds": 0.0,
        "elapsedSeconds": 0.0,
        "startupReason": None,
        "replacementReason": None,
        "fallbackReason": None,
        "poolFallback": False,
        "returncode": None,
    }


def restriction_argument(driver: Path, environment: Mapping[str, str]) -> list[str]:
    """The bridge argument that starts SQLcl with -R 3: for a driver that asks for it, unless SQLCL_RESTRICTED=0."""
    return ["restricted"] if is_restricted_driver(driver) and str(environment.get("SQLCL_RESTRICTED", "1")) != "0" else []


def is_restricted_driver(driver: Path) -> bool:
    """True when the first line of a generated driver asks SQLcl to run it with its commands restricted."""
    try:
        with driver.open(encoding="utf-8", errors="replace") as handle:
            return handle.readline().rstrip("\r\n") == RESTRICTED_DRIVER_MARKER
    except OSError:
        return False


def driver_epilogue(commit: bool) -> str:
    """Last line(s) of a generated driver: EXIT ... COMMIT/ROLLBACK, or the pooled form without EXIT."""
    if _active_pool is None:
        return "EXIT SUCCESS COMMIT" if commit else "EXIT SUCCESS ROLLBACK"
    return ("COMMIT;" if commit else "ROLLBACK;") + "\n" + POOLED_EPILOGUE_MARKER


def is_pooled_driver(text: str) -> bool:
    """True when a driver ends with the pooled epilogue, so it may run in a long-lived SQLcl."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return len(lines) >= 2 and lines[-1] == POOLED_EPILOGUE_MARKER and lines[-2] in {"COMMIT;", "ROLLBACK;"}


_WSL_LAUNCHER_RE = re.compile(r"(?i)[\\/](System32|SysWOW64|Sysnative|WindowsApps)[\\/]")


def bash_command() -> str:
    """Return the Bash that runs the SQLcl bridge.

    A bare "bash" is fine on Linux and macOS. On Windows, CreateProcess searches
    the system directory before PATH, so it would start the WSL launcher in
    System32, which cannot run a Windows script path. Use TEAM_BASH when it names
    a file, else the first bash.exe on PATH that is not the launcher, else the Git
    for Windows copy next to git.exe, the same order team.ps1 uses.
    """
    if os.name != "nt":
        return "bash"
    override = os.environ.get("TEAM_BASH")
    if override and os.path.isfile(override):
        return override
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(directory.strip('"'), "bash.exe")
        if directory and os.path.isfile(candidate) and _WSL_LAUNCHER_RE.search(candidate) is None:
            return candidate
    git = shutil.which("git")
    if git:
        base = os.path.dirname(git)
        for relative in (("..", "bin"), ("..", "..", "bin"), ("..", "usr", "bin"), ("..", "..", "usr", "bin")):
            candidate = os.path.normpath(os.path.join(base, *relative, "bash.exe"))
            if os.path.isfile(candidate):
                return candidate
    return "bash"


@dataclass(frozen=True)
class SqlclResult:
    returncode: int
    output: str
    run_dir: Path


class SqlclError(RuntimeError):
    """SQLcl did not complete with an unambiguous successful result."""

    def __init__(self, message: str, run_dir: Path, output: str = "") -> None:
        self.run_dir = run_dir
        self.output = output
        super().__init__(f"{message}; diagnostics: {run_dir / 'sqlcl-output.log'}")


class SqlclTimeout(SqlclError):
    """SQLcl exceeded its configured limit during a named workflow phase."""

    def __init__(
        self,
        run_dir: Path,
        *,
        phase: str,
        timeout_seconds: float,
        elapsed_seconds: float,
        output: str = "",
    ) -> None:
        self.phase = phase
        self.timeout_seconds = timeout_seconds
        self.elapsed_seconds = elapsed_seconds
        super().__init__(
            f"SQLcl {phase} session timed out; cut off after {timeout_seconds:g} s "
            f"(elapsed {elapsed_seconds:.2f} s)",
            run_dir,
            output,
        )


class SqlclCancelled(SqlclError):
    """The caller cancelled SQLcl and its isolated process tree was stopped."""


class _BridgeOutputLimitExceeded(Exception):
    def __init__(self, output: str) -> None:
        self.output = output


class _BridgeCancelled(Exception):
    def __init__(self, output: str) -> None:
        self.output = output


def _run_bridge_bounded_posix(
    command: list[str], *, cwd: Path, env: Mapping[str, str], timeout_seconds: float,
    output_limit_bytes: int, cancel_event: threading.Event | None = None, deadline: float | None = None,
    on_start: Callable[[], None] | None = None,
) -> subprocess.CompletedProcess:
    """Stream at most the requested bytes and kill the isolated SQLcl process tree on overflow."""
    deadline = time.monotonic() + timeout_seconds if deadline is None else deadline
    if cancel_event is not None and cancel_event.is_set():
        raise _BridgeCancelled("")
    if time.monotonic() >= deadline:
        raise subprocess.TimeoutExpired(command, timeout_seconds)
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    if on_start is not None:
        on_start()
    assert process.stdin is not None and process.stdout is not None
    process.stdin.close()
    captured = bytearray()
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    previous_handlers: dict[int, object] = {}

    def stop_tree() -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def terminate(signum, frame) -> None:
        stop_tree()
        previous = previous_handlers[signum]
        if callable(previous):
            previous(signum, frame)
        else:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

    try:
        for signum in (signal.SIGTERM, signal.SIGHUP):
            previous = signal.getsignal(signum)
            if previous == signal.SIG_IGN:
                continue
            previous_handlers[signum] = previous
            try:
                signal.signal(signum, terminate)
            except ValueError:
                del previous_handlers[signum]
                break
        while True:
            if cancel_event is not None and cancel_event.is_set():
                stop_tree()
                process.wait()
                remainder = process.stdout.read()
                if remainder:
                    remaining_capacity = output_limit_bytes - len(captured)
                    captured.extend(remainder[:remaining_capacity])
                raise _BridgeCancelled(bytes(captured).decode("utf-8", errors="replace"))
            if process.poll() is not None and not selector.get_map():
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stop_tree()
                process.wait()
                partial = bytes(captured).decode("utf-8", errors="replace")
                raise subprocess.TimeoutExpired(command, timeout_seconds, output=partial)
            if not selector.get_map():
                time.sleep(min(remaining, 0.01))
                continue
            events = selector.select(min(remaining, 0.1))
            for key, _ in events:
                remaining_capacity = output_limit_bytes - len(captured)
                chunk = os.read(key.fileobj.fileno(), max(1, min(65536, remaining_capacity + 1)))
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                accepted = min(len(chunk), remaining_capacity)
                captured.extend(chunk[:accepted])
                if len(chunk) > accepted:
                    stop_tree()
                    process.wait()
                    raise _BridgeOutputLimitExceeded(bytes(captured).decode("utf-8", errors="replace"))
        if time.monotonic() >= deadline:
            stop_tree()
            process.wait()
            partial = bytes(captured).decode("utf-8", errors="replace")
            raise subprocess.TimeoutExpired(command, timeout_seconds, output=partial)
        returncode = process.wait()
    except BaseException as error:
        stop_tree()
        process.wait()
        # ASHARIF 2026-11-30: what SQLcl printed before the interrupt, for run_sqlcl's log.
        error.sqlcl_output = bytes(captured).decode("utf-8", errors="replace")  # type: ignore[attr-defined]
        raise
    finally:
        for signum, previous in previous_handlers.items():
            signal.signal(signum, previous)
        selector.close()
        process.stdout.close()
    output = bytes(captured).decode("utf-8", errors="replace")
    return subprocess.CompletedProcess(command, returncode, output, None)


def _run_bridge(
    command: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_seconds: float,
    output_limit_bytes: int | None = None,
    cancel_event: threading.Event | None = None,
    deadline: float | None = None,
    on_start: Callable[[], None] | None = None,
) -> subprocess.CompletedProcess:
    """Run the SQLcl bridge with its output (stderr included) as text and nothing on stdin."""
    deadline = time.monotonic() + timeout_seconds if deadline is None else deadline
    if cancel_event is not None and cancel_event.is_set():
        raise _BridgeCancelled("")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("sqlcl", timeout_seconds)
    options = {
        "cwd": cwd,
        "env": env,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        # Ctrl-C must end the wait and the SQLcl under the bridge; see windows_job.
        try:
            return windows_job.run(
                command,
                input_text="",
                timeout=remaining,
                deadline=deadline,
                output_limit_bytes=output_limit_bytes,
                cancel_event=cancel_event,
                on_start=on_start,
                **options,
            )
        except windows_job.OutputLimitExceeded as error:
            raise _BridgeOutputLimitExceeded(error.output) from None
        except windows_job.Cancelled as error:
            raise _BridgeCancelled(error.output) from None
    if output_limit_bytes is not None:
        return _run_bridge_bounded_posix(
            command,
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
            output_limit_bytes=output_limit_bytes,
            cancel_event=cancel_event,
            deadline=deadline,
            on_start=on_start,
        )
    # Killing only the Bash bridge leaves its SQLcl/JVM descendants running.
    # Give this invocation its own process group so timeout/interrupt cleanup
    # cannot terminate the caller or another developer's SQLcl session.
    if cancel_event is not None and cancel_event.is_set():
        raise _BridgeCancelled("")
    if time.monotonic() >= deadline:
        raise subprocess.TimeoutExpired(command, timeout_seconds)
    with subprocess.Popen(command, stdin=subprocess.PIPE, start_new_session=True, **options) as process:
        if on_start is not None:
            on_start()
        previous_handlers = {}

        def stop_tree():
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        def terminate(signum, frame):
            stop_tree()
            previous = previous_handlers[signum]
            if callable(previous):
                previous(signum, frame)
            else:
                signal.signal(signum, signal.SIG_DFL)
                os.kill(os.getpid(), signum)

        try:
            # An isolated SQLcl no longer receives the caller's terminal-group
            # TERM/HUP. Forward termination while preserving the caller's exit
            # status or existing migration interrupt handler. Only the main
            # thread can register signal handlers.
            for signum in (signal.SIGTERM, signal.SIGHUP):
                previous = signal.getsignal(signum)
                if previous == signal.SIG_IGN:
                    continue
                previous_handlers[signum] = previous
                try:
                    signal.signal(signum, terminate)
                except ValueError:
                    del previous_handlers[signum]
                    break
            pending: str | None = ""
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    stop_tree()
                    output, _ = process.communicate()
                    raise _BridgeCancelled(output)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout_seconds)
                try:
                    output, _ = process.communicate(pending, timeout=min(remaining, 0.1))
                    break
                except subprocess.TimeoutExpired:
                    pending = None
        except BaseException as error:
            stop_tree()
            output, _ = process.communicate()
            if isinstance(error, subprocess.TimeoutExpired):
                error.stdout = output
            error.sqlcl_output = output or ""  # type: ignore[attr-defined]
            raise
        finally:
            for signum, previous in previous_handlers.items():
                signal.signal(signum, previous)
    return subprocess.CompletedProcess(command, process.returncode, output, None)


def _run_pooled(
    target,
    driver: Path,
    run_dir: Path,
    *,
    phase: str | None,
    timeout_seconds: float,
    environment: Mapping[str, str],
    output_limit_bytes: int | None,
    cancel_event: threading.Event | None,
    deadline: float,
    telemetry: dict,
) -> subprocess.CompletedProcess | None:
    """Send a pooled driver to the active session pool; None means run it with its own SQLcl."""
    pool = _active_pool
    if pool is None:
        return None
    if str(environment.get("SQLCL_PERSISTENT_SESSIONS", "1")) == "0":
        telemetry["fallbackReason"] = "persistent sessions disabled by configuration"
        return None
    try:
        text = driver.read_text(encoding="utf-8", errors="replace")
    except OSError:
        telemetry["fallbackReason"] = "pooled driver could not be inspected"
        return None
    # A pooled SQLcl is started without restriction, so a restricted driver gets its own process.
    if not is_pooled_driver(text) or is_restricted_driver(driver):
        telemetry["fallbackReason"] = "driver not eligible for pooling"
        return None
    from .sqlcl_pool import PoolUnavailable

    try:
        return pool.run_driver(  # type: ignore[attr-defined]
            target.connection, driver, run_dir, phase=phase, timeout_seconds=timeout_seconds,
            environment=environment, output_limit_bytes=output_limit_bytes, cancel_event=cancel_event,
            deadline=deadline, telemetry=telemetry,
        )
    except PoolUnavailable as error:
        # Nothing of this driver ran: a pooled driver ends with its own COMMIT;/ROLLBACK;, so it is safe to
        # run with a one-shot SQLcl, whose end of input then has nothing left to commit. Preserve the same
        # workflow deadline and do not start a fallback after cancellation or expiry.
        if cancel_event is not None and cancel_event.is_set():
            raise _BridgeCancelled("") from None
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired("sqlcl", timeout_seconds) from None
        telemetry["fallbackReason"] = safe_pool_reason(error)
        telemetry["poolFallback"] = True
        if hasattr(pool, "fallback_reason"):
            pool.fallback_reason = telemetry["fallbackReason"]  # type: ignore[attr-defined]
        return None


def _write_log(run_dir: Path, output: str) -> None:
    descriptor = os.open(run_dir / "sqlcl-output.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as log_file:
        log_file.write(output)


def run_sqlcl(
    target,
    driver_path: Path,
    run_dir: Path,
    *,
    environment: Mapping[str, str] | None = None,
    phase: str | None = None,
    timeout_seconds: float | None = None,
    output_limit_bytes: int | None = None,
    cancel_event: threading.Event | None = None,
    session: object | None = None,
) -> SqlclResult:
    """Run SQLcl by argv in a private CWD; preserve output for every attempt.

    session: the kept sessions of a release (sqlcl_gated.GatedSessions) that may already hold this driver.
    """
    run_dir = Path(run_dir)
    if ALIAS_RE.fullmatch(target.connection) is None:
        raise SqlclError("configured SQLcl alias contains unsupported characters", run_dir)
    if phase not in {None, "apply", "preconditions", "postconditions", "inventory"}:
        raise SqlclError("SQLcl phase must be apply, preconditions, postconditions, or inventory", run_dir)
    if output_limit_bytes is not None and (
        isinstance(output_limit_bytes, bool) or not isinstance(output_limit_bytes, int) or output_limit_bytes <= 0
    ):
        raise SqlclError("SQLcl output limit must be a positive integer byte count", run_dir)
    if cancel_event is not None and not callable(getattr(cancel_event, "is_set", None)):
        raise SqlclError("SQLcl cancellation must be a threading event", run_dir)

    child_environment = dict(os.environ if environment is None else environment)
    try:
        validate_sqlcl_pool_settings(child_environment)
    except ConfigError as error:
        raise SqlclError(str(error), run_dir) from error
    timeout_key = "MIGRATION_APPLY_TIMEOUT_SECONDS" if phase == "apply" else "MIGRATION_CHECK_TIMEOUT_SECONDS"
    configured_timeout = child_environment.get(timeout_key) if phase is not None else None
    timeout_label = timeout_key if phase is not None else "SQLcl timeout"
    raw_timeout: object = timeout_seconds if timeout_seconds is not None else configured_timeout
    if raw_timeout is None:
        effective_timeout = 300.0
    else:
        try:
            effective_timeout = float(raw_timeout)
        except (TypeError, ValueError) as error:
            raise SqlclError(f"{timeout_label} must be a positive finite number of seconds", run_dir) from error
    if not math.isfinite(effective_timeout) or effective_timeout <= 0:
        raise SqlclError(f"{timeout_label} must be a positive finite number of seconds", run_dir)
    session_phase = phase or "sqlcl"

    if run_dir.is_symlink():
        raise SqlclError("SQLcl working directory cannot be a symlink", run_dir)
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        run_dir.chmod(0o700)
    except OSError as error:
        raise SqlclError(f"cannot secure SQLcl working directory ({error})", run_dir) from error

    driver_path = Path(driver_path)
    try:
        resolved_run = run_dir.resolve(strict=True)
        resolved_driver = driver_path.resolve(strict=True)
        resolved_driver.relative_to(resolved_run)
    except (OSError, ValueError) as error:
        raise SqlclError("SQLcl driver must be a regular file inside its private run directory", run_dir) from error
    if driver_path.is_symlink() or not resolved_driver.is_file():
        raise SqlclError("SQLcl driver must be a regular file inside its private run directory", run_dir)

    bridge = Path(__file__).with_name("sqlcl_session.sh").resolve(strict=True)
    started = time.monotonic()
    dispatch = _new_dispatch_evidence(resolved_driver, phase, target.connection)
    timeout_elapsed: float | None = None
    cancelled = False
    completed: subprocess.CompletedProcess | None = None
    reason: str | None = None
    try:
        if session is not None and str(child_environment.get("SQLCL_PERSISTENT_SESSIONS", "1")) != "0":
            completed = session.run_driver(  # type: ignore[attr-defined]
                target.connection, resolved_driver, deadline=started + effective_timeout,
                timeout_seconds=effective_timeout, environment=child_environment, telemetry=dispatch,
            )
        else:
            completed = _run_pooled(
                target, resolved_driver, resolved_run,
                phase=phase, timeout_seconds=effective_timeout, environment=child_environment,
                output_limit_bytes=output_limit_bytes, cancel_event=cancel_event,
                deadline=started + effective_timeout,
                telemetry=dispatch,
            )
        if completed is None:
            dispatch["mode"] = "one-shot"
            if cancel_event is not None and cancel_event.is_set():
                raise _BridgeCancelled("")
            remaining = started + effective_timeout - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired("sqlcl", effective_timeout)

            def record_one_shot_start() -> None:
                dispatch["dispatched"] = True
                dispatch["processStarts"] += 1
                dispatch["connectionAttempts"] += 1

            script_started = time.monotonic()
            try:
                completed = _run_bridge(
                    # as_posix: the bridge compares the driver path with the run directory
                    # as strings, which only works when both use "/" (Git Bash accepts
                    # C:/dir/file); on Linux and macOS it is the same as str().
                    [
                        bash_command(), bridge.as_posix(), resolved_run.as_posix(), target.connection,
                        resolved_driver.as_posix(), *restriction_argument(resolved_driver, child_environment),
                    ],
                    cwd=resolved_run,
                    env=child_environment,
                    timeout_seconds=effective_timeout,
                    output_limit_bytes=output_limit_bytes,
                    cancel_event=cancel_event,
                    deadline=started + effective_timeout,
                    on_start=record_one_shot_start,
                )
            finally:
                _add_dispatch_seconds(dispatch, "scriptSeconds", script_started)
        output = completed.stdout or ""
        reason = None
        if completed.returncode != 0:
            reason = f"SQLcl exited with status {completed.returncode}"
        elif SQLCL_ERROR_RE.search(output):
            reason = "SQLcl reported a database or client error"
        result = SqlclResult(completed.returncode, output, resolved_run)
    except _BridgeOutputLimitExceeded as error:
        output = error.output
        reason = "SQLcl output exceeded the configured byte limit"
        result = None
    except subprocess.TimeoutExpired as error:
        timeout_elapsed = time.monotonic() - started
        partial = error.stdout or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", errors="replace")
        output = str(partial)
        reason = "SQLcl timed out"
        result = None
    except _BridgeCancelled as error:
        output = error.output
        reason = "SQLcl session cancelled"
        cancelled = True
        result = None
    except OSError as error:
        output = f"unable to start SQLcl: {error}\n"
        reason = "SQLcl could not be started"
        result = None
    except BaseException as error:
        # ASHARIF 2026-11-30: Ctrl-C or a termination signal. Keep what SQLcl printed, so a caller
        # (release run) can see which files finished; the interrupt itself is passed on unchanged.
        with contextlib.suppress(OSError):
            _write_log(resolved_run, getattr(error, "sqlcl_output", ""))
        raise

    try:
        _write_log(resolved_run, output)
    except OSError as error:
        raise SqlclError(f"could not preserve SQLcl diagnostics ({error})", resolved_run, output) from error

    dispatch_elapsed = round(time.monotonic() - started, 3)
    dispatch["dispatchSeconds"] = dispatch["scriptSeconds"]
    dispatch["elapsedSeconds"] = dispatch_elapsed
    dispatch["success"] = reason is None
    dispatch["status"] = (
        "timed-out" if timeout_elapsed is not None else
        "cancelled" if cancelled else
        "failed" if reason is not None else
        "success"
    )
    dispatch["returncode"] = completed.returncode if completed is not None else None
    _write_dispatch_evidence(resolved_run, dispatch)
    stats = active_dispatch_stats()
    if stats is not None:
        stats.record(dispatch)

    if timeout_elapsed is not None:
        raise SqlclTimeout(
            resolved_run,
            phase=session_phase,
            timeout_seconds=effective_timeout,
            elapsed_seconds=timeout_elapsed,
            output=output,
        )
    if cancelled:
        raise SqlclCancelled(reason or "SQLcl session cancelled", resolved_run, output)
    if reason is not None:
        raise SqlclError(reason, resolved_run, output)
    assert result is not None
    return result
