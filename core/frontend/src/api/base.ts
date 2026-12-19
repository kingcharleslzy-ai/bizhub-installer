export function resolveApiBase(): string {
  const explicitApiBase = (import.meta.env.VITE_API_URL || '').trim()

  if (import.meta.env.DEV) {
    return import.meta.env.VITE_DEV_PROXY_TARGET ? '' : explicitApiBase
  }

  // Production static pages must use same-origin /api via reverse proxy.
  return ''
}
