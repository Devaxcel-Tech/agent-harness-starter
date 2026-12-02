#!/usr/bin/env python3
"""Fault injection for run_test_depth.py and the result contract's controls rule.

Same discipline as tools/gates/check_gates_test.py: **a control nobody has watched fail is a comment.**
Each case builds a throwaway git repository, makes the situation real (a stale report, a surviving
mutant, a counterexample, a suite where nothing executed, an unfetched base ref), runs the real runner,
and asserts its EXACT exit code and the words that tell a reader what to do.

The configured "tools" here are a tiny fake (fake.py) that writes the same report formats Stryker and a
JUnit reporter write — the runner only ever reads reports, so this exercises every verdict path without
installing a mutation tool.

Run: python3 tools/qa-workflow/test_depth_test.py
Exit 0 = every case behaved as specified. Exit 1 = the runner does not do what it claims.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KIT = Path(__file__).resolve().parents[2]
results: list[tuple[str, bool, str]] = []
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

FAKE = r'''
import json, sys, time, pathlib
args = sys.argv[1:]
rc = 0
if "--rc" in args:
    i = args.index("--rc"); rc = int(args[i + 1]); args = args[:i] + args[i + 2:]
kind = args[0]
def write(p, text):
    p = pathlib.Path(p); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text, encoding="utf-8")
if kind == "mutation":
    killed, survived = int(args[1]), int(args[2])
    mutants = [{"id": str(i), "mutatorName": "EqualityOperator", "status": "Killed",
                "location": {"start": {"line": i + 1, "column": 1}}} for i in range(killed)]
    mutants += [{"id": "s%d" % i, "mutatorName": "ConditionalExpression", "status": "Survived",
                 "location": {"start": {"line": 100 + i, "column": 1}}} for i in range(survived)]
    write("reports/mutation/mutation.json", json.dumps({"schemaVersion": "1", "thresholds": {},
          "files": {"src/a.ts": {"language": "typescript", "source": "", "mutants": mutants}}}))
elif kind == "badjson":
    write("reports/mutation/mutation.json", "{not json")
elif kind == "junit":
    path, passed, failed, skipped = args[1], int(args[2]), int(args[3]), int(args[4])
    cases = ['<testcase name="law holds %d"/>' % i for i in range(passed)]
    cases += ['<testcase name="law breaks %d"><failure message="Property failed after 3 tests. '
              'Counterexample: [0]"/></testcase>' % i for i in range(failed)]
    cases += ['<testcase name="skipped %d"><skipped/></testcase>' % i for i in range(skipped)]
    write(path, '<?xml version="1.0"?><testsuites><testsuite name="s">%s</testsuite></testsuites>' % "".join(cases))
elif kind == "junitsetup":
    # A Playwright-shaped report: a failed login setup case, plus the real cases skipped after it.
    write(args[1], '<?xml version="1.0"?><testsuites><testsuite name="s">'
          '<testcase name="authenticate" classname="auth/auth.setup.ts"><failure message="Test timeout of 60000ms exceeded."/></testcase>'
          '<testcase name="F1 @fault 500 handled" classname="fault/x.spec.ts"><skipped/></testcase>'
          '</testsuite></testsuites>')
elif kind == "junitmixed":
    # Setup passed, a non-matching case failed, the matching @fault case passed.
    write(args[1], '<?xml version="1.0"?><testsuites><testsuite name="s">'
          '<testcase name="authenticate" classname="auth/auth.setup.ts"/>'
          '<testcase name="unrelated" classname="ui/y.spec.ts"><failure message="boom"/></testcase>'
          '<testcase name="F1 @fault 500 handled" classname="fault/x.spec.ts"/>'
          '</testsuite></testsuites>')
elif kind == "record":
    write(args[1], " ".join(args[2:]))
elif kind == "sleep":
    time.sleep(float(args[1]))
sys.exit(rc)
'''

GOOD_PROP = "python3 tools/fake.py junit reports/property/junit.xml 5 0 0"
GOOD_FAULT = "python3 tools/fake.py junit reports/fault-injection/junit.xml 3 0 0"
GOOD_MUT = "python3 tools/fake.py mutation 8 2"   # 80%


def sh(root: Path, *cmd: str) -> None:
    subprocess.run(list(cmd), cwd=root, check=True, capture_output=True)


def sandbox(config: dict[str, str] | None, source: bool = True) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="test-depth-"))
    (tmp / "tools" / "gates").mkdir(parents=True)
    (tmp / "tools" / "qa-workflow").mkdir(parents=True)
    for g in ("harness.py", "check_mutation_applicability.py"):
        shutil.copy2(KIT / "tools" / "gates" / g, tmp / "tools" / "gates" / g)
    for g in ("run_test_depth.py", "check_qa_config.py", "check_result_contract.py"):
        shutil.copy2(KIT / "tools" / "qa-workflow" / g, tmp / "tools" / "qa-workflow" / g)
    (tmp / "tools" / "fake.py").write_text(FAKE, encoding="utf-8")
    if source:
        (tmp / "src").mkdir()
        (tmp / "src" / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
    if config is not None:
        (tmp / "qa.config.yaml").write_text("".join(f"{k}: {v}\n" for k, v in config.items()), encoding="utf-8")
    sh(tmp, "git", "init", "-q")
    sh(tmp, "git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", "-A")
    sh(tmp, "git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "-m", "base")
    sh(tmp, "git", "branch", "base")
    return tmp


def full(**over: str) -> dict[str, str]:
    cfg = {
        "harness.mutation.command": GOOD_MUT,
        "harness.mutation.changedCommand": "python3 tools/fake.py record changed.txt {changedFiles} && " + GOOD_MUT,
        "harness.mutation.baseRef": "base",
        "harness.property.command": GOOD_PROP,
        "harness.faultInjection.command": GOOD_FAULT,
    }
    cfg.update(over)
    return {k: v for k, v in cfg.items() if v}


def run(root: Path, mode: str = "regression") -> tuple[int, str]:
    p = subprocess.run(
        [sys.executable, str(root / "tools" / "qa-workflow" / "run_test_depth.py"), mode, "S-1", "--out", "out"],
        cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    return p.returncode, p.stdout + p.stderr


def case(name: str, config, expect: int, expect_text: str | None = None, *, mode: str = "regression",
         source: bool = True, before=None, after=None) -> None:
    tmp = sandbox(config, source)
    try:
        if before:
            before(tmp)
        rc, out = run(tmp, mode)
        ok, detail = rc == expect, f"exit {rc}" if rc == expect else f"exit {rc}, expected {expect}"
        if ok and expect_text and expect_text.lower() not in out.lower():
            ok, detail = False, f"exit {rc}, but never mentioned {expect_text!r}"
        if ok and after:
            why = after(tmp, out)
            if why:
                ok, detail = False, why
        if ok and not (tmp / "out" / "test-depth.json").is_file():
            ok, detail = False, "wrote no test-depth.json"
        results.append((name, ok, detail))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def control_verdict(tmp: Path, name: str) -> str:
    return next(c["verdict"] for c in json.loads((tmp / "out" / "test-depth.json").read_text(encoding="utf-8"))
                if c["name"] == name)


def expect_control(name: str, verdict: str):
    def check(tmp: Path, _out: str) -> str | None:
        got = control_verdict(tmp, name)
        return None if got == verdict else f"{name} control was {got}, expected {verdict}"
    return check


# ── it must STAY QUIET ───────────────────────────────────────────────────────────────────────────────
case("no product source is NOT APPLICABLE for all three, and names the trigger", None, 0,
     "trigger: the first source file", source=False)
case("all three configured and healthy passes", full(), 0, "80.0%")

# ── nothing configured is BLOCKED, never skipped ───────────────────────────────────────────────────
case("source with no commands configured is BLOCKED, not a pass", {}, 2, "no harness.mutation.command")
case("a missing property command alone blocks the run", full(**{"harness.property.command": ""}), 2,
     "no harness.property.command", after=expect_control("property-based", "BLOCKED"))
case("a missing fault-injection command alone blocks the run",
     full(**{"harness.faultInjection.command": ""}), 2, "no harness.faultInjection.command",
     after=expect_control("fault-injection", "BLOCKED"))

# ── mutation ─────────────────────────────────────────────────────────────────────────────────────────
case("a score under the threshold FAILS and names the surviving mutants",
     full(**{"harness.mutation.command": "python3 tools/fake.py mutation 4 6"}), 1, "src/a.ts:100")
case("the threshold is configurable",
     full(**{"harness.mutation.threshold": "90"}), 1, "under the 90% threshold")


def old_report(tmp: Path) -> None:
    p = tmp / "reports" / "mutation" / "mutation.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"files": {"src/a.ts": {"mutants": [{"status": "Killed"}]}}}), encoding="utf-8")
    past = time.time() - 3600
    os.utime(p, (past, past))


case("a STALE report from an earlier run is BLOCKED, never read",
     full(**{"harness.mutation.command": "python3 tools/fake.py none"}), 2, "predates this run", before=old_report)
case("no report at all is BLOCKED", full(**{"harness.mutation.command": "python3 tools/fake.py none"}), 2,
     "no report at")
case("zero valid mutants is BLOCKED, not 100%",
     full(**{"harness.mutation.command": "python3 tools/fake.py mutation 0 0"}), 2, "zero valid mutants")
case("a malformed mutation report is BLOCKED, not a crash",
     full(**{"harness.mutation.command": "python3 tools/fake.py badjson"}), 2, "not a mutation-testing-report")
case("a non-numeric threshold is BLOCKED", full(**{"harness.mutation.threshold": "high"}), 2, "not a number")

# ── ticket runs mutate changed files only ──────────────────────────────────────────────────────────
case("a ticket that changed no source is NOT APPLICABLE for mutation, and names the trigger",
     full(), 0, "a source file changes", mode="ticket",
     after=lambda t, _o: None if not (t / "changed.txt").exists() else "mutation ran with nothing changed")


def change_source(tmp: Path) -> None:
    (tmp / "src" / "a.ts").write_text("export const a = 2;\n", encoding="utf-8")
    (tmp / "src" / "a.test.ts").write_text("// test edit\n", encoding="utf-8")
    # Tooling config edited in the same ticket: never product source, never mutated.
    for cfg in (".eslintrc.js", "vite.config.ts"):
        (tmp / cfg).write_text("module.exports = {};\n", encoding="utf-8")
        subprocess.run(["git", "add", cfg], cwd=tmp, capture_output=True)


def changed_is_only_source(tmp: Path, _out: str) -> str | None:
    got = (tmp / "changed.txt").read_text(encoding="utf-8").strip() if (tmp / "changed.txt").exists() else None
    return None if got == "src/a.ts" else f"changedCommand received {got!r}, expected 'src/a.ts' only"


case("a ticket run passes ONLY changed product source (not tests, not tool config) to changedCommand",
     full(), 0, "1 changed file(s)", mode="ticket", before=change_source, after=changed_is_only_source)
case("an unresolvable base ref is BLOCKED, never 'nothing changed'",
     full(**{"harness.mutation.baseRef": "origin/no-such-branch"}), 2, "merge-base", mode="ticket")
case("a regression run ignores changedCommand and runs the full command",
     full(), 0, "(full)", before=change_source,
     after=lambda t, _o: None if not (t / "changed.txt").exists() else "regression used changedCommand")

# ── property-based and fault injection (JUnit) ─────────────────────────────────────────────────────
case("a property counterexample FAILS and shows it",
     full(**{"harness.property.command": "python3 tools/fake.py junit reports/property/junit.xml 4 1 0 --rc 1"}),
     1, "Counterexample: [0]")
case("a fault the product did not survive FAILS",
     full(**{"harness.faultInjection.command":
             "python3 tools/fake.py junit reports/fault-injection/junit.xml 2 1 0 --rc 1"}), 1, "1 of 3 failed")
case("zero executed (all skipped) is BLOCKED, not a pass",
     full(**{"harness.property.command": "python3 tools/fake.py junit reports/property/junit.xml 0 0 4"}), 2,
     "zero property tests executed")
case("all cases passing but the runner exiting non-zero is BLOCKED",
     full(**{"harness.faultInjection.command":
             "python3 tools/fake.py junit reports/fault-injection/junit.xml 3 0 0 --rc 1"}), 2,
     "outside any recorded case")
case("a command that runs past its time limit is BLOCKED",
     full(**{"harness.property.command": "python3 tools/fake.py sleep 10",
             "harness.testDepth.timeoutMinutes": "0.03"}), 2, "timed out")


case("WITHOUT a case pattern, a failed login setup is (wrongly) a product FAIL — the reason the pattern exists",
     full(**{"harness.faultInjection.command": "python3 tools/fake.py junitsetup reports/fault-injection/junit.xml --rc 1"}),
     1, "authenticate")
case("WITH a case pattern, a failed setup and zero fault tests run is BLOCKED, naming the setup",
     full(**{"harness.faultInjection.command": "python3 tools/fake.py junitsetup reports/fault-injection/junit.xml --rc 1",
             "harness.faultInjection.casePattern": "@fault"}),
     2, "setup outside them failed first")
case("WITH a case pattern, only matching cases are evidence (a failing unrelated case is not counted)",
     full(**{"harness.faultInjection.command": "python3 tools/fake.py junitmixed reports/fault-injection/junit.xml",
             "harness.faultInjection.casePattern": "@fault"}),
     0, "1 fault-injection tests executed")
case("an invalid case pattern is BLOCKED, not a crash",
     full(**{"harness.faultInjection.casePattern": "(unclosed"}), 2, "not a valid regex")


# ── result contract: a stage cannot be better than its worst control ───────────────────────────────
def contract_case(name: str, harness_verdict: str, controls: list[dict], expect: int, text: str | None) -> None:
    tmp = sandbox({"evidence.root": "ev"}, source=False)
    try:
        rec = {
            "schemaVersion": "1.0", "workflow": "regression", "scope": {"id": "full"},
            "generatedAt": "2026-01-01T00:00:00Z", "commit": "abc",
            "stages": {
                "harness": {"verdict": harness_verdict, "evidencePath": "x", "controls": controls},
                "e2e": {"verdict": "PASS", "evidencePath": "y"},
                "qaVerification": {"verdict": "PENDING"},
            },
            "finalResult": "PENDING" if harness_verdict == "PASS" else harness_verdict,
        }
        p = tmp / "ev" / "regression" / "full" / "result.json"
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps(rec), encoding="utf-8")
        r = subprocess.run([sys.executable, str(tmp / "tools" / "qa-workflow" / "check_result_contract.py")],
                           cwd=tmp, capture_output=True, text=True, encoding="utf-8", errors="replace")
        out = r.stdout + r.stderr
        ok = r.returncode == expect and (not text or text.lower() in out.lower())
        results.append((name, ok, f"exit {r.returncode}" + ("" if ok else f", expected {expect} / {text!r}")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


contract_case("result contract: harness PASS over a BLOCKED control is rejected", "PASS",
              [{"name": "mutation", "verdict": "BLOCKED"}], 1, "cannot be better than its worst control")
contract_case("result contract: harness BLOCKED over a BLOCKED control is accepted", "BLOCKED",
              [{"name": "mutation", "verdict": "BLOCKED"}, {"name": "property-based", "verdict": "PASS"}], 0, None)
contract_case("result contract: a control with no verdict is rejected", "PASS",
              [{"name": "mutation"}], 1, "needs a 'name' and a 'verdict'")


# ── verdict ──────────────────────────────────────────────────────────────────────────────────────────
print("test depth fault injection — every case makes the situation real\n")
failed = 0
for name, ok, detail in results:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}  ({detail})")
    failed += 0 if ok else 1
print()
if failed:
    print(f"{failed} of {len(results)} case(s) did not behave as specified.", file=sys.stderr)
    print("The runner does not do what it claims. Fix the RUNNER, never this suite.", file=sys.stderr)
    sys.exit(1)
print(f"all {len(results)} cases behaved as specified — each control fires on a real defect, stays quiet "
      "when it should, and reports BLOCKED rather than passing when it measured nothing.")
sys.exit(0)
