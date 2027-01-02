#!/usr/bin/env python3
"""Build finished PRs together: one cloud verify for up to eight of them.

WHY. A PR verified alone is verified against a `main` that other merges change
before it lands, so each merge sent the PRs behind it back to be built again, and
finished work piled up faster than builds could clear it. Two PRs that each passed
alone could still break `main` together. A group is built once, as the tree that
will land.

A GROUP IS AN ORDINARY PR on `op/group-<n>`, whose commits are merges of its
members' heads onto `main`. So the scripts that build, land and merge an `op/*`
branch carry it unchanged, and merging it puts every member's head on `main`, on
which GitHub marks each member's PR merged. It must therefore never be rebased: a
rebase rewrites the members' commits, and their PRs would stay open. The launch and
landing scripts refuse to resolve a group's conflict (branch-of.sh `is_group`); this
one merges `main` in, or lays the group anew without the PR that conflicts.

WHAT GOES IN. The Dispatcher names the candidates (finished, reviewed, with no build
out) in `.group-candidates.json`. Oldest first, a PR joins when it merges cleanly and
shares no file with the group or with another open group. Generated files are exempt:
they conflict in nearly every pair, and the build regenerates them. A group
leaves when it is full, or when its oldest member has waited GROUP_WAIT_S. A candidate
with nothing to join by then is built alone, and so at once is one that conflicts with
`main` (its build resolves that) or whose green build `main` has not touched (it lands).

WHEN IT FAILS the group keeps its PR and its members. Taking it apart on the first
red closed every open group over one break on `main`, with nothing wrong in any member.

- `main` is to blame when the group fails where another group, or a build already
  blamed on `main`, fails too (groups share no file), or was built on a `main` held as
  red. It records the usual `.base-red` marker, which is what files the repair, and
  waits for `main` to change in something a build reads. Then `main` is merged in and it
  is built again; launch-gate.sh lets one build at a time try a red `main`.
- Otherwise it goes back to the cloud lane, which is what fixes a failed build, in wide
  scope so that the fix may be anywhere in the group.
- After TRIES of those, the PR whose files the errors are in is taken out and built
  alone, where its own red goes to the Architect as any other does. When the errors name
  no one PR, half the group moves to a new one. The rest are built again in this PR.

A member with new commits has them merged in, once the Dispatcher names that head as
finished. A member that closes, or is being worked on again, is left out. Leaving one out
lays the group anew on `main` and force-pushes it: a revert would leave the member's
commits in the history, and GitHub would mark its PR merged. The fixes that the group's own
builds made are put on it again, except in files of the PR that left: without them it failed
once more on what was already fixed. A fix pushed to the group's branch is kept and built.

WHEN IT PASSES its PR goes from draft to open, and a person merges it. Other merges
overtake a group that waits, so each step checks it again, and open keeps meaning that
what was built is what merges:

- `main` has changed since in something that can interact with the group (the freshness
  check every landing uses), or conflicts with it: its PR is a draft again, and it is
  built with `main` merged in. Any other change of `main` leaves it open
- RETESTS bounds those, counted from its first pass and not from its opening. Past it the
  group opens, or stays open, and its title and a comment say that `main` has changed since.
  `main` changes faster than a group builds, so more of them only kept passed groups drafts.
  Merging `main` into its branch has it built again
- while `main` is red nothing is built for this, since the build would fail on that

A PR that a person made a draft again is left as it is. GROUP_AUTO_MERGE=1 merges a passed
group here instead, through op-merge.sh, unless `main` is red, `main` has changed as above,
its PR is a draft, or a member has a hold or is being worked on.

A group's PR is closed only when fewer than two PRs are left in it, or when it could not
be sent to be built for GIVE_UP_S.

Usage:  group_prs.py step          tend every group, then form new ones
        group_prs.py check <key>   0 when every member of `op-group-<n>` is still open
                                   at the head that was built (op-merge.sh asks)
        group_prs.py status        what is grouped, for a person to read
Files in the verify cache:
        groups.json                the groups, and the next number
        <task>.grouped             names the group building the task: nothing else builds,
                                   lands or judges it
        <task>.group-wait          waiting to join one, since its mtime
        <task>.group-solo          the head to build alone
        op-group-<n>.base-red      waits for `main`; line 1 is the `main` it was built on
Exit:   0 done, 1 check failed, 2 usage or an unreadable origin.
Env:    PAPERCLIP_PROJECT (required), XDG_CACHE_HOME, GROUP_SIZE (8), GROUP_MAX_OUT (4),
        GROUP_WAIT_S (2700), GROUP_GENERATED (path prefix, default assets/schemas/),
        GROUP_AUTO_MERGE (0), GROUP_GH / GROUP_RELAUNCH / GROUP_LAND / GROUP_MERGE /
        GROUP_CV / GROUP_REAP / GROUP_FRESHNESS (test seams).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
STATE = CACHE / "paperclip-verify"
WORKTREES = CACHE / "paperclip-groups"
SIZE = int(os.environ.get("GROUP_SIZE", "8"))
MAX_OUT = int(os.environ.get("GROUP_MAX_OUT", "4"))
WAIT_S = int(os.environ.get("GROUP_WAIT_S", "2700"))
GENERATED = os.environ.get("GROUP_GENERATED", "assets/schemas/")
#: A watcher records its pid within seconds; past this a launch with none has died.
WATCHER_GRACE_S = 600
LAND_TRIES = 3
#: Builds a group gets to fix its own failure, and waits it gets for `main`, before a PR leaves it.
TRIES = 2
#: Times a group that passed is built again because `main` changed in something that reaches it.
RETESTS = 1
#: As launch-gate.sh's PROBE_MAX_WAIT: a wrong blame must not hold a group for good.
MAIN_WAIT_S = 21600
GIVE_UP_S = 21600
AUTO_MERGE = os.environ.get("GROUP_AUTO_MERGE", "0") == "1"
#: GitHub works out whether a PR merges only after its last push or edit, in some seconds.
MERGE_TRIES, MERGE_PAUSE_S = 4, 10
SRC_LOC = re.compile(r"[\w./-]+\.rs:\d+")


def tool(name: str, default: str) -> str:
    return os.environ.get(f"GROUP_{name}") or str(HERE / default)


def project() -> str:
    return os.environ["PAPERCLIP_PROJECT"].rstrip("/")


def run(*args: str, cwd: str | Path | None = None, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd or project(), capture_output=True, text=True, env={**os.environ, **env})


def git(*args: str, **env: str) -> str:
    done = run("git", *args, **env)
    if done.returncode:
        raise RuntimeError(f"git {' '.join(args[:3])}: {done.stderr.strip()[:300]}")
    return done.stdout.strip()


def git_ok(*args: str) -> bool:
    return run("git", *args).returncode == 0


def repo() -> str:
    url = git("remote", "get-url", "origin")
    return re.sub(r"\.git$", "", re.sub(r"^(git@|https://)github\.com[:/]", "", url))


def gh(*args: str) -> str:
    done = run(os.environ.get("GROUP_GH", "gh"), *args, "--repo", repo())
    if done.returncode:
        raise RuntimeError(f"gh {' '.join(args[:3])}: {done.stderr.strip()[:300]}")
    return done.stdout.strip()


def say(what: str) -> None:
    print(f"group   {what}", flush=True)


def mark(task: str, kind: str) -> Path:
    return STATE / f"{task}.{kind}"


def read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


# --- what merges with what ---------------------------------------------------

def generated(path: str) -> bool:
    return path.startswith(GENERATED)


def files_of(main: str, head: str) -> set[str]:
    """The files `head` changes, without the generated ones."""
    base = git("merge-base", main, head)
    return {f for f in git("diff", "--name-only", "--no-renames", base, head).splitlines() if not generated(f)}


def keep_ours(tree: str, ours: str, paths: list[str]) -> str | None:
    """`tree` with each of `paths` as `ours` has it; None when `ours` lacks one."""
    entries = []
    for path in paths:
        line = git("ls-tree", ours, "--", path)
        if not line:
            return None
        mode, _, blob = line.split("\t")[0].split()
        entries.append(f"{mode},{blob},{path}")
    with tempfile.TemporaryDirectory() as tmp:
        index = {"GIT_INDEX_FILE": f"{tmp}/index"}
        git("read-tree", tree, **index)
        for entry in entries:
            git("update-index", "--add", "--cacheinfo", entry, **index)
        return git("write-tree", **index)


def merge(onto: str, head: str, message: str) -> str | None:
    """The commit merging `head` into `onto`, or None when they conflict outside generated files."""
    done = run("git", "merge-tree", "--write-tree", "--name-only", "--no-messages", onto, head)
    lines = [line for line in done.stdout.splitlines() if line]
    if done.returncode not in (0, 1) or not lines:
        raise RuntimeError(f"git merge-tree: {done.stderr.strip()[:300]}")
    tree: str | None = lines[0]
    if done.returncode:
        conflicts = list(dict.fromkeys(lines[1:]))
        if not conflicts or not all(generated(p) for p in conflicts):
            return None
        tree = keep_ours(lines[0], onto, conflicts)
        if tree is None:
            return None
    return git("commit-tree", tree, "-p", onto, "-p", head, "-m", message)


def publish_local(cand: dict) -> bool:
    """Whether the PR can be grouped at the task's real head, which is put on `cand`.

    An accepted build's own fixes wait in the worktree until landing pushes them, so a
    green task's PR can be behind its branch. Those commits are published first; a
    branch that diverged from its PR, or a dirty worktree, is not ours to settle.
    """
    branch = f"task/{cand['task']}"
    worktree = Path(project()) / ".paperclip" / "worktrees" / cand["task"]
    if worktree.is_dir() and run("git", "status", "--porcelain", "--untracked-files=no", cwd=worktree).stdout.strip():
        return False
    if not git_ok("cat-file", "-e", f"{cand['head']}^{{commit}}"):
        return False
    local = run("git", "rev-parse", "-q", "--verify", f"refs/heads/{branch}").stdout.strip()
    if not local or local == cand["head"] or git_ok("merge-base", "--is-ancestor", local, cand["head"]):
        return True
    if not git_ok("merge-base", "--is-ancestor", cand["head"], local):
        return False
    if not git_ok("push", "--no-verify", "-q", "origin", f"{local}:refs/heads/{branch}"):
        return False
    cand["head"] = local
    return True


def pick(cands: list[dict], main: str, taken: set[str], size: int) -> tuple[list[dict], str, set[str]]:
    """(members, the commit merging them onto `main`, their files), at most `size` of them."""
    members: list[dict] = []
    tip, files = main, set()
    for cand in cands:
        if len(members) == size:
            break
        if not publish_local(cand) or git_ok("merge-base", "--is-ancestor", cand["head"], main):
            continue
        mine = files_of(main, cand["head"])
        if mine & (taken | files):
            continue
        merged = merge(tip, cand["head"], f"Merge task/{cand['task']} (#{cand['pr']}) into the group")
        if merged is None:
            continue
        members.append(cand)
        tip, files = merged, files | mine
    return members, tip, files


# --- one group ---------------------------------------------------------------

def key_of(group: dict) -> str:
    return f"op-group-{group['n']}"


def branch_of(group: dict) -> str:
    return f"op/group-{group['n']}"


def title_of(group: dict) -> str:
    built = "built together" + (", but main has changed since" if group["by_hand"] else "")
    return f"Group {group['n']}: {len(group['members'])} PRs, {built}"


def body_of(group: dict) -> str:
    listed = "\n".join(f"- #{m['pr']} {m['title']}" for m in group["members"])
    return (
        f"Merging this PR merges each of these:\n\n{listed}\n\n"
        "Each was reviewed on its own PR. They share no file except generated ones, and this "
        "branch is their merge onto `main`, built once.\n\n"
        "To leave one out, close its PR: the rest are built again here.\n\n"
        + ("It is merged by itself once it passes. To hold it then, convert it to a draft.\n" if AUTO_MERGE else
           "While this is a draft it is still being built. Open means that it passed and waits for you to merge "
           "it. When `main` changes in a way that can affect it, it is a draft again until it passes again.\n")
    )


def launch(state: dict, members: list[dict], tip: str, files: set[str]) -> None:
    group = {"n": state["next"], "members": members, "files": sorted(files), "status": "building",
             "errors": [], "fixes": 0, "waits": 0, "stale": 0, "wide": False, "by_hand": False, "land_tries": 0,
             "sent": time.time()}
    state["next"] += 1
    save(state)  # first: a number used once is never used again, whatever fails below
    key, branch = key_of(group), branch_of(group)
    WORKTREES.mkdir(parents=True, exist_ok=True)
    try:
        git("worktree", "add", "-q", "-b", branch, str(WORKTREES / key), tip)
        git("push", "--no-verify", "-q", "-u", "origin", branch)
        url = gh("pr", "create", "--draft", "--base", "main", "--head", branch,
                 "--title", title_of(group), "--body", body_of(group))
        group["pr"] = int(url.rstrip("/").rsplit("/", 1)[-1])
    except (RuntimeError, ValueError) as exc:
        dissolve(state, group, f"its PR could not be opened ({exc})")
        return
    state["groups"].append(group)
    for m in members:
        mark(m["task"], "grouped").write_text(key + "\n")
        mark(m["task"], "group-wait").unlink(missing_ok=True)
    save(state)
    say(f"{key}: opened as #{group['pr']} with " + ", ".join(f"#{m['pr']}" for m in members))
    start(state, group, "launch")


def start(state: dict, group: dict, mode: str) -> None:
    """Send the group's branch to be built. A refusal is tried again at each step."""
    key = key_of(group)
    done = run(tool("RELAUNCH", "relaunch-verify.sh"), key, key, mode, CLOUD_VERIFY_WIDE="1" if group["wide"] else "")
    if done.returncode == 0:
        group.update(status="building", sent=time.time())
        group.pop("refused", None)
        save(state)
        return
    said = (done.stdout.strip().splitlines() or ["relaunch-verify.sh failed"])[-1]
    say(f"{key}: not sent to be built ({said})")
    group["status"] = "unsent"
    if time.time() - group.setdefault("refused", time.time()) > GIVE_UP_S:
        dissolve(state, group, f"it could not be sent to be built ({said})")
        return
    save(state)


