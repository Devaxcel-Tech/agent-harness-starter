#!/usr/bin/env python3
"""Join a ticket's acceptance criteria to the Playwright checks that ran for them — one verdict per
criterion, one verdict for the ticket, and a table QA reviews at checkpoint 1.

WHY. A ticket run used to judge "the ticket's tests" — whatever cases happened to exist. That can pass
while a criterion has no check at all. This step starts from the CRITERIA (acceptance-criteria.json,
written by the e2e command from data/acceptance/<TICKET>.yaml) and asks of each one: was it checked,
did the check pass, and is there proof?

PER CRITERION
  check: playwright  case <TICKET>-AC-NN PASS with >= 1 proof file   -> PASS
                     case PASS but no proof file                      -> BLOCKED (checked, but nothing to show)
                     case FAIL                                        -> FAIL
                     case NOT_EXECUTED / BLOCKED                      -> BLOCKED (did not decide)
                     no case                                          -> NOT_COVERED
  check: manual      (Playwright cannot decide it)                    -> NOT_COVERED, with its reason

TICKET: any FAIL -> FAIL; else anything BLOCKED or NOT_COVERED -> BLOCKED; else PASS. Missing coverage
never disappears into a pass: it is BLOCKED and named, for QA to decide.

Cases that match no criterion are listed as "untraced" (they ran, but answer no criterion).

Writes ac-coverage.json and ac-coverage.md into the scope's evidence directory, prints VERDICT=/DETAIL=
lines (the aggregate-e2e-results.py convention). Exits 0 when it reached a verdict, 2 when it could not
read its inputs.

Usage: ac_coverage.py <TICKET-ID> <scope-evidence-dir>
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

RANK = {"FAIL": 3, "BLOCKED": 2, "NOT_COVERED": 2, "PASS": 0}


def emit(verdict: str, detail: str) -> None:
    print(f"VERDICT={verdict}")
    print(f"DETAIL={detail}")


def load_cases(results_dir: Path) -> dict[str, dict]:
    cases: dict[str, dict] = {}
    if not results_dir.is_dir():
        return cases
    for f in sorted(results_dir.glob("*.json")):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("engine") == "playwright" and rec.get("id"):
            cases[str(rec["id"])] = rec
    return cases


def judge(criterion: dict, case: dict | None) -> tuple[str, str]:
    if criterion.get("check") == "manual":
        return "NOT_COVERED", f"manual — {criterion.get('reason') or 'no reason given'}"
    if case is None:
        return "NOT_COVERED", "no check ran for this criterion"
    v = case.get("verdict")
    note = str(case.get("note") or "")[:200]
    if v == "PASS":
        if not case.get("evidence"):
            return "BLOCKED", "check passed but captured no proof"
        return "PASS", note
    if v == "FAIL":
        return "FAIL", note
    return "BLOCKED", f"check did not run to a verdict ({v}) — {note}"


def md_escape(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: ac_coverage.py <TICKET-ID> <scope-evidence-dir>", file=sys.stderr)
        emit("BLOCKED", "ac_coverage.py called without its arguments")
        return 2
    ticket = sys.argv[1].strip().upper()
    scope_dir = Path(sys.argv[2])
    manifest_file = scope_dir / "acceptance-criteria.json"

    if not manifest_file.is_file():
        emit("BLOCKED", f"no acceptance criteria for {ticket} (data/acceptance/{ticket}.yaml missing or invalid) - nothing to judge the ticket against")
        return 0
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        emit("BLOCKED", f"acceptance-criteria.json unreadable: {exc}")
        return 2
    criteria = manifest.get("criteria") or []
    if not criteria:
        emit("BLOCKED", f"{ticket} has no acceptance criteria recorded")
        return 0

    cases = load_cases(scope_dir / "results")
    prefix = f"{ticket}-"
    rows = []
    for c in criteria:
        cid = f"{prefix}{c['id']}"
        case = cases.get(cid)
        verdict, note = judge(c, case)
        rows.append(
            {
                "id": c["id"],
                "caseId": cid,
                "criterion": c.get("text", ""),
                "check": c.get("check"),
                "verdict": verdict,
                "proof": list(case.get("evidence") or []) if case else [],
                "note": note,
            }
        )

    known = {r["caseId"] for r in rows}
    untraced = sorted(k for k in cases if k not in known)
    ac_case = re.compile(rf"^{re.escape(ticket)}-AC-\d{{2,3}}$")
    untraced_ac = [k for k in untraced if ac_case.match(k)]

    worst = max((r["verdict"] for r in rows), key=lambda v: RANK.get(v, 3))
    ticket_verdict = "PASS" if worst == "PASS" else ("FAIL" if worst == "FAIL" else "BLOCKED")
    counts = {k: sum(1 for r in rows if r["verdict"] == k) for k in ("PASS", "FAIL", "BLOCKED", "NOT_COVERED")}

    summary = (
        f"{len(rows)} acceptance criteria: {counts['PASS']} PASS, {counts['FAIL']} FAIL, "
        f"{counts['BLOCKED']} BLOCKED, {counts['NOT_COVERED']} NOT COVERED"
    )
    gaps = [r["id"] for r in rows if r["verdict"] != "PASS"]
    # ASCII only: DETAIL travels through the Windows console and an env var into result.json, where a
    # non-ASCII dash arrived as a stray byte.
    detail = summary + (f" - not passed: {', '.join(gaps)}" if gaps else "")

    out = {
        "ticket": ticket,
        "source": manifest.get("source"),
        "manifest": manifest.get("manifest"),
        "capturedAt": manifest.get("capturedAt"),
        "verdict": ticket_verdict,
        "counts": counts,
        "criteria": rows,
        "untracedCases": untraced,
    }
    (scope_dir / "ac-coverage.json").write_text(json.dumps(out, indent=2), encoding="utf-8")

    lines = [
        f"# Acceptance criteria — {ticket}",
        "",
        f"Ticket verdict: **{ticket_verdict}** — {summary}",
        "",
        f"Source: {manifest.get('source') or 'not recorded'} · criteria file: `{manifest.get('manifest')}` · captured {manifest.get('capturedAt') or 'unknown'}",
        "",
        "| AC | Criterion | Check | Verdict | Proof | Note |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        # Proof paths are repo-relative (run from the repo root); link them relative to this file.
        proof = "<br>".join(
            f"[{Path(p).name}]({Path(os.path.relpath(Path.cwd() / p, scope_dir.resolve())).as_posix()})" for p in r["proof"]
        ) or "—"
        lines.append(
            f"| {r['id']} | {md_escape(r['criterion'])} | {r['check']} | **{r['verdict']}** | {proof} | {md_escape(r['note'])} |"
        )
    lines += [
        "",
        "PASS needs a passing check WITH proof. NOT COVERED and BLOCKED are not passes: QA decides them at checkpoint 1.",
    ]
    if untraced:
        lines += ["", f"Untraced cases (ran, but match no criterion): {', '.join(untraced)}"]
    if untraced_ac:
        lines += [f"Note: {', '.join(untraced_ac)} look like criterion checks with no matching criterion in the manifest."]
    (scope_dir / "ac-coverage.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    emit(ticket_verdict, detail)
    return 0


if __name__ == "__main__":
    sys.exit(main())
