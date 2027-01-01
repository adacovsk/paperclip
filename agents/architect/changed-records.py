#!/usr/bin/env python3
"""List the data records a task changed, as the file each would have to itself.

Usage: changed-records.py <base> <launched-head>     (inside the worktree)

Prints one `<lang>/<dataset>/<key>.<suffix>.json` line per record that differs
between the two commits, for every `assets/packs/<pack>/data/<lang>/<dataset>/`
file in the diff. `accept_cloud_work` reads it in resolve mode. Main lays each
record out as its own file in the pack that ships it, and a branch forked before
that edited a shared file (`level_05.spells.json`), so a correct resolution writes
a path the task's diff never named. git sees no rename there, and a record only
the task adds was never in main's split. The record key is what both sides share.
The pack is left out on purpose: main moved records between packs in that change.
"""
import json
import re
import subprocess
import sys

DATA = re.compile(r"assets/packs/[^/]+/data/([^/]+)/([^/]+)/[^/]+?\.([^/]+)\.json")


def git(*args: str) -> str:
    done = subprocess.run(["git", *args], capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else ""


def records(commit: str, path: str) -> dict:
    """The records of a data file: the entries of its top-level tables."""
    try:
        data = json.loads(git("show", f"{commit}:{path}") or "{}")
    except ValueError:
        return {}
    tables = data.values() if isinstance(data, dict) else []
    return {key: value for table in tables if isinstance(table, dict) for key, value in table.items()}


def main() -> None:
    base, head = sys.argv[1:3]
    found = set()
    for path in git("diff", "--no-renames", "--name-only", base, head).splitlines():
        match = DATA.fullmatch(path)
        if not match:
            continue
        lang, dataset, suffix = match.groups()
        before, after = records(base, path), records(head, path)
        for key in before.keys() | after.keys():
            if before.get(key) != after.get(key):
                found.add(f"{lang}/{dataset}/{key}.{suffix}.json")
    print("\n".join(sorted(found)))


if __name__ == "__main__":
    main()
