/**
 * Render a task's operator-written comments for an agent that cannot read them.
 *
 * An agent without the `paperclip` skill has no API access: its prompt carries
 * the task's title and description and nothing else. A ruling the operator posts
 * as a comment ("rework this", "resume at step 3", "the guard is right, drop the
 * change") therefore never reached it, and it read the description, found the
 * branch already doing what the description asks, and committed nothing, run
 * after run, while the ruling sat one API call away.
 *
 * Comments a person wrote are carried (`authorUserId` set), and so is any agent
 * comment that opens with {@link REWORK_MARKER}: a rework the pipeline filed for
 * the Worker. Every other agent comment is status chatter, and including it
 * would grow every prompt with the pipeline's own narration.
 *
 * The marked rework is carried because the same failure recurred one level up.
 * The pipeline's rework rulings were agent comments, so they were filtered out
 * with the chatter. A Worker sent back to rework a chain task never saw the
 * ruling, picked the next chain step from the branch's trailers instead, found
 * it blocked, and committed nothing. Three runs in a row did this, and the
 * task escalated as if the Worker had failed.
 *
 * Extracted from the heartbeat run executor so the policy is testable without a
 * DB, like `planNoSkillRunReport`.
 */

export interface OperatorComment {
  authorUserId: string | null;
  body: string;
  createdAt: Date | string;
}

/**
 * The opening of an agent comment that is a rework ruling for the Worker. The
 * Dispatcher writes it, and the Worker's instructions treat it as outranking
 * chain-step selection. Changing it means changing both of those as well.
 */
export const REWORK_MARKER = "Rework requested:";

function isRuling(c: OperatorComment): boolean {
  const body = c.body.trim();
  if (body.length === 0) return false;
  return Boolean(c.authorUserId) || body.startsWith(REWORK_MARKER);
}

/** At most this many notes, newest first: the newest ruling is the one in force. */
export const OPERATOR_NOTES_MAX = 5;
/** Per-note cap, keeping the head, where a ruling states what to do. */
export const OPERATOR_NOTE_MAX_CHARS = 4000;

/** Markdown for the prompt's operator-notes slot, or "" when there are none. */
export function renderOperatorNotes(comments: OperatorComment[]): string {
  const notes = comments
    .filter(isRuling)
    .sort((a, b) => new Date(b.createdAt).getTime() - new Date(a.createdAt).getTime())
    .slice(0, OPERATOR_NOTES_MAX);
  if (notes.length === 0) return "";
  const rendered = notes.map((c) => {
    const at = new Date(c.createdAt).toISOString();
    const body = c.body.trim();
    const clipped = body.length > OPERATOR_NOTE_MAX_CHARS ? `${body.slice(0, OPERATOR_NOTE_MAX_CHARS)}\n\n[truncated]` : body;
    const by = c.authorUserId ? "operator" : "pipeline rework";
    return `### ${at} (${by})\n\n${clipped}`;
  });
  return [
    "## Operator notes on this task (newest first)",
    "",
    "These were written by the operator, or filed by the pipeline as a rework, after the description, and override it where they differ.",
    "",
    rendered.join("\n\n"),
  ].join("\n");
}
