#!/usr/bin/env python3
"""Turn the nightly run's stage logs into the Tester's result JSON.

Usage: parse-nightly.py <state-dir> <sha> <last-green-sha>
       parse-nightly.py --history <result.json>   (one timings.jsonl line)

Reads `<state-dir>/<stage>.log` and `<stage>.exit` for each stage `run-nightly.sh`
ran. Kept out of the agent so the facts the Tester files issues from — which
lint, which test, what it panicked with — are extracted the same way every night
rather than re-read from a multi-thousand-line log by a model.
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

CLIPPY_STAGES = ("clippy-default", "clippy-no-default-features")
TEST_STAGE = "test"
#: Builds the game binary the headless runs execute; a compile, read like clippy.
BUILD_STAGE = "game-build"
#: The project's speed check of tonight's build against an older one. Its log is its report.
SPEED_STAGE = "speed"
#: Stage-name prefixes of the headless game runs; `run-nightly.sh` adds one
#: `scenario-<name>` stage per scenario file, so they are discovered, not listed.
HEADLESS_PREFIXES = ("smoke", "scenario-")
#: Log lines that say why a headless run died: a Rust panic, its location line,
#: or a scenario assertion.
HEADLESS_CAUSE = re.compile(r"panicked at|^\s*(thread '.*' )?panicked|assert|ERROR", re.IGNORECASE)
#: What differs between two runs that died of one cause: when, and on which thread.
RUN_DETAIL = re.compile(r"^\s*\d{4}-\d\d-\d\dT\S+\s+|^\s*thread '[^']*'\s*(?:\(\d+\)\s*)?")
#: GitHub refuses a longer title than 256 characters; the prefix needs some of them.
MAX_CAUSE = 160
#: The colours the game logs in, to a file too. Left in, they hide a line's timestamp.
COLOUR = re.compile(r"\x1b\[[0-9;]*m")

#: `Running unittests src/lib.rs (target/debug/deps/game-1f2e)`: a crate's own unit tests, or
#: without `unittests` a test target, whose executable carries its name.
RUNNING = re.compile(r"^\s+Running (unittests )?(\S+)(?: \((\S+)\))?")
FAILED = re.compile(r"^test (\S+) \.\.\. FAILED$")
STDOUT_HEADER = re.compile(r"^---- (\S+) stdout ----$")
DIAGNOSTIC = re.compile(r"^(error|warning)(\[\S+\])?: (.*)$")
LOCATION = re.compile(r"^\s+--> (\S+)")
RESULT = re.compile(r"^test result: ")
#: `test result: ok. 16 passed; ... finished in 0.07s` -> the target's run time.
RESULT_COUNTS = re.compile(r"(\d+) passed; (\d+) failed;.* finished in ([\d.]+)s")
#: cargo's build summary, `Finished `test` profile [...] target(s) in 49m 57s`.
FINISHED = re.compile(r"^\s+Finished `\w+` profile .* in (?:(\d+)h )?(?:(\d+)m )?(?:([\d.]+)s)?\s*$")

#: cargo's own summary lines share the diagnostic prefix but name no problem.
CARGO_SUMMARY = re.compile(
    r"^(error: (could not compile|test failed|aborting due to|.*previous errors?)"
    r"|warning: .*(generated \d+ warnings?|warnings? emitted))"
)

#: Lines of a failing test's captured output kept for the issue body. The panic
#: message and the assertion's left/right are near the top; the rest is noise.
PANIC_LINES = 12

#: Compile units kept from the test build's `--timings` report, slowest first.
MAX_UNITS = 25

#: Diagnostics kept per clippy stage. One bad macro can emit hundreds of the same
#: lint, and the issue needs the distinct ones, not the count.
MAX_DIAGNOSTICS = 60


def target_name(running: re.Match) -> str:
    """The name `cargo test --test` takes for a test target; `lib` or `main` for unit tests.

    A test target's source path does not give it: cargo prints the path relative to the
    target's own package, so `integration_tests/main.rs` and the game's `src/main.rs` would
    both read as `main`.
    """
    unit, source, executable = running.groups()
    if unit or not executable:
        return Path(source).stem
    return Path(executable).name.rpartition("-")[0]


def diagnostics(lines: list[str]) -> list[dict]:
    """Every distinct compiler/clippy diagnostic, with its first source location."""
    found: list[dict] = []
    seen: set[tuple[str, str | None]] = set()
    for i, line in enumerate(lines):
        if CARGO_SUMMARY.match(line) or not (m := DIAGNOSTIC.match(line)):
            continue
        loc = next((lm.group(1) for l in lines[i + 1 : i + 4] if (lm := LOCATION.match(l))), None)
        key = (line, loc)
        if key in seen:
            continue
        seen.add(key)
        found.append({"level": m.group(1), "code": (m.group(2) or "").strip("[]") or None,
                      "message": m.group(3), "location": loc})
    return found[:MAX_DIAGNOSTICS]


def build_seconds(lines: list[str]) -> float | None:
    """cargo's own wall time for the build, from its `Finished` line."""
    for line in lines:
        if m := FINISHED.match(line):
            h, mins, secs = (float(g) if g else 0.0 for g in m.groups())
            return round(h * 3600 + mins * 60 + secs, 2)
    return None


