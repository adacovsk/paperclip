# Pipeline Roles

This is the cross-role contract for the agent pipeline: who does what, so the role
specs can't drift apart. Each role's full procedure is in `{role}/INSTRUCTIONS.md`.
The reasons behind individual rules are in `{role}/rationale/`. The Dispatcher has
no INSTRUCTIONS file because it runs no model; its contract is the docstring at the
top of `dispatcher/dispatch.py`. <!-- privacy-ok: the pipeline's own scripts, not project source -->

The pipeline runs against one target repository, read from `PAPERCLIP_PROJECT`.
Task work happens in per-task worktrees under
`$PAPERCLIP_PROJECT/.paperclip/worktrees/{id}`, each on branch `task/{id}`.

## Roles

```
Operator (human: sets direction, reviews and merges task PRs)
  Planner       — on assignment   — owns the roadmap; files backlog; triages GitHub issues; tunes agent configs
  Coordinator   — :15 and :45     — promotes backlog, allocates worktrees, advances what needs judgment, landing and merge sweeps
  Dispatcher    — :10 and :40, and every stage-completion or sentinel wake — no model; advances the board mechanically, and publishes roadmap commits a dead Planner run left
    Worker      — on assignment   — implements the task; commits to task/{id}; never pushes
    Reviewer    — on assignment   — correctness review of the Worker's diff; commits fixes; never pushes
    Architect   — on assignment   — the build gate: builds, fixes what its task broke, lands
  Tester        — 02:00           — clippy -D warnings (both feature sets) and every test target on origin/main
  Facilitator   — 20:45           — pipeline health; missed wakes, stuck tasks, stale branches
```

Times are America/Denver. The routine triggers in Paperclip are the source of
truth (`PATCH /api/routine-triggers/{id}`), and the target project's `CLAUDE.md`
records why each is set where it is. The Facilitator's nightly fire runs just after
the weekly usage-limit reset, because the slot before the reset has the least quota
left in the week.

**How each role is woken:**

- **Worker, Reviewer and Architect** have no routine. Setting the assignee is the
  wake (`wakeOnDemand`). A comment never re-fires one. To re-dispatch, toggle the
  assignee through `null`.
- **The Planner** is woken by assignment only. Its demand signal is the
  Coordinator's `Backlog low` task.
- **The Dispatcher** has a routine. The server also routes every stage-completion
  wake to the agent with role `dispatcher`, falling back to the Coordinator only
  while the Dispatcher is paused, terminated or awaiting approval.
  `architect/sentinel-callback.sh` wakes the Dispatcher when a build result is
  readable.
- **The Coordinator** has a routine. Between fires, the Dispatcher wakes it with a
  `dispatcher_handoff` wake listing only the tasks that need judgment.
- **The Tester's** routine fire launches `tester/run-nightly.sh` detached and exits.
  The script wakes it a second time when the result is ready.

## Matrix: who does what

