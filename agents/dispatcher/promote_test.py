"""Decision tests for promote.py.  Run: python3 -m unittest agents/dispatcher/promote_test.py"""

import importlib.util
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

_spec = importlib.util.spec_from_file_location("promote", Path(__file__).with_name("promote.py"))
promote = importlib.util.module_from_spec(_spec)
sys.modules["promote"] = promote
_spec.loader.exec_module(promote)

Board, judge = promote.Board, promote.judge
CLEAN = (0, "")
ROADMAP = "- **§4.983** — batch\n- **§4.1007** — split\n"


def task(title="§4.983 — Add a thing", ident="AA-1"):
    return {"identifier": ident, "title": title}


BODY = "**Where**: `src/systems/foo.rs`, `assets/data/en/feats.json`.\n"


class Parsing(unittest.TestCase):
    def test_paths_are_backticked_files_and_dirs(self):
        body = "Edit `src/a.rs` and `types.rs` in `src/components/`; key `shield_block`; `docs/ROADMAP.md:4`."
        self.assertEqual(promote.candidate_paths(body), ["src/a.rs", "types.rs", "src/components/"])

    def test_brace_paths_expand(self):
        body = "`src/x/a.rs` -> `src/x/a/{mod.rs, b.rs}`."
        self.assertEqual(promote.candidate_paths(body), ["src/x/a.rs", "src/x/a/mod.rs", "src/x/a/b.rs"])

    def test_bare_name_spelled_in_full_is_that_path(self):
        body = "Split `src/x/a.rs` into `src/x/a/{mod.rs,b.rs}`; re-exports in `mod.rs`; beside `c.rs`."
        self.assertEqual(promote.candidate_paths(body), ["src/x/a.rs", "src/x/a/mod.rs", "src/x/a/b.rs", "c.rs"])

    def test_split_mod_rs_is_not_contended_by_other_modules(self):
        body = "Split `src/x/a.rs` into `src/x/a/{mod.rs,b.rs}`; re-exports in `mod.rs`."
        board = self.board_with({"src/y/mod.rs": {"AA-2", "AA-3"}})
        self.assertEqual(judge(task("§4.983 — Split `src/x/a.rs`"), body, board, CLEAN, {}).action, "promote")

    def board_with(self, in_flight):
        return Board(roadmap=ROADMAP, in_flight=in_flight)

    def test_removes_keys_reads_only_the_removes_clause(self):
        body = "Removes: `anoint_ally`, `blood_rising` (in `class-sorcerer.txt`). Files: `src/x.rs`."
        self.assertEqual(promote.removes_keys(body), ["anoint_ally", "blood_rising"])

    def test_bare_file_name_matches_any_directory(self):
        self.assertTrue(promote.touches("types.rs", "src/resources/ability_data/types.rs"))
        self.assertTrue(promote.touches("src/components/", "src/components/health.rs"))
        self.assertFalse(promote.touches("src/a.rs", "src/ab.rs"))


class Claims(unittest.TestCase):
    """The claims check reads one listing, and agrees with section-claims.py."""

    LISTING = [
        {"id": "a", "identifier": "AA-2", "status": "in_progress", "title": "§4.983 — Add another thing"},
        {"id": "b", "identifier": "AA-3", "status": "cancelled", "title": "§4.983 — Add a thing"},
        {"id": "c", "identifier": "AA-4", "status": "backlog", "title": "Verify: AA-2 §4.983"},
    ]

    def test_a_live_task_on_the_section_is_a_claim_in_the_scripts_own_format(self):
        code, out = promote.run_claims(task(), BODY, self.LISTING)
        self.assertEqual((code, out), (1, "AA-2\tin_progress\tnames §4.983\t§4.983 — Add another thing\n"))

    def test_the_candidate_does_not_claim_against_itself(self):
        self.assertEqual(promote.run_claims(task(ident="AA-2"), BODY, self.LISTING), (0, ""))

    def test_no_section_is_no_claim(self):
        self.assertEqual(promote.run_claims(task(title="Tidy"), "", self.LISTING), (0, ""))


