"""Backlog promotion for the Dispatcher: the mechanical half of the Coordinator's step 5.

Promotion was prose in the Coordinator's instructions, and fires that ran out of
budget skipped it: with promotion open and every Worker slot free, the backlog did
not move for hours. The checks that decide a promotion are mechanical, so they run
here on every sweep. A candidate is promoted only when every one of them passes
on evidence a script can read:

  section-claims.py      the duplicate-dispatch check (claimed -> cancel; unreadable -> skip)
  Removes: keys          every key already gone from main's allowlists -> cancel as done;
                         a key another live task also removes -> hold until it merges
  judgment               a stated ordering, a reference to another task, a section no
                         longer on the roadmap, or no paths to measure -> left for the
                         Coordinator, which still owns step 5 for those
  split                  a file split while too many unlanded branches edit that file
                         -> hold until the oldest of them merges
  contention             a path at `writer_threshold` in-flight writers -> hold until
                         one of them opens its PR; a folder, a file a branch
                         adds and the project's registry files have no writers

Then the Coordinator's write order: allocate and verify the worktree, PATCH the
`worktree:` line and status, and set the Worker assignee last, because the
assignee write is the wake.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dedupe import section_claims  # noqa: E402
from unreachable import skip_item  # noqa: E402

HERE = Path(__file__).resolve().parent
COORDINATOR = HERE.parent / "coordinator"
#: Unlanded branches a split may conflict with before it waits. A split rewrites
#: the whole file, so every branch still editing it needs a port-style rebase;
#: landed while dozens were open, one split cost 10-20 rebases.
SPLIT_MAX_UNLANDED = int(os.environ.get("DISPATCHER_SPLIT_MAX_UNLANDED", 2))
#: Candidates examined per sweep. Each costs two task searches, and the oldest
#: are the ones promotion owes first.
MAX_EXAMINED = int(os.environ.get("DISPATCHER_PROMOTE_EXAMINED", 40))

#: The project's list of registry files, one path per line, `#` for comments. A
#: branch editing one is not a live writer of it (see `registry_files`).
REGISTRY_LIST = "scripts/registry_files.txt"

_TICK = re.compile(r"`([^`\n]+)`")
_BRACE = re.compile(r"([^{}]*)\{([^{}]+)\}([^{}]*)")
_PATH_EXT = re.compile(r"\.(rs|json|txt|py|toml|md|sh|ron|png)$")
_REMOVES = re.compile(r"Removes?:\s*(.+?)(?:\.\s|\.$|\n|$)", re.S)
_KEY = re.compile(r"^[a-z][a-z0-9_]*(?::[a-z0-9_]+)?$")
#: An ordering the task states but cannot be checked without reading the roadmap.
_ORDERING = re.compile(
    r"\b(?:after|once|until)\s+(?:§\s*\d|batch(?:es)?\s+\d|AA-\d)|\bbatch(?:es)?\s+\d+[^.\n]{0,40}\b(?:lands?|merges?|landing)\b",
    re.I,
)
_TASK_REF = re.compile(r"\bAA-\d+\b")
_SECTION = re.compile(r"§\s*(\d+(?:\.\d+)+)")
_SPLIT = re.compile(r"\bsplit\s+`?([\w./-]+\.rs)`?", re.I)


@dataclass(frozen=True)
class Verdict:
    action: str  # "promote" | "cancel" | "hold" | "judgment"
    reason: str
    blocker: str | None = None
    hold_kind: str = "merges"  # "merges" | "opens its PR"


@dataclass
class Board:
    """What a candidate is measured against, read once per sweep."""

    #: path -> identifiers of in-flight parents whose branch changes it, registry files left out
    in_flight: dict[str, set[str]] = field(default_factory=dict)
    #: parents still being written: a live Worker, Reviewer or Architect stage, no open PR.
    #: A parent parked on a conflict or a merge is waiting, not writing.
    writing: set[str] = field(default_factory=set)
    #: path -> identifiers of every unlanded parent whose branch changes it, oldest first
    unlanded: dict[str, list[str]] = field(default_factory=dict)
    #: Removes: keys of live, not-done tasks -> their identifiers
    live_keys: dict[str, set[str]] = field(default_factory=dict)
    roadmap: str = ""
    #: `registry_files`: no number of writers holds a task on one of these
    registries: set[str] = field(default_factory=set)
    writer_threshold: int = 2


def candidate_paths(body: str) -> list[str]:
    """Backticked tokens that name a file or directory, `dir/{a,b}` expanded.

    A bare file name the body also spells out in full refers to that path, not to
    every file of that name: matched against any directory, the `mod.rs` a split
    task names for its new module collides with every other split in flight.
    """
    out = []
    for tok in _TICK.findall(body):
        tok = tok.strip().rstrip(":,")
        m = _BRACE.fullmatch(tok)
        expanded = [m[1] + part.strip() + m[3] for part in m[2].split(",")] if m else [tok]
        for tok in expanded:
            if " " in tok or tok.startswith(("docs/ROADMAP", "docs/roadmap/")):
                continue
            if ("/" in tok or _PATH_EXT.search(tok)) and tok not in out:
                out.append(tok)
    spelled = {t.rstrip("/").rsplit("/", 1)[1] for t in out if "/" in t.rstrip("/")}
    return [t for t in out if "/" in t or t not in spelled]


def removes_keys(body: str) -> list[str]:
    """Keys a batch task says it retires (`Removes: `a`, `b` (in `x.txt`)`)."""
    keys = []
    for clause in _REMOVES.findall(body):
        for tok in _TICK.findall(clause):
            if _KEY.match(tok) and tok not in keys:
                keys.append(tok)
    return keys


def touches(token: str, path: str) -> bool:
    """Whether a task's path token names `path`. A bare file name matches any directory."""
    token = token.rstrip("/")
    if path == token or path.startswith(token + "/"):
        return True
    return "/" not in token and path.endswith("/" + token)


