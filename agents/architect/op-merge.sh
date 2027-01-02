#!/usr/bin/env bash
# The operator's merge of a `task/<id>` or `op/<slug>` PR: merge the head only
# when the pipeline built it, and otherwise send it to be built instead of
# merging. An `op/*` branch is built from the operator worktree that has it
# checked out, under the verify key `op-<slug>` (branch-of.sh), in the cloud
# lane only: the local chain builds `.paperclip/worktrees/` and nothing else.
# Nothing wakes on an op build's verdict, so run this again when it reports.
#
# WHY. The operator's merge is the final gate, and `gh pr merge` asks nothing.
# A PR that conflicts with `main` invited a hand resolution on the operator's
# machine, where cargo does not run, and the resolved head merged as if the
# verify behind the old head still spoke for it. One such merge dropped a
# closing brace from a test file: `main` stopped parsing, and every verify
# that synced onto it went red on a break none of them had made. The record
# that a head was built already exists (`pipeline/verify`, keyed on the SHA,
# see post-verify-status.sh) and branch protection would enforce it, but the
# project's plan does not offer branch protection on a private repository. So
# the check lives here, and the rule is that a `task/*` or `op/*` PR merges
# through this script and never through a bare `gh pr merge`.
#
# What it does with a head that is not green is the same thing the Dispatcher
# does, through the same scripts, so there is one way a build is launched:
#   a green sentinel not yet landed  -> land.sh (sync, freshness, gate, push, status)
#   no result and no build out       -> relaunch-verify.sh launch: the cloud lane
#                                       first, in resolve mode when the branch
#                                       conflicts, and this machine only when the
#                                       lane refuses the build
# It never resolves a conflict and never runs cargo itself.
#
# GROUPS. `op/group-<n>` is a merge of several PRs, built once (group_prs.py), and
# merging it merges them all. It merges only while each of them is still open at the
# head that was built. A PR whose build is a group's is merged by merging the group.
# The operator runs it for a group that passed; group_prs.py does only with GROUP_AUTO_MERGE=1.
#
# MAIN-REPAIRS MERGE BEFORE THEIR VERIFY. A PR whose title is `ci-fix:` or whose
# body carries a `Main-repair:` line exists to make a red `main` green, and that
# red gates every other verify and merge in the repo. Waiting for its own green
# build held each repair hours past the commit that fixed it: one merged three
# and a half hours after its fix was committed, another twelve and a half. Meanwhile
# every verify that synced onto the red `main` failed on the same break and was
# requeued, which became the bulk of a day's agent usage. A merge of a repair
# can only cost a `main` that is already red. So once the repair is pushed with
# a PR open (a draft opens when the Worker's stage ends or its verify launches),
# it merges right away. Only the checks that need no cargo stand in front of it:
# the PR merges cleanly, it changes something, it adds no lint or test
# suppression (suppressions.sh) and deletes no file, and the project's landing
# gate is green on the head. That gate runs in the cloud (`cloud-verify.sh gate`), so the
# first call sends it out and exits 3, and a later one merges on its answer. No answer is
# no merge. A draft gets its real body and is marked ready.
# After the merge its build has nobody to report to, so it is reaped
# (reap-verify.sh pr-merged), and merge-sweep.py closes the task. A break the
# repair did not fix is found the way the first one was: the verifies that
# build on the new `main` record base-red markers, and those file the next
# repair. A head refused once is not re-gated until it changes
# (`<task>.early-merge-refused`), because the Dispatcher calls this every sweep.
#
# Usage:  op-merge.sh <pr>...        each PR in the order given
# Exit:   0  every PR named was merged
#         3  nothing is wrong, but at least one PR is not merged yet: its build
#            is out (or was just launched). Run again when it reports.
#         1  a PR needs someone to look; the line says why. Later PRs are still tried.
#         2  usage
# Env:    PAPERCLIP_PROJECT (required), XDG_CACHE_HOME,
#         ARCHITECT_CLOUD_LANE (default 1 here: the operator asked for a build;
#         0 builds and checks on this machine),
#         OP_MERGE_GH / OP_MERGE_LAND / OP_MERGE_RELAUNCH / OP_MERGE_CENSUS /
#         OP_MERGE_GROUPS / OP_MERGE_CV / OP_MERGE_GATE / OP_MERGE_BODY / OP_MERGE_BODY_CHECK / OP_MERGE_REAP (test seams).
set -uo pipefail