class TaskStatus(unittest.TestCase):
    def test_it_is_read_by_identifier_and_a_missing_task_is_none(self):
        paths = []

        def get(path):
            paths.append(path)
            if path.endswith("AA-9"):
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
            return {"status": "done"}

        api, cache = types.SimpleNamespace(get=get), {}
        self.assertEqual([promote.task_status(api, i, cache) for i in ("AA-8", "AA-9", "AA-8")], ["done", None, "done"])
        self.assertEqual(paths, ["/issues/AA-8", "/issues/AA-9"])


class RunTimeBudget(unittest.TestCase):
    def test_no_candidate_is_judged_past_the_stop_time(self):
        read = []
        api = types.SimpleNamespace(
            dry_run=True,
            get=lambda path: [{"name": "Worker", "runtimeConfig": {"heartbeat": {"maxConcurrentRuns": 5}}}]
            if path == "/agents" else read.append(path),
            issues=lambda **q: [{"id": "u", "identifier": "AA-1", "title": "t", "createdAt": "1"}]
            if q.get("status") == "backlog" else [],
        )
        with mock.patch.object(promote, "pace", return_value={"promote_slots": 5}), \
                mock.patch.object(promote, "git", return_value=""), \
                mock.patch.object(promote, "read_board", return_value=Board()):
            self.assertEqual(promote.promote(api, {"Worker": "w"}, Path("."), {}, stop_at=0.0), (0, 0))
        self.assertEqual(read, [])


