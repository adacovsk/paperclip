#!/usr/bin/env bash
# Unit test for cloud-verify.sh's verdict parsing and launch preconditions.
#
# Everything here is stubbed — no cloud session is created, no ref is pushed,
# no network is touched. What is under test is the part that decides what a
# verdict MEANS, because that is where a wrong answer is expensive: reading
# "the VM never answered" as "the build failed" sends a green branch back to a
# Worker, and reading a stale verdict as current lands unverified code.
#
# Run: bash agents/architect/cloud-verify.test.sh
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
CV="$HERE/cloud-verify.sh"
DIR="$(mktemp -d)"
BIN="$DIR/bin"; mkdir -p "$BIN"
export CLOUD_VERIFY_DIR="$DIR/state"; mkdir -p "$CLOUD_VERIFY_DIR"
export PATH="$BIN:$PATH"
# Never space launches under test, and never let poll reach the real sessions
# API: the default session stub reports an empty event log, i.e. "pending".
export CLOUD_VERIFY_LAUNCH_SPACING=0 CLOUD_VERIFY_START_BACKOFF=0 CLOUD_VERIFY_SLOT_POLL=0.1
# The draft opener talks to GitHub; record the calls instead.
printf '#!/usr/bin/env bash\necho "$*" >> %s\n' "$DIR/open-draft.log" > "$BIN/open-draft"; chmod +x "$BIN/open-draft"
export CLOUD_VERIFY_OPEN_DRAFT="$BIN/open-draft"
printf '#!/usr/bin/env bash\necho "{}"\n' > "$BIN/session-default"; chmod +x "$BIN/session-default"
export CLOUD_SESSION="$BIN/session-default"
# launch-gate.sh has its own test, and would read the real usage meter here.
printf '#!/usr/bin/env bash\necho "$*" >> %s\n' "$DIR/gate.log" > "$BIN/gate-open"; chmod +x "$BIN/gate-open"
export CLOUD_VERIFY_GATE="$BIN/gate-open"
# Acceptance waits for a landing slot; the real pool would hold this suite behind
# every landing on the machine.

trap 'rm -rf "$DIR"' EXIT
PASS=0; FAIL=0
ok()   { PASS=$((PASS+1)); printf '  ok   %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); printf '  FAIL %s (%s)\n' "$1" "$2"; }
check(){ [ "$2" = "$3" ] && ok "$1" || bad "$1" "expected $3, got $2"; }

# --- stubs -----------------------------------------------------------------
# The verdict is a commit message on a ref under refs/heads/cloud-verify/. `make_git`
# takes the ref name the remote is pretending to have published ("" = none yet).
make_git() {
  cat > "$BIN/git" <<EOF
#!/usr/bin/env bash
case "\$1" in
  ls-remote)  [ -n "$1" ] && [ "\$3" = "$1" ] && echo "deadbee\trefs/x"; exit 0 ;;
  fetch)      exit 0 ;;
  log)        cat "$DIR/body.txt"; exit 0 ;;
  rev-parse)  echo bbb222; exit 0 ;;
  *)          exit 0 ;;
esac
EOF
  chmod +x "$BIN/git"
}
seed_state() {  # task, ref, launched-epoch
  printf '%s\n' "$2" > "$CLOUD_VERIFY_DIR/$1.cloud.ref"
  printf '%s\n' "$3" > "$CLOUD_VERIFY_DIR/$1.cloud.launched"
}
verdict() {     # result-line
  cat > "$DIR/body.txt" <<EOF
CLOUD-VERIFY-V1
task: AA-1
branch: task/AA-1
base: aaa111
head: bbb222
result: $1
cmd: cargo clippy --all-targets = 0
--- errors ---
EOF
}

REF="refs/heads/cloud-verify/AA-1/bbb222"
NOW="$(date +%s)"

echo "verdict parsing:"
seed_state AA-1 "$REF" "$NOW"
make_git "$REF"

verdict PASS;  "$CV" poll AA-1 >/dev/null 2>&1; check "PASS  -> 0"  "$?" 0
verdict FAIL;  "$CV" poll AA-1 >/dev/null 2>&1; check "FAIL  -> 1"  "$?" 1
verdict STALE; "$CV" poll AA-1 >/dev/null 2>&1; check "STALE -> 98" "$?" 98
verdict SUPERSEDED; "$CV" poll AA-1 >/dev/null 2>&1; check "SUPERSEDED -> 94" "$?" 94
# A truncated or malformed body must never read as green.
printf 'CLOUD-VERIFY-V1\ntask: AA-1\n' > "$DIR/body.txt"
"$CV" poll AA-1 >/dev/null 2>&1;               check "garbage -> 99" "$?" 99

check "a read verdict is pending until judged" "$(cat "$CLOUD_VERIFY_DIR/AA-1.cloud.pending")" "$REF"

echo "timing:"
verdict PASS
make_git ""                                      # no verdict pushed yet
seed_state AA-1 "$REF" "$NOW"
"$CV" poll AA-1 >/dev/null 2>&1;               check "pending inside deadline -> 75" "$?" 75
seed_state AA-1 "$REF" "$((NOW - 99999))"
"$CV" poll AA-1 >/dev/null 2>&1;               check "past deadline -> 99"           "$?" 99

echo "staleness:"
# A verdict for the SAME task at a DIFFERENT head must not be matched. This is
# the case that would otherwise land unverified code: the branch was pushed
# again after the cloud session started.
seed_state AA-1 "refs/heads/cloud-verify/AA-1/ccc333" "$NOW"
make_git "$REF"
"$CV" poll AA-1 >/dev/null 2>&1;               check "different head not published -> 75" "$?" 75
# Substring collision: AA-1 must not pick up AA-12's verdict.
seed_state AA-1 "$REF" "$NOW"
make_git "refs/heads/cloud-verify/AA-12/bbb222"
"$CV" poll AA-1 >/dev/null 2>&1;               check "AA-12 ref not matched by AA-1 -> 75" "$?" 75

echo "resume:"
# Poll deletes the remote ref on reading it, so a launch whose verdict was read
# can never answer again. Resuming it waits out the deadline and reports 99; a
# finished verify must come back as "offload afresh" (4) instead.
make_resume_git() {  # published-ref ("" = none on origin)
  cat > "$BIN/git" <<EOF
#!/usr/bin/env bash
case "\$1" in
  branch)     echo task/AA-5; exit 0 ;;
  ls-remote)  [ -n "$1" ] && [ "\$3" = "$1" ] && echo "deadbee\trefs/x"; exit 0 ;;
  *)          exit 0 ;;
esac
EOF
  chmod +x "$BIN/git"
}
cat > "$BIN/session" <<EOF
#!/usr/bin/env bash
echo "\$1 \$2" >> "$DIR/session.calls"
[ "\$1" = GET ] && echo "{\"status_bucket\": \"\$(cat "$DIR/session.status")\"}"
exit 0
EOF
chmod +x "$BIN/session"
printf '#!/usr/bin/env bash\nexit 1\n' > "$BIN/systemd-run"; chmod +x "$BIN/systemd-run"
printf '#!/usr/bin/env bash\necho "$*" >> "%s/detached"\n' "$DIR" > "$BIN/setsid"; chmod +x "$BIN/setsid"
export CLOUD_SESSION="$BIN/session"
R5="refs/heads/cloud-verify/AA-5/eee555"
resume_case() {  # delivered-ref published-ref session-status
  rm -f "$CLOUD_VERIFY_DIR"/AA-5.* "$DIR/detached" "$DIR/session.calls"
  seed_state AA-5 "$R5" "$NOW"; echo session_x > "$CLOUD_VERIFY_DIR/AA-5.cloud.session"
  [ -n "$1" ] && printf '%s\n' "$1" > "$CLOUD_VERIFY_DIR/AA-5.cloud.delivered"
  make_resume_git "$2"; printf '%s' "$3" > "$DIR/session.status"
  "$CV" resume AA-5 >/dev/null 2>&1; rc=$?; sleep 0.2
}
resume_case "$R5" "" completed
check "delivered launch -> 4"                     "$rc" 4
check "  ...no watcher started"                   "$([ -f "$DIR/detached" ] && echo yes || echo no)" no
check "  ...launch record dropped"                "$([ -f "$CLOUD_VERIFY_DIR/AA-5.cloud.launched" ] && echo yes || echo no)" no
check "  ...finished session deleted"             "$(grep -c '^DELETE session_x$' "$DIR/session.calls")" 1
resume_case "$R5" "" running
check "delivered, session still running -> 4"     "$rc" 4
check "  ...running session not deleted"          "$(grep -c '^DELETE' "$DIR/session.calls")" 0
resume_case "" "" completed
check "finished session, no ref on origin -> 4"   "$rc" 4
resume_case "" "" running
check "still building -> resumed"                 "$rc" 0
check "  ...watcher started"                      "$(grep -c "rewatch AA-5" "$DIR/detached" 2>/dev/null)" 1
resume_case "" "$R5" completed
check "verdict waiting on origin -> resumed"      "$rc" 0
resume_case "" "" ""
check "session unreadable -> resumed, not retired" "$rc" 0
resume_case "refs/heads/cloud-verify/AA-5/old111" "" running
check "delivered marker for another head -> resumed" "$rc" 0
# Read and never judged: judged from this box's copy, delivered or not.
resume_case "$R5" "" completed
seed_state AA-5 "$R5" "$NOW"; rm -f "$DIR/detached"
printf '%s\n' "$R5" | tee "$CLOUD_VERIFY_DIR/AA-5.cloud.delivered" > "$CLOUD_VERIFY_DIR/AA-5.cloud.pending"
echo "result: PASS" > "$CLOUD_VERIFY_DIR/AA-5.cloud.verdict"
"$CV" resume AA-5 AA-6 >/dev/null 2>&1; rc=$?; sleep 0.2
check "read but never judged -> resumed"          "$rc" 0
check "  ...as a judging, not a watch"            "$(cat "$DIR/detached" 2>/dev/null | grep -c "rejudge AA-5 AA-6")" 1
rm -f "$CLOUD_VERIFY_DIR"/AA-5.* "$BIN/systemd-run" "$BIN/setsid" "$BIN/session"
export CLOUD_SESSION="$BIN/session-default"

echo "poll marks the launch delivered:"
seed_state AA-1 "$REF" "$NOW"; make_git "$REF"; verdict PASS
"$CV" poll AA-1 >/dev/null 2>&1
check "delivered names the read ref"              "$(cat "$CLOUD_VERIFY_DIR/AA-1.cloud.delivered" 2>/dev/null)" "$REF"

