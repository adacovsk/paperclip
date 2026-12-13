"""Whether an issue PATCH took: the stored row it answered with, against what was sent.

A 200 is not evidence that a write landed. The server strips a body key it does
not know (`assigneeId` for `assigneeAgentId`) and answers 200, so a mistyped field
is a write that did nothing and said nothing. A write can also land other than as
sent. Each issue PATCH is therefore read back, and a field that did not land as
sent is logged and recorded in MISMATCH_FILE, which the Facilitator's report
carries as `writeMismatches`.

The PATCH's own answer is the reading, not a GET after it. The answer is the row
as that write left it. A GET races what the write sets off: an assignment wakes
the agent, and the server moves the task to `in_progress` as the run starts, so
a status read a moment later would report a write that did land.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

#: Recent mismatches by write, read into the Facilitator's report (mechanical.py `writeMismatches`).
MISMATCH_FILE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "paperclip-dispatcher" / "write-mismatches.json"
#: A mismatch not seen again for this long is dropped from the file.
MISMATCH_KEEP_SECONDS = 24 * 3600

#: The one path that is read back: a PATCH of a single issue, no sub-resource.
ISSUE_PATH = re.compile(r"^/issues/[^/?]+$")
#: Body keys that direct the write and are not stored as a field of the same name.
DIRECTIVES = frozenset({"comment", "reopen", "hold"})


def write_mismatches(body: dict, stored: dict) -> list[str]:
    """Each sent field the stored row does not carry as sent, in words; empty when the write took."""
    found = []
    for key, sent in body.items():
        if key in DIRECTIVES:
            continue
        if key not in stored:
            found.append(f"{key}: not a stored field, dropped")
        elif stored[key] != sent:
            found.append(f"{key}: sent {sent!r}, stored {stored[key]!r}")
    if "hold" in body:
        sent_kind = (body["hold"] or {}).get("kind")
        stored_kind = (stored.get("hold") or {}).get("kind")
        if sent_kind != stored_kind:
            found.append(f"hold: sent {sent_kind or 'none'}, stored {stored_kind or 'none'}")
    return found


def check_write(method: str, path: str, body: dict, answer, what: str,
                now: float | None = None, file: Path | None = None) -> list[str]:
    """Read back an issue PATCH from its answer; log and record any mismatch, and return it."""
    if method != "PATCH" or not ISSUE_PATH.match(path) or not isinstance(answer, dict):
        return []
    found = write_mismatches(body, answer)
    if found:
        ident = answer.get("identifier") or path.rsplit("/", 1)[-1]
        print(f"  write did not take on {ident} ({what.strip()}): " + "; ".join(found), flush=True)
        record_mismatch(ident, what.strip(), found, now, file)
    return found


def record_mismatch(ident: str, what: str, found: list[str], now: float | None = None,
                    file: Path | None = None) -> None:
    """Count a mismatch in MISMATCH_FILE under `ident: what`, dropping entries quiet past MISMATCH_KEEP_SECONDS."""
    now = time.time() if now is None else now
    file = file or MISMATCH_FILE
    try:
        seen = json.loads(file.read_text())
    except (OSError, ValueError):
        seen = {}
    seen = {k: v for k, v in seen.items() if now - v.get("lastAt", 0) <= MISMATCH_KEEP_SECONDS}
    entry = seen.setdefault(f"{ident}: {what}", {"count": 0, "firstAt": now})
    entry.update(count=entry["count"] + 1, lastAt=now, fields=found)
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(seen, indent=1))
    except OSError as err:  # recording is a report; it never costs the sweep
        print(f"  mismatch not recorded: {err}", flush=True)
