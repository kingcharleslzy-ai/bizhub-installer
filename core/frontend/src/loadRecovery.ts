// Self-healing for a page that failed to load its code: an unattended screen
// (the Marvis wall display) opens the app every morning, sometimes before its
// network is up or right after a release has replaced the hashed chunks. A
// failed dynamic import is transient; reload a few times before asking a human.

const ATTEMPTS_KEY = 'bizhub.frontend.load-recovery-attempts'
const LAST_PATH_KEY = 'bizhub.frontend.last-error-path'
const RELOAD_DELAYS_MS = [2000, 5000, 15000]

export const ERROR_PAGE_RETRY_SECONDS = 60

const MODULE_LOAD_FAILURE_PATTERNS = [
  /dynamically imported module/i,
  /importing a module script failed/i,
  /unable to preload css/i,
  /loading (?:css )?chunk/i,
]

function readStorage(key: string): string | null {
  try {
    return window.sessionStorage.getItem(key)
  } catch {
    return null
  }
}

function writeStorage(key: string, value: string | null) {
  try {
    if (value === null) window.sessionStorage.removeItem(key)
    else window.sessionStorage.setItem(key, value)
  } catch {
    // Storage may be unavailable in private or restricted contexts.
  }
}

export function isModuleLoadFailure(error: unknown): boolean {
  const message = error instanceof Error ? `${error.name}: ${error.message}` : String(error ?? '')
  return MODULE_LOAD_FAILURE_PATTERNS.some((pattern) => pattern.test(message))
}

export function rememberFailedPath() {
  writeStorage(LAST_PATH_KEY, `${window.location.pathname}${window.location.search}`)
}

export function failedPathForRetry(): string | null {
  return readStorage(LAST_PATH_KEY)
}

export function clearLoadRecoveryAttempts() {
  writeStorage(ATTEMPTS_KEY, null)
}

/** Reload the current URL with backoff when the failure is a missing/unreachable chunk. */
export function scheduleAutomaticReload(error: unknown): boolean {
  if (!isModuleLoadFailure(error)) return false
  const attempts = Number(readStorage(ATTEMPTS_KEY) || 0)
  if (!Number.isFinite(attempts) || attempts >= RELOAD_DELAYS_MS.length) return false
  writeStorage(ATTEMPTS_KEY, String(attempts + 1))
  rememberFailedPath()
  window.setTimeout(() => window.location.reload(), RELOAD_DELAYS_MS[attempts])
  return true
}
