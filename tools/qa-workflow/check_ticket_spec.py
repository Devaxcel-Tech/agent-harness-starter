#!/usr/bin/env python3
"""Before a ticket's E2E stage runs, prove there is something for it to run.

WHY THIS RUNS BEFORE THE ENGINE, NOT AFTER IT. The E2E stage used to discover "there was nothing to run"
only afterwards, by scanning the runner's output for a short list of zero-tests phrasings — a heuristic
core/e2e-engine-contract.md §6 names as one. It misses the case that matters most: a suite whose
login/setup projects run as dependencies. With no spec for the ticket those setup tests still execute,
the run exits non-zero because one of them failed, no zero-tests phrase is printed, and the stage records
FAIL for a ticket of which not one case ran. Checking first turns "there is no spec" into the BLOCKED it
always was, before a browser is launched and before a misleading exit code exists to be misread.

WHAT COUNTS. A spec file whose path contains the ticket ID (case-insensitive — the same scoping
`e2e.ticketCommand` uses), holding at least one test declaration that will actually execute: `test(`,
`it(`, or `.only(`. A `test.skip(` / `test.fixme(` declaration is not counted — it is declared, not run.

WHAT IT DOES NOT DO. It does not judge whether the tests are any good, and it does not run them. Titles
that do not start with the ticket ID (core/e2e-engine-contract.md §2) are reported as a note, not a
failure: they still run, but their per-case results cannot be traced back to a test-case row.

EXIT CODES: harness.py's. VERIFIED when an executable spec exists; CANNOT_RUN (-> BLOCKED in
run-qa-workflow.sh) when it does not — a missing prerequisite, never a pass and never a fail.

Prints a final `DETAIL=<one line>` for run-qa-workflow.sh, the same convention aggregate-e2e-results.py
uses for its VERDICT=/DETAIL= lines.

Usage: check_ticket_spec.py <TICKET-ID>
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gates"))
try:
    from harness import CANNOT_RUN, VERIFIED, repo_root, report  # noqa: E402
except ImportError:
    print(
        "check_ticket_spec: could not import tools/gates/harness.py. This kit is built AROUND the Agent "
        "Development Harness and expects it installed first — see agent-harness-starter's README.",
        file=sys.stderr,
    )
    sys.exit(2)

ROOT = repo_root()
CONFIG_PATH = Path("qa.config.yaml")

SPEC_SUFFIXES = (".spec.ts", ".spec.tsx", ".spec.js", ".spec.mjs", ".test.ts", ".test.js", ".test.mjs")
# Build output, dependencies and evidence are never specs, and scanning them is slow or misleading.
SKIP_PARTS = {"node_modules", ".git", "dist", "reports", "test-results", "playwright-report", ".auth"}

# A declaration that will execute. `test.describe(` is a group, `test.skip(`/`test.fixme(` a declared
# non-run — neither is counted.
EXECUTABLE = re.compile(r"^\s*(?:test|it)(?:\.only)?\s*\(\s*(['\"`])(.*?)\1", re.M)


def parse_flat_yaml(text: str) -> dict[str, str]:
    """The same parser run-qa-workflow.sh uses, in Python: one `key: value` per line."""
    cfg: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        cfg[key.strip()] = value.strip()
    return cfg


def finish(code: int, detail: str, **kwargs) -> int:
    rc = report("ticket spec", code, **kwargs)
    print(f"DETAIL={detail}")
    return rc


def main() -> int:
    if len(sys.argv) != 2 or not sys.argv[1].strip():
        return finish(CANNOT_RUN, "no ticket ID given", violations=["usage: check_ticket_spec.py <TICKET-ID>"])
    ticket = sys.argv[1].strip()
    needle = ticket.lower()

    try:
        cfg = parse_flat_yaml((ROOT / CONFIG_PATH).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        return finish(CANNOT_RUN, f"{CONFIG_PATH} unreadable", violations=[f"{CONFIG_PATH}: {exc}"])

    e2e_root = ROOT / cfg.get("e2e.path", ".")
    if not e2e_root.is_dir():
        return finish(
            CANNOT_RUN,
            f"e2e.path '{cfg.get('e2e.path')}' does not exist",
            violations=[f"e2e.path resolves to {e2e_root}, which is not a directory."],
        )

    found: list[tuple[Path, list[str]]] = []
    for path in e2e_root.rglob("*"):
        if not path.is_file() or not path.name.endswith(SPEC_SUFFIXES):
            continue
        rel = path.relative_to(e2e_root)
        if SKIP_PARTS.intersection(rel.parts) or needle not in str(rel).lower():
            continue
        try:
            src = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        found.append((rel, [m.group(2) for m in EXECUTABLE.finditer(src)]))

    spec_dir = cfg.get("e2e.specDir") or "(e2e.specDir not set)"
    if not found:
        return finish(
            CANNOT_RUN,
            f"no spec file for {ticket} under {cfg.get('e2e.path')}",
            violations=[
                f"no spec file whose path contains '{needle}' exists under {e2e_root}.\n"
                f"      Nothing can run for {ticket}. A spec is authored by the single spec owner named in\n"
                f"      qa-flow (senior-qa-engineer) into {spec_dir}, then this check is re-run."
            ],
        )

    total = sum(len(t) for _, t in found)
    if total == 0:
        return finish(
            CANNOT_RUN,
            f"{len(found)} spec file(s) for {ticket} but no executable test in any",
            violations=[
                f"{rel}: no `test(`/`it(` declaration that will execute (skip/fixme are not counted)."
                for rel, _ in found
            ],
        )

    untraced = [t for _, titles in found for t in titles if not t.startswith(ticket)]
    verified = [f"{rel}: {len(titles)} executable test(s)" for rel, titles in found]
    note = None
    if untraced:
        note = (
            f"{len(untraced)} of {total} test title(s) do not start with {ticket} (core/e2e-engine-contract.md "
            "§2) — they run, but their results cannot be traced to a test-case row. First: "
            f"{untraced[0][:70]!r}"
        )
    return finish(
        VERIFIED,
        f"{total} executable test(s) in {len(found)} spec file(s) for {ticket}",
        verified=verified,
        note=note,
    )


if __name__ == "__main__":
    sys.exit(main())
