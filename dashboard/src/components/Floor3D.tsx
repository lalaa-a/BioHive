// The floor in 3D: the same layout and snapshot as the 2D map, drawn as a warehouse.
// Loaded on demand (React.lazy), so three.js only downloads when someone opens the 3D view.
import { createContext, useContext, useLayoutEffect, useMemo, useRef, useState, type ComponentProps } from 'react'
import { Canvas, useFrame, useThree, type ThreeEvent } from '@react-three/fiber'
import { Html, OrbitControls } from '@react-three/drei'
import { useTheme } from 'next-themes'
import * as THREE from 'three'
import type { Layout, Snapshot, WorkerView } from '@/lib/api'
import { floorGeometry, placeWorkers, stopSets, ZONE_COLOR } from '@/lib/floor'
import { WORKER_COLOR } from '@/lib/status'

type Props = { layout: Layout; snap: Snapshot; selected?: string | null; onSelect?: (id: string) => void }

const RED = '#ef4444'
const AMBER = '#f59e0b'
const RACK_H = 3.2
const AISLE_HALF = 3            // an aisle runs 6 m along the map's y axis
const RACK_OFFSET = 1.3         // racks stand either side of the walkway

const THEMES = {
  dark: { bg: '#0d0f14', floor: '#2b2e35', grid: '#33363e', lane: '#d1d5db', label: 'text-neutral-200' },
  light: { bg: '#e6e9ee', floor: '#c4c8cf', grid: '#aeb4be', lane: '#ffffff', label: 'text-neutral-800' },
}

// drei's Html attaches to the canvas's parent element. A label that mounts before the canvas is attached
// creates its React root twice, and the deferred unmount of the first root empties the second, so that
// label stays blank. Labels therefore wait until the canvas reports it is created.
const LabelsReady = createContext(false)

function Label(props: ComponentProps<typeof Html>) {
  return useContext(LabelsReady) ? <Html zIndexRange={[20, 0]} className="pointer-events-none" {...props} /> : null
}

