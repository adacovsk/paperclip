import fs from "node:fs/promises";
import path from "node:path";
import { execFile as execFileCallback } from "node:child_process";
import { AsyncLocalStorage } from "node:async_hooks";
import { promisify } from "node:util";
import { and, asc, desc, eq, gt, gte, inArray, ne, or, sql } from "drizzle-orm";
import type { Db } from "@paperclipai/db";
import { HEARTBEAT_RUN_LIST_DEFAULT_LIMIT, type BillingType } from "@paperclipai/shared";
import {
  agents,
  agentRuntimeState,
  agentTaskSessions,
  agentWakeupRequests,
  heartbeatRunEvents,
  heartbeatRuns,
  issueComments,
  issues,
  projects,
  projectWorkspaces,
} from "@paperclipai/db";
import { conflict, notFound } from "../errors.js";
import { logger } from "../middleware/logger.js";
import { publishLiveEvent } from "./live-events.js";
import { getRunLogStore, type RunLogHandle } from "./run-log-store.js";
import { getServerAdapter, runningProcesses } from "../adapters/index.js";
import { isDraining } from "./dispatch-drain.js";
import type { AdapterExecutionResult, AdapterInvocationMeta, AdapterSessionCodec, UsageSummary } from "../adapters/index.js";
import { createLocalAgentJwt } from "../agent-auth-jwt.js";
import { parseObject, asBoolean, asNumber, appendWithCap, MAX_EXCERPT_BYTES } from "../adapters/utils.js";
import { costService } from "./costs.js";
import { skillService } from "./skills.js";
import { budgetService, type BudgetEnforcementScope } from "./budgets.js";
import { secretService } from "./secrets.js";
import { resolveDefaultAgentWorkspaceDir, resolveManagedProjectWorkspaceDir } from "../home-paths.js";
import { summarizeHeartbeatRunResultJson } from "./heartbeat-run-summary.js";
import { noSkillRunOwnsTask, resolveNoSkillCompletionStatus } from "./no-skill-completion-status.js";
import { branchAdvancedDuringRun, parseLsRemoteHead, shouldWakeNextMover } from "./stage-completion-wake.js";
import { escalationBlockExpectedStatus, extractRunResultText, planNoSkillRunReport } from "./no-skill-run-report.js";
import { renderOperatorNotes } from "./operator-notes.js";
import { logActivity } from "./activity-log.js";
import { resolveSubtaskWakeTarget, summarizeOpenChildren } from "./subtask-wake-target.js";
import { stageDispatcherIdFor } from "./coordinator-lookup.js";
import { usageLimitFromResult } from "./usage-limit.js";
import { isSweepWakeReason, wakeCoalesceScope } from "./sweep-wake-scope.js";
import {
  buildWorkspaceReadyComment,
  cleanupExecutionWorkspaceArtifacts,
  ensureRuntimeServicesForRun,
  persistAdapterManagedRuntimeServices,
  realizeExecutionWorkspace,
  releaseRuntimeServicesForRun,
  sanitizeRuntimeServiceBaseEnv,
} from "./workspace-runtime.js";
import { issueService } from "./issues.js";
import { executionWorkspaceService } from "./execution-workspaces.js";
import { workspaceOperationService } from "./workspace-operations.js";
import {
  buildExecutionWorkspaceAdapterConfig,
  gateProjectExecutionWorkspacePolicy,
  issueExecutionWorkspaceModeForPersistedWorkspace,
  parseIssueExecutionWorkspaceSettings,
  parseProjectExecutionWorkspacePolicy,
  resolveExecutionWorkspaceMode,
} from "./execution-workspace-policy.js";
import { instanceSettingsService } from "./instance-settings.js";
import { redactCurrentUserText, redactCurrentUserValue } from "../log-redaction.js";
import {
  hasSessionCompactionThresholds,
  resolveSessionCompactionPolicy,
  type SessionCompactionPolicy,
} from "@paperclipai/adapter-utils";

const MAX_LIVE_LOG_CHUNK_BYTES = 8 * 1024;
const HEARTBEAT_MAX_CONCURRENT_RUNS_DEFAULT = 1;
const HEARTBEAT_MAX_CONCURRENT_RUNS_MAX = 10;
const LATEST_RUN_WINDOW_MS = 24 * 60 * 60 * 1000;
const DEFERRED_WAKE_CONTEXT_KEY = "_paperclipWakeContext";
const DETACHED_PROCESS_ERROR_CODE = "process_detached";
// Invocation source for runs whose work executes entirely outside this process,
// with no adapter child to track: the Architect's detached `cargo-sem.sh` builds.
// The wrapper opens the run when it wins a slot and closes it when the build
// exits, which is the ONLY thing that settles such a run — see the reaper
// exemption below for why this must never be reaped or retried.
export const DETACHED_INVOCATION_SOURCE = "detached_external";
// Marker written on in-flight runs when the server is shutting down, *before* it
// SIGTERMs their child processes. Without it the next boot's reaper can only say
// "child pid N is no longer running", which reads like the child died on its own
// and sent an investigation after OOM / SDK stream drops. The actual cause of
// every clustered `process_lost` observed so far is us: a restart (a `tsx watch`
// reload on any edited server file, or an operator restart) killing live runs.
const SHUTDOWN_INTERRUPT_ERROR_CODE = "process_lost_shutdown";
// Retries a run may consume when each loss was a server restart. Bounded so a
// run that somehow takes the server down with it cannot be re-queued forever.
const PROCESS_LOSS_RESTART_RETRY_MAX = 4;
// Hard ceiling on `adapter.execute` so a hung adapter (child process never exits, never emits close)
// can't wedge the awaiting promise indefinitely. The watchdog rejects the awaited promise; the
// adapter's child process is terminated separately by the reaper. Tunable via env.
const HEARTBEAT_RUN_HARD_TIMEOUT_MS = Math.max(
  60_000,
  Number(process.env.HEARTBEAT_RUN_HARD_TIMEOUT_MS) || 60 * 60 * 1000,
);

// Minimum gap between chain-wakes that target the SAME task.
//
// The AA-1611 guard below already suppresses a chain-wake after a run that made
// zero tool calls. It does not catch the expensive case: a run that legitimately
// works — checks its build sentinel, finds the build still compiling, and exits
// exactly as its state machine says — is indistinguishable from progress by turn
// count, so the chain wakes it straight back. With two such tasks the chain
// ping-pongs between them. Measured: 47 runs in 16 minutes, every one 15-27s,
// every one `succeeded`, every one doing nothing, at ~$86/hour.
//
// Cost per poll *grows* while it spins: the session is reused, so each no-op run
// appends to the context the next one must re-read (cachedInputTokens climbing,
// +40% per-run cost across one episode). Both observed loops ended only when the
// tasks reached terminal states — the loop itself was unbounded.
//
// A cooldown, not a counter: the legitimate signal that a detached build has
// finished is the sentinel callback, which is unaffected by this. This only
// bounds the *speculative* re-ask. The default is a policy choice, not a
// measurement — 5 minutes turns ~170 polls/hour/task into ~12 while staying far
// below the 20-70 minute build times that make the re-ask pointless.
const CHAIN_WAKE_MIN_INTERVAL_MS = Math.max(
  0,
  Number(process.env.CHAIN_WAKE_MIN_INTERVAL_MS) || 5 * 60 * 1000,
);

// How long a *queued* run may hold an issue's execution lock before the lock is
// aged out.
//
// Nothing else bounds it. `resumeQueuedRuns` is called only at server start, and
// `startNextQueuedRunForAgent` refuses while the agent is paused, terminated, or
// already at `maxConcurrentRuns` — so a queued run can sit indefinitely.
// `reapOrphanedRuns` deliberately skips `queued`, the wake path's own expiry only
// fires for a run that has *left* queued/running, and
// `releaseIssueExecutionAndPromote` only fires when a run terminates. A run that
// never starts therefore holds the lock forever, and every assignment wake for
// that issue is deferred against it — the issue reads as an ordinary assigned
// `todo` while being undispatchable, which is the AA-6096 shape.
//
// `running` is deliberately NOT aged out here: that is the reaper's job, and
// expiring a live run's lock would double-dispatch work that is in flight. A
// queued run is executing nothing by definition, so releasing its lock cannot
// duplicate anything — at worst the run later starts and re-locks.
const STALE_QUEUED_EXECUTION_LOCK_MS = Math.max(
  60_000,
  Number(process.env.STALE_QUEUED_EXECUTION_LOCK_MS) || 15 * 60 * 1000,
);

/**
 * Read the head of `branch` on origin from `repo`.
 *
 * `{ sha }` on a successful listing (`sha: null` when the branch is absent,
 * which `--exit-code` reports as exit 2), `null` when git could not answer.
 * Callers that need to fail closed treat both `null` and `sha: null` as "not on
 * origin"; the stage-completion wake treats `null` as "unknown".
 */
async function readOriginBranchHead(
  repo: string,
  branch: string,
  onMiss?: (exitCode: number | undefined) => void,
): Promise<{ sha: string | null } | null> {
  try {
    const { stdout } = await execFile("git", ["-C", repo, "ls-remote", "--exit-code", "--heads", "origin", branch], {
      timeout: 30_000,
    });
    const sha = parseLsRemoteHead(stdout, branch);
    if (sha === null) onMiss?.(2);
    return { sha };
  } catch (err: unknown) {
    const exitCode = (err as { code?: number }).code;
    onMiss?.(exitCode);
    return exitCode === 2 ? { sha: null } : null;
  }
}

/**
 * Chain-wake candidate guard: an `in_review` task is selectable only while a
 * non-terminal child stage of it is assigned to *this* agent.
 *
 * `in_review` means this agent's own stage is finished — the branch is
 * committed and the next stage (Review, Verify) or a human merge owns the task.
 * Re-waking its owner cannot advance it: the agent re-reads the branch, finds
 * its work already committed, writes a no-op, and exits. `in_review` also sorts
 * *ahead* of `todo` in the candidate ordering below, so such a task is picked in
 * preference to real queued work, and the cooldown only paces the re-ask rather
 * than ending it.
 *
 * Two arms, from two measurements:
 *
 *  - AA-2966 — a live child owned by a *different* agent. The parent is waiting
 *    on that child by definition. One Worker task absorbed 28 such wakes in
 *    three days (its own run log named it the "seventeenth identical
 *    dispatch"), and 147 of 200 Worker runs in that window were sub-40s no-ops.
 *
 *  - AA-4004 — *no* open child at all, which the first arm cannot see: it
 *    catches the case where someone else is working and misses the case where
 *    nobody is. Measured over 200 runs, 46 of 75 Worker runs were sub-40s
 *    no-ops; 23 were `queue.chain`, and every top offender was `in_review` with
 *    no open child. One of them (AA-5851) had already *merged* and was still
 *    being chain-woken, because its status was never PATCHed off `in_review`.
 *
 * Keeping the own-child case selectable is what preserves re-dispatch for the
 * no-skill Architect that commits without landing (see the chain-wake comment
 * below): that task carries its own non-terminal verify subtask, so it stays a
 * candidate while a foreign-owned or childless one does not.
 *
 * The other guards cannot cover either arm: `ne(issues.id, issueId)` only
 * blocks re-selecting the task just processed, and the no-progress guard needs
 * `num_turns <= 1`, while a Worker no-op checks out the branch and runs git
 * before reporting, so it always clears that bar. A child's own
 * `subtask.completed` callback is what legitimately re-wakes these parents.
 *
 * An own child that is itself parked `in_review` is not a live stage either:
 * it is the same finished-and-waiting shape as the parent, one level down. A
 * Worker's follow-up or rebase subtask parks that way under its in_review
 * parent, and counting it kept the parent selectable — one such parent was
 * chain-woken five times in an hour, each run reporting the task already did
 * everything it asked. `summarizeOpenChildren` applies the same rule to the
 * subtask-completion wake.
 */

export function inReviewOnlyWhenOwnStageIsLive(agentId: string) {
  return sql`NOT (
    ${issues.status} = 'in_review'
    AND (
      EXISTS (
        SELECT 1 FROM ${issues} AS child
        WHERE child.parent_id = ${issues.id}
          AND child.status NOT IN ('done', 'cancelled')
          AND child.assignee_agent_id IS DISTINCT FROM ${agentId}
      )
      OR NOT EXISTS (
        SELECT 1 FROM ${issues} AS own_child
        WHERE own_child.parent_id = ${issues.id}
          AND own_child.status NOT IN ('done', 'cancelled', 'in_review')
          AND own_child.assignee_agent_id = ${agentId}
      )
    )
  )`;
}

export interface RunWatchdog {
  promise: Promise<never>;
  abort: (reason: string) => void;
  /**
   * Restart the timeout from now. Returns false if the watchdog has already
   * fired or been aborted (the race is over; there is nothing left to extend).
   *
   * Exists for work that queues outside this process: an Architect's cargo
   * build waits on a FIFO slot semaphore, and the timer would otherwise bill
   * that queue wait against the build itself (AA-2917).
   */
  restart: () => boolean;
  cleanup: () => void;
}

/**
 * Format a millisecond duration as a compact human-readable string
 * (e.g. 7_200_000 → "2h", 90_000 → "1m 30s"). Operator-facing timeout
 * messages read in ms are unparseable at a glance — surface h/m/s instead.
 */
export function formatDurationMs(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return `${ms}ms`;
  if (ms < 1000) return `${ms}ms`;
  const totalSeconds = Math.floor(ms / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const parts: string[] = [];
  if (hours > 0) parts.push(`${hours}h`);
  if (minutes > 0) parts.push(`${minutes}m`);
  if (seconds > 0) parts.push(`${seconds}s`);
  return parts.join(" ") || "0s";
}

/**
 * Build a watchdog that races `adapter.execute`. The returned `promise` rejects
 * when either the timeout fires or `abort()` is called externally (e.g. by the
 * reaper after detecting a dead child PID). `cleanup()` clears the timer; call
 * it in `finally` regardless of which side of the race won. Exported for unit
 * tests — production callers go through `executeRun`.
 */
export function createRunWatchdog(opts: {
  timeoutMs: number;
  onAbort?: (reason: string) => void;
  onRestart?: () => void;
}): RunWatchdog {
  let watchdogReject: ((err: Error) => void) | null = null;
  const promise = new Promise<never>((_resolve, reject) => {
    watchdogReject = reject;
  });
  const abort = (reason: string) => {
    if (!watchdogReject) return;
    const reject = watchdogReject;
    watchdogReject = null;
    opts.onAbort?.(reason);
    reject(Object.assign(new Error(reason), { code: "watchdog_aborted" }));
  };
  const fire = () =>
    abort(`adapter execute exceeded hard timeout (${formatDurationMs(opts.timeoutMs)})`);
  let timer = setTimeout(fire, opts.timeoutMs);
  const restart = () => {
    // watchdogReject is nulled by abort(), so this also encodes "already fired".
    if (!watchdogReject) return false;
    clearTimeout(timer);
    timer = setTimeout(fire, opts.timeoutMs);
    opts.onRestart?.();
    return true;
  };
  return {
    promise,
    abort,
    restart,
    cleanup: () => clearTimeout(timer),
  };
}
const startLocksByAgent = new Map<string, Promise<void>>();
const REPO_ONLY_CWD_SENTINEL = "/__paperclip_repo_only__";
const MANAGED_WORKSPACE_GIT_CLONE_TIMEOUT_MS = 10 * 60 * 1000;
const execFile = promisify(execFileCallback);
const SESSIONED_LOCAL_ADAPTERS = new Set([
  "claude_local",
  "codex_local",
  "cursor",
  "gemini_local",
  "opencode_local",
  "pi_local",
]);

function deriveRepoNameFromRepoUrl(repoUrl: string | null): string | null {
  const trimmed = repoUrl?.trim() ?? "";
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    const cleanedPath = parsed.pathname.replace(/\/+$/, "");
    const repoName = cleanedPath.split("/").filter(Boolean).pop()?.replace(/\.git$/i, "") ?? "";
    return repoName || null;
  } catch {
    return null;
  }
}

async function ensureManagedProjectWorkspace(input: {
  projectId: string;
  repoUrl: string | null;
}): Promise<{ cwd: string; warning: string | null }> {
  const cwd = resolveManagedProjectWorkspaceDir({
    projectId: input.projectId,
    repoName: deriveRepoNameFromRepoUrl(input.repoUrl),
  });
  await fs.mkdir(path.dirname(cwd), { recursive: true });
  const stats = await fs.stat(cwd).catch(() => null);

  if (!input.repoUrl) {
    if (!stats) {
      await fs.mkdir(cwd, { recursive: true });
    }
    return { cwd, warning: null };
  }

  const gitDirExists = await fs
    .stat(path.resolve(cwd, ".git"))
    .then((entry) => entry.isDirectory())
    .catch(() => false);
  if (gitDirExists) {
    return { cwd, warning: null };
  }

  if (stats) {
    const entries = await fs.readdir(cwd).catch(() => []);
    if (entries.length > 0) {
      return {
        cwd,
        warning: `Managed workspace path "${cwd}" already exists but is not a git checkout. Using it as-is.`,
      };
    }
    await fs.rm(cwd, { recursive: true, force: true });
  }

  try {
    await execFile("git", ["clone", input.repoUrl, cwd], {
      env: sanitizeRuntimeServiceBaseEnv(process.env),
      timeout: MANAGED_WORKSPACE_GIT_CLONE_TIMEOUT_MS,
    });
    return { cwd, warning: null };
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    throw new Error(`Failed to prepare managed checkout for "${input.repoUrl}" at "${cwd}": ${reason}`);
  }
}

const heartbeatRunListColumns = {
  id: heartbeatRuns.id,
  agentId: heartbeatRuns.agentId,
  invocationSource: heartbeatRuns.invocationSource,
  triggerDetail: heartbeatRuns.triggerDetail,
  status: heartbeatRuns.status,
  startedAt: heartbeatRuns.startedAt,
  finishedAt: heartbeatRuns.finishedAt,
  error: heartbeatRuns.error,
  wakeupRequestId: heartbeatRuns.wakeupRequestId,
  exitCode: heartbeatRuns.exitCode,
  signal: heartbeatRuns.signal,
  usageJson: heartbeatRuns.usageJson,
  resultJson: heartbeatRuns.resultJson,
  sessionIdBefore: heartbeatRuns.sessionIdBefore,
  sessionIdAfter: heartbeatRuns.sessionIdAfter,
  logStore: heartbeatRuns.logStore,
  logRef: heartbeatRuns.logRef,
  logBytes: heartbeatRuns.logBytes,
  logSha256: heartbeatRuns.logSha256,
  logCompressed: heartbeatRuns.logCompressed,
  stdoutExcerpt: sql<string | null>`NULL`.as("stdoutExcerpt"),
  stderrExcerpt: sql<string | null>`NULL`.as("stderrExcerpt"),
  errorCode: heartbeatRuns.errorCode,
  externalRunId: heartbeatRuns.externalRunId,
  processPid: heartbeatRuns.processPid,
  processStartedAt: heartbeatRuns.processStartedAt,
  retryOfRunId: heartbeatRuns.retryOfRunId,
  processLossRetryCount: heartbeatRuns.processLossRetryCount,
  contextSnapshot: heartbeatRuns.contextSnapshot,
  createdAt: heartbeatRuns.createdAt,
  updatedAt: heartbeatRuns.updatedAt,
} as const;

function appendExcerpt(prev: string, chunk: string) {
  return appendWithCap(prev, chunk, MAX_EXCERPT_BYTES);
}

function normalizeMaxConcurrentRuns(value: unknown) {
  const parsed = Math.floor(asNumber(value, HEARTBEAT_MAX_CONCURRENT_RUNS_DEFAULT));
  if (!Number.isFinite(parsed)) return HEARTBEAT_MAX_CONCURRENT_RUNS_DEFAULT;
  return Math.max(HEARTBEAT_MAX_CONCURRENT_RUNS_DEFAULT, Math.min(HEARTBEAT_MAX_CONCURRENT_RUNS_MAX, parsed));
}

// How long one holder of the per-agent start lock may run before the next
// waiter stops waiting for it.
//
// The lock is a promise chain, so a holder that never settles is not slow — it
// is permanent. Every later waiter chains onto it, the periodic
// `resumeQueuedRuns` sweep included, so the one mechanism that exists to drive
// persisted queued work forward becomes another link in the dead chain. The
// agent still reports `idle` and its runs still read `queued`, which is what
// makes it invisible: a stalled queue and an empty one look identical.
//
// Capping the wait bounds how long one wedged holder can hide the queue. It is
// a backstop, not the fix, and the distinction is measured rather than assumed:
// overlap is safe for the slot count, because the critical section takes
// `pg_advisory_xact_lock` on the agent id and Postgres serializes it — but a
// holder wedged *while holding that advisory lock* has only moved the deadlock
// into the database, where the next holder blocks instead. What unblocks that
// case is `idle_in_transaction_session_timeout` (see `createDb`), which tears
// the stuck backend down; the run then fails and is retried by the periodic
// sweep. The re-entrancy check in `startNextQueuedRunForAgent` is what stops
// the cycle forming in the first place.
const AGENT_START_LOCK_MAX_HOLD_MS = Math.max(
  30_000,
  Number(process.env.AGENT_START_LOCK_MAX_HOLD_MS) || 5 * 60 * 1000,
);

// Agent ids whose start lock is held by a frame above this one, so a nested
// call can detect that awaiting it would deadlock against itself.
const heldAgentStartLocks = new AsyncLocalStorage<ReadonlySet<string>>();

function isHoldingAgentStartLock(agentId: string) {
  return heldAgentStartLocks.getStore()?.has(agentId) ?? false;
}

async function withAgentStartLock<T>(agentId: string, fn: () => Promise<T>) {
  const previous = startLocksByAgent.get(agentId) ?? Promise.resolve();

  // Wait for the previous holder, but not forever. A holder that wedged takes
  // the whole agent down with it otherwise.
  const gate = new Promise<void>((resolve) => {
    let settled = false;
    const finish = (timedOut: boolean) => {
      if (settled) return;
      settled = true;
      if (timedOut) {
        logger.error(
          { agentId, maxHoldMs: AGENT_START_LOCK_MAX_HOLD_MS },
          "agent start lock held past its cap; proceeding without the previous holder",
        );
      }
      clearTimeout(timer);
      resolve();
    };
    // `unref` so a pending cap never keeps the process alive on shutdown.
    const timer = setTimeout(() => finish(true), AGENT_START_LOCK_MAX_HOLD_MS);
    timer.unref?.();
    previous.then(() => finish(false), () => finish(false));
  });

  const held = heldAgentStartLocks.getStore();
  const nested = new Set(held ?? []);
  nested.add(agentId);

  const run = gate.then(() => heldAgentStartLocks.run(nested, fn));
  const marker = run.then(
    () => undefined,
    () => undefined,
  );
  startLocksByAgent.set(agentId, marker);
  try {
    return await run;
  } finally {
    if (startLocksByAgent.get(agentId) === marker) {
      startLocksByAgent.delete(agentId);
    }
  }
}

interface WakeupOptions {
  source?: "timer" | "assignment" | "on_demand" | "automation";
  triggerDetail?: "manual" | "ping" | "callback" | "system";
  reason?: string | null;
  payload?: Record<string, unknown> | null;
  idempotencyKey?: string | null;
  requestedByActorType?: "user" | "agent" | "system";
  requestedByActorId?: string | null;
  contextSnapshot?: Record<string, unknown>;
}

type UsageTotals = {
  inputTokens: number;
  cachedInputTokens: number;
  outputTokens: number;
};

type SessionCompactionDecision = {
  rotate: boolean;
  reason: string | null;
  handoffMarkdown: string | null;
  previousRunId: string | null;
};

interface ParsedIssueAssigneeAdapterOverrides {
  adapterConfig: Record<string, unknown> | null;
  useProjectWorkspace: boolean | null;
}

export type ResolvedWorkspaceForRun = {
  cwd: string;
  source: "project_primary" | "task_session" | "agent_home";
  projectId: string | null;
  workspaceId: string | null;
  repoUrl: string | null;
  repoRef: string | null;
  workspaceHints: Array<{
    workspaceId: string;
    cwd: string | null;
    repoUrl: string | null;
    repoRef: string | null;
  }>;
  warnings: string[];
};

type ProjectWorkspaceCandidate = {
  id: string;
};

export function prioritizeProjectWorkspaceCandidatesForRun<T extends ProjectWorkspaceCandidate>(
  rows: T[],
  preferredWorkspaceId: string | null | undefined,
): T[] {
  if (!preferredWorkspaceId) return rows;
  const preferredIndex = rows.findIndex((row) => row.id === preferredWorkspaceId);
  if (preferredIndex <= 0) return rows;
  return [rows[preferredIndex]!, ...rows.slice(0, preferredIndex), ...rows.slice(preferredIndex + 1)];
}

function readNonEmptyString(value: unknown): string | null {
  return typeof value === "string" && value.trim().length > 0 ? value : null;
}

function normalizeLedgerBillingType(value: unknown): BillingType {
  const raw = readNonEmptyString(value);
  switch (raw) {
    case "api":
    case "metered_api":
      return "metered_api";
    case "subscription":
    case "subscription_included":
      return "subscription_included";
    case "subscription_overage":
      return "subscription_overage";
    case "credits":
      return "credits";
    case "fixed":
      return "fixed";
    default:
      return "unknown";
  }
}

function resolveLedgerBiller(result: AdapterExecutionResult): string {
  return readNonEmptyString(result.biller) ?? readNonEmptyString(result.provider) ?? "unknown";
}

