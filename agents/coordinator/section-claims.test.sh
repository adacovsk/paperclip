#!/usr/bin/env bash
# Tests for section-claims.py against a fixed task list. No API, no network.
#   bash agents/coordinator/section-claims.test.sh
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
S="$HERE/section-claims.py"
DIR="$(mktemp -d)"; trap 'rm -rf "$DIR"' EXIT
FAIL=0

cat > "$DIR/issues.json" <<'EOF'
[{"identifier":"AA-1","status":"in_review","title":"§4.5 — Do the thing","description":""},
 {"identifier":"AA-2","status":"cancelled","title":"§4.6 — Old","description":""},
 {"identifier":"AA-3","status":"done","completedAt":"2020-01-01T00:00:00Z","title":"§4.7 — Ancient","description":""},
 {"identifier":"AA-4","status":"todo","title":"Scale carry limits by size","description":"no section"},
 {"identifier":"AA-5","status":"in_review","parentId":"x","title":"Review: AA-1 §4.5","description":""},
 {"identifier":"AA-6","status":"done","completedAt":"2999-01-01T00:00:00Z","title":"§4.8 — slice one","description":"Where: src/a.rs"},
 {"identifier":"AA-7","status":"in_review","title":"§4.10 — slice in flight","description":""},
 {"identifier":"AA-8","status":"todo","title":"Unrelated §4.50 work","description":"Section: §4.50"},
 {"identifier":"AA-9","status":"in_review","parentId":"AA-1","title":"§4.60 — Split a file the review flagged","description":""},
 {"id":"u20","identifier":"AA-20","status":"cancelled","title":"§4.70 — Author Basic Finisher","description":""},
 {"id":"u21","identifier":"AA-21","status":"in_review","parentId":"u20","title":"Basic Finisher via Finishing Precision","description":""},
 {"id":"u22","identifier":"AA-22","status":"todo","parentId":"u21","title":"Tidy the precision helper","description":""},
 {"id":"u23","identifier":"AA-23","status":"in_review","parentId":"u20","title":"Review: AA-20","description":""},
 {"id":"u30","identifier":"AA-30","status":"cancelled","title":"§4.71 — Cancelled, no live child","description":""},
 {"id":"u31","identifier":"AA-31","status":"done","completedAt":"2020-01-01T00:00:00Z","parentId":"u30","title":"Old follow-up","description":""},
 {"id":"u40","identifier":"AA-40","status":"cancelled","title":"§4.72 — Slice front","description":"Where: src/p.rs"},
 {"id":"u41","identifier":"AA-41","status":"done","completedAt":"2999-01-01T00:00:00Z","parentId":"u40","title":"Follow-up on the slice","description":"Where: src/q.rs"},
 {"id":"u50","identifier":"AA-50","status":"cancelled","title":"§4.73 — Front","description":""},
 {"id":"u51","identifier":"AA-51","status":"done","completedAt":"2020-01-01T00:00:00Z","parentId":"u50","title":"Old follow-up","description":""},
 {"id":"u52","identifier":"AA-52","status":"todo","parentId":"u51","title":"Follow-up of the follow-up","description":""}]
EOF

check() {  # check <expected exit> <description> <args...>
  local want="$1" what="$2"; shift 2
  python3 "$S" "$@" --issues-json "$DIR/issues.json" >/dev/null 2>&1
  local got=$?
  if [ "$got" = "$want" ]; then echo "ok   $what"; else echo "FAIL $what (exit $got, want $want)"; FAIL=1; fi
}

check 1 "a live task naming the section claims it"            4.5  --title "anything"
check 0 "a cancelled task claims nothing"                      4.6  --title "anything"
check 0 "a task done long ago claims nothing"                  4.7  --title "anything" --days 7
check 1 "a section-less task with the same title claims it"    4.9  --title "Scale carry limits by size (§4.9)"
check 0 "the candidate does not claim against itself"          4.5  --title "anything" --exclude AA-1
check 0 "a stage subtask is not a claim of its own"            4.5  --title "anything" --exclude AA-1
check 1 "a review follow-up filed as a child still claims"     4.60 --title "anything"
check 1 "a live child of a cancelled task claims its section"  4.70 --title "anything"
check 1 "a grandchild inherits the claim too"                 4.73 --title "anything"
check 0 "a stage child of a cancelled task claims nothing"    4.70 --title "anything" --exclude AA-21
check 0 "the candidate's own subtree is excluded with it"     4.70 --title "anything" --exclude AA-20
check 0 "a cancelled task whose child lapsed claims nothing"  4.71 --title "anything"
check 1 "a done child with the slice's path claims it"        4.72 --title "slice two" --slice --paths src/q.rs
check 0 "a done child with another path leaves room"          4.72 --title "slice two" --slice --paths src/r.rs
check 0 "§4.5 does not match §4.50"                           4.5  --title "anything" --exclude AA-1
check 0 "a done slice with disjoint paths leaves room"         4.8  --title "slice two" --slice --paths src/b.rs
check 1 "a done slice that took the same path claims it"       4.8  --title "slice two" --slice --paths src/a.rs
check 1 "a slice still in flight claims the whole front"       4.10 --title "slice two" --slice --paths src/z.rs

python3 "$S" 4.5 --title x --issues-json "$DIR/missing.json" >/dev/null 2>&1
if [ $? = 2 ]; then echo "ok   an unreadable task list fails closed"; else echo "FAIL unreadable task list"; FAIL=1; fi

exit $FAIL
