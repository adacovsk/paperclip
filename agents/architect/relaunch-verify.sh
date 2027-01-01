#!/usr/bin/env bash
# Launch or relaunch a verify without a model run, in the cloud lane when it
# admits the build and on this machine (local-verify.sh) when it does not, for
# the first launch and the two sentinel results whose next step is fixed by rule:
#
#   launch the first build of a Verify: Step 0's checks, sync onto origin/main,
#          offload. A branch that conflicts goes out in resolve mode, as Step 0
#          sends it, unless a resolve verify of it already came back.
#   retry  `99` or `75`: the build never reported (wrapper signalled, worktree lock
#          never freed). The code was not judged, so the same head goes out again.
#   fresh  `0`, but origin/main moved past the verified base: §Landing's freshness
#          gate would re-verify. This runs that gate's re-verify branch and leaves
#          its landing branches (an advance that cannot reach the branch, cap reached) to Landing.
#
# WHY. The Dispatcher reads every sentinel, and these two outcomes used to wake
# the Architect only for it to run these same commands: a full context load per
# relaunch to reach a decision with no judgment in it. Anything this script is
# not sure of exits 1, and the caller wakes the Architect exactly as before, so
# the fallback is today's behaviour, never a dropped verify.
#
# Usage:  relaunch-verify.sh <task-id> <verify-task-id> launch|retry|fresh
#         <task-id> may be `op-<slug>`: the operator's `op/<slug>` branch, built
#         from the worktree that has it checked out (branch-of.sh). An op branch
#         builds in the cloud lane only; local-verify.sh builds `.paperclip/worktrees/`.
# Exit:   0  relaunched, in the cloud lane or locally; the next sentinel arrives as usual
#         3  fresh only: nothing to re-verify, Landing should run (main has not
#            moved in code, or the freshness cap is reached)
#         1  a model has to look: no worktree, wrong branch, dirty tree, a sync
#            conflict, both lanes refused the build, or (launch) no commits to
#            verify, a result or build already present, a resolve already tried
# Files:  writes `<task>.cloud.refused` (the lane's full output) whenever the
#         cloud lane refuses an offload, and removes it before each attempt.
# Env:    PAPERCLIP_PROJECT (required), XDG_CACHE_HOME, FRESHNESS_CAP (default 2,
#         as in §Landing), RELAUNCH_EXPRESS=1 (the task qualifies for the express
#         lane: a first launch or retry passes it to the local build; a freshness
#         re-verify always takes it), RELAUNCH_CV / RELAUNCH_FRESHNESS /
#         RELAUNCH_LOCAL (test seams).
set -uo pipefail

task="${1:?task id}"; verify="${2:?verify task id}"; mode="${3:?launch|retry|fresh}"
HERE="$(cd "$(dirname "$0")" && pwd)"
CV="${RELAUNCH_CV:-$HERE/cloud-verify.sh}"
FRESHNESS="${RELAUNCH_FRESHNESS:-$HERE/freshness-reverify-needed.sh}"
LOCAL="${RELAUNCH_LOCAL:-$HERE/local-verify.sh}"
express="${RELAUNCH_EXPRESS:+--express}"
S="${XDG_CACHE_HOME:-$HOME/.cache}/paperclip-verify"
CAP="${FRESHNESS_CAP:-2}"

say() { echo "relaunch-verify $task: $*"; }

. "$HERE/branch-of.sh"
branch="$(key_branch "$task")"
wt="$(key_worktree "$task")"
cd "${wt:-/nonexistent}" 2>/dev/null || { say "no worktree"; exit 1; }
[ "$(git branch --show-current)" = "$branch" ] || { say "worktree is not on $branch"; exit 1; }
[ ! -e "$S/$task.grouped" ] || { say "its build is $(cat "$S/$task.grouped")'s (group_prs.py)"; exit 1; }
# A verdict that was read and never judged. A first launch finishes that instead
# of building again; every mode has to have the unjudged cloud commits off the
# branch before the sync below merges main on top of them.
if [ -e "$S/$task.cloud.pending" ]; then
  if [ "$mode" = launch ] && "$CV" resume "$task" "$verify" >/dev/null 2>&1; then
    say "its cloud verdict was read and never judged; judging it now"; exit 0
  fi
  out="$("$CV" settle "$task" 2>&1)" || { say "${out##*$'\n'}"; exit 1; }
fi
# A dirty tree is an Architect's unfinished fix: offloading would publish the
# committed head without it, and the sync below would refuse anyway.
[ -z "$(git status --porcelain --untracked-files=no)" ] || { say "uncommitted changes in the worktree"; exit 1; }

