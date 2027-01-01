#!/usr/bin/env bash
# Unit test for op-merge.sh against a throwaway repo, with gh, land.sh,
# relaunch-verify.sh and the build census stubbed.
#
# Run: bash agents/architect/op-merge.test.sh
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
SUT="$HERE/op-merge.sh"
DIR="$(mktemp -d)"
trap 'rm -rf "$DIR"' EXIT
PASS=0; FAIL=0
check() { [ "$2" = "$3" ] && { PASS=$((PASS+1)); printf '  ok   %s\n' "$1"; } \
                         || { FAIL=$((FAIL+1)); printf '  FAIL %s (expected %s, got %s)\n' "$1" "$3" "$2"; }; }
has() { grep -qF -- "$2" <<< "$OUT" && { PASS=$((PASS+1)); printf '  ok   %s\n' "$1"; } \
                                   || { FAIL=$((FAIL+1)); printf '  FAIL %s (no "%s" in: %s)\n' "$1" "$2" "$OUT"; }; }

export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
export PAPERCLIP_PROJECT="$DIR/proj" XDG_CACHE_HOME="$DIR/cache"
S="$XDG_CACHE_HOME/paperclip-verify"; mkdir -p "$S"
CALLS="$DIR/calls"

# origin, a clone standing in for the project, and the task's worktree.
git init -q --bare -b main "$DIR/origin.git"
git clone -q "$DIR/origin.git" "$PAPERCLIP_PROJECT" 2>/dev/null
cd "$PAPERCLIP_PROJECT"
echo a > f; git add f; git commit -qm base; git push -q origin main
mkdir -p .paperclip/worktrees
git worktree add -q -b task/T-1 .paperclip/worktrees/T-1
( cd .paperclip/worktrees/T-1 && echo b > g && git add g && git commit -qm work && git push -q origin task/T-1 )
SHA="$(git -C .paperclip/worktrees/T-1 rev-parse HEAD)"

stub() { printf '#!/usr/bin/env bash\n%s\n' "$2" > "$DIR/$1"; chmod +x "$DIR/$1"; }
# `gh pr view` answers from PR_*; `gh api .../status` from STATUS (re-read from a
# file so a stubbed landing can turn it green mid-run).
stub gh "case \"\$1 \$2\" in
  'pr view') case \"\$*\" in *'--json body '*) printf '%s\n' \"\${PR_BODY:-}\"; exit 0 ;; esac
             printf '%s\t%s\t%s\t%s\t%s\t%s\n' \"\${PR_STATE:-OPEN}\" \"\${PR_HEAD:-task/T-1}\" \"\${PR_SHA:-$SHA}\" \"\${PR_MERGEABLE:-MERGEABLE}\" \"\${PR_DRAFT:-false}\" \"\${PR_TITLE:-T-1 title}\" ;;
  'pr merge') echo \"merge \$*\" >> $CALLS; exit \${MERGE_RC:-0} ;;
  'pr edit'|'pr ready') echo \"\$1 \$2\" >> $CALLS ;;
  api*) cat $DIR/status 2>/dev/null ;;
esac"
stub land "echo \"land \$*\" >> $CALLS; [ -z \"\${LAND_GREENS:-}\" ] || echo success > $DIR/status; echo \"land \$1: \${LAND_SAYS:-PR confirmed}\"; exit \${LAND_RC:-0}"
stub relaunch "echo \"relaunch \$* lane=\$ARCHITECT_CLOUD_LANE\" >> $CALLS; echo \"relaunch-verify \$1: \${RELAUNCH_SAYS:-relaunched in the cloud lane (first launch)}\"; exit \${RELAUNCH_RC:-0}"
stub census 'exit ${CENSUS_RC:-1}'
stub gate "echo \"gate \$*\" >> $CALLS; exit \${GATE_RC:-0}"
stub body 'printf "## What changed\nx\n\n## Verification\n- y\n"'
stub bodycheck "echo \"bodycheck \$1\" >> $CALLS; exit \${BODY_CHECK_RC:-0}"
stub reap "echo \"reap \$*\" >> $CALLS"
export OP_MERGE_GH="$DIR/gh" OP_MERGE_LAND="$DIR/land" OP_MERGE_RELAUNCH="$DIR/relaunch" OP_MERGE_CENSUS="$DIR/census" \
  OP_MERGE_GATE="$DIR/gate" OP_MERGE_BODY="$DIR/body" OP_MERGE_BODY_CHECK="$DIR/bodycheck" OP_MERGE_REAP="$DIR/reap"

