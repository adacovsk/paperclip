"""Signal-table tests for dispatch.py.  Run: python3 -m unittest agents/dispatcher/dispatch_test.py"""

import contextlib
from datetime import datetime, timezone
import io
import json
import importlib.util
import os
import subprocess
import tempfile
import time
import sys
import unittest
import urllib.error
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location("dispatch", Path(__file__).with_name("dispatch.py"))
dispatch = importlib.util.module_from_spec(_spec)
sys.modules["dispatch"] = dispatch  # dataclasses resolve annotations through sys.modules
_spec.loader.exec_module(dispatch)

GitState, decide, iso_ts = dispatch.GitState, dispatch.decide, dispatch.iso_ts
CLEAN = GitState(exists=True, ahead=2, head="a" * 40, changed=("src/x.rs",), merges_clean=True)


def parent(labels=("needs-build",), status="in_review", description=""):
    return {"identifier": "T-1", "title": "Thing", "status": status, "description": description,
            "labels": [{"id": n, "name": n} for n in labels], "updatedAt": "t"}


def child(title, status, created, key=None):
    return {"id": f"{title}@{created}", "identifier": "T-9", "title": title, "status": status, "createdAt": created,
            "updatedAt": created, "dedupeKey": key}


class WorkerStage(unittest.TestCase):
    def test_committed_clean_tree_gets_a_review(self):
        self.assertEqual(decide(parent(), [], CLEAN).kind, "review")

    def test_dirty_tree_is_handed_off(self):
        self.assertEqual(decide(parent(), [], GitState(exists=True, dirty=True, ahead=1)).kind, "handoff")

    def test_no_commits_is_handed_off(self):
        self.assertEqual(decide(parent(), [], GitState(exists=True)).kind, "handoff")

    def test_chain_is_handed_off(self):
        self.assertEqual(decide(parent(description="Chain: 3 steps\n"), [], CLEAN).kind, "handoff")

    def test_chain_mid_line_in_emphasis_is_handed_off(self):
        body = "- **Add the feature.** **Chain: 3 steps** (see the plan).\n"
        self.assertEqual(decide(parent(description=body), [], CLEAN).kind, "handoff")

    def test_chain_with_emphasis_on_the_word_alone_is_handed_off(self):
        body = "- **Label**: `needs-build`. **Priority**: medium. **Chain**: 2 steps.\n"
        self.assertEqual(decide(parent(description=body), [], CLEAN).kind, "handoff")

    def test_chain_step_trailer_is_not_a_chain_marker(self):
        self.assertEqual(decide(parent(description="Chain-step: 1\n"), [], CLEAN).kind, "review")

    def test_missing_worktree_is_handed_off(self):
        self.assertEqual(decide(parent(), [], GitState(exists=False)).kind, "handoff")

    def test_non_stage_children_do_not_block(self):
        followup = child("Wire a follow-up", "blocked", "1")
        self.assertEqual(decide(parent(), [followup], CLEAN).kind, "review")


class ReviewerStage(unittest.TestCase):
    review = child("Review: T-1", "done", "1", "review")

    def test_open_review_is_skipped(self):
        self.assertEqual(decide(parent(), [child("Review: T-1", "in_review", "1", "review")], CLEAN).kind, "skip")

    def test_needs_build_gets_a_verify(self):
        self.assertEqual(decide(parent(), [self.review], CLEAN).kind, "verify")

    def test_data_only_touching_loaded_data_gets_a_verify(self):
        git = GitState(exists=True, ahead=1, changed=("assets/packs/core/data/en/feats.json",))
        self.assertEqual(decide(parent(("data-only",)), [self.review], git).kind, "verify")

    def test_every_data_root_the_crate_loads_needs_cargo(self):
        # Content packs, the engine tables and locales are all deserialised by
        # unit tests; a root left out sends its edits past cargo.
        for path in ("assets/packs/extra/data/en/spells/level_01.spells.json",
                     "assets/engine/data/en/sizes.json", "assets/locales/en/ui.ftl"):
            with self.subTest(path=path):
                self.assertTrue(dispatch.CARGO_PATH.search(path))
                git = GitState(exists=True, ahead=1, changed=(path,))
                self.assertEqual(decide(parent(()), [self.review], git).kind, "verify")

    def test_paths_the_crate_never_loads_need_no_cargo(self):
        for path in ("scripts/check_x.py", "docs/x.md", "assets/sprites/x.png", "assets/data/en/old.json"):
            with self.subTest(path=path):
                self.assertFalse(dispatch.CARGO_PATH.search(path))

    def test_data_only_without_data_path_is_handed_off(self):
        git = GitState(exists=True, ahead=1, changed=("docs/x.md",))
        self.assertEqual(decide(parent(("data-only",)), [self.review], git).kind, "handoff")

    def test_unlabeled_touching_rust_gets_a_verify(self):
        self.assertEqual(decide(parent(()), [self.review], CLEAN).kind, "verify")

    def test_unlabeled_touching_nothing_cargo_reads_is_handed_off(self):
        git = GitState(exists=True, ahead=1, changed=("scripts/allowlist.txt", "docs/x.md"))
        self.assertEqual(decide(parent(()), [self.review], git).kind, "handoff")

    def test_label_line_in_the_body_counts(self):
        git = GitState(exists=True, ahead=1, changed=("docs/x.md",))
        body = parent((), description="What: x\n**Label**: needs-build\n")
        self.assertEqual(decide(body, [self.review], git).kind, "verify")

    def test_data_only_label_touching_rust_still_gets_a_verify(self):
        self.assertEqual(decide(parent(("data-only",)), [self.review], CLEAN).kind, "verify")

    def test_cancelled_review_is_handed_off(self):
        self.assertEqual(decide(parent(), [child("Review: T-1", "cancelled", "1", "review")], CLEAN).kind, "handoff")

    def test_open_pr_wins_over_a_re_review(self):
        stages = [child("Verify: T-1", "done", "1", "verify"), child("Review: T-1", "done", "2", "review")]
        self.assertEqual(decide(parent(), stages, CLEAN, pr_head="b" * 40).kind, "skip")

    def test_an_open_pr_that_conflicts_with_main_is_owed_a_fresh_verify(self):
        stages = [self.review, child("Verify: T-1", "done", "2", "verify")]
        conflicted = GitState(exists=True, ahead=2, head="a" * 40, changed=("src/x.rs",), conflicts=("src/x.rs",))
        decision = decide(parent(), stages, conflicted, pr_head="a" * 40)
        self.assertEqual((decision.kind, decision.reason), ("verify", dispatch.PR_CONFLICT))

    def test_a_schema_only_conflict_on_an_open_pr_is_reverified_too(self):
        stages = [self.review, child("Verify: T-1", "done", "2", "verify")]
        schemas = GitState(exists=True, ahead=2, changed=("src/x.rs",), conflicts=("assets/schemas/a.schema.json",))
        self.assertEqual(decide(parent(), stages, schemas, pr_head="a" * 40).reason, dispatch.PR_CONFLICT)

    def test_a_conflicting_open_pr_is_left_alone_when_it_cannot_be_resolved_here(self):
        stages = [self.review, child("Verify: T-1", "done", "2", "verify")]
        base = dict(exists=True, ahead=2, changed=("src/x.rs",), conflicts=("src/x.rs",))
        for git, who in (
            (GitState(**base, dirty=True), "a dirty tree is someone's unfinished edit"),
            (GitState(**base, deleted_on_main=True), "modify/delete is re-filed"),
        ):
            self.assertEqual(decide(parent(), stages, git, pr_head="a" * 40).reason, "PR open", who)
        held = decide(parent(status="blocked"), stages, GitState(**base), pr_head="a" * 40)
        self.assertEqual(held.reason, "PR open", "a blocked parent carries someone's hold")

    def test_a_conflicting_open_pr_goes_to_the_coordinator_past_the_cap(self):
        verifies = [child(f"Verify: T-1 #{n}", "done", str(n + 2), "verify") for n in range(dispatch.MAX_REBASES + 1)]
        conflicted = GitState(exists=True, ahead=2, changed=("src/x.rs",), conflicts=("src/x.rs",))
        self.assertEqual(decide(parent(), [self.review, *verifies], conflicted, pr_head="a" * 40).kind, "handoff")

    def test_clearing_the_landed_result_leaves_the_landed_marker(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dispatch, "VERIFY_DIR", Path(tmp)):
            for ext in ("exit", "cloud.resolve", "landed"):
                (Path(tmp) / f"T-1.{ext}").write_text("0")
            dispatch.clear_landed_result("T-1")
            dispatch.clear_landed_result("T-1")
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["T-1.landed"])

    def test_a_merged_parent_whose_worktree_was_reaped_is_not_handed_off(self):
        stages = [child("Verify: T-1", "done", "2026-01-02T00:00:00Z")]
        self.assertEqual(decide(parent(), stages, GitState(exists=False), pr_merged=True).kind, "skip")
        self.assertEqual(decide(parent(), stages, GitState(exists=False)).kind, "handoff")

    def test_a_verify_whose_pr_merged_is_left_to_the_merge_sweep(self):
        stages = [self.review, child("Verify: T-1", "done", "2", "verify")]
        self.assertEqual(decide(parent(), stages, CLEAN, pr_merged=True).kind, "skip")

    def test_a_verify_closed_done_with_no_pr_is_owed_a_fresh_verify(self):
        stages = [self.review, child("Verify: T-1", "done", "2", "verify")]
        decision = decide(parent(), stages, CLEAN)
        self.assertEqual((decision.kind, decision.reason), ("verify", "verify closed done with no PR; a fresh verify is owed"))
        self.assertIs(dispatch.unlanded_verify(dispatch.ordered_stages(stages)), stages[1])

    def test_a_second_verify_closed_done_with_no_pr_is_handed_off(self):
        stages = [self.review, child("Verify: T-1", "done", "2", "verify"), child("Verify: T-1", "done", "3", "verify")]
        decision = decide(parent(), stages, CLEAN)
        self.assertEqual((decision.kind, decision.reason), ("handoff", "2 verifies closed done with no PR"))

    def test_an_unlanded_verify_with_nothing_to_land_is_handed_off(self):
        stages = [self.review, child("Verify: T-1", "done", "2", "verify")]
        empty = GitState(exists=True, ahead=0, merges_clean=True)
        self.assertEqual(decide(parent(), stages, empty).kind, "handoff")
        dirty = GitState(exists=True, ahead=2, dirty=True, merges_clean=True)
        self.assertEqual(decide(parent(), stages, dirty).kind, "handoff")

    def test_an_unlanded_verify_on_a_chain_with_steps_left_is_handed_off(self):
        stages = [self.review, child("Verify: T-1", "done", "2", "verify")]
        git = GitState(exists=True, ahead=2, merges_clean=True, chain_steps=1)
        self.assertEqual(decide(parent(description="Chain: 2 steps"), stages, git).kind, "handoff")

    def cancelled_verify(self, at="2026-10-18T00:58:00Z"):
        return [self.review, {**child("Verify: T-1", "cancelled", "2", "verify"), "cancelledAt": at}]

    def test_a_cancelled_final_verify_sends_the_parent_back_for_rework(self):
        git = GitState(exists=True, ahead=2, merges_clean=True, head_at=iso_ts("2026-10-17T00:00:00Z"))
        self.assertEqual(decide(parent(), self.cancelled_verify(), git).kind, "rework")

    def test_rework_committed_after_the_cancel_gets_a_review(self):
        git = GitState(exists=True, ahead=3, merges_clean=True, head_at=iso_ts("2026-10-19T00:00:00Z"))
        self.assertEqual(decide(parent(), self.cancelled_verify(), git).kind, "review")

    def test_chain_rework_with_steps_left_is_handed_off_not_reviewed(self):
        git = GitState(exists=True, ahead=3, merges_clean=True, head_at=iso_ts("2026-10-19T00:00:00Z"), chain_steps=2)
        decision = decide(parent(description="**Chain: 3 steps**"), self.cancelled_verify(), git)
        self.assertEqual((decision.kind, decision.reason), ("handoff", "chain task, 2 of 3 steps committed"))

    def test_chain_rework_with_every_step_committed_gets_its_review(self):
        git = GitState(exists=True, ahead=3, merges_clean=True, head_at=iso_ts("2026-10-19T00:00:00Z"), chain_steps=3)
        self.assertEqual(decide(parent(description="Chain: 3 steps"), self.cancelled_verify(), git).kind, "review")

    def test_a_reviewed_chain_with_steps_left_is_not_verified(self):
        git = GitState(exists=True, ahead=3, merges_clean=True, changed=("src/x.rs",), chain_steps=1)
        self.assertEqual(decide(parent(description="Chain: 2 steps"), [self.review], git).kind, "handoff")

    def test_rework_on_a_dirty_tree_is_handed_off(self):
        git = GitState(exists=True, dirty=True, ahead=3, head_at=iso_ts("2026-10-19T00:00:00Z"))
        self.assertEqual(decide(parent(), self.cancelled_verify(), git).kind, "handoff")

    def test_a_cancelled_verify_followed_by_another_stage_is_not_a_ruling(self):
        stages = [*self.cancelled_verify(), child("Verify: T-1", "done", "3", "verify")]
        self.assertEqual(decide(parent(), stages, CLEAN, pr_merged=True).kind, "skip")

    def test_a_superseded_verify_is_not_a_ruling(self):
        # The rebase that answered it was opened before the Dispatcher cancelled it.
        verify = {**child("Verify: T-1", "cancelled", "2026-10-18T00:00:00Z", "verify"),
                  "cancelledAt": "2026-10-18T02:00:00Z"}
        rebase = child("Rebase task/T-1 onto origin/main", "done", "2026-10-18T01:00:00Z")
        git = GitState(exists=True, ahead=2, merges_clean=True, head_at=iso_ts("2026-10-19T00:00:00Z"))
        self.assertIsNone(dispatch.ruling_verify(dispatch.ordered_stages([self.review, verify, rebase])))
        self.assertEqual(decide(parent(), [self.review, verify, rebase], git).reason,
                         "verify finished; landing owns it")

    def test_ci_fix_key_counts_as_a_verify(self):
        stages = [self.review, child("ci-fix: abc", "in_review", "2", "ci-fix")]
        self.assertEqual(decide(parent(), stages, CLEAN).kind, "skip")


def stamped(title, status, created, closed=None, key=None):
    c = {**child(title, status, created, key), "updatedAt": closed or created}
    if status == "cancelled":
        c["cancelledAt"] = closed or created
    return c


REBASE_TITLE = "Rebase task/T-1 onto origin/main"


class RulingThenRebases(unittest.TestCase):
    """A Verify cancelled by hand, then only rebases: the ruling still decides the parent."""
    review = stamped("Review: T-1", "done", "2026-10-10T00:00:00Z", key="review")
    verify = stamped("Verify: T-1", "cancelled", "2026-10-11T00:00:00Z", "2026-10-11T12:00:00Z", key="verify")

    def rebases(self, last_status, last_closed="2026-10-14T00:00:00Z"):
        return [stamped(REBASE_TITLE, "done", "2026-10-12T00:00:00Z", "2026-10-12T06:00:00Z"),
                stamped(REBASE_TITLE, "done", "2026-10-13T00:00:00Z", "2026-10-13T06:00:00Z"),
                stamped(REBASE_TITLE, last_status, "2026-10-14T00:00:00Z", last_closed)]

    def git(self, head_at, **kw):
        return GitState(exists=True, ahead=3, head="a" * 40, merges_clean=True, head_at=iso_ts(head_at), **kw)

    def test_rework_after_a_cancelled_last_rebase_gets_a_review(self):
        stages = [self.review, self.verify, *self.rebases("cancelled")]
        self.assertEqual(decide(parent(), stages, self.git("2026-10-15T00:00:00Z")).kind, "review")
        self.assertIs(dispatch.ruling_verify(dispatch.ordered_stages(stages))[0], self.verify)

    def test_no_commit_since_the_last_rebase_is_rework(self):
        # The rebases rewrote the head after the ruling: that is not rework.
        stages = [self.review, self.verify, *self.rebases("cancelled")]
        self.assertEqual(decide(parent(), stages, self.git("2026-10-13T03:00:00Z")).kind, "rework")
        self.assertEqual(decide(parent(), stages, self.git("2026-10-11T06:00:00Z")).kind, "rework")

    def test_rework_after_done_rebases_gets_a_review(self):
        stages = [self.review, self.verify, *self.rebases("done")]
        self.assertEqual(decide(parent(), stages, self.git("2026-10-15T00:00:00Z")).kind, "review")
        self.assertEqual(decide(parent(), stages, self.git("2026-10-13T03:00:00Z")).kind, "rework")

    def test_a_running_rebase_after_the_ruling_holds_the_parent(self):
        for status in ("todo", "in_progress"):
            stages = [self.review, self.verify, *self.rebases(status)]
            self.assertEqual(decide(parent(), stages, self.git("2026-10-15T00:00:00Z")).kind, "skip")

    def test_a_finished_clean_rebase_after_the_ruling_is_not_reverified(self):
        stages = [self.review, self.verify, *self.rebases("in_review")]
        self.assertEqual(decide(parent(), stages, self.git("2026-10-15T00:00:00Z")).kind, "review")
        self.assertEqual(decide(parent(), stages, self.git("2026-10-13T23:00:00Z")).kind, "rework")

    def test_a_finished_rebase_that_still_conflicts_rebases_again_up_to_the_cap(self):
        git = GitState(exists=True, ahead=3, head="a" * 40, conflicts=("src/x.rs",),
                       head_at=iso_ts("2026-10-15T00:00:00Z"))
        stages = [self.review, self.verify, *self.rebases("in_review")[1:]]
        self.assertEqual(decide(parent(), stages, git).kind, "rebase")
        stages = [self.review, self.verify, *self.rebases("in_review")]
        self.assertEqual(decide(parent(), stages, git).reason,
                         "rebase finished but the branch still does not merge cleanly")

    def test_a_finished_rebase_the_open_pr_carries_only_closes(self):
        stages = [self.review, self.verify, *self.rebases("in_review")]
        git = self.git("2026-10-15T00:00:00Z")
        self.assertEqual(decide(parent(), stages, git, pr_head=git.head).kind, "close-rebase")

    def test_rework_on_a_dirty_tree_is_handed_off(self):
        stages = [self.review, self.verify, *self.rebases("cancelled")]
        self.assertEqual(decide(parent(), stages, self.git("2026-10-15T00:00:00Z", dirty=True)).kind, "handoff")

    def test_a_chain_with_steps_left_is_handed_off(self):
        stages = [self.review, self.verify, *self.rebases("cancelled")]
        git = self.git("2026-10-15T00:00:00Z", chain_steps=1)
        self.assertEqual(decide(parent(description="Chain: 2 steps"), stages, git).kind, "handoff")

    def test_a_ruling_on_a_ready_pr_still_sends_the_work_back(self):
        stages = [self.review, self.verify]
        before, after = self.git("2026-10-11T06:00:00Z"), self.git("2026-10-15T00:00:00Z")
        self.assertEqual(decide(parent(), stages, before, pr_head="b" * 40).kind, "rework")
        self.assertEqual(decide(parent(), stages, after, pr_head="b" * 40).kind, "review")

    def test_an_open_pr_with_no_ruling_is_still_left_alone(self):
        done = stamped("Verify: T-1", "done", "2026-10-11T00:00:00Z", key="verify")
        self.assertEqual(decide(parent(), [self.review, done], self.git("2026-10-15T00:00:00Z"),
                                pr_head="b" * 40).reason, "PR open")

    def test_a_later_verify_or_review_ends_the_ruling(self):
        rebases = self.rebases("done")
        git = self.git("2026-10-16T00:00:00Z")
        later = stamped("Verify: T-1", "done", "2026-10-15T00:00:00Z", key="verify")
        self.assertEqual(decide(parent(), [self.review, self.verify, *rebases, later], git, pr_merged=True).reason,
                         "verify finished; landing owns it")
        later = stamped("Review: T-1", "in_review", "2026-10-15T00:00:00Z", key="review")
        self.assertEqual(decide(parent(), [self.review, self.verify, *rebases, later], git).kind, "skip")
        later = stamped("Review: T-1", "done", "2026-10-15T00:00:00Z", key="review")
        self.assertEqual(decide(parent(), [self.review, self.verify, *rebases, later], git).kind, "verify")


