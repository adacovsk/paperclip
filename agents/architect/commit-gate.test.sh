#!/usr/bin/env bash
# Tests the two cloud runs that build nothing: `cloud-verify.sh gate`, which checks one
# commit for a script about to merge it, and the checks-only verify of a `data-only` task.
# Real git against a bare origin; `claude` is stubbed by a VM that publishes what $VM says.
#
# What matters is the no: a run that fails, never reports, reports on another commit or
# hands back commits must never read as green.
#
# Run: bash agents/architect/commit-gate.test.sh
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
CV="$HERE/cloud-verify.sh"
DIR="$(mktemp -d)"; BIN="$DIR/bin"; mkdir -p "$BIN"
trap 'rm -rf "$DIR"' EXIT
export XDG_CACHE_HOME="$DIR/cache"; S="$XDG_CACHE_HOME/paperclip-verify"; mkdir -p "$S"
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
export REMOTE="$DIR/remote.git" VMDIR="$DIR/vm" PAPERCLIP_PROJECT="$DIR/proj"
export PATH="$BIN:$PATH" ARCHITECT_CLOUD_LANE=1
export CLOUD_VERIFY_LAUNCH_SPACING=0 CLOUD_VERIFY_START_BACKOFF=0 CLOUD_VERIFY_SLOT_POLL=0.1 CLOUD_VERIFY_POLL=0.1 CLOUD_VERIFY_QUEUE_POLL=0.1
unset PAPERCLIP_API_URL
PASS=0; FAIL=0
check() { if [ "$2" = "$3" ]; then PASS=$((PASS+1)); printf '  ok   %s\n' "$1"
          else FAIL=$((FAIL+1)); printf '  FAIL %s (expected %s, got %s)\n' "$1" "$3" "$2"; fi; }

stub() { cat > "$BIN/$1"; chmod +x "$BIN/$1"; }
stub systemd-run <<< $'#!/usr/bin/env bash\nexit 1'
stub gate-open <<< $'#!/usr/bin/env bash\necho "$*" >> "$XDG_CACHE_HOME/gate.calls"'
stub session <<< $'#!/usr/bin/env bash\necho "$*" >> "$XDG_CACHE_HOME/session.calls"; [ "$1" = LIVE ] && echo 0 || echo "{}"'
stub draft <<< $'#!/usr/bin/env bash\n:'
stub script <<< $'#!/usr/bin/env bash\nbash -c "$2"'
export CLOUD_VERIFY_GATE="$BIN/gate-open" CLOUD_SESSION="$BIN/session" CLOUD_VERIFY_OPEN_DRAFT="$BIN/draft"
# The VM: reads the ref and the head out of its prompt, commits what $VM/work does, and
# publishes $VM/verdict (an envsubst-free template: @HEAD@) as an empty commit.
stub claude <<'EOF'
#!/usr/bin/env bash
prompt="${!#}"; printf '%s\n' "$prompt" > "$VMDIR/prompt"; echo x >> "$VMDIR/launches"
ref="$(grep -oE 'refs/heads/cloud-verify/[^ .]+' <<< "$prompt" | head -1)"; head="${ref##*/}"
echo "View: .../session_01ABCDEFGH?from=cli"
[ -s "$VMDIR/verdict" ] || exit 0
c="$(mktemp -d)"; git clone -q "$REMOTE" "$c" 2>/dev/null; cd "$c"; git checkout -q --detach "$head" || exit 0
[ ! -s "$VMDIR/work" ] || . "$VMDIR/work"
sed "s/@HEAD@/$head/" "$VMDIR/verdict" > "$c.v"; git commit -q --allow-empty -F "$c.v"; git push -q origin "HEAD:$ref"; rm -rf "$c"
EOF
mkdir "$VMDIR"
vm() { : > "$VMDIR/launches"; printf '%s' "${2:-}" > "$VMDIR/work"; printf '%s' "${1:+$1$'\n'}" > "$VMDIR/verdict"; }
launches() { wc -l < "$VMDIR/launches" | tr -d ' '; }

