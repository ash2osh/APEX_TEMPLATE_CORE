import subprocess
import _test_subprocess_safety  # noqa: F401
import tempfile
import unittest
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
STAMPER = ROOT / "scripts" / "stamp_publish_version.py"
HEADER = "app SAMPLE (\n    name: Sample\n"
BODY = "    logo {\n        type: text\n    }\n)\n"


class StampPublishVersionTests(unittest.TestCase):
    def stamp(self, source: str, developer: str = "ASHARIF", publish_date: str = "2026-09-26"):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "application.apx"
            path.write_text(source, encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(STAMPER), str(path), developer, "--date", publish_date],
                text=True,
                capture_output=True,
                check=False,
            )
            return result, path.read_text(encoding="utf-8")

    def test_default_version_is_written_with_first_tag_after_name(self) -> None:
        result, source = self.stamp(HEADER + BODY)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "Release 1.0 [ASHARIF-2026-09-26r001]")
        self.assertEqual(
            source,
            HEADER + '    version: "Release 1.0 [ASHARIF-2026-09-26r001]"\n' + BODY,
        )

    def test_same_developer_and_date_increments_counter(self) -> None:
        result, source = self.stamp(
            HEADER + '    version: "V2 Powered By xxx [ASHARIF-2026-09-26r009]"\n' + BODY
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('    version: "V2 Powered By xxx [ASHARIF-2026-09-26r010]"\n', source)

    def test_another_developer_continues_the_counter_for_the_date(self) -> None:
        # Restarting per developer could repeat an earlier tag (A-r001, B-r001,
        # A-r001), which would hide the imports in between from the guard.
        result, source = self.stamp(HEADER + '    version: "V2 [ASHARIF-2026-09-26r004]"\n' + BODY, "BOB")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('    version: "V2 [BOB-2026-09-26r005]"\n', source)

    def test_later_date_restarts_counter(self) -> None:
        result, source = self.stamp(
            HEADER + '    version: "V2 [ASHARIF-2026-09-26r004]"\n' + BODY, "BOB", "2026-09-27"
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('    version: "V2 [BOB-2026-09-27r001]"\n', source)

    def test_earlier_workstation_date_never_moves_the_tag_date_back(self) -> None:
        # A teammate behind in time zone must not restart a date already used.
        result, source = self.stamp(
            HEADER + '    version: "V2 [ASHARIF-2026-09-27r002]"\n' + BODY, "BOB", "2026-09-26"
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('    version: "V2 [BOB-2026-09-27r003]"\n', source)

    def test_bare_human_version_keeps_its_text(self) -> None:
        result, source = self.stamp(HEADER + "    version: V2 Powered By xxx\n" + BODY)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('    version: "V2 Powered By xxx [ASHARIF-2026-09-26r001]"\n', source)

    def test_quotes_and_backslashes_use_apexlang_escapes(self) -> None:
        result, source = self.stamp(HEADER + '    version: "V2 \\"beta\\" C:\\\\x [T]"\n' + BODY)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'V2 "beta" C:\\x [T] [ASHARIF-2026-09-26r001]')
        self.assertIn('    version: "V2 \\"beta\\" C:\\\\x [T] [ASHARIF-2026-09-26r001]"\n', source)

    def test_nested_version_attributes_are_not_the_application_version(self) -> None:
        result, source = self.stamp(HEADER + "    pwa {\n        version: 3\n    }\n" + BODY)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("        version: 3\n", source)
        self.assertIn('    version: "Release 1.0 [ASHARIF-2026-09-26r001]"\n', source)

    def test_invalid_input_fails_without_changing_the_file(self) -> None:
        for source, developer in (
            (HEADER + "    version: A\n    version: B\n" + BODY, "ASHARIF"),
            ("app SAMPLE (\n" + BODY, "ASHARIF"),
            (HEADER + '    version: "bad \\n escape"\n' + BODY, "ASHARIF"),
            (HEADER + "    version: " + "x" * 250 + "\n" + BODY, "ASHARIF"),
            (HEADER + BODY, "a-sharif"),
        ):
            with self.subTest(source=source[:40], developer=developer):
                result, after = self.stamp(source, developer)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(after, source)

    def test_ignores_version_and_name_lines_inside_fenced_blocks(self) -> None:
        source = (
            HEADER
            + "    source: ```\n"
            + '    version: "fake-inside-fence"\n'
            + '    name: "fake-name"\n'
            + "    ```\n"
            + '    version: "1.0 [OLD-2026-01-01r001]"\n'
            + BODY
        )
        result, after = self.stamp(source, "ASHARIF", "2026-12-25")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('    version: "fake-inside-fence"\n', after)
        self.assertIn('    version: "1.0 [ASHARIF-2026-12-25r001]"\n', after)

    def test_backticks_inside_a_value_or_comment_do_not_open_a_fence(self) -> None:
        for name in (
            '    name: "Demo ``` x"\n',
            '    name: Sample\n    // examples use ```sql\n',
            '    name: "a: ```"\n',
            '    name: Sample\n    comments: see ``` here\n',
        ):
            with self.subTest(name=name):
                source = "app SAMPLE (\n" + name + '    version: "1.0"\n' + BODY
                result, after = self.stamp(source)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(after, source.replace('"1.0"', '"1.0 [ASHARIF-2026-09-26r001]"'))

    def test_a_fence_that_starts_a_line_or_a_value_still_hides_its_lines(self) -> None:
        for opener in ("    source: ```sql\n", "    source:\n        ```\n", "  a-b.c:```\n"):
            with self.subTest(opener=opener):
                source = HEADER + opener + "    version: fake\n        ```\n" + BODY
                result, after = self.stamp(source)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("    version: fake\n", after)
                self.assertIn('    name: Sample\n    version: "Release 1.0 [', after)

    def test_only_a_newline_ends_a_line_and_offsets_stay_exact(self) -> None:
        from scripts.stamp_publish_version import find_version_lines, iter_unfenced_lines

        for separator in ("\x0b", "\x0c", "\x85", "\u2028"):
            for newline in ("\n", "\r\n"):
                with self.subTest(separator=separator, newline=newline):
                    value = f'"a{separator}b"'
                    source = newline.join(("app X (", f"    version: {value}", ")", ""))
                    (start, end, raw), = find_version_lines(source)
                    self.assertEqual(raw, value)
                    self.assertEqual(source[start:end], f"    version: {value}")
                    self.assertEqual(3, len([line for _s, _e, line in iter_unfenced_lines(source) if line]))

    def test_every_key_form_the_grammar_allows_opens_a_fence(self) -> None:
        for opener in (
            '    "k": ```sql\n',
            "    9lives: ```\n",
            "    $k: ```\n",
            "    /* c */ source: ```\n",
            "    /* a */ /* b */ \"a \\\" b\":```\n",
        ):
            with self.subTest(opener=opener):
                payload = opener + "    version: fake\n    name: Fake\n        ```\n"
                source = "app SAMPLE (\n" + payload + '    name: Sample\n    version: "1.0"\n' + BODY
                result, after = self.stamp(source)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(after, source.replace('"1.0"', '"1.0 [ASHARIF-2026-09-26r001]"'))

    def test_a_commented_key_or_value_still_does_not_open_a_fence(self) -> None:
        for line in ('    /* c */ name: "a: ```"\n', '    // "k": ```\n', '    /* c */ // k: ```\n',
                     '    /* a */ name: "x */ ```"\n'):
            with self.subTest(line=line):
                source = "app SAMPLE (\n" + line + '    version: "1.0"\n' + BODY
                result, after = self.stamp(source)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(after, source.replace('"1.0"', '"1.0 [ASHARIF-2026-09-26r001]"'))


if __name__ == "__main__":
    unittest.main()