function normalizeBilledCostCents(costUsd: number | null | undefined, billingType: BillingType): number {
  if (billingType === "subscription_included") return 0;
  if (typeof costUsd !== "number" || !Number.isFinite(costUsd)) return 0;
  return Math.max(0, Math.round(costUsd * 100));
}

async function resolveLedgerScopeForRun(
  db: Db,
  run: typeof heartbeatRuns.$inferSelect,
) {
  const context = parseObject(run.contextSnapshot);
  const contextIssueId = readNonEmptyString(context.issueId);
  const contextProjectId = readNonEmptyString(context.projectId);

  if (!contextIssueId) {
    return {
      issueId: null,
      projectId: contextProjectId,
    };
  }

  const issue = await db
    .select({
      id: issues.id,
      projectId: issues.projectId,
    })
    .from(issues)
    .where(eq(issues.id, contextIssueId))
    .then((rows) => rows[0] ?? null);

  return {
    issueId: issue?.id ?? null,
    projectId: issue?.projectId ?? contextProjectId,
  };
}

type ResumeSessionRow = {
  sessionParamsJson: Record<string, unknown> | null;
  sessionDisplayId: string | null;
  lastRunId: string | null;
};

export function buildExplicitResumeSessionOverride(input: {
  resumeFromRunId: string;
  resumeRunSessionIdBefore: string | null;
  resumeRunSessionIdAfter: string | null;
  taskSession: ResumeSessionRow | null;
  sessionCodec: AdapterSessionCodec;
}) {
  const desiredDisplayId = truncateDisplayId(
    input.resumeRunSessionIdAfter ?? input.resumeRunSessionIdBefore,
  );
  const taskSessionParams = normalizeSessionParams(
    input.sessionCodec.deserialize(input.taskSession?.sessionParamsJson ?? null),
  );
  const taskSessionDisplayId = truncateDisplayId(
    input.taskSession?.sessionDisplayId ??
      (input.sessionCodec.getDisplayId ? input.sessionCodec.getDisplayId(taskSessionParams) : null) ??
      readNonEmptyString(taskSessionParams?.sessionId),
  );
  const canReuseTaskSessionParams =
    input.taskSession != null &&
    (
      input.taskSession.lastRunId === input.resumeFromRunId ||
      (!!desiredDisplayId && taskSessionDisplayId === desiredDisplayId)
    );
  const sessionParams =
    canReuseTaskSessionParams
      ? taskSessionParams
      : desiredDisplayId
        ? { sessionId: desiredDisplayId }
        : null;
  const sessionDisplayId = desiredDisplayId ?? (canReuseTaskSessionParams ? taskSessionDisplayId : null);

  if (!sessionDisplayId && !sessionParams) return null;
  return {
    sessionDisplayId,
    sessionParams,
  };
}

function normalizeUsageTotals(usage: UsageSummary | null | undefined): UsageTotals | null {
  if (!usage) return null;
  return {
    inputTokens: Math.max(0, Math.floor(asNumber(usage.inputTokens, 0))),
    cachedInputTokens: Math.max(0, Math.floor(asNumber(usage.cachedInputTokens, 0))),
    outputTokens: Math.max(0, Math.floor(asNumber(usage.outputTokens, 0))),
  };
}

function readRawUsageTotals(usageJson: unknown): UsageTotals | null {
  const parsed = parseObject(usageJson);
  if (Object.keys(parsed).length === 0) return null;

  const inputTokens = Math.max(
    0,
    Math.floor(asNumber(parsed.rawInputTokens, asNumber(parsed.inputTokens, 0))),
  );
  const cachedInputTokens = Math.max(
    0,
    Math.floor(asNumber(parsed.rawCachedInputTokens, asNumber(parsed.cachedInputTokens, 0))),
  );
  const outputTokens = Math.max(
    0,
    Math.floor(asNumber(parsed.rawOutputTokens, asNumber(parsed.outputTokens, 0))),
  );

  if (inputTokens <= 0 && cachedInputTokens <= 0 && outputTokens <= 0) {
    return null;
  }

  return {
    inputTokens,
    cachedInputTokens,
    outputTokens,
  };
}

function deriveNormalizedUsageDelta(current: UsageTotals | null, previous: UsageTotals | null): UsageTotals | null {
  if (!current) return null;
  if (!previous) return { ...current };

  const inputTokens = current.inputTokens >= previous.inputTokens
    ? current.inputTokens - previous.inputTokens
    : current.inputTokens;
  const cachedInputTokens = current.cachedInputTokens >= previous.cachedInputTokens
    ? current.cachedInputTokens - previous.cachedInputTokens
    : current.cachedInputTokens;
  const outputTokens = current.outputTokens >= previous.outputTokens
    ? current.outputTokens - previous.outputTokens
    : current.outputTokens;

  return {
    inputTokens: Math.max(0, inputTokens),
    cachedInputTokens: Math.max(0, cachedInputTokens),
    outputTokens: Math.max(0, outputTokens),
  };
}

function formatCount(value: number | null | undefined) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "0";
  return value.toLocaleString("en-US");
}

export function parseSessionCompactionPolicy(agent: typeof agents.$inferSelect): SessionCompactionPolicy {
  return resolveSessionCompactionPolicy(agent.adapterType, agent.runtimeConfig).policy;
}

export function resolveRuntimeSessionParamsForWorkspace(input: {
  agentId: string;
  previousSessionParams: Record<string, unknown> | null;
  resolvedWorkspace: ResolvedWorkspaceForRun;
}) {
  const { agentId, previousSessionParams, resolvedWorkspace } = input;
  const previousSessionId = readNonEmptyString(previousSessionParams?.sessionId);
  const previousCwd = readNonEmptyString(previousSessionParams?.cwd);
  if (!previousSessionId || !previousCwd) {
    return {
      sessionParams: previousSessionParams,
      warning: null as string | null,
    };
  }
  if (resolvedWorkspace.source !== "project_primary") {
    return {
      sessionParams: previousSessionParams,
      warning: null as string | null,
    };
  }
  const projectCwd = readNonEmptyString(resolvedWorkspace.cwd);
  if (!projectCwd) {
    return {
      sessionParams: previousSessionParams,
      warning: null as string | null,
    };
  }
  const fallbackAgentHomeCwd = resolveDefaultAgentWorkspaceDir(agentId);
  if (path.resolve(previousCwd) !== path.resolve(fallbackAgentHomeCwd)) {
    return {
      sessionParams: previousSessionParams,
      warning: null as string | null,
    };
  }
  if (path.resolve(projectCwd) === path.resolve(previousCwd)) {
    return {
      sessionParams: previousSessionParams,
      warning: null as string | null,
    };
  }
  const previousWorkspaceId = readNonEmptyString(previousSessionParams?.workspaceId);
  if (
    previousWorkspaceId &&
    resolvedWorkspace.workspaceId &&
    previousWorkspaceId !== resolvedWorkspace.workspaceId
  ) {
    return {
      sessionParams: previousSessionParams,
      warning: null as string | null,
    };
  }

  const migratedSessionParams: Record<string, unknown> = {
    ...(previousSessionParams ?? {}),
    cwd: projectCwd,
  };
  if (resolvedWorkspace.workspaceId) migratedSessionParams.workspaceId = resolvedWorkspace.workspaceId;
  if (resolvedWorkspace.repoUrl) migratedSessionParams.repoUrl = resolvedWorkspace.repoUrl;
  if (resolvedWorkspace.repoRef) migratedSessionParams.repoRef = resolvedWorkspace.repoRef;

  return {
    sessionParams: migratedSessionParams,
    warning:
      `Project workspace "${projectCwd}" is now available. ` +
      `Attempting to resume session "${previousSessionId}" that was previously saved in fallback workspace "${previousCwd}".`,
  };
}

function parseIssueAssigneeAdapterOverrides(
  raw: unknown,
): ParsedIssueAssigneeAdapterOverrides | null {
  const parsed = parseObject(raw);
  const parsedAdapterConfig = parseObject(parsed.adapterConfig);
  const adapterConfig =
    Object.keys(parsedAdapterConfig).length > 0 ? parsedAdapterConfig : null;
  const useProjectWorkspace =
    typeof parsed.useProjectWorkspace === "boolean"
      ? parsed.useProjectWorkspace
      : null;
  if (!adapterConfig && useProjectWorkspace === null) return null;
  return {
    adapterConfig,
    useProjectWorkspace,
  };
}

function deriveTaskKey(
  contextSnapshot: Record<string, unknown> | null | undefined,
  payload: Record<string, unknown> | null | undefined,
) {
  return (
    readNonEmptyString(contextSnapshot?.taskKey) ??
    readNonEmptyString(contextSnapshot?.taskId) ??
    readNonEmptyString(contextSnapshot?.issueId) ??
    readNonEmptyString(payload?.taskKey) ??
    readNonEmptyString(payload?.taskId) ??
    readNonEmptyString(payload?.issueId) ??
    null
  );
}

/**
 * Whether a queued run's target issue lost its assignee after the wake was queued.
 *
 * The wake was queued for the issue's assignee — a comment, a verify sentinel — and
 * the issue was then unassigned; a hold clears the assignee in the same breath as it
 * comments. Such a run can only fail, because checking an unassigned issue out as
 * `in_progress` is rejected. An explicit mention is still honoured: it asks the agent
 * to act whoever owns the issue.
 */
export function isOrphanedByUnassignment(
  issue: { assigneeAgentId: string | null; assigneeUserId: string | null },
  contextSnapshot: Record<string, unknown> | null | undefined,
) {
  if (issue.assigneeAgentId || issue.assigneeUserId) return false;
  return readNonEmptyString(contextSnapshot?.wakeReason) !== "issue_comment_mentioned";
}

export function shouldResetTaskSessionForWake(
  contextSnapshot: Record<string, unknown> | null | undefined,
) {
  if (contextSnapshot?.forceFreshSession === true) return true;

  const wakeReason = readNonEmptyString(contextSnapshot?.wakeReason);
  if (wakeReason === "issue_assigned") return true;
  return false;
}

export function formatRuntimeWorkspaceWarningLog(warning: string) {
  return {
    stream: "stdout" as const,
    chunk: `[paperclip] ${warning}\n`,
  };
}

function describeSessionResetReason(
  contextSnapshot: Record<string, unknown> | null | undefined,
) {
  if (contextSnapshot?.forceFreshSession === true) return "forceFreshSession was requested";

  const wakeReason = readNonEmptyString(contextSnapshot?.wakeReason);
  if (wakeReason === "issue_assigned") return "wake reason is issue_assigned";
  return null;
}

function deriveCommentId(
  contextSnapshot: Record<string, unknown> | null | undefined,
  payload: Record<string, unknown> | null | undefined,
) {
  return (
    readNonEmptyString(contextSnapshot?.wakeCommentId) ??
    readNonEmptyString(contextSnapshot?.commentId) ??
    readNonEmptyString(payload?.commentId) ??
    null
  );
}

function enrichWakeContextSnapshot(input: {
  contextSnapshot: Record<string, unknown>;
  reason: string | null;
  source: WakeupOptions["source"];
  triggerDetail: WakeupOptions["triggerDetail"] | null;
  payload: Record<string, unknown> | null;
}) {
  const { contextSnapshot, reason, source, triggerDetail, payload } = input;
  const issueIdFromPayload = readNonEmptyString(payload?.["issueId"]);
  const commentIdFromPayload = readNonEmptyString(payload?.["commentId"]);
  const taskKey = deriveTaskKey(contextSnapshot, payload);
  const wakeCommentId = deriveCommentId(contextSnapshot, payload);

  if (!readNonEmptyString(contextSnapshot["wakeReason"]) && reason) {
    contextSnapshot.wakeReason = reason;
  }
  if (!readNonEmptyString(contextSnapshot["issueId"]) && issueIdFromPayload) {
    contextSnapshot.issueId = issueIdFromPayload;
  }
  if (!readNonEmptyString(contextSnapshot["taskId"]) && issueIdFromPayload) {
    contextSnapshot.taskId = issueIdFromPayload;
  }
  if (!readNonEmptyString(contextSnapshot["taskKey"]) && taskKey) {
    contextSnapshot.taskKey = taskKey;
  }
  if (!readNonEmptyString(contextSnapshot["commentId"]) && commentIdFromPayload) {
    contextSnapshot.commentId = commentIdFromPayload;
  }
  if (!readNonEmptyString(contextSnapshot["wakeCommentId"]) && wakeCommentId) {
    contextSnapshot.wakeCommentId = wakeCommentId;
  }
  if (!readNonEmptyString(contextSnapshot["wakeSource"]) && source) {
    contextSnapshot.wakeSource = source;
  }
  if (!readNonEmptyString(contextSnapshot["wakeTriggerDetail"]) && triggerDetail) {
    contextSnapshot.wakeTriggerDetail = triggerDetail;
  }

  return {
    contextSnapshot,
    issueIdFromPayload,
    commentIdFromPayload,
    taskKey,
    wakeCommentId,
  };
}

function mergeCoalescedContextSnapshot(
  existingRaw: unknown,
  incoming: Record<string, unknown>,
) {
  const existing = parseObject(existingRaw);
  const merged: Record<string, unknown> = {
    ...existing,
    ...incoming,
  };
  const commentId = deriveCommentId(incoming, null);
  if (commentId) {
    merged.commentId = commentId;
    merged.wakeCommentId = commentId;
  }
  return merged;
}

function runTaskKey(run: typeof heartbeatRuns.$inferSelect) {
  return deriveTaskKey(run.contextSnapshot as Record<string, unknown> | null, null);
}

function isSameTaskScope(left: string | null, right: string | null) {
  return (left ?? null) === (right ?? null);
}

function isTrackedLocalChildProcessAdapter(adapterType: string) {
  return SESSIONED_LOCAL_ADAPTERS.has(adapterType);
}

// A positive liveness check means some process currently owns the PID.
// On Linux, PIDs can be recycled, so this is a best-effort signal rather
// than proof that the original child is still alive.
function isProcessAlive(pid: number | null | undefined) {
  if (typeof pid !== "number" || !Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    const code = (error as NodeJS.ErrnoException | undefined)?.code;
    if (code === "EPERM") return true;
    if (code === "ESRCH") return false;
    return false;
  }
}

function truncateDisplayId(value: string | null | undefined, max = 128) {
  if (!value) return null;
  return value.length > max ? value.slice(0, max) : value;
}

function normalizeAgentNameKey(value: string | null | undefined) {
  if (typeof value !== "string") return null;
  const normalized = value.trim().toLowerCase();
  return normalized.length > 0 ? normalized : null;
}

const defaultSessionCodec: AdapterSessionCodec = {
  deserialize(raw: unknown) {
    const asObj = parseObject(raw);
    if (Object.keys(asObj).length > 0) return asObj;
    const sessionId = readNonEmptyString((raw as Record<string, unknown> | null)?.sessionId);
    if (sessionId) return { sessionId };
    return null;
  },
  serialize(params: Record<string, unknown> | null) {
    if (!params || Object.keys(params).length === 0) return null;
    return params;
  },
  getDisplayId(params: Record<string, unknown> | null) {
    return readNonEmptyString(params?.sessionId);
  },
};

function getAdapterSessionCodec(adapterType: string) {
  const adapter = getServerAdapter(adapterType);
  return adapter.sessionCodec ?? defaultSessionCodec;
}

function normalizeSessionParams(params: Record<string, unknown> | null | undefined) {
  if (!params) return null;
  return Object.keys(params).length > 0 ? params : null;
}

function resolveNextSessionState(input: {
  codec: AdapterSessionCodec;
  adapterResult: AdapterExecutionResult;
  previousParams: Record<string, unknown> | null;
  previousDisplayId: string | null;
  previousLegacySessionId: string | null;
}) {
  const { codec, adapterResult, previousParams, previousDisplayId, previousLegacySessionId } = input;

  if (adapterResult.clearSession) {
    return {
      params: null as Record<string, unknown> | null,
      displayId: null as string | null,
      legacySessionId: null as string | null,
    };
  }

  const explicitParams = adapterResult.sessionParams;
  const hasExplicitParams = adapterResult.sessionParams !== undefined;
  const hasExplicitSessionId = adapterResult.sessionId !== undefined;
  const explicitSessionId = readNonEmptyString(adapterResult.sessionId);
  const hasExplicitDisplay = adapterResult.sessionDisplayId !== undefined;
  const explicitDisplayId = readNonEmptyString(adapterResult.sessionDisplayId);
  const shouldUsePrevious = !hasExplicitParams && !hasExplicitSessionId && !hasExplicitDisplay;

  const candidateParams =
    hasExplicitParams
      ? explicitParams
      : hasExplicitSessionId
        ? (explicitSessionId ? { sessionId: explicitSessionId } : null)
        : previousParams;

  const serialized = normalizeSessionParams(codec.serialize(normalizeSessionParams(candidateParams) ?? null));
  const deserialized = normalizeSessionParams(codec.deserialize(serialized));

  const displayId = truncateDisplayId(
    explicitDisplayId ??
      (codec.getDisplayId ? codec.getDisplayId(deserialized) : null) ??
      readNonEmptyString(deserialized?.sessionId) ??
      (shouldUsePrevious ? previousDisplayId : null) ??
      explicitSessionId ??
      (shouldUsePrevious ? previousLegacySessionId : null),
  );

  const legacySessionId =
    explicitSessionId ??
    readNonEmptyString(deserialized?.sessionId) ??
    displayId ??
    (shouldUsePrevious ? previousLegacySessionId : null);

  return {
    params: serialized,
    displayId,
    legacySessionId,
  };
}