def compile_units(report: Path) -> list[dict]:
    """The slowest compile units in cargo's `--timings` HTML report.

    The report embeds its data as `const UNIT_DATA = [...]`, a JSON array. Units
    build in parallel, so their durations overlap and do not sum to the build's
    wall time. A missing or reshaped report yields an empty list: timings are
    observations, never part of the verdict.
    """
    if not report.is_file():
        return []
    text = report.read_text(encoding="utf-8", errors="replace")
    start = text.find("const UNIT_DATA = ")
    end = text.find("];", start)
    if start < 0 or end < 0:
        return []
    try:
        units = json.loads(text[start + len("const UNIT_DATA = "):end + 1])
    except json.JSONDecodeError:
        return []
    rows = [{"unit": f"{u.get('name')}{u.get('target') or ''}".strip(), "seconds": u.get("duration")}
            for u in units if isinstance(u.get("duration"), (int, float))]
    return sorted(rows, key=lambda r: r["seconds"], reverse=True)[:MAX_UNITS]


def timings(state: Path, name: str, lines: list[str]) -> dict:
    """Where the test stage spent its time: the build, and each target's run."""
    run = {}
    for target, line in parse_results(lines):
        if m := RESULT_COUNTS.search(line):
            run[target] = {"tests": int(m.group(1)) + int(m.group(2)), "seconds": float(m.group(3))}
    return {
        "build_seconds": build_seconds(lines),
        "run_seconds": round(sum(r["seconds"] for r in run.values()), 2),
        "run": dict(sorted(run.items(), key=lambda kv: kv[1]["seconds"], reverse=True)),
        "compile_units": compile_units(state / f"{name}-timing.html"),
    }


def parse_results(lines: list[str]) -> list[tuple[str | None, str]]:
    """Each `test result:` line with the target it belongs to."""
    target, out = None, []
    for line in lines:
        if m := RUNNING.match(line):
            target = target_name(m)
        elif RESULT.match(line):
            out.append((target, line))
    return out


def parse_tests(lines: list[str]) -> dict:
    target = None
    failed: list[dict] = []
    panics: dict[tuple[str | None, str], list[str]] = {}
    results: list[str] = []
    capturing: tuple[str | None, str] | None = None

    for line in lines:
        if m := RUNNING.match(line):
            target, capturing = target_name(m), None
            continue
        if m := FAILED.match(line):
            failed.append({"target": target, "test": m.group(1)})
            continue
        if m := STDOUT_HEADER.match(line):
            capturing = (target, m.group(1))
            panics[capturing] = []
            continue
        if capturing is not None:
            # The per-test stdout sections end at the bare list of failed names.
            # A backtrace is the harness's frames, not the test's; drop the rest.
            if line.strip() in ("failures:", "stack backtrace:"):
                capturing = None
            elif len(panics[capturing]) < PANIC_LINES:
                panics[capturing].append(line)
            continue
        if RESULT.match(line):
            results.append(f"{target}: {line}")

    for f in failed:
        f["output"] = "\n".join(panics.get((f["target"], f["test"]), [])).strip()
    return {"failed": failed, "results": results}


