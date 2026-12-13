"""Tests for the issue-write read-back.  Run: python3 -m unittest agents/dispatcher/readback_test.py"""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import readback  # noqa: E402
from readback import MISMATCH_KEEP_SECONDS, check_write, record_mismatch, write_mismatches  # noqa: E402

_spec = importlib.util.spec_from_file_location("dispatch", Path(__file__).with_name("dispatch.py"))
dispatch = importlib.util.module_from_spec(_spec)
sys.modules["dispatch"] = dispatch
_spec.loader.exec_module(dispatch)

STORED = {"id": "u1", "identifier": "AA-7", "status": "todo", "assigneeAgentId": "w", "hold": None}


class WriteMismatches(unittest.TestCase):
    def test_a_write_stored_as_sent_has_none(self):
        self.assertEqual(write_mismatches({"status": "todo", "assigneeAgentId": "w", "comment": "why"}, STORED), [])

    def test_an_unknown_key_is_reported_as_dropped(self):
        found = write_mismatches({"assigneeId": "w"}, STORED)
        self.assertEqual(found, ["assigneeId: not a stored field, dropped"])

    def test_a_field_stored_other_than_sent_is_reported(self):
        found = write_mismatches({"status": "done"}, STORED)
        self.assertEqual(found, ["status: sent 'done', stored 'todo'"])

    def test_a_hold_is_read_back_by_kind(self):
        held = {**STORED, "status": "blocked", "hold": {"kind": "until_pr", "blockers": [{"identifier": "AA-1"}]}}
        self.assertEqual(write_mismatches({"hold": {"kind": "until_pr", "blockers": ["AA-1"]}}, held), [])
        self.assertEqual(write_mismatches({"hold": {"kind": "planner"}}, held),
                         ["hold: sent planner, stored until_pr"])

    def test_a_cleared_hold_that_stayed_is_reported(self):
        held = {**STORED, "hold": {"kind": "operator"}}
        self.assertEqual(write_mismatches({"hold": None}, held), ["hold: sent none, stored operator"])


class CheckWrite(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.file = Path(self.dir.name) / "m.json"

    def check(self, method, path, body, answer, now=1000.0):
        with contextlib.redirect_stdout(io.StringIO()):
            return check_write(method, path, body, answer, "  assign AA-7", now=now, file=self.file)

    def test_only_a_single_issue_patch_is_read_back(self):
        bad = {"assigneeId": "w"}
        self.assertEqual(self.check("POST", "/issues/u1/comments", bad, STORED), [])
        self.assertEqual(self.check("PATCH", "/agents/a1", bad, STORED), [])
        self.assertEqual(self.check("PATCH", "/issues/u1/builds", bad, STORED), [])
        self.assertEqual(self.check("PATCH", "/issues/u1", bad, None), [])
        self.assertFalse(self.file.exists())

    def test_a_mismatch_is_recorded_and_counted(self):
        self.check("PATCH", "/issues/u1", {"assigneeId": "w"}, STORED, now=1000.0)
        self.check("PATCH", "/issues/u1", {"assigneeId": "w"}, STORED, now=1060.0)
        entry = json.loads(self.file.read_text())["AA-7: assign AA-7"]
        self.assertEqual((entry["count"], entry["firstAt"], entry["lastAt"]), (2, 1000.0, 1060.0))
        self.assertEqual(entry["fields"], ["assigneeId: not a stored field, dropped"])

    def test_an_old_mismatch_is_dropped_when_a_new_one_is_recorded(self):
        record_mismatch("AA-1", "old", ["x"], now=0.0, file=self.file)
        record_mismatch("AA-2", "new", ["y"], now=MISMATCH_KEEP_SECONDS + 1.0, file=self.file)
        self.assertEqual(list(json.loads(self.file.read_text())), ["AA-2: new"])


class ApiWrite(unittest.TestCase):
    def test_every_api_write_is_read_back(self):
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / "m.json"
            answer = json.dumps(STORED).encode()
            resp = mock.MagicMock()
            resp.__enter__.return_value.read.return_value = answer
            with mock.patch.object(readback, "MISMATCH_FILE", file), \
                    mock.patch.object(dispatch.urllib.request, "urlopen", return_value=resp), \
                    contextlib.redirect_stdout(io.StringIO()):
                dispatch.Api(dry_run=False).write("PATCH", "/issues/u1", {"assigneeId": "w"}, "assign AA-7")
            self.assertIn("AA-7: assign AA-7", json.loads(file.read_text()))


if __name__ == "__main__":
    unittest.main()
