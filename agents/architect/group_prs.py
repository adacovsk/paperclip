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
landing scripts refuse to resolve a group's conflict (branch-of.sh `is_group`), and
this one dissolves it instead and groups its members again on the new `main`.

WHAT GOES IN. The Dispatcher names the candidates (finished, reviewed, with no build
out) in `.group-candidates.json`. Oldest first, a PR joins when it merges cleanly and
shares no file with the group or with another open group. Generated files are exempt:
they conflict in nearly every pair, and the build regenerates them. A group
leaves when it is full, or when its oldest member has waited GROUP_WAIT_S. A candidate
with nothing to join by then is built alone, and so at once is one that conflicts with
`main` (its build resolves that) or whose green build `main` has not touched (it lands).

WHEN IT FAILS. The group splits in half and both halves are built; a half of one is
handed back to be built alone, where its own red result goes to the Architect as any
other does. If both halves fail at one shared location, no member is to blame: `main`
is. Both are dissolved, one member of each is built alone so the usual base-red
record files a repair, and no group leaves until `main` moves in something a build reads.

A member whose PR closes or whose head moves dissolves its group, because what was
built is no longer what was reviewed.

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
Exit:   0 done, 1 check failed, 2 usage or an unreadable origin.
Env:    PAPERCLIP_PROJECT (required), XDG_CACHE_HOME, GROUP_SIZE (8), GROUP_MAX_OUT (4),
        GROUP_WAIT_S (2700), GROUP_GENERATED (path prefix, default assets/schemas/),
        GROUP_GH / GROUP_RELAUNCH / GROUP_LAND / GROUP_CV / GROUP_REAP / GROUP_FRESHNESS
        (test seams).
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
    return f"Group {group['n']}: {len(group['members'])} PRs, built together"


def body_of(group: dict) -> str:
    listed = "\n".join(f"- #{m['pr']} {m['title']}" for m in group["members"])
    return (
        f"Merging this PR merges each of these:\n\n{listed}\n\n"
        "Each was reviewed on its own PR. They share no file except generated ones, and this "
        "branch is their merge onto `main`, built once.\n\n"
        "To leave one out, close its PR: the group is taken apart and the rest are grouped again.\n"
    )


def launch(state: dict, members: list[dict], tip: str, files: set[str], split_of: int | None = None) -> None:
    group = {"n": state["next"], "members": members, "files": sorted(files), "status": "building",
             "split_of": split_of, "retried": False, "land_tries": 0}
    state["next"] += 1
    save(state)  # first: a number used once is never used again, whatever fails below
    key, branch = key_of(group), branch_of(group)
    worktree = WORKTREES / key
    WORKTREES.mkdir(parents=True, exist_ok=True)
    try:
        git("worktree", "add", "-q", "-b", branch, str(worktree), tip)
        git("push", "--no-verify", "-q", "-u", "origin", branch)
        url = gh("pr", "create", "--draft", "--base", "main", "--head", branch,
                 "--title", title_of(group), "--body", body_of(group))
        group["pr"] = int(url.rstrip("/").rsplit("/", 1)[-1])
        state["groups"].append(group)
        for m in members:
            mark(m["task"], "grouped").write_text(key + "\n")
            mark(m["task"], "group-wait").unlink(missing_ok=True)
        save(state)
        done = run(tool("RELAUNCH", "relaunch-verify.sh"), key, key, "launch")
        if done.returncode:
            raise RuntimeError((done.stdout.strip().splitlines() or ["relaunch-verify.sh failed"])[-1])
    except (RuntimeError, ValueError) as exc:
        dissolve(state, group, f"it could not be launched ({exc})")
        return
    say(f"{key}: launched as #{group['pr']} with " + ", ".join(f"#{m['pr']}" for m in members))


def clean_up(state: dict, group: dict) -> None:
    """Forget a finished group and remove what this script made for it."""
    key, branch = key_of(group), branch_of(group)
    for m in group["members"]:
        if read(mark(m["task"], "grouped")) == key:
            mark(m["task"], "grouped").unlink(missing_ok=True)
    if group in state["groups"]:
        state["groups"].remove(group)
    save(state)
    run("git", "worktree", "remove", "--force", str(WORKTREES / key))
    run("git", "branch", "-D", branch)
    run("git", "push", "--no-verify", "-q", "origin", "--delete", branch)
    for f in STATE.glob(f"{key}.*"):
        f.unlink(missing_ok=True)


def dissolve(state: dict, group: dict, why: str, solo: list[dict] = ()) -> None:
    """Take a group apart. `solo` members are built alone next; the rest can be grouped again."""
    say(f"{key_of(group)}: taken apart, {why}")
    run(tool("REAP", "reap-verify.sh"), key_of(group), "verify-done")
    if group.get("pr") and group["status"] != "closed":
        try:
            gh("pr", "close", str(group["pr"]), "--comment", f"Taken apart: {why}.")
        except RuntimeError as exc:
            say(f"{key_of(group)}: #{group['pr']} not closed ({exc})")
    clean_up(state, group)
    for m in solo:
        alone(m)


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
    return json.loads(gh("pr", "view", str(pr), "--json", "number,state,headRefOid,mergeable"))


