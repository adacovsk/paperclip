#!/usr/bin/env bash
# Unit test for relaunch-verify.sh against a throwaway repo, with the cloud lane
# and the freshness check stubbed.
#
# Run: bash agents/architect/relaunch-verify.test.sh
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
SUT="$HERE/relaunch-verify.sh"
DIR="$(mktemp -d)"
trap 'rm -rf "$DIR"' EXIT
PASS=0; FAIL=0
check() { [ "$2" = "$3" ] && { PASS=$((PASS+1)); printf '  ok   %s\n' "$1"; } \
                         || { FAIL=$((FAIL+1)); printf '  FAIL %s (expected %s, got %s)\n' "$1" "$3" "$2"; }; }

export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
export PAPERCLIP_PROJECT="$DIR/proj" XDG_CACHE_HOME="$DIR/cache"
S="$XDG_CACHE_HOME/paperclip-verify"; mkdir -p "$S"
CALLS="$DIR/offloads"
printf '#!/bin/sh\necho "$*" >> %s\nexit ${CV_RC:-0}\n' "$CALLS" > "$DIR/cv"; chmod +x "$DIR/cv"
printf '#!/bin/sh\nexit ${CODE_MOVED:-0}\n' > "$DIR/fresh"; chmod +x "$DIR/fresh"
printf '#!/bin/sh\nexit ${BUILD_LIVE:-1}\n' > "$DIR/census"; chmod +x "$DIR/census"
printf '#!/bin/sh\necho "${CLOUD_VERIFY_RESOLVE:-0} $*" >> %s\n[ -z "$CV_SAYS" ] || printf "checking\\n%%s\\n" "$CV_SAYS"\nexit ${CV_RC:-0}\n' "$CALLS" > "$DIR/cv"; chmod +x "$DIR/cv"
LOCALS="$DIR/locals"
printf '#!/bin/sh\necho "$*" >> %s\necho "local-verify $1: ${LOCAL_SAYS:-launched locally}"\nexit ${LOCAL_RC:-0}\n' "$LOCALS" > "$DIR/local"; chmod +x "$DIR/local"
export RELAUNCH_CV="$DIR/cv" RELAUNCH_FRESHNESS="$DIR/fresh" RELAUNCH_CENSUS="$DIR/census" RELAUNCH_LOCAL="$DIR/local"

git init -q --bare -b main "$DIR/remote.git"
git clone -q "$DIR/remote.git" "$PAPERCLIP_PROJECT" 2>/dev/null
cd "$PAPERCLIP_PROJECT"
echo base > base.txt && git add base.txt && git commit -qm base && git push -q origin main
WT="$PAPERCLIP_PROJECT/.paperclip/worktrees/T-1"
git worktree add -q -b task/T-1 "$WT" main
(cd "$WT" && echo work > work.txt && git add work.txt && git commit -qm work)
OLD=$(git rev-parse main)

advance() { (cd "$PAPERCLIP_PROJECT" && git checkout -q main && echo "$RANDOM" >> "$1" && git add "$1" \
             && git commit -qm "main $1" && git push -q origin main); }
run() { : > "$CALLS"; : > "$LOCALS"; bash "$SUT" T-1 T-9 "$1" > "$DIR/out"; echo $?; }
locals() { cat "$LOCALS"; }
offloads() { wc -l < "$CALLS" | tr -d ' '; }

advance base.txt
check "launch syncs and offloads" "$(run launch)" 0
check "  on top of current main" "$(cd "$WT" && git merge-base --is-ancestor origin/main HEAD && echo yes)" yes
check "  in normal mode" "$(cut -c1 "$CALLS")" 0
rm -f "$S/T-1.exit"
check "launch with the lane closed launches locally" "$(CV_RC=1 run launch)" 0
check "  in the normal lane" "$(locals)" "T-1 T-9"
echo 0 > "$S/T-1.exit"
check "launch over an unread result hands it to a model" "$(run launch)" 1
rm -f "$S/T-1.exit"
check "launch beside a live local build hands it to a model" "$(BUILD_LIVE=0 run launch)" 1
check "  without offloading" "$(offloads)" 0
OLD=$(git -C "$PAPERCLIP_PROJECT" rev-parse origin/main)

