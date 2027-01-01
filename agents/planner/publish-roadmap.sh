#!/usr/bin/env bash
# Publish the Planner's roadmap commits: check them, push, open the PR, merge it.
#
# WHY A SCRIPT. The Planner did this by hand as the last act of a long fire, and
# the roadmap on main stopped moving for a day and a half while its fires kept
# committing. Two things stood between a commit and main:
#
#   - The full landing gate, twice (once by hand, once in the pre-push hook). A
#     prune rewrites the section baseline under `scripts/`, so the gate also ran
#     the guard test suites and the asset build, minutes each on a loaded box, at
#     the point where the fire was running out of time.
#   - Any fault already on main. A stale generated picture failed the asset build,
#     and with it every roadmap publish, though the roadmap cannot affect a picture.
#
# So the check is what a roadmap diff can break: every project guard its paths
# reach. The asset build reads none of these files, and the one guard test that reads
# the roadmap runs a guard that is among them. A guard that fails is compared with
# main: only one that main itself passes stops this.
#
# WHERE THE CHECK RUNS. In the cloud (`cloud-verify.sh gate`): forty guards are about three
# minutes of four cores, and they ran on the operator's machine for every publish, tens of
# times a day. So a publish takes two runs. The first merges main in, sends that commit
# out and exits 3; the next one, which the Dispatcher starts when the answer is in,
# publishes exactly the commit that was checked. Commits made meanwhile go with the next
# publish, so the Planner's pace does not multiply the cloud runs. With the lane off
# (ARCHITECT_CLOUD_LANE=0) the guards run here and one run does it all.
#
# WHO RUNS IT. The Planner at step 7, and the Dispatcher on its sweep for commits a
# dead fire left behind. Everything happens in a throwaway worktree at the branch's
# head, so neither uncommitted edits nor a fire starting meanwhile can be touched.
#
# Usage:  publish-roadmap.sh [--dry-run]     --dry-run stops after the checks
# Exit:   0  merged, or nothing to publish
#         1  refused: the last line says what the Planner has to fix
#         3  not yet: its checks are out in the cloud, or it could not tell (network,
#            GitHub, another publish running). Nothing to fix; it is run again
# Env:    PAPERCLIP_PROJECT (required), PAPERCLIP_GH_USER, ARCHITECT_CLOUD_LANE (default 1);
#         PUBLISH_ROADMAP_GH / _GUARDS / _STATUS / _PAUSE / _CV are test seams.
# State:  gate-roadmap.source (the branch head a check is for) beside the gate's own files.
set -uo pipefail

BRANCH=planner/roadmap
#: The roadmap's own files. Anything else on the branch needs a check this skips.
PATHS='^(docs/ROADMAP\.md|docs/roadmap/.+|scripts/roadmap_section_baseline\.txt)$'
HERE="$(cd "$(dirname "$0")" && pwd)"
PROJECT="${PAPERCLIP_PROJECT:?set PAPERCLIP_PROJECT}"
WT="$PROJECT-planner"
GH="${PUBLISH_ROADMAP_GH:-gh}"
STATUS="${PUBLISH_ROADMAP_STATUS:-$HERE/../architect/post-verify-status.sh}"
LOCKS="${XDG_CACHE_HOME:-$HOME/.cache}/paperclip-verify"
CV="${PUBLISH_ROADMAP_CV:-$HERE/../architect/cloud-verify.sh}"
GATE=gate-roadmap
export ARCHITECT_CLOUD_LANE="${ARCHITECT_CLOUD_LANE:-1}"
dry=0; [ "${1:-}" = --dry-run ] && dry=1

done_()  { echo "publish-roadmap: $*"; exit 0; }
refuse() { echo "publish-roadmap: refused: $*"; exit 1; }
retry()  { echo "publish-roadmap: not published, try again: $*"; exit 3; }

[ -d "$WT" ] || done_ "no Planner worktree at $WT; nothing to publish"
mkdir -p "$LOCKS" && exec 9>"$LOCKS/roadmap-publish.lock" || retry "cannot open the publish lock"
flock -n 9 || retry "another publish is running"

git -C "$WT" fetch -q origin main || retry "cannot fetch origin/main"
head="$(git -C "$WT" rev-parse -q --verify "refs/heads/$BRANCH")" || done_ "no local $BRANCH; nothing to publish"
[ -n "$(git -C "$WT" rev-list -n1 "origin/main..$head")" ] || done_ "every roadmap commit is on main"

tmp="$(mktemp -d)" || retry "no temporary directory"
trap 'git -C "$WT" worktree remove --force "$tmp/head" >/dev/null 2>&1
      git -C "$WT" worktree remove --force "$tmp/main" >/dev/null 2>&1
      rm -rf "$tmp"; git -C "$WT" worktree prune >/dev/null 2>&1' EXIT
