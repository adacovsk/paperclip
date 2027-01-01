#!/usr/bin/env bash
# §Landing for an accepted green cloud verify, or a local green the Architect
# added nothing to, without a model run.
#
# WHY. A green sentinel woke the Architect, which loaded its whole instruction
# set to type out the §Landing block: sync onto main, run the freshness gate,
# run the landing gate, push, open the PR. None of those steps is a judgement
# once the cloud lane has accepted the build: the verdict already holds the
# schema result and every out-of-scope fix, and the PR body's reasons are
# copied from the task and the commits by the project's generator. Landing was
# the most frequent Architect run and the one with nothing for a model to do.
#
# What still needs a model exits 1 and the caller wakes the Architect exactly
# as before, so a refusal here costs today's behaviour, never a dropped verify:
# a local build that local-landable.sh refuses (it may carry the Architect's
# own fixes, which its PR body has to list), a dirty tree, a red landing gate, a conflict a resolve
# verify already failed on, or a PR already closed or merged for the branch.
#
# A PR may already be open for the branch as a draft: open-draft.sh opens one
# when the verify is launched, so the work is visible and GitHub reports
# conflicts while it builds. Landing gives that draft the real body and title and
# marks it ready; it never opens a second PR. A draft is not a landing.
#
# Usage:  land.sh <task-id> <verify-task-id> <task-title>
#         <task-id> may be `op-<slug>` (branch-of.sh): the operator's `op/<slug>`
#         branch. Its draft already exists and its body was written by hand, so
#         landing keeps that body, appends what the build established, and marks
#         it ready; there is no Paperclip task to generate a body from.
# Exit:   0  landed: the branch is pushed and a ready-for-review PR for it exists
#         2  not landed, a cloud run is out: a freshness re-verify, a
#            resolve-mode verify of a branch that conflicts with main, or the
#            landing gate on a head this script synced (§GATE below)
#         1  a model has to look; the last line of output says why
# Env:    PAPERCLIP_PROJECT, PAPERCLIP_GH_USER (required), XDG_CACHE_HOME,
#         LAND_RELAUNCH / LAND_FRESHNESS / LAND_CV / LAND_STATUS / LAND_GH /
#         LAND_BODY / LAND_BODY_CHECK / LAND_LOCAL (test seams).
set -uo pipefail

task="${1:?task id}"; verify="${2:?verify task id}"; title="${3:?task title}"
HERE="$(cd "$(dirname "$0")" && pwd)"
RELAUNCH="${LAND_RELAUNCH:-$HERE/relaunch-verify.sh}"
FRESHNESS="${LAND_FRESHNESS:-$HERE/freshness-reverify-needed.sh}"
CV="${LAND_CV:-$HERE/cloud-verify.sh}"
STATUS="${LAND_STATUS:-$HERE/post-verify-status.sh}"
LOCAL="${LAND_LOCAL:-$HERE/local-landable.sh}"
GH="${LAND_GH:-gh}"
PROJECT="${PAPERCLIP_PROJECT:?set PAPERCLIP_PROJECT}"
S="${XDG_CACHE_HOME:-$HOME/.cache}/paperclip-verify"
. "$HERE/branch-of.sh"
branch="$(key_branch "$task")"

say() { echo "land $task: $*"; }
model() { say "$*"; exit 1; }

body() {
  if [ -n "${LAND_BODY:-}" ]; then "$LAND_BODY" "$task"; return; fi
  if [ "$branch" != "task/$task" ]; then
    "$GH" pr view "$branch" --json body -q .body; return
  fi
  ( cd "$PROJECT" && pixi run -e dev python scripts/generate_pr_body.py "$task" )
}
body_check() {
  if [ -n "${LAND_BODY_CHECK:-}" ]; then "$LAND_BODY_CHECK" "$1"; return; fi
  ( cd "$PROJECT" && pixi run -e dev python scripts/check_pr_body.py \
      --head-ref "$branch" --title "$title" --body-file "$1" )
}