git init -q --bare -b main "$REMOTE"; git clone -q "$REMOTE" "$PAPERCLIP_PROJECT" 2>/dev/null
cd "$PAPERCLIP_PROJECT"
mkdir -p src docs scripts assets/packs/core/data; echo 'fn a() { include_str!("../scripts/read.txt"); } // see docs/a.md' > src/a.rs
echo a > docs/a.md; echo r > scripts/read.txt; echo g > scripts/check_x.py; echo 2 > base.txt; echo '{}' > assets/packs/core/data/m.json
git add -A; git commit -q -m base; git push -q origin HEAD:main; BASE="$(git rev-parse HEAD)"
commit() { git checkout -q --detach "$BASE"; echo "$2" > "$1"; git add -A; git commit -q -m "$1 $2"; git rev-parse HEAD; }

echo "reads-cargo.sh:"
rc_of() { "$HERE/reads-cargo.sh" "$BASE" "$1"; echo $?; }
check "Rust" "$(rc_of "$(commit src/a.rs 'fn b() {}')")" 0
check "data the tests load" "$(rc_of "$(commit assets/packs/core/data/m.json '[]')")" 0
check "a script a test reads by path" "$(rc_of "$(commit scripts/read.txt s)")" 0
check "a script nothing in Rust reads" "$(rc_of "$(commit scripts/check_x.py h)")" 1
check "a document a comment mentions" "$(rc_of "$(commit docs/a.md b)")" 1
check "an unknown commit builds" "$(rc_of 1234567)" 0
check "no diff builds" "$(rc_of "$BASE")" 0

# gate <key> <sha> [kind] [keep]; waits for an answer first when one is being made.
GOUT=""
gate() { GOUT="$("$CV" gate "$@" 2>&1)"; echo $? > "$DIR/rc"; }
rc() { cat "$DIR/rc"; }
settle() { local n=0; while [ ! -f "$S/$1.exit" ] && [ $n -lt 200 ]; do sleep 0.1; n=$((n+1)); done; sleep 0.2; }
V_OK=$'CLOUD-VERIFY-V2\nlaunched: @HEAD@\nresult: PASS\nguards: 0\ncmd: PYTHONPATH=scripts bash scripts/verify.sh = 0\n--- errors ---'
V_RED=$'CLOUD-VERIFY-V2\nlaunched: @HEAD@\nresult: FAIL\nguards: 1\ncmd: PYTHONPATH=scripts bash scripts/verify.sh = 1\n--- errors ---\nguard x: bad row'

echo "a commit gate:"
A="$(commit docs/a.md one)"
vm "$V_OK"; gate gate-AA-1 "$A"
check "the first call sends it out" "$(rc)" 3
settle gate-AA-1; gate gate-AA-1 "$A"
check "green" "$(rc)" 0
check "  the commit to merge comes last" "$(tail -1 <<< "$GOUT")" "$A"
check "  one session" "$(launches)" 1
check "  its commit is off origin again" "$(git ls-remote origin 'refs/heads/cloud-verify/*' | wc -l | tr -d ' ')" 0
check "  no cargo in the prompt" "$(grep -c 'Do not run cargo' "$VMDIR/prompt")" 1
check "  it did not wait for a green main" "$(grep -c 'check gate-AA-1' "$XDG_CACHE_HOME/gate.calls")" 1
check "  and says nothing about main" "$(grep -c '^passed' "$XDG_CACHE_HOME/gate.calls")" 0
B="$(commit docs/a.md two)"; vm "$V_RED"; gate gate-AA-1 "$B"
check "a new head is not the old answer" "$(rc)" 3
settle gate-AA-1; gate gate-AA-1 "$B"
check "red" "$(rc)" 1
check "  and why" "$(grep -c 'bad row' <<< "$GOUT")" 1
"$CV" gate-drop gate-AA-1
check "dropped" "$(ls "$S" | grep -c '^gate-AA-1\.')" 0

