import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { OctagonX, RotateCcw, ShieldCheck } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Separator } from '@/components/ui/separator'
import { api, fmtTime, type Layout, type Snapshot } from '@/lib/api'

/** Run an API call and report the outcome as a toast; refresh the state either way. */
export function useAction() {
  const qc = useQueryClient()
  return async (label: string, fn: () => Promise<unknown>) => {
    try {
      const r = await fn()
      if (r && typeof r === 'object' && 'status' in r && r.status === 'pending') {
        toast.warning(`${label}: sent, not yet in effect`, {
          description: 'The database is down, so the ledger cannot record it yet. It applies when the database returns.',
        })
      } else {
        toast.success(label)
      }
    } catch (e) {
      toast.error(`${label} failed`, { description: (e as Error).message })
    } finally {
      qc.invalidateQueries({ queryKey: ['state'] })
    }
  }
}

function Pick({ value, onChange, items, label, width = 'w-28' }:
  { value: string; onChange: (v: string) => void; items: string[]; label: string; width?: string }) {
  return (
    <Select value={value} onValueChange={onChange}>
      <SelectTrigger size="sm" className={width} aria-label={label}><SelectValue placeholder={label} /></SelectTrigger>
      <SelectContent>{items.map((i) => <SelectItem key={i} value={i}>{i}</SelectItem>)}</SelectContent>
    </Select>
  )
}

const Section = ({ title, children }: { title: string; children: React.ReactNode }) => (
  <section className="space-y-2">
    <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">{title}</h3>
    {children}
  </section>
)

const Row = ({ children }: { children: React.ReactNode }) => <div className="flex flex-wrap items-center gap-2">{children}</div>

