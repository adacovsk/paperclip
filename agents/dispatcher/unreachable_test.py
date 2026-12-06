"""Tests for the no-answer guard.  Run: python3 -m unittest agents/dispatcher/unreachable_test.py"""

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import tempfile  # noqa: E402
from unreachable import ApiUnreachable, read_refusals, record_refusal, skip_item, skip_unreachable, transport_failure  # noqa: E402

_spec = importlib.util.spec_from_file_location("dispatch", Path(__file__).with_name("dispatch.py"))
dispatch = importlib.util.module_from_spec(_spec)
sys.modules["dispatch"] = dispatch
_spec.loader.exec_module(dispatch)


class _Resp:
    def __init__(self, raw: bytes):
        self.raw = raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.raw


def api() -> "dispatch.Api":
    return dispatch.Api(dry_run=False)


class TransportFailure(unittest.TestCase):
    def test_timeout_and_dropped_connection_are_no_answer(self):
        self.assertTrue(transport_failure(TimeoutError("timed out")))
        self.assertTrue(transport_failure(ConnectionResetError()))
        self.assertTrue(transport_failure(urllib.error.URLError("refused")))

    def test_an_http_refusal_is_an_answer(self):
        self.assertFalse(transport_failure(urllib.error.HTTPError("u", 409, "conflict", {}, None)))


class Call(unittest.TestCase):
    def setUp(self):
        sleep = mock.patch.object(dispatch.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def test_a_get_that_times_out_once_is_retried(self):
        with mock.patch.object(dispatch.urllib.request, "urlopen",
                               side_effect=[TimeoutError("slow"), _Resp(b'{"ok": 1}')]) as urlopen:
            self.assertEqual(api().get("/x"), {"ok": 1})
        self.assertEqual(urlopen.call_count, 2)

    def test_a_get_that_never_answers_raises_unreachable(self):
        with mock.patch.object(dispatch.urllib.request, "urlopen", side_effect=TimeoutError("slow")) as urlopen:
            with self.assertRaises(ApiUnreachable):
                api().get("/x")
        self.assertEqual(urlopen.call_count, dispatch.GET_ATTEMPTS)

    def test_a_write_that_times_out_is_not_repeated(self):
        # It may have applied server-side; a repeat could apply it twice.
        with mock.patch.object(dispatch.urllib.request, "urlopen", side_effect=TimeoutError("slow")) as urlopen:
            with self.assertRaises(ApiUnreachable), contextlib.redirect_stdout(io.StringIO()):
                api().write("PATCH", "/issues/1", {"status": "todo"}, "w")
        self.assertEqual(urlopen.call_count, 1)

    def test_an_http_error_passes_through_unretried(self):
        err = urllib.error.HTTPError("u", 404, "missing", {}, None)
        with mock.patch.object(dispatch.urllib.request, "urlopen", side_effect=err) as urlopen:
            with self.assertRaises(urllib.error.HTTPError):
                api().get("/x")
        self.assertEqual(urlopen.call_count, 1)


class Guard(unittest.TestCase):
    def test_one_unreachable_item_costs_only_that_item(self):
        done = []
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for item in ("a", "b", "c"):
                with skip_unreachable(f"item {item}"):
                    if item == "b":
                        raise ApiUnreachable("GET /b: timed out")
                    done.append(item)
        self.assertEqual(done, ["a", "c"])
        self.assertIn("item b: API unreachable", out.getvalue())

    def test_other_errors_still_propagate(self):
        with self.assertRaises(KeyError):
            with skip_unreachable("x"):
                raise KeyError("k")

    def test_a_failed_or_timed_out_subprocess_is_contained(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with skip_unreachable("open-prs") as failed:
                raise subprocess.CalledProcessError(1, ["gh", "pr", "list", "--state", "open"], "",
                                                    "gh: not logged in\nrun gh auth login")
            with skip_unreachable("requeue") as slow:
                raise subprocess.TimeoutExpired(["bash", "requeue-base-red.sh"], 300)
        self.assertTrue(failed.skipped and slow.skipped)
        self.assertIn("open-prs: gh pr list exited 1: gh: not logged in; left for the next sweep", out.getvalue())
        self.assertIn("requeue: bash requeue-base-red.sh timed out after 300s", out.getvalue())

    def test_it_records_whether_it_skipped(self):
        with contextlib.redirect_stdout(io.StringIO()):
            with skip_unreachable("x") as hit:
                raise ApiUnreachable("no")
        with skip_unreachable("y") as clean:
            pass
        self.assertTrue(hit.skipped)
        self.assertFalse(clean.skipped)


if __name__ == "__main__":
    unittest.main()


def refused(code: int, body: bytes = b'{"error":"A planner hold cannot stand on a done task"}'):
    return urllib.error.HTTPError("http://x/api/issues/1", code, "refused", {}, io.BytesIO(body))


class ItemGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name, "refusals.json")
        patcher = mock.patch("unreachable.REFUSALS_FILE", self.file)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_a_refused_item_costs_only_that_item_and_says_why(self):
        done, out = [], io.StringIO()
        with contextlib.redirect_stdout(out):
            for item in ("a", "b", "c"):
                with skip_item(f"promote {item}"):
                    if item == "b":
                        raise refused(422)
                    done.append(item)
        self.assertEqual(done, ["a", "c"])
        self.assertIn("promote b: refused 422 (", out.getvalue())
        self.assertIn("A planner hold cannot stand on a done task", out.getvalue())

    def test_a_repeat_is_counted(self):
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(3):
                with skip_item("promote b"):
                    raise refused(422)
        entry = read_refusals()["promote b"]
        self.assertEqual((entry["count"], entry["status"]), (3, 422))
        self.assertIn("planner hold", entry["body"])

    def test_a_server_error_still_propagates(self):
        with self.assertRaises(urllib.error.HTTPError):
            with skip_item("promote b"):
                raise refused(500)

    def test_a_whole_step_guard_does_not_contain_a_refusal(self):
        with self.assertRaises(urllib.error.HTTPError):
            with skip_unreachable("promote"):
                raise refused(422)

    def test_it_still_contains_no_answer(self):
        with contextlib.redirect_stdout(io.StringIO()):
            with skip_item("x") as hit:
                raise ApiUnreachable("no")
        self.assertTrue(hit.skipped)

    def test_a_quiet_refusal_ages_out(self):
        record_refusal("old", 422, "", now=0.0, path=self.file)
        record_refusal("new", 409, "", now=30 * 3600, path=self.file)
        self.assertEqual(list(read_refusals(now=30 * 3600, path=self.file)), ["new"])
