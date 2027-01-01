#!/usr/bin/env bash
# Unit test for land.sh against a throwaway repo, with relaunch-verify.sh, the
# freshness check, the cloud lane, gh and the PR body stubbed.
#
# Run: bash agents/architect/land.test.sh
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
SUT="$HERE/land.sh"
DIR="$(mktemp -d)"
trap 'rm -rf "$DIR"' EXIT
PASS=0; FAIL=0
check() { [ "$2" = "$3" ] && { PASS=$((PASS+1)); printf '  ok   %s\n' "$1"; } \
                         || { FAIL=$((FAIL+1)); printf '  FAIL %s (expected %s, got %s)\n' "$1" "$3" "$2"; }; }

export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
export PAPERCLIP_PROJECT="$DIR/proj" XDG_CACHE_HOME="$DIR/cache" PAPERCLIP_GH_USER=u
S="$XDG_CACHE_HOME/paperclip-verify"; mkdir -p "$S"
CALLS="$DIR/calls"

stub() { printf '#!/usr/bin/env bash\n%s\n' "$2" > "$DIR/$1"; chmod +x "$DIR/$1"; }
stub relaunch 'echo "relaunch-verify $1: ${RELAUNCH_SAYS:-land}"; exit ${RELAUNCH_RC:-3}'
stub fresh 'exit ${CODE_MOVED:-1}'
stub cv "echo \"cv \${CLOUD_VERIFY_RESOLVE:-0} \$*\${CLOUD_VERIFY_GATE_ONLY:+ gate}\${CLOUD_VERIFY_MAIN_REPAIR:+ repair}\" >> $CALLS; exit \${CV_RC:-0}"
stub status "echo \"status \$*\" >> $CALLS"
stub body 'printf "## What changed\n- work\n\n## Verification\n- cargo sentinel: 0\n"'
stub check 'exit 0'
stub local 'echo "local-landable $1: ${LOCAL_SAYS:-commit abc is stamped architect}"; exit ${LOCAL_RC:-1}'
# $DIR/draft marks the open PR a draft: the open-PR listing (which selects
# non-drafts) prints nothing while it exists, and `pr ready` removes it.
stub gh "case \"\$1 \$2\" in
  'auth switch') exit 0 ;;
  'pr create') echo \"pr-create \$*\" >> $CALLS; echo https://example/pr/1 > $DIR/open-pr ;;
  'pr edit') echo \"pr-edit \$*\" >> $CALLS ;;
  'pr ready') echo \"pr-ready \$*\" >> $CALLS; rm -f $DIR/draft ;;
  'pr view') printf '## What changed\\n- by hand\\n' ;;
  'pr list') case \"\$*\" in
      *'--state all'*) printf '%s' \"\${PRS:-}\"; [ -z \"\${PRS:-}\" ] || echo ;;
      *) [ -e $DIR/draft ] || cat $DIR/open-pr 2>/dev/null ;;
    esac ;;
esac"
export LAND_RELAUNCH="$DIR/relaunch" LAND_FRESHNESS="$DIR/fresh" LAND_CV="$DIR/cv" LAND_STATUS="$DIR/status" \
       LAND_GH="$DIR/gh" LAND_BODY="$DIR/body" LAND_BODY_CHECK="$DIR/check" \
       LAND_LOCAL="$DIR/local"

git init -q --bare -b main "$DIR/remote.git"
git clone -q "$DIR/remote.git" "$PAPERCLIP_PROJECT" 2>/dev/null
cd "$PAPERCLIP_PROJECT"
echo base > base.txt && git add base.txt && git commit -qm base && git push -q origin main
WT="$PAPERCLIP_PROJECT/.paperclip/worktrees/T-1"
git worktree add -q -b task/T-1 "$WT" main
(cd "$WT" && echo work > work.txt && git add work.txt && git commit -qm work && git push -q -u origin task/T-1)

advance() { (cd "$PAPERCLIP_PROJECT" && git checkout -q main && echo "$RANDOM" >> "$1" && git add "$1" \
             && git commit -qm "main $1" && git push -q origin main); }