def stage(state: Path, name: str) -> dict:
    exit_file, log_file = state / f"{name}.exit", state / f"{name}.log"
    if not exit_file.is_file():
        setup = state / f"{name}.setup"
        reason = {"setup_error": setup.read_text(errors="replace").strip()} if setup.is_file() else {}
        return {"exit": None, "ran": False, **reason}
    rc = int(exit_file.read_text().strip())
    log = log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else ""
    lines = COLOUR.sub("", log).splitlines()
    errors = [d for d in diagnostics(lines) if d["level"] == "error"]
    out: dict = {"exit": rc, "ran": True}
    if name == SPEED_STAGE:
        return out | {"report": lines[-60:]}
    if name.startswith(HEADLESS_PREFIXES):
        # The game binary exits 101 on a panic, the same status cargo test uses
        # for a red test, so every non-zero exit here is a finding with a cause.
        # Both ends of a long list: what it died of comes last, what led there first.
        found = [line for line in lines if HEADLESS_CAUSE.search(line)]
        out["cause"] = found if len(found) <= 20 else found[:10] + found[-10:]
        if rc != 0:
            out["log_tail"] = lines[-30:]
        return out
    if name == TEST_STAGE:
        out.update(parse_tests(lines))
        out["compile_errors"] = errors
        # A target that failed to build never ran, so "not in `failed`" proves
        # nothing about it. 101 is cargo's "some test failed" status.
        out["complete"] = rc in (0, 101) and not errors
        out["timings"] = timings(state, name, lines)
    else:
        # Under `-D warnings` every lint is an error, so the error list is the
        # complete verdict; warnings left over are the allowed `-A` classes.
        out["diagnostics"] = errors
    if rc not in (0, 101):
        out["log_tail"] = lines[-15:]
    return out


def headless_cause(stage: dict) -> str:
    """The one line that says why a headless run died, the same for every run it killed.

    A panic is what ended the run. Short of one, a run may log errors it survives before
    the one it exits on, so the last line counts.
    """
    lines = stage.get("cause") or []
    line = next((l for l in lines if "panicked at" in l), lines[-1] if lines else None)
    if line is None:
        return f"exit {stage['exit']} with no cause in the log"
    return " ".join(RUN_DETAIL.sub("", line).split())[:MAX_CAUSE].rstrip(" :")


def headless_failures(stages: dict) -> list[dict]:
    """The red headless stages, one entry per cause. A killed run (137) has no verdict."""
    by_cause: dict[str, list[str]] = {}
    for name, st in stages.items():
        if name.startswith(HEADLESS_PREFIXES) and st["ran"] and st["exit"] not in (0, 137):
            by_cause.setdefault(headless_cause(st), []).append(name)
    return [{"cause": cause, "stages": names} for cause, names in by_cause.items()]


def headless_stages(state: Path) -> list[str]:
    """The headless stages this run recorded, smoke first, then scenarios by name.

    One whose sandbox could not be made has a `.setup` file in place of an `.exit`.
    """
    names = {p.stem for suffix in ("exit", "setup") for p in state.glob(f"*.{suffix}")}
    return sorted((n for n in names if n.startswith(HEADLESS_PREFIXES)), key=lambda n: (n != "smoke", n))


def history_line(result: Path) -> str | None:
    """One `timings.jsonl` line from a finished result, or None if the test stage gave no timings."""
    r = json.loads(result.read_text())
    t = r.get("stages", {}).get(TEST_STAGE, {}).get("timings")
    if not t or t.get("build_seconds") is None:
        return None
    return json.dumps({"sha": r.get("sha"), "date": time.strftime("%Y-%m-%d"),
                       "build_seconds": t["build_seconds"], "run_seconds": t["run_seconds"]})


def main() -> int:
    if sys.argv[1] == "--history":
        if line := history_line(Path(sys.argv[2])):
            print(line)
        return 0
    state, sha, last_green = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    run_exit_file = state / "exit"
    run_exit = int(run_exit_file.read_text().strip()) if run_exit_file.is_file() else 99
    run_log = state / "log"
    behind = state / "behind"
    stages = {name: stage(state, name) for name in (*CLIPPY_STAGES, TEST_STAGE, BUILD_STAGE, *headless_stages(state), SPEED_STAGE)}
    json.dump(
        {
            "sha": sha or None,
            "exit": run_exit,
            "last_green": last_green or None,
            "behind": behind.read_text(errors="replace").splitlines() if behind.is_file() else [],
            "headless_failures": headless_failures(stages),
            "stages": stages,
            "log_tail": run_log.read_text(errors="replace").splitlines()[-15:]
            if run_exit != 0 and run_log.is_file()
            else [],
        },
        sys.stdout,
        indent=1,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