def clean_up(state: dict, group: dict) -> None:
    """Forget a finished group and remove what this script made for it."""
    key, branch = key_of(group), branch_of(group)
    release(group, group["members"])
    if group in state["groups"]:
        state["groups"].remove(group)
    save(state)
    run("git", "worktree", "remove", "--force", str(WORKTREES / key))
    run("git", "branch", "-D", branch)
    run("git", "push", "--no-verify", "-q", "origin", "--delete", branch)
    for f in STATE.glob(f"{key}.*"):
        f.unlink(missing_ok=True)


def release(group: dict, members: list[dict]) -> None:
    """Let `members` be built by something other than this group."""
    for m in members:
        if read(mark(m["task"], "grouped")) == key_of(group):
            mark(m["task"], "grouped").unlink(missing_ok=True)


def dissolve(state: dict, group: dict, why: str, solo: list[dict] = ()) -> None:
    """Take a group apart. `solo` members are built alone next; the rest can be grouped again."""
    say(f"{key_of(group)}: taken apart, {why}")
    run(tool("REAP", "reap-verify.sh"), key_of(group), "verify-done")
    if group.get("pr") and group["status"] != "closed":
        on_pr(group, "close", "--comment", f"Taken apart: {why}.")
    clean_up(state, group)
    for m in solo:
        alone(m)


