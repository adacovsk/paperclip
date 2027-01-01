#!/usr/bin/env bash
# Cloud verification lane for the Architect.
#
# Moves the cargo half of a verify onto an Anthropic-managed cloud VM: clippy and
# tests, fixes inside the task's own files (plus the out-of-scope errors the
# task's own diff caused, declared and bounded — see `check_out_of_scope`), the
# non-Rust guard suite, and schema regeneration before the tests (lib tests read
# the committed schemas, so they must see the ones that land). The Architect's side of the
# lane is INSTRUCTIONS.md §Cloud overflow lane; cloud-session.sh deletes a
# finished session.
#
# TRUST BOUNDARY. The VM does work; it never lands it. It builds the exact
# commit this box pushed, and publishes its commits only under its own
# `cloud-verify/` branch — never the task branch, never a PR. This box then
# accepts or rejects those commits (`accept_cloud_work`): they must descend from
# the launched head, touch only the task's files, regenerated schemas or declared
# diff-caused fixes (for a main-repair task, any declared fix to an existing Rust
# file — see `check_main_repair_edit`), add no lint or test suppression, delete no file, and come
# with a verdict that records the guard suite green on the VM. Nothing here runs the
# suite: this box compiles and checks nothing. Accepted work is
# fast-forwarded into the worktree and the Architect lands it through its
# ordinary Landing; rejected work earns one informed retry at the same head, and
# only a second rejection sends the task to the local chain. A branch that
# conflicts with main is offloaded in resolve mode: the VM rebases it, descent is
# checked against the main commit it rebased onto, and this box (never the VM)
# publishes the rewritten branch.
# The operator's merge remains the final gate, except for a group of PRs, which merges
# by itself once it passes (group_prs.py).
#
# AN INTERRUPTED ACCEPTANCE IS NOT AN ACCEPTANCE. Between the fast-forward and the
# record of it (for a resolve, a push to origin) the
# task branch holds commits this box has not accepted. A watcher killed there rolls
# nothing back. `<task>.cloud.pending` names the verdict ref from the moment it is
# read until its sentinel is written, and every way back in goes through it:
# `resume` judges that verdict again (nothing has to be rebuilt), and any other
# launch first puts the worktree back on the launched head (`settle`), so commits
# nobody accepted are never published as the next launched head.
#
# WHY GITHUB AND NOT THE PAPERCLIP API. A cloud VM cannot reach localhost:3100 —
# Paperclip runs in Local Trusted Mode and exposing it publicly to carry a single
# pass/fail verdict is a permanent attack surface bought for an occasional
# convenience. Both the VM and this box already authenticate to GitHub, so the
# verdict travels that way. No tunnel, no TLS, no new secret.
#
# WHY A GIT REF AND NOT A GIST. A gist needs `gh`, and the cloud image does not
# have it — measured, and a probe session published nothing in 10 minutes as a
# result. It has cargo and rustc but no gh, pixi, mold or sccache. Installing gh
# needs a setup script configured per-repository at claude.ai, which is operator-
# only, so a gist transport makes the whole lane wait on a console setting.
# git is already there and already authenticated to the remote it cloned, so the
# verdict is pushed as a commit under `refs/heads/cloud-verify/<task>/<sha>`.
#
# WHY refs/heads/ AND NOT A CUSTOM NAMESPACE. `refs/cloud-verify/*` was tried
# first and is cleaner — not a branch, unmergeable by construction. The VM's git
# credential proxy refuses it: deterministic `HTTP 403 ... send-pack: unexpected
# disconnect`, twice, with the proxy reporting itself healthy and zero relay
# failures, i.e. the relay rejects the ref rather than failing to transport it.
# It permits `refs/heads/*` only. So the namespace is a constraint of the
# environment, not a preference; do not "tidy" it back out of refs/heads/.
#
# The cloud-verify branch carries the VM's fix commits (if any) topped by one
# empty verdict commit whose message IS the verdict. It lives nowhere near
# `task/*`, nothing merges it, and poll deletes the remote copy as soon as it has
# fetched it. The prompt forbids pushing any other ref and opening a PR.
#
# WHY A PTY. `claude --cloud` refuses a non-interactive invocation outright
# ("Non-interactive invocations run locally and would silently ignore --cloud").
# The Architect's verify wrapper is detached and has no terminal, so the launch
# goes through `script -qec`, which allocates one. This is not optional and not
# cosmetic — without it the verify silently runs on the build box instead, which
# is the exact opposite of the intent.
#
# WHY WE POLL INSTEAD OF READING THE SESSION. There is no non-interactive channel
# back from a cloud session. `claude -p --cloud <id>` is queue-and-exit: it prints
# "Sent to cloud session." and returns 0 whether or not anything ran. `--teleport`
# is interactive and requires a clean tree. So the verdict has to leave the VM by
# some other route, which is what the pushed verdict ref is.
#
# Exit codes deliberately match the Architect's existing verify sentinel:
#   0   verified green
#   1   verified red (compile/test failures; body carries file:line)
#   94  superseded: main already does what the task did, and this box confirmed
#       the cited commit (see `accept_superseded`) — close, do not land
#   75  still running (no verdict yet, inside the deadline) — poll again
#   96  environment broken (claude/script missing, no launch state) — NOT a build failure
#   98  stale base (branch not pushed, or base moved) — operator resolves
#   99  inconclusive (deadline passed with no verdict ref; the session may still publish late,
#       or the VM reported INCONCLUSIVE because a gate hit its time limit) — relaunch
#   91  internal only, never a sentinel: the account had no container free for the
#       session. await_verdict puts it back in the launch queue, as often as it takes.
#   92  internal only, never a sentinel: the session's sandbox never started.
#       await_verdict relaunches it itself, and gives up as 99.
#   93  internal only, never a sentinel: the session stopped on a usage limit.
#       Nothing was judged; the watcher holds until the reset and offloads again.
#
# `gate` has its own exit codes: see COMMIT GATE below.
#
# Every launch passes launch-gate.sh first, and waits there while the weekly
# limit is reached or main is red.
set -uo pipefail

STATE_DIR="${CLOUD_VERIFY_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/paperclip-verify}"
# A cold Bevy compile on a fresh VM with an empty sccache is the expected case,
# not the exception — this is an overflow path precisely because it is slower per
# build than a warm local one. Deadline is generous for that reason.
#
# Do not lower this back toward 90 minutes. Most sessions publish in under an
# hour, but a slow tail runs far longer: fix rounds, a disk-full `cargo clean`
# and a second schema regeneration each add a rebuild, and sessions in that tail
# have published at 128 and 150 minutes. At a 90-minute deadline those verdicts
# arrived after this side had already written 99 and relaunched, so the lane read
# as "never publishes" while it was publishing late, and two late 99s in a row
# escalated a verified task to the operator. A session that is truly dead costs
# only detection latency here; a deadline shorter than the tail throws away
# finished verdicts and pays for the build twice.
DEADLINE="${CLOUD_VERIFY_DEADLINE:-10800}"
CLOUD_SESSION="${CLOUD_SESSION:-$(dirname "$0")/cloud-session.sh}"
GATE="${CLOUD_VERIFY_GATE:-$(dirname "$0")/launch-gate.sh}"
READS_CARGO="$(cd "$(dirname "$0")" && pwd)/reads-cargo.sh"
# What the cloud sessions run on; this is the only place that picks it. Named, not
# left to the launching user's default, so a change to that default does not
# silently change what every VM runs. The launching `claude` has to be recent
# enough to know the model (2.1.354 for Sonnet 5.6).
#
# A verify and a conflict resolve run on the same, by the operator's choice.
# Resolves used to run on Opus at high effort, because at low a session tended to
# restore the pre-split structure instead of porting the task onto main's; if they
# start coming back that way, raise the RESOLVE_ pair alone.
MODEL="${CLOUD_VERIFY_MODEL:-claude-sonnet-5-6}"
RESOLVE_MODEL="${CLOUD_VERIFY_RESOLVE_MODEL:-$MODEL}"
EFFORT="${CLOUD_VERIFY_EFFORT:-low}"
RESOLVE_EFFORT="${CLOUD_VERIFY_RESOLVE_EFFORT:-$EFFORT}"
# A sandbox can fail to come up at all within a second of launch. The session
# then reads as idle and never publishes, so a watcher that only waits for the
# verdict ref spends the full DEADLINE on it, twice, and then escalates a task
# whose code nothing ever judged. So a session that never started is relaunched
# by this watcher, with backoff, before it ever counts as a 99.
#
# The usual cause is `rate_limited` with `provision_limit_category:
# org_container_limit`: the account runs a fixed number of containers at once.
# That is a limit on how many are up, not on how fast they start, so spacing
# launches out does not avoid it: a session outlasts many spacings. A launch
# therefore waits in the queue until fewer than MAX_LIVE sessions are connected.
# The number is not published. Launches are refused with about 30 up, so 28 leaves
# room for sessions started elsewhere. A session
# refused all the same (another machine took the slot, or the limit is lower)
# goes back to the queue and is not counted against START_RETRIES: a full
# account says nothing about the task, and counting it turned a busy hour into
# 99s for code no VM had seen. LAUNCH_SPACING gives a new session time to show up
# in the count before the next launch reads it.
START_RETRIES="${CLOUD_VERIFY_START_RETRIES:-3}"
START_BACKOFF="${CLOUD_VERIFY_START_BACKOFF:-300}"
LAUNCH_SPACING="${CLOUD_VERIFY_LAUNCH_SPACING:-90}"
MAX_LIVE="${CLOUD_VERIFY_MAX_LIVE:-28}"
SLOT_POLL="${CLOUD_VERIFY_SLOT_POLL:-30}"

. "$(dirname "$0")/branch-of.sh"

die() { printf 'cloud-verify: %s\n' "$*" >&2; exit "${2:-96}"; }

# The ref ties a verdict to an exact commit. Keying on the sha and not just the
# task id is load-bearing: a verdict from an earlier push of the same branch
# would otherwise be read as a verdict about the current code.
ref_for() { printf 'refs/heads/cloud-verify/%s/%s' "$1" "$2"; }

model_for() { if [ -f "$STATE_DIR/$1.cloud.resolve" ]; then echo "$RESOLVE_MODEL"; else echo "$MODEL"; fi; }

# The gate is told the model, because Opus and Sonnet can each have a weekly limit
# of their own beside the shared one (cloud-pace.py).
gate_check() { CLOUD_PACE_MODEL="$(model_for "$1")" "$GATE" check "$1" 2>/dev/null; }