echo "what is not an answer is not green:"
bad() { # name verdict [work]
  "$CV" gate-drop gate-AA-2; vm "$2" "${3:-}"; gate gate-AA-2 "$A"; settle gate-AA-2
  GATE_TRIES=1 gate gate-AA-2 "$A"; check "$1" "$(rc)" 4
}
bad "a PASS without verify.sh" $'launched: @HEAD@\nresult: PASS\nguards: 0'
bad "a PASS on another commit" "${V_OK/@HEAD@/$B}"
bad "a PASS with commits of its own" "$V_OK" 'echo x > docs/x.md; git add -A; git commit -q -m x'
bad "INCONCLUSIVE" $'launched: @HEAD@\nresult: INCONCLUSIVE'
"$CV" gate-drop gate-AA-2; vm ""; CLOUD_GATE_DEADLINE=0 gate gate-AA-2 "$A"; settle gate-AA-2
check "a session that never reports" "$(cat "$S/gate-AA-2.exit")" 99
vm "$V_OK"; gate gate-AA-2 "$A"; check "  is sent out again" "$(rc) $(launches)" "3 $(launches)"
settle gate-AA-2; gate gate-AA-2 "$A"; check "  and can still pass" "$(rc)" 0
ARCHITECT_CLOUD_LANE=0 gate gate-AA-2 "$A"; check "the lane off" "$(rc)" 4
git remote set-url origin "$DIR/gone"; gate gate-AA-3 "$A"; git remote set-url origin "$REMOTE"
check "origin unreachable" "$(rc)" 4
gate AA-3 "$A"; check "a task's own key is refused" "$(rc)" 4

echo "a watcher that died:"
"$CV" gate-drop gate-AA-2; vm ""; gate gate-AA-2 "$A"; sleep 1
kill "$(cat "$S/gate-AA-2.pid")"; sleep 0.2
gate gate-AA-2 "$A"; check "just sent: nothing starts twice" "$(rc) $(launches)" "3 1"
touch -d '-5 min' "$S/gate-AA-2.gate-commit"
c="$(mktemp -d)"; git clone -q "$REMOTE" "$c" 2>/dev/null; ( cd "$c"; git checkout -q --detach "$A"; git commit -q --allow-empty -m "${V_OK/@HEAD@/$A}"; git push -q origin "HEAD:$(cat "$S/gate-AA-2.cloud.ref")" )
gate gate-AA-2 "$A"; settle gate-AA-2; gate gate-AA-2 "$A"
check "its session's verdict is still read" "$(rc) $(launches)" "0 1"

echo "the guards gate:"
g() { "$CV" gate-drop gate-roadmap; vm "$1" "${2:-}"; gate gate-roadmap "$A" guards base.txt; settle gate-roadmap; GATE_TRIES=1 gate gate-roadmap "$A" guards base.txt; }
H=$'launched: @HEAD@\n'
g "$H"$'result: PASS\nguards: 0'; check "green" "$(rc) $(tail -1 <<< "$GOUT")" "0 $A"
check "  asked for the guards" "$(grep -c 'run_guards.py --base-sha' "$VMDIR/prompt" | sed 's/^[1-9].*/some/')" some
check "  on the base named" "$(grep -c "BASE=$BASE" "$VMDIR/prompt")" 1
g "$H"$'result: FAIL\nguards: 1\nfailed: check_a\nfailed: check_b\nfailed-on-base: check_a'
check "a failure of its own" "$(rc)" 1; check "  names only that one" "$(tail -1 <<< "$GOUT" | tr -s ' ')" "failed: check_b "
g "$H"$'result: FAIL\nguards: 1\nfailed: check_a\nfailed-on-base: check_a'
check "only what main fails too" "$(rc)" 0; check "  and says so" "$(grep -c 'main already fails check_a' <<< "$GOUT")" 1
g "$H"$'result: FAIL\nguards: 1'; check "guards that did not run" "$(rc)" 4
g "$H"$'result: PASS\nguards: 0' 'echo 1 > base.txt; git commit -q -am lower'
check "the one file it may rewrite" "$(rc)" 0
check "  comes back on top of the commit" "$(git diff --name-only "$A" "$(tail -1 <<< "$GOUT")")" base.txt
g "$H"$'result: PASS\nguards: 0' 'echo 1 > base.txt; echo z > docs/a.md; git commit -q -am lower'
check "any other file is refused" "$(rc)" 4

