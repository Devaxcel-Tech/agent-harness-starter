#!/usr/bin/env bash
# The one entry point for both workflows. It runs the two automatable stages — Harness and E2E — and
# stops. QA Verification is deliberately NOT automated here: it is an independent human (or an
# independent agent identity, never the one that authored the code) judging the evidence against the
# quoted acceptance criteria. A script that fills that stage in for itself has reintroduced exactly the
# self-confirmation problem this whole kit exists to prevent.
#
# USAGE
#   run-qa-workflow.sh ticket <TICKET-ID>              stages 3-4 of core/jira-workflow-contract.md
#   run-qa-workflow.sh regression [scope-id]            stages 1-2 of core/regression-workflow-contract.md
#   run-qa-workflow.sh verify <result.json> <PASS|FAIL|BLOCKED> <reviewer> [notes]
#                                                        records stage 5/3 (QA Verification) and computes finalResult
#
# CONFIG: reads <repo-root>/qa.config.yaml — flat `key: value` lines only, see qa.config.schema.json.
# This is parsed with a plain bash loop, not a YAML library, for the same reason the harness ships with
# zero third-party dependencies: a workflow that cannot run because a package was not installed is
# indistinguishable, from the outside, from a workflow that ran and found nothing wrong.
set -uo pipefail

root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$root" || { echo "run-qa-workflow: could not enter the repo root." >&2; exit 2; }

# STANDALONE USE. This kit can live in its own checkout and judge any project: `root` is the project
# the command was run in; QA_HOME is where the kit lives. Both are exported so (a) every script here
# judges the PROJECT's tree (tools/gates/harness.py repo_root) and (b) a project's qa.config.yaml can
# call kit scripts without copying them, e.g. python3 "$QA_HOME/tools/qa-workflow/lint_ratchet.py".
QA_HOME="${QA_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && { pwd -W 2>/dev/null || pwd; })}"
export QA_HOME QA_PROJECT_ROOT="$root"

config="$root/qa.config.yaml"
if [ ! -f "$config" ]; then
  echo "run-qa-workflow: $config does not exist." >&2
  echo "                 Run 'qa init' here (or copy examples/qa.config.example.yaml) and fill it in." >&2
  exit 2
fi

if ! python3 -c "" >/dev/null 2>&1; then
  echo "run-qa-workflow: python3 not found or not runnable — the result record is written by it." >&2
  exit 2
fi

declare -A cfg
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in ''|\#*) continue ;; esac
  key="${line%%:*}"
  val="${line#*: }"
  cfg["$key"]="$val"
done < "$config"

cfg_get() {
  # A partial run (`ticket <ID> --only ...`) writes its evidence under <evidence.root>/partial, so it
  # can never overwrite, or be mistaken for, a full run's evidence and result.json.
  if [ "$1" = evidence.root ] && [ -n "${PARTIAL_EV_ROOT:-}" ]; then echo "$PARTIAL_EV_ROOT"; return; fi
  local v="${cfg[$1]:-}"
  if [ -z "$v" ] && [ $# -ge 2 ]; then echo "$2"; else echo "$v"; fi
}

verdict_from_rc() {
  # Mirrors the harness's own exit-code contract (harness.py): 0 is the only pass. Anything the
  # harness or the E2E runner could not resolve is BLOCKED here, never silently a PASS or folded
  # into FAIL — a check that could not run and a check that ran and found a defect are different
  # findings and must never look the same in this record.
  case "$1" in
    0) echo PASS ;;
    1) echo FAIL ;;
    *) echo BLOCKED ;;
  esac
}