green() {
  rm -f "$S"/T-1.* "$DIR/open-pr"
  echo 0 > "$S/T-1.exit"
  git -C "$PAPERCLIP_PROJECT" rev-parse origin/main > "$S/T-1.base"
  printf 'CLOUD-VERIFY-V2\nresult: PASS\nschemas: %s\nout-of-scope: src/x.rs E0004 Foo -- missing arm\ncmd: PYTHONPATH=scripts bash scripts/verify.sh = 0\n' \
    "${1:-proved-empty}" > "$S/T-1.cloud.verdict"
}
# gated: what a gate-only run of the worktree's head leaves, after land.sh sent it.
gated() {
  echo 0 > "$S/T-1.exit"; : > "$S/T-1.cloud.gate"
  git -C "$WT" rev-parse HEAD > "$S/T-1.cloud.launched-head"
  printf 'CLOUD-VERIFY-V2\nresult: %s\ncmd: PYTHONPATH=scripts bash scripts/verify.sh = %s\n' "${1:-PASS}" "${2:-0}" > "$S/T-1.cloud.verdict"
}
run() { : > "$CALLS"; bash "$SUT" T-1 T-9 "Do the thing" > "$DIR/out" 2>&1; echo $?; }
called() { grep -c "^$1" "$CALLS" | tr -d ' '; }

echo "refusals hand the verify to a model"
green; rm "$S/T-1.cloud.verdict"
check "local build local-landable refuses -> 1" "$(run)" 1
check "  says why" "$(grep -c 'local build: local-landable T-1: commit abc is stamped architect' "$DIR/out")" 1
green; echo 1 > "$S/T-1.exit"
check "red sentinel -> 1" "$(run)" 1
green; sed -i 's/PASS/FAIL/' "$S/T-1.cloud.verdict"
check "verdict not PASS -> 1" "$(run)" 1
green; rm "$S/T-1.base"
check "no recorded base -> 1" "$(run)" 1
green; r=$(PRS="7 CLOSED false" run)
check "closed PR -> 1" "$r" 1
green; echo dirty >> "$WT/work.txt"
check "dirty tree -> 1" "$(run)" 1
git -C "$WT" checkout -q -- work.txt
green; r=$(RELAUNCH_RC=1 RELAUNCH_SAYS="the cloud lane refused the offload" run)
check "relaunch refused -> 1" "$r" 1

echo "a new build goes out"
green; r=$(RELAUNCH_RC=0 RELAUNCH_SAYS="relaunched in the cloud lane" run)
check "freshness re-verify -> 2" "$r" 2
check "  and no push or PR" "$(called pr-create)" 0
green; r=$(RELAUNCH_RC=1 RELAUNCH_SAYS="neither rebase nor merge onto origin/main succeeds" run)
check "conflict -> resolve offload, 2" "$r" 2
check "  offloaded with CLOUD_VERIFY_RESOLVE=1" "$(called 'cv 1 offload T-1 task/T-1 T-9')" 1
check "  not as a main-repair" "$(called 'T-9 repair')" 0
green; : > "$S/T-1.cloud.main-repair"
r=$(RELAUNCH_RC=1 RELAUNCH_SAYS="neither rebase nor merge onto origin/main succeeds" run)
check "a main-repair's conflict is offloaded as one" "$(called 'cv 1 offload T-1 task/T-1 T-9 repair')" 1
rm -f "$S/T-1.cloud.main-repair"
git worktree add -q -b op/group-3 "$DIR/wt-group" main
(cd "$DIR/wt-group" && echo g > g.txt && git add g.txt && git commit -qm group && git push -q -u origin op/group-3)
green; for f in "$S"/T-1.*; do cp "$f" "$S/op-group-3.${f##*/T-1.}"; done; : > "$CALLS"
RELAUNCH_RC=1 RELAUNCH_SAYS="neither rebase nor merge onto origin/main succeeds" PRS="9 OPEN true" \
  bash "$SUT" op-group-3 op-group-3 "Group 3" > "$DIR/out" 2>&1; check "a group's conflict -> 1" "$?" 1
check "  never resolved" "$(called cv)" 0
check "  says it conflicts" "$(grep -c 'conflicts with origin/main, and a group' "$DIR/out")" 1
git worktree remove --force "$DIR/wt-group"; rm -f "$S"/op-group-3.*
green; : > "$S/T-1.cloud.resolve"
r=$(RELAUNCH_RC=1 RELAUNCH_SAYS="neither rebase nor merge onto origin/main succeeds" run)
check "conflict after a resolve -> 1" "$r" 1
green; r=$(CV_RC=1 RELAUNCH_RC=1 RELAUNCH_SAYS="neither rebase nor merge onto origin/main succeeds" run)
check "resolve refused -> 1" "$r" 1
check "  sentinel restored" "$(cat "$S/T-1.exit")" 0