run() { : > "$CALLS"; OUT="$(env "$@" bash "$SUT" 7 2>&1)"; RC=$?; }
reset() { rm -f "$DIR/status" "$S"/T-1.*; }

echo "a green head merges, pinned to the SHA that was built"
reset; echo success > "$DIR/status"
run; check "exit" "$RC" 0
check "merge call" "$(cat "$CALLS")" "merge pr merge 7 --repo $DIR/origin --merge --match-head-commit $SHA"

echo "a green draft is not merged; landing never marked it ready"
reset; echo success > "$DIR/status"
run PR_DRAFT=true; check "exit" "$RC" 1
check "no merge" "$(grep -c '^merge' "$CALLS")" 0
has "says it is still a draft" "still a draft"

echo "a draft with no status is built like any other head"
reset
run PR_DRAFT=true; check "exit" "$RC" 3
check "launched" "$(cut -d' ' -f1 "$CALLS")" "relaunch"

echo "a head with no status is built, not merged"
reset
run; check "exit" "$RC" 3
check "launched, cloud lane on by default" "$(cat "$CALLS")" "relaunch T-1 T-1 launch lane=1"
has "says where it went" "relaunched in the cloud lane"

echo "the lane flag is the caller's to turn off"
reset
run ARCHITECT_CLOUD_LANE=0; check "lane=0 is passed through" "$(cat "$CALLS")" "relaunch T-1 T-1 launch lane=0"

echo "a failed or pending status is not green"
reset; echo failure > "$DIR/status"
run; check "exit" "$RC" 3
check "no merge" "$(grep -c '^merge' "$CALLS")" 0

echo "green but conflicting with main is built again"
reset; echo success > "$DIR/status"
run PR_MERGEABLE=CONFLICTING; check "exit" "$RC" 3
check "relaunched, not merged" "$(cut -d' ' -f1 "$CALLS")" "relaunch"

echo "green with mergeability not computed waits"
reset; echo success > "$DIR/status"
run PR_MERGEABLE=UNKNOWN; check "exit" "$RC" 3
check "nothing called" "$(wc -l < "$CALLS")" 0

echo "a stale resolve marker does not block the launch"
reset; : > "$S/T-1.cloud.resolve"
run; check "exit" "$RC" 3
check "marker cleared" "$([ -e "$S/T-1.cloud.resolve" ] && echo kept || echo cleared)" cleared

echo "a build already out is left alone"
reset
run CENSUS_RC=0; check "exit" "$RC" 3
check "nothing called" "$(wc -l < "$CALLS")" 0
has "says so" "a verify of T-1 is out"

echo "a pid file left by a finished watcher is not a build, and says nothing"
reset; echo 999999999 > "$S/T-1.pid"
run; check "exit" "$RC" 3
check "launched" "$(cut -d' ' -f1 "$CALLS")" "relaunch"
check "no stray error" "$(grep -c 'No such file' <<< "$OUT")" 0

echo "a green sentinel is landed, then merged once the status is posted"
reset; echo 0 > "$S/T-1.exit"
run LAND_GREENS=1; check "exit" "$RC" 0
check "landed then merged" "$(cut -d' ' -f1 "$CALLS" | tr '\n' ' ')" "land merge "

echo "a landing that posted nothing does not merge and does not loop"
reset; echo 0 > "$S/T-1.exit"
run; check "exit" "$RC" 1
check "landed once" "$(grep -c '^land' "$CALLS")" 1
has "says why" "still has no green pipeline/verify"

echo "a landing that sent a new build out is a wait"
reset; echo 0 > "$S/T-1.exit"
run LAND_RC=2 LAND_SAYS="conflicts with origin/main; sent to the cloud lane in resolve mode"; check "exit" "$RC" 3

echo "a landing that needs a model is reported"
reset; echo 0 > "$S/T-1.exit"
run LAND_RC=1 LAND_SAYS="LANDING GATE FAILED"; check "exit" "$RC" 1
has "carries the line" "LANDING GATE FAILED"

