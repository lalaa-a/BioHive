import { useMemo, useState } from 'react'
import { Pause, Play } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { StateBadge } from '@/components/StateBadge'
import { fmtTime, useDecisions, type FeedItem } from '@/lib/api'
import { cn } from '@/lib/utils'

// Groups of contract events (biohive_contracts.enums.Event).
const has = (...names: string[]) => { const set = new Set(names); return (i: FeedItem) => set.has(i.event) }
const GROUPS: Record<string, (i: FeedItem) => boolean> = {
  all: () => true,
  orders: (i) => i.event.startsWith('ORDER_') || i.event.startsWith('FULFILMENT_') || i.event === 'PRIORITY_UPDATE' ||
    i.event === 'RETURN_TO_STOCK_CREATED',
  tasks: (i) => i.event.startsWith('TASK_') && i.event !== 'TASK_ADVERTISEMENT' && i.event !== 'TASK_BID' ||
    i.event.startsWith('LEASE_'),
  bidding: has('TASK_ADVERTISEMENT', 'TASK_BID', 'AWARD', 'CONFIRM', 'DECLINE', 'BID_LOST', 'ASSISTANCE_REQUEST',
    'ASSISTANCE_OFFER', 'WORKER_LOANED', 'WORKER_RETURNED', 'ESCALATED', 'ARBITRATION_DECISION'),
  signals: has('CONGESTION', 'CONGESTION_CLEARED', 'WORKLOAD_SPIKE', 'WORKLOAD_NORMAL', 'LOW_STOCK', 'EQUIPMENT_FAILURE',
    'AISLE_BLOCKED', 'FORECAST_UPDATE', 'MOVEMENT_ALERT', 'DEADLOCK_RESOLVED', 'ROUTE_UPDATE'),
  inventory: (i) => i.event.startsWith('INVENTORY_') || i.event === 'SHORT_PICK',
  safety: has('SAFETY_STOP', 'SAFETY_CLEAR'),
  system: has('SIM_COMMAND', 'ZONE_MODE_CHANGED', 'ZONE_STATUS', 'SYSTEM_STATUS', 'WORKER_STATUS', 'WORKER_OFFLINE',
    'CONFIG_UPDATED'),
  dropped: (i) => i.dropped,
}

const summary = (p: Record<string, unknown>) =>
  ['task_id', 'order_id', 'worker_id', 'resource_id', 'zone', 'aisle', 'scope', 'target', 'command', 'state', 'reason']
    .filter((k) => p[k] != null && p[k] !== '')
    .map((k) => `${k}=${typeof p[k] === 'object' ? JSON.stringify(p[k]) : p[k]}`)
    .join(' ')

