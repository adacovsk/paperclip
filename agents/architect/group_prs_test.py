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
def row(n): p = prs[n]; return {"number": int(n), "state": p["state"], "headRefOid": p.get("sha") or sha(p["head"]), "mergeable": p.get("mergeable", "MERGEABLE"), "isDraft": p.get("draft", False)}
if a[1] == "list": print(json.dumps([row(n) for n in prs if prs[n]["state"] == "OPEN"]))
elif a[1] == "view": print(json.dumps(row(a[2])))
elif a[1] == "create":
    if os.path.exists(stub + "/no-create"): sys.exit(1)
    n = str(max(map(int, prs)) + 1)
    prs[n] = {"state": "OPEN", "draft": "--draft" in a, **{k: a[a.index("--" + k) + 1] for k in ("head", "title", "body")}}
    print("https://x/pull/" + n)
elif a[1] == "edit": prs[a[2]].update({k: a[a.index("--" + k) + 1] for k in ("title", "body") if "--" + k in a})
elif a[1] == "ready": prs[a[2]]["draft"] = "--undo" in a
elif a[1] == "comment": prs[a[2]].setdefault("comments", []).append(a[a.index("--body") + 1])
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
        # As the real one: the last result goes, and the base it builds on is recorded.
        self.stub("relaunch", 'echo "relaunch $*${CLOUD_VERIFY_WIDE:+ wide}" >> $STUB/calls; S=$STUB/cache/paperclip-verify; '
                              'rm -f $S/$1.exit; [ ! -e $STUB/relaunch.rc ] || exit 1; rm -f $S/$1.base-red; '
                              'git -C $PAPERCLIP_PROJECT merge-base origin/main $(git -C $STUB/wt/$1 rev-parse HEAD) > $S/$1.base')
        self.stub("land", 'echo "land $*" >> $STUB/calls; echo $FRESHNESS_CAP >> $STUB/caps; cat $STUB/land.says 2>/dev/null; rc=$(cat $STUB/land.rc 2>/dev/null || echo 0); '
                          '[ $rc != 0 ] || $GROUP_GH pr ready $((${1#op-group-} + 4)); exit $rc')
        self.stub("merge", 'echo "merge $*" >> $STUB/calls; rc=$(head -1 $STUB/merge.rc 2>/dev/null || echo 0); '
                           'sed -i 1d $STUB/merge.rc 2>/dev/null; [ "$rc" = 0 ] || { echo "op-merge #$1: not yet"; exit $rc; }; '
                           'cd $PAPERCLIP_PROJECT; git fetch -q origin; git checkout -q --detach origin/main; '
                           'git merge -q --no-edit "origin/op/group-$(($(cat $STUB/group_of_$1)))" >&2; git push -q origin HEAD:main')
        self.stub("other", 'echo "$(basename $0) $*" >> $STUB/calls')
        self.stub("fresh", "exit 0")
        os.chmod(self.dir / "gh", 0o755)
        env = {"PAPERCLIP_PROJECT": str(self.proj), "STUB": str(self.dir), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "GROUP_GH": str(self.dir / "gh"),
               "GROUP_RELAUNCH": str(self.dir / "relaunch"), "GROUP_LAND": str(self.dir / "land"), "GROUP_MERGE": str(self.dir / "merge"),
               "GROUP_CV": str(self.dir / "other"), "GROUP_REAP": str(self.dir / "other"),
               "GROUP_FRESHNESS": str(self.dir / "fresh")}
        for patch in (mock.patch.dict(os.environ, env), mock.patch.object(groups, "STATE", self.state),
                      mock.patch.object(groups, "WORKTREES", self.dir / "wt"), mock.patch.object(groups, "WAIT_S", 0),
                      mock.patch.object(groups, "MERGE_PAUSE_S", 0)):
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

    def holds(self, n):
        """Which of the commits that `task/T-*` and `main` are at now `op/group-<n>` has on origin."""
        self.sh("git", "fetch", "-q", "origin")
        refs = self.sh("git", "for-each-ref", "--format=%(refname:short)", f"--merged=origin/op/group-{n}", "refs/remotes/origin")
        return sorted(r.removeprefix("origin/").removeprefix("task/") for r in refs.split() if "/task/" in r or r == "origin/main")

    def blame(self, *numbers):
        """Two groups red at one place, so both wait for `main`."""
        for n in numbers:
            self.result(n, 1, ["src/main_broke.rs:7"])
        return self.step()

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

    def test_a_group_whose_pr_cannot_be_opened_leaves_nothing_behind(self):
        self.task(1)
        self.task(2)
        (self.dir / "no-create").write_text("1\n")
        self.assertEqual(self.step(1, 2), [])
        self.assertEqual(self.marked("grouped"), [])
        self.assertNotIn("op/group", self.sh("git", "branch", "-a") + self.sh("git", "worktree", "list"))

    def test_a_group_that_cannot_be_sent_keeps_its_pr_and_is_sent_again(self):
        self.task(1)
        self.task(2)
        (self.dir / "relaunch.rc").write_text("1\n")
        self.assertEqual(self.step(1, 2), [[1, 2]])
        self.assertEqual(groups.load()["groups"][0]["status"], "unsent")
        (self.dir / "relaunch.rc").unlink()
        self.step(1, 2)
        self.assertEqual(groups.load()["groups"][0]["status"], "building")
        self.assertEqual(self.prs()["3"]["state"], "OPEN")

    def test_a_group_that_can_never_be_sent_lets_its_members_go(self):
        self.task(1)
        self.task(2)
        (self.dir / "relaunch.rc").write_text("1\n")
        self.step(1, 2)
        with mock.patch.object(groups, "GIVE_UP_S", -1):
            self.assertEqual(self.step(), [])
        self.assertEqual(self.marked("grouped"), [])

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

    def test_a_green_build_lands_once(self):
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

    def red(self, n, errors, times=1):
        """`n` comes back red that many times, each with the same errors."""
        for _ in range(times):
            self.result(n, 1, errors)
            left = self.step()
        return left

    def test_a_red_group_keeps_its_pr_and_goes_back_to_be_fixed(self):
        self.assertEqual(self.red(1, ["src/a.rs:1"]), [[1, 2, 3, 4]])
        self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry wide")
        self.assertEqual(self.prs()["5"]["state"], "OPEN")
        self.assertEqual(self.marked("grouped"), ["T-1", "T-2", "T-3", "T-4"])

    def test_a_group_fixed_in_its_branch_lands_with_every_member(self):
        self.red(1, ["src/a.rs:1"])
        fix = self.commit_in_group("fix.rs")
        self.result(1, 0)
        self.assertEqual(self.step(), [[1, 2, 3, 4]])
        self.assertEqual(groups.load()["groups"][0]["status"], "ready")
        self.assertEqual(groups.load()["groups"][0]["fixes"], 0)
        self.assertEqual(self.sh("git", "rev-parse", "op/group-1"), fix)

    def commit_in_group(self, name, push=False):
        worktree = self.dir / "wt" / "op-group-1"
        (worktree / name).write_text("fix\n")
        self.sh("git", "add", name, cwd=worktree)
        self.sh("git", "commit", "-qm", "fix", cwd=worktree)
        sha = self.sh("git", "rev-parse", "HEAD", cwd=worktree)
        if push:  # from another clone: the worktree here does not have it
            self.sh("git", "push", "-q", "origin", "op/group-1", cwd=worktree)
            self.sh("git", "reset", "-q", "--hard", "HEAD~1", cwd=worktree)
        return sha

    def test_the_pr_that_stays_red_leaves_and_the_rest_keep_the_group(self):
        self.assertEqual(self.red(1, ["f3.rs:1"], times=groups.TRIES), [[1, 2, 3, 4]])
        self.assertEqual(self.red(1, ["f3.rs:1", "src/other.rs:4"]), [[1, 2, 4]])
        self.assertEqual(self.marked("group-solo"), ["T-3"])
        self.assertEqual(self.marked("grouped"), ["T-1", "T-2", "T-4"])
        pr = self.prs()["5"]
        self.assertEqual((pr["state"], pr["title"]), ("OPEN", "Group 1: 3 PRs, built together"))
        self.assertNotIn("#3", pr["body"])
        self.assertIn("#3 is left out", pr["comments"][-1])
        # Its commits are out of the history too, or GitHub would mark its PR merged.
        self.assertEqual(self.holds(1), ["T-1", "T-2", "T-4", "main"])

    def test_a_group_red_in_no_one_pr_is_halved_and_keeps_its_pr(self):
        self.red(1, ["src/a.rs:1"], times=groups.TRIES)
        self.assertEqual(self.red(1, ["src/a.rs:1"]), [[1, 2], [3, 4]])
        self.assertEqual([self.prs()[n]["state"] for n in ("5", "6")], ["OPEN", "OPEN"])
        self.assertEqual((self.holds(1), self.holds(2)), (["T-1", "T-2", "main"], ["T-3", "T-4", "main"]))

    def test_a_group_of_two_red_in_neither_ends(self):
        self.red(1, ["src/a.rs:1"], times=groups.TRIES + 1)
        self.assertEqual(self.red(2, ["src/b.rs:1"], times=groups.TRIES + 1), [[1, 2]])
        self.assertEqual(self.marked("group-solo"), ["T-3", "T-4"])
        self.assertEqual(self.prs()["6"]["state"], "CLOSED")

    def test_two_groups_failing_at_one_place_wait_for_main(self):
        self.task(6)
        self.task(7)
        self.assertEqual(self.step(6, 7), [[1, 2, 3, 4], [6, 7]])
        built_on = self.sh("git", "rev-parse", "origin/main")
        sent = len(self.calls())
        self.red(1, ["src/main_broke.rs:7"])  # one alone says nothing about main
        self.assertEqual(self.blame(1, 2), [[1, 2, 3, 4], [6, 7]])
        self.assertEqual(self.marked("base-red"), ["op-group-1", "op-group-2"])
        self.assertEqual((self.state / "op-group-2.base-red").read_text().splitlines(),
                         [built_on, "op-group-2", "src/main_broke.rs:7"])
        # Nothing is built, and no group leaves, until main changes in something a build reads.
        self.task(9)
        self.task(10)
        self.commit("main", {"docs/a.md": "b\n"})
        self.assertEqual(self.step(9, 10), [[1, 2, 3, 4], [6, 7]])
        self.assertEqual(len(self.calls()), sent + 1)
        self.commit("main", {"base.rs": "fixed\n"})
        self.step()
        self.assertEqual(self.calls()[-2:], [f"relaunch op-group-{n} op-group-{n} retry" for n in (1, 2)])
        self.assertIn("main", self.holds(1))
        self.assertEqual([self.prs()[n]["state"] for n in ("5", "8")], ["OPEN", "OPEN"])
        self.assertEqual(self.step(9, 10), [[1, 2, 3, 4], [6, 7], [9, 10]])

    def test_a_group_red_where_a_build_blamed_main_waits(self):
        (self.state / "T-99.base-red").write_text("0" * 40 + "\nT-100\nsrc/a.rs:1 E0004\n")
        sent = len(self.calls())
        self.red(1, ["src/a.rs:1", "src/b.rs:2"])
        self.assertEqual(len(self.calls()), sent)
        self.assertIn("waits for main", self.out)

    def test_a_group_built_on_a_red_main_waits_and_one_built_since_does_not(self):
        (self.state / ".main-red").write_text(self.sh("git", "rev-parse", "origin/main") + "\n")
        self.red(1, ["src/a.rs:1"])
        self.assertEqual(self.marked("base-red"), ["op-group-1"])
        self.commit("main", {"base.rs": "fixed\n"})
        self.step()
        self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry")
        self.red(1, ["src/a.rs:1"])
        self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry wide")

    def test_a_wrong_blame_on_main_does_not_hold_a_group_for_good(self):
        (self.state / "T-99.base-red").write_text("0" * 40 + "\nT-100\nsrc/a.rs:1\n")
        for _ in range(groups.TRIES):
            self.red(1, ["src/a.rs:1"])
            self.assertEqual(self.marked("base-red"), ["T-99", "op-group-1"])
            os.utime(self.state / "op-group-1.exit", (time.time() - 30000,) * 2)
            os.utime(self.state / "op-group-1.base-red", (time.time() - 29000,) * 2)
            self.step()
            self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry")
        self.red(1, ["src/a.rs:1"])
        self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry wide")

    def test_a_members_new_commits_are_merged_in(self):
        self.result(1, 0)
        self.step()
        fix = self.commit_in_group("fix.rs")
        self.commit("task/T-2", {"more.rs": "m\n"})
        self.assertEqual(groups.check("op-group-1"), 1)
        self.assertEqual(self.step(1, 2, 3, 4), [[1, 2, 3, 4]])
        self.assertEqual(groups.check("op-group-1"), 0)
        self.assertEqual(self.holds(1), ["T-1", "T-2", "T-3", "T-4", "main"])
        self.sh("git", "merge-base", "--is-ancestor", fix, "origin/op/group-1")
        self.assertEqual(groups.load()["groups"][0]["status"], "building")
        self.assertEqual((self.prs()["5"]["state"], self.prs()["5"]["draft"]), ("OPEN", True))

    def test_the_groups_own_fixes_outlive_a_member_that_leaves(self):
        (self.dir / "wt/op-group-1/f2.rs").write_text("fixed\n")
        self.sh("git", "add", "f2.rs", cwd=self.dir / "wt/op-group-1")
        self.commit_in_group("fix.rs")  # one commit: a fix of T-2's own file, and one beside it
        mine = self.sh("git", "log", "-1", "--format=%an %s", "op/group-1")
        self.result(1, 0)
        (self.dir / "land.rc").write_text("1\n")
        (self.dir / "land.says").write_text("land op-group-1: conflicts with origin/main, and a group is never rebased\n")
        self.commit("main", {"f2.rs": "theirs\n"})
        self.assertEqual(self.step(1, 2, 3, 4), [[1, 3, 4]])
        self.assertEqual(self.holds(1), ["T-1", "T-3", "T-4", "main"])
        self.assertEqual(self.sh("git", "show", "origin/op/group-1:fix.rs"), "fix")
        self.assertEqual(self.sh("git", "show", "origin/op/group-1:f2.rs"), "theirs")
        self.assertEqual(self.sh("git", "log", "-1", "--format=%an %s", "origin/op/group-1"), mine)
        self.assertEqual(self.sh("git", "rev-parse", "op/group-1"), self.sh("git", "rev-parse", "origin/op/group-1"))
        # And the next member to leave takes it no further.
        self.prs({**self.prs(), "3": {"state": "CLOSED", "head": "task/T-3"}})
        self.assertEqual(self.step(1, 4), [[1, 4]])
        self.assertEqual(self.sh("git", "show", "origin/op/group-1:fix.rs"), "fix")

    def test_a_fix_that_no_longer_applies_is_dropped(self):
        worktree = self.dir / "wt/op-group-1"
        for name in ("base.rs", "fix.rs"):
            (worktree / name).write_text("fix\n")
            self.sh("git", "add", name, cwd=worktree)
            self.sh("git", "commit", "-qm", f"fix {name}", cwd=worktree)
        self.commit("main", {"base.rs": "theirs\n"})
        self.result(1, 0)
        self.prs({**self.prs(), "2": {"state": "CLOSED", "head": "task/T-2"}})
        self.assertEqual(self.step(1, 3, 4), [[1, 3, 4]])
        self.assertEqual(self.sh("git", "show", "origin/op/group-1:base.rs"), "theirs")
        self.assertEqual(self.sh("git", "show", "origin/op/group-1:fix.rs"), "fix")

    def test_a_member_that_rewrote_its_branch_is_taken_as_it_is_now(self):
        old = self.sh("git", "rev-parse", "task/T-2")
        self.sh("git", "branch", "-D", "task/T-2")
        self.sh("git", "push", "-q", "origin", "--delete", "task/T-2")
        self.commit("task/T-2", {"f2.rs": "again\n"})
        self.assertEqual(self.step(1, 2, 3, 4), [[1, 2, 3, 4]])
        self.assertEqual(self.holds(1), ["T-1", "T-2", "T-3", "T-4", "main"])
        self.assertFalse(groups.contains(old, "origin/op/group-1"))

    def test_a_member_being_worked_on_again_is_left_out(self):
        self.commit("task/T-2", {"more.rs": "m\n"})
        self.assertEqual(self.step(1, 3, 4), [[1, 3, 4]])
        self.assertEqual(self.marked("grouped"), ["T-1", "T-3", "T-4"])
        self.assertEqual(self.marked("group-solo"), [])

    def test_a_member_that_closes_is_left_out_and_the_rest_carry_on(self):
        self.prs({**self.prs(), "3": {"state": "CLOSED", "head": "task/T-3"}})
        self.assertEqual(self.step(1, 2, 4), [[1, 2, 4]])
        self.assertEqual(self.prs()["5"]["state"], "OPEN")
        self.assertEqual(self.holds(1), ["T-1", "T-2", "T-4", "main"])

    def test_members_merged_through_another_group_leave_it(self):
        for n in (1, 2, 3):
            self.sh("git", "push", "-q", "origin", f"task/T-{n}:refs/heads/x{n}")
        self.sh("git", "checkout", "-q", "--detach", "origin/main")
        self.sh("git", "merge", "-q", "--no-edit", "task/T-1", "task/T-2", "task/T-3")
        self.sh("git", "push", "-q", "origin", "HEAD:main")
        self.prs({n: {**p, "state": "MERGED"} if n in "123" else p for n, p in self.prs().items()})
        self.assertEqual(self.step(4), [])
        self.assertEqual(self.prs()["5"]["state"], "CLOSED")
        self.assertIn("fewer than two PRs", self.prs()["5"]["said"])

    def test_a_running_build_is_stopped_before_the_group_changes(self):
        self.commit("task/T-2", {"more.rs": "m\n"})
        with mock.patch.object(groups, "watched", lambda key: True):
            self.step(1, 2, 3, 4)
        self.assertEqual(self.calls()[-2:], ["other op-group-1 verify-done", "relaunch op-group-1 op-group-1 retry"])

    def test_a_fix_pushed_to_the_groups_branch_is_kept_and_built(self):
        self.red(1, ["src/a.rs:1"])
        fix = self.commit_in_group("fix.rs", push=True)
        self.step()
        self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry")
        self.assertEqual(self.sh("git", "rev-parse", "op/group-1"), fix)
        self.assertEqual(groups.load()["groups"][0]["fixes"], 0)
        self.step()
        self.assertEqual(sum("retry" in c for c in self.calls()), 2)

    def test_state_written_before_groups_were_kept_still_loads(self):
        state = json.loads((self.state / "groups.json").read_text())
        old = {k: state["groups"][0][k] for k in ("n", "members", "files", "status", "pr", "land_tries")}
        (self.state / "groups.json").write_text(json.dumps(
            {"next": 2, "groups": [{**old, "split_of": None, "retried": False}], "reds": {"1": {"n": 1, "errors": []}}, "red_main": "x"}))
        self.assertEqual(self.red(1, ["src/a.rs:1"]), [[1, 2, 3, 4]])
        self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry wide")

    def test_closing_the_groups_pr_keeps_its_members_apart(self):
        self.prs({**self.prs(), "5": {"state": "CLOSED", "head": "op/group-1"}})
        self.assertEqual(self.step(1, 2, 3, 4), [])
        self.assertEqual(self.marked("group-solo"), ["T-1", "T-2", "T-3", "T-4"])

    def test_a_conflict_with_main_is_merged_or_costs_only_the_pr_that_has_it(self):
        self.result(1, 0)
        self.step()
        self.commit("main", {"elsewhere.rs": "x\n"})
        self.prs({**self.prs(), "5": {**self.prs()["5"], "mergeable": "CONFLICTING"}})
        self.assertEqual(self.step(), [[1, 2, 3, 4]])
        self.assertEqual(self.holds(1), ["T-1", "T-2", "T-3", "T-4", "main"])
        self.assertTrue(self.prs()["5"]["draft"])
        self.result(1, 0)
        self.step()
        self.commit("main", {"f2.rs": "theirs\n"})
        self.assertEqual(self.step(), [[1, 3, 4]])
        self.assertEqual(self.holds(1), ["T-1", "T-3", "T-4", "main"])
        self.assertEqual(self.prs()["5"]["state"], "OPEN")

    def test_a_refused_landing_is_retried_then_built_again(self):
        self.result(1, 0)
        (self.dir / "land.rc").write_text("1\n")
        (self.dir / "land.says").write_text("land op-group-1: gh pr edit failed\n")
        for _ in range(groups.LAND_TRIES - 1):
            self.assertEqual(self.step(), [[1, 2, 3, 4]])
            self.assertNotIn("relaunch op-group-1 op-group-1 retry", self.calls())
        self.assertEqual(self.step(), [[1, 2, 3, 4]])
        self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry")
        self.result(1, 0)
        (self.dir / "land.says").write_text("land op-group-1: conflicts with origin/main, and a group is never rebased\n")
        self.assertEqual(self.step(), [[1, 2, 3, 4]])
        self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry")

    def test_an_inconclusive_build_is_sent_again_then_halved(self):
        for _ in range(groups.TRIES):
            self.result(1, 99)
            self.assertEqual(self.step(), [[1, 2, 3, 4]])
            self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry")
        self.result(1, 99)
        self.assertEqual(self.step(), [[1, 2], [3, 4]])

    def age(self, seconds):
        state = json.loads((self.state / "groups.json").read_text())
        state["groups"][0]["sent"] -= seconds
        (self.state / "groups.json").write_text(json.dumps(state))

    def test_a_dead_watcher_is_resumed(self):
        launched = self.state / "op-group-1.cloud.launched"
        launched.touch()
        os.utime(launched, (time.time() - 900,) * 2)
        self.step()
        self.assertFalse([c for c in self.calls() if "resume" in c])
        self.age(900)
        self.step()
        self.assertIn("other resume op-group-1 op-group-1", self.calls())

    def test_a_build_that_can_never_report_is_sent_again(self):
        self.age(900)  # nothing launched, nothing watching: it died in the queue
        self.step()
        self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry")
        self.age(900)
        (self.state / "op-group-1.cloud.launched").touch()
        os.utime(self.state / "op-group-1.cloud.launched", (time.time() - 900,) * 2)
        self.stub("other", "exit 4")
        self.step()
        self.assertEqual(sum("retry" in c for c in self.calls()), 2)

    def test_check_passes_only_an_unchanged_group(self):
        self.assertEqual(groups.check("op-group-1"), 0)
        self.assertEqual(groups.check("op-group-9"), 1)


