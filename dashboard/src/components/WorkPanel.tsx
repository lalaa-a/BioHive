import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { createColumnHelper } from '@tanstack/react-table'
import { toast } from 'sonner'
import { Ban } from 'lucide-react'
import { DataTable, features, type Columns } from '@/components/DataTable'
import { DecisionCard } from '@/components/EventsPanel'
import { StateBadge } from '@/components/StateBadge'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { ScrollArea } from '@/components/ui/scroll-area'
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group'
import { api, fmtTime, type OrderRow, type Snapshot, type TaskRow, useCanAct } from '@/lib/api'

const FINAL_ORDER = new Set(['READY_FOR_DISPATCH', 'DISPATCHED', 'CANCELLED', 'FAILED'])
const FINAL_TASK = new Set(['COMPLETED', 'CANCELLED', 'FAILED'])

const oh = createColumnHelper<typeof features, OrderRow>()
const th = createColumnHelper<typeof features, TaskRow>()

const mono = (v: unknown) => <span className="font-mono">{v == null ? '–' : String(v)}</span>

export function WorkPanel({ snap }: { snap: Snapshot }) {
  const [view, setView] = useState<'orders' | 'tasks'>('orders')
  const [filter, setFilter] = useState('')
  const [openOnly, setOpenOnly] = useState(true)
  const [taskId, setTaskId] = useState<string | null>(null)
  const [detailOpen, setDetailOpen] = useState(false)

  const canAct = useCanAct()
  const orderCols = useMemo<Columns<OrderRow>>(() => oh.columns([
    oh.accessor('order_id', { header: 'Order', cell: (c) => mono(c.getValue()) }),
    oh.accessor('priority', { header: 'Priority', cell: (c) => <StateBadge value={c.getValue()} /> }),
    oh.accessor('status', { header: 'Status', cell: (c) => <StateBadge value={c.getValue()} /> }),
    oh.accessor('arrival_sim', { header: 'Arrived', cell: (c) => mono(fmtTime(c.getValue())) }),
    oh.accessor('due_sim', { header: 'Due', cell: (c) => mono(fmtTime(c.getValue())) }),
    oh.accessor('ready_sim', { header: 'Ready', cell: (c) => mono(fmtTime(c.getValue())) }),
    oh.accessor('reason', { header: 'Reason', cell: (c) => <span className="text-muted-foreground">{c.getValue() ?? ''}</span> }),
    oh.display({
      id: 'actions',
      header: '',
      cell: (c) => !canAct || FINAL_ORDER.has(c.row.original.status) ? null : (
        <Button size="icon-xs" variant="ghost" aria-label={`Cancel ${c.row.original.order_id}`}
                onClick={(e) => { e.stopPropagation(); cancel(c.row.original.order_id) }}>
          <Ban />
        </Button>
      ),
    }),
  ]), [canAct])

  const taskCols = useMemo<Columns<TaskRow>>(() => th.columns([
    th.accessor('task_id', { header: 'Task', cell: (c) => mono(c.getValue()) }),
    th.accessor('task_type', { header: 'Type', cell: (c) => mono(c.getValue()) }),
    th.accessor('state', { header: 'State', cell: (c) => <StateBadge value={c.getValue()} /> }),
    th.accessor('priority', { header: 'Prio', cell: (c) => <StateBadge value={c.getValue()} /> }),
    th.accessor('owner_zone', { header: 'Zone', cell: (c) => mono(c.getValue()) }),
    th.accessor('graph_node', { header: 'At', cell: (c) => mono(c.getValue()) }),
    th.accessor('sku', { header: 'SKU', cell: (c) => mono(c.getValue()) }),
    th.accessor('remaining_qty', { header: 'Left', cell: (c) => mono(c.getValue()) }),
    th.accessor('assigned_worker', { header: 'Worker', cell: (c) => mono(c.getValue()) }),
    th.accessor('hops', { header: 'Hops', cell: (c) => mono(c.getValue()) }),
    th.accessor('reassign_count', { header: 'Reassigned', cell: (c) => mono(c.getValue()) }),
  ]), [])

  const q = filter.trim().toLowerCase()
  const match = (row: object) => !q || Object.values(row).some((v) => v != null && String(v).toLowerCase().includes(q))
  const orders = snap.orders.filter((o) => (!openOnly || !FINAL_ORDER.has(o.status)) && match(o))
  const tasks = snap.tasks.filter((t) => (!openOnly || !FINAL_TASK.has(t.state)) && match(t))

  return (
    <div className="flex h-full min-h-0 flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <ToggleGroup type="single" variant="outline" size="sm" value={view}
                     onValueChange={(v) => v && setView(v as 'orders' | 'tasks')}>
          <ToggleGroupItem value="orders">Orders ({snap.orders.length})</ToggleGroupItem>
          <ToggleGroupItem value="tasks">Tasks ({snap.tasks.filter((t) => !FINAL_TASK.has(t.state)).length} open)</ToggleGroupItem>
        </ToggleGroup>
        <ToggleGroup type="single" variant="outline" size="sm" value={openOnly ? 'open' : 'all'}
                     onValueChange={(v) => v && setOpenOnly(v === 'open')}>
          <ToggleGroupItem value="open">Open</ToggleGroupItem>
          <ToggleGroupItem value="all">All</ToggleGroupItem>
        </ToggleGroup>
        <Input placeholder="Filter…" value={filter} onChange={(e) => setFilter(e.target.value)} className="h-8 w-44" />
      </div>
      <ScrollArea className="min-h-0 flex-1 rounded-md border">
        {view === 'orders' ? (
          <DataTable data={orders} columns={orderCols} rowId={(o) => o.order_id}
                     initialSort={[{ id: 'arrival_sim', desc: true }]} empty="No orders. Submit one or turn on arrivals." />
        ) : (
          <DataTable data={tasks} columns={taskCols} rowId={(t) => t.task_id} onRowClick={(t) => { setTaskId(t.task_id); setDetailOpen(true) }}
                     selectedId={taskId} initialSort={[{ id: 'task_id', desc: true }]} empty="No tasks." />
        )}
      </ScrollArea>
      <TaskDialog taskId={taskId} open={detailOpen} onClose={() => setDetailOpen(false)} />
    </div>
  )
}