class RebaseStage(unittest.TestCase):
    stages = [child("Verify: T-1", "done", "1", "verify"), child("Rebase task/T-1 onto origin/main", "in_review", "2")]

    def test_clean_rebase_gets_a_re_verify(self):
        self.assertEqual(decide(parent(), self.stages, CLEAN).kind, "reverify")

    def test_rebase_already_on_the_pr_only_closes(self):
        self.assertEqual(decide(parent(), self.stages, CLEAN, pr_head=CLEAN.head).kind, "close-rebase")

    def test_rebase_behind_a_stale_pr_re_verifies(self):
        self.assertEqual(decide(parent(), self.stages, CLEAN, pr_head="b" * 40).kind, "reverify")

    def test_still_conflicting_is_handed_off(self):
        git = GitState(exists=True, ahead=1, head="a" * 40, merges_clean=False)
        self.assertEqual(decide(parent(), self.stages, git).kind, "handoff")

    def test_blocked_parent_is_handed_off(self):
        # Clearing a block the Coordinator wrote is the Coordinator's call.
        self.assertEqual(decide(parent(status="blocked"), self.stages, CLEAN).kind, "handoff")

    def test_running_rebase_is_skipped(self):
        stages = [child("Rebase task/T-1 onto origin/main", "in_progress", "2")]
        self.assertEqual(decide(parent(), stages, CLEAN).kind, "skip")


CONFLICTED = GitState(exists=True, ahead=2, head="a" * 40, conflicts=("src/x.rs",))
VERIFY_BLOCKED = child("Verify: T-1", "blocked", "1", "verify")
REBASE_DONE = child("Rebase task/T-1 onto origin/main", "in_review", "2")


class SupersededStages(unittest.TestCase):
    def test_a_blocked_verify_does_not_hold_back_its_finished_rebase(self):
        self.assertEqual(decide(parent(), [VERIFY_BLOCKED, REBASE_DONE], CLEAN).kind, "reverify")

    def test_a_blocked_review_resumes_instead_of_a_verify(self):
        review = child("Review: T-1", "blocked", "1", "review")
        self.assertEqual(decide(parent(), [review, REBASE_DONE], CLEAN).kind, "resume-review")

    def test_a_stage_opened_after_the_rebase_still_counts(self):
        later = child("Verify: T-1", "blocked", "3", "verify")
        self.assertEqual(decide(parent(), [REBASE_DONE, later], CONFLICTED).kind, "rebase")
        running = child("Verify: T-1", "in_review", "3", "verify")
        self.assertEqual(decide(parent(), [REBASE_DONE, running], CLEAN).kind, "skip")

    def test_a_running_rebase_still_holds_the_parent(self):
        running = child("Rebase task/T-1 onto origin/main", "todo", "2")
        self.assertEqual(decide(parent(), [VERIFY_BLOCKED, running], CLEAN).kind, "skip")


    def test_a_rebase_closed_by_hand_still_re_verifies(self):
        closed = child("Rebase task/T-1 onto origin/main", "done", "2")
        self.assertEqual(decide(parent(), [VERIFY_BLOCKED, closed], CLEAN).kind, "reverify")

    def test_a_closed_rebase_with_nothing_blocked_is_history(self):
        verify = child("Verify: T-1", "done", "1", "verify")
        closed = child("Rebase task/T-1 onto origin/main", "done", "2")
        self.assertNotEqual(decide(parent(), [verify, closed], CLEAN).kind, "reverify")

    def test_a_resumed_review_that_finished_gets_a_verify(self):
        review = child("Review: T-1", "done", "1", "review")
        closed = child("Rebase task/T-1 onto origin/main", "done", "2")
        self.assertEqual(decide(parent(), [review, closed], CLEAN).kind, "verify")

    def test_a_cancelled_parent_is_left_alone(self):
        self.assertEqual(decide(parent(status="cancelled"), [VERIFY_BLOCKED, REBASE_DONE], CLEAN).kind, "skip")

    def test_a_resumed_review_changes_its_assignee_so_the_reviewer_wakes(self):
        class Recorder:
            def __init__(self):
                self.writes = []

            def get(self, path):
                return []

            def write(self, method, path, body, what):
                self.writes.append(body)

            set_status = dispatch.Api.set_status
            overtaken = dispatch.Api.overtaken

        api = Recorder()
        review = child("Review: T-1", "blocked", "1", "review")
        stages = dispatch.ordered_stages([review, REBASE_DONE])
        dispatch.retire_superseded(api, {"Reviewer": "rev"}, stages, REBASE_DONE, resume=True)
        assignees = [w["assigneeAgentId"] for w in api.writes if "assigneeAgentId" in w]
        self.assertEqual(assignees, [None, "rev"])


class RebaseDispatch(unittest.TestCase):
    def test_a_verify_blocked_on_a_conflict_gets_a_rebase(self):
        d = decide(parent(), [VERIFY_BLOCKED], CONFLICTED)
        self.assertEqual((d.kind, d.reason), ("rebase", "src/x.rs"))

    def test_a_rebased_branch_main_moved_past_gets_another(self):
        self.assertEqual(decide(parent(), [VERIFY_BLOCKED, REBASE_DONE], CONFLICTED).kind, "rebase")

    def test_the_cap_hands_off_to_the_operator(self):
        used = [child("Rebase task/T-1 onto origin/main", "done", str(i)) for i in range(2, 2 + dispatch.MAX_REBASES)]
        last = child("Rebase task/T-1 onto origin/main", "in_review", "9")
        self.assertEqual(decide(parent(), [VERIFY_BLOCKED, *used[1:], last], CONFLICTED).kind, "handoff")

    def test_schema_only_conflicts_are_not_rebased(self):
        git = GitState(exists=True, ahead=1, conflicts=("assets/schemas/feats.schema.json",))
        self.assertEqual(decide(parent(), [VERIFY_BLOCKED], git).kind, "skip")

    def test_schema_paths_are_left_out_of_the_task(self):
        git = GitState(exists=True, ahead=1, conflicts=("assets/schemas/a.json", "src/x.rs"))
        self.assertEqual(decide(parent(), [VERIFY_BLOCKED], git).reason, "src/x.rs")

    def test_modify_delete_is_not_rebased(self):
        git = GitState(exists=True, ahead=1, conflicts=("src/x.rs",), deleted_on_main=True)
        self.assertEqual(decide(parent(), [VERIFY_BLOCKED], git).kind, "skip")

    def test_a_blocked_parent_keeps_its_hold(self):
        self.assertEqual(decide(parent(status="blocked"), [VERIFY_BLOCKED], CONFLICTED).kind, "skip")

    def test_a_worker_returned_rebase_blocked_is_not_retried(self):
        gave_up = child("Rebase task/T-1 onto origin/main", "blocked", "2")
        self.assertNotEqual(decide(parent(), [VERIFY_BLOCKED, gave_up], CONFLICTED).kind, "rebase")

    def test_parses_merge_tree_name_only(self):
        out = ("abc123\nsrc/x.rs\nsrc/x.rs\nsrc/y.rs\n\nAuto-merging src/x.rs\n"
               "CONFLICT (content): Merge conflict in src/x.rs\n")
        self.assertEqual(dispatch.parse_merge_tree(out), (("src/x.rs", "src/y.rs"), ()))
        out = "abc\nsrc/z.rs\n\nCONFLICT (modify/delete): src/z.rs deleted in origin/main and modified in HEAD.\n"
        self.assertEqual(dispatch.parse_merge_tree(out), (("src/z.rs",), ("src/z.rs",)))

    def test_a_module_split_on_main_is_ported(self):
        git = GitState(exists=True, ahead=1, conflicts=("src/x.rs",), split_on_main=("src/x.rs",))
        self.assertEqual(decide(parent(), [VERIFY_BLOCKED], git).kind, "rebase")
        self.assertEqual(dispatch.split_dir("src/a/b.rs"), "src/a/b")
        self.assertEqual(dispatch.split_dir("scripts/gen/profiles.py"), "scripts/gen/profiles")
        self.assertIsNone(dispatch.split_dir("assets/a.json"))


class Holds(unittest.TestCase):
    def test_a_re_hold_waits_out_an_open_pr_but_not_a_closed_blocker(self):
        open_pr = {"AA-9": {"identifier": "AA-9", "status": "in_review"}}
        self.assertIn("PR", dispatch.hold_release(("AA-9",), "pr", open_pr, {"AA-9"}, re_held=False))
        self.assertIsNone(dispatch.hold_release(("AA-9",), "pr", open_pr, {"AA-9"}, re_held=True))
        merged = {"AA-9": {"identifier": "AA-9", "status": "done"}}
        self.assertEqual(dispatch.hold_release(("AA-9",), "pr", merged, set(), re_held=True), "AA-9 is done")

    def test_a_hold_on_several_blockers_waits_for_every_one(self):
        blockers = {"AA-1": {"identifier": "AA-1", "status": "done"}, "AA-2": {"identifier": "AA-2", "status": "in_review"}}
        self.assertIsNone(dispatch.hold_release(("AA-1", "AA-2"), "merge", blockers, set(), re_held=False))
        self.assertIsNone(dispatch.hold_release(("AA-1", "AA-3"), "merge", blockers, set(), re_held=False))
        blockers["AA-2"]["status"] = "cancelled"
        self.assertEqual(
            dispatch.hold_release(("AA-1", "AA-2"), "merge", blockers, set(), re_held=False),
            "AA-1 is done; AA-2 is cancelled",
        )

    def test_merge_hold_waits_for_the_merge(self):
        in_review = {"identifier": "A-1", "status": "in_review"}
        self.assertIsNone(dispatch.hold_resolved(in_review, "merge", True))
        self.assertIn("done", dispatch.hold_resolved({"identifier": "A-1", "status": "done"}, "merge", False))

    def test_pr_hold_releases_on_the_pr(self):
        in_review = {"identifier": "A-1", "status": "in_review"}
        self.assertIn("PR", dispatch.hold_resolved(in_review, "pr", True))
        self.assertIsNone(dispatch.hold_resolved(in_review, "pr", False))
        self.assertIsNone(dispatch.hold_resolved(None, "pr", True))



class EscalationHolds(unittest.TestCase):
    """Every blocked stage with no hold gets the hold its escalation's cause names."""

    VERIFY = {"id": "v", "identifier": "AA-20"}
    PARENT = {"identifier": "AA-2", "status": "in_review"}
    STAGE_AGENTS = {"arch", "rev"}
    CONFLICT = GitState(exists=True, ahead=2, head="a" * 40, conflicts=("src/x.rs",))
    MARKER = dispatch.BaseRed("AA-2", "b" * 40, "AA-20", ())

    @staticmethod
    def comment(at, body, author="arch"):
        return {"createdAt": at, "body": body, "authorAgentId": author}

    def hold(self, comments=(), git=CLEAN, stage=None, parent=None, marker=None, repair=None, rebases=0):
        return dispatch.escalation_hold(stage or self.VERIFY, parent or self.PARENT, list(comments), git,
                                        marker, repair, self.STAGE_AGENTS, rebases)

    def test_a_held_stage_needs_none(self):
        held = {**self.VERIFY, "hold": {"kind": "operator", "blockers": [], "note": "needs a ruling"}}
        self.assertIsNone(self.hold([self.comment("1", "PAPERCLIP-ESCALATE: x")], stage=held))

    def test_a_parent_the_worker_holds_is_left_to_its_run(self):
        for status in ("todo", "in_progress"):
            self.assertIsNone(self.hold(parent={**self.PARENT, "status": status}))

    def test_a_held_parent_lends_the_stage_its_hold(self):
        parent = {**self.PARENT, "status": "blocked",
                  "hold": {"kind": "until_merge", "blockers": [{"id": "x", "identifier": "AA-9"}], "note": None}}
        got = self.hold([self.comment("1", "PAPERCLIP-ESCALATE: x")], git=self.CONFLICT, parent=parent)
        self.assertEqual((got.kind, got.blockers), ("until_merge", ("AA-9",)))
        self.assertIn("parent AA-2 is held until AA-9 merged", got.note)
        parent["hold"] = {"kind": "operator", "blockers": [], "note": "needs a ruling"}
        self.assertEqual(self.hold(parent=parent).kind, "operator")

    def test_base_red_waits_on_the_live_main_repair(self):
        got = self.hold([self.comment("1", "PAPERCLIP-ESCALATE: main does not compile")],
                        marker=self.MARKER, repair="AA-77")
        self.assertEqual((got.kind, got.blockers), ("until_merge", ("AA-77",)))
        self.assertIn("requeue-base-red.sh", got.note)

    def test_base_red_with_no_repair_names_the_requeue(self):
        got = self.hold([self.comment("1", "PAPERCLIP-ESCALATE: main does not compile")], marker=self.MARKER)
        self.assertEqual((got.kind, got.blockers), ("other", ()))
        self.assertIn("bbbbbbbbb", got.note)
        self.assertIn("main does not compile", got.note)

    def test_a_clean_branch_goes_to_the_planner_with_the_escalation_reason(self):
        comments = [self.comment("2", "Two worn-item tests fail.\n\nPAPERCLIP-ESCALATE: pick a scope for the Epaulet slot")]
        self.assertEqual(self.hold(comments), dispatch.StageHold("planner", "AA-20 escalated: pick a scope for the Epaulet slot"))

    def test_a_marked_escalation_routes_whoever_posted_it(self):
        comments = [self.comment("1", "Red twice.\n\nPAPERCLIP-ESCALATE: cloud lane gave up", None)]
        self.assertEqual(self.hold(comments).note, "AA-20 escalated: cloud lane gave up")

    def test_a_prose_escalation_reads_by_its_first_line_past_later_remarks(self):
        comments = [
            self.comment("1", "Two lib tests fail outside this task's files.\nDetail follows."),
            {"createdAt": "2", "body": "Operator: not mine to rule on.", "authorAgentId": None, "authorUserId": "op"},
            self.comment("3", "Handing to the Architect: its verify result needs a model.", "disp"),
        ]
        self.assertEqual(self.hold(comments).note, "AA-20 escalated: Two lib tests fail outside this task's files.")

    def test_a_stage_with_no_comment_is_still_held(self):
        got = self.hold()
        self.assertEqual(got.kind, "planner")
        self.assertIn("no `Held:` line", got.note)

    def test_modify_delete_goes_to_the_planner_to_re_file(self):
        git = GitState(exists=True, ahead=2, conflicts=("assets/x.json",), deleted_on_main=True)
        got = self.hold([self.comment("1", "needs operator merge", "rev")], git=git)
        self.assertEqual(got.kind, "planner")
        self.assertIn("re-file", got.note)
        self.assertIn("assets/x.json", got.note)

    def test_a_conflict_past_the_rebase_cap_goes_to_the_operator(self):
        got = self.hold([self.comment("1", "PAPERCLIP-ESCALATE: conflict")], git=self.CONFLICT,
                        rebases=dispatch.MAX_REBASES)
        self.assertEqual(got.kind, "operator")
        self.assertIn("the cap", got.note)

    def test_any_other_conflict_goes_to_the_operator(self):
        parent = {**self.PARENT, "status": "blocked"}  # no rebase is dispatched under a blocked parent
        got = self.hold([self.comment("1", "PAPERCLIP-ESCALATE: conflict with main")], git=self.CONFLICT, parent=parent)
        self.assertEqual(got.kind, "operator")
        self.assertIn("src/x.rs", got.note)
        self.assertIn("conflict with main", got.note)

    def test_a_stage_re_dispatched_since_it_was_read_is_not_held(self):
        class Api:
            def __init__(self, fresh):
                self.fresh = fresh

            def get(self, path):
                return self.fresh

        read = {"id": "v", "status": "blocked", "assigneeAgentId": "arch"}
        self.assertTrue(dispatch.still_parked(Api({"status": "blocked", "assigneeAgentId": "arch"}), read))
        self.assertFalse(dispatch.still_parked(Api({"status": "todo", "assigneeAgentId": "arch"}), read))
        self.assertFalse(dispatch.still_parked(Api({"status": "blocked", "assigneeAgentId": "planner"}), read))

    class Api:
        dry_run = False

        def __init__(self):
            self.writes = []

        def hold(self, issue, kind, what, blockers=(), note=None, **fields):
            self.writes.append((kind, tuple(blockers), note, fields))

    def test_a_planner_hold_is_the_planners_wake(self):
        api = self.Api()
        dispatch.hold_escalation(api, {"Planner": "pl"}, self.VERIFY, dispatch.StageHold("planner", "pick"))
        self.assertEqual(api.writes[0][0], "planner")
        self.assertEqual((api.writes[0][3]["status"], api.writes[0][3]["assigneeAgentId"]), ("todo", "pl"))

    def test_other_holds_park_the_stage(self):
        api = self.Api()
        dispatch.hold_escalation(api, {"Planner": "pl"}, self.VERIFY,
                                 dispatch.StageHold("until_merge", "wait", ("AA-77",)))
        self.assertEqual(api.writes, [("until_merge", ("AA-77",), "wait", {})])

    def test_with_no_planner_a_planner_hold_is_the_operators(self):
        api = self.Api()
        dispatch.hold_escalation(api, {}, self.VERIFY, dispatch.StageHold("planner", "pick"))
        self.assertEqual(api.writes[0][0], "operator")
        self.assertIn("pick", api.writes[0][2])


