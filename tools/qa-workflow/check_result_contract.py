#!/usr/bin/env python3
"""Validate every result.json under evidence.root against core/result.schema.json's shape and rollup
rule.

WHAT THIS GUARDS AGAINST. `run-qa-workflow.sh` computes `finalResult` itself, honestly, at write time —
but a hand-edited result file (someone "fixing" a FAIL to a PASS after the fact, or filling PENDING in
early to make a dashboard look green) produces a file that is syntactically identical to a real one. This
gate recomputes the rollup independently and reports a mismatch as VIOLATED — the one check in this kit
whose entire job is catching a result record that lies about its own inputs.

EXIT CODES: see harness.py, imported from the sibling Agent Development Harness installation. 2 is not
a pass. 3 (INCOMPLETE) is used here for a directory that holds no result.json at all yet — that is a
legitimate pre-first-run state, not a violation, but it is also not something this gate verified.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gates"))
try:
    from harness import CANNOT_RUN, INCOMPLETE, VERIFIED, VIOLATED, repo_root, report  # noqa: E402
except ImportError:
    print(
        "check_result_contract: could not import tools/gates/harness.py. This kit is built AROUND the "
        "Agent Development Harness and expects it installed first.",
        file=sys.stderr,
    )
    sys.exit(2)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_qa_config import parse_flat_yaml  # noqa: E402

ROOT = repo_root()
DEFAULT_EVIDENCE_ROOT = "reports/qa-workflow"


def evidence_root() -> Path:
    """Where result.json lives, read from qa.config.yaml's evidence.root — never hardcoded.

    A project that points evidence.root somewhere else (its qa.config.yaml says so) but has this
    gate look in the built-in default finds nothing to check and reports VERIFIED, while a fabricated
    result.json sits untouched in the real location. Reading the same key run-qa-workflow.sh writes to
    is the only way this stays pointed at the actual evidence.
    """
    config_path = ROOT / "qa.config.yaml"
    if not config_path.is_file():
        return ROOT / DEFAULT_EVIDENCE_ROOT
    try:
        cfg = parse_flat_yaml(config_path.read_text(encoding="utf-8"))
    except OSError:
        return ROOT / DEFAULT_EVIDENCE_ROOT
    return ROOT / cfg.get("evidence.root", DEFAULT_EVIDENCE_ROOT)

REQUIRED_TOP = {"schemaVersion", "workflow", "scope", "generatedAt", "stages", "finalResult"}
REQUIRED_STAGE_KEYS = {"harness": {"verdict", "evidencePath"}, "e2e": {"verdict", "evidencePath"}}
STAGE_VERDICTS = {"PASS", "FAIL", "BLOCKED"}
E2E_VERDICTS = {"PASS", "FAIL", "BLOCKED", "CANNOT_AUTOMATE", "NOT_EXECUTED"}
VERIFICATION_VERDICTS = {"PASS", "FAIL", "BLOCKED", "PENDING"}
FINAL_VERDICTS = {"PASS", "FAIL", "BLOCKED", "PENDING"}
ROLLUP_ORDER = {"FAIL": 3, "BLOCKED": 2, "PENDING": 1, "PASS": 0}

# E2E's five-word vocabulary collapses to the three-word stage vocabulary for rollup purposes: a case
# marked CANNOT_AUTOMATE or NOT_EXECUTED did not fail, but it also did not verify anything, so it must
# not silently behave like PASS in the rollup either.
E2E_TO_ROLLUP = {"CANNOT_AUTOMATE": "BLOCKED", "NOT_EXECUTED": "BLOCKED"}


def rollup(*verdicts: str) -> str:
    return max(verdicts, key=lambda v: ROLLUP_ORDER.get(v, 3))


def validate_one(path: Path) -> tuple[list[str], str | None]:
    """Returns (violations, unreadable). At most one of the two is ever non-empty/non-None.

    A file this gate could not even open or parse is NOT a violation — a violation is a claim that
    the record's own inputs disagree with each other, which requires having read it. "I could not
    look at this file" and "I looked, and it lied" are different findings, and collapsing them means
    an unreadable file (a permission problem, a truncated write) gets reported as caught tampering
    when nothing was actually checked.
    """
    rel = path.relative_to(ROOT)
    violations: list[str] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], f"{rel}: could not be read or parsed as JSON: {exc}"

    missing_top = REQUIRED_TOP - data.keys()
    if missing_top:
        violations.append(f"{rel}: missing top-level field(s) {sorted(missing_top)}")
        return violations, None  # nothing further is safe to inspect

    stages = data.get("stages", {})
    for name, required in REQUIRED_STAGE_KEYS.items():
        stage = stages.get(name)
        if not isinstance(stage, dict) or required - stage.keys():
            violations.append(f"{rel}: stages.{name} missing required field(s) {sorted(required)}")
            continue
        allowed = E2E_VERDICTS if name == "e2e" else STAGE_VERDICTS
        if stage["verdict"] not in allowed:
            violations.append(f"{rel}: stages.{name}.verdict {stage['verdict']!r} not one of {sorted(allowed)}")

    verification = stages.get("qaVerification")
    if not isinstance(verification, dict) or "verdict" not in verification:
        violations.append(f"{rel}: stages.qaVerification missing 'verdict'")
    elif verification["verdict"] not in VERIFICATION_VERDICTS:
        violations.append(
            f"{rel}: stages.qaVerification.verdict {verification['verdict']!r} not one of "
            f"{sorted(VERIFICATION_VERDICTS)}"
        )
    elif verification["verdict"] != "PENDING" and not verification.get("reviewer"):
        violations.append(
            f"{rel}: stages.qaVerification.verdict is {verification['verdict']!r} but 'reviewer' is "
            "empty. A verdict with no recorded independent reviewer cannot be told apart from one the "
            "authoring agent wrote for itself — the exact failure this stage exists to prevent."
        )

    # stages.harness.controls (optional — records written before test depth existed have none). Each
    # control is a sub-verdict of the harness stage, so the stage can never be BETTER than its worst
    # control: a harness PASS over a BLOCKED mutation control is the same lie as a finalResult PASS
    # over a FAIL stage, one level down.
    controls = stages.get("harness", {}).get("controls")
    if controls is not None:
        if not isinstance(controls, list):
            violations.append(f"{rel}: stages.harness.controls is not a list")
        else:
            for i, c in enumerate(controls):
                if not isinstance(c, dict) or not c.get("name") or c.get("verdict") not in STAGE_VERDICTS:
                    violations.append(
                        f"{rel}: stages.harness.controls[{i}] needs a 'name' and a 'verdict' in "
                        f"{sorted(STAGE_VERDICTS)}"
                    )
            if not violations and controls:
                worst_control = rollup(*(c["verdict"] for c in controls))
                harness_v = stages["harness"]["verdict"]
                if ROLLUP_ORDER[harness_v] < ROLLUP_ORDER[worst_control]:
                    violations.append(
                        f"{rel}: stages.harness.verdict is {harness_v!r} but its controls include "
                        f"{worst_control!r} ({', '.join(c['name'] + '=' + c['verdict'] for c in controls)}). "
                        "A stage cannot be better than its worst control."
                    )

    if violations:
        return violations, None

    final = data.get("finalResult")
    if final not in FINAL_VERDICTS:
        return [f"{rel}: finalResult {final!r} not one of {sorted(FINAL_VERDICTS)}"], None

    harness_v = stages["harness"]["verdict"]
    e2e_v = E2E_TO_ROLLUP.get(stages["e2e"]["verdict"], stages["e2e"]["verdict"])
    verification_v = verification["verdict"]
    expected = rollup(harness_v, e2e_v, verification_v)
    if final != expected:
        violations.append(
            f"{rel}: finalResult is {final!r} but the stage verdicts "
            f"(harness={harness_v}, e2e={stages['e2e']['verdict']}, qaVerification={verification_v}) "
            f"roll up to {expected!r}. A result record whose headline verdict disagrees with its own "
            "inputs is worse than a missing record — it looks trustworthy and is not."
        )

    return violations, None


def main() -> int:
    evidence_dir = evidence_root()
    evidence_rel = evidence_dir.relative_to(ROOT) if evidence_dir.is_relative_to(ROOT) else evidence_dir
    if not evidence_dir.is_dir():
        return report(
            "qa workflow result contract",
            INCOMPLETE,
            unproven=[f"{evidence_rel} does not exist yet — no QA workflow run has produced a result."],
            note="Legitimate before the first run. Not a pass: nothing was verified.",
        )

    files = sorted(evidence_dir.rglob("result.json"))
    if not files:
        return report(
            "qa workflow result contract",
            INCOMPLETE,
            unproven=[f"{evidence_rel} exists but holds no result.json yet."],
            note="Legitimate before the first run. Not a pass: nothing was verified.",
        )

    violations: list[str] = []
    unreadable: list[str] = []
    for f in files:
        v, u = validate_one(f)
        violations.extend(v)
        if u:
            unreadable.append(u)

    if unreadable:
        return report(
            "qa workflow result contract",
            CANNOT_RUN,
            violations=unreadable,
            note=(
                "This is COULD-NOT-RUN, not a violation — the gate never got to compare these records' "
                "inputs against their own finalResult, so it has no honest verdict to give on them."
            ),
        )

    if violations:
        return report("qa workflow result contract", VIOLATED, violations=violations)

    return report(
        "qa workflow result contract",
        VERIFIED,
        verified=[f"{len(files)} result record(s), every one well-formed and honestly rolled up"],
    )


if __name__ == "__main__":
    sys.exit(main())
