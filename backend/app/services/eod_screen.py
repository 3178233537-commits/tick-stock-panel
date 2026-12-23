"""尾盘选股（14:30 海选）+ 尾盘集合竞价重排（14:57–15:00）。

与早盘一进二是**两套独立逻辑**，分数也分开：
  * 早盘：昨日首板 → 开盘竞价（9:15–9:25）强度 → 一进二
  * 尾盘：今日 4 策略海选 → 收盘竞价（14:57–15:00）强度 → 次日溢价

四个子策略对应设计图里的四个页签：
  次日大波动 / 加速上涨 / 创业板尾盘突破 / 启动点

尾盘竞价指标直接来自 eltdx 协议 0x056a 的收盘竞价段（14:57–15:00），
与早盘共用数据源但**不复用早盘的阈值和分数**。
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import polars as pl

from app.services import ai_provider, f2s_screen, flow_watch

log = logging.getLogger(__name__)

# 收盘竞价（14:57–15:00）
_CLOSE_AUC_START = "14:57:00"
_CLOSE_AUC_END = "14:59:59"
_TTL_LIVE = 20.0
_TTL_HISTORY = 3600.0

STRATEGIES: dict[str, dict[str, str]] = {
    "big_move": {
        "name": "次日大波动",
        "desc": "博弈隔夜消息/隔日溢价，偏好弹性标的：振幅大、盘子不大、尾盘有量。",
    },
    "accel": {
        "name": "加速上涨",
        "desc": "趋势加速：均线多头 + 量能持续放大 + 当日温和收涨。",
    },
    "gem_breakout": {
        "name": "创业板尾盘突破",
        "desc": "创业板 20cm 专抓：尾盘放量突破 20 日高点。",
    },
    "startup": {
        "name": "启动点",
        "desc": "低位首启：平台整理后首次放量突破 60 日高点。",
    },
}

_CACHE: dict[tuple[str, tuple[str, ...]], tuple[float, dict[str, dict[str, Any]]]] = {}
_CACHE_LOCK = threading.Lock()


# ---------------------------------------------------------------- 基础面板


def _panel(data_dir: Path, target: str) -> pl.DataFrame:
    """复用早盘的一进二面板（已含 ma/rsi/atr/振幅/流通市值/板块）。"""
    df = f2s_screen._panel(data_dir, target)  # noqa: SLF001 - 同包复用
    if df.is_empty():
        return df
    by = pl.col("symbol")
    return df.with_columns(
        pl.col("close").rolling_mean(5).over(by).alias("ma5"),
        pl.col("close").rolling_mean(10).over(by).alias("ma10"),
        pl.col("close").rolling_mean(20).over(by).alias("ma20"),
        pl.col("high").rolling_max(20).over(by).alias("h20"),
        pl.col("high").rolling_max(20).over(by).shift(1).over(by).alias("h20p"),
        pl.col("high").rolling_max(60).over(by).shift(1).over(by).alias("h60p"),
        pl.col("low").rolling_min(5).over(by).alias("low5"),
        (pl.col("close") / pl.col("prev_close") - 1).alias("change_pct"),
        ((pl.col("high") - pl.col("low")) / pl.col("close")).alias("amp_pct"),
        (pl.col("close") / pl.col("open") - 1).alias("intraday"),
    )


def _pattern_text(r: dict) -> str:
    """K 线形态短标签（锤子/长下影/阳包阴/收盘位置），来自 patterns 模块口径。"""
    tags: list[str] = []
    if r.get("hammer"):
        tags.append("锤子")
    elif r.get("long_lower_shadow"):
        tags.append("长下影")
    if r.get("engulfing"):
        tags.append("阳包阴")
    cpos = r.get("close_position")
    if isinstance(cpos, (int, float)):
        if cpos >= 0.85:
            tags.append("收最高")
        elif cpos <= 0.15:
            tags.append("收最低")
    return "·".join(tags)


def _bands(row: dict[str, Any]) -> dict[str, float]:
    """买点/卖点/支撑/压力/止损（设计图里的价格带）。"""
    close = float(row.get("close") or 0.0)
    low5 = float(row.get("low5") or close)
    h20 = float(row.get("h20") or close)
    if close <= 0:
        return {}
    return {
        "buy_lo": round(close * 0.99, 2),
        "buy_hi": round(close * 1.008, 2),
        "sell_lo": round(max(h20, close) * 1.01, 2),
        "sell_hi": round(max(h20, close) * 1.05, 2),
        "support": round(min(low5, close) * 0.995, 2),
        "resist": round(h20, 2),
        "stop": round(min(low5, close) * 0.975, 2),
    }


def _hit_big_move(r: dict[str, Any]) -> tuple[bool, float, list[str]]:
    notes: list[str] = []
    ok = False
    if (r.get("amplitude") or 0) >= 0.04:
        ok = True
        notes.append(f"振幅 {r['amplitude'] * 100:.1f}%")
    if (r.get("float_mv_yi") or 999) <= 150:
        notes.append(f"流通 {r['float_mv_yi']:.0f} 亿")
    if (r.get("vol_ratio_5d") or 0) >= 1.2:
        notes.append(f"量比 {r['vol_ratio_5d']:.2f}")
    if (r.get("consecutive_limit_ups") or 0) >= 1:
        return False, 0.0, ["已涨停，尾盘不追"]
    if (r.get("amplitude") or 0) < 0.05:
        return False, 0.0, ["振幅不足 5%"]
    if (r.get("vol_ratio_5d") or 0) < 1.3:
        return False, 0.0, ["量比不足 1.3"]
    if (r.get("turnover_rate") or 0) < 4:
        return False, 0.0, ["换手不足 4%"]
    if (r.get("float_mv_yi") or 999) > 150:
        return False, 0.0, ["流通盘偏大"]
    score = 0.0
    score += min(40.0, (r.get("amplitude") or 0) * 400)
    score += min(25.0, (r.get("vol_ratio_5d") or 0) * 10)
    score += max(0.0, 20.0 - abs((r.get("float_mv_yi") or 100) - 60) / 5)
    score += max(0.0, 15.0 - abs((r.get("change_pct") or 0) - 0.03) * 300)
    return ok, round(score, 1), notes


def _hit_accel(r: dict[str, Any]) -> tuple[bool, float, list[str]]:
    notes: list[str] = []
    ma5, ma10, ma20 = r.get("ma5"), r.get("ma10"), r.get("ma20")
    if not (ma5 and ma10 and ma20):
        return False, 0.0, ["均线缺失"]
    if not (ma5 > ma10 > ma20):
        return False, 0.0, ["均线非多头"]
    chg = r.get("change_pct") or 0
    if chg <= 0.005 or chg >= 0.095:
        return False, 0.0, [f"涨幅 {chg * 100:.1f}% 不在 0.5%~9.5%"]
    if (r.get("consecutive_limit_ups") or 0) >= 1:
        return False, 0.0, ["已涨停"]
    vma = r.get("vma5") or 0
    if vma and (r.get("volume") or 0) / vma < 1.1:
        return False, 0.0, ["量能未放大"]
    notes += [f"涨幅 {chg * 100:.1f}%", f"量比 {(r.get('volume') or 0) / vma:.2f}"]
    if (r.get("mom_5d") or 0) > 0.05:
        notes.append(f"5日 {r['mom_5d'] * 100:.1f}%")
    score = 50.0
    score += min(25.0, ((r.get("volume") or 0) / vma - 1) * 25)
    score += min(25.0, (r.get("mom_5d") or 0) * 100)
    return True, round(score, 1), notes


def _hit_gem(r: dict[str, Any]) -> tuple[bool, float, list[str]]:
    sym = r.get("symbol") or ""
    if not sym.startswith(("300", "301")):
        return False, 0.0, []
    h20p, close = r.get("h20p"), r.get("close")
    if not (h20p and close):
        return False, 0.0, []
    if close < h20p:  # 突破「不含今日」的近 20 日高点
        return False, 0.0, [f"未破20日高 {h20p:.2f}"]
    if (r.get("consecutive_limit_ups") or 0) >= 1:
        return False, 0.0, ["已涨停"]
    vr = r.get("vol_ratio_5d") or 0
    if vr < 1.5:
        return False, 0.0, [f"量比 {vr:.2f} < 1.5"]
    notes = [f"破20日高 {h20p:.2f}", f"量比 {vr:.2f}"]
    score = 55.0 + min(25.0, vr * 8) + min(20.0, (r.get("turnover_rate") or 0))
    return True, round(score, 1), notes


def _hit_startup(r: dict[str, Any]) -> tuple[bool, float, list[str]]:
    h60p, close = r.get("h60p"), r.get("close")
    if not (h60p and close):
        return False, 0.0, []
    if close < h60p * 0.995:
        return False, 0.0, [f"未破60日高 {h60p:.2f}"]
    vma = r.get("vma5") or 0
    if not vma or (r.get("volume") or 0) / vma < 1.4:
        return False, 0.0, ["量能不足"]
    if (r.get("consecutive_limit_ups") or 0) >= 1:
        return False, 0.0, ["已涨停"]
    # 平台：近 20 日振幅收敛
    if (r.get("amp_pct") or 0) > 0.12:
        return False, 0.0, [f"当日振幅 {r['amp_pct'] * 100:.1f}% 偏大"]
    notes = [f"破60日高 {h60p:.2f}", f"量比 {(r.get('volume') or 0) / vma:.2f}"]
    score = 60.0 + min(25.0, ((r.get("volume") or 0) / vma - 1) * 20)
    score += max(0.0, 15.0 - abs((r.get("change_pct") or 0) - 0.05) * 200)
    return True, round(score, 1), notes


_HITTERS = {
    "big_move": _hit_big_move,
    "accel": _hit_accel,
    "gem_breakout": _hit_gem,
    "startup": _hit_startup,
}


# ------------------------------------------------------- 尾盘集合竞价特征


def _close_features(points, day_volume: float | None) -> dict[str, Any] | None:
    """14:57–15:00 收盘竞价：成交量占比 / 抬升 / 盘口差 / 撤单 / 振幅。"""
    seg = [p for p in points if _CLOSE_AUC_START <= p.time_label <= _CLOSE_AUC_END]
    if len(seg) < 3:
        return None
    first, last = seg[0], seg[-1]
    matched = float(last.matched_volume or 0.0)          # 累计，单位手
    unmatched = float(last.unmatched_volume or 0.0)      # 瞬时，单位手
    direction = float(last.unmatched_direction_raw or 0)
    umax = max(float(p.unmatched_volume or 0.0) for p in seg) or 0.0
    hi = max(float(p.price or 0.0) for p in seg)
    lo = min(float(p.price or 0.0) for p in seg if p.price)
    price0 = float(first.price or 0.0)
    # 两边单位都是「手」：确认过 amount/(volume*close)≈100，日线 volume 是手，竞价 matched_volume 也是手
    vol_ratio = (matched / day_volume) if (day_volume and day_volume > 0) else None
    return {
        "c_auc_price": round(float(last.price or 0.0), 3),
        "c_auc_time": last.time_label,
        "c_auc_vol": round(matched, 0),
        "c_auc_amt": round(float(last.matched_amount_estimated or 0.0), 0),
        "c_auc_vol_ratio": vol_ratio,
        "c_auc_rise": (float(last.price) / price0 - 1.0) if price0 else None,
        "c_auc_unmatched_ratio": (unmatched * direction / matched) if matched > 0 else None,
        "c_auc_cancel_ratio": ((umax - unmatched) / umax) if umax > 0 else None,
        "c_auc_range_pct": ((hi - lo) / price0) if price0 and hi else None,
        "c_auc_points": len(seg),
        # 尾盘抢筹金额（万元）＝ 竞价已成交 + 未匹配买盘（卖方剩余时只算成交）
        "c_bid_total_wan": (
            float(last.matched_amount_estimated or 0.0)
            + (unmatched * 100.0 * float(last.price or 0.0) if direction > 0 else 0.0)
        ) / 1e4,
    }


def _score_close(f: dict[str, Any] | None) -> tuple[float, str, str]:
    """收盘竞价打分（0–100，独立于早盘的 auc_score）。

    阈值来自 2026-11-06 全市场 240 只随机样本的实测分位：
      竞价量占全天比  p10 0.42% / p50 0.80% / p90 1.44%
      竞价内抬升      p50 0.00%  / p90 0.21%
      买方剩余        p50 6.3%   / p90 72%
      竞价内振幅      p50 0.15%  / p90 0.46%
    """
    if not f:
        return 0.0, "无竞价数据", "none"
    vr = f.get("c_auc_vol_ratio")
    rise = f.get("c_auc_rise") or 0.0
    unm = f.get("c_auc_unmatched_ratio") or 0.0
    cancel = f.get("c_auc_cancel_ratio")
    rng = f.get("c_auc_range_pct") or 0.0
    score = 0.0
    notes: list[str] = []
    # ① 量能占比（最核心）
    if vr is not None:
        if vr >= 0.025:
            score += 40; notes.append(f"尾盘竞价量占全天 {vr * 100:.2f}%（极强）")
        elif vr >= 0.016:
            score += 33; notes.append(f"尾盘竞价量占全天 {vr * 100:.2f}%（强）")
        elif vr >= 0.011:
            score += 24; notes.append(f"尾盘竞价量占全天 {vr * 100:.2f}%（偏高）")
        elif vr >= 0.008:
            score += 15
        elif vr >= 0.005:
            score += 8
        else:
            score += 2; notes.append(f"尾盘竞价量仅 {vr * 100:.2f}%（清淡）")
    # ② 价格抬升：温和抢筹最好，脉冲拉抬扣分
    if 0.002 <= rise <= 0.015:
        score += 25; notes.append(f"竞价抬升 {rise * 100:.2f}%（温和抢筹）")
    elif rise > 0.03:
        score += 8; notes.append(f"竞价脉冲 {rise * 100:.2f}%（防诱多）")
    elif rise > 0.0005:
        score += 16
    elif rise >= -0.002:
        score += 10
    else:
        score += 4; notes.append(f"竞价回落 {rise * 100:.2f}%")
    # ③ 盘口差（买方剩余）
    if unm > 0.7:
        score += 22; notes.append(f"买方剩余 {unm * 100:.0f}%")
    elif unm > 0.3:
        score += 17; notes.append(f"买方剩余 {unm * 100:.0f}%")
    elif unm > 0.05:
        score += 9
    elif unm > 0:
        score += 4
    else:
        score += 1; notes.append("卖方剩余")
    # ④ 稳定性
    if cancel is not None and cancel <= 0.3:
        score += 6
    if rng <= 0.002:
        score += 5
    elif rng >= 0.01:
        score -= 5; notes.append(f"竞价内振幅 {rng * 100:.1f}%（不稳）")
    score = max(0.0, min(100.0, score))

    if vr is not None and vr < 0.005 and rise > 0.008:
        return round(score, 1), "无量拉抬（诱多风险）", "bad"
    if vr is not None and vr >= 0.016 and unm > 0.3:
        return round(score, 1), "尾盘抢筹（量价配合）", "strong"
    if unm > 0.3:
        return round(score, 1), "买方剩余偏强", "ok"
    if rise < -0.003:
        return round(score, 1), "尾盘走弱", "weak"
    return round(score, 1), "中性", "weak"


def _fetch_close_features(symbols: list[str], day: str | None) -> dict[str, dict[str, Any]]:
    key = (day or "live", tuple(sorted(symbols)))
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < (_TTL_LIVE if day is None or day >= _today() else _TTL_HISTORY):
            return hit[1]
    out: dict[str, dict[str, Any]] = {}
    try:
        from app.plugins.eltdx.client import EltdxClient

        client = EltdxClient()
        try:
            series = client.auction_series(symbols, day)
        finally:
            client.close()
        for sym, pts in (series or {}).items():
            out[sym] = {"points": pts}
    except Exception as exc:  # noqa: BLE001 - 取不到就降级，不影响出表
        log.warning("eod close-auction fetch failed: %s", exc)
    with _CACHE_LOCK:
        _CACHE[key] = (now, out)
    return out


def _today() -> str:
    from app.services.auction_watch import _now_cn  # noqa: PLC2701 - 复用同一时区实现

    return _now_cn().date().isoformat()


# ---------------------------------------------------------------- 主流程


async def screen(
    data_dir: Path,
    *,
    target: str | None = None,
    strategies: list[str] | None = None,
    top: int = 30,
    symbols: list[str] | None = None,
    use_ai: bool = False,
    auction_top: int = 40,
) -> dict[str, Any]:
    day = target or f2s_screen.latest_date(data_dir)
    if not day:
        return {"date": None, "candidates": [], "strategies": STRATEGIES}
    df = _panel(data_dir, day)
    if df.is_empty():
        return {"date": day, "candidates": [], "strategies": STRATEGIES}

    picks = strategies or list(STRATEGIES)
    cur = df.filter(pl.col("date").cast(pl.Utf8) == day)
    if symbols:
        cur = cur.filter(pl.col("symbol").is_in(symbols))
    # 去掉 ST / 停牌 / 无成交
    cur = cur.filter(
        (pl.col("volume") > 0)
        & (pl.col("amount") > 2e7)
        & (~pl.col("name").fill_null("").str.contains("ST"))
    )

    rows: list[dict[str, Any]] = []
    for r in cur.iter_rows(named=True):
        hits: list[dict[str, Any]] = []
        for sid in picks:
            fn = _HITTERS.get(sid)
            if not fn:
                continue
            ok, score, notes = fn(r)
            if ok:
                hits.append({"id": sid, "name": STRATEGIES[sid]["name"], "score": score, "notes": notes})
        if not hits:
            continue
        best = max(hits, key=lambda h: h["score"])
        item = {
            "symbol": r["symbol"],
            "name": r.get("name"),
            "board": r.get("board") or "",
            "board_lu": int(r.get("board_lu") or 0),
            "board_ret": r.get("board_ret"),
            "board_heat": r.get("board_heat"),
            "board_rank": r.get("board_rank"),
            "market": (r["symbol"].split(".")[-1] if "." in r["symbol"] else ""),
            "close": round(float(r["close"]), 2),
            "change_pct": round(float(r.get("change_pct") or 0.0), 4),
            "turnover_rate": round(float(r.get("turnover_rate") or 0.0), 2),
            "float_mv_yi": round(float(r.get("float_mv_yi") or 0.0), 1),
            "amount_yi": round(float(r.get("amount") or 0.0) / 1e8, 2),
            "volume": float(r.get("volume") or 0.0),
            "amplitude": round(float(r.get("amplitude") or 0.0), 4),
            "vol_ratio_5d": round(float(r.get("vol_ratio_5d") or 0.0), 2),
            "hits": hits,
            "strategy": best["name"],
            "strategy_ids": [h["id"] for h in hits],
            "formula_score": round(float(best["score"]), 1),
            "notes": best["notes"],
            "close_position": round(float(r.get("close_position") or 0.0), 3),
            "pattern_label": _pattern_text(r),
        }
        item.update(_bands(r))
        rows.append(item)

    rows.sort(key=lambda x: -x["formula_score"])

    # 每个子策略单独成组（页签），互不混合
    groups: dict[str, list[dict]] = {}
    for sid in picks:
        sub = [r for r in rows if sid in r["strategy_ids"]]
        sub.sort(key=lambda x: -next((h["score"] for h in x["hits"] if h["id"] == sid), 0.0))
        groups[sid] = sub[: max(top, 15)]

    union: dict[str, dict] = {r["symbol"]: r for r in rows[: max(auction_top, top)]}
    for g in groups.values():
        for r in g:
            union.setdefault(r["symbol"], r)
    feats = _fetch_close_features(list(union), day) if union else {}
    for r in union.values():
        raw = feats.get(r["symbol"]) or {}
        f = _close_features(raw.get("points") or [], r.get("volume"))
        r.update(f or {})
        score, label, level = _score_close(f)
        r["c_score"] = score
        r["c_label"] = label
        r["c_level"] = level

    def _sorter(x: dict) -> tuple[float, float]:
        return (-(x.get("c_score") or 0.0), -(x.get("formula_score") or 0.0))

    ratios = sorted(
        (r["c_auc_vol_ratio"] for r in union.values() if r.get("c_auc_vol_ratio") is not None)
    )
    if ratios:
        import bisect

        for r in union.values():
            v = r.get("c_auc_vol_ratio")
            if v is None:
                continue
            r["c_pct"] = round(bisect.bisect_right(ratios, v) / len(ratios), 3)

    # 资金流：逐笔成交聚合的「主动买占比 / 大单净流入」（见 flow_watch）
    try:
        flow = flow_watch.day_flow(list(union), day)
        for sym, data in flow.items():
            if sym in union:
                union[sym].update(data)
                union[sym]["flow_date"] = day
    except Exception as exc:  # noqa: BLE001 - 资金流失败不影响出表
        log.warning("eod flow failed: %s", exc)

    merged = sorted(union.values(), key=_sorter)[:top]
    if use_ai:
        try:
            await _ai_review(merged, day)
        except Exception as exc:  # noqa: BLE001 - AI 失败不影响出表
            log.warning("eod ai review failed: %s", exc)

    for i, c in enumerate(merged, 1):
        c["rank"] = i
    for sid, lst in groups.items():
        lst.sort(key=_sorter)
        for i, c in enumerate(lst, 1):
            c["group_rank"] = i

    return {
        "date": day,
        "strategies": STRATEGIES,
        "selected": picks,
        "market": _market_brief(df, day),
        "candidates": merged,
        "groups": groups,
        "ai_used": any(c.get("ai_score") is not None for c in merged),
    }


def _market_brief(df: pl.DataFrame, day: str) -> dict[str, Any]:
    cur = df.filter(pl.col("date").cast(pl.Utf8) == day)
    if cur.is_empty():
        return {}
    return {
        "mkt_lu": int((cur["consecutive_limit_ups"] >= 1).sum()),
        "mkt_height": int(cur["consecutive_limit_ups"].max() or 0),
        "mkt_up_ratio": round(float((cur["close"] > cur["prev_close"]).sum()) / max(cur.height, 1), 4),
        "mkt_count": int(cur.height),
    }


_AI_SYSTEM = (
    "你是A股尾盘打板交易员，只做客观复核，不承诺收益。"
    "给你一批「今日 14:57–15:00 收盘集合竞价」的候选股，你要判断它们是「真承接」还是「诱多」。"
    "判断依据只有四类：题材/板块、资金结构（尾盘竞价量占全天比、盘口买卖剩余、撤单率）、"
    "图形结构（是否突破、位置高低）、竞价强弱（抬升幅度是温和还是脉冲）。"
    "只输出 JSON 数组，不要任何解释文字。"
)


async def _ai_review(rows: list[dict[str, Any]], day: str) -> None:
    if not rows:
        return
    payload = [
        {
            "code": r["symbol"],
            "name": r.get("name"),
            "board": r.get("board"),
            "change_pct": round((r.get("change_pct") or 0) * 100, 2),
            "turnover": r.get("turnover_rate"),
            "float_mv_yi": r.get("float_mv_yi"),
            "close_auc_vol_ratio": round((r.get("c_auc_vol_ratio") or 0) * 100, 2),
            "close_auc_rise": round((r.get("c_auc_rise") or 0) * 100, 2),
            "close_auc_unmatched": round((r.get("c_auc_unmatched_ratio") or 0) * 100, 1),
            "close_auc_cancel": round((r.get("c_auc_cancel_ratio") or 0) * 100, 1),
            "strategy": r.get("strategy"),
            "formula_score": r.get("formula_score"),
            "close_auc_score": r.get("c_score"),
            "rules_hit": r.get("notes"),
        }
        for r in rows[:15]
    ]
    user = (
        f"日期 {day}，收盘竞价批次。逐只给 0-100 的 ai_score（越高越可信）与 label"
        f"（三选一：真承接 / 中性 / 诱多风险），reason 不超过 40 字，必须引用数字。\n"
        f"数据：{_json(payload)}"
    )
    if not ai_provider.ai_configured():
        return
    text = await ai_provider.generate_ai_text(
        [
            {"role": "system", "content": _AI_SYSTEM},
            {"role": "user", "content": user},
        ],
        temperature=0.2,
        max_tokens=2000,
        timeout=120.0,
    )
    parsed = _parse_ai(text)
    by_code = {str(x.get("code", "")).upper(): x for x in parsed}
    for r in rows:
        hit = by_code.get(r["symbol"].upper())
        if not hit:
            continue
        r["ai_score"] = hit.get("ai_score")
        r["ai_label"] = hit.get("label")
        r["ai_reason"] = hit.get("reason")
        if isinstance(r.get("ai_score"), (int, float)):
            r["final_score"] = round(0.5 * float(r["ai_score"]) + 0.5 * float(r.get("c_score") or 0), 1)


def _json(obj: Any) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False, default=str)


def _parse_ai(text: str) -> list[dict[str, Any]]:
    import json
    import re

    if not text:
        return []
    m = re.search(r"\[[\s\S]*\]", text)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    return [x for x in data if isinstance(x, dict)]
