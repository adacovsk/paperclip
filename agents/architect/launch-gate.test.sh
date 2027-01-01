#!/usr/bin/env bash
# Unit test for launch-gate.sh: real git, a file for the usage meter, no session.
# Run: bash agents/architect/launch-gate.test.sh
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
D="$(mktemp -d)"; trap 'rm -rf "${D:?}"' EXIT
export CLOUD_PACE_USAGE_FILE="$D/usage.json" LAUNCH_GATE_FETCH_EVERY=0
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
PASS=0; FAIL=0; NOW="$(date +%s)"; CASE=0
check() { if [ "$2" = "$3" ]; then PASS=$((PASS+1)); echo "  ok   $1"; else FAIL=$((FAIL+1)); echo "  FAIL $1 (expected $3, got $2)"; fi; }
gate() { OUT="$("$HERE/launch-gate.sh" "$@")"; RC=$?; }
at() { local t="$1"; shift; OUT="$(LAUNCH_GATE_NOW="$t" "$HERE/launch-gate.sh" "$@")"; RC=$?; }
week() { printf '{"seven_day":{"utilization":%s,"resets_at":"%s"}}' "$1" "$(date -u -d "@$((NOW + 259200))" +%Y-%m-%dT%H:%M:%S+00:00)" > "$D/usage.json"; }
git init -q --bare -b main "$D/o.git"; git clone -q "$D/o.git" "$D/w" 2>/dev/null; cd "$D/w" || exit 1
git checkout -q -b main 2>/dev/null
main_moves() { mkdir -p "$(dirname "$1")"; echo "$RANDOM$RANDOM" >> "$1"; git add -A; git commit -q -m "$1"; git push -q origin main 2>/dev/null; git rev-parse HEAD; }
red() { printf '%s\n%s\n' "$2" "$1" > "$S/$1.base-red"; }
unmark() { rm -f "${S:?}"/*.base-red; }
reset() { CASE=$((CASE+1)); S="$D/state$CASE"; export CLOUD_VERIFY_DIR="$S"; mkdir -p "$S"; week 40; }
A="$(main_moves a.rs)"

echo "usage limit:"
reset; gate check T-1;                         check "under the ceiling -> launch" "$RC" 0
week 100; gate check T-1;                      check "limit reached -> hold" "$RC" 3
gate check op-x;                               check "  ...for an operator branch too" "$RC" 3
at $((NOW + 259201)) check T-1;                check "after the reset -> launch" "$RC" 0
echo junk > "$D/usage.json"; gate check T-1;   check "an unreadable meter alone does not hold" "$RC" 0
gate limited $((NOW + 200000)); gate check T-1; check "  ...a session stopped on the limit does" "$RC" 3
week 40; gate check T-1;                       check "a meter reading as old as the stop does not free it" "$RC" 3
touch -d '-20 minutes' "$S/.usage-limit"; gate check T-1; check "a weekly limit reset early -> launch" "$RC" 0
gate limited $((NOW + 3600)); touch -d '-20 minutes' "$S/.usage-limit"; gate check T-1
check "a session limit is waited out" "$RC" 3
at $((NOW + 3601)) check T-1;                  check "  ...until its reset" "$RC" 0

# A family's own weekly limit, beside the shared one: <shared %> <family> <family %>
own() { printf '{"seven_day":{"utilization":%s,"resets_at":"%s"},"seven_day_%s":{"utilization":%s,"resets_at":"%s"}}' \
  "$1" "$(date -u -d "@$((NOW + 100000))" +%Y-%m-%dT%H:%M:%S+00:00)" "$2" "$3" "$(date -u -d "@$((NOW + 200000))" +%Y-%m-%dT%H:%M:%S+00:00)" > "$D/usage.json"; }
export CLOUD_PACE_MODEL=claude-sonnet-5-6
reset; own 40 sonnet 60; gate check T-1;       check "the model's own limit has room -> launch" "$RC" 0
own 40 sonnet 100; gate check T-1;             check "the model's own limit reached -> hold" "$RC" 3
at $((NOW + 200001)) check T-1;                check "  ...until its reset" "$RC" 0
own 100 sonnet 100; at $((NOW + 100001)) check T-1; check "both reached -> the later reset" "$RC" 3
own 40 opus 100; gate check T-1;               check "another model's limit does not hold" "$RC" 0
CLOUD_PACE_MODEL=claude-opus-5-6 gate check T-1; check "  ...but holds that model" "$RC" 3
printf '{"seven_day":{"utilization":40,"resets_at":null},"seven_day_sonnet":null}' > "$D/usage.json"
gate check T-1;                                check "no limit of its own -> the shared one decides" "$RC" 0
own 40 sonnet 100; check "the shared 1 or 0 does not read it" "$(python3 "$HERE/cloud-pace.py" 2>/dev/null)" 1
unset CLOUD_PACE_MODEL

echo "red main:"
reset; red T-1 "$A"; gate check T-9;           check "one marker is not a red main" "$RC" 0
red T-2 "$A"; gate check T-9;                  check "two markers hold the lane" "$RC" 3
gate check op-x;                               check "an operator branch goes" "$RC" 0
: > "$S/T-7.cloud.main-repair"; gate check T-7; check "a main-repair goes" "$RC" 0
unmark; gate check T-9;                        check "deleted markers do not make main green" "$RC" 3
main_moves docs/r.md >/dev/null; gate check T-9; check "a docs merge starts no probe" "$RC" 3
B="$(main_moves b.rs)"; gate check T-9;        check "a code merge sends one probe" "$RC" 0
gate check T-9;                                check "the probe may ask again" "$RC" 0
gate check T-10;                               check "nothing goes beside it" "$RC" 3
case "$OUT" in *T-9*) r=yes ;; *) r=no ;; esac; check "  ...and the reason names it" "$r" yes
red T-9 "$B"; gate check T-10;                 check "the probe failed on main -> still held" "$RC" 3
C="$(main_moves c.rs)"; gate check T-10;       check "main moved again -> next probe" "$RC" 0

echo "green again:"
reset; red T-1 "$B"; red T-2 "$B"; gate check T-9; gate check T-10
gate passed T-3 "$A"; gate check T-10;         check "a pass on an older base proves nothing" "$RC" 3
gate passed op-x "$C"; gate check T-10;        check "an operator branch's pass proves nothing" "$RC" 3
gate passed T-9 "$C"; gate check T-10;         check "a pass on the new main releases the lane" "$RC" 0
gate check T-11;                               check "  ...for every task, with old markers left" "$RC" 0
reset; red op-group-1 "$B"; red op-group-2 "$B"; gate check op-group-3
check "a group is held, and sent as the probe, like a task" "$RC" 0
gate check op-group-2;                         check "  ...one at a time" "$RC" 3
gate passed op-group-3 "$C"; gate check T-10;  check "  ...and its pass releases the lane" "$RC" 0
red T-1 "$B"; red T-2 "$B"
touch -d '+1 minute' "$S/T-1.base-red" "$S/T-2.base-red"; gate check T-11
check "markers written after the pass count again" "$([ -f "$S/.main-red" ] && echo red)" red

echo "never stuck:"
reset; red T-1 "$C"; red T-2 "$C"; gate check T-9; check "held while main stands still" "$RC" 3
at $((NOW + 21700)) check T-9;                 check "a probe goes after the longest wait" "$RC" 0
at $((NOW + 22200)) check T-10;                check "a new probe has time to start its watcher" "$RC" 3
echo $$ > "$S/T-9.pid"
at $((NOW + 22400)) check T-10;                check "a watched probe keeps the slot" "$RC" 3
echo 999999999 > "$S/T-9.pid"; cp "$S/.main-probe" "$D/probe"
at $((NOW + 22400)) check T-10;                check "a probe nothing is watching frees it" "$RC" 0
cp "$D/probe" "$S/.main-probe"; echo $$ > "$S/T-9.pid"
echo 1 > "$S/T-9.exit"; touch -d "@$((NOW + 25000))" "$S/T-9.exit"
at $((NOW + 25100)) check T-10;                check "its result waits for the Architect to judge it" "$RC" 3
at $((NOW + 27000)) check T-10;                check "a probe red on its own errors frees the slot" "$RC" 0
at $((NOW + 27000 + 14401)) check T-11;        check "a dead probe frees the slot" "$RC" 0

echo "refresh:"
reset; red T-1 "$C"; red T-2 "$C"; gate refresh; unmark; gate check T-9
check "a red main is recorded before a requeue deletes its markers" "$RC" 3

printf '\n%s passed, %s failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
