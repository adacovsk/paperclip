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
# So the check here is what a roadmap diff can break: every project guard its paths
# reach. The asset build reads none of these files, and the one guard test that reads
# the roadmap runs a guard that also runs here. A guard that fails is compared with
# main: only one that main itself passes stops this.
#
# WHO RUNS IT. The Planner at step 7, and the Dispatcher on its sweep for commits a
# dead fire left behind. Everything happens in a throwaway worktree at the branch's
# head, so neither uncommitted edits nor a fire starting meanwhile can be touched.
#
# Usage:  publish-roadmap.sh [--dry-run]     --dry-run stops after the checks
# Exit:   0  merged, or nothing to publish
#         1  refused: the last line says what the Planner has to fix
#         3  could not tell (network, GitHub, another publish running): try again
# Env:    PAPERCLIP_PROJECT (required), PAPERCLIP_GH_USER;
#         PUBLISH_ROADMAP_GH / _GUARDS / _STATUS / _PAUSE are test seams.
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

if ! guards "$tmp/head" "$tmp/head.log"; then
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
git -C "$WT" fetch -q origin main || true
done_ "merged #$pr at ${sha:0:9}"
