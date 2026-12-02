#!/usr/bin/env python3
"""Test depth: mutation, property-based and fault-injection testing, run as part of the harness stage.

WHY THIS EXISTS. The gate floor (tools/qa/run-qa.sh) proves the PROCESS is intact: decisions are
recorded, shared files have not drifted, mutation tooling is *configured*. None of it runs the product's
tests, and a green floor says nothing about whether those tests can tell right code from wrong code.
When one agent writes both the code and its tests, that is the question that matters, and these three
controls are the ones that answer it:

    mutation         plant small bugs in the code; a test suite that lets them survive is not testing
                     what it appears to test. Measures VERIFICATION, where coverage only measures
                     execution — an assertion-free test scores full coverage and kills no mutants.
    property-based   state a law the code must obey and let a generator hunt for a counterexample, so
                     the inputs are not limited to the cases the author already thought of.
    fault injection  make a dependency fail (5xx, timeout, dropped connection) and check the product
                     degrades the way it is supposed to, rather than only ever testing the happy path.

WHY HERE AND NOT IN tools/gates/. Every `tools/gates/check_*.py` runs on every commit through the
pre-commit hook. A full mutation run takes minutes to tens of minutes; putting it there would make the
hook unusable, and an unusable hook gets `--no-verify`'d into irrelevance. So these run when a QA
workflow runs — `run-qa-workflow.sh ticket|regression` — as part of its harness stage.

WHAT THIS KIT DOES AND DOES NOT OWN. It never names a tool. Each control runs the command the project
put in qa.config.yaml and reads back a report in a STANDARD format, so any stack fits:

    mutation         mutation-testing-report-schema JSON (Stryker JS/.NET/Scala, PIT via its
                     report plugin, and others) — the score is recomputed here from the mutants
    property, fault  JUnit XML (Vitest, Jest, Playwright, pytest, Go, JVM runners all emit it) — the
                     executed / failed counts are read from the test cases themselves

THE VERDICTS, and the rule underneath them: **a control that did not measure anything is never a pass.**

    PASS     the control ran, measured something, and it met the bar
    FAIL     the control ran and found a defect: score under threshold, a counterexample, a fault the
             product did not survive
    BLOCKED  no verdict was reached: no command configured while product source exists, the command
             produced no report, the report predates this run, zero tests executed, zero mutants

The one exception is NOT APPLICABLE — there is no product source at all (same detection as
tools/gates/check_mutation_applicability.py), or a ticket run changed no source file, so there is
nothing to mutate. That passes, and NAMES ITS TRIGGER, because "not applicable" stops being true
silently the first time someone adds a source file.

TICKET RUNS MUTATE CHANGED FILES ONLY. A ticket run passes the changed product-source files (vs
`harness.mutation.baseRef`, default origin/main) to `harness.mutation.changedCommand` via
`{changedFiles}`, so the run takes minutes, not the full suite's tens of minutes. A regression run
always uses the full `harness.mutation.command`.

USAGE
    run_test_depth.py <ticket|regression> <scope-id> --out <dir>

Writes <dir>/test-depth.json (the per-control records run-qa-workflow.sh embeds in result.json under
stages.harness.controls), <dir>/test-depth.md (the human-readable table) and one <control>.log per
control. Prints the table, then final VERDICT=<PASS|FAIL|BLOCKED> and DETAIL=<one line> lines, the same
convention aggregate-e2e-results.py and check_ticket_spec.py use.

EXIT CODES: harness.py's. 0 every control PASS · 1 at least one FAIL · 2 nothing worse than BLOCKED
but at least one BLOCKED, or this runner could not start. 2 is not a pass.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "gates"))
try:
    from harness import CANNOT_RUN, VERIFIED, VIOLATED, repo_root  # noqa: E402
    # Reuse the floor's own notion of "product source" so the two can never disagree about whether
    # a repository has code worth measuring.
    from check_mutation_applicability import (  # noqa: E402
        SOURCE_EXTENSIONS,
        TEST_PREFIXES,
        TEST_SUFFIXES,
        is_excluded,
        source_files,
    )
except ImportError as exc:
    print(
        f"run_test_depth: could not import from tools/gates/ ({exc}). This layer is built AROUND the Agent "
        "Development Harness and expects tools/gates/harness.py and check_mutation_applicability.py.",
        file=sys.stderr,
    )
    print("VERDICT=BLOCKED")
    print("DETAIL=test depth could not start: harness gates not installed")
    sys.exit(2)

sys.path.insert(0, str(HERE))
from check_qa_config import parse_flat_yaml  # noqa: E402

ROOT = repo_root()
CONFIG_PATH = ROOT / "qa.config.yaml"

DEFAULTS = {
    "harness.mutation.report": "reports/mutation/mutation.json",
    "harness.mutation.threshold": "60",
    "harness.mutation.baseRef": "origin/main",
    "harness.property.report": "reports/property/junit.xml",
    "harness.faultInjection.report": "reports/fault-injection/junit.xml",
    "harness.testDepth.timeoutMinutes": "60",
}

# mutation-testing-report-schema statuses. Detected = the tests noticed the bug; undetected = they did
# not. Compile/runtime errors and ignored/pending mutants say nothing about the tests, so they are left
# out of the score entirely — counting them either way would let a broken build move the number.
DETECTED = {"Killed", "Timeout"}
UNDETECTED = {"Survived", "NoCoverage"}

# Allow a little filesystem clock slack when deciding whether a report was written by THIS run.
FRESHNESS_SLACK_S = 2.0

ORDER = {"FAIL": 3, "BLOCKED": 2, "PASS": 0}


def worst(verdicts: list[str]) -> str:
    return max(verdicts, key=lambda v: ORDER.get(v, 3)) if verdicts else "BLOCKED"


def control(name: str, verdict: str, detail: str, metric: str = "—", evidence: str | None = None) -> dict:
    return {"name": name, "verdict": verdict, "metric": metric, "detail": detail, "evidencePath": evidence}


def find_bash() -> str | None:
    """The bash that configured commands run under, and never Windows' WSL launcher.

    Found the hard way: on Windows, CreateProcess searches System32 BEFORE PATH, so a bare "bash" from
    Python resolves to System32's bash.exe, the WSL stub. With no WSL distro installed it stalls ~60 s,
    prints "Class not registered" and exits non-zero, so every control would report a could-not-run
    that has nothing to do with the project. Order: an explicit QA_BASH, then the first bash.exe on
    PATH that is not under System32 or WindowsApps, then Git for Windows' usual install location.
    """
    explicit = os.environ.get("QA_BASH")
    if explicit and Path(explicit).is_file():
        return explicit
    if os.name != "nt":
        return shutil.which("bash")
    for d in os.environ.get("PATH", "").split(os.pathsep):
        low = d.lower().replace("/", os.sep)
        if not d or f"{os.sep}system32" in low or f"{os.sep}windowsapps" in low:
            continue
        cand = Path(d) / "bash.exe"
        if cand.is_file():
            return str(cand)
    for cand in (Path("C:/Program Files/Git/bin/bash.exe"), Path("C:/Program Files/Git/usr/bin/bash.exe")):
        if cand.is_file():
            return str(cand)
    return None


BASH = find_bash()


def run_command(cmd: str, log_path: Path, timeout_min: float, cwd: Path | None = None) -> tuple[int | None, float, str]:
    """Run a configured command from the repo root (or `cwd`, e.g. a ticket's worktree) through bash,
    the same way run-qa-workflow.sh runs every other configured command. Returns (exit code or None on
    timeout/launch failure, start time, note)."""
    started = time.time()
    if not BASH:
        log_path.write_text(f"$ {cmd}\n\nno usable bash found\n", encoding="utf-8")
        return None, started, "no usable bash found (set QA_BASH to the path of Git Bash's bash.exe)"
    try:
        p = subprocess.run(
            [BASH, "-c", cmd], cwd=cwd or ROOT, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout_min * 60,
        )
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        log_path.write_text(f"$ {cmd}\n\n{out}\n\nTIMED OUT after {timeout_min:g} min\n", encoding="utf-8")
        return None, started, f"timed out after {timeout_min:g} min"
    except OSError as exc:
        log_path.write_text(f"$ {cmd}\n\ncould not launch: {exc}\n", encoding="utf-8")
        return None, started, f"could not launch bash: {exc}"
    log_path.write_text(f"$ {cmd}\n\n{p.stdout}\n{p.stderr}\n[exit {p.returncode}]\n", encoding="utf-8")
    return p.returncode, started, ""


def fresh_report(path: Path, started: float) -> str | None:
    """None if the report exists and was written by this run; otherwise why it cannot be trusted.

    A report left over from an earlier run is the most dangerous input here: it parses perfectly and
    describes code that is no longer the code under test. Reading it would turn "the tool did not
    produce a result" into whatever the last run said.
    """
    if not path.is_file():
        return f"no report at {rel(path)}"
    if path.stat().st_mtime + FRESHNESS_SLACK_S < started:
        return f"{rel(path)} predates this run — it describes an earlier run, not this one"
    return None


def rel(p: Path) -> str:
    try:
        return p.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(p)


def tail(log_path: Path, n: int = 1) -> str:
    try:
        lines = [l for l in log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    except OSError:
        return ""
    return " / ".join(lines[-n:])[:160]


# ── changed files (ticket runs) ──────────────────────────────────────────────────────────────────────
def changed_source_files(base_ref: str) -> tuple[list[str] | None, str]:
    """Product-source files changed vs the merge-base with base_ref, including uncommitted edits.

    Returns (files, "") or (None, why) when the base cannot be resolved — an unresolvable base is a
    could-not-run, never "nothing changed", because the second would pass a ticket on no evidence.
    """
    mb = subprocess.run(["git", "merge-base", "HEAD", base_ref], cwd=ROOT, capture_output=True, text=True)
    if mb.returncode != 0:
        return None, (f"could not find a merge-base with {base_ref!r} — run `git fetch`, or set "
                      "harness.mutation.baseRef to a ref that exists")
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", mb.stdout.strip()],
        cwd=ROOT, capture_output=True, text=True,
    )
    if diff.returncode != 0:
        return None, f"git diff against {base_ref} failed: {diff.stderr.strip()[:120]}"
    return product_source(diff.stdout.splitlines(), lambda p: (ROOT / p).is_file()), ""


def product_source(paths: list[str], exists) -> list[str]:
    """Keep only product-source files (not tests, tooling config, excluded or dot dirs) that `exists`."""
    out = set()
    for line in paths:
        r = Path(line.strip())
        if not line.strip() or r.suffix not in SOURCE_EXTENSIONS or not exists(r.as_posix()):
            continue
        if any(part.startswith(".") for part in r.parts[:-1]) or is_excluded(r):
            continue
        if r.name.endswith(TEST_SUFFIXES) or r.name.startswith(TEST_PREFIXES):
            continue
        # Test helpers live beside the specs (pho-core: services/__tests__/<suite>/*.helpers.ts); they are
        # test code, and mutating them measures nothing about the product.
        if "__tests__" in r.parts[:-1]:
            continue
        if is_tooling_config(r.name):
            continue
        # Storybook stories and type declarations are not product logic; no unit test can kill their mutants.
        if r.name.endswith((".stories.ts", ".stories.js", ".d.ts")):
            continue
        out.add(r.as_posix())
    return sorted(out)


# ── the ticket's own code (ticket runs) ─────────────────────────────────────────────────────────────
# WHY. A tester runs `qa ticket RV-1234` from whatever branch they have checked out — usually not the
# ticket's. Diffing the local checkout then mutates the wrong code (or nothing, and calls it NOT
# APPLICABLE). The ticket's code is in git history instead: the pull requests merged for it, or its
# branch if it is not merged yet. That code is checked out in a throwaway worktree and mutated there,
# so the result describes the ticket, not the tester's checkout.
def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")


def names_ticket(text: str, ticket: str) -> bool:
    """RV-390 must not match RV-3907: the ID must stand alone (no letter/digit either side)."""
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(ticket)}(?![0-9])", text, re.IGNORECASE) is not None


def ticket_code(ticket: str, base_ref: str) -> tuple[str | None, list[str], str]:
    """(ref to mutate, product-source files the ticket changed, how they were found).

    1. Pull requests merged into base_ref for the ticket — first-parent "Merged in <branch> (pull
       request #N)" commits whose branch names the ticket; the files are each merge's own diff
       (merge^1..merge), and the code mutated is base_ref's tip, i.e. what is deployed from it.
    2. Otherwise the most recently updated remote branch naming the ticket that is NOT merged yet; the
       files are its diff vs base_ref (three-dot), and the code mutated is that branch's tip.
    ref is None when the ticket has no code in this repository's history (e.g. a backend-only ticket).
    """
    # Not --first-parent: a ticket PR merged into a release branch reaches base_ref through that branch's
    # merge, and its own diff (merge^1..merge) is still exactly the PR's change.
    log = git("log", base_ref, "--merges", "--format=%H%x09%s")
    merges = []
    for line in log.stdout.splitlines():
        sha, _, subject = line.partition("\t")
        m = re.match(r"Merged in (\S+)", subject)
        if m and names_ticket(m.group(1), ticket):
            merges.append((sha, m.group(1), re.search(r"pull request #(\d+)", subject)))
    if merges:
        tree = set(git("ls-tree", "-r", "--name-only", base_ref).stdout.splitlines())
        paths: list[str] = []
        for sha, _, _ in merges:
            paths += git("diff", "--name-only", "--diff-filter=ACMR", f"{sha}^1", sha).stdout.splitlines()
        prs = ", ".join(f"#{pr.group(1)}" if pr else branch for _, branch, pr in merges)
        return base_ref, product_source(paths, lambda p: p in tree), f"PR {prs} merged into {base_ref}"

    refs = git("for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", "refs/remotes").stdout.splitlines()
    for ref in refs:
        if not names_ticket(ref, ticket) or ref.endswith("/HEAD"):
            continue
        if git("merge-base", "--is-ancestor", ref, base_ref).returncode == 0:
            continue  # already merged; handled above if it went in through a PR
        tree = set(git("ls-tree", "-r", "--name-only", ref).stdout.splitlines())
        paths = git("diff", "--name-only", "--diff-filter=ACMR", f"{base_ref}...{ref}").stdout.splitlines()
        return ref, product_source(paths, lambda p: p in tree), f"unmerged branch {ref}"
    return None, [], ""


def safe_rmtree(path: Path) -> None:
    """Delete a directory WITHOUT following links. The worktree's node_modules is a junction/symlink
    to the real repo's node_modules: following it would delete the real dependencies."""
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or os.path.isjunction(path):
        try:
            os.rmdir(path)  # removes a junction (or dir symlink) itself, never its target
        except OSError:
            os.unlink(path)
        return
    if path.is_dir():
        for entry in os.scandir(path):
            safe_rmtree(Path(entry.path))
        os.chmod(path, 0o700)
        os.rmdir(path)
    else:
        os.chmod(path, 0o600)
        os.unlink(path)


def make_worktree(ref: str, ticket: str, support_files: list[str]) -> tuple[Path | None, str]:
    """A detached worktree of `ref`, sharing this checkout's node_modules, with the harness's mutation
    config copied in (it may not be committed on `ref` yet)."""
    wt = Path(tempfile.gettempdir()) / f"qa-mutation-{re.sub(r'[^A-Za-z0-9-]', '_', ticket)}"
    remove_worktree(wt)
    add = git("worktree", "add", "--detach", "--force", str(wt), ref)
    if add.returncode != 0:
        return None, f"could not check out {ref} into a worktree: {add.stderr.strip()[:160]}"
    link, target = wt / "node_modules", ROOT / "node_modules"
    if os.name == "nt":
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True)
        ok = r.returncode == 0
    else:
        try:
            os.symlink(target, link, target_is_directory=True)
            ok = True
        except OSError:
            ok = False
    if not ok:
        remove_worktree(wt)
        return None, "could not link node_modules into the ticket worktree"
    for name in support_files:
        if (ROOT / name).is_file():
            shutil.copy2(ROOT / name, wt / name)
    return wt, ""