class BuildPending(unittest.TestCase):
    """A parked Verify with a build out, or an unread result, is route_sentinels', not a hold's."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        for name, value in (("VERIFY_DIR", self.dir), ("landing_running", lambda p: False),
                            ("watcher_alive", lambda p: False), ("local_build_alive", lambda p: False)):
            patcher = mock.patch.object(dispatch, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def verify(self, parked_ago):
        stamp = datetime.fromtimestamp(time.time() - parked_ago, timezone.utc).isoformat().replace("+00:00", "Z")
        return {"id": "v", "identifier": "AA-20", "updatedAt": stamp}

    def age(self, name, seconds):
        path = self.dir / name
        path.write_text("1")
        os.utime(path, (time.time() - seconds, time.time() - seconds))

    def test_nothing_out_is_not_pending(self):
        self.age("AA-2.exit", 3600)
        self.age("AA-2.log", 3600)
        self.assertFalse(dispatch.build_pending("AA-2", self.verify(60)))

    def test_a_result_written_after_the_park_is_pending(self):
        self.age("AA-2.exit", 10)
        self.assertTrue(dispatch.build_pending("AA-2", self.verify(60)))

    def test_a_fresh_launch_is_pending(self):
        self.age("AA-2.cloud.launched", 60)
        self.assertTrue(dispatch.build_pending("AA-2", self.verify(3600)))

    def test_a_live_build_is_pending(self):
        with mock.patch.object(dispatch, "watcher_alive", lambda p: True):
            self.assertTrue(dispatch.build_pending("AA-2", self.verify(3600)))


class NothingToLand(unittest.TestCase):
    """A blocked stage on a branch with no net change goes to the Coordinator to close."""

    EMPTY = GitState(exists=True, ahead=2, head="a" * 40, merges_clean=True)

    def stages(self, last):
        return [child("Review: T-1", "done", "1", "review"), last]

    def test_a_blocked_verify_with_an_empty_diff_is_handed_off(self):
        decision = decide(parent(), self.stages(child("Verify: T-1", "blocked", "2", "verify")), self.EMPTY)
        self.assertEqual(decision.kind, "handoff")
        self.assertIn("nothing to land", decision.reason)

    def test_so_is_a_blocked_review(self):
        stages = [child("Review: T-1", "blocked", "1", "review")]
        self.assertEqual(decide(parent(), stages, GitState(exists=True, merges_clean=True)).kind, "handoff")

    def test_a_held_stage_keeps_its_hold(self):
        verify = {**child("Verify: T-1", "blocked", "2", "verify"), "hold": {"kind": "until_merge", "blockers": []}}
        self.assertEqual(decide(parent(), self.stages(verify), self.EMPTY).reason, dispatch.BLOCKED_STAGE)

    def test_a_dirty_tree_or_a_real_diff_is_not_nothing(self):
        stages = self.stages(child("Verify: T-1", "blocked", "2", "verify"))
        dirty = GitState(exists=True, ahead=2, dirty=True, merges_clean=True)
        self.assertEqual(decide(parent(), stages, dirty).reason, dispatch.BLOCKED_STAGE)
        self.assertEqual(decide(parent(), stages, CLEAN).reason, dispatch.BLOCKED_STAGE)


class BlockedBehindCancelledRebase(unittest.TestCase):
    """A cancelled rebase never moved the branch, so the blocked stage before it still owns the parent."""

    def stages(self, *after):
        return [child("Review: T-1", "done", "1", "review"), child("Verify: T-1", "blocked", "2", "verify"), *after]

    def test_the_blocked_verify_is_still_the_stage(self):
        stages = self.stages(child("Rebase: T-1", "cancelled", "3", "rebase"))
        self.assertEqual(decide(parent(), stages, CLEAN).reason, dispatch.BLOCKED_STAGE)
        self.assertEqual(dispatch.parked_stage(dispatch.ordered_stages(stages))[1]["id"], stages[1]["id"])

    def test_a_finished_rebase_is_not_passed_over(self):
        stages = self.stages(child("Rebase: T-1", "done", "3", "rebase"))
        self.assertNotEqual(decide(parent(), stages, CLEAN).reason, dispatch.BLOCKED_STAGE)


class OrphanStages(unittest.TestCase):
    """An open stage under a closed parent is cancelled, whatever closed the parent."""

    class Api:
        dry_run = False

        def __init__(self, open_issues, parents):
            self.open_issues, self.parents, self.writes, self.reads = open_issues, parents, [], []

        def issues(self, **query):
            return self.open_issues

        def get(self, path):
            pid = path.rsplit("/", 1)[1]
            self.reads.append(pid)
            return self.parents[pid]

        def set_status(self, issue, body, comment, what):
            self.writes.append((issue["identifier"], body["status"], comment))

    PARENTS = {
        "merged": {"identifier": "AA-1", "status": "done"},
        "dropped": {"identifier": "AA-2", "status": "cancelled"},
        "live": {"identifier": "AA-3", "status": "in_review"},
    }

    def test_cancels_stages_under_done_and_cancelled_parents_only(self):
        api = self.Api([
            {"id": "a", "identifier": "AA-11", "title": "Verify: AA-1 x", "parentId": "merged"},
            {"id": "b", "identifier": "AA-12", "title": "Rebase task/AA-2 onto origin/main", "parentId": "dropped"},
            {"id": "c", "identifier": "AA-13", "title": "Review: AA-3 x", "parentId": "live"},
            {"id": "d", "identifier": "AA-14", "title": "Follow-up: tidy AA-1", "parentId": "merged"},
            {"id": "e", "identifier": "AA-15", "title": "Verify: AA-9 x"},
        ], self.PARENTS)
        self.assertEqual(dispatch.cancel_orphan_stages(api), ["AA-11", "AA-12"])
        self.assertEqual([(w[0], w[1]) for w in api.writes], [("AA-11", "cancelled"), ("AA-12", "cancelled")])
        self.assertIn("parent AA-2 is `cancelled`", api.writes[1][2])

    def test_reads_each_parent_once(self):
        api = self.Api([
            {"id": "a", "identifier": "AA-11", "title": "Verify: AA-1 x", "parentId": "merged"},
            {"id": "b", "identifier": "AA-12", "title": "Review: AA-1 x", "parentId": "merged"},
        ], self.PARENTS)
        dispatch.cancel_orphan_stages(api)
        self.assertEqual(api.reads, ["merged"])

    def test_unanswered_parent_read_skips_only_its_stages(self):
        api = self.Api([
            {"id": "a", "identifier": "AA-11", "title": "Verify: AA-1 x", "parentId": "slow"},
            {"id": "b", "identifier": "AA-12", "title": "Review: AA-1 x", "parentId": "slow"},
            {"id": "c", "identifier": "AA-13", "title": "Rebase task/AA-2 onto origin/main", "parentId": "dropped"},
        ], self.PARENTS)

        def get(path, inner=api.get):
            if path.endswith("/slow"):
                api.reads.append("slow")
                raise dispatch.ApiUnreachable("GET /issues/slow: timed out")
            return inner(path)

        api.get = get
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dispatch.cancel_orphan_stages(api), ["AA-13"])
        # The unanswered parent is not asked again for its second stage.
        self.assertEqual(api.reads, ["slow", "dropped"])

    def test_unanswered_cancel_skips_that_stage_only(self):
        api = self.Api([
            {"id": "a", "identifier": "AA-11", "title": "Verify: AA-1 x", "parentId": "merged"},
            {"id": "b", "identifier": "AA-12", "title": "Review: AA-1 x", "parentId": "merged"},
        ], self.PARENTS)

        def set_status(issue, body, comment, what, inner=api.set_status):
            if issue["identifier"] == "AA-11":
                raise dispatch.ApiUnreachable("PATCH: timed out")
            inner(issue, body, comment, what)

        api.set_status = set_status
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dispatch.cancel_orphan_stages(api), ["AA-12"])


def hold(kind, *blockers, note=None, reheld=False):
    return {"kind": kind, "blockers": [{"id": b, "identifier": b} for b in blockers], "note": note, "reheld": reheld}


class ReleaseHolds(unittest.TestCase):
    """The release sweep reads each parked task's `hold`, and nothing from its comments."""

    class Api:
        dry_run = False

        def __init__(self, holds, statuses=None, titles=None):
            self.holds = holds
            self.statuses = statuses or {}
            self.titles = titles or {}
            self.writes = []
            self.reads = []

        def issues(self, **query):
            return [
                {"id": i, "identifier": f"AA-{i}", "title": self.titles.get(i, "Add a thing"), "status": "blocked", "hold": h}
                for i, h in self.holds.items()
            ]

        def get(self, path):
            self.reads.append(path)
            ident = path.split("/")[2]
            return {"identifier": ident, "status": self.statuses.get(ident, "in_review")}

        def set_status(self, issue, body, comment, what):
            self.writes.append((issue["identifier"], body, comment))

        def hold(self, issue, kind, what, blockers=(), note=None, **fields):
            self.writes.append((issue["identifier"], {**fields, "hold": {"kind": kind, "note": note}}, None))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = dispatch.STATE_DIR
        dispatch.STATE_DIR = Path(self.tmp.name)

    def tearDown(self):
        dispatch.STATE_DIR = self.saved
        self.tmp.cleanup()

    def test_a_planner_hold_is_assigned_to_the_planner_as_todo_with_the_hold_standing(self):
        api = self.Api({
            "1": hold("planner", note="no attacker-side seam"),
            "2": hold("operator", note="paperclip source fix"),
        })
        self.assertEqual(dispatch.release_holds(api, {}, {"Planner": "planner-id"}), 0)
        self.assertEqual(len(api.writes), 1)
        ident, body, _ = api.writes[0]
        self.assertEqual(ident, "AA-1")
        self.assertEqual(body["status"], "todo")
        self.assertEqual(body["assigneeAgentId"], "planner-id")
        self.assertEqual(body["hold"], {"kind": "planner", "note": "no attacker-side seam"})
        self.assertTrue(body["comment"].startswith("Held: planner — no attacker-side seam\n"))

    def test_a_planner_re_hold_on_a_release_condition_is_not_routed_back(self):
        api = self.Api({"1": hold("until_merge", "AA-7", note="files the seam")})
        dispatch.release_holds(api, {}, {"Planner": "planner-id"})
        self.assertEqual(api.writes, [])

    def test_a_met_hold_goes_back_to_backlog_and_no_comment_is_read(self):
        api = self.Api({"1": hold("until_merge", "AA-7", note="builds on its seam")}, {"AA-7": "done"})
        self.assertEqual(dispatch.release_holds(api, {}), 1)
        ident, body, comment = api.writes[0]
        self.assertEqual((ident, body), ("AA-1", {"status": "backlog"}))
        self.assertTrue(comment.startswith("Released: AA-7 is done."))
        self.assertIn("> Held until AA-7 merged — builds on its seam", comment)
        self.assertEqual(api.reads, ["/issues/AA-7"])

    def test_a_released_stage_goes_back_to_in_review_on_its_stage_agent(self):
        api = self.Api(
            {"1": hold("until_merge", "AA-7"), "2": hold("until_merge", "AA-7"), "3": hold("until_merge", "AA-7")},
            {"AA-7": "done"},
            {"1": "Verify: AA-5 x", "2": "Review: AA-6 y", "3": "ci-fix: AA-5 x"},
        )
        agents = {"Architect": "architect-id", "Reviewer": "reviewer-id"}
        self.assertEqual(dispatch.release_holds(api, {}, agents), 3)
        self.assertEqual([(w[0], w[1]) for w in api.writes], [
            ("AA-1", {"status": "in_review", "assigneeAgentId": "architect-id"}),
            ("AA-2", {"status": "in_review", "assigneeAgentId": "reviewer-id"}),
            ("AA-3", {"status": "in_review", "assigneeAgentId": "architect-id"}),
        ])

    def test_a_released_stage_with_no_stage_agent_on_the_roster_goes_to_backlog(self):
        api = self.Api({"1": hold("until_merge", "AA-7")}, {"AA-7": "done"}, {"1": "Verify: AA-5 x"})
        self.assertEqual(dispatch.release_holds(api, {}, {"Reviewer": "reviewer-id"}), 1)
        self.assertEqual(api.writes[0][1], {"status": "backlog"})

    def test_a_parked_task_with_no_hold_is_left(self):
        api = self.Api({"1": None})
        self.assertEqual(dispatch.release_holds(api, {}), 0)
        self.assertEqual(api.writes, [])

    def test_a_hold_naming_no_release_condition_is_reported(self):
        api = self.Api({"1": hold("other", note="until the nightly is green")})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(dispatch.release_holds(api, {}), 0)
        self.assertEqual(api.writes, [])
        self.assertIn("name no release condition; left to the Coordinator: AA-1", out.getvalue())

    def test_a_pr_hold_releases_on_the_open_pr(self):
        api = self.Api({"1": hold("until_pr", "AA-7")})
        self.assertEqual(dispatch.release_holds(api, {"task/AA-7": "a" * 40}), 1)
        self.assertIn("AA-7 has opened its PR", api.writes[0][2])

    def test_a_standing_hold_on_a_folder_is_released_and_one_on_a_file_waits(self):
        api = self.Api({
            "1": hold("until_pr", "AA-7", note="`src/systems/ability_mechanics/` has 39 live writers"),
            "2": hold("until_pr", "AA-7", note="`src/systems/foo.rs` has 2 live writers"),
        })
        self.assertEqual(dispatch.release_holds(api, {}), 1)
        self.assertEqual([w[0] for w in api.writes], ["AA-1"])
        self.assertTrue(api.writes[0][2].startswith("Released: a folder's writers no longer hold a task."))

    def test_a_re_hold_on_a_closed_blocker_is_released_whoever_wrote_it(self):
        api = self.Api({"1": hold("until_pr", "AA-7", note="3 live writers", reheld=True)}, {"AA-7": "done"})
        self.assertEqual(dispatch.release_holds(api, {}), 1)
        ident, body, comment = api.writes[0]
        self.assertEqual((ident, body), ("AA-1", {"status": "backlog"}))
        self.assertTrue(comment.startswith("Released: AA-7 is done."))

    def test_a_re_hold_on_a_blocker_with_its_pr_open_is_named_not_released(self):
        api = self.Api({"1": hold("until_pr", "AA-7", note="still contended", reheld=True)})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(dispatch.release_holds(api, {"task/AA-7": "a" * 40}), 0)
        self.assertEqual(api.writes, [])
        self.assertIn("with the PR open, so held until the merge: AA-1", out.getvalue())

    def test_a_hold_on_several_blockers_waits_for_all_of_them(self):
        holds = {"1": hold("until_merge", "AA-7", "AA-8", note="one slice at a time")}
        self.assertEqual(dispatch.release_holds(self.Api(holds, {"AA-7": "done"}), {}), 0)
        dispatch.STATE_DIR.joinpath("holds.json").unlink(missing_ok=True)
        api = self.Api(holds, {"AA-7": "done", "AA-8": "cancelled"})
        self.assertEqual(dispatch.release_holds(api, {}), 1)
        self.assertIn("AA-7 is done; AA-8 is cancelled", api.writes[0][2])


class RoutineFire(unittest.TestCase):
    FIRE = {"originKind": "routine_execution", "assigneeAgentId": "me", "status": "todo"}

    def test_own_open_routine_issue_is_closed(self):
        self.assertTrue(dispatch.routine_fire(self.FIRE, "me"))

    def test_stage_completion_wake_is_not_a_fire(self):
        self.assertFalse(dispatch.routine_fire({**self.FIRE, "originKind": "manual"}, "me"))

    def test_another_agents_routine_is_left_alone(self):
        self.assertFalse(dispatch.routine_fire(self.FIRE, "coordinator"))

    def test_closed_issue_is_left_alone(self):
        self.assertFalse(dispatch.routine_fire({**self.FIRE, "status": "done"}, "me"))

    def test_no_task_is_not_a_fire(self):
        self.assertFalse(dispatch.routine_fire(None, "me"))


class OpenPrHeads(unittest.TestCase):
    """A draft opened when the verify launched is not a landing."""

    def test_drafts_are_not_open_prs(self):
        prs = [
            {"headRefName": "task/AA-1", "headRefOid": "aaa", "isDraft": True},
            {"headRefName": "task/AA-2", "headRefOid": "bbb", "isDraft": False},
        ]
        out = mock.Mock(stdout=json.dumps(prs))
        with mock.patch.object(dispatch.subprocess, "run", return_value=out) as run:
            heads = dispatch.open_pr_heads(Path("."))
        self.assertEqual(heads, {"task/AA-2": "bbb"})
        self.assertIn("isDraft", run.call_args.args[0][-1], "the draft flag has to be requested to be filtered")

    def test_branch_protection_counts_drafts(self):
        prs = [{"headRefName": "task/AA-1", "headRefOid": "aaa", "isDraft": True}]
        self.assertEqual(dispatch.open_pr_heads(Path("."), prs=prs, drafts=True), {"task/AA-1": "aaa"})
        self.assertEqual(dispatch.open_pr_heads(Path("."), prs=prs), {})

    def test_a_draft_train_pr_is_no_alias_for_its_task(self):
        prs = [{"headRefName": "train/3/AA-9", "headRefOid": "ccc", "isDraft": True, "state": "OPEN"}]
        self.assertEqual(dispatch.by_head(dispatch.ready_prs(prs), "headRefOid"), {})


