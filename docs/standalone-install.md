# Run the QA harness standalone (one install, any project)

The kit lives in its own folder. A project needs only its own `qa.config.yaml` and its own tests —
no harness script is copied into the project's codebase.

## Install once (Windows)

1. Needs: Git for Windows (Git Bash), Python 3, and whatever the project itself tests with (Node etc.).
2. Clone this repository anywhere, e.g. `C:\tools\agent-harness-starter`.
3. Add that folder to PATH (new terminals pick it up):
   ```
   setx PATH "%PATH%;C:\tools\agent-harness-starter"
   ```
4. Check: open a new cmd window and run `qa selftest` — every case should behave as specified.

`qa.cmd` runs the `qa` launcher under Git Bash, so the same commands work in cmd and PowerShell.
On macOS/Linux add the folder to PATH and run `qa` directly.

## Use in a project

```
cd D:\work\my-project
qa where          shows the kit folder and the project it will judge
qa init           creates qa.config.yaml from the example — fill it in
qa check          validates the config
qa ticket ABC-123
qa ticket ABC-123 --only floor,property     quick partial check (never the ticket verdict)
```

The project is the git root of the folder you run `qa` in. Evidence is written inside the project,
under `evidence.root` (default `reports/qa-workflow`).

## What stays where

| In the kit (this repo) | In the project |
|---|---|
| `qa`, `qa.cmd`, `tools/qa-workflow/*`, `tools/gates/harness.py` | `qa.config.yaml` |
| Playwright reporter and `run-ac.mjs` (`examples/engines/playwright/`) | its tests, acceptance-criteria files, Playwright config |
| | `qa-lint-baseline.json` (if the lint ratchet is used), `reports/` |

`qa` exports two variables that config commands may use:

- `QA_HOME` — the kit folder, e.g. `python3 "$QA_HOME/tools/qa-workflow/lint_ratchet.py" -- .`
- `QA_PROJECT_ROOT` — the project root; every kit script judges this tree.

A project that already vendored the scripts (`tools/qa-workflow/` inside the project) keeps working
unchanged; with `QA_PROJECT_ROOT` unset the scripts judge the tree they live in, as before.