echo "launch preconditions:"
"$CV" poll AA-404 >/dev/null 2>&1;             check "poll before launch -> 96" "$?" 96
make_git ""
cat > "$BIN/git" <<'EOF'
#!/usr/bin/env bash
[ "$1" = "ls-remote" ] && exit 2   # branch absent from origin
exit 0
EOF
chmod +x "$BIN/git"
"$CV" launch AA-2 task/AA-2 >/dev/null 2>&1;   check "unpushed branch -> 98" "$?" 98

echo "watch writes a sentinel on every path:"
# The one property that must never fail. A watch that exits without writing
# $task.exit is indistinguishable from "still building", which is the strand the
# 99 sentinel was introduced to eliminate.
export CLOUD_VERIFY_POLL=0
cat > "$BIN/git" <<'EOF'
#!/usr/bin/env bash
[ "$1" = "ls-remote" ] && exit 2   # unpushed -> launch dies with 98
exit 0
EOF
chmod +x "$BIN/git"
rm -f "$CLOUD_VERIFY_DIR/AA-3.exit"
"$CV" watch AA-3 task/AA-3 >/dev/null 2>&1
check "launch failure still writes .exit" "$(cat "$CLOUD_VERIFY_DIR/AA-3.exit" 2>/dev/null)" 98
check "a failed launch opens no draft" "$(grep -c '^AA-3$' "$DIR/open-draft.log" 2>/dev/null || echo 0)" 0
check "watch records its pid for liveness probes" "$([ -s "$CLOUD_VERIFY_DIR/AA-3.pid" ] && echo yes)" yes

# Terminal verdict path: launch succeeds, first poll is already conclusive.
cat > "$BIN/git" <<'EOF'
#!/usr/bin/env bash
case "$1" in ls-remote) exit 0 ;; rev-parse) echo bbb222 ;; *) exit 0 ;; esac
EOF
chmod +x "$BIN/git"
cat > "$BIN/script" <<'EOF'
#!/usr/bin/env bash
echo "Created cloud session: x"; echo "View: .../session_01ABCDEFGH?from=cli"
EOF
chmod +x "$BIN/script"
cat > "$BIN/claude" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
chmod +x "$BIN/claude"
verdict FAIL
make_git "refs/heads/cloud-verify/AA-4/bbb222"
rm -f "$CLOUD_VERIFY_DIR/AA-4.exit"
"$CV" watch AA-4 task/AA-4 >/dev/null 2>&1
# The stub git cannot show the work descends from anything, so acceptance must
# refuse it: an unverifiable verdict never reaches a green or red sentinel.
check "unverifiable cloud work -> .exit=95" "$(cat "$CLOUD_VERIFY_DIR/AA-4.exit" 2>/dev/null)" 95
check "a launched task verify opens its draft" "$(grep -c '^AA-4$' "$DIR/open-draft.log")" 1

echo "offload gate:"
# setsid is where the detached watch starts; stubbing it keeps the gate under
# test without a real watch racing the next case.
cat > "$BIN/setsid" <<EOF
#!/usr/bin/env bash
echo "\$*" >> "$DIR/setsid.log"
EOF
chmod +x "$BIN/setsid"
# offload pushes the branch and records the base before detaching.
cat > "$BIN/git" <<'EOF'
#!/usr/bin/env bash
case "$1" in
  branch)     echo "task/${OFFLOAD_TASK}" ;;
  status)     ;;
  merge-base) echo aaa111 ;;
  rev-parse)  echo ccc333 ;;
  push)       printf '%s\n' "$*" >> "$PUSH_LOG" ;;
  *)          exit 0 ;;
esac
EOF
chmod +x "$BIN/git"
export PUSH_LOG="$DIR/push.log"
RESET="$(date -u -d @$((NOW + 4 * 86400)) +%Y-%m-%dT%H:%M:%S+00:00)"   # 3/7 (43%) of the week elapsed
usage() {  # weekly%, session%
  printf '{"five_hour":{"utilization":%s},"seven_day":{"utilization":%s,"resets_at":"%s"}}' \
    "$2" "$1" "$RESET" > "$DIR/usage.json"
}
export CLOUD_PACE_USAGE_FILE="$DIR/usage.json" CLOUD_PACE_NOW="$NOW"
pace() { python3 "$HERE/cloud-pace.py" 2>/dev/null; }

# Only the week ceiling closes the lane; pace is not compared.
usage 60 6;  check "ahead of pace -> open"             "$(pace)" 1
usage 20 100; check "session limit does not gate -> open" "$(pace)" 1
usage 97 6;  check "just under the ceiling -> open"    "$(pace)" 1
usage 98 6;  check "week ceiling -> closed"            "$(pace)" 0
usage 20 6;  check "the ceiling is not an env knob"    "$(CLOUD_PACE_WEEK_CEILING=10 pace)" 1
echo 'not json' > "$DIR/usage.json"
check "unreadable usage fails closed" "$(pace)" 0

# The cache: only the network path uses it, so drive that path with a file:// URL.
(
  unset CLOUD_PACE_USAGE_FILE
  export CLOUD_PACE_URL="file://$DIR/remote.json" CLOUD_PACE_CACHE="$DIR/usage-cache.json"
  export CLOUD_PACE_CREDENTIALS="$DIR/creds.json"
  echo '{"claudeAiOauth":{"accessToken":"t"}}' > "$CLOUD_PACE_CREDENTIALS"
  usage 38 6; cp "$DIR/usage.json" "$DIR/remote.json"
  check "a fresh read opens and is cached" "$(pace)" 1
  check "the reading was cached"           "$([ -f "$CLOUD_PACE_CACHE" ] && echo yes)" yes
  usage 60 6; cp "$DIR/usage.json" "$DIR/remote.json"
  check "inside the TTL the cache answers, not the meter" "$(pace)" 1
  rm -f "$DIR/remote.json"; touch -d '-10 minutes' "$CLOUD_PACE_CACHE"
  check "a failed read falls back to a recent cache" "$(pace)" 1
  touch -d '-20 minutes' "$CLOUD_PACE_CACHE"
  check "a failed read with a stale cache fails closed" "$(pace)" 0
  echo "$PASS $FAIL" > "$DIR/cache.counts"
)
read -r PASS FAIL < "$DIR/cache.counts"

rm -f "$DIR/setsid.log"; usage 38 6
ARCHITECT_CLOUD_LANE= "$CV" offload AA-5 task/AA-5 >/dev/null 2>&1; check "flag unset -> 1" "$?" 1
export ARCHITECT_CLOUD_LANE=1
for t in 5 6 7 8 9 10; do
  OFFLOAD_TASK="AA-$t" "$CV" offload "AA-$t" "task/AA-$t" >/dev/null 2>&1 || bad "offload AA-$t" "refused while open"
done
# detach backgrounds the watcher (through systemd-run where the box has it), so
# the last one can still be starting when the loop ends.
for _ in $(seq 50); do [ "$(wc -l < "$DIR/setsid.log")" -ge 6 ] && break; sleep 0.1; done
check "open lane has no concurrency bound" "$(wc -l < "$DIR/setsid.log")" 6
# A pre-push hook outlives the Architect's run and strands the launch.
check "offload pushes each task"             "$(wc -l < "$PUSH_LOG")" 6
check "offload push skips the pre-push hook" "$(grep -vc -- '--no-verify' "$PUSH_LOG")" 0
usage 98 6
OFFLOAD_TASK=AA-11 "$CV" offload AA-11 task/AA-11 >/dev/null 2>&1; check "week ceiling does not refuse the offload -> 0" "$?" 0
usage 38 6
echo "guard suite failed" > "$CLOUD_VERIFY_DIR/AA-12.cloud.rejected"
OFFLOAD_TASK=AA-12 "$CV" offload AA-12 task/AA-12 >/dev/null 2>&1; check "rejection with no recorded head -> re-offloaded" "$?" 0

echo "a rejection goes back to the cloud, told why, at the same head:"
reject_at() { echo "$2" > "$CLOUD_VERIFY_DIR/$1.cloud.rejected"; echo "$3" > "$CLOUD_VERIFY_DIR/$1.cloud.rejected-head"; }
reject_at AA-13 "guard suite failed" ccc333
OFFLOAD_TASK=AA-13 "$CV" offload AA-13 task/AA-13 >/dev/null 2>&1; check "first rejection at this head -> re-offloaded" "$?" 0
check "the retry carries the reason" "$(cat "$CLOUD_VERIFY_DIR/AA-13.cloud.prior-rejection" 2>/dev/null)" "guard suite failed"
reject_at AA-13 "cloud commits delete files" ccc333
OFFLOAD_TASK=AA-13 "$CV" offload AA-13 task/AA-13 >/dev/null 2>&1; check "second rejection at the same head -> re-offloaded" "$?" 0
check "  told the latest reason" "$(cat "$CLOUD_VERIFY_DIR/AA-13.cloud.prior-rejection" 2>/dev/null)" "cloud commits delete files"
reject_at AA-14 "guard suite failed" ccc333; echo ccc333 > "$CLOUD_VERIFY_DIR/AA-14.cloud.retried-head"
echo "old reason" > "$CLOUD_VERIFY_DIR/AA-14.cloud.prior-rejection"
reject_at AA-14 "guard suite failed" ddd444
OFFLOAD_TASK=AA-14 "$CV" offload AA-14 task/AA-14 >/dev/null 2>&1; check "rejection at an older head -> offloaded" "$?" 0
check "a new head forgets the old reason" "$([ -f "$CLOUD_VERIFY_DIR/AA-14.cloud.prior-rejection" ] && echo stale || echo clean)" clean

echo "offload records the verify mode for the detached watcher:"
OFFLOAD_TASK=AA-15 CLOUD_VERIFY_RESOLVE=1 "$CV" offload AA-15 task/AA-15 >/dev/null 2>&1
check "CLOUD_VERIFY_RESOLVE=1 -> resolve mark" "$([ -f "$CLOUD_VERIFY_DIR/AA-15.cloud.resolve" ] && echo yes)" yes
OFFLOAD_TASK=AA-15 CLOUD_VERIFY_WIDE=1 "$CV" offload AA-15 task/AA-15 >/dev/null 2>&1
check "a later offload without it clears the mark" "$([ -f "$CLOUD_VERIFY_DIR/AA-15.cloud.resolve" ] && echo kept || echo cleared)" cleared
check "CLOUD_VERIFY_WIDE=1 -> wide mark" "$([ -f "$CLOUD_VERIFY_DIR/AA-15.cloud.wide" ] && echo yes)" yes
unset ARCHITECT_CLOUD_LANE

