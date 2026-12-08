import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { StateBadge } from '@/components/StateBadge'
import type { Snapshot } from '@/lib/api'
import { WORKER_COLOR } from '@/lib/status'
import { cn } from '@/lib/utils'

function Meter({ value, label }: { value: number; label: string }) {
  const pct = Math.max(0, Math.min(1, value)) * 100
  return (
    <div className="space-y-0.5">
      <div className="flex justify-between text-[11px] text-muted-foreground"><span>{label}</span><span>{pct.toFixed(0)}%</span></div>
      <div className="h-1.5 rounded-full bg-muted">
        <div className={cn('h-full rounded-full', pct > 85 ? 'bg-red-500' : pct > 60 ? 'bg-amber-500' : 'bg-emerald-500')}
             style={{ width: `${pct}%` }} />
      </div>
    </div>
  )
}

export function ZonesPanel({ snap }: { snap: Snapshot }) {
  const stopped = new Set(snap.stops.filter((s) => s.scope === 'ZONE').map((s) => s.target))
  const all = snap.stops.some((s) => s.scope === 'ALL')
  return (
    <div className="grid gap-3 sm:grid-cols-2">
      {snap.zones.map((z) => {
        const workers = snap.workers.filter((w) => w.zone === z.zone)
        return (
          <Card key={z.zone} size="sm" className={cn((stopped.has(z.zone) || all) && 'ring-2 ring-red-500')}>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                Zone {z.zone}
                <StateBadge value={z.alive ? z.mode : 'OFFLINE'} />
                {(stopped.has(z.zone) || all) && <span className="text-xs font-semibold text-red-500">SAFETY STOP</span>}
              </CardTitle>
            </CardHeader>
            <CardContent className={cn('space-y-2 text-xs', !z.alive && 'opacity-50')}>
              {!z.alive && <p className="text-[11px] italic">Agent offline: last known values.</p>}
              <Meter value={z.load_now} label="Load now" />
              <Meter value={z.load_60} label="Forecast 60 s" />
              <dl className="grid grid-cols-3 gap-x-2 gap-y-1">
                <Stat k="Waiting" v={z.waiting} />
                <Stat k="Open ads" v={z.open_ads} />
                <Stat k="Loans out" v={z.loans_out} />
                <Stat k="Signals" v={z.signals} />
                <Stat k="Custody" v={z.custody.length ? z.custody.join(',') : '–'} />
                <Stat k="Congested" v={z.congested.length ? z.congested.join(',') : '–'} />
              </dl>
              <div className="flex flex-wrap gap-1">
                {workers.map((w) => (
                  <span key={w.id} title={`${w.status} · ${w.phase}${w.halted ? ` · ${w.halted}` : ''}`}
                        className={cn('flex items-center gap-1 rounded border px-1.5 py-0.5 font-mono text-[10px]',
                          w.halted && 'border-red-500', !w.alive && 'line-through opacity-50')}>
                    <span className="size-2 rounded-full" style={{ background: WORKER_COLOR[w.status] }} />
                    {w.id}{w.home_zone !== z.zone ? `←${w.home_zone}` : ''}
                  </span>
                ))}
              </div>
            </CardContent>
          </Card>
        )
      })}
    </div>
  )
}

const Stat = ({ k, v }: { k: string; v: string | number }) => (
  <div><dt className="text-[10px] text-muted-foreground">{k}</dt><dd className="font-mono">{v}</dd></div>
)
