"""An external read that got no answer, and the guard that contains one.

The sweep makes hundreds of API calls and dozens of `gh`/`git` subprocess calls.
A slow or restarting server, an unauthenticated `gh`, or a `git` that timed out
under host load is not a fact about the item being worked on, and when one such
failure escaped, the whole sweep died there: every step after it (missed-wake
toggles, routine re-fires, sentinel routing, hold releases, promotion) waited for
the next fire, and a failure that repeats on every fire kept all of them dark
until someone noticed. So one such failure costs that item (or that step) and
the sweep carries on.

A timed-out *write* may still have applied server-side. Nothing here retries it:
the item is left unrecorded, and the next sweep re-reads its state from the
server before acting, which is the re-read a half-applied write needs.

Containing a failure is not the same as reading it as an empty answer. A step
whose input failed to load is skipped, never run on an empty stand-in: "gh
failed" is not "there are no open PRs", and acting on the second closes,
re-dispatches or deletes things that are still live.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
from pathlib import Path

#: Per-item refusals, read into the Facilitator's report (mechanical.py `itemRefusals`).
REFUSALS_FILE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "paperclip-dispatcher" / "item-refusals.json"
#: A refusal not seen again for this long is dropped from the file.
REFUSAL_KEEP_SECONDS = 24 * 3600


#: A step or item that took at least this long is named in the log, so a sweep killed at
#: its timeout says where the time went.
SLOW_SECONDS = 15


class ApiUnreachable(Exception):
    """The request got no HTTP answer: timeout, refused or dropped connection."""


def transport_failure(exc: BaseException) -> bool:
    """Whether `exc` means no answer came back, as opposed to an answer that refused.

    `HTTPError` is a `URLError`, but it is the server's answer, so callers that
    handle a refusal keep seeing it unchanged.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return False
    return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))


def subprocess_words(exc: subprocess.SubprocessError) -> str:
    """`gh pr list exited 1: <first stderr line>` -- enough to tell auth from a timeout."""
    cmd = getattr(exc, "cmd", None)
    what = " ".join(cmd[:3]) if isinstance(cmd, (list, tuple)) else str(cmd or "subprocess")
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"{what} timed out after {exc.timeout:g}s"
    if isinstance(exc, subprocess.CalledProcessError):
        stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        first = next((line.strip() for line in stderr.splitlines() if line.strip()), "")
        return f"{what} exited {exc.returncode}" + (f": {first}" if first else "")
    return f"{what}: {exc}"


class skip_unreachable:  # noqa: N801 - used as a statement: `with skip_unreachable(...)`
    """Contain an external failure to the block it was raised in, and say so.

    Contained: `ApiUnreachable` (the API gave no answer) and any
    `subprocess.SubprocessError` (a `gh`/`git` call that exited non-zero under
    `check=True`, or timed out). The block's own `continue`/`break` pass through
    unchanged; any other exception propagates, since it is a bug, not an outage.
    """

    def __init__(self, what: str):
        self.what = what
        self.skipped = False
        self.started = time.monotonic()

    def __enter__(self) -> "skip_unreachable":
        self.started = time.monotonic()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        took = time.monotonic() - self.started
        if took >= SLOW_SECONDS:
            print(f"slow    {self.what}: {took:.0f}s", flush=True)
        if exc_type is None:
            return False
        if issubclass(exc_type, ApiUnreachable):
            said = f"API unreachable ({exc})"
        elif issubclass(exc_type, subprocess.SubprocessError):
            said = subprocess_words(exc)
        else:
            return False
        self.skipped = True
        print(f"{self.what}: {said}; left for the next sweep", flush=True)
        return True


class skip_item(skip_unreachable):  # noqa: N801 - used as a statement: `with skip_item(...)`
    """`skip_unreachable` for a block that works on one item, which also contains a 4xx.

    A 4xx is the server refusing this item's write, a fact about the item: one task
    whose hold the server would not accept killed every sweep, every half hour, and
    with it every task behind it in the queue. Contained, it costs that item. It is
    logged with its body, which is the server's reason, and recorded in
    REFUSALS_FILE, so a refusal that repeats each sweep reaches a reader as a count.
    A 5xx, or a 4xx around a whole step, still propagates: those are not one item's.
    """

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None and issubclass(exc_type, urllib.error.HTTPError) and 400 <= exc.code < 500:
            try:
                body = exc.read().decode(errors="replace").strip()
            except Exception:  # the body is the reason, not the containment
                body = ""
            body = " ".join(body.split())[:300]
            self.skipped = True
            print(f"{self.what}: refused {exc.code}" + (f" ({body})" if body else "") + "; left for the next sweep",
                  flush=True)
            record_refusal(self.what, exc.code, body)
            return True
        return super().__exit__(exc_type, exc, tb)


def record_refusal(what: str, code: int, body: str, now: float | None = None, path: Path | None = None) -> None:
    """Count a refusal in REFUSALS_FILE under `what`, dropping entries quiet past REFUSAL_KEEP_SECONDS."""
    now = time.time() if now is None else now
    path = path or REFUSALS_FILE
    try:
        found = json.loads(path.read_text())
    except (OSError, ValueError):
        found = {}
    found = {k: v for k, v in found.items() if now - v.get("lastAt", 0) <= REFUSAL_KEEP_SECONDS}
    entry = found.setdefault(what, {"count": 0, "firstAt": now})
    entry.update(count=entry["count"] + 1, lastAt=now, status=code, body=body)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(found, indent=1))
    except OSError as err:  # recording is a report; it never costs the sweep
        print(f"  refusal not recorded: {err}", flush=True)


def read_refusals(now: float | None = None, path: Path | None = None) -> dict:
    """REFUSALS_FILE's entries seen inside REFUSAL_KEEP_SECONDS."""
    now = time.time() if now is None else now
    try:
        found = json.loads((path or REFUSALS_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in found.items() if now - v.get("lastAt", 0) <= REFUSAL_KEEP_SECONDS}