export default function Floor3D({ layout, snap, selected, onSelect }: Props) {
  const [ready, setReady] = useState(false)
  const { resolvedTheme } = useTheme()
  const theme = THEMES[resolvedTheme === 'light' ? 'light' : 'dark']
  const geo = useMemo(() => floorGeometry(layout, 6), [layout])
  const cx = (geo.box.x0 + geo.box.x1) / 2
  const cy = (geo.box.y0 + geo.box.y1) / 2
  // Map metres (x, y) to the 3D floor (x, z), centred on the origin.
  const P = (x: number, y: number): [number, number] => [x - cx, y - cy]
  const W = geo.box.x1 - geo.box.x0
  const D = geo.box.y1 - geo.box.y0
  const stopped = useMemo(() => stopSets(snap.stops), [snap.stops])
  const congested = useMemo(() => new Set(snap.zones.flatMap((z) => z.congested)), [snap.zones])
  const zoneView = useMemo(() => new Map(snap.zones.map((z) => [z.zone, z])), [snap.zones])
  const aisles = layout.locations.filter((l) => l.type === 'AISLE')
  const placed = useMemo(() => placeWorkers(snap.workers, 1.3), [snap.workers])

  return (
    <Canvas shadows="percentage" dpr={[1, 2]} camera={{ position: [0, 36, 38], fov: 38, near: 0.5, far: 400 }}
            aria-label="Warehouse floor in 3D" onCreated={() => setReady(true)}>
      <LabelsReady.Provider value={ready}>
      <color attach="background" args={[theme.bg]} />
      <fog attach="fog" args={[theme.bg, 90, 170]} />
      <hemisphereLight args={['#f5f7ff', '#3a3d45', 0.9]} />
      <directionalLight position={[25, 40, 18]} intensity={1.6} castShadow
                        shadow-mapSize={[2048, 2048]} shadow-camera-left={-50} shadow-camera-right={50}
                        shadow-camera-top={40} shadow-camera-bottom={-40} shadow-bias={-0.0004} />
      <OrbitControls makeDefault enableDamping target={[0, 0, 0]} maxPolarAngle={Math.PI / 2.15}
                     minDistance={8} maxDistance={130} />
      <FitCamera w={W} d={D} />

      {/* concrete floor with a faint grid */}
      <mesh rotation-x={-Math.PI / 2} receiveShadow>
        <planeGeometry args={[400, 400]} />
        <meshStandardMaterial color={theme.floor} roughness={0.95} />
      </mesh>
      <gridHelper args={[Math.ceil(W + 20), Math.ceil(W + 20), theme.grid, theme.grid]} position={[0, 0.005, 0]} />

      {/* travel lanes between hubs, aisles and packing */}
      {geo.edges.map((e) => {
        const a = geo.at.get(e.from_node)!
        const b = geo.at.get(e.to_node)!
        const [ax, az] = P(a.x, a.y)
        const [bx, bz] = P(b.x, b.y)
        const len = Math.hypot(bx - ax, bz - az)
        return (
          <mesh key={`${e.from_node}-${e.to_node}`} position={[(ax + bx) / 2, 0.012, (az + bz) / 2]}
                rotation={[-Math.PI / 2, 0, -Math.atan2(bz - az, bx - ax)]} receiveShadow>
            <planeGeometry args={[len, e.narrow ? 0.18 : 0.3]} />
            <meshStandardMaterial color={e.narrow ? AMBER : theme.lane} transparent opacity={e.narrow ? 0.55 : 0.35} />
          </mesh>
        )
      })}

      {geo.zones.map((z) => (
        <Zone key={z.id} id={z.id} box={z} P={P} stopped={stopped.zones.has(z.id)} alive={zoneView.get(z.id)?.alive ?? true}
              mode={zoneView.get(z.id)?.mode} labelClass={theme.label} />
      ))}

      <Racks aisles={aisles.map((a) => ({ id: a.location_id, p: P(a.x, a.y) }))} />
      {aisles.map((a) => (
        <AisleState key={a.location_id} id={a.location_id} p={P(a.x, a.y)} state={snap.aisles[a.location_id]}
                    congested={congested.has(a.location_id)} stopped={stopped.aisles.has(a.location_id)}
                    selected={selected === a.location_id} onSelect={onSelect} labelClass={theme.label} />
      ))}

      {layout.locations.filter((l) => l.type === 'ZONE_HUB').map((l) => (
        <Hub key={l.location_id} id={l.location_id} p={P(l.x, l.y)} labelClass={theme.label} />
      ))}
      {layout.locations.filter((l) => l.type === 'PACKING').map((l) => (
        <PackStation key={l.location_id} p={P(l.x, l.y)} labelClass={theme.label} />
      ))}

      {placed.map(({ w, x, y }) => (
        <Worker key={w.id} w={w} target={P(x, y)} stopped={stopped.workers.has(w.id) || !!w.halted}
                selected={selected === w.id} onSelect={onSelect} />
      ))}

      {stopped.all && <AllStop w={W} d={D} />}
      </LabelsReady.Provider>
    </Canvas>
  )
}

/** Frame the whole floor from the south-east at about 45°, for whatever shape the panel has. */
function FitCamera({ w, d }: { w: number; d: number }) {
  const { camera, size } = useThree()
  const aspect = size.width / Math.max(size.height, 1)
  useLayoutEffect(() => {
    const cam = camera as THREE.PerspectiveCamera
    const v = Math.tan(THREE.MathUtils.degToRad(cam.fov) / 2)
    // Seen at 45°, the floor's depth shrinks by about cos 45°; leave a little margin.
    const dist = 1.08 * Math.max((d * 0.75) / 2 / v, w / 2 / (v * aspect)) + 6
    const dir = new THREE.Vector3(0, 0.78, 0.62).normalize()
    cam.position.copy(dir.multiplyScalar(dist))
    cam.lookAt(0, 0, 0)
    cam.updateProjectionMatrix()
  }, [camera, aspect, w, d])
  return null
}

/* ------------------------------------------------------------------ zones */

