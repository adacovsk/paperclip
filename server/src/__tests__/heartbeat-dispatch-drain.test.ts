import { randomUUID } from "node:crypto";
import { and, eq, inArray } from "drizzle-orm";
import { afterAll, afterEach, beforeAll, describe, expect, it } from "vitest";
import { agents, createDb, heartbeatRuns, issues } from "@paperclipai/db";
import {
  getEmbeddedPostgresTestSupport,
  startEmbeddedPostgresTestDatabase,
} from "./helpers/embedded-postgres.js";
import { heartbeatService } from "../services/heartbeat.ts";
import { drainState, endDrain, isDraining, startDrain } from "../services/dispatch-drain.ts";

const embeddedPostgresSupport = await getEmbeddedPostgresTestSupport();
const describeEmbeddedPostgres = embeddedPostgresSupport.supported ? describe : describe.skip;

if (!embeddedPostgresSupport.supported) {
  console.warn(
    `Skipping embedded Postgres dispatch-drain tests on this host: ${embeddedPostgresSupport.reason ?? "unsupported environment"}`,
  );
}

const noop = () => undefined;

describe("dispatch drain state", () => {
  afterEach(() => {
    endDrain();
  });

  it("ends itself at its deadline", async () => {
    startDrain({ minutes: 0.0005, onEnd: noop });
    expect(isDraining()).toBe(true);
    await new Promise((resolve) => setTimeout(resolve, 60));
    expect(isDraining()).toBe(false);
    expect(drainState()).toBeNull();
  });

  it("keeps its start when asked again, and moves its deadline", () => {
    const first = startDrain({ minutes: 5, onEnd: noop });
    const second = startDrain({ minutes: 30, onEnd: noop });
    expect(second.since).toBe(first.since);
    expect(new Date(second.until).getTime()).toBeGreaterThan(new Date(first.until).getTime());
  });

  it("runs onEnd once when lifted, and lifting twice is a no-op", async () => {
    let ended = 0;
    startDrain({ minutes: 5, onEnd: () => { ended += 1; } });
    expect(endDrain()).toBe(true);
    expect(endDrain()).toBe(false);
    await new Promise((resolve) => setImmediate(resolve));
    expect(ended).toBe(1);
  });
});

/**
 * A deploy drains dispatch so the runs a restart would kill finish and are not
 * replaced. A queued run must stay queued while the drain is on, start once it
 * is lifted, and keep its issue's execution lock meanwhile.
 */
describeEmbeddedPostgres("dispatch drain and queued runs", () => {
  let db!: ReturnType<typeof createDb>;
  let tempDb: Awaited<ReturnType<typeof startEmbeddedPostgresTestDatabase>> | null = null;
  const startedRunIds: string[] = [];

  beforeAll(async () => {
    tempDb = await startEmbeddedPostgresTestDatabase("paperclip-dispatch-drain-");
    db = createDb(tempDb.connectionString);
  }, 60_000);

  afterEach(() => {
    endDrain();
  });

  afterAll(async () => {
    // A claimed run executes in the background; let it settle before the
    // database goes away underneath it.
    const deadline = Date.now() + 15_000;
    while (startedRunIds.length > 0 && Date.now() < deadline) {
      const live = await db
        .select({ id: heartbeatRuns.id })
        .from(heartbeatRuns)
        .where(and(inArray(heartbeatRuns.id, startedRunIds), inArray(heartbeatRuns.status, ["queued", "running"])));
      if (live.length === 0) break;
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    await tempDb?.cleanup();
  }, 30_000);

  async function seedAgentWithQueuedRun() {
    const agentId = randomUUID();
    const queuedRunId = randomUUID();
    const now = new Date();
    await db.insert(agents).values({
      id: agentId,
      name: "Worker",
      role: "engineer",
      status: "idle",
      adapterType: "process",
      adapterConfig: { command: "true" },
      runtimeConfig: { heartbeat: { maxConcurrentRuns: 1, wakeOnDemand: true } },
      permissions: {},
    });
    await db.insert(heartbeatRuns).values({
      id: queuedRunId,
      agentId,
      invocationSource: "automation",
      triggerDetail: "system",
      status: "queued",
      contextSnapshot: {},
      createdAt: now,
      updatedAt: now,
    });
    return { agentId, queuedRunId };
  }

  async function statusOf(runId: string) {
    const [row] = await db
      .select({ status: heartbeatRuns.status })
      .from(heartbeatRuns)
      .where(eq(heartbeatRuns.id, runId));
    return row?.status;
  }

  it("leaves a queued run queued while draining, and starts it when the drain is lifted", async () => {
    const { agentId, queuedRunId } = await seedAgentWithQueuedRun();
    const heartbeat = heartbeatService(db);
    startDrain({ minutes: 5, onEnd: () => heartbeat.resumeQueuedRuns() });

    expect(await heartbeat.startNextQueuedRunForAgent(agentId)).toEqual([]);
    expect(await statusOf(queuedRunId)).toBe("queued");

    startedRunIds.push(queuedRunId);
    endDrain();
    const deadline = Date.now() + 10_000;
    while ((await statusOf(queuedRunId)) === "queued" && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    expect(await statusOf(queuedRunId)).not.toBe("queued");
  }, 30_000);

  it("does not age out an issue lock held by a run the drain is holding", async () => {
    // The shape STALE_QUEUED_EXECUTION_LOCK_MS ages out: a run queued an hour
    // ago holds the issue. Undrained, a wake clears it (see
    // heartbeat-stale-queued-execution-lock.test.ts); drained, the run is only
    // waiting for the restart, and clearing its lock would queue a duplicate.
    const holderAgentId = randomUUID();
    const assigneeAgentId = randomUUID();
    const runId = randomUUID();
    const issueId = randomUUID();
    const lockedAt = new Date(Date.now() - 60 * 60 * 1000);
    for (const [id, name] of [
      [holderAgentId, "Coordinator"],
      [assigneeAgentId, "Worker"],
    ] as const) {
      await db.insert(agents).values({
        id,
        name,
        role: "engineer",
        status: "active",
        adapterType: "process",
        adapterConfig: { command: "true" },
        runtimeConfig: {},
        permissions: {},
      });
    }
    await db.insert(heartbeatRuns).values({
      id: runId,
      agentId: holderAgentId,
      invocationSource: "assignment",
      triggerDetail: "system",
      status: "queued",
      contextSnapshot: { issueId },
      startedAt: null,
      createdAt: lockedAt,
      updatedAt: lockedAt,
    });
    const prefix = `D${randomUUID().replace(/-/g, "").slice(0, 6).toUpperCase()}`;
    await db.insert(issues).values({
      id: issueId,
      title: "Held by a drained queue",
      status: "todo",
      priority: "medium",
      assigneeAgentId,
      executionRunId: runId,
      executionLockedAt: lockedAt,
      issueNumber: 1,
      identifier: `${prefix}-1`,
    });

    startDrain({ minutes: 5, onEnd: noop });
    await heartbeatService(db).wakeup(assigneeAgentId, {
      source: "assignment",
      reason: "issue_assigned",
      payload: { issueId },
    });

    const [lock] = await db
      .select({ executionRunId: issues.executionRunId })
      .from(issues)
      .where(eq(issues.id, issueId));
    expect(lock?.executionRunId).toBe(runId);
  }, 30_000);
});
