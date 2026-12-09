import { Badge } from '@/components/ui/badge'
import { toneClass } from '@/lib/status'
import { cn } from '@/lib/utils'

export function StateBadge({ value, className }: { value: string | null | undefined; className?: string }) {
  if (!value) return <span className="text-muted-foreground">–</span>
  return (
    <Badge variant="outline" className={cn('h-5 rounded-sm px-1.5 font-mono text-[10px]', toneClass(value), className)}>
      {value}
    </Badge>
  )
}
