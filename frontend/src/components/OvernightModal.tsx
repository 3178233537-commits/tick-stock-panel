import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { toast } from '@/components/Toast';
import { copyText } from '@/lib/clipboard';

type Row = {
  symbol: string;
  name: string;
  board?: string;
  close: number;
  limit_price: number;
  grade: 'A' | 'B' | 'C' | 'D';
  expected_ret: number;
  one_word_prob: number;
  fill_prob: number;
  turnover_rate?: number | null;
  amount_yi?: number | null;
  float_mv_yi?: number | null;
  vol_ratio_5d?: number | null;
  day_gap?: number | null;
  mom_20d?: number | null;
  board_lu?: number | null;
  formula_score?: number | null;
  shares: number;
  slot?: number | null;
  suggest: boolean;
  cost?: number;
  notes: string[];
};

type Resp = {
  summary: {
    date: string | null;
    mkt_lu: number;
    capital: number;
    max_slots: number;
    slots_used: number;
    grade_a: number;
    grade_b: number;
    grade_c: number;
    grade_d: number;
    picked: number;
    expected_pnl_pct: number;
    budget_per_slot: number;
    note: string;
  };
  rows: Row[];
  order_text: string;
};

const GRADE_STYLE: Record<string, string> = {
  A: 'bg-danger/15 text-danger border-danger/40',
  B: 'bg-warn/15 text-warn border-warn/40',
  C: 'bg-surface2 text-muted border-line',
  D: 'bg-surface2 text-muted/70 border-line',
};

async function fetchPlan(date: string | null, capital: number, slots: number): Promise<Resp> {
  const qs = new URLSearchParams({ capital: String(capital), max_slots: String(slots), limit: '40' });
  if (date) qs.set('date', date);
  const res = await fetch(`/api/f2s/overnight?${qs.toString()}`);
  if (!res.ok) throw new Error(`加载失败 ${res.status}`);
  return (await res.json()) as Resp;
}

interface GradeStat { n: number; win: number | null; avg: number | null; best: number | null; worst: number | null }
interface LogResp {
  days_recorded: number;
  records: number;
  settled: number;
  unfilled_one_word: number;
  by_grade: Record<string, GradeStat>;
}

async function fetchLog(): Promise<LogResp> {
  const res = await fetch(`/api/f2s/overnight/log?days=20`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()) as LogResp;
}

async function recordLog(date?: string | null): Promise<{ added: number; total: number }> {
  const qs = date ? `?date=${date}` : '';
  const res = await fetch(`/api/f2s/overnight/log${qs}`, { method: 'POST' });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()) as { added: number; total: number };
}