def is_folder(token: str) -> bool:
    """Whether a path token names a folder: it says where the work goes, not which file it edits.

    Two branches in one folder conflict only where they change one file, so a folder has no
    writers. Counted, `src/systems/ability_mechanics/` held every spell task that named it
    behind every branch with an edit anywhere below it. Rationale: contended-edit-surface.md.
    """
    return token.endswith("/") or "." not in token.rsplit("/", 1)[-1]


#: The note `judge` wrote on a hold for a folder, back when folders had writers.
_FOLDER_HOLD = re.compile(r"^`?([^`\s]+)`? has \d+ live writers\b")


def held_on_folder(hold: dict) -> bool:
    """Whether a standing hold rests only on a folder's writers, which no longer hold anything."""
    m = _FOLDER_HOLD.match(hold.get("note") or "")
    return hold.get("kind") == "until_pr" and not hold.get("reheld") and bool(m) and is_folder(m[1])


def writers(token: str, files: dict[str, set[str] | list[str]]) -> list[str]:
    found: list[str] = []
    for path, ids in files.items():
        if touches(token, path):
            found += [i for i in ids if i not in found]
    return found


def judgment_reasons(issue: dict, body: str, roadmap: str, closed: set[str] = frozenset()) -> list[str]:
    """Why a candidate needs the Coordinator. A reference to a task already closed is history."""
    reasons = []
    if _ORDERING.search(body):
        reasons.append("states an ordering on other work")
    if [t for t in _TASK_REF.findall(body) if t != issue["identifier"] and t not in closed]:
        reasons.append("refers to an open task")
    m = _SECTION.search(issue["title"])
    if m and roadmap and not re.search(rf"§\s*{re.escape(m.group(1))}(?![\d.])", roadmap):
        reasons.append(f"§{m.group(1)} is no longer on the roadmap")
    if not candidate_paths(body):
        reasons.append("names no paths to measure contention against")
    return reasons


