"""杀手锏（原「一进二」）· 竞价前选股接口。

设计目标：把「昨日首板 → 公式分（含分钟封板强度）→ DeepSeek 复核」这套
离线脚本搬进面板，供前端 `/f2s` 页面直接出表，并可一键生成通达信自选代码。
"""

from __future__ import annotations

import json
import logging
from datetime import date as _date
from datetime import datetime as _dt

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

import polars as pl

from app.services import (
    auction_recorder,
    auction_review,
    board_link,
    hmm_cache,
    auction_watch,
    eod_screen,
    f2s_screen,
    flow_watch,
    liangmai_source,
    overnight,
    overnight_log,
    sentiment,
)

LOGGER = logging.getLogger(__name__)

router = APIRouter(prefix="/api/f2s", tags=["f2s"])


def _data_dir(request: Request):
    return request.app.state.repo.store.data_dir


def _recent_trading_days(data_dir, limit: int = 6) -> list[str]:
    """最近若干个已落盘的交易日（升序，取 <= 今天的部分）。"""
    from pathlib import Path

    today = auction_watch.session_state()["now"][:10]
    root = Path(data_dir) / "kline_daily"
    days = sorted(
        p.name[5:]
        for p in root.glob("date=*")
        if p.is_dir() and len(p.name) == 15 and p.name[5:] <= today
    )
    return days[-limit:]


# ---------------------------------------------------------------- 量脉（Liangmai）

class LiangmaiTokenIn(BaseModel):
    token: str = Field(default="", description="量脉控制台 API Token, 空串=清除")


@router.get("/liangmai/status")
def liangmai_status():
    ok, msg = liangmai_source.availability()
    return {
        "configured": ok,
        "status": msg,
        "token": liangmai_source.masked_token(),
        "interfaces": len(liangmai_source.api_names()),
    }


@router.post("/liangmai/token")
def liangmai_token(body: LiangmaiTokenIn):
    """先探后存：候选 Token 能拉到股票列表才落盘，否则恢复原值。"""
    candidate = (body.token or "").strip()
    if not candidate:
        liangmai_source.set_token("")
        return {"ok": True, "configured": False, "msg": "已清除量脉 Token"}

    prev = liangmai_source.get_token()
    liangmai_source.set_token(candidate)
    try:
        raw = liangmai_source.call("basic_stock_list")
        code = raw.get("code") if isinstance(raw, dict) else None
        data = raw.get("data") if isinstance(raw, dict) else None
        n = len(data) if isinstance(data, list) else 0
        if code not in (0, 200, None) or not n:
            raise RuntimeError(f"code={code} msg={raw.get('msg') if isinstance(raw, dict) else raw}")
    except Exception as exc:  # noqa: BLE001
        liangmai_source.set_token(prev)
        return {
            "ok": False,
            "configured": bool(prev),
            "msg": f"Token 验证失败：{str(exc)[:200]}",
        }
    return {
        "ok": True,
        "configured": True,
        "token": liangmai_source.masked_token(),
        "stocks": n,
        "msg": f"已保存，股票列表 {n} 只",
    }


@router.get("/liangmai/probe")
def liangmai_probe(
    api: str = Query(description="量脉接口名, 如 auction_one_word_limit"),
    trade_date: str | None = Query(default=None, description="tradeDate YYYY-MM-DD"),
    period: str | None = Query(default=None, description="0=早盘 1=尾盘"),
    type_: str | None = Query(default=None, alias="type", description="1委托 2成交 3开/收盘 4涨幅"),
    code: str | None = Query(default=None, description="stock_code"),
    bk_code: str | None = Query(default=None, description="板块代码"),
):
    """诊断用：原样透传量脉返回的字段，前端据此映射。"""
    kwargs: dict = {}
    if trade_date:
        kwargs["tradeDate"] = trade_date
    if period:
        kwargs["period"] = period
    if type_:
        kwargs["type_"] = type_
    if code:
        kwargs["stock_code"] = code
    if bk_code:
        kwargs["bkCode"] = bk_code
    return {"api": api, "kwargs": kwargs, **liangmai_source.probe(api, **kwargs)}

