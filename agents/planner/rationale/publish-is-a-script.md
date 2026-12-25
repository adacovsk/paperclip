# Why publishing is a script, and the Dispatcher finishes it

**Justifies:** *It merges `origin/main`, runs every project guard the roadmap can break, pushes, opens the PR* (Run step 7)

The roadmap on `main` stood still for a day and a half while fires kept running. They triaged
issues, labelled them as roadmapped and filed tasks. None of their roadmap commits reached the
remote, and nothing reported it, because each fire's own tasks still closed.

Publishing was seven steps by hand at the end of a fire with a hard time limit, and two of them
were the project's full gate: once as `verify`, once more in the pre-push hook. A prune rewrites
the section baseline under `scripts/`, so that gate also ran the guard test suites and the asset
build. On an idle four-core machine that is several minutes for the pair, and more beside a dozen
Workers. Runs were already hitting their time limit, and a fire near it commits, starts the gate
and is killed.

The gate also failed for reasons no roadmap edit could cause or fix. A generated picture on `main`
went stale, the asset build failed on it, and every roadmap publish was refused until a repair
landed three hours later.

So the script checks what a roadmap diff can break, which is the guards its paths select, in about
a minute, and compares a failure with `main` before calling it the roadmap's. The hook is skipped
because the script has already run its part of it.

The Dispatcher runs the same script when commits are off `main` and no Planner run is live. The
Planner wakes on demand, so without that a killed fire's commits waited for a wake that might not
come for days. It has no model, so it retries for free, and a refusal it cannot fix becomes one
task for the Planner instead of a silence.