echo "offload builds on current main, whoever calls it:"
# Real git against a bare origin: the sync is what is under test, and a stub
# would only restate it. The VM never rebases outside resolve mode, so a head
# offloaded unsynced is built on whatever base it last had.
(
  RB="$DIR/realbin"; mkdir -p "$RB"
  cp "$BIN/setsid" "$RB/setsid"
  printf '#!/usr/bin/env bash\nexit 1\n' > "$RB/systemd-run"; chmod +x "$RB/systemd-run"
  export PATH="$RB:$(printf '%s' "$PATH" | sed "s#$BIN:##")"
  export ARCHITECT_CLOUD_LANE=1 GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
  O="$DIR/origin.git"; W="$DIR/work"
  git init -q --bare -b main "$O"
  git clone -q "$O" "$W" 2>/dev/null; cd "$W" || exit 1
  git checkout -q -b main
  printf 'a\n' > shared.txt; git add shared.txt; git commit -q -m base; git push -q origin main
  main_moves() {  # file content: a commit on origin/main the task branch lacks
    local t; t="$(mktemp -d)"
    git clone -q "$O" "$t/c" 2>/dev/null
    (cd "$t/c" && printf '%s\n' "$2" > "$1" && git add "$1" && git commit -q -m "main: $1" && git push -q origin main)
    rm -rf "$t"
  }
  synced() { git fetch -q origin main && git merge-base --is-ancestor origin/main HEAD && echo yes || echo no; }

  # A branch not yet on origin is rebased.
  git checkout -q -b task/AA-60 main; printf 't\n' > t60.txt; git add t60.txt; git commit -q -m task60
  main_moves m1.txt one
  "$CV" offload AA-60 task/AA-60 >/dev/null 2>&1; check "unpushed branch -> offloaded" "$?" 0
  check "  built on current main"          "$(synced)" yes
  check "  rebased, not merged"            "$(git rev-list --merges --count origin/main..HEAD)" 0
  check "  .base is current main"          "$(cat "$CLOUD_VERIFY_DIR/AA-60.base")" "$(git rev-parse origin/main)"
  check "  the synced head is what went out" "$(git rev-parse origin/task/AA-60 2>/dev/null || git ls-remote origin task/AA-60 | cut -f1)" "$(git rev-parse HEAD)"

  # A branch already on origin is merged: Landing's push is not forced.
  before="$(git rev-parse HEAD)"
  main_moves m2.txt two
  "$CV" offload AA-60 task/AA-60 >/dev/null 2>&1; check "pushed branch -> offloaded" "$?" 0
  check "  built on current main"          "$(synced)" yes
  check "  the old head is kept (merge)"   "$(git merge-base --is-ancestor "$before" HEAD && echo yes)" yes

  # An already-current head is published as it is.
  before="$(git rev-parse HEAD)"
  "$CV" offload AA-60 task/AA-60 >/dev/null 2>&1
  check "current head -> unchanged"        "$(git rev-parse HEAD)" "$before"

  # A conflict goes out in resolve mode on the unsynced head, once.
  git checkout -q -b task/AA-61 origin/main; printf 'task\n' > shared.txt; git commit -q -am task61
  main_moves shared.txt main
  before="$(git rev-parse HEAD)"
  out="$("$CV" offload AA-61 task/AA-61 2>&1)"; check "conflict -> offloaded" "$?" 0
  check "  in resolve mode"                "$([ -f "$CLOUD_VERIFY_DIR/AA-61.cloud.resolve" ] && echo yes)" yes
  check "  says so"                        "$(printf '%s' "$out" | grep -c 'resolve mode')" 1
  check "  head left as it was"            "$(git rev-parse HEAD)" "$before"
  check "  no merge or rebase in progress" "$(git status --porcelain | wc -l)" 0
  "$CV" offload AA-61 task/AA-61 >/dev/null 2>&1; check "conflict after a resolve came back -> 1" "$?" 1

  # Resolve mode asked for explicitly is never pre-synced: the VM resolves it.
  rm -f "$CLOUD_VERIFY_DIR/AA-61.cloud.resolve"
  CLOUD_VERIFY_RESOLVE=1 "$CV" offload AA-61 task/AA-61 >/dev/null 2>&1; check "explicit resolve -> offloaded" "$?" 0
  check "  head left as it was"            "$(git rev-parse HEAD)" "$before"
  echo "$PASS $FAIL" > "$DIR/sync.counts"
)
read -r PASS FAIL < "$DIR/sync.counts"

echo "launch prompt follows the mode:"
cat > "$BIN/git" <<'EOF'
#!/usr/bin/env bash
case "$1" in ls-remote) exit 0 ;; rev-parse) echo bbb222 ;; *) exit 0 ;; esac
EOF
chmod +x "$BIN/git"
cat > "$BIN/script" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$2" > "$DIR/launch.cmd"
echo "View: .../session_01ABCDEFGH?from=cli"
EOF
chmod +x "$BIN/script"
launched() { "$CV" launch "$1" "task/$1" >/dev/null 2>&1; cat "$DIR/launch.cmd"; }
rm -f "$CLOUD_VERIFY_DIR"/AA-16.cloud.*
P="$(launched AA-16)"
check "plain verify forbids rebasing"      "$(printf '%s' "$P" | grep -c 'Do NOT rebase or merge')" 1
check "the guards run before the first cargo gate" "$(printf '%s' "$P" | grep -oE 'GUARDS FIRST|Gate commands' | paste -sd,)" "GUARDS FIRST,Gate commands"
check "plain verify runs at low effort"    "$(printf '%s' "$P" | grep -c -- '--effort low')" 1
check "plain verify names its model"       "$(printf '%s' "$P" | grep -c -- '--model claude-sonnet-5-6 --effort low --cloud')" 1
: > "$CLOUD_VERIFY_DIR/AA-16.cloud.resolve"
P="$(launched AA-16)"
check "resolve verify rebases onto main"   "$(printf '%s' "$P" | grep -c 'CONFLICTS WITH CURRENT main')" 1
check "resolve verify reports rebased-onto" "$(printf '%s' "$P" | grep -c 'rebased-onto:')" 1
check "resolve verify runs like a plain one" "$(printf '%s' "$P" | grep -c -- '--model claude-sonnet-5-6 --effort low --cloud')" 1
P="$(CLOUD_VERIFY_RESOLVE_MODEL=claude-opus-5-6 CLOUD_VERIFY_RESOLVE_EFFORT=high launched AA-16)"
check "  ...unless it is raised on its own" "$(printf '%s' "$P" | grep -c -- '--model claude-opus-5-6 --effort high --cloud')" 1
rm -f "$CLOUD_VERIFY_DIR/AA-16.cloud.resolve"; : > "$CLOUD_VERIFY_DIR/AA-16.cloud.wide"
echo "guard suite failed" > "$CLOUD_VERIFY_DIR/AA-16.cloud.prior-rejection"
P="$(launched AA-16)"
check "wide verify runs like a plain one"       "$(printf '%s' "$P" | grep -c -- '--model claude-sonnet-5-6 --effort low --cloud')" 1
check "wide verify widens scope"           "$(printf '%s' "$P" | grep -c 'WIDE SCOPE')" 1
check "a retry is told why"                "$(printf '%s' "$P" | grep -c 'for this reason: guard suite failed')" 1
rm -f "$CLOUD_VERIFY_DIR"/AA-16.cloud.*

echo "completion wake:"
# The wake must name the Verify task; unnamed, the server binds it to a stale one.
cat > "$BIN/curl" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$DIR/curl.log"
EOF
chmod +x "$BIN/curl"
cat > "$BIN/git" <<'EOF'
#!/usr/bin/env bash
[ "$1" = "ls-remote" ] && exit 2
exit 0
EOF
chmod +x "$BIN/git"
rm -f "$DIR/curl.log"
PAPERCLIP_API_URL=http://x PAPERCLIP_AGENT_ID=a "$CV" watch AA-30 task/AA-30 AA-31 >/dev/null 2>&1
check "wake names the verify task" "$(grep -c '"issueIdentifier":"AA-31"' "$DIR/curl.log" 2>/dev/null)" 1
rm -f "$DIR/curl.log"
PAPERCLIP_API_URL=http://x PAPERCLIP_AGENT_ID=a "$CV" watch AA-32 task/AA-32 >/dev/null 2>&1
check "wake falls back to the task id" "$(grep -c '"issueIdentifier":"AA-32"' "$DIR/curl.log" 2>/dev/null)" 1
rm -f "$BIN/curl"

echo "acceptance of cloud commits (real git):"
# The trust boundary, so it runs against real repositories rather than stubs.
REALPATH="$(printf '%s' "$PATH" | tr ':' '\n' | grep -vxF "$BIN" | paste -sd:)"
# The VM's own record that the guard suite passed; without it cloud commits are refused.
GATE_LINE="cmd: PYTHONPATH=scripts bash scripts/verify.sh = 0"
ungated() { sed -i '/verify\.sh/d' "$CLOUD_VERIFY_DIR/$1.cloud.verdict"; }
R="$DIR/repo"
g() { PATH="$REALPATH" git -C "$R" "$@"; }
commit() {  # path, content, message
  mkdir -p "$R/$(dirname "$1")"; printf '%s\n' "$2" >> "$R/$1"
  g add "$1"; g -c user.name=t -c user.email=t@t commit -qm "$3"
}
# setup <task> [task-line]: base on main, one task commit appending task-line
# (default `fn a2() {}`) to src/a.rs, launch state. src/b.rs is outside every
# task: a match over the enum in a.rs, long enough that two edits far apart in
# it are separate hunks.
B_RS='fn b() {}
fn kind(k: Kind) -> u8 {
    match k {
        Kind::Old => 1,
    }
}
// one
// two
// three
// four
// five
// six
// seven
// eight
fn tail() {}'
setup() {
  rm -rf "$R"; PATH="$REALPATH" git init -q -b main "$R"
  commit src/a.rs "fn a() {}" base; commit src/b.rs "$B_RS" base2
  BASE_SHA="$(g rev-parse HEAD)"
  g checkout -qb "task/$1"; commit src/a.rs "${2:-fn a2() {\}}" task
  LEASE="$(g rev-parse HEAD)"
  printf '%s\n' "$BASE_SHA" > "$CLOUD_VERIFY_DIR/$1.base"
  printf '%s\n' "$LEASE" > "$CLOUD_VERIFY_DIR/$1.cloud.launched-head"
  printf 'refs/heads/cloud-verify/%s/%s\n' "$1" "$LEASE" > "$CLOUD_VERIFY_DIR/$1.cloud.ref"
  printf 'CLOUD-VERIFY-V2\nresult: PASS\n%s\n' "$GATE_LINE" > "$CLOUD_VERIFY_DIR/$1.cloud.verdict"
  rm -f "$CLOUD_VERIFY_DIR/$1.cloud.rejected"
  g checkout -q --detach
}
# publish <task>: top the detached cloud work with an empty verdict commit and
# point the cloud ref at it, then put the worktree back on the task branch.
publish() {
  g -c user.name=t -c user.email=t@t commit -q --allow-empty -m CLOUD-VERIFY-V2
  g update-ref "$(cat "$CLOUD_VERIFY_DIR/$1.cloud.ref")" HEAD
  g checkout -q "task/$1"
}
why() { grep -c -- "$2" "$CLOUD_VERIFY_DIR/$1.cloud.rejected" 2>/dev/null; }
accept() { ( cd "$R" && PATH="$REALPATH" "$CV" accept "$1" >/dev/null 2>&1 ); }

