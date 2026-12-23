/**
 * 龙头战法 — 把「龙头复盘工具」里的短线情绪周期、连板梯队、低位首板打分、断板接力
 * 以 L2 扩展（路由 + 导航注册）搬进本面板，不改核心源码。
 *
 * 口径约定（与原工具不同，均为修正后口径）：
 *  - 家数一律收盘口径（`market.count_basis === 'close'`），盘中触及数单独展示；
 *  - 首封时间缺失不再按字符串比较落到满档，而是该维度「不计分」，
 *    总分按可得权重归一，并显式标注覆盖率与缺失维度；
 *  - 周期节点以情绪阶段优先（原工具 market_phase 的 EMA 会慢一拍，
 *    同屏出现两个打架的周期标签）；
 *  - 断板接力的候选区分「同板块」与「梯队（空间）」两种来源。
 */
import { Fragment, createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import * as echarts from 'echarts'
import {
  AlertTriangle, Activity, ArrowRight, Signal, CalendarDays, ChevronDown, ChevronRight, Crosshair, ExternalLink, Flame, Gauge, Layers, Lightbulb, Loader2, Moon, Radar, RefreshCw, ShieldAlert, Sparkles, TrendingDown, Waves, Timer, type LucideIcon } from 'lucide-react'
import { toast } from '@/components/Toast'
import { DatePicker } from '@/components/DatePicker'
import { EmptyState } from '@/components/EmptyState'
import { ErrorState } from '@/components/ErrorState'
import { PageHeader } from '@/components/PageHeader'
import { SectorRotationCard } from '@/components/SectorRotationCard'
import { StockKModal, type KModalStock } from '@/components/StockKModal'
import {
  api, type IntradaySignalKey, type LongtouAuctionCurve,
  type LongtouCycle,
  type LongtouCycleDay, type LongtouEmotion, type LongtouFirstToSecond,
  type LongtouFirstToSecondItem, type LongtouLadder, type LongtouMarket,
  type LongtouScorePart,
  type LongtouOverview, type LongtouPlan, type LongtouPlanPlaybook, type LongtouPlanStock,
  type LongtouPremium, type LongtouPremiumDist, type LongtouPremiumLayer,
  type LongtouPremiumPoint, type LongtouPremiumStats,
  type LongtouQuality, type LongtouRelay,
  type LongtouRelayEvidence, type LongtouRelayItem, type LongtouRelayTomorrow,
  type LongtouRotation,
  type LongtouStage, type LongtouSummary,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { priceColorClass } from '@/lib/format'
import { cn } from '@/lib/cn'
import type { FrontendExtension } from '@/extensions/types'
import { IconLadder } from '@/components/BrandIcons'

// 竞价分时配色（同花顺口径：抬价红、压价绿、中性灰）
const UP = '#F04438'
const DOWN = '#12B76A'
const NEUTRAL = '#71717A'

/** 手数缩写：1.2万 / 3.4亿 */
function fmtHand(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  if (Math.abs(v) >= 1e8) return `${(v / 1e8).toFixed(2)}亿`
  if (Math.abs(v) >= 1e4) return `${(v / 1e4).toFixed(1)}万`
  return v.toFixed(0)
}

// ── 视觉标记 ────────────────────────────────────────────────
// 全部使用 design token（surface/border/foreground/secondary/muted + bull/bear/warning/accent），
// 只靠 10%~15% 透明度着色，避免原工具那种高饱和撞色。
const STAGE_STYLE: Record<LongtouStage, { chip: string; dot: string; hint: string }> = {
  高潮: { chip: 'text-bull border-bull/30 bg-bull/10', dot: 'bg-bull', hint: '高度与宽度共振，兑现为主' },
  分歧: { chip: 'text-warning border-warning/30 bg-warning/10', dot: 'bg-warning', hint: '多空拉锯，只做最强分支' },
  退潮: { chip: 'text-bear border-bear/30 bg-bear/10', dot: 'bg-bear', hint: '晋级率坍塌，防守不接力' },
  冰点: { chip: 'text-secondary border-border bg-elevated/60', dot: 'bg-muted', hint: '亏钱效应极致，等破局' },
}

const GRADE_STYLE: Record<LongtouFirstToSecondItem['grade'], { label: string; cls: string }> = {
  strong: { label: '打板', cls: 'text-bull border-bull/30 bg-bull/10' },
  mid: { label: '半仓', cls: 'text-accent border-accent/30 bg-accent/10' },
  watch: { label: '观察', cls: 'text-secondary border-border bg-elevated/60' },
  insufficient: { label: '数据不足', cls: 'text-muted border-dashed border-border bg-transparent' },
}

const VERDICT_STYLE: Record<LongtouRelayItem['verdict']['kind'], { cls: string }> = {
  sector: { cls: 'text-bull border-bull/30 bg-bull/10' },
  space: { cls: 'text-accent border-accent/30 bg-accent/10' },
  ebb: { cls: 'text-bear border-bear/30 bg-bear/10' },
  none: { cls: 'text-muted border-border bg-elevated/40' },
}

const MODE_STYLE: Record<string, string> = {
  m1: 'text-bull border-bull/30 bg-bull/10',
  mid: 'text-accent border-accent/30 bg-accent/10',
  chaos: 'text-warning border-warning/30 bg-warning/10',
  m2: 'text-bear border-bear/30 bg-bear/10',
}

const n = (v: number | null | undefined, digits = 0) =>
  v === null || v === undefined || Number.isNaN(v) ? '—' : v.toFixed(digits)

/**
 * 涨跌幅（本扩展的后端一律返回**百分数**，如 10.01 表示 +10.01%）。
 * 注意不要用 lib/format 的 fmtPct：那是给"小数制"字段（0.1001）用的，会再乘 100。
 */
function pct(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  return `${v > 0 ? '+' : ''}${v.toFixed(digits)}%`
}

/** 维度值 + 单位（'%炸板' 这类复合单位只取百分号） */
function fmtDim(v: number | null | undefined, unit: string): string {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  if (unit.includes('%')) return `${v.toFixed(1)}%`
  return `${v.toFixed(0)} ${unit}`.trim()
}

// ── 个股联动：名字 → 日 K 弹窗；竞价行 → 当日竞价分时弹窗 ───────────────────
// 用 context 往下传，避免给 8 个页签的组件逐个加回调参数。
const KOpenContext = createContext<(stock: KModalStock) => void>(() => {})
const CurveOpenContext = createContext<(stock: { symbol: string; name: string }) => void>(() => {})

/** 板块标签：主标签 + 来源（概念/行业兜底）+ 次标签提示 */
function PlateCell({
  plate,
  alt,
  kind,
  plates,
}: {
  plate?: string | null
  alt?: string | null
  kind?: 'concept' | 'industry' | null
  plates?: string[] | null
}) {
  if (!plate) return <span className="text-muted">—</span>
  const source =
    plates && plates.length > 0
      ? '开盘啦板块（今日最热的那一个）'
      : kind === 'industry'
        ? '同花顺行业（概念相关度不足时的兜底）'
        : '同花顺概念（走势相关度最高）'
  const all = plates && plates.length > 0 ? plates : alt ? [plate, alt] : [plate]
  return (
    <span
      className="inline-flex min-w-0 items-center gap-1"
      title={`主标签 ${plate}｜来源：${source}｜全部题材：${all.join(' / ')}`}
    >
      <span className="truncate text-secondary">{plate}</span>
      {kind === 'industry' && (
        <span className="shrink-0 rounded-sm border border-border px-1 text-[9px] text-muted">行业</span>
      )}
    </span>
  )
}

/** 默认观察日：StockLink 没显式传 date 时用它，保证弹窗里的分时能加载。 */
const KDateContext = createContext<string | undefined>(undefined)

/** 可点击的个股名字（点了弹日 K + 分时） */
function StockLink({
  symbol,
  name,
  date,
  prevClose,
  plate,
  className,
}: {
  symbol: string
  name?: string | null
  date?: string | null
  prevClose?: number | null
  plate?: string | null
  className?: string
}) {
  const open = useContext(KOpenContext)
  const ctxDate = useContext(KDateContext)
  const label = name || symbol
  const effectiveDate = date ?? ctxDate ?? null
  return (
    <button
      type="button"
      onClick={() => open({ symbol, name: label, date: effectiveDate, prevClose, board: plate })}
      title={`${label} · 点击看日 K`}
      className={cn(
        'max-w-full truncate text-left underline-offset-2 hover:text-accent hover:underline',
        className,
      )}
    >
      {label}
    </button>
  )
}

/** 竞价分时入口（图标按钮，点开看 09:15–09:25 逐点撮合） */
function CurveButton({ symbol, name }: { symbol: string; name: string }) {
  const open = useContext(CurveOpenContext)
  return (
    <button
      type="button"
      onClick={() => open({ symbol, name })}
      title={`${name} · 看当日竞价分时`}
      className="inline-flex items-center gap-0.5 rounded-btn border border-border px-1 py-0.5 text-[10px] text-muted hover:border-accent/40 hover:text-accent"
    >
      <Activity className="h-2.5 w-2.5" />
      分时
    </button>
  )
}

/** 外部终端联动：把代码发给本机同花顺/通达信/大智慧/东方财富 */
function ExternalButton({ symbol }: { symbol: string }) {
  const [busy, setBusy] = useState(false)
  return (
    <button
      type="button"
      disabled={busy}
      onClick={async (e) => {
        e.stopPropagation()
        setBusy(true)
        try {
          const r = await api.longtouOpenExternal(symbol)
          if (r.ok) toast(r.hint, 'success')
          else toast(r.hint, 'error')
        } catch (err) {
          toast((err as Error)?.message || '联动失败', 'error')
        } finally {
          setBusy(false)
        }
      }}
      title="在本机行情终端（同花顺/通达信）里打开这只票"
      className="inline-flex items-center gap-0.5 rounded-btn border border-border px-1 py-0.5 text-[10px] text-muted hover:border-accent/40 hover:text-accent disabled:opacity-50"
    >
      <ExternalLink className="h-2.5 w-2.5" />
      终端
    </button>
  )
}

/** 竞价表格行内的两个入口：竞价分时 + 外部终端 */
function AuctionRowActions({ symbol, name }: { symbol: string; name: string }) {
  return (
    <span className="inline-flex items-center gap-1">
      <CurveButton symbol={symbol} name={name} />
      <ExternalButton symbol={symbol} />
    </span>
  )
}

/** 得分圆点（1~4 档），比进度条更适合表达"秩和分"这种离散口径 */
function ScoreDots({ score, max = 4 }: { score: number; max?: number }) {
  return (
    <span className="inline-flex items-center gap-1" aria-label={`档位 ${score}/${max}`}>
      {Array.from({ length: max }, (_, i) => (
        <span
          key={i}
          className={cn('h-1.5 w-3 rounded-full', i < score ? 'bg-accent/70' : 'bg-border')}
        />
      ))}
    </span>
  )
}

/** 20 日情绪分迷你折线（0~4），不引 echarts —— 一张卡片里的辅助图不值得一个实例 */
function Sparkline({ points }: { points: { date: string; score: number; stage: LongtouStage }[] }) {
  const { path, area, last } = useMemo(() => {
    if (points.length < 2) return { path: '', area: '', last: null as null | (typeof points)[number] }
    const w = 240
    const h = 48
    const step = w / (points.length - 1)
    const y = (v: number) => h - (Math.max(0, Math.min(4, v)) / 4) * h
    const d = points
      .map((p, i) => `${i === 0 ? 'M' : 'L'}${(i * step).toFixed(1)},${y(p.score).toFixed(1)}`)
      .join(' ')
    return {
      path: d,
      area: `${d} L${w},${h} L0,${h} Z`,
      last: points[points.length - 1],
    }
  }, [points])

  if (!path) return <div className="h-12" />
  return (
    <div className="relative">
      <svg viewBox="0 0 240 48" className="h-12 w-full" preserveAspectRatio="none">
        <defs>
          <linearGradient id="longtou-spark" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="currentColor" stopOpacity="0.22" />
            <stop offset="100%" stopColor="currentColor" stopOpacity="0" />
          </linearGradient>
        </defs>
        <g className="text-accent">
          <path d={area} fill="url(#longtou-spark)" />
          <path d={path} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
        </g>
      </svg>
      {last && (
        <span className="absolute -top-1 right-0 text-[10px] tabular-nums text-muted">
          {last.date.slice(5)} · {last.score.toFixed(2)}
        </span>
      )}
    </div>
  )
}

/** 卡片外壳：与 Regime / 概念分析一致的「半透明 surface + 渐变竖条标题」 */
function Card({
  title, icon: Icon, extra, children, className,
}: {
  title: string
  icon?: LucideIcon
  extra?: ReactNode
  children: ReactNode
  className?: string
}) {
  return (
    <section className={cn('bg-surface border border-border rounded-card', className)}>
      <header className="flex items-center justify-between gap-3 px-4 pt-3 pb-2">
        <div className="flex min-w-0 items-center gap-2">
          <span className="h-3.5 w-0.5 rounded-full bg-gradient-to-b from-accent to-accent/20" />
          {Icon && <Icon className="h-3.5 w-3.5 text-muted" strokeWidth={1.8} />}
          <h2 className="truncate text-[13px] font-medium text-foreground">{title}</h2>
        </div>
        {extra}
      </header>
      <div className="px-4 pb-4">{children}</div>
    </section>
  )
}

function Metric({
  label, value, sub, tone,
}: {
  label: string
  value: ReactNode
  sub?: ReactNode
  tone?: 'bull' | 'bear' | 'accent' | 'muted'
}) {
  const toneCls =
    tone === 'bull' ? 'text-bull' : tone === 'bear' ? 'text-bear' : tone === 'accent' ? 'text-accent' : 'text-foreground'
  return (
    <div className="min-w-0">
      <div className="text-[11px] text-muted">{label}</div>
      <div className={cn('mt-0.5 text-[15px] font-medium tabular-nums leading-tight', toneCls)}>{value}</div>
      {sub && <div className="mt-0.5 truncate text-[10px] text-muted">{sub}</div>}
    </div>
  )
}

/** 数据可用性提示条 —— 缺分钟线/五档时把"为什么分数不可信"说清楚，而不是默默给低分 */
function QualityBar({ quality }: { quality: LongtouQuality }) {
  const misses: string[] = []
  if (!quality.minute_ready) misses.push('分钟 K 未落盘 → 首封时间不可用')
  if (!quality.sealed_ready) misses.push('封单额取不到 → 封板强度只按首封与换手')
  if (!quality.plate_ready) misses.push('概念归属表缺失 → 板块/主线判定降级')
  if (misses.length === 0) return null
  return (
    <div className="flex items-start gap-2 rounded-lg border border-warning/25 bg-warning/[0.06] px-3 py-2 text-[11px] text-secondary">
      <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warning" strokeWidth={1.8} />
      <span>
        {misses.join('；')}。依赖这些维度的结论会按「可得权重」归一并在表内标注覆盖率，
        请结合 <span className="text-muted">收盘后重跑（或补齐分钟线/五档）</span>再使用。
      </span>
    </div>
  )
}

function EmotionPanel({ emotion, market }: { emotion: LongtouEmotion; market: LongtouMarket }) {
  const style = STAGE_STYLE[emotion.stage]
  return (
    <Card
      title="短线情绪"
      icon={Gauge}
      extra={
        <div className="flex items-center gap-2">
          <span className={cn('inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px]', style.chip)}>
            <span className={cn('h-1.5 w-1.5 rounded-full', style.dot)} />
            {emotion.stage}
          </span>
          <span className="text-[11px] tabular-nums text-muted">{emotion.score.toFixed(2)} / {emotion.max.toFixed(1)}</span>
        </div>
      }
    >
      <div className="space-y-3">
        <div className="flex items-end justify-between gap-3">
          <div>
            <div className="text-[19px] font-semibold tabular-nums leading-none text-foreground">
              {emotion.score.toFixed(2)}
            </div>
            <div className="mt-1 text-[10px] text-muted">{style.hint}</div>
          </div>
          <div className="flex items-center gap-2 text-[10px] text-muted">
            {emotion.fade && (
              <span className="inline-flex items-center gap-1 rounded border border-bear/25 bg-bear/[0.07] px-1.5 py-0.5 text-bear">
                <TrendingDown className="h-3 w-3" strokeWidth={2} /> 走弱
              </span>
            )}
            {emotion.prev_stage && emotion.prev_stage !== emotion.stage && (
              <span className="inline-flex items-center gap-1">
                {emotion.prev_stage} <ArrowRight className="h-3 w-3" strokeWidth={1.8} /> {emotion.stage}
              </span>
            )}
          </div>
        </div>

        <Sparkline points={emotion.series} />

        <ul className="space-y-1.5">
          {emotion.dims.map((d) => (
            <li key={d.key} className="flex items-center gap-2 text-[11px]">
              <span className="w-16 shrink-0 text-muted">{d.label}</span>
              <span className="w-16 shrink-0 tabular-nums text-secondary">{fmtDim(d.value, d.unit)}</span>
              <ScoreDots score={d.score} />
              <span className="ml-auto shrink-0 tabular-nums text-muted">
                {d.optional ? '可选' : `${d.weight}%`}
              </span>
            </li>
          ))}
        </ul>

        <div className="grid grid-cols-3 gap-2 border-t border-border pt-2 sm:grid-cols-6">
          <Metric label="涨停" value={market.limit_up} tone="bull" sub={`触及 ${market.limit_up_intraday}`} />
          <Metric label="炸板" value={market.broken} sub={`炸板率 ${n(market.broken_rate, 1)}%`} />
          <Metric label="跌停" value={market.limit_down} tone="bear" sub={`触及 ${market.limit_down_intraday}`} />
          <Metric label="最高板" value={`${market.max_boards} 板`} sub={`昨 ${n(market.prev_max_boards)} 板`} />
          <Metric label="晋级率" value={`${n(market.promo_rate, 1)}%`} sub={`昨涨停 ${market.prev_limit_up}`} />
          <Metric label="封板率" value={`${n(market.seal_rate, 1)}%`} sub={`首板 ${market.first_board} 家`} />
        </div>
      </div>
    </Card>
  )
}

function CyclePanel({ overview }: { overview: LongtouOverview }) {
  const { node, mode, position, core, market } = overview
  return (
    <Card
      title="周期节点 · 仓位"
      icon={Waves}
      extra={
        <span className="text-[10px] text-muted">
          {market.phase_label ?? '—'} · {market.phase_source === 'regime' ? 'regime 历史' : '按日线现算'}
        </span>
      }
    >
      <div className="space-y-3">
        <div className="flex items-baseline gap-2">
          <span className="text-[19px] font-semibold leading-none text-foreground">{node.node}</span>
          <span className="text-[11px] tabular-nums text-secondary">
            建议仓位 {node.position_low}%~{node.position_high}%
          </span>
          <span
            className={cn(
              'ml-auto text-[11px] tabular-nums',
              node.board_delta > 0 ? 'text-bull' : node.board_delta < 0 ? 'text-bear' : 'text-muted',
            )}
          >
            高度 {n(market.prev_max_boards)}→{market.max_boards}
            {node.board_delta !== 0 && ` (${node.board_delta > 0 ? '+' : ''}${node.board_delta})`}
          </span>
        </div>
        <p className="text-[11px] leading-relaxed text-muted">{node.note}</p>

        <div className="rounded-lg border border-border bg-elevated/40 px-3 py-2">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <span className={cn('rounded border px-1.5 py-0.5 text-[11px]', MODE_STYLE[mode.mode] ?? MODE_STYLE.mid)}>
                {mode.label}
              </span>
              {mode.degraded && <span className="text-[10px] text-warning">降级判定</span>}
            </div>
            <span className={cn('text-[11px] tabular-nums', position.pct_high > 0 ? 'text-foreground' : 'text-muted')}>
              实际仓位 {position.pct_low}%~{position.pct_high}%
              <span className="ml-1 text-muted">(系数 {position.pos_k.toFixed(2)})</span>
            </span>
          </div>
          <ul className="mt-1.5 space-y-0.5">
            {[...mode.reasons, ...position.reasons].slice(0, 5).map((r, i) => (
              <li key={`${r}-${i}`} className="flex items-start gap-1.5 text-[10px] leading-relaxed text-muted">
                <ChevronRight className="mt-0.5 h-2.5 w-2.5 shrink-0 text-border" strokeWidth={2} />
                {r}
              </li>
            ))}
          </ul>
        </div>

        {core && (
          <div className="flex items-center gap-2 text-[11px]">
            <span className="text-muted">核心标的</span>
            <span className="font-medium text-foreground">{core.name}</span>
            <span className="tabular-nums text-secondary">{core.boards} 板</span>
            {core.first_seal && <span className="tabular-nums text-muted">首封 {core.first_seal}</span>}
            {core.strength ? (
              <span
                className={cn(
                  'rounded px-1.5 py-0.5 text-[10px]',
                  core.strength === '强' ? 'bg-bull/10 text-bull' : core.strength === '弱' ? 'bg-bear/10 text-bear' : 'bg-elevated text-secondary',
                )}
              >
                强度{core.strength}
              </span>
            ) : (
              <span
                className="rounded bg-elevated px-1.5 py-0.5 text-[10px] text-muted"
                title="封板强度依赖首封时间（东财涨停池）与封单额（涨停价挂单），当日缺失时不给结论"
              >
                强度未知
              </span>
            )}
            {core.plate && <span className="ml-auto truncate text-[10px] text-muted">{core.plate}</span>}
          </div>
        )}
      </div>
    </Card>
  )
}

function LadderPanel({ ladder }: { ladder: LongtouLadder }) {
  const tiers = ladder.tiers
  return (
    <div className="space-y-4">
      <Card
        title="连板梯队"
        icon={Layers}
        extra={
          <span className="text-[10px] text-muted">
            {tiers.map((t) => `${t.boards}板${t.count}`).join(' · ')}
            {ladder.ladder_gap ? ` · 断层 @${ladder.ladder_gap}板` : ''}
            {ladder.market.st_limit_up > 0 ? ` · 已剔 ST ${ladder.market.st_limit_up} 家` : ''}
          </span>
        }
      >
        {tiers.length === 0 ? (
          <EmptyState title="当日无涨停梯队" hint="换一个交易日看看，或检查日线 enriched 是否已生成。" />
        ) : (
          <div className="space-y-2">
            {tiers.map((tier) => (
              <div key={tier.boards} className="flex gap-3">
                <div className="flex w-12 shrink-0 flex-col items-center">
                  <span
                    className={cn(
                      'grid h-8 w-8 place-items-center rounded-lg text-[12px] font-semibold tabular-nums',
                      tier.boards >= 5 ? 'bg-warning/12 text-warning'
                        : tier.boards >= 3 ? 'bg-bull/12 text-bull'
                          : tier.boards === 2 ? 'bg-accent/12 text-accent'
                            : 'bg-elevated text-secondary',
                    )}
                  >
                    {tier.boards}
                  </span>
                  <span className="mt-0.5 text-[9px] text-muted">{tier.count} 家</span>
                </div>
                <div className="min-w-0 flex-1 border-l border-dashed border-border pl-3">
                  {tier.count === 0 ? (
                    <div className="flex h-8 items-center text-[11px] text-muted">断层（该高度无人）</div>
                  ) : tier.stocks.length === 0 ? (
                    <div className="flex h-8 items-center text-[11px] text-muted">
                      首板 {tier.count} 家（明细见「低位首板」页签）
                    </div>
                  ) : (
                    <div className="flex flex-wrap gap-1.5">
                      {tier.stocks.map((s) => (
                        <span
                          key={s.symbol}
                          className="inline-flex max-w-full items-center gap-1.5 rounded-md border border-border bg-elevated/40 px-2 py-1 text-[11px]"
                          title={`${s.plate ?? ''} ${s.first_seal ? `首封 ${s.first_seal}` : ''}`}
                        >
                          <StockLink
                            symbol={s.symbol}
                            name={s.name}
                            plate={s.plate}
                            date={ladder.as_of}
                            prevClose={s.close}
                            className="text-foreground"
                          />
                          <span className={cn('tabular-nums', priceColorClass(s.change_pct))}>{pct(s.change_pct)}</span>
                          {s.first_seal && <span className="tabular-nums text-muted">{s.first_seal}</span>}
                          {s.seal_yi !== null && s.seal_yi !== undefined && (
                            <span className="tabular-nums text-muted">{s.seal_yi.toFixed(1)}亿</span>
                          )}
                          {s.is_one_word && <span className="rounded bg-muted/20 px-1 text-[9px] text-secondary">一字</span>}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}
      </Card>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="板块涨停排行" icon={Flame}>
          {ladder.plates.length === 0 ? (
            <p className="py-6 text-center text-[11px] text-muted">概念归属表缺失，无法统计板块家数</p>
          ) : (
            <ul className="space-y-1.5">
              {ladder.plates.slice(0, 8).map((p) => (
                <li key={p.plate} className="flex items-center gap-2 text-[11px]">
                  <span className="w-5 shrink-0 text-center tabular-nums text-muted">{p.count}</span>
                  <span className="truncate text-foreground">{p.plate}</span>
                  <span className="ml-auto shrink-0 tabular-nums text-muted">最高 {p.max_boards} 板</span>
                  <span className="w-16 shrink-0 overflow-hidden rounded-full bg-border">
                    <span
                      className="block h-1 rounded-full bg-accent/60"
                      style={{ width: `${Math.min(100, (p.count / Math.max(1, ladder.plates[0].count)) * 100)}%` }}
                    />
                  </span>
                </li>
              ))}
            </ul>
          )}
        </Card>

        <Card
          title="炸板 / 断板"
          icon={TrendingDown}
          extra={<span className="text-[10px] text-muted">{ladder.broken_stocks.length} 家</span>}
        >
          {ladder.broken_stocks.length === 0 ? (
            <p className="py-6 text-center text-[11px] text-muted">当日无炸板断板</p>
          ) : (
            <div className="max-h-56 space-y-1 overflow-y-auto pr-1">
              {ladder.broken_stocks.slice(0, 24).map((s) => (
                <div key={s.symbol} className="flex items-center gap-2 text-[11px]">
                  <StockLink
                    symbol={s.symbol}
                    name={s.name}
                    plate={s.plate}
                    date={ladder.as_of}
                    className="text-foreground"
                  />
                  <span
                    className={cn(
                      'shrink-0 rounded-sm border px-1 text-[10px]',
                      s.status === 'broken'
                        ? 'border-warning/30 bg-warning/10 text-warning'
                        : 'border-border bg-elevated/40 text-muted',
                    )}
                  >
                    {s.status === 'broken' ? '炸板' : '断板'}
                  </span>
                  <span className="shrink-0 tabular-nums text-muted">
                    {s.status === 'broken' ? `冲 ${s.boards} 板` : `${s.boards} 板断`}
                  </span>
                  <span className={cn('ml-auto shrink-0 tabular-nums', priceColorClass(s.change_pct))}>
                    {pct(s.change_pct)}
                  </span>
                  <span
                    className="w-24 shrink-0 truncate text-right text-[10px] text-muted"
                    title={(s.plates && s.plates.length > 0 ? s.plates : [s.plate ?? '']).join(' / ')}
                  >
                    {s.plate ?? ''}
                  </span>
                </div>
              ))}
            </div>
          )}
        </Card>
      </div>
    </div>
  )
}

type F2sSort = 'score' | 'first_seal' | 'seal' | 'turnover'

const F2S_SORT_LABEL: Record<F2sSort, string> = {
  score: '按分数',
  first_seal: '按首封',
  seal: '按封单比',
  turnover: '按换手',
}

const F2S_GRADES: (LongtouFirstToSecondItem['grade'] | 'all')[] = ['all', 'strong', 'mid', 'watch', 'insufficient']

/** missing 里存的是维度 key，显示成短标签 */
const F2S_MISSING_LABEL: Record<string, string> = {
  first_seal: '首封',
  seal_ratio: '封单',
  turnover: '换手',
  float: '流通',
  plate: '主线',
}

/** 五维配色：首封红 / 封单蓝 / 换手黄 / 流通紫 / 主线绿 */
const F2S_PART_COLOR: Record<string, string> = {
  first_seal: '#F04438',
  seal_ratio: '#3B82F6',
  turnover: '#F79009',
  float: '#A78BFA',
  float_cap: '#A78BFA',
  plate: '#12B76A',
}

const F2S_PART_LABEL: Record<string, string> = {
  first_seal: '首封',
  seal_ratio: '封单',
  turnover: '换手',
  float: '流通',
  float_cap: '流通',
  plate: '主线',
}

/** 分数环：弧长 = 可比分，颜色 = 档位；数字在环里 */
function ScoreRing({
  score,
  grade,
  muted,
}: {
  score: number
  grade: LongtouFirstToSecondItem['grade']
  muted: boolean
}) {
  const r = 15
  const len = 2 * Math.PI * r
  const ratio = Math.max(0, Math.min(100, score)) / 100
  const tone = muted
    ? '#71717A'
    : grade === 'strong'
      ? '#F04438'
      : grade === 'mid'
        ? '#3B82F6'
        : grade === 'watch'
          ? '#F79009'
          : '#71717A'
  return (
    <span
      className="relative inline-flex h-9 w-9 shrink-0 items-center justify-center"
      title={`可比分 ${score}（按可得维度归一到 100）`}
    >
      <svg viewBox="0 0 36 36" className="h-9 w-9 -rotate-90">
        <circle cx="18" cy="18" r={r} fill="none" stroke="#3F3F46" strokeWidth="3" />
        <circle
          cx="18"
          cy="18"
          r={r}
          fill="none"
          stroke={tone}
          strokeWidth="3"
          strokeLinecap="round"
          strokeDasharray={`${len * ratio} ${len}`}
        />
      </svg>
      <span
        className={cn(
          'absolute text-[11px] font-semibold tabular-nums',
          muted ? 'text-muted/70' : 'text-foreground',
        )}
      >
        {score}
      </span>
    </span>
  )
}

/** 五维雷达：五个轴 = 五个维度，半径 = 得分/满分；缺数据的维度贴最小圈并划掉图例 */
function ScoreRadar({
  parts,
  grade,
  muted,
}: {
  parts: LongtouScorePart[]
  grade: LongtouFirstToSecondItem['grade']
  muted: boolean
}) {
  const size = 94
  const c = size / 2
  const R = 32
  const n = Math.max(parts.length, 3)
  const angle = (i: number) => ((-90 + (360 / n) * i) * Math.PI) / 180
  const at = (i: number, r: number): [number, number] => [c + Math.cos(angle(i)) * r, c + Math.sin(angle(i)) * r]
  const ratio = (p: LongtouScorePart) =>
    p.available && p.weight > 0 ? Math.max(0, Math.min(1, p.score / p.weight)) : 0
  const points = parts.map((p, i) => at(i, Math.max(2, R * ratio(p))).join(',')).join(' ')
  const tone = muted
    ? '#71717A'
    : grade === 'strong'
      ? '#F04438'
      : grade === 'mid'
        ? '#3B82F6'
        : grade === 'watch'
          ? '#F79009'
          : '#A1A1AA'
  return (
    <svg viewBox={`0 0 ${size} ${size}`} className="h-[76px] w-[76px] shrink-0">
      {[1 / 3, 2 / 3, 1].map((f) => (
        <polygon
          key={f}
          points={parts.map((_, i) => at(i, R * f).join(',')).join(' ')}
          fill="none"
          stroke="#3F3F46"
          strokeWidth={f === 1 ? 1 : 0.6}
        />
      ))}
      {parts.map((p, i) => {
        const [x, y] = at(i, R)
        return <line key={p.key} x1={c} y1={c} x2={x} y2={y} stroke="#3F3F46" strokeWidth="0.6" />
      })}
      <polygon points={points} fill={tone} fillOpacity={muted ? 0.18 : 0.28} stroke={tone} strokeWidth="1.4" />
      {parts.map((p, i) => {
        const [x, y] = at(i, Math.max(2, R * ratio(p)))
        return (
          <circle
            key={p.key}
            cx={x}
            cy={y}
            r={2.2}
            fill={p.available ? (F2S_PART_COLOR[p.key] ?? '#71717A') : '#52525B'}
          />
        )
      })}
    </svg>
  )
}

function F2sRow({ item, asOf }: { item: LongtouFirstToSecondItem; asOf: string }) {
  const grade = GRADE_STYLE[item.grade]
  const unsealed = !item.sealed_now
  const sealRatio = item.seal_yi !== null && item.circ_yi ? (item.seal_yi / item.circ_yi) * 100 : null
  const brokeCls = 'border-warning/40 bg-warning/10 text-warning'
  return (
    <tr
      className={cn(
        'border-b border-border/60 align-top last:border-0',
        unsealed ? 'bg-muted/5 text-muted/70' : 'hover:bg-elevated/25',
        !unsealed && item.grade === 'insufficient' && 'opacity-75',
      )}
    >
      <td className="px-2 py-2">
        <div className="flex flex-col gap-0.5">
          <span className="flex items-center gap-1">
            <StockLink
              symbol={item.symbol}
              name={item.name}
              plate={item.plate}
              date={asOf}
              prevClose={item.close}
              className={cn('text-[12px] font-medium', unsealed ? 'text-muted' : 'text-foreground')}
            />
            {item.is_one_word && <span className="rounded bg-muted/20 px-1 text-[9px] text-secondary">一字</span>}
            {item.is_st && <span className="rounded bg-bear/10 px-1 text-[9px] text-bear">ST</span>}
            {unsealed && (
              <span
                className="rounded border border-border px-1 text-[9px] text-muted"
                title={[
                  '收盘没封住，不能按首板买；只留作当日情绪参考',
                  item.touch_time ? `首次摸板 ${item.touch_time}` : '',
                  item.break_count > 0 ? `盘中炸开 ${item.break_count} 次` : '',
                ]
                  .filter(Boolean)
                  .join('，')}
              >
                未封
              </span>
            )}
            {item.sealed_now && (item.break_count > 0 || item.first_break_time) && (
              <span
                className={cn('rounded border px-1 text-[9px] tabular-nums', brokeCls)}
                title={[
                  `封住后盘中炸开 ${item.break_count || 1} 次`,
                  item.first_break_time ? `首次炸板 ${item.first_break_time}` : '',
                  item.last_seal ? `回封 ${item.last_seal}` : '',
                ]
                  .filter(Boolean)
                  .join('，')}
              >
                炸板
                {item.first_break_time ? ` ${item.first_break_time}` : ''}
                {item.break_count > 1 ? ` ×${item.break_count}` : ''}
              </span>
            )}
          </span>
          <span className="tabular-nums text-[10px] text-muted">{item.symbol}</span>
        </div>
      </td>
      <td className="px-2 py-2 text-right">
        <div className="flex flex-col items-end gap-0.5">
          <span className={cn('text-[11px] tabular-nums', unsealed ? 'text-muted' : 'text-foreground')}>
            {item.close === null ? '—' : item.close.toFixed(2)}
          </span>
          <span className={cn('text-[10px] tabular-nums', unsealed ? 'text-muted' : priceColorClass(item.change_pct))}>
            {pct(item.change_pct)}
          </span>
        </div>
      </td>
      <td className="px-2 py-2">
        <div className="flex items-center justify-end gap-2">
          <div className="flex flex-col items-end gap-0.5">
            <span
              className={cn(
                'text-[10px] tabular-nums',
                item.partial ? 'text-muted' : 'text-muted/50',
              )}
              title="按可得维度归一到 100 的可比分数"
            >
              {item.partial ? `≈${item.score_pct}` : '满分'}
            </span>
            <span
              className={cn(
                'rounded border px-1 text-[9px]',
                unsealed ? 'border-border/60 text-muted/70' : grade.cls,
              )}
              title={item.grade === 'insufficient' ? '数据覆盖率不足，不给交易结论' : undefined}
            >
              {grade.label}
            </span>
          </div>
          <ScoreRing score={item.score_pct} grade={item.grade} muted={unsealed} />
        </div>
      </td>
      <td className="px-2 py-2">
        <div className="flex items-start gap-2">
          <ScoreRadar parts={item.parts} grade={item.grade} muted={unsealed} />
          <div className="min-w-0 flex-1 space-y-[3px] pt-1">
            {item.parts.map((p) => (
              <div
                key={p.key}
                className="flex items-center gap-1 text-[9px] leading-none"
                title={`${p.label} ${p.score}/${p.weight}${p.available ? '' : '（缺数据，不计分）'}${
                  p.note ? ` · ${p.note}` : ''
                }`}
              >
                <span
                  className="h-1.5 w-1.5 shrink-0 rounded-full"
                  style={{ backgroundColor: p.available ? (F2S_PART_COLOR[p.key] ?? '#71717A') : '#3F3F46' }}
                />
                <span className={p.available ? 'text-muted' : 'text-muted/50 line-through'}>
                  {F2S_PART_LABEL[p.key] ?? p.label}
                </span>
                <span className={cn('ml-auto tabular-nums', p.available ? 'text-secondary' : 'text-muted/50')}>
                  {p.available ? p.score : '—'}
                </span>
              </div>
            ))}
          </div>
        </div>
        <div className="mt-1 flex items-center gap-1.5 text-[9px]">
          <span className={cn('tabular-nums', item.available_weight >= 60 ? 'text-muted' : 'text-warning')}>
            覆盖 {item.available_weight}%
          </span>
          {item.missing.length > 0 && (
            <span className="truncate text-warning/90" title={`缺：${item.missing.join('、')}`}>
              缺 {item.missing.map((m) => F2S_MISSING_LABEL[m] ?? m).join('/')}
            </span>
          )}
        </div>
      </td>
      <td
        className={cn(
          'px-2 py-2 text-right text-[11px] tabular-nums',
          unsealed ? 'text-muted/70' : 'text-secondary',
        )}
        title={unsealed && item.touch_time ? `摸板 ${item.touch_time}，但没封住` : undefined}
      >
        {item.first_seal ?? (item.touch_time ? `触 ${item.touch_time}` : '—')}
      </td>
      <td className="px-2 py-2 text-right text-[11px] tabular-nums text-secondary">
        {sealRatio === null ? '—' : `${sealRatio.toFixed(2)}%`}
        {item.seal_yi !== null && item.seal_yi !== undefined && (
          <span className="ml-1 text-[9px] text-muted">{item.seal_yi.toFixed(1)}亿</span>
        )}
      </td>
      <td className="px-2 py-2 text-right text-[11px] tabular-nums text-secondary">
        {item.turnover === null ? '—' : `${item.turnover.toFixed(1)}%`}
      </td>
      <td className="px-2 py-2 text-right text-[11px] tabular-nums text-secondary">
        {item.circ_yi === null ? '—' : `${item.circ_yi.toFixed(0)}亿`}
      </td>
      <td className="px-2 py-2">
        <PlateCell plate={item.plate} alt={item.plate_alt} kind={item.plate_kind} plates={item.plates} />
      </td>
      <td className="px-2 py-2">
        {unsealed ? (
          <span
            className="rounded border border-border px-1.5 py-0.5 text-[10px] text-muted/80"
            title={item.flags.length > 0 ? item.flags.join('；') : '收盘没封住，不进首板候选'}
          >
            未封·不参与
          </span>
        ) : (
          <span className="flex flex-wrap items-center gap-1">
            <span
              className={cn('rounded border px-1.5 py-0.5 text-[10px]', grade.cls)}
              title={item.flags.length > 0 ? item.flags.join('；') : undefined}
            >
              {item.action || grade.label}
            </span>
            {item.pattern && (
              <span
                className="rounded border border-border px-1.5 py-0.5 text-[10px] text-secondary"
                title={[item.pattern.note, ...(item.pattern.tags || [])].join('；')}
              >
                {item.pattern.label}
              </span>
            )}
          </span>
        )}
      </td>
    </tr>
  )
}


function FirstToSecondPanel({ data }: { data: LongtouFirstToSecond }) {
  const [grade, setGrade] = useState<LongtouFirstToSecondItem['grade'] | 'all'>('all')
  const [sort, setSort] = useState<F2sSort>('first_seal')

  const counts = useMemo(() => {
    const c: Record<string, number> = { all: data.items.length }
    for (const g of ['strong', 'mid', 'watch', 'insufficient'] as const) {
      c[g] = data.items.filter((i) => i.grade === g && i.sealed_now).length
    }
    return c
  }, [data.items])

  const opened = data.opened ?? data.items.filter((i) => !i.sealed_now).length

  const items = useMemo(() => {
    const list = data.items.filter((i) => grade === 'all' || i.grade === grade)
    const sealOf = (i: LongtouFirstToSecondItem) => (i.seal_yi !== null && i.circ_yi ? i.seal_yi / i.circ_yi : -1)
    const sealTime = (i: LongtouFirstToSecondItem) => i.first_seal ?? '99:99'
    if (sort === 'first_seal')
      list.sort((a, b) => sealTime(a).localeCompare(sealTime(b)) || b.score_pct - a.score_pct)
    else if (sort === 'seal') list.sort((a, b) => sealOf(b) - sealOf(a))
    else if (sort === 'turnover') list.sort((a, b) => (b.turnover ?? -1) - (a.turnover ?? -1))
    else list.sort((a, b) => b.score_pct - a.score_pct || b.score - a.score)
    return list
  }, [data.items, grade, sort])

  return (
    <Card
      title="低位首板打分"
      icon={Sparkles}
      extra={
        <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px] text-muted">
          <span>
            封住 <span className="tabular-nums text-foreground">{data.total}</span> 家
          </span>
          <span className="text-border">|</span>
          <span title="摸过涨停价、收盘没封住：灰行，不进首板候选">
            未封 <span className="tabular-nums text-foreground">{opened}</span> 家
          </span>
          <span className="text-border">|</span>
          <span>
            主线 <span className="text-foreground">{data.main_plate ?? '—'}</span>
          </span>
          <span className="text-border">|</span>
          <span title="打板 / 半仓 两档的分数线">
            阈值 <span className="tabular-nums text-foreground">{data.grade_strong}</span>/
            <span className="tabular-nums text-foreground">{data.grade_mid}</span>
          </span>
        </span>
      }
    >
      {data.items.length === 0 ? (
        <EmptyState title="当日没有首板标的" hint="换一个交易日，或检查当日 enriched 是否已生成。" />
      ) : (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <div className="flex items-center overflow-hidden rounded-btn border border-border">
              {F2S_GRADES.map((g) => (
                <button
                  key={g}
                  type="button"
                  onClick={() => setGrade(g)}
                  className={cn(
                    'px-2 py-1 text-[10px] transition-colors',
                    g === grade ? 'bg-elevated text-foreground' : 'text-muted hover:text-secondary',
                  )}
                >
                  {g === 'all' ? '全部' : GRADE_STYLE[g].label}
                  <span className="ml-1 tabular-nums text-muted">{counts[g] ?? 0}</span>
                </button>
              ))}
            </div>
            <div className="ml-auto flex items-center overflow-hidden rounded-btn border border-border">
              {(['first_seal', 'score', 'seal', 'turnover'] as F2sSort[]).map((k) => (
                <button
                  key={k}
                  type="button"
                  onClick={() => setSort(k)}
                  className={cn(
                    'px-2 py-1 text-[10px] transition-colors',
                    k === sort ? 'bg-elevated text-foreground' : 'text-muted hover:text-secondary',
                  )}
                >
                  {F2S_SORT_LABEL[k]}
                </button>
              ))}
            </div>
          </div>

          {items.length === 0 ? (
            <p className="py-8 text-center text-[11px] text-muted">该档位当日没有标的</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[1080px] border-collapse text-[11px]">
                <thead>
                  <tr className="border-b border-border text-left text-[10px] text-muted">
                    <th className="px-2 py-1.5">标的</th>
                    <th className="px-2 py-1.5 text-right">收盘</th>
                    <th className="px-2 py-1.5 text-right">分数</th>
                    <th className="px-2 py-1.5">五维雷达</th>
                    <th className="px-2 py-1.5 text-right">首封</th>
                    <th className="px-2 py-1.5 text-right">封单/流通</th>
                    <th className="px-2 py-1.5 text-right">换手</th>
                    <th className="px-2 py-1.5 text-right">流通</th>
                    <th className="px-2 py-1.5">板块</th>
                    <th className="px-2 py-1.5">结论</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((it) => (
                    <F2sRow key={it.symbol} item={it} asOf={data.as_of} />
                  ))}
                </tbody>
              </table>
            </div>
          )}

          <p className="text-[10px] leading-relaxed text-muted">
            按首封时间从早到晚排（首封时间取自东财涨停池 fbt，没封住的取首次触板时间）；深灰行（标「未封」）= 今天摸过涨停价但收盘没封住，
            只作情绪参考、不进首板候选，也不给首封分。「炸板」= 封住后又被砸开（回封过的也标，×N 是次数，悬停看回封时间）。五维权重：首封 {35} + 封单比 {25} + 换手{' '}
            {20} + 流通盘 {10} + 主线 {10}。右边雷达的五个轴半径 = 该维得分 ÷ 满分（首封红 / 封单蓝 / 换手黄 / 流通紫 / 主线绿），
            形状越饱满说明得分越集中在那几个维度；缺数据的维度贴最小圈、图例划掉、数值显示「—」，不计分，总分按可得权重归一，另给「≈」可比分；
            覆盖率不足 {data.coverage_min}% 时只标档位不给交易结论。
          </p>
        </div>
      )}
    </Card>
  )
}


const BREAK_PHASE_STYLE: Record<string, string> = {
  open: 'border-bear/40 bg-bear/10 text-bear',
  morning: 'border-warning/40 bg-warning/10 text-warning',
  afternoon: 'border-border bg-elevated/60 text-secondary',
  close: 'border-accent/40 bg-accent/10 text-accent',
}

type RelaySort = 'score' | 'boards' | 'time'

const RELAY_SORT_LABEL: Record<RelaySort, string> = {
  score: '按接力强度',
  boards: '按断板高度',
  time: '按断板时点',
}

type RelayKind = LongtouRelayItem['verdict']['kind']

const RELAY_KIND_LABEL: Record<RelayKind, string> = {
  sector: '板块接力',
  space: '空间接力',
  ebb: '退潮',
  none: '无候选',
}

const RELAY_TONE_BOX: Record<LongtouRelayEvidence['tone'], string> = {
  good: 'border-bull/35 bg-bull/[0.06]',
  bad: 'border-bear/35 bg-bear/[0.06]',
  flat: 'border-border/70 bg-elevated/30',
}
const RELAY_TONE_TEXT: Record<LongtouRelayEvidence['tone'], string> = {
  good: 'text-bull',
  bad: 'text-bear',
  flat: 'text-secondary',
}
const RELAY_ACCENT: Record<string, string> = {
  sector: 'border-l-bull/60',
  space: 'border-l-accent/60',
  ebb: 'border-l-bear/60',
  none: 'border-l-border',
}

/** 断板股一张卡：抬头（谁、断几板、怎么断）→ 六格依据 → 一句话解读 → 候选与结论 */
function RelayRow({ item }: { item: LongtouRelayItem }) {
  const vs = VERDICT_STYLE[item.verdict.kind]
  const phaseCls = item.break_phase ? BREAK_PHASE_STYLE[item.break_phase] : 'border-border bg-elevated/50 text-muted'
  const ev = item.evidence ?? []
  const shown = item.candidates.slice(0, 3)
  const rest = item.candidates.length - shown.length
  const plates = item.plates && item.plates.length > 0 ? item.plates : item.plate ? [item.plate] : []
  return (
    <div
      className={cn(
        'overflow-hidden rounded-card border border-l-2 border-border bg-surface',
        RELAY_ACCENT[item.verdict.kind] ?? 'border-l-border',
        item.verdict.kind === 'ebb' && 'opacity-90',
      )}
    >
      <div className="space-y-2 px-3 py-2.5">
        <div className="flex flex-wrap items-start gap-x-3 gap-y-1">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <StockLink symbol={item.symbol} name={item.name} plate={item.plate} className="text-[13px] font-semibold" />
              {item.was_market_top && (
                <span className="rounded bg-bear/10 px-1 text-[9px] text-bear" title="断板前是市场最高板">
                  前任龙头
                </span>
              )}
              <span className="rounded bg-warning/10 px-1 text-[10px] tabular-nums text-warning">断 {item.broken_boards} 板</span>
              <span className={cn('rounded border px-1 text-[9px]', phaseCls)}>
                {item.break_phase_label ?? (item.touched_limit ? '触板未封' : '没摸板')}
              </span>
              {(item.break_time || item.touch_time) && (
                <span className="text-[10px] tabular-nums text-muted">
                  {item.break_time ? `炸 ${item.break_time}` : `触 ${item.touch_time}`}
                </span>
              )}
              {item.today_break_count ? (
                <span className="text-[9px] text-bear" title="东财涨停池统计的炸板次数">
                  炸 {item.today_break_count} 次
                </span>
              ) : null}
            </div>
            <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[10px] text-muted">
              <span title={plates.join(' / ')}>{plates.join(' / ') || '—'}</span>
              {item.prev_plate && item.prev_plate !== item.plate && <span>（昨 {item.prev_plate}）</span>}
              <span className="tabular-nums">
                板块 {item.plate_yday_limit_up} → {item.plate_today_limit_up}
                <span className={cn('ml-1', item.plate_health > 0 ? 'text-bull' : item.plate_health < 0 ? 'text-bear' : '')}>
                  {item.plate_health > 0 ? `+${item.plate_health}` : item.plate_health}
                </span>
              </span>
              {item.plate_leader_today && (
                <span className="tabular-nums">
                  最高 {item.plate_leader_today.name} {item.plate_leader_today.boards} 板
                </span>
              )}
            </div>
          </div>
          <div className="shrink-0 text-right">
            <div className="text-[17px] font-semibold leading-none tabular-nums text-foreground">
              {item.relay_score}
              <span className="ml-0.5 text-[9px] font-normal text-muted">强度</span>
            </div>
            <div className="mt-1 ml-auto h-1 w-24 overflow-hidden rounded-full bg-border/50">
              <span
                className="block h-full"
                style={{
                  width: `${Math.max(4, Math.min(100, item.relay_score))}%`,
                  backgroundColor: item.verdict.kind === 'ebb' ? '#71717A' : '#3B82F6',
                }}
              />
            </div>
          </div>
        </div>

        {ev.length > 0 && (
          <div className="grid grid-cols-2 gap-1.5 sm:grid-cols-3 lg:grid-cols-6">
            {ev.map((e) => (
              <div key={e.key} className={cn('rounded border px-1.5 py-1', RELAY_TONE_BOX[e.tone])} title={e.note}>
                <div className="text-[9px] leading-none text-muted">{e.label}</div>
                <div className={cn('mt-0.5 text-[11px] font-medium tabular-nums', RELAY_TONE_TEXT[e.tone])}>{e.value}</div>
              </div>
            ))}
          </div>
        )}

        {item.read && (
          <div className="flex items-start gap-1 text-[10.5px] leading-relaxed text-secondary">
            <Lightbulb size={11} className="mt-[2px] shrink-0 text-warning" />
            <span>{item.read}</span>
          </div>
        )}

        <div className="flex flex-wrap items-start gap-2 border-t border-border/60 pt-2">
          <div className="min-w-0 flex-1">
            <div className="mb-1 text-[9px] text-muted">
              谁来接力 · {item.candidate_source === 'plate' ? '同板块有票还在封' : '板块内没人，按梯队高度兜底'}
            </div>
            {shown.length === 0 ? (
              <span className="text-[10px] text-muted">— 今天没有可接的票</span>
            ) : (
              <div className="flex flex-wrap gap-1.5">
                {shown.map((c) => (
                  <span
                    key={c.symbol}
                    className="inline-flex items-center gap-1 rounded border border-border bg-elevated/40 px-1.5 py-0.5 text-[10px]"
                    title={[
                      `候选强度 ${c.score}：高度 40 + 首封 30 + 封单 20 + 新晋 10`,
                      c.first_seal ? `首封 ${c.first_seal}` : '',
                      c.seal_yi != null ? `封单 ${c.seal_yi.toFixed(2)} 亿` : '',
                      c.seal_ratio_pct != null ? `封成比 ${c.seal_ratio_pct.toFixed(2)}%` : '',
                      c.is_fresh ? '今日新晋' : '',
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  >
                    <StockLink symbol={c.symbol} name={c.name} className="text-foreground" />
                    <span className="tabular-nums text-accent">{c.boards}板</span>
                    {c.boards_diff != null && (
                      <span className="tabular-nums text-muted" title="相对断板股昨日高度">
                        {c.boards_diff > 0 ? `+${c.boards_diff}` : c.boards_diff}
                      </span>
                    )}
                    {c.is_fresh && <span className="rounded bg-bull/10 px-1 text-[9px] text-bull">新</span>}
                    {c.seal_ratio_pct != null && (
                      <span className="tabular-nums text-muted">封 {c.seal_ratio_pct.toFixed(2)}%</span>
                    )}
                    <span className="tabular-nums text-foreground">{c.score}</span>
                  </span>
                ))}
                {rest > 0 && <span className="self-center text-[10px] text-muted">还有 {rest} 只</span>}
              </div>
            )}
          </div>
          <div className="max-w-[300px] shrink-0">
            <span className={cn('inline-block rounded border px-1.5 py-0.5 text-[10px]', vs.cls)}>{item.verdict.label}</span>
            <div className="mt-1 line-clamp-3 text-[10px] leading-relaxed text-muted" title={item.verdict.detail}>
              {item.verdict.detail}
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}

const TOMORROW_TONE: Record<string, string> = {
  重点: 'border-bull/50 bg-bull/15 text-bull',
  关注: 'border-accent/50 bg-accent/15 text-accent',
  观察: 'border-border bg-surface-2/60 text-muted',
}

/** 明日预期：把断板质量 + 板块 + 候选强度排成明天早盘的盯盘清单 */
function RelayTomorrowCard({ rows }: { rows: LongtouRelayTomorrow[] }) {
  return (
    <Card
      title="明日预期 · 优选"
      icon={Lightbulb}
      extra={<span className="text-[10px] text-muted">按断板质量 × 板块是否退潮 × 同板块还有票在封 排序</span>}
    >
      <ol className="space-y-1.5">
        {rows.map((r, idx) => (
          <li key={r.symbol} className="flex flex-wrap items-center gap-2 rounded-md border border-border/60 bg-surface-2/30 px-2 py-1.5">
            <span className="w-4 text-right text-[11px] tabular-nums text-muted">{idx + 1}</span>
            <span className={cn('rounded border px-1 py-0.5 text-[10px]', TOMORROW_TONE[r.tier] ?? TOMORROW_TONE['观察'])}>
              {r.tier}
            </span>
            <StockLink symbol={r.symbol} name={r.name} className="font-medium" />
            <span className="text-[10px] text-muted">
              {r.boards != null ? `昨断 ${r.boards} 板` : ''} {r.plate ? `· ${r.plate}` : ''}
            </span>
            {r.candidates.length > 0 && (
              <span className="text-[10px] text-accent">接力看 {r.candidates.join(' / ')}</span>
            )}
            <span className="ml-auto text-[13px] font-bold tabular-nums">{r.score}</span>
          </li>
        ))}
      </ol>
      <ul className="mt-2 space-y-1 text-[10px] leading-relaxed text-muted">
        {rows.slice(0, 3).map((r) => (
          <li key={`${r.symbol}-w`} className="flex gap-1.5">
            <span className="text-secondary">{r.name}</span>
            <span>：{r.watch}</span>
          </li>
        ))}
      </ul>
      <p className="mt-2 text-[10px] leading-relaxed text-muted">
        这是<strong>盯盘顺序</strong>不是买入信号：分数只表示「断板质量 + 板块没退潮 + 同板块还有票在封」的相对强弱，
        竞价没给出承接（低开超过 3%、量比不到 2）就跳过，别为了排名硬做。
      </p>
    </Card>
  )
}

function RelayPanel({ data }: { data: LongtouRelay }) {
  const [sort, setSort] = useState<RelaySort>('score')
  const [kind, setKind] = useState<RelayKind | 'all'>('all')
  const counts = useMemo(() => {
    const c: Record<string, number> = { all: data.items.length, sector: 0, space: 0, ebb: 0, none: 0 }
    for (const it of data.items) c[it.verdict.kind] = (c[it.verdict.kind] ?? 0) + 1
    return c
  }, [data.items])
  const items = useMemo(() => {
    const list = data.items.filter((it) => kind === 'all' || it.verdict.kind === kind)
    if (sort === 'boards') list.sort((a, b) => b.broken_boards - a.broken_boards || b.relay_score - a.relay_score)
    else if (sort === 'time')
      list.sort((a, b) => (a.break_time ?? '99:99').localeCompare(b.break_time ?? '99:99'))
    else list.sort((a, b) => b.relay_score - a.relay_score || b.broken_boards - a.broken_boards)
    return list
  }, [data.items, sort, kind])
  const base = data.base_rate

  return (
    <div className="space-y-3">
      <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-5">
        <Metric
          label="高位断板"
          value={`${data.counts.broken_high} 只`}
          sub={`板块接力 ${data.counts.sector} · 空间接力 ${data.counts.space} · 退潮 ${data.counts.ebb}`}
        />
        <Metric label="情绪分" value={data.emotion_score.toFixed(2)} sub={data.market.phase_label ?? '—'} />
        <Metric
          label="历史接力率"
          value={base?.rate === null || base?.rate === undefined ? '—' : `${base.rate.toFixed(1)}%`}
          sub={base ? `${base.success}/${base.samples} 次 · 近 ${base.days} 日` : '样本不足'}
          tone="accent"
        />
        <Metric
          label="3 板以上断板接力率"
          value={base?.high_rate === null || base?.high_rate === undefined ? '—' : `${base.high_rate.toFixed(1)}%`}
          sub={base ? `${base.high_success}/${base.high_samples} 次` : '样本不足'}
          tone="bear"
        />
        <Metric
          label="候选次日命中"
          value={
            data.verify?.top_rate === null || data.verify?.top_rate === undefined
              ? '—'
              : `${data.verify.top_rate.toFixed(1)}%`
          }
          sub={
            data.verify
              ? `任一候选 ${data.verify.any_rate ?? '—'}% · ${data.verify.events} 次事件`
              : '样本不足'
          }
          tone="bull"
        />
      </div>

      {data.tomorrow && data.tomorrow.length > 0 && <RelayTomorrowCard rows={data.tomorrow} />}

      <Card
        title="断板接力"
        icon={Activity}
        extra={
          <span className="flex flex-wrap items-center gap-1.5 text-[10px] text-muted">
            {(['all', 'sector', 'space', 'ebb'] as const).map((k) => (
              <button
                key={k}
                type="button"
                onClick={() => setKind(k)}
                className={cn(
                  'rounded-btn border px-1.5 py-0.5 transition-colors',
                  k === kind
                    ? 'border-border bg-elevated text-foreground'
                    : 'border-transparent text-muted hover:text-secondary',
                )}
              >
                {k === 'all' ? '全部' : RELAY_KIND_LABEL[k]} {counts[k] ?? 0}
              </button>
            ))}
            <span className="ml-1 flex items-center overflow-hidden rounded-btn border border-border">
              {(['score', 'boards', 'time'] as RelaySort[]).map((k) => (
                <button
                  key={k}
                  type="button"
                  onClick={() => setSort(k)}
                  className={cn(
                    'px-1.5 py-0.5 transition-colors',
                    k === sort ? 'bg-elevated text-foreground' : 'text-muted hover:text-secondary',
                  )}
                >
                  {RELAY_SORT_LABEL[k]}
                </button>
              ))}
            </span>
          </span>
        }
      >
        {data.items.length === 0 ? (
          <EmptyState
            title="当日没有高位断板"
            hint="断板接力只在「昨日 2 板以上、今日未封」时产生；普涨日通常是空的。"
          />
        ) : (
          <div className="space-y-2">
            {items.map((it) => (
              <RelayRow key={it.symbol} item={it} />
            ))}
          </div>
        )}
        <p className="mt-3 text-[10px] leading-relaxed text-muted">
          断板时点 = 当日最后一次触板后首次跌破涨停价的那一分钟（优先分钟线，缺数据时用腾讯分时兜底，再退到涨停池的炸板记录）：
        上午之前炸板多为资金撤退，尾盘炸板次日仍有反包预期。六格依据里「放量」= 今日换手 ÷ 昨日换手 ≥ 1.5，「跌停/大跌」看今日收盘涨幅，
        「距涨停」= 涨停幅度 - 今日涨幅（触板才有意义），「昨封质量」看昨日首封时间与炸板次数。
          左侧色条 = 接力类型：红=同板块还有资金在做，蓝=同板块没了只能往更高梯队找，绿=板块退潮。
          历史接力率是同一口径下的基准率（近 {base?.days ?? 0} 个交易日里「断板当日同板块仍有涨停」的比例）；
          「候选次日命中」是回填验证——断板当日排第一的板块内候选，第二天还封在涨停板上的比例，用来判断这个候选信号到底多值钱。都不是预测。
        </p>
      </Card>
    </div>
  )
}

function CycleMatrixPanel({
  data,
  span,
  onSpanChange,
}: {
  data: LongtouCycle
  span: number
  onSpanChange: (days: number) => void
}) {
  const days = data.days
  const heights = useMemo(() => {
    const set = new Set<number>()
    for (const d of days) for (const k of Object.keys(d.ladder)) set.add(Number(k))
    return [...set].sort((a, b) => b - a).slice(0, 6)
  }, [days])

  if (days.length === 0) {
    return <EmptyState title="暂无周期数据" hint="该日之前没有可用的日线分区" />
  }

  const head = (label: string) => (
    <th className="sticky left-0 z-10 w-[68px] min-w-[68px] border-b border-border bg-surface px-2 py-1.5 text-left text-[10px] font-normal text-muted">
      {label}
    </th>
  )
  const row = (key: string, label: string, render: (d: LongtouCycleDay) => ReactNode) => (
    <tr key={key}>
      {head(label)}
      {days.map((d) => (
        <td key={d.date} className="border-b border-border/50 px-2 py-1.5 align-top">
          {render(d)}
        </td>
      ))}
    </tr>
  )

  return (
    <Card
      title="情绪周期矩阵"
      icon={Waves}
      extra={
        <span className="flex items-center gap-2 text-[10px] text-muted">
          <span>近 {days.length} 个交易日 · 收盘口径</span>
          <span className="flex items-center overflow-hidden rounded-btn border border-border">
            {[30, 60, 120].map((d) => (
              <button
                key={d}
                type="button"
                onClick={() => onSpanChange(d)}
                className={cn(
                  'px-1.5 py-0.5 tabular-nums transition-colors',
                  d === span
                    ? 'bg-elevated text-foreground'
                    : 'text-muted hover:text-secondary',
                )}
              >
                {d}日
              </button>
            ))}
          </span>
        </span>
      }
    >
      <div className="overflow-x-auto">
        <table className="w-full border-separate border-spacing-0 text-[11px]">
          <thead>
            <tr>
              {head('交易日')}
              {days.map((d) => {
                const style = d.stage ? STAGE_STYLE[d.stage] : null
                return (
                  <th
                    key={d.date}
                    className={cn(
                      'min-w-[104px] border-b border-border px-2 py-1.5 text-left text-[10px] font-medium tabular-nums',
                      d.date === data.as_of ? 'text-foreground' : 'text-secondary',
                    )}
                  >
                    <span className="inline-flex items-center gap-1">
                      {style && <span className={cn('h-1.5 w-1.5 rounded-full', style.dot)} />}
                      {d.date.slice(5)}
                      {d.date === data.as_of && (
                        <span className="rounded-sm bg-accent/15 px-1 text-[9px] text-accent">最新</span>
                      )}
                    </span>
                  </th>
                )
              })}
            </tr>
          </thead>
          <tbody>
            {row('index', '指数情绪', (d) => (
              <span className="inline-flex items-baseline gap-1">
                <span className="text-foreground">{d.index_state ?? '—'}</span>
                {d.index_pct != null && (
                  <span
                    className={cn(
                      'tabular-nums text-[10px]',
                      d.index_pct > 0 ? 'text-bull' : d.index_pct < 0 ? 'text-bear' : 'text-muted',
                    )}
                  >
                    {d.index_pct > 0 ? '+' : ''}{n(d.index_pct, 2)}%
                  </span>
                )}
              </span>
            ))}
            {row('stage', '短线情绪', (d) => {
              const style = d.stage ? STAGE_STYLE[d.stage] : null
              return d.stage ? (
                <span className={cn('inline-flex items-center gap-1 rounded-sm border px-1 text-[10px]', style?.chip)}>
                  {d.stage}
                  <span className="tabular-nums opacity-70">
                    {d.emotion_pct == null ? n(d.emotion_score, 2) : `${n(d.emotion_pct, 0)}%`}
                  </span>
                </span>
              ) : (
                <span className="text-muted">—</span>
              )
            })}
            {row('forecast', '明日预判', (d) => (
              <span className="text-secondary">{d.forecast ?? '—'}</span>
            ))}
            {row('node', '周期节点', (d) => (
              <span className="text-foreground">{d.node || '—'}</span>
            ))}
            {row('lu', '涨停', (d) => (
              <span className="tabular-nums text-bull">{d.limit_up}</span>
            ))}
            {row('ld', '跌停', (d) => (
              <span className="tabular-nums text-bear">{d.limit_down}</span>
            ))}
            {row('zb', '炸板', (d) => (
              <span className="tabular-nums text-warning">{d.broken}</span>
            ))}
            {row('seal', '封板率', (d) => (
              <span className={cn('tabular-nums', (d.seal_rate ?? 0) >= 70 ? 'text-bull' : 'text-secondary')}>
                {d.seal_rate == null ? '—' : `${n(d.seal_rate, 1)}%`}
              </span>
            ))}
            {row('promo', '晋级率', (d) => (
              <span className={cn('tabular-nums', (d.promo_rate ?? 0) >= 30 ? 'text-bull' : 'text-secondary')}>
                {d.promo_rate == null ? '—' : `${n(d.promo_rate, 1)}%`}
              </span>
            ))}
            {row('max', '最高板', (d) => (
              <span className="tabular-nums text-foreground">{d.max_boards} 板</span>
            ))}
            {row('lbs', '连板家数', (d) => (
              <span className="inline-flex items-baseline gap-1 tabular-nums">
                <span className="text-secondary" title="≥2 板家数">{d.ge2}</span>
                <span className="text-[10px] text-muted" title="≥3 板家数">/{d.ge3}</span>
              </span>
            ))}
            {heights.map((h) =>
              row(`h${h}`, `${h} 板`, (d) => {
                const items = d.ladder[String(h)] ?? []
                if (items.length === 0) return <span className="text-muted/40">·</span>
                return (
                  <div className="space-y-0.5">
                    {items.slice(0, 4).map((s) => (
                      <div key={s.name} className="flex items-center gap-1">
                        <span className="truncate text-foreground">{s.name}</span>
                        {s.one_word && <span className="shrink-0 rounded-sm bg-accent/15 px-0.5 text-[9px] text-accent">一字</span>}
                      </div>
                    ))}
                    {items.length > 4 && <span className="text-[10px] text-muted">+{items.length - 4}</span>}
                  </div>
                )
              }),
            )}
            {row('first', '首板', (d) => (
              <span className="tabular-nums text-secondary">{d.first_board} 家</span>
            ))}
            {row('core', '高度股', (d) => (
              d.core ? (
                <span className="inline-flex items-center gap-1">
                  <span className="truncate text-foreground">{d.core.name}</span>
                  <span className="shrink-0 tabular-nums text-muted">{d.core.boards}</span>
                  {d.core_changed && (
                    <span className="shrink-0 rounded-sm border border-warning/30 bg-warning/10 px-0.5 text-[9px] text-warning">换</span>
                  )}
                </span>
              ) : (
                <span className="text-muted">—</span>
              )
            ))}
            {row('relay', '次日接力', (d) => (
              d.relay ? (
                <span className="inline-flex items-center gap-1">
                  <ArrowRight className="h-3 w-3 shrink-0 text-muted" strokeWidth={1.8} />
                  <span className="truncate text-accent">{d.relay.name}</span>
                  <span className="shrink-0 tabular-nums text-muted">{d.relay.boards}</span>
                </span>
              ) : (
                <span className="text-muted">—</span>
              )
            ))}
            {row('plate', '主概念', (d) => (
              <span className="truncate text-secondary">{d.main_plate ?? '—'}</span>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-2 text-[10px] leading-relaxed text-muted">
        「高度股」是当日最高板的第一只；「次日接力」是该日之后下一个交易日的高度股——若两者不同，说明旧龙头当天
        断板、资金已换棒（高度股格内的「换」标记）。一字板按「全天封在涨停价」判定，不依赖分钟线。
      </p>
    </Card>
  )
}

// ── 涨停溢价 ───────────────────────────────────────────────
const toneOf = (v: number | null | undefined): 'bull' | 'bear' | 'muted' =>
  v === null || v === undefined ? 'muted' : v > 0 ? 'bull' : v < 0 ? 'bear' : 'muted'

/**
 * 溢价 = 昨日涨停股今日的平均涨幅。它是「接力资金还剩多少」的温度计：
 * 为正说明昨天的板今天有人接，为负说明高开就有人砸。这里按「赚多少」把票分桶，
 * 让人一眼看出是「少数妖股拉高均值」还是「普涨」。
 */
const PREMIUM_BUCKETS: { key: keyof LongtouPremiumDist; label: string; cls: string }[] = [
  { key: 'limit_up', label: '继续涨停', cls: 'bg-bull' },
  { key: 'up5', label: '涨 5%+', cls: 'bg-bull/65' },
  { key: 'up0', label: '涨 0~5%', cls: 'bg-bull/30' },
  { key: 'flat', label: '平盘', cls: 'bg-muted/40' },
  { key: 'down0', label: '跌 0~5%', cls: 'bg-bear/30' },
  { key: 'down5', label: '跌 5%+', cls: 'bg-bear/65' },
  { key: 'limit_down', label: '跌停', cls: 'bg-bear' },
]

/** 一句人话结论：今天该不该接力 */
function premiumVerdict(s: LongtouPremiumStats): { label: string; cls: string; text: string } {
  const p = s.premium
  if (p === null || p === undefined) {
    return { label: '无数据', cls: 'border-border bg-elevated/40 text-muted', text: '前一交易日没有可统计的涨停股。' }
  }
  const rate = s.promotion_rate ?? 0
  if (p >= 3) {
    return {
      label: '接力顺畅',
      cls: 'border-bull/40 bg-bull/10 text-bull',
      text: `昨天的板今天平均还能赚 ${p.toFixed(2)}%，晋级率 ${rate.toFixed(0)}% —— 打板资金愿意接，首板和主线一进二都可以做。`,
    }
  }
  if (p >= 0.5) {
    return {
      label: '接力一般',
      cls: 'border-warning/40 bg-warning/10 text-warning',
      text: `平均 ${p.toFixed(2)}%，赚钱但不够厚，只有真有资金的主线龙头能接，杂毛一律不碰。`,
    }
  }
  if (p > -1.5) {
    return {
      label: '承接偏弱',
      cls: 'border-warning/40 bg-warning/10 text-warning',
      text: `平均 ${p.toFixed(2)}%，昨天的板今天基本白干，高开就有人跑 —— 少追高，等回封或低吸确认。`,
    }
  }
  return {
    label: '打板亏钱',
    cls: 'border-bear/40 bg-bear/10 text-bear',
    text: `平均 ${p.toFixed(2)}%，昨天的板今天普遍亏钱，晋级率只有 ${rate.toFixed(0)}% —— 打板要停手，等冰点后的第一个有效反包。`,
  }
}

/** 溢价曲线：以 0 为基线，正区间红、负区间绿（纯 SVG，不为一张辅助图引 echarts） */
function PremiumCurve({ points }: { points: LongtouPremiumPoint[] }) {
  const geo = useMemo(() => {
    if (points.length < 2) return null
    const w = 320
    const h = 56
    const vals = points.map((p) => p.premium ?? 0)
    const lo = Math.min(...vals, 0)
    const hi = Math.max(...vals, 0)
    const span = hi - lo || 1
    const y = (v: number) => h - ((v - lo) / span) * h
    const step = w / (points.length - 1)
    const d = points
      .map((p, i) => `${i === 0 ? 'M' : 'L'}${(i * step).toFixed(1)},${y(p.premium ?? 0).toFixed(1)}`)
      .join(' ')
    return { d, area: `${d} L${w},${y(0).toFixed(1)} L0,${y(0).toFixed(1)} Z`, zero: y(0), lastY: y(vals[vals.length - 1] ?? 0) }
  }, [points])

  if (!geo) return <div className="h-14" />
  const last = points[points.length - 1]
  return (
    <svg viewBox="0 0 320 56" className="h-14 w-full" preserveAspectRatio="none">
      <defs>
        <linearGradient id="longtou-premium" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="currentColor" stopOpacity="0.18" />
          <stop offset="100%" stopColor="currentColor" stopOpacity="0" />
        </linearGradient>
      </defs>
      <line x1="0" y1={geo.zero} x2="320" y2={geo.zero} className="text-border" stroke="currentColor" strokeWidth="0.6" strokeDasharray="3 3" />
      <g className={(last.premium ?? 0) >= 0 ? 'text-bull' : 'text-bear'}>
        <path d={geo.area} fill="url(#longtou-premium)" />
        <path d={geo.d} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
        <circle cx="320" cy={geo.lastY} r="2" fill="currentColor" />
      </g>
    </svg>
  )
}

/** 一根以 0 为轴的溢价条：红色向右（赚），绿色向左（亏） */
function PremiumBar({ value, max }: { value: number | null; max: number }) {
  if (value === null || value === undefined) {
    return <div className="h-2 w-[110px] rounded-full bg-elevated/50" />
  }
  const ratio = max > 0 ? Math.min(1, Math.abs(value) / max) : 0
  const half = 50
  const width = ratio * half
  return (
    <div className="relative h-2 w-[110px] rounded-full bg-elevated/50" title={`${value >= 0 ? '+' : ''}${value.toFixed(2)}%`}>
      <div className="absolute inset-y-0 left-1/2 w-px bg-border" />
      <div
        className={cn('absolute inset-y-0 rounded-sm', value >= 0 ? 'bg-bull/80' : 'bg-bear/80')}
        style={value >= 0 ? { left: `${half}%`, width: `${width}%` } : { left: `${half - width}%`, width: `${width}%` }}
      />
    </div>
  )
}

function PremiumDistBar({ dist, total }: { dist?: LongtouPremiumDist | null; total: number }) {
  if (!dist || total <= 0) return null
  return (
    <div className="space-y-1.5">
      <div className="flex h-2.5 w-full overflow-hidden rounded-full bg-elevated/60">
        {PREMIUM_BUCKETS.map((b) => {
          const c = dist[b.key] ?? 0
          if (!c) return null
          return <div key={b.key} className={b.cls} style={{ width: `${(c / total) * 100}%` }} title={`${b.label}：${c} 家`} />
        })}
      </div>
      <div className="flex flex-wrap gap-x-3 gap-y-1 text-[10px] text-muted">
        {PREMIUM_BUCKETS.map((b) => {
          const c = dist[b.key] ?? 0
          return (
            <span key={b.key} className="inline-flex items-center gap-1">
              <span className={cn('h-1.5 w-1.5 rounded-full', b.cls)} />
              {b.label} <span className="tabular-nums text-secondary">{c}</span>
            </span>
          )
        })}
      </div>
    </div>
  )
}

function PremiumLayerRow({ row, maxAbs }: { row: LongtouPremiumLayer; maxAbs: number }) {
  return (
    <tr className="border-t border-border/60 align-middle">
      <td className="py-2 pr-2 text-[12px] font-medium tabular-nums text-foreground">{row.boards} 板</td>
      <td className="py-2 pr-2 text-[12px] tabular-nums text-secondary">{row.count} 家</td>
      <td className="py-2 pr-2">
        <div className="flex items-center gap-2">
          <PremiumBar value={row.premium} max={maxAbs} />
          <span className={cn('w-[52px] text-right text-[12px] font-medium tabular-nums', row.premium === null ? 'text-muted' : row.premium >= 0 ? 'text-bull' : 'text-bear')}>
            {pct(row.premium)}
          </span>
        </div>
      </td>
      <td className="py-2 pr-2">
        <div className="flex items-center gap-2">
          <div className="h-1.5 w-14 overflow-hidden rounded-full bg-elevated/60">
            <div className="h-full rounded-full bg-bull/70" style={{ width: `${Math.min(100, row.promotion_rate ?? 0)}%` }} />
          </div>
          <span className="text-[11px] tabular-nums text-secondary">{row.promoted} 家 · {n(row.promotion_rate, 0)}%</span>
        </div>
      </td>
      <td className="py-2 pr-2 text-[12px] tabular-nums text-secondary">{row.broken}</td>
      <td className="py-2 pr-2 text-[11px] text-bull/90">
        {row.best.map((b) => `${b.name} ${b.change_pct >= 0 ? '+' : ''}${b.change_pct.toFixed(1)}%`).join('、') || '—'}
      </td>
      <td className="py-2 text-[11px] text-bear/90">
        {row.worst.map((b) => `${b.name} ${b.change_pct >= 0 ? '+' : ''}${b.change_pct.toFixed(1)}%`).join('、') || '—'}
      </td>
    </tr>
  )
}

function PremiumPanel({ data }: { data: LongtouPremium }) {
  const s = data.summary
  const verdict = premiumVerdict(s)
  const maxAbs = Math.max(1, ...data.rows.map((r) => Math.abs(r.premium ?? 0)))
  return (
    <div className="space-y-4">
      <Card
        title="涨停溢价"
        icon={Activity}
        extra={<span className="text-[10px] text-muted">{data.prev_date ?? '—'} 涨停 → {data.as_of} 表现</span>}
      >
        <p className="mb-3 text-[11px] leading-relaxed text-secondary">
          昨天有 <b className="text-foreground tabular-nums">{s.count}</b> 只票涨停，今天它们平均涨了{' '}
          <b className={cn('tabular-nums', (s.premium ?? 0) >= 0 ? 'text-bull' : 'text-bear')}>{pct(s.premium)}</b>
          。这个数就是「打板的人今天还愿不愿意接」——为正说明昨天的板今天有人接，为负说明高开就有人砸。
        </p>

        <div className={cn('mb-3 flex flex-wrap items-center gap-2 rounded-md border px-3 py-2 text-[11px] leading-relaxed', verdict.cls)}>
          <span className="rounded bg-black/15 px-1.5 py-0.5 text-[10px] font-semibold">{verdict.label}</span>
          <span className="text-secondary">{verdict.text}</span>
        </div>

        <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
          <Metric label="昨日涨停" value={`${s.count} 家`} sub="已剔 ST" />
          <Metric label="平均溢价" value={pct(s.premium)} tone={toneOf(s.premium)} sub="算术平均，会被妖股带偏" />
          <Metric label="中位溢价" value={pct(s.median ?? null)} tone={toneOf(s.median ?? null)} sub="一半的票比这个好" />
          <Metric label="晋级" value={`${s.promoted} 家`} tone="bull" sub={`晋级率 ${n(s.promotion_rate, 1)}%`} />
          <Metric label="破板" value={`${s.broken} 家`} tone="bear" sub="摸过板没封住" />
        </div>

        <div className="mt-4">
          <div className="mb-1.5 flex items-center justify-between text-[10px] text-muted">
            <span>今日涨跌分布（{s.count} 家）</span>
            <span>上涨占比 {n(s.up_ratio, 1)}%</span>
          </div>
          <PremiumDistBar dist={s.dist} total={s.count} />
        </div>

        <div className="mt-4">
          <div className="mb-1 flex items-center justify-between text-[10px] text-muted">
            <span>近 40 个交易日溢价走势</span>
            <span>虚线 = 0（不赚不亏）</span>
          </div>
          <PremiumCurve points={data.series} />
        </div>
        <p className="mt-1 text-[10px] leading-relaxed text-muted">
          平均溢价容易被一两只有涨跌幅豁免的新股带飞，所以同时给中位数和涨跌分布：分布偏红 = 普涨，
          分布集中在「跌 5%+」= 只剩个别妖股在撑。曲线可与情绪分对照——情绪分高但溢价转负，通常是分歧前兆。
        </p>
      </Card>

      <Card title="分层溢价" icon={Layers} extra={<span className="text-[10px] text-muted">按昨日板高分组：首板看有没有人接，高度板看龙头还活着吗</span>}>
        <div className="overflow-x-auto">
          <table className="w-full min-w-[900px] text-left">
            <thead>
              <tr className="text-[10px] text-muted">
                <th className="pb-1 pr-2 font-normal">昨日板高</th>
                <th className="pb-1 pr-2 font-normal">家数</th>
                <th className="pb-1 pr-2 font-normal">今日平均涨幅（溢价）</th>
                <th className="pb-1 pr-2 font-normal">晋级</th>
                <th className="pb-1 pr-2 font-normal">破板</th>
                <th className="pb-1 pr-2 font-normal">最强三只</th>
                <th className="pb-1 font-normal">最弱三只</th>
              </tr>
            </thead>
            <tbody>
              {data.rows.map((row) => <PremiumLayerRow key={row.boards} row={row} maxAbs={maxAbs} />)}
            </tbody>
          </table>
        </div>
        {data.rows.length === 0 && (
          <div className="py-6 text-center text-[12px] text-muted">前一交易日没有涨停股，无法计算溢价</div>
        )}
        <p className="mt-2 text-[10px] leading-relaxed text-muted">
          读法：红色条 = 这一档的票今天平均赚钱，绿色条 = 平均亏钱；条越长幅度越大（同一张表里按最大值归一，可横向比较）。
          首板档为正、高度板档为负，说明资金在离开高位、去低位找新东西；反过来则是资金抱团高位龙头。
        </p>
      </Card>
    </div>
  )
}

// ── 竞价选股（复用核心 /api/f2s/auction）────────────────────

type AuctionMode = 'pool' | 'qinlong' | 'qc' | 'qy' | 'wpqc' | 'bkjj'

const AUCTION_MODE_LABEL: Record<AuctionMode, string> = {
  pool: '⚡ 竞价全池',
  qinlong: '⚡ 竞价擒龙',
  qc: '🔥 竞价抢筹',
  qy: '🌙 青夜竞价',
  wpqc: '🌆 尾盘抢筹',
  bkjj: '🧩 板块竞价',
}

const SIGNAL_CHIP: Record<number, { text: string; cls: string }> = {
  5: { text: '🐇 兔', cls: 'border-bull/40 bg-bull/10 text-bull' },
  6: { text: '🐢 龟', cls: 'border-accent/40 bg-accent/10 text-accent' },
  4: { text: '弱转强', cls: 'border-warning/40 bg-warning/10 text-warning' },
  3: { text: '连板', cls: 'border-border bg-elevated/60 text-secondary' },
  2: { text: '半路', cls: 'border-border bg-elevated/40 text-muted' },
}

/** 亿元数值（null → '-'） */
function yi(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '-'
  return `${v.toFixed(digits)} 亿`
}

/** 竞价日期横幅：回退提示 + 可复盘日切换（三个竞价模式共用） */
function DayBanner({
  data,
  onPickDate,
}: {
  data: { fallback: boolean; requested_as_of: string; as_of: string; prev_date: string | null; auction_days: string[] }
  onPickDate: (d: string) => void
}) {
  return (
    <>
      {data.fallback && (
        <p className="mb-3 rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-[11px] leading-relaxed text-warning">
          你选的是 {data.requested_as_of}，该日没有竞价采样（休市或当天没开采集器），
          已自动用 <span className="tabular-nums">{data.as_of}</span> 的竞价数据复盘
          {data.prev_date ? `（昨涨停池取 ${data.prev_date}）` : ''}。
        </p>
      )}
      {data.auction_days.length > 0 && (
        <div className="mb-3 flex flex-wrap items-center gap-1.5">
          <span className="text-[10px] text-muted">可复盘日</span>
          {data.auction_days.slice(0, 10).map((d) => (
            <button
              key={d}
              type="button"
              onClick={() => onPickDate(d)}
              className={cn(
                'rounded-[4px] border px-1.5 py-0.5 text-[10px] tabular-nums transition-colors',
                d === data.as_of
                  ? 'border-accent/40 bg-accent/15 text-accent'
                  : 'border-border text-muted hover:border-accent/30 hover:text-secondary',
              )}
            >
              {d.slice(5)}
            </button>
          ))}
          <span className="text-[10px] text-muted">（共 {data.auction_days.length} 天有采样）</span>
        </div>
      )}
    </>
  )
}

type PoolTab = 'wt' | 'amount' | 'net' | 'smash'

const POOL_TAB_NOTE: Record<PoolTab, string> = {
  wt: '按 9:25 涨停价买一挂单额排序（≥1 分钱即可，取前 600）',
  amount: '竞价撮合成交 ≥ 2000 万（只有昨涨停池内的标的本地有撮合量，其余显示 -）',
  net: '竞价净额 = 9:25 买一 − 卖一 ≥ 1000 万',
  smash: '竞价涨幅 ≤ −9%（砸盘开盘）',
}

/** ⚡ 竞价全池：全市场（lhfupan 09:15–09:25 每分钟买一/卖一） */
function PoolPanel({ asOf, onPickDate }: { asOf: string; onPickDate: (d: string) => void }) {
  const [tab, setTab] = useState<PoolTab>('wt')
  const q = useQuery({
    queryKey: QK.longtouAuction(asOf || undefined),
    queryFn: () => api.longtouAuction(asOf || undefined),
  })
  if (q.isLoading && !q.data) {
    return <div className="py-10 text-center text-[12px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
  }
  if (q.isError) return <ErrorState title="竞价全池计算失败" hint={(q.error as Error)?.message} />
  const data = q.data
  if (!data) return null
  const pool = data.pool_all
  if (!pool || !pool.available) {
    return (
      <Card title="竞价全池" icon={Flame} extra={<span className="text-[10px] text-muted">{data.as_of}</span>}>
        <DayBanner data={data} onPickDate={onPickDate} />
        <EmptyState icon={Flame} title="这一天的竞价全池没有数据" hint={pool?.reason ?? '需要 09:15–09:25 的竞价采样'} />
      </Card>
    )
  }

  const rows = pool.rows.filter((r) => {
    if (tab === 'wt') return (r.wt ?? 0) > 0
    if (tab === 'amount') return (r.amount ?? 0) >= 0.2
    if (tab === 'net') return (r.net ?? 0) >= 0.1
    return (r.zf925 ?? 0) <= -9
  })
  rows.sort((a, b) => {
    if (tab === 'smash') return (a.zf925 ?? 9) - (b.zf925 ?? 9)
    if (tab === 'amount') return (b.amount ?? 0) - (a.amount ?? 0)
    if (tab === 'net') return (b.net ?? 0) - (a.net ?? 0)
    return (b.wt ?? 0) - (a.wt ?? 0)
  })
  const shown = rows.slice(0, 60)

  return (
    <Card
      title="竞价全池"
      icon={Flame}
      extra={
        <span className="text-[10px] text-muted">
          全市场 {pool.count} 只 · 上游 {pool.source === 'lhf' ? 'lhfupan' : pool.source}
        </span>
      }
    >
      <DayBanner data={data} onPickDate={onPickDate} />
      <div className="mb-2 flex flex-wrap items-center gap-1.5">
        {(['wt', 'amount', 'net', 'smash'] as PoolTab[]).map((k) => {
          const label = k === 'wt' ? '涨停委买' : k === 'amount' ? '撮合成交>2000万' : k === 'net' ? '竞价净额>1000万' : '砸盘开盘'
          const on = tab === k
          return (
            <button
              key={k}
              type="button"
              onClick={() => setTab(k)}
              className={cn(
                'rounded-[5px] border px-2 py-1 text-[11px] transition-colors',
                on ? 'border-accent/40 bg-accent/15 text-accent' : 'border-border text-muted hover:text-secondary',
              )}
            >
              {label}
            </button>
          )
        })}
        <span className="text-[10px] text-muted">{POOL_TAB_NOTE[tab]}</span>
      </div>
      {shown.length === 0 ? (
        <EmptyState icon={Flame} title="当前筛选无个股" hint="9:25 后撮合结果才有全字段" />
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-[11px] tabular-nums">
            <thead>
              <tr className="text-left text-[10px] text-muted">
                <th className="pb-1 pr-2 font-normal">名称</th>
                <th className="pb-1 pr-2 font-normal">竞价涨幅</th>
                <th className="pb-1 pr-2 font-normal">实时涨幅</th>
                <th className="pb-1 pr-2 font-normal">涨停委买</th>
                <th className="pb-1 pr-2 font-normal">20分后</th>
                <th className="pb-1 pr-2 font-normal">竞价净额</th>
                <th className="pb-1 pr-2 font-normal">撮合成交</th>
                <th className="pb-1 pr-2 font-normal">量比</th>
                <th className="pb-1 pr-2 font-normal">竞价换手</th>
                <th className="pb-1 pr-2 font-normal">昨日连板</th>
                <th className="pb-1 pr-2 font-normal">实际流通</th>
                <th className="pb-1 pr-2 font-normal">板块</th>
                <th className="pb-1 font-normal" />
              </tr>
            </thead>
            <tbody>
              {shown.map((r) => (
                <tr key={r.symbol} className="border-t border-border/60">
                  <td className="py-1 pr-2">
                    <StockLink symbol={r.symbol} name={r.name} />
                    <span className="ml-1 text-[10px] text-muted">{r.code}</span>
                  </td>
                  <td className={cn('py-1 pr-2', colorOf(r.zf925))}>{pct(r.zf925)}</td>
                  <td className={cn('py-1 pr-2', colorOf(r.chg_now))}>{pct(r.chg_now)}</td>
                  <td className="py-1 pr-2 text-bull">{yi(r.wt)}</td>
                  <td className="py-1 pr-2 text-secondary">{yi(r.wt20)}</td>
                  <td className={cn('py-1 pr-2', colorOf(r.net))}>{yi(r.net)}</td>
                  <td className="py-1 pr-2 text-secondary">{yi(r.amount)}</td>
                  <td className="py-1 pr-2 text-secondary">{r.lb === null ? '-' : r.lb.toFixed(2)}</td>
                  <td className="py-1 pr-2 text-secondary">{r.hs === null ? '-' : `${r.hs.toFixed(2)}%`}</td>
                  <td className="py-1 pr-2 text-secondary">{r.lb_num ? `${r.lb_num} 板` : '首板'}</td>
                  <td className="py-1 pr-2 text-secondary">{yi(r.fcap)}</td>
                  <td className="py-1 pr-2 text-[10px] text-muted">{r.plates || '-'}</td>
                  <td className="py-1"><AuctionRowActions symbol={r.symbol} name={r.name} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="mt-2 text-[10px] leading-relaxed text-muted">
        表内金额单位亿元。上游是 lhfupan 的 09:15–09:25 逐分钟买一/卖一挂单额（与原工具「竞价分钟资金」同源），
        所以「涨停委买」是买一挂单额、「净额」是买一减卖一；撮合成交只有本地采样覆盖到的个股才有，其余显示 -。
      </p>
    </Card>
  )
}

/** 🔥 竞价抢筹（qc）：末段抬升 + 双比例 + 昨涨停 */
function QcPanel({ asOf, onPickDate }: { asOf: string; onPickDate: (d: string) => void }) {
  const q = useQuery({
    queryKey: QK.longtouAuction(asOf || undefined),
    queryFn: () => api.longtouAuction(asOf || undefined),
  })
  if (q.isLoading && !q.data) {
    return <div className="py-10 text-center text-[12px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
  }
  if (q.isError) return <ErrorState title="竞价抢筹计算失败" hint={(q.error as Error)?.message} />
  const data = q.data
  if (!data) return null
  const rows = data.qc.passed
  return (
    <Card
      title="竞价抢筹（qc）"
      icon={Flame}
      extra={<span className="text-[10px] text-muted">命中 {data.qc.count} 只 · 昨涨停池 {data.prev_date ?? '—'}</span>}
    >
      <DayBanner data={data} onPickDate={onPickDate} />
      <p className="mb-2 text-[10px] leading-relaxed text-muted">
        条件：9:25 竞价涨幅 &gt; 9:20 涨幅（末段抬升）∩ 竞价额÷昨额 &gt; 5% ∩ 竞价额÷流通 &gt; 0.5% ∩ 昨日涨停 ∩ 主板非 ST。
      </p>
      {rows.length === 0 ? (
        <EmptyState icon={Flame} title="今日没有抢筹信号" hint="需要 9:20 与 9:25 两个时点都有采样" />
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-[11px] tabular-nums">
            <thead>
              <tr className="text-left text-[10px] text-muted">
                <th className="pb-1 pr-2 font-normal">名称</th>
                <th className="pb-1 pr-2 font-normal">9:24 涨幅</th>
                <th className="pb-1 pr-2 font-normal">9:25 涨幅</th>
                <th className="pb-1 pr-2 font-normal">抬升</th>
                <th className="pb-1 pr-2 font-normal">竞价额</th>
                <th className="pb-1 pr-2 font-normal">额÷昨额</th>
                <th className="pb-1 pr-2 font-normal">额÷流通</th>
                <th className="pb-1 pr-2 font-normal">量比</th>
                <th className="pb-1 pr-2 font-normal">昨板</th>
                <th className="pb-1 pr-2 font-normal">板块</th>
                <th className="pb-1 font-normal" />
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.symbol} className="border-t border-border/60">
                  <td className="py-1 pr-2"><StockLink symbol={r.symbol} name={r.name} /></td>
                  <td className={cn('py-1 pr-2', colorOf(r.gap_pct))}>
                    {pct((r.gap_pct ?? 0) - (r.jump_pct ?? 0))}
                  </td>
                  <td className={cn('py-1 pr-2', colorOf(r.gap_pct))}>{pct(r.gap_pct)}</td>
                  <td className={cn('py-1 pr-2', colorOf(r.jump_pct))}>{pct(r.jump_pct)}</td>
                  <td className="py-1 pr-2 text-secondary">{yi(r.auc_amount_yi)}</td>
                  <td className="py-1 pr-2 text-secondary">{r.amt_ratio_pct === null ? '-' : `${r.amt_ratio_pct.toFixed(1)}%`}</td>
                  <td className="py-1 pr-2 text-secondary">{r.amt_circ_pct === null ? '-' : `${r.amt_circ_pct.toFixed(2)}%`}</td>
                  <td className="py-1 pr-2 text-secondary">{r.vol_ratio48 === null ? '-' : r.vol_ratio48.toFixed(2)}</td>
                  <td className="py-1 pr-2 text-secondary">{r.boards} 板</td>
                  <td className="py-1 pr-2 text-[10px] text-muted">{r.plate || '-'}</td>
                  <td className="py-1"><AuctionRowActions symbol={r.symbol} name={r.name} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  )
}

/** 🌙 青夜竞价（qy）：昨涨停池 → 兔/龟/连板/弱转强/半路 → 操作与仓位 */
function QyPanel({ asOf, onPickDate }: { asOf: string; onPickDate: (d: string) => void }) {
  const [scope, setScope] = useState<'all' | 'first' | 'relay'>('all')
  const [sig, setSig] = useState<'all' | 'tg' | '5' | '6' | '3' | '4' | '2'>('all')
  const [minSeal, setMinSeal] = useState('1')
  const [minGap, setMinGap] = useState('3')
  const [lbMin, setLbMin] = useState('2')
  const [lbMax, setLbMax] = useState('10')
  const [pxMin, setPxMin] = useState('3')
  const [pxMax, setPxMax] = useState('300')

  const q = useQuery({
    queryKey: QK.longtouAuction(asOf || undefined),
    queryFn: () => api.longtouAuction(asOf || undefined),
  })
  if (q.isLoading && !q.data) {
    return <div className="py-10 text-center text-[12px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
  }
  if (q.isError) return <ErrorState title="青夜竞价计算失败" hint={(q.error as Error)?.message} />
  const data = q.data
  if (!data) return null

  const num = (s: string) => {
    const v = Number(s)
    return Number.isFinite(v) ? v : null
  }
  const all = data.qy.rows.filter((r) => {
    if (scope === 'first' && r.boards !== 1) return false
    if (scope === 'relay' && r.boards < 2) return false
    if (sig === 'tg') return r.signal === 5 || r.signal === 6
    if (sig !== 'all') return String(r.signal) === sig
    return true
  })
  const tuzi = all.filter((r) => r.signal === 5).length
  const gui = all.filter((r) => r.signal === 6).length
  const sealMin = num(minSeal)
  const gapMin = num(minGap)
  const lo = num(lbMin)
  const hi = num(lbMax)
  const pLo = num(pxMin)
  const pHi = num(pxMax)
  const rows = all.filter((r) => {
    if (sealMin !== null && (r.seal_yi ?? 0) < sealMin) return false
    if (gapMin !== null && (r.gap_pct ?? -99) < gapMin) return false
    if (lo !== null && r.boards < lo) return false
    if (hi !== null && r.boards > hi) return false
    if (pLo !== null && (r.auc_price ?? 0) < pLo) return false
    if (pHi !== null && (r.auc_price ?? 99999) > pHi) return false
    return true
  })

  const seg = (label: string, on: boolean, onClick: () => void) => (
    <button
      key={label}
      type="button"
      onClick={onClick}
      className={cn(
        'rounded-[5px] border px-2 py-1 text-[11px] transition-colors',
        on ? 'border-accent/40 bg-accent/15 text-accent' : 'border-border text-muted hover:text-secondary',
      )}
    >
      {label}
    </button>
  )
  const box = 'w-14 rounded-[4px] border border-border bg-surface px-1.5 py-0.5 text-[11px] tabular-nums text-foreground'

  return (
    <Card
      title="青夜竞价（qy）"
      icon={Moon}
      extra={<span className="text-[10px] text-muted">候选 {data.qy.count} 只 · 昨涨停池 {data.prev_date ?? '—'}</span>}
    >
      <DayBanner data={data} onPickDate={onPickDate} />
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <div className="flex items-center gap-1">
          {seg('全部', scope === 'all', () => setScope('all'))}
          {seg('首板', scope === 'first', () => setScope('first'))}
          {seg('接力', scope === 'relay', () => setScope('relay'))}
        </div>
        <select
          value={sig}
          onChange={(e) => setSig(e.target.value as typeof sig)}
          className="rounded-[4px] border border-border bg-surface px-1.5 py-0.5 text-[11px] text-foreground"
        >
          <option value="all">全部信号</option>
          <option value="tg">兔龟</option>
          <option value="5">🐇 兔</option>
          <option value="6">🐢 龟</option>
          <option value="3">连板</option>
          <option value="4">弱转强</option>
          <option value="2">半路</option>
        </select>
        <label className="flex items-center gap-1 text-[10px] text-muted">
          兔封单≥ <input value={minSeal} onChange={(e) => setMinSeal(e.target.value)} className={box} /> 亿
        </label>
        <label className="flex items-center gap-1 text-[10px] text-muted">
          弱转强高开≥ <input value={minGap} onChange={(e) => setMinGap(e.target.value)} className={box} /> %
        </label>
        <label className="flex items-center gap-1 text-[10px] text-muted">
          板数 <input value={lbMin} onChange={(e) => setLbMin(e.target.value)} className={box} />~
          <input value={lbMax} onChange={(e) => setLbMax(e.target.value)} className={box} />
        </label>
        <label className="flex items-center gap-1 text-[10px] text-muted">
          价格 <input value={pxMin} onChange={(e) => setPxMin(e.target.value)} className={box} />~
          <input value={pxMax} onChange={(e) => setPxMax(e.target.value)} className={box} />
        </label>
      </div>
      {rows.length === 0 ? (
        <EmptyState icon={Moon} title="当前条件下没有标的" hint="放宽阈值或换一个交易日看看" />
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-[11px] tabular-nums">
            <thead>
              <tr className="text-left text-[10px] text-muted">
                <th className="pb-1 pr-2 font-normal">信号</th>
                <th className="pb-1 pr-2 font-normal">名称/代码</th>
                <th className="pb-1 pr-2 font-normal">几天几板</th>
                <th className="pb-1 pr-2 font-normal">题材</th>
                <th className="pb-1 pr-2 font-normal">强度</th>
                <th className="pb-1 pr-2 font-normal">竞价%</th>
                <th className="pb-1 pr-2 font-normal">价格</th>
                <th className="pb-1 pr-2 font-normal">实时%</th>
                <th className="pb-1 pr-2 font-normal">量比</th>
                <th className="pb-1 pr-2 font-normal">竞价换手</th>
                <th className="pb-1 pr-2 font-normal">封/流通%</th>
                <th className="pb-1 pr-2 font-normal">竞价额/昨额</th>
                <th className="pb-1 pr-2 font-normal">角色</th>
                <th className="pb-1 pr-2 font-normal">操作</th>
                <th className="pb-1 pr-2 font-normal">仓位</th>
                <th className="pb-1 pr-2 font-normal">触发价</th>
                <th className="pb-1 pr-2 font-normal">证伪</th>
                <th className="pb-1 font-normal" />
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => {
                const chip = r.signal === null ? null : SIGNAL_CHIP[r.signal]
                return (
                  <tr key={r.symbol} className="border-t border-border/60">
                    <td className="py-1 pr-2">
                      {chip ? (
                        <span className={cn('rounded-[4px] border px-1.5 py-0.5 text-[10px]', chip.cls)}>{chip.text}</span>
                      ) : (
                        <span className="text-muted">-</span>
                      )}
                    </td>
                    <td className="py-1 pr-2">
                      <StockLink symbol={r.symbol} name={r.name} />
                      <span className="ml-1 text-[10px] text-muted">{r.symbol.split('.')[0]}</span>
                    </td>
                    <td className="py-1 pr-2 text-secondary">{r.boards >= 2 ? `${r.boards} 板` : '首板'}</td>
                    <td className="py-1 pr-2 text-[10px] text-muted">{r.plate || '-'}</td>
                    <td className="py-1 pr-2 text-secondary">{r.strength || '-'}</td>
                    <td className={cn('py-1 pr-2', colorOf(r.gap_pct))}>{pct(r.gap_pct)}</td>
                    <td className="py-1 pr-2 text-secondary">
                      {r.auc_price === null ? '-' : r.auc_price.toFixed(2)}
                    </td>
                    <td className={cn('py-1 pr-2', colorOf(r.today_change_pct))}>{pct(r.today_change_pct)}</td>
                    <td className="py-1 pr-2 text-secondary">{r.vol_ratio48 === null ? '-' : r.vol_ratio48.toFixed(2)}</td>
                    <td className="py-1 pr-2 text-secondary">
                      {r.open_turnover_pct === null ? '-' : `${r.open_turnover_pct.toFixed(2)}%`}
                    </td>
                    <td className="py-1 pr-2 text-secondary">
                      {r.seal_yi === null
                        ? '-'
                        : r.circ_yi
                          ? `${((r.seal_yi / r.circ_yi) * 100).toFixed(2)}%`
                          : `${r.seal_yi.toFixed(2)} 亿`}
                    </td>
                    <td className="py-1 pr-2 text-secondary">
                      {r.amt_ratio_pct === null ? '-' : `${r.amt_ratio_pct.toFixed(1)}%`}
                    </td>
                    <td className="py-1 pr-2 text-[10px] text-muted">{r.role || '-'}</td>
                    <td className={cn('py-1 pr-2 text-[11px] font-medium', r.action === '回避' ? 'text-bear' : 'text-foreground')}>
                      {r.action || '-'}
                    </td>
                    <td className="py-1 pr-2 text-secondary">{r.position || '-'}</td>
                    <td className="py-1 pr-2 text-[10px] text-muted">{r.trigger || '-'}</td>
                    <td className="py-1 pr-2 text-[10px] text-muted">{r.invalid || '-'}</td>
                    <td className="py-1"><AuctionRowActions symbol={r.symbol} name={r.name} /></td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
      <p className="mt-2 text-[10px] text-muted">
        🌙 青夜竞价 {rows.length}/{data.qy.count} 只 · 🐇兔 {tuzi} · 🐢龟 {gui} ·
        兔 = 一字未开板且封单 ≥ 阈值；龟 = 同板块同板高换手第一；弱转强高开 {minGap}%~7%；半路 = 高开 0~3%。
      </p>
    </Card>
  )
}

/** 万 元数值（null → '-'） */
function wan(v: number | null | undefined, digits = 0): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '-'
  return v.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

/** 🌆 尾盘抢筹：gp.domekj.top 同源（14:57 尾盘竞价定稿后才有数） */
function WpqcPanel({ asOf }: { asOf: string }) {
  const q = useQuery({
    queryKey: QK.longtouDome(asOf || undefined),
    queryFn: () => api.longtouDome(asOf || undefined),
  })
  if (q.isLoading && !q.data) {
    return <div className="py-10 text-center text-[12px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
  }
  if (q.isError) return <ErrorState title="尾盘抢筹加载失败" hint={(q.error as Error)?.message} />
  const data = q.data
  if (!data) return null
  const wp = data.wpqc

  return (
    <Card
      title="🌆 尾盘抢筹"
      icon={Flame}
      extra={
        <span className="text-[10px] text-muted">
          {wp.available ? `上游 ${wp.day} · ${wp.count} 只` : '暂无数据'}
        </span>
      }
    >
      <p className="mb-3 rounded-lg border border-border bg-elevated/30 px-3 py-2 text-[11px] leading-relaxed text-muted">
        {data.note}
      </p>
      {!wp.available || wp.rows.length === 0 ? (
        <EmptyState icon={Flame} title="还没有尾盘抢筹数据" hint="14:57 尾盘竞价定稿后上游才出数" />
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[1080px] border-collapse text-[11px]">
            <thead>
              <tr className="border-b border-border text-left text-[10px] text-muted">
                <th className="px-2 py-1.5">代码</th>
                <th className="px-2 py-1.5">名称</th>
                <th className="px-2 py-1.5 text-right">抢筹金额(万)</th>
                <th className="px-2 py-1.5 text-right">撮合成交(万)</th>
                <th className="px-2 py-1.5 text-right">抢筹幅度</th>
                <th className="px-2 py-1.5 text-right">抢筹占比</th>
                <th className="px-2 py-1.5 text-right">涨跌幅</th>
                <th className="px-2 py-1.5">板块</th>
                <th className="px-2 py-1.5 text-right">主力净额</th>
                <th className="px-2 py-1.5 text-right">成交额</th>
                <th className="px-2 py-1.5 text-right">实际流通</th>
              </tr>
            </thead>
            <tbody>
              {wp.rows.map((r) => (
                <tr key={r.code} className="border-b border-border/60 last:border-0 hover:bg-elevated/30">
                  <td className="px-2 py-1.5 tabular-nums text-muted">{r.code}</td>
                  <td className="px-2 py-1.5">
                    <div className="flex items-center gap-1.5">
                      <StockLink symbol={r.symbol} name={r.name} date={wp.day || undefined} />
                      {r.tag ? (
                        <span className="rounded-[3px] border border-border px-1 text-[9px] text-muted">{r.tag}</span>
                      ) : null}
                    </div>
                  </td>
                  <td className="px-2 py-1.5 text-right tabular-nums text-bull">{wan(r.qc_wan, 2)}</td>
                  <td className="px-2 py-1.5 text-right tabular-nums text-secondary">{wan(r.match_wan, 2)}</td>
                  <td className="px-2 py-1.5 text-right tabular-nums text-secondary">{pct(r.qc_gap_pct)}</td>
                  <td className="px-2 py-1.5 text-right tabular-nums text-warning">{pct(r.qc_share_pct)}</td>
                  <td className={cn('px-2 py-1.5 text-right tabular-nums', colorOf(r.change_pct))}>
                    {pct(r.change_pct)}
                  </td>
                  <td className="px-2 py-1.5 text-muted">{r.plate || '-'}</td>
                  <td className={cn('px-2 py-1.5 text-right tabular-nums', colorOf(r.main_net_yi))}>
                    {yi(r.main_net_yi)}
                  </td>
                  <td className="px-2 py-1.5 text-right tabular-nums text-secondary">{yi(r.amount_yi)}</td>
                  <td className="px-2 py-1.5 text-right tabular-nums text-muted">{yi(r.float_cap_yi)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="mt-3 text-[10px] leading-relaxed text-muted">
        抢筹占比 = 抢筹金额 ÷ 撮合成交；抢筹幅度 = 尾盘抢筹后的价格偏离。榜单只有当日一份，切历史日期不会回放。
      </p>
    </Card>
  )
}

/** 🧩 板块竞价：盘前板块竞价强度榜（强度 / 竞价额 / 净额） */
function BkjjPanel({ asOf }: { asOf: string }) {
  const [picked, setPicked] = useState<string | null>(null)
  const q = useQuery({
    queryKey: QK.longtouDome(asOf || undefined),
    queryFn: () => api.longtouDome(asOf || undefined),
  })
  const detail = useQuery({
    queryKey: QK.longtouBkjjStocks(picked ?? '', asOf || undefined),
    queryFn: () => api.longtouBkjjStocks(picked as string, asOf || undefined),
    enabled: !!picked,
  })
  if (q.isLoading && !q.data) {
    return (
      <div className="py-10 text-center text-[12px] text-muted">
        <Loader2 className="mx-auto h-4 w-4 animate-spin" />
      </div>
    )
  }
  if (q.isError) return <ErrorState title="板块竞价加载失败" hint={(q.error as Error)?.message} />
  const data = q.data
  if (!data) return null
  const bk = data.bkjj
  const maxScore = Math.max(1, ...bk.plates.map((p) => Math.abs(p.score ?? 0)))
  const rows = detail.data?.rows ?? []

  return (
    <Card
      title="🧩 板块竞价"
      icon={Layers}
      extra={
        <span className="text-[10px] text-muted">
          {bk.available ? `${bk.count} 个板块 · 点板块看成分股` : '暂无数据'}
        </span>
      }
    >
      {!bk.available || bk.plates.length === 0 ? (
        <EmptyState icon={Layers} title="还没有板块竞价数据" hint="盘前竞价时段（9:15–9:25）上游前出数" />
      ) : (
        <div className="space-y-1.5">
          {bk.plates.map((p) => {
            const active = picked === p.code
            return (
              <div key={p.code}>
                <button
                  type="button"
                  onClick={() => setPicked(active ? null : p.code)}
                  className={cn(
                    'flex w-full items-center gap-3 rounded-lg px-3 py-1.5 text-left transition-colors',
                    active ? 'bg-accent/10 ring-1 ring-accent/30' : 'bg-elevated/30 hover:bg-elevated/60',
                  )}
                >
                  <span className="w-24 shrink-0 truncate text-[11px] text-foreground">{p.name}</span>
                  <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-border/60">
                    <div
                      className="h-full rounded-full bg-accent/70"
                      style={{ width: `${Math.min(100, (Math.abs(p.score ?? 0) / maxScore) * 100)}%` }}
                    />
                  </div>
                  <span className="w-12 shrink-0 text-right text-[11px] tabular-nums text-accent">
                    {p.score === null ? '-' : p.score.toFixed(1)}
                  </span>
                  <span className="w-20 shrink-0 text-right text-[11px] tabular-nums text-secondary">
                    {yi(p.amount_yi)}
                  </span>
                  <span className={cn('w-20 shrink-0 text-right text-[11px] tabular-nums', colorOf(p.net_yi))}>
                    {yi(p.net_yi)}
                  </span>
                  <ChevronDown
                    className={cn('h-3 w-3 shrink-0 text-muted transition-transform', active && 'rotate-180 text-accent')}
                  />
                </button>

                {active && (
                  <div className="mt-1 rounded-lg border border-border/70 bg-surface px-3 py-2">
                    {detail.isLoading && rows.length === 0 ? (
                      <div className="py-3 text-center text-[11px] text-muted">
                        <Loader2 className="mx-auto h-3.5 w-3.5 animate-spin" />
                      </div>
                    ) : detail.isError ? (
                      <p className="text-[11px] text-bear">成分股加载失败：{(detail.error as Error)?.message}</p>
                    ) : rows.length === 0 ? (
                      <p className="text-[11px] text-muted">该板块暂无成分股数据</p>
                    ) : (
                      <table className="w-full text-[11px]">
                        <thead>
                          <tr className="text-left text-[10px] text-muted">
                            <th className="py-1 font-normal">成分股</th>
                            <th className="py-1 text-right font-normal">涨幅</th>
                            <th className="py-1 text-right font-normal">连板</th>
                            <th className="py-1 text-right font-normal">热度</th>
                            <th className="py-1 text-right font-normal">流通</th>
                          </tr>
                        </thead>
                        <tbody>
                          {rows.map((r) => (
                            <tr key={r.symbol} className="border-t border-border/40">
                              <td className="py-1">
                                <StockLink symbol={r.symbol} name={r.name} className="text-foreground" />
                                {r.is_limit_up && (
                                  <span className="ml-1 rounded bg-bull/10 px-1 text-[9px] text-bull">涨停</span>
                                )}
                              </td>
                              <td className={cn('py-1 text-right tabular-nums', priceColorClass(r.change_pct))}>
                                {pct(r.change_pct)}
                              </td>
                              <td className="py-1 text-right tabular-nums text-secondary">
                                {r.boards > 0 ? `${r.boards} 板` : '—'}
                              </td>
                              <td className="py-1 text-right tabular-nums text-accent">
                                {r.strength === null ? '—' : r.strength.toFixed(2)}
                              </td>
                              <td className="py-1 text-right tabular-nums text-muted">
                                {r.float_cap_yi === null ? '—' : `${r.float_cap_yi.toFixed(1)} 亿`}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    )}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
      <p className="mt-3 text-[10px] leading-relaxed text-muted">
        强度 = 上游给的板块竞价强度分；竞价额与净额单位为亿元。只有当日一份，切历史日期不会回放。
        成分股的涨幅与连板由本地日线补齐，强度与流通来自上游。
      </p>
    </Card>
  )
}

function AuctionPanel({ asOf, onPickDate }: { asOf: string; onPickDate: (d: string) => void }) {
  const [mode, setMode] = useState<AuctionMode>('pool')
  return (
    <div className="space-y-3">
      <div className="inline-flex items-center gap-1 rounded-lg border border-border bg-surface p-1">
        {(Object.keys(AUCTION_MODE_LABEL) as AuctionMode[]).map((k) => (
          <button
            key={k}
            type="button"
            onClick={() => setMode(k)}
            className={cn(
              'rounded-[5px] px-2.5 py-1 text-[11px] transition-colors',
              mode === k ? 'bg-accent/15 text-accent' : 'text-muted hover:text-secondary',
            )}
          >
            {AUCTION_MODE_LABEL[k]}
          </button>
        ))}
      </div>
      {mode === 'pool' && <PoolPanel asOf={asOf} onPickDate={onPickDate} />}
      {mode === 'qinlong' && <QinlongPanel asOf={asOf} onPickDate={onPickDate} />}
      {mode === 'qc' && <QcPanel asOf={asOf} onPickDate={onPickDate} />}
      {mode === 'qy' && <QyPanel asOf={asOf} onPickDate={onPickDate} />}
      {mode === 'wpqc' && <WpqcPanel asOf={asOf} />}
      {mode === 'bkjj' && <BkjjPanel asOf={asOf} />}
    </div>
  )
}

/** 涨跌着色（A 股口径：红涨绿跌，0 中性） */
function colorOf(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v) || v === 0) return 'text-secondary'
  return v > 0 ? 'text-bull' : 'text-bear'
}

/** 竞价擒龙 · 战绩统计：把每天 9:25 的名单逐日重放，看这套条件在真实行情里到底赚不赚钱 */
function QinlongRecord({ asOf }: { asOf: string }) {
  const [open, setOpen] = useState(false)
  const [expanded, setExpanded] = useState<string | null>(null)
  const q = useQuery({
    queryKey: QK.longtouQinlongRecord(asOf || undefined),
    queryFn: () => api.longtouQinlongRecord(asOf || undefined),
    enabled: open,
  })
  const record = q.data
  const s = record?.stats
  const buyable = s?.buyable
  const verdict =
    !s || s.pick_win_rate == null
      ? null
      : (s.avg_pick_ret ?? 0) > 0 && (s.pick_win_rate ?? 0) >= 50
        ? { text: '这套条件在这段样本里是正期望，可以继续跟踪', tone: 'text-bull' }
        : { text: '这套条件在这段样本里是负期望：别把它当稳定策略', tone: 'text-bear' }

  return (
    <div className="mt-3 rounded-lg border border-border/70 bg-elevated/20">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left"
      >
        <span className="flex items-center gap-1.5 text-[11px] font-medium text-secondary">
          <Activity className="h-3.5 w-3.5 text-accent" />
          战绩统计 · 9:25 名单逐日重放
        </span>
        <span className="flex items-center gap-0.5 text-[10px] text-muted">
          {open ? '收起' : '展开看胜率 / 回撤'}
          <ChevronRight className={cn('h-3 w-3 transition-transform', open && 'rotate-90')} />
        </span>
      </button>
      {open && (
        <div className="border-t border-border/60 px-3 py-2.5">
          {q.isLoading ? (
            <div className="py-6 text-center text-[11px] text-muted">
              <Loader2 className="mx-auto mb-1 h-4 w-4 animate-spin" />
              正在重放历史（首次要补自由流通，可能要十几秒）
            </div>
          ) : q.isError ? (
            <p className="text-[11px] text-bear">战绩计算失败：{(q.error as Error)?.message}</p>
          ) : !record || record.state === 'empty' ? (
            <p className="text-[11px] text-muted">{record?.note ?? '还没有可重放的历史竞价数据'}</p>
          ) : (
            <>
              {verdict && <p className={cn('mb-2 text-[11px] font-medium', verdict.tone)}>{verdict.text}</p>}
              <div className="mb-3 grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-3 lg:grid-cols-6">
                <Metric label="样本日" value={`${s?.days ?? 0} 天`} sub={`${s?.picks ?? 0} 笔命中`} />
                <Metric
                  label="累计（次日开盘）"
                  value={pct(s?.cum_ret)}
                  sub="等权 / 按日复利"
                  tone={(s?.cum_ret ?? 0) >= 0 ? 'bull' : 'bear'}
                />
                <Metric label="最大回撤" value={pct(s?.max_drawdown)} sub="净值口径" tone="bear" />
                <Metric
                  label="单笔胜率"
                  value={s?.pick_win_rate == null ? '—' : `${s.pick_win_rate}%`}
                  sub={`日胜率 ${s?.win_rate ?? '—'}%`}
                />
                <Metric
                  label="平均每笔"
                  value={pct(s?.avg_pick_ret)}
                  sub="次日开盘卖出"
                  tone={(s?.avg_pick_ret ?? 0) >= 0 ? 'bull' : 'bear'}
                />
                <Metric
                  label="买得到"
                  value={`${(s?.picks ?? 0) - (s?.unbuyable ?? 0)} / ${s?.picks ?? 0}`}
                  sub={`${s?.unbuyable ?? 0} 笔竞价即涨停`}
                />
              </div>

              {buyable && buyable.days > 0 && (
                <p className="mb-2 rounded-lg border border-border bg-surface-2/40 px-3 py-1.5 text-[10px] leading-relaxed text-secondary">
                  只算买得到的票（剔掉竞价就顶涨停的）：{buyable.picks} 笔 · 累计 {pct(buyable.cum_ret)} · 最大回撤{' '}
                  {pct(buyable.max_drawdown)} · 单笔胜率 {buyable.pick_win_rate ?? '—'}% · 平均每笔 {pct(buyable.avg_ret)}
                  {record.alt?.next_close && (
                    <span className="ml-2 text-muted">
                      ｜ 换「次日收盘」卖：{pct(record.alt.next_close.cum_ret)}（回撤 {pct(record.alt.next_close.max_drawdown)}）
                    </span>
                  )}
                </p>
              )}

              <QinlongRecordCurve points={record.equity.map((e) => e.cum_pct)} />

              <div className="overflow-x-auto">
                <table className="w-full text-[11px] tabular-nums">
                  <thead>
                    <tr className="text-left text-[10px] text-muted">
                      <th className="pb-1 pr-2 font-normal">日期</th>
                      <th className="pb-1 pr-2 font-normal">命中</th>
                      <th className="pb-1 pr-2 font-normal">次日开盘</th>
                      <th className="pb-1 pr-2 font-normal">次日收盘</th>
                      <th className="pb-1 pr-2 font-normal">当日收盘</th>
                      <th className="pb-1 pr-2 font-normal">累计</th>
                      <th className="pb-1 font-normal" />
                    </tr>
                  </thead>
                  <tbody>
                    {record.rows.map((r) => {
                      const cum = record.equity.find((e) => e.date === r.date)?.cum_pct
                      return (
                        <Fragment key={r.date}>
                          <tr className="border-t border-border/60">
                            <td className="py-1 pr-2 text-secondary">{r.date.slice(5)}</td>
                            <td className="py-1 pr-2 text-secondary">{r.picked} 只</td>
                            <td className={cn('py-1 pr-2 font-medium', colorOf(r.day_ret))}>{pct(r.day_ret)}</td>
                            <td className={cn('py-1 pr-2', colorOf(r.day_ret_next_close))}>{pct(r.day_ret_next_close)}</td>
                            <td className={cn('py-1 pr-2', colorOf(r.day_ret_same_day))}>{pct(r.day_ret_same_day)}</td>
                            <td className={cn('py-1 pr-2', colorOf(cum))}>{pct(cum)}</td>
                            <td className="py-1 text-right">
                              <button
                                type="button"
                                onClick={() => setExpanded((v) => (v === r.date ? null : r.date))}
                                className="text-[10px] text-accent hover:underline"
                              >
                                {expanded === r.date ? '收起' : '看票'}
                              </button>
                            </td>
                          </tr>
                          {expanded === r.date && (
                            <tr className="bg-surface-2/40">
                              <td colSpan={7} className="px-2 py-1.5">
                                <div className="flex flex-wrap gap-1.5">
                                  {r.picks.map((p) => (
                                    <span
                                      key={p.symbol}
                                      className={cn(
                                        'rounded border px-1.5 py-0.5 text-[10px]',
                                        (p.ret_next_open ?? 0) >= 0 ? 'border-bull/30 text-bull' : 'border-bear/30 text-bear',
                                        p.unbuyable && 'opacity-60',
                                      )}
                                      title={`竞价 ${pct(p.gap_pct)} · 开盘 ${p.entry_price ?? '—'} · 次日开盘 ${pct(p.ret_next_open)} · 次日收盘 ${pct(p.ret_next_close)}${p.unbuyable ? ' · 竞价即涨停，买不到' : ''}`}
                                    >
                                      {p.name} {pct(p.ret_next_open)}
                                      {p.unbuyable && <span className="ml-1 text-[9px] text-muted">买不到</span>}
                                    </span>
                                  ))}
                                </div>
                              </td>
                            </tr>
                          )}
                        </Fragment>
                      )
                    })}
                  </tbody>
                </table>
              </div>

              <p className="mt-2 text-[10px] leading-relaxed text-muted">{record.note}</p>
              <p className="mt-1 text-[10px] leading-relaxed text-muted">
                每天 9:25 之后名单就定了，这里是把同一套条件按历史逐日重放，不是事后挑票；
                成交价取当日开盘价，T+1 所以默认次日开盘卖。样本只有本地有竞价采样的交易日（不是等距抽样），
                且这段行情本身在退潮，别把一两周的结论外推到全年。
              </p>
            </>
          )}
        </div>
      )}
    </div>
  )
}

/** 累计净值折线（战绩统计用，负值也画） */
function QinlongRecordCurve({ points }: { points: number[] }) {
  if (points.length < 2) return null
  const min = Math.min(0, ...points)
  const max = Math.max(0, ...points)
  const span = max - min || 1
  const w = 560
  const h = 64
  const step = w / (points.length - 1)
  const y = (v: number) => h - ((v - min) / span) * (h - 8) - 4
  const path = points.map((v, i) => `${i === 0 ? 'M' : 'L'}${(i * step).toFixed(1)},${y(v).toFixed(1)}`).join(' ')
  const last = points[points.length - 1]
  const zeroY = y(0)
  return (
    <div className="mb-2">
      <svg viewBox={`0 0 ${w} ${h}`} className={cn('h-16 w-full', last >= 0 ? 'text-bull' : 'text-bear')} preserveAspectRatio="none">
        <line x1="0" y1={zeroY} x2={w} y2={zeroY} className="stroke-border" strokeDasharray="3 3" strokeWidth="1" />
        <path d={path} fill="none" stroke="currentColor" strokeWidth="1.6" vectorEffect="non-scaling-stroke" />
      </svg>
      <div className="flex justify-between text-[9px] text-muted">
        <span>累计净值曲线（末值 {pct(last)}）</span>
        <span>
          {points.length} 个交易日
        </span>
      </div>
    </div>
  )
}

/** 按用户自己的打法统计：竞价买入 → 10:00 前封板才持有 → 之后每天 9:35 前封板继续持有 → 最多 5 个交易日 */
function QinlongHoldRecord({ asOf }: { asOf: string }) {
  const [open, setOpen] = useState(false)
  const q = useQuery({
    queryKey: QK.longtouQinlongHold(asOf || undefined),
    queryFn: () => api.longtouQinlongHold(asOf || undefined),
    enabled: open,
  })
  const rec = q.data
  const s = rec?.stats
  const exact = rec?.stats_exact
  const verdict =
    !s || s.avg_ret == null
      ? null
      : (s.avg_ret ?? 0) > 0 && (s.win_rate ?? 0) >= 50
        ? { text: '这段样本里按打法是正期望，可以继续跟踪', tone: 'text-bull' }
        : { text: '这段样本里按打法是负期望：先别重仓', tone: 'text-bear' }

  return (
    <div className="mt-3 rounded-lg border border-border/70 bg-elevated/20">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left"
      >
        <span className="flex items-center gap-1.5 text-[11px] font-medium text-secondary">
          <Timer className="h-3.5 w-3.5 text-accent" />
          按我的打法 · 封板持有（10:00 / 9:35 规则）
        </span>
        <span className="flex items-center gap-0.5 text-[10px] text-muted">
          {open ? '收起' : '展开看战绩'}
          <ChevronRight className={cn('h-3 w-3 transition-transform', open && 'rotate-90')} />
        </span>
      </button>
      {open && (
        <div className="border-t border-border/60 px-3 py-2.5">
          {q.isLoading ? (
            <div className="py-6 text-center text-[11px] text-muted">
              <Loader2 className="mx-auto mb-1 h-4 w-4 animate-spin" />
              正在按打法重放（要先取分钟线还原 10:00 / 9:35 的价位）
            </div>
          ) : q.isError ? (
            <p className="text-[11px] text-bear">计算失败：{(q.error as Error)?.message}</p>
          ) : !rec || rec.state === 'empty' || !s ? (
            <p className="text-[11px] text-muted">{rec?.note ?? '还没有可重放的历史数据'}</p>
          ) : (
            <>
              {verdict && <p className={cn('mb-2 text-[11px] font-medium', verdict.tone)}>{verdict.text}</p>}
              <div className="mb-3 grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-3 lg:grid-cols-6">
                <Metric label="成交笔数" value={`${s.trades} 笔`} sub={`${rec.skipped} 笔买不到/缺数据`} />
                <Metric
                  label="累计收益"
                  value={pct(s.cum_ret)}
                  sub="按笔复利"
                  tone={s.cum_ret >= 0 ? 'bull' : 'bear'}
                />
                <Metric label="最大回撤" value={pct(s.max_drawdown)} sub="按笔净值" tone="bear" />
                <Metric
                  label="胜率"
                  value={s.win_rate == null ? '—' : `${s.win_rate}%`}
                  sub={`平均每笔 ${pct(s.avg_ret)}`}
                />
                <Metric label="平均持有" value={s.avg_days == null ? '—' : `${s.avg_days} 天`} sub="含买入当天" />
                <Metric
                  label="离场结构"
                  value={`${s.by_reason['10点前没封板'] ?? 0} / ${s.by_reason['9:35 前没封板'] ?? 0}`}
                  sub="10点没封 / 次日9:35没封"
                />
              </div>

              {exact && exact.trades > 0 && (
                <p className="mb-2 rounded-lg border border-border bg-surface-2/40 px-3 py-1.5 text-[10px] leading-relaxed text-secondary">
                  只用 5 分钟线还原的精确样本（{exact.trades} 笔，近 22 个交易日）：累计 {pct(exact.cum_ret)} ·
                  最大回撤 {pct(exact.max_drawdown)} · 胜率 {exact.win_rate ?? '—'}% · 平均每笔 {pct(exact.avg_ret)}
                  {' '}；更早的 {s.trades - exact.trades} 笔没有分钟线，用日线收盘/开盘近似，单独看这一行更可信。
                </p>
              )}

              <div className="overflow-x-auto">
                <table className="w-full text-[11px] tabular-nums">
                  <thead>
                    <tr className="text-left text-[10px] text-muted">
                      <th className="pb-1 pr-2 font-normal">买入日</th>
                      <th className="pb-1 pr-2 font-normal">标的</th>
                      <th className="pb-1 pr-2 font-normal">板块</th>
                      <th className="pb-1 pr-2 text-right font-normal">买入</th>
                      <th className="pb-1 pr-2 font-normal">卖出日</th>
                      <th className="pb-1 pr-2 text-right font-normal">卖出</th>
                      <th className="pb-1 pr-2 text-right font-normal">收益</th>
                      <th className="pb-1 pr-2 text-right font-normal">持有</th>
                      <th className="pb-1 font-normal">离场</th>
                    </tr>
                  </thead>
                  <tbody>
                    {rec.trades.map((t) => (
                      <tr key={`${t.date}-${t.symbol}`} className="border-t border-border/60">
                        <td className="py-1 pr-2 text-secondary">{t.date.slice(5)}</td>
                        <td className="py-1 pr-2">
                          <StockLink symbol={t.symbol} name={t.name} />
                          {t.boards ? <span className="ml-1 text-[9px] text-muted">{t.boards}板</span> : null}
                        </td>
                        <td className="py-1 pr-2 text-[10px] text-muted">{t.plate || '—'}</td>
                        <td className="py-1 pr-2 text-right text-secondary">{t.entry_price.toFixed(2)}</td>
                        <td className="py-1 pr-2 text-secondary">{t.exit_date.slice(5)}</td>
                        <td className="py-1 pr-2 text-right text-secondary">{t.exit_price.toFixed(2)}</td>
                        <td className={cn('py-1 pr-2 text-right font-medium', colorOf(t.ret))}>{pct(t.ret)}</td>
                        <td className="py-1 pr-2 text-right text-muted">{t.days_held}天</td>
                        <td className="py-1 text-[10px] text-muted">
                          {t.reason}
                          {t.approx && <span className="ml-1 text-[9px]">≈</span>}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              <p className="mt-2 text-[10px] leading-relaxed text-muted">
                打法口径：竞价符合预期 → 9:25–9:30 挂买单、按开盘价成交（竞价就顶涨停的排不进去，算没买）；
                当天 10:00 前没封板 → 当日了结；封住则持有，之后每个交易日 9:35 前封板继续持有、否则当天走；
                最多持有 5 个交易日（含买入当天）。9:35 / 10:00 的价位用 5 分钟线取，没有分钟线的老样本用日线近似（标 ≈）。
              </p>
            </>
          )}
        </div>
      )}
    </div>
  )
}

/** ⚡ 竞价擒龙：昨涨停池 → 硬条件 → 竞价涨幅前 10 ∩ 竞价量比前 10 */
function QinlongPanel({ asOf, onPickDate }: { asOf: string; onPickDate: (d: string) => void }) {
  const q = useQuery({
    queryKey: QK.longtouQinlong(asOf || undefined),
    queryFn: () => api.longtouQinlong(asOf || undefined),
  })
  if (q.isLoading && !q.data) {
    return <div className="py-10 text-center text-[12px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
  }
  if (q.isError) return <ErrorState title="竞价擒龙计算失败" hint={(q.error as Error)?.message} />
  const data = q.data
  if (!data) return null

  const f = data.filters
  const gateText = [
    `竞价涨幅 > ${f.gap_min}%`,
    f.turnover_min > 0 ? `昨日换手 > ${f.turnover_min}%` : null,
    `流通 ${f.circ_min_yi}~${f.circ_max_yi} 亿`,
    `股价 ${f.price_min}~${f.price_max}`,
    '剔科创/北交/ST',
  ]
    .filter(Boolean)
    .join(' · ')

  return (
    <Card
      title="竞价擒龙（ql）"
      icon={Sparkles}
      extra={
        <span className="text-[10px] text-muted">
          昨涨停 {data.prev_date ?? '—'} → 竞价日 {data.as_of}
        </span>
      }
    >
      <DayBanner data={data} onPickDate={onPickDate} />
      {data.pool_warning && (
        <p className="mb-3 rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-[11px] leading-relaxed text-warning">
          {data.pool_warning}
        </p>
      )}
      <div className="mb-3 grid grid-cols-2 gap-x-6 gap-y-2 sm:grid-cols-4">
        <Metric label="昨涨停池" value={`${data.pool_size} 只`} sub="剔 ST 后" />
        <Metric label="有竞价数据" value={`${data.pool_size - data.no_auction} 只`} sub={`${data.no_auction} 只未采到`} />
        <Metric label="过闸门" value={`${data.passed} 只`} sub="硬条件全通过" />
        <Metric label={`双前${data.top_n}命中`} value={`${data.rows.length} 只`} sub={`前 ${data.top_n} ∩ 前 ${data.top_n}`} tone="accent" />
      </div>
      <p className="mb-2 rounded-lg border border-border bg-elevated/30 px-3 py-1.5 text-[10px] text-muted">{gateText}</p>

      {!data.available ? (
        <EmptyState icon={Sparkles} title="这一天没有竞价数据" hint={data.reason ?? '需要 09:15–09:25 的竞价采样'} />
      ) : data.rows.length === 0 ? (
        <EmptyState icon={Sparkles} title="今天没有双前十交集" hint="宁缺勿滥：交集为空说明强势与放量没有重合" />
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-[11px] tabular-nums">
            <thead>
              <tr className="text-left text-[10px] text-muted">
                <th className="pb-1 pr-2 font-normal">标的</th>
                <th className="pb-1 pr-2 font-normal">板块</th>
                <th className="pb-1 pr-2 font-normal">昨板</th>
                <th className="pb-1 pr-2 font-normal">竞价涨幅</th>
                <th className="pb-1 pr-2 font-normal">量比(×48)</th>
                <th className="pb-1 pr-2 font-normal">竞价额÷昨额</th>
                <th className="pb-1 pr-2 font-normal">开盘换手</th>
                <th className="pb-1 pr-2 font-normal">竞价额</th>
                <th className="pb-1 pr-2 font-normal">流通</th>
                <th className="pb-1 pr-2 font-normal">当日表现</th>
                <th className="pb-1 font-normal" />
              </tr>
            </thead>
            <tbody>
              {data.rows.map((r) => (
                <tr key={r.symbol} className="border-t border-border/60">
                  <td className="py-1 pr-2">
                    <StockLink symbol={r.symbol} name={r.name} plate={r.plate} />
                    <div className="text-[10px] text-muted">{r.symbol.split('.')[0]}</div>
                  </td>
                  <td className="py-1 pr-2 text-[10px] text-muted">{r.plate || '-'}</td>
                  <td className="py-1 pr-2 text-secondary">
                    {r.boards} <ArrowRight className="inline h-2.5 w-2.5" /> {r.boards_next ?? r.boards + 1} 板
                  </td>
                  <td className={cn('py-1 pr-2 font-medium', colorOf(r.gap_pct))}>{pct(r.gap_pct)}</td>
                  <td className="py-1 pr-2 text-secondary">
                    {r.vol_ratio48 == null ? '-' : r.vol_ratio48.toFixed(2)}
                  </td>
                  <td className="py-1 pr-2 text-secondary">
                    {r.amt_ratio_pct == null ? '-' : `${r.amt_ratio_pct.toFixed(1)}%`}
                  </td>
                  <td className="py-1 pr-2 text-secondary">
                    {r.open_turnover_pct == null ? '-' : `${r.open_turnover_pct.toFixed(2)}%`}
                  </td>
                  <td className="py-1 pr-2 text-secondary">{yi(r.auc_amount_yi)}</td>
                  <td className="py-1 pr-2 text-secondary">
                    {yi(r.circ_yi)}
                    {r.cap_basis === 'free_float' && (
                      <span className="ml-1 rounded-[3px] border border-accent/30 px-1 text-[9px] text-accent">自由</span>
                    )}
                  </td>
                  <td className={cn('py-1 pr-2', colorOf(r.today_change_pct))}>
                    {pct(r.today_change_pct)}
                    {r.today_limit_up && <span className="ml-1 text-[9px] text-bull">涨停</span>}
                  </td>
                  <td className="py-1"><AuctionRowActions symbol={r.symbol} name={r.name} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="mt-2 text-[10px] leading-relaxed text-muted">
        与原工具同口径：候选 = 昨涨停池过硬条件；主表 = 候选内「竞价涨幅前 {data.top_n}」∩「竞价量比前 {data.top_n}」
        （量比 = 竞价量 × 48 ÷ 5 日总量）；自由流通市值 20~150 亿用东财十大股东 ≥5% 占比折算（标「自由」的是折算成功）。
        「当日表现」是盘后回填，用于回看而非选股。
      </p>
      <QinlongRecord asOf={data.as_of} />
      <QinlongHoldRecord asOf={data.as_of} />
      {data.blocked.length > 0 && (
        <details className="mt-2 text-[10px] text-muted">
          <summary className="cursor-pointer select-none">被剔掉的样本（{data.blocked.length}）</summary>
          <ul className="mt-1 space-y-0.5">
            {data.blocked.slice(0, 12).map((r) => (
              <li key={r.symbol}>
                {r.name}：{(r.reasons ?? []).join('、') || '—'}
              </li>
            ))}
          </ul>
        </details>
      )}
    </Card>
  )
}

/** 主线（近 N 日 regime 主线榜，取最新一日前 10） */
function MainlinePanel({ asOf }: { asOf: string }) {
  const range = useMemo(() => {
    const end = asOf ? new Date(`${asOf}T00:00:00`) : new Date()
    const start = new Date(end.getTime() - 45 * 86400_000)
    const fmt = (d: Date) => d.toISOString().slice(0, 10)
    return { start: fmt(start), end: fmt(end) }
  }, [asOf])
  const q = useQuery({
    queryKey: QK.regimeMainline('concept', range.start, range.end),
    queryFn: () => api.regimeMainline(range.start, range.end, 30, 'concept'),
  })
  const rows = q.data?.rows ?? []
  const latest = rows.reduce<string | null>((acc, r) => (acc && acc > r.date ? acc : r.date), null)
  const top = latest ? rows.filter((r) => r.date === latest).sort((a, b) => b.score - a.score).slice(0, 10) : []
  return (
    <Card
      title="主线排名（概念）"
      icon={Layers}
      extra={<span className="text-[10px] text-muted">{latest ? `数据日 ${latest}` : '近 45 天'}</span>}
    >
      {q.isLoading && !q.data ? (
        <div className="py-6 text-center text-[11px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
      ) : top.length === 0 ? (
        <EmptyState icon={Layers} title="没有主线数据" hint="主线榜需要跑一次 regime 重算（设置 → 复盘数据）" />
      ) : (
        <ul className="divide-y divide-border/60 text-[11px]">
          {top.map((r, i) => (
            <li key={`${r.date}-${r.member}`} className="flex items-center justify-between py-1">
              <span className="flex min-w-0 items-center gap-2">
                <span className="w-4 shrink-0 text-[10px] text-muted tabular-nums">{i + 1}</span>
                <span className="truncate">{r.member}</span>
              </span>
              <span className="shrink-0 text-[10px] text-muted tabular-nums">
                涨停 {r.limit_up_count} · 2板+ {r.ge2_count} · 最高 {r.max_boards} · 分 {r.score.toFixed(1)}
              </span>
            </li>
          ))}
        </ul>
      )}
      <p className="mt-2 text-[10px] leading-relaxed text-muted">
        主线榜来自 regime 的每日概念聚合（涨停数 / 连板数 / 高度 / 加权分），需要先重算到最新交易日才完整。
      </p>
    </Card>
  )
}

const ROTATION_COLORS = [
  '#F04438', '#F79009', '#EAB308', '#12B76A',
  '#06AED4', '#3B82F6', '#8B5CF6', '#EC4899',
]

function RotationSpark({ counts }: { counts: number[] }) {
  if (counts.length < 2) return <span className="text-[10px] text-muted">—</span>
  const W = 92
  const H = 24
  const max = Math.max(1, ...counts)
  const xs = counts.map((_, i) => (i / (counts.length - 1)) * (W - 4) + 2)
  const ys = counts.map((c) => H - 3 - (c / max) * (H - 6))
  return (
    <svg width={W} height={H} className="overflow-visible" aria-hidden>
      <polyline points={xs.map((x, i) => `${x},${ys[i]}`).join(' ')} fill="none" stroke="#A1A1AA" strokeWidth={1.2} />
      {counts.map((_, i) => (
        <circle key={i} cx={xs[i]} cy={ys[i]} r={i === counts.length - 1 ? 2.2 : 1.4} fill={i === counts.length - 1 ? '#F04438' : '#52525B'} />
      ))}
      <title>{counts.join(' → ')}</title>
    </svg>
  )
}

function RotationChart({ data }: { data: LongtouRotation }) {
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const el = ref.current
    if (!el) return
    const chart = echarts.init(el, undefined, { renderer: 'canvas' })
    const labels = data.days.map((d) => d.date.slice(5))
    chart.setOption({
      backgroundColor: 'transparent',
      grid: { left: 34, right: 62, top: 14, bottom: 44 },
      tooltip: {
        trigger: 'axis',
        backgroundColor: 'rgba(24,24,27,0.95)',
        borderColor: '#3F3F46',
        textStyle: { color: '#E4E4E7', fontSize: 11 },
        formatter: (params: unknown) => {
          const list = (Array.isArray(params) ? params : [params]) as Array<{
            axisValue?: string; seriesName?: string; marker?: string; value?: number | null
          }>
          const head = list[0]?.axisValue ?? ''
          const body = list
            .filter((i) => typeof i.value === 'number' && (i.value ?? 0) > 0)
            .sort((a, b) => (b.value ?? 0) - (a.value ?? 0))
            .map((i) => `${i.marker} ${i.seriesName} <b>${i.value}</b>`)
          return [`<b>${head}</b> 涨停家数`, ...body].join('<br/>')
        },
      },
      legend: {
        type: 'scroll', bottom: 0, left: 'center', width: '96%',
        itemWidth: 10, itemHeight: 3, itemGap: 10,
        textStyle: { color: '#A1A1AA', fontSize: 10 },
      },
      xAxis: {
        type: 'category',
        data: labels,
        boundaryGap: false,
        axisLine: { lineStyle: { color: '#3F3F46' } },
        axisTick: { show: false },
        axisLabel: { color: '#A1A1AA', fontSize: 10 },
      },
      yAxis: {
        type: 'value',
        minInterval: 1,
        axisLabel: { color: '#A1A1AA', fontSize: 10 },
        splitLine: { lineStyle: { color: '#27272A' } },
      },
      series: data.rows.map((row, i) => ({
        name: row.industry,
        type: 'line' as const,
        smooth: 0.25,
        symbol: 'circle',
        symbolSize: 4,
        data: row.counts,
        lineStyle: { width: 1.8, color: ROTATION_COLORS[i % ROTATION_COLORS.length] },
        itemStyle: { color: ROTATION_COLORS[i % ROTATION_COLORS.length] },
        emphasis: { focus: 'series' as const, lineStyle: { width: 3 } },
        blur: { lineStyle: { opacity: 0.12 } },
        endLabel: {
          show: true,
          formatter: () => row.industry,
          fontSize: 9.5,
          color: ROTATION_COLORS[i % ROTATION_COLORS.length],
          distance: 4,
        },
        labelLayout: { moveOverlap: 'shiftY' as const },
      })),
    })
    const onResize = () => chart.resize()
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
      chart.dispose()
    }
  }, [data])
  return <div ref={ref} className="h-[280px] w-full" />
}

/** 板块轮动（日级涨停家数）：不依赖分钟数据，收盘后也能看出资金在往哪个方向挪 */
/** 板块龙头：某板块近 N 日每天涨停池里的龙 1~5，补涨/反包就从这里挑 */
function RotationLeaders({
  plate,
  asOf,
  onPick,
}: {
  plate: string
  asOf: string
  onPick: (plate: string) => void
}) {
  const [draft, setDraft] = useState('')
  const q = useQuery({
    queryKey: QK.longtouRotationLeaders(plate, asOf || undefined, 10),
    queryFn: () => api.longtouRotationLeaders(plate, asOf || undefined, 10, 5),
    enabled: Boolean(plate),
    staleTime: 5 * 60 * 1000,
  })
  const data = q.data
  const days = useMemo(() => [...(data?.days ?? [])].reverse(), [data])
  // 反复上榜 = 这条线最认的票，补涨优先看它有没有回踩
  const repeat = useMemo(() => {
    const counter = new Map<string, { name: string; n: number }>()
    for (const d of data?.days ?? []) {
      for (const r of d.rows) {
        const hit = counter.get(r.symbol)
        if (hit) hit.n += 1
        else counter.set(r.symbol, { name: r.name, n: 1 })
      }
    }
    return [...counter.entries()]
      .filter(([, v]) => v.n >= 2)
      .sort((a, b) => b[1].n - a[1].n)
      .slice(0, 8)
      .map(([symbol, v]) => ({ symbol, name: v.name, n: v.n }))
  }, [data])

  return (
    <div className="mt-3 rounded-card border border-border/60 bg-surface-2/30 p-2.5">
      <div className="mb-1.5 flex flex-wrap items-baseline gap-2">
        <span className="text-[12px] font-semibold text-primary">{plate || '选一个板块'}</span>
        {data?.kind && (
          <span className="rounded border border-border/60 px-1 text-[10px] text-muted">
            {data.kind === 'industry' ? '东财行业' : '同花顺概念'}
          </span>
        )}
        <span className="text-[10px] text-muted">近 10 日每日龙头（涨停池口径：连板高 → 首封早 → 封单大）</span>
        <form
          className="ml-auto flex items-center gap-1"
          onSubmit={(e) => {
            e.preventDefault()
            const v = draft.trim()
            if (v) onPick(v)
          }}
        >
          <input
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            placeholder="输入概念名回车，如 机器人概念"
            className="w-44 rounded border border-border/60 bg-surface px-1.5 py-0.5 text-[10px] text-primary outline-none placeholder:text-muted/60 focus:border-accent"
          />
        </form>
      </div>
      {q.isLoading ? (
        <div className="py-4 text-center"><Loader2 className="mx-auto h-4 w-4 animate-spin text-muted" /></div>
      ) : q.isError ? (
        <div className="py-3 text-[11px] text-bear">龙头明细获取失败：{(q.error as Error)?.message}</div>
      ) : data?.state === 'unknown' ? (
        <div className="py-3 text-[11px] text-muted">{data.hint ?? '这个板块名对不上任何行业/概念成分'}</div>
      ) : !days.length ? (
        <div className="py-3 text-[11px] text-muted">这 10 天该板块没有涨停</div>
      ) : (
        <>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[760px] text-xs">
              <thead>
                <tr className="border-b border-border text-[10px] text-muted">
                  <th className="px-1.5 py-1 text-left font-medium">日期</th>
                  <th className="px-1.5 py-1 text-right font-medium">涨停</th>
                  {[1, 2, 3, 4, 5].map((k) => (
                    <th key={k} className="px-1.5 py-1 text-left font-medium">龙{k}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {days.map((d) => (
                  <tr key={d.date} className="border-b border-border/30 align-top">
                    <td className="whitespace-nowrap px-1.5 py-1 text-muted tabular-nums">{d.date.slice(5)}</td>
                    <td className="px-1.5 py-1 text-right tabular-nums">{d.count}</td>
                    {[0, 1, 2, 3, 4].map((k) => {
                      const r = d.rows[k]
                      if (!r) return <td key={k} className="px-1.5 py-1 text-muted/40">—</td>
                      return (
                        <td key={k} className="px-1.5 py-1">
                          <div className="flex items-baseline gap-1">
                            <StockLink symbol={r.symbol} name={r.name} />
                            <span className={`text-[10px] tabular-nums ${r.boards >= 3 ? 'text-bull' : 'text-muted'}`}>
                              {r.boards}板
                            </span>
                          </div>
                          <div className="text-[10px] text-muted tabular-nums">
                            {r.first_seal ?? ''}
                            {r.break_count > 0 && <span className="ml-1 text-warning">炸{r.break_count}</span>}
                          </div>
                        </td>
                      )
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {repeat.length > 0 && (
            <div className="mt-1.5 flex flex-wrap items-center gap-1 text-[10px] text-muted">
              <span>反复上榜</span>
              {repeat.map((r) => (
                <span key={r.symbol} className="rounded border border-border/60 px-1 text-secondary">
                  {r.name} ×{r.n}
                </span>
              ))}
              <span className="text-muted/70">— 这条线最认的票，回踩不破位就是补涨/反包的第一顺位</span>
            </div>
          )}
        </>
      )}
    </div>
  )
}

function RotationPanel({ asOf }: { asOf: string }) {
  const q = useQuery({
    queryKey: QK.longtouRotation(asOf || undefined, 10),
    queryFn: () => api.longtouRotation(asOf || undefined, 10, 8),
  })
  const data = q.data
  const rows = data?.rows ?? []
  const [active, setActive] = useState('')
  const selected = active || rows[0]?.industry || ''
  return (
    <Card
      title="板块轮动 · 涨停家数"
      icon={Signal}
      extra={
        <span className="text-xs text-muted">
          {data?.days?.length ? `${data.days[0].date.slice(5)} → ${data.as_of?.slice(5)} · 东财涨停池行业口径` : '近 10 日'}
        </span>
      }
    >
      {q.isLoading && !data ? (
        <div className="py-6 text-center text-[11px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
      ) : q.isError ? (
        <ErrorState title="板块轮动获取失败" hint={(q.error as Error)?.message} />
      ) : !rows.length ? (
        <EmptyState title="没有涨停家数数据" hint="东财涨停池取不到时这里为空，稍后重试" />
      ) : (
        <>
          <RotationChart data={data!} />
          <div className="mt-2 overflow-x-auto">
            <table className="w-full min-w-[620px] text-sm">
              <thead>
                <tr className="border-b border-border text-xs text-muted">
                  <th className="px-2 py-1.5 text-left font-medium">行业（点一行看龙头）</th>
                  <th className="px-2 py-1.5 text-left font-medium">近 10 日</th>
                  <th className="px-2 py-1.5 text-right font-medium">最新</th>
                  <th className="px-2 py-1.5 text-right font-medium">较昨</th>
                  <th className="px-2 py-1.5 text-right font-medium">近 3 日合计</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r, i) => (
                  <tr
                    key={r.industry}
                    onClick={() => setActive(r.industry)}
                    className={`cursor-pointer border-b border-border/40 transition-colors hover:bg-surface-2/40 ${r.industry === selected ? 'bg-accent/10' : ''}`}
                  >
                    <td className="px-2 py-1.5">
                      <span className="mr-1.5 inline-block h-2 w-2 rounded-full align-middle" style={{ backgroundColor: ROTATION_COLORS[i % ROTATION_COLORS.length] }} />
                      <span className={r.industry === selected ? 'font-semibold text-primary' : ''}>{r.industry}</span>
                    </td>
                    <td className="px-2 py-1.5"><RotationSpark counts={r.counts} /></td>
                    <td className="px-2 py-1.5 text-right font-semibold tabular-nums">{r.latest}</td>
                    <td className={`px-2 py-1.5 text-right tabular-nums ${(r.delta ?? 0) > 0 ? 'text-bull' : (r.delta ?? 0) < 0 ? 'text-bear' : 'text-muted'}`}>
                      {r.delta == null ? '—' : r.delta > 0 ? `+${r.delta}` : r.delta}
                    </td>
                    <td className="px-2 py-1.5 text-right tabular-nums text-secondary">{r.sum3}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <RotationLeaders plate={selected} asOf={asOf} onPick={setActive} />
          <p className="mt-2 text-[10px] leading-relaxed text-muted">
            口径：每天取东财涨停池（含首板/连板，不含炸板）按行业板块（hybk）计家数，只列近 3 日合计最强的 8 个方向。
            它的价值是<b>方向</b>——哪条线在连续堆积涨停、哪条线昨天 20 家今天只剩 1 家，比单看一天的涨幅稳。
          </p>
        </>
      )}
    </Card>
  )
}

/** 盘中轮动图依赖全市场分钟落盘；本机分钟库只有个别标的时，整张图会退化成一条线 */
function IntradayRotationBlock() {
  const q = useQuery({
    queryKey: QK.sectorRotation('concept', 'activity', 5, '', ''),
    queryFn: () => api.sectorRotation({ kind: 'concept', bucket: 5, top: 10 }),
    staleTime: 5 * 60 * 1000,
  })
  const data = q.data
  const degenerate = useMemo(() => {
    if (!data || data.status !== 'ok') return data ? true : false
    const rows = data.series?.matrix ?? []
    if (rows.length < 2) return true
    const uniq = new Set(rows.map((r) => r.join(',')))
    return uniq.size <= 1
  }, [data])
  if (q.isLoading) {
    return (
      <div className="rounded-card border border-border bg-surface p-4 text-center text-[11px] text-muted">
        <Loader2 className="mx-auto h-4 w-4 animate-spin" />
      </div>
    )
  }
  if (degenerate) {
    return (
      <div className="rounded-card border border-warning/30 bg-warning/5 px-4 py-3">
        <div className="flex items-center gap-1.5 text-xs font-medium text-warning">
          <AlertTriangle className="h-3.5 w-3.5" />
          盘中轮动图暂时不画
        </div>
        <p className="mt-1 text-[11px] leading-relaxed text-muted">
          它按<b>全市场分钟线</b>算板块走势，但本机分钟库当前只有极少数标的（{data?.date ?? '—'} 分区），
          8 条线会完全重合，看着像没数据。等分钟数据补齐后这张图会自动恢复；
          日级轮动（上面的涨停家数）不受影响。
        </p>
      </div>
    )
  }
  return <SectorRotationCard kind="concept" />
}

/** 板块轮动 + 主线（作者「板块精选 / 板块轮动」的等价物） */
function SectorPanel({ asOf }: { asOf: string }) {
  return (
    <div className="space-y-3">
      <RotationPanel asOf={asOf} />
      <IntradayRotationBlock />
      <MainlinePanel asOf={asOf} />
      <p className="rounded-lg border border-border bg-elevated/30 px-3 py-2 text-[10px] leading-relaxed text-muted">
        原工具的「板块精选」还带 300 万大单净 / 主力买净卖两列，本面板后端没有板块级大单聚合
        （只有个股级 100 万阈值），所以这里不给假数据，只看轮动强度、资金流与主线排名。
      </p>
    </div>
  )
}

/** 龙虎榜 */
function DragonTigerPanel({ asOf }: { asOf: string }) {
  const q = useQuery({
    queryKey: QK.dragonTiger(asOf || undefined),
    queryFn: () => api.dragonTiger(asOf || undefined),
  })
  const payload = q.data
  const items = (payload?.all?.stock_items ?? [])
    .slice()
    .sort((a, b) => (b.net_value ?? 0) - (a.net_value ?? 0))
    .slice(0, 12)
  return (
    <Card title="龙虎榜" icon={Activity} extra={<span className="text-[10px] text-muted">{payload?.trade_date ?? '最新'}</span>}>
      {q.isLoading && !payload ? (
        <div className="py-6 text-center text-[11px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
      ) : q.isError ? (
        <ErrorState title="龙虎榜获取失败" hint={(q.error as Error)?.message} />
      ) : payload?.state !== 'ok' ? (
        <p className="rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-[11px] text-warning">
          龙虎榜源暂时不可用（state={payload?.state ?? 'unknown'}）
          {payload?.message ? `：${payload.message}` : ''}，稍后刷新再试。
        </p>
      ) : items.length === 0 ? (
        <EmptyState icon={Activity} title="当日无龙虎榜" hint="约 18:00 后才有数据" />
      ) : (
        <ul className="divide-y divide-border/60 text-[11px]">
          {items.map((r) => {
            const sym = r.thscode ?? r.ticker ?? ''
            return (
              <li key={sym + (r.name ?? '')} className="flex items-center justify-between py-1">
                <StockLink symbol={sym} name={r.name ?? sym} />
                <span className="flex items-center gap-2 text-[10px] tabular-nums">
                  <span className={colorOf(r.change)}>{r.change == null ? '-' : pct(r.change * 100)}</span>
                  <span className="text-muted">净买 {yi((r.net_value ?? 0) / 1e8)}</span>
                </span>
              </li>
            )
          })}
        </ul>
      )}
      <p className="mt-2 text-[10px] text-muted">上游（fuyao）不返回「上榜原因」，故本表无原因列。</p>
    </Card>
  )
}

/**
 * 盘中异动：回答「今天盘中有哪些票做出了值得看一眼的量价动作」。
 *
 * 数据是**收盘快照**（异动任务在盘中/收盘写 enriched 快照，这里只取最新一份），
 * 全部为布尔信号列，零新增采集。每个信号的判定口径见 ABNORMAL_META.hint。
 */
const ABNORMAL_META: Record<
  IntradaySignalKey,
  { label: string; chip: string; dot: string; hint: string }
> = {
  limit_up: { label: '涨停', chip: 'border-bull/40 bg-bull/10 text-bull', dot: 'bg-bull', hint: '收盘价 ≥ 涨停价（封住了）' },
  broken: { label: '炸板', chip: 'border-warning/40 bg-warning/10 text-warning', dot: 'bg-warning', hint: '盘中摸到涨停价，但收盘没封住' },
  limit_down: { label: '跌停', chip: 'border-bear/40 bg-bear/10 text-bear', dot: 'bg-bear', hint: '收盘价 ≤ 跌停价' },
  recovery: { label: '翘板', chip: 'border-accent/40 bg-accent/10 text-accent', dot: 'bg-accent', hint: '盘中打到跌停又被撬开，收盘高于开盘价' },
  volume_surge: { label: '放量', chip: 'border-border bg-elevated/60 text-secondary', dot: 'bg-secondary', hint: '量比 ≥ 2（今日量 ÷ 前 5 日均量）' },
  new_high: { label: '60日新高', chip: 'border-bull/30 bg-bull/5 text-bull/90', dot: 'bg-bull/60', hint: '收盘价 ≥ 过去 60 日最高价' },
  new_low: { label: '60日新低', chip: 'border-bear/30 bg-bear/5 text-bear/90', dot: 'bg-bear/60', hint: '收盘价 ≤ 过去 60 日最低价' },
}

const ABNORMAL_ORDER: IntradaySignalKey[] = [
  'limit_up', 'broken', 'recovery', 'limit_down', 'volume_surge', 'new_high', 'new_low',
]

function AbnormalPanel({ asOf }: { asOf: string }) {
  const q = useQuery({ queryKey: QK.abnormalIntraday(500), queryFn: () => api.abnormalIntraday(500) })
  const payload = q.data
  const counts = payload?.counts ?? {}
  const [sig, setSig] = useState<'all' | IntradaySignalKey>('all')
  const [expanded, setExpanded] = useState(false)

  const allRows = useMemo(() => {
    const rows = [...(payload?.rows ?? [])]
    rows.sort((a, b) => (b.change_pct ?? 0) - (a.change_pct ?? 0))
    return rows
  }, [payload])
  const filtered = sig === 'all' ? allRows : allRows.filter((r) => r.signals.includes(sig))
  const rows = expanded ? filtered.slice(0, 80) : filtered.slice(0, 20)
  const total = allRows.length
  const stale = Boolean(payload?.cache_date && asOf && payload.cache_date !== asOf)

  return (
    <Card
      title="盘中异动"
      icon={Waves}
      extra={
        <span className="flex items-center gap-2 text-[10px] text-muted">
          {payload?.cache_date ? `快照 ${payload.cache_date}` : '暂无快照'}
          {stale && (
            <span className="rounded border border-warning/40 bg-warning/10 px-1 py-0.5 text-warning">
              不是当前交易日
            </span>
          )}
        </span>
      }
    >
      <p className="mb-2 text-[11px] leading-relaxed text-secondary">
        这张表回答一件事：<b className="text-foreground">今天盘中有哪些票做出了值得看一眼的量价动作</b>。
        数据来自收盘后的异动快照（不是逐笔推送），点下面的信号可以只看某一类。
      </p>

      <div className="mb-2 flex flex-wrap gap-1.5">
        <button
          type="button"
          onClick={() => setSig('all')}
          className={cn(
            'rounded border px-2 py-0.5 text-[10px] transition-colors',
            sig === 'all' ? 'border-accent/50 bg-accent/10 text-accent' : 'border-border bg-elevated/40 text-muted hover:text-secondary',
          )}
        >
          全部 <span className="tabular-nums">{total}</span>
        </button>
        {ABNORMAL_ORDER.map((key) => {
          const meta = ABNORMAL_META[key]
          const c = counts[key] ?? 0
          return (
            <button
              key={key}
              type="button"
              onClick={() => setSig(key)}
              title={meta.hint}
              className={cn(
                'rounded border px-2 py-0.5 text-[10px] transition-colors',
                sig === key ? meta.chip : 'border-border bg-elevated/40 text-muted hover:text-secondary',
              )}
            >
              {meta.label} <span className="tabular-nums">{c}</span>
            </button>
          )
        })}
      </div>

      <div className="mb-3 grid gap-1.5 rounded-md border border-border/60 bg-elevated/20 p-2 text-[10px] leading-relaxed text-muted sm:grid-cols-2">
        {ABNORMAL_ORDER.map((key) => (
          <div key={key} className="flex items-start gap-1.5">
            <span className={cn('mt-1 h-1.5 w-1.5 shrink-0 rounded-full', ABNORMAL_META[key].dot)} />
            <span>
              <b className="text-secondary">{ABNORMAL_META[key].label}</b> = {ABNORMAL_META[key].hint}
            </span>
          </div>
        ))}
      </div>

      {q.isLoading && !payload ? (
        <div className="py-6 text-center text-[11px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
      ) : rows.length === 0 ? (
        <EmptyState
          icon={Waves}
          title={total === 0 ? '今天还没有异动快照' : '这一类今天没有票'}
          hint={total === 0 ? '异动任务在盘中和收盘各写一次 enriched 快照，写完之后这里才会有数据' : '换一个信号看看，或点「全部」'}
        />
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[620px] text-left">
            <thead>
              <tr className="text-[10px] text-muted">
                <th className="pb-1 pr-2 font-normal">标的</th>
                <th className="pb-1 pr-2 text-right font-normal">涨幅</th>
                <th className="pb-1 pr-2 font-normal">命中的信号</th>
                <th className="pb-1 pr-2 text-right font-normal">量比</th>
                <th className="pb-1 pr-2 text-right font-normal">换手</th>
                <th className="pb-1 pr-2 text-right font-normal">连板</th>
                <th className="pb-1 text-right font-normal">振幅</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.symbol} className="border-t border-border/60">
                  <td className="py-1.5 pr-2 text-[11px]">
                    <StockLink symbol={r.symbol} name={r.name ?? r.symbol} />
                  </td>
                  <td className={cn('py-1.5 pr-2 text-right text-[11px] tabular-nums', colorOf((r.change_pct ?? 0) * 100))}>
                    {pct((r.change_pct ?? 0) * 100)}
                  </td>
                  <td className="py-1.5 pr-2">
                    <span className="flex flex-wrap gap-1">
                      {r.signals.map((s) => (
                        <span
                          key={s}
                          title={ABNORMAL_META[s].hint}
                          className={cn('rounded border px-1 py-0.5 text-[9px] leading-none', ABNORMAL_META[s].chip)}
                        >
                          {ABNORMAL_META[s].label}
                        </span>
                      ))}
                    </span>
                  </td>
                  <td className="py-1.5 pr-2 text-right text-[11px] tabular-nums text-secondary">
                    {r.vol_ratio_5d === null || r.vol_ratio_5d === undefined ? '—' : n(r.vol_ratio_5d, 2)}
                  </td>
                  <td className="py-1.5 pr-2 text-right text-[11px] tabular-nums text-secondary">
                    {r.turnover_rate === null || r.turnover_rate === undefined ? '—' : `${n(r.turnover_rate, 1)}%`}
                  </td>
                  <td className="py-1.5 pr-2 text-right text-[11px] tabular-nums text-secondary">
                    {r.consecutive_limit_ups ? `${r.consecutive_limit_ups} 板` : '—'}
                  </td>
                  <td className="py-1.5 text-right text-[11px] tabular-nums text-secondary">
                    {r.amplitude === null || r.amplitude === undefined ? '—' : `${n(r.amplitude * 100, 1)}%`}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {filtered.length > 20 && (
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="mt-2 w-full rounded border border-border/60 bg-elevated/30 py-1 text-[10px] text-muted transition-colors hover:text-secondary"
        >
          {expanded ? '收起' : `还有 ${filtered.length - 20} 只，展开`}
        </button>
      )}

      <p className="mt-2 text-[10px] leading-relaxed text-muted">
        「炸板」和「涨停」不会同时出现：前者是摸过板没封住，后者是收盘封住。一条票命中多个信号时排在前面（按涨幅降序展示）。
        想看当下的分时，直接点名字进个股页。
      </p>
    </Card>
  )
}

/** 板块异动监控：近 5 日「有资金记忆的老龙」被盘中资金先手的板块 */
function SectorWatchCard({ asOf }: { asOf: string }) {
  const q = useQuery({
    queryKey: QK.longtouSectorWatch(asOf || undefined, 5, 20),
    queryFn: () => api.longtouSectorWatch(asOf || undefined, 5, 20, 6),
    staleTime: 120_000,
  })
  const data = q.data
  return (
    <Card
      title="板块异动 · 老龙先手"
      icon={Radar}
      extra={
        <span className="text-[10px] text-muted">
          近 5 日 · 资金记忆回溯 {data?.lookback ?? 20} 日
        </span>
      }
    >
      {q.isLoading && !data ? (
        <div className="py-6 text-center text-[11px] text-muted">
          <Loader2 className="mx-auto h-4 w-4 animate-spin" />
        </div>
      ) : q.isError ? (
        <ErrorState title="板块异动加载失败" hint={(q.error as Error)?.message} onRetry={() => void q.refetch()} />
      ) : !data || data.rows.length === 0 ? (
        <EmptyState
          icon={Radar}
          title="近 5 日没有老龙异动"
          hint="老龙 = 过去 20 日出现过 3 连板以上的票；低开被拉板、午后拉板、炸板回封才算异动"
        />
      ) : (
        <div className="space-y-1.5">
          {data.rows.map((r) => (
            <div key={r.plate} className="rounded-md border border-border/60 bg-surface-2/30 px-2 py-1.5">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium">{r.plate}</span>
                <span className="rounded border border-border/70 px-1 text-[9px] text-muted">{r.n} 次异动</span>
                {r.latest && <span className="text-[10px] text-muted">{r.latest}</span>}
                <span className="ml-auto flex items-center gap-1.5">
                  <span className="h-1.5 w-16 overflow-hidden rounded bg-muted/20">
                    <span className="block h-full bg-bull/70" style={{ width: `${Math.min(100, r.score)}%` }} />
                  </span>
                  <span className="w-6 text-right text-[11px] font-semibold tabular-nums">{r.score}</span>
                </span>
              </div>
              <div className="mt-1 flex flex-wrap gap-1">
                {r.signals.map((sig) => (
                  <span
                    key={`${sig.symbol}-${sig.date}`}
                    className="rounded border border-border/60 bg-surface/60 px-1.5 py-0.5 text-[10px]"
                    title={`${sig.date} ${sig.kinds.join('/')}${sig.first_seal ? ` · 首封 ${sig.first_seal}` : ''}${
                      sig.seal_yi != null ? ` · 封单 ${sig.seal_yi.toFixed(2)} 亿` : ''
                    } · 记忆 ${sig.boards_memory} 板（${sig.memory_date}）`}
                  >
                    <b className="text-foreground">{sig.name}</b>{' '}
                    <span className="text-muted">
                      {sig.kinds.join('/')}
                      {sig.open_pct != null ? ` 低开${Math.abs(sig.open_pct).toFixed(1)}%` : ''}
                    </span>
                  </span>
                ))}
              </div>
              <div className="mt-1 text-[10px] text-muted">{r.note}</div>
            </div>
          ))}
        </div>
      )}
      <p className="mt-2 text-[10px] leading-relaxed text-muted">
        「老龙」= 过去 20 个交易日出现过 3 连板以上的票（有资金记忆的情绪标）。异动 = 今天<b>低开却被拉起</b>、
        <b>午后/尾盘才拉板</b>、或<b>炸板后又回封</b>——都是盘中有人提前拿货的痕迹。板块里这种票越多、越集中，
        说明资金在往这条线上埋，第二天低开时更值得盯。
      </p>
    </Card>
  )
}

/** 龙虎榜 · 异动 */
function ExtrasPanel({ asOf }: { asOf: string }) {
  // 三块都占整行：盘中异动和龙虎榜都是宽表，塞进半栏会被横向截断（表格最小宽度 620px）
  return (
    <div className="space-y-3">
      <SectorWatchCard asOf={asOf} />
      <AbnormalPanel asOf={asOf} />
      <DragonTigerPanel asOf={asOf} />
    </div>
  )
}

const PLAN_ACTION_STYLE: Record<string, string> = {
  排板: 'bg-accent/12 text-accent',
  '排板·卡一字晋级': 'bg-accent/12 text-accent',
  打板: 'bg-bull/12 text-bull',
  半路: 'bg-warning/12 text-warning',
  '半路接力': 'bg-warning/12 text-warning',
  '半路/等回封': 'bg-warning/12 text-warning',
  '良性换手打回封': 'bg-warning/12 text-warning',
  '观察弱转强': 'bg-elevated text-secondary',
  观察: 'bg-elevated text-secondary',
  '换手观察': 'bg-elevated text-secondary',
  '只做龙头': 'bg-bull/10 text-bull',
  接力: 'bg-accent/12 text-accent',
  '断板接力候选': 'bg-bear/10 text-bear',
  '不追·防断板': 'bg-bear/10 text-bear',
  回避: 'bg-bear/12 text-bear',
  放弃: 'bg-bear/12 text-bear',
  '待竞价': 'bg-elevated text-muted',
}

const PLAN_SCENARIO_LABEL: Record<string, string> = {
  yizi: '一字（距涨停 0.3pt 内）',
  gap_high: '高开 > 5%',
  gap_warm: '温开 0~5%',
  gap_low: '低开 0~-3%',
  gap_deep: '深水 < -3%',
}

const PLAN_SCENARIO_ORDER = ['yizi', 'gap_high', 'gap_warm', 'gap_low', 'gap_deep'] as const

function PlanScriptRow({ stock, asOf }: { stock: LongtouPlanStock; asOf: string }) {
  const byKey = useMemo(() => {
    const map: Record<string, LongtouPlanStock['scenarios'][number]> = {}
    for (const s of stock.scenarios) map[s.scenario] = s
    return map
  }, [stock.scenarios])
  return (
    <tr className="border-t border-border/40 align-top">
      <td className="py-1.5 pr-2">
        <div className="flex items-center gap-1.5">
          <StockLink symbol={stock.symbol} name={stock.name} date={asOf} plate={stock.plate} className="text-foreground" />
          <span className="rounded bg-elevated px-1 text-[9px] text-secondary">{stock.boards} 板</span>
        </div>
        <div className="mt-0.5 text-[10px] text-muted" title={(stock.plates ?? []).join(' / ')}>
          {stock.plate}
          {stock.plates && stock.plates.length > 1 && (
            <span className="ml-1 text-[9px] text-muted/70">
              {stock.plates.slice(1).join(' · ')}
            </span>
          )}
        </div>
      </td>
      {PLAN_SCENARIO_ORDER.map((key) => {
        const cell = byKey[key]
        if (!cell) return <td key={key} className="py-1.5" />
        return (
          <td key={key} className="py-1.5 pr-2">
            <span
              className={cn(
                'inline-flex items-center rounded px-1.5 py-0.5 text-[10px]',
                PLAN_ACTION_STYLE[cell.action] ?? 'bg-elevated text-secondary',
              )}
              title={`${cell.note}${cell.trigger ? ` · ${cell.trigger}` : ''}${
                cell.invalidate ? ` · 证伪 ${cell.invalidate}` : ''
              }`}
            >
              {cell.action}
            </span>
            <div className="mt-0.5 text-[10px] tabular-nums text-muted">{cell.size}</div>
          </td>
        )
      })}
    </tr>
  )
}

/** 决断回看：历次 9:25 存档 × 当日实际结果，用来校准矩阵。 */
function PlanReviewCard() {
  const reviewQ = useQuery({
    queryKey: QK.longtouPlanReview(20),
    queryFn: () => api.longtouPlanReview(20),
    staleTime: 5 * 60_000,
  })
  const data = reviewQ.data
  return (
    <Card
      title="决断回看"
      icon={Activity}
      extra={<span className="text-[10px] text-muted">近 20 次存档 · 与当日实际结果对齐</span>}
    >
      {reviewQ.isLoading ? (
        <div className="flex items-center gap-2 py-3 text-[11px] text-muted">
          <Loader2 className="h-3.5 w-3.5 animate-spin" /> 读取存档…
        </div>
      ) : !data || data.archived === 0 ? (
        <EmptyState title="还没有存档" hint={data?.note ?? '9:25 竞价出结论后每天存一份，第二天开始就能对账'} />
      ) : (
        <div className="space-y-2">
          <div className="flex flex-wrap gap-4 text-[11px]">
            <Metric label="存档天数" value={`${data.archived} 天`} sub={`样本 ${data.stats.total} 条`} />
            {(data.stats.by_tier ?? []).map((b) => (
              <Metric
                key={b.key}
                label={b.key === 'go' ? '可做命中' : b.key === 'watch' ? '观察命中' : '不做命中'}
                value={`${b.hit_rate}%`}
                sub={`${b.hits}/${b.samples} · 均涨 ${b.avg_change ?? '—'}%`}
                tone={b.key === 'go' ? 'accent' : undefined}
              />
            ))}
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-[11px]">
              <thead>
                <tr className="text-left text-[10px] text-muted">
                  <th className="py-1 font-normal">按形态</th>
                  <th className="py-1 text-right font-normal">样本</th>
                  <th className="py-1 text-right font-normal">命中</th>
                  <th className="py-1 text-right font-normal">命中率</th>
                  <th className="py-1 text-right font-normal">均涨</th>
                </tr>
              </thead>
              <tbody>
                {(data.stats.by_scenario ?? []).map((b) => (
                  <tr key={b.key} className="border-t border-border/40">
                    <td className="py-1 text-foreground">{PLAN_SCENARIO_LABEL[b.key] ?? b.key}</td>
                    <td className="py-1 text-right tabular-nums text-secondary-foreground">{b.samples}</td>
                    <td className="py-1 text-right tabular-nums">{b.hits}</td>
                    <td className="py-1 text-right tabular-nums text-accent">{b.hit_rate}%</td>
                    <td className="py-1 text-right tabular-nums">{b.avg_change ?? '—'}%</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="text-[10px] leading-relaxed text-muted">
            口径：存档的池子是存档日之前的涨停股（T-1 口径），不含当日涨停，所以命中率可以直接看；同一形态在
            不同日子里的相对高低——补齐 20 天后看哪一档最稳，再据此调矩阵仓位。存档目录
            data/custom/longtou/plan/，每天 9:25 竞价出结论时写一份。
          </p>
        </div>
      )}
    </Card>
  )
}

/** 判断这份决断是"9:25 实时定格"还是"收盘后回算"，并把时刻打到分秒。 */
function fenceLabel(iso: string): { text: string; realtime: boolean } {
  const m = iso.match(/T(\d{2}):(\d{2}):(\d{2})/)
  const hhmm = m ? `${m[1]}:${m[2]}:${m[3]}` : iso
  const minutes = m ? Number(m[1]) * 60 + Number(m[2]) : -1
  // 9:25-9:35 之间算实时；早于 9:25 是竞价未结束的预览；更晚就是回算
  if (minutes >= 9 * 60 + 25 && minutes <= 9 * 60 + 35) {
    return { text: `实时定格 ${hhmm}`, realtime: true }
  }
  if (minutes >= 0 && minutes < 9 * 60 + 25) {
    return { text: `竞价未结束 ${hhmm}`, realtime: false }
  }
  return { text: `回算（非实时）${hhmm}`, realtime: false }
}

/** 9:25 竞价决断：把剧本收敛成"今天做哪几只、什么价、出什么情况怎么处理"。 */
const DECIDE_CHECK_SHORT: Record<string, string> = {
  form: '形',
  fund: '资',
  plate: '板',
  role: '位',
  seal: '封',
  chase: '换',
  peer: '同',
}
const DECIDE_CHECK_ORDER = ['form', 'fund', 'plate', 'role', 'seal', 'chase', 'peer']

const DECIDE_SORTS = [
  { key: 'score', label: '按分数' },
  { key: 'gap', label: '按竞价' },
  { key: 'vol', label: '按量比' },
] as const

function PlanDecisionCard({ data }: { data: LongtouPlan }) {
  const [tier, setTier] = useState<'go' | 'watch' | 'all'>('go')
  const [sortKey, setSortKey] = useState<'score' | 'gap' | 'vol'>('score')
  const [expanded, setExpanded] = useState<string | null>(null)

  const all = useMemo(() => data.entries ?? [], [data.entries])
  const counts = useMemo(() => {
    const c = { go: 0, watch: 0, no: 0 }
    for (const e of all) c[e.decision.tier] += 1
    return c
  }, [all])

  const rows = useMemo(() => {
    const picked = all.filter((e) => tier === 'all' || e.decision.tier === tier)
    const rank: Record<string, number> = { go: 0, watch: 1, no: 2 }
    return [...picked].sort((a, b) => {
      if (sortKey === 'gap') {
        return (b.gap_pct ?? -99) - (a.gap_pct ?? -99) || a.symbol.localeCompare(b.symbol)
      }
      if (sortKey === 'vol') {
        return (b.auction?.vol_ratio48 ?? 0) - (a.auction?.vol_ratio48 ?? 0) || a.symbol.localeCompare(b.symbol)
      }
      return (rank[a.decision.tier] ?? 3) - (rank[b.decision.tier] ?? 3) || b.decision.score - a.decision.score
    })
  }, [all, tier, sortKey])

  return (
    <Card
      title="竞价决断"
      icon={Crosshair}
      extra={
        <div className="flex flex-wrap items-center gap-2 text-[10px]">
          <span className="text-muted">
            {data.auction_source ? `${data.auction_source === 'lhf' ? '实盘挂单' : '本地采样'} · ${data.as_of}` : '待竞价'}
          </span>
          {data.entries_pool_date && (
            <span
              className="rounded-input border border-border px-1.5 py-0.5 text-muted"
              title="决断池只用这一天的涨停股（板数、板块、龙头也都是这天的），9:25 之前就能知道"
            >
              池 = {data.entries_pool_date} 涨停
            </span>
          )}
          {data.auction_time && (
            <span className="rounded-input border border-accent/40 bg-accent/10 px-1.5 py-0.5 text-accent">
              竞价定格 {data.auction_time}
            </span>
          )}
          {data.frozen_at && (
            <span
              className={cn(
                'rounded-input border px-1.5 py-0.5',
                fenceLabel(data.frozen_at).realtime
                  ? 'border-bull/40 bg-bull/10 text-bull'
                  : 'border-warning/40 bg-warning/10 text-warning',
              )}
              title="结论算出来的时刻：9:25~9:35 之间是盘中实时定格；更晚表示用当日 09:25 快照回算，不是实时拍的"
            >
              {fenceLabel(data.frozen_at).text}
            </span>
          )}
        </div>
      }
    >
      {all.length === 0 ? (
        <EmptyState
          title="还没有可执行标的"
          hint={data.auction_note || '9:15–9:25 竞价采样后自动收敛；没有竞价数据时不做结论'}
        />
      ) : (
        <div className="space-y-2.5">
          <div className="flex flex-wrap items-center gap-1.5 text-[10px]">
            {(
              [
                ['go', `可做 ${counts.go}`],
                ['watch', `观察 ${counts.watch}`],
                ['all', `全部 ${all.length}`],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                onClick={() => setTier(key)}
                className={cn(
                  'rounded-btn border px-2 py-0.5 transition-colors',
                  tier === key
                    ? 'border-accent/50 bg-accent/10 text-accent'
                    : 'border-border text-muted hover:text-foreground',
                )}
              >
                {label}
              </button>
            ))}
            <span className="mx-1 h-3 w-px bg-border" />
            {DECIDE_SORTS.map((s) => (
              <button
                key={s.key}
                type="button"
                onClick={() => setSortKey(s.key)}
                className={cn(
                  'rounded-btn border px-2 py-0.5 transition-colors',
                  sortKey === s.key
                    ? 'border-accent/50 bg-accent/10 text-accent'
                    : 'border-border text-muted hover:text-foreground',
                )}
              >
                {s.label}
              </button>
            ))}
            <span className="ml-auto text-muted">
              形 资 板 位 封 换 同 · 绿=通过 / 灰=不过 / 虚=没数据 · 5 项以上可做、3~4 项观察
            </span>
          </div>

          <div className="overflow-x-auto">
            <table className="w-full min-w-[1040px] border-separate border-spacing-y-1 text-[11px]">
              <thead>
                <tr className="text-[10px] text-muted">
                  <th className="px-2 py-0.5 text-left font-normal">标的（昨板）</th>
                  <th className="px-2 py-0.5 text-left font-normal">板块</th>
                  <th className="px-2 py-0.5 text-right font-normal">竞价 / 量比</th>
                  <th className="px-2 py-0.5 text-left font-normal">七项检查</th>
                  <th className="px-2 py-0.5 text-center font-normal">分数</th>
                  <th className="px-2 py-0.5 text-left font-normal">动作</th>
                  <th className="px-2 py-0.5 text-right font-normal">盘后</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((e) => {
                  const d = e.decision
                  const isOpen = expanded === e.symbol
                  const dim = d.tier === 'no'
                  const tierCls =
                    d.tier === 'go'
                      ? 'text-bull border-bull/40 bg-bull/10'
                      : d.tier === 'watch'
                        ? 'text-warning border-warning/40 bg-warning/10'
                        : 'text-muted border-border'
                  return (
                    <Fragment key={e.symbol}>
                      <tr
                        className={cn('cursor-pointer', dim && 'opacity-70 hover:opacity-100')}
                        onClick={() => setExpanded(isOpen ? null : e.symbol)}
                      >
                        <td className="rounded-l-md border-y border-l border-border bg-elevated/30 px-2 py-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <StockLink symbol={e.symbol} name={e.name} date={data.as_of} plate={e.plate} />
                            <span className="rounded-input bg-secondary/40 px-1 text-[9px] text-secondary-foreground">
                              {e.boards} 板
                            </span>
                            {e.role && <span className="text-[9px] text-muted">{e.role}</span>}
                            {e.is_seal_king && (
                              <span
                                className="rounded-input border border-warning/40 bg-warning/10 px-1 text-[9px] text-warning"
                                title="本板块 T-1 封单额最大（不一定板数最高，所以可能不是龙一）"
                              >
                                封单王
                              </span>
                            )}
                          </div>
                        </td>
                        <td className="border-y border-border bg-elevated/30 px-2 py-1 text-muted">
                          <span title={(e.plates ?? []).join(' / ')}>{e.plate}</span>
                        </td>
                        <td className="whitespace-nowrap border-y border-border bg-elevated/30 px-2 py-1 text-right tabular-nums">
                          <span className={priceColorClass(e.gap_pct ?? 0)}>
                            {e.gap_pct == null ? '—' : `${e.gap_pct > 0 ? '+' : ''}${e.gap_pct.toFixed(2)}%`}
                          </span>
                          <span className="ml-1 text-[9px] text-muted">
                            ×
                            {e.auction?.vol_ratio48 == null
                              ? '—'
                              : e.auction.vol_ratio48.toFixed(2)}
                          </span>
                          {e.prev_seal_yi != null && (
                            <span className="ml-1 text-[9px] text-muted" title="T-1 收盘封单额（东财涨停池 fund）">
                              封 {e.prev_seal_yi.toFixed(2)}亿
                            </span>
                          )}
                        </td>
                        <td className="border-y border-border bg-elevated/30 px-2 py-1">
                          <div className="flex items-center gap-1">
                            {DECIDE_CHECK_ORDER.map((k) => {
                              const c = d.checks.find((x) => x.key === k)
                              if (!c) return null
                              const st = c.status ?? (c.pass ? 'pass' : 'fail')
                              return (
                                <span
                                  key={k}
                                  title={`${c.label}${c.value != null ? `：${String(c.value)}` : ''}\n${c.note}`}
                                  className={cn(
                                    'inline-flex h-4 w-4 items-center justify-center rounded-[4px] border text-[9px] leading-none',
                                    st === 'pass'
                                      ? 'border-bull/50 bg-bull/15 text-bull'
                                      : st === 'unknown'
                                        ? 'border-dashed border-border text-muted'
                                        : 'border-border/70 bg-surface-2/60 text-muted/70',
                                  )}
                                >
                                  {DECIDE_CHECK_SHORT[k] ?? k}
                                </span>
                              )
                            })}
                          </div>
                        </td>
                        <td className="border-y border-border bg-elevated/30 px-2 py-1 text-center">
                          <span className={cn('rounded-input border px-1.5 py-0.5 text-[10px] tabular-nums', tierCls)}>
                            {d.score}
                          </span>
                        </td>
                        <td className="whitespace-nowrap border-y border-border bg-elevated/30 px-2 py-1">
                          {e.action} <span className="text-muted">{e.size}</span>
                        </td>
                        <td className="rounded-r-md border-y border-r border-border bg-elevated/30 px-2 py-1 text-right">
                          {e.outcome ? (
                            <span
                              className={cn(
                                'rounded-input border px-1.5 py-0.5 text-[10px] tabular-nums',
                                e.outcome.limit_up
                                  ? 'border-bull/30 bg-bull/5 text-bull/80'
                                  : 'border-border text-muted',
                              )}
                              title={`当日收盘结果，盘后回填，不参与判断${
                                e.outcome.pool_state === 'zt'
                                  ? `｜封板 ${e.outcome.first_seal ?? ''}`
                                  : e.outcome.pool_state === 'zb'
                                    ? `｜触板 ${e.outcome.first_seal ?? ''}${e.outcome.break_count ? ` 炸${e.outcome.break_count}次` : ''}`
                                    : ''
                              }`}
                            >
                              {e.outcome.limit_up ? '涨停' : pct(e.outcome.change_pct ?? 0)}
                            </span>
                          ) : (
                            <span className="text-[10px] text-muted">—</span>
                          )}
                        </td>
                      </tr>
                      {isOpen && (
                        <tr>
                          <td colSpan={7} className="px-1 pb-1">
                            <div className="rounded-md border border-border/60 bg-surface/60 px-2.5 py-2">
                              <div className="space-y-1 text-[10px]">
                                {d.checks.map((c) => {
                                  const st = c.status ?? (c.pass ? 'pass' : 'fail')
                                  return (
                                    <div key={c.key} className="flex flex-wrap items-baseline gap-x-2">
                                      <span
                                        className={cn(
                                          'w-24 shrink-0',
                                          st === 'pass' ? 'text-bull' : st === 'unknown' ? 'text-muted' : 'text-bear',
                                        )}
                                      >
                                        {st === 'pass' ? '✓' : st === 'unknown' ? '?' : '✗'} {c.label}
                                      </span>
                                      <span className="text-foreground">
                                        {c.value != null ? String(c.value) : '—'}
                                      </span>
                                      <span className="text-muted/80">{c.note}</span>
                                    </div>
                                  )
                                })}
                              </div>
                              {(e.branches ?? []).length > 0 && (
                                <div className="mt-2 grid gap-1 md:grid-cols-3">
                                  {e.branches.map((b) => (
                                    <div
                                      key={b.case}
                                      className="rounded-lg border border-border/60 bg-surface/60 px-2 py-1.5"
                                    >
                                      <div className="text-[10px] text-secondary-foreground">{b.case}</div>
                                      <div className="mt-0.5 text-[10px] text-muted">{b.trigger}</div>
                                      <div className="mt-0.5 text-[10px] text-foreground">
                                        → {b.action} <span className="text-muted">{b.size}</span>
                                      </div>
                                    </div>
                                  ))}
                                </div>
                              )}
                            </div>
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  )
                })}
              </tbody>
            </table>
          </div>

          {data.quality && data.quality.length > 0 && (
            <div className="mt-1 rounded-md border border-border/60 bg-surface-2/40 px-3 py-2">
              <div className="mb-1 text-[11px] text-muted">
                盘后质检 · 用当日涨停池核对 9:25 的判断（只回读，不改上面任何一项）
              </div>
              <div className="flex flex-wrap gap-x-6 gap-y-1 text-xs">
                {data.quality.map((q) => (
                  <span key={q.tier} className="whitespace-nowrap">
                    <b>{({ go: '打板', watch: '观察', no: '放弃' } as Record<string, string>)[q.tier] ?? q.tier}</b>
                    <span className="ml-1 text-muted">{q.count} 只</span>
                    <span className="ml-2 text-bull">
                      封板 {q.sealed}/{q.count}（{q.sealed_rate}%）
                    </span>
                    {q.avg_close_pct !== null && (
                      <span className={`ml-2 ${priceColorClass(q.avg_close_pct)}`}>均收 {pct(q.avg_close_pct)}</span>
                    )}
                    {q.avg_first_seal && <span className="ml-2 text-muted">中位首封 {q.avg_first_seal}</span>}
                    {q.broken > 0 && <span className="ml-2 text-warning">炸板 {q.broken}</span>}
                  </span>
                ))}
              </div>
            </div>
          )}

          <p className="text-[10px] leading-relaxed text-muted">
            <b>标签口径</b>：<b>龙一/龙二</b> = 同板块里 T-1 板数最高（并列再比首封时间、再比封单额）的前两只，
            所以 1 板封单再大也进不去；<b>封单王</b> = 同板块 T-1 封单额最大的一只，代表「这个位置砸不下去」的卡位票，
            不是龙头——通常等换手和回封确认再上。板块标签只留主板块 + 1 个副板块，因为跟风盘经常走副线。
          </p>
          <p className="text-[10px] leading-relaxed text-muted">
            口径：池子只有 <b>{data.entries_pool_date ?? '昨日'}</b> 的涨停股，板数、板块强弱、龙一龙二都取那天的收盘数据，
            9:25 之前就已确定；七项检查里「形 资 板 位」看今日竞价与昨日结构，<b>封</b>（昨封得早否）、<b>换</b>（昨换手 3~25%）、
            <b>同</b>（竞价涨幅是否强于同板块中位）也都是开盘前就有的数。点任意一行展开每项的判定依据和三种开盘走法。
            括号里的<b>盘后</b>标记是当天收盘结果，只用来对照，不参与判断。
          </p>
        </div>
      )}
    </Card>
  )
}

const playbookTone = (fit: number) => (fit >= 70 ? '#F04438' : fit >= 50 ? '#3B82F6' : '#71717A')

/** 思路卡：一个打法 + 适配度 + 今天为什么适配，点一下把剧本筛成这条思路的票 */
function PlaybookCard({
  pb,
  active,
  onClick,
}: {
  pb: LongtouPlanPlaybook
  active: boolean
  onClick: () => void
}) {
  const tone = playbookTone(pb.fit)
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        'flex flex-col gap-1 rounded-md border px-3 py-2 text-left transition-colors',
        active
          ? 'border-accent/60 bg-accent/10'
          : 'border-border bg-surface-2/30 hover:border-border/80 hover:bg-elevated/30',
      )}
    >
      <span className="flex items-center justify-between gap-2">
        <span className={cn('text-[12px] font-medium', active ? 'text-foreground' : 'text-secondary')}>
          {pb.label}
        </span>
        <span className="flex items-baseline gap-0.5">
          <span className="text-[16px] font-bold leading-none tabular-nums" style={{ color: tone }}>
            {pb.fit}
          </span>
          <span className="text-[9px] text-muted">适配</span>
        </span>
      </span>
      <span className="h-1 w-full overflow-hidden rounded-full bg-border/60">
        <span className="block h-full rounded-full" style={{ width: `${pb.fit}%`, backgroundColor: tone }} />
      </span>
      <span className="text-[10px] leading-snug text-muted">{pb.desc}</span>
      <span className="text-[10px] leading-snug text-muted/80">
        今日：{pb.why}
        {pb.count > 0 && <span className="ml-1 text-secondary">· {pb.count} 只</span>}
      </span>
    </button>
  )
}

function PlanPanel({ data }: { data: LongtouPlan }) {
  const playbooks = data.playbooks ?? []
  const [pb, setPb] = useState<string>('all')
  const [expand, setExpand] = useState(false)
  useEffect(() => {
    setPb(data.recommended_playbook ?? 'all')
    setExpand(false)
  }, [data.as_of, data.recommended_playbook])

  const activePb = playbooks.find((p) => p.key === pb) ?? null
  const rows = useMemo(() => {
    if (!activePb) return data.script
    const allowed = new Set(activePb.stocks)
    return data.script.filter((s) => allowed.has(s.symbol))
  }, [data.script, activePb])
  const LIMIT = 10
  const shown = expand ? rows : rows.slice(0, LIMIT)
  const hidden = rows.length - shown.length

  return (
    <div className="space-y-3">
      <PlanDecisionCard data={data} />
      <PlanReviewCard />
      <Card
        title="主线抱团"
        icon={Flame}
        extra={
          <span className="text-[10px] text-muted">
            {data.mainline_source === 'kpl' ? '开盘啦板块榜' : '同花顺概念聚类'} · 全市场成交{' '}
            {data.market_amount_yi.toFixed(0)} 亿 · 涨停 {data.total_limit_up} 家
          </span>
        }
      >
        {data.mainlines.length === 0 ? (
          <EmptyState title="今天没有明显主线" hint="涨停不足 2 家的板块不进榜" />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-[11px]">
              <thead>
                <tr className="text-left text-[10px] text-muted">
                  <th className="py-1 font-normal">板块</th>
                  <th className="py-1 text-right font-normal">热度</th>
                  <th className="py-1 text-right font-normal">涨停</th>
                  <th className="py-1 text-right font-normal">最高板</th>
                  <th className="py-1 text-right font-normal">成交占比</th>
                  <th className="py-1 text-right font-normal">连板</th>
                  <th className="py-1 text-right font-normal">涨幅</th>
                  <th className="py-1 text-right font-normal">主力净额</th>
                  <th className="py-1 text-right font-normal">昨→今</th>
                  <th className="py-1 pl-2 font-normal">龙头</th>
                </tr>
              </thead>
              <tbody>
                {data.mainlines.map((m) => (
                  <tr key={m.plate} className="border-t border-border/40">
                    <td className="py-1.5 text-foreground">
                      {m.plate}
                      {m.alias && m.alias.length > 0 && (
                        <div className="text-[9px] text-muted" title={m.alias.join(' / ')}>
                          {m.alias.slice(0, 4).join(' · ')}
                        </div>
                      )}
                    </td>
                    <td className="py-1.5 text-right tabular-nums text-accent">
                      {m.strength != null ? Math.round(m.strength) : m.score.toFixed(1)}
                    </td>
                    <td className="py-1.5 text-right tabular-nums text-secondary">{m.limit_up}</td>
                    <td className="py-1.5 text-right tabular-nums text-bull">{m.max_boards}</td>
                    <td className="py-1.5 text-right tabular-nums text-secondary">
                      {m.amount_share.toFixed(1)}%
                    </td>
                    <td className="py-1.5 text-right tabular-nums text-secondary">
                      {(m.n2 ?? 0) || '—'}
                    </td>
                    <td
                      className={cn(
                        'py-1.5 text-right tabular-nums',
                        (m.chg ?? 0) > 0 ? 'text-bull' : (m.chg ?? 0) < 0 ? 'text-bear' : 'text-muted',
                      )}
                    >
                      {m.chg != null ? `${m.chg > 0 ? '+' : ''}${m.chg.toFixed(2)}%` : '—'}
                    </td>
                    <td
                      className={cn(
                        'py-1.5 text-right tabular-nums',
                        (m.mainflow_yi ?? 0) > 0
                          ? 'text-bull'
                          : (m.mainflow_yi ?? 0) < 0
                            ? 'text-bear'
                            : 'text-muted',
                      )}
                    >
                      {m.mainflow_yi != null ? `${m.mainflow_yi > 0 ? '+' : ''}${m.mainflow_yi.toFixed(1)} 亿` : '—'}
                    </td>
                    <td
                      className={cn(
                        'py-1.5 text-right tabular-nums',
                        m.delta > 0 ? 'text-bull' : m.delta < 0 ? 'text-bear' : 'text-muted',
                      )}
                    >
                      {m.delta > 0 ? `+${m.delta}` : m.delta}
                    </td>
                    <td className="py-1.5 pl-2">
                      <span className="flex flex-wrap gap-1">
                        {m.leaders.map((c) => (
                          <span
                            key={c.symbol}
                            className="inline-flex items-center gap-1 rounded bg-elevated/60 px-1 text-[10px] text-secondary"
                          >
                            <StockLink symbol={c.symbol} name={c.name} />
                            <span className="tabular-nums text-muted">{c.boards}</span>
                          </span>
                        ))}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <p className="mt-2 text-[10px] leading-relaxed text-muted">
          热度 = 开盘啦板块强度（取不到时用 涨停家数 40 + 最高板 20 + 连板家数 20 + 成交占比 10 + 昨→今家数变化 10 折算）。
        </p>
      </Card>

      <Card
        title="次日剧本"
        icon={Gauge}
        extra={
          <span className="text-[10px] text-muted">
            {data.as_of} 收盘复盘 → 次日开盘 ·{' '}
            {activePb ? (
              <>
                <span className="text-secondary">{activePb.label}</span> {rows.length} 只
              </>
            ) : (
              <>全部 {rows.length} 只</>
            )}
          </span>
        }
      >
        {data.script.length === 0 ? (
          <EmptyState title="主线里今天没有可写的票" hint="剧本只写主线内的涨停票与 3 板以上的高位票" />
        ) : (
          <div className="space-y-3">
            {playbooks.length > 0 && (
              <div className="space-y-1.5">
                <div className="flex items-center gap-2">
                  <span className="text-[11px] font-medium text-secondary">今天做哪种钱</span>
                  <span className="text-[10px] text-muted">
                    选一条思路，剧本只留这条思路的票（适配度按涨停家数 / 最高板 / 炸板率算，不是历史胜率）
                  </span>
                  <button
                    type="button"
                    onClick={() => {
                      setPb('all')
                      setExpand(false)
                    }}
                    className={cn(
                      'ml-auto rounded-btn border px-2 py-0.5 text-[10px] transition-colors',
                      pb === 'all'
                        ? 'border-accent/60 bg-accent/10 text-foreground'
                        : 'border-border text-muted hover:text-secondary',
                    )}
                  >
                    全部剧本 {data.script.length}
                  </button>
                </div>
                <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
                  {playbooks.map((p) => (
                    <PlaybookCard
                      key={p.key}
                      pb={p}
                      active={p.key === pb}
                      onClick={() => {
                        setPb(p.key)
                        setExpand(false)
                      }}
                    />
                  ))}
                </div>
              </div>
            )}

            <div className="flex flex-wrap items-center gap-2 text-[10px] text-muted">
              <span>
                竞价形态：一字 ≥ 涨停-{data.thresholds.yizi_tol}% · 高开 ≥{data.thresholds.gap_high}% · 温开 0~
                {data.thresholds.gap_high}% · 低开 0~{data.thresholds.gap_low}% · 深水 &lt;{data.thresholds.gap_low}%
              </span>
              <span>位置：低位 = 1-2 板 · 中位 = 3-4 板 · 高位 ≥{data.thresholds.bands.high} 板</span>
            </div>

            {rows.length === 0 ? (
              <div className="rounded-md border border-border/60 bg-surface-2/30 px-3 py-6 text-center">
                <p className="text-[12px] text-foreground">这条思路今天没有要做的票</p>
                <p className="mt-1 text-[10px] text-muted">
                  「空仓等破局」本身就是一条思路：竞价不确认、板块没共振的时候，不做比做错好。
                </p>
              </div>
            ) : (
              <>
                <div className="overflow-x-auto">
                  <table className="w-full text-[11px]">
                    <thead>
                      <tr className="text-left text-[10px] text-muted">
                        <th className="py-1 font-normal">标的</th>
                        <th className="py-1 font-normal">一字</th>
                        <th className="py-1 font-normal">高开 &gt;5%</th>
                        <th className="py-1 font-normal">温开 0~5%</th>
                        <th className="py-1 font-normal">低开 0~-3%</th>
                        <th className="py-1 font-normal">深水 &lt;-3%</th>
                      </tr>
                    </thead>
                    <tbody>
                      {shown.map((s) => (
                        <PlanScriptRow key={s.symbol} stock={s} asOf={data.as_of} />
                      ))}
                    </tbody>
                  </table>
                </div>
                {hidden > 0 && (
                  <button
                    type="button"
                    onClick={() => setExpand(true)}
                    className="w-full rounded-btn border border-border py-1 text-[10px] text-muted transition-colors hover:border-border/80 hover:text-secondary"
                  >
                    还有 {hidden} 只，展开全部
                  </button>
                )}
                {expand && rows.length > LIMIT && (
                  <button
                    type="button"
                    onClick={() => setExpand(false)}
                    className="w-full rounded-btn border border-border py-1 text-[10px] text-muted transition-colors hover:border-border/80 hover:text-secondary"
                  >
                    收起
                  </button>
                )}
              </>
            )}

            <p className="text-[10px] leading-relaxed text-muted">
              每格 = 动作 + 仓位；鼠标悬停看触发价与证伪价。剧本只是"开盘前想清楚"，真正拍板在 9:25 竞价结束后——
              去「竞价选股」用同一批票核对竞价涨幅、量比、竞价额占比，和这里的格子对不上就别做。
            </p>
          </div>
        )}
      </Card>
    </div>
  )
}

function MoneyPanel({ asOf }: { asOf: string }) {
  return (
    <div className="space-y-3">
      <div className="rounded-card border border-border bg-surface p-3">
        <div className="mb-2 flex flex-wrap items-center gap-2">
          <Waves className="h-3.5 w-3.5 text-accent" />
          <span className="text-[12px] font-medium text-foreground">竞价分钟资金</span>
          <span className="text-[10px] text-muted">
            09:15 → 09:25 每分钟买一/卖一挂单资金，最新分钟在最左；点股票名看日 K，点「终端」直接切到本机行情软件
          </span>
        </div>
        <AuctionFlowTable target={{ symbol: '', name: '' }} asOf={asOf} />
      </div>
      <p className="text-[10px] leading-relaxed text-muted">
        买一 = 未匹配量堆在买方的金额（抢筹意愿），卖一 = 堆在卖方的金额（抛压）；买一逐分钟增量标红、缩量标绿。
        这张表与「竞价选股」里的擒龙/抢筹/青夜是同一份竞价数据的不同切面：那边选「谁会涨停」，这里看「谁在挂单」。
      </p>
    </div>
  )
}

type Tab = 'plan' | 'cycle' | 'ladder' | 'premium' | 'f2s' | 'auction' | 'money' | 'relay' | 'sector' | 'extras' | 'summary'

const TABS: { key: Tab; label: string }[] = [
  { key: 'plan', label: '思考台' },
  { key: 'cycle', label: '情绪周期' },
  { key: 'ladder', label: '连板梯队' },
  { key: 'premium', label: '涨停溢价' },
  { key: 'f2s', label: '低位首板' },
  { key: 'summary', label: '总结池' },
  { key: 'auction', label: '竞价选股' },
  { key: 'money', label: '分时资金' },
  { key: 'relay', label: '断板接力' },
  { key: 'sector', label: '板块轮动' },
  { key: 'extras', label: '龙虎榜 · 异动' },
]

// ── 竞价分时弹窗（09:15–09:25 逐点撮合价 + 匹配/未匹配量） ──────────────────
/** 竞价撮合分时（ECharts）：价格线 + 均价线 + 撮合增量柱 */
function AuctionCurveChart({ target, asOf }: { target: { symbol: string; name: string }; asOf: string }) {
  const q = useQuery({
    queryKey: QK.longtouAuctionCurve(target.symbol, asOf || undefined),
    queryFn: () => api.longtouAuctionCurve(target.symbol, asOf || undefined),
    staleTime: 60_000,
  })
  const box = useRef<HTMLDivElement | null>(null)
  const data: LongtouAuctionCurve | undefined = q.data
  const pts = useMemo(() => (data?.points ?? []).filter((p) => p.price !== null), [data])

  useEffect(() => {
    const el = box.current
    if (!el || pts.length === 0) return
    const prevClose = data?.prev_close ?? null
    const base = prevClose ?? (pts[0].price as number)

    const times: string[] = []
    const priceData: number[] = []
    const avgData: (number | null)[] = []
    const volData: { value: number; itemStyle: { color: string } }[] = []
    let cumAmt = 0
    let cumQty = 0
    let prevMatched = 0
    let prevPrice: number | null = null
    pts.forEach((p) => {
      const price = p.price as number
      const matched = p.matched ?? 0
      const delta = Math.max(0, matched - prevMatched)
      prevMatched = matched
      cumQty += delta
      cumAmt += price * delta
      times.push(p.time)
      priceData.push(price)
      avgData.push(cumQty > 0 ? Number((cumAmt / cumQty).toFixed(3)) : null)
      const tone =
        prevPrice === null ? (price >= base ? UP : DOWN) : price > prevPrice ? UP : price < prevPrice ? DOWN : NEUTRAL
      volData.push({ value: delta, itemStyle: { color: tone } })
      prevPrice = price
    })

    const last = priceData[priceData.length - 1]
    const main = last >= base ? UP : DOWN
    const chart = echarts.init(el, undefined, { renderer: 'canvas' })
    const grid = { left: 52, right: 56, top: 14, bottom: 20 }
    chart.setOption({
      animation: false,
      backgroundColor: 'transparent',
      grid: [
        { ...grid, height: '62%' },
        { ...grid, top: '76%', height: '16%' },
      ],
      axisPointer: { link: [{ xAxisIndex: 'all' }], label: { backgroundColor: '#3f3f46' } },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'cross', crossStyle: { color: '#71717a' }, lineStyle: { color: '#71717a', type: 'dashed' } },
        backgroundColor: 'rgba(24,24,27,0.95)',
        borderColor: '#3f3f46',
        textStyle: { color: '#e4e4e7', fontSize: 11 },
        formatter: (params: unknown) => {
          const arr = params as { dataIndex: number }[]
          const i = arr?.[0]?.dataIndex ?? 0
          const p = pts[i]
          const price = p.price as number
          const gap = prevClose ? ((price - prevClose) / prevClose) * 100 : null
          const side = p.udir > 0 ? '买盘积压' : p.udir < 0 ? '卖盘积压' : '撮平'
          return [
            `<div style="font-size:11px;color:#a1a1aa">${p.time}</div>`,
            `<div style="margin-top:2px">撮合价 <b>${price.toFixed(2)}</b>${gap === null ? '' : `（<span style="color:${gap >= 0 ? UP : DOWN}">${gap >= 0 ? '+' : ''}${gap.toFixed(2)}%</span>）`}</div>`,
            `<div>均价 ${avgData[i] === null ? '—' : (avgData[i] as number).toFixed(2)}</div>`,
            `<div>撮合增量 <b>${fmtHand(volData[i]?.value ?? 0)}</b> · 累计 ${fmtHand(p.matched ?? 0)}</div>`,
            `<div>未匹配 ${fmtHand(p.unmatched ?? 0)}（${side}）</div>`,
          ].join('')
        },
      },
      xAxis: [
        {
          type: 'category',
          data: times,
          gridIndex: 0,
          boundaryGap: false,
          axisLine: { lineStyle: { color: '#3f3f46' } },
          axisTick: { show: false },
          axisLabel: {
            color: '#a1a1aa',
            fontSize: 10,
            interval: (i: number) => {
              const t = times[i] ?? ''
              return t.startsWith('09:15') || t.startsWith('09:20') || t.startsWith('09:25')
            },
          },
          splitLine: { show: false },
        },
        {
          type: 'category',
          data: times,
          gridIndex: 1,
          boundaryGap: false,
          axisLine: { lineStyle: { color: '#3f3f46' } },
          axisTick: { show: false },
          axisLabel: { show: false },
          splitLine: { show: false },
        },
      ],
      yAxis: [
        {
          type: 'value',
          gridIndex: 0,
          scale: true,
          splitNumber: 4,
          axisLine: { show: false },
          axisTick: { show: false },
          axisLabel: { color: '#a1a1aa', fontSize: 10, formatter: (v: number) => v.toFixed(2) },
          splitLine: { lineStyle: { color: '#27272a', type: 'dashed' } },
        },
        {
          type: 'value',
          gridIndex: 0,
          scale: true,
          splitNumber: 4,
          position: 'right',
          axisLine: { show: false },
          axisTick: { show: false },
          axisLabel: {
            color: '#a1a1aa',
            fontSize: 10,
            formatter: (v: number) => `${prevClose ? (((v - prevClose) / prevClose) * 100).toFixed(2) : '—'}%`,
          },
          splitLine: { show: false },
        },
        {
          type: 'value',
          gridIndex: 1,
          axisLine: { show: false },
          axisTick: { show: false },
          axisLabel: { color: '#71717a', fontSize: 9, formatter: (v: number) => fmtHand(v) },
          splitLine: { show: false },
        },
      ],
      series: [
        {
          name: '撮合价',
          type: 'line',
          data: priceData,
          xAxisIndex: 0,
          yAxisIndex: 0,
          showSymbol: false,
          smooth: false,
          lineStyle: { width: 1.6, color: main },
          areaStyle: {
            color: {
              type: 'linear',
              x: 0,
              y: 0,
              x2: 0,
              y2: 1,
              colorStops: [
                { offset: 0, color: main === UP ? 'rgba(240,68,56,0.28)' : 'rgba(18,183,106,0.28)' },
                { offset: 1, color: 'rgba(0,0,0,0)' },
              ],
            },
          },
          markLine: prevClose
            ? {
                silent: true,
                symbol: 'none',
                label: { show: false },
                lineStyle: { color: '#71717a', type: 'dashed', width: 1 },
                data: [{ yAxis: prevClose }],
              }
            : undefined,
        },
        {
          name: '均价',
          type: 'line',
          data: avgData,
          xAxisIndex: 0,
          yAxisIndex: 0,
          showSymbol: false,
          smooth: false,
          lineStyle: { width: 1, color: '#F59E0B' },
        },
        {
          name: '撮合增量',
          type: 'bar',
          data: volData,
          xAxisIndex: 1,
          yAxisIndex: 2,
          barMaxWidth: 4,
        },
      ],
    })

    const onResize = () => chart.resize()
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
      chart.dispose()
    }
  }, [pts, data?.prev_close])

  if (q.isLoading) {
    return (
      <div className="flex items-center justify-center gap-2 py-14 text-[12px] text-muted">
        <Loader2 className="h-4 w-4 animate-spin" /> 正在读取竞价逐点数据…
      </div>
    )
  }
  if (q.isError) {
    return <ErrorState title="竞价分时加载失败" hint={(q.error as Error)?.message} onRetry={() => void q.refetch()} />
  }
  if (data && !data.available) return <EmptyState title="这只票当天没有竞价采样" hint={data.reason} />
  if (pts.length === 0) return <EmptyState title="有采样但没有可用撮合价" hint="竞价点里 price 为空" />

  const flow = data?.flow
  return (
    <>
      <div className="mb-1 flex flex-wrap items-center justify-between gap-2 text-[10px] text-muted tabular-nums">
        <span className="flex items-center gap-3">
          <span className="inline-flex items-center gap-1"><i className="h-0.5 w-4 bg-[#F04438]" />撮合价</span>
          <span className="inline-flex items-center gap-1"><i className="h-0.5 w-4 bg-[#F59E0B]" />均价</span>
          <span className="inline-flex items-center gap-1"><i className="h-2 w-2 rounded-[1px] bg-[#F04438]" />抬价量</span>
          <span className="inline-flex items-center gap-1"><i className="h-2 w-2 rounded-[1px] bg-[#12B76A]" />压价量</span>
        </span>
        <span>虚线=昨收</span>
      </div>
      <div ref={box} className="h-[300px] w-full" />
      <div className="mt-2 grid grid-cols-2 gap-x-4 gap-y-1 text-[10px] text-muted tabular-nums sm:grid-cols-4">
        <span>买盘积压峰值 <b className="text-bull">{fmtHand(flow?.buy_peak)}</b></span>
        <span>卖盘积压峰值 <b className="text-bear">{fmtHand(flow?.sell_peak)}</b></span>
        <span>买盘主导 {n(flow?.buy_ticks, 0)} 点 / 卖盘主导 {n(flow?.sell_ticks, 0)} 点</span>
        <span>
          末点方向{' '}
          <b className={cn(flow?.last_dir && flow.last_dir > 0 ? 'text-bull' : flow?.last_dir && flow.last_dir < 0 ? 'text-bear' : 'text-muted')}>
            {flow?.last_dir && flow.last_dir > 0 ? '买方剩余' : flow?.last_dir && flow.last_dir < 0 ? '卖方剩余' : '撮平'}
          </b>
        </span>
      </div>
    </>
  )
}

/** 元 → 万/亿 */
function fmtMoney(v: number | null | undefined, digits = 0): string {
  if (v == null || !Number.isFinite(v)) return '—'
  const abs = Math.abs(v)
  if (abs >= 1e8) return `${(v / 1e8).toFixed(2)}亿`
  if (abs >= 1e4) return `${(v / 1e4).toFixed(digits)}万`
  return v.toFixed(0)
}

/** 竞价分钟资金：09:15→09:25 每分钟 买1/卖1（对齐原工具「竞价分钟资金」） */
function AuctionFlowTable({ target, asOf }: { target: { symbol: string; name: string }; asOf: string }) {
  const [onlyFunded, setOnlyFunded] = useState(true)
  const minBuyWan = onlyFunded ? 500 : 0
  const q = useQuery({
    queryKey: QK.longtouAuctionFlow(asOf || undefined, minBuyWan),
    queryFn: () => api.longtouAuctionFlow(asOf || undefined, { minBuyWan }),
    staleTime: 60_000,
  })
  void target
  const data = q.data
  const asc = data?.times ?? []
  const times = asc.slice().reverse()
  const maxDelta = useMemo(() => {
    let m = 0
    for (const r of data?.rows ?? []) {
      for (let i = 1; i < r.buys.length; i += 1) {
        const a = r.buys[i]
        const b = r.buys[i - 1]
        if (a != null && b != null) m = Math.max(m, Math.abs(a - b))
      }
    }
    return m
  }, [data])

  if (q.isLoading) {
    return (
      <div className="flex items-center justify-center gap-2 py-14 text-[12px] text-muted">
        <Loader2 className="h-4 w-4 animate-spin" /> 正在汇总 09:15–09:25 分钟资金…
      </div>
    )
  }
  if (q.isError) {
    return <ErrorState title="竞价分钟资金加载失败" hint={(q.error as Error)?.message} onRetry={() => void q.refetch()} />
  }
  if (!data) return null
  if (!data.available) return <EmptyState title="这天没有竞价采样" hint={data.reason} />

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2 text-[10px] text-muted tabular-nums">
        <span className="flex flex-wrap items-center gap-3">
          <span
            className={cn(
              'rounded border px-1.5 py-0.5 text-[9px]',
              data.source === 'lhf'
                ? 'border-accent/40 bg-accent/10 text-foreground'
                : 'border-border bg-elevated/60 text-muted',
            )}
            title={
              data.source === 'lhf'
                ? '与原工具「竞价分钟资金」同一上游（lhfupan），全市场每分钟买一/卖一挂单额'
                : '本地 09:15–09:25 采样，买一 = 未匹配量 × 竞价价'
            }
          >
            {data.source === 'lhf' ? '上游 lhfupan · 实盘挂单' : '本地采样'}
          </span>
          <span>9:25 最后一分钟：买一合计 <b className="text-bull">{fmtMoney(data.stats.buy_total)}</b> · 卖一合计 <b className="text-bear">{fmtMoney(data.stats.sell_total)}</b> · 净额 <b className={data.stats.net_total >= 0 ? 'text-bull' : 'text-bear'}>{fmtMoney(data.stats.net_total)}</b></span>
          {data.stats.matched_count != null && (
            <span>候选 {data.stats.matched_count} 只（含未达门槛）</span>
          )}
        </span>
        <label className="flex cursor-pointer items-center gap-1.5">
          <input
            type="checkbox"
            checked={onlyFunded}
            onChange={(e) => setOnlyFunded(e.target.checked)}
            className="h-3 w-3 accent-[hsl(var(--accent))]"
          />
          仅看有资金（买一 ≥ 500 万）
        </label>
      </div>
      {data.rows.length === 0 ? (
        <EmptyState
          title="没有达到资金门槛的票"
          hint="取消「仅看有资金」可以看到全部有竞价采样的标的"
        />
      ) : (
        <div className="max-h-[52vh] overflow-auto rounded-card border border-border">
          <table className="w-full border-collapse text-[11px] tabular-nums">
            <thead className="sticky top-0 z-20">
              <tr className="bg-elevated/95 text-[10px] text-muted backdrop-blur">
                <th className="sticky left-0 z-30 bg-elevated/95 px-2 py-1 text-left font-normal">标的</th>
                <th className="px-2 py-1 text-right font-normal">涨幅</th>
                <th className="px-2 py-1 text-left font-normal">板块</th>
                {times.map((t) => (
                  <th key={t} colSpan={3} className="border-l border-border px-2 py-1 text-center font-normal">
                    {t}
                  </th>
                ))}
                <th className="border-l border-border px-2 py-1 text-right font-normal">净额</th>
              </tr>
              <tr className="bg-elevated/80 text-[9px] text-muted">
                <th className="sticky left-0 z-30 bg-elevated/80" />
                <th />
                <th />
                {times.map((t) => (
                  <Fragment key={t}>
                    <th className="border-l border-border px-1 py-0.5 text-right font-normal">涨幅</th>
                    <th className="px-1 py-0.5 text-right font-normal">买1</th>
                    <th className="px-1 py-0.5 text-right font-normal">卖1</th>
                  </Fragment>
                ))}
                <th className="border-l border-border px-1 py-0.5 text-right font-normal">9:25</th>
              </tr>
            </thead>
            <tbody>
              {data.rows.map((r) => (
                <tr key={r.symbol} className="border-t border-border/60 hover:bg-elevated/40">
                  <td className="sticky left-0 z-10 bg-surface/95 px-2 py-1 whitespace-nowrap">
                    <div className="flex items-center gap-1.5">
                      <StockLink
                        symbol={r.symbol}
                        name={r.name}
                        plate={r.plate}
                        date={data.as_of}
                        className="text-foreground"
                      />
                      <span className="text-[10px] text-muted">{r.symbol}</span>
                      <ExternalButton symbol={r.symbol} />
                    </div>
                  </td>
                  <td className={cn('px-2 py-1 text-right', priceColorClass(r.chg ?? 0))}>{pct(r.chg)}</td>
                  <td className="px-2 py-1 text-[10px] text-muted">{r.plate ?? '—'}</td>
                  {times.map((t, j) => {
                    const i = asc.length - 1 - j
                    const prevBuy = i > 0 ? r.buys[i - 1] : null
                    const buy = r.buys[i]
                    const delta = buy != null && prevBuy != null ? buy - prevBuy : null
                    const ratio = delta == null || maxDelta <= 0 ? 0 : Math.min(1, Math.abs(delta) / maxDelta)
                    const tint =
                      delta == null || delta === 0
                        ? undefined
                        : {
                            backgroundColor:
                              delta > 0
                                ? `rgba(240,68,56,${(0.1 + 0.42 * ratio).toFixed(2)})`
                                : `rgba(18,183,106,${(0.1 + 0.42 * ratio).toFixed(2)})`,
                          }
                    const deltaText = delta == null ? '' : `${delta > 0 ? '+' : ''}${fmtMoney(delta)}`
                    return (
                      <Fragment key={`${r.symbol}-${t}`}>
                        <td className={cn('border-l border-border/60 px-1 py-1 text-right', priceColorClass(r.chgs[i] ?? 0))}>
                          {pct(r.chgs[i])}
                        </td>
                        <td
                          style={tint}
                          className="border-l border-border/60 px-1 py-1 text-right tabular-nums"
                          title={
                            buy == null
                              ? '这一分钟没有挂单快照'
                              : `买1 ${fmtMoney(buy)}${delta == null ? '' : ` · 较上一分钟 ${deltaText}${delta > 0 ? '（增量）' : delta < 0 ? '（缩量）' : '（持平）'}`}`
                          }
                        >
                          <span className="font-medium">{fmtMoney(buy)}</span>
                          {delta != null && delta !== 0 && (
                            <span className={cn('ml-0.5 text-[9px]', delta > 0 ? 'text-bull' : 'text-bear')}>
                              {delta > 0 ? '▲' : '▼'}
                            </span>
                          )}
                        </td>
                        <td className="px-1 py-1 text-right text-muted">{fmtMoney(r.sells[i])}</td>
                      </Fragment>
                    )
                  })}
                  <td className={cn('border-l border-border/60 px-2 py-1 text-right font-medium', (r.net_last ?? 0) >= 0 ? 'text-bull' : 'text-bear')}>
                    {fmtMoney(r.net_last)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="text-[10px] leading-relaxed text-muted">
        {data.source === 'lhf'
          ? '买1/卖1 直接取上游每分钟的挂单金额（亿元），买1 相对前一分钟增量标红、缩量标绿（原工具口径）。'
          : '买1 = 未匹配量 × 竞价价（堆在买方时），卖1 同理；买1 与前一分钟相比增量标红、缩量标绿（原工具口径）。'}
        分钟轴最新在最左；某分钟没有新快照时沿用上一分钟的挂单状态（挂单量是存量）。
        买1 底色按「相对上一分钟」的增减深度着色：<span className="text-bull">红底越深 = 这一分钟挂单增得越多</span>，
        <span className="text-bear">绿底越深 = 撤得越狠</span>，▲▼ 是方向；深浅按全表最大变化归一，所以可以横向比强弱。
      </p>
    </div>
  )
}

function AuctionCurveModal({
  target,
  asOf,
  onClose,
}: {
  target: { symbol: string; name: string } | null
  asOf: string
  onClose: () => void
}) {
  const [tab, setTab] = useState<'flow' | 'curve'>('flow')
  if (!target) return null
  return (
    <div
      className="fixed inset-0 z-[70] flex items-center justify-center bg-[#050507]/85 p-4 backdrop-blur-[2px]"
      onMouseDown={(e) => { if (e.target === e.currentTarget) onClose() }}
    >
      <div className={cn('w-full overflow-hidden rounded-dialog border border-border bg-surface shadow-2xl', tab === 'flow' ? 'max-w-[1180px]' : 'max-w-[820px]')}>
        <div className="flex items-center justify-between gap-3 border-b border-border px-4 py-2.5">
          <div className="min-w-0">
            <div className="flex items-baseline gap-2">
              <span className="truncate text-[13px] font-semibold text-foreground">{target.name || target.symbol}</span>
              <span className="text-[11px] text-muted tabular-nums">{target.symbol}</span>
            </div>
            <div className="mt-0.5 text-[10px] text-muted tabular-nums">竞价日 {asOf || '最新'}</div>
          </div>
          <div className="flex items-center gap-2">
            <div className="flex items-center gap-1 rounded-btn border border-border p-0.5">
              {([
                ['flow', '分钟资金'],
                ['curve', '撮合分时'],
              ] as const).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  onClick={() => setTab(key)}
                  className={cn(
                    'rounded-[4px] px-2 py-1 text-[11px] transition-colors',
                    tab === key ? 'bg-elevated text-foreground' : 'text-muted hover:text-foreground',
                  )}
                >
                  {label}
                </button>
              ))}
            </div>
            <button
              type="button"
              onClick={onClose}
              className="rounded-btn border border-border px-2 py-1 text-[11px] text-muted hover:text-foreground"
            >
              关闭
            </button>
          </div>
        </div>
        <div className="p-4">
          {tab === 'flow' ? (
            <AuctionFlowTable target={target} asOf={asOf} />
          ) : (
            <AuctionCurveChart target={target} asOf={asOf} />
          )}
        </div>
      </div>
    </div>
  )
}


function LongtouWarfare() {
  const [tab, setTab] = useState<Tab>('plan')
  const [asOf, setAsOf] = useState<string>('')
  const [cycleDays, setCycleDays] = useState(30)
  const [kStock, setKStock] = useState<KModalStock | null>(null)
  const [curveStock, setCurveStock] = useState<{ symbol: string; name: string } | null>(null)
  const qc = useQueryClient()

  const datesQ = useQuery({ queryKey: QK.longtouDates, queryFn: () => api.longtouDates() })
  const dateList = useMemo(
    () => (datesQ.data?.items ?? []).slice().sort().reverse(),
    [datesQ.data],
  )
  const latest = dateList[0] ?? ''
  const effective = asOf || latest

  const overviewQ = useQuery({
    queryKey: QK.longtouOverview(asOf || undefined),
    queryFn: () => api.longtouOverview(asOf || undefined),
    enabled: asOf !== '' || !datesQ.isLoading,
  })
  const ladderQ = useQuery({
    queryKey: QK.longtouLadder(asOf || undefined),
    queryFn: () => api.longtouLadder(asOf || undefined),
    enabled: tab === 'ladder',
  })
  const f2sQ = useQuery({
    queryKey: QK.longtouFirstToSecond(asOf || undefined),
    queryFn: () => api.longtouFirstToSecond(asOf || undefined),
    enabled: tab === 'f2s',
  })
  const summaryQ = useQuery({
    queryKey: QK.longtouSummary(asOf || undefined),
    queryFn: () => api.longtouSummary(asOf || undefined, 30),
    enabled: tab === 'summary',
  })
  const relayQ = useQuery({
    queryKey: QK.longtouRelay(asOf || undefined),
    queryFn: () => api.longtouRelay(asOf || undefined),
    enabled: tab === 'relay',
  })
  const cycleQ = useQuery({
    queryKey: QK.longtouCycle(asOf || undefined, cycleDays),
    queryFn: () => api.longtouCycle(asOf || undefined, cycleDays),
    enabled: tab === 'cycle',
  })
  const premiumQ = useQuery({
    queryKey: QK.longtouPremium(asOf || undefined),
    queryFn: () => api.longtouPremium(asOf || undefined),
    enabled: tab === 'premium',
  })
  const planQ = useQuery({
    queryKey: QK.longtouPlan(asOf || undefined),
    queryFn: () => api.longtouPlan(asOf || undefined),
    enabled: tab === 'plan',
  })

  const busy =
    overviewQ.isFetching || ladderQ.isFetching || f2sQ.isFetching || relayQ.isFetching ||
    cycleQ.isFetching || premiumQ.isFetching || planQ.isFetching
  const refresh = () => { void qc.invalidateQueries({ queryKey: ['longtou'] }) }

  const content = (
    <div className="flex h-full flex-col">
      <PageHeader
        title="龙头战法"
        subtitle="短线情绪周期 · 连板梯队 · 涨停溢价 · 低位首板 · 竞价选股 · 断板接力（收盘口径）"
        right={
          <div className="flex items-center gap-2">
            <div className="flex items-center gap-1 rounded-lg border border-border bg-surface px-1 py-0.5">
              <CalendarDays className="ml-1 h-3.5 w-3.5 text-muted" strokeWidth={1.8} />
              <DatePicker
                value={effective}
                onChange={(v) => setAsOf(v)}
                max={latest || undefined}
                buttonClassName="h-7 min-w-[104px] justify-start gap-1 px-1.5 text-[11px]"
              />
            </div>
            <button
              type="button"
              onClick={refresh}
              className="inline-flex h-8 items-center gap-1 rounded-btn border border-border bg-surface px-2 text-[11px] text-secondary transition-colors hover:text-foreground disabled:opacity-50"
              disabled={busy}
            >
              {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
              刷新
            </button>
          </div>
        }
      />

      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="w-full space-y-4 px-5 py-4">
          {overviewQ.data?.plate_source !== 'kpl' && (
            <div className="flex flex-wrap items-center gap-2 rounded-card border border-warning/40 bg-warning/10 px-3 py-2 text-[11px] text-warning">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" strokeWidth={1.8} />
              <span className="text-foreground/90">
                {overviewQ.data?.plate_note ??
                  '开盘啦代理不可用，板块标签暂时用同花顺概念'}
              </span>
              <button
                type="button"
                onClick={() => {
                  void overviewQ.refetch()
                  void ladderQ.refetch()
                }}
                className="ml-auto rounded-btn border border-warning/40 px-2 py-0.5 text-[10px] text-warning transition-colors hover:bg-warning/15"
              >
                重试开盘啦
              </button>
            </div>
          )}

          {overviewQ.isError && (
            <ErrorState
              title="龙头战法数据加载失败"
              hint={(overviewQ.error as Error)?.message ?? '检查后端 /api/custom/longtou 是否可用'}
              onRetry={refresh}
              retrying={busy}
            />
          )}

          {overviewQ.isLoading && !overviewQ.data && (
            <div className="flex items-center justify-center gap-2 py-16 text-[12px] text-muted">
              <Loader2 className="h-4 w-4 animate-spin" /> 正在合成当日快照…
            </div>
          )}

          {overviewQ.data && (
            <>
              <QualityBar quality={overviewQ.data.quality} />

              <div className="grid gap-4 xl:grid-cols-2">
                <EmotionPanel emotion={overviewQ.data.emotion} market={overviewQ.data.market} />
                <CyclePanel overview={overviewQ.data} />
              </div>

              <div className="flex items-center gap-1 overflow-x-auto rounded-lg border border-border bg-surface p-1">
                {TABS.map((t) => (
                  <button
                    key={t.key}
                    type="button"
                    onClick={() => setTab(t.key)}
                    className={cn(
                      'shrink-0 whitespace-nowrap rounded-btn px-3 py-1.5 text-[12px] transition-colors',
                      tab === t.key
                        ? 'bg-elevated text-foreground shadow-sm'
                        : 'text-muted hover:text-secondary',
                    )}
                  >
                    {t.label}
                  </button>
                ))}
              </div>

              {tab === 'cycle' && (
                cycleQ.data
                  ? <CycleMatrixPanel data={cycleQ.data} span={cycleDays} onSpanChange={setCycleDays} />
                  : cycleQ.isError
                    ? <ErrorState title="情绪周期加载失败" hint={(cycleQ.error as Error)?.message} onRetry={refresh} />
                    : <div className="py-10 text-center text-[12px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
              )}

              {tab === 'ladder' && (
                ladderQ.data
                  ? <LadderPanel ladder={ladderQ.data} />
                  : ladderQ.isError
                    ? <ErrorState title="梯队加载失败" hint={(ladderQ.error as Error)?.message} onRetry={refresh} />
                    : <div className="py-10 text-center text-[12px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
              )}

              {tab === 'f2s' && (
                f2sQ.data
                  ? <FirstToSecondPanel data={f2sQ.data} />
                  : f2sQ.isError
                    ? <ErrorState title="低位首板加载失败" hint={(f2sQ.error as Error)?.message} onRetry={refresh} />
                    : <div className="py-10 text-center text-[12px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
              )}

              {tab === 'summary' && (
              summaryQ.data
                ? <SummaryPanel data={summaryQ.data} />
                : summaryQ.isError
                  ? <ErrorState title="总结池加载失败" hint={(summaryQ.error as Error)?.message} onRetry={refresh} />
                  : <p className="py-8 text-center text-sm text-muted">加载中…</p>
            )}
            {tab === 'relay' && (
                relayQ.data
                  ? <RelayPanel data={relayQ.data} />
                  : relayQ.isError
                    ? <ErrorState title="断板接力加载失败" hint={(relayQ.error as Error)?.message} onRetry={refresh} />
                    : <div className="py-10 text-center text-[12px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
              )}

              {tab === 'premium' && (
                premiumQ.data
                  ? <PremiumPanel data={premiumQ.data} />
                  : premiumQ.isError
                    ? <ErrorState title="涨停溢价加载失败" hint={(premiumQ.error as Error)?.message} onRetry={refresh} />
                    : <div className="py-10 text-center text-[12px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
              )}

              {tab === 'auction' && <AuctionPanel asOf={asOf} onPickDate={setAsOf} />}

              {tab === 'plan' && (
                planQ.data
                  ? <PlanPanel data={planQ.data} />
                  : planQ.isError
                    ? <ErrorState title="思考台加载失败" hint={(planQ.error as Error)?.message} onRetry={refresh} />
                    : <div className="py-10 text-center text-[12px] text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></div>
              )}

              {tab === 'money' && <MoneyPanel asOf={asOf} />}

              {tab === 'sector' && <SectorPanel asOf={asOf} />}

              {tab === 'extras' && <ExtrasPanel asOf={asOf} />}
            </>
          )}
        </div>
      </div>
    </div>
  )

  return (
    <KOpenContext.Provider value={setKStock}>
      <CurveOpenContext.Provider value={setCurveStock}>
        <KDateContext.Provider value={effective}>{content}</KDateContext.Provider>
        {/* 个股日 K / 分时弹窗（复用核心 StockKModal） */}
        <StockKModal stock={kStock} onClose={() => setKStock(null)} />
        <AuctionCurveModal
          target={curveStock}
          asOf={effective}
          onClose={() => setCurveStock(null)}
        />
      </CurveOpenContext.Provider>
    </KOpenContext.Provider>
  )
}

// ── 扩展注册清单 ──────────────────────────────────────────
const extension: FrontendExtension = {
  id: 'official.longtou',
  apiVersion: 1,
  routes: [
    { id: 'longtou', path: '/longtou', component: LongtouWarfare },
  ],
  navigation: [
    { id: 'longtou', routeId: 'longtou', label: '龙头战法', icon: IconLadder, order: 32 },
  ],
}

export default extension

// ── 总结池：当日龙虎榜净买入前 N + 竞价/开盘拉升统计 ───────────────────────
function summaryPct(v?: number | null): string {
  if (v === null || v === undefined) return '—'
  return `${v > 0 ? '+' : ''}${v.toFixed(2)}%`
}

/** 竞价 → 开盘拉升 散点：左上=低开高走（最值钱），右下=高开低走（最坑），四象限一眼分 */
function SummaryScatter({ rows }: { rows: LongtouSummary['rows'] }) {
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const el = ref.current
    if (!el) return
    const chart = echarts.init(el, undefined, { renderer: 'canvas' })
    const ptsAll = rows.filter((r) => r.gap_pct != null && r.lift_pct != null)
  const xs = ptsAll.map((r) => r.gap_pct as number)
  const ys = ptsAll.map((r) => r.lift_pct as number)
  const minX = Math.min(-2, ...xs) - 1
  const maxX = Math.max(2, ...xs) + 1
  const minY = Math.min(-2, ...ys) - 1
  const maxY = Math.max(2, ...ys) + 1
  const avgX = xs.length > 0 ? xs.reduce((a, b) => a + b, 0) / xs.length : 0
  const avgY = ys.length > 0 ? ys.reduce((a, b) => a + b, 0) / ys.length : 0
  const sealed = rows.filter((r) => r.gap_pct != null && r.lift_pct != null && r.pool_state === 'zt')
    const opened = rows.filter((r) => r.gap_pct != null && r.lift_pct != null && r.pool_state !== 'zt')
    const mk = (r: LongtouSummary['rows'][number]) => ({
      name: r.name,
      value: [r.gap_pct ?? 0, r.lift_pct ?? 0, r.net_yi, r.close_pct ?? 0],
      symbolSize: Math.max(7, Math.min(20, 5 + Math.abs(r.net_yi) * 1.8)),
    })
    const axis = (name: string) => ({
      name,
      nameTextStyle: { color: '#71717A', fontSize: 10 },
      type: 'value' as const,
      axisLabel: { color: '#A1A1AA', fontSize: 10, formatter: '{value}%' },
      splitLine: { lineStyle: { color: '#27272A' } },
      axisLine: { lineStyle: { color: '#3F3F46' } },
    })
    chart.setOption({
      backgroundColor: 'transparent',
      grid: { left: 46, right: 24, top: 32, bottom: 44 },
      legend: {
        top: 0,
        right: 0,
        itemWidth: 9,
        itemHeight: 9,
        textStyle: { color: '#A1A1AA', fontSize: 10 },
        data: ['封住', '未封'],
      },
      graphic: [
        { type: 'text', left: 56, top: 38, silent: true, style: { text: '低开高走 · 盘中接力', fill: 'rgba(240,68,56,0.55)', fontSize: 10 } },
        { type: 'text', right: 30, top: 38, silent: true, style: { text: '高开高走 · 强势', fill: 'rgba(247,144,9,0.55)', fontSize: 10 } },
        { type: 'text', left: 56, bottom: 48, silent: true, style: { text: '低开低走 · 没人要', fill: 'rgba(161,161,170,0.45)', fontSize: 10 } },
        { type: 'text', right: 30, bottom: 48, silent: true, style: { text: '高开低走 · 竞价被抢', fill: 'rgba(18,183,106,0.6)', fontSize: 10 } },
      ],
      tooltip: {
        backgroundColor: 'rgba(24,24,27,0.95)',
        borderColor: '#3F3F46',
        textStyle: { color: '#E4E4E7', fontSize: 11 },
        formatter: (pm: { data?: { name?: string; value?: number[] } }) => {
          const v = pm.data?.value ?? [0, 0, 0, 0]
          return `<div style="font-size:11px;color:#A1A1AA">${pm.data?.name ?? ''}</div>
            <div style="margin-top:2px">竞价 <b>${Number(v[0]).toFixed(2)}%</b> · 开盘拉升 <b>${Number(v[1]).toFixed(2)}%</b></div>
            <div style="color:#A1A1AA">收盘 ${Number(v[3]).toFixed(2)}% · 净买入 ${Number(v[2]).toFixed(2)} 亿</div>`
        },
      },
      xAxis: { ...axis('竞价涨幅'), min: minX, max: maxX },
      yAxis: { ...axis('开盘拉升'), min: minY, max: maxY },
      series: [
        {
          name: '封住',
          type: 'scatter',
          data: sealed.map(mk),
          itemStyle: { color: '#F04438', opacity: 0.85 },
          markArea: {
            silent: true,
            data: [
              [{ coord: [minX, maxY], itemStyle: { color: '#F04438', opacity: 0.07 } }, { coord: [0, 0] }],
              [{ coord: [0, maxY], itemStyle: { color: '#F79009', opacity: 0.05 } }, { coord: [maxX, 0] }],
              [{ coord: [0, 0], itemStyle: { color: '#12B76A', opacity: 0.07 } }, { coord: [maxX, minY] }],
              [{ coord: [minX, 0], itemStyle: { color: '#52525B', opacity: 0.06 } }, { coord: [0, minY] }],
            ],
          },
          markLine: {
            silent: true,
            symbol: 'none',
            lineStyle: { color: '#52525B', type: 'dashed', width: 1 },
            data: [
              { xAxis: 0, label: { show: false } },
              { yAxis: 0, label: { show: false } },
              {
                xAxis: avgX,
                label: { show: true, formatter: '均', color: '#71717A', fontSize: 9 },
                lineStyle: { color: '#71717A', type: 'dotted' },
              },
              {
                yAxis: avgY,
                label: { show: true, formatter: '均', color: '#71717A', fontSize: 9 },
                lineStyle: { color: '#71717A', type: 'dotted' },
              },
            ],
          },
        },
        {
          name: '未封',
          type: 'scatter',
          data: opened.map(mk),
          itemStyle: { color: '#12B76A', opacity: 0.8 },
        },
      ],
    })
    const onResize = () => chart.resize()
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
      chart.dispose()
    }
  }, [rows])
  return <div ref={ref} className="h-[300px] w-full" />
}

/** 数值条：宽度 = |值| / 参考上限（默认 10%），超过 10% 封顶，用来横向比幅度 */
function SummaryBar({ v, cap = 10, w = 34 }: { v: number | null | undefined; cap?: number; w?: number }) {
  if (v == null) return null
  const ratio = Math.min(1, Math.abs(v) / cap)
  return (
    <span
      className="inline-block h-[3px] rounded-full align-middle"
      style={{
        width: `${Math.max(2, ratio * w)}px`,
        backgroundColor: v >= 0 ? 'rgba(240,68,56,0.75)' : 'rgba(18,183,106,0.75)',
      }}
    />
  )
}

/** 迷你走势：竞价 → 开盘拉升 → 收盘 三点折线（同一比例尺，0 轴虚线） */
function SummarySpark({ row }: { row: LongtouSummary['rows'][number] }) {
  const vals = [row.gap_pct, row.lift_pct, row.close_pct]
  if (vals.every((v) => v == null)) return <span className="text-[10px] text-muted">—</span>
  const max = Math.max(6, ...vals.map((v) => Math.abs(v ?? 0)))
  const W = 78
  const H = 22
  const y = (v: number) => H / 2 - (v / max) * (H / 2 - 3)
  const xs = [3, W / 2, W - 3]
  const color = (row.close_pct ?? 0) >= 0 ? '#F04438' : '#12B76A'
  return (
    <svg width={W} height={H} className="overflow-visible" aria-hidden>
      <line x1={0} y1={H / 2} x2={W} y2={H / 2} stroke="#3F3F46" strokeDasharray="2 2" />
      <polyline
        points={vals.map((v, i) => `${xs[i]},${y(v ?? 0)}`).join(' ')}
        fill="none"
        stroke={color}
        strokeWidth={1.3}
      />
      {vals.map((v, i) => (
        <circle key={i} cx={xs[i]} cy={y(v ?? 0)} r={i === 2 ? 2.4 : 1.8} fill={i === 2 ? color : '#A1A1AA'} />
      ))}
      <title>{`竞价 ${summaryPct(row.gap_pct)} → 拉升 ${summaryPct(row.lift_pct)} → 收盘 ${summaryPct(row.close_pct)}`}</title>
    </svg>
  )
}

type SummarySort = 'net' | 'gap' | 'lift' | 'close'

const SUMMARY_SORT_LABEL: Record<SummarySort, string> = {
  net: '按净买入',
  gap: '按竞价',
  lift: '按开盘拉升',
  close: '按收盘',
}

/** 竞价 → 开盘拉升 的四象限：决定这只票是"资金盘中接力"还是"竞价就被抢完" */
function summaryTrend(r: LongtouSummary['rows'][number]): { label: string; cls: string } | null {
  if (r.gap_pct == null || r.lift_pct == null) return null
  if (r.gap_pct < 0 && r.lift_pct >= 0) return { label: '低开高走', cls: 'border-bull/40 bg-bull/10 text-bull' }
  if (r.gap_pct >= 0 && r.lift_pct >= 0) return { label: '高开高走', cls: 'border-warning/40 bg-warning/10 text-warning' }
  if (r.gap_pct >= 0 && r.lift_pct < 0) return { label: '高开低走', cls: 'border-bear/40 bg-bear/10 text-bear' }
  return { label: '低开低走', cls: 'border-border bg-elevated/50 text-muted' }
}

function SummaryTrendBadge({ row }: { row: LongtouSummary['rows'][number] }) {
  const t = summaryTrend(row)
  if (!t) return <span className="text-[10px] text-muted">—</span>
  return <span className={`rounded border px-1 text-[10px] ${t.cls}`}>{t.label}</span>
}

type SummaryMarket = 'all' | 'main' | 'gem' | 'star' | 'bse'

const SUMMARY_MARKET_LABEL: Record<SummaryMarket, string> = {
  all: '全部',
  main: '主板',
  gem: '创业板',
  star: '科创板',
  bse: '北交所',
}

const SUMMARY_MARKET_TONE: Record<Exclude<SummaryMarket, 'all'>, string> = {
  main: 'border-border/70 text-muted',
  gem: 'border-bull/40 text-bull',
  star: 'border-accent/40 text-accent',
  bse: 'border-warning/40 text-warning',
}

function summaryMarket(symbol: string): Exclude<SummaryMarket, 'all'> {
  const code = (symbol.split('.')[0] ?? '').replace(/\D/g, '')
  if (code.startsWith('300') || code.startsWith('301')) return 'gem'
  if (code.startsWith('688') || code.startsWith('689')) return 'star'
  if (/^(4|8|92)/.test(code)) return 'bse'
  return 'main'
}

function SummaryPanel({ data }: { data: LongtouSummary }) {
  const [sort, setSort] = useState<SummarySort>('net')
  const [market, setMarket] = useState<SummaryMarket>('all')
  const marketCounts = useMemo(() => {
    const c: Record<SummaryMarket, number> = { all: data.rows.length, main: 0, gem: 0, star: 0, bse: 0 }
    for (const r of data.rows) c[summaryMarket(r.symbol)] += 1
    return c
  }, [data.rows])
  const rows = useMemo(() => {
    const pick: Record<SummarySort, (r: LongtouSummary['rows'][number]) => number> = {
      net: (r) => r.net_yi,
      gap: (r) => r.gap_pct ?? -999,
      lift: (r) => r.lift_pct ?? -999,
      close: (r) => r.close_pct ?? -999,
    }
    return data.rows
      .filter((r) => market === 'all' || summaryMarket(r.symbol) === market)
      .sort((a, b) => pick[sort](b) - pick[sort](a))
  }, [data.rows, sort, market])
  const s = data.stats
  const avg = (label: string, v: number | null | undefined) => {
    const tone =
      v === null || v === undefined
        ? { box: 'border-border/60 bg-surface-2/40', text: 'text-muted' }
        : v > 0
          ? { box: 'border-bull/40 bg-bull/10', text: 'text-bull' }
          : v < 0
            ? { box: 'border-bear/40 bg-bear/10', text: 'text-bear' }
            : { box: 'border-border/60 bg-surface-2/40', text: 'text-secondary' }
    return { label, value: summaryPct(v), ...tone }
  }
  const plainText = 'text-secondary'
  const chips = [
    { label: '上榜', value: `${s.count} 家`, box: 'border-border/60 bg-surface-2/40', text: plainText },
    {
      label: '涨停',
      value: `${s.limit_up} 家${s.sealed_rate === null ? '' : `（${s.sealed_rate}%）`}`,
      box: 'border-border/60 bg-surface-2/40',
      text: plainText,
    },
    avg('竞价中位', s.median_gap_pct ?? s.avg_gap_pct),
    avg('拉升中位', s.median_lift_pct ?? s.avg_lift_pct),
    avg('收盘中位', s.median_close_pct ?? s.avg_close_pct),
    { label: '净买入合计', value: `${s.net_yi_sum.toFixed(2)} 亿`, box: 'border-border/60 bg-surface-2/40', text: plainText },
  ]
  const quadrant = useMemo(() => {
    const q = { low2high: 0, high2high: 0, high2low: 0, low2low: 0 }
    for (const r of data.rows) {
      if (r.gap_pct == null || r.lift_pct == null) continue
      if (r.gap_pct >= 0) r.lift_pct >= 0 ? q.high2high++ : q.high2low++
      else r.lift_pct >= 0 ? q.low2high++ : q.low2low++
    }
    return q
  }, [data.rows])
  return (
    <Card
      title="总结池 · 盘后复盘"
      icon={Flame}
      extra={
        <span className="flex flex-wrap items-center gap-2 text-xs text-muted">
          <span>
            {data.as_of ?? '—'} 收盘龙虎榜 · 净买入前 {data.top} · 昨收 {data.prev_trade_date ?? '—'}
          </span>
          <span className="flex items-center overflow-hidden rounded-btn border border-border text-[10px]">
            {(['net', 'gap', 'lift', 'close'] as SummarySort[]).map((k) => (
              <button
                key={k}
                type="button"
                onClick={() => setSort(k)}
                className={cn(
                  'px-1.5 py-0.5 transition-colors',
                  k === sort ? 'bg-elevated text-foreground' : 'text-muted hover:text-secondary',
                )}
              >
                {SUMMARY_SORT_LABEL[k]}
              </button>
            ))}
          </span>
        </span>
      }
    >
      {data.quality && (
        <div className="mb-3 rounded-md border border-bull/30 bg-bull/5 p-3">
          <div className="mb-2 flex flex-wrap items-center gap-2">
            <span className="text-[12px] font-semibold text-foreground">盘后精选 · 高质量封板</span>
            <span className="text-[10px] text-muted">
              首封 ≤ {data.quality.cutoff} 且全天 0 炸板（收盘封住）· {data.quality.count} 只
            </span>
          </div>
          {data.quality.rows.length === 0 ? (
            <div className="py-2 text-[11px] text-muted">当天没有 10:00 前首封且全天未炸板的封板票</div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[900px] text-[11px]">
                <thead>
                  <tr className="border-b border-bull/20 text-left text-[10px] text-muted">
                    <th className="px-2 py-1 font-medium">标的</th>
                    <th className="px-2 py-1 text-right font-medium">板数</th>
                    <th className="px-2 py-1 text-right font-medium">首封</th>
                    <th className="px-2 py-1 text-right font-medium">封单</th>
                    <th className="px-2 py-1 text-right font-medium">封单/流通</th>
                    <th className="px-2 py-1 text-right font-medium">换手</th>
                    <th className="px-2 py-1 text-right font-medium">竞价</th>
                    <th className="px-2 py-1 text-right font-medium">开盘拉升</th>
                    <th className="px-2 py-1 text-right font-medium">收盘</th>
                    <th className="px-2 py-1 font-medium">板块</th>
                  </tr>
                </thead>
                <tbody>
                  {data.quality.rows.map((r) => (
                    <tr key={r.symbol} className="border-b border-border/30 last:border-0">
                      <td className="px-2 py-1">
                        <StockLink symbol={r.symbol} name={r.name} date={data.as_of} plate={r.plate} />
                      </td>
                      <td className="px-2 py-1 text-right tabular-nums">{r.boards ?? '—'}板</td>
                      <td className="px-2 py-1 text-right font-medium tabular-nums text-bull">
                        {r.first_seal ?? '—'}
                      </td>
                      <td className="px-2 py-1 text-right tabular-nums">{yi(r.seal_yi)}</td>
                      <td className="px-2 py-1 text-right tabular-nums">
                        {r.seal_ratio_pct != null ? `${r.seal_ratio_pct.toFixed(2)}%` : '—'}
                      </td>
                      <td className="px-2 py-1 text-right tabular-nums">
                        {r.turnover_pct != null ? `${r.turnover_pct.toFixed(2)}%` : '—'}
                      </td>
                      <td className={`px-2 py-1 text-right tabular-nums ${priceColorClass(r.gap_pct ?? 0)}`}>
                        {summaryPct(r.gap_pct)}
                      </td>
                      <td className={`px-2 py-1 text-right tabular-nums ${priceColorClass(r.lift_pct ?? 0)}`}>
                        {summaryPct(r.lift_pct)}
                      </td>
                      <td className={`px-2 py-1 text-right tabular-nums ${priceColorClass(r.close_pct ?? 0)}`}>
                        {summaryPct(r.close_pct)}
                      </td>
                      <td className="px-2 py-1 text-muted">{r.plate || r.industry || '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <p className="mt-2 text-[10px] leading-relaxed text-muted">
            口径：当日涨停池里收盘封住、首封时间 ≤ {data.quality.cutoff}、且封住后一次都没炸板的票（不看是否上龙虎榜）。
            「封单/流通」= 涨停价挂单额 ÷ 流通市值，「竞价」= 开盘相对昨收，「开盘拉升」= 开盘 → 当日最高。
          </p>
        </div>
      )}

      <div className="mb-3 grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
        {chips.map((c) => (
          <div key={c.label} className={`rounded-md border px-3 py-2 ${c.box}`}>
            <div className="text-[11px] text-muted">{c.label}</div>
            <div className={`mt-0.5 text-[17px] font-bold leading-tight tabular-nums ${c.text}`}>{c.value}</div>
          </div>
        ))}
      </div>

      <div className="mb-3 rounded-md border border-border/60 bg-surface-2/30 px-3 pb-1 pt-2">
        <div className="mb-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] text-muted">
          <span className="text-[11px] font-medium text-secondary">竞价 → 开盘拉升</span>
          <span className="inline-flex items-center gap-1">
            <span className="h-2 w-2 rounded-full" style={{ backgroundColor: '#F04438' }} />封住
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="h-2 w-2 rounded-full" style={{ backgroundColor: '#12B76A' }} />未封
          </span>
          <span>圆点大小 = 净买入额</span>
          <span className="ml-auto tabular-nums">
            左上 低开高走 {quadrant.low2high} · 右上 高开高走 {quadrant.high2high} · 右下 高开低走{' '}
            {quadrant.high2low} · 左下 低开低走 {quadrant.low2low}
          </span>
        </div>
        <SummaryScatter rows={data.rows} />
      </div>

      <div className="mb-2 flex flex-wrap items-center gap-1 text-[10px] text-muted">
        <span className="mr-1">市场</span>
        {(['all', 'main', 'gem', 'star', 'bse'] as SummaryMarket[]).map((k) => (
          <button
            key={k}
            type="button"
            onClick={() => setMarket(k)}
            className={cn(
              'rounded-btn border px-1.5 py-0.5 transition-colors',
              k === market ? 'border-border bg-elevated text-foreground' : 'border-transparent hover:text-secondary',
            )}
          >
            {SUMMARY_MARKET_LABEL[k]} {marketCounts[k]}
          </button>
        ))}
        <span className="ml-auto">创业板/科创板 20cm、北交所 30cm，和主板分开看涨幅才可比（图表仍是全部）</span>
      </div>

      <div className="overflow-x-auto">
        <table className="w-full min-w-[1040px] text-sm">
          <thead>
            <tr className="border-b border-border text-xs text-muted">
              <th className="px-2 py-2 text-left font-medium">标的</th>
              <th className="px-2 py-2 text-right font-medium">净买入</th>
              <th className="px-2 py-2 text-left font-medium">上榜原因</th>
              <th className="px-2 py-2 text-right font-medium">竞价</th>
              <th className="px-2 py-2 text-right font-medium">开盘拉升</th>
              <th className="px-2 py-2 text-right font-medium">收盘</th>
              <th className="px-2 py-2 text-left font-medium">价→拉升→收</th>
              <th className="px-2 py-2 text-left font-medium">封板</th>
              <th className="px-2 py-2 text-left font-medium">板块</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.symbol} className="border-b border-border/40 align-middle">
                <td className="px-2 py-1.5">
                  <div className="font-medium">{r.name}</div>
                  <div className="mt-0.5 flex items-center gap-1 text-[11px] text-muted">
                    <span>{r.symbol}</span>
                    <span
                      className={cn(
                        'rounded border px-1 text-[9px] leading-4',
                        SUMMARY_MARKET_TONE[summaryMarket(r.symbol)],
                      )}
                    >
                      {SUMMARY_MARKET_LABEL[summaryMarket(r.symbol)]}
                    </span>
                  </div>
                </td>
                <td className="px-2 py-1.5 text-right tabular-nums">
                  <div className="flex items-center justify-end gap-1.5">
                    <SummaryBar v={r.net_yi} cap={3} w={30} />
                    <span className="font-semibold">{r.net_yi.toFixed(2)}</span>
                    <span className="text-[11px] text-muted">亿</span>
                  </div>
                </td>
                <td className="max-w-[240px] truncate px-2 py-1.5 text-xs text-muted" title={r.explain}>
                  {r.explain || '—'}
                </td>
                <td className={`px-2 py-1.5 text-right font-medium tabular-nums ${priceColorClass(r.gap_pct ?? 0)}`}>
                  <div className="flex items-center justify-end gap-1.5">
                    <SummaryBar v={r.gap_pct} cap={8} w={26} />
                    <span className="inline-block w-[46px] text-right">{summaryPct(r.gap_pct)}</span>
                  </div>
                </td>
                <td className={`px-2 py-1.5 text-right font-medium tabular-nums ${priceColorClass(r.lift_pct ?? 0)}`}>
                  <div className="flex items-center justify-end gap-1.5">
                    <SummaryBar v={r.lift_pct} cap={12} w={26} />
                    <span className="inline-block w-[46px] text-right">{summaryPct(r.lift_pct)}</span>
                  </div>
                </td>
                <td className={`px-2 py-1.5 text-right font-medium tabular-nums ${priceColorClass(r.close_pct ?? 0)}`}>
                  <div className="flex items-center justify-end gap-1.5">
                    <SummaryBar v={r.close_pct} cap={12} w={26} />
                    <span className="inline-block w-[46px] text-right">{summaryPct(r.close_pct)}</span>
                  </div>
                </td>
                <td className="px-2 py-1.5">
                  <div className="flex items-center gap-2">
                    <SummaryTrendBadge row={r} />
                    <SummarySpark row={r} />
                  </div>
                </td>
                <td className="px-2 py-1.5 text-xs">
                  {r.pool_state === 'zt' ? (
                    <span className="text-bull">封 {r.first_seal}</span>
                  ) : r.pool_state === 'zb' ? (
                    <span className="text-bear" title="收盘未封住">
                      触 {r.first_seal}
                      {r.break_count ? ` · 炸${r.break_count}次` : ''}
                    </span>
                  ) : (
                    <span className="text-muted">未触板</span>
                  )}
                </td>
                <td className="px-2 py-1.5 text-xs">
                  <span title={r.plates && r.plates.length ? r.plates.join(' / ') : undefined}>
                    {r.plate || '—'}
                  </span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-3 text-xs leading-relaxed text-muted">
        口径：取当日龙虎榜净买入额前 {data.top}（东财每日上榜明细，同票多原因去重取最大）；
        「竞价」= 开盘价相对昨收（9:25 定型后的开盘位置），「开盘拉升」= 开盘价 → 当日最高，
        「封板」来自东财涨停池（封住的时间 / 炸板次数）。散点图的横轴是竞价、纵轴是开盘拉升：
        <b>左上（低开高走）</b>是资金盘中接力、最有性价比的一类，<b>右下（高开低走）</b>是竞价抢筹后被砸回去的一类，
        统计卡用<b>中位数</b>而不是均值：新股/上市首日没有涨跌幅限制，一只能把均值拉飞（今天 {s.new_listing ?? 0} 只这种）。
        回看时按象限分组比看单个数字快：<b>低开高走</b>（左上，红底）= 竞价没被抢、盘中资金接力；
        <b>高开低走</b>（右下，绿底）= 竞价抢太高、开盘就是全天最高。表里的「走势」列直接标了象限。
      </p>
    </Card>
  )
}