| Action | Worker | Reviewer | Architect | Dispatcher | Coordinator | Planner | Tester | Facilitator |
|---|---|---|---|---|---|---|---|---|
| Edit project code | ✓ | ✓ | ✓ ¹ | — | — | — | — | — |
| Edit the roadmap | — | — | — | — | — | ✓ ² | — | — |
| Edit subsystem `CLAUDE.md` | — | — | — | — | — | ✓ | — | — |
| Edit `agents/**` specs | — | — | — | — | — | ✓ ³ | — | files a followup |
| Run cargo (never on this box with the cloud lane on) | — | — | ✓ | via scripts ⁴ | — | — | ✓ ⁵ | — |
| Commit to `task/{id}` | ✓ | ✓ | ✓ | — | merge commit only ⁶ | — | — | — |
| Push `task/{id}` and open its PR | — | — | ✓ | ✓ (`land.sh`) | ✓ (landing sweep) | — | — | — |
| Merge a task PR | — | — | — | main-repair only ¹⁰ | — | — | — | — |
| Merge `planner/roadmap` | — | — | — | ✓ (`publish-roadmap.sh`) | — | ✓ (same script) | — | — |
| Delete a remote `task/*` branch | — | — | — | — | ✓ (after merge) | — | — | ✓ ⁷ |
| `git worktree add` / `remove` | — | — | — | ✓ (`promote.py`) | ✓ | own worktree | own worktree | — | <!-- privacy-ok: the pipeline's own scripts, not project source -->
| Create Paperclip tasks | — | files issues | — | ✓ ⁸ | ✓ | ✓ (backlog) | — | ✓ (followups) |
| PATCH status or assignee | — | own task | — ⁹ | any, mechanically | any | own task | own task | any, to unstick |
| Paperclip API | none | `paperclip` skill | none | direct HTTP | `paperclip` skill | `paperclip` skill | `paperclip` skill | `paperclip` skill |
| `gh` | — | — | ✓ | ✓ | ✓ | ✓ | issues only | ✓ |
| Network | — | — | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |

Only the operator merges task PRs, except a main-repair (¹⁰) and a group that passed (¹¹), which the Dispatcher's scripts merge, and nobody commits to `main` directly.

1. Only to fix errors its own task caused, or anything on `main` for a main-repair task.
2. The roadmap has exactly one writer, the `planner/roadmap` branch. The target project's guards fail any task branch, or any other `planner/*` branch, that touches it. The Planner merges its own roadmap PR through `planner/publish-roadmap.sh`, which has the cloud run every project guard a roadmap diff can break, because the Coordinator promotes from `main` and an unmerged roadmap restocks nothing. The Dispatcher runs the same script on commits a dead Planner run left behind; it writes none itself. This is the only self-merge, and it never extends to a branch carrying code.
3. Only through its own `planner/agents` worktree of this repo. The operator merges that PR; the Planner never self-merges it.
4. The Dispatcher runs no cargo itself. It starts builds through `architect/relaunch-verify.sh` (cloud launches) and lands through `architect/land.sh`, whose push runs the pre-push hook.
5. Only through `tester/run-nightly.sh`, against its own detached worktree of `origin/main`, under `cargo-sem.sh`. It never builds a task branch.
6. The merge commit for a diverged PR in its landing sweep, plus the commits `coordinator/train-sync.sh` and `coordinator/merge-sweep.py` make. <!-- privacy-ok: the pipeline's own scripts, not project source -->
7. Only branches that are already merged, or have no diff against `main`.
8. Review and Verify subtasks, rebase tasks, one main-repair task when several verifies see the same red `main`, and the cancellation of tasks filed twice.
9. The Architect has no API access. It escalates by ending its run with `PAPERCLIP-ESCALATE: <reason>`, which the server turns into `blocked`.
10. A `task/*` PR, draft or ready, whose task is a main-repair (`ci-failure` label, `ci-fix:` title, or `Main-repair:` body line), as soon as it is pushed and GitHub reports it mergeable, through `architect/op-merge.sh`. It does not wait for its verify. A red `main` gates every other merge, and a repair can only cost a `main` that is already red. `op-merge.sh` still runs the checks that need no cargo (no suppression, no deleted file, the landing gate, in the cloud) and reaps the repair's build once it merges. A break the repair missed is found by the next verifies' base-red markers, which file the next repair.
11. An `op/group-<n>` PR, through `architect/op-merge.sh`, once its one build passed. Every PR in it was reviewed on its own, and the group holds fixes its build made, which no one reviewed. See *PRs are built in groups* for what stops it. `GROUP_AUTO_MERGE=0` on the Dispatcher leaves every group to the operator.

## Task lifecycle