def remove_worktree(wt: Path) -> None:
    safe_rmtree(wt)
    git("worktree", "prune")


def is_tooling_config(name: str) -> bool:
    """A build/lint/test tool's config file, not product code: a dotfile (.eslintrc.js,
    .prettierrc.cjs) or a `<tool>.config.<ext>` / `<tool>.conf.<ext>` file (vite.config.ts,
    stryker.conf.mjs). Found on a real ticket run: an edited .eslintrc.js was handed to Stryker as a
    changed product file, and its 23 un-testable mutants dragged the ticket's score down."""
    parts = name.split(".")
    return name.startswith(".") or (len(parts) >= 3 and parts[-2] in ("config", "conf"))


# ── mutation ─────────────────────────────────────────────────────────────────────────────────────────
def mutation(cfg: dict, mode: str, scope: str, out_dir: Path, timeout_min: float) -> dict:
    name = "mutation"
    log = out_dir / "mutation.log"
    report_path = ROOT / cfg["harness.mutation.report"]
    try:
        threshold = float(cfg["harness.mutation.threshold"])
    except ValueError:
        return control(name, "BLOCKED", f"harness.mutation.threshold {cfg['harness.mutation.threshold']!r} is not a number")

    cmd = cfg.get("harness.mutation.command", "")
    scope_note = "full"
    worktree: Path | None = None
    if mode == "ticket":
        base = cfg["harness.mutation.baseRef"]
        if git("rev-parse", "--verify", "--quiet", base).returncode != 0:
            return control(name, "BLOCKED", f"harness.mutation.baseRef {base!r} does not resolve, so no merge-base "
                           "can be found — run `git fetch`, or set it to a ref that exists")
        ref, changed, how = ticket_code(scope, base)
        if ref is None:
            # Not in history: fall back to the tester's own uncommitted/branch changes, if any.
            local, why = changed_source_files(base)
            if local is None:
                return control(name, "BLOCKED", why)
            if not local:
                return control(name, "PASS", f"NOT APPLICABLE — {scope} has no code in this repository: no "
                               f"pull request merged into {base} and no branch names it, and the local "
                               "checkout changes no product source. Trigger: a source file changes "
                               f"locally, or a PR or branch for {scope} lands here.", metric="0 files")
            changed, how = local, f"local checkout vs {base}"
        elif not changed:
            return control(name, "PASS", f"NOT APPLICABLE — {how} changed no product source (tests, config "
                           "or docs only), so there is nothing to mutate.", metric="0 files")
        template = cfg.get("harness.mutation.changedCommand", "")
        if not template:
            return control(name, "BLOCKED", "ticket runs need harness.mutation.changedCommand (with "
                           "{changedFiles}) to mutate just the ticket's files")
        cmd = template.replace("{changedFiles}", ",".join(changed))
        scope_note = f"{len(changed)} changed file(s) from {how}"
        if ref is not None:
            support = [s.strip() for s in cfg.get("harness.mutation.supportFiles", "").split(",") if s.strip()]
            worktree, why = make_worktree(ref, scope, support)
            if worktree is None:
                return control(name, "BLOCKED", why)
    if not cmd:
        return control(name, "BLOCKED", "product source exists and qa.config.yaml has no "
                       "harness.mutation.command — mutation testing was not run, so the tests' ability "
                       "to catch a bug is unmeasured")

    try:
        rc, started, note = run_command(cmd, log, timeout_min, cwd=worktree)
        if worktree is not None:
            # Bring the worktree's report back as this run's evidence before the worktree is deleted.
            src_dir = worktree / Path(cfg["harness.mutation.report"]).parent
            if src_dir.is_dir():
                report_path.parent.mkdir(parents=True, exist_ok=True)
                for f in src_dir.iterdir():
                    if f.is_file():
                        shutil.copy2(f, report_path.parent / f.name)
    finally:
        if worktree is not None:
            remove_worktree(worktree)
    if rc is None:
        return control(name, "BLOCKED", note, evidence=rel(log))
    stale = fresh_report(report_path, started)
    if stale:
        return control(name, "BLOCKED", f"{stale}; command exited {rc}: {tail(log)}", evidence=rel(log))
    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
        files = data["files"]
        if not isinstance(files, dict):
            raise TypeError("'files' is not an object")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return control(name, "BLOCKED", f"{rel(report_path)} is not a mutation-testing-report-schema "
                       f"report: {exc}", evidence=rel(report_path))

    detected = undetected = 0
    survivors: list[str] = []
    for path, f in files.items():
        for m in (f or {}).get("mutants", []) or []:
            status = m.get("status")
            if status in DETECTED:
                detected += 1
            elif status in UNDETECTED:
                undetected += 1
                line = ((m.get("location") or {}).get("start") or {}).get("line", "?")
                survivors.append(f"{path}:{line} {m.get('mutatorName', '?')} ({status})")
    total = detected + undetected
    if total == 0:
        return control(name, "BLOCKED", f"zero valid mutants in the report ({scope_note}) — nothing "
                       "was measured", evidence=rel(report_path))
    score = 100.0 * detected / total
    metric = f"{score:.1f}% ({detected}/{total})"
    if score < threshold:
        shown = "; ".join(survivors[:5]) + (f"; +{len(survivors) - 5} more" if len(survivors) > 5 else "")
        return control(name, "FAIL", f"score {score:.1f}% is under the {threshold:g}% threshold "
                       f"({scope_note}). Surviving mutants: {shown}", metric, rel(report_path))
    return control(name, "PASS", f"score {score:.1f}% >= {threshold:g}% threshold ({scope_note}); "
                   f"{len(survivors)} survivor(s)", metric, rel(report_path))