function Zone({ id, box, P, stopped, alive, mode, labelClass }: {
  id: string; box: { x0: number; y0: number; x1: number; y1: number }; P: (x: number, y: number) => [number, number]
  stopped: boolean; alive: boolean; mode?: string; labelClass: string
}) {
  const [x0, z0] = P(box.x0, box.y0)
  const [x1, z1] = P(box.x1, box.y1)
  const w = x1 - x0
  const d = z1 - z0
  const tape = stopped ? RED : '#facc15'
  const t = 0.18
  return (
    <group>
      <mesh rotation-x={-Math.PI / 2} position={[(x0 + x1) / 2, 0.008, (z0 + z1) / 2]} receiveShadow>
        <planeGeometry args={[w, d]} />
        <meshStandardMaterial color={ZONE_COLOR[id] ?? '#888'} transparent opacity={alive ? 0.16 : 0.05} />
      </mesh>
      {/* floor tape around the zone */}
      {[
        [(x0 + x1) / 2, z0, w, t], [(x0 + x1) / 2, z1, w, t], [x0, (z0 + z1) / 2, t, d], [x1, (z0 + z1) / 2, t, d],
      ].map(([x, z, sx, sz], i) => (
        <mesh key={i} position={[x, 0.02, z]} receiveShadow>
          <boxGeometry args={[sx, 0.02, sz]} />
          <meshStandardMaterial color={tape} emissive={stopped ? RED : '#000'} emissiveIntensity={stopped ? 0.6 : 0} />
        </mesh>
      ))}
      {stopped && (
        // translucent safety curtain: nobody enters until SAFETY_CLEAR
        <mesh position={[(x0 + x1) / 2, 1.4, (z0 + z1) / 2]}>
          <boxGeometry args={[w, 2.8, d]} />
          <meshStandardMaterial color={RED} transparent opacity={0.13} depthWrite={false} side={THREE.DoubleSide} />
        </mesh>
      )}
      <Label position={[(x0 + x1) / 2, 0.1, z0 < 0 ? z0 - 1.4 : z1 + 1.4]} center>
        <div className={`whitespace-nowrap text-sm font-semibold ${stopped ? 'text-red-500' : labelClass}`}
             style={{ opacity: alive ? 0.9 : 0.5 }}>
          Zone {id}{mode && mode !== 'NORMAL' ? ` · ${mode}` : ''}{stopped ? ' · STOP' : ''}
        </div>
      </Label>
    </group>
  )
}

/* ------------------------------------------------------------------ racking (static, instanced) */

type Item = { p: [number, number, number]; s: [number, number, number]; c?: string }

function rng(seed: string) {
  let h = 2166136261
  for (const ch of seed) h = Math.imul(h ^ ch.charCodeAt(0), 16777619)
  return () => {
    h = Math.imul(h ^ (h >>> 15), 2246822507)
    h = Math.imul(h ^ (h >>> 13), 3266489909)
    return ((h ^= h >>> 16) >>> 0) / 4294967296
  }
}

const CARDBOARD = ['#b98b5a', '#c49a6c', '#a87a4b', '#d2b48c', '#9c6f44']