echo "a data-only task:"
mkdir -p "$PAPERCLIP_PROJECT/.paperclip/worktrees"
task() { # id file text
  git worktree add -q -B "task/$1" "$PAPERCLIP_PROJECT/.paperclip/worktrees/$1" "$BASE"
  ( cd "$PAPERCLIP_PROJECT/.paperclip/worktrees/$1"; echo "$3" > "$2"; git add -A; git commit -q -m "$1" ); : > "$S/$1.no-cargo"
}
off() { ( cd "$PAPERCLIP_PROJECT/.paperclip/worktrees/$1"; shift; env "$@" ) > "$DIR/off" 2>&1; }
build() { grep -c 'cargo clippy --all-targets' "$VMDIR/prompt" | sed 's/^[1-9].*/build/; s/^0/checks/'; }
W="$PAPERCLIP_PROJECT/.paperclip/worktrees"
task AA-10 docs/a.md x; vm "$V_RED"
off AA-10 "$CV" offload AA-10 task/AA-10; settle AA-10
check "gets the checks and no build" "$(build)" checks
check "  red is red" "$(cat "$S/AA-10.exit")" 1
vm "$V_OK" 'echo fixed > docs/a.md; git commit -q -am "fix: a"'; off AA-10 "$CV" offload AA-10 task/AA-10; settle AA-10
check "a retry gets the same" "$(build) $(cat "$S/AA-10.exit")" "checks 0"
check "  the VM's fix is taken" "$(cat "$W/AA-10/docs/a.md")" fixed
check "  and main is not called green" "$(grep -c '^passed' "$XDG_CACHE_HOME/gate.calls")" 0
vm $'launched: @HEAD@\nresult: PASS\nguards: 0'; off AA-10 "$CV" offload AA-10 task/AA-10; settle AA-10
check "a PASS without verify.sh is refused" "$(cat "$S/AA-10.exit")" 95
vm "$V_OK"; off AA-10 CLOUD_VERIFY_GATE_ONLY=1 "$CV" offload AA-10 task/AA-10; settle AA-10
check "a landing gate is still a landing gate" "$(grep -c '^Run the landing gate' "$VMDIR/prompt") $(cat "$S/AA-10.exit")" "1 0"
( cd "$W/AA-10"; echo 'fn c() {}' > src/a.rs; git commit -q -am rust )
off AA-10 "$CV" offload AA-10 task/AA-10; settle AA-10
check "a rework that adds Rust gets the whole build" "$(build)" build
check "  and no mark of a run without one" "$(ls "$S" | grep -c 'AA-10.cloud.nocargo')" 0
task AA-11 docs/a.md y; rm "$S/AA-11.no-cargo"; off AA-11 "$CV" offload AA-11 task/AA-11; settle AA-11
check "a task filed as a build keeps its build" "$(build)" build
task AA-12 docs/a.md z; off AA-12 CLOUD_VERIFY_MAIN_REPAIR=1 "$CV" offload AA-12 task/AA-12; settle AA-12
check "and so does a main-repair" "$(build)" build
( cd "$DIR"; git clone -q "$REMOTE" op; cd op; echo theirs > docs/a.md; git commit -q -am theirs; git push -q origin HEAD:main )
task AA-13 docs/a.md mine; vm ""; CLOUD_VERIFY_MAX_POLLS=1 off AA-13 "$CV" offload AA-13 task/AA-13; settle AA-13
check "a conflict is resolved without a build" "$(build) $(grep -c 'CONFLICTS WITH CURRENT main' "$VMDIR/prompt")" "checks 1"

echo; echo "$PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