class Judge(unittest.TestCase):
    def board(self, **kw):
        return Board(roadmap=ROADMAP, **kw)

    def test_clean_candidate_is_promoted(self):
        self.assertEqual(judge(task(), BODY, self.board(), CLEAN, {}).action, "promote")

    def test_same_title_in_flight_is_cancelled_as_duplicate(self):
        v = judge(task(), BODY, self.board(), (1, "AA-9\tin_review\tsame title\tx\n"), {})
        self.assertEqual(v.action, "cancel")
        self.assertIn("AA-9", v.reason)

    def test_sibling_batches_still_in_backlog_do_not_block(self):
        v = judge(task(), BODY, self.board(), (1, "AA-9\tbacklog\tnames §4.983\tx\nAA-8\tdone\tnames §4.983\tx\n"), {})
        self.assertEqual(v.action, "promote")

    def test_a_sibling_batch_being_written_holds_until_it_opens_its_pr(self):
        v = judge(task(), BODY, self.board(writing={"AA-9"}), (1, "AA-9\tin_review\tnames §4.983\tx\n"), {})
        self.assertEqual((v.action, v.blocker, v.hold_kind), ("hold", "AA-9", "opens its PR"))

    def test_a_sibling_parked_on_a_conflict_does_not_hold(self):
        v = judge(task(), BODY, self.board(), (1, "AA-9\tin_review\tnames §4.983\tx\n"), {})
        self.assertEqual(v.action, "promote")

    def test_a_root_directory_is_not_an_edit_surface(self):
        body = "**Where**: `src/`, `src/components/`, `src/systems/foo.rs`.\n"
        board = self.board(in_flight={"src/other.rs": {"AA-2", "AA-3"}, "src/components/x.rs": {"AA-2", "AA-3"}})
        self.assertEqual(judge(task(), body, board, CLEAN, {}).action, "promote")

    def test_a_folder_does_not_hold_but_a_file_named_beside_it_does(self):
        busy = {f"src/systems/ability_mechanics/execute/{n}.rs": {"AA-2", "AA-3"} for n in "ab"}
        board = self.board(in_flight=busy)
        for where in ("src/systems/ability_mechanics/", "src/systems/ability_mechanics/execute"):
            self.assertEqual(judge(task(), f"**Where**: `{where}`.\n", board, CLEAN, {}).action, "promote")
        body = "**Where**: `src/systems/ability_mechanics/`, `src/systems/ability_mechanics/execute/a.rs`.\n"
        v = judge(task(), body, board, CLEAN, {})
        self.assertEqual(v.action, "hold")
        self.assertIn("execute/a.rs", v.reason)

    def test_a_file_type_the_parser_does_not_know_is_still_a_file(self):
        self.assertFalse(promote.is_folder("assets/locales/en/hotbar.ftl"))
        board = self.board(in_flight={"assets/locales/en/hotbar.ftl": {"AA-2", "AA-3"}})
        self.assertEqual(judge(task(), "`assets/locales/en/hotbar.ftl`", board, CLEAN, {}).action, "hold")

    def test_only_a_standing_hold_on_a_folder_is_let_go(self):
        def held(note, kind="until_pr", **kw):
            return promote.held_on_folder({"kind": kind, "note": note, **kw})
        self.assertTrue(held("`src/systems/ability_mechanics/` has 39 live writers"))
        self.assertTrue(held("src/systems/ability_mechanics/ has 39 live writers"))
        self.assertFalse(held("`src/systems/foo.rs` has 2 live writers"))
        self.assertFalse(held("same-shaped chain"))
        self.assertFalse(held(None))
        self.assertFalse(held("`src/systems/x/` has 3 live writers", kind="until_merge"))
        self.assertFalse(held("`src/systems/x/` has 3 live writers", reheld=True))

    def test_a_held_sibling_is_not_in_flight(self):
        v = judge(task(), BODY, self.board(), (1, "AA-9\tblocked\tnames §4.983\tx\n"), {})
        self.assertEqual(v.action, "promote")

    def test_same_title_still_in_backlog_is_left_to_the_coordinator(self):
        v = judge(task(), BODY, self.board(), (1, "AA-9\tbacklog\tsame title\tx\n"), {})
        self.assertEqual(v.action, "judgment")

    def test_unreadable_claims_leave_it_to_the_coordinator(self):
        self.assertEqual(judge(task(), BODY, self.board(), (2, ""), {}).action, "judgment")

    def test_every_removed_key_gone_from_main_cancels_as_superseded(self):
        body = BODY + "Removes: `verdant_rest`.\n"
        v = judge(task(), body, self.board(), CLEAN, {"verdant_rest": False})
        self.assertEqual(v.action, "cancel")
        self.assertIn("superseded", v.reason)

    def test_a_key_still_on_main_does_not_cancel(self):
        body = BODY + "Removes: `a_key`, `b_key`.\n"
        v = judge(task(), body, self.board(), CLEAN, {"a_key": False, "b_key": True})
        self.assertEqual(v.action, "promote")

    def test_a_key_a_live_task_also_removes_holds_until_it_merges(self):
        body = BODY + "Removes: `a_key`.\n"
        v = judge(task(), body, self.board(live_keys={"a_key": {"AA-7"}}), CLEAN, {"a_key": True})
        self.assertEqual((v.action, v.blocker, v.hold_kind), ("hold", "AA-7", "merges"))

    def test_stated_ordering_goes_to_the_coordinator(self):
        body = BODY + "After §4.984 batch 1 so bloodlines are selectable.\n"
        self.assertEqual(judge(task(), body, self.board(), CLEAN, {}).action, "judgment")

    def test_a_reference_to_an_open_task_goes_to_the_coordinator(self):
        body = BODY + "Builds on AA-13055.\n"
        self.assertEqual(judge(task(), body, self.board(), CLEAN, {}).action, "judgment")

    def test_a_reference_to_a_closed_task_is_history(self):
        body = BODY + "Follow-up to AA-13055.\n"
        self.assertEqual(judge(task(), body, self.board(), CLEAN, {}, {"AA-13055"}).action, "promote")

    def test_a_section_gone_from_the_roadmap_goes_to_the_coordinator(self):
        self.assertEqual(judge(task("§4.999 — Gone"), BODY, self.board(), CLEAN, {}).action, "judgment")

    def test_no_paths_goes_to_the_coordinator(self):
        self.assertEqual(judge(task(), "What: a thing.", self.board(), CLEAN, {}).action, "judgment")

    def test_contended_path_holds_until_a_writer_opens_its_pr(self):
        board = self.board(in_flight={"src/systems/foo.rs": {"AA-2", "AA-3"}})
        v = judge(task(), BODY, board, CLEAN, {})
        self.assertEqual((v.action, v.hold_kind), ("hold", "opens its PR"))
        self.assertIn(v.blocker, {"AA-2", "AA-3"})

    def test_an_ancestor_is_never_the_contention_blocker(self):
        # The server refuses a hold on a task's own ancestor; the next writer is chosen.
        board = self.board(in_flight={"src/systems/foo.rs": {"AA-2", "AA-3", "AA-4"}})
        v = judge(task(), BODY, board, CLEAN, {}, ancestors=frozenset({"AA-2"}))
        self.assertEqual(v.action, "hold")
        self.assertIn(v.blocker, {"AA-3", "AA-4"})

    def test_contention_only_from_an_ancestor_promotes(self):
        board = self.board(in_flight={"src/systems/foo.rs": {"AA-2", "AA-3"}})
        v = judge(task(), BODY, board, CLEAN, {}, ancestors=frozenset({"AA-2", "AA-3"}))
        self.assertEqual(v.action, "promote")

    def test_an_ancestor_under_the_threshold_no_longer_counts(self):
        board = self.board(in_flight={"src/systems/foo.rs": {"AA-2", "AA-3"}})
        self.assertEqual(judge(task(), BODY, board, CLEAN, {}, ancestors=frozenset({"AA-2"})).action, "promote")

    def test_an_ancestor_removing_the_same_key_is_not_a_blocker(self):
        body = BODY + "Removes: `a_key`.\n"
        board = self.board(live_keys={"a_key": {"AA-7"}})
        v = judge(task(), body, board, CLEAN, {"a_key": True}, ancestors=frozenset({"AA-7"}))
        self.assertEqual(v.action, "promote")

    def test_an_ancestor_batch_in_flight_is_not_the_sibling_blocker(self):
        v = judge(task(), BODY, self.board(), (1, "AA-9\tin_progress\tnames §4.983\tx\n"), {},
                  ancestors=frozenset({"AA-9"}))
        self.assertEqual(v.action, "promote")

    def test_a_split_does_not_wait_on_its_ancestor(self):
        title = "§4.1007 — Split src/resources/campaign_data.rs into a module"
        body = "**Where**: `src/resources/campaign_data.rs`.\n"
        unlanded = {"src/resources/campaign_data.rs": ["AA-4", "AA-5", "AA-6"]}
        v = judge(task(title), body, self.board(unlanded=unlanded), CLEAN, {}, ancestors=frozenset({"AA-4"}))
        self.assertEqual(v.action, "promote")

    def test_one_writer_below_the_threshold_does_not_hold(self):
        board = self.board(in_flight={"src/systems/foo.rs": {"AA-2"}})
        self.assertEqual(judge(task(), BODY, board, CLEAN, {}).action, "promote")

    def test_a_split_waits_while_many_unlanded_branches_edit_its_file(self):
        title = "§4.1007 — Split src/resources/campaign_data.rs into a module"
        body = "**Where**: `src/resources/campaign_data.rs`.\n"
        unlanded = {"src/resources/campaign_data.rs": ["AA-4", "AA-5", "AA-6"]}
        v = judge(task(title), body, self.board(unlanded=unlanded), CLEAN, {})
        self.assertEqual((v.action, v.blocker, v.hold_kind), ("hold", "AA-4", "merges"))

    def test_a_split_with_few_unlanded_branches_is_promoted(self):
        title = "§4.1007 — Split src/resources/campaign_data.rs into a module"
        body = "**Where**: `src/resources/campaign_data.rs`.\n"
        unlanded = {"src/resources/campaign_data.rs": ["AA-4"]}
        self.assertEqual(judge(task(title), body, self.board(unlanded=unlanded), CLEAN, {}).action, "promote")

    def test_every_release_condition_a_verdict_names_has_a_hold_kind(self):
        self.assertEqual(promote.HOLD_KINDS[promote.Verdict("hold", "why", "AA-4").hold_kind], "until_merge")
        self.assertEqual(promote.HOLD_KINDS["opens its PR"], "until_pr")