run_harness_stage() {
  local mode="$1" scope="$2"
  local cmd; cmd="$(cfg_get harness.runCommand)"
  if [ -z "$cmd" ]; then
    echo "run-qa-workflow: qa.config.yaml has no harness.runCommand." >&2
    exit 2
  fi
  local ev_root; ev_root="$(cfg_get evidence.root reports/qa-workflow)"
  local floor_dir="$ev_root/$mode/$scope"
  mkdir -p "$root/$floor_dir"
  local here; here="$(dirname "${BASH_SOURCE[0]}")"
  local depth_dir="$ev_root/$mode/$scope/test-depth"

  # Partial run: only the parts named in ONLY_PARTS (set by `ticket <ID> --only ...`).
  if [ -n "${ONLY_PARTS:-}" ]; then
    local parts_run=() part_details=() depth_only=""
    case ",$ONLY_PARTS," in *,mutation,*) depth_only="${depth_only:+$depth_only,}mutation" ;; esac
    case ",$ONLY_PARTS," in *,property,*) depth_only="${depth_only:+$depth_only,}property-based" ;; esac
    case ",$ONLY_PARTS," in *,fault,*) depth_only="${depth_only:+$depth_only,}fault-injection" ;; esac
    HARNESS_VERDICT=""; HARNESS_DETAIL=""; HARNESS_CONTROLS_FILE=""
    case ",$ONLY_PARTS," in *,floor,*)
      local fout frc; fout="$(bash -c "$cmd" 2>&1)"; frc=$?
      local fv; fv="$(verdict_from_rc "$frc")"
      { echo "harness floor — partial $mode $scope"; echo "generatedAt: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
        echo "commit: $(git rev-parse --short HEAD 2>/dev/null || echo unknown)"; echo "command: $cmd"
        echo "exitCode: $frc"; echo "verdict: $fv"; echo "----- output -----"; printf '%s\n' "$fout"
      } > "$root/$floor_dir/harness-floor.log"
      parts_run+=("$fv"); part_details+=("floor: $fv ($(printf '%s' "$fout" | tail -1 | cut -c1-200))")
      ;;
    esac
    if [ -n "$depth_only" ]; then
      echo "run-qa-workflow: partial run — test depth ($depth_only)..."
      local dout drc; dout="$(python3 "$here/run_test_depth.py" "$mode" "$scope" --out "$depth_dir" --only "$depth_only" 2>&1)"; drc=$?
      printf '%s\n' "$dout" | grep -v -e '^VERDICT=' -e '^DETAIL='
      local dv dd; dv="$(printf '%s\n' "$dout" | sed -n 's/^VERDICT=//p' | tail -1)"
      dd="$(printf '%s\n' "$dout" | sed -n 's/^DETAIL=//p' | tail -1)"
      [ -n "$dv" ] || { dv=BLOCKED; dd="run_test_depth.py exited $drc with no verdict"; }
      parts_run+=("$dv"); part_details+=("test depth: $dv ($dd)")
    fi
    if [ "${#parts_run[@]}" -gt 0 ]; then
      HARNESS_VERDICT="$(worst_of "${parts_run[@]}")"
      HARNESS_DETAIL="$(printf '%s; ' "${part_details[@]}")"; HARNESS_DETAIL="${HARNESS_DETAIL%; }"
    fi
    return 0
  fi

  local out; out="$(bash -c "$cmd" 2>&1)"; local rc=$?
  local floor_verdict; floor_verdict="$(verdict_from_rc "$rc")"
  local floor_detail; floor_detail="$(printf '%s' "$out" | tail -1 | cut -c1-200)"

  # The floor's full output is the evidence for its verdict: written next to this run's result.json,
  # every run, so evidencePath always names a file that exists and was produced by THIS run.
  HARNESS_EVIDENCE="$floor_dir/harness-floor.log"
  {
    echo "harness floor — $mode $scope"
    echo "generatedAt: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "commit: $(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
    echo "command: $cmd"
    echo "exitCode: $rc"
    echo "verdict: $floor_verdict"
    echo "----- output -----"
    printf '%s\n' "$out"
  } > "$root/$HARNESS_EVIDENCE"

  # TEST DEPTH — mutation, property-based and fault-injection testing (run_test_depth.py). The floor
  # above proves the process is intact; this proves the product's tests can tell right code from wrong
  # code. It lives here rather than in tools/gates/ because a mutation run takes minutes and every
  # tools/gates/check_*.py also runs on every commit. Its verdict folds into the harness stage, worst-of,
  # and its per-control records land in result.json as stages.harness.controls.
  echo "run-qa-workflow: harness floor $floor_verdict — running test depth (mutation, property-based, fault injection)..."
  local depth_out depth_rc
  depth_out="$(python3 "$here/run_test_depth.py" "$mode" "$scope" --out "$depth_dir" 2>&1)"; depth_rc=$?
  printf '%s\n' "$depth_out" | grep -v -e '^VERDICT=' -e '^DETAIL='
  local depth_verdict depth_detail
  depth_verdict="$(printf '%s\n' "$depth_out" | sed -n 's/^VERDICT=//p' | tail -1)"
  depth_detail="$(printf '%s\n' "$depth_out" | sed -n 's/^DETAIL=//p' | tail -1)"
  # No VERDICT line means the runner itself crashed — a could-not-run, never a pass.
  [ -n "$depth_verdict" ] || { depth_verdict=BLOCKED; depth_detail="run_test_depth.py exited $depth_rc with no verdict"; }
  HARNESS_CONTROLS_FILE="$root/$depth_dir/test-depth.json"
  [ -f "$HARNESS_CONTROLS_FILE" ] || HARNESS_CONTROLS_FILE=""

  HARNESS_VERDICT="$(worst_of "$floor_verdict" "$depth_verdict")"
  HARNESS_DETAIL="floor: $floor_verdict ($floor_detail); test depth: $depth_verdict ($depth_detail)"
}

