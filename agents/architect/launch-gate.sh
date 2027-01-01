#!/usr/bin/env bash
# Whether a cloud verify may start now, or must wait because it cannot pass.
#
# Two states make every verify a waste of the weekly quota: the quota is spent
# (the session starts, prints the limit message and stops), or `main` is red (the
# build fails on breakage the task did not cause). Nothing used to look for either
# before a launch, so the lane kept sending verifies out to fail on the same tests
# of `main`, and kept starting them after the limit was reached.
#
# A HOLD IS NOT A REFUSAL. The watcher waits here and then offloads afresh, so
# nothing is escalated, no model is woken, and nothing builds on this machine.
#
# WHAT MAKES MAIN RED: base-red markers from LAUNCH_GATE_RED_MIN distinct tasks
# (the agreement that also files a main-repair; one marker can be a misdiagnosis).
# While `.main-red` stands, the Dispatcher files the repair on one probe's marker:
# only one verify is out at a time, so a second on the same `main` would never come.
# The state is then kept in `.main-red`, not re-counted: a requeue deletes the
# markers of every verify it re-dispatches, and a count would read the moment
# they all go out again as `main` being fixed.
#
# WHAT MAKES IT GREEN: a verify that passed on a base holding the red commit.
# While `main` is red one held verify at a time goes out as the probe, and only
# once `main` has moved in something cargo or the guards read. A probe that fails on
# `main` again keeps the hold; one that says nothing about `main` (its own errors,
# a dead session) frees the slot for the next. After PROBE_MAX_WAIT a probe goes
# even if `main` stood still, so two wrong markers cannot stop the lane for good.
#
# NEVER HELD FOR A RED MAIN: a main-repair, which is the way out of it, an
# `op-*` branch, which the operator started by hand, and a run with no cargo in it
# (a commit gate, `gate-*`, or a task whose diff holds nothing cargo reads), which a
# broken build cannot fail. Their passes prove nothing about `main` either, since they
# may carry the fix or built nothing. The usage limit holds them all.
# A group (`op-group-<n>`, group_prs.py) is neither: it is ordinary PRs built
# together, and when every PR waits in one, only a group can show `main` is fixed.
#
# Usage:  launch-gate.sh check <task>           0 launch now; 3 hold, reason on stdout
#         launch-gate.sh passed <task> <base>   a verify of <task> passed on <base>
#         launch-gate.sh limited <epoch>        a session stopped on a usage limit until then
#         launch-gate.sh refresh                record a red main; run before markers are deleted
#         Run from any checkout that has `origin/main`. Any exit but 3 means launch:
#         a broken gate costs what having none did, never a stopped lane.
# State:  .usage-limit, .main-red (sha), .main-green (sha),
#         .main-probe (task, main sha, epoch, out|red) in the verify cache.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
S="${CLOUD_VERIFY_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/paperclip-verify}"
RED_MIN="${LAUNCH_GATE_RED_MIN:-2}"
PROBE_MAX_WAIT="${LAUNCH_GATE_PROBE_MAX_WAIT:-21600}"
# Longer than the watcher's own deadline: past it the probe's watcher is dead.
PROBE_DEADLINE="${LAUNCH_GATE_PROBE_DEADLINE:-14400}"
# The Architect reads a red result and only then writes the marker that says whose it is.
JUDGE_GRACE="${LAUNCH_GATE_JUDGE_GRACE:-1800}"
# A probe's watcher records its pid within seconds of the check that sent it out. Past
# this long with no live one, nothing will ever report: the check was run by hand, for a
# task that may not exist, or the watcher was killed.
WATCHER_GRACE="${LAUNCH_GATE_WATCHER_GRACE:-600}"
FETCH_EVERY="${LAUNCH_GATE_FETCH_EVERY:-240}"
now="${LAUNCH_GATE_NOW:-$(date +%s)}"

. "$HERE/branch-of.sh"
hold() { echo "$*"; exit 3; }
mtime() { stat -c %Y "$1" 2>/dev/null || echo 0; }
contains() { [ "$1" = "$2" ] || git merge-base --is-ancestor "$1" "$2" 2>/dev/null; }  # <sha> <later sha>
when() { date -d "@$1" '+%a %H:%M'; }

# Whether a watcher is alive to report on <task>.
watched() { local pid; pid="$(cat "$S/$1.pid" 2>/dev/null)"; [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; }

# Exempt from the red-main hold, and no evidence about main when they pass.
own_errand() {
  case "$1" in gate-*) return 0 ;; op-*) is_group "$1" || return 0 ;; esac
  [ -f "$S/$1.cloud.main-repair" ] || [ -f "$S/$1.cloud.nocargo" ]
}

# Whether main's move from $1 to $2 can change a build. A docs-only merge cannot,
# and the roadmap merges several times an hour. An unknown sha reads as a move.
moved() { [ "$1" != "$2" ] && ! git diff --quiet "$1" "$2" -- . ':(exclude)docs' ':(exclude,glob)**/*.md' 2>/dev/null; }