function Racks({ aisles }: { aisles: { id: string; p: [number, number] }[] }) {
  const parts = useMemo(() => {
    const posts: Item[] = []
    const beams: Item[] = []
    const decks: Item[] = []
    const boxes: Item[] = []
    const levels = [0.12, 1.15, 2.15]
    for (const { id, p: [ax, az] } of aisles) {
      const r = rng(id)
      for (const side of [-1, 1]) {
        const xr = ax + side * RACK_OFFSET
        for (const zf of [-3, -1, 1, 3]) for (const xo of [-0.45, 0.45]) {
          posts.push({ p: [xr + xo, RACK_H / 2, az + zf], s: [0.08, RACK_H, 0.08] })
        }
        for (const h of [...levels, 3.1]) for (const xo of [-0.45, 0.45]) {
          beams.push({ p: [xr + xo, h, az], s: [0.07, 0.1, AISLE_HALF * 2] })
        }
        for (const h of levels) {
          decks.push({ p: [xr, h + 0.06, az], s: [0.9, 0.03, AISLE_HALF * 2] })
          for (const bay of [-2, 0, 2]) {
            const n = 1 + Math.floor(r() * 3)
            for (let i = 0; i < n; i++) {
              const bw = 0.45 + r() * 0.3
              const bh = 0.3 + r() * 0.45
              const bd = 0.55 + r() * 0.25
              const z = az + bay - 0.65 + (i + 0.5) * (1.3 / n) + (r() - 0.5) * 0.1
              boxes.push({ p: [xr + (r() - 0.5) * 0.1, h + 0.075 + bh / 2, z], s: [bd, bh, bw],
                           c: CARDBOARD[Math.floor(r() * CARDBOARD.length)] })
            }
          }
        }
      }
    }
    return { posts, beams, decks, boxes }
  }, [aisles])

  return (
    <>
      <Instanced items={parts.posts} color="#1d4ed8" metalness={0.4} roughness={0.5} />
      <Instanced items={parts.beams} color="#ea580c" metalness={0.3} roughness={0.5} />
      <Instanced items={parts.decks} color="#9ca3af" metalness={0.5} roughness={0.6} />
      <Instanced items={parts.boxes} color="#ffffff" roughness={0.9} />
    </>
  )
}

/** One draw call for many boxes: unit cubes moved and scaled per instance, coloured per instance if given. */
function Instanced({ items, color, metalness = 0, roughness = 0.8 }:
  { items: Item[]; color: string; metalness?: number; roughness?: number }) {
  const ref = useRef<THREE.InstancedMesh>(null)
  useLayoutEffect(() => {
    const mesh = ref.current
    if (!mesh) return
    const m = new THREE.Matrix4()
    const q = new THREE.Quaternion()
    const c = new THREE.Color()
    items.forEach((it, i) => {
      m.compose(new THREE.Vector3(...it.p), q, new THREE.Vector3(...it.s))
      mesh.setMatrixAt(i, m)
      if (it.c) mesh.setColorAt(i, c.set(it.c))
    })
    mesh.instanceMatrix.needsUpdate = true
    if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true
    mesh.computeBoundingSphere()
  }, [items])
  return (
    <instancedMesh ref={ref} args={[undefined, undefined, items.length]} castShadow receiveShadow>
      <boxGeometry />
      <meshStandardMaterial color={color} metalness={metalness} roughness={roughness} />
    </instancedMesh>
  )
}

/* ------------------------------------------------------------------ aisle state (live) */

function AisleState({ id, p: [ax, az], state, congested, stopped, selected, onSelect, labelClass }: {
  id: string; p: [number, number]; state?: { occupancy: number; blocked: boolean; forced: boolean }
  congested: boolean; stopped: boolean; selected: boolean; onSelect?: (id: string) => void; labelClass: string
}) {
  const occ = Math.min(state?.occupancy ?? 0, 1)
  const hot = congested || !!state?.forced
  const glow = useRef<THREE.MeshStandardMaterial>(null)
  useFrame(({ clock }) => {
    if (glow.current) glow.current.emissiveIntensity = hot ? 0.5 + 0.35 * Math.sin(clock.elapsedTime * 4) : 0
  })
  const fill = new THREE.Color('#64748b').lerp(new THREE.Color(AMBER), occ)
  const click = (e: ThreeEvent<MouseEvent>) => { e.stopPropagation(); onSelect?.(id) }
  return (
    <group>
      {/* the walkway between the two racks: colour shows occupancy, it pulses amber when congested */}
      <mesh position={[ax, 0.025, az]} onClick={click} receiveShadow>
        <boxGeometry args={[1.6, 0.02, AISLE_HALF * 2]} />
        <meshStandardMaterial ref={glow} color={fill} emissive={AMBER} emissiveIntensity={0} transparent
                              opacity={0.35 + occ * 0.5} />
      </mesh>
      {selected && (
        <mesh position={[ax, 0.04, az]}>
          <boxGeometry args={[3.9, 0.01, AISLE_HALF * 2 + 0.6]} />
          <meshBasicMaterial color="#ffffff" transparent opacity={0.25} />
        </mesh>
      )}
      {state?.blocked && <Barrier x={ax} z={az - AISLE_HALF - 0.4} />}
      {state?.blocked && <Barrier x={ax} z={az + AISLE_HALF + 0.4} />}
      {stopped && (
        <mesh position={[ax, RACK_H / 2 + 0.1, az]}>
          <boxGeometry args={[3.8, RACK_H + 0.4, AISLE_HALF * 2 + 0.8]} />
          <meshStandardMaterial color={RED} transparent opacity={0.2} depthWrite={false} />
        </mesh>
      )}
      <Label position={[ax, 0.05, az + (az < 0 ? -AISLE_HALF - 1.1 : AISLE_HALF + 1.1)]} center>
        <div className={`whitespace-nowrap font-mono text-[10px] ${stopped || state?.blocked ? 'text-red-500' : labelClass}`}
             style={{ opacity: 0.75 }}>{id}</div>
      </Label>
    </group>
  )
}