setup AA-20; commit src/a.rs "fn fixed() {}" fix; commit assets/schemas/x.json "{}" schemas
WORK="$(g rev-parse HEAD)"; publish AA-20
accept AA-20;                                   check "in-scope fix + schemas accepted -> 0" "$?" 0
check "worktree fast-forwarded to cloud work" "$(g rev-parse HEAD)" "$WORK"

setup AA-21; publish AA-21
accept AA-21;                                   check "no cloud commits (clean verify) accepted -> 0" "$?" 0
check "worktree unchanged" "$(g rev-parse HEAD)" "$LEASE"

setup AA-22; commit src/b.rs "fn b2() {}" out-of-scope; publish AA-22
accept AA-22;                                   check "file outside the task -> rejected" "$?" 1
check "rejection recorded" "$([ -f "$CLOUD_VERIFY_DIR/AA-22.cloud.rejected" ] && echo yes)" yes
check "worktree left at launched head" "$(g rev-parse HEAD)" "$LEASE"

setup AA-23; commit src/a.rs "#[allow(dead_code)]" suppress; publish AA-23
accept AA-23;                                   check "added #[allow] -> rejected" "$?" 1

setup AA-24; commit src/a.rs "#[ignore]" ignore; publish AA-24
accept AA-24;                                   check "added #[ignore] -> rejected" "$?" 1

setup AA-25; commit src/a.rs "fn f() {}" fix
printf 'x\n' > "$R/src/a.rs"; g add src/a.rs
g -c user.name=t -c user.email=t@t commit -qm CLOUD-VERIFY-V2
g update-ref "$(cat "$CLOUD_VERIFY_DIR/AA-25.cloud.ref")" HEAD; g checkout -q task/AA-25
accept AA-25;                                   check "verdict commit carrying changes -> rejected" "$?" 1

setup AA-26; g checkout -q --detach "$BASE_SHA"; commit src/a.rs "fn other() {}" unrelated; publish AA-26
accept AA-26;                                   check "work not descending from launch -> rejected" "$?" 1

setup AA-27; g rm -q src/a.rs; g -c user.name=t -c user.email=t@t commit -qm delete; publish AA-27
accept AA-27;                                   check "deleting a file -> rejected" "$?" 1

setup AA-28; commit src/a.rs "fn fixed() {}" fix; publish AA-28
ungated AA-28; accept AA-28
check "cloud work with no green guard suite on record -> rejected" "$?" 1
check "worktree reset to launched head" "$(g rev-parse HEAD)" "$LEASE"

# A FAIL verdict's commits are not taken, so nothing asks what its guard suite said.
setup AA-34; commit src/a.rs "fn fixed() {}" fix; publish AA-34
printf 'CLOUD-VERIFY-V2\nresult: FAIL\n' > "$CLOUD_VERIFY_DIR/AA-34.cloud.verdict"
ungated AA-34; accept AA-34
check "FAIL verdict with commits -> not taken, not rejected" "$?" 0
check "FAIL verdict leaves worktree at launched head" "$(g rev-parse HEAD)" "$LEASE"
check "FAIL verdict records no rejection" "$([ -f "$CLOUD_VERIFY_DIR/AA-34.cloud.rejected" ] && echo yes || echo no)" no

setup AA-29; commit src/a.rs "fn fixed() {}" fix; publish AA-29
printf 'dirty\n' >> "$R/src/a.rs"
accept AA-29;                                   check "uncommitted edit to a file the cloud changed -> rejected" "$?" 1
check "uncommitted edit preserved" "$(tail -1 "$R/src/a.rs")" dirty

# A pre-push guard rewriting an unrelated tracked file must not block the work.
setup AA-33; commit src/a.rs "fn fixed() {}" fix; WORK="$(g rev-parse HEAD)"; publish AA-33
printf 'reseeded\n' >> "$R/src/b.rs"
accept AA-33;                                   check "unrelated uncommitted edit -> accepted" "$?" 0
check "worktree fast-forwarded past unrelated dirt" "$(g rev-parse HEAD)" "$WORK"
check "unrelated edit preserved" "$(tail -1 "$R/src/b.rs")" reseeded

setup AA-34; commit src/a.rs "fn fixed() {}" fix; publish AA-34
printf 'reseeded\n' >> "$R/src/b.rs"
ungated AA-34; accept AA-34
check "guard failure with unrelated dirt -> rejected" "$?" 1
check "rollback keeps unrelated edit" "$(tail -1 "$R/src/b.rs")" reseeded
check "rollback returns to launched head" "$(g rev-parse HEAD)" "$LEASE"

echo "a gate-only run:"
setup AA-37; commit src/a.rs "fn fixed() {}" fix; publish AA-37
echo "cmd: PYTHONPATH=scripts bash scripts/verify.sh = 1" >> "$CLOUD_VERIFY_DIR/AA-37.cloud.verdict"
accept AA-37;                                   check "guards green first and red last -> rejected" "$?" 1
setup AA-35; : > "$CLOUD_VERIFY_DIR/AA-35.cloud.gate"; publish AA-35
accept AA-35;                                   check "no commits -> accepted" "$?" 0
setup AA-36; : > "$CLOUD_VERIFY_DIR/AA-36.cloud.gate"; commit src/a.rs "fn fixed() {}" fix; publish AA-36
accept AA-36;                                   check "commits of its own -> rejected" "$?" 1
check "  worktree left at launched head" "$(g rev-parse HEAD)" "$LEASE"

echo "an acceptance whose watcher died:"
S="$CLOUD_VERIFY_DIR"
in_wt() { ( cd "$R" && PATH="$REALPATH" "$CV" "$@" 2>&1 ); }
# interrupted <task>: verdict read, worktree fast-forwarded to the VM's commits,
# nothing after that. PENDING_REF is what `poll` leaves; WORK the unjudged head.
interrupted() {
  setup "$1"; commit src/a.rs "fn fixed() {}" fix; WORK="$(g rev-parse HEAD)"; publish "$1"
  cp "$S/$1.cloud.ref" "$S/$1.cloud.pending"; rm -f "$S/$1.cloud.head" "$S/$1.exit"
  g merge -q --ff-only "$WORK"
}
interrupted AA-60
in_wt settle AA-60 >/dev/null;                  check "settle puts unjudged work back -> 0" "$?" 0
check "  ...worktree on the launched head" "$(g rev-parse HEAD)" "$LEASE"

interrupted AA-61; printf 'reseeded\n' >> "$R/src/b.rs"
in_wt settle AA-61 >/dev/null;                  check "settle keeps an unrelated edit" "$(tail -1 "$R/src/b.rs")" reseeded

interrupted AA-62; commit src/a.rs "fn later() {}" later; TIP="$(g rev-parse HEAD)"
in_wt settle AA-62 >/dev/null;                  check "later commits on unjudged work -> refused" "$?" 1
check "  ...and left alone" "$(g rev-parse HEAD)" "$TIP"
out="$(ARCHITECT_CLOUD_LANE=1 in_wt offload AA-62 task/AA-62)"; check "  ...and never offloaded" "$?" 1
check "  ...for that reason" "$(grep -c 'never accepted' <<< "$out")" 1

interrupted AA-63; printf '%s\n' "$WORK" > "$S/AA-63.cloud.head"
in_wt settle AA-63 >/dev/null;                  check "accepted work is not put back" "$(g rev-parse HEAD)" "$WORK"

interrupted AA-64; echo 0 > "$S/AA-64.exit"
in_wt settle AA-64 >/dev/null;                  check "a sentinel means it was judged" "$(g rev-parse HEAD)" "$WORK"
check "  ...so the marker goes" "$([ -e "$S/AA-64.cloud.pending" ] && echo yes || echo no)" no

# The live watcher is the one doing the judging; nothing moves under it.
interrupted AA-65; bash -c 'exec -a cloud-verify sleep 30' & LIVE=$!; sleep 0.2
echo "$LIVE" > "$S/AA-65.pid"
in_wt settle AA-65 >/dev/null;                  check "a live watcher -> refused" "$?" 1
check "  ...worktree untouched" "$(g rev-parse HEAD)" "$WORK"
kill "$LIVE" 2>/dev/null; wait "$LIVE" 2>/dev/null

echo "judging it again:"
CALLBACKS="$DIR/callbacks"; : > "$CALLBACKS"
interrupted AA-66
in_wt rejudge AA-66 >/dev/null
check "the guard suite's pass is a green sentinel" "$(cat "$S/AA-66.exit" 2>/dev/null)" 0
check "  ...with the work in the worktree" "$(g rev-parse HEAD)" "$WORK"
check "  ...recorded as accepted" "$(cat "$S/AA-66.cloud.head" 2>/dev/null)" "$WORK"
check "  ...and nothing pending" "$([ -e "$S/AA-66.cloud.pending" ] && echo yes || echo no)" no

interrupted AA-67
ungated AA-67; in_wt rejudge AA-67 >/dev/null
check "the guard suite's failure is a rejection" "$(cat "$S/AA-67.exit" 2>/dev/null)" 95
check "  ...with the worktree on the launched head" "$(g rev-parse HEAD)" "$LEASE"