WORKTREE="$(key_worktree "$task")"
cd "${WORKTREE:-/nonexistent}" 2>/dev/null || model "no worktree"
[ "$(git branch --show-current)" = "$branch" ] || model "worktree is not on $branch"
[ "$(cat "$S/$task.exit" 2>/dev/null)" = "0" ] || model "the sentinel is not 0"
[ -z "$(git status --porcelain --untracked-files=no)" ] || model "uncommitted changes in the worktree"
[ -s "$S/$task.base" ] || model "no recorded base for the green build"
if [ -f "$S/$task.cloud.verdict" ]; then
  verdict="$(cat "$S/$task.cloud.verdict")"
  [ "$(sed -n 's/^result: *//p' <<< "$verdict" | head -1)" = "PASS" ] || model "the cloud verdict is not PASS"
else
  verdict=""
  [ ! -e "$S/$task.cloud.gate" ] || model "a gate-only run left no verdict"
  why="$("$LOCAL" "$task" 2>&1)" || model "local build: ${why##*$'\n'}"
fi

# GATE. The project's landing gate (scripts/verify.sh, no cargo) runs on a cloud VM,
# never here. A full cloud verify already ran it, so its verdict is the answer for the
# head it built. A head nothing has gated (one synced onto main below, or a local
# build's) is sent out for a gate-only run, and this script runs again on its result.
# `.cloud.built-verdict` and `.cloud.built-note` carry what the build established across
# that run; `gated` is the gate's own PASS on exactly this head.
# The last run counts, as in cloud-verify.sh's gate_green.
#
# A `data-only` task's verify ran the checks and no cargo (`.cloud.nocargo`), and the PR
# and the status say so. post-verify-status.sh's `nocargo` refuses a diff that holds Rust.
built=cargo; green="cargo green"
[ ! -e "$S/$task.cloud.nocargo" ] || { built=nocargo; green="no cargo needed"; }
covers_gate() { grep -E '^cmd: .*scripts/verify\.sh( .*)? = [0-9]+$' <<< "$1" | tail -1 | grep -E ' = 0$' >/dev/null; }
gated=""
if [ -e "$S/$task.cloud.gate" ]; then
  covers_gate "$verdict" || model "the gate-only verdict does not record scripts/verify.sh green"
  [ "$(cat "$S/$task.cloud.launched-head" 2>/dev/null)" = "$(git rev-parse HEAD)" ] \
    || model "the worktree moved since its landing gate ran"
  gated=1
  verdict="$(cat "$S/$task.cloud.built-verdict" 2>/dev/null)"
fi

"$GH" auth switch --user "${PAPERCLIP_GH_USER:?set PAPERCLIP_GH_USER}" >/dev/null 2>&1 || true

# A closed PR is a decision and a merged one is landed; either is the
# Coordinator's to record. Pushing onto that branch would publish to nothing.
prs="$("$GH" pr list --head "$branch" --state all --json number,state,isDraft -q '.[] | "\(.number) \(.state) \(.isDraft)"')" \
  || model "cannot list PRs for $branch"
if grep -qvE ' OPEN (true|false)$' <<< "${prs:-x OPEN false}"; then
  model "a PR for $branch is already closed or merged ($(tr '\n' ' ' <<< "$prs"))"
fi
# The draft open-draft.sh opened when the verify launched; landing marks it ready.
draft=""
grep -qE ' OPEN true$' <<< "$prs" && draft=1
# An op PR is opened by the operator session that wrote it; landing has no body
# of its own to open one with.
[ "$branch" = "task/$task" ] || [ -n "$prs" ] || model "no PR is open for $branch"

# Freshness: relaunch-verify.sh owns the re-verify decision so the two cannot
# disagree. 0 = a re-verify is out; 3 = land; 1 = it could not proceed, which
# for a conflict is a resolve verify and anything else is a model's.
out="$("$RELAUNCH" "$task" "$verify" fresh 2>&1)"; rc=$?
case "$rc" in
  0) say "${out##*$'\n'}"; exit 2 ;;
  3) ;;
  *) case "$out" in
       *"neither rebase nor merge"*) ;;
       *) model "relaunch-verify.sh: ${out##*$'\n'}" ;;
     esac ;;
