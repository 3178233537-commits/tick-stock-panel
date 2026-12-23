/**
 * 尾盘选股页（14:30 海选 → 14:57–15:00 收盘竞价重排）
 *
 * 与「杀手锏」（原一进二）是两套独立逻辑：
 *   * 杀手锏：昨日首板 → 次日开盘竞价（9:15–9:25）强度
 *   * 尾盘：今日四个子策略海选 → 收盘集合竞价（14:57–15:00）强度，博弈次日溢价
 *
 * 尾盘竞价分数（c_score）与早盘 auc_score 完全独立，阈值来自 2026-11-06 全市场
 * 240 只随机样本的分位：竞价量占全天比 p50=0.80% / p90=1.44%。
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Copy, Download, Loader2, RefreshCw, Sparkles } from 'lucide-react'
import { toast } from '@/components/Toast'
import { StockKModal, type KModalStock } from '@/components/StockKModal'
import { copyText } from '@/lib/clipboard'
import { cn } from '@/lib/cn'

type Hit = { id: string; name: string; score: number; notes: string[] }

type EodRow = {
  symbol: string
  name: string | null
  board: string
  board_heat?: number | null
  board_rank?: number | null
  market: string
  close: number | null
  change_pct: number | null
  turnover_rate: number | null
  float_mv_yi: number | null
  amount_yi: number | null
  amplitude: number | null
  vol_ratio_5d: number | null
  pattern_label?: string | null
  hits: Hit[]
  strategy: string
  strategy_ids: string[]
  formula_score: number
  notes: string[]
  buy_lo?: number
  buy_hi?: number
  sell_lo?: number
  sell_hi?: number
  support?: number
  resist?: number
  stop?: number
  // 收盘竞价（14:57–15:00）
  c_auc_price?: number
  c_auc_time?: string
  c_auc_vol?: number
  c_auc_amt?: number
  c_auc_vol_ratio?: number | null
  c_auc_rise?: number | null
  c_auc_unmatched_ratio?: number | null
  c_auc_cancel_ratio?: number | null
  c_auc_range_pct?: number | null
  c_bid_total_wan?: number | null
  flow_buy_ratio?: number | null
  flow_big_net_wan?: number | null
  flow_ticks?: number | null
  c_score?: number
  c_label?: string
  c_level?: 'strong' | 'ok' | 'weak' | 'bad' | 'none'
  c_pct?: number
  rank?: number
  group_rank?: number
  ai_score?: number | null
  ai_label?: string
  ai_reason?: string
  final_score?: number | null
}

type EodResp = {
  date: string | null
  strategies: Record<string, { name: string; desc: string }>
  selected: string[]
  market: { mkt_lu?: number; mkt_height?: number; mkt_up_ratio?: number; mkt_count?: number }
  candidates: EodRow[]
  groups: Record<string, EodRow[]>
  ai_used?: boolean
}

const ALL = '__all__'

async function fetchEod(
  date: string | null,
  ai: boolean,
  strategies?: string,
  symbols?: string,
): Promise<EodResp> {
  const qs = new URLSearchParams({ top: '40', ai: String(ai) })
  if (date) qs.set('date', date)
  if (strategies) qs.set('strategies', strategies)
  if (symbols) qs.set('symbols', symbols)
  const res = await fetch(`/api/f2s/eod?${qs.toString()}`)
  if (!res.ok) {
    const body = await res.text().catch(() => '')
    throw new Error(body || `请求失败 (${res.status})`)
  }
  return (await res.json()) as EodResp
}

const pct = (v: number | null | undefined, digits = 2) =>
  v === null || v === undefined || Number.isNaN(v) ? '—' : `${(v * 100).toFixed(digits)}%`

const num = (v: number | null | undefined, digits = 2) =>
  v === null || v === undefined || Number.isNaN(v) ? '—' : v.toFixed(digits)

function heatTextE(r: { board_heat?: number | null; board_rank?: number | null }): string {
  if (r.board_heat == null) return ''
  const h = r.board_heat >= 100 ? r.board_heat.toFixed(0) : r.board_heat.toFixed(1)
  return r.board_rank ? `${h} · #${r.board_rank}` : h
}

export function Eod() {
  const [date, setDate] = useState<string | null>(null)
  const [tab, setTab] = useState<string>(ALL)
  const [useAi, setUseAi] = useState(false)
  const [onlyWatch, setOnlyWatch] = useState(false)
  const [watchSymbols, setWatchSymbols] = useState('')

  useEffect(() => {
    if (!onlyWatch || watchSymbols) return
    let alive = true
    fetch('/api/watchlist')
      .then(r => r.json())
      .then((d: { symbols?: string[] }) => {
        if (!alive) return
        const list = d.symbols ?? []
        setWatchSymbols(list.join(','))
        if (!list.length) toast('自选池为空：请先在「自选」页添加标的，或关闭此开关', 'error')
      })
      .catch(() => toast('读取自选池失败', 'error'))
    return () => { alive = false }
  }, [onlyWatch, watchSymbols])

  const strategies = useMemo(
    () => (tab === ALL ? undefined : tab),
    [tab],
  )

  const query = useQuery({
    queryKey: ['eod', date, useAi, strategies ?? ALL, onlyWatch ? watchSymbols : ''],
    queryFn: () => fetchEod(date, useAi, strategies, onlyWatch ? watchSymbols : undefined),
    staleTime: 60_000,
  })

  const data = query.data
  const [kStock, setKStock] = useState<KModalStock | null>(null)

  const rows: EodRow[] =
    tab === ALL
      ? data?.candidates ?? []
      : (data?.groups?.[tab] ?? []).map((r, i) => ({ ...r, group_rank: r.group_rank ?? i + 1 }))
  const usedAi = Boolean(data?.ai_used) && useAi

  const copyCodes = useCallback(async () => {
    const codes = rows.map(r => r.symbol.split('.')[0]).join(' ')
    if (!codes) return
    try {
      await copyText(codes)
      toast(`已复制 ${rows.length} 只代码，可直接粘贴到通达信自选`, 'success')
    } catch {
      toast('复制失败，请手动选择', 'error')
    }
  }, [rows])

  const exportCsv = useCallback(() => {
    if (!rows.length) return
    const head = [
      '排名', '代码', '名称', '板块', '策略', '现价', '涨幅%', '换手%', '流通亿', '量比', '振幅%',
      '形态', '尾盘竞价量占比%', '当日分位', '竞价抬升%', '买方剩余%', '主动买%', '大单净万', '尾盘抢筹万', '竞价振幅%', '竞价分', '结论',
      '买点', '止损', '竞价时间',
    ]
    const lines = rows.map((r, i) => [
      i + 1, r.symbol, r.name ?? '', r.board ?? '', r.strategy,
      r.close ?? '', pct(r.change_pct), num(r.turnover_rate), num(r.float_mv_yi, 1),
      num(r.vol_ratio_5d), pct(r.amplitude, 1),
      r.pattern_label ?? '',
      pct(r.c_auc_vol_ratio), pct(r.c_pct, 0), pct(r.c_auc_rise),
      pct(r.c_auc_unmatched_ratio, 0), pct(r.flow_buy_ratio, 1),
      r.flow_big_net_wan?.toFixed(0) ?? '', r.c_bid_total_wan?.toFixed(0) ?? '', pct(r.c_auc_range_pct),
      r.c_score ?? '', r.c_label ?? '',
      r.buy_lo ? `${r.buy_lo}~${r.buy_hi}` : '', r.stop ?? '', r.c_auc_time ?? '',
    ].join(','))
    const blob = new Blob(['\uFEFF' + [head.join(','), ...lines].join('\n')], {
      type: 'text/csv;charset=utf-8',
    })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `尾盘选股_${data?.date ?? 'latest'}_${tab === ALL ? '全部' : tab}.csv`
    a.click()
    URL.revokeObjectURL(url)
  }, [rows, data?.date, tab])

  const tabs = useMemo(() => {
    const list = [{ id: ALL, name: '全部' }]
    for (const [id, meta] of Object.entries(data?.strategies ?? {})) {
      const n = data?.groups?.[id]?.length ?? 0
      list.push({ id, name: `${meta.name}${n ? ` ${n}` : ''}` })
    }
    return list
  }, [data])

  return (
    <div className="flex h-full flex-col gap-3 p-4">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-lg font-medium text-foreground">尾盘 · 竞价选股</h1>
          <p className="mt-1 text-xs text-muted">
            14:30 四策略海选 → 14:57–15:00 收盘集合竞价重排（与早盘「杀手锏」完全独立打分）
          </p>

        <StockKModal stock={kStock} onClose={() => setKStock(null)} />
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs text-muted">交易日</span>
          <input
            type="date"
            value={date || data?.date || ''}
            onChange={e => setDate(e.target.value)}
            className="h-8 rounded-md border border-border bg-surface px-2 text-xs text-foreground"
          />
          <label className="flex h-8 items-center gap-1.5 rounded-md border border-border bg-surface px-2 text-xs">
            <input type="checkbox" checked={useAi} onChange={e => setUseAi(e.target.checked)} />
            <Sparkles className="h-3.5 w-3.5" />
            AI 复核
          </label>
          <label className="flex h-8 items-center gap-1.5 rounded-md border border-border bg-surface px-2 text-xs">
            <input type="checkbox" checked={onlyWatch} onChange={e => setOnlyWatch(e.target.checked)} />
            仅自选池
          </label>
          <button
            type="button"
            onClick={() => query.refetch()}
            className="flex h-8 items-center gap-1 rounded-md border border-border bg-surface px-2 text-xs hover:bg-surface-hover"
          >
            {query.isFetching ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
            刷新
          </button>
          <button
            type="button"
            onClick={copyCodes}
            className="flex h-8 items-center gap-1 rounded-md border border-border bg-surface px-2 text-xs hover:bg-surface-hover"
          >
            <Copy className="h-3.5 w-3.5" />
            复制代码
          </button>
          <button
            type="button"
            onClick={exportCsv}
            className="flex h-8 items-center gap-1 rounded-md border border-border bg-surface px-2 text-xs hover:bg-surface-hover"
          >
            <Download className="h-3.5 w-3.5" />
            CSV
          </button>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-x-6 gap-y-1 rounded-lg border border-border bg-surface px-4 py-2.5 text-xs text-muted">
        <span>交易日 <b className="text-foreground">{data?.date ?? '—'}</b></span>
        <span>市场涨停 <b className="text-foreground">{data?.market?.mkt_lu ?? '—'}</b> 家</span>
        <span>最高连板 <b className="text-foreground">{data?.market?.mkt_height ?? '—'}</b> 板</span>
        <span>上涨占比 <b className="text-foreground">{pct(data?.market?.mkt_up_ratio, 0)}</b></span>
        <span>本组候选 <b className="text-foreground">{rows.length}</b> 只</span>
        <span className={usedAi ? 'text-success' : ''}>
          {usedAi ? 'AI 复核完成' : useAi ? 'AI 未生效（检查设置→AI）' : 'AI 已关闭'}
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-1.5">
        {tabs.map(t => (
          <button
            key={t.id}
            type="button"
            onClick={() => setTab(t.id)}
            className={cn(
              'rounded-md border px-2.5 py-1 text-xs transition-colors',
              tab === t.id
                ? 'border-accent/60 bg-accent/10 text-accent'
                : 'border-border bg-surface text-muted hover:text-foreground',
            )}
          >
            {t.name}
          </button>
        ))}
        {tab !== ALL && data?.strategies?.[tab] ? (
          <span className="ml-2 text-[11px] text-muted">{data.strategies[tab].desc}</span>
        ) : null}
      </div>

      <div className="min-h-0 flex-1 overflow-auto rounded-lg border border-border bg-surface">
        {query.isError ? (
          <div className="p-4 text-xs text-danger">{String(query.error)}</div>
        ) : query.isLoading ? (
          <div className="flex items-center gap-2 p-4 text-xs text-muted">
            <Loader2 className="h-4 w-4 animate-spin" /> 正在拉取收盘竞价（14:57–15:00）…
          </div>
        ) : rows.length === 0 ? (
          <div className="p-4 text-xs text-muted">
            该策略当日没有符合条件的标的（四个策略各自独立，允许为空）。
          </div>
        ) : (
          <table className="w-full min-w-[1500px] text-xs [&_td]:whitespace-nowrap">
            <thead className="sticky top-0 z-10 bg-surface">
              <tr className="border-b border-border text-left text-muted">
                <th className="px-2 py-2 font-normal">#</th>
                <th className="px-2 py-2 font-normal">代码</th>
                <th className="px-2 py-2 font-normal">名称</th>
                <th className="px-2 py-2 font-normal">板块</th>
                <th className="px-2 py-2 font-normal">策略</th>
                <th className="px-2 py-2 text-right font-normal">现价</th>
                <th className="px-2 py-2 text-right font-normal">涨幅</th>
                <th className="px-2 py-2 text-right font-normal">换手</th>
                <th className="px-2 py-2 text-right font-normal">流通亿</th>
                <th className="px-2 py-2 text-right font-normal">量比</th>
                <th className="px-2 py-2 text-right font-normal">振幅</th>
                <th className="px-2 py-2 font-normal">形态</th>
                <th className="px-2 py-2 text-right font-normal">尾盘竞价量/全天</th>
                <th className="px-2 py-2 text-right font-normal">当日分位</th>
                <th className="px-2 py-2 text-right font-normal">竞价抬升</th>
                <th className="px-2 py-2 text-right font-normal">买方剩余</th>
                <th className="px-2 py-2 text-right font-normal">主动买%</th>
                <th className="px-2 py-2 text-right font-normal">大单净(万)</th>
                <th className="px-2 py-2 text-right font-normal">尾声抢筹(万)</th>
                <th className="px-2 py-2 text-right font-normal">竞价振幅</th>
                <th className="px-2 py-2 text-right font-normal">买点</th>
                <th className="px-2 py-2 text-right font-normal">止损</th>
                <th className="px-2 py-2 text-right font-normal">竞价分</th>
                <th className="px-2 py-2 font-normal">结论</th>
                {usedAi ? <th className="px-2 py-2 font-normal">AI</th> : null}
              </tr>
            </thead>
            <tbody>
              {rows.map((r, i) => (
                <tr
                  key={r.symbol}
                  className={cn(
                    'border-b border-border/60 hover:bg-surface-hover',
                    r.c_level === 'strong' && 'bg-danger/10',
                    r.c_level === 'ok' && 'bg-warn/10',
                  )}
                  title={r.notes?.join('；')}
                >
                  <td className="px-2 py-2 text-muted">{tab === ALL ? i + 1 : r.group_rank ?? i + 1}</td>
                  <td className="px-2 py-2 font-mono text-foreground">{r.symbol}</td>
                  <td className="px-2 py-2">
                    <button
                      type="button"
                      onClick={() =>
                        setKStock({
                          symbol: r.symbol,
                          name: r.name,
                          board: r.board,
                          date: date || data?.date || null,
                          prevClose:
                            r.close != null && r.change_pct != null
                              ? r.close / (1 + r.change_pct)
                              : null,
                        })
                      }
                      className="text-left text-foreground underline decoration-dotted decoration-fg/25 underline-offset-2 transition-colors hover:text-warn"
                      title="查看日K"
                    >
                      {r.name ?? '—'}
                    </button>
                  </td>
                  <td className="px-2 py-2 text-muted">
                <div>{r.board || '—'}</div>
                {r.board_heat != null && (
                  <div className="text-[10px] text-dim" title="板块热度 = 涨停数×10 + 板块均涨幅×100，括号内为当日板块排名">
                    热度 {heatTextE(r)}
                  </div>
                )}
              </td>
                  <td className="px-2 py-2 text-muted">{r.strategy}</td>
                  <td className="px-2 py-2 text-right font-mono">{num(r.close)}</td>
                  <td
                    className={cn(
                      'px-2 py-2 text-right font-mono',
                      (r.change_pct ?? 0) >= 0 ? 'text-danger' : 'text-success',
                    )}
                  >
                    {pct(r.change_pct)}
                  </td>
                  <td className="px-2 py-2 text-right font-mono">{num(r.turnover_rate)}</td>
                  <td className="px-2 py-2 text-right font-mono">{num(r.float_mv_yi, 1)}</td>
                  <td className="px-2 py-2 text-right font-mono">{num(r.vol_ratio_5d)}</td>
                  <td className="px-2 py-2 text-right font-mono">{pct(r.amplitude, 1)}</td>
                  <td className="px-2 py-2 text-dim" title="K线形态：锤子/长下影/阳包阴/低开高走/收最高">
                    {r.pattern_label || '—'}
                  </td>
                  <td
                    className={cn(
                      'px-2 py-2 text-right font-mono',
                      (r.c_auc_vol_ratio ?? 0) >= 0.016 ? 'text-danger' : '',
                    )}
                  >
                    {pct(r.c_auc_vol_ratio)}
                  </td>
                  <td className="px-2 py-2 text-right font-mono text-muted">{pct(r.c_pct, 0)}</td>
                  <td className="px-2 py-2 text-right font-mono">{pct(r.c_auc_rise)}</td>
                  <td className="px-2 py-2 text-right font-mono">{pct(r.c_auc_unmatched_ratio, 0)}</td>
                  <td className="px-2 py-2 text-right font-mono">
                    {r.flow_buy_ratio == null ? '—' : `${(r.flow_buy_ratio * 100).toFixed(1)}`}
                  </td>
                  <td
                    className={
                      r.flow_big_net_wan == null ? 'px-2 py-2 text-right font-mono text-muted'
                        : r.flow_big_net_wan > 0 ? 'px-2 py-2 text-right font-mono text-danger'
                          : r.flow_big_net_wan < 0 ? 'px-2 py-2 text-right font-mono text-success'
                            : 'px-2 py-2 text-right font-mono text-muted'
                    }
                  >
                    {r.flow_big_net_wan == null ? '—' : r.flow_big_net_wan.toFixed(0)}
                  </td>
                  <td className="px-2 py-2 text-right font-mono text-muted">
                    {r.c_bid_total_wan == null
                      ? '—'
                      : r.c_bid_total_wan >= 10000
                        ? `${(r.c_bid_total_wan / 10000).toFixed(2)}亿`
                        : r.c_bid_total_wan.toFixed(0)}
                  </td>
                  <td className="px-2 py-2 text-right font-mono">{pct(r.c_auc_range_pct)}</td>
                  <td className="px-2 py-2 text-right font-mono text-muted">
                    {r.buy_lo ? `${r.buy_lo}~${r.buy_hi}` : '—'}
                  </td>
                  <td className="px-2 py-2 text-right font-mono text-muted">{num(r.stop)}</td>
                  <td className="px-2 py-2 text-right font-mono font-medium text-foreground">
                    {num(r.c_score, 0)}
                  </td>
                  <td
                    className={cn(
                      'px-2 py-2',
                      r.c_level === 'strong' && 'text-danger',
                      r.c_level === 'bad' && 'text-warn',
                      r.c_level === 'weak' && 'text-muted',
                    )}
                  >
                    {r.c_label ?? '—'}
                  </td>
                  {usedAi ? (
                    <td className="max-w-[320px] whitespace-normal px-2 py-2 text-muted">
                      {r.ai_score != null ? (
                        <span>
                          <b className="text-foreground">{r.ai_score}</b>
                          {r.ai_label ? ` · ${r.ai_label}` : ''}
                          {r.ai_reason ? ` — ${r.ai_reason}` : ''}
                        </span>
                      ) : (
                        '—'
                      )}
                    </td>
                  ) : null}
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      <p className="text-[11px] leading-relaxed text-muted">
        收盘竞价窗口 14:57–15:00（本文口径取自 eltdx 集合竞价序列的最后一段，每 3 秒一个撮合快照）。
        「尾盘竞价量/全天」= 竞价累计成交量 ÷ 当日总成交量；阈值来自 2026-11-06 全市场 240 只随机样本：
        p50 = 0.80%、p90 = 1.44%，≥1.6% 记「强」。「竞价抬升」= 14:57 首笔 → 收盘竞价价；温和抬升加分，脉冲拉抬扣分（防诱多）。
        买点/止损是固定规则（现价 ±1%、近 5 日低点 -2.5%），只作参考，不是预测。
      </p>
    </div>
  )
}