interrupted AA-68; printf '%s\n' "$WORK" > "$S/AA-68.cloud.head"
ungated AA-68; in_wt rejudge AA-68 >/dev/null
check "accepted before the kill -> green without a second suite" "$(cat "$S/AA-68.exit" 2>/dev/null)" 0

interrupted AA-69; g reset -q --keep "$LEASE"
printf 'CLOUD-VERIFY-V2\nresult: FAIL\n' > "$S/AA-69.cloud.verdict"
in_wt rejudge AA-69 >/dev/null;                 check "a FAIL verdict stays a FAIL" "$(cat "$S/AA-69.exit" 2>/dev/null)" 1

# Killed after the resolved branch was pushed: origin already has the work, and
# the lease this box pushes with is the head from before it.
interrupted AA-70; : > "$S/AA-70.cloud.resolve"
g checkout -q --detach main; commit docs/x.md x main-moved; g branch -qf main HEAD; ONTO="$(g rev-parse HEAD)"
g cherry-pick "$LEASE" >/dev/null 2>&1; WORK="$(g rev-parse HEAD)"
g update-ref -d "$(cat "$S/AA-70.cloud.ref")"; g -c user.name=t -c user.email=t@t commit -q --allow-empty -m V
g update-ref "$(cat "$S/AA-70.cloud.ref")" HEAD; g checkout -qf task/AA-70; g reset -q --hard "$WORK"
rm -rf "$DIR/origin70.git"; PATH="$REALPATH" git init -q --bare "$DIR/origin70.git"
g remote add origin "$DIR/origin70.git" 2>/dev/null || g remote set-url origin "$DIR/origin70.git"
g push -q origin main "$WORK:refs/heads/task/AA-70"; g fetch -q origin
printf 'CLOUD-VERIFY-V2\nresult: PASS\nrebased-onto: %s\n%s\n' "$ONTO" "$GATE_LINE" > "$S/AA-70.cloud.verdict"
in_wt rejudge AA-70 >/dev/null
check "a resolve killed after its push is accepted" "$(cat "$S/AA-70.exit" 2>/dev/null)" 0
check "  ...with its new base recorded" "$(cat "$S/AA-70.base")" "$ONTO"
check "  ...and the resolve mark spent" "$([ -e "$S/AA-70.cloud.resolve" ] && echo yes || echo no)" no

echo "out-of-scope fixes the task's own diff caused:"
# The task adds a variant; the exhaustive match in src/b.rs, outside the task,
# stops compiling. Each case edits b.rs and declares (or fails to) in the verdict.
declare_oos() { printf 'out-of-scope: %s\n' "$2" >> "$CLOUD_VERIFY_DIR/$1.cloud.verdict"; }
sed_commit() {  # path, sed expression, message
  sed -i "$2" "$R/$1"; g add "$1"; g -c user.name=t -c user.email=t@t commit -qm "$3"
}
ADD_ARM='/Kind::Old => 1,/a\        Kind::Added => 2,'

setup AA-40 "    Added,"; sed_commit src/b.rs "$ADD_ARM" arm
WORK="$(g rev-parse HEAD)"; publish AA-40
declare_oos AA-40 "src/b.rs E0004 Added -- non-exhaustive patterns: \`Kind::Added\` not covered"
accept AA-40;                                   check "declared diff-caused match arm -> accepted" "$?" 0
check "worktree fast-forwarded to the out-of-scope fix" "$(g rev-parse HEAD)" "$WORK"

setup AA-41 "    Added,"; sed_commit src/b.rs "$ADD_ARM" arm; publish AA-41
accept AA-41;                                   check "undeclared out-of-scope edit -> rejected" "$?" 1
check "worktree left at launched head" "$(g rev-parse HEAD)" "$LEASE"

# A call site rewritten to a signature the task changed removes a line.
setup AA-42 "fn kind(k: Kind, n: u8) -> u8 { 0 }"
sed_commit src/b.rs 's/^fn kind(k: Kind) -> u8 {$/fn kind(k: Kind, n: u8) -> u8 {/' callsite; publish AA-42
declare_oos AA-42 "src/b.rs E0061 kind -- this function takes 2 arguments but 1 argument was supplied"
accept AA-42;                                   check "declared rewrite at a changed signature -> accepted" "$?" 0

setup AA-43 "    Added,"; sed_commit src/b.rs "$ADD_ARM" arm; publish AA-43
declare_oos AA-43 "src/b.rs E0004 Unrelated -- non-exhaustive patterns"
accept AA-43;                                   check "identifier not in the task's diff -> rejected" "$?" 1

setup AA-44 "    Added,"; sed_commit src/b.rs "$ADD_ARM" arm; publish AA-44
declare_oos AA-44 "src/b.rs E0277 Added -- the trait bound is not satisfied"
accept AA-44;                                   check "non-qualifying error code -> rejected" "$?" 1

setup AA-45 "    Added,"; sed_commit src/b.rs "$ADD_ARM" arm
sed_commit src/b.rs 's/^fn tail() {}$/fn tail() { unrelated() }/' sneak; publish AA-45
declare_oos AA-45 "src/b.rs E0004 Added -- non-exhaustive patterns"
accept AA-45;                                   check "a hunk not at a use of the identifier -> rejected" "$?" 1

setup AA-46 "    Added,"; sed_commit src/b.rs "$ADD_ARM" arm
sed_commit src/b.rs '/^\/\/ one$/,/^\/\/ four$/d' prune; publish AA-46
declare_oos AA-46 "src/b.rs E0004 Added -- non-exhaustive patterns"
accept AA-46;                                   check "out-of-scope hunk removing 4 lines -> rejected" "$?" 1

setup AA-47 "    Added,"; commit src/c.rs "fn c(k: Kind) { if let Kind::Added = k {} }" new; publish AA-47
declare_oos AA-47 "src/c.rs E0004 Added -- non-exhaustive patterns"
accept AA-47;                                   check "new out-of-scope file -> rejected" "$?" 1

setup AA-48 "fn a2() {}"; sed_commit src/b.rs '/Kind::Old => 1,/a\        fn x() {}' kw; publish AA-48
declare_oos AA-48 "src/b.rs E0004 fn -- non-exhaustive patterns"
accept AA-48;                                   check "keyword as the identifier -> rejected" "$?" 1

setup AA-49 "    Added,"; sed_commit src/b.rs "$ADD_ARM" arm; commit README "x" docs; publish AA-49
declare_oos AA-49 "src/b.rs E0004 Added -- non-exhaustive patterns"
declare_oos AA-49 "README E0004 Added -- non-exhaustive patterns"
accept AA-49;                                   check "non-Rust out-of-scope file -> rejected" "$?" 1

# The identifier is on the task diff's first line, and the diff is far past a
# pipe buffer: a reader that stops at the first match must not turn the rest of
# the pipeline's SIGPIPE into "not on a line the task's diff changed".
BIG_TASK="    Added,$(printf '\nfn filler_%05d_padding_padding_padding_padding() {}' $(seq 3000))"
setup AA-50 "$BIG_TASK"; sed_commit src/b.rs "$ADD_ARM" arm; publish AA-50
declare_oos AA-50 "src/b.rs E0004 Added -- non-exhaustive patterns: \`Kind::Added\` not covered"
accept AA-50;                                   check "declared fix tied to a >64 KiB task diff -> accepted" "$?" 0

echo "main-repair tasks: base breakage outside the task is in scope:"
repair() { : > "$CLOUD_VERIFY_DIR/$1.cloud.main-repair"; }

# The same edit AA-45 rejects (a hunk unrelated to the task's diff) is the job
# when the task restores main.
setup AA-60 "    Added,"; sed_commit src/b.rs 's/^fn tail() {}$/fn tail() { unrelated() }/' basefix
WORK="$(g rev-parse HEAD)"; publish AA-60; repair AA-60
declare_oos AA-60 "src/b.rs too_many_arguments tail -- this function has too many arguments"
accept AA-60;                                   check "main-repair: declared base fix -> accepted" "$?" 0
check "main-repair: worktree fast-forwarded" "$(g rev-parse HEAD)" "$WORK"

setup AA-61 "    Added,"; sed_commit src/b.rs 's/^fn tail() {}$/fn tail() { unrelated() }/' basefix; publish AA-61; repair AA-61
accept AA-61;                                   check "main-repair: undeclared edit -> rejected" "$?" 1

setup AA-62 "    Added,"; commit src/c.rs "fn c() {}" new; publish AA-62; repair AA-62
declare_oos AA-62 "src/c.rs E0425 c -- cannot find function"
accept AA-62;                                   check "main-repair: new file -> rejected" "$?" 1

setup AA-63 "    Added,"; sed_commit src/b.rs 's/^fn tail() {}$/#[allow(clippy::all)]\nfn tail() {}/' sup; publish AA-63; repair AA-63
declare_oos AA-63 "src/b.rs too_many_arguments tail -- this function has too many arguments"
accept AA-63;                                   check "main-repair: suppression -> rejected" "$?" 1

setup AA-64 "    Added,"; sed_commit src/b.rs 's/^fn tail() {}$/fn tail() { unrelated() }/' basefix; publish AA-64
declare_oos AA-64 "src/b.rs too_many_arguments tail -- this function has too many arguments"
accept AA-64;                                   check "same edit without the main-repair mark -> rejected" "$?" 1

echo "wide scope: a red outside the task's files, re-verified:"
setup AA-65 "    Added,"; sed_commit src/b.rs 's/^fn tail() {}$/fn tail() { unrelated() }/' testfix
WORK="$(g rev-parse HEAD)"; publish AA-65; : > "$CLOUD_VERIFY_DIR/AA-65.cloud.wide"
declare_oos AA-65 "src/b.rs systems::tests::tail_counts tail -- assertion failed"
accept AA-65;                                   check "wide: declared fix outside the task -> accepted" "$?" 0
setup AA-66 "    Added,"; sed_commit src/b.rs 's/^fn tail() {}$/fn tail() { unrelated() }/' testfix
publish AA-66; : > "$CLOUD_VERIFY_DIR/AA-66.cloud.wide"
accept AA-66;                                   check "wide: undeclared edit -> rejected" "$?" 1
rm -f "$CLOUD_VERIFY_DIR"/AA-6[56].cloud.wide

