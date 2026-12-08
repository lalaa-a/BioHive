import { useState } from 'react'
import { toast } from 'sonner'
import { Plus, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group'
import { api, type Layout } from '@/lib/api'
import type { Priority } from '@/types/contract'

type Line = { sku: string; quantity: number }

export function NewOrderDialog({ layout }: { layout: Layout }) {
  const stocked = layout.products.filter((p) => p.available > 0)
  const [open, setOpen] = useState(false)
  const [lines, setLines] = useState<Line[]>([{ sku: stocked[0]?.sku ?? '', quantity: 1 }])
  const [priority, setPriority] = useState<Priority>('NORMAL')
  const [busy, setBusy] = useState(false)

  const set = (i: number, patch: Partial<Line>) => setLines(lines.map((l, j) => (j === i ? { ...l, ...patch } : l)))

  const submit = async () => {
    setBusy(true)
    try {
      const r = await api.submitOrder({ lines, priority })
      if (r.accepted) {
        toast.success(`${r.order_id} accepted`)
        setOpen(false)
        setLines([{ sku: stocked[0]?.sku ?? '', quantity: 1 }])
      } else {
        toast.error(`${r.order_id} rejected`, { description: r.reason })
      }
    } catch (e) {
      toast.error('Order failed', { description: (e as Error).message })
    } finally {
      setBusy(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm"><Plus />New order</Button>
      </DialogTrigger>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>New order</DialogTitle>
          <DialogDescription>Sent as ORDER_RECEIVED. Stock is reserved by the ledger; an order it cannot cover is rejected.</DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1">
            <Label>Priority</Label>
            <ToggleGroup type="single" variant="outline" size="sm" value={priority}
                         onValueChange={(v) => v && setPriority(v as Priority)}>
              {(['LOW', 'NORMAL', 'HIGH', 'URGENT'] as const).map((p) => <ToggleGroupItem key={p} value={p}>{p}</ToggleGroupItem>)}
            </ToggleGroup>
          </div>
          <div className="space-y-2">
            <Label>Lines</Label>
            {lines.map((l, i) => (
              <div key={i} className="flex items-center gap-2">
                <Select value={l.sku} onValueChange={(sku) => set(i, { sku })}>
                  <SelectTrigger size="sm" className="flex-1" aria-label={`SKU ${i + 1}`}><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {layout.products.map((p) => (
                      <SelectItem key={p.sku} value={p.sku} disabled={p.available <= 0}>
                        {p.sku} · {p.name} ({p.available})
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <Input type="number" min={1} max={50} value={l.quantity} aria-label={`Quantity ${i + 1}`}
                       onChange={(e) => set(i, { quantity: Math.max(1, Math.min(50, Number(e.target.value) || 1)) })}
                       className="h-8 w-20" />
                <Button size="icon-sm" variant="ghost" disabled={lines.length === 1} aria-label="Remove line"
                        onClick={() => setLines(lines.filter((_, j) => j !== i))}><Trash2 /></Button>
              </div>
            ))}
            <Button size="xs" variant="outline" disabled={lines.length >= 10}
                    onClick={() => setLines([...lines, { sku: stocked[0]?.sku ?? '', quantity: 1 }])}>
              <Plus />Add line
            </Button>
          </div>
          <p className="text-xs text-muted-foreground">Availability shown is from when the page loaded.</p>
        </div>
        <DialogFooter>
          <Button onClick={submit} disabled={busy || lines.some((l) => !l.sku)}>Submit order</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
