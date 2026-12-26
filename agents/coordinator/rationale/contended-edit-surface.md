# Why a contended edit surface is a scheduling decision

**Justifies:** *Hold on a contended edit surface.* (Run step 5)

Two tasks editing the same file do not finish sooner than the same two run in sequence. They
finish later, because both are rewriting the same region at once, and whichever lands second
has to reconcile against a version it never saw while it was being written.

The failure compounds when several branches share one surface. A single commit landing there
breaks all of them at once, and each break is reported independently. What was one scheduling
decision arrives as several separate conflicts, each of which resolves the same region in
isolation and can resolve it differently.

**Same-shaped work is the tell, and it is easy to miss** — the bullets read as independent
because each names a different entry. If two items differ only in *which* variant or record
they handle, they touch the same code by construction, and treating them as parallel work is
what creates the pile-up. Promote one, and promote the next when the first has opened its PR.

## Why an open PR is not a hold

The hold protects work that is still being *written*. A branch with an open PR is finished: its
diff is fixed, and the only thing left is a human merge. Holding a candidate behind it does not
avoid a conflict. The candidate still starts from `origin/main` whenever it is promoted, and
whichever branch lands second still meets the other's diff. All the hold changes is *when* the
candidate may start, and it ties that to the operator's merge cadence.

That coupling starved the pipeline. Every backlog task sat behind an open PR, Worker slots stood
empty, and each fire recorded "PRs awaiting merge, 0 promoted." Merge order is the operator's
choice, and the pipeline should not idle waiting for it. A conflict that does occur is handled
at the land step's clean-merge gate: a one-path conflict goes to a Worker rebase task, and only
wider ones reach the operator.

## Why the threshold is two writers

The hold was once one writer: any overlap blocked promotion. The Planner, meanwhile, counted a
file as contended only at three. With the two disagreeing, the index advertised supply that the
Coordinator would not promote. About 35 fronts sat held while 6 of 8 Worker slots idled, and
only one file in the tree had three live writers.

Two is the compromise, and both agents use it. A single concurrent edit on a file produces at
most one conflict, and the clean-merge gate already routes that to a Worker rebase. What finishes
later than sequential work is the pile-up: three or more branches rewriting one region, where a
single landing breaks all of them. Holding at two stops the pile-up without idling the pipeline
behind every single overlap. Same-shaped work is still one chain whatever the count.


## Why a file a branch adds has no writers

The hold is on a file two branches rewrite. A branch that adds a file rewrites nothing, and no other
branch holds that file. Counted as a write, each addition also made its branch a writer of the
directory, so a data directory with one file per record held its third new record behind the first
two, though no two of them share a file. Two branches adding the same path are a duplicate task, which
the claims check stops earlier. A rename still counts for the path it takes away.

## Why a folder has no writers

A `Where:` line often names a folder, because the file the work will land in is not known until it is
written. Matched against every edit below it, one busy folder held a whole kind of work: with 78 drafts
open, 39 had an edit somewhere under `src/systems/ability_mechanics/`, so every spell task naming that
folder waited, though git conflicts only where two branches change one file.

Measured on the 46 of those drafts that merged cleanly into `main`: of the 190 pairs that both edit that
folder, 5 conflicted inside it. Waiting on 39 branches to avoid a one-in-forty conflict costs more than
the rebase does, and the clean-merge gate already gives that rebase to a Worker. A file the task does
name still holds at two writers.

## Registry files

Some files are long lists of independent definitions, such as an enum with one variant per rule.
Nearly every feature adds an entry, and the entries land all over the file. In one measured stretch,
40 merges touched a file of about 5,000 lines, spread all over it, while up to twenty tasks waited
on "live writers" of it.

The case for holding at two does not apply there. It rests on branches rewriting one region, where each
landing breaks the rest. Additions far apart merge cleanly, and the pair that does meet is a one-path
conflict, which the clean-merge gate already gives to a Worker rebase.

The project lists these files in `scripts/registry_files.txt`, one path per line, and the hold and the
Planner's count both skip them. A file belongs there when it is on nearly every feature's path and its
edits land apart. A file that is merely busy does not: that one is contended, and the hold or a split is
the answer. A split of a registry file still waits for the branches editing it, because a split
rewrites all of it.
