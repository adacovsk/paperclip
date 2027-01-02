#!/usr/bin/env python3
"""Advance finished pipeline stages without a model.

The Dispatcher is a `process` agent: the server routes every stage-completion
wake to it instead of the Coordinator (`stageDispatcherIdFor`). Those wakes were
nearly nine in ten Coordinator runs, and most of them resolved through the
mechanical rows of the Coordinator's stage table at the cost of re-reading its
whole instruction set. This script runs those rows directly:

  Worker done, committed, clean tree      -> Review subtask, and push the branch with
                                             a draft PR (publish-draft.sh, detached)
  Reviewer done, needs-build              -> Verify subtask
  Reviewer done, data-only                -> Verify subtask; with nothing cargo reads in
                                             the diff, the cloud runs the checks and no build
                                             (`.no-cargo`, cloud-verify.sh). Lane off: that
                                             case is handed off
  rebase finished, merge-tree clean       -> close it, re-Verify the parent
                                             (or resume the Review it held)
  stage blocked on a merge conflict       -> Rebase subtask, Worker slots allowing
  open PR, branch conflicts with main     -> Verify subtask, launched like any other:
                                             resolve mode in the cloud lane
  Verify cancelled by hand (a ruling),    -> its ready PR back to draft; Worker woken
    PR open or not                             for rework, or a Review once it committed
  held Verify, capacity free              -> dispatch it
  Verify whose landed head the PR carries -> close it (or the PR merged)
  Verify the cloud lane found superseded  -> close it and its parent
  hold `until_merge` / `until_pr`, met      -> back to backlog
  hold `planner`, blocked and unassigned   -> todo, assigned to the Planner (its wake)
  `todo`, no assignee, past the grace      -> backlog, so promotion dispatches it
  same work filed twice, copy unstarted     -> cancel it, re-point holds on it (dedupe.py)
  open PR on `task/<id>`, task cancelled    -> close it unmerged, branch kept (cancelled_prs.py)
  GitHub issue's linked tasks all finished, -> close it with the landing record; roadmapped
    no roadmap line names it                   and uncovered -> one Planner task (issue_links.py)
  stage blocked, no hold, nothing live    -> the hold its cause names (escalation_hold):
                                             parent's hold, base-red wait, `planner`
                                             (clean, or modify/delete), `operator` (conflict)
  base-red marker, main touched the break -> requeue the verify (requeue-base-red.sh)
  base-red markers from 2+ tasks on main,   -> file one `ci-fix:` main-repair task,
    or from 1 while the launch gate holds      unless a live one already exists
    main as red
  main-repair PR open (draft or ready),     -> merge it now, before its verify
    mergeable                                  (architect/op-merge.sh): a red `main`
                                               gates every other merge
  free Worker slots, promotion open         -> promote backlog (promote.py); candidates
                                             needing judgment go to the Coordinator
  roadmap commits off main, no Planner run  -> publish them (planner/publish-roadmap.sh,
                                             detached: one run sends them to be checked,
                                             the next merges); refused -> one Planner task
  verify sentinel not yet routed            -> settle it without a model, or wake the
                                             Architect on that Verify once
  Verify dispatched, cloud lane on          -> it waits to be built with others, at most
                                             GROUP_WAIT_S: architect/group_prs.py, detached,
                                             builds and fixes the groups, and
                                             opens the PR of one that passed
  Verify dispatched, built alone            -> launch it here, in the cloud lane or locally,
                                             the Verify assigned to the Dispatcher until
                                             a model is needed
  Dispatcher's Verify, watcher dead         -> resume it (cloud-verify.sh resume)
  sentinel 99/75, first in a row            -> relaunch the same head (relaunch-verify.sh)
  sentinel 0, accepted cloud verdict        -> land it (architect/land.sh, detached; the
                                             next sweep reads its result): freshness
                                             re-verify, resolve-mode offload on a
                                             conflict, or push + PR; the rest wakes
  sentinel 0, local build, no Architect     -> land it the same way (local-landable.sh
    commit                                   decides: worker/reviewer commits only)
  sentinel 0, local build, main moved       -> freshness re-verify (relaunch-verify.sh);
                                             a move that cannot reach the branch, or the cap, wakes it to land
  main-repair sentinel (own identifier)     -> wake the Architect; never base-red, never
                                             a freshness rebuild
  its own routine fire, sweep finished      -> close the routine's issue

Everything else that is waiting on the Coordinator -- a dirty tree, no commits,
a chain, a finished rebase, an unlabeled task -- is handed off in ONE wake, and
only when its state changed since the last hand-off. The list itself is written
to HANDOFF_FILE for the Coordinator to read: a wake payload naming an issue
would make the run task-scoped and take that task's execution lock.
That wake also asks for a slot refill when Worker slots are free and backlog
holds work, because promotion needs the contention and hold rules a script
should not guess at.

Wakes coalesce per agent, so a run cannot trust its payload to name every task
that advanced. It sweeps the board instead; every action is idempotent (the
server's `(parentId, dedupeKey)` index makes a duplicate create return the
existing subtask).

    dispatch.py            sweep and act
    dispatch.py --dry-run  print the actions, write nothing
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import functools
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cancelled_prs  # noqa: E402
import dedupe  # noqa: E402
import issue_links  # noqa: E402
import promote as promotion  # noqa: E402
from readback import check_write  # noqa: E402
from unreachable import ApiUnreachable, skip_item, skip_unreachable, subprocess_words, transport_failure  # noqa: E402

_spec = importlib.util.spec_from_file_location("mechanical", HERE.parent / "facilitator" / "mechanical.py")
facilitator = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(facilitator)
STATE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "paperclip-dispatcher"
HANDOFF_FILE = STATE_DIR / "handoff.json"
#: Hold release reads every held task's comments; once per window is plenty.
HOLD_SCAN_INTERVAL = float(os.environ.get("DISPATCHER_HOLD_SCAN_SECONDS", 300))
# The dedupe sweep lists every live and recently done task; duplicates are filed at
# Planner cadence, so a slower scan than the hold sweep loses nothing.
DEDUPE_SCAN_INTERVAL = float(os.environ.get("DISPATCHER_DEDUPE_SCAN_SECONDS", 1800))
#: The issue-link sweep lists every open GitHub issue and every PR; an issue waiting
#: half an hour to close costs nothing.
ISSUE_LINKS_SCAN_INTERVAL = float(os.environ.get("DISPATCHER_ISSUE_LINKS_SCAN_SECONDS", 1800))
#: The Facilitator's mechanical checks (facilitator/mechanical.py) list every live
#: task and every remote branch; a stall is measured in hours, so half-hourly is enough.
FACILITATOR_SCAN_INTERVAL = float(os.environ.get("DISPATCHER_FACILITATOR_SCAN_SECONDS", 1800))
#: A refill wake the Coordinator just answered needs no repeat inside this window.
REFILL_INTERVAL = float(os.environ.get("DISPATCHER_REFILL_SECONDS", 300))
#: A hand-off still standing this long is sent to the Coordinator again. A hand-off
#: is a wake, and a fire that runs out of budget or misreads it drops it: sent once
#: and then remembered as sent, it never came back. Two reviewed parents sat a week
#: that way while the missed-wake scan woke their Worker, who had nothing to do.
HANDOFF_RESEND = float(os.environ.get("DISPATCHER_HANDOFF_RESEND_SECONDS", 6 * 3600))
#: How long a task may sit `todo` with no assignee before it is parked in
#: `backlog`. Every re-dispatch passes through exactly that state (`todo` +
#: null, then the assignee) within one sweep, so the grace is what keeps a
#: toggle in flight from being mistaken for a stranded task.
STRANDED_TODO_GRACE = float(os.environ.get("DISPATCHER_STRANDED_TODO_SECONDS", 600))

STAGE_KEYS = {"review": "review", "verify": "verify", "ci-fix": "verify", "rebase": "rebase"}
STAGE_PREFIXES = {"Review:": "review", "Verify:": "verify", "ci-fix:": "verify", "Rebase ": "rebase"}
OPEN = {"backlog", "todo", "in_progress", "in_review", "blocked"}
CLOSED = {"done", "cancelled"}
#: Paths cargo builds or tests: Rust, its manifests, and the data unit tests load.
#: The data roots follow the project's layout: content packs, the engine tables
#: every pack reads, and locales. A root missing here routes a data change past
#: cargo as "nothing cargo reads"; when the data moved into packs, every pack edit
#: went that way, and its unit tests never ran before it landed.
CARGO_PATH = re.compile(r"(\.rs$|(^|/)Cargo\.(toml|lock)$|^assets/(packs|engine|locales)/)")
#: Most tasks carry their pipeline label in the body, not as an issue label.
LABEL_LINE = re.compile(r"(?im)^\W*label\W*:\W*(needs-build|data-only)\b")
#: Anywhere in the body, not only at a line start: a task body often carries it
#: mid-line and in markdown emphasis, either around the whole marker
#: (`**Chain: 3 steps**`) or around the word alone with the colon outside
#: (`**Chain**: 3 steps`, the shape the Planner writes), and a chain read as an
#: ordinary task gets its Review after step 1.
CHAIN_STEPS = re.compile(r"\bChain\**\s*:\s*\**\s*(\d+)\s*steps\b")
#: Decisions that start a stage over the branch as it stands, which a chain must
#: not get before every step is committed: its Review and Verify run once over all.
STAGE_STARTS = ("review", "verify", "reverify", "resume-review")
#: A hold is the task's `hold` field, and its kind names the release condition.
#: `until_merge`: the task builds on the blockers' code, which is not on main
#: until they land. `until_pr`: a blocker is being written on the same files (or
#: is the previous link of a same-shaped chain), and stops contending once it is
#: finished. A hold on several blockers releases only when every one has met it.
RELEASE_KINDS = {"until_merge": "merge", "until_pr": "pr"}
#: A judgment call the Planner owns (missing prerequisite, bad spec, claim
#: ambiguity, data it would have to look up). Nothing mechanical releases it, so
#: parked unassigned it waits on a reader the Planner does not have: it has no
#: schedule and wakes only on assignment. The release sweep therefore hands it
#: to the Planner rather than leaving it in the blocked pool, as `todo`: the
#: server fires no assignment wake on a `blocked` (or `backlog`) task.
PLANNER_HOLD = "planner"
#: Why a data-only task with nothing for cargo is handed off: `checks_in_cloud` answers it.
CHECKS_ONLY = "Reviewer done, data-only with nothing cargo reads"
#: The one Planner task a refused roadmap publish files, matched by title.
PUBLISH_REFUSED = "Roadmap commits will not publish"
#: Seconds between two tries, and the most one may take: its guards run in about a minute.
PUBLISH_PAUSE = 600
PUBLISH_LIMIT = 1800
#: The server's limit on a hold's note.
HOLD_NOTE_MAX = 500
#: The server's limit on a build record's note.
BUILD_NOTE_MAX = 1000
COMMIT_ID = re.compile(r"[0-9a-f]{7,40}")
#: Regenerated by the Architect's schema step, so never a reason to rebase.
SCHEMA_PATH = re.compile(r"^assets/schemas/")
#: Rebases one parent may consume. A finished rebase that conflicts again means
#: `main` moved on the same files; past this many, the file is too hot for a
#: Worker to win the race and the merge is the operator's.
MAX_REBASES = int(os.environ.get("DISPATCHER_MAX_REBASES", 3))
HELD_VERIFY = "Intended assignee: Architect (held"
# Step 0's scope check, read conservatively: any of these words sends the
# Verify to the Architect, which refuses review work in its own words.
REVIEW_WORDS = re.compile(r"\b(review|audit)", re.I)
#: Distinct verifies that must independently blame the same `origin/main` before
#: a main-repair is filed. One can be a misdiagnosis; two agreeing is the signal.
#: While the launch gate holds `main` as red the agreement is already there and only
#: one verify at a time goes out, so one marker is enough (see `main_repair_due`).
MAIN_REPAIR_MIN = int(os.environ.get("DISPATCHER_MAIN_REPAIR_MIN", 2))
VERIFY_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "paperclip-verify"


# --------------------------------------------------------------------------- decisions


@dataclass(frozen=True)
class GitState:
    exists: bool
    dirty: bool = False
    ahead: int = 0
    head: str = ""
    changed: tuple[str, ...] = ()
    merges_clean: bool = False
    #: Conflicting paths against origin/main; empty when it merges clean.
    conflicts: tuple[str, ...] = ()
    #: A path origin/main deleted that the branch still modifies, with no module
    #: directory replacing it: no second version to reconcile, so the task is
    #: re-filed, not rebased.
    deleted_on_main: bool = False
    #: Deleted paths origin/main split into a module directory (`x.rs` -> `x/`).
    #: The branch's hunks have a home there, so a Worker ports them.
    split_on_main: tuple[str, ...] = ()
    #: Committer time of HEAD, to tell rework committed after a ruling from none.
    head_at: float = 0.0
    #: Distinct `Chain-step:` trailer values on origin/main..HEAD.
    chain_steps: int = 0


@dataclass(frozen=True)
class Decision:
    kind: str  # "review" | "verify" | "reverify" | "resume-review" | "close-rebase" | "rebase" | "rework" | "handoff" | "skip"
    reason: str


def stage_of(child: dict) -> str | None:
    key = STAGE_KEYS.get(child.get("dedupeKey") or "")
    if key:
        return key
    for prefix, stage in STAGE_PREFIXES.items():
        if child["title"].startswith(prefix):
            return stage
    return None


def label_names(issue: dict) -> set[str]:
    return {label["name"] for label in issue.get("labels") or []}


def pipeline_label(issue: dict) -> str | None:
    """`needs-build` / `data-only` from the issue's labels, else its `Label:` line."""
    found = label_names(issue) & {"needs-build", "data-only"}
    if found:
        return "needs-build" if "needs-build" in found else "data-only"
    m = LABEL_LINE.search(issue.get("description") or "")
    return m.group(1).lower() if m else None


def finished_rebase(child: dict) -> bool:
    # A Worker never marks its own run done: a finished rebase parks at `in_review`.
    return stage_of(child) == "rebase" and child["status"] == "in_review"


def unconsumed_rebase(stages: list[tuple[str, dict]]) -> dict | None:
    """The newest rebase, if it finished and nothing has run on its head yet.

    Either still parked at `in_review`, or closed `done` by hand while the stage
    it replaced is still `blocked` -- closing it never dispatched that stage again.
    """
    if not stages or stages[-1][0] != "rebase":
        return None
    last = stages[-1][1]
    if finished_rebase(last) or (last["status"] == "done" and superseded(stages)):
        return last
    return None


def ordered_stages(children: list[dict]) -> list[tuple[str, dict]]:
    return sorted(
        ((stage_of(c), c) for c in children if stage_of(c)),
        key=lambda pair: pair[1]["createdAt"],
    )


def superseded(stages: list[tuple[str, dict]]) -> set[str]:
    """Ids of `blocked` stages a later rebase replaced.

    A Verify or Review blocks on a conflict and stays `blocked` while the rebase
    that answers it runs; once the rebase is clean, that stage describes a
    branch that no longer exists.
    """
    last = max((i for i, (stage, _) in enumerate(stages) if stage == "rebase"), default=-1)
    return {c["id"] for stage, c in stages[:last] if stage != "rebase" and c["status"] == "blocked"}


def live_stage(stages: list[tuple[str, dict]]) -> bool:
    """Whether a stage is still running.

    `blocked` is parked, not running. Counting it as live made every finished
    rebase look like it still waited on the Verify it replaced, so none was
    ever closed, and every conflict-blocked Verify hid its parent from the
    rebase dispatch: the branches sat until `main` moved past them again.
    """
    return any(c["status"] in OPEN - {"blocked"} and not finished_rebase(c) for _, c in stages)


def parked_stage(stages: list[tuple[str, dict]]) -> tuple[str, dict] | None:
    """The newest stage, passing over rebases that ended `cancelled`.

    A cancelled rebase never moved the branch, so the stage it was opened for
    still describes it. Read as the last stage, it hid a blocked Verify behind
    it: the parent fell through to a handoff and the Verify was never held.
    """
    return next(((s, c) for s, c in reversed(stages) if not (s == "rebase" and c["status"] == "cancelled")), None)


def rebases_used(stages: list[tuple[str, dict]]) -> int:
    return sum(1 for stage, c in stages if stage == "rebase" and c["status"] != "cancelled")


def rebase_paths(git: GitState) -> tuple[str, ...]:
    return tuple(p for p in git.conflicts if not SCHEMA_PATH.match(p))


def needs_rebase(parent: dict, stages: list[tuple[str, dict]], git: GitState) -> Decision | None:
    """A rebase for a parent whose last stage stopped on a merge conflict, else None.

    Only an `in_review` parent: a `blocked` one carries someone's hold, and a
    rebase would be wasted on work that hold may cancel.
    """
    if parent["status"] != "in_review" or not stages:
        return None
    stage, last = stages[-1]
    if not ((stage in ("verify", "review") and last["status"] == "blocked") or unconsumed_rebase(stages)):
        return None
    if not git.exists or git.dirty or git.ahead == 0 or git.merges_clean:
        return None
    if git.deleted_on_main:
        return None  # modify/delete: re-filed against the new layout, not rebased
    paths = rebase_paths(git)
    if not paths:
        return None  # schemas only: regenerated, not merged
    if rebases_used(stages) >= MAX_REBASES:
        return None
    return Decision("rebase", ", ".join(paths))


#: `pr_conflict`'s reason, which the sweep reads to clear the landed result.
PR_CONFLICT = "open PR conflicts with origin/main"


def pr_conflict(parent: dict, stages: list[tuple[str, dict]], git: GitState) -> Decision | None:
    """A fresh Verify for a landed branch `origin/main` has since moved against, else None.

    An open PR used to end the sweep's interest in a parent: landed work waits
    on a human merge. But `main` keeps moving under it, and once the branch
    conflicts the merge it waits on cannot happen. Nothing reopened it, so the
    operator met a conflicting PR with no stage behind it and resolved it by
    hand, where cargo does not run: one such merge dropped a closing brace
    from a test file and every verify behind it went red on `main`'s break.
    The Verify launches like any other, so the conflict goes to the cloud lane
    in resolve mode and the result is built before anyone merges it.

    `modify/delete` is left alone, as in `needs_rebase`: it is re-filed, not
    resolved. Past the cap the Coordinator is told instead: a branch `main`
    outruns that often is one for a deliberate merge order, not another build.
    """
    if parent["status"] != "in_review" or not git.exists or git.dirty or git.ahead == 0:
        return None
    if git.merges_clean or git.deleted_on_main:
        return None
    done = sum(1 for stage, c in stages if stage == "verify" and c["status"] == "done")
    if done > MAX_REBASES:
        return Decision("handoff", f"open PR conflicts with origin/main again after {done} verifies")
    return Decision("verify", PR_CONFLICT)


def clear_landed_result(identifier: str) -> None:
    """Drop the result the open PR was landed from, so the next launch is a first launch.

    The sentinel and the resolve marker describe the head already in the PR.
    Left in place they make `relaunch-verify.sh launch` refuse (a result is
    present, a resolve was already tried) and the conflict costs a model run.
    """
    for ext in ("exit", "cloud.resolve"):
        (VERIFY_DIR / f"{identifier}.{ext}").unlink(missing_ok=True)