class MergeMainRepairs(unittest.TestCase):
    """An open, mergeable main-repair PR merges without the operator, before its verify."""

    def pr(self, **kw):
        return {"number": 7, "title": "ci-fix: abc1234 — main is red", "body": "", "headRefName": "task/AA-9",
                "headRefOid": "f" * 40, "isDraft": False, "mergeable": "MERGEABLE", **kw}

    def test_candidates_are_mergeable_task_prs_reading_as_main_repair_drafts_included(self):
        prs = [
            self.pr(),
            self.pr(number=8, title="Add a spell", body="## Why\nMain-repair: origin/main x is red"),
            self.pr(number=9, isDraft=True),
            self.pr(number=10, mergeable="CONFLICTING"),
            self.pr(number=11, title="Add a spell"),
            self.pr(number=12, headRefName="planner/roadmap"),
        ]
        self.assertEqual([p["number"] for p, _ in dispatch.main_repair_candidates(prs)], [7, 8, 9])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(dispatch, "VERIFY_DIR", Path(tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def run_merge(self, issue, **pr):
        api = mock.Mock(dry_run=False)
        api.get.return_value = issue
        with mock.patch.object(dispatch, "start_detached", return_value=mock.Mock(pid=999999999)) as run:
            dispatch.merge_main_repairs(api, Path("."), [self.pr(**pr)])
        return api, run

    def finish(self, rc, said="op-merge #7: merged fffffffff"):
        _, out_f, rc_f, _ = dispatch.repair_merge_files("AA-9")
        out_f.write_text(said + "\n")
        rc_f.write_text(f"{rc}\n")

    def issue(self, **kw):
        return {"id": "u-9", "identifier": "AA-9", "status": "in_review", "title": "ci-fix: abc1234 — main is red",
                "labels": [{"name": "ci-failure"}], "description": "", **kw}

    def test_main_repair_merges_through_op_merge_without_reading_its_build(self):
        api, run = self.run_merge(self.issue())
        self.assertTrue(run.call_args.args[0][0].endswith("architect/op-merge.sh"))
        self.assertEqual(run.call_args.args[0][1:], ["7"])
        api.write.assert_not_called()  # it is still running; a later sweep reports it

    def test_a_finished_merge_is_reported_and_not_started_again(self):
        self.run_merge(self.issue())
        self.finish(0)
        api, run = self.run_merge(self.issue())
        run.assert_not_called()
        self.assertEqual(api.write.call_args.args[:2], ("POST", "/issues/u-9/comments"))
        self.assertFalse(any(f.exists() for f in dispatch.repair_merge_files("AA-9")))

    def test_a_merge_still_running_is_not_started_twice(self):
        self.run_merge(self.issue())
        with mock.patch.object(dispatch, "landing_alive", return_value=True):
            _, run = self.run_merge(self.issue())
        run.assert_not_called()

    def test_a_merge_that_died_without_a_result_starts_again(self):
        self.run_merge(self.issue())
        _, run = self.run_merge(self.issue())
        run.assert_called_once()

    def test_a_hung_merge_is_killed_unless_it_is_queued_for_a_slot(self):
        self.run_merge(self.issue())
        pid_f, _, _, stamp = dispatch.repair_merge_files("AA-9")
        old = time.time() - dispatch.LAND_STALE_S - 60
        os.utime(pid_f, (old, old))
        with mock.patch.object(dispatch, "landing_alive", return_value=True), \
                mock.patch.object(dispatch.os, "killpg") as kill:
            stamp.touch()
            self.assertTrue(dispatch.repair_merge_running("AA-9"))
            kill.assert_not_called()
            stamp.unlink()
            self.assertFalse(dispatch.repair_merge_running("AA-9"))
            kill.assert_called_once_with(999999999, 9)

    def test_a_detached_command_leaves_its_output_and_exit_code(self):
        out, rc = dispatch.VERIFY_DIR / "x.out", dispatch.VERIFY_DIR / "x.rc"
        dispatch.start_detached(["bash", "-c", 'echo "$SAY"; exit 3'], out, rc, SAY="hi").wait(timeout=20)
        self.assertEqual((out.read_text(), rc.read_text()), ("hi\n", "3\n"))

    def test_a_draft_main_repair_is_handed_to_op_merge(self):
        api, run = self.run_merge(self.issue(), isDraft=True)
        self.assertEqual(run.call_args.args[0][1:], ["7"])

    def test_a_task_that_is_not_main_repair_is_left_to_the_operator(self):
        api, run = self.run_merge(self.issue(title="Add a spell", labels=[]))
        run.assert_not_called()

    def test_a_closed_task_is_not_merged(self):
        api, run = self.run_merge(self.issue(status="cancelled"))
        run.assert_not_called()

    def test_a_refused_merge_writes_nothing(self):
        self.run_merge(self.issue())
        self.finish(1, "op-merge #7: main-repair NOT merged early")
        api, run = self.run_merge(self.issue())
        api.write.assert_not_called()


class SetStatusOvertaken(unittest.TestCase):
    """A status write the issue closed out from under is skipped, not applied or retried."""

    def api(self, current: str, refuse: bool = False):
        api = dispatch.Api(dry_run=False)
        api.writes = []
        api.get = lambda path: {"status": current}

        def write(method, path, body, what):
            api.writes.append((method, body))
            if refuse:
                raise urllib.error.HTTPError(path, 409, "Conflict", {}, None)
        api.write = write
        return api

    VERIFY = {"id": "v1", "identifier": "AA-1", "status": "in_review"}

    def test_a_verify_cancelled_since_the_read_is_not_closed_as_done(self):
        api = self.api(current="cancelled")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(api.set_status(self.VERIFY, {"status": "done"}, "Verify complete", "verify AA-1: close"))
        self.assertEqual(api.writes, [])

    def test_an_issue_still_as_read_is_written(self):
        api = self.api(current="in_review")
        self.assertTrue(api.set_status(self.VERIFY, {"status": "done"}, "Verify complete", "verify AA-1: close"))
        self.assertEqual([m for m, _ in api.writes], ["PATCH"])

    def test_closing_an_issue_already_closed_when_read_is_not_skipped(self):
        api = self.api(current="done")
        done = {**self.VERIFY, "status": "done"}
        self.assertTrue(api.set_status(done, {"status": "todo"}, "Reopen", "reopen AA-1"))

    def test_a_refused_transition_on_a_closed_issue_is_not_retried(self):
        api = self.api(current="in_review", refuse=True)
        # Open when the write is attempted; cancelled by the time the 409 comes back.
        answers = iter([{"status": "in_review"}, {"status": "cancelled"}])
        api.get = lambda path: next(answers)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(api.set_status(self.VERIFY, {"status": "done"}, "Verify complete", "verify AA-1: close"))
        self.assertEqual([m for m, _ in api.writes], ["PATCH"])


class StartPublish(unittest.TestCase):
    """The draft PR opens when the Worker's stage ends, detached from the sweep."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(dispatch, "VERIFY_DIR", Path(self.tmp.name))
        patcher.start(); self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {"PAPERCLIP_PROJECT": "/proj"})
        env.start(); self.addCleanup(env.stop)

    def test_dry_run_starts_nothing(self):
        with mock.patch.object(dispatch.subprocess, "Popen") as popen:
            dispatch.start_publish(mock.Mock(dry_run=True), {"identifier": "AA-1"})
        popen.assert_not_called()

    def test_starts_publish_draft_for_the_task(self):
        with mock.patch.object(dispatch.subprocess, "Popen", return_value=mock.Mock(pid=4242)) as popen:
            dispatch.start_publish(mock.Mock(dry_run=False), {"identifier": "AA-1"})
        argv = popen.call_args.args[0]
        self.assertTrue(argv[0].endswith("architect/publish-draft.sh"))
        self.assertEqual(argv[1:], ["AA-1"])
        self.assertEqual(popen.call_args.kwargs["env"]["PAPERCLIP_PROJECT"], "/proj")
        self.assertEqual((Path(self.tmp.name) / "AA-1.publish.pid").read_text(), "4242")

    def test_a_running_publish_is_not_started_twice(self):
        (Path(self.tmp.name) / "AA-1.publish.pid").write_text("4242")
        real_read = Path.read_bytes
        def read_bytes(path):
            return b"bash\0publish-draft.sh\0AA-1" if str(path) == "/proc/4242/cmdline" else real_read(path)
        with mock.patch.object(Path, "read_bytes", read_bytes), \
                mock.patch.object(dispatch.subprocess, "Popen") as popen:
            dispatch.start_publish(mock.Mock(dry_run=False), {"identifier": "AA-1"})
        popen.assert_not_called()

class ChecksWithoutCargo(unittest.TestCase):
    """A data-only task with nothing cargo reads is checked in the cloud, and only there."""

    HANDOFF = dispatch.Decision("handoff", dispatch.CHECKS_ONLY)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.verify = Path(tmp.name) / "verify"
        patch = mock.patch.object(dispatch, "VERIFY_DIR", self.verify)
        patch.start(); self.addCleanup(patch.stop)

    def lane(self, value):
        return mock.patch.dict(os.environ, {"ARCHITECT_CLOUD_LANE": value})

    def test_it_gets_a_verify_with_the_lane_on(self):
        with self.lane("1"):
            self.assertEqual(dispatch.checks_in_cloud(self.HANDOFF).kind, "verify")

    def test_it_is_never_a_local_build(self):
        with self.lane("0"):
            self.assertEqual(dispatch.checks_in_cloud(self.HANDOFF).kind, "handoff")

    def test_other_handoffs_are_left_alone(self):
        other = dispatch.Decision("handoff", "chain task")
        with self.lane("1"):
            self.assertIs(dispatch.checks_in_cloud(other), other)

    def test_only_a_data_only_task_is_marked(self):
        api = mock.Mock(dry_run=False)
        for ident, label in (("AA-1", "data-only"), ("AA-2", "needs-build")):
            dispatch.mark_no_cargo(api, {"identifier": ident, "labels": [{"id": "l", "name": label}]})
        dispatch.mark_no_cargo(api, {"identifier": "AA-3", "labels": []})
        dispatch.mark_no_cargo(api, None)
        self.assertEqual([p.name for p in self.verify.iterdir()], ["AA-1.no-cargo"])


class PublishRoadmap(unittest.TestCase):
    """Roadmap commits a dead Planner run left behind reach main without a model."""

    AGENTS = {"Planner": "planner"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.project, self.wt, self.verify = root / "proj", root / "proj-planner", root / "verify"
        for p in (mock.patch.object(dispatch, "VERIFY_DIR", self.verify),
                  mock.patch.object(dispatch, "STATE_DIR", root / "state")):
            p.start(); self.addCleanup(p.stop)
        self.git(None, "init", "-q", "-b", "main", str(self.project))
        self.commit(self.project, "base")
        self.git(self.project, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.git(self.project, "worktree", "add", "-q", str(self.wt), "-b", "planner/roadmap", "main")
        self.live, self.open = [], []
        self.api = mock.Mock(dry_run=False)
        self.api.get.side_effect = lambda path: self.live if path == "/live-runs" else None
        self.api.issues.side_effect = lambda **q: self.open
        starter = mock.patch.object(dispatch, "start_roadmap_publish", return_value=True)
        self.real_start = dispatch.start_roadmap_publish
        self.start = starter.start(); self.addCleanup(starter.stop)

    def git(self, cwd, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True)

    def commit(self, tree, name):
        (tree / name).write_text(name)
        self.git(tree, "add", name)
        self.git(tree, "commit", "-q", "-m", name)

    def finish(self, rc, said):
        self.verify.mkdir(exist_ok=True)
        (self.verify / "roadmap.publish.out").write_text(f"noise\n{said}\n")
        (self.verify / "roadmap.publish.rc").write_text(f"{rc}\n")

    def sweep(self, later=0):
        real = time.time
        with mock.patch.object(dispatch.time, "time", lambda: real() + later):
            dispatch.publish_roadmap(self.api, self.AGENTS, self.project)

    def test_nothing_off_main_starts_nothing(self):
        self.sweep()
        self.start.assert_not_called()

    def test_no_planner_worktree_starts_nothing(self):
        self.git(self.project, "worktree", "remove", str(self.wt))
        self.sweep()
        self.start.assert_not_called()

    def test_left_behind_commits_are_published(self):
        self.commit(self.wt, "prune")
        self.sweep()
        self.start.assert_called_once_with(self.project)

    def test_the_script_runs_detached_and_its_answer_is_read(self):
        script = self.wt.parent / "planner" / "publish-roadmap.sh"
        script.parent.mkdir()
        script.write_text("#!/bin/sh\necho \"refused in $PAPERCLIP_PROJECT\"; exit 1\n")
        script.chmod(0o755)
        with mock.patch.object(dispatch, "HERE", self.wt.parent / "dispatcher"):
            self.assertTrue(self.real_start(self.project))
        for _ in range(100):
            if (self.verify / "roadmap.publish.rc").exists():
                break
            time.sleep(0.05)
        dispatch.collect_publish(self.api, "planner")
        self.assertIn(f"refused in {self.project}", self.api.write.call_args.args[2]["description"])
        self.assertEqual(list(self.verify.iterdir()), [])

    def test_a_live_planner_run_publishes_its_own(self):
        self.commit(self.wt, "prune")
        self.live = [{"id": "r1", "agentId": "planner"}]
        self.sweep()
        self.start.assert_not_called()
        self.live = [{"id": "r2", "agentId": "worker"}]
        self.sweep()
        self.start.assert_called_once()

    def test_a_refusal_files_one_task_and_waits_for_a_move(self):
        self.commit(self.wt, "prune")
        self.sweep()
        self.finish(1, "publish-roadmap: refused: conflicts with main")
        self.sweep(later=3600)
        method, path, body, _ = self.api.write.call_args.args
        self.assertEqual((method, path, body["assigneeAgentId"], body["status"]), ("POST", "/issues", "planner", "todo"))
        self.assertIn("refused: conflicts with main", body["description"])
        self.assertEqual(self.start.call_count, 1)
        self.open = [{"title": dispatch.PUBLISH_REFUSED}]
        self.commit(self.wt, "resolved")
        self.sweep(later=3600)
        self.assertEqual(self.start.call_count, 2)
        self.finish(1, "publish-roadmap: refused: still conflicts")
        self.sweep(later=7200)
        self.assertEqual(self.api.write.call_count, 1)

    def test_the_clouds_answer_is_acted_on_at_once_and_once(self):
        self.commit(self.wt, "prune")
        self.sweep()
        self.finish(3, "publish-roadmap: not published, try again: the checks of abc were sent to the cloud")
        self.sweep()
        self.assertEqual(self.start.call_count, 1)
        (self.verify / "gate-roadmap.exit").write_text("0\n")
        self.sweep()
        self.assertEqual(self.start.call_count, 2)
        self.finish(3, "publish-roadmap: not published, try again: push failed")
        self.sweep()
        self.assertEqual(self.start.call_count, 2)
        self.sweep(later=dispatch.PUBLISH_PAUSE + 1)
        self.assertEqual(self.start.call_count, 3)

    def test_nothing_starts_while_the_cloud_checks_are_out(self):
        self.commit(self.wt, "prune")
        with mock.patch.object(dispatch, "watcher_alive", side_effect=lambda key: key == "gate-roadmap"):
            self.sweep()
        self.start.assert_not_called()

    def test_an_outage_is_tried_again_after_a_pause_and_files_nothing(self):
        self.commit(self.wt, "prune")
        self.sweep()
        self.finish(3, "publish-roadmap: not published, try again: push failed")
        self.sweep()
        self.assertEqual(self.start.call_count, 1)
        self.sweep(later=dispatch.PUBLISH_PAUSE + 1)
        self.assertEqual(self.start.call_count, 2)
        self.api.write.assert_not_called()

    def test_a_dry_run_starts_and_writes_nothing(self):
        self.commit(self.wt, "prune")
        self.api.dry_run = True
        self.sweep()
        self.start.assert_not_called()
        self.assertFalse(self.verify.exists())


class VerifyLanded(unittest.TestCase):
    VERIFY = {"status": "in_review", "createdAt": "2026-01-01T00:00:00.000Z"}
    HEAD = "b" * 40
    AFTER = dispatch.iso_ts("2026-01-01T01:00:00Z")
    BEFORE = dispatch.iso_ts("2025-12-31T23:00:00Z")

    def test_architect_landed_head_on_the_open_pr_closes_it(self):
        self.assertTrue(dispatch.verify_landed(self.VERIFY, self.HEAD, None, (self.HEAD, self.AFTER)))

    def test_merged_pr_closes_it_without_a_marker(self):
        self.assertTrue(dispatch.verify_landed(self.VERIFY, None, 7, None))

    def test_open_pr_without_a_marker_is_left(self):
        # A Verify re-dispatched onto a head that already has a PR looks like this.
        self.assertIsNone(dispatch.verify_landed(self.VERIFY, self.HEAD, None, None))

    def test_marker_older_than_the_verify_is_left(self):
        self.assertIsNone(dispatch.verify_landed(self.VERIFY, self.HEAD, None, (self.HEAD, self.BEFORE)))

    def test_pr_on_another_head_is_left(self):
        self.assertIsNone(dispatch.verify_landed(self.VERIFY, "c" * 40, None, (self.HEAD, self.AFTER)))

    def test_closed_verify_is_left(self):
        self.assertIsNone(dispatch.verify_landed({**self.VERIFY, "status": "blocked"}, None, 7, None))


class SupersededVerify(unittest.TestCase):
    VERIFY = {"status": "blocked", "createdAt": "2026-01-01T00:00:00Z"}
    BEFORE = dispatch.iso_ts("2025-12-31T00:00:00Z")
    AFTER = dispatch.iso_ts("2026-01-02T00:00:00Z")
    MARKER = "superseded-by: abc123 Merge pull request #7\noverlap: src/a.rs\nsrc/a.rs:2 does it\n"

    def test_a_confirmed_marker_closes_a_blocked_verify(self):
        evidence = dispatch.superseded_evidence(self.VERIFY, (self.MARKER, self.AFTER))
        self.assertTrue(evidence.startswith("superseded-by: abc123"))

    def test_an_in_review_verify_closes_too(self):
        self.assertTrue(dispatch.superseded_evidence({**self.VERIFY, "status": "in_review"}, (self.MARKER, self.AFTER)))

    def test_no_marker_keeps_it(self):
        self.assertIsNone(dispatch.superseded_evidence(self.VERIFY, None))

    def test_a_marker_older_than_the_verify_keeps_it(self):
        self.assertIsNone(dispatch.superseded_evidence(self.VERIFY, (self.MARKER, self.BEFORE)))

    def test_a_malformed_marker_keeps_it(self):
        self.assertIsNone(dispatch.superseded_evidence(self.VERIFY, ("overlap: src/a.rs\n", self.AFTER)))

    def test_a_closed_verify_is_left_alone(self):
        self.assertIsNone(dispatch.superseded_evidence({**self.VERIFY, "status": "done"}, (self.MARKER, self.AFTER)))


class BaseRedMainRepair(unittest.TestCase):
    MAIN = "a" * 40

    def marker(self, task, sha=None, errors=()):
        return dispatch.parse_base_red(task, "\n".join([sha or self.MAIN, f"V-{task}", *errors]))

    def test_parses_sha_escalator_and_errors(self):
        m = self.marker("T-1", errors=("src/a.rs:3 E0252 dup import", ""))
        self.assertEqual((m.sha, m.escalated, m.errors), (self.MAIN, "V-T-1", ("src/a.rs:3 E0252 dup import",)))

    def test_escalator_defaults_to_the_task(self):
        self.assertEqual(dispatch.parse_base_red("T-1", self.MAIN + "\n").escalated, "T-1")

    def test_a_marker_without_a_sha_is_ignored(self):
        self.assertIsNone(dispatch.parse_base_red("T-1", "not a sha\nV-1\n"))

    def test_one_verify_is_not_enough(self):
        self.assertEqual(dispatch.main_repair_due([self.marker("T-1")], self.MAIN), [])

    def test_two_verifies_on_current_main_file_a_repair(self):
        due = dispatch.main_repair_due([self.marker("T-1"), self.marker("T-2")], self.MAIN)
        self.assertEqual({m.task for m in due}, {"T-1", "T-2"})

    def test_markers_on_an_old_main_do_not_count(self):
        old = "b" * 40
        self.assertEqual(dispatch.main_repair_due([self.marker("T-1", old), self.marker("T-2")], self.MAIN), [])

    def test_one_probe_is_enough_while_the_launch_gate_holds_main_as_red(self):
        due = dispatch.main_repair_due([self.marker("T-1")], self.MAIN, held_red=True)
        self.assertEqual([m.task for m in due], ["T-1"])

    def test_a_held_red_main_needs_a_marker_on_the_code_it_has_now(self):
        self.assertEqual(dispatch.main_repair_due([self.marker("T-1", "b" * 40)], self.MAIN, held_red=True), [])
        self.assertEqual(dispatch.main_repair_due([], self.MAIN, held_red=True), [])

    def test_a_docs_only_merge_does_not_retire_a_marker(self):
        old = "b" * 40
        due = dispatch.main_repair_due([self.marker("T-1", old), self.marker("T-2")], self.MAIN,
                                       same_code=lambda sha: sha == old)
        self.assertEqual({m.task for m in due}, {"T-1", "T-2"})

    def test_a_repair_filed_on_one_verify_says_so(self):
        body = dispatch.main_repair_body([self.marker("T-1")], self.MAIN, "w", "b")
        self.assertIn("is red; 1 verify escalated on it.", body)

    def test_a_group_that_blames_main_is_named_without_a_link(self):
        body = dispatch.main_repair_body([dispatch.parse_base_red("op-group-3", f"{self.MAIN}\nop-group-3")], self.MAIN, "w", "b")
        self.assertIn("Escalated by: op-group-3.", body)

    def test_body_lists_each_error_once_under_compile_errors(self):
        e = "src/a.rs:3 E0252 dup import"
        body = dispatch.main_repair_body(
            [self.marker("T-1", errors=(e,)), self.marker("T-2", errors=(e, "src/b.rs:9 test failed"))],
            self.MAIN, ".paperclip/worktrees/AA-9", "task/AA-9",
        )
        self.assertIn("Main-repair: origin/main " + self.MAIN, body)
        self.assertEqual(body.count(e), 1)
        self.assertIn("## Compile errors\n- " + e, body)
        self.assertTrue(body.startswith("worktree: .paperclip/worktrees/AA-9\nbranch:   task/AA-9"))


class SentinelRouting(unittest.TestCase):
    MAIN = "a" * 40

    def marker(self, task, errors=(), sha=None):
        return dispatch.BaseRed(task, sha or self.MAIN, f"V-{task}", tuple(errors))

    def verdict(self, base, errors):
        return f"CLOUD-VERIFY-V2\nbase: {base}\nresult: FAIL\n--- errors ---\n{errors}\n"

    def route(self, code, base_red=None, verdict="", known=(), landed=False, base="", struck=False):
        return dispatch.route_sentinel(code, base_red, verdict, self.MAIN, list(known), landed, base, struck)[0]

    def test_superseded_and_reaped_settle(self):
        self.assertEqual(self.route("94"), "settle")
        self.assertEqual(self.route("100"), "settle")

    def test_green_wakes_the_architect_to_land(self):
        self.assertEqual(self.route("0"), "wake")

    def test_green_already_landed_settles(self):
        self.assertEqual(self.route("0", landed=True), "settle")

    def test_red_already_recorded_on_this_main_settles(self):
        self.assertEqual(self.route("1", base_red=self.marker("T-1")), "settle")

    def test_red_recorded_on_an_old_main_wakes(self):
        self.assertEqual(self.route("1", base_red=self.marker("T-1", sha="b" * 40)), "wake")

    def test_red_at_main_s_known_break_is_recorded_without_a_model(self):
        known = [self.marker("T-2", ["src/m.rs:285 test-failure x"])]
        v = self.verdict(self.MAIN, "panicked at src/m.rs:285:9\nassertion failed")
        self.assertEqual(self.route("1", verdict=v, known=known), "base-red")

    def test_an_extra_error_of_its_own_wakes(self):
        known = [self.marker("T-2", ["src/m.rs:285 test-failure x"])]
        v = self.verdict(self.MAIN, "src/m.rs:285:9 failed\n--> src/mine.rs:10:4 E0308")
        self.assertEqual(self.route("1", verdict=v, known=known), "wake")

    def test_a_verdict_built_on_another_main_wakes(self):
        known = [self.marker("T-2", ["src/m.rs:285 x"])]
        v = self.verdict("c" * 40, "src/m.rs:285:9 failed")
        self.assertEqual(self.route("1", verdict=v, known=known), "wake")

    def test_a_red_no_other_verify_blamed_wakes(self):
        self.assertEqual(self.route("1", verdict=self.verdict(self.MAIN, "src/m.rs:285:9")), "wake")

    def test_conflict_and_environment_failures_still_wake(self):
        for code in ("98", "137", "95", "96"):
            self.assertEqual(self.route(code), "wake", code)

    def test_a_first_inconclusive_build_is_relaunched_without_a_model(self):
        for code in ("99", "75"):
            self.assertEqual(self.route(code), "retry", code)

    def test_a_second_inconclusive_in_a_row_wakes(self):
        for code in ("99", "75"):
            self.assertEqual(self.route(code, struck=True), "wake", code)

    def test_green_on_a_moved_main_re_verifies_without_a_model(self):
        self.assertEqual(self.route("0", base="b" * 40), "fresh")

    def test_green_on_the_current_main_wakes_to_land(self):
        self.assertEqual(self.route("0", base=self.MAIN), "wake")

    def test_green_already_landed_settles_even_on_a_moved_main(self):
        self.assertEqual(self.route("0", base="b" * 40, landed=True), "settle")

    def test_rebased_onto_wins_over_base(self):
        v = f"base: {'c' * 40}\nrebased-onto: {self.MAIN}\n--- errors ---\nsrc/m.rs:1\n"
        self.assertEqual(dispatch.verdict_base(v), self.MAIN)


class SentinelSweep(unittest.TestCase):
    """route_sentinels: what reaches the Architect when a relaunch is tried."""

    MAIN = "a" * 40

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.saved = (dispatch.VERIFY_DIR, dispatch.STATE_DIR, dispatch.git, dispatch.relaunch, dispatch.start_landing,
                      dispatch.local_landable)
        self.local_ok = False
        dispatch.local_landable = lambda parent: self.local_ok
        dispatch.VERIFY_DIR, dispatch.STATE_DIR = root / "verify", root / "state"
        dispatch.VERIFY_DIR.mkdir()
        dispatch.STATE_DIR.mkdir()
        (dispatch.STATE_DIR / "sentinels.json").write_text('{"_seeded": "1"}')
        dispatch.git = lambda project, *args: self.MAIN
        self.relaunched = []
        self.relaunch_ok = True

        def fake_relaunch(api, verify, parent, mode, why, express=False):
            self.relaunched.append((parent, mode))
            return self.relaunch_ok
        dispatch.relaunch = fake_relaunch
        self.landed = []

        def fake_start(api, verify, parent):
            self.landed.append(parent["identifier"])
            return True
        dispatch.start_landing = fake_start

    def tearDown(self):
        (dispatch.VERIFY_DIR, dispatch.STATE_DIR, dispatch.git, dispatch.relaunch, dispatch.start_landing,
         dispatch.local_landable) = self.saved
        self.tmp.cleanup()

    def sentinel(self, code, base=None):
        path = dispatch.VERIFY_DIR / "T-1.exit"
        path.write_text(code + "\n")
        os.utime(path, (time.time() + len(self.relaunched) + 1,) * 2)  # a new mtime per sentinel
        if base:
            (dispatch.VERIFY_DIR / "T-1.base").write_text(base + "\n")

    def sweep(self, parent=None):
        api = SweepApi(parent=parent)
        dispatch.route_sentinels(api, {"Architect": "arch"}, Path(self.tmp.name))
        return [w for w in api.writes if w[0] == "POST" and w[1].endswith("/wakeup")]

    def verdict(self):
        (dispatch.VERIFY_DIR / "T-1.cloud.verdict").write_text("CLOUD-VERIFY-V2\nresult: PASS\n")

    def finished(self, rc, said="land T-1: done", pid=None):
        pid_f, out_f, rc_f = dispatch.landing_files("T-1")
        pid_f.write_text(f"{pid or 1} v1 V-1\n")
        out_f.write_text(said + "\n")
        rc_f.write_text(f"{rc}\n")

    def test_a_green_cloud_verify_starts_a_landing_without_a_model(self):
        self.verdict()
        self.sentinel("0", base=self.MAIN)
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.landed, ["T-1"])

    def test_a_local_green_with_no_architect_commit_lands_without_a_model(self):
        self.local_ok = True
        self.sentinel("0", base=self.MAIN)
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.landed, ["T-1"])

    def test_a_local_green_on_an_older_main_with_no_architect_commit_goes_to_land(self):
        self.local_ok = True
        self.sentinel("0", base="b" * 40)
        self.assertEqual(self.sweep(), [])
        self.assertEqual((self.landed, self.relaunched), (["T-1"], []))

    def test_a_green_on_an_older_main_goes_to_land_not_relaunch(self):
        self.verdict()
        self.sentinel("0", base="b" * 40)
        self.assertEqual(self.sweep(), [])
        self.assertEqual((self.landed, self.relaunched), (["T-1"], []))

    def test_a_running_landing_is_left_alone(self):
        self.verdict()
        self.sentinel("0", base=self.MAIN)
        dispatch.landing_files("T-1")[0].write_text("1 v1 V-1\n")
        alive, dispatch.landing_alive = dispatch.landing_alive, lambda pid: True
        try:
            self.assertEqual(self.sweep(), [])
        finally:
            dispatch.landing_alive = alive
        self.assertEqual(self.landed, [])

    def test_time_queued_for_a_slot_does_not_make_a_landing_stale(self):
        pid_f = dispatch.landing_files("T-1")[0]
        pid_f.write_text("999999999 v1 V-1\n")
        old = time.time() - dispatch.LAND_STALE_S - 60
        os.utime(pid_f, (old, old))
        with mock.patch.object(dispatch, "landing_alive", return_value=True), \
                mock.patch.object(dispatch.os, "killpg") as kill:
            dispatch.landing_stamp("T-1").touch()
            self.assertTrue(dispatch.landing_running("T-1"))
            kill.assert_not_called()
            os.utime(dispatch.landing_stamp("T-1"), (old, old))
            dispatch.landing_running("T-1")
            kill.assert_called_once()
        self.assertFalse(pid_f.exists() or dispatch.landing_stamp("T-1").exists())

    def test_a_landing_that_died_without_a_result_starts_again(self):
        self.verdict()
        self.sentinel("0", base=self.MAIN)
        dispatch.landing_files("T-1")[0].write_text("999999999 v1 V-1\n")
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.landed, ["T-1"])

    def test_a_landing_handed_back_wakes_the_architect(self):
        self.verdict()
        self.sentinel("0", base=self.MAIN)
        self.finished(1, "land T-1: uncommitted changes in the worktree")
        self.assertEqual(len(self.sweep()), 1)
        self.assertEqual(self.landed, [])
        self.assertFalse(dispatch.landing_files("T-1")[2].exists())

    def test_another_verifys_refusal_does_not_wake_this_one(self):
        self.verdict()
        self.sentinel("0", base=self.MAIN)
        self.finished(1)
        dispatch.landing_files("T-1")[0].write_text("1 v0 V-0\n")
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.landed, ["T-1"])

    def test_a_finished_landing_is_reported_and_cleared(self):
        self.finished(0, "land T-1: PR confirmed: https://example/pr/1")
        api = SweepApi()
        dispatch.collect_landings(api)
        self.assertEqual([(m, p) for m, p, _ in api.writes], [("POST", "/issues/v1/comments")])
        self.assertIn("Landed by the Dispatcher", api.writes[0][2]["body"])
        self.assertFalse(any(f.exists() for f in dispatch.landing_files("T-1")))

    def test_a_refused_landing_is_left_for_the_sweep(self):
        self.finished(1)
        api = SweepApi()
        dispatch.collect_landings(api)
        self.assertEqual(api.writes, [])
        self.assertTrue(dispatch.landing_files("T-1")[2].exists())

    def test_a_local_green_local_landable_refuses_is_not_landed_by_script(self):
        self.sentinel("0", base=self.MAIN)
        self.assertEqual(len(self.sweep()), 1)
        self.assertEqual(self.landed, [])

    def test_a_main_repair_parent_is_not_landed_by_script(self):
        self.verdict()
        self.sentinel("0", base=self.MAIN)
        self.assertEqual(len(self.sweep(parent={"identifier": "T-1", "title": "ci-fix: x", "labels": []})), 1)
        self.assertEqual(self.landed, [])

    def test_a_relaunch_wakes_no_one(self):
        self.sentinel("99")
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.relaunched, [("T-1", "retry")])

    def test_a_relaunch_handed_back_wakes_the_architect(self):
        self.relaunch_ok = False
        self.sentinel("0", base="b" * 40)
        self.assertEqual(len(self.sweep()), 1)
        self.assertEqual(self.relaunched, [("T-1", "fresh")])

    def test_the_same_inconclusive_code_twice_wakes_the_second_time(self):
        self.sentinel("99")
        self.assertEqual(self.sweep(), [])
        self.sentinel("99")
        self.assertEqual(len(self.sweep()), 1)
        self.assertEqual(len(self.relaunched), 1)

    def test_a_relaunch_past_the_time_budget_waits_for_the_next_sweep(self):
        saved = dispatch.LAUNCH_BUDGET_S
        dispatch.LAUNCH_BUDGET_S = 0
        try:
            self.sentinel("99")
            self.assertEqual(self.sweep(), [])
            self.assertEqual(self.relaunched, [])
        finally:
            dispatch.LAUNCH_BUDGET_S = saved
        self.sweep()
        self.assertEqual(self.relaunched, [("T-1", "retry")])

    def test_a_real_result_between_clears_the_strike(self):
        self.sentinel("99")
        self.sweep()
        self.sentinel("1")
        self.sweep()
        self.sentinel("99")
        self.assertEqual(self.sweep(), [])
        self.assertEqual([m for _, m in self.relaunched], ["retry", "retry"])


class BuildRecords(unittest.TestCase):
    """Each result the sweep routes is recorded on the task whose branch was built."""

    VERIFY = {"id": "v1", "identifier": "V-1", "parentId": "p1"}
    PARENT = {"id": "p1", "identifier": "T-1"}
    BASE = "b" * 40

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = dispatch.VERIFY_DIR
        dispatch.VERIFY_DIR = Path(self.tmp.name)

    def tearDown(self):
        dispatch.VERIFY_DIR = self.saved
        self.tmp.cleanup()

    def report(self, api, state, code="1", mtime=1_800_000_000.0, cloud=False, action="wake", parent=PARENT):
        dispatch.report_build(api, state, self.VERIFY, parent, "T-1", code, mtime, cloud, self.BASE, action, "why")

    def test_a_result_is_recorded_on_the_parent_with_the_stage_named(self):
        (dispatch.VERIFY_DIR / "T-1.head").write_text("c" * 40 + "\n")
        api, state = SweepApi(), {}
        self.report(api, state)
        (task, build), = api.builds
        self.assertEqual(task, "p1")
        self.assertEqual(
            {k: build[k] for k in ("exitCode", "lane", "finishedAt", "stageIssueId", "headSha", "baseSha", "action")},
            {"exitCode": 1, "lane": "local", "finishedAt": "2027-01-15T08:00:00Z", "stageIssueId": "v1",
             "headSha": "c" * 40, "baseSha": self.BASE, "action": "wake"},
        )

    def test_a_cloud_result_reads_the_head_the_cloud_lane_launched(self):
        (dispatch.VERIFY_DIR / "T-1.head").write_text("c" * 40 + "\n")
        (dispatch.VERIFY_DIR / "T-1.cloud.launched-head").write_text("d" * 40 + "\n")
        api = SweepApi()
        self.report(api, {}, cloud=True)
        self.assertEqual((api.builds[0][1]["lane"], api.builds[0][1]["headSha"]), ("cloud", "d" * 40))

    def test_the_same_result_and_decision_is_sent_once(self):
        api, state = SweepApi(), {}
        self.report(api, state)
        self.report(api, state)
        self.assertEqual(len(api.builds), 1)

    def test_a_new_decision_on_the_same_result_is_sent_again(self):
        api, state = SweepApi(), {}
        self.report(api, state, action="retry")
        self.report(api, state, action="wake")
        self.assertEqual([b["action"] for _, b in api.builds], ["retry", "wake"])
        self.assertEqual(api.builds[0][1]["finishedAt"], api.builds[1][1]["finishedAt"])

    def test_a_main_repair_is_recorded_on_itself_with_no_stage(self):
        api = SweepApi()
        self.report(api, {}, parent=None)
        task, build = api.builds[0]
        self.assertEqual(task, "v1")
        self.assertNotIn("stageIssueId", build)

    def test_a_result_file_that_holds_no_code_is_not_recorded(self):
        api = SweepApi()
        self.report(api, {}, code="")
        self.assertFalse(getattr(api, "builds", []))

    def test_a_record_the_server_refuses_is_retried_on_the_next_sweep(self):
        class Refusing(SweepApi):
            def record_build(self, task_id, build, what):
                raise urllib.error.URLError("down")

        state = {}
        with contextlib.redirect_stdout(io.StringIO()):
            self.report(Refusing(), state)
        api = SweepApi()
        self.report(api, state)
        self.assertEqual(len(api.builds), 1)


class SentinelLiveness(unittest.TestCase):
    """route_sentinels: a result is recorded only once something acts on it."""

    MAIN = SentinelSweep.MAIN
    setUp, tearDown, sentinel = SentinelSweep.setUp, SentinelSweep.tearDown, SentinelSweep.sentinel

    VERIFY = {"id": "v1", "identifier": "V-1", "parentId": "p1", "title": "Verify: T-1 x",
              "dedupeKey": "verify", "status": "in_review", "assigneeAgentId": "arch",
              "updatedAt": "2026-01-01T00:00:00Z"}

    def route(self, verify, live=()):
        api = SweepApi(issues=[verify], live=live)
        dispatch.route_sentinels(api, {"Architect": "arch"}, Path(self.tmp.name))
        return api.writes

    def test_a_dead_execution_run_does_not_swallow_the_result(self):
        self.sentinel("1")
        writes = self.route({**self.VERIFY, "executionRunId": "gone"})
        self.assertEqual([w[1] for w in writes], ["/agents/arch/wakeup"])

    def test_a_live_run_on_the_verify_leaves_the_result_unrecorded(self):
        self.sentinel("1")
        self.assertEqual(self.route({**self.VERIFY, "executionRunId": "r1"}, live=[{"id": "r1", "issueId": "v1"}]), [])
        # The run parked it without acting: the next sweep, with no live run, routes it.
        self.assertEqual([w[1] for w in self.route(self.VERIFY)], ["/agents/arch/wakeup"])

    def test_a_result_written_after_a_verify_was_parked_unparks_it(self):
        self.sentinel("1")
        writes = self.route({**self.VERIFY, "status": "blocked"})
        self.assertEqual(writes, [("PATCH", "v1", {"status": "in_review", "assigneeAgentId": None}),
                                  ("PATCH", "/issues/v1", {"assigneeAgentId": "arch"})])

    def test_a_parked_verify_whose_block_comment_is_newer_is_left(self):
        self.sentinel("1")
        later = {**self.VERIFY, "status": "blocked", "updatedAt": "2999-01-01T00:00:00Z"}
        self.assertEqual(self.route(later), [])


class LandingOrder(unittest.TestCase):
    MAIN = SentinelSweep.MAIN
    setUp, tearDown = SentinelSweep.setUp, SentinelSweep.tearDown

    def test_the_oldest_green_result_lands_first(self):
        verifies = []
        for n, age in ((1, 10), (2, 5000), (3, 900)):
            verifies.append({**SentinelLiveness.VERIFY, "id": f"v{n}", "identifier": f"V-{n}", "parentId": f"p{n}"})
            for name, text in ((f"T-{n}.exit", "0\n"), (f"T-{n}.base", self.MAIN + "\n"),
                               (f"T-{n}.cloud.verdict", "result: PASS\n")):
                (dispatch.VERIFY_DIR / name).write_text(text)
            at = time.time() - age
            os.utime(dispatch.VERIFY_DIR / f"T-{n}.exit", (at, at))
        api = SweepApi(issues=verifies)
        api.get = lambda path, inner=api.get: (
            {"id": path[-2:], "identifier": f"T-{path[-1]}", "title": "x", "status": "in_review"}
            if path.startswith("/issues/p") else inner(path))
        dispatch.route_sentinels(api, {"Architect": "arch"}, Path(self.tmp.name))
        self.assertEqual(self.landed, ["T-2", "T-3", "T-1"])

    def test_landings_start_before_the_builds_still_out_are_tended(self):
        # A run killed at its timeout while tending has already started its landings.
        verifies = [{**SentinelLiveness.VERIFY, "id": f"v{n}", "identifier": f"V-{n}", "parentId": f"p{n}"}
                    for n in (1, 2)]
        for name, text in (("T-2.exit", "0\n"), ("T-2.base", self.MAIN + "\n"), ("T-2.cloud.verdict", "result: PASS\n")):
            (dispatch.VERIFY_DIR / name).write_text(text)
        api = SweepApi(issues=verifies)
        api.get = lambda path, inner=api.get: (
            {"id": path[-2:], "identifier": f"T-{path[-1]}", "title": "x", "status": "in_review"}
            if path.startswith("/issues/p") else inner(path))
        with mock.patch.object(dispatch, "tend_launch", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            dispatch.route_sentinels(api, {"Architect": "arch"}, Path(self.tmp.name))
        self.assertEqual(self.landed, ["T-2"])

    def test_a_live_watcher_is_seen_without_a_process_census(self):
        with mock.patch.object(dispatch, "watcher_alive", return_value=True), \
                mock.patch.object(dispatch, "local_build_alive") as census:
            dispatch.tend_launch(SweepApi(), {"Architect": "arch"}, SentinelLiveness.VERIFY, "T-1")
        census.assert_not_called()

    def test_a_landing_still_in_exec_is_alive(self):
        proc = {"cmdline": b"", "stat": "7 (bash) R 1 7"}
        with mock.patch.object(dispatch.Path, "read_bytes", lambda p: proc[p.name]), \
                mock.patch.object(dispatch.Path, "read_text", lambda p: proc[p.name]):
            self.assertTrue(dispatch.landing_alive(7))
            proc["stat"] = "7 (bash) Z 1 7"
            self.assertFalse(dispatch.landing_alive(7))


class MainRepairSentinel(SentinelSweep):
    """A parentless `ci-fix:` main-repair: its sentinel is keyed by its own identifier."""

    REPAIR = {"id": "r1", "identifier": "R-1", "title": "ci-fix: aaaaaaaaa — main is red (2 verifies escalated on it)",
              "dedupeKey": None, "status": "in_review", "assigneeAgentId": "arch"}

    def sentinel(self, code, base=None):
        (dispatch.VERIFY_DIR / "R-1.exit").write_text(code + "\n")
        if base:
            (dispatch.VERIFY_DIR / "R-1.base").write_text(base + "\n")

    def sweep(self):
        api = SweepApi(issues=[self.REPAIR])
        dispatch.route_sentinels(api, {"Architect": "arch"}, Path(self.tmp.name))
        return [w for w in api.writes if w[0] == "POST" and w[1].endswith("/wakeup")]

    def test_a_green_repair_wakes_the_architect(self):
        self.sentinel("0", base=self.MAIN)
        wakes = self.sweep()
        self.assertEqual([w[2]["payload"]["issueIdentifier"] for w in wakes], ["R-1"])

    def test_a_green_repair_on_an_older_main_wakes_rather_than_rebuilds(self):
        self.sentinel("0", base="b" * 40)
        self.assertEqual(len(self.sweep()), 1)
        self.assertEqual(self.relaunched, [])

    def test_a_red_repair_is_never_parked_as_base_red(self):
        for task in ("T-1", "T-2"):
            (dispatch.VERIFY_DIR / f"{task}.base-red").write_text(f"{self.MAIN}\nV-{task}\nsrc/m.rs:1 E0063\n")
        (dispatch.VERIFY_DIR / "R-1.cloud.verdict").write_text(
            f"CLOUD-VERIFY-V2\nbase: {self.MAIN}\nresult: FAIL\n--- errors ---\nsrc/m.rs:1 E0063\n")
        self.sentinel("1")
        self.assertEqual(len(self.sweep()), 1)
        self.assertFalse((dispatch.VERIFY_DIR / "R-1.base-red").exists())

    def test_a_routed_sentinel_is_not_routed_again(self):
        self.sentinel("0", base=self.MAIN)
        self.sweep()
        self.assertEqual(self.sweep(), [])

    # The inherited relaunch cases are written against T-1's sentinel.
    test_a_relaunch_wakes_no_one = None
    test_a_relaunch_handed_back_wakes_the_architect = None
    test_the_same_inconclusive_code_twice_wakes_the_second_time = None
    test_a_relaunch_past_the_time_budget_waits_for_the_next_sweep = None
    test_a_real_result_between_clears_the_strike = None
    test_a_green_cloud_verify_starts_a_landing_without_a_model = None
    test_a_green_on_an_older_main_goes_to_land_not_relaunch = None
    test_a_running_landing_is_left_alone = None
    test_a_landing_that_died_without_a_result_starts_again = None
    test_a_landing_handed_back_wakes_the_architect = None
    test_another_verifys_refusal_does_not_wake_this_one = None
    test_a_finished_landing_is_reported_and_cleared = None
    test_a_refused_landing_is_left_for_the_sweep = None
    test_a_local_green_local_landable_refuses_is_not_landed_by_script = None
    test_a_local_green_with_no_architect_commit_lands_without_a_model = None
    test_a_local_green_on_an_older_main_with_no_architect_commit_goes_to_land = None
    test_a_main_repair_parent_is_not_landed_by_script = None


class MainRepairDedupe(unittest.TestCase):
    def repair(self, sha, status):
        return {"identifier": f"R-{sha}", "title": f"ci-fix: {sha} — main is red (2 verifies escalated on it)",
                "status": status}

    def test_a_live_repair_for_an_older_sha_blocks_another_filing(self):
        self.assertIsNotNone(dispatch.existing_main_repair([self.repair("bbbbbbbbb", "in_review")], "aaaaaaaaa"))

    def test_a_blocked_repair_only_covers_its_own_sha(self):
        self.assertIsNone(dispatch.existing_main_repair([self.repair("bbbbbbbbb", "blocked")], "aaaaaaaaa"))
        self.assertIsNotNone(dispatch.existing_main_repair([self.repair("aaaaaaaaa", "blocked")], "aaaaaaaaa"))

    def test_a_blocked_repair_covers_a_main_with_the_same_code(self):
        blocked = [self.repair("bbbbbbbbb", "blocked")]
        self.assertIsNotNone(dispatch.existing_main_repair(blocked, "aaaaaaaaa", lambda sha: sha == "bbbbbbbbb"))
        done = [self.repair("bbbbbbbbb", "done")]
        self.assertIsNone(dispatch.existing_main_repair(done, "aaaaaaaaa", lambda sha: True))

    def test_a_finished_repair_for_an_older_sha_does_not_block(self):
        self.assertIsNone(dispatch.existing_main_repair([self.repair("bbbbbbbbb", "done")], "aaaaaaaaa"))

    def test_a_cancelled_repair_for_this_sha_does_not_block(self):
        self.assertIsNone(dispatch.existing_main_repair([self.repair("aaaaaaaaa", "cancelled")], "aaaaaaaaa"))

    def test_a_coordinator_ci_fix_is_not_a_main_repair(self):
        other = {"identifier": "C-1", "title": "ci-fix: run 123 failed", "status": "in_review"}
        self.assertIsNone(dispatch.existing_main_repair([other], "aaaaaaaaa"))


class RedMainAsHeld(unittest.TestCase):
    """What the launch gate holds and what a build reads, from a real repository."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.saved = dispatch.VERIFY_DIR
        dispatch.VERIFY_DIR = self.root
        self.git("init", "-q")
        self.first = self.commit("src/a.rs", "a")
        self.docs = self.commit("docs/ROADMAP.md", "r")
        self.code = self.commit("src/a.rs", "b")

    def tearDown(self):
        dispatch.VERIFY_DIR = self.saved
        self.tmp.cleanup()

    def git(self, *args):
        return dispatch.git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", *args).strip()

    def commit(self, path, text):
        (self.repo / path).parent.mkdir(exist_ok=True)
        (self.repo / path).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", path)
        return self.git("rev-parse", "HEAD")

    def test_only_a_docs_merge_leaves_the_code_the_same(self):
        self.assertTrue(dispatch.same_code(self.repo, self.first, self.docs))
        self.assertFalse(dispatch.same_code(self.repo, self.first, self.code))
        self.assertFalse(dispatch.same_code(self.repo, "f" * 40, self.code))

    def test_main_is_held_red_from_a_commit_it_contains(self):
        self.assertFalse(dispatch.held_as_red(self.repo, self.code))
        (self.root / ".main-red").write_text(self.docs + "\n")
        self.assertTrue(dispatch.held_as_red(self.repo, self.code))
        self.assertFalse(dispatch.held_as_red(self.repo, self.first))

    def test_one_probe_on_a_red_main_files_the_repair(self):
        (self.root / ".main-red").write_text(self.first + "\n")
        (self.root / "AA-1.base-red").write_text(f"{self.code}\nAA-2\nsrc/a.rs:3 E0252 dup import\n")
        self.git("update-ref", "refs/remotes/origin/main", self.code)
        api = PlannedMainRepair.Api([], {})
        dispatch.file_main_repair(api, {"Architect": "arch"}, self.repo)
        self.assertEqual([(m, p) for m, p, _ in api.writes], [("POST", "/issues")])
        (self.root / ".main-red").unlink()
        api = PlannedMainRepair.Api([], {})
        dispatch.file_main_repair(api, {"Architect": "arch"}, self.repo)
        self.assertEqual(api.writes, [])


class PlannedMainRepair(unittest.TestCase):
    """A repair the Planner filed as work counts as the live repair, like a `ci-fix:` one."""

    class Api:
        dry_run = False

        def __init__(self, hits, bodies, repairs=()):
            self.hits, self.bodies, self.repairs, self.writes = hits, bodies, list(repairs), []

        def issues(self, **query):
            return self.hits if query.get("q") == "Main-repair%3A" else self.repairs

        def get(self, path):
            if path == "/labels":
                return []
            return {"description": self.bodies[path.rsplit("/", 1)[1]]}

        def write(self, method, path, body, label):
            self.writes.append((method, path, body.get("title")))
            return {}  # nothing created: the sweep stops after the filing it is tested on

    def task(self, ident, status="todo", title=None, created="2"):
        return {"id": ident, "identifier": ident, "status": status, "createdAt": created,
                "title": title or f"Main-repair: fix {ident}"}

    def test_a_task_whose_body_carries_the_line_is_a_planned_repair(self):
        api = self.Api([self.task("A")], {"A": "worktree: x\n\nMain-repair: yes\n\nWhat: fix it."})
        self.assertEqual([i["identifier"] for i in dispatch.planned_main_repairs(api)], ["A"])

    def test_a_mention_in_prose_or_a_comment_is_not(self):
        api = self.Api([self.task("A")], {"A": "Follow the Main-repair: line convention."})
        self.assertEqual(dispatch.planned_main_repairs(api), [])

    def test_a_stage_copying_its_parents_line_is_not_a_repair_of_its_own(self):
        api = self.Api([self.task("V", title="Verify: A fix it")], {"V": "Main-repair: yes"})
        self.assertEqual(dispatch.planned_main_repairs(api), [])

    def test_a_ci_fix_task_is_left_to_the_title_dedupe(self):
        api = self.Api([self.task("R", title="ci-fix: aaaaaaaaa — main is red (2 verifies escalated on it)")],
                       {"R": "Main-repair: origin/main aaaaaaaaa is red"})
        self.assertEqual(dispatch.planned_main_repairs(api), [])

    def file(self, api):
        due = [dispatch.BaseRed(task=t, sha="aaaaaaaaaaaa", escalated="0", errors=("x",)) for t in ("AA-1", "AA-2")]
        with mock.patch.object(dispatch, "git", return_value="aaaaaaaaaaaa\n"), \
                mock.patch.object(dispatch, "base_red_markers", return_value=due), \
                mock.patch.object(dispatch, "main_repair_due", return_value=due):
            dispatch.file_main_repair(api, {"Architect": "arch"}, Path("."))

    def test_an_open_planned_repair_stops_a_second_filing(self):
        api = self.Api([self.task("A")], {"A": "Main-repair: yes"})
        self.file(api)
        self.assertEqual(api.writes, [])

    def test_a_blocked_planned_repair_does_not_silence_a_new_break(self):
        api = self.Api([self.task("A", status="blocked")], {"A": "Main-repair: yes"})
        self.file(api)
        self.assertEqual([(m, p) for m, p, _ in api.writes], [("POST", "/issues")])


class DispatcherLaunch(unittest.TestCase):
    """A Verify the Dispatcher launches stays off the Architect until a model is needed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.saved = (dispatch.VERIFY_DIR, dispatch.STATE_DIR, dispatch.git, dispatch.run_relaunch,
                      dispatch.watcher_alive, dispatch.local_build_alive)
        dispatch.VERIFY_DIR, dispatch.STATE_DIR = root / "verify", root / "state"
        dispatch.VERIFY_DIR.mkdir()
        dispatch.STATE_DIR.mkdir()
        (dispatch.STATE_DIR / "sentinels.json").write_text('{"_seeded": "1"}')
        dispatch.git = lambda project, *args: "a" * 40
        self.rc = 0
        self.said = "relaunch-verify T-1: relaunched in the cloud lane (first launch)"
        self.launches = []

        def fake_run_relaunch(verify, parent, mode, express=False):
            self.launches.append((parent, mode, express))
            return subprocess.CompletedProcess([], self.rc, self.said + "\n", "")
        dispatch.run_relaunch = fake_run_relaunch
        dispatch.watcher_alive = lambda parent: False
        self.local_alive = False
        dispatch.local_build_alive = lambda parent: self.local_alive
        self.agents = {"Architect": "arch", "Dispatcher": "disp"}

    def tearDown(self):
        (dispatch.VERIFY_DIR, dispatch.STATE_DIR, dispatch.git, dispatch.run_relaunch,
         dispatch.watcher_alive, dispatch.local_build_alive) = self.saved
        self.tmp.cleanup()

    def verify(self, owner="disp"):
        return {"id": "v1", "identifier": "V-1", "parentId": "p1", "title": "Verify: T-1 x",
                "dedupeKey": "verify", "status": "in_review", "assigneeAgentId": owner}

    def assignees(self, api):
        return [w[2].get("assigneeAgentId") for w in api.writes if w[0] == "PATCH"]

    def test_a_launch_keeps_the_verify_off_the_architect(self):
        api = SweepApi()
        self.assertTrue(dispatch.launch_verify(api, self.agents, self.verify(), {"identifier": "T-1"}))
        self.assertEqual(self.assignees(api), [])

    def test_a_local_launch_keeps_the_verify_off_the_architect_and_says_where(self):
        self.said = "relaunch-verify T-1: the cloud lane refused the offload; launched locally (first launch)"
        api = SweepApi()
        self.assertTrue(dispatch.launch_verify(api, self.agents, self.verify(), {"identifier": "T-1"}))
        self.assertEqual(self.assignees(api), [])
        comments = [w[2]["body"] for w in api.writes if w[0] == "POST" and w[1].endswith("/comments")]
        self.assertIn("this machine is building it", comments[0])

    def test_a_priority_task_launches_in_the_express_lane(self):
        dispatch.launch_verify(SweepApi(), self.agents, self.verify(),
                               {"identifier": "T-1", "description": "Priority-verify: unblocks three branches"})
        dispatch.launch_verify(SweepApi(), self.agents, self.verify(), {"identifier": "T-1", "description": "x"})
        self.assertEqual([l[2] for l in self.launches], [True, False])

    def test_a_held_verify_with_a_live_local_build_is_left_alone(self):
        self.local_alive = True
        api = SweepApi()
        dispatch.tend_launch(api, self.agents, self.verify(), "T-1")
        self.assertEqual(api.writes, [])

    def test_a_verify_waiting_at_the_launch_gate_is_left_alone(self):
        # Its watcher is alive and has recorded no launch: nothing died here.
        alive, dispatch.watcher_alive = dispatch.watcher_alive, lambda parent: True
        self.addCleanup(setattr, dispatch, "watcher_alive", alive)
        api = SweepApi()
        dispatch.tend_launch(api, self.agents, self.verify(), "T-1")
        self.assertEqual(api.writes, [])

    def test_a_held_launch_is_not_reported_as_building(self):
        self.said = "relaunch-verify T-1: relaunched in the cloud lane (first launch); held: main is red"
        api = SweepApi()
        self.assertTrue(dispatch.launch_verify(api, self.agents, self.verify(), {"identifier": "T-1"}))
        comments = [w[2]["body"] for w in api.writes if w[0] == "POST" and w[1].endswith("/comments")]
        self.assertIn("the cloud lane holds it", comments[0])

    def test_a_held_verify_launched_moments_ago_is_left_alone(self):
        (dispatch.VERIFY_DIR / "T-1.log").write_text("local-verify: launching T-1 for V-1\n")
        api = SweepApi()
        dispatch.tend_launch(api, self.agents, self.verify(), "T-1")
        self.assertEqual(api.writes, [])

    def test_a_held_verify_whose_local_build_died_goes_to_the_architect(self):
        log = dispatch.VERIFY_DIR / "T-1.log"
        log.write_text("an old build\n")
        os.utime(log, (time.time() - 3600,) * 2)
        api = SweepApi()
        dispatch.tend_launch(api, self.agents, self.verify(), "T-1")
        self.assertEqual(self.assignees(api), ["arch"])

    def test_a_refused_launch_assigns_the_architect(self):
        self.rc = 1
        api = SweepApi()
        self.assertFalse(dispatch.launch_verify(api, self.agents, self.verify(), {"identifier": "T-1"}))
        self.assertEqual(self.assignees(api), ["arch"])

    def test_a_verify_it_does_not_hold_is_left_alone(self):
        api = SweepApi()
        self.assertFalse(dispatch.launch_verify(api, self.agents, self.verify("arch"), {"identifier": "T-1"}))
        self.assertEqual(api.writes, [])

    def test_main_repair_and_review_titles_go_to_the_architect(self):
        self.assertTrue(dispatch.needs_architect({"title": "ci-fix: x", "labels": []}))
        self.assertTrue(dispatch.needs_architect({"title": "x", "labels": [{"name": "ci-failure"}]}))
        self.assertTrue(dispatch.needs_architect({"title": "x", "description": "Main-repair: yes", "labels": []}))
        self.assertTrue(dispatch.needs_architect({"title": "Review and verify x", "labels": []}))
        self.assertIsNone(dispatch.needs_architect({"title": "Add a feat", "labels": []}))

    def sweep(self, owner):
        api = SweepApi(owner)
        dispatch.route_sentinels(api, self.agents, Path(self.tmp.name))
        return api

    def test_a_result_needing_a_model_is_handed_over_by_assignment(self):
        (dispatch.VERIFY_DIR / "T-1.exit").write_text("1\n")
        api = self.sweep("disp")
        self.assertEqual(self.assignees(api), ["arch"])
        self.assertFalse(any(w[1].endswith("/wakeup") for w in api.writes))

    def test_a_base_red_park_moves_it_to_the_architect_while_blocked(self):
        (dispatch.VERIFY_DIR / "T-2.base-red").write_text("a" * 40 + "\nV-2\nsrc/m.rs:1 E0308 x\n")
        (dispatch.VERIFY_DIR / "T-1.exit").write_text("1\n")
        v = "CLOUD-VERIFY-V2\nbase: " + "a" * 40 + "\n--- errors ---\n--> src/m.rs:1:4 E0308\n"
        (dispatch.VERIFY_DIR / "T-1.cloud.verdict").write_text(v)
        api = self.sweep("disp")
        patches = [w[2] for w in api.writes if w[0] == "PATCH"]
        self.assertEqual(patches, [{"status": "blocked", "assigneeAgentId": "arch"}])

    def test_no_result_and_no_launch_on_record_goes_to_the_architect(self):
        self.assertEqual(self.assignees(self.sweep("disp")), ["arch"])

    def test_a_build_still_out_is_left_alone(self):
        (dispatch.VERIFY_DIR / "T-1.cloud.launched").write_text("1\n")
        self.assertEqual(self.sweep("disp").writes, [])

    def test_the_architect_s_own_verify_without_a_result_is_not_touched(self):
        self.assertEqual(self.sweep("arch").writes, [])

    def resumes(self, owner, rc=0):
        launched = dispatch.VERIFY_DIR / "T-1.cloud.launched"
        launched.write_text("1\n")
        os.utime(launched, (time.time() - 3600,) * 2)
        calls, saved = [], dispatch.subprocess.run

        def fake_run(cmd, **kw):
            calls.append(cmd[1:])
            return subprocess.CompletedProcess(cmd, rc, "", "")
        dispatch.subprocess.run = fake_run
        try:
            api = self.sweep(owner)
        finally:
            dispatch.subprocess.run = saved
        return api, [c for c in calls if c and c[0] == "resume"]

    def test_the_architect_s_verify_with_a_dead_cloud_watcher_is_resumed(self):
        api, calls = self.resumes("arch")
        self.assertEqual(calls, [["resume", "T-1", "V-1"]])
        self.assertEqual(api.writes, [])  # resumed in place, never reassigned

    def test_a_failed_resume_leaves_the_architect_s_verify_where_it_is(self):
        api, calls = self.resumes("arch", rc=4)
        self.assertEqual(calls, [["resume", "T-1", "V-1"]])
        self.assertEqual(api.writes, [])

    def test_a_dispatcher_held_verify_whose_resume_failed_goes_to_the_architect(self):
        api, calls = self.resumes("disp", rc=1)
        self.assertEqual(calls, [["resume", "T-1", "V-1"]])
        self.assertEqual(self.assignees(api), ["arch"])

    def test_the_architect_s_verify_with_a_live_watcher_is_left_alone(self):
        dispatch.watcher_alive = lambda parent: True
        api, calls = self.resumes("arch")
        self.assertEqual((calls, api.writes), ([], []))


class CloudLaneFlag(unittest.TestCase):
    """The Dispatcher offloads under the Architect's switch, not its own env."""

    def tearDown(self):
        os.environ.pop("ARCHITECT_CLOUD_LANE", None)

    def roster(self, env):
        return [{"name": "Architect", "adapterConfig": {"env": env}}, {"name": "Dispatcher", "adapterConfig": {"env": {}}}]

    def test_the_architect_s_flag_is_inherited(self):
        dispatch.inherit_cloud_lane(self.roster({"ARCHITECT_CLOUD_LANE": {"type": "plain", "value": "1"}}))
        self.assertEqual(os.environ.get("ARCHITECT_CLOUD_LANE"), "1")

    def test_the_architect_s_rollback_clears_it(self):
        os.environ["ARCHITECT_CLOUD_LANE"] = "1"
        dispatch.inherit_cloud_lane(self.roster({}))
        self.assertIsNone(os.environ.get("ARCHITECT_CLOUD_LANE"))


class SweepApi:
    dry_run = False

    def __init__(self, owner="arch", issues=None, parent=None, live=()):
        self.writes = []
        self.owner = owner
        self.listed = issues
        self.live = list(live)
        self.parent = parent or {"identifier": "T-1", "title": "Add a feat", "labels": []}

    def issues(self, **query):
        if query.get("assigneeAgentId", self.owner) != self.owner:
            return []
        if self.listed is not None:
            return self.listed
        return [{"id": "v1", "identifier": "V-1", "parentId": "p1", "title": "Verify: T-1 x",
                 "dedupeKey": "verify", "status": "in_review", "assigneeAgentId": self.owner}]

    def get(self, path):
        if path.endswith("/live-runs"):
            return self.live
        if path.endswith("/comments"):
            return []
        return self.parent

    def write(self, method, path, body, what):
        self.writes.append((method, path, body))

    def set_status(self, issue, body, comment, what):
        self.writes.append(("PATCH", issue["id"], body))

    def record_build(self, task_id, build, what):
        self.builds = [*getattr(self, "builds", []), (task_id, build)]


class TrainHeads(unittest.TestCase):
    def test_train_head_is_also_the_tasks_pr(self):
        heads = dispatch.by_head([{"headRefName": "train/7/AA-13055", "headRefOid": "o"}], "headRefOid")
        self.assertEqual(heads["task/AA-13055"], "o")
        self.assertEqual(heads["train/7/AA-13055"], "o")

    def test_real_task_head_wins_over_the_alias(self):
        prs = [{"headRefName": "train/7/AA-1", "number": 2}, {"headRefName": "task/AA-1", "number": 1}]
        self.assertEqual(dispatch.by_head(prs, "number")["task/AA-1"], 1)

    def test_other_heads_get_no_alias(self):
        heads = dispatch.by_head([{"headRefName": "train-src/AA-1", "number": 3},
                                  {"headRefName": "op/train/7/AA-1", "number": 4}], "number")
        self.assertNotIn("task/AA-1", heads)

    def test_train_merged_into_a_stacked_base_is_no_alias(self):
        prs = [{"headRefName": "train/1/AA-2", "number": 5, "state": "MERGED", "baseRefName": "train/1/AA-1"},
               {"headRefName": "train/1/AA-1", "number": 4, "state": "MERGED", "baseRefName": "main"}]
        merged = dispatch.by_head(prs, "number")
        self.assertNotIn("task/AA-2", merged)
        self.assertEqual(merged["task/AA-1"], 4)

    def test_a_train_prd_task_is_skipped_as_pr_open(self):
        heads = dispatch.by_head([{"headRefName": "train/2/T-1", "headRefOid": "o"}], "headRefOid")
        stages = [child("Review: Thing", "done", "t3")]
        self.assertEqual(decide(parent(), stages, CLEAN).kind, "verify")  # without the PR
        self.assertEqual(decide(parent(), stages, CLEAN, heads.get("task/T-1")).reason, "PR open")


class MainHasDir(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import subprocess, tempfile
        cls.tmp = tempfile.TemporaryDirectory()
        wt = Path(cls.tmp.name)
        run = lambda *a: subprocess.run(["git", "-C", str(wt), *a], check=True, capture_output=True)
        run("init", "-q")
        (wt / "a").mkdir()
        (wt / "a" / "b.rs").write_text("")
        run("add", ".")
        run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
        run("update-ref", "refs/remotes/origin/main", "HEAD")
        cls.wt = wt

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_split_directory_is_found(self):
        self.assertTrue(dispatch.main_has_dir(self.wt, "a"))

    def test_plain_delete_is_not_a_split(self):
        self.assertFalse(dispatch.main_has_dir(self.wt, "gone"))



class VerifyQuietSince(unittest.TestCase):
    """quiet_since for a parent the Architect holds with no `Verify:` stage."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = dispatch.VERIFY_DIR, dispatch.STATE_DIR
        dispatch.VERIFY_DIR = dispatch.STATE_DIR = Path(self.tmp.name)
        self.quiet = dispatch.verify_quiet_since(api=None)

    def tearDown(self):
        dispatch.VERIFY_DIR, dispatch.STATE_DIR = self.saved
        self.tmp.cleanup()

    def issue(self, status="in_review"):
        return {"identifier": "T-1", "title": "Author a thing", "status": status}

    def test_a_parent_with_its_build_running_is_not_quiet(self):
        (dispatch.VERIFY_DIR / "T-1.pid").write_text(str(os.getpid()))
        self.assertIsNone(self.quiet(self.issue()))

    def test_a_parent_sentinel_counts_without_a_routing(self):
        sentinel = dispatch.VERIFY_DIR / "T-1.exit"
        sentinel.write_text("0")
        self.assertEqual(self.quiet(self.issue()), sentinel.stat().st_mtime)

    def test_an_in_progress_parent_has_no_off_board_work(self):
        (dispatch.VERIFY_DIR / "T-1.pid").write_text(str(os.getpid()))
        self.assertEqual(self.quiet(self.issue("in_progress")), 0.0)

class SweepSurvivesFailedReads(unittest.TestCase):
    """One failed `gh`/`git`/API call costs its step, and no step runs on a read that failed."""

    ROSTER = [{"name": n, "id": n.lower()} for n in ("Worker", "Architect", "Coordinator", "Planner", "Dispatcher")]
    PARENT = {"id": "p1", "identifier": "T-1", "title": "Do a thing", "status": "in_review",
              "assigneeAgentId": "worker", "createdAt": "2026-01-01T00:00:00Z", "labels": []}
    # The sweep's tail, by what each step reads. A PR-dependent step must not run
    # without the PR listing; every other step must run whatever failed before it.
    PR_STEPS = ("close_landed_verifies", "merge_main_repairs", "release_holds")
    OTHER_STEPS = ("collect_landings", "close_superseded", "requeue_base_red", "route_sentinels",
                   "file_main_repair", "dedupe_duplicates", "sweep_issue_links", "park_stranded_todos", "restore_worktrees",
                   "facilitator_checks", "publish_roadmap")

    class Api:
        dry_run = False

        def __init__(self, roster, parent):
            self.roster, self.parent, self.calls = roster, parent, []

        def get(self, path):
            return self.roster if path == "/agents" else self.parent

        def issues(self, **query):
            if query.get("status") == "in_review" and query.get("assigneeAgentId") == "worker":
                return [self.parent]
            return []

        def call(self, method, path, body=None):
            self.calls.append((method, path))

        def write(self, method, path, body, what):
            self.calls.append((method, path))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.steps = {}
        patches = [mock.patch.object(dispatch, "STATE_DIR", self.state),
                   mock.patch.object(dispatch, "VERIFY_DIR", self.state / "verify"),
                   mock.patch.object(dispatch, "cancel_orphan_stages", return_value=[]),
                   mock.patch.object(dispatch, "git_state", return_value=CLEAN),
                   mock.patch.object(dispatch, "decide", return_value=dispatch.Decision("skip", "test")),
                   mock.patch.object(dispatch.cancelled_prs, "sweep", return_value=0),
                   mock.patch.object(dispatch.promotion, "promote", return_value=(0, 0))]
        for name in self.PR_STEPS + self.OTHER_STEPS:
            patches.append(mock.patch.object(dispatch, name, return_value=0))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.steps = {name: getattr(dispatch, name) for name in self.PR_STEPS + self.OTHER_STEPS}
        self.steps["cancelled_prs"] = dispatch.cancelled_prs.sweep
        self.steps["promote"] = dispatch.promotion.promote

    def sweep(self, prs):
        api = self.Api(self.ROSTER, dict(self.PARENT))
        out = io.StringIO()
        with mock.patch.object(dispatch, "open_prs", **prs), contextlib.redirect_stdout(out):
            dispatch.sweep(api, Path("/proj"))
        return out.getvalue()

    GH_DOWN = {"side_effect": subprocess.CalledProcessError(
        1, ["gh", "pr", "list"], "", "To get started with GitHub CLI, please run:  gh auth login")}

    def test_a_failed_pr_listing_skips_only_the_pr_readers(self):
        said = self.sweep(self.GH_DOWN)
        self.assertIn("open-prs: gh pr list exited 1: To get started", said)
        for name in self.PR_STEPS + ("cancelled_prs", "promote"):
            self.steps[name].assert_not_called()
        for name in self.OTHER_STEPS:
            self.steps[name].assert_called_once()
        # No parent is judged as if it had no PR: that is the re-verify of work in review.
        dispatch.decide.assert_not_called()

    def test_without_the_listing_the_branch_sweep_gets_none_not_an_empty_set(self):
        # An empty set would read every branch as PR-less, and a live PR's branch as deletable.
        self.sweep(self.GH_DOWN)
        self.assertIsNone(self.steps["facilitator_checks"].call_args.args[3])

    def test_a_new_or_changed_hand_off_is_sent(self):
        now = 1_000_000.0
        self.assertTrue(dispatch.handoff_due(None, "sig", now))
        self.assertTrue(dispatch.handoff_due({"sig": "old", "at": now}, "sig", now))

    def test_a_standing_hand_off_waits_then_is_sent_again(self):
        now = 1_000_000.0
        sent = {"sig": "sig", "at": now - 60}
        self.assertFalse(dispatch.handoff_due(sent, "sig", now))
        stale = {"sig": "sig", "at": now - dispatch.HANDOFF_RESEND}
        self.assertTrue(dispatch.handoff_due(stale, "sig", now))

    def test_a_record_without_a_send_time_is_sent(self):
        self.assertTrue(dispatch.handoff_due("sig", "sig", 1_000_000.0))

    def test_the_hand_off_record_survives_a_sweep_that_judged_no_parent(self):
        (self.state / "handoffs.json").write_text(json.dumps({"p1": "sig"}))
        self.sweep(self.GH_DOWN)
        self.assertEqual(json.loads((self.state / "handoffs.json").read_text()), {"p1": "sig"})

    def test_with_the_listing_every_step_runs(self):
        # The control: the harness above does reach the PR readers when gh answers.
        self.sweep({"return_value": []})
        dispatch.decide.assert_called_once()
        for name in self.PR_STEPS + self.OTHER_STEPS + ("cancelled_prs", "promote"):
            self.steps[name].assert_called_once()
        self.assertEqual(self.steps["facilitator_checks"].call_args.args[3], {})

    def test_a_failing_step_costs_that_step_only(self):
        dispatch.close_landed_verifies.side_effect = subprocess.CalledProcessError(
            1, ["gh", "pr", "list", "--state", "merged"], "", "HTTP 502")
        dispatch.requeue_base_red.side_effect = subprocess.TimeoutExpired(["bash", "requeue-base-red.sh"], 300)
        said = self.sweep({"return_value": []})
        self.assertIn("close-landed-verifies: gh pr list exited 1: HTTP 502", said)
        self.assertIn("requeue-base-red: bash requeue-base-red.sh timed out after 300s", said)
        for name in self.OTHER_STEPS + ("cancelled_prs", "promote", "release_holds", "merge_main_repairs"):
            self.steps[name].assert_called_once()

    def test_an_unanswered_api_listing_costs_that_step_only(self):
        dispatch.park_stranded_todos.side_effect = dispatch.ApiUnreachable("GET /issues: timed out")
        self.sweep({"return_value": []})
        self.steps["promote"].assert_called_once()

    def test_a_failed_merged_listing_is_read_once_and_skips_the_parents_needing_it(self):
        verify_done = {"id": "v1", "identifier": "T-2", "title": "Verify: T-1 x", "status": "done",
                       "createdAt": "2026-01-02T00:00:00Z", "parentId": "p1"}
        api = self.Api(self.ROSTER, dict(self.PARENT))
        second = dict(self.PARENT, id="p2", identifier="T-3")
        api.issues = lambda **q: ([api.parent, second] if q.get("assigneeAgentId") == "worker"
                                  and q.get("status") == "in_review" else
                                  [dict(verify_done, parentId=q["parentId"])] if "parentId" in q else [])
        api.get = lambda path: self.ROSTER if path == "/agents" else {"/issues/p1": api.parent, "/issues/p2": second}[path]
        gh = subprocess.CalledProcessError(1, ["gh", "pr", "list", "--state", "merged"], "", "HTTP 502")
        with mock.patch.object(dispatch, "open_prs", return_value=[]), \
                mock.patch.object(dispatch, "merged_pr_numbers", side_effect=gh) as merged, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            dispatch.sweep(api, Path("/proj"))
        self.assertEqual(merged.call_count, 1)
        # Neither parent is judged as unmerged on a listing that failed.
        dispatch.decide.assert_not_called()
        self.assertIn("stage   T-1: gh pr list exited 1: HTTP 502", out.getvalue())
        self.assertIn("stage   T-3: gh pr list exited 1: HTTP 502", out.getvalue())
        self.steps["promote"].assert_called_once()


class VerifyCapacityProbe(unittest.TestCase):
    def test_a_failed_census_raises_rather_than_reading_as_no_build_alive(self):
        # A census that failed prints nothing; read as no build alive, it hands out every slot.
        def run(cmd, **kw):
            if kw.get("check"):
                raise subprocess.CalledProcessError(2, cmd, "", "")
            return subprocess.CompletedProcess(cmd, 2, "", "")

        with mock.patch.dict(os.environ, {"ARCHITECT_CLOUD_LANE": "0"}), \
                mock.patch.object(dispatch.subprocess, "run", side_effect=run):
            with self.assertRaises(subprocess.CalledProcessError):
                dispatch.verify_capacity()

    def test_a_failed_probe_dispatches_no_verify(self):
        held = {"id": "v1", "identifier": "T-2", "title": "Verify: T-1 x", "status": "todo",
                "createdAt": "2026-01-01T00:00:00Z", "parentId": "p1",
                "description": dispatch.HELD_VERIFY}
        api = SweepSurvivesFailedReads.Api(SweepSurvivesFailedReads.ROSTER, held)
        api.issues = lambda **q: [held] if "todo" in (q.get("status") or "") else []
        api.set_status = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(dispatch, "STATE_DIR", Path(tmp)), \
                mock.patch.object(dispatch, "cancel_orphan_stages", return_value=[]), \
                mock.patch.object(dispatch, "open_prs", return_value=[]), \
                mock.patch.object(dispatch, "verify_capacity",
                                  side_effect=subprocess.TimeoutExpired(["verify-census.sh"], 60)), \
                contextlib.ExitStack() as stack, contextlib.redirect_stdout(io.StringIO()) as out:
            for name in SweepSurvivesFailedReads.PR_STEPS + SweepSurvivesFailedReads.OTHER_STEPS:
                stack.enter_context(mock.patch.object(dispatch, name, return_value=0))
            stack.enter_context(mock.patch.object(dispatch.cancelled_prs, "sweep", return_value=0))
            stack.enter_context(mock.patch.object(dispatch.promotion, "promote", return_value=(0, 0)))
            dispatch.sweep(api, Path("/proj"))
        api.set_status.assert_not_called()
        self.assertIn("capacity: verify-census.sh timed out after 60s; no verify dispatched", out.getvalue())


class VerifyQueue(unittest.TestCase):
    AGENTS = {"Dispatcher": "disp", "Planner": "plan", "Architect": "arch"}

    def v(self, ident, status, agent=None, **kw):
        return {"id": ident, "identifier": ident, "title": f"Verify: X-{ident} thing", "status": status,
                "assigneeAgentId": agent, "createdAt": "2026-01-01T00:00:00Z", **kw}

    def queued(self, issues):
        return [i["identifier"] for i in dispatch.verify_queue(issues, self.AGENTS)]

    def test_a_held_verify_and_one_parked_off_the_lane_are_queued(self):
        self.assertEqual(self.queued([self.v("1", "todo"), self.v("2", "todo", "disp"),
                                      self.v("3", "in_review", "plan"), self.v("4", "todo", "plan")]),
                         ["1", "2", "3", "4"])

    def test_a_verify_on_its_lane_is_not_requeued(self):
        self.assertEqual(self.queued([self.v("1", "in_review", "disp"), self.v("2", "in_review", "arch"),
                                      self.v("3", "todo", "arch")]), [])

    def test_a_held_running_or_human_verify_is_left_alone(self):
        self.assertEqual(self.queued([
            self.v("1", "todo", "plan", hold={"kind": "planner"}),
            self.v("2", "in_review", "plan", activeRun={"id": "r"}),
            self.v("3", "todo", "disp", executionRunId="r"),
            self.v("4", "todo", assigneeUserId="u"),
            self.v("5", "in_review"),
        ]), [])

    def test_only_verify_stages_are_queued(self):
        review = {**self.v("1", "todo", "disp"), "title": "Review: X-1 thing"}
        self.assertEqual(self.queued([review]), [])



class WithdrawReadyPr(unittest.TestCase):
    """A ruling turns the task's own ready PR back into a draft, never a train PR."""
    api = type("Api", (), {"dry_run": False})()

    def run_it(self, prs):
        with mock.patch.object(dispatch.subprocess, "run") as run, contextlib.redirect_stdout(io.StringIO()):
            dispatch.withdraw_ready_pr(self.api, Path("/p"), prs, "task/T-1")
        return run

    def test_the_tasks_own_ready_pr_goes_back_to_draft(self):
        run = self.run_it([{"number": 7, "headRefName": "task/T-1", "isDraft": False}])
        self.assertEqual(run.call_args.args[0], ["gh", "pr", "ready", "7", "--undo"])

    def test_a_train_pr_is_left_ready(self):
        run = self.run_it([{"number": 8, "headRefName": "train/1/T-1", "isDraft": False}])
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class RestoreWorktreesTest(unittest.TestCase):
    """Run on a real repo: the refusal it answers is git's own."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        self.git("branch", "task/AA-1")

    def git(self, *args):
        return dispatch.git(self.project, *args)

    def restore(self, dry=False, **kw):
        issue = {"identifier": "AA-1", "title": "Do a thing", "assigneeAgentId": "worker", **kw}
        return dispatch.restore_worktrees(SimpleNamespace(dry_run=dry, issues=lambda **_: [issue]), self.project)

    def test_a_task_sent_back_gets_its_kept_branch_checked_out(self):
        wt = self.project / ".paperclip" / "worktrees" / "AA-1"
        self.assertEqual(self.restore(), 1)
        self.assertEqual(dispatch.git(wt, "branch", "--show-current").strip(), "task/AA-1")
        self.assertEqual(self.restore(), 0)  # nothing left to restore

    def test_tasks_no_worker_is_about_to_open_are_left(self):
        for kw in ({"identifier": "AA-2"}, {"hold": {"kind": "planner"}}, {"assigneeAgentId": None},
                   {"title": "Verify: AA-1 thing"}):
            self.assertEqual(self.restore(**kw), 0)

    def test_a_dry_run_creates_nothing(self):
        self.restore(dry=True)
        self.assertFalse((self.project / ".paperclip").exists())


class StrandedTodoTest(unittest.TestCase):
    NOW = 1_000_000.0

    def todo(self, age, **kw):
        stamp = datetime.fromtimestamp(self.NOW - age, timezone.utc).isoformat()
        return {"identifier": "AA-1", "status": "todo", "title": "§4.1 — do a thing",
                "updatedAt": stamp, **kw}

    def test_an_unassigned_todo_past_the_grace_is_stranded(self):
        self.assertEqual(len(dispatch.stranded_todos([self.todo(3600)], self.NOW, 600)), 1)

    def test_a_toggle_in_flight_is_left_alone(self):
        # Every re-dispatch passes through todo + null for a moment.
        self.assertEqual(dispatch.stranded_todos([self.todo(5)], self.NOW, 600), [])

    def test_an_assigned_todo_is_not_stranded(self):
        issues = [self.todo(3600, assigneeAgentId="w"), self.todo(3600, assigneeUserId="u")]
        self.assertEqual(dispatch.stranded_todos(issues, self.NOW, 600), [])

    def test_a_held_verify_waiting_for_capacity_is_not_stranded(self):
        held = self.todo(3600, title="Verify: AA-2 something", dedupeKey="verify", parentId="p")
        self.assertEqual(dispatch.stranded_todos([held], self.NOW, 600), [])

    def test_other_statuses_are_ignored(self):
        self.assertEqual(dispatch.stranded_todos([self.todo(3600, status="backlog")], self.NOW, 600), [])

    def test_a_todo_on_the_dispatcher_is_stranded_but_its_stage_is_not(self):
        issues = [self.todo(3600, assigneeAgentId="disp"),
                  self.todo(3600, assigneeAgentId="disp", title="Verify: AA-2 x", dedupeKey="verify", parentId="p"),
                  self.todo(3600, assigneeAgentId="worker")]
        self.assertEqual(len(dispatch.stranded_todos(issues, self.NOW, 600, frozenset({"disp"}))), 1)
        self.assertEqual(dispatch.stranded_todos(issues, self.NOW, 600), [])


class Groups(unittest.TestCase):
    """With the cloud lane on, what the Dispatcher leaves to group_prs.py."""

    tearDown, verify = DispatcherLaunch.tearDown, DispatcherLaunch.verify

    def setUp(self):
        DispatcherLaunch.setUp(self)
        lane = mock.patch.dict(os.environ, {"ARCHITECT_CLOUD_LANE": "1"})
        lane.start()
        self.addCleanup(lane.stop)
        self.landed = []
        landing = mock.patch.object(dispatch, "start_landing", lambda api, verify, parent: self.landed.append(parent["identifier"]))
        landing.start()
        self.addCleanup(landing.stop)

    PARENT = {"identifier": "T-1", "title": "Add a feat", "labels": [], "description": ""}
    PR = {"number": 7, "title": "Add a feat", "headRefName": "task/T-1", "headRefOid": "h", "baseRefName": "main"}

    def mark(self, kind, text=""):
        (dispatch.VERIFY_DIR / f"T-1.{kind}").write_text(text)

    def route(self, owner="disp"):
        api = SweepApi(owner=owner, issues=[self.verify(owner)], parent=self.PARENT)
        dispatch.route_sentinels(api, self.agents, Path(self.tmp.name))
        return api

    def found(self, verify=None, parent=None, pr=None):
        api = SweepApi(owner="disp", issues=[{**self.verify(), **(verify or {})}], parent={**self.PARENT, **(parent or {})})
        return [c["pr"] for c in dispatch.group_candidates(api, self.agents, [{**self.PR, **(pr or {})}])]

    def test_a_first_build_waits_for_a_group_and_no_model_is_woken_for_it(self):
        self.assertTrue(dispatch.launch_verify(SweepApi(), self.agents, self.verify(), self.PARENT))
        self.assertEqual(self.launches, [])
        self.assertTrue((dispatch.VERIFY_DIR / "T-1.group-wait").exists())
        self.assertEqual(self.route().writes, [])

    def test_a_build_handed_back_is_launched_alone(self):
        self.mark("group-solo", "h")
        self.route()
        self.assertEqual(self.launches, [("T-1", "launch", False)])

    def test_a_main_repair_and_a_priority_verify_do_not_wait(self):
        for extra in ({"title": "ci-fix: main is red"}, {"description": "Priority-verify: blocks the rest"}):
            dispatch.launch_verify(SweepApi(), self.agents, self.verify(), {**self.PARENT, **extra})
            self.assertEqual(self.found(parent=extra), [])
        self.assertEqual(len(self.launches), 2)

    def test_a_grouped_tasks_old_result_is_left_alone(self):
        self.mark("grouped", "op-group-1")
        for code in ("0", "1"):
            self.mark("exit", code)
            self.assertEqual(self.route().writes, [])
        self.assertEqual(self.landed, [])

    def test_a_green_result_waiting_for_a_group_is_not_landed_alone(self):
        self.mark("exit", "0")
        self.mark("cloud.verdict", "result: PASS\n")
        self.mark("group-wait")
        self.route()
        self.assertEqual(self.landed, [])
        (dispatch.VERIFY_DIR / "T-1.group-wait").unlink()
        self.route()
        self.assertEqual(self.landed, ["T-1"])

    def test_candidates_are_finished_prs_no_build_is_out_for(self):
        self.assertEqual(self.found(), [7])
        self.assertEqual(self.found(verify={"assigneeAgentId": "arch"}), [7])
        self.assertEqual(self.found(verify={"hold": {"kind": "operator"}}), [])
        self.assertEqual(self.found(verify={"activeRun": {"id": "r"}}), [])
        self.assertEqual(self.found(verify={"title": "Verify: dependency bump x"}), [])
        self.assertEqual(self.found(pr={"baseRefName": "task/T-0"}), [])
        self.mark("cloud.launched", "1")
        self.assertEqual(self.found(), [])  # its VM may have published: the resume reads that
        self.mark("exit", "0")
        self.assertEqual(self.found(), [7])
        self.mark("exit", "1")
        self.assertEqual(self.found(), [])
        self.mark("exit", "0")
        with mock.patch.object(dispatch, "watcher_alive", return_value=True):
            self.assertEqual(self.found(), [])

    def test_the_step_runs_detached_one_at_a_time_and_is_reported(self):
        api = SweepApi(owner="disp", issues=[self.verify()], parent=self.PARENT)
        pid, out, rc = dispatch.group_step_files()
        started = []
        with mock.patch.object(dispatch, "start_detached", lambda cmd, *a: started.append(cmd) or SimpleNamespace(pid=os.getpid())), \
                mock.patch.object(dispatch, "landing_alive", return_value=True):
            dispatch.group_prs(api, self.agents, [self.PR])
            dispatch.group_prs(api, self.agents, [self.PR])
            self.assertEqual(len(started), 1)
            out.write_text("group   op-group-1: launched\n")
            rc.write_text("0\n")
            with contextlib.redirect_stdout(io.StringIO()) as said:
                dispatch.group_prs(api, self.agents, [self.PR])
        self.assertIn("op-group-1: launched", said.getvalue())
        self.assertEqual(len(started), 2)
        self.assertEqual([c["task"] for c in json.loads((dispatch.VERIFY_DIR / ".group-candidates.json").read_text())], ["T-1"])

    def test_nothing_is_grouped_with_the_lane_off(self):
        os.environ.pop("ARCHITECT_CLOUD_LANE")
        with mock.patch.object(dispatch, "start_detached") as start:
            dispatch.group_prs(SweepApi(), self.agents, [self.PR])
        start.assert_not_called()
        self.assertFalse(dispatch.waits_for_group(self.PARENT))