/** Red and white striped barrier across an aisle end. */
function Barrier({ x, z }: { x: number; z: number }) {
  return (
    <group position={[x, 0, z]}>
      {[-0.85, 0.85].map((dx) => (
        <mesh key={dx} position={[dx, 0.5, 0]} castShadow>
          <cylinderGeometry args={[0.05, 0.05, 1, 8]} />
          <meshStandardMaterial color="#e5e7eb" />
        </mesh>
      ))}
      {Array.from({ length: 6 }, (_, i) => (
        <mesh key={i} position={[-0.75 + i * 0.3, 0.9, 0]} castShadow>
          <boxGeometry args={[0.3, 0.14, 0.06]} />
          <meshStandardMaterial color={i % 2 ? '#f9fafb' : RED} />
        </mesh>
      ))}
    </group>
  )
}

/* ------------------------------------------------------------------ hubs and packing */

function Hub({ id, p: [x, z], labelClass }: { id: string; p: [number, number]; labelClass: string }) {
  return (
    <group position={[x, 0, z]}>
      <mesh position={[0, 0.03, 0]} receiveShadow>
        <cylinderGeometry args={[1.5, 1.5, 0.05, 32]} />
        <meshStandardMaterial color="#374151" />
      </mesh>
      <mesh position={[0, 0.06, 0]} rotation-x={-Math.PI / 2}>
        <ringGeometry args={[1.25, 1.4, 32]} />
        <meshStandardMaterial color="#f9fafb" />
      </mesh>
      {/* charging cabinet beside the hub */}
      <mesh position={[-1.9, 0.7, -1.2]} castShadow>
        <boxGeometry args={[0.6, 1.4, 0.4]} />
        <meshStandardMaterial color="#334155" metalness={0.3} />
      </mesh>
      <mesh position={[-1.9, 1.1, -0.99]}>
        <boxGeometry args={[0.35, 0.18, 0.02]} />
        <meshStandardMaterial color="#06b6d4" emissive="#06b6d4" emissiveIntensity={1.2} />
      </mesh>
      <Label position={[0, 0.1, 2.2]} center>
        <div className={`whitespace-nowrap font-mono text-[10px] ${labelClass}`} style={{ opacity: 0.75 }}>{id}</div>
      </Label>
    </group>
  )
}

