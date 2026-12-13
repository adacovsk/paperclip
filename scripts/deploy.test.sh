#!/usr/bin/env bash
# Tests for deploy.sh.  Run: scripts/deploy.test.sh
# Builds a throwaway origin and live checkout, and stubs pnpm, systemctl and
# curl so each case records what the script would have run.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
fail=0

setup() {
  rm -rf "$TMP/origin" "$TMP/live" "$TMP/bin" "$TMP/calls"
  mkdir -p "$TMP/bin"
  : > "$TMP/calls"
  printf '#!/bin/sh\necho "pnpm $*" >> "%s/calls"\n' "$TMP" > "$TMP/bin/pnpm"
  # systemctl fails when $TMP/systemctl-fails exists.
  printf '#!/bin/sh\necho "systemctl $*" >> "%s/calls"\n[ ! -f "%s/systemctl-fails" ]\n' "$TMP" "$TMP" > "$TMP/bin/systemctl"
  # live-runs and the drain answer with $TMP/running runs in flight; each drain
  # count drops one when $TMP/finishing exists (runs ending, none replacing them).
  # $TMP/nodrain is a server too old to drain. Health always answers.
  cat > "$TMP/bin/curl" <<STUB
#!/bin/sh
n=\$(cat "$TMP/running" 2>/dev/null || echo 0)
case "\$*" in
  *dispatch-drain*)
    [ -f "$TMP/nodrain" ] && exit 22
    case "\$*" in
      *"-X POST"*) echo "drain on \$*" >> "$TMP/calls" ;;
      *"-X DELETE"*) echo "drain off" >> "$TMP/calls" ;;
      *) [ -f "$TMP/finishing" ] && [ "\$n" -gt 0 ] && echo \$((n-1)) > "$TMP/running" ;;
    esac
    printf '{"draining":null,"inFlight":%s}' "\$n" ;;
  *live-runs*) i=0; printf '['; while [ \$i -lt \$n ]; do [ \$i -gt 0 ] && printf ','; printf '{"status":"running"}'; i=\$((i+1)); done; printf ']' ;;
  *) printf '{"status":"ok"}' ;;
esac
STUB
  chmod +x "$TMP/bin/"*
  echo 0 > "$TMP/running"
  rm -f "$TMP/nodrain" "$TMP/finishing" "$TMP/systemctl-fails"
  git init -q -b master "$TMP/origin"
  ( cd "$TMP/origin" && git config user.email t@t && git config user.name t \
    && mkdir -p scripts agents server ui && cp "$HERE/deploy.sh" scripts/ \
    && echo a > agents/a && echo s > server/s && echo u > ui/u && echo l > pnpm-lock.yaml \
    && git add -A && git commit -q -m base )
  git clone -q "$TMP/origin" "$TMP/live"
  stamp_all  # the live checkout starts deployed: every step ran at its HEAD
}

stamp_all() {
  local d; d="$TMP/live/.git/paperclip-deploy"; mkdir -p "$d"
  for s in install ui server; do git -C "$TMP/live" rev-parse HEAD > "$d/$s"; done
}
stamp_at() { cat "$TMP/live/.git/paperclip-deploy/$1" 2>/dev/null; }
external_pull() { git -C "$TMP/live" pull -q --ff-only; }

push() {  # push <path>...: change each path on origin
  ( cd "$TMP/origin" && for p in "$@"; do echo "$RANDOM" >> "$p"; done && git add -A && git commit -q -m change )
}

deploy() { ( cd "$TMP/live" && PATH="$TMP/bin:$PATH" DEPLOY_POLL_SECONDS=0 ./scripts/deploy.sh "$@" ) > "$TMP/out" 2>&1; }

check() {  # check <name> <condition...>
  local name="$1"; shift
  if "$@"; then echo "ok   $name"; else echo "FAIL $name"; sed 's/^/     /' "$TMP/out" "$TMP/calls"; fail=1; fi
}
called() { grep -q "$1" "$TMP/calls"; }
not_called() { ! grep -q "$1" "$TMP/calls"; }
not_said() { ! grep -q "$1" "$TMP/out"; }
at_origin() { [ "$(git -C "$TMP/live" rev-parse HEAD)" = "$(git -C "$TMP/origin" rev-parse HEAD)" ]; }

setup; push agents/a; deploy
check "a pipeline-script change is pulled" at_origin
check "a pipeline-script change restarts nothing" not_called systemctl
check "a pipeline-script change builds nothing" not_called pnpm

setup; push server/s; deploy
check "a server change restarts the server" called "systemctl --user restart paperclip.service"
check "a server change does not rebuild the UI" not_called "ui build"

setup; push ui/u; deploy
check "a UI change rebuilds the UI" called "pnpm --filter @paperclipai/ui build"
check "a UI change does not restart the server" not_called systemctl