def watched(key: str) -> bool:
    pid = read(STATE / f"{key}.pid")
    try:
        return bool(pid) and "cloud-verify" in Path(f"/proc/{pid}/cmdline").read_text()
    except OSError:
        return False


def main_is_red() -> bool:
    return (STATE / ".main-red").exists()


def split(state: dict, group: dict, main: str) -> None:
    """Build a failed group's halves, or settle that `main` failed and not its members."""
    key, members = key_of(group), group["members"]
    verdict = read(STATE / f"{key}.cloud.verdict")
    errors = set(SRC_LOC.findall(verdict.split("--- errors ---", 1)[-1])) if "--- errors ---" in verdict else set()
    parent = group["split_of"]
    if main_is_red():
        dissolve(state, group, "main is red, so its failure says nothing about its members")
        return
    if parent is not None:
        sibling = state["reds"].pop(str(parent), None)
        if sibling and errors & set(sibling["errors"]):
            state["red_main"] = main
            where = sorted(errors & set(sibling["errors"]))[0]
            dissolve(state, group, f"both halves failed at `{where}`, so main is broken there", solo=members[:1])
            # The sibling was already split on its own result; its halves would fail there too.
            for other in [g for g in state["groups"] if g["split_of"] == sibling["n"]]:
                dissolve(state, other, f"main is broken at `{where}`", solo=other["members"][:1])
            return
        state["reds"][str(parent)] = {"n": group["n"], "errors": sorted(errors)}
    half = (len(members) + 1) // 2
    halves = [members[:half], members[half:]]
    dissolve(state, group, "its build failed; its halves are built next",
             solo=[h[0] for h in halves if len(h) == 1])
    for h in halves:
        if len(h) == 1:
            continue
        kept, tip, files = pick(h, main, set(), len(h))
        if len(kept) > 1:
            launch(state, kept, tip, files, split_of=group["n"])
        elif kept:
            alone(kept[0])


def tend(state: dict, group: dict, main: str, prs: dict[int, dict]) -> None:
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
        dissolve(state, group, why)
        return
    if group["status"] == "ready":
        if own.get("mergeable") == "CONFLICTING":
            dissolve(state, group, "it conflicts with main")
        return
    code = read(STATE / f"{key}.exit")
    if not code:
        launched = STATE / f"{key}.cloud.launched"
        if not watched(key) and launched.exists() and time.time() - launched.stat().st_mtime > WATCHER_GRACE_S:
            run(tool("CV", "cloud-verify.sh"), "resume", key, key, cwd=WORKTREES / key)
            say(f"{key}: resumed its dead watcher")
        return
    if code == "0":
        land(state, group)
    elif code == "1":
        split(state, group, main)
    elif not group["retried"]:
        group["retried"] = True
        save(state)
        done = run(tool("RELAUNCH", "relaunch-verify.sh"), key, key, "retry")
        say(f"{key}: result {code}, sent again (exit {done.returncode})")
    else:
        # Twice without a judgement. Split, so one member the build cannot handle does
        # not hold the others.
        split(state, group, main)


def land(state: dict, group: dict) -> None:
    done = run(tool("LAND", "land.sh"), key_of(group), key_of(group), title_of(group))
    said = (done.stdout.strip().splitlines() or ["land.sh said nothing"])[-1]
    say(f"{key_of(group)}: {said}")
    if done.returncode == 0:
        group["status"] = "ready"
    elif done.returncode != 2:
        group["land_tries"] += 1
        if "conflicts with origin/main" in said or group["land_tries"] >= LAND_TRIES:
            dissolve(state, group, f"it could not land ({said})")
            return
    save(state)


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
    if state.get("red_main") and not code_moved(state["red_main"], main):
        return
    state.pop("red_main", None)
    if main_is_red():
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
    return {"next": 1, "groups": [], "reds": {}, **state}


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
            gh("pr", "list", "--state", "open", "--limit", "500", "--json", "number,state,headRefOid,mergeable"))}
        for group in list(state["groups"]):
            if group not in state["groups"]:
                continue  # taken apart with its sibling
            try:
                tend(state, group, main, prs)
            except RuntimeError as exc:
                say(f"{key_of(group)}: left for the next step ({exc})")
        open_halves = {str(g["split_of"]) for g in state["groups"]}
        state["reds"] = {parent: red for parent, red in state["reds"].items() if parent in open_halves}
        candidates = json.loads(read(STATE / ".group-candidates.json") or "[]")
        form(state, [c for c in candidates if prs.get(c["pr"], {}).get("headRefOid") == c["head"]], main)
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
        print(f"{key_of(g)}  #{g['pr']}  {g['status']:8}  " + " ".join(f"#{m['pr']}" for m in g["members"]))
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