verify_prompt() {
  local task="$1" head="$2" ref="$3" cap="$4" repair="${5:-0}" resolve="${6:-0}" wide="${7:-0}" prior="${8:-}"
  local repair_text="" sync_text rebased_line="" prior_text=""
  if is_commit_gate "$task"; then commit_gate_prompt "$task" "$head" "$ref"; return; fi
  if [ -f "$STATE_DIR/$task.cloud.gate" ]; then gate_prompt "$task" "$head" "$ref"; return; fi
  if [ "$wide" = "1" ]; then
    repair_text="
   WIDE SCOPE. A previous verify of this task finished red on errors outside
   its files that the identifier rules above could not admit — typically a
   test or lint elsewhere that the task's behaviour change broke. Any error
   that remains is in scope, wherever it is: fix it in the existing .rs file
   it is in and declare that file with an out-of-scope line (code = the error
   code, lint name or failing test path, identifier = the item you changed).
   An error ALSO present at \$BASE is not this task's — leave it and say so;
   restoring main belongs to a main-repair task. The suppression and deletion
   bans below still apply."
  fi
  if [ "$repair" = "1" ]; then
    repair_text="
   THIS TASK RESTORES A RED main. An error that is also present at \$BASE is
   in scope too, wherever it is: that breakage is exactly what this task exists
   to remove, and a second break on main is no less its job than the first. Fix
   it in the existing .rs file it is in and declare that file with an
   out-of-scope line (code = the error code or lint name, identifier = the item
   you changed). The suppression and deletion bans below still apply."
  fi
  if [ "$resolve" = "1" ]; then
    sync_text="1. git fetch origin ${head} main && git checkout --detach ${head}
   THIS BRANCH CONFLICTS WITH CURRENT main, and resolving that is your first
   job. BASE=\$(git rev-parse origin/main), then put the task's own commits on
   it: git rebase \$BASE (if replaying commit by commit keeps conflicting on
   intermediate states, git reset --soft to the merge-base, commit once, and
   rebase that single commit instead). Resolve every conflict by keeping BOTH
   intents — main's current code plus what the task set out to do. When main has
   restructured the code (split a file, renamed a type, moved a table), port the
   task's change onto the new structure rather than restoring the old one. If
   main already does everything the task did, stop without committing
   anything: result SUPERSEDED, a 'superseded-by: <sha>' line naming the main
   commit that implements it (the PR's merge commit when it came in by PR),
   and under '--- errors ---' the path:line on main that does the task's work.
   This box closes the task on that verdict, so name the commit only when its
   change covers the task's — a commit that merely touches the same file is a
   conflict to resolve, not a supersession.
   Edit only files the task's own diff touched, or the files main moved one of
   them to: its new path after a rename, or, when a main commit deleted it and
   added files beside it in the same directory (one file split into several),
   those added files. Porting the task's edit into the successor that now holds
   it is in scope. Anything else follows the out-of-scope rules in step 3; a
   resolution that needs any other file is a FAIL, not a widening.
   TASKHEAD=\$(git rev-parse HEAD)    (the resolved task commits on \$BASE)
   The task's files are: git diff --name-only \$BASE \$TASKHEAD"
    rebased_line="
rebased-onto: <\$BASE>"
  else
    sync_text="1. git fetch origin ${head} && git checkout --detach ${head}
   Do NOT rebase or merge — the other side already put this commit on main and
   will check that your commits descend from it.
   git fetch origin main
   BASE=\$(git merge-base HEAD origin/main)
   TASKHEAD=${head}
   The task's files are: git diff --name-only \$BASE HEAD"
  fi
  if [ -n "$prior" ]; then
    prior_text="
A PREVIOUS ATTEMPT AT THIS EXACT COMMIT WAS DISCARDED by the acceptance check
on the other side, for this reason: ${prior}
Produce work that does not trip it again. If the reason is the guard suite,
run steps 1b and 4 exactly as written and treat any non-zero exit as unfinished.
"
  fi
  if [ -f "$STATE_DIR/$task.cloud.nocargo" ]; then
    no_cargo_prompt "$task" "$head" "$ref" "$cap" "$sync_text" "$rebased_line" "$prior_text"; return
  fi
  cat <<PROMPT
Verify commit ${head} of task ${task}, fixing what you can within the task's scope.
${prior_text}

WHATEVER HAPPENS BELOW — stopping early, running out of context, hitting a wall
— END with step 7. A result that exists only in your transcript was never
delivered: the machine waiting on you cannot tell it from a crashed session.

HARD LIMITS. The only ref you may push is ${ref}. Never push any other branch,
never open, comment on or merge a pull request, never change repository
settings. Your commits are inspected before anything uses them, and work that
breaks these rules is discarded.

${sync_text}

1b. GUARDS FIRST. They take minutes and the compile takes most of an hour, so run
   them before any cargo command, on the tree step 1 left. First the setup hook:
     bash .claude/hooks/session-start.sh
   The one that ran at startup came from the branch as launched, and an old one
   keeps a Pillow and numpy newer than the pins, so the asset build redraws files
   nobody touched and the guards fail for nothing. Then:
     PYTHONPATH=scripts bash scripts/verify.sh
   Fix what it flags in the task's files, commit, re-run; this uses no fix round
   of step 3. Leave a schema_regen failure for step 2, which regenerates the
   schemas. If it is red for anything else you may not fix, skip every cargo
   command: go to step 6 with result: FAIL.

2. Gate commands, in this order. Record each exit status.
     cargo clippy --all-targets -- -D warnings -A dead-code
     schemas (below)
     cargo test --lib
     cargo test --test <name>                (for each tests/<name>.rs among the task's files)
   The schemas gate:
     git diff --name-only \$BASE HEAD | python3 scripts/check_schema_regen.py
   Exit 0 -> schemas: not-relevant. Otherwise run as ONE chained command:
     cargo run --bin generate_schemas && git diff --exit-code assets/schemas/
   Non-empty diff -> commit only assets/schemas/ ('chore: regenerate schemas')
   -> schemas: regenerated. Empty -> schemas: proved-empty. The generator
   failing is a red gate. It runs BEFORE the tests because lib tests read the
   committed assets/schemas/ files: tests run first check schemas that will not
   land, and a regeneration after them lands schemas no test has read.
   No semaphore, no CARGO_INCREMENTAL, no job or codegen-unit limits.
   On 'No space left on device': cargo clean -p rust-bevy-rpg, then re-run.

   MEMORY: ADD SWAP BEFORE THE FIRST cargo COMMAND. The rustc that compiles the
   lib test target needs more memory than this VM has, and without swap the
   kernel kills it (signal 9, no compiler error) before any test runs. Run
   once, as root or through sudo, and record it as a cmd: line:
     fallocate -l 16G /swapfile-verify && chmod 600 /swapfile-verify && mkswap /swapfile-verify && swapon /swapfile-verify
   Then confirm with: free -m. If it fails, record the error text in the cmd:
   line and carry on without it. Swap changes nothing that is built or tested.
   A gate whose rustc is killed by signal 9 with no compiler error judged
   nothing: do not count it as a fix round, re-run it at most once, and if it
   is killed again go to step 6 with result: INCONCLUSIVE, naming the gate and
   quoting the kill line under '--- errors ---'.

   HOW TO RUN AND WAIT. A background command is KILLED when it reaches its own
   timeout, and the default timeout (10 minutes) kills a cold clippy mid-compile.
   Run each gate as its own Bash call with run_in_background: true and
   timeout: 7200000 (the maximum), ending with an append of '<gate>=<exit status>'
   to a status file. Then stop and wait for that call's completion notification:
   do not read its log on a timer and do not start a sleep or until loop as a
   waiter. The notification is the wait, and every extra turn costs a full
   context read. This applies to every re-run in step 3 as well.
   If a gate is stopped by the time limit, do not restart it. Go to step 6 with
   result: INCONCLUSIVE and name the gate under '--- errors ---'. A gate that
   never finished judged nothing, so the other side relaunches rather than
   treating it as red.

3. Fix failures, at most ${cap} rounds of fix -> commit -> re-run step 2.
   In the task's files, fix anything. In ANY OTHER file, fix an error only when
   the task's own diff caused it, which here means all of:
     - its code is one of:${OOS_CODES% }
     - it names an identifier (enum or variant, type, function, method, field,
       trait item) that appears on a + or - line of
       git diff \$BASE \$TASKHEAD -- '*.rs'
     - the file is an existing .rs file
   Typical: match arms for variants the task added (E0004); a call site updated
   to a signature the task changed (E0061/E0308); a field the task added,
   supplied in a struct literal (E0063). Edit only at uses of that identifier:
   every hunk (3 lines of context) must mention it and may remove at most
   ${OOS_MAX_REMOVED_PER_HUNK} lines. If unsure whether the error also exists at \$BASE, check out
   \$BASE in a separate worktree and run the clippy gate there; failing there too
   means it is not this task's. Anything else outside the task's files is not
   yours: do not edit it; finish with result: FAIL and name it.${repair_text}
   Declare every out-of-scope file you edit in the verdict (step 6) — an
   undeclared one gets all of your work rejected. Fix causes, not symptoms: adding
   #[allow(...)], #[expect(...)] or #[ignore], deleting a test, or weakening an
   assertion gets all of your work rejected. Commit each round as
   'fix: <what>' with a 'Stage: architect' line. Still red after ${cap} rounds
   -> result: FAIL.

4. If any commit was made since verify.sh last exited 0, or it has not yet, run it
   again:
     PYTHONPATH=scripts bash scripts/verify.sh
   Fix what it flags in the task's files, commit, re-run. Same limits as step 3.

5. LAST: if any commit since your last step-2 run touched a .rs file (a step-4
   fix), run step 2 again, so the schemas and the tests you report are the
   tree you publish. Report schemas: from the last step-2 run. A schemas
   result of regenerated on any run stays regenerated. No commit may follow
   this step.

6. Write the verdict text to a file:

CLOUD-VERIFY-V2
task: ${task}
launched: ${head}
base: <\$BASE>${rebased_line}
result: PASS | FAIL | SUPERSEDED | INCONCLUSIVE
superseded-by: <sha>                  (SUPERSEDED only)
fixes: <rounds used in step 3>
schemas: not-relevant | regenerated | proved-empty
guards: <exit status of the last verify.sh run>
out-of-scope: <path> <code> <identifier> -- <compiler message>
                                      (one line per file and identifier you fixed
                                       outside the task's files; none -> omit)
cmd: <command> = <exit status>        (one line per command you ran, in order)
--- errors ---
<empty on PASS; otherwise the full compiler/guard output with file:line>

   result is PASS only if every step-2 gate and the last verify.sh run exited 0
   and step 5 did not fail.

7. Publish — your commits plus the verdict, to ${ref} and nowhere else:
     git commit --allow-empty -F <file>
     git push origin HEAD:${ref}
   If the push fails, print the error. Then stop.
PROMPT
}

# GATE ONLY. Landing syncs a built branch onto main, and the synced head needs the
# project's landing gate (no cargo) before it can go up. The gate runs on a VM like
# every other check. The session judges and never fixes: a fix would land on a head
# cargo has not built.
gate_prompt() {
  local task="$1" head="$2" ref="$3"
  cat <<PROMPT
Run the landing gate on commit ${head} of task ${task}. Do not run cargo, do not
edit any file, do not fix anything, and make no commit but the empty one in step 4.

HARD LIMITS. The only ref you may push is ${ref}. Never push any other branch,
never open, comment on or merge a pull request, never change repository settings.

1. git fetch origin ${head} main && git checkout --detach ${head}
   Do NOT rebase or merge. BASE=\$(git merge-base HEAD origin/main)
2. bash .claude/hooks/session-start.sh
   PYTHONPATH=scripts bash scripts/verify.sh
   Run the second in the background with timeout: 7200000 and wait for its completion
   notification; do not poll its log. Record both exit statuses.
   If the gate changed tracked files, leave them uncommitted.
3. Write the verdict text to a file outside the repository:

CLOUD-VERIFY-V2
task: ${task}
launched: ${head}
base: <\$BASE>
result: PASS | FAIL | INCONCLUSIVE
guards: <exit status of verify.sh>
cmd: bash .claude/hooks/session-start.sh = <exit status>
cmd: PYTHONPATH=scripts bash scripts/verify.sh = <exit status>
--- errors ---
<empty on PASS; otherwise the full output of each failed stage>

   result is PASS only if verify.sh exited 0, FAIL if it reported a failure, and
   INCONCLUSIVE if it was stopped before it finished.
4. Publish, whatever the result:
     git commit --allow-empty -F <file>
     git push origin HEAD:${ref}
   If the push fails, print the error. Then stop.
PROMPT
}

# CHECKS ONLY. A task whose diff holds nothing cargo reads (reads-cargo.sh) gets the
# project's checks and no compile: minutes instead of most of an hour. Unlike a gate-only
# run this is the task's whole verify, so the session fixes what it can in the task's files.
no_cargo_prompt() {
  local task="$1" head="$2" ref="$3" cap="$4" sync_text="$5" rebased_line="$6" prior_text="$7"
  cat <<PROMPT
Check commit ${head} of task ${task}, fixing what you can within the task's scope.
This change holds nothing cargo compiles or its tests read, so DO NOT RUN cargo AT ALL,
and change no .rs file, Cargo manifest, schema or game data file.
${prior_text}
WHATEVER HAPPENS BELOW, END with step 5. A result that exists only in your transcript
was never delivered.

HARD LIMITS. The only ref you may push is ${ref}. Never push any other branch,
never open, comment on or merge a pull request, never change repository
settings. Your commits are inspected before anything uses them, and work that
breaks these rules is discarded.

${sync_text}

2. Run the project's checks. First the setup hook, then the checks:
     bash .claude/hooks/session-start.sh
     PYTHONPATH=scripts bash scripts/verify.sh
   Run the second in the background with timeout: 7200000 and wait for its completion
   notification; do not poll its log. Record both exit statuses. If it is stopped before
   it finishes, go to step 4 with result: INCONCLUSIVE.

3. Fix what it flags, in the task's files only, at most ${cap} rounds of fix -> commit ->
   run verify.sh again. Fix causes, not symptoms: deleting a test or a file, or weakening
   a check or an assertion, gets all of your work rejected. Commit each round as
   'fix: <what>' with a 'Stage: architect' line. Anything you may not fix, or still red
   after ${cap} rounds -> result: FAIL. No commit may follow the last verify.sh run.

4. Write the verdict text to a file outside the repository:

CLOUD-VERIFY-V2
task: ${task}
launched: ${head}
base: <\$BASE>${rebased_line}
result: PASS | FAIL | SUPERSEDED | INCONCLUSIVE
superseded-by: <sha>                  (SUPERSEDED only)
fixes: <rounds used in step 3>
schemas: not-relevant
guards: <exit status of the last verify.sh run>
cmd: <command> = <exit status>        (one line per command you ran, in order)
--- errors ---
<empty on PASS; otherwise the full output of each failed stage>

   result is PASS only if the last verify.sh run exited 0.

5. Publish your commits plus the verdict, to ${ref} and nowhere else:
     git commit --allow-empty -F <file>
     git push origin HEAD:${ref}
   If the push fails, print the error. Then stop.
PROMPT
}

# The prompt of a commit gate (see COMMIT GATE below). `verify` is the landing gate on
# this one commit, so it is gate_prompt. `guards` runs only the guards the diff reaches,
# and runs them on the base too when one fails: the caller is stopped only by a failure
# the base does not have.
commit_gate_prompt() {
  local task="$1" head="$2" ref="$3" kind keep base keep_text="If the guards changed tracked files, leave them uncommitted."
  { read -r _; read -r kind; read -r base; read -r keep; } < "$STATE_DIR/$task.gate-commit"
  [ "$kind" = guards ] || { gate_prompt "$task" "$head" "$ref"; return; }
  [ -z "$keep" ] || keep_text="If the guards on ${head} changed the tracked file ${keep} and no other,
   commit that one file alone: git commit -m 'chore: lower the baseline' -- ${keep}
   Leave any other change uncommitted."
  cat <<PROMPT
Run the project's guards on commit ${head}. Do not run cargo, do not edit any file, do not
fix anything, and make no commit but those steps 2 and 4 name.

HARD LIMITS. The only ref you may push is ${ref}. Never push any other branch,
never open, comment on or merge a pull request, never change repository settings.

1. git fetch origin ${head} main && git checkout --detach ${head}
   Do NOT rebase or merge. BASE=${base}
2. bash .claude/hooks/session-start.sh
   git diff --name-only \$BASE ${head} > /tmp/gate-changed
   PYTHONPATH=scripts python3 scripts/run_guards.py --base-sha \$BASE --changed-files /tmp/gate-changed > /tmp/gate-head.log 2>&1
   Record its exit status, then list what failed:
     sed -n 's/^::error::\(.*\) failed (exit .*/\1/p' /tmp/gate-head.log | sort -u
   ${keep_text}
   Only if that list is not empty, run the same guards on the base, from a second worktree:
     git worktree add --detach /tmp/gate-base \$BASE && cd /tmp/gate-base
     PYTHONPATH=/tmp/gate-base/scripts python3 scripts/run_guards.py --base-sha \$BASE --changed-files /tmp/gate-changed > /tmp/gate-base.log 2>&1
   and list what failed there with the same sed on /tmp/gate-base.log. Go back to the
   first checkout afterwards.
3. Write the verdict text to a file outside the repository:

CLOUD-VERIFY-V2
task: ${task}
launched: ${head}
base: ${base}
result: PASS | FAIL | INCONCLUSIVE
guards: <exit status of run_guards.py on ${head}>
failed: <guard>                       (one line per guard the first list names)
failed-on-base: <guard>               (one line per guard the second list names)
--- errors ---
<the output of each guard that failed on ${head}; empty when none did>

   result is PASS if run_guards.py exited 0 on ${head}, FAIL if it named a failed guard,
   and INCONCLUSIVE if it did not run to its end.
4. Publish, whatever the result:
     git commit --allow-empty -F <file>
     git push origin HEAD:${ref}
   If the push fails, print the error. Then stop.
PROMPT
}

# Whether a verdict records the project's landing gate at exit 0.
# The last run counts: the guards run first and again after any fix.
gate_green() { grep -E '^cmd: .*scripts/verify\.sh( .*)? = [0-9]+$' <<< "$1" | tail -1 | grep -E ' = 0$' >/dev/null; }

cmd_launch() {
  local task="${1:?task id}" branch="${2:?branch}"
  mkdir -p "$STATE_DIR"

  command -v claude >/dev/null || die "claude not on PATH"
  command -v script >/dev/null || die "script(1) not on PATH — no way to allocate a pty"
  # The VM clones the GitHub remote; it never sees the local worktree.
  is_commit_gate "$task" || git ls-remote --exit-code --heads origin "$branch" >/dev/null 2>&1 \
    || die "branch $branch is not on origin — push it before offloading" 98

  local head ref out sid
  head="$(launch_head "$task")" || die "cannot read HEAD" 98
  ref="$(ref_for "$task" "$head")"

  # `--model` and `--effort` must precede `--cloud`: `--cloud` takes an optional
  # description, so `--cloud --effort low "..."` swallows the flag and the prompt
  # never arrives.
  local repair=0 resolve=0 wide=0 prior="" effort="$EFFORT"
  [ -f "$STATE_DIR/$task.cloud.main-repair" ] && repair=1
  [ -f "$STATE_DIR/$task.cloud.wide" ] && wide=1
  prior="$(cat "$STATE_DIR/$task.cloud.prior-rejection" 2>/dev/null)"
  [ -f "$STATE_DIR/$task.cloud.resolve" ] && { resolve=1; effort="$RESOLVE_EFFORT"; }
  space_launch "$task"
  out="$(script -qec "claude --model $(model_for "$task") --effort $effort --cloud $(printf '%q' "$(verify_prompt "$task" "$head" "$ref" "${CLOUD_VERIFY_FIX_CAP:-3}" "$repair" "$resolve" "$wide" "$prior")")" /dev/null 2>&1)"
  sid="$(printf '%s' "$out" | sed -n 's/.*\(session_[A-Za-z0-9]\{8,\}\).*/\1/p' | head -1)"
  [ -n "$sid" ] || { printf '%s\n' "$out" >&2; die "no session id in launch output"; }

  rm -f "$STATE_DIR/$task.cloud.delivered" "$STATE_DIR/$task.cloud.started"
  printf '%s\n' "$sid"  > "$STATE_DIR/$task.cloud.session"
  printf '%s\n' "$ref"  > "$STATE_DIR/$task.cloud.ref"
  printf '%s\n' "$head" > "$STATE_DIR/$task.cloud.launched-head"
  date +%s              > "$STATE_DIR/$task.cloud.launched"
  printf 'launched %s session=%s head=%s ref=%s\n' "$task" "$sid" "$head" "$ref"
}

field() { printf '%s\n' "$1" | sed -n "s/^$2: *//p" | head -1; }

# A commit gate judges a commit, named in its own record; every other launch is of the
# worktree it runs in.
is_commit_gate() { [ -f "$STATE_DIR/$1.gate-commit" ]; }
launch_head() {
  if is_commit_gate "$1"; then head -1 "$STATE_DIR/$1.gate-commit"; else git rev-parse HEAD; fi
}

# Hold launches LAUNCH_SPACING seconds apart across every watcher on this box.
# The lock is released before the launch itself, so a slow launch never blocks
# the next one for longer than the spacing.
#
# RE-CHECKS GO FIRST, and so do landing gates (`<task>.cloud.gate`), which are
# minutes long and all that stands between a built branch and its merge. `<task>.freshness` marks a build that already passed and is
# out again because main moved (relaunch-verify.sh). In one line with everything
# else it waited behind every branch never built, and the longer it waited the
# likelier main was to move under it again: with sixty first builds in line, four
# passed branches had not been relaunched after 50 minutes. A main-repair is in
# the same class, since the builds held for a red main wait on it. First builds
# are not starved: FRESHNESS_CAP bounds the re-checks of a task. Within a class
# the oldest goes first.
#
# Each waiter holds a ticket in .launch-queue, named by class and arrival time and
# flocked on fd 8, as in verify-sem.sh. A ticket nobody has locked belongs to a
# dead watcher, and whoever meets it removes it.
#
# The first in line also waits for a free container (`slot_free`). It keeps its
# ticket and looks at the line again after each wait, so a re-check that arrives
# while the account is full still goes ahead of it. QUEUED_AT is the arrival time
# of the watcher's first launch: one that was refused a container returns to its
# old place and not to the back.
space_launch() {
  local task="$1" stamp="$STATE_DIR/.last-launch" queue="$STATE_DIR/.launch-queue" last now wait t ticket="" class=1
  if [ -s "$STATE_DIR/$task.freshness" ] || [ -f "$STATE_DIR/$task.cloud.main-repair" ] \
     || [ -f "$STATE_DIR/$task.cloud.gate" ] || is_commit_gate "$task"; then class=0; fi
  # Locked under a hidden name, then moved into view: a ticket is never visible
  # unlocked while its owner lives. No ticket means no order, not no launch.
  if mkdir -p "$queue" 2>/dev/null; then
    t="$queue/.$BASHPID"
    if exec 8>"$t" && flock -n 8 2>/dev/null; then
      ticket="$queue/$class-${QUEUED_AT:-$(date +%s%N)}.$BASHPID"
      mv "$t" "$ticket" 2>/dev/null || ticket=""
    fi
  fi
  while :; do
    if [ -n "$ticket" ] && ! first_in_line "$queue" "$ticket"; then sleep "${CLOUD_VERIFY_QUEUE_POLL:-3}"; continue; fi
    slot_free || { sleep "$SLOT_POLL"; continue; }
    # The count takes seconds, long enough for a re-check to arrive meanwhile.
    if [ -z "$ticket" ] || first_in_line "$queue" "$ticket"; then break; fi
  done
  exec 9>"$STATE_DIR/.launch.lock"
  flock 9 2>/dev/null || true
  last="$(cat "$stamp" 2>/dev/null || echo 0)"; now="$(date +%s)"
  wait=$((last + LAUNCH_SPACING - now))
  [ "$wait" -gt 0 ] && sleep "$wait"
  date +%s > "$stamp"
  # The ticket goes with the lock, so the next in line is chosen when a launch is
  # free to go and not up to a whole spacing earlier.
  [ -z "$ticket" ] || rm -f "$ticket"
  exec 8>&- 9>&-
}

# Whether the account has a container free. A count that cannot be read lets the
# launch go: a refusal only sends it back here, while holding on an API that is
# down would stop the lane.
slot_free() {
  local live
  live="$("$CLOUD_SESSION" LIVE 2>/dev/null)" || return 0
  case "$live" in ''|*[!0-9]*) return 0 ;; esac
  [ "$live" -lt "$MAX_LIVE" ]
}

# Whether <ticket> is the first live one in <queue>, clearing dead ones ahead of it.
first_in_line() {
  local t
  for t in "$1"/*; do
    [ "$t" = "$2" ] && return 0
    [ -e "$t" ] || continue
    if flock -n "$t" true 2>/dev/null; then rm -f "$t"; else return 1; fi
  done
  return 0
}

# Whether the launched session's sandbox came up, from its event log:
# `started`, `failed:<step> <category>`, or `pending` (also for an unreadable
# log — a network blip must never read as a dead session). Once started, the
# marker stops further reads: a started session cannot un-start.
startup_state() {
  local task="$1" sid
  [ -f "$STATE_DIR/$task.cloud.started" ] && { echo started; return; }
  sid="$(cat "$STATE_DIR/$task.cloud.session" 2>/dev/null)"
  [ -n "$sid" ] || { echo pending; return; }
  "$CLOUD_SESSION" EVENTS "$sid" 2>/dev/null | python3 -c '
import json, sys
try:
    events = json.load(sys.stdin).get("data") or []
except Exception:
    print("pending"); sys.exit()
logs = [(e.get("data") or {}) for e in events if e.get("type") == "env_manager_log"]
steps = [(d.get("extra") or {}) for d in logs]
if any(x.get("step_id") == "start_cc" and x.get("step_status") == "completed" for x in steps):
    print("started")
else:
    bad = next((x for x in steps if x.get("step_status") == "failed"), None)
    print("failed:%s %s" % (bad.get("step_id", "?"), bad.get("provision_error_category", "")) if bad else "pending")
' 2>/dev/null || echo pending
}

# When a session that stopped on a usage limit may be tried again (epoch), or
# nothing. Such a session reads as failed and never publishes, so waiting on its
# ref spent the whole DEADLINE and then relaunched it into the same limit. The
# event log is read only once the session's last turn failed.
limit_reset() {
  local sid
  sid="$(cat "$STATE_DIR/$1.cloud.session" 2>/dev/null)"
  [ -n "$sid" ] || return 0
  case "$(session_status "$1" | tr '[:upper:]' '[:lower:]')" in *failed) ;; *) return 0 ;; esac
  "$CLOUD_SESSION" EVENTS "$sid" 2>/dev/null | python3 -c '
import json, sys, time
hit, resets = False, []
def walk(x):
    global hit
    if isinstance(x, dict):
        hit = hit or x.get("api_error") == "usage_limit_reached"
        if x.get("status") == "rejected" and isinstance(x.get("resetsAt"), (int, float)):
            resets.append(int(x["resetsAt"]))
        for v in x.values(): walk(v)
    elif isinstance(x, list):
        for v in x: walk(v)
try:
    walk(json.load(sys.stdin))
except Exception:
    sys.exit()
if hit:
    print(max(resets) if resets else int(time.time()) + 3600)' 2>/dev/null
}

cmd_poll() {
  local task="${1:?task id}"
  local ref_file="$STATE_DIR/$task.cloud.ref"
  [ -r "$ref_file" ] || die "no launch state for $task — launch first"
  local ref launched now body
  ref="$(cat "$ref_file")"
  launched="$(cat "$STATE_DIR/$task.cloud.launched" 2>/dev/null || echo 0)"
  now="$(date +%s)"

  # ls-remote before fetch: asking for a ref that does not exist yet is the
  # normal pending case, not an error worth logging every minute.
  if [ -z "$(git ls-remote origin "$ref" 2>/dev/null)" ]; then
    local start
    start="$(startup_state "$task")"
    case "$start" in
      started) : > "$STATE_DIR/$task.cloud.started" ;;
      failed:*" rate_limited") die "session $(cat "$STATE_DIR/$task.cloud.session" 2>/dev/null) was refused a container (${start#failed:})" 91 ;;
      failed:*) die "session $(cat "$STATE_DIR/$task.cloud.session" 2>/dev/null) never started (${start#failed:})" 92 ;;
    esac
    local reset
    reset="$(limit_reset "$task")"
    if [ -n "$reset" ]; then
      "$GATE" limited "$reset"
      die "session $(cat "$STATE_DIR/$task.cloud.session" 2>/dev/null) stopped on a usage limit" 93
    fi
    # A commit gate compiles nothing, and a merge waits on it: no slow tail to allow for.
    local deadline="$DEADLINE"
    ! is_commit_gate "$task" || deadline="${CLOUD_GATE_DEADLINE:-3600}"
    [ $((now - launched)) -lt "$deadline" ] && exit 75
    die "no verdict after ${deadline}s — session never published; relaunch" 99
  fi

  git fetch -q origin "+$ref:$ref" 2>/dev/null || die "cannot fetch $ref" 99
  # The verdict IS the commit message; the commit is empty and carries no tree.
  body="$(git log -1 --format=%B "$ref" 2>/dev/null)" || die "cannot read $ref" 99

  # Before the delete below: from there on this box holds the only copy, and a
  # watcher that dies must leave enough behind for `resume` to judge it.
  printf '%s\n' "$body" > "$STATE_DIR/$task.cloud.verdict"
  printf '%s\n' "$ref" > "$STATE_DIR/$task.cloud.pending"

  # Delete the remote verdict branch now that it is read locally, so these do not
  # accumulate under refs/heads/. Guarded on the prefix: this deletes a remote
  # branch, and a bug here that reached task/* or main would be unrecoverable.
  case "$ref" in
    refs/heads/cloud-verify/*) git push -q origin --delete "$ref" 2>/dev/null || true ;;
    *) die "refusing to delete unexpected ref $ref" 99 ;;
  esac
  # The remote ref is gone from here on, so this launch can never answer again.
  # `resume` reads this to refuse waiting on it.
  printf '%s\n' "$ref" > "$STATE_DIR/$task.cloud.delivered"
  printf '%s\n' "$body"
  verdict_code "$body"; exit $?
}

# The exit code a verdict stands for (see the table at the top).
verdict_code() {
  case "$(field "$1" result)" in
    PASS)  return 0  ;;
    FAIL)  return 1  ;;
    SUPERSEDED) return 94 ;;
    STALE) return 98 ;;
    *)     return 99 ;;
  esac
}

# Detached driver: launch, poll to a terminal verdict, write the SAME sentinel the
# local verify wrapper writes, then fire the wakeup callback.
#
# WHY THE SAME SENTINEL. The relay's exit codes were chosen to match the
# Architect's existing vocabulary — 0 land, non-zero fix, 96/98 environment/base,
# 99 inconclusive-and-relaunch. So the cloud lane needs no second state-machine
# shape in INSTRUCTIONS.md: it writes `$STATE_DIR/<task>.exit` and every branch
# downstream behaves identically to a local build. A second shape would be a
# second thing to keep in sync, and the sentinel semantics are the part that has
# already cost real cycles when misread.
cmd_watch() {
  local task="${1:?task id}" branch="${2:?branch}" rc
  WAKE_ISSUE="${3:-$task}"
  local exit_file="$STATE_DIR/$task.exit"
  mkdir -p "$STATE_DIR"
  # The Architect and the Coordinator's sweep judge liveness by probing
  # /proc/$(cat <task>.pid). Without it a running cloud verify reads as a dead
  # build, and the re-dispatch that follows offloads the same task a second time.
  echo $$ > "$STATE_DIR/$task.pid"

  QUEUED_AT="$(date +%s%N)"
  # A commit gate has no branch to put on a newer main: it waits, and launches what it was given.
  if ! await_gate "$task" && ! is_commit_gate "$task"; then reoffload "$task" "$branch"; return 0; fi

  # Subshells are load-bearing, not style: cmd_launch/cmd_poll reach terminal
  # states via `die`/`exit`, which would take this driver down with them and
  # leave no sentinel at all — the silent-strand failure the 99 sentinel exists
  # to prevent. Running them in a subshell turns those exits into statuses.
  ( cmd_launch "$task" "$branch" ) >> "$STATE_DIR/$task.cloud.log" 2>&1
  rc=$?
  if [ "$rc" -ne 0 ]; then
    # A launch failure is an environment/base failure, never a build failure —
    # cargo did not run, so the code is not implicated.
    printf '%s\n' "$rc" > "$exit_file"
    wake; return 0
  fi
  # The VM is building; open the task's draft PR while it does, so the work is
  # visible and GitHub reports conflicts with main before landing. Here, not in
  # `offload`: this watcher has its own cgroup, and the Architect's run that
  # called offload can end and kill a child mid-command. Best effort: it always
  # exits 0, and land.sh opens the PR when no draft exists.
  if [ "$branch" = "task/$task" ]; then
    "${CLOUD_VERIFY_OPEN_DRAFT:-$(dirname "$0")/open-draft.sh}" "$task" >> "$STATE_DIR/$task.cloud.log" 2>&1 || true
  fi
  await_verdict "$task" "$branch"
}

# Wait until launch-gate.sh lets this task launch. 0 = it could at once; 1 = it
# waited, so the head it was to launch is behind main. Waiting here, in the
# detached watcher, is what covers every caller: the pid file reads as a live
# verify, so no sweep relaunches the task or wakes a model over it meanwhile.
await_gate() {
  local why last="" waited=0
  while why="$(gate_check "$1")"; [ $? -eq 3 ]; do
    [ "$why" = "$last" ] || echo "held: $why" >> "$STATE_DIR/$1.cloud.log"
    last="$why"; waited=1
    sleep "${CLOUD_VERIFY_HOLD_POLL:-300}"
  done
  return "$waited"
}

# Offload again after a hold, in the mode this launch was in: the VM never
# rebases, so the head has to be put on the main that ended the hold first.
reoffload() {
  local task="$1" branch="$2"
  (
    export ARCHITECT_CLOUD_LANE=1
    [ ! -f "$STATE_DIR/$task.cloud.main-repair" ] || export CLOUD_VERIFY_MAIN_REPAIR=1
    [ ! -f "$STATE_DIR/$task.cloud.resolve" ] || export CLOUD_VERIFY_RESOLVE=1
    [ ! -f "$STATE_DIR/$task.cloud.wide" ] || export CLOUD_VERIFY_WIDE=1
    [ ! -f "$STATE_DIR/$task.cloud.gate" ] || export CLOUD_VERIFY_GATE_ONLY=1
    cmd_offload "$task" "$branch" "$WAKE_ISSUE"
  ) >> "$STATE_DIR/$task.cloud.log" 2>&1 && return 0
  printf '98\n' > "$STATE_DIR/$task.exit"
  wake
}

# The half of `watch` after the launch: poll until the VM publishes a verdict,
# accept or reject its commits, write the sentinel, wake. Separate so `rewatch`
# can finish a launch whose watcher died without starting a second VM.
await_verdict() {
  local task="${1:?task id}" branch="${2:-}" rc starts=0 sid
  echo $$ > "$STATE_DIR/$task.pid"

  # Iteration cap as well as the wall-clock DEADLINE poll enforces. The two guard
  # different failures: the deadline bounds "the VM never answered", the cap
  # bounds "poll keeps saying pending faster than the deadline advances" — a
  # ref-name mismatch with a small CLOUD_VERIFY_POLL busy-spins for the whole
  # deadline otherwise, which is how this loop first hung.
  local n=0 cap="${CLOUD_VERIFY_MAX_POLLS:-2000}"
  while :; do
    ( cmd_poll "$task" ) >> "$STATE_DIR/$task.cloud.log" 2>&1
    rc=$?
    if [ "$rc" -eq 91 ] || [ "$rc" -eq 92 ]; then
      # Never started, so nothing was judged and nothing was spent: relaunch the
      # same head here rather than surfacing a 99, whose second occurrence in a
      # row escalates. Only from `watch`, which knows the branch, and only while
      # the worktree still sits on the launched head. A refused container (91) is
      # not a start: the relaunch waits in the queue for one, however often.
      [ "$rc" -eq 91 ] || starts=$((starts + 1))
      if [ -z "$branch" ] || [ "$starts" -gt "$START_RETRIES" ] \
         || [ "$(launch_head "$task" 2>/dev/null)" != "$(cat "$STATE_DIR/$task.cloud.launched-head" 2>/dev/null)" ]; then
        rc=99; break
      fi
      sid="$(cat "$STATE_DIR/$task.cloud.session" 2>/dev/null)"
      [ -n "$sid" ] && "$CLOUD_SESSION" DELETE "$sid" >/dev/null 2>&1
      if [ "$rc" -eq 91 ]; then sleep "$SLOT_POLL"; else sleep $((START_BACKOFF * starts)); fi
      ( cmd_launch "$task" "$branch" ) >> "$STATE_DIR/$task.cloud.log" 2>&1 || { rc=$?; break; }
      continue
    fi
    if [ "$rc" -eq 93 ]; then
      # A resumed watcher does not know the branch; its 99 is relaunched, and
      # that launch is held at the gate.
      [ -n "$branch" ] || { rc=99; break; }
      await_gate "$task"
      if is_commit_gate "$task"; then
        ( cmd_launch "$task" "$branch" ) >> "$STATE_DIR/$task.cloud.log" 2>&1 || { rc=$?; break; }
        continue
      fi
      reoffload "$task" "$branch"; return 0
    fi
    [ "$rc" -eq 75 ] || break
    n=$((n + 1))
    if [ "$n" -ge "$cap" ]; then rc=99; break; fi
    sleep "${CLOUD_VERIFY_POLL:-60}"
  done
  judge_verdict "$task" "$rc"
}

# Judge a verdict that has been read, write its sentinel and wake. Separate so
# `rejudge` can finish a verdict whose watcher died between the two.
judge_verdict() {
  local task="$1" rc="$2" exit_file="$STATE_DIR/$1.exit"
  if is_commit_gate "$task"; then
    if [ "$rc" -eq 0 ] || [ "$rc" -eq 1 ]; then
      ( judge_commit_gate "$task" ) >> "$STATE_DIR/$task.cloud.log" 2>&1; rc=$?
    fi
    printf '%s\n' "$rc" > "$exit_file"
    rm -f "$STATE_DIR/$task.cloud.pending"
    git push -q --no-verify origin --delete "$(candidate_ref "$task")" 2>/dev/null || true
    wake; return 0
  fi
  # The verdict is a claim; the commits are untrusted input. Nothing downstream —
  # the Architect's Landing or the Coordinator's sweep — sees a green sentinel
  # until this box has accepted them.
  if [ "$rc" -eq 0 ] || [ "$rc" -eq 1 ]; then
    ( accept_cloud_work "$task" ) >> "$STATE_DIR/$task.cloud.log" 2>&1 || rc=95
  elif [ "$rc" -eq 94 ]; then
    ( accept_superseded "$task" ) >> "$STATE_DIR/$task.cloud.log" 2>&1 || rc=95
  fi
  # Before the sentinel: landing deletes `<task>.base`. A run without cargo built
  # nothing, so it says nothing about whether main compiles.
  [ "$rc" -ne 0 ] || [ -f "$STATE_DIR/$task.cloud.gate" ] || [ -f "$STATE_DIR/$task.cloud.nocargo" ] || "$GATE" passed "$task" "$(cat "$STATE_DIR/$task.base" 2>/dev/null)" >> "$STATE_DIR/$task.cloud.log" 2>&1 || true
  printf '%s\n' "$rc" > "$exit_file"
  rm -f "$STATE_DIR/$task.cloud.pending"
  wake
}

# OUT-OF-SCOPE FIXES. Scope exists so one task's verify cannot rewrite another
# task's work or "fix" breakage that is already on main. An error the task's own
# diff caused is neither: a task that adds enum variants breaks every exhaustive
# match over that enum, wherever it lives, and bouncing that to the operator costs
# a full pipeline cycle for a mechanical fix. So such an edit is admitted — but
# only in a shape this box can check without compiling, because acceptance must
# stay cheap and the VM is untrusted:
#
#   - Declared. The verdict carries `out-of-scope: <path> <code> <identifier>`
#     for it; an undeclared path is rejected, so nothing reaches the tree unnamed.
#   - A qualifying error class. Each of these codes is the downstream half of a
#     change to a definition — a variant, field, signature, name or trait item.
#     Lints and every other code stay out: they are not tied to a definition the
#     diff changed, which is exactly the pre-existing breakage scope excludes.
#   - Tied to the diff. The identifier must sit on a +/- line of the task's own
#     Rust diff (base..launched head). That is the mechanical stand-in for
#     "compiles at base, fails at head": an error naming something the task did
#     not change cannot have been caused by it.
#   - Local to uses of it. Every hunk of the edit, with 3 lines of context, must
#     mention a declared identifier, and may remove at most
#     OOS_MAX_REMOVED_PER_HUNK lines. Adding match arms removes nothing; a call
#     site rewritten to a new signature removes a line or two (rustfmt reflow
#     included). Rewriting unrelated logic under the cover of a declaration
#     does neither.
#   - An existing .rs file. Compile errors live in Rust sources; a new file
#     cannot have one, and deleting files is refused for everything.
#
# What this does NOT bound: lines added inside a hunk that mentions the
# identifier. That residue is why accepted out-of-scope edits are listed in the
# PR body for the operator, whose merge stays the final gate.
OOS_CODES=" E0004 E0023 E0026 E0027 E0046 E0050 E0053 E0061 E0063 E0308 E0412 E0425 E0432 E0433 E0560 E0599 E0609 "
OOS_MAX_REMOVED_PER_HUNK=3
# An identifier that matches everything ties nothing to the diff.
RUST_KEYWORDS=" as async await break const continue crate dyn else enum extern false fn for if impl in let loop match mod move mut pub ref return self Self static struct super trait true type unsafe use where while "

# Prints why the edit to $1 is not admissible and returns 1, or returns 0.
#
# $6 is the commit the VM's edits are measured from: the launched head, or for a
# resolve-mode verify the main commit it rebased onto (the file's state there is
# what the VM started from; main's own changes to it are not the VM's edits).
check_out_of_scope() {
  local f="$1" base="$2" lease="$3" work="$4" body="$5" ids="" path code id rest
  local from="${6:-$lease}"
  case "$f" in *.rs) ;; *) echo "not a Rust file"; return 1 ;; esac
  git cat-file -e "$from:$f" 2>/dev/null || { echo "not present at the launched head"; return 1; }
  while read -r path code id rest; do
    [ "$path" = "$f" ] || continue
    case "$OOS_CODES" in *" $code "*) ;; *) echo "code '$code' does not qualify"; return 1 ;; esac
    printf '%s\n' "$id" | grep -qxE '[A-Za-z_][A-Za-z0-9_]+' || { echo "'$id' is not an identifier"; return 1; }
    case "$RUST_KEYWORDS" in *" $id "*) echo "'$id' is a keyword"; return 1 ;; esac
    # Not `grep -q`: it exits at the first match, the stages upstream die of
    # SIGPIPE once the diff outgrows a pipe buffer, and pipefail reads that as
    # "no match". A large task whose identifier changed early was refused every time.
    git diff -U0 "$base" "$lease" -- '*.rs' | grep -E '^[-+]' | grep -vE '^(\+\+\+|---) ' \
      | grep -w -- "$id" >/dev/null || { echo "'$id' is not on a line the task's diff changed"; return 1; }
    ids="$ids $id"
  done < <(printf '%s\n' "$body" | sed -n 's/^out-of-scope: *//p')
  [ -n "$ids" ] || { echo "undeclared"; return 1; }
  git diff -U3 "$from" "$work" -- "$f" | awk -v ids="$ids" -v max="$OOS_MAX_REMOVED_PER_HUNK" '
    function hit(s,   i) {
      for (i = 1; i <= n; i++) if (s ~ ("(^|[^A-Za-z0-9_])" w[i] "([^A-Za-z0-9_]|$)")) return 1
      return 0
    }
    function done_hunk() {
      if (bad) return
      if (!seen) { print "a hunk mentions no declared identifier"; bad = 1 }
      else if (rm > max) { print "a hunk removes " rm " lines (max " max ")"; bad = 1 }
    }
    BEGIN { n = split(ids, w, " ") }
    /^@@/ { if (in_hunk) done_hunk(); in_hunk = 1; seen = 0; rm = 0; next }
    !in_hunk { next }
    { if (hit(substr($0, 2))) seen = 1; if (substr($0, 1, 1) == "-") rm++ }
    END { if (in_hunk) done_hunk(); exit bad }'
}

# MAIN-REPAIR TASKS. A task that exists to restore a red `main` (the Architect
# offloads it with CLOUD_VERIFY_MAIN_REPAIR=1, recorded as
# `<task>.cloud.main-repair`) is the one case where an error already present at
# the base IS the task's: excluding pre-existing breakage is what scope is for
# everywhere else, and here it is the whole job. Without this a main-repair
# verify that met a second, unrelated break on main escalated it as "not mine"
# and stranded the very fix that would have unblocked everything.
#
# So for those tasks a declared edit to an existing .rs file is admitted without
# the diff-tie and per-hunk bounds — a lint like too-many-arguments is fixed by
# restructuring, not by editing uses of one identifier. Still enforced, for every
# task: the declaration (nothing reaches the tree unnamed, and the PR body lists
# it), no suppression, no deleted file, the guard suite. The operator's merge
# stays the final gate.
check_main_repair_edit() {
  local f="$1" lease="$2" body="$3" path rest
  case "$f" in *.rs) ;; *) echo "not a Rust file"; return 1 ;; esac
  git cat-file -e "$lease:$f" 2>/dev/null || { echo "not present at the launched head"; return 1; }
  while read -r path rest; do
    [ "$path" = "$f" ] && [ -n "$rest" ] && return 0
  done < <(printf '%s\n' "$body" | sed -n 's/^out-of-scope: *//p')
  echo "undeclared"; return 1
}

