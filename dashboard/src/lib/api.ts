// Client for biohive_api (see biohive_api/server.py). Message payloads use the generated contract types;
// the read-model shapes below mirror Runner.snapshot() and Runner.layout().
import { useEffect, useRef, useState } from 'react'
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query'
import type { DecisionRecord, EventName, TaskState, WorkerStatus, AgentMode, Priority } from '@/types/contract'

// Not carried by any message, so not in the generated contract (biohive_contracts.enums.OrderStatus).
export type OrderStatus =
  | 'RECEIVED' | 'VALIDATED' | 'RESERVED' | 'PLANNED' | 'PICKING' | 'PARTIALLY_PICKED' | 'CONSOLIDATING'
  | 'PACKING' | 'READY_FOR_DISPATCH' | 'DISPATCHED' | 'CANCELLED' | 'FAILED'

export type SystemInfo = {
  sim_time: number
  speed: number
  paused: boolean
  seed: number
  controller: string
  ledger_available: boolean
  coordinator_alive: boolean
  coordinator_mode: AgentMode
  bus_loss: number
  bus_delay_s: number
  arrivals_per_min: number
  invariant_violations: number
  contract_errors: number
  error: string | null
  partitions: string[]
}

export type WorkerView = {
  id: string
  type: 'HUMAN' | 'AMR'
  home_zone: string
  zone: string
  node: string
  x: number
  y: number
  status: WorkerStatus
  phase: string
  task_id: string | null
  battery: number | null
  alive: boolean
  halted: string | null
  distance_m: number
}

export type ZoneView = {
  zone: string
  alive: boolean
  mode: AgentMode
  load_now: number
  load_60: number
  waiting: number
  open_ads: number
  loans_out: number
  custody: string[]
  signals: number
  congested: string[]
  field: Record<string, number>
}

export type TaskRow = {
  task_id: string
  order_id: string
  task_type: string
  state: TaskState
  priority: Priority
  owner_zone: string
  graph_node: string
  sku: string | null
  quantity: number | null
  remaining_qty: number | null
  assigned_worker: string | null
  lease_expires_sim: number | null
  reassign_count: number
  hops: number
  batch_id: string | null
  updated_sim: number
}

export type OrderRow = {
  order_id: string
  priority: Priority
  status: OrderStatus
  arrival_sim: number
  due_sim: number | null
  ready_sim: number | null
  reason: string | null
}

export type StopRow = { stop_key: string; scope: string; target: string | null; reason: string; [k: string]: unknown }

export type Snapshot = {
  system: SystemInfo
  workers: WorkerView[]
  zones: ZoneView[]
  aisles: Record<string, { occupancy: number; blocked: boolean; forced: boolean }>
  tasks: TaskRow[]
  orders: OrderRow[]
  order_counts: Record<string, number>
  stops: StopRow[]
}

export type Layout = {
  locations: { location_id: string; zone_id: string; type: string; x: number; y: number; capacity: number }[]
  edges: { from_node: string; to_node: string; distance_m: number; narrow: number }[]
  zones: { zone_id: string; name: string; neighbor_zones: string }[]
  products: { sku: string; name: string; available: number }[]
  slots: { location_id: string; sku: string; aisle: string }[]
}

export type FeedItem = {
  t: number
  topic: string
  event: EventName
  sender: string
  message_id: string
  correlation_id: string | null
  dropped: boolean
  payload: Record<string, unknown>
}

export type Decision = DecisionRecord & { outcome?: unknown }

export type TaskDetail = {
  task: Record<string, unknown>
  history: { from_state: string | null; to_state: string; actor: string; reason: string | null; sim_time: number }[]
  decisions: Decision[]
}

export class ApiError extends Error {
  status: number
  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

/** Fired when the API says the session is gone, so the app shows the sign-in screen again. */
export const SIGNED_OUT = 'biohive:signed-out'


async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    ...init,
    headers: init?.body ? { 'content-type': 'application/json' } : undefined,
  })
  if (!res.ok) {
    let detail = res.statusText
    try {
      const body = await res.json()
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail)
    } catch {
      /* not JSON */
    }
    if (res.status === 401 && path !== '/api/login') window.dispatchEvent(new Event(SIGNED_OUT))
    throw new ApiError(detail, res.status)
  }
  return res.json() as Promise<T>
}