```
backlog, unassigned                     ← Planner files it from the roadmap's active fronts on main
  → todo, Worker assigned               ← promote.py / Coordinator: worktree first, assignee last (the assignee write is the wake) <!-- privacy-ok: the pipeline's own scripts, not project source -->
  → blocked, unassigned, `hold` set     ← when it can't be dispatched yet
  → in_progress                         ← server, on the Worker's wake
  → in_review                           ← server, when the Worker exits
      branch pushed, draft PR opened         ← Dispatcher (publish-draft.sh), so the diff is readable from here on
      Review subtask (in_review, Reviewer)   ← Dispatcher
        → done                               ← Reviewer
      Verify subtask (in_review, Architect)  ← Dispatcher, for all work; data-only with nothing cargo reads gets the checks and no build
        → build: cloud lane, or local chain under cargo-sem.sh
        → {parent}.exit sentinel → sentinel-callback.sh wakes the Dispatcher
        → green: land.sh in the background, or the Architect's Landing block, or the Coordinator's landing sweep
             landing gate → push → PR → {parent}.landed
        → Verify done once the open PR carries the landed head
  → operator merges the PR (a main-repair: the Dispatcher, as soon as it is pushed; a PR in a group: with its group, once that passes)
  → done                                ← merge-sweep.py, gated on every branch commit being on origin/main; reaps the build, removes worktree and branches <!-- privacy-ok: the pipeline's own scripts, not project source -->
```

States are `backlog`, `todo`, `in_progress`, `in_review`, `blocked`, `done` and
`cancelled`. A closed, unmerged PR is the operator's decision, and the Coordinator
treats it as one.

**Holds.** A task that can't be dispatched yet carries a hold: the `hold` field on
the task, which names what releases it. Setting it is one write
(`PATCH {"hold": {"kind": …, "blockers": [<id>…], "note": "<why>"}}`): the server
parks the task `blocked` with no assignee, posts the `Held:` line to the thread,
and refuses a blocker that does not exist or is the task's own parent or
ancestor (which cannot land until the task finishes). Moving the task to another status
clears the hold.

- `until_merge`, naming tasks — released when every one is done or cancelled
- `until_pr`, naming tasks — released when every one has an open PR, or is closed
- `planner` — not `blocked`: `todo`, assigned to the Planner, whose only wake is that assignment
- `operator` — paperclip source fixes, rules/IP rulings, money/credentials/destructive remote changes only
- `worktree` — no worktree could be allocated
- `other` — a condition none of these fit, said in the note; nothing mechanical releases it

The Dispatcher releases the first two once their condition holds and hands a
`blocked` `planner` hold to the Planner. A hold written again on the same kind and
blockers after a release comes back `reheld`, and the Dispatcher no longer
releases that one on an open PR. The hold in force is the task's `hold`
(`GET /api/issues/<id>`), never something to recover from its comments.

**Build results** are sentinel files in `~/.cache/paperclip-verify/`, keyed by the
parent task id. In `{parent}.exit`:

| Code | Meaning |
|---|---|
| `0` | green |
| `1` | red |
| `64` | `cargo-sem.sh` refused a chained cargo call |
| `75` | the worktree lock timed out |
| `94` | superseded: the work is already on `main` |
| `95` | the cloud result was rejected at the trust boundary |
| `96` | environment fault |
| `97` | worktree missing |
| `98` | the base sync failed |
| `99` | inconclusive |
| `100` | the build was reaped |
| `137` | out of memory |

Each code has a rationale file under `architect/rationale/`.

The Dispatcher also records every result it routes on the task itself
(`GET /api/issues/<id>/builds`): the code and what it means, the lane, the commit
and base, the machine, and what the Dispatcher did with it. The sentinel file is
still what the pipeline routes on; the record is the same facts readable from the
task page and from another machine.

**PRs are built in groups.** With the cloud lane on, a finished PR waits up to 45 minutes
to be built with others. `architect/group_prs.py`, started by every Dispatcher sweep, <!-- privacy-ok: the pipeline's own scripts, not project source -->
merges up to eight that share no file onto one `op/group-<n>` branch, opens a PR for it,
and builds that once:

