#!/usr/bin/env bash
# Unit test for publish-roadmap.sh against a local bare remote, with gh, the
# project's guards and post-verify-status.sh stubbed.
#
# Run: bash agents/planner/publish-roadmap.test.sh
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
SUT="$HERE/publish-roadmap.sh"
DIR="$(mktemp -d)"
trap 'rm -rf "$DIR"' EXIT
PASS=0; FAIL=0
check() { [ "$2" = "$3" ] && { PASS=$((PASS+1)); printf '  ok   %s\n' "$1"; } \
                         || { FAIL=$((FAIL+1)); printf '  FAIL %s (expected %s, got %s)\n' "$1" "$3" "$2"; }; }
says() { grep -q -- "$2" "$DIR/out" && check "$1" yes yes || { check "$1" "$(tail -1 "$DIR/out")" "$2"; }; }

export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
export PAPERCLIP_PROJECT="$DIR/proj" XDG_CACHE_HOME="$DIR/cache" PUBLISH_ROADMAP_PAUSE=0
export REMOTE="$DIR/remote.git" CALLS="$DIR/calls" STATE="$DIR/state"
WT="$DIR/proj-planner"; OP="$DIR/op"
mkdir "$STATE"

stub() { printf '#!/usr/bin/env bash\n%s\n' "$2" > "$DIR/$1"; chmod +x "$DIR/$1"; }
# `pr merge` does what GitHub does: a merge commit of the PR's head on main, and only for the head it was given.
stub gh 'echo "gh $*" >> "$CALLS"
case "$1 $2" in
  "auth switch") ;;
  "pr list") cat "$STATE/pr" 2>/dev/null || true ;;
  "pr create") echo 7 > "$STATE/pr" ;;
  "pr merge")
    [ -s "$STATE/merge-fails" ] && { n=$(($(cat "$STATE/merge-fails") - 1)); [ $n -gt 0 ] && echo $n > "$STATE/merge-fails" || rm "$STATE/merge-fails"; echo "not mergeable yet" >&2; exit 1; }
    head="$(git -C "$REMOTE" rev-parse planner/roadmap)"; base="$(git -C "$REMOTE" rev-parse main)"
    [ "$6" = "$head" ] || exit 1
    git -C "$REMOTE" update-ref refs/heads/main "$(git -C "$REMOTE" commit-tree "$head^{tree}" -p "$base" -p "$head" -m merge)"
    rm "$STATE/pr" ;;
esac'
stub status 'echo "status $1 $2" >> "$CALLS"'
# A guard fails on a tree holding a file named for it, printed the way the project prints it.
stub guards 'rc=0; for g in bad-roadmap stale-picture; do
  [ -e "docs/roadmap/$g.md" ] || [ -e "$g" ] && { echo "::error::scripts/check_$g failed (exit 1)"; rc=1; }; done
[ -e docs/roadmap/shrunk.md ] && [ "$(cat scripts/roadmap_section_baseline.txt)" = 2 ] && echo 1 > scripts/roadmap_section_baseline.txt
[ -e "$STATE/guards-die" ] && { echo "no such environment"; exit 1; }
cp "$2" "$STATE/changed"; exit $rc'
# The cloud lane is off until the last sections: these guards run here.
export ARCHITECT_CLOUD_LANE=0
export PUBLISH_ROADMAP_GH="$DIR/gh" PUBLISH_ROADMAP_STATUS="$DIR/status" PUBLISH_ROADMAP_GUARDS="$DIR/guards"