export function ControlsPanel({ snap, layout }: { snap: Snapshot; layout: Layout }) {
  const act = useAction()
  const workers = snap.workers.map((w) => w.id)
  const zones = snap.zones.map((z) => z.zone)
  const aisles = Object.keys(snap.aisles).sort()
  const [worker, setWorker] = useState(workers[0] ?? '')
  const [zone, setZone] = useState(zones[0] ?? 'A')
  const [aisle, setAisle] = useState(aisles[0] ?? '')
  const [loss, setLoss] = useState(String(snap.system.bus_loss))
  const [delay, setDelay] = useState(String(snap.system.bus_delay_s))
  const [rate, setRate] = useState(String(snap.system.arrivals_per_min))
  const [zoneA, setZoneA] = useState('A')
  const [zoneB, setZoneB] = useState('B')
  const slots = layout.slots.map((x) => `${x.location_id} · ${x.sku}`)
  const [slot, setSlot] = useState(slots[0] ?? '')
  const [missing, setMissing] = useState('2')
  const [seed, setSeed] = useState(String(snap.system.seed))
  const [controller, setController] = useState(snap.system.controller)
  const [scope, setScope] = useState('ZONE')
  const [target, setTarget] = useState('A')
  const [reason, setReason] = useState('OPERATOR')
  const qc = useQueryClient()
  // The panel stays mounted across tabs, so follow server-side changes (a reset restores these).
  const { bus_loss, bus_delay_s, arrivals_per_min, seed: runSeed, controller: runController } = snap.system
  const server = [bus_loss, bus_delay_s, arrivals_per_min, runSeed, runController].join('|')
  const [seen, setSeen] = useState(server)
  if (seen !== server) {
    setSeen(server)
    setLoss(String(bus_loss))
    setDelay(String(bus_delay_s))
    setRate(String(arrivals_per_min))
    setSeed(String(runSeed))
    setController(runController)
  }

  const targets = scope === 'ZONE' ? zones : scope === 'AISLE' ? aisles : scope === 'RESOURCE' ? workers : []
  const wv = snap.workers.find((w) => w.id === worker)
  const zv = snap.zones.find((z) => z.zone === zone)
  const av = snap.aisles[aisle]
  const sys = snap.system

  return (
    <div className="space-y-4 text-sm">
      <Section title="Safety stop">
        <p className="text-xs text-muted-foreground">
          A hard constraint: covered workers halt, covered tasks go ON_HOLD until cleared. Sent as SAFETY_STOP by the
          console agent.
        </p>
        <Row>
          <Pick value={scope} onChange={(v) => { setScope(v); setTarget(v === 'ZONE' ? zones[0] : v === 'AISLE' ? aisles[0] : workers[0]) }}
                items={['ALL', 'ZONE', 'AISLE', 'RESOURCE']} label="Scope" />
          {scope !== 'ALL' && <Pick value={target} onChange={setTarget} items={targets} label="Target" />}
          <Input value={reason} onChange={(e) => setReason(e.target.value)} className="h-8 w-32" aria-label="Reason" maxLength={60} />
          <Button size="sm" variant="destructive"
                  onClick={() => act(`Safety stop ${scope}${scope !== 'ALL' ? ` ${target}` : ''}`,
                    () => api.safety('stop', { scope, target: scope === 'ALL' ? null : target, reason: reason.trim() || 'OPERATOR' }))}>
            <OctagonX />Stop
          </Button>
        </Row>
        {snap.stops.length > 0 && (
          <ul className="space-y-1">
            {snap.stops.map((s) => (
              <li key={s.stop_key} className="flex items-center gap-2 rounded border border-red-500/40 bg-red-500/5 px-2 py-1 text-xs">
                <OctagonX className="size-3.5 text-red-500" />
                <span className="font-mono font-semibold">{s.scope}{s.target ? ` ${s.target}` : ''}</span>
                <span className="text-muted-foreground">{s.reason} · since {fmtTime(s.since_sim as number)}</span>
                <Button size="xs" variant="outline" className="ml-auto"
                        onClick={() => act(`Cleared ${s.stop_key}`, () => api.safety('clear', { scope: s.scope, target: s.target, reason: reason.trim() || 'OPERATOR' }))}>
                  <ShieldCheck />Clear
                </Button>
              </li>
            ))}
          </ul>
        )}
      </Section>

      <Separator />
      <Section title="Order arrivals">
        <Row>
          <Label htmlFor="rate" className="text-xs">Random orders / min</Label>
          <Input id="rate" type="number" min={0} max={60} step={0.5} value={rate} onChange={(e) => setRate(e.target.value)}
                 className="h-8 w-20" />
          <Button size="sm" variant="outline"
                  onClick={() => act(`Arrivals set to ${rate}/min`, () => api.control({ action: 'arrivals', per_min: Math.max(0, Number(rate) || 0) }))}>
            Apply
          </Button>
          <Button size="sm" variant="outline" onClick={() => act('1 random order', () => api.randomOrders(1))}>+1 random</Button>
          <Button size="sm" variant="outline" onClick={() => act('10 random orders', () => api.randomOrders(10))}>+10 random</Button>
        </Row>
      </Section>

      <Separator />
      <Section title="Faults">
        <Row>
          <Pick value={worker} onChange={setWorker} items={workers} label="Worker" width="w-24" />
          <Button size="sm" variant="outline" disabled={!wv?.alive}
                  onClick={() => act(`${worker} unavailable`, () => api.command('MAKE_UNAVAILABLE', { worker_id: worker }))}>
            Make unavailable
          </Button>
          <Button size="sm" variant="outline" disabled={wv?.alive}
                  onClick={() => act(`${worker} restored`, () => api.command('RESTORE', { worker_id: worker }))}>Restore</Button>
        </Row>
        <Row>
          <Pick value={zone} onChange={setZone} items={zones} label="Zone" width="w-24" />
          <Button size="sm" variant="outline" disabled={!zv?.alive}
                  onClick={() => act(`Zone ${zone} disconnected`, () => api.command('DISCONNECT_ZONE', { zone }))}>
            Disconnect zone agent
          </Button>
          <Button size="sm" variant="outline" disabled={zv?.alive}
                  onClick={() => act(`Zone ${zone} reconnected`, () => api.command('RECONNECT', { zone }))}>Reconnect zone agent</Button>
        </Row>
        <Row>
          <Pick value={aisle} onChange={setAisle} items={aisles} label="Aisle" width="w-24" />
          {av?.blocked ? (
            <Button size="sm" variant="outline" onClick={() => act(`${aisle} unblocked`, () => api.command('UNBLOCK_AISLE', { aisle }))}>Unblock</Button>
          ) : (
            <Button size="sm" variant="outline" onClick={() => act(`${aisle} blocked`, () => api.command('BLOCK_AISLE', { aisle }))}>Block</Button>
          )}
          {av?.forced ? (
            <Button size="sm" variant="outline" onClick={() => act(`${aisle} congestion cleared`, () => api.command('CLEAR_CONGESTION', { aisle }))}>
              Clear congestion
            </Button>
          ) : (
            <Button size="sm" variant="outline" onClick={() => act(`${aisle} congested`, () => api.command('FORCE_CONGESTION', { aisle, occupancy: 0.9 }))}>
              Force congestion
            </Button>
          )}
        </Row>
        <Row>
          {sys.coordinator_alive ? (
            <Button size="sm" variant="outline" onClick={() => act('Coordinator disconnected', () => api.command('DISCONNECT_COORDINATOR'))}>Disconnect coordinator</Button>
          ) : (
            <Button size="sm" variant="outline" onClick={() => act('Coordinator reconnected', () => api.command('RECONNECT'))}>Reconnect coordinator</Button>
          )}
          {sys.ledger_available ? (
            <Button size="sm" variant="outline" onClick={() => act('Database down', () => api.command('DATABASE_DOWN'))}>Take database down</Button>
          ) : (
            <Button size="sm" variant="outline" onClick={() => act('Database up', () => api.command('DATABASE_UP'))}>Bring database up</Button>
          )}
        </Row>
        <Row>
          <Pick value={zoneA} onChange={setZoneA} items={zones} label="Partition zone 1" width="w-16" />
          <Pick value={zoneB} onChange={setZoneB} items={zones} label="Partition zone 2" width="w-16" />
          {sys.partitions.includes([zoneA, zoneB].sort().join('-')) ? (
            <Button size="sm" variant="outline"
                    onClick={() => act(`Healed ${zoneA}–${zoneB}`, () => api.command('HEAL', { a: zoneA, b: zoneB }))}>Heal partition</Button>
          ) : (
            <Button size="sm" variant="outline" disabled={zoneA === zoneB}
                    onClick={() => act(`Partitioned ${zoneA}–${zoneB}`, () => api.command('PARTITION', { a: zoneA, b: zoneB }))}>
              Partition network
            </Button>
          )}
        </Row>
        <Row>
          <Pick value={slot} onChange={setSlot} items={slots} label="Rack slot" width="w-40" />
          <Input type="number" min={1} max={1000} value={missing} onChange={(e) => setMissing(e.target.value)}
                 className="h-8 w-16" aria-label="Units missing" />
          <Button size="sm" variant="outline"
                  onClick={() => { const [location, sku] = slot.split(' · ')
                                   act(`${missing} × ${sku} missing at ${location}`, () =>
                                     api.command('SHORT_STOCK', { sku, location, missing: Number(missing) })) }}>
            Hide stock
          </Button>
          <span className="text-xs text-muted-foreground">found at the next pick there</span>
        </Row>
        <Row>
          <Label htmlFor="loss" className="w-24 text-xs">Message loss</Label>
          <Input id="loss" type="number" min={0} max={1} step={0.05} value={loss} onChange={(e) => setLoss(e.target.value)} className="h-8 w-20" />
          <Button size="sm" variant="outline" onClick={() => act(`Message loss ${loss}`, () => api.command('SET_MESSAGE_LOSS', { loss: Number(loss) }))}>Set</Button>
          <Label htmlFor="delay" className="text-xs">Delay (s)</Label>
          <Input id="delay" type="number" min={0} max={10} step={0.1} value={delay} onChange={(e) => setDelay(e.target.value)} className="h-8 w-20" />
          <Button size="sm" variant="outline" onClick={() => act(`Delay ${delay} s`, () => api.command('SET_DELAY', { delay_s: Number(delay) }))}>Set</Button>
        </Row>
      </Section>

      <Separator />
      <Section title="Reset">
        <Row>
          <Label htmlFor="seed" className="text-xs">Seed</Label>
          <Input id="seed" type="number" value={seed} onChange={(e) => setSeed(e.target.value)} className="h-8 w-20" />
          <Pick value={controller} onChange={setController} items={['BIOHIVE', 'B1_GREEDY', 'B2_OPTIMIZER', 'B3_NO_COOP']}
                label="Controller" width="w-36" />
          <Button size="sm" variant="outline"
                  onClick={() => act('Simulation reset', async () => {
                    await api.control({ action: 'reset', seed: Number.isInteger(Number(seed)) && seed !== '' ? Number(seed) : undefined, controller })
                    qc.invalidateQueries()
                  })}>
            <RotateCcw />Reset
          </Button>
        </Row>
        <p className="text-xs text-muted-foreground">
          {layout.products.length} SKUs, {snap.workers.length} workers. Reset rebuilds the database from the seed.
        </p>
      </Section>
    </div>
  )
}