#: `next_stage`'s verdict on a parent whose last stage is `blocked`: its block
#: comment owns it. `escalation_hold` checks that something actually does.
BLOCKED_STAGE = "last stage is blocked; its block comment owns it"
#: The line the Architect ends an escalating final message with.
ESCALATE_LINE = re.compile(r"^PAPERCLIP-ESCALATE:\s*(.+)$", re.MULTILINE)
#: `next_stage`'s hand-off reason for a blocked stage whose branch has no net change.
NOTHING_TO_LAND = "is blocked and the branch has no net change against origin/main: nothing to land; close or cancel it"


def nothing_to_land(last: tuple[str, dict], git: GitState) -> bool:
    """Whether a blocked Verify or Review sits on a branch with nothing to land.

    A branch whose Review reverted its only change, or whose work reached `main`
    another way, has an empty diff against `main`. "Nothing to land" is a close
    or cancel decision, which is the Coordinator's, and no build, rebase or
    `main` repair changes it. Read as an escalation it waited behind the guards
    that own a red `main`: one such Verify sat `blocked` on the Architect for
    days because its block comment also mentioned a break on `main`, which was
    beside the point with nothing to verify. So it is handed off ahead of every
    owner but a hold. A dirty tree may hold the work uncommitted, so it is not
    "nothing"; nor is a conflict, which an empty diff cannot have.
    """
    stage, issue = last
    return (stage in ("verify", "review") and not issue.get("hold")
            and git.exists and git.merges_clean and not git.dirty and not git.changed)


@dataclass(frozen=True)
class StageHold:
    """The hold `escalation_hold` gives a blocked stage: its kind, blockers (identifiers) and note."""
    kind: str
    note: str
    blockers: tuple[str, ...] = ()


def escalation_reason(comments: list[dict], escalators: set[str]) -> str:
    """An escalated stage's own words, for its hold note.

    The newest comment that escalates: one carrying the `PAPERCLIP-ESCALATE:`
    line (its reason), or one the stage's agent wrote (its first line, a prose
    escalation). Other agents' notes and operator remarks are skipped, so a
    remark after the park does not hide the escalation under it.
    """
    for c in sorted(comments, key=lambda c: c["createdAt"], reverse=True):
        body = (c.get("body") or "").strip()
        m = ESCALATE_LINE.search(body)
        if m:
            return m.group(1).strip()
        if body and c.get("authorAgentId") in escalators:
            return body.split("\n", 1)[0]
    return "parked blocked with no `Held:` line or escalation comment"


def escalation_hold(stage: dict, parent: dict, comments: list[dict], git: GitState,
                    marker: BaseRed | None, repair: str | None, escalators: set[str],
                    rebases: int) -> StageHold | None:
    """The hold a blocked stage with none gets, by its escalation's cause; None when it needs none.

    A Verify or Review escalates by parking `blocked`, and nothing releases a
    `blocked` task with no hold: the parent sat `in_review` and the work queued
    behind its files sat held, for days. Every cause a stage escalates on —
    a cloud lane that gave up, a red outside the task's files, a red already on
    `main`, a conflict no rebase takes — parked the same unrouted way. So any
    stage the sweep finds there is given the hold its cause names. The caller
    only asks once no stage, rebase, build or run is live on it: a stage still
    being worked has no escalation to route.

      parent held               the parent's own hold: one wait, released together
      base-red marker           `until_merge` on the live main-repair, else `other`;
                                requeue-base-red.sh re-dispatches it either way
      merges clean              `planner`: a fix outside the task's files or a scope
                                pick is the Planner's judgment (a fix stage or widened scope)
      modify/delete on main     `planner`: nothing to merge; cancel or re-file it
      conflict past rebase cap  `operator`, as §Landing sweep's conflict table says
      any other conflict        `operator`, with the escalation's reason

    A rebase the sweep can dispatch is decided before this is reached, so a
    conflict here is one no rebase takes. A parent the Worker holds
    (`todo`/`in_progress`) is reworking the branch, and its finish re-enters the
    stage table; the stage is left to that.
    """
    if stage.get("hold") or parent["status"] in ("todo", "in_progress"):
        return None
    sid = stage["identifier"]
    reason = escalation_reason(comments, escalators)
    held = parent.get("hold")
    if held:
        return StageHold(held["kind"], f"{sid}: parent {parent['identifier']} is held {hold_words(held)}",
                         tuple(b["identifier"] for b in held.get("blockers") or []))
    if marker:
        wait = (f"{sid}: red already on origin/main {marker.sha[:9]}; requeue-base-red.sh "
                "re-dispatches it once a commit touches the break")
        if repair:
            return StageHold("until_merge", f"{wait}, or this releases it when {repair} merges", (repair,))
        return StageHold("other", f"{wait} — {reason}")
    if git.merges_clean:
        return StageHold(PLANNER_HOLD, f"{sid} escalated: {reason}")
    paths = ", ".join(git.conflicts) or "unlisted paths"
    if git.deleted_on_main:
        return StageHold(PLANNER_HOLD, f"{sid}: origin/main deleted a file the branch modifies ({paths}); "
                                       f"nothing to merge, so cancel or re-file it against the new layout — {reason}")
    if rebases >= MAX_REBASES:
        return StageHold("operator", f"{sid}: conflict on {paths} after {rebases} rebases (the cap) — {reason}")
    return StageHold("operator", f"{sid}: conflict on {paths} that no rebase takes — {reason}")


def unlanded_verify(stages: list[tuple[str, dict]]) -> dict | None:
    """The newest real stage, when it is a Verify closed `done`.

    Every path that closes a Verify `done` has a PR behind it (open at the
    landed head, or merged) or closes the parent with it. So with the parent
    still open and no PR, open or merged, the Verify was closed by hand and
    verified nothing.
    """
    stage, last = next(((s, c) for s, c in reversed(stages) if s != "rebase"), (None, None))
    return last if stage == "verify" and last["status"] == "done" else None


def ruling_verify(stages: list[tuple[str, dict]]) -> tuple[dict, list[dict]] | None:
    """The newest real stage, when it is a Verify cancelled by hand to send the work back,
    with the rebases that followed it.

    Only rebases may follow it: a later Review or Verify is the newest real stage
    instead. Rebases after a ruling do not answer it, so the ruling still decides
    the parent; read as "landing owns it", the parent sits `in_review` with no
    stage and no run. A Verify the Dispatcher cancels as superseded is cancelled
    only once the rebase that answered its conflict has finished, so that rebase
    was created before the cancel; a ruling is cancelled first, and every rebase
    after it was opened later.
    """
    i = next((i for i in range(len(stages) - 1, -1, -1) if stages[i][0] != "rebase"), None)
    if i is None or stages[i][0] != "verify" or stages[i][1]["status"] != "cancelled":
        return None
    verify = stages[i][1]
    cancelled = iso_ts(verify.get("cancelledAt") or verify["updatedAt"])
    later = [c for _, c in stages[i + 1:]]
    if any(iso_ts(c["createdAt"]) < cancelled for c in later):
        return None
    return verify, later


def decide(parent: dict, children: list[dict], git: GitState, pr_head: str | None = None,
           pr_merged: bool = False) -> Decision:
    """One parent -> what its next stage is.

    Pure, so the signal table is testable without an API or a worktree. A chain
    with steps left is handed to the Coordinator, which resumes the Worker, on
    every path that would start a stage: not only a first Review, but also the
    Review after a cancelled Verify, where the chain was otherwise verified
    with a step still missing.
    """
    decision = next_stage(parent, children, git, pr_head, pr_merged)
    m = CHAIN_STEPS.search(parent.get("description") or "")
    if m and decision.kind in STAGE_STARTS and git.chain_steps < int(m.group(1)):
        return Decision("handoff", f"chain task, {git.chain_steps} of {m.group(1)} steps committed")
    return decision


def next_stage(parent: dict, children: list[dict], git: GitState, pr_head: str | None,
               pr_merged: bool = False) -> Decision:
    stages = ordered_stages(children)
    if parent["status"] in ("done", "cancelled"):
        return Decision("skip", f"parent is {parent['status']}")
    if live_stage(stages):
        return Decision("skip", "a stage is still open")
    if not git.exists:
        if pr_merged:
            # The reaper clears an idle merged worktree while the task waits in review.
            return Decision("skip", "PR merged and its worktree cleared; landing owns it")
        return Decision("handoff", "no worktree")

    if unconsumed_rebase(stages):
        # The rebase invalidated whatever verify ran before it, so the next
        # stage is a fresh one -- but only once the conflict is really gone.
        if parent["status"] != "in_review":
            return Decision("handoff", f"rebase finished on a {parent['status']} parent")
        if git.dirty or not git.merges_clean:
            again = needs_rebase(parent, stages, git)
            if again:
                return again  # `main` moved on the branch's files again since
            return Decision("handoff", "rebase finished but the branch still does not merge cleanly")
        if pr_head and pr_head == git.head:
            return Decision("close-rebase", "rebase finished and the open PR already carries it")
        ruling = ruling_verify(stages)
        if ruling:
            # The rebase moved the branch, not the ruling: the rework it asked
            # for is still owed a Review, never a Verify of the old work.
            return after_cancelled_verify(*ruling, git)
        dead = superseded(stages)
        if any(stage == "review" and c["id"] in dead for stage, c in stages):
            return Decision("resume-review", "rebase finished and merge-tree is clean; the review it held resumes")
        return Decision("reverify", "rebase finished and merge-tree is clean")

    rebase = needs_rebase(parent, stages, git)
    if rebase:
        return rebase
    parked = parked_stage(stages)
    if parked and parked[1]["status"] == "blocked":
        if nothing_to_land(parked, git):
            return Decision("handoff", f"{parked[0]} {parked[1]['identifier']} {NOTHING_TO_LAND}")
        return Decision("skip", BLOCKED_STAGE)

    if pr_head:
        conflicted = pr_conflict(parent, stages, git)
        if conflicted:
            return conflicted
        # A ruling outranks the open PR: a Verify is cancelled to send work back
        # mostly after its PR was read, which is once it is ready. Skipped here,
        # the rework would never reach a Review, and the ready PR would keep
        # offering the ruled-against head, green verify and all, for a merge.
        ruling = ruling_verify(stages)
        if ruling:
            return after_cancelled_verify(*ruling, git)
        # Landed work waits on a human merge; the merge sweep owns it, whatever
        # stage ran last (a re-review after the verify is a normal history).
        return Decision("skip", "PR open")

    if not stages:
        if git.dirty:
            return Decision("handoff", "Worker finished on a dirty tree")
        if git.ahead == 0:
            return Decision("handoff", "Worker finished with no commits")
        if CHAIN_STEPS.search(parent.get("description") or ""):
            return Decision("handoff", "chain task")
        return Decision("review", "Worker committed on a clean tree")

    # A finished rebase past this point was consumed, and a resumed review is
    # older than the rebase that released it: judge by the newest real stage.
    stage, last = next(((s, c) for s, c in reversed(stages) if s != "rebase"), stages[-1])
    if stage == "review" and last["status"] == "done":
        # Decide by the diff as much as the label: the label was guessed at
        # intake, and most tasks carry none at all.
        label = pipeline_label(parent)
        if label == "needs-build":
            return Decision("verify", "Reviewer done, needs-build")
        if any(CARGO_PATH.search(path) for path in git.changed):
            return Decision("verify", "Reviewer done, diff touches Rust or data Rust loads")
        if label == "data-only":
            return Decision("handoff", CHECKS_ONLY)
        return Decision("handoff", "Reviewer done, no label and nothing cargo reads")
    ruling = ruling_verify(stages)
    if ruling:
        return after_cancelled_verify(*ruling, git)
    if stage == "verify" and last["status"] == "done" and not pr_merged:
        return after_unlanded_verify(stages, git)
    if stage == "verify":
        # Landing and the merge sweep own everything after a verify.
        return Decision("skip", "verify finished; landing owns it")
    return Decision("handoff", f"last stage {stage} ended {last['status']}")


def checks_in_cloud(decision: Decision) -> Decision:
    """A Verify for a `data-only` task that needs the project's checks and no build.

    The Coordinator used to run those checks on the operator's machine before it opened the
    PR. They are a cloud run like any other now, so the task takes the same path as a build:
    fixed by the VM, landed by land.sh, no model. Only with the cloud lane on. A local
    Verify is a whole cargo build, which this task does not need.
    """
    if decision.reason == CHECKS_ONLY and os.environ.get("ARCHITECT_CLOUD_LANE") == "1":
        return Decision("verify", CHECKS_ONLY)
    return decision


def mark_no_cargo(api: Api, parent: dict | None) -> None:
    """Tell every cloud run of a `data-only` task that it may not need cargo.

    cloud-verify.sh judges the diff itself on each run; the mark only says the task was not
    filed as a build, so one that was never loses its build to a diff that looks harmless.
    """
    if not parent or api.dry_run or pipeline_label(parent) != "data-only":
        return
    VERIFY_DIR.mkdir(parents=True, exist_ok=True)
    (VERIFY_DIR / f"{parent['identifier']}.no-cargo").touch()


def after_cancelled_verify(verify: dict, rebases: list[dict], git: GitState) -> Decision:
    """A Verify cancelled by hand (`ruling_verify`) is a ruling sent back for rework, not a landing.

    Rework is a commit newer than the ruling and than every rebase after it: a
    rebase rewrites the head's committer time, so against the ruling alone a
    rebase with no rework in it would read as rework done. A rebase that ended
    `cancelled` counts too, so only a commit made after it (a re-spec's fresh
    work) is reviewed.
    """
    since = max(iso_ts(c.get("cancelledAt") or c.get("completedAt") or c["updatedAt"])
                for c in (verify, *rebases))
    if git.head_at <= since:
        return Decision("rework", "verify cancelled; the Worker has not committed since")
    if git.dirty:
        return Decision("handoff", "verify cancelled; the Worker's rework left a dirty tree")
    return Decision("review", "verify cancelled; the Worker committed rework since")


def after_unlanded_verify(stages: list[tuple[str, dict]], git: GitState) -> Decision:
    """A Verify closed `done` with no PR, open or merged, verified nothing: run it again.

    Read as "landing owns it", the parent sat `in_review` with no stage, no PR
    and no run, holding its files against every task queued behind them. One
    fresh Verify is owed; a second one closed the same way is somebody closing
    them on purpose, which is the Coordinator's to read.
    """
    if git.dirty:
        return Decision("handoff", "verify closed done with no PR, on a dirty tree")
    if git.ahead == 0:
        return Decision("handoff", "verify closed done with no PR and no commits to land")
    done = [c for stage, c in stages if stage == "verify" and c["status"] == "done"]
    if len(done) > 1:
        return Decision("handoff", f"{len(done)} verifies closed done with no PR")
    return Decision("verify", "verify closed done with no PR; a fresh verify is owed")


def hold_resolved(blocker: dict | None, kind: str, blocker_pr_open: bool) -> str | None:
    """Why one blocker no longer holds the task, or None while it does."""
    if blocker is None:
        return None
    if blocker["status"] in ("done", "cancelled"):
        return f"{blocker['identifier']} is {blocker['status']}"
    if kind == "pr" and blocker_pr_open:
        return f"{blocker['identifier']} has opened its PR"
    return None


def hold_release(blocker_ids: tuple[str, ...], kind: str, blockers: dict[str, dict | None],
                 pr_open: set[str], re_held: bool) -> str | None:
    """Why a hold on these blockers is released, or None while any still holds it.

    `re_held` is the hold's `reheld`: the same condition on the same blockers
    was held before and then cleared, so writing it again is a correction. The
    hold names its release condition, and a wrong release means it was written
    in the wrong form; releasing again would only buy another Coordinator run to
    re-hold it. An open PR therefore no longer releases it. A closed blocker
    still does: once every blocker is done or cancelled no reading of the hold
    is unmet.
    """
    reasons = [hold_resolved(blockers.get(b), kind, not re_held and b in pr_open) for b in blocker_ids]
    return "; ".join(reasons) if all(reasons) else None


def verify_landed(verify: dict, open_head: str | None, merged_pr: int | None,
                  landed: tuple[str, float] | None) -> str | None:
    """Why an `in_review` Verify has met its goal (cargo-green + PR opened), or None.

    The Architect opens its own PR, and nothing that closes a Verify runs after
    it: the server holds a no-skill task at `in_review` until its branch merges,
    and the operator merges with no Architect run on the task. `landed` is the
    Architect Landing's `{parent}.landed` marker, (head it published, mtime).
    An open PR at that head is not enough alone: a Verify re-dispatched onto a
    head that already has a PR (freshness, a stale red sentinel) starts out in
    exactly that state, with no live run while its cloud build is out. So the
    marker must postdate the Verify, and name the head the PR carries.
    """
    if verify["status"] != "in_review":
        return None
    if merged_pr is not None:
        return f"PR #{merged_pr} for its branch is merged"
    if open_head and landed and landed[0] == open_head and landed[1] > iso_ts(verify["createdAt"]):
        return f"the Architect landed {open_head[:9]} and the open PR carries it"
    return None


def superseded_evidence(verify: dict, marker: tuple[str, float] | None) -> str | None:
    """The parent's closing evidence when the cloud lane found it superseded, or None.

    `marker` is `cloud-verify.sh`'s `{parent}.superseded` (text, mtime), written
    only after this box confirmed the VM's claim: no cloud commits, the named
    commit on origin/main, and an overlap with the task's own files. It must
    postdate the Verify, so a marker left by an earlier verify of the same
    parent cannot close a fresh one.
    """
    if verify["status"] not in ("in_review", "blocked") or not marker:
        return None
    text, mtime = marker
    if mtime <= iso_ts(verify["createdAt"]) or not text.startswith("superseded-by: "):
        return None
    return text.strip()


@dataclass(frozen=True)
class BaseRed:
    task: str
    sha: str
    escalated: str
    errors: tuple[str, ...]


def parse_base_red(task: str, text: str) -> BaseRed | None:
    """An Architect's `{task}.base-red`: main sha, escalating task, then error lines."""
    lines = [l.strip() for l in text.splitlines()]
    if not lines or not re.fullmatch(r"[0-9a-f]{7,40}", lines[0]):
        return None
    escalated = lines[1] if len(lines) > 1 and lines[1] else task
    return BaseRed(task, lines[0], escalated, tuple(l for l in lines[2:] if l))


def main_repair_due(markers: list[BaseRed], main_sha: str, held_red: bool = False,
                    same_code: Callable[[str], bool] = lambda sha: False) -> list[BaseRed]:
    """The markers that blame current `main`, when enough distinct tasks agree.

    `held_red` is whether the launch gate already holds `main` as red. Enough tasks
    agreed to set that, and from then on one held verify at a time goes out as the
    probe, so a second marker on the same `main` never comes: waiting for it left a
    red `main` with no repair for as long as it stayed red. A probe that blames
    `main` again is the confirmation.

    `same_code(sha)` is whether nothing cargo or the guards read changed between
    `sha` and `main`. The roadmap merges several times an hour, and each merge moved
    the sha off the markers that were agreeing.
    """
    current = [m for m in markers if m.sha == main_sha or same_code(m.sha)]
    return current if len({m.task for m in current}) >= (1 if held_red else MAIN_REPAIR_MIN) else []


def escalated_on_it(markers: list[BaseRed]) -> str:
    return f"{len(markers)} {'verify' if len(markers) == 1 else 'verifies'} escalated on it"


