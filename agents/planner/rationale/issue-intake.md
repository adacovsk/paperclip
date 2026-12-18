# Why the Planner owns GitHub issue intake

**Justifies:** Run step 5 — *GitHub issue intake (fill; the oldest issues join the spine when step 8 does, see Fire budget) — the operator's other insertion point*;
Fire budget — *Its first source is the oldest untriaged GitHub issue*

Coordinator's only issue intake filters on `--label ci-failure`. An issue the operator files by
hand is therefore read by nobody: it is not a roadmap bullet, so Coordinator never promotes it,
and it carries no `ci-failure` label, so the one path that reads issues skips it. It sits open
forever. The step lives in the Planner, not Coordinator, because **the roadmap is the single
supply line** — a second promotion path in Coordinator would fork intake and split its own
capacity gates against themselves.

The label is load-bearing: an unmarked issue is re-read and re-decided every fire, the same
"re-skipped forever" failure as the skip-word rule, just with the operator's own requests.

## Worked example — the bootstrap case

*"Use paperclip harness to open local claude code instance with remote-control… I can no longer
access my remote terminals."* This is `ops`, not roadmap, and the reason generalises: it asks the
harness to repair the host the harness runs on. Every agent that could act on it is started by
the machine that is down, so the pipeline cannot execute it however well the bullet is phrased.
Routing it to the roadmap converts an actionable request into a bullet that fails silently.

## Why a pruned bullet closes its issue

Normally the PR carried `Closes #<n>` and GitHub closed the issue on merge. Step 7's close is the
fallback for a PR that left the keyword out: step 5 labels the issue `roadmapped` on intake, and
the completion criteria read that label as finished intake — so the mark that says "handled" also
guarantees the issue is never re-read, and it stays open forever. Two shipped guards sat open
that way with their bullets still in the index.

## Why issues are supply first

Intake was fill, taken only once the spine was done, and the spine is restocking the backlog. With
the backlog at or near zero for days, every fire spent its budget on the spine, and the summaries
read "Not reached: step 5 issue intake" while about sixty issues sat unlabelled, the oldest for
three weeks. Meanwhile step 8 joined the spine and wrote new sections from scans of the game.

So the fire was short of supply and writing it from scratch, with the operator's own requests
sitting unread in GitHub. An issue is the cheapest supply there is: someone has already found
and described the work. When step 8 joins the spine, it takes untriaged issues first.

The five-issue stop keeps one fire from spending its spine on a run of issues that are all `ops`
or to be closed. Those are still triaged, so the next fire starts further down the list. A full
backlog leaves step 5 as fill. Then no fire is short of supply, and the brake and band apply
as before.