export function OvernightModal({
  open,
  date,
  onClose,
}: {
  open: boolean;
  date?: string | null;
  onClose: () => void;
}) {
  const [capital, setCapital] = useState(300000);
  const [slots, setSlots] = useState(3);

  const logQ = useQuery({ queryKey: ['overnight-log'], queryFn: fetchLog, staleTime: 60_000, retry: 0 });

  const q = useQuery({
    queryKey: ['overnight', date ?? 'latest', capital, slots],
    queryFn: () => fetchPlan(date ?? null, capital, slots),
    enabled: open,
    staleTime: 60_000,
    retry: 0,
  });

  const rows = q.data?.rows ?? [];
  const suggest = useMemo(() => rows.filter((r) => r.suggest), [rows]);

  if (!open) return null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center overflow-auto bg-[#050507]/85 p-4 backdrop-blur-[2px]"
      onClick={onClose}
    >
      <div
        className="mt-6 w-full max-w-[1180px] rounded-lg border border-elevated bg-surface p-4 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="mb-3 flex flex-wrap items-center gap-3">
          <div className="text-sm font-semibold text-fg">
            隔夜单清单 · 信号日 {q.data?.summary.date ?? date ?? '-'}
          </div>
          <label className="flex items-center gap-1 text-xs text-muted">
            资金
            <input
              type="number"
              value={capital}
              step={10000}
              min={10000}
              onChange={(e) => setCapital(Number(e.target.value) || 100000)}
              className="w-24 rounded border border-line bg-surface2 px-2 py-1 text-right text-xs text-fg"
            />
          </label>
          <label className="flex items-center gap-1 text-xs text-muted">
            最多挂
            <select
              value={slots}
              onChange={(e) => setSlots(Number(e.target.value))}
              className="rounded border border-line bg-surface2 px-2 py-1 text-xs text-fg"
            >
              {[1, 2, 3, 4, 5].map((n) => (
                <option key={n} value={n}>
                  {n} 只
                </option>
              ))}
            </select>
          </label>
          <button
            className="rounded border border-line px-2 py-1 text-xs text-muted hover:text-fg"
            onClick={() => q.refetch()}
          >
            重算
          </button>
          <button
            className="rounded border border-line px-2 py-1 text-xs text-muted hover:text-fg"
            onClick={() => {
              const text = q.data?.order_text || '';
              if (!text) {
                toast('没有可下单的标的', 'error');
                return;
              }
              void copyText(text).then(() => toast(`已复制 ${text.split('\n').length} 条委托（代码,价格,数量）`, 'success'));
            }}
          >
            复制委托
          </button>
          <button className="ml-auto rounded border border-line px-2 py-1 text-xs text-muted hover:text-fg" onClick={onClose}>
            关闭
          </button>
        </div>

        {q.isLoading ? (
          <div className="py-10 text-center text-xs text-muted">计算中（要跑全市场首板池）…</div>
        ) : q.error ? (
          <div className="py-10 text-center text-xs text-danger">{(q.error as Error).message}</div>
        ) : (
          <>
            <div className="mb-3 rounded border border-elevated bg-surface2 px-3 py-2 text-xs text-muted">
              <span className="text-fg">今日建议挂 {q.data?.summary.slots_used ?? 0} 只</span>
              <span className="mx-2 text-muted/50">|</span>
              A 档 {q.data?.summary.grade_a ?? 0} · B 档 {q.data?.summary.grade_b ?? 0} · 观察 {q.data?.summary.grade_c ?? 0} · 不建议{' '}
              {q.data?.summary.grade_d ?? 0}
              <span className="mx-2 text-muted/50">|</span>
              每仓 {Math.round(q.data?.summary.budget_per_slot ?? 0).toLocaleString()} 元 · 组合预期{' '}
              {((q.data?.summary.expected_pnl_pct ?? 0) * 100).toFixed(2)}%
              <div className="mt-1 text-[11px] leading-relaxed text-muted/80">
                规则来自本地 36,328 个首板样本：超跌首板（20 日 ≤ -15%）+ 板块/情绪强 = +2.14%/笔；全部首板均值 -0.47%/笔。
                隔夜单按<b className="text-fg">涨停价</b>挂买单，次日集合竞价成交（开盘价低于涨停价时以开盘价成交，等于次日开盘买）。
              </div>
            </div>

            <div className="max-h-[58vh] overflow-auto rounded border border-line">
              <table className="w-full min-w-[1050px] text-xs [&_td]:whitespace-nowrap [&_th]:whitespace-nowrap">
                <thead className="sticky top-0 bg-surface2 text-[11px] text-muted">
                  <tr>
                    <th className="px-2 py-1.5 text-left">档</th>
                    <th className="px-2 py-1.5 text-left">代码</th>
                    <th className="px-2 py-1.5 text-left">名称</th>
                    <th className="px-2 py-1.5 text-left">板块</th>
                    <th className="px-2 py-1.5 text-right">收盘</th>
                    <th className="px-2 py-1.5 text-right">挂单价</th>
                    <th className="px-2 py-1.5 text-right">股数</th>
                    <th className="px-2 py-1.5 text-right">金额</th>
                    <th className="px-2 py-1.5 text-right">一字概率</th>
                    <th className="px-2 py-1.5 text-right">预期</th>
                    <th className="px-2 py-1.5 text-right">换手</th>
                    <th className="px-2 py-1.5 text-right">20日</th>
                    <th className="px-2 py-1.5 text-left">理由</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map((r) => (
                    <tr
                      key={r.symbol}
                      className={
                        'border-t border-line/60 ' +
                        (r.suggest ? '' : 'opacity-55')
                      }
                    >
                      <td className="px-2 py-1">
                        <span className={'rounded border px-1 py-[1px] text-[11px] ' + (GRADE_STYLE[r.grade] || '')}>
                          {r.grade}
                          {r.slot ? `·${r.slot}` : ''}
                        </span>
                      </td>
                      <td className="px-2 py-1 font-mono text-[11px] text-fg">{r.symbol}</td>
                      <td className="px-2 py-1 text-fg">{r.name}</td>
                      <td className="px-2 py-1 text-muted">{r.board || '-'}</td>
                      <td className="px-2 py-1 text-right text-fg">{r.close.toFixed(2)}</td>
                      <td className="px-2 py-1 text-right font-semibold text-danger">{r.limit_price.toFixed(2)}</td>
                      <td className="px-2 py-1 text-right text-fg">{r.shares || '—'}</td>
                      <td className="px-2 py-1 text-right text-muted">{r.cost ? Math.round(r.cost).toLocaleString() : '—'}</td>
                      <td className="px-2 py-1 text-right text-muted">{(r.one_word_prob * 100).toFixed(0)}%</td>
                      <td
                        className={
                          'px-2 py-1 text-right ' +
                          (r.expected_ret > 0 ? 'text-danger' : 'text-success')
                        }
                      >
                        {(r.expected_ret * 100).toFixed(2)}%
                      </td>
                      <td className="px-2 py-1 text-right text-muted">
                        {r.turnover_rate == null ? '—' : `${r.turnover_rate.toFixed(1)}%`}
                      </td>
                      <td className="px-2 py-1 text-right text-muted">
                        {r.mom_20d == null ? '—' : `${(r.mom_20d * 100).toFixed(0)}%`}
                      </td>
                      <td className="max-w-[420px] whitespace-normal px-2 py-1 text-[11px] leading-snug text-muted">
                        {r.notes.join('；')}
                      </td>
                    </tr>
                  ))}
                  {!rows.length ? (
                    <tr>
                      <td colSpan={13} className="px-2 py-8 text-center text-muted">
                        该信号日没有首板候选
                      </td>
                    </tr>
                  ) : null}
                </tbody>
              </table>
            </div>

            {suggest.length ? (
              <div className="mt-3 rounded border border-line bg-surface2 p-2">
                <div className="mb-1 text-[11px] text-muted">委托文本（代码,价格,数量）</div>
                <pre className="whitespace-pre-wrap font-mono text-[11px] text-fg">{q.data?.order_text}</pre>
              </div>
            ) : (
              <div className="mt-3 rounded border border-line bg-surface2 p-2 text-[11px] text-muted">
                今天没有 A/B 档标的 —— 宁可空仓，也不要为了下单去挂 C/D 档（C 档 -0.35%/笔、D 档 -1.0%/笔）。
              </div>
            )}

            <div className="mt-3 rounded border border-line bg-surface2 p-2">
              <div className="mb-1 flex items-center justify-between">
                <span className="text-[11px] text-muted">台账（T+1 开盘成交 → T+2 开盘卖，扣 0.12%）</span>
                <button
                  type="button"
                  className="rounded border border-line px-2 py-0.5 text-[11px] text-fg hover:bg-hover"
                  onClick={async () => {
                    try {
                      const r = await recordLog(q.data?.summary?.date ?? undefined);
                      toast(`已记录 ${r.added} 只（台账共 ${r.total} 条）`, 'success');
                      void logQ.refetch();
                    } catch (e) {
                      toast(`记录失败：${String(e)}`, 'error');
                    }
                  }}
                >
                  记录今日 A/B 档
                </button>
              </div>
              {logQ.data ? (
                <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-fg">
                  <span>已记 {logQ.data.days_recorded} 天 / {logQ.data.records} 条</span>
                  <span>已结算 {logQ.data.settled} 条</span>
                  <span>一字买不到 {logQ.data.unfilled_one_word} 条</span>
                  {(['A', 'B'] as const).map((g) => {
                    const s = logQ.data?.by_grade?.[g];
                    return (
                      <span key={g}>
                        {g} 档：{s?.n ? `n=${s.n} 胜率 ${((s.win ?? 0) * 100).toFixed(0)}% 均 ${((s.avg ?? 0) * 100).toFixed(2)}%` : '暂无样本'}
                      </span>
                    );
                  })}
                </div>
              ) : (
                <div className="text-[11px] text-muted">台账读取中…</div>
              )}
            </div>
          </>
        )}
      </div>
    </div>
  );
}