def judge(issue: dict, body: str, board: Board, claims: tuple[int, str],
          keys_on_main: dict[str, bool], closed: set[str] = frozenset(),
          ancestors: frozenset[str] = frozenset()) -> Verdict:
    """Decide one backlog candidate. `claims` is section-claims.py's (exit, output).

    `ancestors` are the identifiers of the candidate's parent chain. None of them
    is ever chosen as a blocker: the server refuses a hold on a task's own
    ancestor, which cannot land until the task finishes, so the hold failed every
    sweep and the candidate never moved on this path. An ancestor is skipped and
    the next writer is chosen, or the candidate is promoted when none is left,
    which is the Coordinator's rule for the same case.
    """
    code, out = claims
    if code == 1:
        # Only a same-title claim by work already in flight or done is a duplicate a
        # script may cancel. A section-number claim is what every other batch of a
        # multi-batch front makes, and a claim by another backlog task leaves which of
        # the two to keep open; both are the Coordinator's to read.
        rows = [line.split("\t") for line in out.strip().splitlines() if line.count("\t") >= 2]
        dup = [r for r in rows if r[2] == "same title" and r[1] != "backlog"]
        if dup:
            return Verdict("cancel", f"duplicate of {dup[0][0]} ({dup[0][1]}, same title)")
        if any(r[2] == "same title" for r in rows):
            return Verdict("judgment", "another backlog task has the same title")
        # Sibling batches of one front: one in flight at a time, the next once it
        # opens its PR -- the hold the Coordinator writes for a same-shaped batch.
        live = [r for r in rows
                if (r[1] in ("todo", "in_progress") or r[0] in board.writing) and r[0] not in ancestors]
        if live:
            return Verdict("hold", f"{live[0][0]} is the batch of this section in flight; one at a time",
                           live[0][0], "opens its PR")
    elif code != 0:
        return Verdict("judgment", "section-claims.py could not run")

    keys = removes_keys(body)
    if keys and not any(keys_on_main.get(k, True) for k in keys):
        return Verdict("cancel", "superseded — every key it removes is already gone from main's allowlists: "
                       + ", ".join(f"`{k}`" for k in keys))
    for k in keys:
        others = sorted(board.live_keys.get(k, set()) - {issue["identifier"]} - ancestors)
        if others:
            return Verdict("hold", f"`{k}` is also removed by {others[0]}", others[0], "merges")

    reasons = judgment_reasons(issue, body, board.roadmap, closed)
    if reasons:
        return Verdict("judgment", "; ".join(reasons))

    m = _SPLIT.search(issue["title"])
    if m:
        open_branches = [i for i in writers(m.group(1), board.unlanded)
                         if i != issue["identifier"] and i not in ancestors]
        if len(open_branches) > SPLIT_MAX_UNLANDED:
            return Verdict(
                "hold",
                f"split of `{m.group(1)}` would conflict with {len(open_branches)} unlanded branches "
                f"(limit {SPLIT_MAX_UNLANDED})",
                open_branches[0], "merges",
            )

    for token in candidate_paths(body):
        if is_folder(token):
            continue
        live = [i for i in writers(token, board.in_flight) if i != issue["identifier"] and i not in ancestors]
        if len(live) >= board.writer_threshold:
            return Verdict("hold", f"`{token}` has {len(live)} live writers", live[0], "opens its PR")
    return Verdict("promote", "checks clean")


# --------------------------------------------------------------------------- I/O


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          check=True, timeout=120).stdout


def branch_files(wt: Path) -> set[str]:
    """Files on main that a worktree's branch changes, committed (three dots) and uncommitted.

    A file the branch adds is left out: nobody else is editing it, so counting it
    made every branch that adds a record to a one-file-per-record directory a
    writer of that directory. Two branches adding the same path is the duplicate
    section-claims.py catches. Renames are read as a delete and an add, so the old
    path still counts and the new one does not.
    """
    changed = ("diff", "--name-only", "--no-renames", "--diff-filter=a")
    try:
        return set((git(wt, *changed, "origin/main...HEAD") + git(wt, *changed, "HEAD")).splitlines())
    except subprocess.SubprocessError:
        return set()


