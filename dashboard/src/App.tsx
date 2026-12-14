import { lazy, Suspense, useEffect, useState, type FormEvent } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useTheme } from 'next-themes'
import { Database, Eye, Hexagon, LogOut, Moon, Network, OctagonX, Pause, Play, ShieldCheck, StepForward, Sun } from 'lucide-react'
import { ControlsPanel, useAction } from '@/components/ControlsPanel'
import { DecisionsView, FeedView } from '@/components/EventsPanel'
import { FloorMap, MapLegend } from '@/components/FloorMap'
import { KpiPanel } from '@/components/KpiPanel'
import { NewOrderDialog } from '@/components/NewOrderDialog'
import { WorkPanel } from '@/components/WorkPanel'
import { ZonesPanel } from '@/components/ZonesPanel'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group'
const Floor3D = lazy(() => import('@/components/Floor3D'))
import { api, fmtTime, SIGNED_OUT, useCanAct, useLayout, useSession, useSnapshot, useStream, type Snapshot } from '@/lib/api'
import { cn } from '@/lib/utils'

const SPEEDS = [0.5, 1, 2, 5, 10, 20]

const Centered = ({ children }: { children: React.ReactNode }) => (
  <div className="flex h-svh items-center justify-center p-4 text-sm text-muted-foreground">{children}</div>
)

/** Hosted, the API asks for a token first (biohive_api/auth.py); locally there is no sign-in. */
export default function App() {
  const session = useSession()
  const qc = useQueryClient()
  useEffect(() => {
    const signedOut = () => qc.invalidateQueries({ queryKey: ['session'] })
    window.addEventListener(SIGNED_OUT, signedOut)
    return () => window.removeEventListener(SIGNED_OUT, signedOut)
  }, [qc])

  if (session.isPending) return <Centered>Connecting…</Centered>
  if (session.error) return <Centered>Cannot reach the BioHive API. Start it with: uvicorn biohive_api.server:app --port 8000</Centered>
  if (!session.data.role) return <SignIn />
  return <Dashboard />
}

