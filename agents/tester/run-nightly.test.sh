#!/usr/bin/env bash
# Test for run-nightly.sh against throwaway repos, with cargo, the semaphore, gh and the
# game stubbed. The stub game fails without a saved character, as the real one does.
#
# Run: bash agents/tester/run-nightly.test.sh
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
DIR="$(mktemp -d)"
trap 'rm -rf "$DIR"' EXIT
PASS=0; FAIL=0
check() { [ "$2" = "$3" ] && { PASS=$((PASS+1)); printf '  ok   %s\n' "$1"; } \
                         || { FAIL=$((FAIL+1)); printf '  FAIL %s (expected %s, got %s)\n' "$1" "$3" "$2"; }; }

export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
export HOME="$DIR/home" XDG_CACHE_HOME="$DIR/cache" PAPERCLIP_PROJECT="$DIR/game" TESTER_WORKTREE="$DIR/game-tester"
unset PAPERCLIP_API_URL PAPERCLIP_AGENT_ID PAPERCLIP_DEPLOY_BRANCH
RESULT="$XDG_CACHE_HOME/paperclip-tester/result.json"
mkdir -p "$HOME" "$DIR/bin"

stub() { printf '#!/usr/bin/env bash\n%s\n' "$2" > "$1"; chmod +x "$1"; }
stub "$DIR/bin/sccache" 'exit 0'
stub "$DIR/bin/cargo-llvm-cov" 'exit 0'
stub "$DIR/bin/pixi" '[ "$1" = run ] && [ "$2" = tester-nightly-coverage ] || exit 1
NIGHTLY_SCHEMA_REGEN=1 cargo llvm-cov --no-default-features --workspace --summary-only'
stub "$DIR/bin/gh" 'exit 0'
stub "$DIR/game-binary" 'touch "$HEADLESS_ALIVE"; sleep 0.2; rm -f "$HEADLESS_ALIVE"
ls saves/characters/*.json >/dev/null 2>&1 && [ -d assets ] && [ -d scripts ] && [ "$TRACE_CHROME" = /dev/null ] && exit 0
echo "ERROR game: no character to play"; exit 1'
export CARGO_CALLS="$DIR/cargo-calls" HEADLESS_ALIVE="$DIR/headless-alive"
stub "$DIR/bin/cargo" "printf '%s|%s\\n' \"\${NIGHTLY_SCHEMA_REGEN:-}\" \"\$*\" >> '$CARGO_CALLS'
if [ \"\$1\" = llvm-cov ] && [ \"\${FAIL_SCHEMA_CHECK:-0}\" = 1 ]; then
  cat <<'LOG'
     Running unittests src/bin/generate_schemas.rs (target/debug/deps/generate_schemas-abc)
test regenerate_schemas_when_requested ... FAILED

failures:
---- regenerate_schemas_when_requested stdout ----
thread 'regenerate_schemas_when_requested' panicked at src/bin/generate_schemas.rs:343:9:
generated schemas differ from committed files: schema-a.json

failures:
    regenerate_schemas_when_requested

test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
LOG
  exit 101
fi
[ \"\$1\" = build ] && [ \"\${FAIL_GAME_BUILD:-0}\" = 1 ] && exit 101
[ \"\$1\" = build ] && mkdir -p target/debug && cp $DIR/game-binary \"target/debug/\${@: -1}\"
exit 0"
export PATH="$DIR/bin:$PATH"

# The game's repository, and the checkout this check runs from; each with an origin.
repo() { git init -q --bare -b "$2" "$1.git" && git clone -q "$1.git" "$1" 2>/dev/null && cd "$1"; }
push() { git add -A && git commit -qm "$1" && git push -q origin HEAD; }
repo "$DIR/game" main
mkdir -p assets scripts/smoke perf && touch assets/a scripts/smoke/basic.smoke && echo '{}' > perf/golden_character.json
# Stands in for the project's speed check: prints what it was given, and answers as told.
cat > scripts/perf_check.py <<'PY'
import os, sys
from pathlib import Path
game, kept = Path(sys.argv[2]), Path(sys.argv[4])
kept.mkdir(exist_ok=True)
running = "headless" if Path(os.environ["HEADLESS_ALIVE"]).exists() else "alone"
print(f"{sys.argv[1]} {game.is_file()} {sys.argv[3]} {kept.name} {running}")
sys.exit(int(os.environ.get("SPEED_EXIT", "0")))
PY
push base
repo "$DIR/pipeline" master
mkdir -p agents/architect && cp -r "$HERE" agents/tester
stub agents/architect/cargo-sem.sh 'exec "$@"'
push base

run() { bash "$DIR/pipeline/agents/tester/run-nightly.sh" issue-1 > "$DIR/out" 2>&1; }
result() { python3 -c "import json,sys; r = json.load(open(sys.argv[1])); print($1)" "$RESULT"; }

echo "every headless run has a character to play"
run
check "smoke" "$(result 'r["stages"]["smoke"]["exit"]')" 0
check "scenario" "$(result 'r["stages"]["scenario-basic"]["exit"]')" 0
check "no failures" "$(result 'r["headless_failures"]')" "[]"
check "the check is current" "$(result 'r["behind"]')" "[]"
check "main is green" "$(cat "$XDG_CACHE_HOME/paperclip-tester/last-green")" "$(git -C "$DIR/game" rev-parse HEAD)"
check "one coverage invocation checks schemas" "$(grep -Fxc '1|llvm-cov --no-default-features --workspace --summary-only' "$CARGO_CALLS")" 1
check "one build of the game" "$(grep -c '|build ' "$CARGO_CALLS")" 1
check "speed is checked on that build, after the headless runs" "$(result 'r["stages"]["speed"]["report"]')" "['--game True --kept speed-reference alone']"
check "speed" "$(result 'r["stages"]["speed"]["exit"]')" 0

echo "a slower game is reported, and is not a red main"
rm "$XDG_CACHE_HOME/paperclip-tester/last-green"
SPEED_EXIT=3 run
check "slower" "$(result 'r["stages"]["speed"]["exit"]')" 3
check "main is green" "$([ -f "$XDG_CACHE_HOME/paperclip-tester/last-green" ] && echo yes || echo no)" yes
check "the older build outlives the night" "$([ -d "$XDG_CACHE_HOME/paperclip-tester/speed-reference" ] && echo yes || echo no)" yes

echo "a game that does not build has no speed"
FAIL_GAME_BUILD=1 run
check "not run" "$(result 'r["stages"]["speed"]["ran"]')" False
run

echo "a character the check cannot supply is its own fault, not the game's"
rm "$XDG_CACHE_HOME/paperclip-tester/last-green"
cd "$DIR/game" && git rm -q perf/golden_character.json && push "move the character"
run
check "not started" "$(result 'r["stages"]["smoke"]["ran"]')" False
check "says why" "$(result '"golden_character.json" in r["stages"]["smoke"]["setup_error"]')" True
check "no failures" "$(result 'r["headless_failures"]')" "[]"
check "main is not called green" "$([ -f "$XDG_CACHE_HOME/paperclip-tester/last-green" ] && echo yes || echo no)" no

echo "a merged fix to the check that is not deployed here is named"
git clone -q "$DIR/pipeline.git" "$DIR/other" && cd "$DIR/other"
echo >> agents/tester/run-nightly.sh; push "Repair the check"
echo x > agents/architect/x; push "Something else"
run
check "behind" "$(result '[b.split(" ", 1)[1] for b in r["behind"]]')" "['Repair the check']"

echo "schema drift is reported as a failing test"
FAIL_SCHEMA_CHECK=1 run
check "schema verifier is a test finding" "$(result '[(f["target"], f["test"]) for f in r["stages"]["test"]["failed"]]')" "[('generate_schemas', 'regenerate_schemas_when_requested')]"
check "schema filename is in the failure output" "$(result '"schema-a.json" in r["stages"]["test"]["failed"][0]["output"]')" True

echo; echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