# Whether line $1 is in list $2. A here-string, not `printf | grep -q`: grep exits at
# the first match, printf dies of SIGPIPE once the list outgrows a pipe buffer, and
# pipefail reads that as "no match". A resolve's list holds every file main split the
# task's files into, so finished work was refused for touching the task's own files.
in_list() { grep -qxF -- "$1" <<< "$2"; }

reject() {
  printf '%s\n' "$1" > "$STATE_DIR/$TASK.cloud.rejected"
  cp -f "$STATE_DIR/$TASK.cloud.launched-head" "$STATE_DIR/$TASK.cloud.rejected-head" 2>/dev/null || true
  echo "REJECTED: $1"; exit 1
}

# Accept the VM's commits into the worktree, or refuse them. Refusal writes
# `<task>.cloud.rejected`, which closes the lane for that task *at that head*
# once a retry has also been refused (see cmd_offload). A different head (a
# rebase, a fix commit) is a different input and goes back to the cloud: a
# task-wide ban kept in-review verifies on the single local slot indefinitely,
# long after the rejected head was gone.
#
# RESOLVE MODE (`<task>.cloud.resolve`). The launched head conflicts with main,
# so the VM rebases it and its work cannot descend from that head. Descent is
# then checked against the main commit the VM names in `rebased-onto:`, which
# must be on origin/main, and every other bound is measured from that commit:
# what the VM changed relative to main must still be the task's own files,
# regenerated schemas or declared out-of-scope fixes. The task's original diff
# (base..launched head) stays the definition of "the task's files", so a
# resolution cannot widen the task by resolving into files it never touched.
accept_cloud_work() {
  # See in_list: never `printf ... | grep -q` on a file list here.
  TASK="$1"
  local ref lease base work f bad resolve=0 from onto=""
  ref="$(cat "$STATE_DIR/$TASK.cloud.ref")"
  lease="$(cat "$STATE_DIR/$TASK.cloud.launched-head" 2>/dev/null)"
  base="$(cat "$STATE_DIR/$TASK.base" 2>/dev/null)"
  [ -n "$lease" ] && [ -n "$base" ] || reject "launch state missing (launched-head/base)"
  work="$(git rev-parse --verify -q "$ref^")" || reject "verdict commit has no parent"
  [ -f "$STATE_DIR/$TASK.cloud.resolve" ] && resolve=1

  git diff --quiet "$work" "$ref" || reject "verdict commit carries file changes"
  [ ! -f "$STATE_DIR/$TASK.cloud.gate" ] || [ "$work" = "$lease" ] || reject "a gate-only run published commits"
  local task_files body why repair=0
  body="$(cat "$STATE_DIR/$TASK.cloud.verdict" 2>/dev/null)"
  # Accepted, and killed before the sentinel: only the bookkeeping is left.
  if accepted "$TASK" "$work"; then
    record_accepted "$work" "$resolve" "$body"
    echo "accepted before the interruption: worktree at $work"
    return 0
  fi
  # An acceptance killed mid-suite left the worktree on the work it was judging.
  rewind_unaccepted "$lease" "$work" || reject "the worktree holds the unjudged cloud work and cannot be put back"
  [ "$(git rev-parse HEAD)" = "$lease" ] || reject "worktree moved since launch"

  if [ "$resolve" = 1 ]; then
    onto="$(field "$body" rebased-onto)"
    [ -n "$onto" ] && git cat-file -e "$onto^{commit}" 2>/dev/null \
      || reject "resolve verify names no rebased-onto commit"
    git fetch -q origin main 2>/dev/null || true
    git merge-base --is-ancestor "$onto" origin/main 2>/dev/null || reject "rebased-onto $onto is not on origin/main"
    git merge-base --is-ancestor "$onto" "$work" || reject "cloud commits do not descend from rebased-onto"
    from="$onto"
  else
    git merge-base --is-ancestor "$lease" "$work" || reject "cloud commits do not descend from the launched head"
    from="$lease"
  fi

  # Scope: every file the VM changed must be one of the task's files, a
  # regenerated schema, or a declared out-of-scope fix the task's own diff
  # forced (`check_out_of_scope`).
  task_files="$(git diff --name-only "$base" "$lease")"
  local task_records=""
  [ "$resolve" = 0 ] || task_records="$(python3 "$(dirname "$0")/changed-records.py" "$base" "$lease")"
  # A resolve ports the task onto main, and main may have moved the task's
  # files since (one layout change moved every data file under a new root).
  # The port then edits the file at main's path, which the task's original
  # diff never named, and a correct resolution was rejected as out of scope.
  # Main's own renames of the task's files carry its scope to the new path;
  # anything main renamed that the task never touched stays out. Read commit
  # by commit, oldest first, not as one base..onto diff: a file main renamed
  # and then rewrote no longer looks like a rename end to end, and a file moved
  # twice has to be followed through each move.
  #
  # A split is followed too: a commit that deletes one of the task's files and
  # adds files in the same directory has dissolved it into them (one data file
  # laid out as one file per level). git may report no rename, or a rename to
  # whichever successor kept the most of the old content, so a rename in a
  # commit that also adds siblings is read as the same split. Each file that
  # commit added beside the old one carries its scope; files it added elsewhere
  # do not.
  if [ "$resolve" = 1 ]; then
    local status old new split_dirs="" added=""
    flush_split() {
      local d a
      while IFS= read -r d; do
        [ -n "$d" ] || continue
        while IFS= read -r a; do
          [ -n "$a" ] && [ "$(dirname -- "$a")" = "$d" ] && task_files="$task_files"$'\n'"$a"
        done <<< "$added"
      done <<< "$split_dirs"
      split_dirs=""; added=""
    }
    while IFS=$'\t' read -r status old new; do
      case "$status" in
        COMMIT) flush_split ;;
        R*) in_list "$old" "$task_files" \
              && task_files="$task_files"$'\n'"$new" && split_dirs="$split_dirs"$'\n'"$(dirname -- "$new")" ;;
        D) in_list "$old" "$task_files" && split_dirs="$split_dirs"$'\n'"$(dirname -- "$old")" ;;
        A) added="$added"$'\n'"$old" ;;
      esac
    done < <(git log --reverse -M --name-status --diff-filter=RDA --format=tformat:COMMIT "$base..$from")
    flush_split
  fi
  [ -f "$STATE_DIR/$TASK.cloud.main-repair" ] && repair=1
  [ -f "$STATE_DIR/$TASK.cloud.wide" ] && repair=1
  bad=""
  while IFS= read -r f; do
    [ -z "$f" ] && continue
    case "$f" in assets/schemas/*) continue ;; esac
    in_list "$f" "$task_files" && continue
    # A record the task changed, in the file main keeps that record in.
    case "$f" in assets/packs/*/data/*/*/*.json)
      in_list "${f#assets/packs/*/data/}" "$task_records" && continue ;;
    esac
    if [ "$repair" = 1 ]; then
      why="$(check_main_repair_edit "$f" "$from" "$body")" || bad="$bad $f ($why)"
      continue
    fi
    why="$(check_out_of_scope "$f" "$base" "$lease" "$work" "$body" "$from")" || bad="$bad $f ($why)"
  done < <(git diff --name-only "$from" "$work")
  [ -z "$bad" ] || reject "cloud commits touch files outside the task:$bad"

  # Uncommitted edits are refused only where the cloud commits land. A guard run
  # by the pre-push hook during offload can rewrite a tracked baseline file, so
  # "any dirt" rejected every cloud fix; dirt elsewhere survives the fast-forward
  # and the `reset --keep` rollback untouched.
  bad=""
  while IFS= read -r f; do
    [ -z "$f" ] && continue
    in_list "$f" "$(git diff --name-only "$lease" "$work")" && bad="$bad $f"
  done < <(git status --porcelain | cut -c4-)
  [ -z "$bad" ] || reject "uncommitted edits to files the cloud commits change:$bad"

  # The prompt forbids these; this is what makes the prohibition hold. In resolve
  # mode the measured diff also carries the task's own lines, so what the task
  # itself already added or deleted is subtracted rather than charged to the VM.
  local added own=""
  added="$(suppressions "$from" "$work")"
  [ "$resolve" = 1 ] && own="$(suppressions "$base" "$lease")"
  if [ -n "$(comm -23 <(printf '%s\n' "$added" | sed '/^$/d') <(printf '%s\n' "$own" | sed '/^$/d'))" ]; then
    reject "cloud commits add a lint or test suppression"
  fi
  added="$(git diff --diff-filter=D --name-only "$from" "$work" | sort -u)"
  own=""
  [ "$resolve" = 1 ] && own="$(git diff --diff-filter=D --name-only "$base" "$lease" | sort -u)"
  if [ -n "$(comm -23 <(printf '%s\n' "$added" | sed '/^$/d') <(printf '%s\n' "$own" | sed '/^$/d'))" ]; then
    reject "cloud commits delete files"
  fi

  # A FAIL verdict cannot land, so its commits are not taken. The worktree stays at
  # the launched head and the next launch builds the fix again.
  if [ "$(field "$body" result)" = FAIL ] && [ "$work" != "$lease" ]; then
    echo "not taken: FAIL verdict; $(git rev-list --count "$from..$work") commit(s) left on $ref, worktree stays at $lease"
    return 0
  fi

  # The guard suite is judged from the verdict, not run again: the operator's machine
  # runs no checks, and a re-run here held finished work for hours. What bounds an
  # untrusted VM is the scope, suppression and deletion checks above, which read the
  # commits themselves, and the operator's merge.
  if [ "$work" != "$lease" ] && ! gate_green "$body"; then
    reject "the verdict does not record scripts/verify.sh green on the cloud commits"
  fi
  # No cargo ran, so nothing may land from this run that cargo would have to judge.
  if [ -f "$STATE_DIR/$TASK.cloud.nocargo" ]; then
    gate_green "$body" || [ "$(field "$body" result)" != PASS ] \
      || reject "the verdict does not record scripts/verify.sh green"
    git diff --quiet "$from" "$work" || ! "$READS_CARGO" "$from" "$work" \
      || reject "a run without cargo carries a change cargo reads"
  fi

  if [ "$resolve" = 1 ]; then
    git reset -q --keep "$work" || reject "moving the worktree to the resolved work failed"
  else
    git merge -q --ff-only "$work" || reject "fast-forward to cloud work failed"
  fi
  # A resolved branch is a rewrite of the one on origin, so Landing's plain push
  # would be refused. Publish it here, leased on the head this box launched, so
  # a branch someone else moved meanwhile is refused rather than overwritten.
  if [ "$resolve" = 1 ]; then
    local branch
    branch="$(git branch --show-current)"
    if ! git push -q --no-verify --force-with-lease="$branch:$lease" origin "HEAD:$branch"; then
      git reset -q --keep "$lease"
      reject "push of the resolved $branch refused (moved on origin since launch)"
    fi
  fi

  record_accepted "$work" "$resolve" "$body"
  echo "accepted: worktree at $work ($(git rev-list --count "$from..$work") commit(s) over $from)"
}