echo "resolve mode: the VM rebases a conflicting branch onto main:"
# setup_resolve <task> [task-line]: as setup, plus a bare origin holding main
# and the task branch, then a main commit that conflicts with the task's edit to
# src/a.rs. Leaves the worktree on the task branch at the launched head and HEAD
# detached for the VM's work to start from origin/main.
O="$DIR/origin.git"
setup_resolve() {
  setup "$1" "${2:-fn a2() {\}}"; g checkout -q "task/$1"
  rm -rf "$O"; PATH="$REALPATH" git init -q --bare "$O"
  g remote add origin "$O"; g push -q origin main "task/$1"
  g checkout -q main; commit src/a.rs "fn main_moved() {}" main-moves; g push -q origin main
  ONTO="$(g rev-parse HEAD)"; g fetch -q origin
  : > "$CLOUD_VERIFY_DIR/$1.cloud.resolve"
  printf 'rebased-onto: %s\n' "$ONTO" >> "$CLOUD_VERIFY_DIR/$1.cloud.verdict"
  g checkout -q --detach "$ONTO"
}
resolved() {  # the VM's resolution: main's line and the task's line both kept
  commit src/a.rs "${1:-fn a2() {\}}" "task, resolved onto main"
}

setup_resolve AA-80; resolved; WORK="$(g rev-parse HEAD)"; publish AA-80
accept AA-80;                                   check "resolved onto origin/main -> accepted" "$?" 0
check "worktree moved to the resolved work"     "$(g rev-parse HEAD)" "$WORK"
check "resolved branch published to origin"     "$(g ls-remote origin refs/heads/task/AA-80 | cut -f1)" "$WORK"
check "landing's base is the commit it was rebased onto" "$(cat "$CLOUD_VERIFY_DIR/AA-80.base")" "$ONTO"
check "a passed resolve clears the resolve mark" "$([ -f "$CLOUD_VERIFY_DIR/AA-80.cloud.resolve" ] && echo kept || echo cleared)" cleared

setup_resolve AA-88; resolved; publish AA-88
sed -i 's/^result: PASS$/result: FAIL/' "$CLOUD_VERIFY_DIR/AA-88.cloud.verdict"
accept AA-88;                                   check "failed resolve: commits not taken" "$?" 0
check "a failed resolve keeps the resolve mark" "$([ -f "$CLOUD_VERIFY_DIR/AA-88.cloud.resolve" ] && echo kept || echo cleared)" kept

setup_resolve AA-81; resolved; publish AA-81
sed -i '/^rebased-onto:/d' "$CLOUD_VERIFY_DIR/AA-81.cloud.verdict"
accept AA-81;                                   check "no rebased-onto -> rejected" "$?" 1
check "  ...for that reason (AA-81)" "$(why AA-81 'no rebased-onto')" 1

setup_resolve AA-82; g checkout -q --detach "$ONTO"; commit src/a.rs "fn off_main() {}" side
SIDE="$(g rev-parse HEAD)"; resolved; publish AA-82
sed -i "s/^rebased-onto: .*/rebased-onto: $SIDE/" "$CLOUD_VERIFY_DIR/AA-82.cloud.verdict"
accept AA-82;                                   check "rebased-onto not on origin/main -> rejected" "$?" 1
check "  ...for that reason (AA-82)" "$(why AA-82 'is not on origin/main')" 1
check "worktree left at launched head"          "$(g rev-parse HEAD)" "$LEASE"

setup_resolve AA-83; resolved; commit src/b.rs "fn widened() {}" widen; publish AA-83
accept AA-83;                                   check "resolution into a file the task never touched -> rejected" "$?" 1
check "  ...for that reason (AA-83)" "$(why AA-83 'outside the task')" 1

# Main moved files after the launch: the port edits the task's file at main's
# new path, which is in scope; an untouched file main also moved is not.
relayout() {  # task: main renames both files; the VM starts from the new main
  g checkout -q main; g mv src/a.rs src/moved_a.rs; g mv src/b.rs src/moved_b.rs
  g commit -q -m relayout; g push -q origin main; ONTO="$(g rev-parse HEAD)"; g fetch -q origin
  sed -i "s/^rebased-onto: .*/rebased-onto: $ONTO/" "$CLOUD_VERIFY_DIR/$1.cloud.verdict"
  g checkout -q --detach "$ONTO"
}
setup_resolve AA-78; relayout AA-78; commit src/moved_a.rs "fn a2() {}" "task, ported onto the new path"
WORK="$(g rev-parse HEAD)"; publish AA-78
accept AA-78;                                   check "port onto the path main renamed the task's file to -> accepted" "$?" 0
check "worktree moved to the ported work"       "$(g rev-parse HEAD)" "$WORK"
setup_resolve AA-79; relayout AA-79; commit src/moved_a.rs "fn a2() {}" port; commit src/moved_b.rs "fn widened() {}" widen
publish AA-79
accept AA-79;                                   check "edit to a renamed file the task never touched -> rejected" "$?" 1
check "  ...for that reason (AA-79)" "$(why AA-79 'outside the task')" 1
rm -f "$CLOUD_VERIFY_DIR"/AA-7[89].cloud.resolve

# Main split the task's file into several beside it: the port lands in one of
# them, which is in scope; a file the same commit added elsewhere is not.
split_layout() {  # task: main dissolves src/a.rs into src/a_1.rs and src/a_2.rs
  g checkout -q main; g rm -q src/a.rs
  printf 'fn main_moved() {}\n' > "$R/src/a_1.rs"; printf 'fn other() {}\n' > "$R/src/a_2.rs"
  mkdir -p "$R/lib"; printf 'fn elsewhere() {}\n' > "$R/lib/e.rs"
  g add src/a_1.rs src/a_2.rs lib/e.rs; g commit -q -m split; g push -q origin main
  ONTO="$(g rev-parse HEAD)"; g fetch -q origin
  sed -i "s/^rebased-onto: .*/rebased-onto: $ONTO/" "$CLOUD_VERIFY_DIR/$1.cloud.verdict"
  g checkout -q --detach "$ONTO"
}
setup_resolve AA-76; split_layout AA-76; commit src/a_2.rs "fn a2() {}" "task, ported into the split file"
WORK="$(g rev-parse HEAD)"; publish AA-76
accept AA-76;                                   check "port into a file main split the task's file into -> accepted" "$?" 0
check "worktree moved to the ported work"       "$(g rev-parse HEAD)" "$WORK"
setup_resolve AA-77; split_layout AA-77; commit src/a_2.rs "fn a2() {}" port; commit lib/e.rs "fn widened() {}" widen
publish AA-77
accept AA-77;                                   check "edit to a file the split added elsewhere -> rejected" "$?" 1
check "  ...for that reason (AA-77)" "$(why AA-77 'outside the task')" 1
rm -f "$CLOUD_VERIFY_DIR"/AA-7[67].cloud.resolve

# A split into thousands of files: the list outgrows a pipe buffer, and a file near
# its start has to be found in it all the same.
setup_resolve AA-74; g checkout -q main; g rm -q src/a.rs
( cd "$R/src" && seq -f 'part_with_a_rather_long_name_%05g.rs' 1 4000 | while read -r n; do echo "// $n" > "$n"; done )
g add src; g commit -q -m "split wide"; g push -q origin main; ONTO="$(g rev-parse HEAD)"; g fetch -q origin
sed -i "s/^rebased-onto: .*/rebased-onto: $ONTO/" "$CLOUD_VERIFY_DIR/AA-74.cloud.verdict"; g checkout -q --detach "$ONTO"
commit src/part_with_a_rather_long_name_00001.rs "fn a2() {}" port; publish AA-74
accept AA-74;                                   check "a port found early in a very long file list -> accepted" "$?" 0
rm -f "$CLOUD_VERIFY_DIR/AA-74.cloud.resolve"

# Main keeps each data record in its own file, in another pack; the task edited a
# shared one. Its record is in scope there, a record it never touched is not.
OLD_DATA=assets/packs/core/data/en/spells/level_05.spells.json NEW_DATA=assets/packs/player/data/en/spells
setup_data() {  # task: as setup_resolve, with the task changing `mine` and leaving `other`
  setup_resolve "$1"; local b='{"spells":{"mine":{"r":1},"other":{"r":1}}}' t='{"spells":{"mine":{"r":2},"other":{"r":1}}}'
  g checkout -q --detach "$BASE_SHA"; commit "$OLD_DATA" "$b" data; BASE_SHA="$(g rev-parse HEAD)"
  printf '%s\n' "$t" > "$R/$OLD_DATA"; g commit -qam task; LEASE="$(g rev-parse HEAD)"
  g checkout -q -B "task/$1" "$LEASE"; g push -qf origin "task/$1"
  g checkout -q -B main "$BASE_SHA"; g rm -q "$OLD_DATA"
  commit "$NEW_DATA/mine.spells.json" '{"spells":{"mine":{"r":1}}}' split; commit "$NEW_DATA/other.spells.json" '{"spells":{"other":{"r":1}}}' split2
  g push -qf origin main; g fetch -q origin; ONTO="$(g rev-parse HEAD)"; g checkout -q --detach "$ONTO"
  echo "$BASE_SHA" > "$CLOUD_VERIFY_DIR/$1.base"; echo "$LEASE" > "$CLOUD_VERIFY_DIR/$1.cloud.launched-head"
  echo "refs/heads/cloud-verify/$1/$LEASE" > "$CLOUD_VERIFY_DIR/$1.cloud.ref"
  sed -i "s/^rebased-onto: .*/rebased-onto: $ONTO/" "$CLOUD_VERIFY_DIR/$1.cloud.verdict"
}
setup_data AA-72; commit "$NEW_DATA/mine.spells.json" ' ' port; publish AA-72
accept AA-72;                                   check "the task's record in the file main gave it -> accepted" "$?" 0
setup_data AA-73; commit "$NEW_DATA/other.spells.json" ' ' widen; publish AA-73
accept AA-73;                                   check "a record the task never changed -> rejected" "$?" 1
check "  ...for that reason (AA-73)" "$(why AA-73 'outside the task')" 1
rm -f "$CLOUD_VERIFY_DIR"/AA-7[23].cloud.resolve

setup_resolve AA-84 "#[allow(dead_code)] fn a2() {}"; resolved "#[allow(dead_code)] fn a2() {}"; publish AA-84
accept AA-84;                                   check "the task's own suppression is not charged to the VM -> accepted" "$?" 0

setup_resolve AA-85; resolved; commit src/a.rs "#[allow(unused)]" sup; publish AA-85
accept AA-85;                                   check "a suppression the VM added -> rejected" "$?" 1
check "  ...for that reason (AA-85)" "$(why AA-85 'suppression')" 1