git init -q --bare -b main "$REMOTE"
git clone -q "$REMOTE" "$OP" 2>/dev/null
op() { (cd "$OP" && git pull -q origin main 2>/dev/null; mkdir -p "$(dirname "$1")"; echo "$2" > "$1"; git add -A; git commit -q -m "op: $1"; git push -q origin HEAD:main); }
op docs/ROADMAP.md index; op scripts/roadmap_section_baseline.txt 2; op src/main.txt code
git clone -q "$REMOTE" "$PAPERCLIP_PROJECT"
git -C "$PAPERCLIP_PROJECT" worktree add -q "$WT" -b planner/roadmap origin/main
w() { git -C "$WT" "$@"; }
edit() { mkdir -p "$(dirname "$WT/$1")"; echo "$2" > "$WT/$1"; w add -A; w commit -q -m "roadmap: $1"; }
reset() { rm -f "$STATE"/*; git -C "$REMOTE" update-ref -d refs/heads/planner/roadmap; w fetch -q origin main; w reset -q --hard origin/main; }
run() { : > "$CALLS"; bash "$SUT" "$@" > "$DIR/out" 2>&1; echo $?; }
main_has() { git -C "$REMOTE" cat-file -e "main:$1" 2>/dev/null && echo yes || echo no; }
calls() { grep -c "^$1" "$CALLS" | tr -d ' '; }

echo "nothing to publish"
check "no commits off main -> 0" "$(run)" 0
check "  gh not called" "$(calls gh)" 0

echo "a prune is published"
edit docs/roadmap/4.1.md one
echo half-written > "$WT/docs/ROADMAP.md"
before="$(w rev-parse HEAD)"
check "dry run -> 0" "$(run --dry-run)" 0
check "  main unchanged" "$(main_has docs/roadmap/4.1.md)" no
check "commit -> 0" "$(run)" 0
check "  on main" "$(main_has docs/roadmap/4.1.md)" yes
check "  guards scoped to the diff" "$(cat "$STATE/changed")" docs/roadmap/4.1.md
check "  status posted" "$(calls 'status nocargo')" 1
check "  remote branch deleted" "$(git -C "$REMOTE" rev-parse -q --verify refs/heads/planner/roadmap)" ""
check "  uncommitted edit kept" "$(cat "$WT/docs/ROADMAP.md")" half-written
check "  Planner branch not moved" "$(w rev-parse HEAD)" "$before"
check "  no worktree left" "$(w worktree list | wc -l | tr -d ' ')" 2
check "again -> 0" "$(run)" 0
says "  everything is on main" "every roadmap commit is on main"

echo "main moved while the commit waited"
reset; edit docs/roadmap/4.2.md two; op src/main.txt newer
check "-> 0" "$(run)" 0
check "  on main" "$(main_has docs/roadmap/4.2.md)" yes
check "  main's own change kept" "$(git -C "$REMOTE" show main:src/main.txt)" newer

echo "a fault already on main does not stop the roadmap"
op stale-picture x; reset; edit docs/roadmap/4.3.md three
check "-> 0" "$(run)" 0
check "  on main" "$(main_has docs/roadmap/4.3.md)" yes
says "  named" "main already fails scripts/check_stale-picture"

echo "a fault the roadmap brings does, whatever else main fails"
reset; edit docs/roadmap/bad-roadmap.md x
check "-> 1" "$(run)" 1
says "  names only its own" "the roadmap edits fail scripts/check_bad-roadmap$"
check "  nothing pushed" "$(git -C "$REMOTE" rev-parse -q --verify refs/heads/planner/roadmap)" ""

echo "guards that did not run are no verdict"
reset; edit docs/roadmap/4.4.md four; touch "$STATE/guards-die"
op_rm() { (cd "$OP" && git pull -q origin main; git rm -q "$1"; git commit -q -m "op: fix"; git push -q origin HEAD:main); }
op_rm stale-picture
check "-> 3" "$(run)" 3
rm "$STATE/guards-die"
check "  then publishes" "$(run)" 0

echo "the section baseline the guard lowers goes with the commit"
reset; edit docs/roadmap/shrunk.md s
check "-> 0" "$(run)" 0
check "  lowered on main" "$(git -C "$REMOTE" show main:scripts/roadmap_section_baseline.txt)" 1

echo "more than the roadmap"
reset; edit docs/roadmap/4.5.md five; edit src/extra.txt x
check "-> 1" "$(run)" 1
says "  names the file" "src/extra.txt"

echo "a conflict with main"
reset; edit docs/ROADMAP.md mine; op docs/ROADMAP.md theirs
check "-> 1" "$(run)" 1
says "  names the file" "conflicts with main in docs/ROADMAP.md"

echo "commits only origin's branch has"
reset; edit docs/roadmap/4.6.md six
(cd "$OP" && git pull -q origin main; git checkout -q -B side; echo x > docs/roadmap/9.9.md; git add -A; git commit -q -m side; git push -q origin HEAD:planner/roadmap; git checkout -q -)
check "-> 1" "$(run)" 1
says "  says to merge them" "merge them first"

echo "GitHub still working out mergeability"
reset; edit docs/roadmap/4.7.md seven; echo 2 > "$STATE/merge-fails"
check "two refusals, then merged -> 0" "$(run)" 0
reset; edit docs/roadmap/4.8.md eight; echo 9 > "$STATE/merge-fails"
check "never mergeable -> 3" "$(run)" 3
rm -f "$STATE/merge-fails"
check "  the next run merges the same PR -> 0" "$(run)" 0
check "  no second PR" "$(calls 'gh pr create')" 0

echo "one at a time"
reset; edit docs/roadmap/4.9.md nine
exec 8>"$XDG_CACHE_HOME/paperclip-verify/roadmap-publish.lock"; flock 8
check "another publish holds the lock -> 3" "$(run)" 3
exec 8>&-

echo "with the cloud lane on, the guards run there"
export ARCHITECT_CLOUD_LANE=1 G="$XDG_CACHE_HOME/paperclip-verify/gate-roadmap"
# cloud-verify.sh's side: `gate` keeps one answer per commit, `gate-drop` forgets it.
stub cv 'echo "cv $1 $3" >> "$CALLS"
case "$1" in
  gate) [ "$(head -1 "$G.gate-commit" 2>/dev/null)" = "$3" ] || { rm -f "$G.exit"; printf "%s\nguards\n%s\n%s\n" "$3" "$(git merge-base "$3" origin/main)" "$5" > "$G.gate-commit"; echo "the checks of ${3:0:9} were sent to the cloud"; exit 3; }
    rc="$(cat "$G.exit" 2>/dev/null)"; [ -n "$rc" ] || { echo "the checks of ${3:0:9} are out"; exit 3; }
    [ "$rc" != 0 ] || echo "${RESULT:-$3}"; [ "$rc" != 1 ] || echo "failed: check_bad "; exit "$rc" ;;
  gate-drop) rm -f "$G".gate-commit "$G.exit" ;;
esac'
export PUBLISH_ROADMAP_CV="$DIR/cv" PUBLISH_ROADMAP_GUARDS=/nonexistent
answer() { echo "$1" > "$G.exit"; }
reset; edit docs/roadmap/5.1.md one
check "the first run sends them out -> 3" "$(run)" 3
says "  and says the Dispatcher goes on" "the Dispatcher publishes when they pass"
check "  nothing merged, no PR" "$(main_has docs/roadmap/5.1.md) $(calls 'gh pr')" "no 0"
check "still out -> 3" "$(run)" 3
edit docs/roadmap/5.2.md later; op src/main.txt newest
checked="$(head -1 "$G.gate-commit")"; answer 0
check "green -> 0" "$(run)" 0
check "  the checked commit is on main" "$(main_has docs/roadmap/5.1.md)" yes
check "  the one made meanwhile is not" "$(main_has docs/roadmap/5.2.md)" no
check "  the status is on the checked commit" "$(grep -c "^status nocargo $checked" "$CALLS")" 1
check "  the answer is used up" "$(ls "$G".* 2>/dev/null | wc -l | tr -d ' ')" 0
check "the later commit goes next -> 3" "$(run)" 3
answer 0; check "  -> 0" "$(run)" 0; check "  on main" "$(main_has docs/roadmap/5.2.md)" yes

reset; edit docs/roadmap/5.3.md three; run > /dev/null; answer 1
check "red -> 1" "$(run)" 1
says "  names the guard" "the roadmap edits fail check_bad$"
check "  nothing on main" "$(main_has docs/roadmap/5.3.md)" no
check "the same commits are refused again, no new run" "$(run) $(calls 'cv gate-drop')" "1 0"
edit docs/roadmap/5.3.md fixed
check "a fix is sent out -> 3" "$(run)" 3
answer 4; check "no result in the cloud -> 3" "$(run)" 3
check "  nothing on main" "$(main_has docs/roadmap/5.3.md)" no
check "  sent again from the start" "$(run)" 3
op docs/ROADMAP.md moved; answer 0
check "main's own roadmap moved since -> checked again, 3" "$(run)" 3
answer 0; check "  -> 0" "$(run)" 0
check "  both on main" "$(main_has docs/roadmap/5.3.md) $(git -C "$REMOTE" show main:docs/ROADMAP.md)" "yes moved"

reset; edit docs/roadmap/shrunk2.md s; run > /dev/null
checked="$(head -1 "$G.gate-commit")"
low="$(cd "$WT" && git checkout -q --detach "$checked" && echo 0 > scripts/roadmap_section_baseline.txt && git commit -q -am lower && git rev-parse HEAD; git checkout -q planner/roadmap)"
answer 0; export RESULT="$low"
check "a baseline the cloud lowered goes with it -> 0" "$(run)" 0; unset RESULT
check "  on main" "$(git -C "$REMOTE" show main:scripts/roadmap_section_baseline.txt)" 0

echo; echo "$PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