export function FeedView({ items, connected }: { items: FeedItem[]; connected: boolean }) {
  const [group, setGroup] = useState('all')
  const [text, setText] = useState('')
  const [frozen, setFrozen] = useState<FeedItem[] | null>(null)
  const [open, setOpen] = useState<string | null>(null)

  const shown = useMemo(() => {
    const q = text.trim().toLowerCase()
    const src = frozen ?? items
    const out: FeedItem[] = []
    for (let i = src.length - 1; i >= 0 && out.length < 300; i--) {
      const it = src[i]
      if (!GROUPS[group](it)) continue
      if (q && !`${it.event} ${it.sender} ${it.topic} ${JSON.stringify(it.payload)}`.toLowerCase().includes(q)) continue
      out.push(it)
    }
    return out
  }, [items, frozen, group, text])

  return (
    <div className="flex h-full min-h-0 flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <Select value={group} onValueChange={setGroup}>
          <SelectTrigger size="sm" className="w-32"><SelectValue /></SelectTrigger>
          <SelectContent>
            {Object.keys(GROUPS).map((g) => <SelectItem key={g} value={g}>{g}</SelectItem>)}
          </SelectContent>
        </Select>
        <Input placeholder="Search events…" value={text} onChange={(e) => setText(e.target.value)} className="h-8 w-48" />
        <Button size="sm" variant="outline" onClick={() => setFrozen(frozen ? null : items)}>
          {frozen ? <Play /> : <Pause />}{frozen ? 'Resume' : 'Freeze'}
        </Button>
        <span className={cn('ml-auto flex items-center gap-1.5 text-xs', connected ? 'text-emerald-500' : 'text-red-500')}>
          <span className="size-2 rounded-full bg-current" />{connected ? 'live' : 'reconnecting'}
        </span>
      </div>
      <ScrollArea className="min-h-0 flex-1 rounded-md border">
        <ul className="divide-y font-mono text-[11px]">
          {shown.map((it) => (
            <li key={it.message_id + it.topic} className={cn('cursor-pointer px-2 py-1 hover:bg-muted/50', it.dropped && 'opacity-50 line-through')}
                onClick={() => setOpen(open === it.message_id ? null : it.message_id)}>
              <div className="flex gap-2">
                <span className="w-14 shrink-0 text-muted-foreground">{fmtTime(it.t)}</span>
                <span className={cn('w-40 shrink-0 truncate font-semibold', it.event.startsWith('SAFETY_') && 'text-red-500')}>
                  {it.event}
                </span>
                <span className="w-24 shrink-0 truncate text-muted-foreground">{it.sender}</span>
                <span className="truncate text-muted-foreground">{summary(it.payload)}</span>
              </div>
              {open === it.message_id && (
                <pre className="mt-1 overflow-x-auto rounded bg-muted p-2 whitespace-pre-wrap">
                  {it.topic}{'\n'}{JSON.stringify(it.payload, null, 2)}
                </pre>
              )}
            </li>
          ))}
          {shown.length === 0 && <li className="p-4 text-center text-muted-foreground">No events match.</li>}
        </ul>
      </ScrollArea>
    </div>
  )
}

export function DecisionsView() {
  const { data = [] } = useDecisions()
  const [agent, setAgent] = useState('all')
  const agents = useMemo(() => ['all', ...new Set(data.map((d) => d.agent))].sort(), [data])
  const shown = agent === 'all' ? data : data.filter((d) => d.agent === agent)

  return (
    <div className="flex h-full min-h-0 flex-col gap-2">
      <Select value={agent} onValueChange={setAgent}>
        <SelectTrigger size="sm" className="w-40"><SelectValue /></SelectTrigger>
        <SelectContent>{agents.map((a) => <SelectItem key={a} value={a}>{a}</SelectItem>)}</SelectContent>
      </Select>
      <ScrollArea className="min-h-0 flex-1 rounded-md border">
        <ul className="divide-y text-xs">
          {shown.map((d) => (
            <li key={d.decision_id} className="space-y-1 p-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono text-muted-foreground">{fmtTime(d.sim_time)}</span>
                <Badge variant="secondary" className="h-5 font-mono text-[10px]">{d.type}</Badge>
                <span className="font-mono">{d.agent}</span>→<span className="font-mono">{d.subject}</span>
                {d.chosen && <span>chose <b className="font-mono">{d.chosen}</b></span>}
                {d.level && <StateBadge value={d.level} />}
              </div>
              {d.reason && <p className="text-muted-foreground">{d.reason}</p>}
              {!!d.options?.length && (
                <div className="flex flex-wrap gap-1">
                  {d.options.slice(0, 6).map((o) => (
                    <span key={o.option} className={cn('rounded border px-1.5 py-0.5 font-mono text-[10px]',
                      o.option === d.chosen && 'border-emerald-500 text-emerald-600 dark:text-emerald-400')}>
                      {o.option} {o.cost_s.toFixed(1)}s
                    </span>
                  ))}
                </div>
              )}
              {!!d.removed?.length && (
                <div className="flex flex-wrap gap-1">
                  {d.removed.slice(0, 6).map((r) => (
                    <span key={r.option} className="rounded border border-red-500/40 px-1.5 py-0.5 font-mono text-[10px] text-red-500">
                      ✕ {r.option}: {r.constraint}
                    </span>
                  ))}
                </div>
              )}
            </li>
          ))}
          {shown.length === 0 && <li className="p-4 text-center text-muted-foreground">No decisions yet.</li>}
        </ul>
      </ScrollArea>
    </div>
  )
}