function SignIn() {
  const qc = useQueryClient()
  const [token, setToken] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const submit = async (e: FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setError(null)
    try {
      await api.login(token)
      setToken('')
      await qc.invalidateQueries()
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="flex h-svh items-center justify-center bg-background p-4 text-foreground">
      <Card className="w-full max-w-sm p-6">
        <form onSubmit={submit} className="flex flex-col gap-4">
          <div className="flex items-center gap-2">
            <Hexagon className="size-5 text-amber-500" />
            <h1 className="font-semibold">BioHive</h1>
          </div>
          <p className="text-sm text-muted-foreground">
            Sign in with the access token you were given. An operator token can run the floor; a viewer token can only watch.
          </p>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="token">Access token</Label>
            <Input id="token" type="password" autoComplete="current-password" autoFocus required
                   value={token} onChange={(e) => setToken(e.target.value)} />
          </div>
          {error && <p role="alert" className="text-sm text-red-500">{error}</p>}
          <Button type="submit" disabled={busy || !token}>Sign in</Button>
        </form>
      </Card>
    </div>
  )
}

function Dashboard() {
  const canAct = useCanAct()
  const snapQ = useSnapshot()
  const layoutQ = useLayout()
  const stream = useStream()
  const [selected, setSelected] = useState<string | null>(null)
  const [view, setView] = useState<'2d' | '3d'>(() => (localStorage.getItem('biohive.view') === '3d' ? '3d' : '2d'))
  const chooseView = (v: '2d' | '3d') => { setView(v); localStorage.setItem('biohive.view', v) }
  const snap = snapQ.data
  const layout = layoutQ.data

  if (!snap || !layout) {
    return (
      <Centered>
        {snapQ.error || layoutQ.error
          ? 'Cannot reach the BioHive API. Start it with: uvicorn biohive_api.server:app --port 8000'
          : 'Connecting…'}
      </Centered>
    )
  }

  const sel = snap.workers.find((w) => w.id === selected)
  const selAisle = selected ? snap.aisles[selected] : undefined

  return (
    <div className="flex h-svh flex-col bg-background text-foreground">
      <Header snap={snap} layout={layout} offline={!!snapQ.error} />
      {snap.system.error && (
        <div role="alert" className="border-b border-red-500 bg-red-500/15 px-4 py-1.5 text-sm text-red-600 dark:text-red-400">
          The simulation stopped with an error and is paused: <span className="font-mono">{snap.system.error}</span>. Reset, then resume.
        </div>
      )}
      {snapQ.error && (
        <div role="alert" className="border-b border-red-500 bg-red-500/15 px-4 py-1.5 text-sm text-red-600 dark:text-red-400">
          The API is unreachable. What you see is the last known state, not the floor now.
        </div>
      )}
      <main className="grid min-h-0 flex-1 gap-3 p-3 lg:grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)]">
        <Card className="flex min-h-[320px] flex-col gap-2 p-3">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold">Floor</h2>
              <ToggleGroup type="single" variant="outline" size="sm" value={view} aria-label="Floor view"
                           onValueChange={(v) => v && chooseView(v as '2d' | '3d')}>
                <ToggleGroupItem value="2d" className="px-2 text-xs">2D</ToggleGroupItem>
                <ToggleGroupItem value="3d" className="px-2 text-xs">3D</ToggleGroupItem>
              </ToggleGroup>
            </div>
            <MapLegend />
          </div>
          <div className="relative min-h-0 flex-1 overflow-hidden rounded-md">
            {view === '2d' ? (
              <FloorMap layout={layout} snap={snap} selected={selected}
                        onSelect={(id) => setSelected(id === selected ? null : id)} />
            ) : (
              <Suspense fallback={<div className="flex h-full items-center justify-center text-sm text-muted-foreground">Loading 3D…</div>}>
                <Floor3D layout={layout} snap={snap} selected={selected}
                         onSelect={(id) => setSelected(id === selected ? null : id)} />
              </Suspense>
            )}
          </div>
          <div className="min-h-10 rounded-md border bg-muted/30 px-3 py-2 font-mono text-xs">
            {sel ? (
              <span>
                <b>{sel.id}</b> {sel.type} · home {sel.home_zone} · in {sel.zone} · {sel.alive ? sel.status : 'DOWN'} ·{' '}
                {sel.phase} · at {sel.node}{sel.task_id ? ` · task ${sel.task_id}` : ''}
                {sel.battery != null ? ` · battery ${Math.round(sel.battery * 100)}%` : ''} · {sel.distance_m} m walked
                {sel.halted && <span className="text-red-500"> · halted: {sel.halted}</span>}
              </span>
            ) : selected && selAisle ? (
              <span>
                <b>{selected}</b> · occupancy {(selAisle.occupancy * 100).toFixed(0)}%{selAisle.blocked ? ' · blocked' : ''}
                {selAisle.forced ? ' · congestion forced' : ''}
              </span>
            ) : (
              <span className="text-muted-foreground">Click a worker or an aisle for details.{view === '3d' ? ' Drag to orbit, scroll to zoom, right-drag to pan.' : ''}</span>
            )}
          </div>
        </Card>

        <Card className="flex min-h-[420px] flex-col p-3">
          <Tabs defaultValue="work" className="flex min-h-0 flex-1 flex-col">
            <TabsList className="w-full">
              <TabsTrigger value="work">Work</TabsTrigger>
              <TabsTrigger value="zones">Zones</TabsTrigger>
              <TabsTrigger value="events">Events</TabsTrigger>
              <TabsTrigger value="decisions">Decisions</TabsTrigger>
              {canAct && (
                <TabsTrigger value="controls">
                  Controls{snap.stops.length > 0 && <span className="ml-1 size-2 rounded-full bg-red-500" />}
                </TabsTrigger>
              )}
              <TabsTrigger value="kpis">KPIs</TabsTrigger>
            </TabsList>
            <TabsContent value="work" className="min-h-0 flex-1"><WorkPanel snap={snap} /></TabsContent>
            <TabsContent value="zones" className="min-h-0 flex-1">
              <ScrollArea className="h-full"><ZonesPanel snap={snap} /></ScrollArea>
            </TabsContent>
            <TabsContent value="events" className="min-h-0 flex-1">
              <FeedView items={stream.items} connected={stream.connected} />
            </TabsContent>
            <TabsContent value="decisions" className="min-h-0 flex-1"><DecisionsView /></TabsContent>
            {/* Kept mounted while hidden: the operator's picks (worker, zone, aisle, scope, reason) survive tab switches. */}
            {canAct && (
              <TabsContent value="controls" forceMount className="min-h-0 flex-1 data-[state=inactive]:hidden">
                <ScrollArea className="h-full pr-3"><ControlsPanel snap={snap} layout={layout} /></ScrollArea>
              </TabsContent>
            )}
            <TabsContent value="kpis" className="min-h-0 flex-1">
              <ScrollArea className="h-full pr-3"><KpiPanel /></ScrollArea>
            </TabsContent>
          </Tabs>
        </Card>
      </main>
    </div>
  )
}

function Header({ snap, layout, offline }: { snap: Snapshot; layout: NonNullable<ReturnType<typeof useLayout>['data']>; offline: boolean }) {
  const act = useAction()
  const session = useSession().data
  const canAct = session?.role === 'operator'
  const qc = useQueryClient()
  const signOut = async () => {
    await api.logout().catch(() => undefined)
    await qc.resetQueries({ queryKey: ['session'] })            // shows the sign-in screen
    qc.removeQueries({ predicate: (q) => q.queryKey[0] !== 'session' })   // nothing of this session stays in memory
  }
  const { resolvedTheme, setTheme } = useTheme()
  const s = snap.system
  const allStopped = snap.stops.some((x) => x.scope === 'ALL')
  const open = Object.entries(snap.order_counts)
    .filter(([k]) => !['READY_FOR_DISPATCH', 'DISPATCHED', 'CANCELLED', 'FAILED'].includes(k))
    .reduce((n, [, v]) => n + v, 0)

  return (
    <header className={cn('flex flex-wrap items-center gap-x-4 gap-y-2 border-b px-4 py-2', allStopped && 'bg-red-500/10')}>
      <div className="flex items-center gap-2">
        <Hexagon className="size-5 text-amber-500" />
        <span className="font-semibold">BioHive</span>
        <Badge variant="outline" className="font-mono text-[10px]">{s.controller}</Badge>
      </div>

      <div className="font-mono text-lg tabular-nums" title="Simulated time">{fmtTime(s.sim_time)}</div>

      {canAct && <div className="flex items-center gap-1">
        <Button size="icon-sm" variant="outline" aria-label={s.paused ? 'Resume' : 'Pause'}
                onClick={() => act(s.paused ? 'Resumed' : 'Paused', () => api.control({ action: s.paused ? 'resume' : 'pause' }))}>
          {s.paused ? <Play /> : <Pause />}
        </Button>
        <Button size="icon-sm" variant="outline" aria-label="Step one tick" disabled={!s.paused}
                onClick={() => act('Stepped', () => api.control({ action: 'step' }))}>
          <StepForward />
        </Button>
        <ToggleGroup type="single" variant="outline" size="sm" value={String(s.speed)} aria-label="Speed"
                     onValueChange={(v) => v && act(`Speed ${v}×`, () => api.control({ action: 'speed', speed: Number(v) }))}>
          {SPEEDS.map((x) => <ToggleGroupItem key={x} value={String(x)} className="px-2 font-mono text-xs">{x}×</ToggleGroupItem>)}
        </ToggleGroup>
      </div>}
      {session?.role === 'viewer' && (
        <Badge variant="secondary" className="gap-1"><Eye className="size-3" />View only{s.paused ? ' · paused' : ` · ${s.speed}×`}</Badge>
      )}

      <div className="flex items-center gap-3 text-xs text-muted-foreground">
        <span><b className="text-foreground">{open}</b> open orders</span>
        <span><b className="text-foreground">{snap.order_counts.READY_FOR_DISPATCH ?? 0}</b> ready</span>
        <span><b className="text-foreground">{snap.order_counts.DISPATCHED ?? 0}</b> dispatched</span>
        <Indicator ok={s.coordinator_alive} icon={<Network className="size-3.5" />} label={`coordinator ${s.coordinator_alive ? s.coordinator_mode.toLowerCase() : 'down'}`} />
        <Indicator ok={s.ledger_available} icon={<Database className="size-3.5" />} label={s.ledger_available ? 'ledger' : 'ledger down'} />
        {s.bus_loss > 0 && <span className="text-amber-500">loss {(s.bus_loss * 100).toFixed(0)}%</span>}
        {s.partitions.length > 0 && <span className="text-amber-500">partitioned {s.partitions.join(', ')}</span>}
        {s.invariant_violations > 0 && <span className="font-semibold text-red-500">{s.invariant_violations} invariant violations</span>}
        {offline && <span className="font-semibold text-red-500">API unreachable</span>}
      </div>

      <div className="ml-auto flex items-center gap-2">
        {canAct && <NewOrderDialog layout={layout} />}
        {!canAct ? null : allStopped ? (
          <Button size="sm" variant="outline" className="border-red-500 text-red-500"
                  onClick={() => act('All-stop cleared', () => api.safety('clear', { scope: 'ALL' }))}>
            <ShieldCheck />Clear all-stop
          </Button>
        ) : (
          <Button size="sm" variant="destructive"
                  onClick={() => act('Safety stop: everything', () => api.safety('stop', { scope: 'ALL', reason: 'OPERATOR' }))}>
            <OctagonX />Stop all
          </Button>
        )}
        <Button size="icon-sm" variant="ghost" aria-label="Toggle theme"
                onClick={() => setTheme(resolvedTheme === 'dark' ? 'light' : 'dark')}>
          {resolvedTheme === 'dark' ? <Sun /> : <Moon />}
        </Button>
        {session?.auth && (
          <Button size="icon-sm" variant="ghost" aria-label="Sign out" onClick={signOut}><LogOut /></Button>
        )}
      </div>
    </header>
  )
}

const Indicator = ({ ok, icon, label }: { ok: boolean; icon: React.ReactNode; label: string }) => (
  <span className={cn('flex items-center gap-1', ok ? 'text-emerald-600 dark:text-emerald-400' : 'font-semibold text-red-500')}>
    {icon}{label}
  </span>
)