echo op-group-3 > "$S/T-1.grouped"
check "a task built in a group is not launched by itself" "$(run launch)" 1
check "  without offloading" "$(offloads)" 0
check "  names the group" "$(grep -c "op-group-3's" "$DIR/out")" 1
rm -f "$S/T-1.grouped"

echo 99 > "$S/T-1.exit"
check "retry offloads the same head" "$(run retry)" 0
check "retry removed the stale sentinel" "$([ -f "$S/T-1.exit" ] && echo kept || echo gone)" gone
check "retry passes task, branch and verify id" "$(cat "$CALLS")" "0 offload T-1 task/T-1 T-9"

echo 99 > "$S/T-1.exit"
check "a refused offload launches locally" "$(CV_RC=1 run retry)" 0
check "  a retry in the normal lane" "$(locals)" "T-1 T-9"
check "  and says so" "$(grep -c 'launched locally' "$DIR/out")" 1
echo 99 > "$S/T-1.exit"
check "a refusal's reason is kept" "$(CV_RC=1 CV_SAYS='uncommitted changes — commit them first' run retry)" 0
check "  in the message" "$(grep -c 'refused the offload (uncommitted changes — commit them first); launched locally' "$DIR/out")" 1
check "  and on disk, in full" "$(cat "$S/T-1.cloud.refused")" "$(printf 'checking\nuncommitted changes — commit them first')"
echo 99 > "$S/T-1.exit"
check "an accepted offload clears an old refusal" "$(run retry)" 0
check "  leaving no refusal on disk" "$([ -f "$S/T-1.cloud.refused" ] && echo kept || echo gone)" gone
echo 99 > "$S/T-1.exit"
check "  a priority task's retry in the express lane" "$(CV_RC=1 RELAUNCH_EXPRESS=1 run retry)" 0
check "    with --express" "$(locals)" "T-1 T-9 --express"
echo 99 > "$S/T-1.exit"
check "both lanes refusing hands the verify to a model" "$(CV_RC=1 LOCAL_RC=1 LOCAL_SAYS='a local build is already running' run retry)" 1
check "  naming the local refusal" "$(grep -c 'a local build is already running' "$DIR/out")" 1

echo "$OLD" > "$S/T-1.base"
check "fresh with main unmoved lands" "$(run fresh)" 3
check "  without offloading" "$(offloads)" 0

advance base.txt
check "fresh after an advance that cannot reach the branch lands" "$(CODE_MOVED=1 run fresh)" 3
check "  and leaves the base for Landing" "$(cat "$S/T-1.base")" "$OLD"

check "fresh after a code advance re-verifies" "$(run fresh)" 0
check "  on top of the new main" "$(cd "$WT" && git merge-base --is-ancestor origin/main HEAD && echo yes)" yes
check "  recording the new base" "$(cat "$S/T-1.base")" "$(git -C "$PAPERCLIP_PROJECT" rev-parse origin/main)"
check "  and counting the re-verify" "$(cat "$S/T-1.freshness")" 1
advance base.txt
check "fresh with the lane closed re-verifies locally" "$(CV_RC=1 run fresh)" 0
check "  in the express lane" "$(locals)" "T-1 T-9 --express"
check "  counting the re-verify" "$(cat "$S/T-1.freshness")" 2

echo 2 > "$S/T-1.freshness"; advance base.txt
check "fresh at the cap lands" "$(run fresh)" 3
check "  without offloading" "$(offloads)" 0
rm -f "$S/T-1.freshness"

(cd "$WT" && echo conflict > base.txt && git commit -qam "branch edits base")
advance base.txt
check "a conflicting sync hands the verify to a model" "$(run fresh)" 1
check "a conflicting launch goes out in resolve mode" "$(run launch)" 0
check "  flagged as a resolve" "$(cut -c1 "$CALLS")" 1
touch "$S/T-1.cloud.resolve"
check "a conflict already sent to resolve hands it to a model" "$(run launch)" 1
rm -f "$S/T-1.cloud.resolve" "$S/T-1.exit"
check "  leaving no rebase or merge in progress" \
  "$(cd "$WT" && { [ -d "$(git rev-parse --git-path rebase-merge)" ] || [ -f "$(git rev-parse --git-path MERGE_HEAD)" ]; } && echo stuck || echo clean)" clean
