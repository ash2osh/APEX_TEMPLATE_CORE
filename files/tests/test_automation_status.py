"""An automation whose schedule status alone differs after an import is a notice, not a failed import."""

from __future__ import annotations

import unittest
from pathlib import Path

import _test_subprocess_safety  # noqa: F401

from scripts.automation_status import schedule_status_difference, split_schedule_status

PATH = Path("shared-components/automations/nightly-orders.apx")


def automation(status: str | None = None, *, code: str = "null;", action_status: str = "") -> bytes:
    line = f"        scheduleStatus: {status}\n" if status else ""
    return (
        "automation nightly-orders (\n    name: Nightly Orders\n    execution {\n"
        f"        scheduleExpression: FREQ=DAILY;BYHOUR=3\n{line}        actionsInitiatedOn: always\n    }}\n\n"
        f"    action note (\n        source {{\n            plsqlCode:\n                ```plsql\n                {code}\n"
        f"                ```\n        }}\n        execution {{\n            sequence: 10\n{action_status}        }}\n    )\n\n)\n"
    ).encode()


class AutomationStatusTests(unittest.TestCase):
    def test_active_in_the_source_and_disabled_on_the_target(self) -> None:
        for target in (None, "disabled"):
            with self.subTest(target=target):
                found = schedule_status_difference(PATH, automation("active"), automation(target))
                self.assertIsNotNone(found)
                self.assertIn("automation nightly-orders is active in the source but disabled on the target", found.notice())
                self.assertIn("enable it there when it should run", found.notice())

    def test_disabled_in_the_source_and_active_on_the_target(self) -> None:
        found = schedule_status_difference(PATH, automation(), automation("active"))
        self.assertIn("is disabled in the source but active on the target", found.notice())
        self.assertIn("disable it there if it must not run", found.notice())

    def test_any_other_difference_still_counts(self) -> None:
        changed = automation(None, code="delete from orders;")
        self.assertIsNone(schedule_status_difference(PATH, automation("active"), changed))
        self.assertIsNone(schedule_status_difference(PATH, automation("active"), automation("active", code="x;")))
        for path in ("shared-components/lists/nightly-orders.apx", "pages/p00001.apx", "shared-components/automations/sub/x.apx"):
            self.assertIsNone(schedule_status_difference(Path(path), automation("active"), automation()))

    def test_only_the_line_of_the_automation_itself_is_left_out(self) -> None:
        inside_action = automation(None, action_status="            scheduleStatus: active\n")
        self.assertEqual(split_schedule_status(inside_action), (inside_action, "disabled"))
        in_code = automation(None, code="scheduleStatus: active")
        self.assertEqual(split_schedule_status(in_code), (in_code, "disabled"))
        self.assertEqual(split_schedule_status(automation("active")), (automation(), "active"))

    def test_the_rest_may_be_equal_after_normalization(self) -> None:
        expected, observed = b"// note\n" + automation("active"), automation()
        self.assertIsNone(schedule_status_difference(PATH, expected, observed))
        without_comment = lambda text: text.replace(b"// note\n", b"")  # noqa: E731
        self.assertIsNotNone(schedule_status_difference(PATH, expected, observed, normalize=without_comment))


if __name__ == "__main__":
    unittest.main()
