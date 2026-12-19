/** Keep login return targets inside the management app; normal route guards still apply. */
export function safeLoginReturnPath(value: unknown): string | null {
  if (typeof value !== 'string' || !value.startsWith('/') || value.startsWith('//')
    || /[\\\u0000-\u0020]/.test(value)) return null
  try {
    const target = new URL(value, 'https://bizhub.invalid')
    if (target.origin !== 'https://bizhub.invalid' || target.pathname === '/login'
      || target.pathname.startsWith('/login/')) return null
    return target.pathname + target.search + target.hash
  } catch {
    return null
  }
}

export function loginUrlForCurrentPage(): string {
  const base = import.meta.env.BASE_URL.replace(/\/$/, '')
  const path = window.location.pathname.startsWith(`${base}/`)
    ? window.location.pathname.slice(base.length) : '/'
  const target = path === '/login'
    ? safeLoginReturnPath(new URLSearchParams(window.location.search).get('returnTo'))
    : safeLoginReturnPath(path + window.location.search + window.location.hash)
  return `${base}/login${target ? `?returnTo=${encodeURIComponent(target)}` : ''}`
}

// 网关只传本地后台路径。登录后必须整页跳出客户端路由。
export function deskReturnPath(value: unknown): string | null {
  return typeof value === 'string' && /^\/desk(?:\/[a-zA-Z0-9_-]+)*\/?$/.test(value) ? value : null
}

// 外层备份网关禁止 /app 带查询串。只从浏览器片段取回跳目标，仍按同一份后台路径校验。
export function deskLoginReturn(hash: string): string | null {
  const prefix = '#redirect='
  return hash.startsWith(prefix) ? deskReturnPath(hash.slice(prefix.length)) : null
}