export function heartbeatService(db: Db) {
  const instanceSettings = instanceSettingsService(db);
  const getCurrentUserRedactionOptions = async () => ({
    enabled: (await instanceSettings.getGeneral()).censorUsernameInLogs,
  });

  const runLogStore = getRunLogStore();
  const secretsSvc = secretService(db);
  const skillsSvc = skillService(db);
  const issuesSvc = issueService(db);
  const executionWorkspacesSvc = executionWorkspaceService(db);
  const workspaceOperationsSvc = workspaceOperationService(db);
  const activeRunExecutions = new Set<string>();
  // Per-run abort hooks. When the reaper detects a child process is gone, or the hard
  // timeout fires, we call the hook to reject the `adapter.execute` race in `executeRun`,
  // unblocking the awaiter even if the adapter doesn't observe cancellation itself.
  // Keyed by run id. Holds the whole watchdog, not just `abort`, so an
  // out-of-process waiter (cargo-sem.sh, on slot admission) can restart the
  // clock via the API rather than only kill the run.
  const runWatchdogs = new Map<string, RunWatchdog>();
  const budgetHooks = {
    cancelWorkForScope: cancelBudgetScopeWork,
  };
  const budgets = budgetService(db, budgetHooks);

  async function getAgent(agentId: string) {
    return db
      .select()
      .from(agents)
      .where(eq(agents.id, agentId))
      .then((rows) => rows[0] ?? null);
  }

  async function getRun(runId: string) {
    return db
      .select()
      .from(heartbeatRuns)
      .where(eq(heartbeatRuns.id, runId))
      .then((rows) => rows[0] ?? null);
  }

  async function getRuntimeState(agentId: string) {
    return db
      .select()
      .from(agentRuntimeState)
      .where(eq(agentRuntimeState.agentId, agentId))
      .then((rows) => rows[0] ?? null);
  }

  async function getTaskSession(
    agentId: string,
    adapterType: string,
    taskKey: string,
  ) {
    return db
      .select()
      .from(agentTaskSessions)
      .where(
        and(
          eq(agentTaskSessions.agentId, agentId),
          eq(agentTaskSessions.adapterType, adapterType),
          eq(agentTaskSessions.taskKey, taskKey),
        ),
      )
      .then((rows) => rows[0] ?? null);
  }

  async function getLatestRunForSession(
    agentId: string,
    sessionId: string,
    opts?: { excludeRunId?: string | null },
  ) {
    const conditions = [
      eq(heartbeatRuns.agentId, agentId),
      eq(heartbeatRuns.sessionIdAfter, sessionId),
    ];
    if (opts?.excludeRunId) {
      conditions.push(sql`${heartbeatRuns.id} <> ${opts.excludeRunId}`);
    }
    return db
      .select()
      .from(heartbeatRuns)
      .where(and(...conditions))
      .orderBy(desc(heartbeatRuns.createdAt))
      .limit(1)
      .then((rows) => rows[0] ?? null);
  }

  async function getOldestRunForSession(agentId: string, sessionId: string) {
    return db
      .select({
        id: heartbeatRuns.id,
        createdAt: heartbeatRuns.createdAt,
      })
      .from(heartbeatRuns)
      .where(and(eq(heartbeatRuns.agentId, agentId), eq(heartbeatRuns.sessionIdAfter, sessionId)))
      .orderBy(asc(heartbeatRuns.createdAt), asc(heartbeatRuns.id))
      .limit(1)
      .then((rows) => rows[0] ?? null);
  }

  async function resolveNormalizedUsageForSession(input: {
    agentId: string;
    runId: string;
    sessionId: string | null;
    rawUsage: UsageTotals | null;
  }) {
    const { agentId, runId, sessionId, rawUsage } = input;
    if (!sessionId || !rawUsage) {
      return {
        normalizedUsage: rawUsage,
        previousRawUsage: null as UsageTotals | null,
        derivedFromSessionTotals: false,
      };
    }

    const previousRun = await getLatestRunForSession(agentId, sessionId, { excludeRunId: runId });
    const previousRawUsage = readRawUsageTotals(previousRun?.usageJson);
    return {
      normalizedUsage: deriveNormalizedUsageDelta(rawUsage, previousRawUsage),
      previousRawUsage,
      derivedFromSessionTotals: previousRawUsage !== null,
    };
  }

  /**
   * Return the issueId associated with a heartbeat run, if any, by looking up
   * its wakeup request payload. Returns null for runs that fired without a
   * task context (generic heartbeats).
   */
  async function resolveRunIssueId(runId: string): Promise<string | null> {
    const [row] = await db
      .select({
        payloadIssueId: sql<string | null>`${agentWakeupRequests.payload} ->> 'issueId'`,
      })
      .from(heartbeatRuns)
      .leftJoin(agentWakeupRequests, eq(agentWakeupRequests.id, heartbeatRuns.wakeupRequestId))
      .where(eq(heartbeatRuns.id, runId))
      .limit(1);
    return row?.payloadIssueId ?? null;
  }

  async function evaluateSessionCompaction(input: {
    agent: typeof agents.$inferSelect;
    sessionId: string | null;
    issueId: string | null;
  }): Promise<SessionCompactionDecision> {
    const { agent, sessionId, issueId } = input;
    if (!sessionId) {
      return {
        rotate: false,
        reason: null,
        handoffMarkdown: null,
        previousRunId: null,
      };
    }

    const policy = parseSessionCompactionPolicy(agent);
    if (!policy.enabled || !hasSessionCompactionThresholds(policy)) {
      return {
        rotate: false,
        reason: null,
        handoffMarkdown: null,
        previousRunId: null,
      };
    }

    const fetchLimit = Math.max(policy.maxSessionRuns > 0 ? policy.maxSessionRuns + 1 : 0, 4);
    const runs = await db
      .select({
        id: heartbeatRuns.id,
        createdAt: heartbeatRuns.createdAt,
        usageJson: heartbeatRuns.usageJson,
        resultJson: heartbeatRuns.resultJson,
        error: heartbeatRuns.error,
      })
      .from(heartbeatRuns)
      .where(and(eq(heartbeatRuns.agentId, agent.id), eq(heartbeatRuns.sessionIdAfter, sessionId)))
      .orderBy(desc(heartbeatRuns.createdAt))
      .limit(fetchLimit);

    if (runs.length === 0) {
      return {
        rotate: false,
        reason: null,
        handoffMarkdown: null,
        previousRunId: null,
      };
    }

    const latestRun = runs[0] ?? null;
    const oldestRun =
      policy.maxSessionAgeHours > 0
        ? await getOldestRunForSession(agent.id, sessionId)
        : runs[runs.length - 1] ?? latestRun;
    const latestRawUsage = readRawUsageTotals(latestRun?.usageJson);
    const sessionAgeHours =
      latestRun && oldestRun
        ? Math.max(
            0,
            (new Date(latestRun.createdAt).getTime() - new Date(oldestRun.createdAt).getTime()) / (1000 * 60 * 60),
          )
        : 0;

    // Context size is input + cached input, not input alone. On a resumed
    // session the whole prior transcript is served from cache, so
    // `inputTokens` stays in the low tens while `cachedInputTokens` climbs into
    // the millions — measuring only the former left this arm permanently dead
    // and let sessions grow without bound.
    const latestContextTokens = latestRawUsage
      ? latestRawUsage.inputTokens + latestRawUsage.cachedInputTokens
      : 0;

    let reason: string | null = null;
    // `runs` are the session's prior runs; the run being started is not among
    // them. At maxSessionRuns prior runs, resuming would make this run number
    // maxSessionRuns + 1, so the comparison is `>=`, not `>`.
    if (policy.maxSessionRuns > 0 && runs.length >= policy.maxSessionRuns) {
      reason = `session reached ${policy.maxSessionRuns} runs`;
    } else if (policy.maxRawInputTokens > 0 && latestContextTokens >= policy.maxRawInputTokens) {
      reason =
        `session raw input reached ${formatCount(latestContextTokens)} tokens ` +
        `(threshold ${formatCount(policy.maxRawInputTokens)})`;
    } else if (policy.maxSessionAgeHours > 0 && sessionAgeHours >= policy.maxSessionAgeHours) {
      reason = `session age reached ${Math.floor(sessionAgeHours)} hours`;
    } else if (policy.rotateOnTaskCompletion && latestRun) {
      const priorIssueId = await resolveRunIssueId(latestRun.id);
      if (priorIssueId) {
        const [priorIssue] = await db
          .select({ status: issues.status })
          .from(issues)
          .where(eq(issues.id, priorIssueId))
          .limit(1);
        if (priorIssue && (priorIssue.status === "done" || priorIssue.status === "cancelled")) {
          reason = `prior task completed (status=${priorIssue.status})`;
        }
      }
    }

    if (!reason || !latestRun) {
      return {
        rotate: false,
        reason: null,
        handoffMarkdown: null,
        previousRunId: latestRun?.id ?? null,
      };
    }

    const latestSummary = summarizeHeartbeatRunResultJson(latestRun.resultJson);
    const latestTextSummary =
      readNonEmptyString(latestSummary?.summary) ??
      readNonEmptyString(latestSummary?.result) ??
      readNonEmptyString(latestSummary?.message) ??
      readNonEmptyString(latestRun.error);

    const handoffMarkdown = [
      "Paperclip session handoff:",
      `- Previous session: ${sessionId}`,
      issueId ? `- Issue: ${issueId}` : "",
      `- Rotation reason: ${reason}`,
      latestTextSummary ? `- Last run summary: ${latestTextSummary}` : "",
      "Continue from the current task state. Rebuild only the minimum context you need.",
    ]
      .filter(Boolean)
      .join("\n");

    return {
      rotate: true,
      reason,
      handoffMarkdown,
      previousRunId: latestRun.id,
    };
  }

  async function resolveSessionBeforeForWakeup(
    agent: typeof agents.$inferSelect,
    taskKey: string | null,
  ) {
    if (taskKey) {
      const codec = getAdapterSessionCodec(agent.adapterType);
      const existingTaskSession = await getTaskSession(
        agent.id,
        agent.adapterType,
        taskKey,
      );
      const parsedParams = normalizeSessionParams(
        codec.deserialize(existingTaskSession?.sessionParamsJson ?? null),
      );
      return truncateDisplayId(
        existingTaskSession?.sessionDisplayId ??
          (codec.getDisplayId ? codec.getDisplayId(parsedParams) : null) ??
          readNonEmptyString(parsedParams?.sessionId),
      );
    }

    const runtimeForRun = await getRuntimeState(agent.id);
    return runtimeForRun?.sessionId ?? null;
  }

  async function resolveExplicitResumeSessionOverride(
    agent: typeof agents.$inferSelect,
    payload: Record<string, unknown> | null,
    taskKey: string | null,
  ) {
    const resumeFromRunId = readNonEmptyString(payload?.resumeFromRunId);
    if (!resumeFromRunId) return null;

    const resumeRun = await db
      .select({
        id: heartbeatRuns.id,
        contextSnapshot: heartbeatRuns.contextSnapshot,
        sessionIdBefore: heartbeatRuns.sessionIdBefore,
        sessionIdAfter: heartbeatRuns.sessionIdAfter,
      })
      .from(heartbeatRuns)
      .where(
        and(
          eq(heartbeatRuns.id, resumeFromRunId),
          eq(heartbeatRuns.agentId, agent.id),
        ),
      )
      .then((rows) => rows[0] ?? null);
    if (!resumeRun) return null;

    const resumeContext = parseObject(resumeRun.contextSnapshot);
    const resumeTaskKey = deriveTaskKey(resumeContext, null) ?? taskKey;
    const resumeTaskSession = resumeTaskKey
      ? await getTaskSession(agent.id, agent.adapterType, resumeTaskKey)
      : null;
    const sessionCodec = getAdapterSessionCodec(agent.adapterType);
    const sessionOverride = buildExplicitResumeSessionOverride({
      resumeFromRunId,
      resumeRunSessionIdBefore: resumeRun.sessionIdBefore,
      resumeRunSessionIdAfter: resumeRun.sessionIdAfter,
      taskSession: resumeTaskSession,
      sessionCodec,
    });
    if (!sessionOverride) return null;

    return {
      resumeFromRunId,
      taskKey: resumeTaskKey,
      issueId: readNonEmptyString(resumeContext.issueId),
      taskId: readNonEmptyString(resumeContext.taskId) ?? readNonEmptyString(resumeContext.issueId),
      sessionDisplayId: sessionOverride.sessionDisplayId,
      sessionParams: sessionOverride.sessionParams,
    };
  }

  async function resolveWorkspaceForRun(
    agent: typeof agents.$inferSelect,
    context: Record<string, unknown>,
    previousSessionParams: Record<string, unknown> | null,
    opts?: { useProjectWorkspace?: boolean | null },
  ): Promise<ResolvedWorkspaceForRun> {
    const issueId = readNonEmptyString(context.issueId);
    const contextProjectId = readNonEmptyString(context.projectId);
    const contextProjectWorkspaceId = readNonEmptyString(context.projectWorkspaceId);
    const issueProjectRef = issueId
      ? await db
          .select({
            projectId: issues.projectId,
            projectWorkspaceId: issues.projectWorkspaceId,
          })
          .from(issues)
          .where(eq(issues.id, issueId))
          .then((rows) => rows[0] ?? null)
      : null;
    const issueProjectId = issueProjectRef?.projectId ?? null;
    const preferredProjectWorkspaceId =
      issueProjectRef?.projectWorkspaceId ?? contextProjectWorkspaceId ?? null;
    const resolvedProjectId = issueProjectId ?? contextProjectId;
    const useProjectWorkspace = opts?.useProjectWorkspace !== false;
    const workspaceProjectId = useProjectWorkspace ? resolvedProjectId : null;

    const unorderedProjectWorkspaceRows = workspaceProjectId
      ? await db
          .select()
          .from(projectWorkspaces)
          .where(
            eq(projectWorkspaces.projectId, workspaceProjectId),
          )
          .orderBy(asc(projectWorkspaces.createdAt), asc(projectWorkspaces.id))
      : [];
    const projectWorkspaceRows = prioritizeProjectWorkspaceCandidatesForRun(
      unorderedProjectWorkspaceRows,
      preferredProjectWorkspaceId,
    );

    const workspaceHints = projectWorkspaceRows.map((workspace) => ({
      workspaceId: workspace.id,
      cwd: readNonEmptyString(workspace.cwd),
      repoUrl: readNonEmptyString(workspace.repoUrl),
      repoRef: readNonEmptyString(workspace.repoRef),
    }));

    if (projectWorkspaceRows.length > 0) {
      const preferredWorkspace = preferredProjectWorkspaceId
        ? projectWorkspaceRows.find((workspace) => workspace.id === preferredProjectWorkspaceId) ?? null
        : null;
      const missingProjectCwds: string[] = [];
      let hasConfiguredProjectCwd = false;
      let preferredWorkspaceWarning: string | null = null;
      if (preferredProjectWorkspaceId && !preferredWorkspace) {
        preferredWorkspaceWarning =
          `Selected project workspace "${preferredProjectWorkspaceId}" is not available on this project.`;
      }
      for (const workspace of projectWorkspaceRows) {
        let projectCwd = readNonEmptyString(workspace.cwd);
        let managedWorkspaceWarning: string | null = null;
        if (!projectCwd || projectCwd === REPO_ONLY_CWD_SENTINEL) {
          try {
            const managedWorkspace = await ensureManagedProjectWorkspace({
              projectId: workspaceProjectId ?? resolvedProjectId ?? workspace.projectId,
              repoUrl: readNonEmptyString(workspace.repoUrl),
            });
            projectCwd = managedWorkspace.cwd;
            managedWorkspaceWarning = managedWorkspace.warning;
          } catch (error) {
            if (preferredWorkspace?.id === workspace.id) {
              preferredWorkspaceWarning = error instanceof Error ? error.message : String(error);
            }
            continue;
          }
        }
        hasConfiguredProjectCwd = true;
        const projectCwdExists = await fs
          .stat(projectCwd)
          .then((stats) => stats.isDirectory())
          .catch(() => false);
        if (projectCwdExists) {
          return {
            cwd: projectCwd,
            source: "project_primary" as const,
            projectId: resolvedProjectId,
            workspaceId: workspace.id,
            repoUrl: workspace.repoUrl,
            repoRef: workspace.repoRef,
            workspaceHints,
            warnings: [preferredWorkspaceWarning, managedWorkspaceWarning].filter(
              (value): value is string => Boolean(value),
            ),
          };
        }
        if (preferredWorkspace?.id === workspace.id) {
          preferredWorkspaceWarning =
            `Selected project workspace path "${projectCwd}" is not available yet.`;
        }
        missingProjectCwds.push(projectCwd);
      }

      const fallbackCwd = resolveDefaultAgentWorkspaceDir(agent.id);
      await fs.mkdir(fallbackCwd, { recursive: true });
      const warnings: string[] = [];
      if (preferredWorkspaceWarning) {
        warnings.push(preferredWorkspaceWarning);
      }
      if (missingProjectCwds.length > 0) {
        const firstMissing = missingProjectCwds[0];
        const extraMissingCount = Math.max(0, missingProjectCwds.length - 1);
        warnings.push(
          extraMissingCount > 0
            ? `Project workspace path "${firstMissing}" and ${extraMissingCount} other configured path(s) are not available yet. Using fallback workspace "${fallbackCwd}" for this run.`
            : `Project workspace path "${firstMissing}" is not available yet. Using fallback workspace "${fallbackCwd}" for this run.`,
        );
      } else if (!hasConfiguredProjectCwd) {
        warnings.push(
          `Project workspace has no local cwd configured. Using fallback workspace "${fallbackCwd}" for this run.`,
        );
      }
      return {
        cwd: fallbackCwd,
        source: "project_primary" as const,
        projectId: resolvedProjectId,
        workspaceId: projectWorkspaceRows[0]?.id ?? null,
        repoUrl: projectWorkspaceRows[0]?.repoUrl ?? null,
        repoRef: projectWorkspaceRows[0]?.repoRef ?? null,
        workspaceHints,
        warnings,
      };
    }

    if (workspaceProjectId) {
      const managedWorkspace = await ensureManagedProjectWorkspace({
        projectId: workspaceProjectId,
        repoUrl: null,
      });
      return {
        cwd: managedWorkspace.cwd,
        source: "project_primary" as const,
        projectId: resolvedProjectId,
        workspaceId: null,
        repoUrl: null,
        repoRef: null,
        workspaceHints,
        warnings: managedWorkspace.warning ? [managedWorkspace.warning] : [],
      };
    }

    const sessionCwd = readNonEmptyString(previousSessionParams?.cwd);
    if (sessionCwd) {
      const sessionCwdExists = await fs
        .stat(sessionCwd)
        .then((stats) => stats.isDirectory())
        .catch(() => false);
      if (sessionCwdExists) {
        return {
          cwd: sessionCwd,
          source: "task_session" as const,
          projectId: resolvedProjectId,
          workspaceId: readNonEmptyString(previousSessionParams?.workspaceId),
          repoUrl: readNonEmptyString(previousSessionParams?.repoUrl),
          repoRef: readNonEmptyString(previousSessionParams?.repoRef),
          workspaceHints,
          warnings: [],
        };
      }
    }

    const cwd = resolveDefaultAgentWorkspaceDir(agent.id);
    await fs.mkdir(cwd, { recursive: true });
    const warnings: string[] = [];
    if (sessionCwd) {
      warnings.push(
        `Saved session workspace "${sessionCwd}" is not available. Using fallback workspace "${cwd}" for this run.`,
      );
    } else if (resolvedProjectId) {
      warnings.push(
        `No project workspace directory is currently available for this issue. Using fallback workspace "${cwd}" for this run.`,
      );
    } else {
      warnings.push(
        `No project or prior session workspace was available. Using fallback workspace "${cwd}" for this run.`,
      );
    }
    return {
      cwd,
      source: "agent_home" as const,
      projectId: resolvedProjectId,
      workspaceId: null,
      repoUrl: null,
      repoRef: null,
      workspaceHints,
      warnings,
    };
  }

  async function upsertTaskSession(input: {
    agentId: string;
    adapterType: string;
    taskKey: string;
    sessionParamsJson: Record<string, unknown> | null;
    sessionDisplayId: string | null;
    lastRunId: string | null;
    lastError: string | null;
  }) {
    const existing = await getTaskSession(
      input.agentId,
      input.adapterType,
      input.taskKey,
    );
    if (existing) {
      return db
        .update(agentTaskSessions)
        .set({
          sessionParamsJson: input.sessionParamsJson,
          sessionDisplayId: input.sessionDisplayId,
          lastRunId: input.lastRunId,
          lastError: input.lastError,
          updatedAt: new Date(),
        })
        .where(eq(agentTaskSessions.id, existing.id))
        .returning()
        .then((rows) => rows[0] ?? null);
    }

    return db
      .insert(agentTaskSessions)
      .values({
        agentId: input.agentId,
        adapterType: input.adapterType,
        taskKey: input.taskKey,
        sessionParamsJson: input.sessionParamsJson,
        sessionDisplayId: input.sessionDisplayId,
        lastRunId: input.lastRunId,
        lastError: input.lastError,
      })
      .returning()
      .then((rows) => rows[0] ?? null);
  }

  async function clearTaskSessions(
    agentId: string,
    opts?: { taskKey?: string | null; adapterType?: string | null },
  ) {
    const conditions = [
      eq(agentTaskSessions.agentId, agentId),
    ];
    if (opts?.taskKey) {
      conditions.push(eq(agentTaskSessions.taskKey, opts.taskKey));
    }
    if (opts?.adapterType) {
      conditions.push(eq(agentTaskSessions.adapterType, opts.adapterType));
    }

    return db
      .delete(agentTaskSessions)
      .where(and(...conditions))
      .returning()
      .then((rows) => rows.length);
  }

  async function ensureRuntimeState(agent: typeof agents.$inferSelect) {
    const existing = await getRuntimeState(agent.id);
    if (existing) return existing;

    return db
      .insert(agentRuntimeState)
      .values({
        agentId: agent.id,
        adapterType: agent.adapterType,
        stateJson: {},
      })
      .returning()
      .then((rows) => rows[0]);
  }

  async function setRunStatus(
    runId: string,
    status: string,
    patch?: Partial<typeof heartbeatRuns.$inferInsert>,
  ) {
    const updated = await db
      .update(heartbeatRuns)
      .set({ status, ...patch, updatedAt: new Date() })
      .where(eq(heartbeatRuns.id, runId))
      .returning()
      .then((rows) => rows[0] ?? null);

    if (updated) {
      publishLiveEvent({
        type: "heartbeat.run.status",
        payload: {
          runId: updated.id,
          agentId: updated.agentId,
          status: updated.status,
          invocationSource: updated.invocationSource,
          triggerDetail: updated.triggerDetail,
          error: updated.error ?? null,
          errorCode: updated.errorCode ?? null,
          startedAt: updated.startedAt ? new Date(updated.startedAt).toISOString() : null,
          finishedAt: updated.finishedAt ? new Date(updated.finishedAt).toISOString() : null,
        },
      });
    }

    return updated;
  }

  async function setWakeupStatus(
    wakeupRequestId: string | null | undefined,
    status: string,
    patch?: Partial<typeof agentWakeupRequests.$inferInsert>,
  ) {
    if (!wakeupRequestId) return;
    await db
      .update(agentWakeupRequests)
      .set({ status, ...patch, updatedAt: new Date() })
      .where(eq(agentWakeupRequests.id, wakeupRequestId));
  }

  async function appendRunEvent(
    run: typeof heartbeatRuns.$inferSelect,
    seq: number,
    event: {
      eventType: string;
      stream?: "system" | "stdout" | "stderr";
      level?: "info" | "warn" | "error";
      color?: string;
      message?: string;
      payload?: Record<string, unknown>;
    },
  ) {
    const currentUserRedactionOptions = await getCurrentUserRedactionOptions();
    const sanitizedMessage = event.message
      ? redactCurrentUserText(event.message, currentUserRedactionOptions)
      : event.message;
    const sanitizedPayload = event.payload
      ? redactCurrentUserValue(event.payload, currentUserRedactionOptions)
      : event.payload;

    await db.insert(heartbeatRunEvents).values({
      runId: run.id,
      agentId: run.agentId,
      seq,
      eventType: event.eventType,
      stream: event.stream,
      level: event.level,
      color: event.color,
      message: sanitizedMessage,
      payload: sanitizedPayload,
    });

    publishLiveEvent({
      type: "heartbeat.run.event",
      payload: {
        runId: run.id,
        agentId: run.agentId,
        seq,
        eventType: event.eventType,
        stream: event.stream ?? null,
        level: event.level ?? null,
        color: event.color ?? null,
        message: sanitizedMessage ?? null,
        payload: sanitizedPayload ?? null,
      },
    });
  }

  async function nextRunEventSeq(runId: string) {
    const [row] = await db
      .select({ maxSeq: sql<number | null>`max(${heartbeatRunEvents.seq})` })
      .from(heartbeatRunEvents)
      .where(eq(heartbeatRunEvents.runId, runId));
    return Number(row?.maxSeq ?? 0) + 1;
  }

  async function persistRunProcessMetadata(
    runId: string,
    meta: { pid: number; startedAt: string },
  ) {
    const startedAt = new Date(meta.startedAt);
    return db
      .update(heartbeatRuns)
      .set({
        processPid: meta.pid,
        processStartedAt: Number.isNaN(startedAt.getTime()) ? new Date() : startedAt,
        updatedAt: new Date(),
      })
      .where(eq(heartbeatRuns.id, runId))
      .returning()
      .then((rows) => rows[0] ?? null);
  }

  async function clearDetachedRunWarning(runId: string) {
    const updated = await db
      .update(heartbeatRuns)
      .set({
        error: null,
        errorCode: null,
        updatedAt: new Date(),
      })
      .where(and(eq(heartbeatRuns.id, runId), eq(heartbeatRuns.status, "running"), eq(heartbeatRuns.errorCode, DETACHED_PROCESS_ERROR_CODE)))
      .returning()
      .then((rows) => rows[0] ?? null);
    if (!updated) return null;

    await appendRunEvent(updated, await nextRunEventSeq(updated.id), {
      eventType: "lifecycle",
      stream: "system",
      level: "info",
      message: "Detached child process reported activity; cleared detached warning",
    });
    return updated;
  }

  async function enqueueProcessLossRetry(
    run: typeof heartbeatRuns.$inferSelect,
    agent: typeof agents.$inferSelect,
    now: Date,
  ) {
    const contextSnapshot = parseObject(run.contextSnapshot);
    const issueId = readNonEmptyString(contextSnapshot.issueId);
    const taskKey = deriveTaskKey(contextSnapshot, null);
    const sessionBefore = await resolveSessionBeforeForWakeup(agent, taskKey);
    const retryContextSnapshot = {
      ...contextSnapshot,
      retryOfRunId: run.id,
      wakeReason: "process_lost_retry",
      retryReason: "process_lost",
    };

    const queued = await db.transaction(async (tx) => {
      const wakeupRequest = await tx
        .insert(agentWakeupRequests)
        .values({
          agentId: run.agentId,
          source: "automation",
          triggerDetail: "system",
          reason: "process_lost_retry",
          payload: {
            ...(issueId ? { issueId } : {}),
            retryOfRunId: run.id,
          },
          status: "queued",
          requestedByActorType: "system",
          requestedByActorId: null,
          updatedAt: now,
        })
        .returning()
        .then((rows) => rows[0]);

      const retryRun = await tx
        .insert(heartbeatRuns)
        .values({
          agentId: run.agentId,
          invocationSource: "automation",
          triggerDetail: "system",
          status: "queued",
          wakeupRequestId: wakeupRequest.id,
          contextSnapshot: retryContextSnapshot,
          sessionIdBefore: sessionBefore,
          retryOfRunId: run.id,
          processLossRetryCount: (run.processLossRetryCount ?? 0) + 1,
          updatedAt: now,
        })
        .returning()
        .then((rows) => rows[0]);

      await tx
        .update(agentWakeupRequests)
        .set({
          runId: retryRun.id,
          updatedAt: now,
        })
        .where(eq(agentWakeupRequests.id, wakeupRequest.id));

      if (issueId) {
        await tx
          .update(issues)
          .set({
            executionRunId: retryRun.id,
            executionAgentNameKey: normalizeAgentNameKey(agent.name),
            executionLockedAt: now,
            updatedAt: now,
          })
          .where(and(eq(issues.id, issueId), eq(issues.executionRunId, run.id)));
      }

      return retryRun;
    });

    publishLiveEvent({
      type: "heartbeat.run.queued",
      payload: {
        runId: queued.id,
        agentId: queued.agentId,
        invocationSource: queued.invocationSource,
        triggerDetail: queued.triggerDetail,
        wakeupRequestId: queued.wakeupRequestId,
      },
    });

    await appendRunEvent(queued, 1, {
      eventType: "lifecycle",
      stream: "system",
      level: "warn",
      message: "Queued automatic retry after orphaned child process was confirmed dead",
      payload: {
        retryOfRunId: run.id,
      },
    });

    return queued;
  }

  function parseHeartbeatPolicy(agent: typeof agents.$inferSelect) {
    const runtimeConfig = parseObject(agent.runtimeConfig);
    const heartbeat = parseObject(runtimeConfig.heartbeat);
    const runHardTimeoutSec = asNumber(heartbeat.runHardTimeoutSec, 0);
    const runHardTimeoutMs =
      runHardTimeoutSec > 0
        ? Math.max(60_000, Math.floor(runHardTimeoutSec * 1000))
        : HEARTBEAT_RUN_HARD_TIMEOUT_MS;

    return {
      enabled: asBoolean(heartbeat.enabled, true),
      intervalSec: Math.max(0, asNumber(heartbeat.intervalSec, 0)),
      wakeOnDemand: asBoolean(heartbeat.wakeOnDemand ?? heartbeat.wakeOnAssignment ?? heartbeat.wakeOnOnDemand ?? heartbeat.wakeOnAutomation, true),
      maxConcurrentRuns: normalizeMaxConcurrentRuns(heartbeat.maxConcurrentRuns),
      runHardTimeoutMs,
    };
  }

  /**
   * Running runs this process supervises for the agent: the ones that occupy a
   * `maxConcurrentRuns` slot and that the agent's own status reflects.
   *
   * Detached runs are excluded. They stand for work executing outside this
   * process (a long build under `cargo-sem.sh`), which is already capped by its
   * own semaphore, and nothing here starts, settles or finalizes the agent for
   * them. Counted as slots, a detached build opened under an agent with
   * `maxConcurrentRuns: 1` holds that agent's queue for the whole build, and
   * builds run back to back, so the queue barely drains.
   */
  async function countRunningRunsForAgent(agentId: string) {
    const [{ count }] = await db
      .select({ count: sql<number>`count(*)` })
      .from(heartbeatRuns)
      .where(
        and(
          eq(heartbeatRuns.agentId, agentId),
          eq(heartbeatRuns.status, "running"),
          ne(heartbeatRuns.invocationSource, DETACHED_INVOCATION_SOURCE),
        ),
      );
    return Number(count ?? 0);
  }

  async function claimQueuedRun(run: typeof heartbeatRuns.$inferSelect) {
    if (run.status !== "queued") return run;
    const agent = await getAgent(run.agentId);
    if (!agent) {
      await cancelRunInternal(run.id, "Cancelled because the agent no longer exists");
      return null;
    }
    if (agent.status === "paused" || agent.status === "terminated" || agent.status === "pending_approval") {
      await cancelRunInternal(run.id, "Cancelled because the agent is not invokable");
      return null;
    }

    const context = parseObject(run.contextSnapshot);
    const contextIssueId = readNonEmptyString(context.issueId);
    if (contextIssueId) {
      const [targetIssue] = await db
        .select({
          status: issues.status,
          assigneeAgentId: issues.assigneeAgentId,
          assigneeUserId: issues.assigneeUserId,
        })
        .from(issues)
        .where(eq(issues.id, contextIssueId))
        .limit(1);
      if (!targetIssue) {
        await cancelRunInternal(run.id, "Cancelled because the target issue no longer exists");
        return null;
      }
      if (targetIssue.status === "done" || targetIssue.status === "cancelled") {
        // Race: the run was queued while the issue was still active, but the
        // issue reached a terminal state before the agent had capacity to claim
        // it. Executing now would burn a Claude call on finished work.
        await cancelRunInternal(
          run.id,
          `Cancelled because the target issue is already ${targetIssue.status}`,
        );
        return null;
      }
      if (isOrphanedByUnassignment(targetIssue, context)) {
        await cancelRunInternal(run.id, "Cancelled because the target issue is no longer assigned");
        return null;
      }
    }

    // A deploy is waiting for the runs in flight to finish before it restarts
    // the server (see dispatch-drain.ts). Like a usage limit, the run stays
    // queued: the restart, or the drain's end, starts it.
    if (isDraining()) {
      logger.debug({ runId: run.id, agentId: run.agentId }, "leaving run queued — dispatch is draining for a deploy");
      return null;
    }

    const budgetBlock = await budgets.getInvocationBlock(run.agentId, {
      issueId: contextIssueId,
      projectId: readNonEmptyString(context.projectId),
    });
    if (budgetBlock) {
      // A usage limit leaves the run queued rather than cancelling it: the wait
      // ends on its own, and the queue is the work the agent is meant to pick up
      // when it does. A budget hard-stop is the opposite — it ends until an
      // operator raises the budget, so holding runs against it just accumulates
      // work nobody has approved.
      if (budgetBlock.kind === "usage_limit") {
        logger.info(
          { runId: run.id, agentId: run.agentId, reason: budgetBlock.reason },
          "leaving run queued — agent is waiting out a usage limit",
        );
        return null;
      }
      await cancelRunInternal(run.id, budgetBlock.reason);
      return null;
    }

    const claimedAt = new Date();
    const claimed = await db
      .update(heartbeatRuns)
      .set({
        status: "running",
        startedAt: run.startedAt ?? claimedAt,
        updatedAt: claimedAt,
      })
      .where(and(eq(heartbeatRuns.id, run.id), eq(heartbeatRuns.status, "queued")))
      .returning()
      .then((rows) => rows[0] ?? null);
    if (!claimed) return null;

    publishLiveEvent({
      type: "heartbeat.run.status",
      payload: {
        runId: claimed.id,
        agentId: claimed.agentId,
        status: claimed.status,
        invocationSource: claimed.invocationSource,
        triggerDetail: claimed.triggerDetail,
        error: claimed.error ?? null,
        errorCode: claimed.errorCode ?? null,
        startedAt: claimed.startedAt ? new Date(claimed.startedAt).toISOString() : null,
        finishedAt: claimed.finishedAt ? new Date(claimed.finishedAt).toISOString() : null,
      },
    });

    await setWakeupStatus(claimed.wakeupRequestId, "claimed", { claimedAt });
    return claimed;
  }

  /**
   * `processLost`: the run failed because its child process is gone, not because
   * of anything the agent did. That is a server restart or a killed child, and
   * it leaves the agent `idle`. Marking it `error` showed a healthy agent as
   * broken until its next successful run, which for an agent with nothing queued
   * could be hours.
   */
  async function finalizeAgentStatus(
    agentId: string,
    outcome: "succeeded" | "failed" | "cancelled" | "timed_out",
    opts?: { processLost?: boolean },
  ) {
    const existing = await getAgent(agentId);
    if (!existing) return;

    if (existing.status === "paused" || existing.status === "terminated") {
      return;
    }

    const runningCount = await countRunningRunsForAgent(agentId);
    const nextStatus =
      runningCount > 0
        ? "running"
        : outcome === "succeeded" || outcome === "cancelled" || opts?.processLost
          ? "idle"
          : "error";

    const updated = await db
      .update(agents)
      .set({
        status: nextStatus,
        lastHeartbeatAt: new Date(),
        updatedAt: new Date(),
      })
      .where(eq(agents.id, agentId))
      .returning()
      .then((rows) => rows[0] ?? null);

    if (updated) {
      publishLiveEvent({
        type: "agent.status",
        payload: {
          agentId: updated.id,
          status: updated.status,
          lastHeartbeatAt: updated.lastHeartbeatAt
            ? new Date(updated.lastHeartbeatAt).toISOString()
            : null,
          outcome,
        },
      });
    }
  }

  /**
   * Stamp every run whose child we are about to kill, so the loss is attributable.
   *
   * Call this from the shutdown handler BEFORE `killAllRunningProcesses`. The
   * kill and the process exit that follows leave no trace in the run record;
   * the next boot's reaper finds a dead pid and reports the generic
   * "child pid N is no longer running", which is indistinguishable from an OOM
   * or an SDK stream drop. Recording the signal here is what makes
   * `process_lost` say *why* — and clustered losses (four in the 43 minutes
   * around two merges that touched watched server files) are restarts, not
   * child-process instability.
   */
  async function markRunsInterruptedByShutdown(signal: string) {
    const runIds = Array.from(runningProcesses.keys());
    for (const runId of runIds) {
      const message = `Server shutting down (${signal}); this run's child process is being killed`;
      try {
        const updated = await setRunStatus(runId, "running", {
          error: message,
          errorCode: SHUTDOWN_INTERRUPT_ERROR_CODE,
        });
        if (updated) {
          await appendRunEvent(updated, await nextRunEventSeq(updated.id), {
            eventType: "lifecycle",
            stream: "system",
            level: "warn",
            message,
            payload: { signal, ...(updated.processPid ? { processPid: updated.processPid } : {}) },
          });
        }
      } catch (err) {
        logger.warn({ err, runId }, "failed to record shutdown interruption on run");
      }
    }
    return runIds.length;
  }

  /**
   * `serverJustStarted`: this is the reap at boot. Every run still `running`
   * then belonged to the previous server process, so a dead child was killed by
   * the restart, by construction. That is inferred here rather than read from
   * the shutdown stamp, because the stamp is usually not written: the signal
   * that stops the server reaches the embedded database in the same instant,
   * and the stamping query fails on a reset connection.
   */
  async function reapOrphanedRuns(opts?: { staleThresholdMs?: number; serverJustStarted?: boolean }) {
    const staleThresholdMs = opts?.staleThresholdMs ?? 0;
    const now = new Date();

    // Find all runs stuck in "running" state (queued runs are legitimately waiting; resumeQueuedRuns handles them)
    const activeRuns = await db
      .select({
        run: heartbeatRuns,
        adapterType: agents.adapterType,
      })
      .from(heartbeatRuns)
      .innerJoin(agents, eq(heartbeatRuns.agentId, agents.id))
      .where(eq(heartbeatRuns.status, "running"));

    const reaped: string[] = [];

    for (const { run, adapterType } of activeRuns) {
      if (runningProcesses.has(run.id) || activeRunExecutions.has(run.id)) continue;

      // Detached runs have no adapter child and are never in the in-memory maps,
      // so every heuristic below is wrong for them by construction. Left in, a
      // detached run is reaped the moment its pid is unobservable and — on a
      // tracked-local-child adapter with a pid recorded — can satisfy
      // `shouldRetry` and RE-DISPATCH THE AGENT for work that is running fine.
      // Only the caller that launched the work knows when it is done, so only
      // that caller settles these: a spurious retry costs a duplicate run of
      // whatever was already in flight.
      //
      // The one exception is a caller that is itself gone. The recorded pid is
      // the wrapper shell, not the build, and the wrapper closes its run before
      // it exits; once that pid is dead nothing can ever settle the row, and a
      // `running` detached run keeps the issue's execution lock, so every
      // re-dispatch of the task starts no run. Settle it exactly as the
      // wrapper's own close would (no retry, no re-dispatch): the wrapper's
      // cancel watcher acts only on `cancelled`, so even a recycled-pid misread
      // cannot tear down a live build.
      if (run.invocationSource === DETACHED_INVOCATION_SOURCE) {
        if (!run.processPid || isProcessAlive(run.processPid)) continue;
        // Re-read after the pid check: a wrapper closes before it exits, so a
        // close that raced this sweep is visible now and must not be overwritten.
        const fresh = await getRun(run.id);
        if (!fresh || fresh.status !== "running") continue;
        await setRunStatus(run.id, "failed", {
          finishedAt: now,
          error: `Detached wrapper pid ${run.processPid} exited without settling its run`,
          errorCode: "detached_wrapper_lost",
        });
        reaped.push(run.id);
        continue;
      }

      // Apply staleness threshold to avoid false positives
      if (staleThresholdMs > 0) {
        const refTime = run.updatedAt ? new Date(run.updatedAt).getTime() : 0;
        if (now.getTime() - refTime < staleThresholdMs) continue;
      }

      const tracksLocalChild = isTrackedLocalChildProcessAdapter(adapterType);
      if (tracksLocalChild && run.processPid && isProcessAlive(run.processPid)) {
        if (run.errorCode !== DETACHED_PROCESS_ERROR_CODE) {
          const detachedMessage = `Lost in-memory process handle, but child pid ${run.processPid} is still alive`;
          const detachedRun = await setRunStatus(run.id, "running", {
            error: detachedMessage,
            errorCode: DETACHED_PROCESS_ERROR_CODE,
          });
          if (detachedRun) {
            await appendRunEvent(detachedRun, await nextRunEventSeq(detachedRun.id), {
              eventType: "lifecycle",
              stream: "system",
              level: "warn",
              message: detachedMessage,
              payload: {
                processPid: run.processPid,
              },
            });
          }
        }
        continue;
      }

      const interruptedByShutdown =
        opts?.serverJustStarted === true || run.errorCode === SHUTDOWN_INTERRUPT_ERROR_CODE;
      // A child that died on its own gets one retry: a second death is likely
      // the same cause. A restart is not a property of the run, so a run a
      // restart killed is retried even when it was itself a retry. One retry
      // was not enough for that case: three restarts inside twelve minutes
      // killed a run and then its retry, and the task was left with no run.
      const retriesSoFar = run.processLossRetryCount ?? 0;
      const shouldRetry =
        tracksLocalChild &&
        !!run.processPid &&
        retriesSoFar < (interruptedByShutdown ? PROCESS_LOSS_RESTART_RETRY_MAX : 1);
      const baseMessage = interruptedByShutdown
        ? `Process lost -- the server shut down while this run was in flight and killed child pid ${run.processPid ?? "?"}${run.errorCode === SHUTDOWN_INTERRUPT_ERROR_CODE && run.error ? ` (${run.error})` : ""}`
        : run.processPid
          ? `Process lost -- child pid ${run.processPid} is no longer running`
          : "Process lost -- server may have restarted";

      let finalizedRun = await setRunStatus(run.id, "failed", {
        error: shouldRetry ? `${baseMessage}; retrying once` : baseMessage,
        errorCode: "process_lost",
        finishedAt: now,
      });
      await setWakeupStatus(run.wakeupRequestId, "failed", {
        finishedAt: now,
        error: shouldRetry ? `${baseMessage}; retrying once` : baseMessage,
      });
      if (!finalizedRun) finalizedRun = await getRun(run.id);
      if (!finalizedRun) continue;

      let retriedRun: typeof heartbeatRuns.$inferSelect | null = null;
      if (shouldRetry) {
        const agent = await getAgent(run.agentId);
        if (agent) {
          retriedRun = await enqueueProcessLossRetry(finalizedRun, agent, now);
        }
      } else {
        await releaseIssueExecutionAndPromote(finalizedRun);
      }

      await appendRunEvent(finalizedRun, await nextRunEventSeq(finalizedRun.id), {
        eventType: "lifecycle",
        stream: "system",
        level: "error",
        message: shouldRetry
          ? `${baseMessage}; queued retry ${retriedRun?.id ?? ""}`.trim()
          : baseMessage,
        payload: {
          ...(run.processPid ? { processPid: run.processPid } : {}),
          ...(retriedRun ? { retryRunId: retriedRun.id } : {}),
        },
      });

      await finalizeAgentStatus(run.agentId, "failed", { processLost: true });
      await startNextQueuedRunForAgent(run.agentId);
      runningProcesses.delete(run.id);
      // Unblock any awaiter inside `executeRun` that was racing this child. If the adapter
      // already resolved on its own this is a no-op (watchdog already cleared in finally);
      // if it wedged, rejecting the race lets executeRun's catch fire and the agent's
      // queue drain instead of stalling forever.
      runWatchdogs.get(run.id)?.abort(`process_lost: ${baseMessage}`);
      reaped.push(run.id);
    }

    if (reaped.length > 0) {
      logger.warn({ reapedCount: reaped.length, runIds: reaped }, "reaped orphaned heartbeat runs");
    }
    return { reaped: reaped.length, runIds: reaped };
  }

  /**
   * Clear `error` from agents whose latest finished run only lost its process.
   *
   * `finalizeAgentStatus` no longer sets it for that case, but an agent marked
   * before that change keeps the status until its next run, and one with an
   * empty queue has no next run to clear it. Run once at boot.
   */
  async function clearProcessLostAgentErrors() {
    const stuck = await db.select({ id: agents.id }).from(agents).where(eq(agents.status, "error"));
    const cleared: string[] = [];
    for (const agent of stuck) {
      if ((await countRunningRunsForAgent(agent.id)) > 0) continue;
      const latest = await db
        .select({ errorCode: heartbeatRuns.errorCode })
        .from(heartbeatRuns)
        .where(
          and(
            eq(heartbeatRuns.agentId, agent.id),
            sql`${heartbeatRuns.finishedAt} is not null`,
            // A detached run never sets the agent's status, so its outcome says
            // nothing about whether this `error` came from a lost process.
            ne(heartbeatRuns.invocationSource, DETACHED_INVOCATION_SOURCE),
          ),
        )
        .orderBy(desc(heartbeatRuns.finishedAt))
        .limit(1)
        .then((rows) => rows[0] ?? null);
      if (latest?.errorCode !== "process_lost") continue;
      const updated = await db
        .update(agents)
        .set({ status: "idle", updatedAt: new Date() })
        .where(and(eq(agents.id, agent.id), eq(agents.status, "error")))
        .returning()
        .then((rows) => rows[0] ?? null);
      if (!updated) continue;
      cleared.push(updated.id);
      publishLiveEvent({
        type: "agent.status",
        payload: {
          agentId: updated.id,
          status: updated.status,
          lastHeartbeatAt: updated.lastHeartbeatAt ? new Date(updated.lastHeartbeatAt).toISOString() : null,
          outcome: "failed",
        },
      });
    }
    if (cleared.length > 0) {
      logger.info({ agentIds: cleared }, "cleared error status left by lost processes");
    }
    return cleared.length;
  }

  async function resumeQueuedRuns() {
    const queuedRuns = await db
      .select({ agentId: heartbeatRuns.agentId })
      .from(heartbeatRuns)
      .where(eq(heartbeatRuns.status, "queued"));

    const agentIds = [...new Set(queuedRuns.map((r) => r.agentId))];
    for (const agentId of agentIds) {
      await startNextQueuedRunForAgent(agentId);
    }
  }

  async function updateRuntimeState(
    agent: typeof agents.$inferSelect,
    run: typeof heartbeatRuns.$inferSelect,
    result: AdapterExecutionResult,
    session: { legacySessionId: string | null },
    normalizedUsage?: UsageTotals | null,
  ) {
    await ensureRuntimeState(agent);
    const usage = normalizedUsage ?? normalizeUsageTotals(result.usage);
    const inputTokens = usage?.inputTokens ?? 0;
    const outputTokens = usage?.outputTokens ?? 0;
    const cachedInputTokens = usage?.cachedInputTokens ?? 0;
    const billingType = normalizeLedgerBillingType(result.billingType);
    const additionalCostCents = normalizeBilledCostCents(result.costUsd, billingType);
    const hasTokenUsage = inputTokens > 0 || outputTokens > 0 || cachedInputTokens > 0;
    const provider = result.provider ?? "unknown";
    const biller = resolveLedgerBiller(result);
    const ledgerScope = await resolveLedgerScopeForRun(db, run);

    // A usage limit is recorded on the agent rather than only on the run, because
    // what has to change is the *next* wake, not this run's row. `getInvocationBlock`
    // reads it back. It lapses when the reset instant passes, and a succeeded run
    // clears it early (below).
    const usageLimit = usageLimitFromResult(result, { runId: run.id });
    if (usageLimit) {
      logger.warn(
        { agentId: agent.id, runId: run.id, resetAt: usageLimit.resetAt, scope: usageLimit.scope },
        "agent hit a provider usage limit — suppressing wakes until it resets",
      );
    }

    await db
      .update(agentRuntimeState)
      .set({
        adapterType: agent.adapterType,
        sessionId: session.legacySessionId,
        lastRunId: run.id,
        lastRunStatus: run.status,
        lastError: result.errorMessage ?? null,
        ...(usageLimit
          ? {
              stateJson: sql`coalesce(${agentRuntimeState.stateJson}, '{}'::jsonb) || ${JSON.stringify({ usageLimit })}::jsonb`,
            }
          : {}),
        totalInputTokens: sql`${agentRuntimeState.totalInputTokens} + ${inputTokens}`,
        totalOutputTokens: sql`${agentRuntimeState.totalOutputTokens} + ${outputTokens}`,
        totalCachedInputTokens: sql`${agentRuntimeState.totalCachedInputTokens} + ${cachedInputTokens}`,
        totalCostCents: sql`${agentRuntimeState.totalCostCents} + ${additionalCostCents}`,
        updatedAt: new Date(),
      })
      .where(eq(agentRuntimeState.agentId, agent.id));

    // A run that completed proves the provider limit has lifted, and the limit is
    // the account's, not the agent's: every agent on this adapter shares it. Without
    // this the stored reset instant is the only way out, so an operator who resets
    // or raises the limit early still watches the whole fleet idle until the
    // originally announced time. Only limits observed before this run started are
    // cleared, so a limit hit by another agent mid-run is not erased by it.
    if (!usageLimit && run.status === "succeeded" && run.startedAt) {
      const cleared = await db
        .update(agentRuntimeState)
        .set({ stateJson: sql`${agentRuntimeState.stateJson} - 'usageLimit'`, updatedAt: new Date() })
        .where(
          and(
            eq(agentRuntimeState.adapterType, agent.adapterType),
            sql`${agentRuntimeState.stateJson} ? 'usageLimit'`,
            sql`(${agentRuntimeState.stateJson}->'usageLimit'->>'observedAt')::timestamptz < ${run.startedAt.toISOString()}::timestamptz`,
          ),
        )
        .returning({ agentId: agentRuntimeState.agentId });
      if (cleared.length > 0) {
        logger.info(
          { runId: run.id, agentIds: cleared.map((r) => r.agentId) },
          "run succeeded — lifting stored usage limits on agents sharing its adapter",
        );
      }
    }

    if (additionalCostCents > 0 || hasTokenUsage) {
      const costs = costService(db, budgetHooks);
      await costs.createEvent({
        heartbeatRunId: run.id,
        agentId: agent.id,
        issueId: ledgerScope.issueId,
        projectId: ledgerScope.projectId,
        provider,
        biller,
        billingType,
        model: result.model ?? "unknown",
        inputTokens,
        cachedInputTokens,
        outputTokens,
        costCents: additionalCostCents,
        occurredAt: new Date(),
      });
    }
  }

  async function startNextQueuedRunForAgent(agentId: string) {
    // Re-entrant call: a frame above this one already holds this agent's start
    // lock, so awaiting it here would chain onto a promise that cannot settle
    // until we return — and the whole agent stops dispatching, permanently.
    // Detach instead; the dispatch still happens, once the outer holder
    // releases, which is the ordering that was wanted anyway.
    //
    // The path that reaches here is `claimQueuedRun` auto-cancelling a run
    // whose issue already finished, which promotes a successor and asks for it
    // to be dispatched. Individual call sites guard this with `void`; this
    // catches the ones that do not, including any added later.
    if (isHoldingAgentStartLock(agentId)) {
      void withAgentStartLock(agentId, () => dispatchQueuedRunsForAgent(agentId)).catch((err) =>
        logger.error({ err, agentId }, "detached nested agent dispatch failed"),
      );
      return [];
    }

    return withAgentStartLock(agentId, () => dispatchQueuedRunsForAgent(agentId));
  }

  // The body of `startNextQueuedRunForAgent`, split out so the detached
  // re-entrant path above can queue the work itself rather than calling back
  // into the re-entrancy check and recursing.
  async function dispatchQueuedRunsForAgent(agentId: string) {
    const agent = await getAgent(agentId);
    if (!agent) return [];
    if (agent.status === "paused" || agent.status === "terminated" || agent.status === "pending_approval") {
      return [];
    }
    const policy = parseHeartbeatPolicy(agent);

    // Enforce maxConcurrentRuns durably. `withAgentStartLock` only serializes
    // within this process; the count-then-claim below is a TOCTOU that a second
    // process, or this process across a restart that clears the in-memory lock,
    // would race — letting two wakes for the same agent (e.g. concurrent
    // Coordinator fires on different parent issues) each claim a slot and exceed
    // the cap. A transaction-scoped Postgres advisory lock keyed on the agent id
    // serializes the critical section cluster-wide. The count/claim run on the
    // autocommit pool (not this transaction) on purpose: each claim commits
    // immediately, so the running-count is durable and visible to the next lock
    // holder by the time this transaction commits and releases the lock.
    const claimedRuns = await db.transaction(async (lockTx) => {
      await lockTx.execute(
        sql`select pg_advisory_xact_lock(hashtextextended(${agentId}::text, 0::int8))`,
      );

      const runningCount = await countRunningRunsForAgent(agentId);
      const availableSlots = Math.max(0, policy.maxConcurrentRuns - runningCount);
      if (availableSlots <= 0) return [];

      const queuedRuns = await db
        .select()
        .from(heartbeatRuns)
        .where(and(eq(heartbeatRuns.agentId, agentId), eq(heartbeatRuns.status, "queued")))
        .orderBy(asc(heartbeatRuns.createdAt))
        .limit(availableSlots);
      if (queuedRuns.length === 0) return [];

      const claimed: Array<typeof heartbeatRuns.$inferSelect> = [];
      for (const queuedRun of queuedRuns) {
        const claimedRun = await claimQueuedRun(queuedRun);
        if (claimedRun) claimed.push(claimedRun);
      }
      return claimed;
    });
    if (claimedRuns.length === 0) return [];

    // Fire executions after the advisory lock has been released (transaction
    // committed) so long-running adapter work never holds the per-agent lock.
    for (const claimedRun of claimedRuns) {
      void executeRun(claimedRun.id).catch((err) => {
        logger.error({ err, runId: claimedRun.id }, "queued heartbeat execution failed");
      });
    }
    return claimedRuns;
  }

  async function executeRun(runId: string) {
    let run = await getRun(runId);
    if (!run) return;
    if (run.status !== "queued" && run.status !== "running") return;

    if (run.status === "queued") {
      const claimed = await claimQueuedRun(run);
      if (!claimed) {
        // Another worker has already claimed or finalized this run.
        return;
      }
      run = claimed;
    }

    activeRunExecutions.add(run.id);

    try {
    const agent = await getAgent(run.agentId);
    if (!agent) {
      await setRunStatus(runId, "failed", {
        error: "Agent not found",
        errorCode: "agent_not_found",
        finishedAt: new Date(),
      });
      await setWakeupStatus(run.wakeupRequestId, "failed", {
        finishedAt: new Date(),
        error: "Agent not found",
      });
      const failedRun = await getRun(runId);
      if (failedRun) await releaseIssueExecutionAndPromote(failedRun);
      return;
    }

    const runtime = await ensureRuntimeState(agent);
    const context = parseObject(run.contextSnapshot);
    const taskKey = deriveTaskKey(context, null);
    const sessionCodec = getAdapterSessionCodec(agent.adapterType);
    let issueId = readNonEmptyString(context.issueId);
    const issueContextRaw = issueId
      ? await db
          .select({
            id: issues.id,
            identifier: issues.identifier,
            title: issues.title,
            description: issues.description,
            status: issues.status,
            projectId: issues.projectId,
            projectWorkspaceId: issues.projectWorkspaceId,
            executionWorkspaceId: issues.executionWorkspaceId,
            executionWorkspacePreference: issues.executionWorkspacePreference,
            assigneeAgentId: issues.assigneeAgentId,
            assigneeAdapterOverrides: issues.assigneeAdapterOverrides,
            executionWorkspaceSettings: issues.executionWorkspaceSettings,
          })
          .from(issues)
          .where(eq(issues.id, issueId))
          .then((rows) => rows[0] ?? null)
      : null;
    // Clear stale context issueId if the task is already done/cancelled — allows auto-select to find a new task
    const issueContext = (() => {
      if (issueContextRaw && (issueContextRaw.status === "done" || issueContextRaw.status === "cancelled")) {
        logger.info(
          { agentId: agent.id, issueId, issueIdentifier: issueContextRaw.identifier, status: issueContextRaw.status },
          "task-injection: clearing stale issueId (task already completed)",
        );
        issueId = null;
        delete context.issueId;
        delete context.taskId;
        return null;
      }
      return issueContextRaw;
    })();
    const issueAssigneeOverrides =
      issueContext && issueContext.assigneeAgentId === agent.id
        ? parseIssueAssigneeAdapterOverrides(
            issueContext.assigneeAdapterOverrides,
          )
        : null;
    const isolatedWorkspacesEnabled = (await instanceSettings.getExperimental()).enableIsolatedWorkspaces;
    const issueExecutionWorkspaceSettings = isolatedWorkspacesEnabled
      ? parseIssueExecutionWorkspaceSettings(issueContext?.executionWorkspaceSettings)
      : null;
    const contextProjectId = readNonEmptyString(context.projectId);
    const executionProjectId = issueContext?.projectId ?? contextProjectId;
    const projectExecutionWorkspacePolicy = executionProjectId
      ? await db
          .select({ executionWorkspacePolicy: projects.executionWorkspacePolicy })
          .from(projects)
          .where(eq(projects.id, executionProjectId))
          .then((rows) =>
            gateProjectExecutionWorkspacePolicy(
              parseProjectExecutionWorkspacePolicy(rows[0]?.executionWorkspacePolicy),
              isolatedWorkspacesEnabled,
            ))
      : null;
    const taskSession = taskKey
      ? await getTaskSession(agent.id, agent.adapterType, taskKey)
      : null;
    const resetTaskSession = shouldResetTaskSessionForWake(context);
    const sessionResetReason = describeSessionResetReason(context);
    const taskSessionForRun = resetTaskSession ? null : taskSession;
    const explicitResumeSessionParams = normalizeSessionParams(
      sessionCodec.deserialize(parseObject(context.resumeSessionParams)),
    );
    const explicitResumeSessionDisplayId = truncateDisplayId(
      readNonEmptyString(context.resumeSessionDisplayId) ??
        (sessionCodec.getDisplayId ? sessionCodec.getDisplayId(explicitResumeSessionParams) : null) ??
        readNonEmptyString(explicitResumeSessionParams?.sessionId),
    );
    const previousSessionParams =
      explicitResumeSessionParams ??
      (explicitResumeSessionDisplayId ? { sessionId: explicitResumeSessionDisplayId } : null) ??
      normalizeSessionParams(sessionCodec.deserialize(taskSessionForRun?.sessionParamsJson ?? null));
    const config = parseObject(agent.adapterConfig);
    const executionWorkspaceMode = resolveExecutionWorkspaceMode({
      projectPolicy: projectExecutionWorkspacePolicy,
      issueSettings: issueExecutionWorkspaceSettings,
      legacyUseProjectWorkspace: issueAssigneeOverrides?.useProjectWorkspace ?? null,
    });
    const resolvedWorkspace = await resolveWorkspaceForRun(
      agent,
      context,
      previousSessionParams,
      { useProjectWorkspace: executionWorkspaceMode !== "agent_default" },
    );
    const workspaceManagedConfig = buildExecutionWorkspaceAdapterConfig({
      agentConfig: config,
      projectPolicy: projectExecutionWorkspacePolicy,
      issueSettings: issueExecutionWorkspaceSettings,
      mode: executionWorkspaceMode,
      legacyUseProjectWorkspace: issueAssigneeOverrides?.useProjectWorkspace ?? null,
    });
    const mergedConfig = issueAssigneeOverrides?.adapterConfig
      ? { ...workspaceManagedConfig, ...issueAssigneeOverrides.adapterConfig }
      : workspaceManagedConfig;
    const { config: resolvedConfig, secretKeys } = await secretsSvc.resolveAdapterConfigForRuntime(
      mergedConfig,
    );
    const runtimeSkillEntries = await skillsSvc.listRuntimeSkillEntries();
    const runtimeConfig = {
      ...resolvedConfig,
      paperclipRuntimeSkills: runtimeSkillEntries,
    };
    const issueRef = issueContext
      ? {
          id: issueContext.id,
          identifier: issueContext.identifier,
          title: issueContext.title,
          projectId: issueContext.projectId,
          projectWorkspaceId: issueContext.projectWorkspaceId,
          executionWorkspaceId: issueContext.executionWorkspaceId,
          executionWorkspacePreference: issueContext.executionWorkspacePreference,
        }
      : null;
    const existingExecutionWorkspace =
      issueRef?.executionWorkspaceId ? await executionWorkspacesSvc.getById(issueRef.executionWorkspaceId) : null;
    const workspaceOperationRecorder = workspaceOperationsSvc.createRecorder({
      heartbeatRunId: run.id,
      executionWorkspaceId: existingExecutionWorkspace?.id ?? null,
    });
    const executionWorkspace = await realizeExecutionWorkspace({
      base: {
        baseCwd: resolvedWorkspace.cwd,
        source: resolvedWorkspace.source,
        projectId: resolvedWorkspace.projectId,
        workspaceId: resolvedWorkspace.workspaceId,
        repoUrl: resolvedWorkspace.repoUrl,
        repoRef: resolvedWorkspace.repoRef,
      },
      config: runtimeConfig,
      issue: issueRef,
      agent: {
        id: agent.id,
        name: agent.name,
      },
      recorder: workspaceOperationRecorder,
    });
    const resolvedProjectId = executionWorkspace.projectId ?? issueRef?.projectId ?? executionProjectId ?? null;
    const resolvedProjectWorkspaceId = issueRef?.projectWorkspaceId ?? resolvedWorkspace.workspaceId ?? null;
    const shouldReuseExisting =
      issueRef?.executionWorkspacePreference === "reuse_existing" &&
      existingExecutionWorkspace &&
      existingExecutionWorkspace.status !== "archived";
    let persistedExecutionWorkspace = null;
    try {
      persistedExecutionWorkspace = shouldReuseExisting && existingExecutionWorkspace
        ? await executionWorkspacesSvc.update(existingExecutionWorkspace.id, {
            cwd: executionWorkspace.cwd,
            repoUrl: executionWorkspace.repoUrl,
            baseRef: executionWorkspace.repoRef,
            branchName: executionWorkspace.branchName,
            providerType: executionWorkspace.strategy === "git_worktree" ? "git_worktree" : "local_fs",
            providerRef: executionWorkspace.worktreePath,
            status: "active",
            lastUsedAt: new Date(),
            metadata: {
              ...(existingExecutionWorkspace.metadata ?? {}),
              source: executionWorkspace.source,
              createdByRuntime: executionWorkspace.created,
            },
          })
        : resolvedProjectId
          ? await executionWorkspacesSvc.create({
              projectId: resolvedProjectId,
              projectWorkspaceId: resolvedProjectWorkspaceId,
              sourceIssueId: issueRef?.id ?? null,
              mode:
                executionWorkspaceMode === "isolated_workspace"
                  ? "isolated_workspace"
                  : executionWorkspaceMode === "operator_branch"
                    ? "operator_branch"
                    : executionWorkspaceMode === "agent_default"
                      ? "adapter_managed"
                      : "shared_workspace",
              strategyType: executionWorkspace.strategy === "git_worktree" ? "git_worktree" : "project_primary",
              name: executionWorkspace.branchName ?? issueRef?.identifier ?? `workspace-${agent.id.slice(0, 8)}`,
              status: "active",
              cwd: executionWorkspace.cwd,
              repoUrl: executionWorkspace.repoUrl,
              baseRef: executionWorkspace.repoRef,
              branchName: executionWorkspace.branchName,
              providerType: executionWorkspace.strategy === "git_worktree" ? "git_worktree" : "local_fs",
              providerRef: executionWorkspace.worktreePath,
              lastUsedAt: new Date(),
              openedAt: new Date(),
              metadata: {
                source: executionWorkspace.source,
                createdByRuntime: executionWorkspace.created,
              },
            })
          : null;
    } catch (error) {
      if (executionWorkspace.created) {
        try {
          await cleanupExecutionWorkspaceArtifacts({
            workspace: {
              id: existingExecutionWorkspace?.id ?? `transient-${run.id}`,
              cwd: executionWorkspace.cwd,
              providerType: executionWorkspace.strategy === "git_worktree" ? "git_worktree" : "local_fs",
              providerRef: executionWorkspace.worktreePath,
              branchName: executionWorkspace.branchName,
              repoUrl: executionWorkspace.repoUrl,
              baseRef: executionWorkspace.repoRef,
              projectId: resolvedProjectId,
              projectWorkspaceId: resolvedProjectWorkspaceId,
              sourceIssueId: issueRef?.id ?? null,
              metadata: {
                createdByRuntime: true,
                source: executionWorkspace.source,
              },
            },
            projectWorkspace: {
              cwd: resolvedWorkspace.cwd,
              cleanupCommand: null,
            },
            teardownCommand: projectExecutionWorkspacePolicy?.workspaceStrategy?.teardownCommand ?? null,
            recorder: workspaceOperationRecorder,
          });
        } catch (cleanupError) {
          logger.warn(
            {
              runId: run.id,
              issueId,
              executionWorkspaceCwd: executionWorkspace.cwd,
              cleanupError: cleanupError instanceof Error ? cleanupError.message : String(cleanupError),
            },
            "Failed to cleanup realized execution workspace after persistence failure",
          );
        }
      }
      throw error;
    }
    await workspaceOperationRecorder.attachExecutionWorkspaceId(persistedExecutionWorkspace?.id ?? null);
    if (
      existingExecutionWorkspace &&
      persistedExecutionWorkspace &&
      existingExecutionWorkspace.id !== persistedExecutionWorkspace.id &&
      existingExecutionWorkspace.status === "active"
    ) {
      await executionWorkspacesSvc.update(existingExecutionWorkspace.id, {
        status: "idle",
        cleanupReason: null,
      });
    }
    if (issueId && persistedExecutionWorkspace) {
      const nextIssueWorkspaceMode = issueExecutionWorkspaceModeForPersistedWorkspace(persistedExecutionWorkspace.mode);
      const shouldSwitchIssueToExistingWorkspace =
        issueRef?.executionWorkspacePreference === "reuse_existing" ||
        executionWorkspaceMode === "isolated_workspace" ||
        executionWorkspaceMode === "operator_branch";
      const nextIssuePatch: Record<string, unknown> = {};
      if (issueRef?.executionWorkspaceId !== persistedExecutionWorkspace.id) {
        nextIssuePatch.executionWorkspaceId = persistedExecutionWorkspace.id;
      }
      if (resolvedProjectWorkspaceId && issueRef?.projectWorkspaceId !== resolvedProjectWorkspaceId) {
        nextIssuePatch.projectWorkspaceId = resolvedProjectWorkspaceId;
      }
      if (shouldSwitchIssueToExistingWorkspace) {
        nextIssuePatch.executionWorkspacePreference = "reuse_existing";
        nextIssuePatch.executionWorkspaceSettings = {
          ...(issueExecutionWorkspaceSettings ?? {}),
          mode: nextIssueWorkspaceMode,
        };
      }
      if (Object.keys(nextIssuePatch).length > 0) {
        await issuesSvc.update(issueId, nextIssuePatch);
      }
    }
    if (persistedExecutionWorkspace) {
      context.executionWorkspaceId = persistedExecutionWorkspace.id;
      await db
        .update(heartbeatRuns)
        .set({
          contextSnapshot: context,
          updatedAt: new Date(),
        })
        .where(eq(heartbeatRuns.id, run.id));
    }
    const runtimeSessionResolution = resolveRuntimeSessionParamsForWorkspace({
      agentId: agent.id,
      previousSessionParams,
      resolvedWorkspace: {
        ...resolvedWorkspace,
        cwd: executionWorkspace.cwd,
      },
    });
    const runtimeSessionParams = runtimeSessionResolution.sessionParams;
    const runtimeWorkspaceWarnings = [
      ...resolvedWorkspace.warnings,
      ...executionWorkspace.warnings,
      ...(runtimeSessionResolution.warning ? [runtimeSessionResolution.warning] : []),
      ...(resetTaskSession && sessionResetReason
        ? [
            taskKey
              ? `Skipping saved session resume for task "${taskKey}" because ${sessionResetReason}.`
              : `Skipping saved session resume because ${sessionResetReason}.`,
          ]
        : []),
    ];
    context.paperclipWorkspace = {
      cwd: executionWorkspace.cwd,
      source: executionWorkspace.source,
      mode: executionWorkspaceMode,
      strategy: executionWorkspace.strategy,
      projectId: executionWorkspace.projectId,
      workspaceId: executionWorkspace.workspaceId,
      repoUrl: executionWorkspace.repoUrl,
      repoRef: executionWorkspace.repoRef,
      branchName: executionWorkspace.branchName,
      worktreePath: executionWorkspace.worktreePath,
      agentHome: await (async () => {
        const home = resolveDefaultAgentWorkspaceDir(agent.id);
        await fs.mkdir(home, { recursive: true });
        return home;
      })(),
    };
    context.paperclipWorkspaces = resolvedWorkspace.workspaceHints;

    // Inject issue title/description into context for agents without the paperclip skill.
    // These agents can't fetch task details via API, so they need it in their prompt context.
    // If no issueContext (agent woken without a specific task), find their first todo task.
    const desiredSkills = Array.isArray(config.desiredSkills) ? config.desiredSkills : [];
    const agentHasPaperclipSkill = desiredSkills.some((s: unknown) => s === "paperclip");
    logger.info(
      { agentId: agent.id, agentName: agent.name, hasPaperclipSkill: agentHasPaperclipSkill, issueId, desiredSkills },
      "task-injection: checking agent skill status",
    );
    if (!agentHasPaperclipSkill) {
      let taskContext = issueContext;
      if (!taskContext) {
        // Agent woken without a specific task — find a task to resume.
        // Covers all active statuses the agent could own:
        //   - in_progress: mid-flight Worker task from a prior run that died
        //   - in_review:   Reviewer/Architect verify task (assignment wake only
        //                  fires once; later timer wakes need to find it too)
        //   - todo:        fresh Worker work
        // Priority: in_progress > in_review > todo.
        const firstTask = await db
          .select()
          .from(issues)
          .where(
            and(
              eq(issues.assigneeAgentId, agent.id),
              inArray(issues.status, ["in_progress", "in_review", "todo"]),
            ),
          )
          .orderBy(
            sql`CASE ${issues.status} WHEN 'in_progress' THEN 0 WHEN 'in_review' THEN 1 ELSE 2 END`,
            asc(issues.createdAt),
          )
          .limit(1)
          .then((rows) => rows[0] ?? null);
        logger.info(
          { agentId: agent.id, foundTask: !!firstTask, taskId: firstTask?.id, taskIdentifier: firstTask?.identifier, taskStatus: firstTask?.status },
          "task-injection: auto-select result",
        );
        if (firstTask) {
          taskContext = firstTask;
          // Set issueId in context AND local variable so auto-done works after run completes
          context.issueId = firstTask.id;
          context.taskId = firstTask.id;
          issueId = firstTask.id;
        }
      } else {
        logger.info(
          { agentId: agent.id, issueId, issueIdentifier: taskContext.identifier },
          "task-injection: using explicit issue context",
        );
      }
      if (taskContext) {
        context.issueTitle = taskContext.title;
        context.issueDescription = taskContext.description ?? "";
        context.issueIdentifier = taskContext.identifier;
        context.issueOperatorNotes = renderOperatorNotes(
          await db
            .select({ authorUserId: issueComments.authorUserId, body: issueComments.body, createdAt: issueComments.createdAt })
            .from(issueComments)
            .where(eq(issueComments.issueId, taskContext.id))
            .orderBy(desc(issueComments.createdAt))
            .limit(50),
        );
      } else {
        // No task found and no explicit issueId in context. Agents without the
        // paperclip skill have nothing to do — their prompt template renders
        // empty task fields, so invoking the adapter would waste a paid API call
        // on a prompt that reduces to "your task:  — \n\n". Short-circuit to
        // cancelled with a clear reason instead.
        logger.info(
          { agentId: agent.id, agentName: agent.name, runId: run.id },
          "skipping run: no task available for agent without paperclip skill",
        );
        const skipped = await setRunStatus(run.id, "cancelled", {
          finishedAt: new Date(),
          error: "No task available for agent",
          errorCode: "no_task",
        });
        await setWakeupStatus(run.wakeupRequestId, "cancelled", {
          finishedAt: new Date(),
          error: "No task available for agent",
        });
        if (skipped) {
          await appendRunEvent(skipped, 1, {
            eventType: "lifecycle",
            stream: "system",
            level: "info",
            message: "run skipped: no task available",
          });
          await releaseIssueExecutionAndPromote(skipped);
        }
        await finalizeAgentStatus(run.agentId, "cancelled");
        return;
      }
    }

    const runtimeServiceIntents = (() => {
      const runtimeConfig = parseObject(resolvedConfig.workspaceRuntime);
      return Array.isArray(runtimeConfig.services)
        ? runtimeConfig.services.filter(
            (value): value is Record<string, unknown> => typeof value === "object" && value !== null,
          )
        : [];
    })();
    if (runtimeServiceIntents.length > 0) {
      context.paperclipRuntimeServiceIntents = runtimeServiceIntents;
    } else {
      delete context.paperclipRuntimeServiceIntents;
    }
    if (executionWorkspace.projectId && !readNonEmptyString(context.projectId)) {
      context.projectId = executionWorkspace.projectId;
    }
    const runtimeSessionFallback = taskKey || resetTaskSession ? null : runtime.sessionId;
    let previousSessionDisplayId = truncateDisplayId(
      explicitResumeSessionDisplayId ??
        taskSessionForRun?.sessionDisplayId ??
        (sessionCodec.getDisplayId ? sessionCodec.getDisplayId(runtimeSessionParams) : null) ??
        readNonEmptyString(runtimeSessionParams?.sessionId) ??
        runtimeSessionFallback,
    );
    let runtimeSessionIdForAdapter =
      readNonEmptyString(runtimeSessionParams?.sessionId) ?? runtimeSessionFallback;
    let runtimeSessionParamsForAdapter = runtimeSessionParams;

    const sessionCompaction = await evaluateSessionCompaction({
      agent,
      sessionId: previousSessionDisplayId ?? runtimeSessionIdForAdapter,
      issueId,
    });
    if (sessionCompaction.rotate) {
      context.paperclipSessionHandoffMarkdown = sessionCompaction.handoffMarkdown;
      context.paperclipSessionRotationReason = sessionCompaction.reason;
      context.paperclipPreviousSessionId = previousSessionDisplayId ?? runtimeSessionIdForAdapter;
      runtimeSessionIdForAdapter = null;
      runtimeSessionParamsForAdapter = null;
      previousSessionDisplayId = null;
      if (sessionCompaction.reason) {
        runtimeWorkspaceWarnings.push(
          `Starting a fresh session because ${sessionCompaction.reason}.`,
        );
      }
    } else {
      delete context.paperclipSessionHandoffMarkdown;
      delete context.paperclipSessionRotationReason;
      delete context.paperclipPreviousSessionId;
    }

    const runtimeForAdapter = {
      sessionId: runtimeSessionIdForAdapter,
      sessionParams: runtimeSessionParamsForAdapter,
      sessionDisplayId: previousSessionDisplayId,
      taskKey,
    };

    let seq = 1;
    let handle: RunLogHandle | null = null;
    let stdoutExcerpt = "";
    let stderrExcerpt = "";
    try {
      const startedAt = run.startedAt ?? new Date();
      const runningWithSession = await db
        .update(heartbeatRuns)
        .set({
          startedAt,
          sessionIdBefore: runtimeForAdapter.sessionDisplayId ?? runtimeForAdapter.sessionId,
          contextSnapshot: context,
          updatedAt: new Date(),
        })
        .where(eq(heartbeatRuns.id, run.id))
        .returning()
        .then((rows) => rows[0] ?? null);
      if (runningWithSession) run = runningWithSession;

      const runningAgent = await db
        .update(agents)
        .set({ status: "running", updatedAt: new Date() })
        .where(eq(agents.id, agent.id))
        .returning()
        .then((rows) => rows[0] ?? null);

      if (runningAgent) {
        publishLiveEvent({
          type: "agent.status",
          payload: {
            agentId: runningAgent.id,
            status: runningAgent.status,
            outcome: "running",
          },
        });
      }

      const currentRun = run;
      await appendRunEvent(currentRun, seq++, {
        eventType: "lifecycle",
        stream: "system",
        level: "info",
        message: "run started",
      });

      // Auto-advance task to in_progress for agents without the paperclip skill.
      // These agents can't PATCH their own status, so the server reflects the run
      // lifecycle into the task: todo → in_progress on run start, mirrored by
      // in_progress → done on run success (see auto-done block below).
      // Only transitions from `todo` — leaves `in_review` (Architect verify) alone,
      // since in_review already means "review in progress".
      //
      // A task already parked `in_review` is a re-dispatched stage. Its exit
      // cannot change the status, so the stage-completion wake below decides
      // whether it advanced by comparing the task branch on origin before and
      // after the run; take the "before" reading here. Other statuses skip the
      // git call: their exit is judged by the status transition.
      let preRunOriginHead: { sha: string | null } | null = null;
      if (!agentHasPaperclipSkill && issueId) {
        const runningIssue = await issuesSvc.getById(issueId);
        if (runningIssue && runningIssue.status === "todo") {
          const advanced = await issuesSvc.update(
            issueId,
            { status: "in_progress" },
            {
              actor: { actorType: "agent", actorId: agent.id, agentId: agent.id, runId: run.id },
              source: "no_skill_run_start",
            },
            { expectedStatuses: ["todo"] },
          );
          logger.info(
            { issueId, agentId: agent.id, runId: run.id },
            advanced
              ? "auto-advanced task to in_progress for agent without paperclip skill"
              : "left task as it is for agent without paperclip skill: it moved off todo, or was deleted, before the run start wrote",
          );
        }
        if (runningIssue && runningIssue.status === "in_review") {
          preRunOriginHead = await readOriginBranchHead(
            executionWorkspace.worktreePath ?? executionWorkspace.cwd,
            executionWorkspace.branchName ?? `task/${runningIssue.identifier}`,
          );
        }
      }

      handle = await runLogStore.begin({
        agentId: run.agentId,
        runId,
      });

      await db
        .update(heartbeatRuns)
        .set({
          logStore: handle.store,
          logRef: handle.logRef,
          updatedAt: new Date(),
        })
        .where(eq(heartbeatRuns.id, runId));

      const currentUserRedactionOptions = await getCurrentUserRedactionOptions();
      const onLog = async (stream: "stdout" | "stderr", chunk: string) => {
        const sanitizedChunk = redactCurrentUserText(chunk, currentUserRedactionOptions);
        if (stream === "stdout") stdoutExcerpt = appendExcerpt(stdoutExcerpt, sanitizedChunk);
        if (stream === "stderr") stderrExcerpt = appendExcerpt(stderrExcerpt, sanitizedChunk);
        const ts = new Date().toISOString();

        if (handle) {
          await runLogStore.append(handle, {
            stream,
            chunk: sanitizedChunk,
            ts,
          });
        }

        const payloadChunk =
          sanitizedChunk.length > MAX_LIVE_LOG_CHUNK_BYTES
            ? sanitizedChunk.slice(sanitizedChunk.length - MAX_LIVE_LOG_CHUNK_BYTES)
            : sanitizedChunk;

        publishLiveEvent({
          type: "heartbeat.run.log",
          payload: {
            runId: run.id,
            agentId: run.agentId,
            ts,
            stream,
            chunk: payloadChunk,
            truncated: payloadChunk.length !== sanitizedChunk.length,
          },
        });
      };
      for (const warning of runtimeWorkspaceWarnings) {
        const logEntry = formatRuntimeWorkspaceWarningLog(warning);
        await onLog(logEntry.stream, logEntry.chunk);
      }
      const adapterEnv = Object.fromEntries(
        Object.entries(parseObject(resolvedConfig.env)).filter(
          (entry): entry is [string, string] => typeof entry[0] === "string" && typeof entry[1] === "string",
        ),
      );
      const runtimeServices = await ensureRuntimeServicesForRun({
        db,
        runId: run.id,
        agent: {
          id: agent.id,
          name: agent.name,
        },
        issue: issueRef,
        workspace: executionWorkspace,
        executionWorkspaceId: persistedExecutionWorkspace?.id ?? issueRef?.executionWorkspaceId ?? null,
        config: resolvedConfig,
        adapterEnv,
        onLog,
      });
      if (runtimeServices.length > 0) {
        context.paperclipRuntimeServices = runtimeServices;
        context.paperclipRuntimePrimaryUrl =
          runtimeServices.find((service) => readNonEmptyString(service.url))?.url ?? null;
        await db
          .update(heartbeatRuns)
          .set({
            contextSnapshot: context,
            updatedAt: new Date(),
          })
          .where(eq(heartbeatRuns.id, run.id));
      }
      if (issueId && (executionWorkspace.created || runtimeServices.some((service) => !service.reused))) {
        try {
          await issuesSvc.addComment(
            issueId,
            buildWorkspaceReadyComment({
              workspace: executionWorkspace,
              runtimeServices,
            }),
            { agentId: agent.id },
          );
        } catch (err) {
          await onLog(
            "stderr",
            `[paperclip] Failed to post workspace-ready comment: ${err instanceof Error ? err.message : String(err)}\n`,
          );
        }
      }
      const onAdapterMeta = async (meta: AdapterInvocationMeta) => {
        if (meta.env && secretKeys.size > 0) {
          for (const key of secretKeys) {
            if (key in meta.env) meta.env[key] = "***REDACTED***";
          }
        }
        await appendRunEvent(currentRun, seq++, {
          eventType: "adapter.invoke",
          stream: "system",
          level: "info",
          message: "adapter invocation",
          payload: meta as unknown as Record<string, unknown>,
        });
      };

      const adapter = getServerAdapter(agent.adapterType);
      const authToken = adapter.supportsLocalAgentJwt
        ? createLocalAgentJwt(agent.id, agent.adapterType, run.id)
        : null;
      if (adapter.supportsLocalAgentJwt && !authToken) {
        logger.warn(
          {
            agentId: agent.id,
            runId: run.id,
            adapterType: agent.adapterType,
          },
          "local agent jwt secret missing or invalid; running without injected PAPERCLIP_API_KEY",
        );
      }
      // Race adapter.execute against a per-run watchdog. The watchdog rejects on:
      //   (a) hard timeout (policy.runHardTimeoutMs, per-agent override or global default), or
      //   (b) the reaper aborting it after detecting the child PID is dead.
      // Without this, an adapter that never resolves its execute promise (hung child,
      // missing close event) wedges executeRun and the agent's start-lock chain.
      const policy = parseHeartbeatPolicy(agent);
      const watchdog = createRunWatchdog({
        timeoutMs: policy.runHardTimeoutMs,
        onAbort: (reason) => {
          logger.warn(
            { runId: run.id, agentId: agent.id, agentName: agent.name, reason },
            "watchdog aborted heartbeat run — adapter.execute did not settle in time",
          );
        },
      });
      runWatchdogs.set(run.id, watchdog);
      let adapterResult: AdapterExecutionResult;
      try {
        adapterResult = await Promise.race([
          adapter.execute({
            runId: run.id,
            agent,
            runtime: runtimeForAdapter,
            config: runtimeConfig,
            context,
            onLog,
            onMeta: onAdapterMeta,
            onSpawn: async (meta) => {
              await persistRunProcessMetadata(run.id, meta);
            },
            authToken: authToken ?? undefined,
          }),
          watchdog.promise,
        ]);
      } finally {
        watchdog.cleanup();
        runWatchdogs.delete(run.id);
      }
      const adapterManagedRuntimeServices = adapterResult.runtimeServices
        ? await persistAdapterManagedRuntimeServices({
            db,
            adapterType: agent.adapterType,
            runId: run.id,
            agent: {
              id: agent.id,
              name: agent.name,
            },
            issue: issueRef,
            workspace: executionWorkspace,
            reports: adapterResult.runtimeServices,
          })
        : [];
      if (adapterManagedRuntimeServices.length > 0) {
        const combinedRuntimeServices = [
          ...runtimeServices,
          ...adapterManagedRuntimeServices,
        ];
        context.paperclipRuntimeServices = combinedRuntimeServices;
        context.paperclipRuntimePrimaryUrl =
          combinedRuntimeServices.find((service) => readNonEmptyString(service.url))?.url ?? null;
        await db
          .update(heartbeatRuns)
          .set({
            contextSnapshot: context,
            updatedAt: new Date(),
          })
          .where(eq(heartbeatRuns.id, run.id));
        if (issueId) {
          try {
            await issuesSvc.addComment(
              issueId,
              buildWorkspaceReadyComment({
                workspace: executionWorkspace,
                runtimeServices: adapterManagedRuntimeServices,
              }),
              { agentId: agent.id },
            );
          } catch (err) {
            await onLog(
              "stderr",
              `[paperclip] Failed to post adapter-managed runtime comment: ${err instanceof Error ? err.message : String(err)}\n`,
            );
          }
        }
      }
      const nextSessionState = resolveNextSessionState({
        codec: sessionCodec,
        adapterResult,
        previousParams: previousSessionParams,
        previousDisplayId: runtimeForAdapter.sessionDisplayId,
        previousLegacySessionId: runtimeForAdapter.sessionId,
      });
      const rawUsage = normalizeUsageTotals(adapterResult.usage);
      const sessionUsageResolution = await resolveNormalizedUsageForSession({
        agentId: agent.id,
        runId: run.id,
        sessionId: nextSessionState.displayId ?? nextSessionState.legacySessionId,
        rawUsage,
      });
      const normalizedUsage = sessionUsageResolution.normalizedUsage;

      let outcome: "succeeded" | "failed" | "cancelled" | "timed_out";
      const latestRun = await getRun(run.id);
      if (latestRun?.status === "cancelled") {
        outcome = "cancelled";
      } else if (adapterResult.timedOut) {
        outcome = "timed_out";
      } else if ((adapterResult.exitCode ?? 0) === 0 && !adapterResult.errorMessage) {
        outcome = "succeeded";
      } else {
        outcome = "failed";
      }

      let logSummary: { bytes: number; sha256?: string; compressed: boolean } | null = null;
      if (handle) {
        logSummary = await runLogStore.finalize(handle);
      }

      const status =
        outcome === "succeeded"
          ? "succeeded"
          : outcome === "cancelled"
            ? "cancelled"
            : outcome === "timed_out"
              ? "timed_out"
              : "failed";

      // Include peakContextTokens in the guard: a run that died before emitting a
      // result event has neither usage totals nor a cost, and that is exactly the
      // run whose size is worth recording. Without this it would be measured and
      // then dropped.
      const usageJson =
        normalizedUsage
        || adapterResult.costUsd != null
        || (typeof adapterResult.peakContextTokens === "number" && adapterResult.peakContextTokens > 0)
          ? ({
              ...(normalizedUsage ?? {}),
              ...(rawUsage ? {
                rawInputTokens: rawUsage.inputTokens,
                rawCachedInputTokens: rawUsage.cachedInputTokens,
                rawOutputTokens: rawUsage.outputTokens,
              } : {}),
              ...(sessionUsageResolution.derivedFromSessionTotals ? { usageSource: "session_delta" } : {}),
              ...((nextSessionState.displayId ?? nextSessionState.legacySessionId)
                ? { persistedSessionId: nextSessionState.displayId ?? nextSessionState.legacySessionId }
                : {}),
              ...(typeof adapterResult.peakContextTokens === "number" && adapterResult.peakContextTokens > 0
                ? { peakContextTokens: adapterResult.peakContextTokens }
                : {}),
              sessionReused: runtimeForAdapter.sessionId != null || runtimeForAdapter.sessionDisplayId != null,
              taskSessionReused: taskSessionForRun != null,
              freshSession: runtimeForAdapter.sessionId == null && runtimeForAdapter.sessionDisplayId == null,
              sessionRotated: sessionCompaction.rotate,
              sessionRotationReason: sessionCompaction.reason,
              provider: readNonEmptyString(adapterResult.provider) ?? "unknown",
              biller: resolveLedgerBiller(adapterResult),
              model: readNonEmptyString(adapterResult.model) ?? "unknown",
              ...(adapterResult.costUsd != null ? { costUsd: adapterResult.costUsd } : {}),
              billingType: normalizeLedgerBillingType(adapterResult.billingType),
            } as Record<string, unknown>)
          : null;

      await setRunStatus(run.id, status, {
        finishedAt: new Date(),
        error:
          outcome === "succeeded"
            ? null
            : redactCurrentUserText(
                adapterResult.errorMessage ?? (outcome === "timed_out" ? "Timed out" : "Adapter failed"),
                currentUserRedactionOptions,
              ),
        errorCode:
          outcome === "timed_out"
            ? "timeout"
            : outcome === "cancelled"
              ? "cancelled"
              : outcome === "failed"
                ? (adapterResult.errorCode ?? "adapter_failed")
                : null,
        exitCode: adapterResult.exitCode,
        signal: adapterResult.signal,
        usageJson,
        resultJson: adapterResult.resultJson ?? null,
        sessionIdAfter: nextSessionState.displayId ?? nextSessionState.legacySessionId,
        stdoutExcerpt,
        stderrExcerpt,
        logBytes: logSummary?.bytes,
        logSha256: logSummary?.sha256,
        logCompressed: logSummary?.compressed ?? false,
      });

      await setWakeupStatus(run.wakeupRequestId, outcome === "succeeded" ? "completed" : status, {
        finishedAt: new Date(),
        error: adapterResult.errorMessage ?? null,
      });

      const finalizedRun = await getRun(run.id);
      if (finalizedRun) {
        await appendRunEvent(finalizedRun, seq++, {
          eventType: "lifecycle",
          stream: "system",
          level: outcome === "succeeded" ? "info" : "error",
          message: `run ${outcome}`,
          payload: {
            status,
            exitCode: adapterResult.exitCode,
          },
        });
        await releaseIssueExecutionAndPromote(finalizedRun);

        // Auto-mark task done for agents without the paperclip skill.
        // These agents can't update status themselves. When their run succeeds,
        // mark the task done server-side and wake the parent task's assignee
        // so the Coordinator advances the pipeline immediately.
        if (outcome === "succeeded" && issueId) {
          const desiredSkills = Array.isArray(config.desiredSkills) ? config.desiredSkills : [];
          const agentHasPaperclipSkill = desiredSkills.some((s: unknown) => s === "paperclip");
          if (!agentHasPaperclipSkill) {
            const existingIssue = await issuesSvc.getById(issueId);
            const runOwnsTask =
              !!existingIssue &&
              noSkillRunOwnsTask({ runAgentId: agent.id, assigneeAgentId: existingIssue.assigneeAgentId });
            if (existingIssue && !runOwnsTask) {
              // Reassigned while the run was in flight; see noSkillRunOwnsTask.
              logger.info(
                {
                  issueId,
                  agentId: agent.id,
                  runId: run.id,
                  assigneeAgentId: existingIssue.assigneeAgentId,
                  status: existingIssue.status,
                },
                "left task alone after a no-skill run: it was reassigned mid-run, so the run no longer speaks for it",
              );
            }
            if (
              existingIssue &&
              runOwnsTask &&
              existingIssue.status !== "done" &&
              existingIssue.status !== "cancelled"
            ) {
              // Layer-2 anti-masquerade gate (build agents only). Reviewers carry
              // the paperclip skill and self-manage status, so they never reach
              // this block — only the no-skill Workers and the Architect do.
              //
              // A Claude run that bails on a failed cargo/rebase/push gate still
              // exits 0, so run-success is NOT proof the work landed. The only
              // server-checkable proof that a no-skill agent's work left the
              // worktree is its branch appearing on origin (which happens only
              // once a PR is pushed). Invariant (AA-1497 / AA-1498): a no-skill
              // task may auto-complete to `done` ONLY when its branch is on
              // origin. Otherwise the run was at best an intermediate stage
              // (a Worker commits locally and never pushes — by design) or a
              // failed landing (the Architect bailed before pushing); either way
              // the task is held at `in_review`, never `done`, and the parent /
              // Coordinator is woken to advance or re-dispatch. That keeps the
              // legitimate Worker→Reviewer→Architect handoff intact (the wake
              // dispatches the next stage) while making the Coordinator
              // PR-evidence audit a backstop rather than the sole net.
              //
              // FAIL CLOSED: `branchOnOrigin` is true ONLY on a positive
              // ls-remote confirmation (exit 0). A missing ref (exit 2) or ANY
              // other git error withholds `done`. A withheld task that actually
              // landed is self-correcting — re-dispatch is idempotent and the
              // next run confirms the branch — whereas a masqueraded `done` is
              // silent work loss. The prior gate was scoped to
              // role === "architect" with a hard git_worktree precondition and
              // failed OPEN on non-exit-2 errors, so Worker completions (AA-1497)
              // and project_primary Architect runs (AA-1498) slipped through to
              // an unconditional `done`.
              const branchToCheck =
                executionWorkspace.branchName ?? `task/${existingIssue.identifier}`;
              const repoForLsRemote = executionWorkspace.worktreePath ?? executionWorkspace.cwd;
              const postRunOriginHead = await readOriginBranchHead(repoForLsRemote, branchToCheck, (exitCode) =>
                logger.warn(
                  { issueId, agentId: agent.id, role: agent.role, runId: run.id, branch: branchToCheck, exitCode },
                  exitCode === 2
                    ? "Layer-2 masquerade guard: task branch is not on origin — holding in_review for re-dispatch"
                    : "Layer-2 masquerade guard: could not confirm task branch on origin (git error) — failing closed, holding in_review",
                ),
              );
              const branchOnOrigin = postRunOriginHead !== null && postRunOriginHead.sha !== null;

              // Pushed is not landed. A Worker pushes on every successful run
              // without merging anything, so `branchOnOrigin` alone marked tasks
              // `done` whose commits lived only on `task/<id>` — and then fought
              // the Coordinator audit in a flip/revert loop (AA-3297).
              //
              // `done` requires the branch to be reachable from the base ref.
              // Fetch first: this repo is a long-lived worktree whose
              // remote-tracking refs can be many merges stale, and a stale
              // `origin/<base>` answers "not merged" for work that landed.
              // Fails closed on any error, same as above — a withheld `done` is
              // self-correcting via re-dispatch, a false `done` is silent loss.
              const baseRef = executionWorkspace.repoRef ?? "main";
              let branchMerged = false;
              if (branchOnOrigin) {
                try {
                  await execFile("git", ["-C", repoForLsRemote, "fetch", "--quiet", "origin", baseRef], {
                    timeout: 60_000,
                  });
                  await execFile(
                    "git",
                    [
                      "-C",
                      repoForLsRemote,
                      "merge-base",
                      "--is-ancestor",
                      `origin/${branchToCheck}`,
                      `origin/${baseRef}`,
                    ],
                    { timeout: 30_000 },
                  );
                  branchMerged = true;
                } catch (err: unknown) {
                  logger.info(
                    {
                      issueId,
                      agentId: agent.id,
                      runId: run.id,
                      branch: branchToCheck,
                      baseRef,
                      exitCode: (err as { code?: number }).code,
                    },
                    "Layer-2 landing gate: branch is pushed but not reachable from the base ref — holding in_review until it merges",
                  );
                }
              }

              // Surface committed-but-unlanded work as in_review so the
              // Coordinator advances the pipeline (or re-dispatches). Never
              // leave it `in_progress` (looks hung) or flip it `done` (silent
              // strand) — and never promote a task whose status says someone
              // deliberately stopped it (`blocked`, `backlog`, `cancelled`).
              // Promotion is an allowlist; see resolveNoSkillCompletionStatus.
              const nextStatus = resolveNoSkillCompletionStatus({
                currentStatus: existingIssue.status,
                branchOnOrigin,
                branchMerged,
              });
              let promoted = false;
              if (nextStatus) {
                // Guarded on the status read before the git checks above, which
                // take seconds: a status move made meanwhile (a cancel, a hold
                // that parks the task) stands. Unguarded, this was the
                // `cancelled -> in_review` race.
                promoted = !!(await issuesSvc.update(
                  issueId,
                  { status: nextStatus },
                  {
                    actor: { actorType: "agent", actorId: agent.id, agentId: agent.id, runId: run.id },
                    source: "no_skill_completion",
                  },
                  { expectedStatuses: [existingIssue.status] },
                ));
                logger.info(
                  { issueId, agentId: agent.id, runId: run.id, branch: branchToCheck, readStatus: existingIssue.status, nextStatus },
                  !promoted
                    ? "left task as it is for agent without paperclip skill: it moved, or was deleted, while the run's completion was checked"
                    : nextStatus === "done"
                      ? "auto-marked task done for agent without paperclip skill (branch merged into the base ref)"
                      : "held task at in_review for agent without paperclip skill (not merged — awaiting next stage / re-dispatch)",
                );
              } else if (existingIssue.status !== "in_review") {
                logger.info(
                  {
                    issueId,
                    agentId: agent.id,
                    runId: run.id,
                    branch: branchToCheck,
                    heldStatus: existingIssue.status,
                  },
                  "left task at its current status for agent without paperclip skill (status is outside the promotion allowlist — a no-skill exit 0 is not evidence it should advance)",
                );
              }

              // Put the Architect's final message on the task, and block the
              // task when that message carries the escalation marker. See
              // no-skill-run-report.ts for why the marker, and not run state,
              // decides the block. Best-effort: a failure here must not stop the
              // wake below, which is how the pipeline keeps moving.
              //
              // The wake below is left exactly as it is. A blocked task wakes the
              // same next mover the unblocked one would have, once per run, so the
              // Coordinator reads the block and the comment on its next pass
              // instead of the next scheduled sweep. No second wake is added: the
              // comment goes through the service, not the comment route, so it
              // fires no mention or assignee wakes of its own either.
              let escalatedToBlocked = false;
              // The escalation reached the task as a comment, blocked or not: a
              // block skipped because the task moved must still wake the next
              // mover, or the operator handoff reaches nobody.
              let escalationPosted = false;
              const runReport = planNoSkillRunReport({
                role: agent.role,
                currentStatus: existingIssue.status,
                nextStatus,
                resultText: extractRunResultText(adapterResult),
              });
              if (runReport.comment) {
                try {
                  const comment = await issuesSvc.addComment(issueId, runReport.comment, { agentId: agent.id });
                  await logActivity(db, {
                    actorType: "agent",
                    actorId: agent.id,
                    agentId: agent.id,
                    runId: run.id,
                    action: "issue.comment_added",
                    entityType: "issue",
                    entityId: issueId,
                    details: {
                      commentId: comment.id,
                      bodySnippet: comment.body.slice(0, 120),
                      identifier: existingIssue.identifier,
                      issueTitle: existingIssue.title,
                      source: "run_result",
                    },
                  });
                  escalationPosted = runReport.block;
                  const statusBeforeBlock = runReport.block
                    ? escalationBlockExpectedStatus({ readStatus: existingIssue.status, nextStatus, promoted })
                    : null;
                  const blocked = statusBeforeBlock
                    ? await issuesSvc.update(
                      issueId,
                      { status: "blocked" },
                      {
                        actor: { actorType: "agent", actorId: agent.id, agentId: agent.id, runId: run.id },
                        source: "run_escalation",
                        // The `issue.updated` row below is this transition's record.
                        statusLoggedByCaller: true,
                      },
                      { expectedStatuses: [statusBeforeBlock] },
                    )
                    : null;
                  if (runReport.block && !blocked) {
                    // The escalation's comment is on the task; only the block is lost.
                    logger.warn(
                      { issueId, agentId: agent.id, runId: run.id, readStatus: existingIssue.status, reason: runReport.escalationReason },
                      "did not block task on the Architect's escalation marker: it moved, or was deleted, during the run's completion",
                    );
                  }
                  if (blocked) {
                    escalatedToBlocked = true;
                    await logActivity(db, {
                      actorType: "agent",
                      actorId: agent.id,
                      agentId: agent.id,
                      runId: run.id,
                      action: "issue.updated",
                      entityType: "issue",
                      entityId: issueId,
                      details: {
                        status: "blocked",
                        _previous: { status: statusBeforeBlock },
                        source: "run_escalation",
                        escalationReason: runReport.escalationReason,
                        identifier: existingIssue.identifier,
                      },
                    });
                    logger.info(
                      { issueId, agentId: agent.id, runId: run.id, reason: runReport.escalationReason },
                      "blocked task on the Architect's escalation marker",
                    );
                  }
                } catch (err: unknown) {
                  logger.warn(
                    { err, issueId, agentId: agent.id, runId: run.id },
                    "failed to post the Architect's run result on its task, or to block it on the escalation marker",
                  );
                }
              }

              // Wake the next mover so the pipeline advances: the parent's
              // assignee if this is a subtask, otherwise the Coordinator
              // for a top-level task (which has no parent to roll up into).
              //
              // Gated on the run having actually moved the task. See
              // shouldWakeNextMover for why an unconditional wake here storms the
              // Coordinator — it fires on the same exits the branch above has just
              // finished logging as having advanced nothing.
              let wakeTargetAgentId: string | null = null;
              const branchAdvanced = branchAdvancedDuringRun(preRunOriginHead, postRunOriginHead);
              const wakeNextMover = shouldWakeNextMover({
                currentStatus: existingIssue.status,
                nextStatus,
                branchAdvanced,
                escalated: escalatedToBlocked || escalationPosted,
              });
              if (!wakeNextMover) {
                logger.info(
                  {
                    issueId,
                    agentId: agent.id,
                    runId: run.id,
                    heldStatus: existingIssue.status,
                    branchAdvanced,
                  },
                  existingIssue.status === "in_review"
                    ? "suppressed stage-completion wake (the task stayed in_review and its branch on origin did not move — the stage is still in flight)"
                    : "suppressed stage-completion wake (nothing advanced and the status is outside the promotion allowlist)",
                );
              } else if (existingIssue.parentId) {
                const parentIssue = await issuesSvc.getById(existingIssue.parentId);
                // "Is anyone still working on this parent?" — every sibling that
                // is neither done nor cancelled, excluding the child that just
                // finished (its status may not be committed yet, and it is the
                // one thing we know is complete). Same read and same reduction
                // as the REST path, so the two cannot disagree.
                const otherOpenChildren = await issuesSvc.openChildren(existingIssue.parentId, issueId);
                const target = resolveSubtaskWakeTarget({
                  parentStatus: parentIssue?.status ?? null,
                  ...summarizeOpenChildren(otherOpenChildren, parentIssue?.assigneeAgentId ?? null),
                });
                if (target.kind === "none") {
                  logger.info(
                    {
                      issueId,
                      agentId: agent.id,
                      runId: run.id,
                      parentId: existingIssue.parentId,
                      parentStatus: parentIssue?.status ?? null,
                    },
                    `suppressed subtask-completion wake (${target.reason} — nothing downstream can advance)`,
                  );
                } else if (target.kind === "coordinator") {
                  wakeTargetAgentId = await stageDispatcherIdFor(db);
                  logger.info(
                    {
                      issueId,
                      agentId: agent.id,
                      runId: run.id,
                      parentId: existingIssue.parentId,
                      wakeTargetAgentId,
                    },
                    `redirected subtask-completion wake to the Coordinator (${target.reason})`,
                  );
                } else {
                  wakeTargetAgentId = parentIssue?.assigneeAgentId ?? null;
                }
              } else {
                wakeTargetAgentId = await stageDispatcherIdFor(db);
              }
              if (wakeTargetAgentId) {
                const wakePivotId = existingIssue.parentId ?? issueId;
                await enqueueWakeup(wakeTargetAgentId, {
                  source: "automation",
                  triggerDetail: "callback",
                  reason: "subtask_completed",
                  payload: { issueId: wakePivotId, completedSubtaskId: issueId, branchOnOrigin },
                  contextSnapshot: {
                    issueId: wakePivotId,
                    completedSubtaskId: issueId,
                    source: "subtask.completed",
                    branchOnOrigin,
                  },
                }).catch((err: unknown) =>
                  logger.warn(
                    { err, issueId, parentId: existingIssue.parentId, wakeTargetAgentId },
                    "failed to wake next mover on stage completion",
                  ),
                );
              }
            }

            // Chain-wake: if this no-paperclip-skill agent has more queued
            // tasks, fire another assignment-wake immediately so the queue
            // drains without waiting for a new external trigger. Without
            // this, assignment-wakes fire only once per task at create/
            // assign time; if one is missed (server restart, concurrent-run
            // cap, transient failure) the task sits forever because
            // Worker/Reviewer/Architect have no timer wake to fall back on.
            //
            // CRITICAL — exclude the task this run just processed (`issueId`).
            // A no-skill Architect that commits-but-doesn't-land leaves its
            // task at `in_review` (above); since `in_review` sorts ahead of
            // `todo`, the *same* task would otherwise be re-selected here and
            // chain-woken back onto the agent in a reused session, which
            // repeats its last "waiter re-armed / redundant, stopping" stance
            // and loops every ~30s without ever landing — the AA-1582
            // livelock (~$196 burned). Chain-wake only advances the queue to a
            // *different* task; re-running the same one is the next external
            // trigger's job, not this immediate re-fire's.
            //
            // SECOND GUARD (AA-1611) — suppress chain-wake after a *no-progress*
            // run (one that made zero tool calls). The `ne(issues.id, issueId)`
            // guard above only breaks a 1-cycle (re-firing the same task); two
            // no-skill verify tasks both runnable form a 2-cycle: run A →
            // chain-wake selects B (≠A, passes the guard) → run B → chain-wake
            // selects A → … forever. Each run is a no-skill short-circuit that
            // emits text and succeeds without touching the worktree. A run that
            // called no tools advanced nothing, so it must not advance the
            // queue — that breaks the 2-cycle (and any N-cycle) at the source.
            // For the claude_local adapter the CLI `result` event reports
            // `num_turns`; a single-turn text reply with no tool round-trip is
            // `num_turns <= 1` (empirically: real work is always >= 2). When
            // turns can't be measured (other adapters / missing field), fall
            // back to the prior behaviour and allow the chain-wake.
            const numTurnsRaw = adapterResult.resultJson?.num_turns;
            const numTurns =
              typeof numTurnsRaw === "number" ? numTurnsRaw : Number(numTurnsRaw);
            const lastRunMadeNoProgress = Number.isFinite(numTurns) && numTurns <= 1;
            if (lastRunMadeNoProgress) {
              logger.info(
                { agentId: agent.id, issueId, numTurns },
                "skipping chain-wake — last run made zero tool calls (no-progress run must not advance the queue; AA-1611 N-cycle guard)",
              );
            } else {
              const nextTask = await db
                .select()
                .from(issues)
                .where(
                  and(
                    eq(issues.assigneeAgentId, agent.id),
                    ne(issues.id, issueId),
                    inArray(issues.status, ["in_progress", "in_review", "todo"]),
                    inReviewOnlyWhenOwnStageIsLive(agent.id),
                  ),
                )
                .orderBy(
                  sql`CASE ${issues.status} WHEN 'in_progress' THEN 0 WHEN 'in_review' THEN 1 ELSE 2 END`,
                  asc(issues.createdAt),
                )
                .limit(1)
                .then((rows) => rows[0] ?? null);
              // Has this exact task already been chain-woken very recently? If so
              // the previous poll's answer is still current — re-asking burns a
              // full run to re-read a sentinel that has not changed. See
              // CHAIN_WAKE_MIN_INTERVAL_MS.
              let chainWakeSuppressed = false;
              if (nextTask && CHAIN_WAKE_MIN_INTERVAL_MS > 0) {
                const cutoff = new Date(Date.now() - CHAIN_WAKE_MIN_INTERVAL_MS);
                const recent = await db
                  .select({ id: heartbeatRuns.id })
                  .from(heartbeatRuns)
                  .where(
                    and(
                      eq(heartbeatRuns.agentId, agent.id),
                      gt(heartbeatRuns.createdAt, cutoff),
                      sql`${heartbeatRuns.contextSnapshot}->>'source' = 'queue.chain'`,
                      sql`${heartbeatRuns.contextSnapshot}->>'issueId' = ${nextTask.id}`,
                    ),
                  )
                  .limit(1)
                  .then((rows) => rows[0] ?? null);
                if (recent) {
                  chainWakeSuppressed = true;
                  logger.info(
                    { agentId: agent.id, nextTaskId: nextTask.id, withinMs: CHAIN_WAKE_MIN_INTERVAL_MS },
                    "skipping chain-wake — same task was chain-woken within the cooldown (AA-3011 ping-pong guard); the sentinel callback still wakes it when the build finishes",
                  );
                }
              }
              if (nextTask && !chainWakeSuppressed) {
                logger.info(
                  { agentId: agent.id, nextTaskId: nextTask.id, nextTaskIdentifier: nextTask.identifier },
                  "chain-waking agent for next queued task",
                );
                await enqueueWakeup(agent.id, {
                  source: "automation",
                  triggerDetail: "callback",
                  reason: "queue_chain",
                  payload: { issueId: nextTask.id, mutation: "chain_wake" },
                  contextSnapshot: { issueId: nextTask.id, source: "queue.chain" },
                }).catch((err: unknown) =>
                  logger.warn(
                    { err, agentId: agent.id, nextTaskId: nextTask.id },
                    "failed to chain-wake agent on queue continuation",
                  ),
                );
              }
            }
          }
        }
      }

      if (finalizedRun) {
        await updateRuntimeState(agent, finalizedRun, adapterResult, {
          legacySessionId: nextSessionState.legacySessionId,
        }, normalizedUsage);
        if (taskKey) {
          if (adapterResult.clearSession || (!nextSessionState.params && !nextSessionState.displayId)) {
            await clearTaskSessions(agent.id, {
              taskKey,
              adapterType: agent.adapterType,
            });
          } else {
            await upsertTaskSession({
              agentId: agent.id,
              adapterType: agent.adapterType,
              taskKey,
              sessionParamsJson: nextSessionState.params,
              sessionDisplayId: nextSessionState.displayId,
              lastRunId: finalizedRun.id,
              lastError: outcome === "succeeded" ? null : (adapterResult.errorMessage ?? "run_failed"),
            });
          }
        }

        // Clear all task sessions when the agent has no remaining work.
        // This prevents the next wakeup from resuming a stale conversation
        // where the agent's old assumptions no longer hold.
        if (outcome === "succeeded") {
          const remaining = await db
            .select({ count: sql<number>`count(*)` })
            .from(issues)
            .where(
              and(
                eq(issues.assigneeAgentId, agent.id),
                inArray(issues.status, ["backlog", "todo", "in_progress", "in_review", "blocked"]),
              ),
            )
            .then((rows) => Number(rows[0]?.count ?? 0));
          if (remaining === 0) {
            const cleared = await clearTaskSessions(agent.id);
            if (cleared > 0) {
              logger.info(
                { agentId: agent.id, cleared },
                "cleared all task sessions — no remaining assigned tasks",
              );
            }
          }
        }
      }
      await finalizeAgentStatus(agent.id, outcome);
    } catch (err) {
      const message = redactCurrentUserText(
        err instanceof Error ? err.message : "Unknown adapter failure",
        await getCurrentUserRedactionOptions(),
      );
      // Preserve watchdog_aborted as a distinct errorCode so dashboards/alerts can
      // distinguish "adapter actually crashed" from "adapter never settled, server
      // had to abort the awaiter".
      const errorCode =
        err && typeof err === "object" && (err as { code?: unknown }).code === "watchdog_aborted"
          ? "watchdog_aborted"
          : "adapter_failed";
      logger.error({ err, runId, errorCode }, "heartbeat execution failed");

      let logSummary: { bytes: number; sha256?: string; compressed: boolean } | null = null;
      if (handle) {
        try {
          logSummary = await runLogStore.finalize(handle);
        } catch (finalizeErr) {
          logger.warn({ err: finalizeErr, runId }, "failed to finalize run log after error");
        }
      }

      const failedRun = await setRunStatus(run.id, "failed", {
        error: message,
        errorCode,
        finishedAt: new Date(),
        stdoutExcerpt,
        stderrExcerpt,
        logBytes: logSummary?.bytes,
        logSha256: logSummary?.sha256,
        logCompressed: logSummary?.compressed ?? false,
      });
      await setWakeupStatus(run.wakeupRequestId, "failed", {
        finishedAt: new Date(),
        error: message,
      });

      if (failedRun) {
        await appendRunEvent(failedRun, seq++, {
          eventType: "error",
          stream: "system",
          level: "error",
          message,
        });
        await releaseIssueExecutionAndPromote(failedRun);

        await updateRuntimeState(agent, failedRun, {
          exitCode: null,
          signal: null,
          timedOut: false,
          errorMessage: message,
        }, {
          legacySessionId: runtimeForAdapter.sessionId,
        });

        if (taskKey && (previousSessionParams || previousSessionDisplayId || taskSession)) {
          await upsertTaskSession({
            agentId: agent.id,
            adapterType: agent.adapterType,
            taskKey,
            sessionParamsJson: previousSessionParams,
            sessionDisplayId: previousSessionDisplayId,
            lastRunId: failedRun.id,
            lastError: message,
          });
        }
      }

      await finalizeAgentStatus(agent.id, "failed");
    }
    } catch (outerErr) {
          // Setup code before adapter.execute threw (e.g. ensureRuntimeState, resolveWorkspaceForRun).
          // The inner catch did not fire, so we must record the failure here.
          const message = outerErr instanceof Error ? outerErr.message : "Unknown setup failure";
          logger.error({ err: outerErr, runId }, "heartbeat execution setup failed");
          await setRunStatus(runId, "failed", {
            error: message,
            errorCode: "adapter_failed",
            finishedAt: new Date(),
          }).catch(() => undefined);
          await setWakeupStatus(run.wakeupRequestId, "failed", {
            finishedAt: new Date(),
            error: message,
          }).catch(() => undefined);
          const failedRun = await getRun(runId).catch(() => null);
          if (failedRun) {
            // Emit a run-log event so the failure is visible in the run timeline,
            // consistent with what the inner catch block does for adapter failures.
            await appendRunEvent(failedRun, 1, {
              eventType: "error",
              stream: "system",
              level: "error",
              message,
            }).catch(() => undefined);
            await releaseIssueExecutionAndPromote(failedRun).catch(() => undefined);
          }
          // Ensure the agent is not left stuck in "running" if the inner catch handler's
          // DB calls threw (e.g. a transient DB error in finalizeAgentStatus).
          await finalizeAgentStatus(run.agentId, "failed").catch(() => undefined);
        } finally {
          await releaseRuntimeServicesForRun(run.id).catch(() => undefined);
          activeRunExecutions.delete(run.id);
          await startNextQueuedRunForAgent(run.agentId);
        }
  }

  async function releaseIssueExecutionAndPromote(run: typeof heartbeatRuns.$inferSelect) {
    const promotedRun = await db.transaction(async (tx) => {
      await tx.execute(
        sql`select id from issues where execution_run_id = ${run.id} for update`,
      );

      const issue = await tx
        .select({
          id: issues.id,
        })
        .from(issues)
        .where(eq(issues.executionRunId, run.id))
        .then((rows) => rows[0] ?? null);

      if (!issue) return;

      await tx
        .update(issues)
        .set({
          executionRunId: null,
          executionAgentNameKey: null,
          executionLockedAt: null,
          updatedAt: new Date(),
        })
        .where(eq(issues.id, issue.id));

      while (true) {
        const deferred = await tx
          .select()
          .from(agentWakeupRequests)
          .where(
            and(
              eq(agentWakeupRequests.status, "deferred_issue_execution"),
              sql`${agentWakeupRequests.payload} ->> 'issueId' = ${issue.id}`,
            ),
          )
          .orderBy(asc(agentWakeupRequests.requestedAt))
          .limit(1)
          .then((rows) => rows[0] ?? null);

        if (!deferred) return null;

        const deferredAgent = await tx
          .select()
          .from(agents)
          .where(eq(agents.id, deferred.agentId))
          .then((rows) => rows[0] ?? null);

        if (
          !deferredAgent ||
          deferredAgent.status === "paused" ||
          deferredAgent.status === "terminated" ||
          deferredAgent.status === "pending_approval"
        ) {
          await tx
            .update(agentWakeupRequests)
            .set({
              status: "failed",
              finishedAt: new Date(),
              error: "Deferred wake could not be promoted: agent is not invokable",
              updatedAt: new Date(),
            })
            .where(eq(agentWakeupRequests.id, deferred.id));
          continue;
        }

        const deferredPayload = parseObject(deferred.payload);
        const deferredContextSeed = parseObject(deferredPayload[DEFERRED_WAKE_CONTEXT_KEY]);
        const promotedContextSeed: Record<string, unknown> = { ...deferredContextSeed };
        const promotedReason = readNonEmptyString(deferred.reason) ?? "issue_execution_promoted";
        const promotedSource =
          (readNonEmptyString(deferred.source) as WakeupOptions["source"]) ?? "automation";
        const promotedTriggerDetail =
          (readNonEmptyString(deferred.triggerDetail) as WakeupOptions["triggerDetail"]) ?? null;
        const promotedPayload = deferredPayload;
        delete promotedPayload[DEFERRED_WAKE_CONTEXT_KEY];

        const {
          contextSnapshot: promotedContextSnapshot,
          taskKey: promotedTaskKey,
        } = enrichWakeContextSnapshot({
          contextSnapshot: promotedContextSeed,
          reason: promotedReason,
          source: promotedSource,
          triggerDetail: promotedTriggerDetail,
          payload: promotedPayload,
        });

        const sessionBefore =
          readNonEmptyString(promotedContextSnapshot.resumeSessionDisplayId) ??
          await resolveSessionBeforeForWakeup(deferredAgent, promotedTaskKey);
        const now = new Date();
        const newRun = await tx
          .insert(heartbeatRuns)
          .values({
            agentId: deferredAgent.id,
            invocationSource: promotedSource,
            triggerDetail: promotedTriggerDetail,
            status: "queued",
            wakeupRequestId: deferred.id,
            contextSnapshot: promotedContextSnapshot,
            sessionIdBefore: sessionBefore,
          })
          .returning()
          .then((rows) => rows[0]);

        await tx
          .update(agentWakeupRequests)
          .set({
            status: "queued",
            reason: "issue_execution_promoted",
            runId: newRun.id,
            claimedAt: null,
            finishedAt: null,
            error: null,
            updatedAt: now,
          })
          .where(eq(agentWakeupRequests.id, deferred.id));

        await tx
          .update(issues)
          .set({
            executionRunId: newRun.id,
            executionAgentNameKey: normalizeAgentNameKey(deferredAgent.name),
            executionLockedAt: now,
            updatedAt: now,
          })
          .where(eq(issues.id, issue.id));

        return newRun;
      }
    });

    if (!promotedRun) return;

    publishLiveEvent({
      type: "heartbeat.run.queued",
      payload: {
        runId: promotedRun.id,
        agentId: promotedRun.agentId,
        invocationSource: promotedRun.invocationSource,
        triggerDetail: promotedRun.triggerDetail,
        wakeupRequestId: promotedRun.wakeupRequestId,
      },
    });

    // Fire-and-forget, for the same reason the post-cancel dispatch below is:
    // this runs on the `claimQueuedRun` auto-cancel path, which is already
    // inside `withAgentStartLock` for this very agent. Awaiting a nested
    // `startNextQueuedRunForAgent` chains on the outer `fn` that is still
    // pending, so neither ever settles — the enclosing transaction keeps its
    // `pg_advisory_xact_lock` and the agent's queue stalls until the process
    // restarts. Detaching lets the nested dispatch run after the outer lock
    // releases, which is the ordering that was wanted anyway.
    void startNextQueuedRunForAgent(promotedRun.agentId).catch((err) =>
      logger.error(
        { err, agentId: promotedRun.agentId },
        "startNextQueuedRunForAgent after issue-execution promote failed",
      ),
    );
  }

  async function enqueueWakeup(agentId: string, opts: WakeupOptions = {}) {
    const source = opts.source ?? "on_demand";
    const triggerDetail = opts.triggerDetail ?? null;
    const contextSnapshot: Record<string, unknown> = { ...(opts.contextSnapshot ?? {}) };
    const reason = opts.reason ?? null;
    const payload = opts.payload ?? null;
    const {
      contextSnapshot: enrichedContextSnapshot,
      issueIdFromPayload,
      taskKey,
      wakeCommentId,
    } = enrichWakeContextSnapshot({
      contextSnapshot,
      reason,
      source,
      triggerDetail,
      payload,
    });
    let issueId = readNonEmptyString(enrichedContextSnapshot.issueId) ?? issueIdFromPayload;

    const agent = await getAgent(agentId);
    if (!agent) throw notFound("Agent not found");

    // A caller that knows only the human identifier ("AA-7311") can bind its wake
    // with it. The detached verify wrapper is the case this exists for: it runs
    // in a transient systemd scope with none of the issue env, and its own task
    // identifier is the one id it can carry as a literal. Without a binding the
    // wake gets an issueId filled in from whatever task the agent's resumed
    // session was last on, so every callback lands on the same task no matter
    // which build finished — measured as seven green verifies whose results were
    // never read.
    if (!issueId) {
      const identifier = readNonEmptyString(payload?.["issueIdentifier"])
        ?? readNonEmptyString(enrichedContextSnapshot["issueIdentifier"]);
      if (identifier) {
        const resolved = await db
          .select({ id: issues.id })
          .from(issues)
          .where(eq(issues.identifier, identifier))
          .limit(1)
          .then((rows) => rows[0]?.id ?? null);
        if (resolved) {
          issueId = resolved;
          enrichedContextSnapshot.issueId = resolved;
          if (!readNonEmptyString(enrichedContextSnapshot.taskId)) {
            enrichedContextSnapshot.taskId = resolved;
          }
        } else {
          logger.warn({ agentId, identifier }, "wake carried an unresolvable issueIdentifier");
        }
      }
    }
    const explicitResumeSession = await resolveExplicitResumeSessionOverride(agent, payload, taskKey);
    if (explicitResumeSession) {
      enrichedContextSnapshot.resumeFromRunId = explicitResumeSession.resumeFromRunId;
      enrichedContextSnapshot.resumeSessionDisplayId = explicitResumeSession.sessionDisplayId;
      enrichedContextSnapshot.resumeSessionParams = explicitResumeSession.sessionParams;
      if (!readNonEmptyString(enrichedContextSnapshot.issueId) && explicitResumeSession.issueId) {
        enrichedContextSnapshot.issueId = explicitResumeSession.issueId;
      }
      if (!readNonEmptyString(enrichedContextSnapshot.taskId) && explicitResumeSession.taskId) {
        enrichedContextSnapshot.taskId = explicitResumeSession.taskId;
      }
      if (!readNonEmptyString(enrichedContextSnapshot.taskKey) && explicitResumeSession.taskKey) {
        enrichedContextSnapshot.taskKey = explicitResumeSession.taskKey;
      }
      issueId = readNonEmptyString(enrichedContextSnapshot.issueId) ?? issueId;
    }
    const effectiveTaskKey = readNonEmptyString(enrichedContextSnapshot.taskKey) ?? taskKey;
    const sessionBefore =
      explicitResumeSession?.sessionDisplayId ??
      await resolveSessionBeforeForWakeup(agent, effectiveTaskKey);

    const writeSkippedRequest = async (skipReason: string) => {
      await db.insert(agentWakeupRequests).values({
        agentId,
        source,
        triggerDetail,
        reason: skipReason,
        payload,
        status: "skipped",
        requestedByActorType: opts.requestedByActorType ?? null,
        requestedByActorId: opts.requestedByActorId ?? null,
        idempotencyKey: opts.idempotencyKey ?? null,
        finishedAt: new Date(),
      });
    };

    let projectId = readNonEmptyString(enrichedContextSnapshot.projectId);
    if (!projectId && issueId) {
      projectId = await db
        .select({ projectId: issues.projectId })
        .from(issues)
        .where(eq(issues.id, issueId))
        .then((rows) => rows[0]?.projectId ?? null);
    }

    // An operator asking for a run is asserting the limit has lifted — they are the
    // one who can see the provider account. Clear the stored window so the wake is
    // not refused; if the limit is in fact still on, this run hits it and re-arms
    // the window, which costs one run.
    if (opts.requestedByActorType === "user") {
      await db
        .update(agentRuntimeState)
        .set({ stateJson: sql`${agentRuntimeState.stateJson} - 'usageLimit'`, updatedAt: new Date() })
        .where(and(eq(agentRuntimeState.agentId, agentId), sql`${agentRuntimeState.stateJson} ? 'usageLimit'`));
    }

    const budgetBlock = await budgets.getInvocationBlock(agentId, {
      issueId,
      projectId,
    });
    if (budgetBlock) {
      // A usage limit is a wait, so it is a skip rather than an error: throwing
      // here would abort `tickTimers` mid-scan and take every agent after this one
      // down with it, and a budget hard-stop only gets away with that because it
      // pauses the agent as well. A user-requested wake has already cleared the
      // stored limit above, so it never reaches this branch as a usage limit.
      if (budgetBlock.kind === "usage_limit" && opts.requestedByActorType !== "user") {
        await writeSkippedRequest("usage_limit.blocked");
        logger.info({ agentId, reason: budgetBlock.reason }, "suppressed wake — agent is waiting out a usage limit");
        return null;
      }
      await writeSkippedRequest(budgetBlock.kind === "usage_limit" ? "usage_limit.blocked" : "budget.blocked");
      throw conflict(budgetBlock.reason, {
        scopeType: budgetBlock.scopeType,
        scopeId: budgetBlock.scopeId,
      });
    }

    if (agent.status === "paused" && opts.requestedByActorType === "user") {
      await db
        .update(agents)
        .set({ status: "idle", pauseReason: null, pausedAt: null, updatedAt: new Date() })
        .where(eq(agents.id, agentId));
      agent.status = "idle";
      logger.info({ agentId }, "Auto-resumed paused agent for user-requested wakeup");
    } else if (
      agent.status === "paused" ||
      agent.status === "terminated" ||
      agent.status === "pending_approval"
    ) {
      // Record the drop before throwing. This used to throw with no row written
      // anywhere, which is what made a swallowed assignment invisible: the task
      // kept its assignee and status, the agent looked healthy, and no error was
      // recorded on either side. `selectAssignmentsToReplayOnResume` recovers the
      // work on resume; this row is how anyone sees that it was dropped at all.
      await writeSkippedRequest(`agent.${agent.status}`);
      throw conflict("Agent is not invokable in its current state", { status: agent.status });
    }

    const policy = parseHeartbeatPolicy(agent);

    if (source === "timer" && !policy.enabled) {
      await writeSkippedRequest("heartbeat.disabled");
      return null;
    }
    if (source !== "timer" && !policy.wakeOnDemand) {
      await writeSkippedRequest("heartbeat.wakeOnDemand.disabled");
      return null;
    }

    const isSweepWake = isSweepWakeReason(reason) ||
      isSweepWakeReason(readNonEmptyString(enrichedContextSnapshot.wakeReason));

    // A sweep wake is not a dispatch onto `issueId` (see sweep-wake-scope.ts), so
    // it must not take the per-issue execution-lock branch: that branch queues a
    // run per issue, which is exactly what defeats coalescing when every stage
    // exit in the fleet lands on the Coordinator under a different pivot task.
    const bypassIssueExecutionLock =
      isSweepWake ||
      reason === "issue_comment_mentioned" ||
      readNonEmptyString(enrichedContextSnapshot.wakeReason) === "issue_comment_mentioned";

    if (issueId && !bypassIssueExecutionLock) {
      const agentNameKey = normalizeAgentNameKey(agent.name);

      const outcome = await db.transaction(async (tx) => {
        await tx.execute(
          sql`select id from issues where id = ${issueId} for update`,
        );

        const issue = await tx
          .select({
            id: issues.id,
            executionRunId: issues.executionRunId,
            executionAgentNameKey: issues.executionAgentNameKey,
          })
          .from(issues)
          .where(eq(issues.id, issueId))
          .then((rows) => rows[0] ?? null);

        if (!issue) {
          await tx.insert(agentWakeupRequests).values({
            agentId,
            source,
            triggerDetail,
            reason: "issue_execution_issue_not_found",
            payload,
            status: "skipped",
            requestedByActorType: opts.requestedByActorType ?? null,
            requestedByActorId: opts.requestedByActorId ?? null,
            idempotencyKey: opts.idempotencyKey ?? null,
            finishedAt: new Date(),
          });
          return { kind: "skipped" as const };
        }

        let activeExecutionRun = issue.executionRunId
          ? await tx
            .select()
            .from(heartbeatRuns)
            .where(eq(heartbeatRuns.id, issue.executionRunId))
            .then((rows) => rows[0] ?? null)
          : null;

        if (activeExecutionRun && activeExecutionRun.status !== "queued" && activeExecutionRun.status !== "running") {
          activeExecutionRun = null;
        }

        // Age out a lock held by a run that never left the queue. See
        // STALE_QUEUED_EXECUTION_LOCK_MS: without this, a queued run that can
        // never start (paused agent, saturated maxConcurrentRuns) holds the
        // issue undispatchable forever, because no other path expires it.
        // Not while dispatch is draining: every queued run is held then, and it
        // starts once the drain ends, so its lock is not stale. Aging it out
        // would let a second wake queue a duplicate run for the same issue.
        const staleQueuedLockCutoff = isDraining()
          ? new Date(0)
          : new Date(Date.now() - STALE_QUEUED_EXECUTION_LOCK_MS);
        if (
          activeExecutionRun &&
          activeExecutionRun.status === "queued" &&
          new Date(activeExecutionRun.createdAt).getTime() <= staleQueuedLockCutoff.getTime()
        ) {
          activeExecutionRun = null;
        }

        if (!activeExecutionRun && issue.executionRunId) {
          await tx
            .update(issues)
            .set({
              executionRunId: null,
              executionAgentNameKey: null,
              executionLockedAt: null,
              updatedAt: new Date(),
            })
            .where(eq(issues.id, issue.id));
        }

        if (!activeExecutionRun) {
          const legacyRun = await tx
            .select()
            .from(heartbeatRuns)
            .where(
              and(
                // Same staleness bound as the lock expiry above. Without it this
                // fallback re-adopts the very run that was just aged out — the
                // lock would clear and re-set within one wake, and nothing would
                // change.
                or(
                  eq(heartbeatRuns.status, "running"),
                  and(
                    eq(heartbeatRuns.status, "queued"),
                    gt(heartbeatRuns.createdAt, staleQueuedLockCutoff),
                  ),
                ),
                sql`${heartbeatRuns.contextSnapshot} ->> 'issueId' = ${issue.id}`,
              ),
            )
            .orderBy(
              sql`case when ${heartbeatRuns.status} = 'running' then 0 else 1 end`,
              asc(heartbeatRuns.createdAt),
            )
            .limit(1)
            .then((rows) => rows[0] ?? null);

          if (legacyRun) {
            activeExecutionRun = legacyRun;
            const legacyAgent = await tx
              .select({ name: agents.name })
              .from(agents)
              .where(eq(agents.id, legacyRun.agentId))
              .then((rows) => rows[0] ?? null);
            await tx
              .update(issues)
              .set({
                executionRunId: legacyRun.id,
                executionAgentNameKey: normalizeAgentNameKey(legacyAgent?.name),
                executionLockedAt: new Date(),
                updatedAt: new Date(),
              })
              .where(eq(issues.id, issue.id));
          }
        }

        if (activeExecutionRun) {
          const executionAgent = await tx
            .select({ name: agents.name })
            .from(agents)
            .where(eq(agents.id, activeExecutionRun.agentId))
            .then((rows) => rows[0] ?? null);
          const executionAgentNameKey =
            normalizeAgentNameKey(issue.executionAgentNameKey) ??
            normalizeAgentNameKey(executionAgent?.name);
          const isSameExecutionAgent =
            Boolean(executionAgentNameKey) && executionAgentNameKey === agentNameKey;
          const shouldQueueFollowupForCommentWake =
            Boolean(wakeCommentId) &&
            activeExecutionRun.status === "running" &&
            isSameExecutionAgent;

          if (isSameExecutionAgent && !shouldQueueFollowupForCommentWake) {
            const mergedContextSnapshot = mergeCoalescedContextSnapshot(
              activeExecutionRun.contextSnapshot,
              enrichedContextSnapshot,
            );
            const mergedRun = await tx
              .update(heartbeatRuns)
              .set({
                contextSnapshot: mergedContextSnapshot,
                updatedAt: new Date(),
              })
              .where(eq(heartbeatRuns.id, activeExecutionRun.id))
              .returning()
              .then((rows) => rows[0] ?? activeExecutionRun);

            await tx.insert(agentWakeupRequests).values({
              agentId,
              source,
              triggerDetail,
              reason: "issue_execution_same_name",
              payload,
              status: "coalesced",
              coalescedCount: 1,
              requestedByActorType: opts.requestedByActorType ?? null,
              requestedByActorId: opts.requestedByActorId ?? null,
              idempotencyKey: opts.idempotencyKey ?? null,
              runId: mergedRun.id,
              finishedAt: new Date(),
            });

            return { kind: "coalesced" as const, run: mergedRun };
          }

          const deferredPayload = {
            ...(payload ?? {}),
            issueId,
            [DEFERRED_WAKE_CONTEXT_KEY]: enrichedContextSnapshot,
          };

          const existingDeferred = await tx
            .select()
            .from(agentWakeupRequests)
            .where(
              and(
                eq(agentWakeupRequests.agentId, agentId),
                eq(agentWakeupRequests.status, "deferred_issue_execution"),
                sql`${agentWakeupRequests.payload} ->> 'issueId' = ${issue.id}`,
              ),
            )
            .orderBy(asc(agentWakeupRequests.requestedAt))
            .limit(1)
            .then((rows) => rows[0] ?? null);

          if (existingDeferred) {
            const existingDeferredPayload = parseObject(existingDeferred.payload);
            const existingDeferredContext = parseObject(existingDeferredPayload[DEFERRED_WAKE_CONTEXT_KEY]);
            const mergedDeferredContext = mergeCoalescedContextSnapshot(
              existingDeferredContext,
              enrichedContextSnapshot,
            );
            const mergedDeferredPayload = {
              ...existingDeferredPayload,
              ...(payload ?? {}),
              issueId,
              [DEFERRED_WAKE_CONTEXT_KEY]: mergedDeferredContext,
            };

            await tx
              .update(agentWakeupRequests)
              .set({
                payload: mergedDeferredPayload,
                coalescedCount: (existingDeferred.coalescedCount ?? 0) + 1,
                updatedAt: new Date(),
              })
              .where(eq(agentWakeupRequests.id, existingDeferred.id));

            return { kind: "deferred" as const };
          }

          await tx.insert(agentWakeupRequests).values({
            agentId,
            source,
            triggerDetail,
            reason: "issue_execution_deferred",
            payload: deferredPayload,
            status: "deferred_issue_execution",
            requestedByActorType: opts.requestedByActorType ?? null,
            requestedByActorId: opts.requestedByActorId ?? null,
            idempotencyKey: opts.idempotencyKey ?? null,
          });

          return { kind: "deferred" as const };
        }

        const wakeupRequest = await tx
          .insert(agentWakeupRequests)
          .values({
            agentId,
            source,
            triggerDetail,
            reason,
            payload,
            status: "queued",
            requestedByActorType: opts.requestedByActorType ?? null,
            requestedByActorId: opts.requestedByActorId ?? null,
            idempotencyKey: opts.idempotencyKey ?? null,
          })
          .returning()
          .then((rows) => rows[0]);

        const newRun = await tx
          .insert(heartbeatRuns)
          .values({
            agentId,
            invocationSource: source,
            triggerDetail,
            status: "queued",
            wakeupRequestId: wakeupRequest.id,
            contextSnapshot: enrichedContextSnapshot,
            sessionIdBefore: sessionBefore,
          })
          .returning()
          .then((rows) => rows[0]);

        await tx
          .update(agentWakeupRequests)
          .set({
            runId: newRun.id,
            updatedAt: new Date(),
          })
          .where(eq(agentWakeupRequests.id, wakeupRequest.id));

        await tx
          .update(issues)
          .set({
            executionRunId: newRun.id,
            executionAgentNameKey: agentNameKey,
            executionLockedAt: new Date(),
            updatedAt: new Date(),
          })
          .where(eq(issues.id, issue.id));

        return { kind: "queued" as const, run: newRun };
      });

      if (outcome.kind === "deferred" || outcome.kind === "skipped") return null;
      if (outcome.kind === "coalesced") return outcome.run;

      const newRun = outcome.run;
      publishLiveEvent({
        type: "heartbeat.run.queued",
        payload: {
          runId: newRun.id,
          agentId: newRun.agentId,
          invocationSource: newRun.invocationSource,
          triggerDetail: newRun.triggerDetail,
          wakeupRequestId: newRun.wakeupRequestId,
        },
      });

      await startNextQueuedRunForAgent(agent.id);
      return newRun;
    }

    const activeRuns = await db
      .select()
      .from(heartbeatRuns)
      .where(and(eq(heartbeatRuns.agentId, agentId), inArray(heartbeatRuns.status, ["queued", "running"])))
      .orderBy(desc(heartbeatRuns.createdAt));

    const coalesceScope = wakeCoalesceScope(reason, taskKey);
    const runCoalesceScope = (candidate: typeof heartbeatRuns.$inferSelect) =>
      wakeCoalesceScope(
        readNonEmptyString(parseObject(candidate.contextSnapshot).wakeReason),
        runTaskKey(candidate),
      );
    const sameScopeQueuedRun = activeRuns.find(
      (candidate) => candidate.status === "queued" && isSameTaskScope(runCoalesceScope(candidate), coalesceScope),
    );
    const sameScopeRunningRun = activeRuns.find(
      (candidate) => candidate.status === "running" && isSameTaskScope(runCoalesceScope(candidate), coalesceScope),
    );
    // A run already in flight may have read the board before this wake arrived,
    // so merging into it can swallow the signal outright. Queue exactly one
    // follow-up instead: it absorbs every later wake as `sameScopeQueuedRun`,
    // which bounds the agent to one running plus one pending sweep however fast
    // completions arrive, while never dropping one.
    const shouldQueueFollowupRun =
      (Boolean(wakeCommentId) || isSweepWake) && Boolean(sameScopeRunningRun) && !sameScopeQueuedRun;

    const coalescedTargetRun =
      sameScopeQueuedRun ??
      (shouldQueueFollowupRun ? null : sameScopeRunningRun ?? null);

    if (coalescedTargetRun) {
      const mergedContextSnapshot = mergeCoalescedContextSnapshot(
        coalescedTargetRun.contextSnapshot,
        contextSnapshot,
      );
      const mergedRun = await db
        .update(heartbeatRuns)
        .set({
          contextSnapshot: mergedContextSnapshot,
          updatedAt: new Date(),
        })
        .where(eq(heartbeatRuns.id, coalescedTargetRun.id))
        .returning()
        .then((rows) => rows[0] ?? coalescedTargetRun);

      await db.insert(agentWakeupRequests).values({
        agentId,
        source,
        triggerDetail,
        reason,
        payload,
        status: "coalesced",
        coalescedCount: 1,
        requestedByActorType: opts.requestedByActorType ?? null,
        requestedByActorId: opts.requestedByActorId ?? null,
        idempotencyKey: opts.idempotencyKey ?? null,
        runId: mergedRun.id,
        finishedAt: new Date(),
      });
      return mergedRun;
    }

    const wakeupRequest = await db
      .insert(agentWakeupRequests)
      .values({
        agentId,
        source,
        triggerDetail,
        reason,
        payload,
        status: "queued",
        requestedByActorType: opts.requestedByActorType ?? null,
        requestedByActorId: opts.requestedByActorId ?? null,
        idempotencyKey: opts.idempotencyKey ?? null,
      })
      .returning()
      .then((rows) => rows[0]);

    const newRun = await db
      .insert(heartbeatRuns)
      .values({
        agentId,
        invocationSource: source,
        triggerDetail,
        status: "queued",
        wakeupRequestId: wakeupRequest.id,
        contextSnapshot: enrichedContextSnapshot,
        sessionIdBefore: sessionBefore,
      })
      .returning()
      .then((rows) => rows[0]);

    await db
      .update(agentWakeupRequests)
      .set({
        runId: newRun.id,
        updatedAt: new Date(),
      })
      .where(eq(agentWakeupRequests.id, wakeupRequest.id));

    publishLiveEvent({
      type: "heartbeat.run.queued",
      payload: {
        runId: newRun.id,
        agentId: newRun.agentId,
        invocationSource: newRun.invocationSource,
        triggerDetail: newRun.triggerDetail,
        wakeupRequestId: newRun.wakeupRequestId,
      },
    });

    await startNextQueuedRunForAgent(agent.id);

    return newRun;
  }

  async function listProjectScopedRunIds(projectId: string) {
    const runIssueId = sql<string | null>`${heartbeatRuns.contextSnapshot} ->> 'issueId'`;
    const effectiveProjectId = sql<string | null>`coalesce(${heartbeatRuns.contextSnapshot} ->> 'projectId', ${issues.projectId}::text)`;

    const rows = await db
      .selectDistinctOn([heartbeatRuns.id], { id: heartbeatRuns.id })
      .from(heartbeatRuns)
      .leftJoin(
        issues,
        sql`${issues.id}::text = ${runIssueId}`,
      )
      .where(
        and(
          inArray(heartbeatRuns.status, ["queued", "running"]),
          sql`${effectiveProjectId} = ${projectId}`,
        ),
      );

    return rows.map((row) => row.id);
  }

  async function listProjectScopedWakeupIds(projectId: string) {
    const wakeIssueId = sql<string | null>`${agentWakeupRequests.payload} ->> 'issueId'`;
    const effectiveProjectId = sql<string | null>`coalesce(${agentWakeupRequests.payload} ->> 'projectId', ${issues.projectId}::text)`;

    const rows = await db
      .selectDistinctOn([agentWakeupRequests.id], { id: agentWakeupRequests.id })
      .from(agentWakeupRequests)
      .leftJoin(
        issues,
        sql`${issues.id}::text = ${wakeIssueId}`,
      )
      .where(
        and(
          inArray(agentWakeupRequests.status, ["queued", "deferred_issue_execution"]),
          sql`${agentWakeupRequests.runId} is null`,
          sql`${effectiveProjectId} = ${projectId}`,
        ),
      );

    return rows.map((row) => row.id);
  }

  async function cancelPendingWakeupsForBudgetScope(scope: BudgetEnforcementScope) {
    const now = new Date();
    let wakeupIds: string[] = [];

    if (scope.scopeType === "instance") {
      wakeupIds = await db
        .select({ id: agentWakeupRequests.id })
        .from(agentWakeupRequests)
        .where(
          and(
            inArray(agentWakeupRequests.status, ["queued", "deferred_issue_execution"]),
            sql`${agentWakeupRequests.runId} is null`,
          ),
        )
        .then((rows) => rows.map((row) => row.id));
    } else if (scope.scopeType === "agent") {
      wakeupIds = await db
        .select({ id: agentWakeupRequests.id })
        .from(agentWakeupRequests)
        .where(
          and(
            eq(agentWakeupRequests.agentId, scope.scopeId),
            inArray(agentWakeupRequests.status, ["queued", "deferred_issue_execution"]),
            sql`${agentWakeupRequests.runId} is null`,
          ),
        )
        .then((rows) => rows.map((row) => row.id));
    } else {
      wakeupIds = await listProjectScopedWakeupIds(scope.scopeId);
    }

    if (wakeupIds.length === 0) return 0;

    await db
      .update(agentWakeupRequests)
      .set({
        status: "cancelled",
        finishedAt: now,
        error: "Cancelled due to budget pause",
        updatedAt: now,
      })
      .where(inArray(agentWakeupRequests.id, wakeupIds));

    return wakeupIds.length;
  }

  async function cancelRunInternal(runId: string, reason = "Cancelled by control plane") {
    const run = await getRun(runId);
    if (!run) throw notFound("Heartbeat run not found");
    if (run.status !== "running" && run.status !== "queued") return run;

    const running = runningProcesses.get(run.id);
    if (running) {
      running.child.kill("SIGTERM");
      const graceMs = Math.max(1, running.graceSec) * 1000;
      setTimeout(() => {
        if (!running.child.killed) {
          running.child.kill("SIGKILL");
        }
      }, graceMs);
    }

    const cancelled = await setRunStatus(run.id, "cancelled", {
      finishedAt: new Date(),
      error: reason,
      errorCode: "cancelled",
    });

    await setWakeupStatus(run.wakeupRequestId, "cancelled", {
      finishedAt: new Date(),
      error: reason,
    });

    if (cancelled) {
      await appendRunEvent(cancelled, 1, {
        eventType: "lifecycle",
        stream: "system",
        level: "warn",
        message: "run cancelled",
      });
      await releaseIssueExecutionAndPromote(cancelled);
    }

    runningProcesses.delete(run.id);
    await finalizeAgentStatus(run.agentId, "cancelled");
    // Fire-and-forget: cancelRunInternal can be called from inside
    // withAgentStartLock (via claimQueuedRun auto-cancel). Awaiting a nested
    // startNextQueuedRunForAgent here would re-enter the same per-agent lock
    // and deadlock, permanently stalling the agent's queue until a server
    // restart clears the in-memory startLocksByAgent marker.
    void startNextQueuedRunForAgent(run.agentId).catch((err) =>
      logger.error({ err, agentId: run.agentId }, "startNextQueuedRunForAgent after cancel failed"),
    );
    return cancelled;
  }

  async function cancelActiveForAgentInternal(agentId: string, reason = "Cancelled due to agent pause") {
    const runs = await db
      .select()
      .from(heartbeatRuns)
      .where(and(eq(heartbeatRuns.agentId, agentId), inArray(heartbeatRuns.status, ["queued", "running"])));

    for (const run of runs) {
      await setRunStatus(run.id, "cancelled", {
        finishedAt: new Date(),
        error: reason,
        errorCode: "cancelled",
      });

      await setWakeupStatus(run.wakeupRequestId, "cancelled", {
        finishedAt: new Date(),
        error: reason,
      });

      const running = runningProcesses.get(run.id);
      if (running) {
        running.child.kill("SIGTERM");
        runningProcesses.delete(run.id);
      }
      await releaseIssueExecutionAndPromote(run);
    }

    return runs.length;
  }

  async function cancelBudgetScopeWork(scope: BudgetEnforcementScope) {
    if (scope.scopeType === "agent") {
      await cancelActiveForAgentInternal(scope.scopeId, "Cancelled due to budget pause");
      await cancelPendingWakeupsForBudgetScope(scope);
      return;
    }

    const runIds =
      scope.scopeType === "instance"
        ? await db
          .select({ id: heartbeatRuns.id })
          .from(heartbeatRuns)
          .where(
            inArray(heartbeatRuns.status, ["queued", "running"]),
          )
          .then((rows) => rows.map((row) => row.id))
        : await listProjectScopedRunIds(scope.scopeId);

    for (const runId of runIds) {
      await cancelRunInternal(runId, "Cancelled due to budget pause");
    }

    await cancelPendingWakeupsForBudgetScope(scope);
  }

  return {
    list: async (agentId?: string, limit = HEARTBEAT_RUN_LIST_DEFAULT_LIMIT) => {
      const rows = await db
        .select(heartbeatRunListColumns)
        .from(heartbeatRuns)
        .where(agentId ? eq(heartbeatRuns.agentId, agentId) : undefined)
        .orderBy(desc(heartbeatRuns.createdAt))
        .limit(limit);

      return rows.map((row) => ({
        ...row,
        resultJson: summarizeHeartbeatRunResultJson(row.resultJson),
      }));
    },

    /**
     * Latest run per agent — one row per agent rather than the full history.
     *
     * The inbox badge only needs each agent's most recent run to decide whether it
     * failed. Fetching the whole run list to reduce it client-side meant every page
     * load carrying the instance's entire run history.
     *
     * Only runs from the last day are considered, so an agent idle longer than
     * that has no row. Unbounded, DISTINCT ON sorts every run the instance has
     * ever made, and this backs the sidebar badge on every route.
     */
    latestRunsByAgent: async () => {
      const rows = await db
        .selectDistinctOn([heartbeatRuns.agentId], heartbeatRunListColumns)
        .from(heartbeatRuns)
        .where(
          gte(heartbeatRuns.createdAt, new Date(Date.now() - LATEST_RUN_WINDOW_MS)),
        )
        .orderBy(heartbeatRuns.agentId, desc(heartbeatRuns.createdAt));

      return rows
        .map((row) => ({
          ...row,
          resultJson: summarizeHeartbeatRunResultJson(row.resultJson),
        }))
        .sort((a, b) => b.createdAt.getTime() - a.createdAt.getTime());
    },

    getRun,

    /**
     * Open a run standing for work that executes outside this process.
     *
     * The Architect dispatches `cargo-sem.sh` detached and exits, so a verify
     * that is compiling for hours holds no run at all: the issue row reads
     * exactly like one that never started, and the `Live` pulse — which is just
     * `live-runs` keyed by `contextSnapshot.issueId` — stays dark. The build
     * state was only ever observable by hand, via `/proc` and the semaphore's
     * lockfiles.
     *
     * This gives that work a row, so the existing UI lights up with no new
     * surface. `processPid` is the wrapper's own pid, recorded for diagnosis
     * only — nothing supervises it (see the reaper exemption).
     */
    async openDetachedRun(opts: {
      agentId: string;
      issueId?: string | null;
      pid?: number | null;
      triggerDetail?: string | null;
    }) {
      const now = new Date();
      const run = await db
        .insert(heartbeatRuns)
        .values({
          agentId: opts.agentId,
          invocationSource: DETACHED_INVOCATION_SOURCE,
          triggerDetail: opts.triggerDetail ?? null,
          status: "running",
          startedAt: now,
          processPid: opts.pid ?? null,
          processStartedAt: opts.pid ? now : null,
          contextSnapshot: opts.issueId ? { issueId: opts.issueId } : null,
        })
        .returning()
        .then((rows) => rows[0]);

      publishLiveEvent({
        type: "heartbeat.run.status",
        payload: {
          runId: run.id,
          agentId: run.agentId,
          status: run.status,
          invocationSource: run.invocationSource,
          triggerDetail: run.triggerDetail,
          error: null,
          errorCode: null,
          startedAt: run.startedAt ? new Date(run.startedAt).toISOString() : null,
          finishedAt: null,
        },
      });

      return run;
    },

    /**
     * Settle a detached run. Idempotent: a run already in a terminal state is
     * returned untouched, so a wrapper that closes twice (trap plus normal exit)
     * cannot rewrite a recorded outcome.
     */
    async finishDetachedRun(
      runId: string,
      opts: { exitCode?: number | null; error?: string | null },
    ) {
      const existing = await getRun(runId);
      if (!existing) return null;
      if (existing.invocationSource !== DETACHED_INVOCATION_SOURCE) return null;
      if (existing.status !== "running" && existing.status !== "queued") return existing;

      const exitCode = typeof opts.exitCode === "number" ? opts.exitCode : null;
      const ok = exitCode === 0;
      return await setRunStatus(runId, ok ? "succeeded" : "failed", {
        finishedAt: new Date(),
        exitCode,
        error: ok ? null : (opts.error ?? `Detached command exited ${exitCode ?? "unknown"}`),
      });
    },

    /**
     * Cancel the detached runs attached to an issue, so their wrappers stop.
     *
     * A verify moved to `blocked` (branch conflicts with the base, typically)
     * has a worthless result, but its build holds a semaphore slot until it
     * finishes on its own, delaying every verify queued behind it.
     *
     * This does NOT signal anything. The server knows the wrapper's pid but not
     * its process tree, and the wrapper is not a process-group leader, so
     * killing from here would either miss the compiler or take out the agent's
     * whole session. Instead the run is marked `cancelled` and the wrapper's own
     * watcher — which does know its child — polls, sees it, and tears the build
     * down locally.
     */
    async cancelDetachedRunsForIssue(issueId: string, reason: string) {
      const open = await db
        .select({ id: heartbeatRuns.id })
        .from(heartbeatRuns)
        .where(
          and(
            eq(heartbeatRuns.invocationSource, DETACHED_INVOCATION_SOURCE),
            inArray(heartbeatRuns.status, ["queued", "running"]),
            sql`${heartbeatRuns.contextSnapshot} ->> 'issueId' = ${issueId}`,
          ),
        );

      for (const { id } of open) {
        await setRunStatus(id, "cancelled", {
          finishedAt: new Date(),
          error: reason,
          errorCode: "detached_cancelled",
        });
      }
      return open.map((row) => row.id);
    },

    /**
     * Restart an in-flight run's hard timeout from now.
     *
     * Called when a run's real work finally *starts* after queueing on
     * something this process cannot see — specifically `cargo-sem.sh`, whose
     * FIFO slot semaphore lives in the agent's shell. The timer is armed at
     * dispatch, so without this the queue wait is billed against the build and
     * a saturated semaphore kills every waiter before it compiles anything
     * (AA-2917).
     *
     * Returns false when there is no live watchdog for the run — it already
     * finished, was never started here, or has already been aborted. That is a
     * normal race, not an error: report it, do not throw.
     */
    restartRunWatchdog: (runId: string) => runWatchdogs.get(runId)?.restart() ?? false,

    getRuntimeState: async (agentId: string) => {
      const state = await getRuntimeState(agentId);
      const agent = await getAgent(agentId);
      if (!agent) return null;
      const ensured = state ?? (await ensureRuntimeState(agent));
      const latestTaskSession = await db
        .select()
        .from(agentTaskSessions)
        .where(eq(agentTaskSessions.agentId, agent.id))
        .orderBy(desc(agentTaskSessions.updatedAt))
        .limit(1)
        .then((rows) => rows[0] ?? null);
      return {
        ...ensured,
        sessionDisplayId: latestTaskSession?.sessionDisplayId ?? ensured.sessionId,
        sessionParamsJson: latestTaskSession?.sessionParamsJson ?? null,
      };
    },

    listTaskSessions: async (agentId: string) => {
      const agent = await getAgent(agentId);
      if (!agent) throw notFound("Agent not found");

      return db
        .select()
        .from(agentTaskSessions)
        .where(eq(agentTaskSessions.agentId, agentId))
        .orderBy(desc(agentTaskSessions.updatedAt), desc(agentTaskSessions.createdAt));
    },

    resetRuntimeSession: async (agentId: string, opts?: { taskKey?: string | null }) => {
      const agent = await getAgent(agentId);
      if (!agent) throw notFound("Agent not found");
      await ensureRuntimeState(agent);
      const taskKey = readNonEmptyString(opts?.taskKey);
      const clearedTaskSessions = await clearTaskSessions(
        agent.id,
        taskKey ? { taskKey, adapterType: agent.adapterType } : undefined,
      );
      const runtimePatch: Partial<typeof agentRuntimeState.$inferInsert> = {
        sessionId: null,
        lastError: null,
        updatedAt: new Date(),
      };
      if (!taskKey) {
        runtimePatch.stateJson = {};
      }

      const updated = await db
        .update(agentRuntimeState)
        .set(runtimePatch)
        .where(eq(agentRuntimeState.agentId, agentId))
        .returning()
        .then((rows) => rows[0] ?? null);

      if (!updated) return null;
      return {
        ...updated,
        sessionDisplayId: null,
        sessionParamsJson: null,
        clearedTaskSessions,
      };
    },

    listEvents: (runId: string, afterSeq = 0, limit = 200) =>
      db
        .select()
        .from(heartbeatRunEvents)
        .where(and(eq(heartbeatRunEvents.runId, runId), gt(heartbeatRunEvents.seq, afterSeq)))
        .orderBy(asc(heartbeatRunEvents.seq))
        .limit(Math.max(1, Math.min(limit, 1000))),

    readLog: async (runId: string, opts?: { offset?: number; limitBytes?: number }) => {
      const run = await getRun(runId);
      if (!run) throw notFound("Heartbeat run not found");
      if (!run.logStore || !run.logRef) throw notFound("Run log not found");

      const result = await runLogStore.read(
        {
          store: run.logStore as "local_file",
          logRef: run.logRef,
        },
        opts,
      );

      return {
        runId,
        store: run.logStore,
        logRef: run.logRef,
        ...result,
        content: redactCurrentUserText(result.content, await getCurrentUserRedactionOptions()),
      };
    },

    invoke: async (
      agentId: string,
      source: "timer" | "assignment" | "on_demand" | "automation" = "on_demand",
      contextSnapshot: Record<string, unknown> = {},
      triggerDetail: "manual" | "ping" | "callback" | "system" = "manual",
      actor?: { actorType?: "user" | "agent" | "system"; actorId?: string | null },
    ) =>
      enqueueWakeup(agentId, {
        source,
        triggerDetail,
        contextSnapshot,
        requestedByActorType: actor?.actorType,
        requestedByActorId: actor?.actorId ?? null,
      }),

    wakeup: enqueueWakeup,

    reportRunActivity: clearDetachedRunWarning,

    reapOrphanedRuns,
    clearProcessLostAgentErrors,

    markRunsInterruptedByShutdown,

    resumeQueuedRuns,

    // Exposed for the start-lock re-entrancy regression test, which has to call
    // the dispatcher directly: the deadlock it guards lives between this and the
    // auto-cancel path, and is invisible through `wakeup`.
    startNextQueuedRunForAgent,

    tickTimers: async (now = new Date()) => {
      let checked = 0;
      let enqueued = 0;
      let skipped = 0;

      // Fast path: skip the full agent scan when no agent has a timer-enabled
      // heartbeat policy. When all agents use routines + wake-on-demand
      // (the expected steady state), this reduces the tick to a single
      // O(1) EXISTS probe instead of selecting every agent row.
      const [probe] = await db
        .select({
          anyEnabled: sql<boolean>`EXISTS (
            SELECT 1 FROM ${agents}
            WHERE ${agents.status} NOT IN ('paused','terminated','pending_approval')
              AND COALESCE(${agents.runtimeConfig}->'heartbeat'->>'enabled','true') = 'true'
              AND COALESCE((${agents.runtimeConfig}->'heartbeat'->>'intervalSec')::int,0) > 0
          )`,
        })
        .from(sql`(SELECT 1) AS probe`);
      if (!probe?.anyEnabled) return { checked, enqueued, skipped };

      const allAgents = await db.select().from(agents);
      for (const agent of allAgents) {
        if (agent.status === "paused" || agent.status === "terminated" || agent.status === "pending_approval") continue;
        const policy = parseHeartbeatPolicy(agent);
        if (!policy.enabled || policy.intervalSec <= 0) continue;

        checked += 1;
        const baseline = new Date(agent.lastHeartbeatAt ?? agent.createdAt).getTime();
        const elapsedMs = now.getTime() - baseline;
        if (elapsedMs < policy.intervalSec * 1000) continue;

        const run = await enqueueWakeup(agent.id, {
          source: "timer",
          triggerDetail: "system",
          reason: "heartbeat_timer",
          requestedByActorType: "system",
          requestedByActorId: "heartbeat_scheduler",
          contextSnapshot: {
            source: "scheduler",
            reason: "interval_elapsed",
            now: now.toISOString(),
          },
        });
        if (run) enqueued += 1;
        else skipped += 1;
      }

      return { checked, enqueued, skipped };
    },

    cancelRun: (runId: string) => cancelRunInternal(runId),

    cancelActiveForAgent: (agentId: string) => cancelActiveForAgentInternal(agentId),

    cancelBudgetScopeWork,

    getActiveRunForAgent: async (agentId: string) => {
      const [run] = await db
        .select()
        .from(heartbeatRuns)
        .where(
          and(
            eq(heartbeatRuns.agentId, agentId),
            eq(heartbeatRuns.status, "running"),
          ),
        )
        .orderBy(desc(heartbeatRuns.startedAt))
        .limit(1);
      return run ?? null;
    },
  };
}