(cd "$WT" && git reset -q --hard HEAD~1)

(cd "$WT" && echo dirty >> work.txt)
check "a dirty worktree hands the verify to a model" "$(run retry)" 1
(cd "$WT" && git checkout -q work.txt)

(cd "$WT" && git checkout -q -b other)
check "a worktree off its task branch hands the verify to a model" "$(run retry)" 1
(cd "$WT" && git checkout -q task/T-1)

(cd "$PAPERCLIP_PROJECT" && git checkout -q main && git merge -q --ff-only "$(git -C "$WT" rev-parse HEAD)" 2>/dev/null \
  || git -C "$PAPERCLIP_PROJECT" merge -q --no-edit task/T-1 && git -C "$PAPERCLIP_PROJECT" push -q origin main)
check "launch with nothing beyond main hands it to a model" "$(run launch)" 1

check "a missing worktree hands the verify to a model" "$(bash "$SUT" T-404 T-9 retry >/dev/null; echo $?)" 1

# An op branch: the operator's worktree, outside .paperclip/, under the key op-<slug>.
OPWT="$DIR/op-wt"
git -C "$PAPERCLIP_PROJECT" worktree add -q -b op/thing "$OPWT" origin/main
(cd "$OPWT" && echo op > op.txt && git add op.txt && git commit -qm op)
oprun() { : > "$CALLS"; : > "$LOCALS"; rm -f "$S/op-thing.exit"; env "$@" bash "$SUT" op-thing op-thing launch > "$DIR/out"; echo $?; }
check "an op branch launches from its own worktree" "$(oprun)" 0
check "  offloading op/thing under the op key" "$(cat "$CALLS")" "0 offload op-thing op/thing op-thing"
check "  on top of current main" "$(cd "$OPWT" && git merge-base --is-ancestor origin/main HEAD && echo yes)" yes
check "an op branch the lane refuses is not built locally" "$(oprun CV_RC=1)" 1
check "  no local launch" "$(locals)" ""
check "  and says why" "$(grep -c 'has no local lane' "$DIR/out")" 1
check "  with the lane's reason" "$(oprun CV_RC=1 CV_SAYS='lane closed' >/dev/null; grep -c 'refused the offload (lane closed)' "$DIR/out")" 1
check "an op key with no worktree hands it to a model" "$(bash "$SUT" op-nothing op-nothing launch >/dev/null; echo $?)" 1

# A cloud verdict that was read and never judged. The stub answers each subcommand
# on its own: RESUME_RC and SETTLE_RC, and 0 for the rest.
printf '#!/bin/sh\necho "$1" >> %s\ncase "$1" in resume) exit ${RESUME_RC:-0};; settle) echo "never accepted"; exit ${SETTLE_RC:-0};; esac\n' "$CALLS" > "$DIR/cv"
called() { tr '\n' ' ' < "$CALLS"; }
rm -f "$S"/T-1.*; git -C "$PAPERCLIP_PROJECT" worktree add -q -f "$WT" task/T-1 2>/dev/null
(cd "$WT" && git checkout -q -B task/T-1 origin/main && echo again > again.txt && git add again.txt && git commit -qm again)
echo ref > "$S/T-1.cloud.pending"
check "launch over an unjudged verdict judges it" "$(run launch)" 0
check "  without a new build" "$(called)" "resume "
check "launch builds when it cannot be judged" "$(RESUME_RC=4 run launch)" 0
check "  once the branch is settled" "$(called)" "resume settle offload "
advance base.txt; TIP="$(git -C "$WT" rev-parse HEAD)"
check "unaccepted commits on the branch hand it to a model" "$(RESUME_RC=4 SETTLE_RC=1 run launch)" 1
check "  saying why" "$(grep -c 'never accepted' "$DIR/out")" 1
check "  before main is merged on top" "$(git -C "$WT" rev-parse HEAD)" "$TIP"
echo 99 > "$S/T-1.exit"
check "a retry settles, and never judges" "$(run retry >/dev/null; called)" "settle offload "

echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