esac

resolve() {
  ! is_group "$task" || model "conflicts with origin/main, and a group is never rebased"
  # Step 0's conflict rule: offload the un-rebased head in resolve mode, once.
  [ ! -e "$S/$task.cloud.resolve" ] || model "conflicts with origin/main and a resolve verify was already tried"
  rm -f "$S/$task.exit"
  # offload deletes the main-repair marker unless told again, and a repair without
  # it waits at the launch gate for the green main it exists to restore.
  local repair=""
  [ ! -e "$S/$task.cloud.main-repair" ] || repair=1
  if CLOUD_VERIFY_MAIN_REPAIR="$repair" CLOUD_VERIFY_RESOLVE=1 "$CV" offload "$task" "$branch" "$verify" >/dev/null 2>&1; then
    say "conflicts with origin/main; sent to the cloud lane in resolve mode"; exit 2
  fi
  echo 0 > "$S/$task.exit"
  model "conflicts with origin/main and the cloud lane refused the resolve offload"
}
[ "$rc" = "3" ] || resolve

# §Landing's sync. A branch already on origin is never rebased: the push below
# is not forced, and a rewritten tip would be rejected.
git fetch -q origin main || model "cannot fetch origin/main"
note="$(cat "$S/$task.cloud.built-note" 2>/dev/null)"
# The schema-regen gate reads `[skip-schema-regen]` from the PR text or the head
# commit message, and before the push there is no PR. A sync merge becomes the
# head, so it must carry the token itself or a proved-empty regen can never pass
# the pre-push gate; an empty token commit is lost again on the next merge.
skip_schema=""
if grep -qE '^schemas: *proved-empty' <<< "$verdict"; then
  skip_schema="[skip-schema-regen] the cloud verify regenerated schemas and the diff was empty"
elif [ -z "$verdict" ] && [ "$(cat "$S/$task.schemas" 2>/dev/null)" = proved-empty ]; then
  skip_schema="[skip-schema-regen] the local build regenerated schemas and the diff was empty"
fi
old="$(cat "$S/$task.base")"
main="$(git rev-parse origin/main)"
cloud_gate="$gated"
covers_gate "$verdict" && cloud_gate=1
# A gated head lands as it is, even when main moved while the gate ran: an advance that
# reaches the branch was sent back by the freshness check above, and syncing again for
# one that does not would need another gate run, which main would overtake in turn.
if [ -z "$gated" ] && [ "$old" != "$main" ]; then
  { ! git ls-remote --exit-code --heads origin "$branch" >/dev/null 2>&1 && git rebase -q origin/main 2>/dev/null; } \
    || { git rebase --abort >/dev/null 2>&1
         git merge -q --no-edit -m "Merge origin/main into $branch" ${skip_schema:+-m "$skip_schema"} origin/main >/dev/null 2>&1 \
           || { git merge --abort >/dev/null 2>&1; resolve; }; }
  echo "$main" > "$S/$task.base"
  # relaunch-verify.sh said land, so main's advance either cannot reach this branch
  # or past the freshness cap. Say which: the cap lands an unbuilt advance.
  if "$FRESHNESS" "$old" "$main"; then
    note="$green on an older main; rebased onto main unbuilt (freshness cap)"
    say "FRESHNESS CAP HIT: landing on ${main:0:9} without re-verifying the latest advance"
  else
    note="$green; main advanced since, sharing no file, data directory, data reader or symbol with this branch"
  fi
  # The cloud verdict's verify.sh judged the branch on the old main, so it cannot
  # stand in for the gate on the head this sync just made. The "shares nothing"
  # check above decides only whether cargo must run again, and it reads paths and
  # Rust symbols. It cannot see a data record authoring a variant main just
  # deleted, a stale allowlist line, or a guard main's advance tightened. Each of
  # those landed on a cloud-gate push and broke main for every branch after it.
  # So the gate runs on every synced head.
  cloud_gate=""
fi

