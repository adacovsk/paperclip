"""Tests for group_prs.py against a throwaway repo; only `gh` and the build scripts are stubbed.

Run: python3 -m unittest agents/architect/group_prs_test.py
"""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_spec = importlib.util.spec_from_file_location("group_prs", Path(__file__).with_name("group_prs.py"))
groups = importlib.util.module_from_spec(_spec)
sys.modules["group_prs"] = groups
_spec.loader.exec_module(groups)

#: PRs live in $STUB/prs.json as {number: {state, head (branch), ...}}; a head's sha is read from origin.
GH = '''#!/usr/bin/env python3
import json, os, subprocess, sys
stub = os.environ["STUB"]; path = stub + "/prs.json"
prs = json.load(open(path)); a = sys.argv[1:]
def sha(b): return subprocess.run(["git", "-C", stub + "/origin.git", "rev-parse", "refs/heads/" + b], capture_output=True, text=True).stdout.strip()
def row(n): p = prs[n]; return {"number": int(n), "state": p["state"], "headRefOid": p.get("sha") or sha(p["head"]), "mergeable": p.get("mergeable", "MERGEABLE")}
if a[1] == "list": print(json.dumps([row(n) for n in prs if prs[n]["state"] == "OPEN"]))
elif a[1] == "view": print(json.dumps(row(a[2])))
elif a[1] == "create":
    if os.path.exists(stub + "/no-create"): sys.exit(1)
    n = str(max(map(int, prs)) + 1)
    prs[n] = {"state": "OPEN", "head": a[a.index("--head") + 1], "body": a[a.index("--body") + 1]}
    print("https://x/pull/" + n)
elif a[1] == "close": prs[a[2]].update(state="CLOSED", sha=sha(prs[a[2]]["head"]), said=a[a.index("--comment") + 1])
json.dump(prs, open(path, "w"))
'''