def on_pr(group: dict, what: str, *args: str) -> None:
    """A `gh pr` write whose failure changes nothing about what is built."""
    try:
        gh("pr", what, str(group["pr"]), *args)
    except RuntimeError as exc:
        say(f"{key_of(group)}: {exc}")


def alone(member: dict) -> None:
    """Hand a PR back to be built alone, for as long as its head stays this one."""
    mark(member["task"], "group-wait").unlink(missing_ok=True)
    mark(member["task"], "group-solo").write_text(member["head"] + "\n")
    say(f"#{member['pr']} {member['task']}: to be built alone")


def moved(group: dict, prs: dict[int, dict]) -> str | None:
    """Why what was built is no longer what its members' PRs hold, or None."""
    for m in group["members"]:
        pr = prs.get(m["pr"]) or view(m["pr"])
        if pr["state"] != "OPEN":
            return f"#{m['pr']} is {pr['state'].lower()}"
        if pr["headRefOid"] != m["head"]:
            return f"#{m['pr']} has commits the group was not built with"
    return None


def view(pr: int) -> dict:
    return json.loads(gh("pr", "view", str(pr), "--json", "number,state,headRefOid,mergeable,isDraft"))


def watched(key: str) -> bool:
    pid = read(STATE / f"{key}.pid")
    try:
        return bool(pid) and "cloud-verify" in Path(f"/proc/{pid}/cmdline").read_text()
    except OSError:
        return False