echo "landing"
green
check "green on current main -> 0" "$(run)" 0
check "  PR created" "$(called pr-create)" 1
check "  verify status posted" "$(called 'status cargo')" 1
check "  landed marker is the head" "$(cat "$S/T-1.landed")" "$(git -C "$WT" rev-parse HEAD)"
check "  sentinel cleared" "$([ -e "$S/T-1.exit" ] && echo present || echo gone)" gone
check "  out-of-scope fix in the body" "$(grep -c '^- out-of-scope: src/x.rs E0004' "$S/T-1.pr-body.md")" 1
check "  skip-schema-regen token in the body" "$(grep -c 'skip-schema-regen' "$S/T-1.pr-body.md")" 1
green; rm "$S/T-1.cloud.verdict"; r=$(LOCAL_RC=0 run)
check "local build with no Architect commit -> its gate goes out, 2" "$r" 2
gated; r=$(run)
check "  and its green gate lands it -> 0" "$r" 0
check "  PR created" "$(called pr-create)" 1
check "  body says it was a local build" "$(grep -c '^- local build: .*no Architect fix' "$S/T-1.pr-body.md")" 1
check "  no out-of-scope or skip token" "$(grep -cE 'out-of-scope|skip-schema-regen' "$S/T-1.pr-body.md")" 0
green not-relevant; echo https://example/pr/1 > "$DIR/open-pr"
r=$(PRS="1 OPEN false" run)
check "open PR -> 0 without a second" "$r" 0
check "  no pr create" "$(called pr-create)" 0
green not-relevant; echo https://example/pr/1 > "$DIR/open-pr"; : > "$DIR/draft"
r=$(PRS="1 OPEN true" run)
check "draft PR -> 0, marked ready" "$r" 0
check "  no second PR" "$(called pr-create)" 0
check "  the draft got the real body" "$(called 'pr-edit pr edit task/T-1 --title Do the thing --body-file')" 1
check "  marked ready" "$(called 'pr-ready pr ready task/T-1')" 1
check "  verify status posted first" "$(head -n "$(grep -n '^pr-ready' "$CALLS" | cut -d: -f1)" "$CALLS" | grep -c '^status cargo')" 1
rm -f "$DIR/draft"
advance base.txt
green regenerated; git -C "$PAPERCLIP_PROJECT" rev-parse origin/main~1 > "$S/T-1.base"
r=$(CODE_MOVED=0 run)
check "main moved past the cap -> the synced head's gate goes out, 2" "$r" 2
check "  as a gate-only run" "$(called 'cv 0 offload T-1 task/T-1 T-9 gate$')" 1
check "  no push status or PR yet" "$(called status)$(called pr-create)" 00
check "  no sentinel left to land on" "$([ -e "$S/T-1.exit" ] && echo present || echo gone)" gone
advance other.txt; H="$(git -C "$WT" rev-parse HEAD)"
gated; r=$(run)
check "  its green gate lands it -> 0, though main moved again" "$r" 0
check "  on the head that was gated" "$(cat "$S/T-1.landed")" "$H"
check "  what the build fixed is still in the body" "$(grep -c '^- out-of-scope: src/x.rs E0004' "$S/T-1.pr-body.md")" 1
git -C "$WT" merge -q --no-edit origin/main
check "  branch now contains main" "$(git -C "$WT" merge-base --is-ancestor origin/main HEAD && echo yes)" yes
check "  cap flagged in the body" "$(grep -c 'freshness cap' "$S/T-1.pr-body.md")" 1
check "  no skip token when schemas regenerated" "$(grep -c 'skip-schema-regen' "$S/T-1.pr-body.md")" 0
check "  no skip token on the merge head when schemas regenerated" "$(git -C "$WT" log -1 --format=%B | grep -c 'skip-schema-regen')" 0
advance base.txt
green proved-empty; git -C "$PAPERCLIP_PROJECT" rev-parse origin/main~1 > "$S/T-1.base"
r=$(CODE_MOVED=0 run)
check "main moved, schemas proved empty -> 2" "$r" 2
check "  the sync merge is the head" "$(git -C "$WT" rev-list --parents -n1 HEAD | wc -w | tr -d ' ')" 3
check "  the merge head carries the skip token" "$(git -C "$WT" log -1 --format=%B | grep -c 'skip-schema-regen')" 1

