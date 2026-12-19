// 唯一总管窗口的薄接口：会话、在办走现有 api 实例（同一套登录与 401 处理），
// 流式问答走官方 AG-UI 客户端（@ag-ui/client 的 HttpAgent，与后端 ag-ui-protocol 同源），不手写流解析。
// 声明的例外：对话本来就要实时，不走统一读缓存。
import type { HttpAgent } from '@ag-ui/client'
import api from './index'
import { resolveApiBase } from './base'
import { authHeaders } from '../stores/auth'

const apiBase = resolveApiBase()

export type BotSessionMessage = { id?: string | null; role: string; content: string; created_at?: number | string | null }
export type BotSession = { session_id: string; messages: BotSessionMessage[]; run_count: number }
export type BotRun = { run_id: string; status: string; input: string; content: string; created_at?: number | string | null }

export async function getBotCatalog(): Promise<{ chinese_reasoning: boolean }> {
  const response = await api.get('/api/bots/catalog')
  return response.data
}

export async function getBotSession(): Promise<BotSession> {
  const response = await api.get('/api/bots/session')
  return response.data
}

export async function resetBotSession(): Promise<void> {
  await api.post('/api/bots/session/reset')
}

export async function getBotRuns(limit = 20): Promise<{ runs: BotRun[] }> {
  const response = await api.get('/api/bots/runs', { params: { limit } })
  return response.data
}

// 官方客户端按需加载（第一次问总管时才下载），不压首屏。带上登录小饼干和防伪头，和其他接口一样认人。
export async function createSupervisorAgent(): Promise<HttpAgent> {
  const { HttpAgent } = await import('@ag-ui/client')
  return new HttpAgent({
    url: `${apiBase}/api/bots/agui`,
    fetch: (url, init) => fetch(url, {
      ...init,
      credentials: 'include',
      headers: { ...(init.headers as Record<string, string> | undefined), ...authHeaders() },
    }),
  })
}

async function downloadAuthenticatedBlob(path: string, fallbackFilename: string): Promise<void> {
  const response = await fetch(`${apiBase}${path}`, {
    method: 'GET',
    credentials: 'include',
    headers: authHeaders(),
  })
  if (!response.ok) {
    let detail = `导出失败（${response.status}）`
    try {
      const payload = await response.json()
      if (typeof payload?.detail === 'string' && payload.detail.trim()) detail = payload.detail.trim()
    } catch {
      // 非 JSON 响应沿用默认提示。
    }
    throw new Error(detail)
  }
  const blob = await response.blob()
  const objectUrl = URL.createObjectURL(blob)
  try {
    const link = document.createElement('a')
    link.href = objectUrl
    link.download = fallbackFilename
    document.body.appendChild(link)
    link.click()
    link.remove()
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000)
  }
}

export async function downloadWorkbuddyPluginZip(): Promise<void> {
  await downloadAuthenticatedBlob('/api/bots/workbuddy-plugin.zip', 'bizhub-workbuddy-plugin.zip')
}

export async function downloadSupportBundleJson(): Promise<void> {
  await downloadAuthenticatedBlob('/api/bots/support-bundle.json', 'bizhub-support-bundle.json')
}