class Group(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.proj, self.origin = self.dir / "proj", self.dir / "origin.git"
        self.state = self.dir / "cache" / "paperclip-verify"
        self.state.mkdir(parents=True)
        (self.dir / "gh").write_text(GH)
        self.stub("relaunch", 'echo "relaunch $*" >> $STUB/calls; exit $(cat $STUB/relaunch.rc 2>/dev/null || echo 0)')
        self.stub("land", 'echo "land $*" >> $STUB/calls; cat $STUB/land.says 2>/dev/null; exit $(cat $STUB/land.rc 2>/dev/null || echo 0)')
        self.stub("other", 'echo "$(basename $0) $*" >> $STUB/calls')
        self.stub("fresh", "exit 0")
        os.chmod(self.dir / "gh", 0o755)
        env = {"PAPERCLIP_PROJECT": str(self.proj), "STUB": str(self.dir), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "GROUP_GH": str(self.dir / "gh"),
               "GROUP_RELAUNCH": str(self.dir / "relaunch"), "GROUP_LAND": str(self.dir / "land"),
               "GROUP_CV": str(self.dir / "other"), "GROUP_REAP": str(self.dir / "other"),
               "GROUP_FRESHNESS": str(self.dir / "fresh")}
        for patch in (mock.patch.dict(os.environ, env), mock.patch.object(groups, "STATE", self.state),
                      mock.patch.object(groups, "WORKTREES", self.dir / "wt"), mock.patch.object(groups, "WAIT_S", 0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.sh("git", "init", "-q", "--bare", "-b", "main", str(self.origin), cwd=self.dir)
        self.sh("git", "clone", "-q", str(self.origin), str(self.proj), cwd=self.dir)
        self.prs({})
        self.commit("main", {"base.rs": "base\n", "assets/schemas/s.json": "one\ntwo\nthree\n", "docs/a.md": "a\n"})

    def stub(self, name, body):
        path = self.dir / name
        path.write_text(f"#!/usr/bin/env bash\n{body}\n")
        path.chmod(0o755)

    def sh(self, *args, cwd=None):
        return subprocess.run(args, cwd=cwd or self.proj, check=True, capture_output=True, text=True).stdout.strip()

    def prs(self, value=None):
        path = self.dir / "prs.json"
        if value is not None:
            path.write_text(json.dumps(value))
        return json.loads(path.read_text())

    def commit(self, branch, files, push=True, start="origin/main"):
        """Commit `files` on `branch` (made from `start` when new), leaving the project detached."""
        exists = subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/heads/{branch}"], cwd=self.proj,
                                capture_output=True).returncode == 0
        empty = not self.sh("git", "for-each-ref", "refs/remotes")
        self.sh("git", "checkout", "-q", *([branch] if exists else ["-B", branch] + ([] if empty else [start])))
        for name, text in files.items():
            path = self.proj / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.sh("git", "add", *files)
        self.sh("git", "commit", "-qm", f"{branch}: {' '.join(files)}")
        if push:
            self.sh("git", "push", "-q", "-u", "origin", branch)
        sha = self.sh("git", "rev-parse", "HEAD")
        self.sh("git", "checkout", "-q", "--detach")
        return sha

    def task(self, n, files=None):
        head = self.commit(f"task/T-{n}", files or {f"f{n}.rs": f"{n}\n"})
        self.prs({**self.prs(), str(n): {"state": "OPEN", "head": f"task/T-{n}"}})
        return head

    def step(self, *numbers):
        listed = self.prs()
        heads = {n: self.sh("git", "-C", str(self.origin), "rev-parse", f"refs/heads/task/T-{n}") for n in numbers}
        (self.state / ".group-candidates.json").write_text(json.dumps(
            [{"task": f"T-{n}", "pr": n, "head": heads[n], "title": f"Title {n}"} for n in numbers if str(n) in listed]))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = groups.step()
        self.out = out.getvalue()
        self.assertEqual(code, 0, self.out)
        return [[m["pr"] for m in g["members"]] for g in groups.load()["groups"]]

    def result(self, n, code, errors=()):
        (self.state / f"op-group-{n}.exit").write_text(f"{code}\n")
        (self.state / f"op-group-{n}.cloud.verdict").write_text("result: x\n--- errors ---\n" + "\n".join(errors))

    def marked(self, kind):
        return sorted(p.name.split(".")[0] for p in self.state.glob(f"*.{kind}"))

    def calls(self):
        path = self.dir / "calls"
        return path.read_text().splitlines() if path.exists() else []


class Forming(Group):
    def test_a_group_is_one_branch_holding_every_members_head(self):
        heads = [self.task(n) for n in (1, 2, 3)]
        self.assertEqual(self.step(1, 2, 3), [[1, 2, 3]])
        self.sh("git", "fetch", "-q", "origin")
        for head in heads:
            self.sh("git", "merge-base", "--is-ancestor", head, "origin/op/group-1")
        self.assertIn("relaunch op-group-1 op-group-1 launch", self.calls())
        self.assertEqual(self.marked("grouped"), ["T-1", "T-2", "T-3"])
        self.assertEqual(self.marked("group-wait"), [])
        self.assertIn("- #2 Title 2", self.prs()["4"]["body"])

    def test_prs_editing_one_file_are_not_grouped(self):
        self.task(1)
        self.task(2, {"f1.rs": "1\n", "x.rs": "x\n"})
        self.task(3)
        self.assertEqual(self.step(1, 2, 3), [[1, 3]])
        self.assertEqual(self.marked("group-wait"), ["T-2"])

    def test_a_file_an_open_group_holds_is_not_put_in_another(self):
        for n in (1, 2):
            self.task(n)
        self.step(1, 2)
        self.task(4, {"f1.rs": "1\n"})
        self.task(5)
        self.assertEqual(self.step(1, 2, 4, 5), [[1, 2]])

    def test_a_conflict_in_a_generated_file_does_not_keep_prs_apart(self):
        self.task(1, {"a.rs": "a\n", "assets/schemas/s.json": "one\nA\nthree\n"})
        self.task(2, {"b.rs": "b\n", "assets/schemas/s.json": "one\nB\nthree\n"})
        self.assertEqual(self.step(1, 2), [[1, 2]])
        self.sh("git", "fetch", "-q", "origin")
        self.assertEqual(self.sh("git", "show", "origin/op/group-1:assets/schemas/s.json"), "one\nA\nthree")

    def test_a_full_group_leaves_at_once_and_a_short_one_waits(self):
        for n in (1, 2, 3):
            self.task(n)
        with mock.patch.object(groups, "WAIT_S", 3600), mock.patch.object(groups, "SIZE", 2):
            self.assertEqual(self.step(1, 2, 3), [[1, 2]])
            self.assertEqual(self.step(3), [[1, 2]])
        self.assertEqual(self.marked("group-wait"), ["T-3"])

    def test_one_pr_with_nothing_to_join_is_built_alone_after_the_wait(self):
        head = self.task(1)
        self.assertEqual(self.step(1), [])
        self.assertEqual((self.state / "T-1.group-solo").read_text().strip(), head)
        self.task(2)
        self.assertEqual(self.step(1, 2), [])  # and stays alone at that head

    def test_a_new_head_may_be_grouped_again(self):
        self.task(1)
        self.step(1)
        self.commit("task/T-1", {"more.rs": "m\n"})
        self.task(2)
        self.assertEqual(self.step(1, 2), [[1, 2]])

    def test_a_pr_conflicting_with_main_is_built_alone(self):
        self.task(1, {"base.rs": "mine\n"})
        self.task(2)
        self.task(3)
        self.commit("main", {"base.rs": "theirs\n"})
        self.assertEqual(self.step(1, 2, 3), [[2, 3]])
        self.assertEqual(self.marked("group-solo"), ["T-1"])

    def test_a_green_pr_main_has_not_touched_lands_alone(self):
        self.task(1)
        self.task(2)
        self.task(3)
        for n in (1, 2):
            (self.state / f"T-{n}.exit").write_text("0\n")
        (self.state / "T-1.base").write_text(self.sh("git", "rev-parse", "origin/main"))
        (self.state / "T-2.base").write_text("0" * 40)  # the stub says main's advance reaches it
        self.assertEqual(self.step(1, 2, 3), [[2, 3]])
        self.assertEqual(self.marked("group-solo"), ["T-1"])

    def test_a_green_builds_unpushed_fixes_go_in(self):
        self.task(1)
        fix = self.commit("task/T-1", {"fix.rs": "fix\n"}, push=False)
        self.task(2)
        self.assertEqual(self.step(1, 2), [[1, 2]])
        self.assertEqual(self.sh("git", "-C", str(self.origin), "rev-parse", "task/T-1"), fix)
        self.sh("git", "merge-base", "--is-ancestor", fix, "op/group-1")
        self.assertEqual(self.step(1, 2), [[1, 2]])

    def test_a_group_that_cannot_launch_leaves_nothing_behind(self):
        self.task(1)
        self.task(2)
        for broken in ("relaunch.rc", "no-create"):
            (self.dir / broken).write_text("1\n")
            self.assertEqual(self.step(1, 2), [])
            self.assertEqual(self.marked("grouped"), [])
            self.assertNotIn("op/group", self.sh("git", "branch", "-a") + self.sh("git", "worktree", "list"))
            self.assertEqual([p["state"] for n, p in self.prs().items() if int(n) > 2 and p["state"] == "OPEN"], [])
            (self.dir / broken).unlink()

    def test_no_group_leaves_while_main_is_red(self):
        self.task(1)
        self.task(2)
        (self.state / ".main-red").write_text("x")
        self.assertEqual(self.step(1, 2), [])
        (self.state / ".main-red").unlink()
        self.assertEqual(self.step(1, 2), [[1, 2]])


class Tending(Group):
    def setUp(self):
        super().setUp()
        for n in (1, 2, 3, 4):
            self.task(n)
        self.step(1, 2, 3, 4)  # op-group-1, PR #5

    def test_a_green_build_lands_and_waits_for_the_operator(self):
        self.result(1, 0)
        self.assertEqual(self.step(), [[1, 2, 3, 4]])
        self.assertIn("land op-group-1 op-group-1 Group 1: 4 PRs, built together", self.calls())
        self.assertEqual(groups.load()["groups"][0]["status"], "ready")
        self.step()
        self.assertEqual(sum(c.startswith("land") for c in self.calls()), 1)

    def test_a_merged_group_is_cleaned_up(self):
        self.prs({**self.prs(), "5": {"state": "MERGED", "head": "op/group-1"}})
        self.assertEqual(self.step(), [])
        self.assertEqual(self.marked("grouped"), [])
        self.assertNotIn("op/group-1", self.sh("git", "branch") + self.sh("git", "worktree", "list")
                         + self.sh("git", "-C", str(self.origin), "branch"))

    def test_a_red_group_is_built_as_two_halves(self):
        self.result(1, 1, ["src/a.rs:1"])
        self.assertEqual(self.step(), [[1, 2], [3, 4]])
        self.assertEqual(self.prs()["5"]["state"], "CLOSED")

    def test_the_bad_pr_ends_up_alone_and_the_rest_carry_on(self):
        self.result(1, 1, ["src/a.rs:1"])
        self.step()
        self.result(2, 0)
        self.result(3, 1, ["src/a.rs:1"])
        self.assertEqual(self.step(), [[1, 2]])
        self.assertEqual(self.marked("group-solo"), ["T-3", "T-4"])

    def test_both_halves_failing_at_one_place_blames_main(self):
        self.result(1, 1, ["src/a.rs:1"])
        self.step()
        self.result(2, 1, ["src/a.rs:1", "src/b.rs:2"])
        self.result(3, 1, ["src/a.rs:1"])
        self.assertEqual(self.step(1, 2, 3, 4), [])
        self.assertIn("main is broken", self.out)
        # No group until main moves, and a docs change is no repair.
        self.commit("main", {"docs/a.md": "b\n"})
        self.task(6)
        self.task(7)
        self.assertEqual(self.step(6, 7), [])
        self.commit("main", {"base.rs": "fixed\n"})
        self.assertEqual(self.step(6, 7), [[6, 7]])

    def test_halves_failing_at_different_places_both_split(self):
        self.result(1, 1)
        self.step()
        self.result(2, 1, ["src/a.rs:1"])
        self.result(3, 1, ["src/b.rs:2"])
        self.step()
        self.assertEqual(self.marked("group-solo"), ["T-1", "T-2", "T-3", "T-4"])
        self.assertNotIn("main is broken", self.out)

    def test_a_red_group_on_a_red_main_blames_nobody(self):
        (self.state / ".main-red").write_text("x")
        self.result(1, 1, ["src/a.rs:1"])
        self.assertEqual(self.step(), [])
        self.assertEqual(self.marked("group-solo"), [])

    def test_a_member_that_changes_or_closes_takes_the_group_apart(self):
        self.commit("task/T-2", {"more.rs": "m\n"})
        self.assertEqual(groups.check("op-group-1"), 1)
        self.assertEqual(self.step(), [])
        self.assertIn("#2 has commits", self.prs()["5"]["said"])
        self.assertEqual(self.step(1, 2, 3, 4), [[1, 2, 3, 4]])
        self.prs({**self.prs(), "3": {"state": "CLOSED", "head": "task/T-3"}})
        self.assertEqual(self.step(1, 2, 4), [[1, 2, 4]])

    def test_closing_the_groups_pr_keeps_its_members_apart(self):
        self.prs({**self.prs(), "5": {"state": "CLOSED", "head": "op/group-1"}})
        self.assertEqual(self.step(1, 2, 3, 4), [])
        self.assertEqual(self.marked("group-solo"), ["T-1", "T-2", "T-3", "T-4"])

    def test_a_landing_that_conflicts_regroups_and_another_refusal_is_retried(self):
        self.result(1, 0)
        (self.dir / "land.rc").write_text("1\n")
        (self.dir / "land.says").write_text("land op-group-1: gh pr edit failed\n")
        self.assertEqual(self.step(), [[1, 2, 3, 4]])
        (self.dir / "land.says").write_text("land op-group-1: conflicts with origin/main, and a group is never rebased\n")
        self.assertEqual(self.step(), [])

    def test_an_inconclusive_build_is_sent_again_once_then_split(self):
        self.result(1, 99)
        self.assertEqual(self.step(), [[1, 2, 3, 4]])
        self.assertIn("relaunch op-group-1 op-group-1 retry", self.calls())
        self.result(1, 99)
        self.assertEqual(self.step(), [[1, 2], [3, 4]])

    def test_a_dead_watcher_is_resumed(self):
        launched = self.state / "op-group-1.cloud.launched"
        launched.touch()
        self.step()
        self.assertFalse([c for c in self.calls() if "resume" in c])
        os.utime(launched, (time.time() - 900,) * 2)
        self.step()
        self.assertIn("other resume op-group-1 op-group-1", self.calls())

    def test_check_passes_only_an_unchanged_group(self):
        self.assertEqual(groups.check("op-group-1"), 0)
        self.assertEqual(groups.check("op-group-9"), 1)


if __name__ == "__main__":
    unittest.main()