# worst-of, same ordering every other rollup in this kit uses (FAIL > BLOCKED > PENDING > PASS,
# PENDING never appearing here since no stage-level input to this function is ever PENDING).
worst_of() {
  local best="PASS" best_rank=0 v rank
  for v in "$@"; do
    case "$v" in
      FAIL) rank=3 ;; BLOCKED) rank=2 ;; PASS) rank=0 ;; *) rank=3 ;;
    esac
    if [ "$rank" -ge "$best_rank" ]; then best="$v"; best_rank="$rank"; fi
  done
  echo "$best"
}

# The scripted (Playwright) engine — unchanged behaviour from before multi-engine support existed.
# Sets PW_VERDICT / PW_DETAIL; never touches E2E_* directly so run_e2e_stage can combine it with
# other engines' contributions.
run_playwright_engine() {
  local mode="$1" scope="$2"
  local e2e_path; e2e_path="$(cfg_get e2e.path .)"
  local here; here="$(dirname "${BASH_SOURCE[0]}")"
  local cmd
  if [ "$mode" = ticket ]; then
    # PRE-FLIGHT: IS THERE ANYTHING TO RUN? Opted into by declaring e2e.specDir — i.e. "this project's
    # ticket specs are named by ticket ID" (a project matching tickets via linkedTicket: data files,
    # contract §2's other route, leaves it unset and is unaffected). Without this, "no spec for the
    # ticket" was only noticed afterwards by scanning output, and a suite whose login/setup projects
    # run as dependencies still ran those, exited non-zero, printed no zero-tests phrase, and recorded
    # FAIL for a ticket of which no case ran. Missing spec = missing prerequisite = BLOCKED, decided
    # before a browser starts.
    if [ -n "$(cfg_get e2e.specDir)" ]; then
      local spec_out spec_rc
      spec_out="$(python3 "$here/check_ticket_spec.py" "$scope" 2>&1)"; spec_rc=$?
      if [ "$spec_rc" -ne 0 ]; then
        PW_VERDICT=BLOCKED
        local why; why="$(printf '%s\n' "$spec_out" | sed -n 's/^DETAIL=//p' | tail -1)"
        PW_DETAIL="spec check: ${why:-check_ticket_spec.py exited $spec_rc} — Playwright not run"
        echo "$spec_out" >&2
        return 0
      fi
    fi
    local template; template="$(cfg_get e2e.ticketCommand)"
    cmd="${template//\{ticketId\}/$scope}"
  else
    cmd="$(cfg_get e2e.regressionCommand)"
  fi
  if [ -z "$cmd" ]; then
    echo "run-qa-workflow: qa.config.yaml has no e2e.$([ "$mode" = ticket ] && echo ticketCommand || echo regressionCommand)." >&2
    exit 2
  fi
  # PER-CASE RESULTS (opt-in, ticket runs only: e2e.caseResults: true). The project's own reporter
  # writes results/<CASE-ID>.json + proof in contract §4's layout when these variables are set; the
  # verdict then comes from the cases themselves via the same aggregate-e2e-results.py the agent-driven
  # engine already uses, instead of from one exit code. Stale playwright-engine case files are cleared
  # first so a previous run can never vouch for this one; other engines' files are left alone.
  local case_results=false results_dir=""
  if [ "$mode" = ticket ] && [ "$(cfg_get e2e.caseResults false)" = true ]; then
    case_results=true
    results_dir="$root/$E2E_EVIDENCE/results"
    mkdir -p "$results_dir"
    # The acceptance-criteria join's inputs and outputs from an earlier run must not vouch for this one.
    rm -f "$root/$E2E_EVIDENCE/acceptance-criteria.json" "$root/$E2E_EVIDENCE/ac-coverage.json" "$root/$E2E_EVIDENCE/ac-coverage.md"
    RESULTS_DIR="$results_dir" python3 - <<'CLEAR'
import json, os, pathlib
for f in pathlib.Path(os.environ["RESULTS_DIR"]).glob("*.json"):
    try:
        if json.loads(f.read_text(encoding="utf-8")).get("engine") == "playwright":
            f.unlink()
    except (OSError, ValueError):
        pass
CLEAR
  fi

  local out rc
  if $case_results; then
    out="$(cd "$root/$e2e_path" && QA_CASE_RESULTS_DIR="$results_dir" QA_SCOPE="$scope" QA_REPO_ROOT="$root" bash -c "$cmd" 2>&1)"; rc=$?
  else
    out="$(cd "$root/$e2e_path" && bash -c "$cmd" 2>&1)"; rc=$?
  fi
  PW_VERDICT="$(verdict_from_rc "$rc")"

  # ZERO TESTS EXECUTED IS NEITHER A PASS NOR A FAIL — IT IS BLOCKED, and the runner's own exit code
  # cannot be trusted to say so either way. Validated against this project's real Playwright suite:
  # with no role credentials configured, its fallback project matches no test files. That specific
  # runner exits 1 in that case (so the naive mapping lands on FAIL, not the false PASS a different
  # runner version could produce — Playwright's own history includes both behaviours depending on
  # version/config). Neither FAIL nor PASS is correct: nothing was checked, so nothing failed and
  # nothing passed. The external reason (missing credentials, here) is exactly BLOCKED's definition.
  #
  # This is the same output-scanning idiom tools/qa/run-qa.sh already uses to catch a crashed gate
  # exiting nonzero and being mis-read as VIOLATED: a heuristic, stdlib/no-dependency, and named as a
  # heuristic rather than a guarantee. It overrides PASS or FAIL alike, and it cannot see every
  # runner's zero-tests phrasing — a project whose runner says something this list does not recognise
  # should make its `e2e.*Command` wrapper detect and surface that condition itself.
  case "$out" in
    *"No tests found"*|*"0 tests"*|*"Ran 0 tests"*|*"no tests ran"*|*"0 passed, 0 failed"*|*"0 examples, 0 failures"*)
      if [ "$PW_VERDICT" != BLOCKED ]; then
        out="$out