git -C "$WT" worktree add -q --detach "$tmp/head" "$head" || retry "cannot create a worktree"
t() { git -C "$tmp/head" "$@"; }

# forget: drop the check on record, so the next run starts one of the branch as it is.
forget() { (cd "$WT" && "$CV" gate-drop "$GATE") >/dev/null 2>&1; rm -f "$LOCKS/$GATE.source"; }
# ask <sha>: the cloud's answer on that commit, into $tmp/gate; the exit is `gate`'s.
ask() { (cd "$WT" && "$CV" gate "$GATE" "$1" guards scripts/roadmap_section_baseline.txt) > "$tmp/gate" 2>&1 9>&-; }
# answer <sha>: act on it. Returns only when the commit may be published, its id in $sha.
answer() {
  ask "$1"
  case $? in
    0) sha="$(tail -1 "$tmp/gate")"; sed '$d' "$tmp/gate" | sed 's/^/publish-roadmap: /' ;;
    1) # Kept on record: the same commits are refused again without another cloud run.
       grep -v '^failed: ' "$tmp/gate" | tail -40
       refuse "the roadmap edits fail $(sed -n 's/^failed: *//p' "$tmp/gate" | tail -1 | sed 's/ *$//')" ;;
    3) retry "$(tail -1 "$tmp/gate"); the Dispatcher publishes when they pass" ;;
    *) why="$(tail -1 "$tmp/gate")"; forget; retry "the checks could not run in the cloud: $why" ;;
  esac
}

# A check that is out, or answered, comes first: what it checked is what is published.
sha=""
if [ "$ARCHITECT_CLOUD_LANE" = 1 ] && [ "$dry" = 0 ] && [ -s "$LOCKS/$GATE.source" ]; then
  checked="$(head -1 "$LOCKS/$GATE.gate-commit" 2>/dev/null)"
  base="$(sed -n 3p "$LOCKS/$GATE.gate-commit" 2>/dev/null)"
  rc="$(cat "$LOCKS/$GATE.exit" 2>/dev/null)"
  if ! git -C "$WT" cat-file -e "$checked^{commit}" 2>/dev/null \
     || git -C "$WT" merge-base --is-ancestor "$checked" origin/main \
     || { [ "$rc" = 1 ] && [ "$(cat "$LOCKS/$GATE.source")" != "$head" ]; } \
     || { [ "$rc" = 1 ] && [ -n "$(find "$LOCKS/$GATE.exit" -mmin +360)" ]; } \
     || [ -n "$(git -C "$WT" diff --name-only "$base" origin/main 2>/dev/null | grep -E "$PATHS")" ]; then
    # Published already, refused and edited since (or six hours ago: main may have moved
    # past it), or main's own roadmap moved under it.
    forget
  else
    answer "$checked"
    git -C "$WT" worktree remove --force "$tmp/head" >/dev/null 2>&1
    git -C "$WT" worktree add -q --detach "$tmp/head" "$sha" || retry "cannot create a worktree"
    main="$(t merge-base HEAD origin/main)"
  fi
fi

if [ -z "$sha" ]; then
if ! t merge -q --no-edit origin/main >/dev/null 2>&1; then
  files="$(t diff --name-only --diff-filter=U | tr '\n' ' ')"
  [ -n "$files" ] || retry "merging origin/main failed without a conflict"
  refuse "conflicts with main in ${files% }: merge origin/main into $BRANCH and resolve them"
fi
t diff --quiet origin/main HEAD && done_ "main already says everything on the branch"
main="$(t rev-parse origin/main)"
t diff --name-only "$main" HEAD > "$tmp/changed"
other="$(grep -vE "$PATHS" "$tmp/changed" | head -5 | tr '\n' ' ')"
[ -z "$other" ] || refuse "the branch changes more than the roadmap: ${other% }"

# guards <tree> <log>: the project's guards that the roadmap diff reaches, on that
# tree. They run in the Planner worktree's environment, like the project's own
# `verify.sh --head`: a throwaway worktree would install one of its own.
guards() {
  if [ -n "${PUBLISH_ROADMAP_GUARDS:-}" ]; then (cd "$1" && "$PUBLISH_ROADMAP_GUARDS" "$main" "$tmp/changed") > "$2" 2>&1; return; fi
  local pixi; pixi="$(command -v pixi || echo "${PIXI_HOME:-$HOME/.pixi}/bin/pixi")"
  (cd "$WT" && "$pixi" run -e dev bash -c \
    'cd "$1" && PYTHONPATH="$1/scripts" exec python scripts/run_guards.py --base-sha "$2" --changed-files "$3"' \
    _ "$1" "$main" "$tmp/changed") > "$2" 2>&1
}
failed() { sed -n 's/^::error::\(.*\) failed (exit .*/\1/p' "$1" | sort -u; }