def contains(old: str, new: str) -> bool:
    return git_ok("merge-base", "--is-ancestor", old, new)


def tip_of(group: dict) -> str:
    """The group's newest commit, with anything pushed to its branch from elsewhere."""
    theirs = git("rev-parse", f"refs/remotes/origin/{branch_of(group)}")
    if group["status"] == "building" and not mark(key_of(group), "exit").exists():
        return theirs  # its worktree may hold commits of the running build that nobody accepted
    ours = git("rev-parse", f"refs/heads/{branch_of(group)}")
    if contains(theirs, ours):
        return ours
    if contains(ours, theirs):
        return theirs
    both = merge(ours, theirs, f"Merge what was pushed to {branch_of(group)}")
    if both is None:
        raise RuntimeError(f"commits pushed to {branch_of(group)} conflict with its build's fixes")
    return both


def send(state: dict, group: dict, main: str, wide: bool = False, tip: str | None = None, **change: object) -> None:
    """Build a group again in the same PR, on `tip` (its own newest commit) with `main` merged in.

    `change` is what else becomes true of the group, once its branch on origin is at `tip`.
    """
    key, worktree = key_of(group), WORKTREES / key_of(group)
    tip = tip or tip_of(group)
    if not contains(main, tip):
        merged = merge(tip, main, f"Merge main into {branch_of(group)}")
        if merged is None:
            remake(state, group, main, group["members"], "it conflicts with main")
            return
        tip = merged
    if watched(key):
        run(tool("REAP", "reap-verify.sh"), key, "verify-done")
    ready, told = group["status"] == "ready", group["by_hand"]
    if ready:
        # First: a step that fails below would otherwise leave a draft that nothing builds.
        group["status"] = "unsent"
        on_pr(group, "ready", "--undo")
    if ready or told:
        group["by_hand"] = False
        on_pr(group, "edit", "--title", title_of(group), "--body", body_of(group))  # without land.sh's "green"
    # Force: a group laid anew drops commits. Leased on what this step fetched. Before the local
    # branch moves, so that a push that fails leaves the two as they were.
    git("push", "--no-verify", "-q", "--force-with-lease", "origin", f"{tip}:refs/heads/{branch_of(group)}")
    if not worktree.is_dir():
        git("worktree", "prune")
        git("worktree", "add", "-q", str(worktree), branch_of(group))
    if run("git", "reset", "-q", "--hard", tip, cwd=worktree).returncode:
        raise RuntimeError(f"{worktree} could not be put on {tip[:9]}")
    group.update(change, status="unsent", wide=wide, by_hand=False)
    save(state)  # a step killed from here on sends it at the next one
    start(state, group, "retry")