(run-qa-workflow: overriding $PW_VERDICT -> BLOCKED — the runner reported zero tests executed. A
zero-test run has verified nothing and must never be recorded as a pass OR a fail.)"
        PW_VERDICT=BLOCKED
      fi
      ;;
  esac

  PW_DETAIL="$(printf '%s' "$out" | tail -1 | cut -c1-200)"

  if $case_results; then
    local cases_file="$root/$E2E_EVIDENCE/.cases-playwright.json" agg_out agg_rc agg_verdict agg_detail
    agg_out="$(python3 "$here/aggregate-e2e-results.py" "$root/$E2E_EVIDENCE" playwright --emit-cases "$cases_file" 2>&1)"
    agg_rc=$?
    if [ "$agg_rc" -ne 0 ]; then
      echo "run-qa-workflow: aggregate-e2e-results.py could not aggregate the playwright engine:" >&2
      echo "$agg_out" >&2
      exit 2
    fi
    agg_verdict="$(printf '%s\n' "$agg_out" | sed -n 's/^VERDICT=//p')"
    agg_detail="$(printf '%s\n' "$agg_out" | sed -n 's/^DETAIL=//p')"
    E2E_CASE_FILES+=("$cases_file")
    # An engine that wrote NO case results never got going — a package manager refused to run, the
    # config failed to load, a browser was missing. "No case results found" is true but sends the
    # reader looking for a missing spec or reporter; the real cause is in the command's own output,
    # almost always its first line. Name it, so BLOCKED says why without anyone re-running anything.
    if ! grep -q '"id"' "$cases_file" 2>/dev/null; then
      local first_line
      first_line="$(printf '%s\n' "$out" | sed 's/\x1b\[[0-9;]*m//g' | sed -n '/[^[:space:]]/{p;q}' | cut -c1-160)"
      agg_detail="${agg_detail:-no case results}; the engine wrote no case results — runner exited $rc: ${first_line:-(no output)}"
    fi
    # The cases are authoritative about the cases; the exit code still speaks for everything else.
    # Every in-scope case passing while the runner exited non-zero means something OUTSIDE the
    # recorded cases failed (a setup project, a reporter, a worker) — not a pass, and not a defect in
    # the feature either: BLOCKED, with the exit code named so nobody has to rediscover it.
    case "${agg_verdict:-BLOCKED}" in
      FAIL)    PW_VERDICT=FAIL ;;
      BLOCKED) PW_VERDICT=BLOCKED ;;
      PASS)
        if [ "$rc" -eq 0 ]; then PW_VERDICT=PASS
        else PW_VERDICT=BLOCKED; agg_detail="$agg_detail; runner exited $rc outside any recorded case"; fi ;;
      *)       PW_VERDICT=BLOCKED ;;
    esac
    PW_DETAIL="${agg_detail:-aggregator produced no detail}"

    # ACCEPTANCE CRITERIA (opt-in: e2e.acceptanceCriteria: true). Judge the ticket against its criteria,
    # not just against whichever cases exist: every criterion needs a passing check WITH proof, and one
    # with no check (or a manual one) keeps the ticket from PASS. Worst-of with the case verdict, so a
    # failing case can never be hidden by the join, and the join can never lift a case FAIL.
    if [ "$mode" = ticket ] && [ "$(cfg_get e2e.acceptanceCriteria false)" = true ]; then
      local ac_out ac_verdict ac_detail
      ac_out="$(cd "$root" && python3 "$here/ac_coverage.py" "$scope" "$root/$E2E_EVIDENCE" 2>&1)"
      ac_verdict="$(printf '%s\n' "$ac_out" | sed -n 's/^VERDICT=//p' | tail -1)"
      ac_detail="$(printf '%s\n' "$ac_out" | sed -n 's/^DETAIL=//p' | tail -1)"
      [ -n "$ac_verdict" ] || { ac_verdict=BLOCKED; ac_detail="ac_coverage.py reached no verdict: $(printf '%s' "$ac_out" | tail -1 | cut -c1-160)"; }
      PW_VERDICT="$(worst_of "$PW_VERDICT" "$ac_verdict")"
      PW_DETAIL="acceptance criteria: $ac_detail (see ac-coverage.md); checks: $PW_DETAIL"
    fi
  fi
}