function PackStation({ p: [x, z], labelClass }: { p: [number, number]; labelClass: string }) {
  return (
    <group position={[x, 0, z]}>
      {/* packing bench */}
      <mesh position={[0, 0.45, -0.9]} castShadow receiveShadow>
        <boxGeometry args={[5, 0.9, 1.4]} />
        <meshStandardMaterial color="#d6d3d1" roughness={0.7} />
      </mesh>
      {/* roller conveyor out of the station */}
      <mesh position={[0, 0.7, 0.9]} castShadow receiveShadow>
        <boxGeometry args={[5, 0.12, 1]} />
        <meshStandardMaterial color="#6b7280" metalness={0.6} roughness={0.4} />
      </mesh>
      {Array.from({ length: 12 }, (_, i) => (
        <mesh key={i} position={[-2.3 + i * 0.42, 0.79, 0.9]} rotation-x={Math.PI / 2}>
          <cylinderGeometry args={[0.05, 0.05, 0.95, 10]} />
          <meshStandardMaterial color="#d1d5db" metalness={0.8} roughness={0.3} />
        </mesh>
      ))}
      {[[-1.4, 0.4], [0.3, 0.3], [1.6, 0.35]].map(([bx, s], i) => (
        <mesh key={i} position={[bx, 0.84 + s / 2, 0.9]} castShadow>
          <boxGeometry args={[s * 1.4, s, s * 1.2]} />
          <meshStandardMaterial color={CARDBOARD[i]} roughness={0.9} />
        </mesh>
      ))}
      <Label position={[0, 1.9, -0.9]} center>
        <div className={`whitespace-nowrap text-xs font-semibold ${labelClass}`}>PACK</div>
      </Label>
    </group>
  )
}

/* ------------------------------------------------------------------ workers */

function Worker({ w, target, stopped, selected, onSelect }: {
  w: WorkerView; target: [number, number]; stopped: boolean; selected: boolean; onSelect?: (id: string) => void
}) {
  const ref = useRef<THREE.Group>(null)
  const ring = useRef<THREE.Mesh>(null)
  const first = useRef(true)
  // Snapshots arrive about every 400 ms: glide towards the latest position and face the way of travel.
  useFrame(({ clock }, dt) => {
    const g = ref.current
    if (!g) return
    if (first.current) {
      g.position.set(target[0], 0, target[1])
      first.current = false
    }
    const dx = target[0] - g.position.x
    const dz = target[1] - g.position.z
    const k = 1 - Math.exp(-dt * 7)
    g.position.x += dx * k
    g.position.z += dz * k
    if (Math.hypot(dx, dz) > 0.05) {
      const want = Math.atan2(dx, dz)
      let diff = want - g.rotation.y
      diff = Math.atan2(Math.sin(diff), Math.cos(diff))
      g.rotation.y += diff * Math.min(1, dt * 8)
    }
    if (ring.current) ring.current.scale.setScalar(1 + 0.12 * Math.sin(clock.elapsedTime * 5))
  })
  const color = w.alive ? (WORKER_COLOR[w.status] ?? '#888') : '#525252'
  const fade = w.alive ? 1 : 0.4
  const click = (e: ThreeEvent<MouseEvent>) => { e.stopPropagation(); onSelect?.(w.id) }

  return (
    <group ref={ref} onClick={click}>
      {w.type === 'AMR' ? <Robot color={color} fade={fade} carrying={!!w.task_id} /> : <Person color={color} fade={fade} />}
      {/* a generous invisible hit area, so a small figure is easy to click */}
      <mesh position={[0, 1, 0]}>
        <cylinderGeometry args={[0.8, 0.8, 2.2, 12]} />
        <meshBasicMaterial transparent opacity={0} depthWrite={false} />
      </mesh>
      {stopped && (
        <mesh ref={ring} rotation-x={-Math.PI / 2} position={[0, 0.06, 0]}>
          <torusGeometry args={[0.75, 0.06, 8, 32]} />
          <meshStandardMaterial color={RED} emissive={RED} emissiveIntensity={0.8} />
        </mesh>
      )}
      {selected && (
        <mesh rotation-x={-Math.PI / 2} position={[0, 0.05, 0]}>
          <torusGeometry args={[0.95, 0.04, 8, 32]} />
          <meshBasicMaterial color="#ffffff" />
        </mesh>
      )}
      <Label position={[0, w.type === 'AMR' ? 1.1 : 2.25, 0]} center>
        <div className="whitespace-nowrap rounded px-1 font-mono text-[9px] font-bold text-white"
             style={{ background: stopped ? RED : color, opacity: w.alive ? 0.95 : 0.6 }}>
          {w.alive ? w.id : `${w.id} ✕`}
        </div>
      </Label>
    </group>
  )
}

