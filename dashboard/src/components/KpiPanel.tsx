import { useKpis } from '@/lib/api'

// Shown first and labelled; everything else the API returns is listed below them.
const MAIN: [string, string, (v: number) => string][] = [
  ['orders', 'Orders', (v) => String(v)],
  ['orders_ready', 'Ready', (v) => String(v)],
  ['order_time_p50_s', 'Order time p50', (v) => `${v.toFixed(0)} s`],
  ['order_time_p95_s', 'Order time p95', (v) => `${v.toFixed(0)} s`],
  ['on_time_rate', 'On time', (v) => `${(v * 100).toFixed(0)}%`],
  ['allocation_latency_mean_s', 'Allocation latency', (v) => `${v.toFixed(1)} s`],
  ['tasks_completed', 'Tasks done', (v) => String(v)],
  ['utilization_mean', 'Utilisation', (v) => `${(v * 100).toFixed(0)}%`],
  ['messages_per_task', 'Messages / task', (v) => v.toFixed(1)],
  ['autonomy_share', 'Autonomy share', (v) => `${(v * 100).toFixed(0)}%`],
  ['zone_load_cv', 'Zone load CV', (v) => v.toFixed(2)],
  ['loans', 'Loans', (v) => String(v)],
  ['lease_expiries', 'Lease expiries', (v) => String(v)],
  ['invariant_violations', 'Invariant violations', (v) => String(v)],
]

export function KpiPanel() {
  const { data } = useKpis()
  if (!data) return <p className="text-sm text-muted-foreground">Loading…</p>
  const known = new Set(MAIN.map(([k]) => k))
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        {MAIN.map(([k, label, fmt]) => {
          const v = data[k]
          const bad = k === 'invariant_violations' && (v ?? 0) > 0
          return (
            <div key={k} className={`rounded-md border p-2 ${bad ? 'border-red-500 bg-red-500/10' : ''}`}>
              <div className="text-[11px] text-muted-foreground">{label}</div>
              <div className="font-mono text-lg font-semibold tabular-nums">{v == null ? '–' : fmt(v)}</div>
            </div>
          )
        })}
      </div>
      <dl className="grid grid-cols-2 gap-x-4 gap-y-0.5 font-mono text-[11px] sm:grid-cols-3">
        {Object.entries(data).filter(([k]) => !known.has(k)).map(([k, v]) => (
          <div key={k} className="flex justify-between gap-2 border-b border-dashed py-0.5">
            <dt className="truncate text-muted-foreground">{k}</dt>
            <dd className="tabular-nums">{v == null ? '–' : Number.isInteger(v) ? v : v.toFixed(2)}</dd>
          </div>
        ))}
      </dl>
      <p className="text-[11px] text-muted-foreground">Computed by Simulation.kpis() over the whole run; refreshed every 2 s.</p>
    </div>
  )
}
