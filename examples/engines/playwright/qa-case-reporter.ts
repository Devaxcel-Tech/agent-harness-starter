/**
 * QA case reporter — writes one case-result file per in-scope test, for the QA workflow kit.
 *
 * WHY THIS EXISTS. tools/qa-workflow/run-qa-workflow.sh used to learn only one thing from Playwright:
 * the process exit code. That cannot tell "a case failed" from "no case ran because the login setup
 * failed first", and it puts no per-case verdict or proof where the kit looks for one. This reporter
 * writes what core/case-result.schema.json asks of any engine — `results/<CASE-ID>.json` plus the
 * proof files beside it, in core/e2e-engine-contract.md §4's layout — so the runner can roll cases up
 * with the kit's own aggregate-e2e-results.py, exactly as it already does for agent-driven engines.
 *
 * DORMANT UNLESS THE RUNNER ASKS. It does nothing unless run-qa-workflow.sh has exported
 * QA_CASE_RESULTS_DIR and QA_SCOPE, so ordinary local runs and CI regression runs are untouched.
 *
 * WHAT IS IN SCOPE. Tests in a spec file whose path contains QA_SCOPE (case-insensitive) — the same
 * scoping e2e.ticketCommand uses. Login/setup projects are therefore excluded automatically.
 *
 * CASE ID. The leading ID token of the test title (`ABC-123-04 …`, `TC-01 …`), per contract §2. A title
 * with no ID token gets `<SCOPE>-T<NN>` in declaration order and a note saying so: the result is still
 * recorded, but it cannot be traced back to a test-case row.
 *
 * ONE CASE, SEVERAL RUNS. The same test runs once per role project, and again on each retry:
 *   - per test (one project): the LAST attempt is the result, so a retried flake is judged by the retry;
 *   - across projects: a run that executed outranks one that did not — a case one role is deliberately
 *     skipped for and another role passes WAS verified; among executed runs FAIL outranks PASS.
 *
 * NEVER A SILENT PASS. Any in-scope test that reaches onEnd with no result — it did not run because a
 * dependency (login setup) failed, or the run was stopped first — is written as NOT_EXECUTED. The
 * aggregator rolls a stage with nothing executed up to BLOCKED.
 *
 * PHI. Proof files are copies of Playwright's own screenshot/video attachments and can show patient
 * data; notes carry only the status, the project name, and the first line of a failure message.
 * Everything here is git-ignored — keep it local, as the rest of this suite's evidence is.
 */
import type { FullConfig, Reporter, Suite, TestCase, TestResult } from '@playwright/test/reporter';
import { copyFileSync, existsSync, mkdirSync, writeFileSync } from 'node:fs';
import { basename, dirname, extname, relative, resolve } from 'node:path';

type Verdict = 'PASS' | 'FAIL' | 'BLOCKED' | 'NOT_EXECUTED';

interface Run {
  verdict: Verdict;
  project: string;
  note: string;
  evidence: string[];
}

