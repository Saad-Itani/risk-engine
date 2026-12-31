import { Info } from 'lucide-react'
import type { HistoryWindow } from '../../api/types'

interface ShortHistoryNoteProps {
  history?: HistoryWindow
  backtestSkipped?: boolean
}

const MAX_NAMED = 3

// The dates have no time, so format them as UTC to keep the same day in every time zone
const formatDay = (date: string) =>
  new Date(date).toLocaleDateString('en-US', {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    timeZone: 'UTC',
  })

const listOf = (items: string[]) => `${items.slice(0, -1).join(', ')} and ${items[items.length - 1]}`

/**
 * Tells the user that the results use less history than they asked for, and why.
 * Shows nothing when no stock shortened the history.
 */
export function ShortHistoryNote({ history, backtestSkipped = false }: ShortHistoryNoteProps) {
  if (!history || history.short_symbols.length === 0) return null

  const { days_requested, days_used, start_date, short_symbols } = history
  const start = formatDay(start_date)

  const names = short_symbols
    .slice(0, MAX_NAMED)
    .map((s) => `${s.symbol} (since ${formatDay(s.first_date)})`)
  const others = short_symbols.length - MAX_NAMED
  if (others > 0) names.push(`${others} more`)

  const reason =
    short_symbols.length === 1
      ? `${short_symbols[0].symbol} only has prices since ${start}, so your whole portfolio is measured from that date.`
      : `These stocks have a short price history: ${listOf(names)}. Your whole portfolio is measured from ${start}.`

  return (
    <div role="note" className="terminal-card p-3">
      <div className="flex items-start gap-3">
        <Info className="w-4 h-4 flex-shrink-0 mt-0.5 text-yellow-600 dark:text-yellow-500" />
        <div className="text-xs">
          <p className="font-bold text-yellow-700 dark:text-yellow-400">
            Based on {days_used} trading days, not {days_requested}
          </p>
          <p className="text-foreground/80 mt-1">
            {reason}
            {backtestSkipped && ' The backtest was skipped because it needs more history.'}
          </p>
        </div>
      </div>
    </div>
  )
}