head="$(git rev-parse HEAD)"
if [ -z "$cloud_gate" ]; then
  printf '%s\n' "$verdict" > "$S/$task.cloud.built-verdict"
  printf '%s' "$note" > "$S/$task.cloud.built-note"
  # No sentinel from here on, whatever happens: the recorded PASS is not about this
  # head, and the woken Architect starts a full verify from "absent + no build".
  rm -f "$S/$task.exit"
  repair=""; [ ! -e "$S/$task.cloud.main-repair" ] || repair=1
  out="$(ARCHITECT_CLOUD_LANE=1 CLOUD_VERIFY_MAIN_REPAIR="$repair" CLOUD_VERIFY_GATE_ONLY=1 \
         "$CV" offload "$task" "$branch" "$verify" 2>&1)" \
    || { rm -f "$S/$task".cloud.{built-verdict,built-note,verdict}
         model "the cloud lane refused the landing gate: ${out##*$'\n'}"; }
  say "landing gate for ${head:0:9} sent to the cloud lane"; exit 2
fi
git push --no-verify -q -u origin "$branch" > "$S/$task.land-gate.log" 2>&1 \
  || model "push of $branch was rejected (output in $task.land-gate.log)"
note="${note:+$note; }landing gate: scripts/verify.sh green in the cloud"
"$STATUS" "$built" "$head" "$note" >/dev/null 2>&1 \
  || say "WARNING: pipeline/verify not posted on $head; the PR cannot merge until it is"

if [ -z "$prs" ] || [ -n "$draft" ]; then
  B="$S/$task.pr-body.md"
  body > "$B" || model "could not build a reviewable body"
  {
    [ "$branch" = "task/$task" ] \
      || printf '\n## Pipeline verify\n- cloud verify of %s: cargo clippy, cargo test --lib and scripts/verify.sh green\n' "${head:0:9}"
    grep -E '^out-of-scope:' <<< "$verdict" | sed 's/^/- /'
    [ "$built" = cargo ] || echo "- no cargo: the change holds nothing it compiles or its tests read; scripts/verify.sh green in the cloud"
    [ -n "$verdict" ] || echo "- local build: clippy --all-targets -D warnings and cargo test --lib green; every commit is the Worker's or the Reviewer's, no Architect fix"
    [ -z "$note" ] || echo "- note: $note"
    [ -z "$skip_schema" ] || echo "- $skip_schema"
  } >> "$B"
  # Checked as a ready PR's body (no --draft), so it cannot still say "pending".
  body_check "$B" >/dev/null 2>&1 || model "check_pr_body.py rejected the generated body"
  if [ -n "$draft" ]; then
    "$GH" pr edit "$branch" --title "$title" --body-file "$B" >/dev/null || model "gh pr edit of the draft failed"
    "$GH" pr ready "$branch" >/dev/null || model "gh pr ready failed; the PR is still a draft"
  else
    "$GH" pr create --base main --head "$branch" --title "$title" --body-file "$B" >/dev/null \
      || model "gh pr create failed"
  fi
fi

# The structural postcondition: run success is not a landing, a PR is.
git ls-remote --exit-code --heads origin "$branch" >/dev/null || model "NO REMOTE BRANCH $branch after the push"
url="$("$GH" pr list --head "$branch" --state open --json url,isDraft -q '[.[] | select(.isDraft | not)][0].url // empty')"
[ -n "$url" ] || model "NO ready PR for $branch after landing"

# The Dispatcher closes this Verify when a ready (non-draft) PR carries this head.
echo "$head" > "$S/$task.landed"
rm -f "$S/$task.exit" "$S/$task.base" "$S/$task.head" "$S/$task.schemas" "$S/$task.base-red" "$S/$task.freshness" "$S/$task.pid" "$S/$task".cloud.*
git for-each-ref --format='%(refname)' "refs/heads/cloud-verify/$task/" | xargs -r -n1 git update-ref -d
[ "$verify" = "$task" ] || rm -f "$S/$verify".{pid,exit,base,log}
say "PR confirmed: $url"