run_e2e_stage() {
  local mode="$1" scope="$2"
  local ev_root; ev_root="$(cfg_get evidence.root reports/qa-workflow)"
  E2E_EVIDENCE="$ev_root/$mode/$scope"
  local scope_dir="$root/$E2E_EVIDENCE"
  mkdir -p "$scope_dir/results"

  local engines; engines="$(cfg_get e2e.engines playwright)"
  local verdicts=() details=()
  E2E_CASE_FILES=()

  case ",$engines," in
    *,playwright,*)
      run_playwright_engine "$mode" "$scope"
      verdicts+=("$PW_VERDICT"); details+=("[playwright] $PW_DETAIL")
      ;;
  esac

  case ",$engines," in
    *,claude-in-chrome,*)
      # Agent-driven — never invoked here (there is nothing to shell out to; see
      # core/e2e-engine-contract.md §8). Only aggregate what a prior qa-browser-explore session
      # already wrote under $scope_dir/results/.
      # Deliberately NOT under results/ — aggregate-e2e-results.py scans results/*.json for genuine
      # case files, and pathlib's glob (unlike a shell glob) does not skip dotfiles, so a summary file
      # left inside that directory would be re-ingested as a bogus case on the next run.
      local cases_file="$scope_dir/.cases-claude-in-chrome.json"
      local agg_out agg_rc
      agg_out="$(python3 "$(dirname "${BASH_SOURCE[0]}")/aggregate-e2e-results.py" "$scope_dir" claude-in-chrome --emit-cases "$cases_file" 2>&1)"
      agg_rc=$?
      if [ "$agg_rc" -ne 0 ]; then
        echo "run-qa-workflow: aggregate-e2e-results.py could not aggregate the claude-in-chrome engine:" >&2
        echo "$agg_out" >&2
        exit 2
      fi
      local cic_verdict cic_detail
      cic_verdict="$(printf '%s\n' "$agg_out" | sed -n 's/^VERDICT=//p')"
      cic_detail="$(printf '%s\n' "$agg_out" | sed -n 's/^DETAIL=//p')"
      verdicts+=("${cic_verdict:-BLOCKED}"); details+=("[claude-in-chrome] ${cic_detail:-aggregator produced no verdict}")
      E2E_CASE_FILES+=("$cases_file")
      ;;
  esac

  if [ "${#verdicts[@]}" -eq 0 ]; then
    echo "run-qa-workflow: e2e.engines ('$engines') named no recognized engine — expected 'playwright' and/or 'claude-in-chrome'." >&2
    exit 2
  fi

  E2E_VERDICT="$(worst_of "${verdicts[@]:-}")"
  local IFS='; '; E2E_DETAIL="${details[*]:-}"; unset IFS
}

