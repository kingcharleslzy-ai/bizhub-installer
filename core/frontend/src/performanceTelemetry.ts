import type { Router, RouteLocationNormalizedLoaded } from 'vue-router'
import { resolveApiBase } from './api/base'
import { authHeaders, isAuthenticated, isEntryOnlyAccount } from './stores/auth'

const DEFAULT_SAMPLE_RATE = 0.15
const REPORT_DELAY_MS = 6500

type MetricState = {
  lcp: number
  longTaskCount: number
  longTaskTotalMs: number
}

const metricState: MetricState = {
  lcp: 0,
  longTaskCount: 0,
  longTaskTotalMs: 0,
}

function numberEnv(value: unknown, fallback: number): number {
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : fallback
}

function rounded(value: unknown): number {
  const parsed = Number(value || 0)
  return Number.isFinite(parsed) ? Math.round(parsed) : 0
}

function installObservers() {
  try {
    new PerformanceObserver((list) => {
      const entries = list.getEntries()
      const latest = entries[entries.length - 1]
      if (latest) metricState.lcp = latest.startTime
    }).observe({ type: 'largest-contentful-paint', buffered: true })
  } catch {
    // Older browsers simply skip LCP telemetry.
  }

  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        metricState.longTaskCount += 1
        metricState.longTaskTotalMs += entry.duration
      }
    }).observe({ type: 'longtask', buffered: true })
  } catch {
    // Long task support is Chromium-only.
  }
}

function sameOriginResources(): PerformanceResourceTiming[] {
  const origin = window.location.origin
  return performance
    .getEntriesByType('resource')
    .filter((entry): entry is PerformanceResourceTiming =>
      'transferSize' in entry && entry.name.startsWith(origin),
    )
}

function compactResourcePath(url: string): string {
  try {
    const parsed = new URL(url)
    return parsed.pathname
  } catch {
    return ''
  }
}

function buildPayload(route: RouteLocationNormalizedLoaded) {
  const nav = performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming | undefined
  const paints = Object.fromEntries(
    performance.getEntriesByType('paint').map((entry) => [entry.name, entry.startTime]),
  )
  const resources = sameOriginResources()
  const apiResources = resources.filter((entry) => entry.name.includes('/api/'))
  const scriptResources = resources.filter((entry) => entry.initiatorType === 'script')
  const styleResources = resources.filter((entry) => entry.initiatorType === 'link')
  const slowApi = [...apiResources]
    .sort((left, right) => right.duration - left.duration)
    .slice(0, 5)
    .map((entry) => ({
      path: compactResourcePath(entry.name),
      duration_ms: rounded(entry.duration),
      transfer_kb: rounded((entry.transferSize || entry.encodedBodySize || 0) / 1024),
    }))

  return {
    route: route.path,
    route_name: String(route.name || ''),
    navigation: nav
      ? {
          response_start_ms: rounded(nav.responseStart),
          dom_content_loaded_ms: rounded(nav.domContentLoadedEventEnd),
          load_event_ms: rounded(nav.loadEventEnd),
          transfer_kb: rounded((nav.transferSize || nav.encodedBodySize || 0) / 1024),
        }
      : {},
    paint: {
      fcp_ms: rounded(paints['first-contentful-paint']),
      lcp_ms: rounded(metricState.lcp),
    },
    resources: {
      total_count: resources.length,
      api_count: apiResources.length,
      script_kb: rounded(scriptResources.reduce((sum, entry) => sum + (entry.transferSize || entry.encodedBodySize || 0), 0) / 1024),
      style_kb: rounded(styleResources.reduce((sum, entry) => sum + (entry.transferSize || entry.encodedBodySize || 0), 0) / 1024),
      same_origin_transfer_kb: rounded(resources.reduce((sum, entry) => sum + (entry.transferSize || entry.encodedBodySize || 0), 0) / 1024),
      slow_api: slowApi,
    },
    main_thread: {
      long_task_count: metricState.longTaskCount,
      long_task_total_ms: rounded(metricState.longTaskTotalMs),
    },
    viewport: {
      width: window.innerWidth,
      height: window.innerHeight,
      device_pixel_ratio: window.devicePixelRatio,
    },
    sampled_at: new Date().toISOString(),
  }
}

function sendPayload(route: RouteLocationNormalizedLoaded) {
  // 后端要求 ERPNext 会话发的上报都带防伪令牌；还没拿到令牌（启动读口没回来）就不报。上报只记日志，只读账号（大屏电视）也收。
  // 录单专用账号只开录入接口，其余一律 403，不报。
  if (!isAuthenticated() || isEntryOnlyAccount() || !window.csrf_token) return
  void fetch(`${resolveApiBase()}/api/ops/client-performance`, {
    method: 'POST',
    credentials: 'include',
    headers: {
      'Content-Type': 'application/json',
      ...authHeaders(),
    },
    body: JSON.stringify(buildPayload(route)),
    keepalive: true,
  }).catch(() => undefined)
}

export function setupPerformanceTelemetry(router: Router) {
  if (import.meta.env.DEV) return
  const sampleRate = numberEnv(import.meta.env.VITE_PERFORMANCE_SAMPLE_RATE, DEFAULT_SAMPLE_RATE)
  if (sampleRate <= 0 || Math.random() > sampleRate) return

  installObservers()
  let timer: number | null = null
  const schedule = (route: RouteLocationNormalizedLoaded) => {
    if (timer !== null) window.clearTimeout(timer)
    timer = window.setTimeout(() => {
      timer = null
      sendPayload(route)
    }, REPORT_DELAY_MS)
  }

  router.afterEach((to) => schedule(to))
  router.isReady().then(() => schedule(router.currentRoute.value))
  window.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') sendPayload(router.currentRoute.value)
  })
}
