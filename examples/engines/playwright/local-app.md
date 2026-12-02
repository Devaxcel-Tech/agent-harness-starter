# Running Playwright against the developer's local build

Mutation and property tests run on the local checkout at code completion. Fault injection and the
acceptance-criteria checks can too: add a `webServer` to `playwright.config.ts` that builds and serves
the app only when `LOCAL_APP=1`.

```ts
const localAppPort = Number(process.env.LOCAL_APP_PORT) || 3000; // an origin your backend's CORS allows
const localAppServer = process.env.LOCAL_APP === '1' ? { webServer: {
  // A production build + preview starts far faster per page than a dev server on first load.
  command: 'npx vite build --outDir .qa-local-build && ' +
           `npx vite preview --outDir .qa-local-build --port ${localAppPort} --strictPort`,
  cwd: '..', url: `http://localhost:${localAppPort}`, reuseExistingServer: false, timeout: 600_000,
  stdout: 'ignore' as const, stderr: 'pipe' as const } } : {};

export default defineConfig({
  ...localAppServer,
  use: {
    baseURL: process.env.PLAYWRIGHT_BASE_URL,
    // PW_PROOF=1 (set by run-ac.mjs) keeps a screenshot and video of every case, not only failures.
    screenshot: process.env.PW_PROOF === '1' ? 'on' : 'only-on-failure',
    video: process.env.PW_PROOF === '1' ? 'on' : 'retain-on-failure',
  },
});
```

- Keep the local site's saved logins apart from the shared QA site's: read the storage-state folder
  from `PW_AUTH_DIR` (default `.auth`) and set `PW_AUTH_DIR=.auth-local` for local runs.
- Git-ignore `.qa-local-build/` and `.auth-local/`.
- Per-case results come from the kit's reporter. Reference it from the kit rather than copying it —
  `qa` exports `QA_HOME`, and the reporter is active only inside a harness run:
  ```ts
  reporter: [['list'], ...(process.env.QA_CASE_RESULTS_DIR && process.env.QA_HOME
    ? [[`${process.env.QA_HOME}/examples/engines/playwright/qa-case-reporter.ts`] as [string]] : [])],
  ```
- Do not pass `--reporter` on the command line in a harness run: it replaces every configured
  reporter, including `qa-case-reporter.ts`, and no case results get written.
- A failed build or a busy port is BLOCKED, never a pass.
