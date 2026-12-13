/**
 * Dispatch drain: while it is on, no queued run is started.
 *
 * A server restart kills every run in flight (their children are tracked, not
 * detached), so `scripts/deploy.sh --wait N` holds the restart until nothing is
 * running. Waiting alone rarely got there: the pipeline dispatches continuously,
 * so a run finishing was replaced by a new one, and a deploy that waited an hour
 * still found four runs in flight and killed them. A drain stops the
 * replacements: wakes still queue as usual, nothing new starts, the runs already
 * going finish, and the count the restart would kill reaches zero.
 *
 * Process-local on purpose. The drain exists to end at a restart, and a restart
 * ends it by construction: the new process boots with no drain and
 * `resumeQueuedRuns` starts everything that queued while it was on. Persisting
 * it would let a crashed deploy leave dispatch frozen across boots.
 *
 * Bounded on purpose. Every drain has a deadline, so a deploy that dies while
 * waiting (its terminal closed, its session ended) does not leave the instance
 * dispatching nothing. At the deadline, or when the drain is lifted, `onEnd`
 * runs to start what queued in the meantime.
 */

/** The longest drain one request may ask for. */
export const MAX_DRAIN_MINUTES = 6 * 60;

export interface DispatchDrainState {
  since: string;
  until: string;
  reason: string | null;
}

let state: { since: Date; until: Date; reason: string | null } | null = null;
let timer: ReturnType<typeof setTimeout> | null = null;
let onEnd: (() => Promise<unknown> | unknown) | null = null;

/** True while a drain is on; a drain past its deadline is ended here. */
export function isDraining(now: number = Date.now()): boolean {
  if (!state) return false;
  if (now >= state.until.getTime()) {
    endDrain();
    return false;
  }
  return true;
}

export function drainState(): DispatchDrainState | null {
  if (!isDraining() || !state) return null;
  return { since: state.since.toISOString(), until: state.until.toISOString(), reason: state.reason };
}

/**
 * Turn the drain on for `minutes` from now. Asking again while it is on moves
 * the deadline and keeps the original start, so a deploy that re-asks does not
 * hide how long dispatch has been held.
 */
export function startDrain(opts: {
  minutes: number;
  reason?: string | null;
  onEnd: () => Promise<unknown> | unknown;
}): DispatchDrainState {
  const now = new Date();
  const until = new Date(now.getTime() + opts.minutes * 60_000);
  state = { since: state?.since ?? now, until, reason: opts.reason ?? null };
  onEnd = opts.onEnd;
  if (timer) clearTimeout(timer);
  timer = setTimeout(() => endDrain(), until.getTime() - now.getTime());
  // A pending deadline must never keep the process alive on shutdown.
  timer.unref?.();
  return { since: state.since.toISOString(), until: until.toISOString(), reason: state.reason };
}

/** Lift the drain. Returns false when none was on. */
export function endDrain(): boolean {
  if (!state) return false;
  state = null;
  if (timer) clearTimeout(timer);
  timer = null;
  const resume = onEnd;
  onEnd = null;
  // Detached: the drain is read from inside the dispatch path (`claimQueuedRun`
  // holds an agent's start lock), and resuming from there would re-enter it.
  if (resume) {
    setImmediate(() => {
      void Promise.resolve()
        .then(resume)
        .catch(() => undefined);
    });
  }
  return true;
}