class Passed(Group):
    """Two groups, #5 (T-1, T-2) and #6 (T-3, T-4). The stub says `main`'s advance reaches neither."""

    def setUp(self):
        super().setUp()
        for n in (1, 2, 3, 4):
            self.task(n)
        with mock.patch.object(groups, "SIZE", 2):
            self.step(1, 2, 3, 4)
        for n, pr in ((1, 5), (2, 6)):
            (self.dir / f"group_of_{pr}").write_text(str(n))
        self.stub("fresh", "exit 1")

    def merges(self):
        return [c for c in self.calls() if c.startswith("merge")]

    def passed(self, *groups_, members=(1, 2, 3, 4)):
        for n in groups_:
            self.result(n, 0)
        return self.step(*members)

    def on_main(self, *tasks):
        self.sh("git", "fetch", "-q", "origin")
        return [groups.contains(f"refs/heads/task/T-{n}", "origin/main") for n in tasks]

    def is_open(self, pr):
        return not self.prs()[str(pr)]["draft"]


class Waiting(Passed):
    """A passed group is open until a person merges it, and a draft whenever it must be built again."""

    def test_a_group_that_passes_is_opened_and_never_merged(self):
        self.assertFalse(self.is_open(5))
        self.passed(1)
        self.step(1, 2, 3, 4)
        self.assertTrue(self.is_open(5))
        self.assertFalse(self.is_open(6))
        self.assertEqual(self.merges(), [])
        self.assertIn("waits for you to merge", self.prs()["5"]["body"])
        self.assertNotIn("merged by itself", self.prs()["5"]["body"])

    def test_a_body_from_before_is_corrected_when_it_passes(self):
        self.prs({**self.prs(), "5": {**self.prs()["5"], "body": "It is merged by itself once it passes."}})
        self.passed(1)
        self.assertNotIn("merged by itself", self.prs()["5"]["body"])

    def test_main_moving_elsewhere_or_a_member_worked_on_leaves_it_open(self):
        self.passed(1)
        sent = len(self.calls())
        self.commit("main", {"elsewhere.rs": "x\n"})
        self.step(3, 4)
        self.assertEqual(self.calls()[sent:], [])
        self.assertTrue(self.is_open(5))
        self.assertEqual(self.prs()["5"]["title"], "Group 1: 2 PRs, built together")

    def test_main_moving_into_it_makes_it_a_draft_until_it_passes_again(self):
        self.passed(1)
        self.stub("fresh", "exit 0")
        self.commit("main", {"base.rs": "moved\n"})
        self.step(1, 2, 3, 4)
        self.assertFalse(self.is_open(5))
        self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry")
        self.assertIn("main", self.holds(1))
        self.passed(1)
        self.assertTrue(self.is_open(5))

    def overtaken(self):
        """`main` moves into #5 once more often than it is built again for."""
        self.stub("fresh", "exit 0")
        for n in range(groups.RETESTS + 1):
            self.passed(1)
            self.commit("main", {"base.rs": f"moved {n}\n"})
            self.step(1, 2, 3, 4)

    def test_past_the_limit_it_stays_open_and_says_main_has_changed(self):
        self.overtaken()
        self.step(1, 2, 3, 4)
        self.assertTrue(self.is_open(5))
        self.assertIn("main has changed since", self.prs()["5"]["title"])
        self.assertEqual(len([c for c in self.prs()["5"]["comments"] if "main" in c]), 1)
        self.assertEqual(self.merges(), [])

    def test_builds_for_main_before_it_opened_count_too(self):
        (self.dir / "land.rc").write_text("2\n")
        count = self.state / "op-group-1.freshness"
        self.stub("other", "true")
        land = (self.dir / "land").read_text()
        (self.dir / "land").write_text(land.replace("exit $rc", f"echo 1 > {count}; rm -f {self.state}/op-group-1.exit; exit $rc"))
        self.passed(1)
        self.assertFalse(self.is_open(5))
        (self.dir / "land").write_text(land)
        (self.dir / "land.rc").unlink()
        self.passed(1)
        self.assertTrue(self.is_open(5))
        self.assertEqual((self.dir / "caps").read_text().split(), [str(groups.RETESTS), str(groups.RETESTS - 1)])
        self.stub("fresh", "exit 0")
        self.commit("main", {"base.rs": "moved\n"})
        self.step(1, 2, 3, 4)
        self.assertTrue(self.is_open(5))
        self.assertIn("main has changed since", self.prs()["5"]["title"])

    def test_a_group_already_built_again_for_main_opens_when_it_passes(self):
        (self.state / "op-group-1.freshness").write_text("2\n")  # as an older version left it
        self.passed(1)
        self.assertEqual((self.dir / "caps").read_text().split(), ["0"])
        self.assertTrue(self.is_open(5))

    def test_merging_main_into_its_branch_has_it_built_again(self):
        self.overtaken()
        self.sh("git", "fetch", "-q", "origin")
        self.sh("git", "checkout", "-q", "--detach", "origin/op/group-1")
        self.sh("git", "merge", "-q", "--no-edit", "origin/main")
        self.sh("git", "push", "-q", "origin", "HEAD:op/group-1")
        self.step(1, 2, 3, 4)
        self.assertFalse(self.is_open(5))
        self.assertEqual(self.prs()["5"]["title"], "Group 1: 2 PRs, built together")
        self.assertEqual(groups.load()["groups"][0]["stale"], 0)

    def test_a_red_main_builds_nothing_again(self):
        self.passed(1)
        self.stub("fresh", "exit 0")
        self.commit("main", {"base.rs": "moved\n"})
        (self.state / ".main-red").write_text("x")
        self.step(1, 2, 3, 4)
        self.assertTrue(self.is_open(5))
        (self.state / ".main-red").unlink()
        self.step(1, 2, 3, 4)
        self.assertFalse(self.is_open(5))

    def test_a_step_that_fails_half_way_does_not_leave_a_draft_nothing_builds(self):
        self.passed(1)
        self.stub("fresh", "exit 0")
        self.commit("main", {"base.rs": "moved\n"})
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.step(1, 2, 3, 4)
        self.assertIn("left for the next step", self.out)
        self.assertFalse(self.is_open(5))
        hook.unlink()
        self.step(1, 2, 3, 4)
        self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry")

    def test_status_says_which_can_be_merged(self):
        self.passed(1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            groups.status()
        self.assertRegex(out.getvalue(), r"op-group-1  #5  ready to merge .*\n.*op-group-2  #6  building")


class Merging(Passed):
    """GROUP_AUTO_MERGE=1."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(groups, "AUTO_MERGE", True)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_group_that_passes_is_merged_in_the_same_step(self):
        self.passed(1)
        self.assertEqual(self.merges(), ["merge 5"])
        self.assertEqual(self.on_main(1, 2, 3), [True, True, False])
        # Its members still read as open in this step's list, and are not grouped again.
        self.assertEqual([len(g["members"]) for g in groups.load()["groups"]], [2, 2])

    def test_two_that_pass_together_both_merge_on_the_newest_main(self):
        self.passed(1, 2)
        self.assertEqual(self.merges(), ["merge 5", "merge 6"])
        self.assertEqual(self.on_main(1, 2, 3, 4), [True] * 4)

    def test_main_moving_into_a_passed_group_builds_it_again(self):
        self.commit("main", {"base.rs": "moved\n"})
        self.stub("fresh", "exit 0")
        for _ in range(groups.RETESTS):
            self.passed(1)
            self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry")
            self.assertIn("main", self.holds(1))
            self.commit("main", {"base.rs": f"moved {time.time()}\n"})
        self.passed(1)
        self.passed(1)
        self.assertEqual(self.merges(), [])
        self.assertEqual([c for c in self.prs()["5"]["comments"] if "This passed, but main" in c],
                         self.prs()["5"]["comments"][-1:])

    def test_a_landing_that_stopped_checking_main_is_left_to_a_person(self):
        (self.dir / "land.says").write_text("land op-group-1: FRESHNESS CAP HIT: landing\nland op-group-1: PR confirmed\n")
        self.passed(1)
        self.step(1, 2, 3, 4)
        self.assertEqual(self.merges(), [])
        self.assertEqual(groups.load()["groups"][0]["status"], "ready")
        self.assertIn("op-merge.sh 5", self.prs()["5"]["comments"][-1])

    def test_a_held_member_a_red_main_and_a_draft_each_hold_it(self):
        self.passed(1, members=(1, 3, 4))
        self.assertIn("not merged while #2", self.out)
        (self.state / ".main-red").write_text("x")
        self.step(1, 2, 3, 4)
        (self.state / ".main-red").unlink()
        self.prs({**self.prs(), "5": {**self.prs()["5"], "draft": True}})
        self.step(1, 2, 3, 4)
        self.assertEqual(self.merges(), [])
        self.prs({**self.prs(), "5": {**self.prs()["5"], "draft": False}})
        self.step(1, 2, 3, 4)
        self.assertEqual(self.merges(), ["merge 5"])

    def test_a_member_with_new_commits_is_not_merged_over(self):
        self.commit("task/T-1", {"more.rs": "m\n"})
        self.passed(1)
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.calls()[-1], "relaunch op-group-1 op-group-1 retry")

    def test_github_not_ready_is_asked_again_and_a_refusal_is_not(self):
        (self.dir / "merge.rc").write_text("3\n3\n")
        self.passed(1)
        self.assertEqual(self.merges(), ["merge 5"] * 3)
        (self.dir / "merge.rc").write_text("1\n")
        self.passed(2)
        self.assertEqual(self.merges()[3:].count("merge 6"), 1)


if __name__ == "__main__":
    unittest.main()