def registry_files(project: Path) -> set[str]:
    """Files the project lists as registries: long, append-anywhere definitions.

    Two branches adding entries to one rarely touch the same lines, so holding a
    third behind them waits for nothing, and a conflict that does occur is the
    clean-merge gate's. The list lives in the project, whose files it names; none
    there means no exemption. Rationale: contended-edit-surface.md, §Registry files.
    """
    try:
        text = git(project, "show", f"origin/main:{REGISTRY_LIST}")
    except subprocess.SubprocessError:
        return set()
    return {line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")}


def read_board(api, project: Path, pr_heads: dict[str, str], writer_threshold: int) -> Board:
    board = Board(writer_threshold=writer_threshold)
    board.registries = registry_files(project)
    open_parents = [
        i for i in api.issues(status="todo,in_progress,in_review,blocked")
        if not i.get("parentId") and not i["title"].startswith(("Review:", "Verify:", "ci-fix:", "Rebase "))
    ]
    stage_open = {
        c["parentId"] for c in api.issues(status="todo,in_progress,in_review")
        if c.get("parentId") and c["title"].startswith(("Review:", "Verify:", "Rebase ", "ci-fix:"))
    }
    trees = [(p, project / ".paperclip" / "worktrees" / p["identifier"])
             for p in sorted(open_parents, key=lambda i: i["createdAt"])]
    trees = [(p, wt) for p, wt in trees if wt.is_dir()]
    # Two diffs per worktree, and there are dozens: one at a time they took most of a minute.
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        changed = list(pool.map(lambda t: branch_files(t[1]), trees))
    for (parent, _), files in zip(trees, changed):
        ident = parent["identifier"]
        for f in files:
            board.unlanded.setdefault(f, []).append(ident)
        # In flight = still being written. A branch whose PR is open holds nothing.
        writing = parent["status"] in ("todo", "in_progress") or parent["id"] in stage_open
        if writing and f"task/{ident}" not in pr_heads:
            board.writing.add(ident)
            for f in files - board.registries:
                board.in_flight.setdefault(f, set()).add(ident)
    for parent in open_parents:
        if parent["status"] == "blocked" and not parent.get("assigneeAgentId"):
            continue  # a held task is not writing anything yet
        full = api.get(f"/issues/{parent['id']}")
        for k in removes_keys(full.get("description") or ""):
            board.live_keys.setdefault(k, set()).add(parent["identifier"])
    try:
        board.roadmap = git(project, "show", "origin/main:docs/ROADMAP.md")
    except subprocess.SubprocessError:
        board.roadmap = ""
    return board


def keys_still_on_main(project: Path, keys: list[str]) -> dict[str, bool]:
    """Whether each key still appears in an allowlist or stub file under scripts/ on main."""
    present = {}
    for k in keys:
        try:
            hits = git(project, "grep", "-l", "-w", "-F", k, "origin/main", "--", "scripts/")
        except subprocess.CalledProcessError:
            hits = ""
        present[k] = any(re.search(r"allowlist|stub", h) for h in hits.splitlines())
    return present


def run_claims(issue: dict, body: str, listing: list[dict]) -> tuple[int, str]:
    """section-claims.py's answer for one candidate, read from one `listing` of every task.

    The script searches the server per candidate, seconds each time, and a sweep judging
    dozens ran out its timeout on it. The listing holds every task those searches return.
    """
    m = _SECTION.search(issue["title"]) or _SECTION.search(body)
    if not m:
        return 0, ""  # no section to claim; the title match needs one to search by
    is_slice = re.search(r"Section:\s*§[\d.]+\s*\(slice\)", body)
    found = section_claims.claims(listing, m.group(1), issue["title"], issue["identifier"], CLAIM_DAYS,
                                  datetime.now(timezone.utc), candidate_paths(body) if is_slice else None)
    return (1 if found else 0), "".join(section_claims.claim_line(i, why) + "\n" for i, why in found)


def pace(apply: bool) -> dict:
    out = subprocess.run([str(COORDINATOR / "pace-scale.py"), *(["--apply"] if apply else [])],
                         capture_output=True, text=True, timeout=120)
    try:
        return json.loads(out.stdout)
    except ValueError:
        return {}


def task_status(api, ident: str, cache: dict[str, str | None]) -> str | None:
    if ident not in cache:
        # By identifier, never `?q=`: the search scans every task and takes seconds.
        try:
            cache[ident] = (api.get(f"/issues/{ident}") or {}).get("status")
        except urllib.error.HTTPError:
            cache[ident] = None  # no such task, or unreadable: not known to be closed
    return cache[ident]


#: How long a `done` task keeps its claim on a section: section-claims.py's own default.
CLAIM_DAYS = 7
EVERY_STATUS = "backlog,todo,in_progress,in_review,blocked,done,cancelled"

#: A verdict's release condition as the kind of hold that carries it.
HOLD_KINDS = {"merges": "until_merge", "opens its PR": "until_pr"}


def promote(api, agents: dict, project: Path, pr_heads: dict[str, str],
            stop_at: float | None = None) -> tuple[int, int]:
    """Promote backlog candidates into free Worker slots. Returns (promoted, left for the Coordinator).

    No candidate is started past `stop_at` (monotonic seconds): this is the sweep's last
    long step, and a sweep killed inside it loses the Coordinator wake that follows.
    """
    knobs = pace(apply=not api.dry_run)
    if not knobs:
        print("promote pace-scale unreadable — promotion left to the Coordinator", flush=True)
        return 0, 0
    worker = next(a for a in api.get("/agents") if a["name"] == "Worker")
    slots = ((worker.get("runtimeConfig") or {}).get("heartbeat") or {}).get("maxConcurrentRuns") or 0
    running = api.issues(status="todo,in_progress", assigneeAgentId=agents["Worker"])
    new_work = [i for i in running if not i["title"].startswith("Rebase ")]
    budget = min(slots - len(running), knobs.get("promote_slots", 0) - len(new_work))
    if budget <= 0:
        return 0, 0

    backlog = sorted(
        (i for i in api.issues(status="backlog") if not i.get("assigneeAgentId")),
        key=lambda i: i["createdAt"],
    )[:MAX_EXAMINED]
    if not backlog:
        return 0, 0
    try:
        git(project, "fetch", "-q", "origin", "main")
    except subprocess.SubprocessError:
        print("promote cannot fetch origin/main — promotion left to the Coordinator", flush=True)
        return 0, 0
    board = read_board(api, project, pr_heads, knobs.get("writer_threshold", 2))

    listing = api.issues(status=EVERY_STATUS)

    promoted = judged = 0
    statuses: dict[str, str | None] = {}
    for issue in backlog:
        with skip_item(f"promote {issue['identifier']}"):
            if promoted >= budget:
                break
            if stop_at is not None and time.monotonic() >= stop_at:
                print(f"promote {issue['identifier']}: it and later candidates wait for the next sweep "
                      "(run time budget)", flush=True)
                break
            full = api.get(f"/issues/{issue['id']}")
            body = full.get("description") or ""
            ancestors = frozenset(a["identifier"] for a in full.get("ancestors") or [] if a.get("identifier"))
            keys = removes_keys(body)
            refs = {t for t in _TASK_REF.findall(body) if t != issue["identifier"]}
            closed = {t for t in refs if task_status(api, t, statuses) in ("done", "cancelled")}
            v = judge(issue, body, board, run_claims(issue, body, listing), keys_still_on_main(project, keys), closed,
                      ancestors)
            ident = issue["identifier"]
            if v.action == "judgment":
                judged += 1
                print(f"promote {ident}: left for the Coordinator ({v.reason})", flush=True)
            elif v.action == "cancel":
                api.set_status(issue, {"status": "cancelled"}, f"Cancelled at promotion: {v.reason}.",
                               f"promote {ident}: cancel ({v.reason[:80]})")
            elif v.action == "hold":
                api.hold(issue, HOLD_KINDS[v.hold_kind], f"promote {ident}: hold ({v.reason[:80]})",
                         blockers=(v.blocker,), note=v.reason)
            elif allocate_and_assign(api, agents, project, issue, body):
                promoted += 1
                for token in set(candidate_paths(body)) - board.registries:
                    board.in_flight.setdefault(token, set()).add(ident)
    return promoted, judged


def allocate(project: Path, ident: str) -> None:
    """Create the task's worktree when it is missing, on its own branch when that exists.

    The reaper removes a merged task's worktree and keeps the branch. A task sent
    back after that has a branch to return to, and `worktree add -b` refuses one.
    """
    wt, branch = f".paperclip/worktrees/{ident}", f"task/{ident}"
    if (project / wt).is_dir():
        return
    if git(project, "for-each-ref", f"refs/heads/{branch}").strip():
        git(project, "worktree", "add", wt, branch)
    else:
        git(project, "worktree", "add", wt, "-b", branch, "origin/main")


def allocate_and_assign(api, agents: dict, project: Path, issue: dict, body: str) -> bool:
    ident = issue["identifier"]
    wt, branch = f".paperclip/worktrees/{ident}", f"task/{ident}"
    if api.dry_run:
        print(f"DRY promote {ident}: allocate {wt}, todo, assign Worker", flush=True)
        return True
    try:
        allocate(project, ident)
        ok = git(project / wt, "branch", "--show-current").strip() == branch
    except subprocess.SubprocessError as exc:
        ok, reason = False, str(exc)[:120]
    else:
        reason = "worktree is on the wrong branch"
    if not ok:
        api.hold(issue, "worktree", f"promote {ident}: worktree allocation failed", note=reason)
        return False
    if not re.search(r"(?m)^worktree:", body):
        body = f"worktree: {wt}\nbranch:   {branch}\n\n{body}"
    # Judging and the worktree take long enough for the Coordinator to dispatch the
    # task itself. Writing `todo` over its started run left the run unable to hand on.
    now = api.get(f"/issues/{issue['id']}")
    if now["status"] != "backlog" or now.get("assigneeAgentId") or now.get("executionRunId"):
        print(f"promote {ident}: skipped, it moved to {now['status']} while being judged", flush=True)
        return False
    api.write("PATCH", f"/issues/{issue['id']}",
              {"description": body, "status": "todo",
               "comment": "Promoted backlog -> todo by the Dispatcher: section-claims clean, no "
                          "superseded or shared Removes: keys, no live-writer contention on its paths."},
              f"promote {ident}: todo ({wt})")
    # Last: the assignee change is the Worker's wake.
    api.write("PATCH", f"/issues/{issue['id']}", {"assigneeAgentId": agents["Worker"]},
              f"promote {ident}: assign Worker")
    return True