# ── JUnit-reported suites (property-based, fault injection) ─────────────────────────────────────────
def junit_suite(name: str, key: str, what: str, cfg: dict, out_dir: Path, timeout_min: float) -> dict:
    log = out_dir / f"{name}.log"
    cmd = cfg.get(f"{key}.command", "")
    report_path = ROOT / cfg[f"{key}.report"]
    if not cmd:
        return control(name, "BLOCKED", f"product source exists and qa.config.yaml has no {key}.command "
                       f"— no {what} ran")
    rc, started, note = run_command(cmd, log, timeout_min)
    if rc is None:
        return control(name, "BLOCKED", note, evidence=rel(log))
    stale = fresh_report(report_path, started)
    if stale:
        return control(name, "BLOCKED", f"{stale}; command exited {rc}: {tail(log)}", evidence=rel(log))
    try:
        root = ET.parse(report_path).getroot()
    except (OSError, ET.ParseError) as exc:
        return control(name, "BLOCKED", f"{rel(report_path)} is not readable JUnit XML: {exc}",
                       evidence=rel(report_path))

    # CASE PATTERN (optional `<key>.casePattern`, a regex on "<classname> <name>"). Found on a real
    # Playwright run: a suite's login/setup project runs as a dependency and lands in the same JUnit
    # report. When its login timed out, every fault test was skipped and the setup failures were
    # counted as fault-injection FAILURES — a product verdict reached without one fault test running.
    # With a pattern, only matching cases are this control's evidence; a failure elsewhere is setup,
    # and with zero matching cases executed the control is BLOCKED, naming that setup failure.
    pattern_src = cfg.get(f"{key}.casePattern", "")
    try:
        pattern = re.compile(pattern_src) if pattern_src else None
    except re.error as exc:
        return control(name, "BLOCKED", f"{key}.casePattern {pattern_src!r} is not a valid regex: {exc}")

    executed = 0
    failures: list[str] = []
    setup_failures: list[str] = []
    for tc in root.iter("testcase"):
        if tc.find("skipped") is not None:
            continue
        label = f"{tc.get('classname', '')} {tc.get('name', '')}"
        ours = pattern is None or bool(pattern.search(label))
        bad = tc.find("failure")
        if bad is None:
            bad = tc.find("error")
        msg = ""
        if bad is not None:
            msg = (bad.get("message") or (bad.text or "")).strip().replace("\n", " ")
        if not ours:
            if bad is not None:
                setup_failures.append(f"{tc.get('name', '?')}: {msg[:160]}")
            continue
        executed += 1
        if bad is not None:
            failures.append(f"{tc.get('name', '?')}: {msg[:200]}")
    metric = f"{executed - len(failures)}/{executed} passed"
    if executed == 0:
        if setup_failures:
            shown = " | ".join(setup_failures[:2]) + (f" | +{len(setup_failures) - 2} more" if len(setup_failures) > 2 else "")
            return control(name, "BLOCKED", f"zero {what} executed — setup outside them failed first: "
                           f"{shown}", "0 executed", rel(report_path))
        return control(name, "BLOCKED", f"zero {what} executed — the report exists but holds no run test "
                       "case, so nothing was measured", "0 executed", rel(report_path))
    if failures:
        shown = " | ".join(failures[:3]) + (f" | +{len(failures) - 3} more" if len(failures) > 3 else "")
        return control(name, "FAIL", f"{len(failures)} of {executed} failed: {shown}", metric, rel(report_path))
    if rc != 0:
        # Every recorded case passed but the runner still failed: something OUTSIDE the cases broke
        # (setup, a reporter, a worker). Not a defect in the product, and not a pass either.
        return control(name, "BLOCKED", f"every recorded case passed but the command exited {rc} "
                       f"outside any recorded case: {tail(log)}", metric, rel(log))
    return control(name, "PASS", f"{executed} {what} executed, all passed", metric, rel(report_path))


