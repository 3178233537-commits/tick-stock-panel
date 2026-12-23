import { useEffect } from 'react'
import { X } from 'lucide-react'
import { StockDailyKChart } from '@/components/StockDailyKChart'
import { StockIntradayChart } from '@/components/StockIntradayChart'

/** 一进二 / 尾盘表格里点股票名称弹出的当日日K + 分时。 */
export interface KModalStock {
  symbol: string
  name?: string | null
  board?: string | null
  /** 关注的那一天（竞价日 / 交易日），图表会以它为中心显示 */
  date?: string | null
  /** 分时图基准价（通常是前一交易日收盘）。不确定时留空，组件自行推断 */
  prevClose?: number | null
}

function shiftDays(date: string, days: number): string {
  const d = new Date(`${date}T00:00:00`)
  d.setDate(d.getDate() + days)
  return d.toISOString().slice(0, 10)
}

export function StockKModal({ stock, onClose }: { stock: KModalStock | null; onClose: () => void }) {
  useEffect(() => {
    if (!stock) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [stock, onClose])

  if (!stock) return null
  const center = stock.date || new Date().toISOString().slice(0, 10)
  const dateRange = { start: shiftDays(center, -140), end: shiftDays(center, 30) }

  return (
    <div
      className="fixed inset-0 z-[60] flex items-center justify-center bg-[#050507]/85 p-4 backdrop-blur-[2px]"
      onMouseDown={e => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div className="flex max-h-[94vh] w-full max-w-[1680px] flex-col overflow-hidden rounded-xl border border-elevated bg-surface shadow-2xl">
        <div className="flex items-center justify-between gap-3 border-b border-elevated bg-surface px-4 py-2.5">
          <div className="flex items-baseline gap-3">
            <span className="text-sm font-semibold text-fg">{stock.name || stock.symbol}</span>
            <span className="font-mono text-xs text-muted">{stock.symbol}</span>
            {stock.board ? (
              <span className="rounded bg-elev px-1.5 py-0.5 text-[11px] text-fg/70">{stock.board}</span>
            ) : null}
            <span className="text-[11px] text-muted">
              左：日K（含 MA / 量能，滚轮缩放）· 右：{center} 分时
            </span>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded p-1 text-muted transition-colors hover:bg-elev hover:text-fg"
            aria-label="关闭"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-auto p-2">
          <div className="grid grid-cols-1 gap-2 xl:grid-cols-2">
            <div className="rounded-lg border border-elevated/60">
              <StockDailyKChart
                symbol={stock.symbol}
                dateRange={dateRange}
                height={440}
                showMA
                showInfoBar
                showIndicatorControls
                visibleBars={90}
              />
            </div>
            <div className="rounded-lg border border-elevated/60">
              <StockIntradayChart
                symbol={stock.symbol}
                date={stock.date ?? null}
                height={440}
                prevClose={stock.prevClose ?? undefined}
              />
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}
