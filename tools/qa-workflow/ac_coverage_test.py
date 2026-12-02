#!/usr/bin/env python3
"""Self-test for ac_coverage.py — every case builds a real evidence directory and checks the verdict.

The point is the failure modes: a criterion with no check, a check with no proof, a check that never ran,
a manual criterion, a missing criteria file — none of them may ever come out PASS.

Run: python3 tools/qa-workflow/ac_coverage_test.py   (also run by `qa selftest`)
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "ac_coverage.py"
T = "RV-9999"


def crit(n: int, check: str = "playwright", reason: str | None = None) -> dict:
    return {"id": f"AC-{n:02d}", "text": f"criterion {n}", "check": check, "reason": reason}


def case(n: int, verdict: str, proof: bool = True, engine: str = "playwright", cid: str | None = None) -> dict:
    return {
        "id": cid or f"{T}-AC-{n:02d}",
        "engine": engine,
        "verdict": verdict,
        "evidence": [f"reports/x/{T}-AC-{n:02d}-01.png"] if proof else [],
        "note": "provider_admin: " + verdict.lower(),
    }


def run(criteria: list[dict] | None, cases: list[dict]) -> tuple[str, dict | None]:
    with tempfile.TemporaryDirectory() as tmp:
        scope = Path(tmp) / "scope"
        (scope / "results").mkdir(parents=True)
        if criteria is not None:
            (scope / "acceptance-criteria.json").write_text(
                json.dumps({"ticket": T, "manifest": f"data/acceptance/{T}.yaml", "criteria": criteria}), encoding="utf-8"
            )
        for c in cases:
            (scope / "results" / f"{c['id']}.json").write_text(json.dumps(c), encoding="utf-8")
        p = subprocess.run([sys.executable, str(SCRIPT), T, str(scope)], capture_output=True, text=True, cwd=tmp)
        verdict = next((l[8:] for l in p.stdout.splitlines() if l.startswith("VERDICT=")), "")
        report = scope / "ac-coverage.json"
        data = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else None
        return verdict, data


CASES = [
    ("every criterion checked, passed and proven is PASS",
     [crit(1), crit(2)], [case(1, "PASS"), case(2, "PASS")], "PASS"),
    ("a passing check with NO proof is BLOCKED, not PASS",
     [crit(1), crit(2)], [case(1, "PASS"), case(2, "PASS", proof=False)], "BLOCKED"),
    ("a criterion with no check at all is BLOCKED (NOT COVERED), not PASS",
     [crit(1), crit(2)], [case(1, "PASS")], "BLOCKED"),
    ("a manual criterion keeps the ticket from PASS",
     [crit(1), crit(2, "manual", "product decision")], [case(1, "PASS")], "BLOCKED"),
    ("a check that did not run (skipped / login failed) is BLOCKED",
     [crit(1)], [case(1, "NOT_EXECUTED", proof=False)], "BLOCKED"),
    ("one failing criterion makes the ticket FAIL, even beside a NOT COVERED one",
     [crit(1), crit(2), crit(3)], [case(1, "PASS"), case(2, "FAIL")], "FAIL"),
    ("no criteria file at all is BLOCKED",
     None, [case(1, "PASS")], "BLOCKED"),
    ("an empty criteria list is BLOCKED, not a vacuous PASS",
     [], [case(1, "PASS")], "BLOCKED"),
    ("a result from another engine does not count as this criterion's check",
     [crit(1)], [case(1, "PASS", engine="claude-in-chrome")], "BLOCKED"),
    ("an extra case that answers no criterion does not change the verdict",
     [crit(1)], [case(1, "PASS"), case(7, "FAIL", cid=f"{T}-07")], "PASS"),
]


def main() -> int:
    print("acceptance-criteria join — every case makes the situation real\n")
    bad = 0
    for name, criteria, cases, want in CASES:
        got, data = run(criteria, cases)
        ok = got == want
        if ok and name.startswith("an extra case"):
            ok = bool(data) and f"{T}-07" in data.get("untracedCases", [])
        bad += not ok
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  (got {got or 'no verdict'}, expected {want})")
    print()
    if bad:
        print(f"{bad} of {len(CASES)} cases did NOT behave as specified.")
        return 1
    print(f"all {len(CASES)} cases behaved as specified — no criterion passes without a passing, proven check.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