# Write down that $1 was accepted. Repeatable, since a watcher can die between
# any two of these; `.cloud.head` goes first because it is what says so.
record_accepted() {
  local work="$1" resolve="$2" body="$3"
  printf '%s\n' "$work" > "$STATE_DIR/$TASK.cloud.head"
  if [ "$resolve" = 1 ]; then
    field "$body" rebased-onto > "$STATE_DIR/$TASK.base"
    # A passed resolve is spent, not tried. The mark is what land.sh and
    # relaunch-verify.sh read as "a resolve already came back", and they refuse a
    # second one: a guard against a conflict no resolve can settle. Left on after
    # a PASS, it read that way for a branch whose resolve had worked, and the next
    # time main moved into it (an hour's build is enough) the branch stalled for
    # an operator to delete the mark. A failed resolve returns above and keeps it.
    [ "$(field "$body" result)" = PASS ] && rm -f "$STATE_DIR/$TASK.cloud.resolve"
  fi
  rm -f "$STATE_DIR/$TASK.cloud.prior-rejection"
}

# Whether this box accepted $2 for task $1 and the worktree still holds it.
accepted() {
  [ "$(cat "$STATE_DIR/$1.cloud.head" 2>/dev/null)" = "$2" ] \
    && git merge-base --is-ancestor "$2" HEAD 2>/dev/null
}

