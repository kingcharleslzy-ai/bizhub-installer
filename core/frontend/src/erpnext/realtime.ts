import { computed, onScopeDispose, ref, watch, type Ref } from 'vue'
import { io, type Socket } from 'socket.io-client'
import { realtimeSite } from '@/stores/auth'

type Listener = (types: ReadonlySet<string>) => void
const rooms = new Map<string, Set<Listener>>()
const connected = ref(false)
let socket: Socket | undefined
let pending = new Set<string>()
let timer: ReturnType<typeof setTimeout> | undefined

function close() {
  clearTimeout(timer)
  timer = undefined
  pending.clear()
  socket?.removeAllListeners()
  socket?.disconnect()
  socket = undefined
  connected.value = false
}

function open() {
  const site = realtimeSite.value
  if (socket || !rooms.size || !site) return
  const current = io(window.location.origin + '/' + encodeURIComponent(site), {
    transports: ['websocket'], withCredentials: true,
  })
  socket = current
  function invalidate(doctype: string) {
    if (!rooms.has(doctype)) return
    pending.add(doctype)
    if (timer !== undefined) return
    timer = setTimeout(() => {
      timer = undefined
      const changes = pending
      pending = new Set()
      const listeners = new Set([...changes].flatMap(type => [...(rooms.get(type) || [])]))
      for (const notify of listeners) notify(changes)
    }, 750)
  }
  let reconnecting = false
  current.on('connect', () => {
    for (const type of rooms.keys()) {
      current.emit('doctype_subscribe', type)
      // 断线期间的通知不会补发，重连后沿用同一批次对每个监听者只刷新一次。
      if (reconnecting) invalidate(type)
    }
    reconnecting = false
    connected.value = true
  })
  current.on('disconnect', () => { connected.value = false; reconnecting = true })
  current.on('list_update', ({ doctype }: { doctype: string }) => invalidate(doctype))
}

watch(realtimeSite, () => { close(); open() }, { flush: 'sync' })

export function useDocumentUpdates(types: string[], enabled: Ref<boolean>, notify: Listener) {
  const stop = watch(enabled, (active, _, cleanup) => {
    if (!active) return
    for (const type of types) {
      if (!rooms.has(type)) {
        rooms.set(type, new Set())
        if (socket?.connected) socket.emit('doctype_subscribe', type)
      }
      rooms.get(type)!.add(notify)
    }
    open()
    cleanup(() => {
      for (const type of types) {
        const listeners = rooms.get(type)
        listeners?.delete(notify)
        if (!listeners?.size) {
          rooms.delete(type)
          if (socket?.connected) socket.emit('doctype_unsubscribe', type)
        }
      }
      if (!rooms.size) close()
    })
  }, { immediate: true })
  onScopeDispose(stop)
  return computed(() => enabled.value && connected.value)
}