write_result() {
  local workflow="$1" scope="$2"
  local ev_root; ev_root="$(cfg_get evidence.root reports/qa-workflow)"
  local out_dir="$root/$ev_root/$workflow/$scope"
  mkdir -p "$out_dir"
  local out_path="$out_dir/result.json"
  local commit; commit="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"

  # E2E_CASE_FILES (set by run_e2e_stage) may hold zero or more paths to JSON arrays of case results,
  # one per agent-driven engine that ran. Newline-joined so write_result's python heredoc can merge
  # them into stages.e2e.cases without needing to parse a bash array through an env var.
  local case_files_joined=""
  if [ "${#E2E_CASE_FILES[@]}" -gt 0 ]; then
    case_files_joined="$(printf '%s\n' "${E2E_CASE_FILES[@]:-}")"
  fi

  WORKFLOW="$workflow" SCOPE_ID="$scope" COMMIT="$commit" \
  HARNESS_VERDICT="$HARNESS_VERDICT" HARNESS_EVIDENCE="$HARNESS_EVIDENCE" HARNESS_DETAIL="$HARNESS_DETAIL" \
  E2E_VERDICT="$E2E_VERDICT" E2E_EVIDENCE="$E2E_EVIDENCE" E2E_DETAIL="$E2E_DETAIL" \
  E2E_CASE_FILES="$case_files_joined" \
  HARNESS_CONTROLS_FILE="${HARNESS_CONTROLS_FILE:-}" \
  OUT_PATH="$out_path" \
  python3 - <<'PY'
import json, os, datetime
from pathlib import Path

def load_cases() -> list:
    merged = []
    for line in os.environ.get("E2E_CASE_FILES", "").splitlines():
        p = Path(line.strip())
        if not line.strip() or not p.is_file():
            continue
        try:
            merged.extend(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue
    return merged

def load_controls() -> list:
    p = Path(os.environ.get("HARNESS_CONTROLS_FILE", "") or "/nonexistent")
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []

def rollup(*verdicts):
    order = {"FAIL": 3, "BLOCKED": 2, "PENDING": 1, "PASS": 0}
    worst = max(verdicts, key=lambda v: order.get(v, 3))
    return worst

result = {
    "schemaVersion": "1.0",
    "workflow": os.environ["WORKFLOW"],
    "scope": {
        "id": os.environ["SCOPE_ID"],
        "ticketUrl": os.environ.get("TICKET_URL") or None,
        "prUrl": os.environ.get("PR_URL") or None,
    },
    "generatedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "commit": os.environ.get("COMMIT") or None,
    "stages": {
        "harness": {
            "verdict": os.environ["HARNESS_VERDICT"],
            "evidencePath": os.environ["HARNESS_EVIDENCE"],
            "detail": os.environ.get("HARNESS_DETAIL", ""),
            **({"controls": load_controls()} if load_controls() else {}),
        },
        "e2e": (lambda cases: {
            "verdict": os.environ["E2E_VERDICT"],
            "evidencePath": os.environ["E2E_EVIDENCE"],
            "detail": os.environ.get("E2E_DETAIL", ""),
            **({"cases": cases} if cases else {}),
        })(load_cases()),
        "qaVerification": {
            "verdict": "PENDING",
            "reviewer": None,
            "notes": None,
            "recordedAt": None,
        },
    },
    "finalResult": rollup(os.environ["HARNESS_VERDICT"], os.environ["E2E_VERDICT"], "PENDING"),
}

path = os.environ["OUT_PATH"]
with open(path, "w", encoding="utf-8") as f:
    json.dump(result, f, indent=2)
    f.write("\n")
print(f"result -> {path}")
print(f"finalResult: {result['finalResult']} (qaVerification still PENDING — run 'verify' to close it out)")
PY
  self_check
}

record_verification() {
  local path="$1" verdict="$2" reviewer="$3" notes="${4:-}"
  case "$verdict" in PASS|FAIL|BLOCKED) ;; *)
    echo "run-qa-workflow: verify verdict must be PASS, FAIL or BLOCKED — got '$verdict'." >&2
    exit 2 ;;
  esac
  if [ ! -f "$path" ]; then
    echo "run-qa-workflow: $path does not exist." >&2
    exit 2
  fi
  RESULT_PATH="$path" VERDICT="$verdict" REVIEWER="$reviewer" NOTES="$notes" python3 - <<'PY'