# ── output ───────────────────────────────────────────────────────────────────────────────────────────
def render(controls: list[dict], mode: str, scope: str, overall: str) -> str:
    rows = "\n".join(
        f"| {c['name']} | {'**' + c['verdict'] + '**' if c['verdict'] != 'PASS' else 'PASS'} | {c['metric']} "
        f"| {c['detail'].replace('|', '/')} |" for c in controls
    )
    return (
        f"# Test depth — {mode} {scope}\n\n"
        f"Overall: **{overall}**\n\n"
        "| Control | Verdict | Metric | Detail |\n|---|---|---|---|\n"
        f"{rows}\n\n"
        "BLOCKED is not a pass: it means the control reached no verdict. Fix what it names and re-run.\n"
    )


def load_config() -> dict:
    """qa.config.yaml over DEFAULTS; empty values keep the default. Shared with ticket_related_tests.py."""
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.is_file():
        cfg.update({k: v for k, v in parse_flat_yaml(CONFIG_PATH.read_text(encoding="utf-8")).items() if v})
    return cfg


def main(argv: list[str]) -> int:
    # Windows consoles default to a legacy code page; never let an em dash in a detail crash the run.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    # Optional trailing `--only <control>[,<control>]`: run just those controls (a partial check from
    # `qa ticket <ID> --only ...`). Controls not named are not run and not reported — never as a pass.
    all_controls = ("mutation", "property-based", "fault-injection")
    only = list(all_controls)
    if len(argv) == 6 and argv[4] == "--only":
        only = [c.strip() for c in argv[5].split(",") if c.strip()]
        argv = argv[:4]
    if (len(argv) != 4 or argv[0] not in ("ticket", "regression") or argv[2] != "--out"
            or not only or any(c not in all_controls for c in only)):
        print("usage: run_test_depth.py <ticket|regression> <scope-id> --out <dir> "
              "[--only mutation,property-based,fault-injection]", file=sys.stderr)
        print("VERDICT=BLOCKED\nDETAIL=test depth could not start: bad arguments")
        return CANNOT_RUN
    mode, scope, out_dir = argv[0], argv[1], Path(argv[3])
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    cfg = load_config()
    try:
        timeout_min = float(cfg["harness.testDepth.timeoutMinutes"])
    except ValueError:
        timeout_min = 60.0

    if not source_files():
        why = ("NOT APPLICABLE — no product source in this repository. Trigger: the first source file "
               "lands, after which this control is required.")
        controls = [control(n, "PASS", why) for n in only]
    else:
        runners = {
            "mutation": lambda: mutation(cfg, mode, scope, out_dir, timeout_min),
            "property-based": lambda: junit_suite("property-based", "harness.property", "property tests", cfg,
                                                  out_dir, timeout_min),
            "fault-injection": lambda: junit_suite("fault-injection", "harness.faultInjection",
                                                   "fault-injection tests", cfg, out_dir, timeout_min),
        }
        controls = [runners[n]() for n in all_controls if n in only]

    overall = worst([c["verdict"] for c in controls])
    (out_dir / "test-depth.json").write_text(json.dumps(controls, indent=2) + "\n", encoding="utf-8")
    md = render(controls, mode, scope, overall)
    (out_dir / "test-depth.md").write_text(md, encoding="utf-8")

    print(md)
    print(f"VERDICT={overall}")
    print("DETAIL=" + ", ".join(f"{c['name']} {c['verdict']} ({c['metric']})" for c in controls))
    return {"PASS": VERIFIED, "FAIL": VIOLATED}.get(overall, CANNOT_RUN)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