def main_repair_body(markers: list[BaseRed], main_sha: str, worktree: str, branch: str) -> str:
    errors: list[str] = []
    for m in markers:
        errors += [e for e in m.errors if e not in errors]
    listed = "\n".join(f"- {e}" for e in errors[:30]) or (
        "- (no error lines recorded in the markers; read the escalation comments on the tasks below)"
    )
    # A group of PRs (group_prs.py) escalates as `op-group-<n>`, which is no task to link.
    who = ", ".join(sorted({m.escalated if m.escalated.startswith("op-") else issue_link(m.escalated) for m in markers}))
    return (
        f"worktree: {worktree}\nbranch:   {branch}\n\n"
        f"Main-repair: origin/main {main_sha} is red; {escalated_on_it(markers)}.\n\n"
        "**What** — Fix `origin/main` so it compiles and its lib tests pass. Breakage already on "
        "`main` is in scope wherever it is; no `#[allow]`/`#[expect]`/`#[ignore]`, no deleted test.\n\n"
        f"**Why** — every verify built on this `main` fails here first, escalates, and sits "
        f"`blocked` until it is fixed. Escalated by: {who}.\n\n"
        f"## Compile errors\n{listed}\n"
    )


_SRC_LOC = re.compile(r"[\w./-]+\.rs:\d+")


def error_locations(text: str) -> set[str]:
    """`path.rs:line` locations named in compiler or test output."""
    return set(_SRC_LOC.findall(text))


def verdict_errors(verdict: str) -> str:
    return verdict.split("--- errors ---", 1)[1] if "--- errors ---" in verdict else ""


def verdict_base(verdict: str) -> str:
    """The main commit a cloud verdict built on: rebased-onto when it resolved, else base."""
    fields = dict(re.findall(r"(?m)^(rebased-onto|base): *(\S+)", verdict))
    return fields.get("rebased-onto") or fields.get("base") or ""


INCONCLUSIVE = ("99", "75")
# A relaunch pushes the branch and starts a cloud session, a minute or more
# each, inside a run the server kills at its 600 s timeout. Past this many
# seconds of run time no new build is started: a relaunch waits for the next
# sweep, and a first launch goes to the Architect as before.
LAUNCH_BUDGET_S = int(os.environ.get("DISPATCH_LAUNCH_BUDGET_S", "240"))
RUN_START = time.monotonic()


#: Promotion judges no further candidate past this many seconds of run time.
PROMOTE_BUDGET_S = int(os.environ.get("DISPATCH_PROMOTE_BUDGET_S", "480"))


def launch_budget_left() -> bool:
    return time.monotonic() - RUN_START < LAUNCH_BUDGET_S


def route_sentinel(exit_code: str, base_red: BaseRed | None, verdict: str, main_sha: str,
                   known: list[BaseRed], landed_after: bool = False, verified_base: str = "",
                   struck: bool = False) -> tuple[str, str]:
    """What a readable verify sentinel needs: ("settle" | "base-red" | "retry" | "fresh" | "wake", why).

    settle    nothing for a model to do; record it and move on
    base-red  red only on errors another verify already blamed on this `main`:
              record the marker, park the Verify, no model
    retry     the build never reported (`99`, `75`) and this is the first time
              in a row: relaunch the same head, no model
    fresh     green, but `main` moved past the verified base: run §Landing's
              freshness re-verify, no model; its landing outcomes still wake
    wake      the Architect's state machine has work here

    `struck` is whether the previous sentinel for this verify was the same
    inconclusive code: the Architect escalates the second one in a row, so
    that one wakes it.
    """
    if exit_code == "94":
        return "settle", "superseded; the Dispatcher closes it"
    if exit_code == "100":
        return "settle", "deliberately reaped"
    if exit_code == "0" and landed_after:
        return "settle", "already landed; the PR carries it"
    if exit_code in INCONCLUSIVE:
        if struck:
            return "wake", f"sentinel {exit_code} twice in a row"
        return "retry", f"inconclusive {exit_code}; relaunching the same head"
    if exit_code == "0" and verified_base and verified_base != main_sha:
        return "fresh", f"green on {verified_base[:9]}, main is {main_sha[:9]}"
    if base_red and base_red.sha == main_sha and exit_code != "0":
        return "settle", f"already recorded as red on main {main_sha[:9]}; the requeue re-dispatches it"
    if exit_code == "1" and verdict and not base_red:
        base = verdict_base(verdict)
        seen = set().union(*(error_locations("\n".join(m.errors)) for m in known if m.sha == main_sha)) if known else set()
        mine = error_locations(verdict_errors(verdict))
        if base and main_sha.startswith(base[:9]) and mine and seen and mine <= seen:
            return "base-red", "fails only where other verifies already blamed main " + main_sha[:9]
    return "wake", f"sentinel {exit_code}"


def iso_ts(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def handoff_due(record: object, sig: str, now: float) -> bool:
    """Whether a hand-off with signature `sig` is sent this sweep, given its `handoffs.json` record.

    New, or changed since it was last sent: send it. Unchanged: send it again only
    once `HANDOFF_RESEND` has passed, so a dropped hand-off is retried without
    waking the Coordinator every sweep about the same parent.
    """
    if not isinstance(record, dict) or record.get("sig") != sig:
        return True
    return now - float(record.get("at", 0)) >= HANDOFF_RESEND


def handoff_signature(parent: dict, children: list[dict], git: GitState) -> str:
    newest = max((c["updatedAt"] for c in children), default="")
    return f"{parent['status']}|{git.head}|{git.dirty}|{newest}"


# --------------------------------------------------------------------------- I/O

#: Per-request client timeout, seconds.
API_TIMEOUT = 30
#: Tries for an idempotent GET that got no answer; the pause grows by this many
#: seconds per retry, enough to ride out a server restart's first seconds.
GET_ATTEMPTS = 3
GET_RETRY_PAUSE = 5


class Api:
    def __init__(self, dry_run: bool):
        self.base = os.environ.get("PAPERCLIP_API_URL", "http://127.0.0.1:3100").rstrip("/") + "/api"
        self.dry_run = dry_run
        self.headers = {"Content-Type": "application/json"}
        if os.environ.get("PAPERCLIP_API_KEY"):
            self.headers["Authorization"] = f"Bearer {os.environ['PAPERCLIP_API_KEY']}"
        if os.environ.get("PAPERCLIP_RUN_ID"):
            self.headers["X-Paperclip-Run-Id"] = os.environ["PAPERCLIP_RUN_ID"]

    def call(self, method: str, path: str, body: dict | None = None):
        """One request; a GET with no answer is retried, a write never is.

        A write that timed out may have applied, so repeating it could apply it
        twice; it raises `ApiUnreachable` and the caller's item is re-read next sweep.
        """
        attempts = GET_ATTEMPTS if method == "GET" else 1
        for attempt in range(attempts):
            req = urllib.request.Request(
                self.base + path,
                data=None if body is None else json.dumps(body).encode(),
                method=method,
                headers=self.headers,
            )
            try:
                with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
                    raw = resp.read()
                    return json.loads(raw) if raw else None
            except Exception as exc:
                if not transport_failure(exc):
                    raise
                if attempt + 1 < attempts:
                    time.sleep(GET_RETRY_PAUSE * (attempt + 1))
                    continue
                raise ApiUnreachable(f"{method} {path}: {exc}") from exc

    def get(self, path: str):
        return self.call("GET", path)

    def write(self, method: str, path: str, body: dict, what: str):
        """Send a write; an issue PATCH is read back from its answer (readback.py)."""
        print(("DRY " if self.dry_run else "") + what, flush=True)
        if self.dry_run:
            return None
        answer = self.call(method, path, body)
        check_write(method, path, body, answer, what)
        return answer

    def issues(self, **query) -> list[dict]:
        qs = "&".join(f"{k}={v}" for k, v in query.items())
        return self.get(f"/issues?{qs}")

    def overtaken(self, issue: dict) -> str | None:
        """The closed status `issue` reached since the sweep read it, else None.

        A sweep reads its issues once and writes to them minutes later. A task
        cancelled in between was then closed as done anyway: a cancel by the
        Coordinator, a Verify close by the Dispatcher seconds later, and the cancel
        was lost. The server's transition table now flags `cancelled -> done`, and
        will refuse it, so a write the status has moved out from under is skipped.
        """
        current = self.get(f"/issues/{issue['id']}")
        status = current.get("status") if isinstance(current, dict) else None
        return status if status in CLOSED and status != issue.get("status") else None

    def set_status(self, issue: dict, body: dict, comment: str, what: str) -> bool:
        """Status and its reason in one call; on error, comment first, then PATCH.

        False when the write was skipped because the issue closed since it was
        read, or refused (409) because it had.
        """
        if "status" in body and (closed := self.overtaken(issue)):
            print(f"  skip {what}: {issue['identifier']} is {closed} now", flush=True)
            return False
        try:
            self.write("PATCH", f"/issues/{issue['id']}", {**body, "comment": comment}, what)
        except urllib.error.HTTPError as exc:
            # A refused transition is not a write that failed for its comment: the
            # retry below would be refused the same way and abort the sweep.
            if exc.code == 409 and "status" in body and (closed := self.overtaken(issue)):
                print(f"  skip {what}: {issue['identifier']} is {closed} now (409)", flush=True)
                return False
            self.write("POST", f"/issues/{issue['id']}/comments", {"body": comment}, f"  comment on {issue['identifier']}")
            self.write("PATCH", f"/issues/{issue['id']}", body, f"  retry {what}")
        return True


    def record_build(self, task_id: str, build: dict, what: str):
        """Record a build result on the task whose branch was built."""
        self.write("POST", f"/issues/{task_id}/builds", build, what)

    def hold(self, issue: dict, kind: str, what: str, blockers: tuple[str, ...] = (),
             note: str | None = None, **fields):
        """Park a task on a hold, in one write.

        The server sets `blocked`, clears the assignee and writes the `Held:` line
        with the hold, and refuses a blocker it cannot find -- so a hold that would
        never release fails here, where the sweep can see it, instead of parking.
        """
        hold = {"kind": kind, "blockers": list(blockers)}
        if note:
            hold["note"] = note[:HOLD_NOTE_MAX]
        self.write("PATCH", f"/issues/{issue['id']}", {**fields, "hold": hold}, what)


def hold_words(hold: dict) -> str:
    """A hold as a reader would say it, for a comment or a log line."""
    ids = " and ".join(b["identifier"] for b in hold.get("blockers") or [])
    said = {"until_merge": f"until {ids} merged", "until_pr": f"until {ids} had a PR open"}
    words = said.get(hold["kind"], hold["kind"])
    return f"{words} — {hold['note']}" if hold.get("note") else words


def git(worktree: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(worktree), *args], capture_output=True, text=True, check=True, timeout=60
    ).stdout


def git_state(project: Path, identifier: str) -> GitState:
    wt = project / ".paperclip" / "worktrees" / identifier
    if not wt.is_dir():
        return GitState(exists=False)
    try:
        dirty = bool(git(wt, "status", "--porcelain").strip())
        ahead = int(git(wt, "rev-list", "--count", "origin/main..HEAD").strip() or 0)
        head = git(wt, "rev-parse", "HEAD").strip()
        head_at = float(git(wt, "log", "-1", "--format=%ct", "HEAD").strip() or 0)
        steps = git(wt, "log", "origin/main..HEAD", "--format=%(trailers:key=Chain-step,valueonly)")
        changed = tuple(git(wt, "diff", "--name-only", "origin/main...HEAD").split())
        merge = subprocess.run(
            ["git", "-C", str(wt), "merge-tree", "--write-tree", "--name-only", "origin/main", "HEAD"],
            capture_output=True, text=True, timeout=60,
        )
    except (subprocess.SubprocessError, ValueError):
        return GitState(exists=False)
    conflicts, deleted = parse_merge_tree(merge.stdout) if merge.returncode == 1 else ((), ())
    split = tuple(p for p in deleted if split_dir(p) and main_has_dir(wt, split_dir(p)))
    return GitState(
        exists=True, dirty=dirty, ahead=ahead, head=head, changed=changed,
        merges_clean=merge.returncode == 0, conflicts=conflicts,
        deleted_on_main=len(split) < len(deleted), split_on_main=split, head_at=head_at,
        chain_steps=len({line.strip() for line in steps.splitlines() if line.strip()}),
    )


def main_has_dir(wt: Path, path: str) -> bool:
    """Whether `origin/main` has a non-empty directory at `path`.

    A plain delete leaves no such path, and `ls-tree` exits 128 on it; that is
    the answer "not split", not an error, and raising here aborts the whole sweep.
    """
    out = subprocess.run(
        ["git", "-C", str(wt), "ls-tree", "--name-only", f"origin/main:{path}"],
        capture_output=True, text=True, timeout=60,
    )
    return out.returncode == 0 and bool(out.stdout.strip())


#: Source files a split turns into a module directory of the same stem: Rust's
#: `x.rs` -> `x/` and a Python module's `x.py` -> package `x/`.
SPLIT_SUFFIXES = (".rs", ".py")


def split_dir(path: str) -> str | None:
    """The module directory a split of `path` would create: `a/b.rs` -> `a/b`."""
    suffix = next((s for s in SPLIT_SUFFIXES if path.endswith(s)), None)
    return path[: -len(suffix)] if suffix else None