- green: `land.sh` marks the group's PR ready, and `architect/op-merge.sh` merges it at
  once, with every PR in it. It waits while `main` is red, while a member has new commits,
  a hold or a run on it, and while the group's PR is a draft, which is how the operator holds
  one. When `main` has changed since in something that can interact with it, it is built
  again with `main` merged in. After two of those the operator merges it, and a comment on
  the PR says so
- to leave a PR out, close it: the rest are built again in the same group PR
- red because of `main`: the group waits. `main` is to blame when another group or a build
  already blamed on `main` fails at the same location. The groups record the usual
  `.base-red` marker, which files the repair. Once `main` changes, it is merged in and the
  group is built again
- red for its own reasons: it goes back to the cloud lane to be fixed in the group, at most
  twice. Still red after that, the PR whose files the errors are in leaves and is built
  alone, and the rest are built again in the same group PR. When the errors name no one PR,
  half the group moves to a new group
- a member with new commits has them merged in once they are reviewed. One that closes, or
  is being worked on again, leaves
- a fix pushed to the group's branch is kept and built
- a PR in a group is built, landed and judged by nothing else (`{parent}.grouped`)

A group's PR is closed only when fewer than two PRs are left in it, or when it could not be
sent to be built for six hours.

`group_prs.py status` lists the groups. <!-- privacy-ok: the pipeline's own scripts, not project source --> A main-repair, a dependency bump and a
`Priority-verify:` task are built alone at once.

**The Dispatcher acts on these without a model:**

- it relaunches a first `99` or `75`
- it resumes a dead cloud watcher
- it rebuilds when the freshness check says `main`'s advance reaches the branch
- it lands a green cloud build with `land.sh`, at most `DISPATCH_LAND_MAX_RUNNING` at a time

It wakes the Architect once per sentinel for anything else.

## Builds

- **One semaphore.** Every cargo call goes through `architect/cargo-sem.sh`, a FIFO
  slot semaphore. Its slot count is `min(physical cores − 1, memory slots)`, unless
  `CARGO_SEM_SLOTS` is set, and it publishes the ceiling to `/tmp/cargo-sem.slots`.
  The Architect's `maxConcurrentRuns` is deliberately higher than the slot count,
  so model work (reading errors, fixing, committing) overlaps the builds. To add
  build parallelism, raise the slots, not the run count.
- **Nothing is built or checked on this box while the cloud lane is on**, except the
  Tester's nightly. Every check is a cloud run, and a merge waits for its verdict:
  - a task, or a group: `cloud-verify.sh offload`. A `data-only` task whose diff holds
    nothing cargo reads (`reads-cargo.sh`) gets the project's checks alone, on retries too
  - a head synced at landing: the same, gate only
  - a main-repair before it merges, and the Planner's roadmap commits:
    `cloud-verify.sh gate <name> <sha>`, which answers green, red, out or not checked. Only
    green merges
  - Workers run no guard and no test. The cloud run starts with them
  `cargo-sem.sh` refuses while `ARCHITECT_CLOUD_LANE=1`. The nightly stays because it runs
  when nobody uses the machine, and because its speed check compares builds on one box.
- **Detached, never waited on.** Builds run detached and write a sentinel when they
  finish. No model run polls a build.
- **The cloud lane** is on when `ARCHITECT_CLOUD_LANE=1` is set on the Architect.
  It is open while `architect/cloud-pace.py` prints `1`, which means session and <!-- privacy-ok: the pipeline's own scripts, not project source -->
  weekly usage are under their ceilings; an unreadable meter counts as closed. The
  VM publishes only to `cloud-verify/<task>/<sha>`. This box accepts the work only
  if it:
  - descends from the launched head
  - stays inside the task's files or generated schemas
  - adds no suppressions and deletes nothing
  - passes the local gate

  The VM never pushes a task branch or opens a PR.