def merged_in(group: dict, members: list[dict], main: str, taken: set[str]) -> tuple[str | None, set[str]]:
    """(the group's tip with its members' new commits merged in, all their files).

    No tip when the group has to be laid anew: a member left it or rewrote its branch, or
    the new commits conflict or reach a file another PR holds."""
    was = {m["pr"]: m["head"] for m in group["members"]}
    new = [m for m in members if m["head"] != was[m["pr"]]]
    files: set[str] = set()
    for m in members:
        mine = files_of(main, m["head"])
        if mine & (files | taken):
            return None, set()
        files |= mine
    if len(members) < len(was) or not new or not all(contains(was[m["pr"]], m["head"]) for m in new):
        return None, set()
    tip: str | None = tip_of(group)
    for head, name in [*((m["head"], f"task/{m['task']} (#{m['pr']})") for m in new), (main, "main")]:
        if tip and not contains(head, tip):
            tip = merge(tip, head, f"Merge {name} into {branch_of(group)}")
    return tip, files


def with_fixes(group: dict, members: list[dict], main: str, tip: str) -> tuple[str, int]:
    """(`tip`, the merge of `members`, with the fixes made in the group so far on top, how many).

    Not in files of a PR that left, and not where a fix no longer applies: the build fixes those."""
    try:
        old = tip_of(group)
    except RuntimeError:
        return tip, 0
    kept = {m["pr"] for m in members}
    gone = {f for m in group["members"] if m["pr"] not in kept for f in files_of(main, m["head"])}
    theirs = {f"^{m['head']}" for m in [*group["members"], *members]}
    count = 0
    for fix in git("rev-list", "--reverse", "--topo-order", "--no-merges", old, f"^{main}", *theirs).splitlines():
        paths = [f for f in git("diff", "--name-only", "--no-renames", f"{fix}^", fix).splitlines()
                 if f not in gone and not generated(f)]
        tree = keep_ours(f"{fix}^", fix, paths) if paths else None
        if tree is None:
            continue
        # As a cherry-pick does: both sides on the fix's own parent, so that only the fix is merged.
        ours, mine = (git("commit-tree", t, "-p", f"{fix}^", "-m", "probe") for t in (f"{tip}^{{tree}}", tree))
        merged = merge(ours, mine, "probe")
        if merged is None or not git("diff", "--name-only", tip, merged):
            continue
        name, mail, when, text = git("log", "-1", "--format=%an%n%ae%n%aI%n%B", fix).split("\n", 3)
        tip = git("commit-tree", f"{merged}^{{tree}}", "-p", tip, "-m", text,
                  GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=mail, GIT_AUTHOR_DATE=when)
        count += 1
    return tip, count


def remake(state: dict, group: dict, main: str, members: list[dict], why: str) -> None:
    """Build a group again with `members`, in the same PR. Whoever no longer fits is released."""
    key = key_of(group)
    taken = {f for g in state["groups"] if g is not group for f in g["files"]}
    carried = 0
    tip, files = merged_in(group, members, main, taken)
    if tip is None:
        members, tip, files = pick(members, main, taken, len(members))
        tip, carried = with_fixes(group, members, main, tip)
    if len(members) < 2:
        dissolve(state, group, f"{why}, and fewer than two PRs are left in it")
        return
    kept = {m["pr"] for m in members}
    out = [m for m in group["members"] if m["pr"] not in kept]
    say(f"{key}: built again, {why}" + "".join(f"; #{m['pr']} is left out" for m in out)
        + (f"; {carried} fix(es) made in it kept" if carried else ""))
    send(state, group, main, tip=tip, members=members, files=sorted(files), errors=[], fixes=0, waits=0, stale=0,
         land_tries=0)
    release(group, out)
    if group in state["groups"]:
        on_pr(group, "edit", "--title", title_of(group), "--body", body_of(group))
        on_pr(group, "comment", "--body", f"Built again: {why}." + "".join(f" #{m['pr']} is left out." for m in out))