if [ "$ARCHITECT_CLOUD_LANE" = 1 ]; then
  [ "$dry" = 0 ] || done_ "dry run: $(t rev-parse --short=9 HEAD) would be checked in the cloud, then merged ($(wc -l < "$tmp/changed" | tr -d ' ') files)"
  echo "$head" > "$LOCKS/$GATE.source"
  answer "$(t rev-parse HEAD)"
  t checkout -q --detach "$sha" || retry "cannot check out ${sha:0:9}"
elif ! guards "$tmp/head" "$tmp/head.log"; then
  failed "$tmp/head.log" > "$tmp/head.failed"
  [ -s "$tmp/head.failed" ] || { tail -20 "$tmp/head.log"; retry "the guards did not run"; }
  git -C "$WT" worktree add -q --detach "$tmp/main" "$main" || retry "cannot create a worktree"
  guards "$tmp/main" "$tmp/main.log"
  failed "$tmp/main.log" > "$tmp/main.failed"
  new="$(comm -23 "$tmp/head.failed" "$tmp/main.failed" | tr '\n' ' ')"
  if [ -n "$new" ]; then grep -v '^::' "$tmp/head.log" | tail -40; refuse "the roadmap edits fail ${new% }"; fi
  echo "publish-roadmap: main already fails $(tr '\n' ' ' < "$tmp/head.failed")- not caused here, so publishing"
fi

# The section guard lowers its own baseline when a section shrank. That edit belongs to this commit.
dirty="$(t status --porcelain --untracked-files=no | cut -c4-)"
if [ "$dirty" = scripts/roadmap_section_baseline.txt ]; then
  t commit -q -am "roadmap: lower the section baseline" || refuse "cannot commit the section baseline"
elif [ -n "$dirty" ]; then
  refuse "the guards rewrote $(echo "$dirty" | tr '\n' ' ')"
fi
sha="$(t rev-parse HEAD)"
fi
[ "$dry" = 0 ] || done_ "dry run: ${sha:0:9} passes and would be merged ($(wc -l < "$tmp/changed" | tr -d ' ') files)"

[ -n "${PAPERCLIP_GH_USER:-}" ] && { "$GH" auth switch --user "$PAPERCLIP_GH_USER" >/dev/null 2>&1 || true; }
cd "$tmp/head" || retry "cannot enter the worktree"
remote="$(git ls-remote origin "refs/heads/$BRANCH")" || retry "cannot read $BRANCH on origin"
remote="$(echo "$remote" | cut -f1)"
if [ -n "$remote" ]; then
  git fetch -q origin "$BRANCH" || retry "cannot fetch $BRANCH"
  # Someone else can open a roadmap PR from this branch; overwriting it would lose their commits.
  foreign="$(git rev-list --abbrev-commit FETCH_HEAD --not HEAD origin/main | head -5 | tr '\n' ' ')"
  [ -z "$foreign" ] || refuse "$BRANCH on origin has commits the Planner's branch lacks (${foreign% }): merge them first"
fi
# --no-verify: the hook is the full gate this script replaces for a roadmap diff.
git push -q --no-verify --force-with-lease="$BRANCH:$remote" origin "HEAD:refs/heads/$BRANCH" || retry "push failed"

pr="$("$GH" pr list --head "$BRANCH" --state open --json number -q '.[0].number // empty')" || retry "cannot list PRs"
if [ -z "$pr" ]; then
  title="$(git log --no-merges -1 --format=%s "$main..HEAD")"
  git log --no-merges --reverse --format='- %s' "$main..HEAD" > "$tmp/body"
  "$GH" pr create --head "$BRANCH" --base main --title "$title" --body-file "$tmp/body" >/dev/null || retry "cannot open the PR"
  pr="$("$GH" pr list --head "$BRANCH" --state open --json number -q '.[0].number // empty')"
  [ -n "$pr" ] || retry "the PR did not open"
fi
"$STATUS" nocargo "$sha" "roadmap; its guards green" || retry "cannot post the status main requires"

# GitHub takes a few seconds to work out a new PR's mergeability, and refuses until it has.
for _ in 1 2 3 4 5; do
  "$GH" pr merge "$pr" --merge --match-head-commit "$sha" >/dev/null 2>"$tmp/merge" && merged=1 && break
  sleep "${PUBLISH_ROADMAP_PAUSE:-5}"
done
[ -n "${merged:-}" ] || retry "PR #$pr did not merge: $(head -1 "$tmp/merge")"
git push -q --no-verify origin --delete "$BRANCH" >/dev/null 2>&1 || true
[ "$ARCHITECT_CLOUD_LANE" != 1 ] || forget
git -C "$WT" fetch -q origin main || true
done_ "merged #$pr at ${sha:0:9}"