- **Freshness.** When `main` moves under a green branch,
  `architect/freshness_interaction.py` decides whether to rebuild. It rebuilds only <!-- privacy-ok: the pipeline's own scripts, not project source -->
  if the two changes interact through a build-wide file, a shared file, a shared
  data set, the code that reads that data, or a shared symbol. Any error counts as
  "rebuild".
- **Worker and Reviewer concurrency** is set by `coordinator/pace-scale.py --apply` <!-- privacy-ok: the pipeline's own scripts, not project source -->
  on every Coordinator fire. Never set it by hand.

## Skills and permissions

| Role | Adapter | Skills | `dangerouslySkipPermissions` |
|---|---|---|---|
| Worker | `claude_local` | none | true |
| Reviewer | `claude_local` | `paperclip` | true |
| Architect | `claude_local` | none | true |
| Coordinator | `claude_local` | `paperclip`, `paperclip-create-agent` | true |
| Planner | `claude_local` | `paperclip` | true |
| Facilitator | `claude_local` | `paperclip` | true |
| Tester | `claude_local` | `paperclip` | true |
| Dispatcher | `process` (`python3 dispatch.py`) | n/a | n/a | <!-- privacy-ok: the pipeline's own scripts, not project source -->

There is one agent per role; concurrency comes from `maxConcurrentRuns`. Workers
have no skills because the adapter puts the task into their prompt, and
`PAPERCLIP_API_URL`/`PAPERCLIP_API_KEY` are injected only for agents that hold the
`paperclip` skill.

Every model role runs with skip-permissions, the Worker included. A headless run
that raises a permission prompt stalls until it times out and the task fails, and
that is true whether or not the agent holds a skill. Sandboxing the Worker would be
a change to how the pipeline runs, not a correction to this table.

## Rules for every role

- Never commit directly to `main`, and never merge a task PR.
- Never force-push, and never skip git hooks. `architect/cloud-verify.sh` has the
  only exceptions, and both are leased on the head this box launched:
  - The offload push is `--no-verify`, because it is only the VM's input. The VM
    runs the guards, and acceptance re-runs them here.
  - A resolve-mode result is published with `--force-with-lease`, because it
    rewrites the branch.
- Run cargo only as the matrix allows.
- Never edit another role's `INSTRUCTIONS.md`. The Planner edits them through its own worktree; everyone else files a followup.
- No raw `curl` against the Paperclip API from a model role. Use the `paperclip` skill.
- Pair every status PATCH with a comment saying why. Never revert a block someone else wrote, except to release a hold whose condition has been met.
- "Landed" means merged into `origin/main`, checked with `git merge-base --is-ancestor`. A pushed branch is not landed.
- A claim that something doesn't exist must cite `origin/main`, not the task branch.

## Authoring these specs

- **Reference another section or step by name, never by number.** Write
  "Coordinator's landing sweep", not "Coordinator step 3". Numeric pointers carry
  no instruction, and they rot silently the moment a list is reordered. A numbered
  list that *defines* a procedure keeps its numbers. The exceptions are the stable
  `Step 0` precondition-gate convention, and references into versioned external
  specs.
- **No private references.** This directory is public. Don't write tracker ids, PR or issue numbers from the target project,
  its repository name, or its module filenames. Keep the lesson and drop the
  identifier. `pnpm check:agent-privacy` enforces this by shape. A line that is
  genuinely generic opts out with `<!-- privacy-ok: why -->`.
- **Rules go in INSTRUCTIONS; reasons go in rationale.** Each rationale file quotes
  the rule it justifies under `**Justifies:**`. `pnpm check:agent-rationale` fails
  on a broken link, an orphan file, or a quote that no longer appears in the
  INSTRUCTIONS.
- **Check ancestry with `git merge-base --is-ancestor`.** `git branch --contains`
  with a remote ref as its pattern matches only local branch names, so it always
  comes back empty. `pnpm check:agent-git` fails on that shape.