def errors_in(key: str) -> list[str]:
    """Where a red build failed, as `file.rs:line`."""
    return sorted(set(SRC_LOC.findall(read(STATE / f"{key}.cloud.verdict").partition("--- errors ---")[2])))


def main_broke(state: dict, group: dict, base: str) -> bool:
    """Whether `main` failed and not the group; if so, each group that shows it waits for `main`."""
    key, mine = key_of(group), set(group["errors"])
    agree = [g for g in state["groups"] if g is not group and mine & set(g["errors"])]
    known = {loc for f in STATE.glob("*.base-red") if f.name != f"{key}.base-red" for loc in SRC_LOC.findall(read(f))}
    shared = mine & known.union(*(g["errors"] for g in agree))
    red = read(STATE / ".main-red")
    if not shared and (not red or code_moved(red, base)):
        return False
    lines = "\n".join(sorted(shared or mine))
    for g in [group, *(g for g in agree if not mark(key_of(g), "base-red").exists())]:
        built_on = read(mark(key_of(g), "base")) or base
        mark(key_of(g), "base-red").write_text(f"{built_on}\n{key_of(g)}\n{lines}\n")
    say(f"{key}: waits for main, which is broken" + (f" at `{min(shared)}`" if shared else ""))
    return True


def failed(state: dict, group: dict, main: str, code: str) -> None:
    """Act on a result that cannot land: wait for `main`, fix it, or take out the PR at fault."""
    key = key_of(group)
    if code == "1":
        marker, exit_file = mark(key, "base-red"), mark(key, "exit")
        if marker.exists() and marker.stat().st_mtime_ns >= exit_file.stat().st_mtime_ns:
            if code_moved(read(marker).split("\n")[0], main) or time.time() - marker.stat().st_mtime > MAIN_WAIT_S:
                say(f"{key}: built again with main as it is now")
                send(state, group, main)
            return
        group["errors"] = errors_in(key)
        if group["waits"] < TRIES and main_broke(state, group, read(mark(key, "base")) or main):
            group["waits"] += 1
            return
    if group["fixes"] < TRIES:
        group["fixes"] += 1
        say(f"{key}: result {code}, sent back to be fixed ({group['fixes']} of {TRIES})")
        send(state, group, main, wide=code == "1" or group["wide"])
        return
    take_out(state, group, main)


def take_out(state: dict, group: dict, main: str) -> None:
    """Part a group that stays red from the PR at fault, or from half of itself when that is unknown."""
    members, named = group["members"], {e.rsplit(":", 1)[0] for e in group["errors"]}
    bad = [m for m in members if any(n == f or n.endswith(f"/{f}") for n in named for f in files_of(main, m["head"]))]
    if bad and len(bad) < len(members):
        remake(state, group, main, [m for m in members if m not in bad], "it stayed red in the PR left out")
        for m in bad:
            alone(m)
        return
    half = (len(members) + 1) // 2
    halves = [members[:half], members[half:]]
    remake(state, group, main, halves[0], "it stayed red, so half of it is built apart")
    for h in halves:
        if len(h) == 1:
            alone(h[0])
    if len(halves[1]) > 1:
        taken = {f for g in state["groups"] for f in g["files"]}
        kept, tip, files = pick(halves[1], main, taken, len(halves[1]))
        if len(kept) > 1:
            launch(state, kept, tip, files)


def tend(state: dict, group: dict, main: str, prs: dict[int, dict], finished: dict[int, str]) -> None:
    """`finished` is the head of each PR the Dispatcher names as ready to be built."""
    key = key_of(group)
    own = prs.get(group["pr"]) or view(group["pr"])
    if own["state"] == "MERGED":
        say(f"{key}: #{group['pr']} merged with " + ", ".join(f"#{m['pr']}" for m in group["members"]))
        clean_up(state, group)
        return
    if own["state"] == "CLOSED":
        # Someone's decision about these PRs together, so they are not put together again.
        group["status"] = "closed"
        dissolve(state, group, "its PR was closed", solo=group["members"])
        return
    why = moved(group, prs)
    if why:
        now = {m["pr"]: prs.get(m["pr"], {}).get("headRefOid") for m in group["members"]}
        remake(state, group, main, [{**m, "head": now[m["pr"]]} for m in group["members"]
                                    if now[m["pr"]] in (m["head"], finished.get(m["pr"], m["head"]))], why)
        return
    if group["status"] == "unsent":
        send(state, group, main, group["wide"])
        return
    if not contains(f"refs/remotes/origin/{branch_of(group)}", f"refs/heads/{branch_of(group)}"):
        say(f"{key}: built again with what was pushed to its branch")
        send(state, group, main, errors=[], fixes=0, waits=0, stale=0)
        return
    if group["status"] == "ready":
        if own.get("mergeable") == "CONFLICTING":
            say(f"{key}: conflicts with main, which is merged in")
            send(state, group, main)
        elif not own.get("isDraft"):
            keep_ready(state, group, finished)
        return
    code = read(STATE / f"{key}.exit")
    if not code:
        launched = STATE / f"{key}.cloud.launched"
        since = max(group["sent"], launched.stat().st_mtime if launched.exists() else 0)
        if not watched(key) and time.time() - since > WATCHER_GRACE_S:
            # 4: that launch is over and will never report. None on record: it died in the queue.
            if launched.exists() and run(tool("CV", "cloud-verify.sh"), "resume", key, key,
                                         cwd=WORKTREES / key).returncode != 4:
                say(f"{key}: resumed its dead watcher")
            else:
                say(f"{key}: its build died unreported, sent again")
                send(state, group, main, group["wide"])
    elif code == "0":
        mark(key, "base-red").unlink(missing_ok=True)
        group.update(errors=[], fixes=0, waits=0)
        land(state, group, main, finished)
    else:
        failed(state, group, main, code)