[ "$#" -ge 1 ] || { echo "usage: ${0##*/} <pr>..." >&2; exit 2; }
HERE="$(cd "$(dirname "$0")" && pwd)"
GH="${OP_MERGE_GH:-gh}"
LAND="${OP_MERGE_LAND:-$HERE/land.sh}"
RELAUNCH="${OP_MERGE_RELAUNCH:-$HERE/relaunch-verify.sh}"
CENSUS="${OP_MERGE_CENSUS:-$HERE/verify-census.sh}"
GROUPS_PY="${OP_MERGE_GROUPS:-$HERE/group_prs.py}"
REAP="${OP_MERGE_REAP:-$HERE/reap-verify.sh}"
CV="${OP_MERGE_CV:-$HERE/cloud-verify.sh}"
PROJECT="${PAPERCLIP_PROJECT:?set PAPERCLIP_PROJECT}"
S="${XDG_CACHE_HOME:-$HOME/.cache}/paperclip-verify"
export ARCHITECT_CLOUD_LANE="${ARCHITECT_CLOUD_LANE:-1}"
. "$HERE/branch-of.sh"
CONTEXT=pipeline/verify

cd "$PROJECT" || { echo "op-merge: no project at $PROJECT" >&2; exit 2; }
# Spelled out for every `gh` call: a bare `gh` in a fork acts on the parent.
REPO="$(git remote get-url origin 2>/dev/null | sed -E 's#^(git@|https://)github\.com[:/]##; s#\.git$##')"
[ -n "$REPO" ] || { echo "op-merge: cannot read the project's origin" >&2; exit 2; }

# state, head branch, head sha, mergeable, draft flag and title of a PR, tab-separated.
pr_fields() {
  "$GH" pr view "$1" --repo "$REPO" --json state,headRefName,headRefOid,mergeable,isDraft,title \
    --jq '[.state, .headRefName, .headRefOid, .mergeable, .isDraft, .title] | @tsv'
}

# The newest pipeline/verify state on a SHA, or nothing.
verify_state() {
  "$GH" api "repos/$REPO/commits/$1/status" \
    --jq "[.statuses[] | select(.context == \"$CONTEXT\")][0].state // empty" 2>/dev/null
}

pr_body() { "$GH" pr view "$1" --repo "$REPO" --json body --jq .body; }

# The project's landing gate (no cargo) on a commit, the same one land.sh asks for:
# 0 green, 1 red, 3 out in the cloud, 4 it cannot be checked. This machine runs it only
# with the cloud lane off.
gate() { # sha gate-name
  if [ -n "${OP_MERGE_GATE:-}" ]; then "$OP_MERGE_GATE" "$1"; return; fi
  if [ "$ARCHITECT_CLOUD_LANE" = 1 ]; then "$CV" gate "$2" "$1" verify; return; fi
  "$HERE/verify-sem.sh" pixi run -e dev verify --head "$1" || return 1
}
ready_body() {
  if [ -n "${OP_MERGE_BODY:-}" ]; then "$OP_MERGE_BODY" "$1"; return; fi
  pixi run -e dev python scripts/generate_pr_body.py "$1"
}
body_check() { # title body-file branch
  if [ -n "${OP_MERGE_BODY_CHECK:-}" ]; then "$OP_MERGE_BODY_CHECK" "$1" "$2"; return; fi
  pixi run -e dev python scripts/check_pr_body.py --head-ref "$3" --title "$1" --body-file "$2"
}