const post = <T>(path: string, body?: unknown) =>
  call<T>(path, { method: 'POST', body: body === undefined ? undefined : JSON.stringify(body) })

export type Role = 'operator' | 'viewer'
export type Session = { auth: boolean; role: Role | null }

export const api = {
  session: () => call<Session>('/api/session'),
  login: (token: string) => post<{ role: Role }>('/api/login', { token }),
  logout: () => post<{ ok: boolean }>('/api/logout'),
  control: (body: { action: string; speed?: number; seed?: number; controller?: string; per_min?: number }) =>
    post<SystemInfo>('/api/control', body),
  submitOrder: (body: { lines: { sku: string; quantity: number }[]; priority: Priority; prefer_zones?: string[] }) =>
    post<{ order_id: string; accepted: boolean; reason: string }>('/api/orders', body),
  randomOrders: (n: number) =>
    post<{ order_id: string; accepted: boolean; reason: string }[]>(`/api/orders/random?n=${n}`),
  cancelOrder: (id: string) => post<{ order_id: string; return_tasks: string[] }>(`/api/orders/${encodeURIComponent(id)}/cancel`),
  command: (command: string, params: Record<string, string | number | boolean> = {}) =>
    post<{ ok: boolean }>('/api/commands', { command, params }),
  safety: (action: 'stop' | 'clear', body: { scope: string; target?: string | null; reason?: string }) =>
    post<{ ok: boolean; stop_key: string; status: 'sent' | 'pending' }>(`/api/safety/${action}`, body),
  task: (id: string) => call<TaskDetail>(`/api/tasks/${encodeURIComponent(id)}`),
  decisions: (limit = 100) => call<Decision[]>(`/api/decisions?limit=${limit}`),
}

export const useSession = () => useQuery({ queryKey: ['session'], queryFn: api.session, staleTime: Infinity })

/** Only an operator may act; a viewer sees the same dashboard without its controls. */
export const useCanAct = () => useSession().data?.role === 'operator'

export const useSnapshot = () =>
  useQuery({ queryKey: ['state'], queryFn: () => call<Snapshot>('/api/state'), refetchInterval: 400,
             placeholderData: keepPreviousData })

export const useLayout = () =>
  useQuery({ queryKey: ['layout'], queryFn: () => call<Layout>('/api/layout'), staleTime: Infinity })

export const useKpis = () =>
  useQuery({ queryKey: ['kpis'], queryFn: () => call<Record<string, number | null>>('/api/kpis'),
             refetchInterval: 2000 })

export const useDecisions = () =>
  useQuery({ queryKey: ['decisions'], queryFn: () => api.decisions(150), refetchInterval: 2000 })

const FEED_KEEP = 1500

/** The bus as it happens: /api/stream sends the recent backlog (replacing what we had), then batches. */
export function useStream() {
  const [items, setItems] = useState<FeedItem[]>([])
  const [connected, setConnected] = useState(false)
  const qc = useQueryClient()
  const retry = useRef<number | undefined>(undefined)

  useEffect(() => {
    let ws: WebSocket | null = null
    let closed = false
    const open = () => {
      const proto = location.protocol === 'https:' ? 'wss' : 'ws'
      const sock = new WebSocket(`${proto}://${location.host}/api/stream`)
      ws = sock
      sock.onopen = () => setConnected(true)
      sock.onmessage = (ev) => {
        const msg = JSON.parse(ev.data)
        if (msg.type === 'backlog') {
          setItems((msg.items as FeedItem[]).slice(-FEED_KEEP))
        } else if (msg.type === 'reset') {
          setItems([])
          qc.invalidateQueries()
        } else if (msg.type === 'messages') {
          setItems((prev) => {
            const next = prev.concat(msg.items as FeedItem[])
            return next.length > FEED_KEEP ? next.slice(-FEED_KEEP) : next
          })
        }
      }
      sock.onclose = () => {
        if (closed || sock !== ws) return          // superseded or unmounted
        setConnected(false)
        retry.current = window.setTimeout(open, 1500)
      }
    }
    open()
    return () => {
      closed = true
      window.clearTimeout(retry.current)
      ws?.close()
    }
  }, [qc])

  return { items, connected }
}

export const fmtTime = (s: number | null | undefined) => {
  if (s == null) return '–'
  const m = Math.floor(s / 60)
  return `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}:${String(Math.floor(s % 60)).padStart(2, '0')}`
}