setup_resolve AA-86; resolved; publish AA-86
g push -q origin "$(g rev-parse main):refs/heads/task/AA-86" -f
accept AA-86;                                   check "task branch moved on origin since launch -> rejected" "$?" 1
check "  ...for that reason (AA-86)" "$(why AA-86 'moved on origin')" 1
check "worktree returned to launched head"      "$(g rev-parse HEAD)" "$LEASE"

setup_resolve AA-87; resolved; publish AA-87; rm -f "$CLOUD_VERIFY_DIR/AA-87.cloud.resolve"
accept AA-87;                                   check "rebased work without the resolve mark -> rejected" "$?" 1
check "  ...for that reason (AA-87)" "$(why AA-87 'do not descend from the launched head')" 1
rm -f "$CLOUD_VERIFY_DIR"/AA-8?.cloud.resolve

echo "superseded: main already does the task's work:"
# The VM publishes no commits, only a verdict naming the main commit. A claim
# that closes a task is checked here, not trusted.
supersede() {  # task, sha: a commit-less SUPERSEDED verdict naming sha
  g checkout -q --detach "$LEASE"; publish "$1"
  printf 'CLOUD-VERIFY-V2\nresult: SUPERSEDED\nsuperseded-by: %s\n--- errors ---\nsrc/a.rs:2 already does it\n' "$2" \
    > "$CLOUD_VERIFY_DIR/$1.cloud.verdict"
  rm -f "$CLOUD_VERIFY_DIR/$1.superseded"
}
superseded() { ( cd "$R" && PATH="$REALPATH" "$CV" accept-superseded "$1" >/dev/null 2>&1 ); }

setup_resolve AA-90; supersede AA-90 "$ONTO"
superseded AA-90;                               check "main commit touching the task's file -> accepted" "$?" 0
check "  ...marker names the commit"            "$(grep -c "^superseded-by: $ONTO" "$CLOUD_VERIFY_DIR/AA-90.superseded")" 1
check "  ...marker names the overlap"           "$(grep -c '^overlap: src/a.rs$' "$CLOUD_VERIFY_DIR/AA-90.superseded")" 1
check "  ...marker carries the VM's citation"   "$(grep -c '^src/a.rs:2 already does it$' "$CLOUD_VERIFY_DIR/AA-90.superseded")" 1
check "  ...worktree untouched"                 "$(g rev-parse HEAD)" "$LEASE"

setup_resolve AA-91; g checkout -q main; commit src/b.rs "fn elsewhere() {}" disjoint; g push -q origin main
DISJOINT="$(g rev-parse HEAD)"; supersede AA-91 "$DISJOINT"
superseded AA-91;                               check "main commit over a disjoint file set -> rejected" "$?" 1
check "  ...for that reason (AA-91)" "$(why AA-91 "changes none of the task's files")" 1
check "  ...no marker written"                  "$([ -f "$CLOUD_VERIFY_DIR/AA-91.superseded" ] && echo yes || echo no)" no

setup_resolve AA-92; resolved; publish AA-92
printf 'CLOUD-VERIFY-V2\nresult: SUPERSEDED\nsuperseded-by: %s\n' "$ONTO" > "$CLOUD_VERIFY_DIR/AA-92.cloud.verdict"
superseded AA-92;                               check "superseded verdict carrying commits -> rejected" "$?" 1
check "  ...for that reason (AA-92)" "$(why AA-92 'must carry no commits')" 1

setup_resolve AA-95; supersede AA-95 "$ONTO"; g checkout -q --detach "$ONTO"; publish AA-95
superseded AA-95;                               check "superseded verdict on main's own tip -> accepted" "$?" 0

setup_resolve AA-93; g checkout -q --detach "$ONTO"; commit src/a.rs "fn off_main() {}" side
SIDE="$(g rev-parse HEAD)"; supersede AA-93 "$SIDE"
superseded AA-93;                               check "superseded-by not on origin/main -> rejected" "$?" 1
check "  ...for that reason (AA-93)" "$(why AA-93 'is not on origin/main')" 1

setup_resolve AA-94; supersede AA-94 ""
sed -i '/^superseded-by:/d' "$CLOUD_VERIFY_DIR/AA-94.cloud.verdict"
superseded AA-94;                               check "no superseded-by line -> rejected" "$?" 1
rm -f "$CLOUD_VERIFY_DIR"/AA-9?.cloud.resolve

echo "a session that never started:"
# Its sandbox failed to provision; it reads as idle forever. Poll must say so at
# once instead of waiting out the deadline, and watch must relaunch it itself.
events() {  # step_id step_status [category]
  cat > "$BIN/session" <<EOF
#!/usr/bin/env bash
echo "\$1 \$2" >> "$DIR/session.calls"
[ "\$1" = EVENTS ] && echo '{"data":[{"type":"env_manager_log","data":{"extra":{"step_id":"$1","step_status":"$2","provision_error_category":"${3:-}"}}}]}'
exit 0
EOF
  chmod +x "$BIN/session"; export CLOUD_SESSION="$BIN/session"; rm -f "$DIR/session.calls"
}
seed_state AA-40 "refs/heads/cloud-verify/AA-40/bbb222" "$NOW"; echo session_y > "$CLOUD_VERIFY_DIR/AA-40.cloud.session"
make_git ""
events provision failed rate_limited
"$CV" poll AA-40 >/dev/null 2>&1;              check "refused a container -> 91"          "$?" 91
events provision failed internal
"$CV" poll AA-40 >/dev/null 2>&1;              check "provision failed -> 92"             "$?" 92
events provision started
"$CV" poll AA-40 >/dev/null 2>&1;              check "still provisioning -> 75"           "$?" 75
check "  ...not yet marked started" "$([ -f "$CLOUD_VERIFY_DIR/AA-40.cloud.started" ] && echo yes || echo no)" no
events start_cc completed
"$CV" poll AA-40 >/dev/null 2>&1;              check "started -> 75"                      "$?" 75
check "  ...marked started" "$([ -f "$CLOUD_VERIFY_DIR/AA-40.cloud.started" ] && echo yes || echo no)" yes
events provision failed rate_limited
"$CV" poll AA-40 >/dev/null 2>&1;              check "a started session is not re-read -> 75" "$?" 75
check "  ...no events call once started" "$(cat "$DIR/session.calls" 2>/dev/null | grep -c '^EVENTS')" 0
rm -f "$CLOUD_VERIFY_DIR/AA-40.cloud.started"
printf '#!/usr/bin/env bash\nexit 1\n' > "$BIN/session"
"$CV" poll AA-40 >/dev/null 2>&1;              check "unreadable event log -> 75, not dead" "$?" 75
seed_state AA-40 "refs/heads/cloud-verify/AA-40/bbb222" "$((NOW - 99999))"
"$CV" poll AA-40 >/dev/null 2>&1;              check "unreadable past deadline -> 99"      "$?" 99
rm -f "$CLOUD_VERIFY_DIR"/AA-40.*

echo "watch relaunches a session that never started:"
cat > "$BIN/git" <<'EOF'
#!/usr/bin/env bash
case "$1" in rev-parse) echo bbb222 ;; *) exit 0 ;; esac
EOF
chmod +x "$BIN/git"
cat > "$BIN/script" <<EOF
#!/usr/bin/env bash
echo x >> "$DIR/launches"; echo "View: .../session_01ABCDEFGH?from=cli"
EOF
chmod +x "$BIN/script"
events provision failed internal; rm -f "$DIR/launches" "$CLOUD_VERIFY_DIR/AA-41.exit"
CLOUD_VERIFY_START_RETRIES=2 "$CV" watch AA-41 task/AA-41 >/dev/null 2>&1
check "retries exhausted -> .exit=99"  "$(cat "$CLOUD_VERIFY_DIR/AA-41.exit" 2>/dev/null)" 99
check "  ...launched 1 + 2 retries"    "$(wc -l < "$DIR/launches" 2>/dev/null | tr -d ' ')" 3
check "  ...each dead session deleted" "$(grep -c '^DELETE session_01ABCDEFGH$' "$DIR/session.calls" 2>/dev/null)" 2
rm -f "$CLOUD_VERIFY_DIR"/AA-41.* "$DIR/launches"

echo "a full account queues a launch, and never fails it:"
# Refused five times, more than START_RETRIES, then its sandbox comes up.
cat > "$BIN/session" <<EOF
#!/usr/bin/env bash
echo "\$1 \$2" >> "$DIR/session.calls"
[ "\$1" = EVENTS ] || exit 0
if [ "\$(wc -l < "$DIR/launches")" -le 5 ]; then step=provision status=failed; else step=start_cc status=completed; fi
echo '{"data":[{"type":"env_manager_log","data":{"extra":{"step_id":"'\$step'","step_status":"'\$status'","provision_error_category":"rate_limited"}}}]}'
EOF
rm -f "$DIR/launches" "$DIR/session.calls"
CLOUD_VERIFY_START_RETRIES=2 CLOUD_VERIFY_POLL=0 CLOUD_VERIFY_MAX_POLLS=2 "$CV" watch AA-44 task/AA-44 >/dev/null 2>&1
check "refusals do not use up the retries" "$(wc -l < "$DIR/launches" | tr -d ' ')" 6
check "  ...and the session that came up is watched" "$([ -f "$CLOUD_VERIFY_DIR/AA-44.cloud.started" ] && echo yes || echo no)" yes
check "  ...each refused session deleted" "$(grep -c '^DELETE session_01ABCDEFGH$' "$DIR/session.calls")" 5
live() { printf '#!/usr/bin/env bash\n[ "$1" = LIVE ] && cat %s\nexit 0\n' "$DIR/live" > "$BIN/session"; chmod +x "$BIN/session"; echo "$1" > "$DIR/live"; }
live 28; rm -f "$DIR/launches"
"$CV" launch AA-45 task/AA-45 >/dev/null 2>&1 & waiter=$!
sleep 1; check "28 connected -> the launch waits" "$([ -f "$DIR/launches" ] && echo launched || echo waiting)" waiting
echo 27 > "$DIR/live"; wait "$waiter"
check "  ...and goes when one ends" "$(wc -l < "$DIR/launches" 2>/dev/null | tr -d ' ')" 1
live "{}"; rm -f "$DIR/launches"
timeout 10 "$CV" launch AA-45 task/AA-45 >/dev/null 2>&1
check "an unreadable count does not stop the lane" "$(wc -l < "$DIR/launches" 2>/dev/null | tr -d ' ')" 1
rm -f "$CLOUD_VERIFY_DIR"/AA-4[45].* "$DIR/launches"
export CLOUD_SESSION="$BIN/session-default"; rm -f "$BIN/session"