echo "a red sentinel is read, not rebuilt"
reset; echo 101 > "$S/T-1.exit"
run; check "exit" "$RC" 1
check "nothing called" "$(wc -l < "$CALLS")" 0

echo "both lanes refusing is reported"
reset
run RELAUNCH_RC=1 RELAUNCH_SAYS="the cloud lane refused the resolve offload"; check "exit" "$RC" 1

echo "a commit only the PR carries is never pushed over"
reset
git clone -q "$DIR/origin.git" "$DIR/other" 2>/dev/null
( cd "$DIR/other" && git checkout -q task/T-1 && echo c > h && git add h && git commit -qm "pushed from elsewhere" && git push -q origin task/T-1 )
run; check "exit" "$RC" 1
check "not launched" "$(wc -l < "$CALLS")" 0
has "names the gap" "carries commits the worktree lacks"
git -C "$PAPERCLIP_PROJECT/.paperclip/worktrees/T-1" merge -q --ff-only origin/task/T-1

echo "only task and op branches, only open PRs"
reset; echo success > "$DIR/status"
run PR_HEAD=feature/thing; check "other branch refused" "$RC" 1
run PR_STATE=MERGED; check "merged PR refused" "$RC" 1
check "no merge attempted" "$(wc -l < "$CALLS")" 0

echo "a green op branch merges like a task branch"
reset; echo success > "$DIR/status"
run PR_HEAD=op/thing; check "exit" "$RC" 0
check "merged" "$(grep -c '^merge' "$CALLS")" 1

echo "an unbuilt op branch is built from the worktree that has it checked out"
reset; rm -f "$S"/op-thing.*
git -C "$PAPERCLIP_PROJECT" worktree add -q -b op/thing "$DIR/op-thing" main
( cd "$DIR/op-thing" && echo c > h && git add h && git commit -qm op && git push -q origin op/thing )
run PR_HEAD=op/thing; check "exit" "$RC" 3
check "launched under the op key" "$(cat "$CALLS")" "relaunch op-thing op-thing launch lane=1"

echo "an op branch no worktree has checked out is not built"
git -C "$PAPERCLIP_PROJECT" worktree remove --force "$DIR/op-thing"
run PR_HEAD=op/thing; check "exit" "$RC" 1
check "not launched" "$(grep -c '^relaunch' "$CALLS")" 0
has "names the branch" "no worktree has op/thing checked out"

echo "a group merges like any op branch while its members are as built"
reset; echo success > "$DIR/status"
stub groups "echo \"groups \$*\" >> $CALLS; echo \"\${GROUP_SAYS:-fine}\"; exit \${GROUP_RC:-0}"
export OP_MERGE_GROUPS="$DIR/groups"
run PR_HEAD=op/group-3; check "exit" "$RC" 0
check "checked, then merged" "$(cut -d' ' -f1,2,3 "$CALLS" | tr '\n' '|')" "groups check op-group-3|merge pr merge|"
run PR_HEAD=op/group-3 GROUP_RC=1 GROUP_SAYS="#5 is closed"; check "a changed member refuses it" "$RC" 1
check "  not merged" "$(grep -c '^merge' "$CALLS")" 0
has "  says which" "#5 is closed"
run PR_HEAD=op/group-3 PR_DRAFT=true; check "a group still building waits" "$RC" 3
run PR_HEAD=op/group-3 PR_MERGEABLE=CONFLICTING; check "a conflicting group waits" "$RC" 3
check "  and is never relaunched from here" "$(grep -cE '^(relaunch|land|merge)' "$CALLS")" 0

echo "a PR whose build is a group's is not built or merged by itself"
reset; echo success > "$DIR/status"; echo op-group-3 > "$S/T-1.grouped"
run; check "exit" "$RC" 3
check "nothing called" "$(wc -l < "$CALLS")" 0
has "names the group" "op-group-3"

echo "several PRs: one waiting does not stop the next, and the worst result wins"
reset; echo success > "$DIR/status"
: > "$CALLS"; OUT="$(MERGE_RC=1 bash "$SUT" 7 8 2>&1)"; RC=$?
check "exit" "$RC" 1
check "both tried" "$(grep -c '^merge' "$CALLS")" 2

