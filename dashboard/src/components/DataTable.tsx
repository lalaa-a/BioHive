import { ArrowDown, ArrowUp } from 'lucide-react'
import {
  createSortedRowModel,
  rowSortingFeature,
  sortFns,
  tableFeatures,
  useTable,
  type ColumnDef,
  type RowData,
  type SortingState,
} from '@tanstack/react-table'
import { useState } from 'react'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { cn } from '@/lib/utils'

export const features = tableFeatures({
  rowSortingFeature,
  sortedRowModel: createSortedRowModel(),
  sortFns,
})

export type Columns<T extends RowData> = Array<ColumnDef<typeof features, T>>

type Props<T extends RowData> = {
  data: T[]
  columns: Columns<T>
  rowId: (row: T) => string
  initialSort?: SortingState
  onRowClick?: (row: T) => void
  selectedId?: string | null
  empty?: string
}

/** A sortable table on the shadcn primitives. Rows keep their identity across polls, so sorting holds. */
export function DataTable<T extends RowData>({ data, columns, rowId, initialSort = [], onRowClick, selectedId, empty }: Props<T>) {
  const [sorting, setSorting] = useState<SortingState>(initialSort)
  const table = useTable({
    features,
    columns,
    data,
    getRowId: (row) => rowId(row),
    state: { sorting },
    onSortingChange: setSorting,
  })
  const rows = table.getRowModel().rows

  return (
    <Table className="text-xs">
      <TableHeader className="sticky top-0 z-10 bg-card">
        {table.getHeaderGroups().map((hg) => (
          <TableRow key={hg.id}>
            {hg.headers.map((header) => {
              const dir = header.column.getIsSorted()
              return (
                <TableHead key={header.id} className="h-8 px-2">
                  {header.isPlaceholder ? null : (
                    <button type="button" className="inline-flex items-center gap-1 hover:text-foreground"
                            onClick={header.column.getToggleSortingHandler()}>
                      <table.FlexRender header={header} />
                      {dir === 'asc' && <ArrowUp className="size-3" />}
                      {dir === 'desc' && <ArrowDown className="size-3" />}
                    </button>
                  )}
                </TableHead>
              )
            })}
          </TableRow>
        ))}
      </TableHeader>
      <TableBody>
        {rows.length === 0 ? (
          <TableRow>
            <TableCell colSpan={columns.length} className="h-16 text-center text-muted-foreground">
              {empty ?? 'Nothing yet.'}
            </TableCell>
          </TableRow>
        ) : (
          rows.map((row) => (
            <TableRow key={row.id} data-state={selectedId === row.id ? 'selected' : undefined}
                      className={cn(onRowClick && 'cursor-pointer')}
                      onClick={() => onRowClick?.(row.original)}>
              {row.getAllCells().map((cell) => (
                <TableCell key={cell.id} className="px-2 py-1.5">
                  <table.FlexRender cell={cell} />
                </TableCell>
              ))}
            </TableRow>
          ))
        )}
      </TableBody>
    </Table>
  )
}