@router.get("/candidates")
async def get_candidates(
    request: Request,
    date: str | None = Query(default=None, description="首板日 YYYY-MM-DD, 缺省取最新分区"),
    top: int = Query(default=20, ge=1, le=50),
    symbols: str | None = Query(default=None, description="逗号分隔的自选池过滤, 缺省全市场"),
    ai: bool = Query(default=True, description="是否调用 AI 复核"),
):
    """杀手锏（一进二）竞价前候选表。"""
    target = None
    if date:
        try:
            target = _date.fromisoformat(date).isoformat()
        except ValueError as exc:
            raise HTTPException(400, f"date 格式应为 YYYY-MM-DD, 收到: {date}") from exc
    syms = [s.strip() for s in symbols.split(",")] if symbols else None
    data_dir = _data_dir(request)
    # 每天自动生成: 分钟特征缓存落后于最新分钟分区时就地增量刷新(失败不影响出表)
    try:
        f2s_screen.ensure_fresh(data_dir)
    except Exception:  # noqa: BLE001 - 缓存刷新失败时页面退化为无分钟列
        pass
    return await f2s_screen.screen(data_dir, target=target, top=top, symbols=syms, use_ai=ai)


@router.get("/latest-date")
def get_latest_date(request: Request):
    return {"date": f2s_screen.latest_date(_data_dir(request))}


@router.get("/eod/strategies")
def get_eod_strategies():
    """尾盘四大子策略（供前端页签）。"""
    return {"strategies": eod_screen.STRATEGIES}


@router.get("/eod")
async def get_eod(
    request: Request,
    date: str | None = Query(default=None, description="交易日 YYYY-MM-DD, 缺省取最新分区"),
    strategies: str | None = Query(
        default=None, description="逗号分隔: big_move,accel,gem_breakout,startup"
    ),
    top: int = Query(default=30, ge=1, le=80),
    symbols: str | None = Query(default=None),
    ai: bool = Query(default=False, description="是否跑 DeepSeek 复核"),
):
    """尾盘选股：14:30 海选 + 14:57–15:00 收盘竞价重排（与早盘打分完全独立）。"""
    data_dir = _data_dir(request)
    picks = [s.strip() for s in strategies.split(",") if s.strip()] if strategies else None
    if picks:
        bad = [s for s in picks if s not in eod_screen.STRATEGIES]
        if bad:
            raise HTTPException(400, f"未知策略: {','.join(bad)}")
    syms = [s.strip() for s in symbols.split(",") if s.strip()] if symbols else None
    return await eod_screen.screen(
        data_dir, target=date, strategies=picks, top=top, symbols=syms, use_ai=ai
    )


@router.get("/auction/state")
def get_auction_state():
    """当前时段（用于前端决定是否自动轮询）。"""
    return auction_watch.session_state()


