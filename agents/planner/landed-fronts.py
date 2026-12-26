#!/usr/bin/env python3
"""List the roadmap fronts whose work is already on main, for the Planner's prune.

WHY. The prune had no list to work from. A fire judged each front by reading its
paths' history, a couple of hundred fronts at a time, and kept missing some: fronts
that had merged under their own title days earlier stayed in the index as open work.
Work that lands outside the pipeline was missed more often still, because it leaves
no task to look up; an operator's branch that fixes an issue names the issue, never
the section.

So this reads what main and GitHub already record:

  LANDED  a merged PR carries the front's own title, or came from the task its
          `claimed` marker names: delete it
  CHECK   no such PR, but every issue the front names is closed as completed. One
          issue can feed several fronts and close with the first, so hold the
          done-when against main before deleting
  SLICE   either, on a front that is worked in slices: name the next slice, or
          delete it if none is left

A front it does not list may still be finished.

Usage:  landed-fronts.py [--json]
Exit:   0 listed, 2 the roadmap or GitHub could not be read
Env:    PAPERCLIP_PROJECT (required); reads origin/main as last fetched
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys

FRONT = re.compile(r"^- \*\*§(\d+(?:\.\d+)+)\*\*(.*)$", re.M)
SECTION = re.compile(r"^### (\d+(?:\.\d+)+)\b.*?(?=^#{1,3} |\Z)", re.M | re.S)
CLAIMED = re.compile(r"claimed:\s*([A-Z][A-Z0-9]*-\d+)")
ISSUE = re.compile(r"(?<![\w/#])#(\d+)\b")
MERGE = re.compile(r"Merge pull request #(\d+) from [^/\s]+/(\S+)")
#: The operator's merge script writes the PR title into the subject and names no branch.
OP_MERGE = re.compile(r"Merge #(\d+): (.*)")
#: A front worked in slices says so, or owns an allowlist that drains file by file.
SLICED = re.compile(r"\bslices?\b|<!-- owns:", re.I)
NEXT = re.compile(r"\bnext\b", re.I)
#: The Planner's own branches name sections they add; that is not work landing.
OWN_BRANCHES = ("planner/",)
#: Enough of a title to tell two fronts apart, short of where a filing may be reworded.
TITLE_CHARS = 50


def words(title: str) -> str:
    title = re.sub(r"\(see §.*", "", title)
    title = re.sub(r"§\d+(?:\.\d+)*\s*[—–-]?", " ", title)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", title.lower()).split())


def lead(rest: str) -> str:
    """The front's bold imperative, which is the title its task and PR carry."""
    found = re.search(r"\*\*(.+?)\*\*\s*(?:<!--|$)", rest)
    return found.group(1) if found else rest


def fronts(roadmap: str) -> list[dict]:
    bodies = {m.group(1): m.group(0) for m in SECTION.finditer(roadmap)}
    out = []
    for m in FRONT.finditer(roadmap):
        number, rest = m.groups()
        stub = bodies.get(number, "")
        title = lead(rest)
        out.append({
            "section": number,
            "title": title,
            "claimed": CLAIMED.findall(rest),
            "issues": sorted({int(n) for n in ISSUE.findall(rest + "\n" + stub)}),
            "sliced": bool(NEXT.search(title) or SLICED.search(stub)),
        })
    return out


def merges(log: str) -> list[dict]:
    """PRs from `git log --merges --format=%s%x1f%b%x1e`, newest first."""
    out = []
    for record in log.split("\x1e"):
        subject, _, body = record.strip("\n").partition("\x1f")
        m = MERGE.match(subject)
        if m and not m.group(2).startswith(OWN_BRANCHES):
            out.append({"pr": int(m.group(1)), "branch": m.group(2), "title": (body.splitlines() or [""])[0]})
        elif op := OP_MERGE.match(subject):
            out.append({"pr": int(op.group(1)), "branch": "", "title": op.group(2)})
    return out


def evidence(front: dict, prs: list[dict], completed: dict[int, bool | None]) -> tuple[str, str] | None:
    """(LANDED | CHECK | SLICE, why), or None when nothing says this front landed."""
    own = words(front["title"])[:TITLE_CHARS]
    why = None
    for pr in prs:
        task = pr["branch"].rsplit("/", 1)[-1]
        if own and f"§{front['section']} " in pr["title"] and words(pr["title"])[:TITLE_CHARS] == own:
            why = "LANDED", f"PR #{pr['pr']} merged under its title"
        elif task in front["claimed"]:
            why = "LANDED", f"PR #{pr['pr']} merged from its task {task}"
        if why:
            break
    issues = [n for n in front["issues"] if completed.get(n) is not None]
    if not why and issues and all(completed[n] for n in issues):
        why = "CHECK", "closed as completed: " + ", ".join(f"#{n}" for n in issues)
    return ("SLICE", why[1]) if why and front["sliced"] else why


def issue_completed(project: str, number: int) -> bool | None:
    """Whether the issue closed as completed; None for a PR and for a number that is no issue (a colour, an anchor)."""
    out = subprocess.run(
        ["gh", "api", f"repos/{{owner}}/{{repo}}/issues/{number}", "--jq",
         'if .pull_request then null else .state == "closed" and .state_reason == "completed" end'],
        cwd=project, capture_output=True, text=True, timeout=60)
    if out.returncode:
        if "404" in out.stderr or "410" in out.stderr:
            return None
        raise subprocess.CalledProcessError(out.returncode, "gh api issues", out.stdout, out.stderr)
    return {"true": True, "false": False}.get(out.stdout.strip())


def git(project: str, *args: str) -> str:
    return subprocess.run(["git", "-C", project, *args], check=True, capture_output=True, text=True, timeout=120).stdout


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    project = os.environ["PAPERCLIP_PROJECT"]
    try:
        index = fronts(git(project, "show", "origin/main:docs/ROADMAP.md"))
        prs = merges(git(project, "log", "origin/main", "--merges", "--since=90 days ago", "--format=%s%x1f%b%x1e"))
        numbers = sorted({n for f in index for n in f["issues"]})
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            completed = dict(zip(numbers, pool.map(lambda n: issue_completed(project, n), numbers)))
    except (OSError, subprocess.SubprocessError) as exc:
        detail = (getattr(exc, "stderr", None) or str(exc)).strip().splitlines()
        print(f"landed-fronts: could not read main or GitHub: {detail[0] if detail else exc}", file=sys.stderr)
        return 2
    if not index:
        print("landed-fronts: no fronts found in docs/ROADMAP.md; refusing to read that as none", file=sys.stderr)
        return 2
    found = [{**f, "kind": hit[0], "why": hit[1]} for f in index if (hit := evidence(f, prs, completed))]
    if args.json:
        print(json.dumps(found, indent=1))
        return 0
    kinds = ("LANDED", "CHECK", "SLICE")
    for f in sorted(found, key=lambda f: kinds.index(f["kind"])):
        print(f"{f['kind']:<6}  §{f['section']}  {f['why']}  | {f['title'][:90]}")
    counts = [sum(f["kind"] == k for f in found) for k in kinds]
    print(f"{counts[0]} landed, {counts[1]} to check, {counts[2]} with a landed slice, of {len(index)} fronts")
    return 0


if __name__ == "__main__":
    sys.exit(main())