def parse_merge_tree(out: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(conflicting paths, paths origin/main deleted) from `merge-tree --name-only`.

    The output is the tree id, one conflicted path per line, a blank line, then
    the informational messages.
    """
    head, _, messages = out.partition("\n\n")
    paths = tuple(dict.fromkeys(line for line in head.splitlines()[1:] if line))
    deleted = re.findall(r"CONFLICT \(modify/delete\): (\S+) deleted in origin/main", messages)
    return paths, tuple(dict.fromkeys(deleted))


TRAIN_HEAD = re.compile(r"^train/\d+/([A-Z]+-\d+)$")


def by_head(prs: list[dict], field: str) -> dict[str, object]:
    """{head branch: pr[field]}, with each `train/<n>/<id>` head also keyed as `task/<id>`.

    A train PR carries a task's work cherry-picked onto a stack, so it is that
    task's PR: every lookup here is keyed `task/<id>`, and without the alias a
    train-PR'd task reads as having no PR at all — its holds never release and
    it gets dispatched for work that is already in review. A real `task/<id>`
    head wins over the alias. A train PR merged into anything but `main` (its
    stacked base, before that base landed) put the work nowhere, so it is no
    alias: the task is still unlanded.
    """
    out: dict[str, object] = {pr["headRefName"]: pr[field] for pr in prs}
    for pr in prs:
        m = TRAIN_HEAD.match(pr["headRefName"])
        if m and (pr.get("state") != "MERGED" or pr.get("baseRefName") == "main"):
            out.setdefault(f"task/{m.group(1)}", pr[field])
    return out


def open_prs(project: Path) -> list[dict]:
    """Every open PR, drafts included: number, title, body, head branch and commit, draft flag, mergeability."""
    out = subprocess.run(
        ["gh", "pr", "list", "--state", "open", "--limit", "500", "--json",
         "number,title,body,headRefName,headRefOid,baseRefName,isDraft,mergeable"],
        cwd=project, capture_output=True, text=True, timeout=60, check=True,
    ).stdout
    return json.loads(out)


def open_pr_heads(project: Path, *, drafts: bool = False, prs: list[dict] | None = None) -> dict[str, str]:
    """Open PRs as {head branch: head commit}; ready for review only, unless `drafts`.

    Drafts are left out by default. A task PR opens as a draft when its verify is
    launched, before anything is built, and is marked ready only on a green build.
    The landing readers take an open PR to mean the work landed: they close the
    Verify (`close_landed_verifies`), release holds and steer the parent's next
    stage, so a draft counted there would close a Verify whose build never ran.
    A reader asking only whether a branch is still in use (the branch sweep, which
    must never delete a draft's branch) passes `drafts=True`. `prs` reuses one
    `gh` listing for both.
    """
    prs = open_prs(project) if prs is None else prs
    return by_head(prs if drafts else ready_prs(prs), "headRefOid")


def ready_prs(prs: list[dict]) -> list[dict]:
    """The PRs in `prs` that are not drafts."""
    return [pr for pr in prs if not pr.get("isDraft")]


def merged_pr_numbers(project: Path) -> dict[str, int]:
    """Recently merged PRs as {head branch: number}."""
    out = subprocess.run(
        ["gh", "pr", "list", "--state", "merged", "--limit", "300", "--search", "sort:updated-desc", "--json", "headRefName,number,state,baseRefName"],
        cwd=project, capture_output=True, text=True, timeout=60, check=True,
    ).stdout
    return by_head(json.loads(out), "number")


def landed_marker(identifier: str) -> tuple[str, float] | None:
    path = VERIFY_DIR / f"{identifier}.landed"
    try:
        return path.read_text().strip(), path.stat().st_mtime
    except OSError:
        return None


def superseded_marker(identifier: str) -> tuple[str, float] | None:
    path = VERIFY_DIR / f"{identifier}.superseded"
    try:
        return path.read_text(), path.stat().st_mtime
    except OSError:
        return None


def base_red_markers() -> list[BaseRed]:
    markers = []
    for path in sorted(VERIFY_DIR.glob("*.base-red")):
        try:
            parsed = parse_base_red(path.name.removesuffix(".base-red"), path.read_text())
        except OSError:
            continue
        if parsed:
            markers.append(parsed)
    return markers


def verify_capacity() -> int | None:
    """Verifies that may still be dispatched now; None means unbounded (cloud lane open)."""
    if os.environ.get("ARCHITECT_CLOUD_LANE") == "1":
        return None
    try:
        slots = int(Path("/tmp/cargo-sem.slots").read_text().strip())
    except (OSError, ValueError):
        slots = 2
    # `check=True`: a census that failed prints nothing, and nothing read as no
    # build alive would hand out every slot at once.
    live = subprocess.run(
        [str(HERE.parent / "architect" / "verify-census.sh")], capture_output=True, text=True, timeout=60,
        check=True,
    ).stdout.split()
    return max(0, 2 * slots - len(live))


def load_state(name: str) -> dict:
    try:
        return json.loads((STATE_DIR / name).read_text())
    except (OSError, ValueError):
        return {}


def save_state(name: str, data: dict, dry_run: bool) -> None:
    if dry_run:
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / name).write_text(json.dumps(data))


# --------------------------------------------------------------------------- actions


def worktree_lines(identifier: str) -> tuple[str, str]:
    return f".paperclip/worktrees/{identifier}", f"task/{identifier}"


def issue_link(identifier: str) -> str:
    return f"[{identifier}](/{identifier.split('-')[0]}/issues/{identifier})"


def create_review(api: Api, agents: dict, parent: dict, git_st: GitState):
    wt, branch = worktree_lines(parent["identifier"])
    label = pipeline_label(parent) or "none"
    files = "\n".join(f"- {p}" for p in git_st.changed) or "- (none)"
    body = (
        f"What: review {branch} against the parent's What/Done-when.\n"
        f"Why: Worker stage complete, commit {git_st.head[:9]}.\n"
        f"Where: worktree {wt} (branch {branch}).\n"
        f"Changed files:\n{files}\n"
        f"Done-when: diff satisfies parent Done-when; Reviewer commits any fixes.\n"
        f"Label: {label}\n\n"
        f"worktree: {wt} (branch {branch})\n"
    )
    api.write(
        "POST",
        "/issues",
        {
            "title": f"Review: {parent['identifier']} {parent['title']}"[:200],
            "description": body,
            "status": "in_review",
            "priority": parent.get("priority") or "medium",
            "parentId": parent["id"],
            "goalId": parent.get("goalId"),
            "assigneeAgentId": agents["Reviewer"],
            "dedupeKey": "review",
        },
        f"review  {parent['identifier']}: create Review subtask",
    )


def create_verify(api: Api, agents: dict, parent: dict, after: dict, git_st: GitState, dispatch: bool,
                  assignee: str | None = None):
    wt, branch = worktree_lines(parent["identifier"])
    held = "" if dispatch else "\nIntended assignee: Architect (held — no verify capacity free)\n"
    where = ", ".join(f"`{p}`" for p in git_st.changed) or "(see branch)"
    no_cargo = pipeline_label(parent) == "data-only" and not any(CARGO_PATH.search(p) for p in git_st.changed)
    body = (
        f"worktree: {wt}\nbranch:   {branch}\n\n"
        + ("**What** — Run the project's checks (`scripts/verify.sh`) on the worktree above through "
           "`cloud-verify.sh offload`, and land it. No cargo: the change holds nothing it reads.\n\n"
           if no_cargo else
           "**What** — Run `cargo clippy --all-targets` and `cargo test` against the worktree above, "
           "fix what they report, commit, and open the PR.\n\n")
        +
        f"**Why** — {issue_link(parent['identifier'])}: {parent['title']}. "
        f"{after['title'].split(':')[0].split()[0]} {issue_link(after['identifier'])} is done.\n\n"
        f"**Where** — {where}\n{held}"
    )
    label_ids = [l["id"] for l in parent.get("labels") or [] if l["name"] == "needs-build"]
    return api.write(
        "POST",
        "/issues",
        {
            "title": f"Verify: {parent['identifier']} {parent['title']}"[:200],
            "description": body,
            "status": "in_review" if dispatch else "todo",
            "priority": parent.get("priority") or "medium",
            "parentId": parent["id"],
            "goalId": parent.get("goalId"),
            "assigneeAgentId": (assignee or agents["Architect"]) if dispatch else None,
            "dedupeKey": "verify",
            **({"labelIds": label_ids} if label_ids else {}),
        },
        f"verify  {parent['identifier']}: create Verify subtask ({'dispatched' if dispatch else 'held'})",
    )


def create_rebase(api: Api, agents: dict, parent: dict, stages: list[tuple[str, dict]], git_st: GitState):
    wt, branch = worktree_lines(parent["identifier"])
    paths = rebase_paths(git_st)
    n = rebases_used(stages) + 1
    body = (
        f"Rebase `{branch}` onto `origin/main` and resolve the conflict in "
        + ", ".join(f"`{p}`" for p in paths)
        + ". The implementation on this branch is already complete and reviewed — do not "
        "re-implement it. Leave any `assets/schemas/` conflict on main's side; the Architect "
        "regenerates schemas. "
        + "".join(
            f"`origin/main` split `{p}` into `{split_dir(p)}/`: move this branch's changes to it "
            f"(`git diff origin/main...HEAD -- {p}`) into the matching modules there, then "
            f"`git rm {p}`. "
            for p in git_st.split_on_main
        )
        + "Done-when: `git merge-tree --write-tree origin/main HEAD` exits 0 and the tree is clean.\n\n"
        f"worktree: {project_root()}/{wt} (branch {branch})\n\n"
        f"Rebase task for {parent['identifier']}; Worker rebase: {n}.\n"
    )
    api.write(
        "POST",
        "/issues",
        {
            "title": f"Rebase {branch} onto origin/main",
            "description": body,
            "status": "todo",
            "priority": parent.get("priority") or "medium",
            "parentId": parent["id"],
            "goalId": parent.get("goalId"),
            "assigneeAgentId": agents["Worker"],
            "dedupeKey": "rebase",
        },
        f"rebase  {parent['identifier']}: create Rebase subtask #{n} ({', '.join(paths)})",
    )


def project_root() -> str:
    return os.environ["PAPERCLIP_PROJECT"].rstrip("/")


def latest_body(api: Api, issue: dict) -> str:
    comments = api.get(f"/issues/{issue['id']}/comments")
    newest = max(comments, key=lambda c: c["createdAt"], default=None)
    return ((newest or {}).get("body") or "").strip()


def retire_superseded(api: Api, agents: dict, stages: list[tuple[str, dict]], rebase: dict, resume: bool):
    """Retire the blocked stages a clean rebase answered.

    A superseded Verify is cancelled: the server dedupes open subtasks on
    `(parentId, dedupeKey)`, so a fresh Verify cannot be created beside it, and
    its block comment describes a branch that no longer exists. A superseded
    Review is resumed instead when `resume` is set -- it never ran.
    """
    dead = superseded(stages)
    for stage, child in stages:
        if child["id"] not in dead:
            continue
        quoted = (latest_body(api, child).splitlines() or ["(no block comment)"])[0]
        if stage == "review" and resume:
            # The Review is still assigned to the Reviewer, and a wake fires only
            # on an assignee change: unassign with the release, then reassign.
            # Writing the same assignee leaves an idle `in_review` stage that
            # reads as a finished review and holds the parent forever.
            api.set_status(
                child,
                {"status": "in_review", "assigneeAgentId": None},
                f"Released: {rebase['identifier']} rebased the branch and `merge-tree` is clean.\n\n> {quoted}",
                f"review  {child['identifier']}: resume after {rebase['identifier']}",
            )
            api.write(
                "PATCH",
                f"/issues/{child['id']}",
                {"assigneeAgentId": agents["Reviewer"]},
                f"  reassign {child['identifier']} to the Reviewer",
            )
        else:
            api.set_status(
                child,
                {"status": "cancelled"},
                f"Superseded: {rebase['identifier']} rebased the branch and `merge-tree` is clean; "
                f"a fresh stage runs on the rebased head.\n\n> {quoted}",
                f"{stage:<7} {child['identifier']}: cancel, superseded by {rebase['identifier']}",
            )


# --------------------------------------------------------------------------- sweep


def inherit_cloud_lane(roster: list[dict]) -> None:
    """Run this sweep's offloads under the Architect's `ARCHITECT_CLOUD_LANE`.

    The flag is the Architect's rollback switch and lives in its adapter env.
    `cloud-verify.sh offload` refuses without it, so a Dispatcher whose own env
    lacked it saw the pace gate open, took the launch, and had every offload
    refused as "cloud lane off": each launch and relaunch went back to the
    Architect, which then offloaded the same head successfully. Reading it from
    the Architect keeps one switch for both.
    """
    architect = next((a for a in roster if a["name"] == "Architect"), {})
    flag = ((architect.get("adapterConfig") or {}).get("env") or {}).get("ARCHITECT_CLOUD_LANE") or {}
    value = flag.get("value") if isinstance(flag, dict) else flag
    if value == "1":
        os.environ["ARCHITECT_CLOUD_LANE"] = "1"
    else:
        os.environ.pop("ARCHITECT_CLOUD_LANE", None)


def lane_flag() -> str:
    """The lane as op-merge.sh and publish-roadmap.sh read it: unset means on to them, so off is said."""
    return "1" if os.environ.get("ARCHITECT_CLOUD_LANE") == "1" else "0"


def cancel_orphan_stages(api: Api) -> list[str]:
    """Cancel every open stage whose parent is `done` or `cancelled`.

    A parent closes by several paths — merge-sweep on a merged PR, a supersession,
    an operator cancelling it by hand — and only some of them closed its stages.
    A stage left open under a closed parent keeps its assignee or its hold, and
    every writer that re-fires stages reads it as live work: the missed-wake
    toggle, this sweep's held-verify dispatch, the Coordinator's held-verify
    release. Each such run finds nothing to do. Patching each writer left the next
    one exposed, so this closes the stage itself, once, whatever closed the
    parent; a cancelled stage is invisible to all of them.

    Each stage is contained like the other per-item loops: a parent read or a
    cancel with no answer skips that stage, which stays open for the next sweep.
    A parent that went unanswered is not asked again this sweep, since each ask
    retries before giving up and one parent can hold many stages.
    """
    cancelled: list[str] = []
    parents: dict[str, dict | None] = {}
    for stage in api.issues(status=",".join(sorted(OPEN))):
        if not stage_of(stage) or not stage.get("parentId"):
            continue
        pid = stage["parentId"]
        with skip_item(f"cancel  {stage['identifier']}"):
            if pid not in parents:
                parents[pid] = None  # stays None if the read below gets no answer
                parents[pid] = api.get(f"/issues/{pid}")
            parent = parents[pid]
            if parent is None or parent.get("status") not in ("done", "cancelled"):
                continue
            api.set_status(
                stage,
                {"status": "cancelled"},
                f"Cancelled: parent {parent['identifier']} is `{parent['status']}`, so this stage "
                "has nothing left to act on.",
                f"cancel  {stage['identifier']}: parent {parent['identifier']} {parent['status']}",
            )
            cancelled.append(stage["identifier"])
    return cancelled


def sweep(api: Api, project: Path) -> None:
    roster = api.get("/agents")
    inherit_cloud_lane(roster)
    agents = {a["name"]: a["id"] for a in roster}
    # First, so no step below dispatches or re-fires a stage whose parent is closed.
    # Contained like every later step: an orphan left open is a wasted run, while
    # a failure escaping here would end the sweep before any step below ran.
    with skip_unreachable("cancel-orphan-stages"):
        cancel_orphan_stages(api)
    worker = next(a for a in roster if a["name"] == "Worker")

    def gather_parents() -> list[dict]:
        owned = api.issues(status="in_review", assigneeAgentId=agents["Worker"])
        parents = [p for p in owned if not stage_of(p)]
        # An `in_review` parent nobody holds has no run coming and no other sweep
        # reading it, so it is judged here like a Worker-held one.
        parents += [p for p in api.issues(status="in_review") if not p.get("assigneeAgentId") and not stage_of(p)]
        # A finished rebase's parent may be parked anywhere (a conflict hold blocks
        # it), so it joins the sweep by its child rather than by its own status.
        listed = {p["id"] for p in parents}
        for rebase in owned:
            if finished_rebase(rebase) and rebase.get("parentId") and rebase["parentId"] not in listed:
                listed.add(rebase["parentId"])
                parents.append(api.get(f"/issues/{rebase['parentId']}"))
        # So may a parent whose stage stopped on a conflict: it waits on a rebase
        # nothing else would dispatch.
        for stalled in api.issues(status="blocked"):
            if stage_of(stalled) in ("verify", "review") and stalled.get("parentId") and stalled["parentId"] not in listed:
                listed.add(stalled["parentId"])
                parents.append(api.get(f"/issues/{stalled['parentId']}"))
        return parents

    def load(parent: dict):
        """(parent, children, git state), or None when a read got no answer: that parent waits a sweep."""
        with skip_item(f"stage   {parent['identifier']}"):
            children = api.issues(parentId=parent["id"])
            if live_stage(ordered_stages(children)):
                return parent, children, None  # a stage is live: no git read needed
            full = api.get(f"/issues/{parent['id']}")
            return full, children, git_state(project, parent["identifier"])
        return None

    # Every external read below is contained per step, and a step whose input
    # failed to load is skipped rather than run on an empty stand-in. `None`
    # marks "not read": an empty list or dict is a real answer.
    loaded: list | None = None
    # Whether some parent went unjudged this sweep; see `handoffs.json` below.
    partial = True
    with skip_unreachable("load-parents"):
        parents = gather_parents()
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            rows = list(pool.map(load, parents))
        loaded = [t for t in rows if t is not None]
        partial = len(loaded) < len(rows)
    # One PR listing feeds every PR-dependent reader. Without it an open PR reads
    # as none: the stage loop would re-verify a parent already in review, the
    # branch sweep would delete a live PR's branch, and a landed Verify would
    # look unlanded. Those readers are skipped this sweep instead.
    prs: list[dict] | None = None
    pr_heads: dict[str, str] | None = None
    branch_heads: dict[str, str] | None = None
    with skip_unreachable("open-prs"):
        prs = open_prs(project)
        pr_heads = open_pr_heads(project, prs=prs)
        # Branch protection counts drafts too: a draft's branch is live work.
        branch_heads = open_pr_heads(project, prs=prs, drafts=True)
    if prs is None:
        print("open-prs: no PR listing, so the stage loop, landed-verify close, main-repair "
              "merges, cancelled-PR closes, hold releases, promotion and the branch sweep "
              "wait for the next sweep", flush=True)
    merged: dict[str, int] | subprocess.SubprocessError | None = None  # a `gh` call; read on first use

    def pr_merged(branch: str) -> bool:
        """Whether `branch` has a merged PR. Raises, for every caller, once the listing failed.

        The failure is kept rather than retried, so one dead `gh` costs one call's
        timeout per sweep, not one per parent; each parent that needs the answer
        is skipped instead of being judged as unmerged.
        """
        nonlocal merged
        if merged is None:
            try:
                merged = merged_pr_numbers(project)
            except subprocess.SubprocessError as exc:
                merged = exc
        if isinstance(merged, subprocess.SubprocessError):
            raise merged
        return branch in merged

    capacity: int | None | str = "unread"  # the probe costs seconds; read it on first use
    slots = ((worker.get("runtimeConfig") or {}).get("heartbeat") or {}).get("maxConcurrentRuns") or 0
    # Unread, the Worker slots are taken as full: no rebase is started on a guess.
    in_flight = slots
    with skip_unreachable("worker-in-flight"):
        in_flight = len(api.issues(status="todo,in_progress", assigneeAgentId=agents["Worker"]))
    # Rebases take Worker slots ahead of new work: each one is reviewed work a
    # merge away from landing, and the Coordinator promotes only into what is left.
    rebase_slots = max(0, slots - in_flight)
    handed = load_state("handoffs.json")
    reworks = load_state("reworks.json")
    handoff: list[dict] = []
    seen: dict[str, dict] = {}

    def take_capacity() -> bool:
        nonlocal capacity
        if capacity == "unread":
            try:
                capacity = verify_capacity()
            except subprocess.SubprocessError as exc:
                # No slot is handed out on a probe that failed: a Verify created
                # now is held, and dispatched once a probe answers.
                print(f"capacity: {subprocess_words(exc)}; no verify dispatched this sweep", flush=True)
                capacity = 0
        if capacity is None:
            return True
        if capacity > 0:
            capacity -= 1
            return True
        return False

    def self_launcher(parent_id: str | None) -> tuple[str, dict] | None:
        """(Dispatcher id, parent) when this Verify's first build launches here.

        In either lane: relaunch-verify.sh offloads when the cloud lane admits
        the build and falls back to local-verify.sh when it does not. Only called
        once take_capacity() has granted a slot, so a closed lane's local cap
        holds exactly as it did when the Architect launched. Assigning the
        Dispatcher wakes no one, since an agent's own assignment is not a wake.
        """
        if not (parent_id and agents.get("Dispatcher") and launch_budget_left()):
            return None
        parent = api.get(f"/issues/{parent_id}")
        why = needs_architect(parent)
        if why:
            print(f"verify  {parent['identifier']}: Architect launches it ({why})", flush=True)
            return None
        return agents["Dispatcher"], parent

    def hand_off(issue: dict, sig: str, reason: str) -> None:
        record = handed.get(issue["id"])
        now = time.time()
        if handoff_due(record, sig, now):
            handoff.append({"identifier": issue["identifier"], "reason": reason})
            record = {"sig": sig, "at": now}
        seen[issue["id"]] = record

    # Held verifies first: they waited longest for a build slot.
    held_verifies: list[dict] = []
    with skip_unreachable("held-verifies"):
        held_verifies = verify_queue(api.issues(status="todo,in_review"), agents)
    for held in sorted(held_verifies, key=lambda v: v["createdAt"]):
        with skip_item(f"verify  {held['identifier']}"):
            if not held.get("assigneeAgentId"):
                body = api.get(f"/issues/{held['id']}").get("description") or ""
                if HELD_VERIFY not in body:
                    continue
            if not take_capacity():
                continue
            launcher = self_launcher(held.get("parentId"))
            api.set_status(
                held,
                {"status": "in_review", "assigneeAgentId": launcher[0] if launcher else agents["Architect"]},
                "Dispatching: verify capacity is free (held at creation for lack of a build slot)."
                if not held.get("assigneeAgentId") else
                f"Dispatching: this Verify was parked `{held['status']}` off the verify lane, where no step "
                "launches it; verify capacity is free.",
                f"verify  {held['identifier']}: dispatch held verify",
            )
            if launcher:
                launch_verify(api, agents, held, launcher[1])

    # Oldest parent first, so a hot file's longest-waiting branch gets the slot.
    # A base-red marker names the escalating stage, or its parent when it could not.
    base_red = {name: m for m in base_red_markers() for name in (m.escalated, m.task)}
    escalators = {agents[name] for name in ("Architect", "Reviewer") if name in agents}
    judged_stages = loaded is not None and prs is not None
    partial = partial or not judged_stages
    repair: list[str | None] = []  # a list read; done on first use

    def live_repair() -> str | None:
        if not repair:
            live = [i for i in api.issues(q="main%20is%20red") if is_main_repair(i) and i["status"] in OPEN]
            live += planned_main_repairs(api)
            repair.append(max(live, key=lambda i: i["createdAt"])["identifier"] if live else None)
        return repair[0]
    for parent, children, git_st in sorted(loaded if judged_stages else [], key=lambda t: t[0]["createdAt"]):
        with skip_item(f"stage   {parent['identifier']}") as judged:
            if git_st is None:
                continue
            branch = f"task/{parent['identifier']}"
            stages = ordered_stages(children)
            landed = branch not in pr_heads and unlanded_verify(stages) is not None and pr_merged(branch)
            decision = checks_in_cloud(decide(parent, children, git_st, pr_heads.get(branch), landed))
            parked = parked_stage(stages)
            if decision.reason == BLOCKED_STAGE and parked and not parked[1].get("hold"):
                blocked = parked[1]
                marker = base_red.get(blocked["identifier"]) or base_red.get(parent["identifier"])
                hold = escalation_hold(blocked, parent, api.get(f"/issues/{blocked['id']}/comments"), git_st,
                                       marker, live_repair() if marker else None, escalators,
                                       rebases_used(stages))
                # A comment wakes the assignee even on a `blocked` task, so a stage
                # parked on its own agent can have that agent's run on it now; and a
                # relaunch leaves a Verify parked while its build is out, whose result
                # route_sentinels reads only while the Architect still holds it.
                if hold and still_parked(api, blocked) and not being_read(blocked, api.get("/live-runs") or []) \
                        and not (parked[0] == "verify" and build_pending(parent["identifier"], blocked)):
                    hold_escalation(api, agents, blocked, hold)
            if decision.kind in ("review", "rework") and branch in pr_heads:
                withdraw_ready_pr(api, project, prs, branch)
            if decision.kind in ("review", "rework"):
                # A clean rebase after a ruling is answered by the ruling's
                # decision, not by a reverify, and nothing else closes it.
                for finished in (c for _, c in stages if finished_rebase(c)):
                    api.set_status(
                        finished,
                        {"status": "done"},
                        f"Rebase landed: `merge-tree --write-tree origin/main HEAD` is clean at "
                        f"{git_st.head[:9]}, tree clean. A cancelled verify's rework decides what follows.",
                        f"rebase  {finished['identifier']}: close ({decision.reason})",
                    )
            if decision.kind == "review":
                create_review(api, agents, parent, git_st)
                start_publish(api, parent)
            elif decision.kind == "verify":
                mark_no_cargo(api, parent)
                # The stage this Verify answers: the Review that passed, or the
                # Verify that was closed without landing anything.
                after = unlanded_verify(stages) or max(
                    (c for c in children if stage_of(c) == "review"), key=lambda c: c["createdAt"])
                if decision.reason == PR_CONFLICT and not api.dry_run:
                    clear_landed_result(parent["identifier"])
                dispatch_now = take_capacity()
                launcher = self_launcher(parent["id"]) if dispatch_now else None
                created = create_verify(api, agents, parent, after, git_st, dispatch_now,
                                        launcher[0] if launcher else None)
                if launcher and created:
                    launch_verify(api, agents, created, launcher[1])
                else:
                    # A launch publishes the head itself (the cloud lane's push); two
                    # pushes of one branch at once would race each other's lease.
                    start_publish(api, parent)
            elif decision.kind == "rebase":
                if rebase_slots <= 0:
                    continue
                for finished in (c for _, c in stages if finished_rebase(c)):  # a `done` one needs nothing
                    api.set_status(
                        finished,
                        {"status": "done"},
                        f"Rebase finished, but `origin/main` has since moved on {decision.reason}; "
                        "a fresh rebase follows.",
                        f"rebase  {finished['identifier']}: close (main moved again)",
                    )
                create_rebase(api, agents, parent, stages, git_st)
                rebase_slots -= 1
                in_flight += 1
            elif decision.kind in ("reverify", "resume-review", "close-rebase"):
                rebase = unconsumed_rebase(stages)
                follow = {
                    "reverify": "The parent needs a fresh verify on the rebased head.",
                    "resume-review": "The review it held resumes on the rebased head.",
                    "close-rebase": "The open PR's head is this commit, so nothing further is needed here.",
                }[decision.kind]
                retire_superseded(api, agents, stages, rebase, resume=decision.kind == "resume-review")
                if rebase["status"] != "done":
                    api.set_status(
                        rebase,
                        {"status": "done"},
                        f"Rebase landed: `merge-tree --write-tree origin/main HEAD` is clean at "
                        f"{git_st.head[:9]}, tree clean. {follow}",
                        f"rebase  {rebase['identifier']}: close ({decision.reason})",
                    )
                if decision.kind == "reverify":
                    create_verify(api, agents, parent, rebase, git_st, take_capacity())
            elif decision.kind == "rework":
                verify = ruling_verify(stages)[0]
                if reworks.get(parent["id"]) == verify["id"]:
                    # Woken once for this ruling and came back with no commit.
                    hand_off(parent, handoff_signature(parent, children, git_st),
                             "verify cancelled for rework; the Worker's run committed nothing")
                    continue
                reworks[parent["id"]] = verify["id"]
                ruling = (latest_body(api, verify).splitlines() or ["(no comment)"])[0]
                # A wake fires on an assignee change: through null and back.
                # The comment must open with the server's REWORK_MARKER
                # (operator-notes.ts). That opening is what carries it into the
                # Worker's prompt, since the Worker cannot read comments, and
                # what tells the Worker to do this rework rather than the next
                # chain step.
                api.set_status(
                    parent, {"status": "todo", "assigneeAgentId": None},
                    f"Rework requested: {ruling}\n\n"
                    f"{verify['identifier']} was cancelled for this rework, with no Worker commit since.",
                    f"rework  {parent['identifier']}: verify {verify['identifier']} cancelled; wake the Worker",
                )
                api.write("PATCH", f"/issues/{parent['id']}", {"assigneeAgentId": agents["Worker"]},
                          f"  reassign {parent['identifier']} to the Worker")
            elif decision.kind == "handoff":
                hand_off(parent, handoff_signature(parent, children, git_st), decision.reason)
        partial = partial or judged.skipped

    # Each step is contained: a failed call ends that step, not the sweep.
    with skip_unreachable("collect-landings"):
        collect_landings(api)
    if pr_heads is not None:
        with skip_unreachable("close-landed-verifies"):
            close_landed_verifies(api, project, pr_heads)
    with skip_unreachable("close-superseded"):
        close_superseded(api)
    with skip_unreachable("requeue-base-red"):
        requeue_base_red(api.dry_run)
    # Before route_sentinels: a PR this puts in a group is no longer that step's to land.
    if prs is not None:
        with skip_unreachable("group-prs"):
            group_prs(api, agents, prs)
    with skip_unreachable("route-sentinels"):
        route_sentinels(api, agents, project)
    with skip_unreachable("file-main-repair"):
        file_main_repair(api, agents, project)
    if prs is not None:
        with skip_unreachable("merge-main-repairs"):
            merge_main_repairs(api, project, prs)
    # After route_sentinels: a sentinel it just routed is a wake it just sent, not a missed one.
    # It runs without the PR listing too: its wake and re-fire checks read no PR,
    # and it skips only the branch sweep when `branch_heads` is None.
    with skip_unreachable("facilitator-checks"):
        facilitator_checks(api, project, roster, branch_heads)
    with skip_unreachable("publish-roadmap"):
        publish_roadmap(api, agents, project)
    # Before release_holds: a hold on a cancelled duplicate reads as released, so it
    # must move to the surviving copy first or the waiting task is freed early.
    with skip_unreachable("dedupe") as deduped:
        dedupe_duplicates(api, project)
    with skip_unreachable("issue-links"):
        sweep_issue_links(api, project, agents)
    if prs is not None:
        with skip_unreachable("cancelled-prs"):
            cancelled_prs.sweep(api, project, prs)
    # Before promotion, so a task parked here is a candidate this same sweep.
    with skip_unreachable("park-stranded-todos"):
        park_stranded_todos(api, agents)
    with skip_unreachable("restore-worktrees"):
        restore_worktrees(api, project)
    released = promoted = judged = 0
    # A dedupe cut short may have left a hold on a duplicate it would have moved,
    # and releasing that hold frees its task early, so the release waits a sweep.
    # Without the PR listing an `until_pr` hold reads as unmet and a parent with an
    # open PR as still writing; both wait for a sweep that has the listing.
    if not deduped.skipped and pr_heads is not None:
        with skip_unreachable("release-holds"):
            released = release_holds(api, pr_heads, agents)
    if pr_heads is not None:
        with skip_unreachable("promote"):
            promoted, judged = promotion.promote(api, agents, project, pr_heads, RUN_START + PROMOTE_BUDGET_S)

    # What promote.py could not decide needs the Coordinator's judgment; ask only
    # when it left such candidates and a slot is still free for them. Unread
    # counts ask for no refill: a refill wake is a guess at free slots otherwise.
    refill = False
    backlog = 0
    with skip_unreachable("refill-check"):
        in_flight = len(api.issues(status="todo,in_progress", assigneeAgentId=agents["Worker"]))
        backlog = len(api.issues(status="backlog")) if (judged or promoted == 0) else 0
        refill_state = load_state("refill.json")
        refill = (
            slots > in_flight
            and backlog > 0
            and (released > 0 or time.time() - refill_state.get("at", 0) > REFILL_INTERVAL)
        )

    if handoff or refill:
        note = {
            "at": time.time(),
            "handoff": handoff,
            "refill": refill,
            "freeWorkerSlots": max(0, slots - in_flight),
            "backlog": backlog,
        }
        lines = [f"- {h['identifier']}: {h['reason']}" for h in handoff]
        print(("DRY " if api.dry_run else "") + f"wake    Coordinator: {len(handoff)} hand-off(s), refill={refill}")
        for line in lines:
            print("  " + line)
        if not api.dry_run:
            # Accumulate until the Coordinator takes the file (it renames it on
            # read), so two runs between its wakes cannot drop each other's entries.
            pending = {h["identifier"]: h for h in load_state(HANDOFF_FILE.name).get("handoff", [])}
            pending.update({h["identifier"]: h for h in handoff})
            note["handoff"] = list(pending.values())
            save_state(HANDOFF_FILE.name, note, False)
            # The file keeps the hand-offs if this wake gets no answer; the
            # Coordinator's next fire reads them.
            with skip_unreachable("coordinator-wake"):
                api.call(
                    "POST",
                    f"/agents/{agents['Coordinator']}/wakeup",
                    {"source": "automation", "triggerDetail": "callback", "reason": "dispatcher_handoff"},
                )
                if refill:
                    save_state("refill.json", {"at": time.time()}, False)
    # Forget tasks that left the hand-off set so a later return re-notifies. A
    # parent this sweep did not judge did not leave it: dropping its record would
    # re-send a hand-off the Coordinator already has.
    save_state("handoffs.json", {**handed, **seen} if partial else seen, api.dry_run)
    save_state("reworks.json", reworks, api.dry_run)


def close_landed_verifies(api: Api, project: Path, pr_heads: dict[str, str]) -> None:
    """Close every `in_review` Verify whose PR is open at its landed head, or merged.

    The Coordinator's §Landing closes the Verify for a PR it opens itself; this
    covers the PRs the Architect opens, which no other step ever closed.
    """
    verifies = [v for v in api.issues(status="in_review") if stage_of(v) == "verify" and v.get("parentId")]
    if not verifies:
        return
    merged = merged_pr_numbers(project)
    for verify in verifies:
        identifier = api.get(f"/issues/{verify['parentId']}")["identifier"]
        branch = f"task/{identifier}"
        why = verify_landed(verify, pr_heads.get(branch), merged.get(branch), landed_marker(identifier))
        if why:
            api.set_status(
                verify,
                {"status": "done"},
                f"Verify complete: {why} (`{branch}`).",
                f"verify  {verify['identifier']}: close ({why})",
            )


def route_sentinels(api: Api, agents: dict, project: Path) -> None:
    """Settle each newly readable verify sentinel, waking the Architect only when needed.

    A sentinel used to wake the Architect directly, and a model run read it.
    Over a day, 111 of those runs finished in under a minute: the result was one
    already handled, a superseded verdict, or a red already recorded as main's.
    Each sentinel is routed once, keyed on its value and mtime, so a repeated
    callback or the scheduled sweep never re-wakes the Architect for it.
    """
    state = load_state("sentinels.json")
    # The first sweep has no record of what the Architect already read. Waking it
    # for every sentinel on disk would be the burst of no-op runs this step exists
    # to remove, so the first sweep only records them.
    seeding = not state
    try:
        main_sha = git(project, "rev-parse", "origin/main").strip()
    except subprocess.SubprocessError:
        return
    markers = base_red_markers()
    by_task = {m.task: m for m in markers}
    owners = [agents["Architect"], *([agents["Dispatcher"]] if agents.get("Dispatcher") else [])]
    live = api.get("/live-runs") or []
    # A main-repair has no parent: it verifies its own `main`-rooted branch, so
    # its sentinel is keyed by its own identifier. A `blocked` Verify is read too:
    # a relaunch can leave it parked while the build is out, and nothing else
    # would ever read the result that build writes.
    verifies = [
        v for owner in owners for v in api.issues(status="in_review,blocked", assigneeAgentId=owner)
        if stage_of(v) == "verify" and (v.get("parentId") or is_main_repair(v))
    ]
    # Started after the loop, oldest result first: in listing order, a standing queue
    # gave every slot to newer tasks and a green build waited until it went stale.
    ready: list[tuple[float, dict, dict]] = []
    # Tended last: each costs a process census, a second or more under load. With eighty
    # builds out that is minutes, and a sweep killed at its timeout here had landed nothing.
    building: list[tuple[dict, str, bool]] = []
    for verify in verifies:
        with skip_item(f"sentinel {verify['identifier']}"):
            repair = not verify.get("parentId")
            parent_issue = None if repair else api.get(f"/issues/{verify['parentId']}")
            parent = verify["identifier"] if repair else parent_issue["identifier"]
            mark_no_cargo(api, parent_issue)  # one filed before the mark existed
            mine = verify.get("assigneeAgentId") == agents.get("Dispatcher")
            if not repair and landing_running(parent):
                # land.sh may remove the sentinel or start a build mid-run; nothing
                # here reads either until it has finished.
                print(f"sentinel {verify['identifier']}: land.sh is still running", flush=True)
                continue
            if group_mark(parent, "grouped").exists():
                continue  # its group's build is its build
            path = VERIFY_DIR / f"{parent}.exit"
            try:
                code, mtime = path.read_text().strip(), path.stat().st_mtime
            except OSError:
                if seeding:
                    continue
                if mine and not repair and group_mark(parent, "group-solo").exists() \
                        and not (VERIFY_DIR / f"{parent}.cloud.launched").exists():
                    if launch_budget_left():
                        launch_verify(api, agents, verify, parent_issue)
                    continue
                building.append((verify, parent, mine))
                continue  # no result yet: the build is out, or the Architect has not launched it
            key = f"{code}|{mtime}"
            if state.get(verify["identifier"]) == key:
                continue
            if code == "0" and group_mark(parent, "group-wait").exists():
                continue  # `main` moved under it: it is built again with others, not alone
            if verify["status"] == "blocked" and not result_after_park(verify, mtime):
                continue  # its block comment already answers this result
            if seeding:
                state[verify["identifier"]] = key
                continue
            if being_read(verify, live):
                # Not recorded: if that run parks the Verify without acting on the
                # result, the next sweep routes it.
                continue
            try:
                verdict = (VERIFY_DIR / f"{parent}.cloud.verdict").read_text()
            except OSError:
                verdict = ""
            landed = landed_marker(parent)
            try:
                verified_base = (VERIFY_DIR / f"{parent}.base").read_text().strip()
            except OSError:
                verified_base = ""
            strike_key = f"{verify['identifier']}#strike"
            # A main-repair's red is the break it was filed to fix, and the markers
            # it would match are the ones that filed it: never park it as base-red.
            action, why = route_sentinel(code, None if repair else by_task.get(parent), verdict, main_sha,
                                         [] if repair else [m for m in markers if m.task != parent],
                                         bool(landed and landed[1] >= mtime),
                                         verified_base, state.get(strike_key) == code)
            report_build(api, state, verify, parent_issue, parent, code, mtime, bool(verdict), verified_base, action, why)
            if repair and action == "fresh":
                # Rebuilding a repair rooted at an older `main` just verifies the old
                # break again; whether a later merge already fixed it is the Architect's call.
                action = "wake"
            if code == "0" and action in ("fresh", "wake") and not repair \
                    and not needs_architect(parent_issue) and not DEPENDENCY_BUMP.match(verify["title"]) \
                    and (verdict or local_landable(parent)):
                said = landing_handed_back(parent, verify)
                if said is None:
                    ready.append((mtime, verify, parent_issue))
                    continue  # not recorded: the next sweep reads the result
                action, why = "wake", f"{why}; land.sh handed it back ({said})"
            elif action in ("retry", "fresh"):
                if not launch_budget_left():
                    print(f"sentinel {verify['identifier']}: relaunch deferred to the next sweep (run time budget)", flush=True)
                    continue  # not recorded, so the next sweep routes it again
                relaunched = relaunch(api, verify, parent, action, why, express=priority_verify(parent_issue))
                if relaunched:
                    state[verify["identifier"]] = key
                    if action == "retry":
                        state[strike_key] = code
                    continue
                action, why = "wake", f"{why}; relaunch-verify.sh handed it back"
            if code not in INCONCLUSIVE:
                state.pop(strike_key, None)
            if action == "base-red":
                errors = sorted(error_locations(verdict_errors(verdict)))
                if not api.dry_run:
                    (VERIFY_DIR / f"{parent}.base-red").write_text(
                        "\n".join([main_sha, verify["identifier"], *(f"{e} (same failure as main's recorded break)" for e in errors)]) + "\n"
                    )
                # Parked on the Architect, not the Dispatcher: requeue-base-red.sh
                # re-dispatches by toggling the assignee, and assigning a `blocked`
                # task wakes no one, so this costs no run now.
                api.set_status(
                    verify, {"status": "blocked", **({"assigneeAgentId": agents["Architect"]} if mine else {})},
                    f"Red only on main's known break: the verify of {parent} fails at "
                    + ", ".join(f"`{e}`" for e in errors)
                    + f", the same locations other verifies already recorded against origin/main {main_sha[:9]}. "
                    "Recorded a base-red marker; the requeue re-dispatches this verify once main moves. "
                    "No model run was spent on it.",
                    f"sentinel {verify['identifier']}: base-red ({why})",
                )
            elif action == "wake" and verify["status"] == "blocked":
                rewake_parked(api, agents, verify, f"a verify result arrived after it was parked ({why})")
            elif action == "wake" and mine:
                hand_to_architect(api, agents, verify, f"its verify result needs a model ({why})")
            elif action == "wake":
                try:
                    api.write(
                        "POST", f"/agents/{agents['Architect']}/wakeup",
                        {"source": "automation", "triggerDetail": "callback", "reason": "verify-sentinel-ready",
                         "payload": {"issueIdentifier": verify["identifier"]}},
                        f"sentinel {verify['identifier']}: wake Architect ({why})",
                    )
                except urllib.error.HTTPError as exc:
                    # Not recorded: the next sweep retries, and the callback's own
                    # fallback still woke the Architect while this was refused.
                    print(f"sentinel {verify['identifier']}: wake refused ({exc.code}); left for the next sweep", flush=True)
                    continue
            else:
                print(f"sentinel {verify['identifier']}: settled ({why})", flush=True)
            state[verify["identifier"]] = key
    for _, verify, parent_issue in sorted(ready, key=lambda r: r[0]):
        with skip_item(f"sentinel {verify['identifier']}"):
            start_landing(api, verify, parent_issue)
    state.setdefault("_seeded", "1")
    save_state("sentinels.json", state, api.dry_run)
    for verify, parent, mine in building:
        with skip_item(f"sentinel {verify['identifier']}"):
            tend_launch(api, agents, verify, parent, held=mine)


def group_mark(parent: str, kind: str) -> Path:
    """group_prs.py's record on a task: `grouped`, `group-wait` or `group-solo`."""
    return VERIFY_DIR / f"{parent}.{kind}"


def groupable(parent: dict) -> bool:
    """Whether a task's build may be shared. A main-repair and a priority verify must not wait."""
    return os.environ.get("ARCHITECT_CLOUD_LANE") == "1" and not needs_architect(parent) and not priority_verify(parent)


def waits_for_group(parent: dict) -> bool:
    return groupable(parent) and not group_mark(parent["identifier"], "group-solo").exists()


def group_candidates(api: Api, agents: dict, prs: list[dict]) -> list[dict]:
    """The PRs whose next step is a build that none is out for: finished, reviewed, based on `main`."""
    by_branch = {pr["headRefName"]: pr for pr in prs if pr.get("baseRefName") == "main"}
    owners = {agents.get("Architect"), agents.get("Dispatcher")} - {None}
    out: dict[str, dict] = {}
    for verify in api.issues(status="in_review"):
        if stage_of(verify) != "verify" or not verify.get("parentId") or verify.get("hold") or verify.get("activeRun") \
                or verify.get("assigneeAgentId") not in owners or DEPENDENCY_BUMP.match(verify["title"]):
            continue
        with skip_item(f"group   {verify['identifier']}"):
            parent = api.get(f"/issues/{verify['parentId']}")
            task = parent["identifier"]
            pr = by_branch.get(f"task/{task}")
            if pr is None or not groupable(parent) or watcher_alive(task) or landing_running(task):
                continue
            try:
                code = (VERIFY_DIR / f"{task}.exit").read_text().strip()
            except OSError:
                code = ""
            # No result but a launch on record: its VM may have published, and the resume reads that.
            if code not in ("", "0") or (not code and (VERIFY_DIR / f"{task}.cloud.launched").exists()):
                continue
            out[task] = {"task": task, "pr": pr["number"], "head": pr["headRefOid"], "title": pr["title"]}
    return list(out.values())


def group_step_files() -> tuple[Path, Path, Path]:
    """The group step's pid, output and exit code (written last), like a landing's."""
    return tuple(VERIFY_DIR / f"groups.step.{ext}" for ext in ("pid", "out", "rc"))


def group_prs(api: Api, agents: dict, prs: list[dict]) -> None:
    """Report the last group step, and start the next one with this sweep's candidates.

    Detached: it pushes, starts cloud sessions and lands, which outlasts a sweep.
    """
    pid_f, out_f, rc_f = group_step_files()
    if rc_f.exists():
        for line in (out_f.read_text().splitlines() if out_f.exists() else []):
            print(line, flush=True)
        if not api.dry_run:
            for f in (pid_f, out_f, rc_f):
                f.unlink(missing_ok=True)
    if os.environ.get("ARCHITECT_CLOUD_LANE") != "1":
        return
    with contextlib.suppress(OSError, ValueError):
        if landing_alive(int(pid_f.read_text()), "group_prs.py"):
            return
    found = group_candidates(api, agents, prs)
    if api.dry_run:
        print(f"group   would start group_prs.py with {len(found)} candidate(s)", flush=True)
        return
    VERIFY_DIR.mkdir(parents=True, exist_ok=True)
    (VERIFY_DIR / ".group-candidates.json").write_text(json.dumps(found))
    proc = start_detached([sys.executable, str(HERE.parent / "architect" / "group_prs.py"), "step"], out_f, rc_f)
    pid_f.write_text(f"{proc.pid}\n")


def built_head(parent: str, cloud: bool) -> str | None:
    """The commit a build was of, from the lane's own record; None when it left none."""
    name = f"{parent}.cloud.launched-head" if cloud else f"{parent}.head"
    try:
        head = (VERIFY_DIR / name).read_text().strip()
    except OSError:
        return None
    return head if COMMIT_ID.fullmatch(head) else None


def report_build(api: Api, state: dict, verify: dict, parent_issue: dict | None, parent: str, code: str,
                 mtime: float, cloud: bool, base: str, action: str, why: str) -> None:
    """Record a build result on its task, so it can be read without this machine's files.

    The result file is still what this sweep routes on; the record is the same
    facts where the task page and another machine can see them. It is sent once
    per result and routing decision, and a failure to send costs nothing here:
    the next sweep that sees the result unrecorded sends it again.
    """
    reported_key = f"{verify['identifier']}#reported"
    reported = f"{code}|{mtime}|{action}"
    if state.get(reported_key) == reported or not code.isdigit():
        return
    body = {
        "exitCode": int(code),
        "lane": "cloud" if cloud else "local",
        "finishedAt": datetime.fromtimestamp(mtime, timezone.utc).isoformat().replace("+00:00", "Z"),
        "host": socket.gethostname(),
        "action": action,
        "note": why[:BUILD_NOTE_MAX],
    }
    if parent_issue is not None:
        body["stageIssueId"] = verify["id"]
    head = built_head(parent, cloud)
    if head:
        body["headSha"] = head
    if COMMIT_ID.fullmatch(base):
        body["baseSha"] = base
    task = verify["id"] if parent_issue is None else verify["parentId"]
    try:
        api.record_build(task, body, f"sentinel {verify['identifier']}: record exit {code} on {parent} ({action})")
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        print(f"sentinel {verify['identifier']}: build record not sent ({exc}); the next sweep retries", flush=True)
        return
    if not api.dry_run:
        state[reported_key] = reported


def needs_architect(parent: dict) -> str | None:
    """Why this parent's Verify goes straight to the Architect, or None.

    Main-repair verifies carry their own offload flags and scope rules, and a
    title Step 0 might refuse as review work is the Architect's to word.
    """
    labels = {l["name"] for l in parent.get("labels") or []}
    if "ci-failure" in labels or parent["title"].startswith("ci-fix:") \
            or "Main-repair:" in (parent.get("description") or ""):
        return "main-repair"
    if REVIEW_WORDS.search(parent["title"]):
        return "title reads as review work"
    return None


def launch_verify(api: Api, agents: dict, verify: dict, parent: dict) -> bool:
    """Run the first build of a Verify assigned to the Dispatcher; on any
    refusal hand it to the Architect, whose assignment wake is today's dispatch."""
    # A duplicate create returns the open Verify already there: launch only one
    # this Dispatcher holds, and never beside a build that is still out.
    if verify.get("assigneeAgentId") != agents.get("Dispatcher") or watcher_alive(parent["identifier"]):
        return False
    if waits_for_group(parent):
        if api.dry_run:
            print(f"verify  {verify['identifier']}: would wait for a group", flush=True)
        else:
            group_mark(parent["identifier"], "group-wait").touch()
            print(f"verify  {verify['identifier']}: waits to be built with others", flush=True)
        return True
    out = run_relaunch(verify, parent["identifier"], "launch", express=priority_verify(parent))
    if out is not None and out.returncode == 0:
        note = (out.stdout.strip().splitlines() or [""])[-1]
        where = "this machine is building it" if "launched locally" in note else \
            "the cloud lane holds it until it can pass" if "held: " in note else "the cloud lane is building it"
        try:
            api.write(
                "POST", f"/issues/{verify['id']}/comments",
                {"body": f"Launched by the Dispatcher, no model run: {where}. "
                         "The Verify stays assigned to the Dispatcher until a result needs the Architect."
                         f"\n\n`{note}`"},
                f"verify  {verify['identifier']}: launched",
            )
        except urllib.error.HTTPError as exc:
            print(f"verify  {verify['identifier']}: launch comment refused ({exc.code})", flush=True)
        return True
    said = "relaunch-verify.sh did not run" if out is None else \
        ((out.stdout.strip().splitlines() or [f"exit {out.returncode}"])[-1])
    hand_to_architect(api, agents, verify, f"the Dispatcher could not launch it (`{said}`)")
    return False


def being_read(verify: dict, live_runs: list[dict]) -> bool:
    """Whether a live run is on this Verify now.

    `executionRunId` alone is not evidence: it outlives its run, and reading its
    presence as "a run is reading the result" recorded results nobody ever read.
    """
    return bool(
        verify.get("activeRun")
        or any(r.get("issueId") == verify["id"] or r["id"] == verify.get("executionRunId") for r in live_runs)
    )


def result_after_park(verify: dict, mtime: float) -> bool:
    """Whether a `blocked` Verify's sentinel was written after it was last touched."""
    return mtime > iso_ts(verify["updatedAt"])


def rewake_parked(api: Api, agents: dict, verify: dict, why: str) -> None:
    """Return a parked Verify to the Architect. A wake fires on an assignee change."""
    api.set_status(
        verify, {"status": "in_review", "assigneeAgentId": None},
        f"Handing to the Architect: {why}.",
        f"verify  {verify['identifier']}: unpark",
    )
    api.write("PATCH", f"/issues/{verify['id']}", {"assigneeAgentId": agents["Architect"]},
              f"  reassign {verify['identifier']} to the Architect")


def hand_to_architect(api: Api, agents: dict, verify: dict, why: str) -> None:
    """Assign a Dispatcher-held Verify to the Architect; the change is the wake."""
    api.set_status(
        verify, {"status": "in_review", "assigneeAgentId": agents["Architect"]},
        f"Handing to the Architect: {why}.",
        f"verify  {verify['identifier']}: hand to Architect",
    )


def local_build_alive(parent: str) -> bool:
    """Whether this task's local verify chain is running (verify-census.sh)."""
    try:
        return subprocess.run(
            [str(HERE.parent / "architect" / "verify-census.sh"), parent],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def watcher_alive(parent: str) -> bool:
    """Whether `{parent}.pid` names a live cloud-verify process (INSTRUCTIONS §dead watcher)."""
    try:
        pid = (VERIFY_DIR / f"{parent}.pid").read_text().strip()
        return b"cloud-verify" in Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False


def priority_verify(parent: dict | None) -> bool:
    """Whether the task qualifies for the express lane on a first launch or retry.

    Qualifier 2 of the Architect's CARGO_SEM_PRIORITY rule; qualifier 1
    (main-repair) never reaches a Dispatcher launch, and a freshness re-verify
    (qualifier 3) is express inside relaunch-verify.sh itself.
    """
    return bool(parent) and "Priority-verify:" in (parent.get("description") or "")


def run_relaunch(verify: dict, parent: str, mode: str, express: bool = False) -> subprocess.CompletedProcess | None:
    env = {k: v for k, v in os.environ.items() if k != "RELAUNCH_EXPRESS"}
    if express:
        env["RELAUNCH_EXPRESS"] = "1"
    try:
        return subprocess.run(
            ["bash", str(HERE.parent / "architect" / "relaunch-verify.sh"), parent, verify["identifier"], mode],
            capture_output=True, text=True, timeout=900, env=env,
        )
    except subprocess.SubprocessError as exc:
        print(f"verify  {verify['identifier']}: relaunch-verify.sh {mode} failed to run ({exc})", flush=True)
        return None


def relaunch(api: Api, verify: dict, parent: str, mode: str, why: str, express: bool = False) -> bool:
    """Run `relaunch-verify.sh`; True when the verify went back out with no model.

    Anything else (it lands, it conflicts, the lane refused) returns False and
    the caller wakes the Architect, so a failure here costs what it always did.
    """
    mode = "retry" if mode == "retry" else "fresh"
    if api.dry_run:
        print(f"sentinel {verify['identifier']}: would relaunch ({mode}: {why})", flush=True)
        return True
    out = run_relaunch(verify, parent, mode, express=express)
    if out is None:
        return False
    said = (out.stdout.strip().splitlines() or [""])[-1]
    print(f"sentinel {verify['identifier']}: {said or f'relaunch exit {out.returncode}'}", flush=True)
    if out.returncode != 0:
        return False
    # The Verify is in_review, so this comment wakes no one; it is the record a
    # later reader needs of why a new build is out with no Architect run.
    try:
        api.write(
            "POST", f"/issues/{verify['id']}/comments",
            {"body": f"Relaunched by the Dispatcher, no model run: {why}.\n\n`{said}`"},
            f"sentinel {verify['identifier']}: relaunch comment",
        )
    except urllib.error.HTTPError as exc:
        print(f"sentinel {verify['identifier']}: relaunch comment refused ({exc.code})", flush=True)
    return True  # the build is out either way; waking now would launch a second one


DEPENDENCY_BUMP = re.compile(r"^Verify: dependency bump\b")
#: land.sh runs the landing gate, several minutes under build load, so it runs
#: detached rather than inside a sweep the server kills at 600 s: a gate that
#: outran a sweep's timeout was killed before its push, every sweep, and the
#: green landings queued behind it waited on it. Each landing runs its own
#: verify, so only this many run at once on the shared box. Two was too few:
#: a gate takes 10-20 minutes, and fifteen green verifies queued behind two
#: landings for hours while their PRs sat as drafts. Four keeps that queue
#: short without running a gate per core beside the builds.
LAND_MAX_RUNNING = int(os.environ.get("DISPATCH_LAND_MAX_RUNNING", "4"))
#: A land.sh still running this long after it last waited for a gate slot is hung, not
#: slow; it is killed and the next sweep starts the landing again. Four landings share
#: one slot, so the wait alone can outlast this, and counting it killed most of them.
LAND_STALE_S = int(os.environ.get("DISPATCH_LAND_STALE_S", "1800"))


def landing_files(parent: str) -> tuple[Path, Path, Path]:
    """`{parent}.land.pid` ("<pid> <verify id> <verify identifier>"), `.land.out`, `.land.rc` (written last)."""
    return tuple(VERIFY_DIR / f"{parent}.land.{ext}" for ext in ("pid", "out", "rc"))


def landing_stamp(parent: str) -> Path:
    """Touched by `verify-sem.sh` for as long as this landing is queued for a slot."""
    return VERIFY_DIR / f"{parent}.land.wait"


def clear_landing(parent: str) -> None:
    for f in (*landing_files(parent), landing_stamp(parent)):
        f.unlink(missing_ok=True)


def landing_pid(parent: str) -> tuple[int, str, str] | None:
    try:
        pid, verify_id, identifier = landing_files(parent)[0].read_text().split()
        return int(pid), verify_id, identifier
    except (OSError, ValueError):
        return None


def last_moved(*files: Path) -> float:
    """The newest mtime among `files`; 0 when none exists."""
    return max((f.stat().st_mtime for f in files if f.exists()), default=0.0)


def landing_alive(pid: int, script: str = "land.sh") -> bool:
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        if cmdline:
            return script.encode() in cmdline
        # Empty while the process is still in exec, as one started a moment ago can be,
        # and for a zombie. Only the zombie is dead.
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


def landing_result(parent: str) -> tuple[str, str, int, str] | None:
    """(verify id, verify identifier, exit code, last line) of a finished land.sh, else None."""
    pid_f, out_f, rc_f = landing_files(parent)
    rec = landing_pid(parent)
    try:
        rc = int(rc_f.read_text().strip())
    except (OSError, ValueError):
        return None
    if rec is None:
        return None
    try:
        lines = out_f.read_text().strip().splitlines()
    except OSError:
        lines = []
    return rec[1], rec[2], rc, (lines or [f"land.sh exit {rc}"])[-1]


def landing_running(parent: str) -> bool:
    """A started land.sh with no result yet. A dead or hung one is cleared so the next sweep restarts it."""
    rec = landing_pid(parent)
    if rec is None or landing_files(parent)[2].exists():
        return False
    if not landing_alive(rec[0]):
        print(f"sentinel {rec[2]}: land.sh died without a result; landing again", flush=True)
        clear_landing(parent)
        return False
    if time.time() - last_moved(landing_files(parent)[0], landing_stamp(parent)) > LAND_STALE_S:
        try:
            os.killpg(rec[0], 9)
        except OSError:
            pass
        print(f"sentinel {rec[2]}: land.sh ran past {LAND_STALE_S}s holding a slot; killed, landing again next sweep", flush=True)
        clear_landing(parent)
    return True


def collect_landings(api: Api) -> None:
    """Report every finished landing that left nothing for a model, before its PR closes the Verify.

    A refusal (exit 1) stays on disk: its Verify is still in review, and
    route_sentinels wakes the Architect for it with land.sh's reason.
    """
    for rc_f in sorted(VERIFY_DIR.glob("*.land.rc")):
        parent = rc_f.name[: -len(".land.rc")]
        result = landing_result(parent)
        if result is None:
            clear_landing(parent)  # a result with no record of what it was for
            continue
        verify_id, identifier, rc, said = result
        if rc not in (0, 2):
            continue
        print(f"sentinel {identifier}: {said}", flush=True)
        what = "Landed" if rc == 0 else "Relaunched"
        try:
            api.write(
                "POST", f"/issues/{verify_id}/comments",
                {"body": f"{what} by the Dispatcher, no model run (`land.sh`).\n\n`{said}`"},
                f"sentinel {identifier}: land comment",
            )
        except urllib.error.HTTPError as exc:
            print(f"sentinel {identifier}: land comment refused ({exc.code})", flush=True)
        if not api.dry_run:
            clear_landing(parent)


def landing_handed_back(parent: str, verify: dict) -> str | None:
    """land.sh's reason when it refused this Verify's landing (clearing it), else None."""
    result = landing_result(parent)
    if result is None:
        return None
    clear_landing(parent)
    if result[0] != verify["id"] or result[2] in (0, 2):
        return None  # another Verify's landing, or one collect_landings already reported
    print(f"sentinel {verify['identifier']}: {result[3]}", flush=True)
    return result[3]


def local_landable(parent: str) -> bool:
    """A green local build with no Architect commit, which land.sh lands like a cloud verify.

    The rule lives in `local-landable.sh`, which land.sh also runs, so the two
    cannot disagree about which builds skip the model.
    """
    try:
        return subprocess.run(
            [str(HERE.parent / "architect" / "local-landable.sh"), parent],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def withdraw_ready_pr(api: Api, project: Path, prs: list[dict], branch: str) -> None:
    """Turn a ruled-against task's ready PR back into a draft.

    Its head still carries the green `pipeline/verify` of the work the ruling
    sent back, so left ready it is mergeable as is. The next green verify marks
    it ready again. Only the task's own PR: a train PR carries other tasks too,
    so it is named for the operator rather than withdrawn.
    """
    own = [pr for pr in ready_prs(prs) if pr["headRefName"] == branch]
    if not own:
        print(f"draft   {branch}: its ready PR is a train PR; left ready for the operator", flush=True)
        return
    number = own[0]["number"]
    if api.dry_run:
        print(f"DRY draft   {branch}: PR #{number} back to draft (a ruling sent it back)", flush=True)
        return
    try:
        subprocess.run(["gh", "pr", "ready", str(number), "--undo"], cwd=project, check=True,
                       capture_output=True, text=True, timeout=60)
        print(f"draft   {branch}: PR #{number} back to draft (a ruling sent it back)", flush=True)
    except subprocess.SubprocessError as exc:
        # The decision stands without it; the next sweep finds the PR still ready and tries again.
        print(f"draft   {branch}: PR #{number} still ready: {subprocess_words(exc)}", flush=True)


def start_publish(api: Api, parent: dict) -> None:
    """Push the task branch and open its draft PR, detached (`architect/publish-draft.sh`).

    Run when a stage hands the work on, so the change is readable on GitHub
    from the Worker's last commit rather than from the build's launch. Best
    effort: the script never fails, and its last line is in `<task>.publish.log`.
    """
    identifier = parent["identifier"]
    if api.dry_run:
        print(f"publish {identifier}: would push the branch and open its draft", flush=True)
        return
    pid_f = VERIFY_DIR / f"{identifier}.publish.pid"
    try:
        pid = int(pid_f.read_text())
        if b"publish-draft" in Path(f"/proc/{pid}/cmdline").read_bytes():
            return  # the last one is still running; the next stage publishes again
    except (OSError, ValueError):
        pass
    VERIFY_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with open(VERIFY_DIR / f"{identifier}.publish.log", "w") as log:
            proc = subprocess.Popen(
                [str(HERE.parent / "architect" / "publish-draft.sh"), identifier],
                env={**os.environ, "PAPERCLIP_PROJECT": project_root()},
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True,  # outlives the sweep
            )
    except OSError as exc:
        print(f"publish {identifier}: publish-draft.sh did not start ({exc})", flush=True)
        return
    pid_f.write_text(str(proc.pid))
    print(f"publish {identifier}: started publish-draft.sh (pid {proc.pid})", flush=True)


def start_detached(cmd: list[str], out: Path, rc: Path, cwd: Path | None = None, **env: str) -> subprocess.Popen:
    """Run `cmd` past the end of this sweep: its output in `out`, then its exit code in `rc`."""
    # The rc is written through a rename so a sweep never reads half of it.
    script = '"$0" "$@" > "$OUT" 2>&1; echo $? > "$RC.tmp" && mv "$RC.tmp" "$RC"'
    return subprocess.Popen(
        ["bash", "-c", script, *cmd], cwd=cwd, env={**os.environ, "OUT": str(out), "RC": str(rc), **env},
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,  # outlives the sweep, and a stale kill reaches its whole tree
    )


def start_landing(api: Api, verify: dict, parent: dict) -> bool:
    """Start `land.sh` detached on a green verify; False when it was not started."""
    running = sum(1 for f in VERIFY_DIR.glob("*.land.pid") if landing_running(f.name[: -len(".land.pid")]))
    if running >= LAND_MAX_RUNNING:
        print(f"sentinel {verify['identifier']}: landing deferred, {running} already running", flush=True)
        return False
    if api.dry_run:
        print(f"sentinel {verify['identifier']}: would start land.sh", flush=True)
        return False
    pid_f, out_f, rc_f = landing_files(parent["identifier"])
    clear_landing(parent["identifier"])
    try:
        proc = start_detached(
            [str(HERE.parent / "architect" / "land.sh"), parent["identifier"], verify["identifier"], parent["title"]],
            out_f, rc_f, VERIFY_SEM_STAMP=str(landing_stamp(parent["identifier"])))
    except OSError as exc:
        print(f"sentinel {verify['identifier']}: land.sh did not start ({exc})", flush=True)
        return False
    pid_f.write_text(f"{proc.pid} {verify['id']} {verify['identifier']}\n")
    print(f"sentinel {verify['identifier']}: started land.sh (pid {proc.pid})", flush=True)
    return True


def tend_launch(api: Api, agents: dict, verify: dict, parent: str, held: bool = True) -> None:
    """A Verify with no result yet: its build must still be out.

    `held` is a Verify the Dispatcher holds. One the Architect holds gets only the
    dead-watcher resume, the same mechanical step its own state machine takes, and
    nothing that reassigns it. The Architect takes that step only when woken, and a
    watcher that dies sends no wake: a reboot killed every watcher at once, their VMs
    published green verdicts, and those sat unread on origin for hours, a main-repair
    among them, until someone resumed them by hand.

    A live local build is left to finish: its chain writes the sentinel even when
    signalled. A recorded cloud launch whose watcher died is resumed, exactly as
    the Architect's state machine does, never offloaded again (that would start a
    second VM). Neither on record means the launch never completed, or a local
    build died without a sentinel; the Architect takes it from Step 0. A cloud
    launch under ten minutes old is left alone while its watcher writes its pid,
    and a local one under two minutes old (its log) while its chain starts.
    """
    if group_mark(parent, "group-wait").exists():
        return  # nothing is out: group_prs.py builds it in a group, or hands it back
    log = VERIFY_DIR / f"{parent}.log"
    if watcher_alive(parent):  # first: one file read, where the census below lists every process
        return  # building, or held at launch-gate.sh with no launch recorded yet
    if local_build_alive(parent) or (log.exists() and time.time() - log.stat().st_mtime < 120):
        return  # a fresh log is a local launch the census may not see yet
    launched = VERIFY_DIR / f"{parent}.cloud.launched"
    if not launched.exists():
        if held:
            hand_to_architect(api, agents, verify, "no live local build and no cloud launch is recorded for it")
        return
    if time.time() - launched.stat().st_mtime < 600:
        return
    if api.dry_run:
        print(f"verify  {verify['identifier']}: would resume its dead cloud watcher", flush=True)
        return
    wt = Path(project_root()) / ".paperclip" / "worktrees" / parent
    try:
        out = subprocess.run(
            [str(HERE.parent / "architect" / "cloud-verify.sh"), "resume", parent, verify["identifier"]],
            cwd=wt, capture_output=True, text=True, timeout=300,
        )
        resumed = out.returncode == 0
    except (subprocess.SubprocessError, OSError):
        resumed = False
    if resumed:
        print(f"verify  {verify['identifier']}: resumed its dead cloud watcher", flush=True)
    elif held:
        hand_to_architect(api, agents, verify, "its cloud watcher died and `cloud-verify.sh resume` failed")
    else:
        # Exit 4 dropped the launch record, so the next sweep leaves it alone; the
        # Architect offloads afresh on its next wake, as its state machine says.
        print(f"verify  {verify['identifier']}: resume of its dead cloud watcher did not take", flush=True)


def requeue_base_red(dry_run: bool) -> None:
    """Re-dispatch verifies whose base-red `main` has moved on.

    The Coordinator also runs this, but only when a fire reaches that step; a
    fixed `main` then waited on the next full sweep while every verify it
    stranded sat `blocked`. The Dispatcher runs on every stage
    completion, so the requeue follows the merge that fixed `main`.
    """
    script = HERE.parent / "architect" / "requeue-base-red.sh"
    out = subprocess.run(
        ["bash", str(script), *(["--dry-run"] if dry_run else [])],
        capture_output=True, text=True, timeout=300,
    )
    for line in out.stdout.splitlines():
        if "unchanged" not in line:
            print(f"basered {line}", flush=True)


MAIN_REPAIR_TITLE = re.compile(r"^ci-fix: [0-9a-f]{7,40} — main is red\b")


def is_main_repair(issue: dict) -> bool:
    return bool(MAIN_REPAIR_TITLE.match(issue.get("title") or ""))


def existing_main_repair(issues: list[dict], short: str,
                         same_code: Callable[[str], bool] = lambda sha: False) -> dict | None:
    """The main-repair that makes filing another one a duplicate, or None.

    Deduping by sha alone filed a new repair on every merge while `main` stayed
    red, since each merge moves the sha and the markers still agree: thirty for
    one breakage at once. Any live repair is the repair for current `main`; one
    that is `blocked` is waiting on the operator and only covers its own sha, or a
    `main` with the same code (`same_code`), so a stale escalation cannot silence a
    later break and a roadmap merge does not file the same one again.
    """
    for issue in issues:
        if not is_main_repair(issue):
            continue
        if issue["status"] in OPEN - {"blocked"}:
            return issue
        if issue["status"] == "cancelled":
            continue
        if short in issue["title"]:
            return issue
        if issue["status"] == "blocked" and same_code(issue["title"].split()[1]):
            return issue
    return None


MAIN_REPAIR_LINE = re.compile(r"(?m)^Main-repair:")


def planned_main_repairs(api: Api) -> list[dict]:
    """Open main-repairs filed as work rather than by this sweep, newest last.

    The Planner files a red `main` reported as an issue as an ordinary task whose
    body carries a `Main-repair:` line, under a `§N` title this sweep's `ci-fix:`
    pattern does not match. Read by title alone, such a repair was invisible:
    two minutes after the Planner filed one, the escalations it would fix filed a
    second `ci-fix:` for the same break, and the two repairs raced to the same
    files until the loser conflicted. Search reaches bodies and comments, so each
    hit's own body is read to confirm the line; a stage copies its parent's line
    and is not a repair of its own.
    """
    found = []
    for issue in api.issues(q="Main-repair%3A", status=",".join(sorted(OPEN))):
        if is_main_repair(issue) or stage_of(issue) or issue.get("status") not in OPEN:
            continue
        if MAIN_REPAIR_LINE.search(api.get(f"/issues/{issue['id']}").get("description") or ""):
            found.append(issue)
    return sorted(found, key=lambda i: i["createdAt"])


TASK_HEAD = re.compile(r"^task/([A-Z][A-Z0-9]*-\d+)$")


def main_repair_candidates(prs: list[dict]) -> list[tuple[dict, str]]:
    """(PR, task identifier) for each mergeable `task/*` PR, draft or ready, that reads as a main-repair.

    The PR's title and body are copied from its task (`open-draft.sh`, `land.sh`),
    so they narrow the field without an issue read per open PR; the task itself
    is still read before anything merges. A draft counts: it opens when the
    repair's Worker stage ends or its verify launches, which is when it is done.
    """
    out = []
    for pr in prs:
        m = TASK_HEAD.match(pr.get("headRefName") or "")
        if not m or pr.get("mergeable") != "MERGEABLE":
            continue
        if (pr.get("title") or "").startswith("ci-fix:") or "Main-repair:" in (pr.get("body") or ""):
            out.append((pr, m.group(1)))
    return out


def repair_merge_files(identifier: str) -> tuple[Path, Path, Path, Path]:
    """`{task}.merge.pid` ("<pid> <issue id> <head>"), `.out`, `.rc` (written last), `.wait` (slot queue stamp)."""
    return tuple(VERIFY_DIR / f"{identifier}.merge.{ext}" for ext in ("pid", "out", "rc", "wait"))


def clear_repair_merge(identifier: str) -> None:
    for f in repair_merge_files(identifier):
        f.unlink(missing_ok=True)


def repair_merge_running(identifier: str) -> bool:
    """A started op-merge.sh with no result yet. A dead or hung one is cleared, and merged again."""
    pid_f, _, _, stamp = repair_merge_files(identifier)
    try:
        pid = int(pid_f.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return False
    alive = landing_alive(pid, "op-merge.sh")
    if alive and time.time() - last_moved(pid_f, stamp) <= LAND_STALE_S:
        return True
    if alive:
        with contextlib.suppress(OSError):
            os.killpg(pid, 9)
    print(f"merge   {identifier}: op-merge.sh {'hung; killed' if alive else 'died without a result'}", flush=True)
    clear_repair_merge(identifier)
    return False


def collect_repair_merges(api: Api) -> set[str]:
    """Report every finished main-repair merge; the tasks it merged. A merged PR is off the open listing, so its files are read instead."""
    merged = set()
    for rc_f in sorted(VERIFY_DIR.glob("*.merge.rc")):
        identifier = rc_f.name[: -len(".merge.rc")]
        with skip_item(f"merge   {identifier}"):
            pid_f, out_f, _, _ = repair_merge_files(identifier)
            try:
                rc = int(rc_f.read_text().strip())
                _, issue_id, sha = pid_f.read_text().split()
                said = (out_f.read_text().strip().splitlines() or [f"op-merge.sh exit {rc}"])[-1]
            except (OSError, ValueError):
                clear_repair_merge(identifier)  # a result with no record of what it was for
                continue
            print(f"merge   {identifier}: {said}", flush=True)
            if api.dry_run:
                continue
            clear_repair_merge(identifier)
            if rc == 0:
                merged.add(identifier)
                api.write(
                    "POST", f"/issues/{issue_id}/comments",
                    {"body": f"Merged by the Dispatcher: main-repair at `{sha[:9]}`, merged as soon as it "
                             f"was pushed rather than after its verify (`op-merge.sh`).\n\n`{said}`"},
                    f"  comment on {identifier}",
                )
    return merged


def merge_main_repairs(api: Api, project: Path, prs: list[dict]) -> None:
    """Merge every open main-repair PR as soon as it is pushed, before its verify.

    A red `main` gates every verify and every merge in the repo. Waiting for the
    repair's own green build held it hours past the commit that fixed it, while
    every verify that synced onto `main` failed on the same break. A repair can
    only cost a `main` that is already red, so it merges as soon as its PR is
    open. The merge goes through `op-merge.sh`, the one merge gate, which runs
    the checks that need no cargo (clean merge, no suppression, no deleted file,
    the landing gate), marks a draft ready, merges the exact head
    (`--match-head-commit`) and reaps the build nobody will read. A head it
    refused is not re-gated until it changes, so calling it every sweep is cheap.

    It runs detached, and a later sweep reports it: its gate can outlast the sweep's own
    timeout, and run inline it took every step after it down, sweep after sweep.
    """
    merged = collect_repair_merges(api)
    for pr, identifier in main_repair_candidates(prs):
        if identifier in merged:
            continue  # `prs` was listed before it merged
        # Per PR: a status read or a merge that fails costs that PR. A merge that
        # timed out may still have landed; the next sweep's PR listing says which.
        with skip_item(f"merge   #{pr['number']}"):
            issue = api.get(f"/issues/{identifier}")
            if not issue or issue.get("status") in ("done", "cancelled") or needs_architect(issue) != "main-repair":
                continue
            if repair_merge_running(identifier):
                print(f"merge   #{pr['number']} {identifier}: op-merge.sh is still running", flush=True)
                continue
            sha = pr["headRefOid"]
            what = f"merge   #{pr['number']} {identifier}: main-repair at {sha[:9]}, before its verify"
            print(("DRY " if api.dry_run else "") + what, flush=True)
            if api.dry_run:
                continue
            pid_f, out_f, rc_f, stamp = repair_merge_files(identifier)
            VERIFY_DIR.mkdir(parents=True, exist_ok=True)
            # A gate pool of its own: a red `main` holds up everything queued in the others.
            proc = start_detached(
                [str(HERE.parent / "architect" / "op-merge.sh"), str(pr["number"])], out_f, rc_f, cwd=project,
                PAPERCLIP_PROJECT=str(project), ARCHITECT_CLOUD_LANE=lane_flag(),
                VERIFY_SEM_STAMP=str(stamp), VERIFY_SEM_SLOTS="1",
                VERIFY_SEM_DIR=f"/tmp/verify-sem-{os.getuid()}-repair")
            pid_f.write_text(f"{proc.pid} {issue['id']} {sha}\n")


def same_code(project: Path, old: str, new: str) -> bool:
    """Whether nothing a build reads changed between two commits; False when either is unknown.

    The same paths `launch-gate.sh` leaves out of `moved`.
    """
    try:
        git(project, "diff", "--quiet", old, new, "--", ".", ":(exclude)docs", ":(exclude,glob)**/*.md")
    except subprocess.SubprocessError:
        return False
    return True


def held_as_red(project: Path, main_sha: str) -> bool:
    """Whether `launch-gate.sh` holds `main` as red since a commit `main_sha` contains."""
    try:
        red = (VERIFY_DIR / ".main-red").read_text().strip()
        git(project, "merge-base", "--is-ancestor", red, main_sha)
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(red)


def file_main_repair(api: Api, agents: dict, project: Path) -> None:
    """File one `ci-fix:` task when verifies agree that the same `main` is red.

    Each Architect that hits breakage already on `main` records a base-red marker
    and escalates; nothing else acts on that until the nightly Tester, so a
    break found within minutes waited for an operator to read the escalations.
    The task follows the Coordinator's `ci-fix` intake shape (title, label,
    `main`-rooted worktree, `## Compile errors`, Architect assignee) so its
    dedupe by commit sha and the Architect's main-repair scope both apply.
    """
    try:
        main_sha = git(project, "rev-parse", "origin/main").strip()
    except subprocess.SubprocessError:
        return
    unchanged = functools.cache(lambda sha: same_code(project, sha, main_sha))
    due = main_repair_due(base_red_markers(), main_sha, held_as_red(project, main_sha), unchanged)
    if not due:
        return
    short = main_sha[:9]
    if existing_main_repair(api.issues(q="main%20is%20red"), short, unchanged):
        return
    # A planned repair carries no sha, so a blocked one is not known to cover this break.
    if any(i["status"] != "blocked" for i in planned_main_repairs(api)):
        return
    title = f"ci-fix: {short} — main is red ({escalated_on_it(due)})"
    labels = {l["name"]: l["id"] for l in api.get("/labels")}
    created = api.write(
        "POST",
        "/issues",
        {
            "title": title,
            "description": main_repair_body(due, main_sha, "(allocating)", "(allocating)"),
            "status": "backlog",
            "priority": "critical",
            "labelIds": [labels[n] for n in ("ci-failure", "needs-build") if n in labels],
        },
        f"repair  main {short}: file ci-fix ({len(due)} base-red verifies)",
    )
    if not created:
        return
    identifier = created["identifier"]
    wt, branch = worktree_lines(identifier)
    try:
        git(project, "worktree", "add", wt, "-b", branch, main_sha)
        ok = git(project / wt, "branch", "--show-current").strip() == branch
    except subprocess.SubprocessError:
        ok = False
    if not ok:
        api.hold(
            created, "worktree", f"repair  {identifier}: worktree allocation failed",
            note=f"the Dispatcher could not branch `{branch}` from origin/main {short}. "
            "Allocate it and assign the Architect.",
        )
        return
    api.write(
        "PATCH", f"/issues/{created['id']}",
        {"description": main_repair_body(due, main_sha, wt, branch), "status": "todo"},
        f"repair  {identifier}: worktree {wt}",
    )
    api.write(
        "PATCH", f"/issues/{created['id']}",
        {"assigneeAgentId": agents["Architect"]},
        f"repair  {identifier}: assign Architect",
    )


def close_superseded(api: Api) -> None:
    """Close each Verify, and its parent, whose branch the cloud lane found superseded.

    The Architect has no API, so without this a confirmed supersession sat
    `blocked` until an operator cancelled it. The parent closes `done` with a
    `PR-EVIDENCE: superseded-on-main` line, the form the Coordinator's PR-evidence
    audit accepts. The branch is kept: the comment records its disposition as
    Abandoned with the tip, and deleting it stays with §Worktree teardown.
    """
    verifies = [
        v for status in ("in_review", "blocked") for v in api.issues(status=status)
        if stage_of(v) == "verify" and v.get("parentId")
    ]
    for verify in verifies:
        parent = api.get(f"/issues/{verify['parentId']}")
        evidence = superseded_evidence(verify, superseded_marker(parent["identifier"]))
        if not evidence or parent["status"] not in OPEN:
            continue
        lines = evidence.splitlines()
        sha_line = lines[0].removeprefix("superseded-by: ")
        branch = f"task/{parent['identifier']}"
        remote = subprocess.run(
            ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
            cwd=project_root(), capture_output=True, text=True, timeout=60,
        )
        # A failed ls-remote prints nothing too; the closing record must not call that "not on origin".
        tip = (remote.stdout.split("\t")[0][:12] or "not on origin") if remote.returncode == 0 else "unread"
        detail = "\n".join(lines[1:])
        api.set_status(
            verify,
            {"status": "done"},
            f"Verify complete: superseded by main ({sha_line}). Closing the parent.",
            f"verify  {verify['identifier']}: close (superseded by {sha_line[:9]})",
        )
        for sibling in api.issues(parentId=parent["id"]):
            if sibling["id"] != verify["id"] and stage_of(sibling) and sibling["status"] in OPEN:
                api.set_status(
                    sibling,
                    {"status": "cancelled"},
                    f"Cancelled: {parent['identifier']} is superseded by main ({sha_line}).",
                    f"cancel  {sibling['identifier']}: parent superseded",
                )
        api.set_status(
            parent,
            {"status": "done"},
            f"PR-EVIDENCE: superseded-on-main {sha_line}\n\n"
            f"The cloud resolve verify found `origin/main` already doing this task's work, and "
            f"`cloud-verify.sh` confirmed the commit is on main and changes the task's own files.\n\n"
            f"{detail}\n\n"
            f"Branch disposition: **Abandoned** — superseded. `{branch}` tip `{tip}` is kept on origin.",
            f"close   {parent['identifier']}: superseded by {sha_line[:9]}",
        )


def verify_quiet_since(api: Api):
    """`quiet_since` for facilitator.missed_wakes: when a Verify last did anything off the board.

    None while its build, cloud watcher or landing is still running, or while its
    sentinel waits for route_sentinels; otherwise the sentinel's time, since routing it
    is the wake that may have been missed. Other stages have no off-board work.

    A parent (no stage) the Architect holds with no `Verify:` keys its build on its
    own identifier. route_sentinels routes only Verifies, so its sentinel is never
    marked routed: the sentinel's time is used as it stands, or the parent would
    wait on a routing that never comes.
    """
    routed = load_state("sentinels.json")
    parents: dict[str, str] = {}

    def quiet_since(issue: dict) -> float | None:
        stage = stage_of(issue)
        if stage is None:
            return build_quiet_since(issue["identifier"], None) if issue["status"] == "in_review" else 0.0
        if stage != "verify":
            return 0.0
        if issue.get("parentId"):
            if issue["parentId"] not in parents:
                parents[issue["parentId"]] = api.get(f"/issues/{issue['parentId']}")["identifier"]
            parent = parents[issue["parentId"]]
        elif is_main_repair(issue):
            parent = issue["identifier"]
        else:
            return 0.0
        return build_quiet_since(parent, issue["identifier"])

    def build_quiet_since(parent: str, routed_as: str | None) -> float | None:
        rec = landing_pid(parent)
        if rec and landing_alive(rec[0]):
            return None
        sentinel = VERIFY_DIR / f"{parent}.exit"
        try:
            code, mtime = sentinel.read_text().strip(), sentinel.stat().st_mtime
        except OSError:
            try:
                # A recycled pid reads as a live build; that only delays a toggle.
                build = int((VERIFY_DIR / f"{parent}.pid").read_text().strip())
                return None if Path(f"/proc/{build}").exists() else 0.0
            except (OSError, ValueError):
                return 0.0
        if routed_as is None:
            return mtime
        return mtime if routed.get(routed_as) == f"{code}|{mtime}" else None

    return quiet_since


def facilitator_checks(api: Api, project: Path, roster: list[dict], branch_heads: dict[str, str] | None) -> None:
    """`branch_heads` holds every open PR, drafts included: the sweep spares their branches.

    None means the PR listing failed: the checks still run, without the branch sweep.
    """
    state = load_state("facilitator-run.json")
    if time.time() - state.get("at", 0) < FACILITATOR_SCAN_INTERVAL:
        return
    open_heads = set(branch_heads) if branch_heads is not None else None
    facilitator.sweep(api, project, open_heads, roster, verify_quiet_since(api))
    save_state("facilitator-run.json", {"at": time.time()}, api.dry_run)


def dedupe_duplicates(api: Api, project: Path) -> int:
    """Cancel unstarted copies of work filed twice (dedupe.py). Returns how many."""
    state = load_state("dedupe.json")
    if time.time() - state.get("at", 0) < DEDUPE_SCAN_INTERVAL:
        return 0
    cancelled = dedupe.sweep(api, project)
    save_state("dedupe.json", {"at": time.time()}, api.dry_run)
    return cancelled


def publish_files() -> tuple[Path, Path, Path]:
    """The roadmap publish's pid, output and exit code (written last), like a landing's."""
    return tuple(VERIFY_DIR / f"roadmap.publish.{ext}" for ext in ("pid", "out", "rc"))


def publish_running() -> bool:
    try:
        pid = int(publish_files()[0].read_text())
        return b"publish-roadmap" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False


def collect_publish(api: Api, planner: str | None) -> None:
    """Report a finished roadmap publish; a refusal becomes one Planner task."""
    pid_f, out_f, rc_f = publish_files()
    try:
        rc = int(rc_f.read_text().strip())
        said = (out_f.read_text().strip().splitlines() or [f"publish-roadmap.sh exit {rc}"])[-1]
    except (OSError, ValueError):
        return
    print(f"roadmap {said}", flush=True)
    if rc == 1 and planner and not any(
        i["title"] == PUBLISH_REFUSED for i in api.issues(status=",".join(sorted(OPEN)), assigneeAgentId=planner)
    ):
        api.write("POST", "/issues", {
            "title": PUBLISH_REFUSED,
            "description": f"`publish-roadmap.sh` will not merge the commits on `planner/roadmap`:\n\n> {said}\n\n"
                           "Fix that on the branch, run the script again (Planner step 7), and close this task "
                           "once it prints `merged`. Until then nothing the roadmap gains reaches `main`.",
            "status": "todo",
            "priority": "high",
            "assigneeAgentId": planner,
        }, "roadmap file Planner task: publish refused")
    if rc != 1:  # not a verdict on these commits, so nothing to remember them by
        kept = {k: v for k, v in load_state("roadmap-publish.json").items() if k == "answered"}
        save_state("roadmap-publish.json", {**kept, "at": time.time()}, api.dry_run)
    if not api.dry_run:
        for f in (pid_f, out_f, rc_f):
            f.unlink(missing_ok=True)


def publish_roadmap(api: Api, agents: dict, project: Path) -> None:
    """Publish roadmap commits no Planner run is left to publish.

    The Planner publishes at step 7, but a run that times out between its commit
    and its push leaves the commit on this machine only, and it wakes on demand,
    not on a schedule. A refusal stands until the head or main moves; anything
    else that left commits behind (network, GitHub) is tried again after a pause.
    """
    planner = agents.get("Planner")
    collect_publish(api, planner)
    worktree = Path(f"{project}-planner")
    if not worktree.is_dir() or publish_running() or watcher_alive("gate-roadmap"):
        return
    refs = subprocess.run(["git", "rev-parse", "-q", "--verify", "refs/heads/planner/roadmap"],
                          cwd=worktree, capture_output=True, text=True, timeout=60)
    head = refs.stdout.strip()
    if refs.returncode or not git(worktree, "rev-list", "-n1", f"origin/main..{head}").strip():
        return
    if any(r.get("agentId") == planner for r in api.get("/live-runs") or []):
        return  # its own step 7 publishes
    tried = f"{head} {git(worktree, 'rev-parse', 'origin/main').strip()}"
    state = load_state("roadmap-publish.json")
    waited = time.time() - state.get("at", 0)
    # The cloud's answer on commits already sent out is acted on at once.
    answered = (VERIFY_DIR / "gate-roadmap.exit").exists() and state.get("answered") != gate_answer()
    if not answered and (waited < PUBLISH_PAUSE or (state.get("tried") == tried and waited < HANDOFF_RESEND)):
        return
    if api.dry_run:
        print(f"DRY roadmap publish {head[:9]}: would start publish-roadmap.sh", flush=True)
        return
    if start_roadmap_publish(project):
        save_state("roadmap-publish.json", {"tried": tried, "at": time.time(), "answered": gate_answer()}, False)


def gate_answer() -> str:
    """Which answer of the roadmap's cloud check is on disk, or "" for none."""
    with contextlib.suppress(OSError):
        return str((VERIFY_DIR / "gate-roadmap.exit").stat().st_mtime)
    return ""


def start_roadmap_publish(project: Path) -> bool:
    """Start `publish-roadmap.sh` detached from the sweep; False when it did not start."""
    pid_f, out_f, rc_f = publish_files()
    VERIFY_DIR.mkdir(parents=True, exist_ok=True)
    script = f'timeout {PUBLISH_LIMIT} "$0" > "$OUT" 2>&1; echo $? > "$RC.tmp" && mv "$RC.tmp" "$RC"'
    try:
        proc = subprocess.Popen(
            ["bash", "-c", script, str(HERE.parent / "planner" / "publish-roadmap.sh")],
            env={**os.environ, "PAPERCLIP_PROJECT": str(project), "ARCHITECT_CLOUD_LANE": lane_flag(),
                 "OUT": str(out_f), "RC": str(rc_f)},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,  # outlives the sweep
        )
    except OSError as exc:
        print(f"roadmap publish-roadmap.sh did not start ({exc})", flush=True)
        return False
    pid_f.write_text(str(proc.pid))
    print(f"roadmap started publish-roadmap.sh (pid {proc.pid})", flush=True)
    return True


def sweep_issue_links(api: Api, project: Path, agents: dict) -> None:
    """Close GitHub issues whose linked work finished; file uncovered ones (issue_links.py)."""
    state = load_state("issue-links.json")
    if time.time() - state.get("at", 0) < ISSUE_LINKS_SCAN_INTERVAL:
        return
    # Contained: its one task filing was refused once, and that ended seven sweeps
    # in a row before any later step ran. The state is saved only on success.
    with skip_item("issue-links") as step:
        issue_links.sweep(api, project, agents.get("Planner"))
    if step.skipped:
        return
    save_state("issue-links.json", {"at": time.time()}, api.dry_run)


def stranded_todos(issues: list[dict], now: float, grace: float = STRANDED_TODO_GRACE,
                   workless: frozenset[str] = frozenset()) -> list[dict]:
    """`todo` tasks no one will ever run: not a stage, quiet past the grace, and no
    assignee or one in `workless` (agents that work no tasks: the Dispatcher).

    Promotion reads `backlog` and a wake fires on assignment, so a `todo` with
    no assignee is dispatched by nothing; one sat 13 days. It cannot be made
    unwritable instead, because every re-dispatch passes through it. A `todo` on
    the Dispatcher is the same dead end: Reviewer follow-ups landed there for days,
    filed to the Review's creator in the belief that it was the Coordinator. Stages
    are excluded: a held Verify waits `todo` and unassigned for build capacity by
    design, and the sweep dispatches it from there (and one parked `todo` on the
    Dispatcher, by verify_queue).
    """
    return [
        i for i in issues
        if i["status"] == "todo"
        and (not i.get("assigneeAgentId") or i["assigneeAgentId"] in workless) and not i.get("assigneeUserId")
        and stage_of(i) is None
        and now - iso_ts(i["updatedAt"]) >= grace
    ]


def park_stranded_todos(api: Api, agents: dict | None = None) -> int:
    """Move stranded `todo` tasks to unassigned `backlog`, where promotion's checks apply. Returns how many."""
    workless = frozenset(a for a in [(agents or {}).get("Dispatcher")] if a)
    parked = stranded_todos(api.issues(status="todo"), time.time(), workless=workless)
    for issue in parked:
        on = "assigned to the Dispatcher, which works no tasks" if issue.get("assigneeAgentId") else "with no assignee"
        api.set_status(
            issue,
            {"status": "backlog", "assigneeAgentId": None},
            f"Parked in `backlog`: this task was `todo` {on}, a state nothing "
            "dispatches. Promotion picks it up from here, with the usual hold and contention checks.",
            f"strand  {issue['identifier']}: stranded todo -> backlog",
        )
    return len(parked)


def restore_worktrees(api: Api, project: Path) -> int:
    """Give a `todo` task back the worktree the reaper removed. Returns how many.

    The reaper clears the idle worktree of a merged task in review and keeps its
    branch. Sent back to `todo` after that, the task's Worker finds no directory and
    aborts. Only a task with its own local branch is restored: one with no branch
    was never allocated, which is promotion's work. A held task is not run, so it waits.
    """
    branches = set(git(project, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/heads/task/").split())
    restored = 0
    for issue in api.issues(status="todo"):
        ident = issue["identifier"]
        if ident not in branches or issue.get("hold") or not issue.get("assigneeAgentId") or stage_of(issue) \
                or (project / ".paperclip" / "worktrees" / ident).is_dir():
            continue
        with skip_item(f"restore {ident}"):
            print(("DRY " if api.dry_run else "") + f"restore {ident}: worktree from its kept branch", flush=True)
            if not api.dry_run:
                promotion.allocate(project, ident)
            restored += 1
    return restored


def verify_queue(issues: list[dict], agents: dict) -> list[dict]:
    """The Verifies the sweep dispatches when a build slot is free.

    Held at creation: `todo`, unassigned, its description carrying HELD_VERIFY (the
    caller reads the body). Parked off the lane: no hold, no run, and either `todo`
    on the Dispatcher or `todo`/`in_review` on the Planner. A ruling that hands a
    Verify back leaves it in one of those, and the relaunch path reads only the
    Dispatcher's and the Architect's `in_review` Verifies, so nothing else launched
    it: one sat 11.6 hours after the Planner's ruling said it was ready.
    """
    off_lane = {(agents.get("Dispatcher"), "todo"), (agents.get("Planner"), "todo"), (agents.get("Planner"), "in_review")}
    queue = []
    for v in issues:
        if stage_of(v) != "verify" or v.get("hold") or v.get("assigneeUserId"):
            continue
        agent = v.get("assigneeAgentId")
        if not agent:
            if v.get("status") == "todo":
                queue.append(v)
        elif (agent, v.get("status")) in off_lane and not v.get("activeRun") and not v.get("executionRunId"):
            queue.append(v)
    return queue


# The agent a released stage goes back to. A stage is never promotion's work:
# released to `backlog` unassigned, a Verify sat there 2.6 days, counted as the
# backlog's only ready item, with no step that hands a stage to its agent.
STAGE_AGENTS = {"review": "Reviewer", "verify": "Architect"}


def released_status(issue: dict, agents: dict) -> dict:
    """Where a released task goes: a stage to `in_review` on its agent, the rest to `backlog`.

    The task is unassigned while held, so the assignee write is the stage's wake.
    """
    agent = agents.get(STAGE_AGENTS.get(stage_of(issue) or "", ""))
    return {"status": "in_review", "assigneeAgentId": agent} if agent else {"status": "backlog"}


def release_holds(api: Api, pr_heads: dict[str, str], agents: dict | None = None) -> int:
    """Release the holds whose condition is met. Returns how many.

    The hold is the task's `hold` field, so the sweep is one list read: nothing
    is recovered from comments, and a later comment cannot hide a hold. A hold
    on several blockers releases only once every one of them meets the condition.

    A `planner` hold is handed to the Planner instead (not counted: it is not
    supply). The routing reads the same hold the release does, so a Planner that
    re-holds on a release condition is never routed back.
    """
    agents = agents or {}
    planner = agents.get("Planner")
    state = load_state("holds.json")
    if time.time() - state.get("at", 0) < HOLD_SCAN_INTERVAL:
        return 0
    parked = [i for i in api.issues(status="blocked") if not i.get("assigneeAgentId")]

    waiting = []
    unreleasable = []
    for issue in parked:
        hold = issue.get("hold")
        if not hold:
            continue
        if hold["kind"] == PLANNER_HOLD:
            if planner:
                route_to_planner(api, issue, hold.get("note"), planner)
        elif hold["kind"] in RELEASE_KINDS:
            waiting.append((issue, hold))
        elif hold["kind"] == "other":
            unreleasable.append(issue["identifier"])
    if unreleasable:
        # A hold that names no release condition is a permanent block unless someone sees it.
        print(f"holds   {len(unreleasable)} name no release condition; left to the Coordinator: "
              f"{', '.join(unreleasable)}", flush=True)
    blockers: dict[str, dict | None] = {}
    pr_open = {head.removeprefix("task/") for head in pr_heads}
    released = 0
    met = []
    for issue, hold in waiting:
        blocker_ids = tuple(b["identifier"] for b in hold["blockers"])
        kind = RELEASE_KINDS[hold["kind"]]
        for blocker_id in blocker_ids:
            if blocker_id not in blockers:
                try:
                    blockers[blocker_id] = api.get(f"/issues/{blocker_id}")
                except urllib.error.HTTPError:
                    blockers[blocker_id] = None
        re_held = bool(hold.get("reheld"))
        why = hold_release(blocker_ids, kind, blockers, pr_open, re_held)
        if not why and promotion.held_on_folder(hold):
            why = "a folder's writers no longer hold a task"
        if not why:
            # A re-hold whose blocker has its PR open waits for the merge. Not
            # released -- the re-hold may be a deliberate correction -- but
            # named, since the kind it carries says something else.
            if re_held and hold_release(blocker_ids, kind, blockers, pr_open, False):
                met.append(issue["identifier"])
            continue
        # Leaving `blocked` clears the hold; the server keeps it as the released
        # one, which is what marks a later copy of it `reheld`.
        api.set_status(
            issue,
            released_status(issue, agents),
            f"Released: {why}.\n\n> Held {hold_words(hold)}",
            f"release {issue['identifier']}: {why}",
        )
        released += 1
    if met:
        print(f"holds   {len(met)} re-held on `until_pr` with the PR open, so held until the merge: "
              f"{', '.join(met)}", flush=True)
    save_state("holds.json", {"at": time.time()}, api.dry_run)
    return released


def still_parked(api: Api, stage: dict) -> bool:
    """Whether a stage read earlier this sweep is still `blocked` on the same assignee.

    The sweep's stage list is seconds old by the time it is acted on. A requeue
    that re-dispatched the stage in between wins: routing over it would take a
    Verify off the Architect and park it on an agent that cannot build.
    """
    fresh = api.get(f"/issues/{stage['id']}")
    return fresh["status"] == "blocked" and fresh.get("assigneeAgentId") == stage.get("assigneeAgentId")


def build_pending(parent: str, verify: dict) -> bool:
    """Whether a parked Verify still has a build out, or a result nothing has read.

    A relaunch leaves the Verify `blocked` on the Architect while it builds, and
    route_sentinels reads the result only from a Verify an owner still holds. A
    hold clears the assignee, so holding it here would drop that result unread.
    """
    log, launched, sentinel = (VERIFY_DIR / f"{parent}.{ext}" for ext in ("log", "cloud.launched", "exit"))
    now = time.time()
    try:
        if result_after_park(verify, sentinel.stat().st_mtime):
            return True
    except OSError:
        pass
    for path, grace in ((log, 120), (launched, 600)):  # tend_launch's start-up windows
        if path.exists() and now - path.stat().st_mtime < grace:
            return True
    return landing_running(parent) or watcher_alive(parent) or local_build_alive(parent)


def hold_escalation(api: Api, agents: dict, stage: dict, hold: StageHold) -> None:
    """Write `escalation_hold`'s hold. A `planner` one goes to the Planner as `todo`, which is its wake."""
    if hold.kind == PLANNER_HOLD:
        if agents.get("Planner"):
            route_to_planner(api, stage, hold.note, agents["Planner"])
            return
        hold = StageHold("operator", f"no Planner to route to — {hold.note}")
    api.hold(stage, hold.kind, f"hold    {stage['identifier']}: {hold.kind} ({hold.note[:80]})",
             blockers=hold.blockers, note=hold.note)


def route_to_planner(api: Api, issue: dict, note: str | None, planner: str) -> None:
    """Assign a task to the Planner as `todo` on a `planner` hold; the assignee write is its wake.

    The hold is written with the move, so it stands on the `todo` task: a task
    escalated in prose gets one here, and one already held keeps it.
    """
    api.hold(
        issue, PLANNER_HOLD, f"route {issue['identifier']} to the Planner", note=note,
        status="todo", assigneeAgentId=planner,
        comment=f"Held: planner{' — ' + note if note else ''}\n\nRouted to the Planner: a `planner` hold "
        "is its decision, and an unassigned one is read by no one.",
    )


def routine_fire(issue: dict | None, agent_id: str | None) -> bool:
    """Whether the wake's task is an open routine issue assigned to this agent.

    A scheduled fire creates an issue and wakes us on it. Nothing else ever closes
    it, so without this every fire would leave one open `todo` behind.
    """
    return bool(
        issue
        and agent_id
        and issue.get("originKind") == "routine_execution"
        and issue.get("assigneeAgentId") == agent_id
        and issue.get("status") in OPEN
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    project = Path(os.environ["PAPERCLIP_PROJECT"])
    api = Api(args.dry_run)
    sweep(api, project)
    # Closed only after a sweep that returned: a crash leaves the fire's issue open as the trace.
    task_id = os.environ.get("PAPERCLIP_TASK_ID")
    issue = api.get(f"/issues/{task_id}") if task_id else None
    if routine_fire(issue, os.environ.get("PAPERCLIP_AGENT_ID")):
        api.set_status(issue, {"status": "done"}, "Sweep finished.", f"routine {issue['identifier']}: close")
    return 0


if __name__ == "__main__":
    sys.exit(main())