# Put a worktree sitting exactly on unjudged cloud work $2 back on the launched
# head $1. Edits to files that work does not change survive, as in a rejection.
rewind_unaccepted() {
  [ "$1" != "$2" ] && [ "$(git rev-parse HEAD)" = "$2" ] || return 0
  git reset -q --keep "$1" || return 1
  echo "put back on the launched head $1: the acceptance of $2 never finished"
}

# Whether task $1's watcher is alive. This process does not count: the watcher
# itself offloads again after a hold.
watcher_alive() {
  local pid
  pid="$(cat "$STATE_DIR/$1.pid" 2>/dev/null)"
  [ -n "$pid" ] && [ "$pid" != "$$" ] && grep -q cloud-verify "/proc/$pid/cmdline" 2>/dev/null
}

# Every path that syncs, builds or publishes the worktree calls this first. 0 =
# it holds no unjudged cloud commits (any longer); 1 = it may, and the last line
# says why. Only a worktree sitting exactly on that work is put back: with later
# commits on top there is nothing to reset to without losing them, and the base
# the next acceptance measures from would hide the unjudged ones for good.
cmd_settle() {
  local task="${1:?task id}" ref lease work
  ref="$(cat "$STATE_DIR/$task.cloud.pending" 2>/dev/null)"
  [ -n "$ref" ] || return 0
  if watcher_alive "$task"; then echo "the verdict of $task is being judged"; return 1; fi
  # A sentinel ends the judging: accepted work is recorded, refused work is gone.
  [ ! -f "$STATE_DIR/$task.exit" ] || { rm -f "$STATE_DIR/$task.cloud.pending"; return 0; }
  lease="$(cat "$STATE_DIR/$task.cloud.launched-head" 2>/dev/null)"
  if [ -z "$lease" ] || ! work="$(git rev-parse --verify -q "$ref^")"; then
    echo "an acceptance of $task was interrupted and its launch state is gone"; return 1
  fi
  [ "$work" != "$lease" ] && ! accepted "$task" "$work" || return 0
  rewind_unaccepted "$lease" "$work" || { echo "cannot put the worktree back on the launched head $lease"; return 1; }
  if git merge-base --is-ancestor "$work" HEAD 2>/dev/null; then
    echo "the branch holds cloud commits up to $work that were never accepted"; return 1
  fi
}

