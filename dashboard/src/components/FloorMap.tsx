import { useMemo } from 'react'
import type { Layout, Snapshot } from '@/lib/api'
import { WORKER_COLOR } from '@/lib/status'

const PAD = 6.5
const ZONE_FILL: Record<string, string> = { A: '#3b82f6', B: '#8b5cf6', C: '#10b981', D: '#f59e0b' }

type Props = {
  layout: Layout
  snap: Snapshot
  selected?: string | null
  onSelect?: (id: string) => void
}

/** The warehouse in metres: zones, aisles, hubs, packing, and workers where the simulator puts them. */
export function FloorMap({ layout, snap, selected, onSelect }: Props) {
  const geo = useMemo(() => {
    const at = new Map(layout.locations.map((l) => [l.location_id, l]))
    const xs = layout.locations.map((l) => l.x)
    const ys = layout.locations.map((l) => l.y)
    const box = { x0: Math.min(...xs) - PAD, y0: Math.min(...ys) - PAD, x1: Math.max(...xs) + PAD, y1: Math.max(...ys) + PAD }
    const zones = layout.zones.map(({ zone_id }) => {
      const own = layout.locations.filter((l) => l.zone_id === zone_id && l.type !== 'PACKING')
      const zx = own.map((l) => l.x)
      const zy = own.map((l) => l.y)
      return { id: zone_id, x0: Math.min(...zx) - 3, y0: Math.min(...zy) - 3, x1: Math.max(...zx) + 3, y1: Math.max(...zy) + 3 }
    })
    const seen = new Set<string>()
    const edges = layout.edges.filter((e) => {
      const k = [e.from_node, e.to_node].sort().join('|')
      if (seen.has(k) || !at.has(e.from_node) || !at.has(e.to_node)) return false
      seen.add(k)
      return true
    })
    return { at, box, zones, edges }
  }, [layout])

  const stopped = useMemo(() => {
    const s = { all: false, zones: new Set<string>(), aisles: new Set<string>(), workers: new Set<string>() }
    for (const st of snap.stops) {
      if (st.scope === 'ALL') s.all = true
      else if (st.scope === 'ZONE' && st.target) s.zones.add(st.target)
      else if (st.scope === 'AISLE' && st.target) s.aisles.add(st.target)
      else if (st.scope === 'RESOURCE' && st.target) s.workers.add(st.target)
    }
    return s
  }, [snap.stops])

  const congested = useMemo(() => new Set(snap.zones.flatMap((z) => z.congested)), [snap.zones])
  const zoneAlive = useMemo(() => new Map(snap.zones.map((z) => [z.zone, z])), [snap.zones])

  // Workers on the same node are fanned out so each stays visible.
  const placed = useMemo(() => {
    const groups = new Map<string, number>()
    return snap.workers.map((w) => {
      const key = `${w.x.toFixed(1)},${w.y.toFixed(1)}`
      const i = groups.get(key) ?? 0
      groups.set(key, i + 1)
      const ring = i === 0 ? 0 : 1.6 + Math.floor((i - 1) / 6) * 1.4
      const a = ((i - 1) % 6) * (Math.PI / 3) + Math.PI / 6
      return { w, x: w.x + ring * Math.cos(a), y: w.y + ring * Math.sin(a) }
    })
  }, [snap.workers])

  const { box, zones, edges, at } = geo
  const W = box.x1 - box.x0
  const H = box.y1 - box.y0

  return (
    <svg viewBox={`${box.x0} ${box.y0} ${W} ${H}`} className="h-full w-full select-none" role="img"
         aria-label="Warehouse floor map">
      <defs>
        <pattern id="blocked" width="1.2" height="1.2" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
          <rect width="0.6" height="1.2" fill="#ef4444" opacity="0.7" />
        </pattern>
      </defs>
      {stopped.all && (
        <rect x={box.x0 + 0.4} y={box.y0 + 0.4} width={W - 0.8} height={H - 0.8} rx={1.5} fill="#ef444411"
              stroke="#ef4444" strokeWidth={0.5} strokeDasharray="1.5 1" />
      )}

      {zones.map((z) => {
        const view = zoneAlive.get(z.id)
        const isStopped = stopped.zones.has(z.id)
        return (
          <g key={z.id}>
            <rect x={z.x0} y={z.y0} width={z.x1 - z.x0} height={z.y1 - z.y0} rx={1.2}
                  fill={ZONE_FILL[z.id] ?? '#888'} fillOpacity={view && !view.alive ? 0.03 : 0.08}
                  stroke={isStopped ? '#ef4444' : ZONE_FILL[z.id]} strokeOpacity={isStopped ? 1 : 0.4}
                  strokeWidth={isStopped ? 0.45 : 0.15} strokeDasharray={view && !view.alive ? '0.8 0.6' : undefined} />
            <text x={z.x1 - 0.8} y={z.y0 > (box.y0 + box.y1) / 2 ? z.y1 + 2.4 : z.y0 - 0.8} textAnchor="end" className="fill-foreground" fontSize={1.9}
                  fontWeight={600} opacity={0.75}>
              Zone {z.id}
              {view && view.mode !== 'NORMAL' ? ` · ${view.mode}` : ''}
              {isStopped ? ' · STOP' : ''}
            </text>
          </g>
        )
      })}

      {edges.map((e) => {
        const a = at.get(e.from_node)!
        const b = at.get(e.to_node)!
        return (
          <line key={`${e.from_node}-${e.to_node}`} x1={a.x} y1={a.y} x2={b.x} y2={b.y}
                className="stroke-muted-foreground" strokeOpacity={0.35} strokeWidth={e.narrow ? 0.12 : 0.25}
                strokeDasharray={e.narrow ? '0.5 0.4' : undefined} />
        )
      })}

      {layout.locations.map((l) => {
        if (l.type === 'AISLE') {
          const a = snap.aisles[l.location_id]
          const occ = a?.occupancy ?? 0
          const isStopped = stopped.aisles.has(l.location_id)
          const hot = congested.has(l.location_id) || a?.forced
          return (
            <g key={l.location_id} className="cursor-pointer" onClick={() => onSelect?.(l.location_id)}>
              <title>{`${l.location_id} · occupancy ${(occ * 100).toFixed(0)}%${a?.blocked ? ' · blocked' : ''}${
                hot ? ' · congested' : ''}${isStopped ? ' · safety stop' : ''}`}</title>
              <rect x={l.x - 1.6} y={l.y - 3} width={3.2} height={6} rx={0.4}
                    className="fill-card" stroke={isStopped ? '#ef4444' : hot ? '#f59e0b' : 'currentColor'}
                    strokeOpacity={isStopped || hot ? 1 : 0.35}
                    strokeWidth={selected === l.location_id ? 0.5 : isStopped || hot ? 0.35 : 0.12} />
              <rect x={l.x - 1.6} y={l.y + 3 - 6 * Math.min(occ, 1)} width={3.2} height={6 * Math.min(occ, 1)} rx={0.4}
                    fill={occ > 0.75 ? '#f59e0b' : '#64748b'} opacity={0.35} />
              {a?.blocked && <rect x={l.x - 1.6} y={l.y - 3} width={3.2} height={6} rx={0.4} fill="url(#blocked)" />}
              <text x={l.x} y={l.y + (l.y < 20 ? -3.6 : 4.8)} textAnchor="middle" fontSize={1.2}
                    className="fill-muted-foreground">{l.location_id}</text>
            </g>
          )
        }
        if (l.type === 'ZONE_HUB') {
          return (
            <g key={l.location_id}>
              <rect x={l.x - 1.4} y={l.y - 1.4} width={2.8} height={2.8} rx={0.3} className="fill-foreground" opacity={0.85} />
              <text x={l.x} y={l.y + (l.y < 20 ? -2 : 3.2)} textAnchor="middle" fontSize={1.2}
                    className="fill-muted-foreground">{l.location_id}</text>
            </g>
          )
        }
        if (l.type === 'PACKING') {
          return (
            <g key={l.location_id}>
              <rect x={l.x - 3} y={l.y - 2} width={6} height={4} rx={0.6} className="fill-card stroke-foreground"
                    strokeWidth={0.2} />
              <text x={l.x} y={l.y + 0.45} textAnchor="middle" fontSize={1.2} className="fill-foreground"
                    fontWeight={600}>PACK</text>
            </g>
          )
        }
        return null
      })}

      {placed.map(({ w, x, y }) => {
        const isStopped = stopped.workers.has(w.id) || !!w.halted
        const color = w.alive ? (WORKER_COLOR[w.status] ?? '#888') : '#525252'
        return (
          <g key={w.id} transform={`translate(${x} ${y})`} className="cursor-pointer" onClick={() => onSelect?.(w.id)}
             style={{ transition: 'transform 380ms linear' }}>
            <title>{`${w.id} (${w.type}) · ${w.alive ? w.status : 'DOWN'} · ${w.phase}${w.task_id ? ` · ${w.task_id}` : ''}${
              w.halted ? ` · halted: ${w.halted}` : ''}${w.battery != null ? ` · battery ${Math.round(w.battery * 100)}%` : ''}`}</title>
            {isStopped && <circle r={1.6} fill="none" stroke="#ef4444" strokeWidth={0.3} />}
            {selected === w.id && <circle r={1.9} fill="none" className="stroke-foreground" strokeWidth={0.2} />}
            {w.type === 'AMR' ? (
              <rect x={-0.95} y={-0.95} width={1.9} height={1.9} rx={0.3} fill={color} stroke="#0008" strokeWidth={0.1} />
            ) : (
              <circle r={1} fill={color} stroke="#0008" strokeWidth={0.1} />
            )}
            {!w.alive && <path d="M-0.6 -0.6 L0.6 0.6 M0.6 -0.6 L-0.6 0.6" stroke="#fff" strokeWidth={0.25} />}
            <text y={0.38} textAnchor="middle" fontSize={0.85} fill="#fff" fontWeight={700}>
              {w.alive ? w.id : ''}
            </text>
          </g>
        )
      })}
    </svg>
  )
}

export function MapLegend() {
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
      {Object.entries(WORKER_COLOR).filter(([k]) => k !== 'UNAVAILABLE').map(([k, c]) => (
        <span key={k} className="flex items-center gap-1">
          <span className="inline-block size-2.5 rounded-full" style={{ background: c }} />
          {k.toLowerCase().replace('_', ' ')}
        </span>
      ))}
      <span className="flex items-center gap-1"><span className="inline-block size-2.5 rounded-sm bg-muted-foreground" />AMR</span>
      <span className="flex items-center gap-1"><span className="inline-block size-2.5 rounded-full border-2 border-red-500" />stopped</span>
      <span className="flex items-center gap-1"><span className="inline-block size-2.5 border-2 border-amber-500" />congested</span>
    </div>
  )
}
