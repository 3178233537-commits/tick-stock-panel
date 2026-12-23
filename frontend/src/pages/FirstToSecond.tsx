/**
 * 杀手锏（原「一进二」）· 竞价前选股页
 *
 * 数据链路: 后端 `GET /api/f2s/candidates` → 昨日首板 + 公式分(含分钟级封板强度)
 *          → DeepSeek 复核 → 候选表。
 *
 * 用法: 收盘后打开(默认最新交易日) → 看排序与理由 → 一键复制代码到通达信自选,
 *      次日 9:25 竞价前按表逐只看竞价强度再决定是否接力。
 *
 * 为什么没有"回测收益"指标: 本地 3,902 个封板样本验证过 —— 封板强度确实把晋级率
 * 从 19.4% 拉到 50.3%, 但市场已把它定价进次日开盘价(+5.62% 溢价), 按开盘价能买到
 * 的那批 promo 只有 29.9%。本表的价值在排序与剔除, 不在给出正收益策略。
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { StockKModal, type KModalStock } from '@/components/StockKModal'
import { OvernightModal } from '@/components/OvernightModal'
import { Copy, Download, Loader2, Moon, RefreshCw, Sparkles } from 'lucide-react'
import { toast } from '@/components/Toast'
import { copyText } from '@/lib/clipboard'
import { cn } from '@/lib/cn'

type Candidate = {
  symbol: string
  name: string
  board: string
  close: number | null
  turnover_rate: number | null
  float_mv_yi: number | null
  amplitude: number | null
  seal_strength: number | null
  vol_ratio_5d: number | null
  day_gap: number | null
  mom_5d: number | null
  mom_20d: number | null
  board_lu: number
  board_ret?: number | null
  board_heat?: number | null
  board_rank?: number | null
  seal_time: string | null
  seal_frac: number | null
  open_times: number | null
  v5_ratio: number | null
  post_seal_ratio: number | null
  formula_score: number
  formula_notes: string[]
  ai_score: number | null
  ai_tag: string
  ai_reason: string
  final_score: number | null
  // 竞价（/api/f2s/auction 才返回）
  auc_price?: number | null
  auc_time?: string | null
  auc_gap?: number | null
  late_rise?: number | null
  unmatched_ratio?: number | null
  auc_amt_ratio?: number | null
  auc_bid_wan?: number | null
  auc_bid_total_wan?: number | null
  outcome?: 'promoted' | 'failed' | 'pending' | null
  day_chg?: number | null
  day_close?: number | null
  day_cul?: number | null
  flow_buy_ratio?: number | null
  flow_big_net_wan?: number | null
  auc_amount?: number | null
  cancel_ratio?: number | null
  price_range?: number | null
  auc_score?: number | null
  buyable?: boolean
  low_open?: boolean
  rank_score?: number | null
  rule_version?: string
  slot?: number | null
  action?: string
  level?: 'strong' | 'ok' | 'weak' | 'bad' | 'none'
  p_tp?: number | null
  p_sl?: number | null
  p_timeout?: number | null
  p_tp_required?: number | null
  p_tp_edge?: number | null
  p_tp_ev?: number | null
  p_tp_flag?: boolean | null
  p_tp_cal?: number | null
  p_tp_breakeven?: number | null
}

type ScreenResp = {
  date: string | null
  market: { mkt_lu?: number; mkt_height?: number; mkt_up_ratio?: number }
  candidates: Candidate[]
  has_minute_features: boolean
  ai_used: boolean
  auction_date?: string | null
  auction_state?: { now: string; phase: string; in_window: boolean }
  auction_library?: { days: number; latest: string | null; earliest: string | null }
  outcome_stats?: { promoted: number; failed: number; pending: number }
  snapshot?: {
    saved?: boolean
    kept?: boolean
    qualified?: number
    path?: string
    reason?: string
  }
  position_plan?: {
    sentiment_active: boolean
    max_slots: number | null
    level?: string
    advice?: string
    ratio?: number
    pct_rank?: number | null
    basis?: 'live' | 'prev'
    basis_next?: string
    basis_note?: string
    basis_date?: string
    as_of?: string | null
  }
}

async function fetchCandidates(
  date: string | null,
  top: number,
  useAi: boolean,
  auction = false,
  symbols?: string,
): Promise<ScreenResp> {
  const qs = new URLSearchParams({ top: String(top), ai: String(useAi) })
  if (date) qs.set(auction ? 'auction_date' : 'date', date)
  if (symbols) qs.set('symbols', symbols)
  const path = auction ? '/api/f2s/auction' : '/api/f2s/candidates'
  const res = await fetch(`${path}?${qs.toString()}`)
  if (!res.ok) {
    const body = await res.text().catch(() => '')
    throw new Error(body || `请求失败 (${res.status})`)
  }
  return (await res.json()) as ScreenResp
}

type ReviewRow = {
  auction_date: string
  signal_date?: string | null
  saved_at?: string | null
  qualified: number
  status?: string
  rows?: number
  qualified_stats?: { n: number; promoted: number; day_ret: number | null; hold1: number | null }
  all_stats?: { n: number; promoted: number; day_ret: number | null; hold1: number | null }
  next_date?: string | null
}

type ReviewResp = {
  summary: {
    days: number
    qualified: number
    promoted: number
    promote_rate: number | null
    avg_day_ret: number | null
    avg_hold1: number | null
    all_rows: number
    all_promote_rate: number | null
  }
  days: ReviewRow[]
}

async function fetchReview(days = 20): Promise<ReviewResp> {
  const res = await fetch(`/api/f2s/auction/review?days=${days}`)
  if (!res.ok) throw new Error(`复盘请求失败 (${res.status})`)
  return (await res.json()) as ReviewResp
}

interface OvernightAlert {
  date: string | null;
  grade_a: number;
  grade_b: number;
  symbols: { symbol: string; name?: string | null; grade: string; close?: number | null; board?: string | null }[];
}

async function fetchOvernightAlert(date?: string | null): Promise<OvernightAlert> {
  const qs = date ? `&date=${date}` : '';
  const res = await fetch(`/api/f2s/overnight?max_slots=3&capital=100000&limit=10${qs}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const j = (await res.json()) as {
    summary?: { date?: string | null; grade_a?: number; grade_b?: number };
    rows?: { symbol: string; name?: string | null; grade: string; close?: number | null; board?: string | null }[];
  };
  const rows = j.rows ?? [];
  return {
    date: j.summary?.date ?? null,
    grade_a: Number(j.summary?.grade_a ?? 0),
    grade_b: Number(j.summary?.grade_b ?? 0),
    symbols: rows.filter((r) => r.grade === 'A' || r.grade === 'B').slice(0, 6),
  };
}

function pct(v: number | null | undefined, digits = 1): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${(v * 100).toFixed(digits)}%`
}

function ratio(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return Math.abs(v) >= 3 ? `${v.toFixed(1)}×` : `${(v * 100).toFixed(0)}%`
}

function scoreColor(score: number): string {
  if (score >= 90) return 'text-danger'
  if (score >= 75) return 'text-warn'
  return 'text-muted'
}

function heatText(r: { board_heat?: number | null; board_rank?: number | null }): string {
  if (r.board_heat == null) return ''
  const h = r.board_heat >= 100 ? r.board_heat.toFixed(0) : r.board_heat.toFixed(1)
  return r.board_rank ? `${h} · #${r.board_rank}` : h
}


function pTpCell(r: { p_tp_cal?: number | null; p_tp_required?: number | null; p_tp_flag?: boolean | null }) {
  if (r.p_tp_cal == null) return <span className="text-muted">—</span>;
  const need = 0.341; // 真实盈亏平衡线：(L + c) / (G + L) = (5% + 0.12%) / 15%
  const passed = r.p_tp_cal >= need;
  return (
    <span className={passed ? 'text-success' : 'text-muted'}>
      {(r.p_tp_cal * 100).toFixed(1)}%
      <span className="ml-1 text-[10px] text-muted">/34.1%</span>
    </span>
  );
}

export function FirstToSecond() {
  const [date, setDate] = useState<string>('')
  const [top, setTop] = useState<number>(15)
  const [useAi, setUseAi] = useState<boolean>(true)
  const [auctionMode, setAuctionMode] = useState<boolean>(false)
  const [onlyWatch, setOnlyWatch] = useState<boolean>(false)
  const [watchSymbols, setWatchSymbols] = useState<string>('')
  const [autoAiDate, setAutoAiDate] = useState<string>('')

  // 竞价模式下默认盯「今天」：9:15 开盘前打开页面就该是今天的竞价，
  // 而不是数据里最新的那个分区（否则会回放上一次）。
  useEffect(() => {
    if (!auctionMode || date) return
    const now = new Date()
    const wd = now.getDay()
    if (wd === 0 || wd === 6) return
    const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`
    setDate(today)
  }, [auctionMode, date])

  // 自选池：只在开关打开时拉一次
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

  // 9:25:05 自动跑一次 AI 复核（每天一次，仅竞价模式）
  useEffect(() => {
    if (!auctionMode) return
    const tick = () => {
      const now = new Date()
      const hh = now.getHours()
      const mm = now.getMinutes()
      const ss = now.getSeconds()
      const mins = hh * 60 + mm
      const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`
      const due = mins === 9 * 60 + 25 && ss >= 5 || (mins > 9 * 60 + 25 && mins < 9 * 60 + 31)
      if (!due) return
      if (now.getDay() === 0 || now.getDay() === 6) return
      if (autoAiDate === today || useAi) return
      setAutoAiDate(today)
      setUseAi(true)
      toast('9:25 竞价定稿：已自动开始 AI 复核', 'success')
    }
    const id = window.setInterval(tick, 5000)
    tick()
    return () => window.clearInterval(id)
  }, [auctionMode, autoAiDate, useAi])

  const query = useQuery({
    queryKey: ['f2s', date, top, useAi, auctionMode, onlyWatch ? watchSymbols : ''],
    queryFn: () => fetchCandidates(date || null, top, useAi, auctionMode, onlyWatch ? watchSymbols : undefined),
    staleTime: auctionMode ? 2000 : 5 * 60 * 1000,
    refetchInterval: q => {
      if (!auctionMode) return false
      return q.state.data?.auction_state?.in_window ? 3000 : false
    },
    retry: 0,
  })

  const reviewQ = useQuery({
    queryKey: ['f2s-review'],
    queryFn: () => fetchReview(30),
    enabled: auctionMode,
    staleTime: 60 * 1000,
    retry: 0,
  })

  const alertQ = useQuery({
    queryKey: ['overnight-alert', date],
    queryFn: () => fetchOvernightAlert(date),
    staleTime: 5 * 60_000,
    retry: 0,
  })
  const review = reviewQ.data

  const [kStock, setKStock] = useState<KModalStock | null>(null)
  const [overnightOpen, setOvernightOpen] = useState(false)

  const data = query.data
  const rows = data?.candidates ?? []
  const codes = useMemo(() => rows.map(r => r.symbol), [rows])

  const copyCodes = useCallback(async () => {
    if (!codes.length) return
    const ok = await copyText(codes.map(s => s.split('.')[0]).join(' '))
    toast(ok ? `已复制 ${codes.length} 只代码（通达信自选可直接粘贴）` : '复制失败', ok ? 'success' : 'error')
  }, [codes])

  const exportCsv = useCallback(() => {
    if (!rows.length) return
    const head = ['排名', '代码', '名称', '板块', '封板时刻', '开板次数', '早量占比', '换手%',
      '流通亿', '振幅', '量比', '高开', '板块涨停', '公式分', 'AI分', '综合分', 'AI标签']
    const lines = rows.map((r, i) => [i + 1, r.symbol, r.name, r.board, r.seal_time ?? '',
      r.open_times ?? '', pct(r.v5_ratio, 0), r.turnover_rate?.toFixed(1) ?? '',
      r.float_mv_yi?.toFixed(0) ?? '', pct(r.amplitude), r.vol_ratio_5d?.toFixed(2) ?? '',
      pct(r.day_gap), r.board_lu, r.formula_score, r.ai_score ?? '',
      r.final_score ?? '', r.ai_tag].join(','))
    const blob = new Blob([`\uFEFF${[head.join(','), ...lines].join('\n')}`], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `f2s_${data?.date ?? 'latest'}.csv`
    a.click()
    URL.revokeObjectURL(url)
  }, [rows, data?.date])

  return (
    <div className="min-h-full bg-base">
      <div className="mx-auto max-w-[1500px] px-4 py-5 space-y-4">
        {/* 标题 + 控制条 */}
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div>
            <h1 className="text-lg font-semibold text-foreground">杀手锏 · 首板池排序（研究用）</h1>
            <p className="mt-1 text-xs text-muted">
              一进二口径：昨日首板 → 封板强度（分钟级）→ 公式分 → AI 复核。⚠️ T+1 制度下竞价低吸近 63 天为负期望（基线 -0.58%/笔），本页只做排序与观察，不作为买入信号；可执行路径请用右上「隔夜单」
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-xs text-muted">{auctionMode ? '竞价日' : '信号日'}</span>
            <input
              type="date"
              value={auctionMode ? date || data?.auction_date || '' : date || data?.date || ''}
              onChange={e => setDate(e.target.value)}
              className="h-8 rounded-md border border-border bg-surface px-2 text-xs text-foreground"
            />
            <select
              value={top}
              onChange={e => setTop(Number(e.target.value))}
              className="h-8 rounded-md border border-border bg-surface px-2 text-xs text-foreground"
            >
              {[10, 15, 20, 30].map(n => <option key={n} value={n}>Top {n}</option>)}
            </select>
            <label className="flex h-8 cursor-pointer items-center gap-1.5 rounded-md border border-border bg-surface px-2 text-xs text-muted">
              <input type="checkbox" checked={useAi} onChange={e => setUseAi(e.target.checked)} />
              <Sparkles size={12} /> AI 复核
            </label>
            <label className="flex h-8 cursor-pointer items-center gap-1.5 rounded-md border border-border bg-surface px-2 text-xs text-muted">
              <input type="checkbox" checked={onlyWatch} onChange={e => setOnlyWatch(e.target.checked)} />
              仅自选池
            </label>
            <label
              className={cn(
                'flex h-8 cursor-pointer items-center gap-1.5 rounded-md border px-2 text-xs',
                auctionMode ? 'border-warn/60 bg-warn/10 text-warn' : 'border-border bg-surface text-muted',
              )}
              title="切换后在 9:15–9:25 每 3 秒自动刷新竞价盘口；收盘后为历史回放"
            >
              <input type="checkbox" checked={auctionMode} onChange={e => setAuctionMode(e.target.checked)} />
              竞价强度
            </label>
            <button
              type="button"
              onClick={() => void query.refetch()}
              disabled={query.isFetching}
              className="flex h-8 items-center gap-1.5 rounded-md border border-border bg-surface px-2.5 text-xs text-foreground hover:bg-hover disabled:opacity-50"
            >
              {query.isFetching ? <Loader2 size={12} className="animate-spin" /> : <RefreshCw size={12} />}
              刷新
            </button>
            <button
              type="button"
              onClick={() => setOvernightOpen(true)}
              className="flex h-8 items-center gap-1.5 rounded-md border border-danger/50 bg-danger/10 px-2.5 text-xs text-danger hover:bg-danger/20"
              title="盘后选票 → 生成隔夜单（涨停价挂买单，次日集合竞价成交）"
            >
              <Moon size={12} /> 隔夜单
            </button>
            <button
              type="button"
              onClick={() => void copyCodes()}
              disabled={!codes.length}
              className="flex h-8 items-center gap-1.5 rounded-md border border-border bg-surface px-2.5 text-xs text-foreground hover:bg-hover disabled:opacity-50"
            >
              <Copy size={12} /> 复制代码
            </button>
            <button
              type="button"
              onClick={exportCsv}
              disabled={!rows.length}
              className="flex h-8 items-center gap-1.5 rounded-md border border-border bg-surface px-2.5 text-xs text-foreground hover:bg-hover disabled:opacity-50"
            >
              <Download size={12} /> CSV
            </button>
          </div>
        </div>

        {/* 情绪条 */}
        <div className="flex flex-wrap items-center gap-x-6 gap-y-1 rounded-lg border border-border bg-surface px-4 py-2.5 text-xs text-muted">
          {auctionMode && data?.auction_date ? (
            <span>
              竞价日 <b className="text-foreground">{data.auction_date}</b>
            </span>
          ) : null}
          <span>
            {auctionMode ? '首板日' : '信号日'} <b className="text-foreground">{data?.date ?? '—'}</b>
          </span>
          <span>市场涨停 <b className="text-foreground">{data?.market.mkt_lu ?? '—'}</b> 家</span>
          <span>最高连板 <b className="text-foreground">{data?.market.mkt_height ?? '—'}</b> 板</span>
          <span>上涨占比 <b className="text-foreground">{pct(data?.market.mkt_up_ratio, 0)}</b></span>
          <span>候选首板 <b className="text-foreground">{rows.length}</b> 只</span>
          <span className={data?.has_minute_features ? 'text-success' : 'text-warn'}>
            {data?.has_minute_features ? '分钟封板特征已加载' : '未加载分钟特征（公式分缺封板强度项）'}
          </span>
          <span className={data?.ai_used ? 'text-success' : ''}>
            {data?.ai_used ? 'AI 复核完成' : useAi ? 'AI 未生效（检查设置→AI）' : 'AI 已关闭'}
          </span>
        </div>

        {/* A 档提醒：超跌 + 板块共振，机会稀少，出现就红条提示 */}
        {alertQ.data && alertQ.data.grade_a > 0 ? (
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg border border-danger/50 bg-danger/15 px-4 py-2 text-xs text-danger">
            <span className="font-semibold">⚠ 今日出现 {alertQ.data.grade_a} 只隔夜单 A 档（超跌 × 板块共振）</span>
            {alertQ.data.symbols
              .filter((s) => s.grade === 'A')
              .map((s) => (
                <span key={s.symbol} className="font-mono">
                  {s.symbol} {s.name} {s.board ? `· ${s.board}` : ''} 收 {s.close}
                </span>
              ))}
            <span className="text-muted">→ 点右上「隔夜单」核对挂单价</span>
          </div>
        ) : null}

        {/* 仓位建议（打板情绪 → 今日最多挂几仓） */}
        {auctionMode && data?.position_plan?.sentiment_active ? (
          <div
            className={cn(
              'flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg border px-4 py-2 text-xs',
              data.position_plan.level === '强'
                ? 'border-danger/40 bg-danger/10 text-danger'
                : data.position_plan.level === '弱'
                  ? 'border-info/40 bg-info/10 text-info'
                  : 'border-warn/40 bg-warn/10 text-warn',
            )}
          >
            <span className="font-medium">
              今日观察 {data.position_plan.max_slots} 只（非买入信号）
            </span>
            {(() => {
              const rows = data?.candidates ?? []
              const qualified = rows.filter(
                (r) => r.buyable !== false && r.slot != null,
              ).length
              const advice =
                qualified === 0
                  ? '情绪允许，但没有标的通过闸门 —— 不要为了凑仓去买'
                  : data.position_plan.advice
              return (
                <>
                  <span
                    className={cn(
                      'rounded px-1.5 py-0.5 font-medium',
                      qualified === 0
                        ? 'bg-danger/20 text-danger'
                        : 'bg-success/15 text-success',
                    )}
                  >
                    {qualified === 0
                      ? '当前合格 0 只（没有买得到的票）'
                      : `当前合格 ${Math.min(qualified, data.position_plan.max_slots ?? qualified)} 只（共 ${qualified} 只过闸门）`}
                  </span>
                  <span className="opacity-80">{advice}</span>
                </>
              )
            })()}
            {data.outcome_stats && (data.outcome_stats.promoted + data.outcome_stats.failed) > 0 && (
              <span className="font-medium">
                晋级 <span className="text-success">{data.outcome_stats.promoted}</span> ·
                未晋级 <span className="text-muted">{data.outcome_stats.failed}</span>
                {data.outcome_stats.pending > 0 && <> · 进行中 <span className="text-warn">{data.outcome_stats.pending}</span></>}
              </span>
            )}
            <span className="text-muted">
              {data.position_plan.basis === 'live' ? (
                <>
                  {data.position_plan.basis_note ?? '实时'} · 一字占比{' '}
                  {pct(data.position_plan.ratio, 1)}
                </>
              ) : (
                <>
                  当日 {data.position_plan.basis_next ?? data.auction_date} 开盘一字占比{' '}
                  {pct(data.position_plan.ratio, 1)}
                  <span className="opacity-70">（名单 {data.position_plan.basis_date}）</span>
                </>
              )}
            </span>
            {data?.snapshot?.saved ? (
              <span className="rounded bg-surface px-1.5 py-0.5">
                9:25 定稿快照已保存 · 合格 {data.snapshot.qualified ?? 0} 只
                {data.snapshot.kept ? '（保留首次定稿）' : ''}
              </span>
            ) : null}
          </div>
        ) : null}

        {/* 表 */}
        <div className="overflow-x-auto rounded-lg border border-border bg-surface">
          <table className="w-full min-w-[1100px] text-xs [&_td]:whitespace-nowrap">
            <thead className="border-b border-border text-muted">
              <tr className="[&>th]:px-2.5 [&>th]:py-2 [&>th]:text-left [&>th]:font-normal [&>th]:whitespace-nowrap">
                <th>#</th>
                {auctionMode && <th>结果</th>}
                <th>代码</th>
                <th>名称</th>
                <th>板块</th>
                {auctionMode ? (
                  <>
                    <th>封板时刻</th>
                    <th>公式分</th>
                    <th>竞价价</th>
                    <th>高开</th>
                    <th>9:20抬升</th>
                    <th>买方剩余</th>
                    <th>撤单率</th>
                    <th>竞价振幅</th>
                    <th>竞价额/昨额</th>
                    <th>抢筹额(万)</th>
                    <th>首板资金流</th>
                    <th>竞价分</th>
                    <th title="HMM+吸收链：按 +10% / -5% / 3 天算的先到止盈概率；括号内为盈亏平衡线">先达概率</th>
                    <th>结论</th>
                  </>
                ) : (
                  <>
                    <th>封板时刻</th>
                    <th>开板</th>
                    <th>早量占比</th>
                    <th>换手%</th>
                    <th>流通亿</th>
                    <th>振幅</th>
                    <th>量比</th>
                    <th>高开</th>
                    <th>板块涨停</th>
                    <th>公式分</th>
                    <th>AI分</th>
                    <th>综合</th>
                    <th title="HMM+吸收链：按 +10% / -5% / 3 天算的先到止盈概率">先达概率</th>
                    <th>AI 建议</th>
                  </>
                )}
              </tr>
            </thead>
            <tbody>
              {query.isLoading && (
                <tr><td colSpan={auctionMode ? 19 : 18} className="px-3 py-8 text-center text-muted">
                  <Loader2 size={14} className="mr-1 inline animate-spin" />
                  {auctionMode ? '拉取集合竞价…' : '加载中…（AI 复核约 5~15 秒）'}
                </td></tr>
              )}
              {!query.isLoading && query.error && (
                <tr><td colSpan={auctionMode ? 19 : 18} className="px-3 py-8 text-center text-danger">
                  加载失败：{String((query.error as Error).message).slice(0, 200)}
                </td></tr>
              )}
              {!query.isLoading && !query.error && rows.length === 0 && (
                <tr><td colSpan={auctionMode ? 19 : 18} className="px-3 py-8 text-center text-muted">
                  该交易日没有符合条件的昨日首板（或数据分区尚未生成）
                </td></tr>
              )}
              {rows.map((r, i) => (
                <tr
                  key={r.symbol}
                  className={cn(
                    'border-b border-border/50 last:border-0 hover:bg-hover/60',
                    auctionMode && r.outcome === 'promoted' && 'bg-success/10',
                    auctionMode && r.outcome === 'failed' && 'opacity-40 grayscale',
                    auctionMode && r.outcome !== 'promoted' && r.level === 'strong' && 'bg-danger/10',
                    auctionMode && r.outcome !== 'promoted' && r.level === 'ok' && 'bg-warn/10',
                    auctionMode &&
                      data?.position_plan?.sentiment_active &&
                      r.buyable !== false &&
                      r.slot == null &&
                      'opacity-40',
                  )}
                  title={r.formula_notes.join('；')}
                >
                  <td className="px-2.5 py-1.5 text-muted">{i + 1}</td>
                  {auctionMode && (
                    <td className="whitespace-nowrap px-2.5 py-1.5">
                      {r.outcome === 'promoted' ? (
                        <span className="rounded bg-success/20 px-1.5 py-0.5 text-[11px] font-medium text-success" title="当日再次封涨停">
                          晋级
                        </span>
                      ) : r.outcome === 'failed' ? (
                        <span className="text-[11px] text-muted" title="当日没有再次封涨停">未晋级</span>
                      ) : r.outcome === 'pending' ? (
                        <span className="text-[11px] text-warn" title="当日尚未收盘，结果待定">进行中</span>
                      ) : (
                        <span className="text-[11px] text-muted">—</span>
                      )}
                      {r.day_chg != null && (
                        <div className={cn('mt-0.5 text-[10px]', r.day_chg >= 0 ? 'text-danger' : 'text-success')}>
                          {pct(r.day_chg, 2)}
                        </div>
                      )}
                    </td>
                  )}
                  <td className="px-2.5 py-1.5 font-mono">{r.symbol}</td>
                  <td className="px-2.5 py-1.5">
                    <button
                      type="button"
                      onClick={() =>
                        setKStock({
                          symbol: r.symbol,
                          name: r.name,
                          board: r.board,
                          date: data?.auction_date || data?.date || null,
                          prevClose: r.close,
                        })
                      }
                      className="text-left text-foreground underline decoration-dotted decoration-fg/25 underline-offset-2 transition-colors hover:text-warn"
                      title="查看日K"
                    >
                      {r.name}
                    </button>
                  </td>
                  <td className="px-2.5 py-1.5 text-muted">
                <div>{r.board || '—'}</div>
                {r.board_heat != null && (
                  <div className="text-[10px] text-dim" title="板块热度 = 涨停数×10 + 板块均涨幅×100，括号内为当日板块排名">
                    热度 {heatText(r)}
                  </div>
                )}
              </td>
                  {auctionMode ? (
                    <>
                      <td className={cn('px-2.5 py-1.5', (r.seal_frac ?? 1) <= 0.15 ? 'text-danger' : '')}>
                        {r.seal_time ?? '—'}
                      </td>
                      <td className={cn('px-2.5 py-1.5 font-medium', scoreColor(r.formula_score))}>
                        {r.formula_score.toFixed(0)}
                      </td>
                      <td className="px-2.5 py-1.5 text-foreground">
                        {r.auc_price?.toFixed(2) ?? '—'}
                        <span className="ml-1 text-[10px] text-muted">{r.auc_time ?? ''}</span>
                      </td>
                      <td className={cn('px-2.5 py-1.5', (r.auc_gap ?? 0) >= 0 ? 'text-danger' : 'text-success')}>
                        {pct(r.auc_gap, 2)}
                      </td>
                      <td className={cn('px-2.5 py-1.5', (r.late_rise ?? 0) > 0 ? 'text-danger' : 'text-muted')}>
                        {pct(r.late_rise, 2)}
                      </td>
                      <td
                        className={cn(
                          'px-2.5 py-1.5 font-medium',
                          r.level === 'strong' ? 'text-danger'
                            : r.level === 'ok' ? 'text-warn'
                              : (r.unmatched_ratio ?? 0) > 0 ? 'text-muted' : 'text-success',
                        )}
                      >
                        {ratio(r.unmatched_ratio)}
                      </td>
                      <td
                        className={cn(
                          'px-2.5 py-1.5',
                          r.cancel_ratio == null ? 'text-muted'
                            : r.cancel_ratio <= 0.25 ? 'text-danger'
                              : r.cancel_ratio <= 0.6 ? 'text-warn' : 'text-muted',
                        )}
                      >
                        {r.cancel_ratio == null ? '—' : `${(r.cancel_ratio * 100).toFixed(0)}%`}
                      </td>
                      <td
                        className={cn(
                          'px-2.5 py-1.5',
                          r.price_range == null ? 'text-muted'
                            : r.price_range <= 0.012 ? 'text-danger' : 'text-muted',
                        )}
                      >
                        {r.price_range == null ? '—' : `${(r.price_range * 100).toFixed(2)}%`}
                      </td>
                      <td className="px-2.5 py-1.5 text-muted">
                        {r.auc_amt_ratio == null ? '—' : `${(r.auc_amt_ratio * 100).toFixed(1)}%`}
                      </td>
                      <td className="px-2.5 py-1.5 font-mono text-muted">
                        {r.flow_buy_ratio == null
                          ? '—'
                          : `${(r.flow_buy_ratio * 100).toFixed(0)}% / ${
                              r.flow_big_net_wan == null ? '—' : r.flow_big_net_wan.toFixed(0)}万`}
                      </td>
                      <td className="px-2.5 py-1.5 font-mono text-muted">
                        {r.auc_bid_total_wan == null
                          ? '—'
                          : r.auc_bid_total_wan >= 10000
                            ? `${(r.auc_bid_total_wan / 10000).toFixed(2)}亿`
                            : r.auc_bid_total_wan.toFixed(0)}
                      </td>
                      <td
                        className={cn(
                          'px-2.5 py-1.5 font-medium',
                          (r.auc_score ?? 0) >= 70 ? 'text-danger'
                            : (r.auc_score ?? 0) >= 55 ? 'text-warn' : 'text-muted',
                        )}
                      >
                        {r.auc_score ?? '—'}
                      </td>
                      <td className="px-2.5 py-1.5 font-medium">{pTpCell(r)}</td>
                      <td className="max-w-[230px] whitespace-normal px-2.5 py-1.5 text-muted">{r.action ?? '—'}</td>
                    </>
                  ) : (
                    <>
                      <td className={cn('px-2.5 py-1.5', (r.seal_frac ?? 1) <= 0.15 ? 'text-danger' : '')}>
                        {r.seal_time ?? '—'}
                      </td>
                      <td className="px-2.5 py-1.5 text-muted">{r.open_times ?? '—'}</td>
                      <td className="px-2.5 py-1.5 text-muted">{pct(r.v5_ratio, 0)}</td>
                      <td className="px-2.5 py-1.5 text-muted">{r.turnover_rate?.toFixed(1) ?? '—'}</td>
                      <td className="px-2.5 py-1.5 text-muted">{r.float_mv_yi?.toFixed(0) ?? '—'}</td>
                      <td className="px-2.5 py-1.5 text-muted">{pct(r.amplitude)}</td>
                      <td className="px-2.5 py-1.5 text-muted">{r.vol_ratio_5d?.toFixed(2) ?? '—'}</td>
                      <td className="px-2.5 py-1.5 text-muted">{pct(r.day_gap)}</td>
                      <td className="px-2.5 py-1.5 text-muted">{r.board_lu}</td>
                      <td className={cn('px-2.5 py-1.5 font-medium', scoreColor(r.formula_score))}>
                        {r.formula_score.toFixed(0)}
                      </td>
                      <td className="px-2.5 py-1.5 text-muted">{r.ai_score ?? '—'}</td>
                      <td className="px-2.5 py-1.5 font-semibold text-foreground">
                        {r.final_score != null ? r.final_score.toFixed(0) : '—'}
                      </td>
                      <td className="px-2.5 py-1.5 font-medium">{pTpCell(r)}</td>
                      <td className="max-w-[420px] whitespace-normal px-2.5 py-1.5">
                        {r.ai_tag && (
                          <span className="mr-1.5 rounded bg-hover px-1.5 py-0.5 text-[10px] text-muted">
                            {r.ai_tag}
                          </span>
                        )}
                        <span className="text-muted">{r.ai_reason || '—'}</span>
                      </td>
                    </>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        {auctionMode && review && review.summary.days > 0 ? (
          <div className="rounded-lg border border-line bg-surface p-3">
            <div className="mb-2 flex flex-wrap items-center gap-2 text-[11px] text-muted">
              <span className="font-semibold text-fg">9:25 定稿复盘</span>
              <span>覆盖 {review.summary.days} 天</span>
              <span>
                合格合计 <b className="text-fg">{review.summary.qualified}</b> 只
              </span>
              <span>
                晋级{' '}
                <b className="text-fg">
                  {review.summary.qualified ? review.summary.promoted : 0}
                </b>{' '}
                只 · 晋级率{' '}
                <b className={review.summary.promote_rate && review.summary.promote_rate >= 0.2 ? 'text-danger' : 'text-fg'}>
                  {review.summary.promote_rate == null ? '—' : pct(review.summary.promote_rate, 1)}
                </b>
              </span>
              <span>
                平均当日 <b className="text-fg">{pct(review.summary.avg_day_ret, 2)}</b>
              </span>
              <span>
                平均隔日 <b className="text-fg">{pct(review.summary.avg_hold1, 2)}</b>
              </span>
              <span className="text-fg/50">
                全表对照：{review.summary.all_rows} 只，晋级率{' '}
                {review.summary.all_promote_rate == null ? '—' : pct(review.summary.all_promote_rate, 1)}
              </span>
            </div>
            <div className="max-h-44 overflow-auto">
              <table className="w-full text-xs [&_td]:whitespace-nowrap">
                <thead className="text-[10px] text-muted">
                  <tr>
                    <th className="px-2 py-1 text-left">竞价日</th>
                    <th className="px-2 py-1 text-left">首板日</th>
                    <th className="px-2 py-1 text-right">合格</th>
                    <th className="px-2 py-1 text-right">晋级</th>
                    <th className="px-2 py-1 text-right">当日</th>
                    <th className="px-2 py-1 text-right">隔日</th>
                    <th className="px-2 py-1 text-left">全表晋级率</th>
                    <th className="px-2 py-1 text-left">状态</th>
                  </tr>
                </thead>
                <tbody>
                  {review.days.map(r => (
                    <tr key={r.auction_date} className="border-t border-line/40">
                      <td className="px-2 py-1 text-fg/90">{r.auction_date}</td>
                      <td className="px-2 py-1 text-muted">{r.signal_date ?? '—'}</td>
                      <td className={`px-2 py-1 text-right ${r.qualified ? 'text-fg' : 'text-muted'}`}>
                        {r.qualified}
                      </td>
                      <td className="px-2 py-1 text-right text-muted">{r.qualified_stats?.promoted ?? 0}</td>
                      <td className="px-2 py-1 text-right">{pct(r.qualified_stats?.day_ret ?? null, 2)}</td>
                      <td className="px-2 py-1 text-right">{pct(r.qualified_stats?.hold1 ?? null, 2)}</td>
                      <td className="px-2 py-1 text-muted">
                        {r.all_stats ? pct(r.all_stats.promoted / Math.max(1, r.all_stats.n), 1) : '—'}
                      </td>
                      <td className="px-2 py-1 text-muted">{r.status ?? '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <p className="mt-1 text-[10px] text-muted">
              合格 = 当时能买且买方剩余 &gt;20% 的标的；晋级 = 当日收盘价 ≥ 涨停价×0.997（未收盘的日子标「进行中」不计）；当日 = 开盘买→收盘；隔日 =
              开盘买→次日开盘。快照首次写入后不再覆盖，所以这张表是你当时真实看到的推荐。
            </p>
          </div>
        ) : null}

        <StockKModal stock={kStock} onClose={() => setKStock(null)} />

        <OvernightModal open={overnightOpen} date={date} onClose={() => setOvernightOpen(false)} />

        <p className="text-[11px] leading-relaxed text-muted">
          {auctionMode ? (
            <>
              竞价窗口 {data?.auction_date ?? '—'}：9:15–9:25 开盘集合竞价，9:25 定稿。序列来自 eltdx
              （每秒虚拟撮合快照）。竞价分 = 买方剩余（权重最大）+ 撤单率 + 竞价内振幅 + 9:20 后抬升。排序规则：先剔「竞价已涨停
              买不到」，再要求买方剩余 &gt;20%，最后才比分数。依据：585 个带过程样本里，可买样本中「买方剩余
              &gt;20% + 竞价分前 3」= +1.25%/笔、胜率 69.2%（基准全部可买 -2.05%）；把公式分揉进来会掉到
              -2.4%~-3.0%，所以没合并。撤单率越接近 0 越强，竞价内价格越稳越强。
              盘中每 3 秒自动刷新（仅 9:15–9:31 生效），其余时间为历史回放。
              {data?.auction_library?.days ? (
                <span className="ml-1 text-fg/70">
                  竞价序列库已覆盖 {data.auction_library.days} 个交易日（
                  {data.auction_library.earliest} ~ {data.auction_library.latest}），每天 9:15–9:25 自动落盘
                  <code className="mx-1 rounded bg-elev px-1 py-0.5 text-[10px]">data/auction_series</code>
                </span>
              ) : null}
            </>
          ) : (
            <>
              提示：本表只做「排序 + 剔除」。3,902 个封板样本的回测显示 —— 封板强度把次日晋级率从
              19.4% 提到 50.3%，但强的票 43% 次日直接一字开盘买不到，按开盘价能买到的那批晋级率只剩
              29.9%。勾选「竞价强度」可在 9:15–9:25 看竞价盘口，用它决定挂不挂。
            </>
          )}
        </p>
      </div>
    </div>
  )
}