# The main-repair merge, before any build (see MAIN-REPAIRS above). Same exits as one().
early_merge() { # pr task branch sha mergeable draft title
  local pr="$1" task="$2" branch="$3" sha="$4" mergeable="$5" draft="$6" title="$7"
  local refused="$S/$task.early-merge-refused" log="$S/$task.early-merge-gate.log" base sup del B
  case "$mergeable" in
    MERGEABLE) ;;
    UNKNOWN) say "main-repair: GitHub has not computed mergeability yet"; return 3 ;;
    *) say "main-repair is ${mergeable:-unreadable} with main: it needs a resolve before it can merge"; return 1 ;;
  esac
  if [ "$(cat "$refused" 2>/dev/null)" = "$sha" ]; then
    say "main-repair head ${sha:0:9} was already refused an early merge; a new head is gated again"; return 1
  fi
  git fetch -q origin main "$branch" 2>/dev/null || { say "cannot fetch origin"; return 1; }
  git cat-file -e "$sha^{commit}" 2>/dev/null || { say "head ${sha:0:9} is not on origin/$branch"; return 1; }
  base="$(git merge-base origin/main "$sha")" || { say "head ${sha:0:9} shares no history with main"; return 1; }
  if git diff --quiet "$base" "$sha"; then say "main-repair head ${sha:0:9} changes nothing on main"; return 1; fi
  refuse() { echo "$sha" > "$refused"; say "main-repair NOT merged early: $*"; return 1; }
  mkdir -p "$S"
  sup="$(bash "$HERE/suppressions.sh" "$base" "$sha")"
  [ -z "$sup" ] || { refuse "it adds a lint or test suppression ($(head -1 <<< "$sup"))"; return 1; }
  del="$(git diff --diff-filter=D --name-only "$base" "$sha")"
  [ -z "$del" ] || { refuse "it deletes $(tr '\n' ' ' <<< "$del")"; return 1; }
  gate "$sha" "gate-$task" > "$log" 2>&1
  case $? in
    0) ;;
    1) refuse "the landing gate is red on ${sha:0:9} (output in $task.early-merge-gate.log)"; return 1 ;;
    3) say "main-repair: the landing gate of ${sha:0:9} is out in the cloud"; return 3 ;;
    *) say "main-repair NOT merged: the landing gate of ${sha:0:9} could not run ($(tail -1 "$log"))"; return 1 ;;
  esac
  if [ "$draft" = true ]; then
    B="$S/$task.pr-body.md"
    ready_body "$task" > "$B" 2>/dev/null || { say "could not build the ready body for $task"; return 1; }
    printf -- '- merged before its verify: a main-repair merges once it is pushed (`op-merge.sh`); the landing gate is green on %s and cargo has not run on it\n' "${sha:0:9}" >> "$B"
    body_check "$title" "$B" "$branch" >/dev/null 2>&1 || { say "check_pr_body.py rejected the ready body for $task"; return 1; }
    "$GH" pr edit "$pr" --repo "$REPO" --body-file "$B" >/dev/null || { say "gh pr edit failed; still a draft"; return 1; }
    "$GH" pr ready "$pr" --repo "$REPO" >/dev/null || { say "gh pr ready failed; still a draft"; return 1; }
  fi
  "$GH" pr merge "$pr" --repo "$REPO" --merge --match-head-commit "$sha" >/dev/null \
    || { say "main-repair: the merge of ${sha:0:9} was refused"; return 1; }
  rm -f "$refused"
  [ "$ARCHITECT_CLOUD_LANE" != 1 ] || "$CV" gate-drop "gate-$task" >/dev/null 2>&1 || true
  "$REAP" "$task" pr-merged >/dev/null 2>&1 || say "WARNING: the verify build of $task was not reaped"
  say "merged ${sha:0:9} before its verify (main-repair)"; return 0
}

# A cloud watcher or a local chain still building this task.
build_out() {
  local pid
  pid="$(cat "$S/$1.pid" 2>/dev/null)"
  # The pid file outlives its watcher; a missing /proc entry is the ordinary case.
  if [ -n "$pid" ] && [ -r "/proc/$pid/cmdline" ] && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q cloud-verify; then return 0; fi
  "$CENSUS" "$1" >/dev/null 2>&1
}