usage_hold() {
  local state until stamp=0 at
  # The one quota gate and its one ceiling. "unknown" does not hold: an unreadable
  # meter would otherwise stop the lane after a reset until something refreshed the
  # login. The stamp below is what covers a limit the meter did not show.
  state="$(python3 "$HERE/cloud-pace.py" --limit-state 2>/dev/null)"
  case "$state" in
    "closed "*) until="${state#closed }"
                [ "$until" -gt "$now" ] && hold "the weekly usage limit is reached; it resets $(when "$until")" ;;
  esac
  stamp="$(cat "$S/.usage-limit" 2>/dev/null || echo 0)"
  [ "$stamp" -gt "$now" ] 2>/dev/null || { rm -f "$S/.usage-limit"; return 0; }
  # The weekly limit can be reset early, and the meter says so once it is newer
  # than the stop. A stamp under five hours long may be the session limit, which
  # this meter does not gate on, so that one is waited out.
  at="$(mtime "$S/.usage-limit")"
  if [ "$state" = open ] && [ $((stamp - at)) -gt 18000 ] && [ $((now - at)) -gt 900 ]; then
    rm -f "$S/.usage-limit"; return 0
  fi
  hold "a session stopped on the usage limit; it resets $(when "$stamp")"
}

# Fold the base-red markers no green has answered into `.main-red`.
refresh_red() {
  local m sha newest="" n=0 green
  green="$(cat "$S/.main-green" 2>/dev/null)"
  for m in "$S"/*.base-red; do
    [ -f "$m" ] || continue
    sha="$(sed -n 1p "$m")"
    [[ "$sha" =~ ^[0-9a-f]{7,40}$ ]] || continue
    [ -n "$green" ] && [ "$(mtime "$m")" -le "$(mtime "$S/.main-green")" ] && contains "$sha" "$green" && continue
    n=$((n + 1))
    if [ -z "$newest" ] || contains "$newest" "$sha"; then newest="$sha"; fi
  done
  [ "$n" -ge "$RED_MIN" ] && [ ! -f "$S/.main-red" ] && printf '%s\n' "$newest" > "$S/.main-red"
  return 0
}

probe() { printf '%s %s %s out\n' "$1" "$2" "$now" > "$S/.main-probe"; exit 0; }

check() {
  local task="$1" red main p_task="" p_sha="" p_at=0 p_state="" from at
  mkdir -p "$S"
  usage_hold
  own_errand "$task" && exit 0
  exec 8>"$S/.launch-gate.lock"; flock 8 2>/dev/null || true
  refresh_red
  [ -f "$S/.main-red" ] || exit 0
  red="$(cat "$S/.main-red")"
  if [ $((now - $(mtime "$S/.main-fetched"))) -ge "$FETCH_EVERY" ]; then
    # Not on fd 8: a background gc that git starts would keep the lock.
    git fetch -q origin main 2>/dev/null 8>&- && touch "$S/.main-fetched"
  fi
  main="$(git rev-parse -q --verify origin/main)" || exit 0

  read -r p_task p_sha p_at p_state 2>/dev/null < "$S/.main-probe" || true
  if [ "$p_state" = out ]; then
    if [ -f "$S/$p_task.base-red" ] && [ "$(mtime "$S/$p_task.base-red")" -ge "$p_at" ]; then
      p_state=red; printf '%s %s %s red\n' "$p_task" "$p_sha" "$p_at" > "$S/.main-probe"
    elif [ $((now - p_at)) -gt "$PROBE_DEADLINE" ] \
      || { [ ! -f "$S/$p_task.exit" ] && [ $((now - p_at)) -gt "$WATCHER_GRACE" ] && ! watched "$p_task"; } \
      || { [ -f "$S/$p_task.exit" ] && [ $((now - $(mtime "$S/$p_task.exit"))) -gt "$JUDGE_GRACE" ]; }; then
      probe "$task" "$main"
    else
      [ "$p_task" = "$task" ] && exit 0
      hold "main is red since ${red:0:9}; $p_task is out checking whether ${p_sha:0:9} fixed it"
    fi
  fi
  from="${p_sha:-$red}"; at="$p_at"; [ "$at" -gt 0 ] || at="$(mtime "$S/.main-red")"
  if moved "$from" "$main" || [ $((now - at)) -gt "$PROBE_MAX_WAIT" ]; then probe "$task" "$main"; fi
  hold "main is red since ${red:0:9} and has not changed in code since ${from:0:9} failed"
}

passed() {
  local task="$1" base="$2" old
  own_errand "$task" && exit 0
  exec 8>"$S/.launch-gate.lock"; flock 8 2>/dev/null || true
  old="$(cat "$S/.main-green" 2>/dev/null)"
  if [ -z "$old" ] || contains "$old" "$base"; then printf '%s\n' "$base" > "$S/.main-green"; fi
  if [ -f "$S/.main-red" ] && contains "$(cat "$S/.main-red")" "$base"; then
    rm -f "$S/.main-red" "$S/.main-probe"
    echo "main is green at ${base:0:9}: held verifies may launch"
  fi
  exit 0
}

case "${1:-}" in
  check)   check "${2:?task id}" ;;
  passed)  passed "${2:?task id}" "${3:?base sha}" ;;
  refresh) mkdir -p "$S"; exec 8>"$S/.launch-gate.lock"; flock 8 2>/dev/null || true; refresh_red ;;
  limited) [[ "${2:-}" =~ ^[0-9]+$ ]] || exit 2; mkdir -p "$S"; printf '%s\n' "$2" > "$S/.usage-limit" ;;
  *) echo "usage: ${0##*/} check <task> | passed <task> <base> | limited <epoch> | refresh" >&2; exit 2 ;;
esac