def land(state: dict, group: dict, main: str, finished: dict[int, str]) -> None:
    # land.sh keeps the body it finds, and this one may have been written by an older version.
    on_pr(group, "edit", "--title", title_of(group), "--body", body_of(group))
    # relaunch-verify.sh counts the builds for `main` before a landing, and forgets them once it
    # landed. `stale` holds those and the ones after it, so the cap passed on is what is left.
    counted = mark(key_of(group), "freshness")
    before = int(read(counted) or 0)
    group["stale"] = max(group["stale"], before)
    done = run(tool("LAND", "land.sh"), key_of(group), key_of(group), title_of(group),
               FRESHNESS_CAP=str(before + 1 if group["stale"] < RETESTS else 0))
    group["stale"] += max(0, int(read(counted) or 0) - before)
    said = (done.stdout.strip().splitlines() or ["land.sh said nothing"])[-1]
    say(f"{key_of(group)}: {said}")
    if "FRESHNESS CAP HIT" in done.stdout:
        by_hand(group, "main kept changing under it, so its build has not seen all of main")
    if done.returncode == 0:
        group.update(status="ready", land_tries=0)
        save(state)
        keep_ready(state, group, finished)
    elif done.returncode != 2:
        group["land_tries"] += 1
        if "conflicts with origin/main" in said or group["land_tries"] >= LAND_TRIES:
            group["land_tries"] = 0
            send(state, group, main)
            return
    save(state)


def by_hand(group: dict, why: str) -> None:
    """Stop building a passed group again for what `main` does, and say so where a person looks."""
    if not group["by_hand"]:
        group["by_hand"] = True
        on_pr(group, "edit", "--title", title_of(group))
        on_pr(group, "comment", "--body",
              f"This passed, but {why}. Merge it with `op-merge.sh {group['pr']}` if that is fine, "
              f"or merge `main` into `{branch_of(group)}` to have it built again.")


def keep_ready(state: dict, group: dict, finished: dict[int, str]) -> None:
    """Build a passed group again when `main` has moved into it since; else it waits to be merged."""
    key = key_of(group)
    if group["by_hand"] or (STATE / ".main-red").exists():
        return
    busy = [m for m in group["members"] if finished.get(m["pr"]) != m["head"]]
    if AUTO_MERGE and busy:
        say(f"{key}: passed, not merged while " + ", ".join(f"#{m['pr']}" for m in busy) + " is held or worked on")
        return
    git("fetch", "-q", "origin", "main")  # a group merged earlier in this step moved it
    main = git("rev-parse", "origin/main")
    base = git("merge-base", main, f"refs/heads/{branch_of(group)}")
    if base != main and run(tool("FRESHNESS", "freshness-reverify-needed.sh"), base, main,
                            cwd=WORKTREES / key).returncode == 0:
        if group["stale"] >= RETESTS:
            by_hand(group, "main kept changing in ways that can affect it since its last build")
            return
        say(f"{key}: main changed since it passed, built again")
        send(state, group, main, stale=group["stale"] + 1)
        return
    if not AUTO_MERGE:
        return
    for left in reversed(range(MERGE_TRIES)):
        done = run(tool("MERGE", "op-merge.sh"), str(group["pr"]))
        if done.returncode != 3 or not left:
            break
        time.sleep(MERGE_PAUSE_S)
    # A merged group is cleaned up at the next step, once GitHub lists its members as merged.
    say(f"{key}: {(done.stdout.strip().splitlines() or ['op-merge.sh said nothing'])[-1]}")


# --- new groups --------------------------------------------------------------

