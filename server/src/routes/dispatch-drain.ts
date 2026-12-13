import { Router } from "express";
import { and, eq, ne, sql } from "drizzle-orm";
import { heartbeatRuns, type Db } from "@paperclipai/db";
import { badRequest } from "../errors.js";
import { logger } from "../middleware/logger.js";
import { DETACHED_INVOCATION_SOURCE, heartbeatService } from "../services/heartbeat.js";
import { MAX_DRAIN_MINUTES, drainState, endDrain, startDrain } from "../services/dispatch-drain.js";
import { assertInstanceAdmin } from "./authz.js";

/**
 * The dispatch drain `scripts/deploy.sh` holds while it waits to restart the
 * server (see services/dispatch-drain.ts). Every answer carries `inFlight`, the
 * runs a restart would kill: `running` runs the server supervises. A detached
 * run is executing outside the server and survives a restart, so it is not
 * counted, or a long build would hold every deploy for its whole length.
 */
export function dispatchDrainRoutes(db: Db) {
  const router = Router();
  const heartbeat = heartbeatService(db);

  async function snapshot() {
    const [{ count }] = await db
      .select({ count: sql<number>`count(*)` })
      .from(heartbeatRuns)
      .where(
        and(
          eq(heartbeatRuns.status, "running"),
          ne(heartbeatRuns.invocationSource, DETACHED_INVOCATION_SOURCE),
        ),
      );
    return { draining: drainState(), inFlight: Number(count ?? 0) };
  }

  router.get("/instance/dispatch-drain", async (req, res) => {
    assertInstanceAdmin(req);
    res.json(await snapshot());
  });

  router.post("/instance/dispatch-drain", async (req, res) => {
    assertInstanceAdmin(req);
    const minutes = Number(req.body?.minutes);
    if (!Number.isFinite(minutes) || minutes <= 0 || minutes > MAX_DRAIN_MINUTES) {
      throw badRequest(`minutes must be a number in (0, ${MAX_DRAIN_MINUTES}]`);
    }
    const reason = typeof req.body?.reason === "string" ? req.body.reason.slice(0, 200) : null;
    const drain = startDrain({ minutes, reason, onEnd: () => heartbeat.resumeQueuedRuns() });
    logger.warn({ ...drain }, "dispatch draining: no queued run starts until the drain ends or the server restarts");
    res.json(await snapshot());
  });

  router.delete("/instance/dispatch-drain", async (req, res) => {
    assertInstanceAdmin(req);
    if (endDrain()) logger.warn("dispatch drain lifted; starting what queued meanwhile");
    res.json(await snapshot());
  });

  return router;
}