class Writers(unittest.TestCase):
    """What counts as writing a file, measured on real worktrees."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name) / "proj"
        self.project.mkdir()
        self.git("init", "-q", "-b", "main")
        for name, text in {"src/list.rs": "enum List {}\n", "src/old.rs": "fn old() {}\n" * 9,
                           "data/a.json": "{}\n", "scripts/registry_files.txt": "# registries\n\nsrc/list.rs\n"}.items():
            self.write(self.project, name, text)
        self.commit(self.project)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args, cwd=None):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd or self.project,
                       check=True, capture_output=True)

    def write(self, root, name, text):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)

    def commit(self, root):
        self.git("add", "-A", cwd=root)
        self.git("commit", "-qm", "x", cwd=root)

    def worktree(self, ident):
        wt = self.project / ".paperclip" / "worktrees" / ident
        self.git("worktree", "add", "-q", "-b", f"task/{ident}", str(wt), "main")
        return wt

    def test_a_missing_worktree_returns_on_its_own_branch(self):
        self.git("remote", "add", "origin", str(self.project))
        wt = self.worktree("AA-1")
        self.write(wt, "data/kept.json", "{}\n")
        self.commit(wt)
        self.git("worktree", "remove", str(wt))
        promote.allocate(self.project, "AA-1")
        self.assertTrue((wt / "data/kept.json").exists())
        promote.allocate(self.project, "AA-2")  # no branch yet: cut from main
        self.assertFalse((wt.parent / "AA-2" / "data/kept.json").exists())

    def board(self, *idents):
        parents = [{"id": i, "identifier": i, "title": i, "status": "in_progress", "createdAt": i} for i in idents]
        api = types.SimpleNamespace(issues=lambda **_: parents, get=lambda _: {})
        return promote.read_board(api, self.project, {}, 2)

    def test_an_added_file_is_not_a_write(self):
        wt = self.worktree("AA-1")
        self.write(wt, "data/b.json", "{}\n")
        self.commit(wt)
        self.write(wt, "data/c.json", "{}\n")
        self.git("add", "-A", cwd=wt)
        self.write(wt, "data/a.json", "{ }\n")
        self.assertEqual(promote.branch_files(wt), {"data/a.json"})

    def test_a_rename_writes_the_path_it_takes_away(self):
        wt = self.worktree("AA-1")
        self.git("mv", "src/old.rs", "src/new.rs", cwd=wt)
        self.commit(wt)
        self.assertEqual(promote.branch_files(wt), {"src/old.rs"})

    def test_branches_adding_records_do_not_hold_the_directory(self):
        for i in ("AA-1", "AA-2"):
            wt = self.worktree(i)
            self.write(wt, f"assets/data/spells/{i}.json", "{}\n")
            self.commit(wt)
        body = "**Where**: `assets/data/spells/`, `assets/data/spells/new.json`.\n"
        self.assertEqual(judge(task(ident="AA-9"), body, self.board("AA-1", "AA-2"), CLEAN, {}).action, "promote")

    def test_a_registry_file_holds_nothing_but_its_split(self):
        for i in ("AA-1", "AA-2", "AA-3"):
            wt = self.worktree(i)
            self.write(wt, "src/list.rs", f"enum List {{ {i[-1]} }}\n")
            self.commit(wt)
        board = self.board("AA-1", "AA-2", "AA-3")
        body = "**Where**: `src/list.rs`.\n"
        self.assertEqual(judge(task(ident="AA-9"), body, board, CLEAN, {}).action, "promote")
        split = judge(task("Split `src/list.rs` by family", "AA-9"), body, board, CLEAN, {})
        self.assertEqual((split.action, split.hold_kind), ("hold", "merges"))

    def test_no_registry_list_exempts_nothing(self):
        self.git("rm", "-q", "scripts/registry_files.txt")
        self.commit(self.project)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertEqual(promote.registry_files(self.project), set())


class Assign(unittest.TestCase):
    def run_assign(self, current):
        writes = []
        api = types.SimpleNamespace(dry_run=False, get=lambda path: current,
                                    write=lambda *a: writes.append(a[2]))
        saved = promote.git
        promote.git = lambda cwd, *args: "task/AA-1\n"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ok = promote.allocate_and_assign(api, {"Worker": "w"}, Path(tmp), {"id": "i1", **task()}, BODY)
        finally:
            promote.git = saved
        return ok, writes

    def test_a_backlog_task_is_promoted_then_assigned(self):
        ok, writes = self.run_assign({"status": "backlog"})
        self.assertTrue(ok)
        self.assertEqual([w.get("status") for w in writes], ["todo", None])
        self.assertEqual(writes[1], {"assigneeAgentId": "w"})

    def test_a_task_dispatched_meanwhile_is_not_written_over(self):
        for current in ({"status": "in_progress", "assigneeAgentId": "w"}, {"status": "backlog", "assigneeAgentId": "w"},
                        {"status": "backlog", "executionRunId": "r"}):
            self.assertEqual(self.run_assign(current), (False, []))


if __name__ == "__main__":
    unittest.main()
