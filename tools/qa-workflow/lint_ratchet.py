#!/usr/bin/env python3
"""Lint ratchet: the harness stage fails on any lint error that is NEW, not on the ones already known.

WHY A RATCHET, NOT `eslint` STRAIGHT. `yarn lint:check` fails on every error in the repo, including ones
that were there long before the change under test. A harness that is red on every run teaches everyone
to read red as normal — and then a new error in a release looks exactly like the old ones. The ratchet
records today's errors in lint-baseline.json and fails only when a (file, rule) pair has MORE errors
than recorded. The known errors stay listed in the baseline, in plain sight, and cannot grow.

IT ONLY TIGHTENS. `--update` rewrites the baseline from the current tree, and refuses if that would raise
any count: fixing errors lowers the bar, adding them never raises it. A count that drops below the
baseline is reported, so the next `--update` locks the improvement in.

WHAT IT DOES NOT DO. It does not change the project's own lint script — developers still see every error.
It does not lint anything ESLint's own config ignores, and warnings are not counted.

WHICH FILES. Whatever ESLint is given after `--`, exactly as the project's own lint script passes it
(e.g. `-- . --ignore-path .gitignore`), so the ratchet and the developers' lint see the same files.
With nothing after `--` it lints `.`. `--quiet --format json` is always added.

EXIT CODES: harness.py's. VERIFIED when nothing exceeds the baseline; VIOLATED on any new error;
CANNOT_RUN when ESLint is missing, crashes, or there is no baseline — never a pass for a lint that did
not run.

Usage: lint_ratchet.py [--update] [-- <eslint args>]
         (no --update)  check against the baseline
         --update       rewrite the baseline (create it, or shrink it — never grow it)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gates"))
try:
    from harness import CANNOT_RUN, VERIFIED, VIOLATED, repo_root, report  # noqa: E402
except ImportError:
    print(
        "lint_ratchet: could not import tools/gates/harness.py. This kit is built AROUND the Agent "
        "Development Harness and expects it installed first — see agent-harness-starter's README.",
        file=sys.stderr,
    )
    sys.exit(2)

NAME = "lint_ratchet"
ROOT = repo_root()
# The baseline is the PROJECT's data. A vendored copy keeps it beside this script (unchanged); a
# standalone kit has no baseline of its own, so it lives in the project root. QA_LINT_BASELINE overrides.
_beside = Path(__file__).resolve().parent / "lint-baseline.json"
BASELINE = (
    Path(os.environ["QA_LINT_BASELINE"]).resolve() if os.environ.get("QA_LINT_BASELINE")
    else _beside if _beside.is_file() or not os.environ.get("QA_PROJECT_ROOT")
    else ROOT / "qa-lint-baseline.json"
)
ESLINT = ROOT / "node_modules" / "eslint" / "bin" / "eslint.js"
# Errors only, machine-readable — appended to whatever the project passes after `--`.
ESLINT_OUTPUT = ["--quiet", "--format", "json"]

Counts = dict[str, dict[str, int]]  # file (repo-relative, forward slashes) -> rule -> error count


def run_eslint(eslint_args: list[str]) -> Counts | str:
    """Current error counts, or a one-line reason ESLint could not produce them."""
    node = shutil.which("node")
    if not node:
        return "node is not on PATH"
    if not ESLINT.is_file():
        return f"{ESLINT.relative_to(ROOT).as_posix()} is missing — run the package install first"
    # Called through node directly, not npx: same binary, one fewer launcher to fail.
    proc = subprocess.run(
        [node, str(ESLINT), *eslint_args, *ESLINT_OUTPUT], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
    )
    # ESLint: 0 = clean, 1 = lint errors found, anything else = ESLint itself failed.
    if proc.returncode not in (0, 1):
        first = next((l for l in proc.stderr.splitlines() if l.strip()), f"exit {proc.returncode}")
        return f"ESLint failed to run: {first.strip()[:200]}"
    try:
        results = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return "ESLint output was not JSON"

    counts: Counts = {}
    for result in results:
        rel = Path(result["filePath"]).resolve().relative_to(ROOT).as_posix()
        for msg in result["messages"]:
            if msg.get("severity") != 2:
                continue
            # A fatal parse error has no ruleId; it is still an error and still counted.
            rule = msg.get("ruleId") or "parse-error"
            counts.setdefault(rel, {})
            counts[rel][rule] = counts[rel].get(rule, 0) + 1
    return counts


def total(counts: Counts) -> int:
    return sum(n for rules in counts.values() for n in rules.values())


def compare(current: Counts, baseline: Counts) -> tuple[list[str], list[str]]:
    """(increases, decreases), one line per (file, rule) whose count moved."""
    up, down = [], []
    for rel in sorted(set(current) | set(baseline)):
        cur, base = current.get(rel, {}), baseline.get(rel, {})
        for rule in sorted(set(cur) | set(base)):
            c, b = cur.get(rule, 0), base.get(rule, 0)
            if c > b:
                up.append(f"{rel}: {rule} — {c} error(s), baseline allows {b}")
            elif c < b:
                down.append(f"{rel}: {rule} — {c} error(s), baseline {b}")
    return up, down


def write_baseline(counts: Counts) -> None:
    ordered = {rel: dict(sorted(counts[rel].items())) for rel in sorted(counts)}
    BASELINE.write_text(json.dumps(ordered, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    own, eslint_args = (argv[: argv.index("--")], argv[argv.index("--") + 1 :]) if "--" in argv else (argv, [])
    update = own == ["--update"]
    if own and not update:
        return report(NAME, CANNOT_RUN, note=f"unknown argument(s): {' '.join(own)} — see the usage in the docstring")

    current = run_eslint(eslint_args or ["."])
    if isinstance(current, str):
        return report(NAME, CANNOT_RUN, note=current)

    if not BASELINE.is_file():
        if update:
            write_baseline(current)
            return report(NAME, VERIFIED, verified=[f"baseline created: {total(current)} known error(s)"])
        return report(
            NAME, CANNOT_RUN, note=f"no baseline at {BASELINE.as_posix()} — create it with --update"
        )

    try:
        baseline: Counts = json.loads(BASELINE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return report(NAME, CANNOT_RUN, note=f"baseline unreadable: {exc}")

    up, down = compare(current, baseline)

    if update:
        if up:
            return report(
                NAME, VIOLATED, violations=up,
                note="refusing to raise the baseline — fix these instead; the baseline only ever shrinks",
            )
        write_baseline(current)
        return report(NAME, VERIFIED, verified=[f"baseline now {total(current)} error(s), was {total(baseline)}"])

    if up:
        return report(
            NAME, VIOLATED, violations=up,
            note=f"new lint errors above the baseline ({total(baseline)} known). Run `yarn lint:check` for details.",
        )
    note = None
    if down:
        note = f"{len(down)} count(s) fell below the baseline — run `lint_ratchet.py --update` to lock that in"
    return report(
        NAME, VERIFIED,
        verified=[f"{total(current)} lint error(s), none above the baseline of {total(baseline)}"],
        note=note,
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
