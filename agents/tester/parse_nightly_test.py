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


def parse(files: dict[str, str]) -> dict:
    """The result JSON for a state directory holding `files`."""
    with tempfile.TemporaryDirectory() as tmp:
        for name, text in {"exit": "0", **files}.items():
            (Path(tmp) / name).write_text(text)
        out = subprocess.run([sys.executable, SCRIPT, tmp, "abc", ""], capture_output=True, text=True, check=True)
        return json.loads(out.stdout)


class HeadlessFailures(unittest.TestCase):
    def result(self, runs: dict[str, tuple[int, str]]) -> list[dict]:
        files = {f"{name}.exit": str(code) for name, (code, _) in runs.items()}
        return parse(files | {f"{name}.log": log for name, (_, log) in runs.items()})["headless_failures"]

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

    def test_a_log_in_colour_is_grouped_like_a_plain_one(self):
        line = "\x1b[2m2026-12-24T10:42:%d.5Z\x1b[0m \x1b[31mERROR\x1b[0m \x1b[2mgame\x1b[0m\x1b[2m:\x1b[0m no character to play\n"
        self.assertEqual(self.result({"smoke": (1, line % 28), "scenario-basic": (1, line % 31)}),
                         [{"cause": "ERROR game: no character to play", "stages": ["smoke", "scenario-basic"]}])

    def test_the_panic_after_many_survived_errors_is_the_cause(self):
        log = "ERROR a sound is missing\n" * 40 + "thread 'main' (1) panicked at src/a.rs:3:5:\nboom\n"
        self.assertEqual(self.result({"smoke": (101, log)}), [{"cause": "panicked at src/a.rs:3:5", "stages": ["smoke"]}])

    def test_a_passed_or_killed_run_is_no_failure(self):
        self.assertEqual(self.result({"smoke": (0, "ERROR survived\n"), "scenario-basic": (137, "ERROR cut off\n")}), [])

    def test_a_silent_death_is_named_by_its_exit(self):
        self.assertEqual(self.result({"smoke": (124, "loading\n")}),
                         [{"cause": "exit 124 with no cause in the log", "stages": ["smoke"]}])

    def test_a_run_that_could_not_be_started_is_no_failure_and_says_why(self):
        r = parse({"smoke.setup": "cp: cannot stat 'golden_character.json'\n", "scenario-basic.exit": "0"})
        self.assertEqual(r["headless_failures"], [])
        self.assertEqual(r["stages"]["smoke"],
                         {"exit": None, "ran": False, "setup_error": "cp: cannot stat 'golden_character.json'"})


class TestTargets(unittest.TestCase):
    def test_a_test_target_in_its_own_package_is_not_mistaken_for_the_games_unit_tests(self):
        log = """\
     Running integration_tests/main.rs (target/debug/deps/integration_tests-ea2e2f2defce1c07)
test vision::sees ... FAILED
test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.10s
     Running unittests src/lib.rs (target/debug/deps/a_game-925cb58785bd5151)
test ai::flees ... FAILED
test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.20s
     Running unittests src/main.rs (target/debug/deps/a_game-7f4800f71a8f33cb)
test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.30s
"""
        test = parse({"test.exit": "101", "test.log": log})["stages"]["test"]
        self.assertEqual([(f["target"], f["test"]) for f in test["failed"]],
                         [("integration_tests", "vision::sees"), ("lib", "ai::flees")])
        self.assertEqual(set(test["timings"]["run"]), {"integration_tests", "lib", "main"})


if __name__ == "__main__":
    unittest.main()