# §Landing's sync, verbatim in effect: a branch already on origin is never
# rebased, because Landing's push is not forced. Returns 1 on a conflict, with
# no rebase or merge left in progress.
sync() {
  { ! git ls-remote --exit-code --heads origin "$branch" >/dev/null 2>&1 && git rebase -q origin/main 2>/dev/null; } \
    || { git rebase --abort >/dev/null 2>&1
         git merge -q --no-edit origin/main >/dev/null 2>&1 \
           || { git merge --abort >/dev/null 2>&1; return 1; }; }
}

# The lane's own words for a refusal, kept in `<task>.cloud.refused` and echoed
# as its last line. A refused offload silently becomes a local build, and
# without the reason a closed lane, a dirty tree and a build the lane does not
# take all read the same: local builds went unexplained while the lane sat open.
refused() {
  printf '%s\n' "$1" > "$S/$task.cloud.refused"
  reason="${1##*$'\n'}"; reason="${reason:-no reason given}"
}

offload() {
  rm -f "$S/$task.exit" "$S/$task.cloud.refused"
  if cv_out="$("$CV" offload "$task" "$branch" "$verify" 2>&1)"; then
    case "$cv_out" in *", held: "*) held="; held: ${cv_out##*, held: }" ;; *) held="" ;; esac
    say "relaunched in the cloud lane ($1)$held"; exit 0
  fi
  refused "$cv_out"
  [ "$branch" = "task/$task" ] || { say "the cloud lane refused the offload ($reason), and $branch has no local lane ($1)"; exit 1; }
  # With the lane on, a refused offload is a worktree the lane cannot publish,
  # and a local build would only compile it on the operator's laptop.
  [ "${ARCHITECT_CLOUD_LANE:-}" != 1 ] || { say "the cloud lane refused the offload ($1): $reason"; exit 1; }
  if out="$("$LOCAL" "$task" "$verify" ${2:-} 2>&1)"; then
    say "the cloud lane refused the offload ($reason); launched locally ($1)"; exit 0
  fi
  # The sentinel is already gone, so the woken Architect finds "absent + no
  # build" and starts from Step 0.
  say "the cloud lane refused the offload and the local launch did too ($1): ${out##*$'\n'}"; exit 1
}

case "$mode" in
  launch)
    # Anything already on disk for this task is a result or a build a model
    # should read first; launching over it would discard or duplicate it.
    [ ! -e "$S/$task.exit" ] || { say "a sentinel is already present"; exit 1; }
    ! "${RELAUNCH_CENSUS:-$HERE/verify-census.sh}" "$task" >/dev/null 2>&1 || { say "a local build is running"; exit 1; }
    git fetch -q origin main || { say "cannot fetch origin/main"; exit 1; }
    [ -n "$(git rev-list -1 origin/main..HEAD)" ] || { say "no commits beyond origin/main"; exit 1; }
    if sync; then
      offload "first launch" "$express"
    fi
    ! is_group "$task" || { say "conflicts with origin/main, and a group is never rebased"; exit 1; }
    # Step 0: a conflict goes to the lane in resolve mode, from the un-rebased
    # head; only a resolve already tried makes it a model's (and the operator's).
    [ ! -e "$S/$task.cloud.resolve" ] || { say "conflicts with origin/main and a resolve verify was already tried"; exit 1; }
    rm -f "$S/$task.exit" "$S/$task.cloud.refused"
    if cv_out="$(CLOUD_VERIFY_RESOLVE=1 "$CV" offload "$task" "$branch" "$verify" 2>&1)"; then
      say "conflicts with origin/main; launched in resolve mode"; exit 0
    fi
    refused "$cv_out"
    say "the cloud lane refused the resolve offload ($reason)"; exit 1
    ;;
  retry)
    offload "retry after an inconclusive build" "$express"
    ;;
  fresh)
    git fetch -q origin main || { say "cannot fetch origin/main"; exit 1; }
    main="$(git rev-parse origin/main)"
    old="$(cat "$S/$task.base" 2>/dev/null || true)"
    [ -n "$old" ] && [ "$old" != "$main" ] || { say "verified base is current; land"; exit 3; }
    # Landing re-checks both of these itself, after its own sync. Deciding them
    # before touching the branch keeps its past-the-cap flag intact: writing the
    # base here would make Landing see a fresh branch and land without saying so.
    "$FRESHNESS" "$old" "$main" || { say "origin/main's advance does not reach this branch (freshness-reverify-needed.sh); land"; exit 3; }
    n="$(cat "$S/$task.freshness" 2>/dev/null || echo 0)"
    [ "$n" -lt "$CAP" ] || { say "freshness cap $CAP reached; land and flag"; exit 3; }
    sync || { say "neither rebase nor merge onto origin/main succeeds"; exit 1; }
    echo "$main" > "$S/$task.base"
    echo "$((n + 1))" > "$S/$task.freshness"
    offload "freshness re-verify $((n + 1))/$CAP" --express
    ;;
  *)
    say "unknown mode $mode"; exit 1
    ;;
esac