# SUPERSEDED. A resolve verify that finds main already doing the task's work
# stops with no commits and names the main commit. Do not fold this into FAIL:
# `accept_cloud_work` rejects a commit-less resolve result (its parent is the
# launched head, not rebased-onto), so the task would sit `blocked` until an
# operator cancelled it by hand.
#
# The claim closes a task, so it is checked rather than trusted: the VM published
# no work, the commit is on origin/main, and it changed at least one of the
# task's own non-schema files. The overlap is the floor the operator's rule for
# closing unmerged work sets (a supersede claim over a disjoint file set once
# closed finished work), not proof; the VM's path:line citation is carried into
# the marker so the closing comment shows the reader what to check. The marker
# is what the Dispatcher closes on — the Architect has no API.
accept_superseded() {
  TASK="$1"
  local ref lease base work body sha task_files overlap
  ref="$(cat "$STATE_DIR/$TASK.cloud.ref")"
  lease="$(cat "$STATE_DIR/$TASK.cloud.launched-head" 2>/dev/null)"
  base="$(cat "$STATE_DIR/$TASK.base" 2>/dev/null)"
  [ -n "$lease" ] && [ -n "$base" ] || reject "launch state missing (launched-head/base)"
  work="$(git rev-parse --verify -q "$ref^")" || reject "verdict commit has no parent"
  body="$(cat "$STATE_DIR/$TASK.cloud.verdict" 2>/dev/null)"
  sha="$(field "$body" superseded-by)"
  [ -n "$sha" ] || reject "superseded verdict names no superseded-by commit"
  git fetch -q origin main 2>/dev/null || true
  # The verdict sits on the launched head, or on main itself when the VM had
  # already moved there to compare. Neither carries work of the VM's own.
  [ "$work" = "$lease" ] || git merge-base --is-ancestor "$work" origin/main 2>/dev/null \
    || reject "a superseded verdict must carry no commits"
  sha="$(git rev-parse --verify -q "$sha^{commit}")" || reject "superseded-by commit is unknown here"
  git merge-base --is-ancestor "$sha" origin/main 2>/dev/null || reject "superseded-by $sha is not on origin/main"
  task_files="$(git diff --name-only "$base" "$lease" | grep -v '^assets/schemas/')"
  # First-parent diff: a PR's merge commit stands for the whole PR.
  overlap="$(comm -12 <(printf '%s\n' "$task_files" | sed '/^$/d' | sort -u) \
    <(git diff --name-only "$sha^1" "$sha" 2>/dev/null | sort -u))"
  [ -n "$overlap" ] || reject "superseded-by $sha changes none of the task's files"
  {
    printf 'superseded-by: %s %s\n' "$sha" "$(git log -1 --format=%s "$sha")"
    printf 'overlap: %s\n' $overlap
    printf '%s\n' "$body" | sed -n '/^--- errors ---$/,$p' | sed 1d
  } > "$STATE_DIR/$TASK.superseded"
  echo "superseded: $TASK by $sha (overlap: $(printf '%s ' $overlap))"
}

