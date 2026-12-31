#!/usr/bin/env python3
"""Which tasks already claim a roadmap section — the duplicate-dispatch check.

Usage:
    section-claims.py <section> --title <candidate title> [--exclude AA-<n>] [--days 7]
        [--issues-json FILE]

Prints one line per claiming task and exits:
    0  no claim — the candidate may be filed or promoted
    1  claimed — do not file; at promotion, the candidate is the duplicate
    2  the task list could not be read — treat as claimed (fail closed)

A task claims `<section>` when it is live (any status but `cancelled`, or `done` within
`--days`) and any of these holds:

* its title or body names `§<section>` (or a `Section: §<section>` line);
* its normalised title equals the candidate's, or one contains the other.

The title match exists because a task can be filed with no section at all: the second
task for §4.1020 carried neither `§4.1020` nor a `Source:` anchor, only the first task's
title without its `(§4.1020)` suffix. A section-number search cannot see that task, and
it reached an open PR beside the first one.

A live task also claims every section one of its ancestors names, whatever its own
title says and whatever the ancestor's status. A Reviewer's follow-up is filed as a
child, titled for the change rather than the section, and can deliver the section on its
own: "Basic Finisher via Finishing Precision" shipped §4.3408 under a parent that was
cancelled, and the section's re-filing, which no search by number or title could tie to
that child, was built a second time beside it. The candidate's own subtree is excluded
with the candidate.

Stage subtasks (`Review:`, `Verify:`, `ci-fix:`, `Rebase `) are part of their parent's
claim, not claims of their own, and are ignored. They are told apart by title, not by
`parentId`: a Reviewer files its follow-up work as a child of the task it reviewed, and
that child claims its section like any top-level task. Skipping every parented task hid
those follow-ups, and the Planner filed each of their sections a second time.

A multi-slice front is meant to have several tasks — "overlap is the slice, not the
section number" — so pass `--slice` for one. It then admits one slice *in flight* at a
time: any not-yet-`done` task on the section claims it, open PR included, while a `done`
slice claims it only if it names one of the candidate's `--paths`. One-at-a-time is the
rule because an open-ended front ("the next dozen files") does not say which files a slice
takes; the Worker picks them, so two slices in flight at once pick the same dozen. That is
how §4.990 produced two PRs over identical files.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API = os.environ.get("PAPERCLIP_API_URL", "http://localhost:3100").rstrip("/")

#: Words that differ between two filings of the same front without changing what it is.
_NOISE = re.compile(r"\(§\s*\d+(?:\.\d+)*\)|§\s*\d+(?:\.\d+)*\s*[—–-]?|`|\*\*")


#: Title prefixes of the pipeline's stage subtasks — the Dispatcher's `STAGE_PREFIXES`.
STAGE_PREFIXES = ("Review:", "Verify:", "ci-fix:", "Rebase ")


def is_stage(issue: dict) -> bool:
    return issue.get("title", "").startswith(STAGE_PREFIXES)


def normalise(title: str) -> str:
    t = _NOISE.sub(" ", title.lower())
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


def fetch(query: str) -> list[dict]:
    return fetch_query({"q": query})


def fetch_query(params: dict[str, str]) -> list[dict]:
    url = f"{API}/api/issues?" + urllib.parse.urlencode(params)
    headers = {}
    if key := os.environ.get("PAPERCLIP_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
        data = json.load(r)
    return data if isinstance(data, list) else data.get("issues", [])


def is_live(issue: dict, days: int, now: datetime) -> bool:
    status = issue.get("status")
    if status == "cancelled":
        return False
    if status != "done":
        return True
    stamp = issue.get("completedAt") or issue.get("updatedAt") or ""
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return True  # an unreadable date is not evidence the claim lapsed
    return now - when <= timedelta(days=days)


def issue_text(issue: dict) -> str:
    return f"{issue.get('title', '')}\n{issue.get('description') or ''}"


#: How far up a parent chain a claim is inherited: a follow-up of a follow-up of the
#: section's task. Deeper than that the lineage is not evidence of the same front.
MAX_DEPTH = 3


def lineage(issue: dict, by_key: dict[str, dict]) -> list[dict]:
    """The issue, then its ancestors that are in the task list, nearest first."""
    line, seen = [issue], {id(issue)}
    while len(line) <= MAX_DEPTH:
        parent = by_key.get(line[-1].get("parentId") or "")
        if parent is None or id(parent) in seen:
            break
        line.append(parent)
        seen.add(id(parent))
    return line


def descendants(roots: list[dict], children_of) -> list[dict]:
    """Every task below `roots`, to `MAX_DEPTH` levels, fetched through `children_of`."""
    out, level = [], roots
    for _ in range(MAX_DEPTH):
        level = [child for parent in level if parent.get("id") for child in children_of(parent["id"])]
        if not level:
            break
        out.extend(level)
    return out


def claims(issues: list[dict], section: str, title: str, exclude: str | None,
           days: int, now: datetime, slice_paths: list[str] | None = None) -> list[tuple[dict, str]]:
    sec = re.compile(rf"§\s*{re.escape(section)}(?![\d.])")
    want = normalise(title)
    by_key = {key: issue for issue in issues for key in (issue.get("id"), issue.get("identifier")) if key}
    found: dict[str, tuple[dict, str]] = {}
    for issue in issues:
        ident = issue.get("identifier", "")
        if ident in found or not is_live(issue, days, now) or is_stage(issue):
            continue
        line = lineage(issue, by_key)
        if any(a.get("identifier") == exclude for a in line):
            continue
        text = issue_text(issue)
        why = f"names §{section}"
        if not sec.search(text):
            naming = next((a for a in line[1:] if sec.search(issue_text(a))), None)
            if naming is not None:
                text = f"{text}\n{issue_text(naming)}"
                why = f"child of {naming.get('identifier')}, which names §{section}"
        have = normalise(issue.get("title", ""))
        if sec.search(text):
            if slice_paths is None:
                found[ident] = (issue, why)
            elif issue.get("status") != "done":
                found[ident] = (issue, f"slice of §{section} still in flight")
            elif shared := [p for p in slice_paths if p in text]:
                found[ident] = (issue, f"done slice of §{section} already took {shared[0]}")
            continue
        if want and have and (want == have or want in have or have in want):
            found[ident] = (issue, "same title")
    return list(found.values())


def claim_line(issue: dict, why: str) -> str:
    return f"{issue.get('identifier')}\t{issue.get('status')}\t{why}\t{issue.get('title', '')[:90]}"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("section", help="roadmap section number, e.g. 4.1020 (a leading § is ignored)")
    p.add_argument("--title", required=True, help="the candidate task's title")
    p.add_argument("--exclude", help="the candidate's own identifier, when it already exists")
    p.add_argument("--days", type=int, default=7, help="how long a done task keeps its claim")
    p.add_argument("--slice", action="store_true", help="the section is a multi-slice front")
    p.add_argument("--paths", nargs="*", default=[], help="the candidate's Where: paths (with --slice)")
    p.add_argument("--issues-json", help="read the task list from FILE instead of the API (tests)")
    args = p.parse_args(argv)
    section = args.section.lstrip("§").strip()

    try:
        if args.issues_json:
            with open(args.issues_json, encoding="utf-8") as fh:
                issues = json.load(fh)
        else:
            # Two narrow searches, not one listing: by section number, and by the
            # title's leading words (which a section-less duplicate still shares).
            words = " ".join(normalise(args.title).split()[:5])
            issues = fetch(section) + (fetch(words) if words else [])
            # The section's tasks, cancelled ones included, then everything filed under
            # them: a child that never names the section still claims it.
            sec = re.compile(rf"§\s*{re.escape(section)}(?![\d.])")
            roots = [i for i in issues if sec.search(issue_text(i))]
            issues += descendants(roots, lambda pid: fetch_query({"parentId": pid}))
    except (OSError, ValueError) as exc:
        print(f"section-claims: cannot read tasks ({exc}) — treat §{section} as claimed", file=sys.stderr)
        return 2

    found = claims(issues, section, args.title, args.exclude, args.days, datetime.now(timezone.utc),
                   args.paths if args.slice else None)
    for issue, why in found:
        print(claim_line(issue, why))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