echo "a main-repair draft with no build merges at once, after the no-cargo checks"
reset
run PR_DRAFT=true PR_TITLE='ci-fix: abc1234 — main is red'; check "exit" "$RC" 0
check "gated, readied, merged at the head, reaped; never built" "$(cut -d' ' -f1,2 "$CALLS" | tr '\n' '|')" \
  "gate $SHA|bodycheck ci-fix:|pr edit|pr ready|merge pr|reap T-1|"
check "merge pinned to the head" "$(grep '^merge' "$CALLS")" "merge pr merge 7 --repo $DIR/origin --merge --match-head-commit $SHA"
has "says it merged before the verify" "before its verify (main-repair)"
grep -q 'merged before its verify' "$S/T-1.pr-body.md" && check "the ready body says so" 1 1 || check "the ready body says so" 0 1

echo "a ready PR marked main-repair in its body merges without a body rewrite"
reset
run PR_BODY=$'## Why\nMain-repair: origin/main abc is red'; check "exit" "$RC" 0
check "no edit or ready" "$(grep -cE '^pr (edit|ready)' "$CALLS")" 0
check "merged" "$(grep -c '^merge' "$CALLS")" 1

echo "a red landing gate refuses it once, and the same head is not gated again"
reset
run PR_TITLE='ci-fix: abc' GATE_RC=1; check "exit" "$RC" 1
check "no merge" "$(grep -c '^merge' "$CALLS")" 0
has "says the gate is red" "landing gate is red"
run PR_TITLE='ci-fix: abc'; check "exit" "$RC" 1
check "not gated again" "$(grep -c '^gate' "$CALLS")" 0
has "says it was refused before" "already refused"

echo "the gate runs in the cloud, and only its green merges"
stub cv "echo \"cv \$*\" >> $CALLS; [ \"\$1\" = gate ] || exit 0; echo \"\${CV_SAYS:-answer}\"; exit \${CV_RC:-0}"
cloud() { run PR_TITLE='ci-fix: abc' OP_MERGE_GATE= OP_MERGE_CV="$DIR/cv" "$@"; }
reset; cloud CV_RC=3; check "sent out: exit" "$RC" 3
check "  asked for exactly the head" "$(grep '^cv' "$CALLS")" "cv gate gate-T-1 $SHA verify"
check "  no merge, no reap" "$(grep -cE '^(merge|reap)' "$CALLS")" 0
has "  says it is out" "is out in the cloud"
cloud CV_RC=4 CV_SAYS="3 cloud runs gave no result"; check "not checked: exit" "$RC" 1
check "  no merge" "$(grep -c '^merge' "$CALLS")" 0
has "  says why" "3 cloud runs gave no result"
cloud; check "green, and not remembered as refused: exit" "$RC" 0
check "  merged, then forgotten" "$(grep -E '^(merge|cv gate-drop)' "$CALLS" | cut -d' ' -f1,2 | tr '\n' '|')" "merge pr|cv gate-drop|"
reset; cloud CV_RC=1; check "red: exit" "$RC" 1
has "  says so" "landing gate is red"

echo "a main-repair that conflicts with main is not built and not merged"
reset
run PR_TITLE='ci-fix: abc' PR_MERGEABLE=CONFLICTING; check "exit" "$RC" 1
check "nothing called" "$(wc -l < "$CALLS")" 0

echo "a main-repair adding a suppression is refused before the gate"
reset
( cd .paperclip/worktrees/T-1 && git checkout -qb task/T-2 && printf '#[allow(dead_code)]\nfn f() {}\n' > a.rs \
  && git add a.rs && git commit -qm sup && git push -q origin task/T-2 && git checkout -q task/T-1 )
SUP="$(git rev-parse task/T-2)"
run PR_TITLE='ci-fix: abc' PR_HEAD=task/T-2 PR_SHA="$SUP"; check "exit" "$RC" 1
check "not gated, not merged" "$(grep -cE '^(gate|merge)' "$CALLS")" 0
has "names the suppression" "suppression"

echo "no arguments is usage"
bash "$SUT" >/dev/null 2>&1; check "exit" "$?" 2

echo
echo "$PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