def code_moved(old: str, new: str) -> bool:
    """Whether anything a build reads changed between two commits of `main`."""
    return not git_ok("diff", "--quiet", old, new, "--", ".", ":(exclude)docs", ":(exclude,glob)**/*.md")


def goes_alone(cand: dict, main: str) -> bool:
    """A PR a group cannot help: it needs a conflict resolved, or it is green and can land."""
    if merge(main, cand["head"], "probe") is None:
        return True
    base = read(mark(cand["task"], "base"))
    if read(mark(cand["task"], "exit")) != "0" or not base:
        return False
    return base == main or run(tool("FRESHNESS", "freshness-reverify-needed.sh"), base, main).returncode != 0


def form(state: dict, cands: list[dict], main: str) -> None:
    if (STATE / ".main-red").exists() or any(STATE.glob("op-group-*.base-red")):
        return
    waiting = []
    for cand in sorted(cands, key=lambda c: c["pr"]):
        task = cand["task"]
        if mark(task, "grouped").exists():
            continue
        solo = read(mark(task, "group-solo"))
        if solo == cand["head"]:
            continue
        if solo:
            mark(task, "group-solo").unlink(missing_ok=True)
        if not git_ok("cat-file", "-e", f"{cand['head']}^{{commit}}"):
            continue
        if goes_alone(cand, main):
            alone(cand)
            continue
        wait = mark(task, "group-wait")
        if not wait.exists():
            wait.touch()
        cand["since"] = wait.stat().st_mtime
        waiting.append(cand)
    now = time.time()
    while waiting and sum(g["status"] == "building" for g in state["groups"]) < MAX_OUT:
        taken = {f for g in state["groups"] for f in g["files"]}
        members, tip, files = pick(waiting, main, taken, SIZE)
        if len(members) < 2 or (len(members) < SIZE and now - min(m["since"] for m in members) < WAIT_S):
            break
        waiting = [c for c in waiting if c not in members]
        launch(state, members, tip, files)
    out = any(g["status"] == "building" for g in state["groups"])
    for cand in waiting:
        # While groups are out a file it needs may be held by one, so it waits for that to land.
        if not out and now - cand["since"] >= WAIT_S:
            alone(cand)


def load() -> dict:
    try:
        state = json.loads((STATE / "groups.json").read_text())
    except FileNotFoundError:
        state = {}
    fresh = {"errors": [], "fixes": 0, "waits": 0, "stale": 0, "wide": False, "by_hand": False, "land_tries": 0, "sent": 0}
    return {"next": state.get("next", 1), "groups": [{**fresh, **g} for g in state.get("groups", [])]}


def save(state: dict) -> None:
    tmp = STATE / "groups.json.tmp"
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE / "groups.json")


def step() -> int:
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / ".groups.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            say("another step is running")
            return 0
        if not git_ok("fetch", "-q", "origin"):
            say("cannot fetch origin")
            return 2
        main = git("rev-parse", "origin/main")
        state = load()
        prs = {p["number"]: p for p in json.loads(
            gh("pr", "list", "--state", "open", "--limit", "500", "--json", "number,state,headRefOid,mergeable,isDraft"))}
        candidates = [c for c in json.loads(read(STATE / ".group-candidates.json") or "[]")
                      if prs.get(c["pr"], {}).get("headRefOid") == c["head"]]
        for group in state["groups"]:
            if read(mark(key_of(group), "exit")) == "1":
                group["errors"] = errors_in(key_of(group))  # all first: each is judged by the others'
        for group in list(state["groups"]):
            try:
                tend(state, group, main, prs, {c["pr"]: c["head"] for c in candidates})
            except (RuntimeError, OSError) as exc:
                say(f"{key_of(group)}: left for the next step ({exc})")
        form(state, candidates, main)
        save(state)
    return 0


def check(key: str) -> int:
    group = next((g for g in load()["groups"] if key_of(g) == key), None)
    why = f"{key} is not a group this machine knows" if group is None else moved(group, {})
    print(why or f"{key}: every member is as it was built")
    return 1 if why else 0


def status() -> int:
    groups = load()["groups"]
    for g in groups:
        doing = "ready to merge" if g["status"] == "ready" else g["status"]
        if g["by_hand"]:
            doing = "main has moved"
        if mark(key_of(g), "base-red").exists():
            doing = "waits for main"
        print(f"{key_of(g)}  #{g['pr']}  {doing:14}  " + " ".join(f"#{m['pr']}" for m in g["members"]))
    print(f"{len(groups)} group(s), {len(list(STATE.glob('*.group-wait')))} PR(s) waiting")
    return 0


def main(argv: list[str]) -> int:
    if argv == ["step"]:
        return step()
    if argv == ["status"]:
        return status()
    if len(argv) == 2 and argv[0] == "check":
        return check(argv[1])
    print("usage: group_prs.py step | check <key> | status", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
