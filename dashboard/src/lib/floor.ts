// Floor geometry shared by the 2D map and the 3D view, in metres as /api/layout gives them.
import type { Layout, Snapshot, WorkerView } from '@/lib/api'

export const ZONE_COLOR: Record<string, string> = { A: '#3b82f6', B: '#8b5cf6', C: '#10b981', D: '#f59e0b' }

export type Box = { x0: number; y0: number; x1: number; y1: number }
export type ZoneBox = Box & { id: string }

export function floorGeometry(layout: Layout, pad: number) {
  const at = new Map(layout.locations.map((l) => [l.location_id, l]))
  const xs = layout.locations.map((l) => l.x)
  const ys = layout.locations.map((l) => l.y)
  const box: Box = { x0: Math.min(...xs) - pad, y0: Math.min(...ys) - pad, x1: Math.max(...xs) + pad, y1: Math.max(...ys) + pad }
  const zones: ZoneBox[] = layout.zones.map(({ zone_id }) => {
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
}

export type StopSets = { all: boolean; zones: Set<string>; aisles: Set<string>; workers: Set<string> }

export function stopSets(stops: Snapshot['stops']): StopSets {
  const s: StopSets = { all: false, zones: new Set(), aisles: new Set(), workers: new Set() }
  for (const st of stops) {
    if (st.scope === 'ALL') s.all = true
    else if (st.scope === 'ZONE' && st.target) s.zones.add(st.target)
    else if (st.scope === 'AISLE' && st.target) s.aisles.add(st.target)
    else if (st.scope === 'RESOURCE' && st.target) s.workers.add(st.target)
  }
  return s
}

/** Workers on the same spot are fanned out in rings so each stays visible and clickable. */
export function placeWorkers(workers: WorkerView[], spacing = 1.6) {
  const groups = new Map<string, number>()
  return workers.map((w) => {
    const key = `${w.x.toFixed(1)},${w.y.toFixed(1)}`
    const i = groups.get(key) ?? 0
    groups.set(key, i + 1)
    const ring = i === 0 ? 0 : spacing + Math.floor((i - 1) / 6) * spacing * 0.9
    const a = ((i - 1) % 6) * (Math.PI / 3) + Math.PI / 6
    return { w, x: w.x + ring * Math.cos(a), y: w.y + ring * Math.sin(a) }
  })
}
