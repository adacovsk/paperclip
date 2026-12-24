"""Tests for parse-nightly.py.  Run: python3 -m unittest agents/tester/parse_nightly_test.py"""

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("parse-nightly.py")
_spec = importlib.util.spec_from_file_location("parse_nightly", SCRIPT)
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)


class HeadlessFailures(unittest.TestCase):
    def result(self, runs: dict[str, tuple[int, str]]) -> list[dict]:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "exit").write_text("0")
            for name, (code, log) in runs.items():
                (state / f"{name}.exit").write_text(str(code))
                (state / f"{name}.log").write_text(log)
            out = subprocess.run([sys.executable, SCRIPT, tmp, "abc", ""], capture_output=True, text=True, check=True)
            return json.loads(out.stdout)["headless_failures"]

    def test_runs_that_die_of_one_cause_are_one_failure(self):
        self.assertEqual(
            self.result({
                "smoke": (1, "2026-12-24T10:42:28.503086Z ERROR game: no character to play\n"),
                "scenario-basic": (1, "2026-12-24T10:42:31.502614Z ERROR game: no character to play\n"),
                "scenario-cast": (101, "2026-12-24T10:42:28Z ERROR game: a sound is missing\n"
                                       "thread 'main' (4711) panicked at src/a.rs:3:5:\nboom\n"),
                "scenario-walk": (101, "thread 'Compute Task Pool (2)' (98) panicked at src/a.rs:3:5:\nboom\n"),
            }),
            [
                {"cause": "ERROR game: no character to play", "stages": ["smoke", "scenario-basic"]},
                {"cause": "panicked at src/a.rs:3:5", "stages": ["scenario-cast", "scenario-walk"]},
            ],
        )

    def test_the_panic_after_many_survived_errors_is_the_cause(self):
        log = "ERROR a sound is missing\n" * 40 + "thread 'main' (1) panicked at src/a.rs:3:5:\nboom\n"
        self.assertEqual(self.result({"smoke": (101, log)}), [{"cause": "panicked at src/a.rs:3:5", "stages": ["smoke"]}])

    def test_a_passed_or_killed_run_is_no_failure(self):
        self.assertEqual(self.result({"smoke": (0, "ERROR survived\n"), "scenario-basic": (137, "ERROR cut off\n")}), [])

    def test_a_silent_death_is_named_by_its_exit(self):
        self.assertEqual(self.result({"smoke": (124, "loading\n")}),
                         [{"cause": "exit 124 with no cause in the log", "stages": ["smoke"]}])


if __name__ == "__main__":
    unittest.main()