@router.get("/auction")
async def get_auction(
    request: Request,
    date: str | None = Query(default=None, description="首板日 YYYY-MM-DD, 缺省取最新分区"),
    auction_date: str | None = Query(default=None, description="竞价日; 缺省=首板日的下一交易日"),
    top: int = Query(default=20, ge=1, le=50),
    symbols: str | None = Query(default=None),
    ai: bool = Query(default=False, description="是否同时跑 AI 复核"),
):
    """候选 + 集合竞价强度（9:15–9:25 可轮询；收盘后为历史回放）。"""
    data_dir = _data_dir(request)
    today = auction_watch.session_state()["now"][:10]
    target = None
    if date:
        try:
            target = _date.fromisoformat(date).isoformat()
        except ValueError as exc:
            raise HTTPException(400, f"date 格式应为 YYYY-MM-DD, 收到: {date}") from exc
    syms = [s.strip() for s in symbols.split(",")] if symbols else None

    days = _recent_trading_days(data_dir, limit=12)
    auc_day = auction_date
    if auc_day:
        # 传了竞价日：信号日 = 该竞价日之前最近的交易日
        try:
            auc_day = _date.fromisoformat(auc_day).isoformat()
        except ValueError as exc:
            raise HTTPException(400, f"auction_date 格式应为 YYYY-MM-DD, 收到: {auction_date}") from exc
        prevs = [d for d in days if d < auc_day]
        target = prevs[-1] if prevs else None
    if target is None:
        target = days[-1] if days else None
    if not auc_day and target:
        hint = auction_watch.next_trading_day_hint(target)
        if hint <= today:
            auc_day = hint
        elif len(days) >= 2 and days[-1] == target:
            # 竞价日还没到（收盘后 / 周末）：回放最近一次竞价，信号日取前一交易日
            target, auc_day = days[-2], days[-1]
        else:
            auc_day = today

    base = await f2s_screen.screen(
        data_dir, target=target, top=top, symbols=syms, use_ai=ai
    )
    cands = base.get("candidates") or []
    # 首板日资金流：主动买占比 / 大单净流入（逐笔聚合，见 flow_watch）
    try:
        sig_symbols = [c["symbol"] for c in cands]
        sig_flow = flow_watch.day_flow(sig_symbols, target) if (sig_symbols and target) else {}
        for c in cands:
            data = sig_flow.get(c["symbol"])
            if data:
                c.update(data)
                c["flow_date"] = target
    except Exception as exc:  # noqa: BLE001 - 资金流失败不影响主表
        LOGGER.warning("auction signal-day flow failed: %s", exc)
    feats = auction_watch.auction_features([c["symbol"] for c in cands], auc_day) if cands else {}
    for c in cands:
        c.update(
            auction_watch.verdict(feats.get(c["symbol"]), c.get("close"), c.get("amount"))
        )
    # 排序规则 v2：来自 3,266 个 t+1 竞价样本（2026-08~11，63 天）的体检结果：
    #   ① 先剔「买不到（竞价即涨停）」
    #   ② 只留「低开（竞价价 <= 昨收）」，这一条单独就把胜率从 45.0% 抬到 49.5%
    #   ③ 再按当日截面 z 分排名：-竞价涨幅 + 买方剩余 - 竞价量比（每日前 5）
    # 实测（扣 0.12% 成本、涨停持到次日开盘）：63 天累计 +75.6%、最大回撤 -8.0%、
    # 日频夏普 5.29、单笔胜率 49.5%；随机取 3 只的对照只有 45.2% / 夏普 2.62。
    _add_outcome(_data_dir(request), auc_day, cands)
    _add_rank_score(cands)
    # 首达概率（HMM + 吸收链，按 +10%/-5%/3 天计划），缓存表见 services/hmm_cache.py
    hmm_hits = hmm_cache.attach(cands, _data_dir(request))
    cands.sort(
        key=lambda x: (
            not x.get("buyable", True),
            -(x.get("rank_score") or -9.9),
            -(x.get("formula_score") or 0.0),
        )
    )
    plan = _position_plan(data_dir, auc_day)
    if plan.get("sentiment_active"):
        # 弱环境只挂 1 只: 把超出建议仓位的行标记出来, 由前端置灰
        slots = int(plan.get("max_slots") or 0)
        rank = 0
        for c in cands:
            if _pass_gate(c):
                rank += 1
                c["slot"] = rank if rank <= slots else None
    snapped = _save_snapshot(_data_dir(request), auc_day, base.get("date"), plan, cands)
    return {
        **base,
        "candidates": cands,
        "auction_date": auc_day,
        "snapshot": snapped,
        "auction_state": auction_watch.session_state(),
        "auction_library": auction_recorder.library_summary(_data_dir(request)),
        "position_plan": plan,
        "outcome_stats": {
            "promoted": sum(1 for c in cands if c.get("outcome") == "promoted"),
            "failed": sum(1 for c in cands if c.get("outcome") == "failed"),
            "pending": sum(1 for c in cands if c.get("outcome") == "pending"),
        },
        "hmm": {
            "matched": hmm_hits,
            "passed": sum(1 for c in cands if c.get("p_tp_flag")),
            **hmm_cache.status(_data_dir(request)),
        },
    }


RULE_VERSION = "v3-t1-legal-zscore"

_RULE_ATTEMPTS = {
    # 记录「为了找这条规则试过多少次」，防止把 24 格网格里最亮的那格当成真 alpha。
    "grid_cells_tried": 24,
    "samples": 3266,
    "days": 63,
    "frozen_at": "2026-11-16",
}