setup; push pnpm-lock.yaml; deploy
check "a lockfile change installs" called "pnpm install --frozen-lockfile"
check "a lockfile change restarts the server" called "systemctl --user restart"

setup; deploy
check "nothing new restarts nothing" not_called systemctl
setup; deploy --restart
check "--restart restarts with nothing new" called "systemctl --user restart"

setup; push server/s; deploy --dry-run
check "--dry-run pulls nothing" test "$(git -C "$TMP/live" rev-parse HEAD)" != "$(git -C "$TMP/origin" rev-parse HEAD)"
check "--dry-run restarts nothing" not_called systemctl

setup; push server/s; echo edited >> "$TMP/live/server/s"; deploy
check "a modified tracked file refuses the deploy" grep -q "tracked files are modified" "$TMP/out"
check "a refused deploy restarts nothing" not_called systemctl

setup; push server/s; echo scratch > "$TMP/live/agents/untracked"; deploy
check "an untracked file does not block the deploy" called "systemctl --user restart"

setup; push server/s; git -C "$TMP/live" checkout -q -b other; deploy
check "another branch is not the live checkout" grep -q "not the live checkout" "$TMP/out"

setup; push server/s; echo 2 > "$TMP/running"; deploy --wait 0
check "with --wait 0, runs in flight are named, then the restart goes ahead" grep -q "2 agent run(s) in flight will be killed and retried" "$TMP/out"
check "with --wait 0, runs in flight do not hold the restart" called "systemctl --user restart"
check "--wait 0 does not drain" not_called "drain on"

setup; push server/s; echo 3 > "$TMP/running"; touch "$TMP/finishing"; deploy
check "a deploy drains dispatch before it waits" called "drain on"
check "the drain outlasts the default 90-minute wait" called '"minutes":105'
check "a drained wait restarts once the runs in flight finish" called "systemctl --user restart"
check "a drained wait kills nothing" not_said "will be killed"
check "the wait says the count once per change" test "$(grep -c "in flight; waiting" "$TMP/out")" = 3

setup; push server/s; deploy --wait 400
check "a drain is capped at six hours" called '"minutes":360'

setup; push server/s; touch "$TMP/systemctl-fails"; deploy
check "a deploy that fails before the server is back lifts the drain" called "drain off"

setup; push server/s; touch "$TMP/nodrain"; deploy
check "a server that cannot drain is said so" grep -q "cannot drain dispatch" "$TMP/out"
check "a server that cannot drain still restarts" called "systemctl --user restart"

setup; push agents/a; deploy
check "a change that needs no restart does not drain" not_called "drain on"

setup; push server/s; echo 2 > "$TMP/running"; deploy --dry-run
check "--dry-run does not drain" not_called "drain on"
check "--dry-run says it would wait for the runs in flight" grep -q "would wait up to 90 minutes for 2 agent run(s) in flight" "$TMP/out"

setup; push server/s; external_pull; deploy
check "a server change pulled by something else still restarts" called "systemctl --user restart"
check "it names the step that is behind" grep -q "server: last ran at" "$TMP/out"
check "the server stamp moves to the deployed commit" test "$(stamp_at server)" = "$(git -C "$TMP/origin" rev-parse HEAD)"

setup; push ui/u; external_pull; deploy
check "a UI change pulled by something else still rebuilds" called "pnpm --filter @paperclipai/ui build"

setup; push pnpm-lock.yaml; external_pull; deploy
check "a lockfile change pulled by something else still installs" called "pnpm install --frozen-lockfile"

setup; push agents/a; external_pull; deploy
check "a pipeline-script change pulled by something else restarts nothing" not_called systemctl
check "an unaffected step's stamp advances" test "$(stamp_at server)" = "$(git -C "$TMP/origin" rev-parse HEAD)"

setup; push server/s; deploy; : > "$TMP/calls"; deploy
check "a second deploy of the same commit does nothing" not_called systemctl

setup; rm -rf "$TMP/live/.git/paperclip-deploy"; deploy
check "no stamps installs" called "pnpm install --frozen-lockfile"
check "no stamps rebuilds the UI" called "pnpm --filter @paperclipai/ui build"
check "no stamps restarts" called "systemctl --user restart"

setup; echo 0000000000000000000000000000000000000000 > "$TMP/live/.git/paperclip-deploy/server"; deploy
check "a stamp naming no commit restarts" called "systemctl --user restart"

setup; push server/s; external_pull; deploy --dry-run
check "--dry-run writes no stamp" test "$(stamp_at server)" != "$(git -C "$TMP/origin" rev-parse HEAD)"
check "--dry-run of an externally pulled change says it would restart" grep -q "would run: systemctl" "$TMP/out"

exit $fail