import json, os, datetime

def rollup(*verdicts):
    order = {"FAIL": 3, "BLOCKED": 2, "PENDING": 1, "PASS": 0}
    return max(verdicts, key=lambda v: order.get(v, 3))

path = os.environ["RESULT_PATH"]
with open(path, encoding="utf-8") as f:
    result = json.load(f)

result["stages"]["qaVerification"] = {
    "verdict": os.environ["VERDICT"],
    "reviewer": os.environ["REVIEWER"],
    "notes": os.environ.get("NOTES") or None,
    "recordedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
result["finalResult"] = rollup(
    result["stages"]["harness"]["verdict"],
    result["stages"]["e2e"]["verdict"],
    result["stages"]["qaVerification"]["verdict"],
)

with open(path, "w", encoding="utf-8") as f:
    json.dump(result, f, indent=2)
    f.write("\n")
print(f"result -> {path}")
print(f"finalResult: {result['finalResult']}")
if result["finalResult"] != "PASS":
    print("FLOOR NOT GREEN — see the record above.")
PY
  self_check
}

self_check() {
  # Every write runs the result-contract gate on itself, so a malformed record is caught the moment
  # it is produced rather than at the next unrelated CI run.
  #
  # The checker's exit code must reach THIS function's caller. Printing its output and unconditionally
  # `return 0`-ing afterwards means a caller reading this script's own exit code sees success even
  # when the record the script just wrote failed its own honesty check — a CI pipeline gating on this
  # script's exit status would show green while the evidence it just produced says red.
  local checker; checker="$(dirname "${BASH_SOURCE[0]}")/check_result_contract.py"
  [ -f "$checker" ] || return 0
  local out; local rc
  out="$(python3 "$checker" 2>&1)"; rc=$?
  echo "$out"
  if [ "$rc" -ne 0 ]; then
    echo "" >&2
    echo "run-qa-workflow: self-check FAILED (check_result_contract.py exit $rc) — the record just" >&2
    echo "                 written does not honestly reflect its own inputs. See output above." >&2
    return 1
  fi
  return 0
}