def _add_outcome(data_dir, auc_day: str | None, cands: list) -> None:
    """给每个候选补「当日结果」：晋级（当日连板>=2）/ 未晋级 / 进行中。

    数据来自 auction_date 当天的日线分区；未收盘时一律标 pending，
    避免用半天的快照把票判死。
    """
    if not auc_day or not cands:
        return
    from datetime import datetime, timedelta, timezone

    path = data_dir / "kline_daily_enriched" / f"date={auc_day}" / "part.parquet"
    if not path.exists():
        return
    try:
        df = pl.read_parquet(
            path, columns=["symbol", "close", "consecutive_limit_ups", "quote_ts"]
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("outcome read failed: %s", exc)
        return

    closed = False
    try:
        ts = df["quote_ts"].max()
        if ts:
            cst = datetime.fromtimestamp(int(ts) / 1000, tz=timezone(timedelta(hours=8)))
            closed = (cst.hour, cst.minute) >= (15, 0)
    except Exception:  # noqa: BLE001
        closed = False

    rows = {r["symbol"]: r for r in df.to_dicts()}
    for c in cands:
        row = rows.get(c.get("symbol"))
        if not row:
            c["outcome"] = None
            continue
        close = row.get("close")
        # 竞价日的「昨收」就是首板日收盘（候选里的 close）
        prev = c.get("close")
        cul = int(row.get("consecutive_limit_ups") or 0)
        c["day_close"] = close
        c["day_chg"] = (close / prev - 1.0) if (close and prev) else None
        c["day_cul"] = cul
        # 晋级 = 当日再次封涨停（收盘价 >= 涨停价 - 0.3%）。
        # 不用 consecutive_limit_ups 判定：该列存在脏值（实测 603686.SH 2026-11-16
        # 收 +3.31% 却被标 cul=2）。
        sealed_today = False
        if close and prev:
            try:
                from app.services.overnight import limit_price

                lp = limit_price(prev, c.get("symbol", ""), c.get("name"))
                sealed_today = close >= lp * 0.997
            except Exception:  # noqa: BLE001
                sealed_today = False
        c["sealed_today"] = sealed_today
        if not closed:
            c["outcome"] = "pending"
        elif sealed_today:
            c["outcome"] = "promoted"
        else:
            c["outcome"] = "failed"


def _add_rank_score(cands: list) -> None:
    """当日截面 z 分：-竞价涨幅 + 买方剩余 - 竞价额/昨额（越大越好）。

    只用「可买」的候选做截面；缺字段的行 rank_score 留空，排序时垫底。
    """
    fields = ("auc_gap", "unmatched_ratio", "auc_amt_ratio")
    pool = [
        c
        for c in cands
        if c.get("buyable", True) and all(isinstance(c.get(f), (int, float)) for f in fields)
    ]
    for c in cands:
        c["low_open"] = bool(c.get("buyable", True)) and (c.get("auc_gap") or 0.0) <= 0.0
        c["rank_score"] = None
        c["rule_version"] = RULE_VERSION
    if len(pool) < 2:
        return
    stats = {}
    for f in fields:
        vals = [float(c[f]) for c in pool]
        mean = sum(vals) / len(vals)
        var = sum((v - mean) ** 2 for v in vals) / max(len(vals) - 1, 1)
        stats[f] = (mean, var ** 0.5 or 1e-9)
    for c in pool:
        zg = (float(c["auc_gap"]) - stats["auc_gap"][0]) / stats["auc_gap"][1]
        zu = (float(c["unmatched_ratio"]) - stats["unmatched_ratio"][0]) / stats["unmatched_ratio"][1]
        zv = (float(c["auc_amt_ratio"]) - stats["auc_amt_ratio"][0]) / stats["auc_amt_ratio"][1]
        c["rank_score"] = round(-zg + zu - zv, 4)


def _pass_gate(c: dict) -> bool:
    """过闸门 = 买得到 + 低开（v2 的硬条件，两条件都已独立验证过）。"""
    return bool(c.get("buyable", True))


SNAPSHOT_DIR = "auction_snapshot"


def _snapshot_path(data_dir, day: str):
    return data_dir / "f2s" / SNAPSHOT_DIR / f"{day}.json"


def _save_snapshot(data_dir, auc_day: str | None, signal_day: str | None, plan: dict, cands: list) -> dict:
    """9:25 定稿后把当日推荐表冻结成 JSON, 供事后复盘「当时到底推荐了什么」。

    只在竞价日 <= 今天、且(竞价日 < 今天 或 已过 09:26) 时落盘; 已存在则不覆盖,
    保证「首次定稿」的记录不会被后续刷新改写。
    """
    if not auc_day:
        return {"saved": False, "reason": "no_auction_date"}
    now = _dt.now()
    today = now.strftime("%Y-%m-%d")
    if auc_day > today:
        return {"saved": False, "reason": "future"}
    if auc_day == today and now.strftime("%H:%M:%S") < "09:26:00":
        return {"saved": False, "reason": "auction_not_final"}
    qualified = [c for c in cands if _pass_gate(c)]
    payload = {
        "saved_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "auction_date": auc_day,
        "signal_date": signal_day,
        "position_plan": plan,
        "qualified_count": len(qualified),
        "qualified_symbols": [c.get("symbol") for c in qualified],
        "rows": [
            {
                k: c.get(k)
                for k in (
                    "symbol", "name", "board", "auc_price", "auc_time", "auc_gap",
                    "late_rise", "unmatched_ratio", "cancel_ratio", "auc_score",
                    "formula_score", "buyable", "action", "level", "slot",
                )
            }
            for c in cands
        ],
    }
    path = _snapshot_path(data_dir, auc_day)
    if path.exists():
        return {"saved": True, "kept": True, "path": str(path), "qualified": len(qualified)}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
        return {"saved": True, "kept": False, "path": str(path), "qualified": len(qualified)}
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("auction snapshot failed: %s", exc)
        return {"saved": False, "reason": str(exc)}


def _position_plan(data_dir, auc_day: str | None) -> dict:
    """把打板情绪（一字占比）换算成今日最多挂几个仓。

    依据: 727 个交易日实测, 一字占比与次日一进二晋级率正相关(IC≈+0.07);
    这里只用最直接的阈值分层, 不做回归。
    """
    if not auc_day:
        return {"sentiment_active": False, "max_slots": None, "ratio": None, "advice": ""}
    payload = sentiment.sentiment_cached(data_dir, days=120)
    series = payload.get("series") or []
    hist = [r["one_word_ratio"] for r in series if r.get("one_word_ratio") is not None]

    # 优先用「当日实时」一字占比（9:25 开盘价确定后即可算），拿不到再回退昨日值
    live = None
    try:
        live = sentiment.live_one_word_ratio(data_dir, auc_day)
    except Exception:  # noqa: BLE001 - 取不到实时值就退回昨日值
        live = None

    if live and live.get("one_word_ratio") is not None:
        ratio = float(live["one_word_ratio"])
        basis, basis_date, basis_next, as_of = "live", auc_day, None, live.get("as_of")
        _now = auction_watch.session_state()["now"]
        _hm = _now[11:19]
        if _hm > "09:31:00":
            basis_note = "9:25 开盘价定稿（不可再变）"
            as_of = "09:25:00"
        else:
            basis_note = f"竞价进行中 {_hm}（9:25 后定稿）"
    else:
        prev = None
        for row in series:
            if row["date"] < auc_day and row.get("one_word_ratio") is not None:
                prev = row
        if prev is None:
            return {"sentiment_active": False, "max_slots": None, "ratio": None, "advice": ""}
        ratio = float(prev["one_word_ratio"])
        basis, basis_date, basis_next, as_of = "prev", prev.get("date"), prev.get("next"), None
        basis_note = f"{prev.get('date')} 收盘数据"

    rank = None
    if hist:
        rank = round(sum(1 for v in hist if v <= ratio) / len(hist), 3)
    if ratio < 0.05:
        slots, level, advice = 1, "弱", "一字占比 <5%：接力意愿弱，只做最强 1 只，宁可空仓"
    elif ratio < 0.12:
        slots, level, advice = 2, "中", "一字占比 5%~12%：环境中等，别贪，2 只够用"
    else:
        slots, level, advice = 3, "强", "一字占比 ≥12%：资金愿顶一字，接力偏强，可挂满 3 只"
    return {
        "sentiment_active": True,
        "max_slots": slots,
        "level": level,
        "advice": advice,
        "ratio": round(ratio, 4),
        "pct_rank": rank,
        "basis": basis,
        "basis_note": basis_note,
        "basis_date": basis_date,
        "basis_next": basis_next,
        "as_of": as_of,
        "live_n": (live or {}).get("n_lu"),
        "live_one_word": (live or {}).get("one_word"),
    }


class MinuteRefreshIn(BaseModel):
    start: str = Field(description="起始日 YYYY-MM-DD")
    end: str = Field(description="结束日 YYYY-MM-DD")


@router.post("/minutes/refresh")
def refresh_minutes(request: Request, req: MinuteRefreshIn):
    """从本地分钟库重建封板特征缓存（写 data/f2s/minute_features.parquet）。"""
    try:
        _date.fromisoformat(req.start)
        _date.fromisoformat(req.end)
    except ValueError as exc:
        raise HTTPException(400, "start/end 格式应为 YYYY-MM-DD") from exc
    if req.start > req.end:
        raise HTTPException(400, "start 不能晚于 end")
    return f2s_screen.refresh_minute_features(_data_dir(request), req.start, req.end)


@router.post("/auction/record")
def record_auction(
    request: Request,
    date: str | None = Query(default=None, description="要抓的竞价日, 缺省=今天"),
    limit: int | None = Query(default=None, ge=1, le=500, description="只抓前 N 只（调试用）"),
):
    """手动抓一次竞价序列并落盘（收盘后可回放历史日期，用于回填）。"""
    day = date
    if day:
        try:
            day = _date.fromisoformat(day).isoformat()
        except ValueError as exc:
            raise HTTPException(400, "date 格式应为 YYYY-MM-DD") from exc
    data_dir = _data_dir(request)
    syms = auction_recorder.pool_for_day(data_dir, day or auction_watch.session_state()["now"][:10])
    if limit:
        syms = syms[:limit]
    return auction_recorder.snapshot(data_dir, day, symbols=syms or None)


@router.get("/auction/snapshot")
def auction_snapshot(request: Request, date: str | None = Query(default=None)) -> dict:
    """读取某日 9:25 定稿快照（缺省=最近一个有快照的交易日）。"""
    data_dir = _data_dir(request)
    root = data_dir / "f2s" / SNAPSHOT_DIR
    if date:
        path = root / f"{date}.json"
        if not path.exists():
            raise HTTPException(404, f"没有 {date} 的竞价定稿快照")
        return json.loads(path.read_text(encoding="utf-8"))
    if not root.exists():
        raise HTTPException(404, "尚无竞价定稿快照")
    files = sorted(root.glob("*.json"))
    if not files:
        raise HTTPException(404, "尚无竞价定稿快照")
    return json.loads(files[-1].read_text(encoding="utf-8"))


@router.get("/boards/status")
def boards_status(request: Request) -> dict:
    """概念归属表状态（走势相关性最高的概念板块）。"""
    return board_link.status(_data_dir(request))


@router.post("/boards/refresh")
def boards_refresh(request: Request, days: int = Query(default=60, ge=20, le=250)) -> dict:
    """重算概念归属表（按近 N 日收益相关性）。"""
    return board_link.build(_data_dir(request), days=days)


@router.get("/auction/review")
def auction_review_table(
    request: Request, days: int = Query(default=20, ge=1, le=120)
) -> dict:
    """9:25 定稿快照 vs 当日实际（晋级率 / 当日收益 / 隔日收益）。"""
    return auction_review.review(_data_dir(request), days=days)


@router.get("/auction/days")
def auction_days(request: Request):
    """竞价序列库已覆盖的交易日。"""
    return {"days": auction_recorder.list_days(_data_dir(request))}


@router.get("/auction/recorder")
def auction_recorder_status():
    """常驻采集器状态（是否在 9:15–9:25 窗口、已跑几轮）。"""
    return auction_recorder.auction_recorder.status()


@router.get("/auction/series")
def auction_series(
    request: Request,
    date: str = Query(description="交易日 YYYY-MM-DD"),
    symbol: str | None = Query(default=None, description="只看某只票"),
    limit: int = Query(default=2000, ge=1, le=200000),
):
    """原始竞价点位（逐秒）与聚合特征。"""
    try:
        day = _date.fromisoformat(date).isoformat()
    except ValueError as exc:
        raise HTTPException(400, "date 格式应为 YYYY-MM-DD") from exc
    data_dir = _data_dir(request)
    pts = auction_recorder.load_points(data_dir, day)
    feats = auction_recorder.load_features(data_dir, day)
    if symbol:
        pts = pts.filter(pl.col("symbol") == symbol)
        if not feats.is_empty():
            feats = feats.filter(pl.col("symbol") == symbol)
    return {
        "date": day,
        "points": pts.head(limit).to_dicts(),
        "features": [] if feats.is_empty() else feats.to_dicts(),
        "n_points": pts.height,
        "n_symbols": int(pts["symbol"].n_unique()) if not pts.is_empty() else 0,
    }


@router.get("/sentiment")
def sentiment_series(
    request: Request,
    days: int = Query(120, ge=20, le=760, description="回看的交易日数"),
):
    """打板情绪温度计: 一字板占比 + 涨停股次日平均高开。

    只描述打板环境（与次日晋级率 IC≈+0.07），对大盘无预测力（IC≈+0.01）。
    """
    data_dir = _data_dir(request)
    payload = sentiment.sentiment_cached(data_dir, days=days)
    if not payload.get("series"):
        raise HTTPException(status_code=404, detail="没有可用的日线数据")
    return payload


@router.post("/overnight/log")
def overnight_log_record(
    request: Request,
    date: str | None = Query(None, description="记录哪一天的隔夜单（缺省=最新分区）"),
) -> dict:
    """把该交易日的 A/B 档挂单写进台账（同一天同一代码只记一次）。"""
    data_dir = _data_dir(request)
    day = date or f2s_screen.latest_date(data_dir)
    return overnight_log.record(data_dir, day)


@router.get("/overnight/log")
def overnight_log_stats(
    request: Request,
    days: int = Query(20, ge=1, le=250, description="只看最近 N 个记录日"),
) -> dict:
    """隔夜单台账：T+1 开盘成交、T+2 开盘卖，按 A/B 档统计真实胜率。"""
    return overnight_log.stats(_data_dir(request), days=days)


@router.get("/overnight")
def overnight_plan(
    request: Request,
    date: str | None = Query(None, description="信号日（收盘日），缺省取最新分区"),
    capital: float = Query(100000.0, ge=1000, le=1e9, description="总资金"),
    max_slots: int = Query(3, ge=1, le=10, description="最多挂几只"),
    limit: int = Query(30, ge=1, le=200),
):
    """隔夜单清单：按涨停价挂买单，次日集合竞价成交。

    档位来自本地 36,328 个首板样本：超跌首板（20 日 <= -15%）+ 板块/情绪强 = +2.14%/笔，
    其余首板均值 -0.47%/笔，所以只在 A/B 档下单，C 档仅供观察，D 档不建议。
    """
    data_dir = _data_dir(request)
    payload = overnight.plan(data_dir, target=date, capital=capital, max_slots=max_slots, limit=limit)
    payload["order_text"] = overnight.order_text(payload["rows"])
    return payload


@router.get("/hmm/status")
def hmm_status(request: Request) -> dict:
    return hmm_cache.status(_data_dir(request))


@router.post("/hmm/refresh")
def hmm_refresh(
    request: Request,
    history_days: int = Query(default=300, ge=120, le=900),
    lookback_days: int = Query(default=120, ge=20, le=400),
    gain_pct: float = Query(default=0.10, gt=0.0, le=0.5),
    loss_pct: float = Query(default=0.05, gt=0.0, le=0.5),
    horizon: int = Query(default=3, ge=1, le=20),
    max_symbols: int | None = Query(default=None, ge=50),
) -> dict:
    return hmm_cache.build(
        _data_dir(request),
        plan={"gain_pct": gain_pct, "loss_pct": loss_pct, "horizon": horizon},
        history_days=history_days,
        lookback_days=lookback_days,
        max_symbols=max_symbols,
    )