echo "nothing is checked here"
newhead() { (cd "$WT" && echo "$RANDOM" >> work.txt && git commit -qam more); }
mkdir -p "$DIR/hooks"
printf '#!/usr/bin/env bash\necho hook >> %s; exit 1\n' "$CALLS" > "$DIR/hooks/pre-push"; chmod +x "$DIR/hooks/pre-push"
git -C "$WT" config core.hooksPath "$DIR/hooks"
newhead; green; echo https://example/pr/1 > "$DIR/open-pr"
r=$(PRS="1 OPEN false" run)
check "a build that ran the gate lands -> 0" "$r" 0
check "  the pre-push hook did not run" "$(called hook)" 0
check "  the head is on origin" "$(git -C "$WT" ls-remote origin refs/heads/task/T-1 | cut -f1)" "$(git -C "$WT" rev-parse HEAD)"
check "  status names the cloud gate" "$(grep -c '^status cargo .*landing gate: scripts/verify.sh green in the cloud' "$CALLS")" 1
git -C "$WT" config --unset core.hooksPath
newhead; green; sed -i 's/verify.sh = 0/verify.sh = 1/' "$S/T-1.cloud.verdict"
check "a build that did not pass the gate -> gate goes out, 2" "$(run)" 2
advance base.txt; newhead; green; git -C "$PAPERCLIP_PROJECT" rev-parse origin/main~1 > "$S/T-1.base"
r=$(CODE_MOVED=1 run)
check "main moved, no interaction -> the synced head is gated too, 2" "$r" 2
newhead; green; sed -i 's/verify.sh = 0/verify.sh = 1/' "$S/T-1.cloud.verdict"; : > "$S/T-1.cloud.main-repair"
r=$(run); check "a main-repair's gate goes out as one" "$(called 'cv 0 offload T-1 task/T-1 T-9 gate repair')" 1
newhead; green; sed -i 's/verify.sh = 0/verify.sh = 1/' "$S/T-1.cloud.verdict"
r=$(CV_RC=1 run)
check "gate refused by the lane -> 1" "$r" 1
check "  no sentinel: the recorded pass is not this head's" "$([ -e "$S/T-1.exit" ] && echo present || echo gone)" gone
green; gated FAIL 1; check "red gate -> 1" "$(run)" 1
check "  no PR" "$(called pr-create)" 0
green; gated PASS 1; check "a gate PASS with no green verify.sh -> 1" "$(run)" 1
green; gated; newhead; check "a commit after the gate ran -> 1" "$(run)" 1

echo "a data-only task's run without cargo says so"
newhead; green; : > "$S/T-1.cloud.nocargo"; : > "$S/T-1.no-cargo"
check "lands -> 0" "$(run)" 0
check "  the status claims no cargo" "$(grep -c '^status nocargo' "$CALLS") $(grep -c '^status cargo' "$CALLS")" "1 0"
check "  nor does the body" "$(grep -c -e '- no cargo:' "$S/T-1.pr-body.md")" 1
check "  the task stays marked for its next run" "$([ -e "$S/T-1.no-cargo" ] && echo yes)" yes

echo "an op branch keeps its hand-written body and is marked ready"
OPWT="$DIR/op-wt"
git -C "$PAPERCLIP_PROJECT" worktree add -q -b op/thing "$OPWT" origin/main
(cd "$OPWT" && echo op > op.txt && git add op.txt && git commit -qm op && git push -q -u origin op/thing)
opgreen() {
  rm -f "$S"/op-thing.* "$DIR/open-pr"
  echo 0 > "$S/op-thing.exit"
  git -C "$PAPERCLIP_PROJECT" rev-parse origin/main > "$S/op-thing.base"
  printf 'CLOUD-VERIFY-V2\nresult: PASS\nschemas: not-relevant\ncmd: bash scripts/verify.sh = 0\n' > "$S/op-thing.cloud.verdict"
}
oprun() { : > "$CALLS"; env -u LAND_BODY "$@" bash "$SUT" op-thing op-thing "Op title" > "$DIR/out" 2>&1; echo $?; }
opgreen; touch "$DIR/draft"; echo https://example/pr/2 > "$DIR/open-pr"
check "op draft lands -> 0" "$(oprun PRS='9 OPEN true')" 0
check "  status posted" "$(called status)" 1
check "  draft marked ready" "$(called 'pr-ready pr ready op/thing')" 1
check "  no second PR" "$(called pr-create)" 0
check "  body kept and extended" "$(grep -c -e '- by hand' -e 'cloud verify of' "$S/op-thing.pr-body.md")" 2
opgreen
check "op branch with no PR -> 1" "$(oprun PRS=)" 1
check "  says so" "$(grep -c 'no PR is open for op/thing' "$DIR/out")" 1
check "  nothing created" "$(called pr-create)" 0

echo
echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