const ID_TOKEN = /^([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d{2,3})\b/;
// Terminal colour codes in Playwright's error text (ESC [ … m). Built from the char code so the source
// holds no literal control character, which no-control-regex rightly flags.
const ANSI_COLOUR = new RegExp(`${String.fromCharCode(27)}\\[[0-9;]*m`, 'g');
const EXECUTED: ReadonlySet<Verdict> = new Set(['PASS', 'FAIL']);
const RANK: Record<Verdict, number> = { FAIL: 3, BLOCKED: 2, NOT_EXECUTED: 1, PASS: 0 };

function verdictOf(test: TestCase, result: TestResult): Verdict {
  if (result.status === 'skipped') return 'NOT_EXECUTED';
  if (result.status === test.expectedStatus) return 'PASS';
  // failed / timedOut / interrupted — contract §3: a case that ends any other way is never a pass.
  return 'FAIL';
}

function skipReason(test: TestCase, result: TestResult): string | undefined {
  const all = [...(result.annotations ?? []), ...test.annotations];
  return all.find((a) => a.type === 'skip' || a.type === 'fixme')?.description;
}

/** Executed beats not-executed; then the worse verdict wins. */
function merge(runs: Run[]): Verdict {
  const executed = runs.filter((r) => EXECUTED.has(r.verdict));
  const pool = executed.length ? executed : runs;
  return pool.reduce<Verdict>((worst, r) => (RANK[r.verdict] > RANK[worst] ? r.verdict : worst), pool[0].verdict);
}

export default class QaCaseReporter implements Reporter {
  private readonly resultsDir = process.env.QA_CASE_RESULTS_DIR;
  private readonly scope = (process.env.QA_SCOPE ?? '').toLowerCase();
  private readonly repoRoot = process.env.QA_REPO_ROOT;
  private readonly active = Boolean(this.resultsDir && this.scope && this.repoRoot);

  private inScope: TestCase[] = [];
  private caseIdOf = new Map<string, string>(); // test.id -> case ID
  private untitled = new Set<string>(); // case IDs that had to be synthesised
  private lastRun = new Map<string, Run>(); // test.id -> its latest attempt
  private shotCounter = new Map<string, number>(); // case ID -> next proof number

  onBegin(_config: FullConfig, suite: Suite): void {
    if (!this.active) return;
    this.inScope = suite.allTests().filter((t) => t.location.file.toLowerCase().includes(this.scope));
    let ordinal = 0;
    for (const t of this.inScope) {
      const token = t.title.match(ID_TOKEN)?.[1];
      if (token) {
        this.caseIdOf.set(t.id, token);
      } else {
        const synthetic = `${this.scope.toUpperCase()}-T${String(++ordinal).padStart(2, '0')}`;
        this.caseIdOf.set(t.id, synthetic);
        this.untitled.add(synthetic);
      }
    }
    mkdirSync(this.resultsDir!, { recursive: true });
  }

  onTestEnd(test: TestCase, result: TestResult): void {
    const caseId = this.active ? this.caseIdOf.get(test.id) : undefined;
    if (!caseId) return;

    const project = test.parent.project()?.name ?? 'unknown';
    const verdict = verdictOf(test, result);
    const firstLine = (result.error?.message ?? '').split('\n')[0].replace(ANSI_COLOUR, '').slice(0, 160);
    const note =
      verdict === 'NOT_EXECUTED'
        ? `${project}: skipped — ${skipReason(test, result) ?? 'no reason given'}`
        : verdict === 'FAIL'
          ? `${project}: ${result.status}${firstLine ? ` — ${firstLine}` : ''}`
          : `${project}: passed`;

    this.lastRun.set(test.id, { verdict, project, note, evidence: this.fileProof(test, caseId, project, result) });
    this.writeCase(caseId);
  }

  onEnd(): void {
    if (!this.active) return;
    for (const t of this.inScope) {
      if (this.lastRun.has(t.id)) continue;
      const project = t.parent.project()?.name ?? 'unknown';
      this.lastRun.set(t.id, {
        verdict: 'NOT_EXECUTED',
        project,
        note: `${project}: did not run — a dependency (e.g. login setup) failed, or the run stopped first`,
        evidence: [],
      });
      this.writeCase(this.caseIdOf.get(t.id)!);
    }
  }

  /** Copy this attempt's screenshot/video into the §4 layout while test-results/ still holds them. */
  private fileProof(test: TestCase, caseId: string, project: string, result: TestResult): string[] {
    const scopeDir = dirname(this.resultsDir!);
    const module = basename(test.location.file).replace(/\.(spec|test)\.[cm]?[jt]sx?$/, '');
    const out: string[] = [];
    for (const a of result.attachments) {
      if (!a.path || !existsSync(a.path) || !/^(image|video)\//.test(a.contentType)) continue;
      const n = (this.shotCounter.get(caseId) ?? 0) + 1;
      this.shotCounter.set(caseId, n);
      const label = `${project}-${a.name}`.replace(/[^A-Za-z0-9_-]+/g, '-');
      const dest = resolve(scopeDir, module, `${caseId}-${String(n).padStart(2, '0')}-${label}${extname(a.path)}`);
      try {
        mkdirSync(dirname(dest), { recursive: true });
        copyFileSync(a.path, dest);
        out.push(relative(this.repoRoot!, dest).split('\\').join('/'));
      } catch {
        // Proof that could not be copied is simply absent — never a reason to change the verdict.
      }
    }
    return out;
  }

  private writeCase(caseId: string): void {
    const runs = [...this.lastRun.entries()]
      .filter(([testId]) => this.caseIdOf.get(testId) === caseId)
      .map(([, run]) => run);
    if (!runs.length) return;

    const notes = runs.map((r) => r.note);
    if (this.untitled.has(caseId)) notes.unshift('test title carries no case ID (contract §2) — ID assigned by declaration order');

    const record = {
      id: caseId,
      engine: 'playwright',
      verdict: merge(runs),
      evidence: runs.flatMap((r) => r.evidence),
      note: notes.join(' | ').slice(0, 1000),
      recordedAt: new Date().toISOString(),
    };
    writeFileSync(resolve(this.resultsDir!, `${caseId}.json`), JSON.stringify(record, null, 2), 'utf8');
  }
}
