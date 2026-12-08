// One colour per state, used by the map, the tables and the legend.
export const WORKER_COLOR: Record<string, string> = {
  AVAILABLE: '#22c55e',
  ASSIGNED: '#3b82f6',
  IN_PROGRESS: '#8b5cf6',
  PAUSED: '#f59e0b',
  CHARGING: '#06b6d4',
  BREAK: '#a3a3a3',
  OFFLINE: '#525252',
  UNAVAILABLE: '#525252',
}

const TONE: Record<string, string> = {
  green: 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border-emerald-500/30',
  blue: 'bg-blue-500/15 text-blue-600 dark:text-blue-400 border-blue-500/30',
  violet: 'bg-violet-500/15 text-violet-600 dark:text-violet-400 border-violet-500/30',
  amber: 'bg-amber-500/15 text-amber-700 dark:text-amber-400 border-amber-500/30',
  red: 'bg-red-500/15 text-red-600 dark:text-red-400 border-red-500/30',
  cyan: 'bg-cyan-500/15 text-cyan-700 dark:text-cyan-400 border-cyan-500/30',
  gray: 'bg-muted text-muted-foreground border-border',
}

const STATE_TONE: Record<string, keyof typeof TONE> = {
  // tasks
  CREATED: 'gray', AVAILABLE: 'gray', ADVERTISED: 'cyan', BIDDING: 'cyan', RESERVED: 'blue', ACCEPTED: 'blue',
  IN_PROGRESS: 'violet', ON_HOLD: 'amber', COMPLETED: 'green', CANCELLED: 'gray', FAILED: 'red',
  // orders
  RECEIVED: 'gray', VALIDATED: 'gray', PLANNED: 'blue', PICKING: 'violet', PARTIALLY_PICKED: 'violet',
  CONSOLIDATING: 'violet', PACKING: 'violet', READY_FOR_DISPATCH: 'green', DISPATCHED: 'green',
  // agent modes and priorities
  NORMAL: 'green', AUTONOMOUS: 'amber', DEGRADED: 'amber', CUSTODY: 'cyan', OFFLINE: 'red',
  LOW: 'gray', HIGH: 'amber', URGENT: 'red',
  // workers
  PAUSED: 'amber', CHARGING: 'cyan', BREAK: 'gray', UNAVAILABLE: 'red',
}

export const toneClass = (state: string) => TONE[STATE_TONE[state] ?? 'gray']