function Person({ color, fade }: { color: string; fade: number }) {
  const t = fade < 1
  return (
    <group>
      {[-0.11, 0.11].map((x) => (
        <mesh key={x} position={[x, 0.42, 0]} castShadow>
          <cylinderGeometry args={[0.08, 0.07, 0.84, 10]} />
          <meshStandardMaterial color="#374151" transparent={t} opacity={fade} />
        </mesh>
      ))}
      {/* hi-vis vest in the status colour */}
      <mesh position={[0, 1.12, 0]} castShadow>
        <capsuleGeometry args={[0.22, 0.45, 6, 12]} />
        <meshStandardMaterial color={color} transparent={t} opacity={fade} />
      </mesh>
      <mesh position={[0, 1.62, 0]} castShadow>
        <sphereGeometry args={[0.15, 16, 12]} />
        <meshStandardMaterial color="#e0b48a" transparent={t} opacity={fade} />
      </mesh>
      {/* hard hat */}
      <mesh position={[0, 1.68, 0]} castShadow>
        <sphereGeometry args={[0.17, 16, 8, 0, Math.PI * 2, 0, Math.PI / 2]} />
        <meshStandardMaterial color="#facc15" transparent={t} opacity={fade} />
      </mesh>
    </group>
  )
}

function Robot({ color, fade, carrying }: { color: string; fade: number; carrying: boolean }) {
  const t = fade < 1
  return (
    <group>
      <mesh position={[0, 0.24, 0]} castShadow>
        <boxGeometry args={[0.75, 0.3, 1]} />
        <meshStandardMaterial color="#1f2937" metalness={0.4} roughness={0.5} transparent={t} opacity={fade} />
      </mesh>
      <mesh position={[0, 0.42, 0]} castShadow>
        <boxGeometry args={[0.68, 0.06, 0.92]} />
        <meshStandardMaterial color={color} transparent={t} opacity={fade} />
      </mesh>
      {[[-0.36, 0.33], [0.36, 0.33], [-0.36, -0.33], [0.36, -0.33]].map(([x, z]) => (
        <mesh key={`${x}${z}`} position={[x, 0.1, z]} rotation-z={Math.PI / 2}>
          <cylinderGeometry args={[0.1, 0.1, 0.08, 14]} />
          <meshStandardMaterial color="#0b0b0b" />
        </mesh>
      ))}
      {/* status beacon */}
      <mesh position={[0.25, 0.52, 0.38]}>
        <cylinderGeometry args={[0.06, 0.06, 0.12, 12]} />
        <meshStandardMaterial color={color} emissive={color} emissiveIntensity={fade < 1 ? 0 : 1.5} />
      </mesh>
      {carrying && (
        <mesh position={[0, 0.66, -0.05]} castShadow>
          <boxGeometry args={[0.5, 0.42, 0.55]} />
          <meshStandardMaterial color="#c49a6c" roughness={0.9} transparent={t} opacity={fade} />
        </mesh>
      )}
    </group>
  )
}

/* ------------------------------------------------------------------ all-stop */

function AllStop({ w, d }: { w: number; d: number }) {
  const mat = useRef<THREE.MeshStandardMaterial>(null)
  useFrame(({ clock }) => {
    if (mat.current) mat.current.opacity = 0.12 + 0.06 * Math.sin(clock.elapsedTime * 3)
  })
  return (
    <group>
      <mesh position={[0, 2, 0]}>
        <boxGeometry args={[w, 4, d]} />
        <meshStandardMaterial ref={mat} color={RED} transparent opacity={0.14} depthWrite={false} side={THREE.BackSide} />
      </mesh>
      <Label position={[0, 5, -d / 2]} center>
        <div className="whitespace-nowrap rounded bg-red-600 px-3 py-1 text-sm font-bold text-white shadow">SAFETY STOP · ALL</div>
      </Label>
    </group>
  )
}