echo "a session that stopped on a usage limit:"
limited_session() {  # status_bucket
  cat > "$BIN/session" <<EOF
#!/usr/bin/env bash
case "\$1" in
  GET)    echo '{"status_bucket":"$1"}' ;;
  EVENTS) echo '{"data":[{"type":"env_manager_log","data":{"extra":{"step_id":"start_cc","step_status":"completed"}}},{"type":"result","data":{"api_error":"usage_limit_reached","rate_limit_info":{"status":"rejected","resetsAt":4102444800}}}]}' ;;
esac
EOF
  chmod +x "$BIN/session"; export CLOUD_SESSION="$BIN/session"; rm -f "$DIR/gate.log"
}
seed_state AA-44 "refs/heads/cloud-verify/AA-44/bbb222" "$NOW"; echo session_z > "$CLOUD_VERIFY_DIR/AA-44.cloud.session"
make_git ""
limited_session failed
"$CV" poll AA-44 >/dev/null 2>&1;              check "stopped on the limit -> 93"         "$?" 93
check "  ...the gate is told the reset time" "$(cat "$DIR/gate.log" 2>/dev/null)" "limited 4102444800"
limited_session working
"$CV" poll AA-44 >/dev/null 2>&1;              check "a session still working -> 75"      "$?" 75
limited_session failed
"$CV" rewatch AA-44 >/dev/null 2>&1
check "a resumed watcher reports it as 99"   "$(cat "$CLOUD_VERIFY_DIR/AA-44.exit" 2>/dev/null)" 99

echo "a held launch waits, then offloads afresh:"
cat > "$BIN/git" <<'EOF'
#!/usr/bin/env bash
case "$1" in rev-parse) echo bbb222 ;; branch) echo task/AA-45 ;; merge-base) echo aaa111 ;; *) exit 0 ;; esac
EOF
chmod +x "$BIN/git"
cat > "$BIN/script" <<EOF
#!/usr/bin/env bash
echo x >> "$DIR/held-launches"; echo "View: .../session_01ABCDEFGH?from=cli"
EOF
cat > "$BIN/gate-held" <<EOF
#!/usr/bin/env bash
[ "\$1" = check ] || exit 0
echo "\$CLOUD_PACE_MODEL" >> "$DIR/gate.checks"
[ "\$(wc -l < "$DIR/gate.checks")" -le 2 ] && { echo "main is red"; exit 3; }
exit 0
EOF
printf '#!/usr/bin/env bash\necho "$*" >> "%s/held-detached"\n' "$DIR" > "$BIN/setsid"
printf '#!/usr/bin/env bash\nexit 1\n' > "$BIN/systemd-run"
chmod +x "$BIN/script" "$BIN/gate-held" "$BIN/setsid" "$BIN/systemd-run"
: > "$CLOUD_VERIFY_DIR/AA-45.cloud.wide"
CLOUD_VERIFY_GATE="$BIN/gate-held" CLOUD_VERIFY_HOLD_POLL=0 "$CV" watch AA-45 task/AA-45 V-45 >/dev/null 2>&1
for _ in $(seq 50); do [ -s "$DIR/held-detached" ] && break; sleep 0.1; done
check "no session is started on the stale head" "$([ -f "$DIR/held-launches" ] && echo yes || echo no)" no
check "a fresh watcher takes over"              "$(grep -c 'watch AA-45 task/AA-45 V-45' "$DIR/held-detached" 2>/dev/null)" 1
check "  ...in the same mode"                   "$([ -f "$CLOUD_VERIFY_DIR/AA-45.cloud.wide" ] && echo yes)" yes
check "no sentinel is written"                  "$([ -f "$CLOUD_VERIFY_DIR/AA-45.exit" ] && echo yes || echo no)" no
check "the log says why it waited, once"        "$(grep -c '^held: main is red$' "$CLOUD_VERIFY_DIR/AA-45.cloud.log")" 1
check "the gate is told a verify's model"       "$(sort -u "$DIR/gate.checks")" claude-sonnet-5-6
rm -f "$DIR/gate.checks" "$DIR/held-detached" "$CLOUD_VERIFY_DIR/AA-45.cloud.wide"; : > "$CLOUD_VERIFY_DIR/AA-45.cloud.resolve"
CLOUD_VERIFY_RESOLVE_MODEL=claude-opus-5-6 CLOUD_VERIFY_GATE="$BIN/gate-held" CLOUD_VERIFY_HOLD_POLL=0 "$CV" watch AA-45 task/AA-45 V-45 >/dev/null 2>&1
check "  ...and a resolve's, when it differs"                    "$(sort -u "$DIR/gate.checks")" claude-opus-5-6
rm -f "$BIN/setsid" "$BIN/systemd-run" "$BIN/session"
export CLOUD_SESSION="$BIN/session-default"

echo "INCONCLUSIVE verdict:"
seed_state AA-1 "$REF" "$NOW"; make_git "$REF"
verdict INCONCLUSIVE; "$CV" poll AA-1 >/dev/null 2>&1; check "INCONCLUSIVE -> 99" "$?" 99

echo "launch spacing:"
cat > "$BIN/git" <<'EOF'
#!/usr/bin/env bash
case "$1" in rev-parse) echo bbb222 ;; *) exit 0 ;; esac
EOF
chmod +x "$BIN/git"
cat > "$BIN/script" <<'EOF'
#!/usr/bin/env bash
echo "View: .../session_01ABCDEFGH?from=cli"
EOF
chmod +x "$BIN/script"
date +%s > "$CLOUD_VERIFY_DIR/.last-launch"
t0="$(date +%s)"; CLOUD_VERIFY_LAUNCH_SPACING=2 "$CV" launch AA-42 task/AA-42 >/dev/null 2>&1
check "a launch right after another waits out the spacing" "$([ $(( $(date +%s) - t0 )) -ge 1 ] && echo waited || echo immediate)" waited
rm -f "$CLOUD_VERIFY_DIR"/AA-42.*

echo "launch order:"
cat > "$BIN/script" <<EOF
#!/usr/bin/env bash
grep -oE 'AA-5[0-9]' <<< "\$*" | head -1 >> "$DIR/order"; echo "View: .../session_01ABCDEFGH?from=cli"
EOF
chmod +x "$BIN/script"
Q="$CLOUD_VERIFY_DIR/.launch-queue"
queued() { local i; for i in $(seq 600); do [ "$(ls "$Q" | wc -l)" -ge "$1" ] && return; sleep 0.1; done; }
mkdir -p "$Q"; : > "$Q/0-1.dead"
echo 1 > "$CLOUD_VERIFY_DIR/AA-53.freshness"; : > "$CLOUD_VERIFY_DIR/AA-54.cloud.main-repair"
( exec 9>"$CLOUD_VERIFY_DIR/.launch.lock"; flock 9; : > "$DIR/held"; while [ ! -e "$DIR/go" ]; do sleep 0.1; done ) &
while [ ! -e "$DIR/held" ]; do sleep 0.1; done
# AA-51 is next and already at the lock; the rest arrive while it waits there.
# Spaced, because a launch leaves the line before it starts its session: unspaced, the
# next one can start first.
n=1
for t in 51 52 53 54 55; do
  CLOUD_VERIFY_LAUNCH_SPACING=3 CLOUD_VERIFY_QUEUE_POLL=0.1 "$CV" launch AA-$t task/AA-$t >/dev/null 2>&1 &
  queued $n; n=$((n + 1)); sleep 0.2
done
: > "$DIR/go"; wait
check "re-checks and main-repairs go before first builds, oldest first" "$(tr '\n' ' ' < "$DIR/order")" "AA-51 AA-53 AA-54 AA-52 AA-55 "
check "no ticket is left behind, a dead watcher's included" "$(ls -A "$Q" | wc -l | tr -d ' ')" 0
rm -f "$CLOUD_VERIFY_DIR"/AA-5[0-9].*
# A re-check that arrives while the account is full passes the first build waiting there.
live 28; export CLOUD_SESSION="$BIN/session"; rm -f "$DIR/order"
echo 1 > "$CLOUD_VERIFY_DIR/AA-57.freshness"
for t in 56 57; do
  CLOUD_VERIFY_LAUNCH_SPACING=3 CLOUD_VERIFY_QUEUE_POLL=0.1 "$CV" launch AA-$t task/AA-$t >/dev/null 2>&1 &
  queued $((t - 55)); sleep 0.3
done
echo 27 > "$DIR/live"; wait
check "a re-check goes ahead of a first build waiting for a container" "$(tr '\n' ' ' < "$DIR/order")" "AA-57 AA-56 "
export CLOUD_SESSION="$BIN/session-default"; rm -f "$BIN/session" "$CLOUD_VERIFY_DIR"/AA-5[0-9].*

echo "the prompt says how to wait:"
cat > "$BIN/script" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$2" > "$DIR/launch.cmd"; echo "View: .../session_01ABCDEFGH?from=cli"
EOF
chmod +x "$BIN/script"
"$CV" launch AA-43 task/AA-43 >/dev/null 2>&1
check "prompt sets the maximum background timeout" "$(grep -c 'timeout: 7200000' "$DIR/launch.cmd")" 1
check "prompt offers INCONCLUSIVE"                 "$(grep -c 'PASS | FAIL | SUPERSEDED | INCONCLUSIVE' "$DIR/launch.cmd")" 1
# The lib test rustc outgrew the VM's memory: without this step every verify
# came back INCONCLUSIVE at cargo test --lib and fell through to the local queue.
check "prompt adds swap before the gates"          "$(grep -c 'swapon /swapfile-verify' "$DIR/launch.cmd")" 1
check "prompt reads a signal 9 kill as not judged" "$(grep -c 'killed by signal 9 with no compiler error judged' "$DIR/launch.cmd")" 1
# A resolve verify starts on a branch that predates main, setup hook included, so
# only a re-run after the rebase puts Python at the pins the guards need.
check "prompt re-runs the setup hook before the guards" \
  "$(grep -c 'GUARDS FIRST.*session-start\.sh.*bash scripts/verify\.sh.*Gate commands' "$DIR/launch.cmd")" 1
rm -f "$CLOUD_VERIFY_DIR"/AA-43.*

printf '\n%s passed, %s failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