async function cancel(orderId: string) {
  try {
    const r = await api.cancelOrder(orderId)
    toast.success(`Cancelled ${orderId}`, { description: r.return_tasks.length ? `${r.return_tasks.length} return task(s)` : undefined })
  } catch (e) {
    toast.error(`Could not cancel ${orderId}`, { description: (e as Error).message })
  }
}

// The task stays set while the dialog closes, so its content does not flash to "Loading…".
function TaskDialog({ taskId, open, onClose }: { taskId: string | null; open: boolean; onClose: () => void }) {
  const { data } = useQuery({
    queryKey: ['task', taskId],
    queryFn: () => api.task(taskId!),
    enabled: open && !!taskId,
    refetchInterval: open ? 1000 : false,
  })
  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="max-h-[85vh] sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle className="font-mono">{taskId}</DialogTitle>
          <DialogDescription>
            {data ? `${data.task.task_type} · ${data.task.sku ?? ''} × ${data.task.quantity ?? ''} at ${data.task.graph_node} · owner ${data.task.owner_zone}` : 'Loading…'}
          </DialogDescription>
        </DialogHeader>
        {data && (
          <ScrollArea className="max-h-[60vh] pr-3">
            <h4 className="mb-1 text-xs font-semibold uppercase text-muted-foreground">History</h4>
            <ol className="mb-4 space-y-1 text-xs">
              {data.history.map((h, i) => (
                <li key={i} className="flex items-center gap-2">
                  <span className="w-16 font-mono text-muted-foreground">{fmtTime(h.sim_time)}</span>
                  <StateBadge value={h.from_state} />→<StateBadge value={h.to_state} />
                  <span className="font-mono">{h.actor}</span>
                  <span className="text-muted-foreground">{h.reason}</span>
                </li>
              ))}
            </ol>
            <h4 className="mb-1 text-xs font-semibold uppercase text-muted-foreground">Decisions</h4>
            {data.decisions.length === 0 ? (
              <p className="text-xs text-muted-foreground">No decision records for this task.</p>
            ) : (
              <ul className="divide-y rounded-md border">
                {data.decisions.map((d) => <li key={d.decision_id} className="p-2"><DecisionCard d={d} /></li>)}
              </ul>
            )}
          </ScrollArea>
        )}
      </DialogContent>
    </Dialog>
  )
}
