import { existsSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { defineConfig, devices } from '@playwright/test'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const repoRoot = path.join(__dirname, '..')
/** FastAPI lives under `backend/app`; uvicorn must run with this as cwd so `import app` resolves without an editable install. */
const backendRoot = path.join(repoRoot, 'backend')

const e2eApiPort = process.env.PW_API_PORT ?? '8000'
const e2eVitePort = process.env.PW_VITE_PORT ?? '5173'
const baseURL = `http://127.0.0.1:${e2eVitePort}`
const apiHealthURL = `http://127.0.0.1:${e2eApiPort}/api/health`

/**
 * Determine the command string used to start the API web server with uvicorn.
 *
 * If `PW_API_SERVER_COMMAND` is set it is returned unchanged. Otherwise, prefers
 * the Python interpreter from a repository virtualenv at `<repoRoot>/.venv/...`
 * if present, falling back to `python` on PATH. The resulting command runs
 * `app.api.app:app` on `127.0.0.1:${e2eApiPort}`.
 *
 * @returns The shell command that starts the API server with uvicorn bound to 127.0.0.1 on the configured API port
 */
function resolveApiServerCommand(): string {
  if (process.env.PW_API_SERVER_COMMAND) {
    return process.env.PW_API_SERVER_COMMAND
  }
  const candidatePythonPaths = [
    path.join(repoRoot, '.venv', 'bin', 'python'),
    path.join(repoRoot, '.venv', 'Scripts', 'python.exe'),
  ]
  const venvPython = candidatePythonPaths.find((candidate) =>
    existsSync(candidate),
  )
  const pythonCommand = venvPython
    ? `"${venvPython}"`
    : 'python'
  return `${pythonCommand} -m uvicorn app.api.app:app --host 127.0.0.1 --port ${e2eApiPort}`
}

const apiServerCommand = resolveApiServerCommand()

const e2eDatabasePath = path.join(backendRoot, 'e2e-playwright.db')

/** Env for the API webServer during Playwright runs (see backend/app/e2e_support.py). */
const e2eApiEnv: Record<string, string> = {
  VELA_E2E: '1',
  VELA_E2E_ALLOW_DB_RESET: '1',
  // Empty on purpose: keeps load_dotenv from filling in the local .env key,
  // so Clerk stays disabled and E2E never loads the real Clerk script.
  VELA_CLERK_PUBLISHABLE_KEY: '',
  VELA_DISABLE_RATE_LIMIT: '1',
  VELA_ALLOWED_ORIGINS: `http://127.0.0.1:${e2eVitePort}`,
  VELA_FAKE_ORCHESTRATOR: '1',
  VELA_DATABASE_URL: `sqlite+aiosqlite:///${e2eDatabasePath.replace(/\\/g, '/')}`,
  VELA_AUTH_SECRET: 'e2e-test-secret-do-not-use-in-prod',
  VELA_TOKEN_ENCRYPTION_KEY: 'DIBwkE2Pl2PjYfjld4BnLmx3bzzG3AaMBObQEQ6nZHs=',
  VELA_PUBLIC_ROUTE_DOMAIN: 'apps.e2e.test',
  VELA_PUBLIC_URL_SCHEME: 'https',
  VELA_TRAFFIC_ROUTER: 'noop',
  VELA_OBJECT_STORAGE: 'memory',
}

/** Shell env restricted to defined values so `env:` stays `Record<string, string>`. */
function inheritedEnv(): Record<string, string> {
  const env: Record<string, string> = {}
  for (const [key, value] of Object.entries(process.env)) {
    if (value !== undefined) {
      env[key] = value
    }
  }
  return env
}

export default defineConfig({
  testDir: './e2e',
  globalSetup: './e2e/global-setup.ts',
  fullyParallel: false,
  workers: 1,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 0,
  reporter: [['html', { open: 'never' }], ['line']],
  use: {
    baseURL,
    trace: 'on-first-retry',
    screenshot: 'only-on-failure',
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
    },
  ],
  // Never reuse a running dev server: it lacks e2eApiEnv (E2E DB, Clerk disabled),
  // and the default ports match the dev ports. Free 8000/5173 before running.
  webServer: [
    {
      command: apiServerCommand,
      cwd: backendRoot,
      url: apiHealthURL,
      reuseExistingServer: false,
      timeout: 120_000,
      env: {
        ...inheritedEnv(),
        ...e2eApiEnv,
      },
    },
    {
      command: `npx vite --host 127.0.0.1 --port ${e2eVitePort}`,
      url: baseURL,
      reuseExistingServer: false,
      timeout: 120_000,
      env: {
        ...inheritedEnv(),
        VITE_DEV_PROXY_TARGET: `http://127.0.0.1:${e2eApiPort}`,
        VITE_API_BASE_URL: baseURL,
      },
    },
  ],
})