# PARTIAL RUN — `ticket <ID> --only floor,mutation,property,fault,ac`. A quick check of some parts:
# - its evidence goes under <evidence.root>/partial/ticket/<ID>/, never next to the full run's;
# - it writes partial.md / partial.json, NEVER result.json, so it can never be taken for the ticket's
#   verdict or be signed off with `qa verify`;
# - parts not named are listed as NOT RUN — never counted as a pass.
run_partial() {
  local ticket="$1" list="$2" p parts=()
  local IFS=','; read -r -a parts <<< "$list"; unset IFS
  [ "${#parts[@]}" -gt 0 ] || { echo "usage: qa ticket <ID> --only floor,mutation,property,fault,ac" >&2; return 2; }
  for p in "${parts[@]}"; do
    case "$p" in floor|mutation|property|fault|ac) ;; *)
      echo "run-qa-workflow: unknown part '$p' — choose from floor, mutation, property, fault, ac (comma-separated, no spaces)." >&2
      return 2 ;;
    esac
  done
  ONLY_PARTS="$list"
  PARTIAL_EV_ROOT="$(cfg_get evidence.root reports/qa-workflow)/partial"
  local verdicts=() lines=()
  HARNESS_VERDICT=""
  case ",$list," in *,floor,*|*,mutation,*|*,property,*|*,fault,*)
    run_harness_stage ticket "$ticket"
    [ -n "$HARNESS_VERDICT" ] && { verdicts+=("$HARNESS_VERDICT"); lines+=("- harness: **$HARNESS_VERDICT** — $HARNESS_DETAIL"); } ;;
  esac
  case ",$list," in *,ac,*)
    run_e2e_stage ticket "$ticket"
    verdicts+=("$E2E_VERDICT"); lines+=("- acceptance checks: **$E2E_VERDICT** — $E2E_DETAIL") ;;
  esac
  local all=(floor mutation property fault ac) notrun=()
  for p in "${all[@]}"; do case ",$list," in *,"$p",*) ;; *) notrun+=("$p") ;; esac; done
  local overall; overall="$(worst_of "${verdicts[@]}")"
  local dir="$root/$PARTIAL_EV_ROOT/ticket/$ticket"; mkdir -p "$dir"
  {
    echo "# Partial check — $ticket (${list})"
    echo
    echo "NOT the ticket verdict. Run \`qa ticket $ticket\` (no --only) for the official result."
    echo
    echo "generatedAt: $(date -u +%Y-%m-%dT%H:%M:%SZ) · commit: $(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
    echo
    echo "Parts run: **$overall**"
    printf '%s\n' "${lines[@]}"
    [ "${#notrun[@]}" -gt 0 ] && echo "- NOT RUN (not a pass): $(IFS=,; echo "${notrun[*]}")"
  } > "$dir/partial.md"
  PARTS="$list" OVERALL="$overall" NOTRUN="$(IFS=,; echo "${notrun[*]:-}")" TICKET="$ticket" OUT="$dir/partial.json" \
  python3 -c 'import json,os; json.dump({"ticket":os.environ["TICKET"],"partial":True,"partsRun":os.environ["PARTS"].split(","),"notRun":[x for x in os.environ["NOTRUN"].split(",") if x],"verdictOfPartsRun":os.environ["OVERALL"],"note":"not the ticket verdict; run qa ticket without --only"},open(os.environ["OUT"],"w",encoding="utf-8"),indent=2)'
  echo
  cat "$dir/partial.md"
  echo
  echo "run-qa-workflow: partial check written to ${dir#$root/}/partial.md"
  case "$overall" in PASS) return 0 ;; FAIL) return 1 ;; *) return 2 ;; esac
}

mode="${1:-}"
case "$mode" in
  ticket)
    ticket="${2:-}"
    [ -n "$ticket" ] || { echo "usage: run-qa-workflow.sh ticket <TICKET-ID> [--only floor,mutation,property,fault,ac]" >&2; exit 2; }
    if [ "${3:-}" = --only ]; then
      run_partial "$ticket" "${4:-}"
      exit $?
    fi
    run_harness_stage ticket "$ticket"
    run_e2e_stage ticket "$ticket"
    write_result ticket "$ticket" || exit 1
    ;;
  regression)
    scope="${2:-full}"
    run_harness_stage regression "$scope"
    run_e2e_stage regression "$scope"
    write_result regression "$scope" || exit 1
    ;;
  verify)
    result_path="${2:-}"; verdict="${3:-}"; reviewer="${4:-}"; notes="${5:-}"
    [ -n "$result_path" ] && [ -n "$verdict" ] && [ -n "$reviewer" ] || {
      echo "usage: run-qa-workflow.sh verify <result.json> <PASS|FAIL|BLOCKED> <reviewer> [notes]" >&2
      exit 2
    }
    record_verification "$result_path" "$verdict" "$reviewer" "$notes" || exit 1
    ;;
  *)
    echo "usage: run-qa-workflow.sh ticket <TICKET-ID> | regression [scope-id] | verify <result.json> <verdict> <reviewer> [notes]" >&2
    exit 2
    ;;
esac