suppressions() {  # lines adding a lint or test suppression in $1..$2
  bash "$(dirname "$0")/suppressions.sh" "$1" "$2"
}

# §Landing's sync: a branch already on origin is merged, never rebased, because
# Landing's push is not forced. Returns 1 on a conflict, with no rebase or merge
# left in progress.
sync_onto_main() {
  { ! git ls-remote --exit-code --heads origin "$1" >/dev/null 2>&1 && git rebase -q origin/main >/dev/null 2>&1; } \
    || { git rebase --abort >/dev/null 2>&1
         git merge -q --no-edit origin/main >/dev/null 2>&1 \
           || { git merge --abort >/dev/null 2>&1; return 1; }; }
}

# The Architect's only entry point to the lane. Exit 0 = offloaded (a watch is
# detached; exit the run as for a local launch). Exit 1 = not offloaded: the
# lane is off, or the worktree cannot be published (wrong branch, uncommitted
# changes, origin unreachable, a conflict with main after a resolve verify
# already came back). Declining is never an error and writes no sentinel.
#
# While the lane is on, every verify goes to the cloud: no concurrency bound, and
# no rejection count that sends a head to the local box. The cloud lane and local
# builds are exclusive (ARCHITECT_CLOUD_LANE), so a refusal here must never become
# a local build; do not re-add a gate that answers "run locally" while the lane is
# on. A launch that cannot pass yet (limit reached, main red) is still offloaded:
# its watcher waits at launch-gate.sh, and nothing else has to know.
cmd_offload() {
  local task="${1:?task id}" branch="${2:?branch}" verify_task="${3:-$1}"
  [ "${ARCHITECT_CLOUD_LANE:-}" = "1" ] || { echo "cloud lane off (ARCHITECT_CLOUD_LANE unset) — run locally"; exit 1; }
  [ ! -e "$STATE_DIR/$task.grouped" ] || { echo "its build is $(cat "$STATE_DIR/$task.grouped")'s (group_prs.py)"; exit 1; }
  cmd_settle "$task" || exit 1
  # A rejection at this head goes back to the cloud told why it was discarded:
  # most rejections are a guard the VM skipped or an undeclared edit, which a
  # session that knows the reason avoids. A later head starts clean.
  if [ -f "$STATE_DIR/$task.cloud.rejected" ]; then
    local rejected_head
    rejected_head="$(cat "$STATE_DIR/$task.cloud.rejected-head" 2>/dev/null || cat "$STATE_DIR/$task.cloud.launched-head" 2>/dev/null)"
    if [ -z "$rejected_head" ] || [ "$rejected_head" = "$(git rev-parse HEAD)" ]; then
      cp -f "$STATE_DIR/$task.cloud.rejected" "$STATE_DIR/$task.cloud.prior-rejection"
    else
      rm -f "$STATE_DIR/$task.cloud.prior-rejection"
    fi
    rm -f "$STATE_DIR/$task.cloud.rejected" "$STATE_DIR/$task.cloud.rejected-head" "$STATE_DIR/$task.cloud.retried-head"
  fi
  mkdir -p "$STATE_DIR"
  # The VM clones the remote, and the sync below has usually rewritten the branch
  # locally, so publish exactly this head. The base recorded here is what
  # acceptance scopes the VM's changes against.
  [ "$(git branch --show-current)" = "$branch" ] || { echo "not on $branch"; exit 1; }
  [ -z "$(git status --porcelain)" ] || { echo "uncommitted changes — commit them first"; exit 1; }
  git fetch -q origin main || { echo "cannot read origin/main"; exit 1; }
  # Every offload builds on current main, whoever calls it. Outside resolve mode
  # the VM is told not to rebase, so a head published as-is is built on whatever
  # base it last synced to. Only some callers synced first: a requeued base-red
  # verify went out on a head older than the fix it was waiting for, came back
  # red on a test main had already repaired, and was re-recorded as main's red
  # three times while its PR sat in draft. Syncing here, not in each caller, is
  # what stops a new call site from reopening that.
  if [ "${CLOUD_VERIFY_RESOLVE:-}" != "1" ] && ! git merge-base --is-ancestor origin/main HEAD; then
    if ! sync_onto_main "$branch"; then
      ! is_group "$task" || { echo "conflicts with origin/main, and a group is never rebased"; exit 1; }
      # A conflict is resolve mode's job, the hand-off Step 0 makes, but only
      # once: a resolve that already came back belongs to a model.
      [ ! -e "$STATE_DIR/$task.cloud.resolve" ] \
        || { echo "conflicts with origin/main and a resolve verify was already tried"; exit 1; }
      echo "conflicts with origin/main — offloading in resolve mode"
      CLOUD_VERIFY_RESOLVE=1
      # A resolution is new code, so it needs the whole build and not the gate alone.
      CLOUD_VERIFY_GATE_ONLY=""
    fi
  fi
  git merge-base HEAD origin/main > "$STATE_DIR/$task.base" || { echo "cannot read origin/main"; exit 1; }
  # --no-verify: the pre-push hook runs the full guard suite, minutes under build
  # load, and the Architect's run ends and kills this command mid-hook — after
  # `.base` is written, before the push — leaving no sentinel and a guard-rewritten
  # baseline that makes the next offload refuse as uncommitted. The push is only
  # the VM's input, and the VM runs the suite.
  git push -q --no-verify --force-with-lease -u origin "HEAD:$branch" || { echo "push of $branch failed"; exit 1; }
  rm -f "$STATE_DIR/$task.exit" "$STATE_DIR/$task.cloud.head" "$STATE_DIR/$task.cloud.verdict" "$STATE_DIR/$task.base-red" "$STATE_DIR/$task.superseded" \
    "$STATE_DIR/$task.cloud.pending"
  # Recorded as a file, not passed as env: the watcher runs in a transient scope
  # that does not inherit the caller's environment.
  local mode var mark
  # `<task>.no-cargo` marks a task filed `data-only` (dispatch.py). It is not one of the
  # `.cloud.` files a launch or a landing clears, so every later run of the task asks the
  # same question: a retry, a freshness re-check or a resolve of a change with nothing cargo
  # reads runs the checks alone, where each of them used to start a whole build.
  if [ -e "$STATE_DIR/$task.no-cargo" ] && [ "${CLOUD_VERIFY_MAIN_REPAIR:-}" != 1 ] && ! is_group "$task" \
     && ! "$READS_CARGO" "$(cat "$STATE_DIR/$task.base")" HEAD; then
    : > "$STATE_DIR/$task.cloud.nocargo"
  else
    rm -f "$STATE_DIR/$task.cloud.nocargo"
  fi
  for mode in main-repair:CLOUD_VERIFY_MAIN_REPAIR resolve:CLOUD_VERIFY_RESOLVE wide:CLOUD_VERIFY_WIDE gate:CLOUD_VERIFY_GATE_ONLY; do
    var="${mode#*:}"; mark="${mode%%:*}"
    if [ "${!var:-}" = "1" ]; then
      : > "$STATE_DIR/$task.cloud.$mark"
    else
      rm -f "$STATE_DIR/$task.cloud.$mark"
    fi
  done
  # What land.sh kept from the build belongs to that build's landing alone.
  [ "${CLOUD_VERIFY_GATE_ONLY:-}" = 1 ] || rm -f "$STATE_DIR/$task.cloud.built-verdict" "$STATE_DIR/$task.cloud.built-note"
  local why held=""
  why="$(gate_check "$task")"; [ $? -ne 3 ] || held=", held: $why"
  detach "$task" watch "$task" "$branch" "$verify_task"
  echo "offloaded $task$held"
}

# COMMIT GATE. Checks a single commit in the cloud for a script that is about to merge it
# and has no task verify to read: op-merge.sh before a main-repair merges, and the
# Planner's publish-roadmap.sh. Both used to run the project's checks on this machine.
#
# It never waits. The first call sends the commit out, a later one reads the answer, and
# the Dispatcher is woken in between (sentinel-callback.sh). Anything that is not a green
# verdict for exactly this commit is a non-zero exit, so a run that failed, was refused
# or never reported leaves the commit unmerged.
#
# Usage:  gate <gate-name> <sha> [verify|guards] [<file a guard may rewrite>]
#         from any checkout that holds the commit; the commit need not be on origin
# Exit:   0  green. The last line is the commit to merge: <sha>, or a child of it that
#            changes only the file named
#         1  red: stdout is what failed
#         3  out, or just sent: ask again
#         4  not checked and not going to be by itself: the lane is off, the commit cannot
#            be published, or GATE_TRIES runs of it gave no result
# State:  <gate-name>.gate-commit (sha, kind, base, file), .gate-tries, .gate-result, and
#         the usual .pid, .exit and .cloud.* of a cloud run.
candidate_ref() { printf 'refs/heads/cloud-verify/%s/candidate' "$1"; }