# 0 merged, 3 not yet, 1 someone has to look. `$2` stops a second landing.
one() {
  local pr="$1" landed="${2:-}" state branch sha mergeable draft title task wt sentinel out rc foreign
  IFS=$'\t' read -r state branch sha mergeable draft title < <(pr_fields "$pr")
  say() { echo "op-merge #$pr: $*"; }
  [ "${state:-}" = OPEN ] || { say "is ${state:-unreadable}, not OPEN"; return 1; }
  task="$(branch_key "$branch")"
  [ -n "$task" ] || { say "head $branch is neither task/* nor op/*; this gate covers those only"; return 1; }

  if is_group "$task"; then
    out="$("$GROUPS_PY" check "$task" 2>&1)" || { say "not merged: ${out##*$'\n'}"; return 1; }
    if [ "$draft" = true ]; then say "the group's build has not passed yet"; return 3; fi
  elif [ -e "$S/$task.grouped" ]; then
    say "its build is $(cat "$S/$task.grouped")'s; merge that group's PR"; return 3
  fi

  if [ "$(verify_state "$sha")" = success ]; then
    # A draft is marked ready by land.sh, after the landing gate and with the
    # real body; GitHub refuses to merge one. Green and still a draft means that
    # step failed after the status was posted, so say which step rather than
    # report a refused merge.
    if [ "$draft" = true ]; then
      say "$CONTEXT is green on ${sha:0:9} but the PR is still a draft: land.sh did not mark it ready (read its output)"
      return 1
    fi
    # GitHub computes mergeability lazily; UNKNOWN right after a push is not a conflict.
    case "$mergeable" in
      MERGEABLE)
        "$GH" pr merge "$pr" --repo "$REPO" --merge --match-head-commit "$sha" >/dev/null \
          || { say "$CONTEXT is green on ${sha:0:9} but the merge was refused"; return 1; }
        say "merged ${sha:0:9}"; return 0 ;;
      UNKNOWN) say "$CONTEXT is green on ${sha:0:9}; GitHub has not computed mergeability yet"; return 3 ;;
    esac
    # Green, but main moved against it since: falls through to a fresh build.
  fi
  if is_group "$task"; then say "the group is not green and mergeable; group_prs.py builds it again"; return 3; fi
  [ -z "$landed" ] || { say "landed, but ${sha:0:9} still has no green $CONTEXT"; return 1; }

  case "$branch" in task/*)
    case "$title" in
      ci-fix:*) early_merge "$pr" "$task" "$branch" "$sha" "$mergeable" "$draft" "$title"; return ;;
    esac
    if pr_body "$pr" | grep -qF 'Main-repair:'; then
      early_merge "$pr" "$task" "$branch" "$sha" "$mergeable" "$draft" "$title"; return
    fi ;;
  esac

  wt="$(key_worktree "$task")"
  [ -n "$wt" ] || { say "no worktree has $branch checked out, so nothing here can build it"; return 1; }
  if build_out "$task"; then say "a verify of $task is out"; return 3; fi

  sentinel="$(cat "$S/$task.exit" 2>/dev/null)"
  if [ "$sentinel" = 0 ]; then
    out="$("$LAND" "$task" "$task" "$title" 2>&1)"; rc=$?
    case "$rc" in
      0) one "$pr" landed; return ;;
      2) say "${out##*$'\n'}"; return 3 ;;
      *) say "${out##*$'\n'}"; return 1 ;;
    esac
  fi
  [ -z "$sentinel" ] || { say "the last verify of $task ended $sentinel; read $S/$task.log before building again"; return 1; }

  # The lane publishes the worktree's head over the PR's. A commit only the PR
  # carries (pushed from somewhere else) would be discarded by that push.
  git -C "$wt" fetch -q origin main "$branch" 2>/dev/null || { say "cannot fetch origin"; return 1; }
  foreign="$(git -C "$wt" log --no-merges --format=%h "origin/$branch" --not HEAD origin/main | tr '\n' ' ')"
  [ -z "$foreign" ] || { say "the PR head carries commits the worktree lacks ($foreign); bring them into $wt first"; return 1; }

  # Whatever resolve ran before belonged to the head already in the PR.
  rm -f "$S/$task.cloud.resolve"
  out="$("$RELAUNCH" "$task" "$task" launch 2>&1)"; rc=$?
  say "${out##*$'\n'}"
  [ "$rc" = 0 ] && return 3
  return 1
}

worst=0
for pr in "$@"; do
  one "$pr"; rc=$?
  # 1 outranks 3 outranks 0.
  case "$rc" in
    1) worst=1 ;;
    3) [ "$worst" = 1 ] || worst=3 ;;
  esac
done
exit "$worst"
