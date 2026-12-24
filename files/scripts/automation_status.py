"""The schedule status of an automation in APEXlang source, compared apart from the rest of its file.

ASHARIF 2026-12-24: APEX imports every automation as disabled, and publish enables only those that were active on the
target before the import. Where an automation is new or was switched off, the export after a correct import therefore
differs from the source in the one line `scheduleStatus:`. That is the state of the target, not a wrong import.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

AUTOMATION_FOLDER = Path("shared-components/automations")
# The automation's own block: an action inside it has an execution block too, but deeper.
_EXECUTION_RE = re.compile(rb"(?m)^ {4}execution \{\r?\n(?: {8}[^\n]*\n)*?( {8}scheduleStatus:[ ]*([A-Za-z]+)[ ]*\r?\n)")


@dataclass(frozen=True)
class StatusDifference:
    automation: str
    source: str
    target: str

    def notice(self) -> str:
        if self.target == "active":
            reason = "publish restored the state it had before the import"
            action = "disable it there if it must not run"
        else:
            reason = "APEX imports automations as disabled, and publish enables only those that were active before the import"
            action = "enable it there when it should run"
        return (
            f"NOTICE: automation {self.automation} is {self.source} in the source but {self.target} on the target: "
            f"{reason}; {action}"
        )


def split_schedule_status(source: bytes) -> tuple[bytes, str]:
    """The file without the automation's status line, and the status; a file without the line is disabled."""
    match = _EXECUTION_RE.search(source)
    if match is None:
        return source, "disabled"
    return source[:match.start(1)] + source[match.end(1):], match.group(2).decode("ascii").lower()


def schedule_status_difference(
    relative: Path, expected: bytes, observed: bytes, *, normalize: Callable[[bytes], object] | None = None
) -> StatusDifference | None:
    """The difference when the status is all that differs between the source and the export, else None."""
    if relative.parent != AUTOMATION_FOLDER or relative.suffix != ".apx":
        return None
    expected_rest, source = split_schedule_status(expected)
    observed_rest, target = split_schedule_status(observed)
    if source == target:
        return None
    if expected_rest != observed_rest and (normalize is None or normalize(expected_rest) != normalize(observed_rest)):
        return None
    name = "".join(character if character.isprintable() else "?" for character in relative.stem)
    return StatusDifference(name, source, target)