cmd_gate() {
  local key="${1:?gate name}" sha="${2:?sha}" kind="${3:-verify}" keep="${4:-}" k tries base
  [[ "$key" =~ ^gate-[A-Za-z0-9-]+$ ]] || { echo "a gate's name starts with gate-: $key"; exit 4; }
  [[ "$kind" =~ ^(verify|guards)$ ]] || { echo "unknown gate $kind"; exit 4; }
  [ "${ARCHITECT_CLOUD_LANE:-}" = 1 ] || { echo "cloud lane off (ARCHITECT_CLOUD_LANE unset)"; exit 4; }
  sha="$(git rev-parse -q --verify "$sha^{commit}")" || { echo "no such commit: $2"; exit 4; }
  mkdir -p "$STATE_DIR"; k="$STATE_DIR/$key"
  exec 7>"$STATE_DIR/.$key.lock"; flock 7 2>/dev/null || true
  if [ "$(sed -n 1,2p "$k.gate-commit" 2>/dev/null)" = "$sha"$'\n'"$kind" ]; then
    case "$(cat "$k.exit" 2>/dev/null)" in
      0) cat "$k.gate-result"; exit 0 ;;
      1) cat "$k.gate-result"; exit 1 ;;
      '') if watcher_alive "$key" || [ "$(( $(date +%s) - $(stat -c %Y "$k.gate-commit") ))" -lt 60 ]; then
            echo "the checks of ${sha:0:9} are out"; exit 3
          fi
          # Its watcher died. A launch on record may still answer; without one, send it again.
          if [ -f "$k.cloud.launched" ] && [ ! -f "$k.cloud.delivered" ]; then
            touch "$k.gate-commit"; detach "$key" rewatch "$key" 7>&-
            echo "the checks of ${sha:0:9} are out (watching them again)"; exit 3
          fi ;;
    esac
    tries="$(cat "$k.gate-tries" 2>/dev/null || echo 1)"
    [ "$tries" -lt "${GATE_TRIES:-3}" ] \
      || { echo "$tries cloud runs of ${sha:0:9} gave no result (the last ended $(cat "$k.exit" 2>/dev/null || echo unreported); $k.cloud.log)"; exit 4; }
    tries=$((tries + 1))
  else
    # Another commit's run is of no use to anyone now.
    watcher_alive "$key" && kill "$(cat "$k.pid")" 2>/dev/null
    drop_gate "$key"
    tries=1
  fi
  git fetch -q origin main 2>/dev/null
  base="$(git merge-base "$sha" origin/main 2>/dev/null)" || { echo "no merge base with origin/main"; exit 4; }
  git push -q --no-verify origin "+$sha:$(candidate_ref "$key")" 2>/dev/null \
    || { echo "cannot publish ${sha:0:9} for the cloud to read"; exit 4; }
  rm -f "$k.exit" "$k.pid" "$k.gate-result" "$k".cloud.*
  printf '%s\n' "$sha" "$kind" "$base" "$keep" > "$k.gate-commit"
  echo "$tries" > "$k.gate-tries"
  detach "$key" watch "$key" - "$key" 7>&-
  echo "the checks of ${sha:0:9} were sent to the cloud"; exit 3
}

# Forget a gate: its session, its published commit and its files.
drop_gate() {
  local key="$1" k="$STATE_DIR/$1" sid
  [ -f "$k.gate-commit" ] || return 0
  sid="$(cat "$k.cloud.session" 2>/dev/null)"
  [ -z "$sid" ] || "$CLOUD_SESSION" DELETE "$sid" >/dev/null 2>&1 || true
  git push -q --no-verify origin --delete "$(candidate_ref "$key")" 2>/dev/null || true
  git for-each-ref --format='%(refname)' "refs/heads/cloud-verify/$key/" | xargs -r -n1 git update-ref -d
  rm -f "$k".gate-commit "$k".gate-tries "$k".gate-result "$k".exit "$k".pid "$k".cloud.*
}

cmd_gate_drop() {
  local key="${1:?gate name}"
  [[ "$key" =~ ^gate-[A-Za-z0-9-]+$ ]] || exit 2
  watcher_alive "$key" && kill "$(cat "$STATE_DIR/$key.pid")" 2>/dev/null
  drop_gate "$key"
}

# Read a commit gate's verdict: 0 green, 1 red, 95 a verdict that proves neither.
judge_commit_gate() {
  local key="$1" k="$STATE_DIR/$1" sha kind base keep ref work body failed new
  { read -r sha; read -r kind; read -r base; read -r keep; } < "$k.gate-commit"
  no() { echo "NOT JUDGED: $1"; exit 95; }
  ref="$(cat "$k.cloud.ref")"; body="$(cat "$k.cloud.verdict")"
  [ "$(cat "$k.cloud.launched-head")" = "$sha" ] && [ "$(field "$body" launched)" = "$sha" ] || no "the verdict is of another commit"
  work="$(git rev-parse --verify -q "$ref^")" || no "verdict commit has no parent"
  git diff --quiet "$work" "$ref" || no "verdict commit carries file changes"
  if [ "$work" != "$sha" ]; then
    [ -n "$keep" ] && [ "$(git rev-parse "$work^@")" = "$sha" ] && [ "$(git diff --name-only "$sha" "$work")" = "$keep" ] \
      || no "the run published commits"
  fi
  if [ "$kind" = guards ]; then
    [[ "$(field "$body" guards)" =~ ^[0-9]+$ ]] || no "no exit status for the guards"
    failed="$(sed -n 's/^failed: *//p' <<< "$body" | sort -u)"
    if [ "$(field "$body" guards)" = 0 ]; then
      [ -z "$failed" ] && [ "$(field "$body" result)" = PASS ] || no "a green run that names failures"
      new=""
    else
      [ -n "$failed" ] || no "the guards failed and none is named"
      new="$(comm -23 <(printf '%s\n' "$failed") <(sed -n 's/^failed-on-base: *//p' <<< "$body" | sort -u))"
    fi
  elif [ "$(field "$body" result)" = PASS ]; then
    gate_green "$body" || no "the verdict does not record scripts/verify.sh green"
    new=""
  else
    new="scripts/verify.sh"
  fi
  if [ -n "$new" ]; then
    { sed -n '/^--- errors ---$/,$p' <<< "$body" | sed 1d | tail -60; echo "failed: $(tr '\n' ' ' <<< "$new")"; } > "$k.gate-result"
    exit 1
  fi
  { [ -z "${failed:-}" ] || echo "main already fails $(tr '\n' ' ' <<< "$failed")"; echo "$work"; } > "$k.gate-result"
  exit 0
}

# Start a watcher that outlives whoever started it. `setsid` alone is not enough:
# it leaves a new session in the caller's cgroup, and the caller is an Architect
# run inside `paperclip.service`, whose KillMode=control-group kills every process
# in the cgroup on restart. One restart killed ten watchers mid-verify; their VMs
# published green verdicts that nothing read for three hours. A transient scope
# is its own cgroup, the same reason local builds run under `verifyrun-<task>`.
detach() {
  local task="$1"; shift
  if systemd-run --user --scope --collect --quiet true >/dev/null 2>&1; then
    systemd-run --user --scope --collect --quiet --unit="cloudwatch-$task-$(date +%s)" \
      --setenv=PAPERCLIP_API_URL --setenv=PAPERCLIP_API_KEY --setenv=PAPERCLIP_AGENT_ID \
      setsid "$0" "$@" >/dev/null 2>&1 < /dev/null &
  else
    setsid "$0" "$@" >/dev/null 2>&1 < /dev/null &
  fi
}

# Finish a launched cloud verify whose watcher died: no sentinel, a recorded
# launch, and no live watcher. Never starts a VM — the launched session is still
# building or has already published, and `rewatch` reads the same ref it would.
# Run from the task's worktree, like `offload`.
#
# A verdict that was read but never judged (`.cloud.pending`) is judged now, from
# the copy on this box: the build is finished, and only the acceptance was lost.
#
# A launch whose verdict was already judged is NOT resumable, and exits 4 so the
# caller offloads afresh. Poll deletes the remote ref on reading it, so a rewatch
# of a delivered launch waits out the whole deadline for a ref that cannot
# reappear, then reports 99 — and two 99s escalate a task whose build finished.
# The state looks resumable whenever something cleared the sentinel but not the
# launch: a base-red requeue, a refused relaunch. The verdict it gave described
# an older main, which is why the sentinel was cleared in the first place, so the
# only useful next build is a new one on current main.
#
# A session that is still building on an older main is NOT discarded. main moves
# many times an hour; restarting every verify it overtakes would mean none ever
# finish. Landing's freshness gate re-verifies a stale green when it matters.
cmd_resume() {
  local task="${1:?task id}" verify_task="${2:-$1}" ref
  [ -f "$STATE_DIR/$task.cloud.launched" ] || { echo "no cloud launch recorded for $task"; exit 1; }
  [ ! -f "$STATE_DIR/$task.exit" ] || { echo "$task already has a sentinel ($(cat "$STATE_DIR/$task.exit"))"; exit 1; }
  if watcher_alive "$task"; then
    echo "watcher for $task is alive (pid $(cat "$STATE_DIR/$task.pid"))"; exit 1
  fi
  [ "$(git branch --show-current)" = "$(key_branch "$task")" ] || { echo "not in $(key_branch "$task")'s worktree"; exit 1; }
  ref="$(cat "$STATE_DIR/$task.cloud.ref" 2>/dev/null)"
  if [ -n "$ref" ] && [ "$(cat "$STATE_DIR/$task.cloud.pending" 2>/dev/null)" = "$ref" ] \
     && [ -s "$STATE_DIR/$task.cloud.verdict" ] && git rev-parse --verify -q "$ref^" >/dev/null; then
    detach "$task" rejudge "$task" "$verify_task"
    echo "resumed $task: judging the verdict its watcher had read"
    return 0
  fi
  if [ -n "$ref" ] && [ "$(cat "$STATE_DIR/$task.cloud.delivered" 2>/dev/null)" = "$ref" ]; then
    retire_launch "$task" "its verdict was already judged"
  fi
  # State written before `.cloud.delivered` existed: a finished session with no
  # ref on origin has nothing left to publish either.
  if [ -n "$ref" ] && [ -z "$(git ls-remote origin "$ref" 2>/dev/null)" ] \
     && [ "$(session_status "$task")" = "completed" ]; then
    retire_launch "$task" "its session finished and no verdict is on origin"
  fi
  detach "$task" rewatch "$task" "$verify_task"
  echo "resumed $task: watching $(cat "$STATE_DIR/$task.cloud.ref")"
}

# Prints the session's status bucket ("completed" once it has stopped), or
# nothing when it cannot be read. Unreadable is never treated as finished.
session_status() {
  local sid
  sid="$(cat "$STATE_DIR/$1.cloud.session" 2>/dev/null)"
  [ -n "$sid" ] || return 0
  "$CLOUD_SESSION" GET "$sid" 2>/dev/null | python3 -c '
import json, sys
try:
    print(json.load(sys.stdin).get("status_bucket") or "")
except Exception:
    pass' 2>/dev/null
}

# Drop a launch that will never answer, so nothing resumes it again, and delete
# its session once it has stopped (deleting a running one kills its build).
retire_launch() {
  local task="$1" why="$2" sid
  sid="$(cat "$STATE_DIR/$task.cloud.session" 2>/dev/null)"
  if [ -n "$sid" ] && [ "$(session_status "$task")" = "completed" ]; then
    "$CLOUD_SESSION" DELETE "$sid" >/dev/null 2>&1 || true
  fi
  rm -f "$STATE_DIR/$task.cloud.launched" "$STATE_DIR/$task.cloud.session"
  echo "not resumable: $task's cloud launch is over ($why) — offload afresh"
  exit 4
}

cmd_rewatch() {
  local task="${1:?task id}"
  WAKE_ISSUE="${2:-$task}"
  await_verdict "$task"
}

cmd_rejudge() {
  local task="${1:?task id}" rc
  WAKE_ISSUE="${2:-$task}"
  echo $$ > "$STATE_DIR/$task.pid"
  verdict_code "$(cat "$STATE_DIR/$task.cloud.verdict" 2>/dev/null)"; rc=$?
  judge_verdict "$task" "$rc"
}

# Mirrors the local wrapper's callback so a verdict does not wait for the next
# scheduled wake. Both go through sentinel-callback.sh, which wakes the
# Dispatcher's sentinel step; it wakes the Architect, naming the Verify task,
# only when the result needs a model.
wake() {
  "$(dirname "$0")/sentinel-callback.sh" "${WAKE_ISSUE}" || true
}

case "${1:-}" in
  launch) shift; cmd_launch "$@" ;;
  poll)   shift; cmd_poll   "$@" ;;
  watch)  shift; cmd_watch  "$@" ;;
  offload) shift; cmd_offload "$@" ;;
  accept)  shift; accept_cloud_work "$@" ;;
  accept-superseded) shift; accept_superseded "$@" ;;
  resume)  shift; cmd_resume "$@" ;;
  rewatch) shift; cmd_rewatch "$@" ;;
  rejudge) shift; cmd_rejudge "$@" ;;
  settle)  shift; cmd_settle "$@" ;;
  gate)    shift; cmd_gate "$@" ;;
  gate-drop) shift; cmd_gate_drop "$@" ;;
  *) printf 'usage: %s offload <task-id> <branch> [verify-task-id] | launch <task-id> <branch> | poll <task-id> | watch <task-id> <branch> | resume <task-id> [verify-task-id] | settle <task-id> | gate <gate-name> <sha> [verify|guards] [<file>] | gate-drop <gate-name>\n' "${0##*/}" >&2; exit 2 ;;
esac
