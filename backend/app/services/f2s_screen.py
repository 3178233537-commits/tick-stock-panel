"""杀手锏（原「一进二」）· 竞价前选股（服务层）。

把 `.tools/f2s_screen.py` 的离线研究逻辑收进面板：
  昨日首板 → 公式分（含分钟级封板强度）→ DeepSeek 复核 → 候选表。

分钟特征来自 `data<sep>f2s<sep>minute_features.parquet`（由
`refresh_minute_features()` 从 `data/kline_minute` 构建）；缺失时优雅降级，
只是少几项加分，不影响出表。
"""

from __future__ import annotations

import json
import logging
from datetime import date as _date
from datetime import timedelta
from pathlib import Path
from typing import Any

import polars as pl

from app.services import ai_provider

log = logging.getLogger(__name__)

LOOKBACK = 90
COLS = [
    "symbol", "date", "open", "high", "low", "close", "volume", "amount",
    "turnover_rate", "consecutive_limit_ups", "raw_close",
]
MINUTE_FEATURE_FILE = "minute_features.parquet"


def limit_pct(symbol: str) -> float:
    code = symbol.split(".")[0]
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    if code.startswith(("8", "4", "920")):
        return 0.30
    return 0.10


def latest_date(data_dir: Path) -> str | None:
    parts = [p.name.split("=")[1] for p in (data_dir / "kline_daily_enriched").glob("date=*")]
    return max(parts) if parts else None


def _read_partitions(data_dir: Path, target: str) -> pl.DataFrame:
    root = data_dir / "kline_daily_enriched"
    parts = sorted(p for p in root.glob("date=*") if p.name.split("=")[1] <= target)[-LOOKBACK:]
    frames = []
    for p in parts:
        f = p / "part.parquet"
        if not f.exists():
            f = next(p.glob("*.parquet"), None)
        if f is not None and f.exists():
            frames.append(pl.read_parquet(f, columns=COLS))
    if not frames:
        return pl.DataFrame()
    return pl.concat(frames).sort(["symbol", "date"])


def _minute_features(data_dir: Path, target: str) -> pl.DataFrame | None:
    f = data_dir / "f2s" / MINUTE_FEATURE_FILE
    if not f.exists():
        return None
    try:
        mf = pl.read_parquet(f).filter(pl.col("date") == target)
    except Exception as exc:  # noqa: BLE001
        log.warning("f2s minute feature read failed: %s", exc)
        return None
    if mf.is_empty():
        return None
    keep = [c for c in ("symbol", "seal_time", "seal_frac", "open_times", "v5_ratio",
                        "post_seal_ratio", "sealed_close") if c in mf.columns]
    return mf.select(keep)


def _panel(data_dir: Path, target: str) -> pl.DataFrame:
    df = _read_partitions(data_dir, target)
    if df.is_empty():
        return df
    inst_f = data_dir / "instruments" / "instruments.parquet"
    if inst_f.exists():
        inst = pl.read_parquet(inst_f, columns=["symbol", "name", "float_shares"])
        df = df.join(inst, on="symbol", how="left")
    else:
        df = df.with_columns(pl.lit(None, dtype=pl.Utf8).alias("name"),
                             pl.lit(None, dtype=pl.Float64).alias("float_shares"))
    # 连板数改为现算（不信任指标列，见 app/services/limit_up.py 的说明）
    try:
        from app.services.limit_up import add_limit_flags

        df = add_limit_flags(df)
        df = df.with_columns(pl.col("lu_streak").cast(pl.UInt32).alias("consecutive_limit_ups"))
    except Exception as exc:  # noqa: BLE001
        log.warning("f2s limit-up recompute failed: %s", exc)
    thr = {s: limit_pct(s) for s in df["symbol"].unique().to_list()}
    df = df.with_columns(pl.col("symbol").replace_strict(thr, return_dtype=pl.Float64).alias("thr"))
    by = pl.col("symbol")
    df = df.with_columns(
        pl.col("close").shift(1).over(by).alias("prev_close"),
        pl.col("close").shift(5).over(by).alias("c5"),
        pl.col("close").shift(20).over(by).alias("c20"),
        pl.col("high").rolling_max(60).over(by).alias("h60"),
        pl.col("volume").rolling_mean(5).over(by).shift(1).over(by).alias("vma5"),
    ).with_columns(
        (pl.col("open") / pl.col("prev_close") - 1).alias("day_gap"),
        (pl.col("close") / pl.col("high")).alias("seal_strength"),
        (pl.col("volume") / pl.col("vma5")).alias("vol_ratio_5d"),
        (pl.col("close") / pl.col("c5") - 1).alias("mom_5d"),
        (pl.col("close") / pl.col("c20") - 1).alias("mom_20d"),
        (pl.col("close") / pl.col("h60") - 1).alias("dist_high_60"),
        (pl.col("float_shares") * pl.col("close") / 1e8).alias("float_mv_yi"),
        ((pl.col("high") - pl.col("low")) / pl.col("prev_close")).alias("amplitude"),
    )
    try:  # K 线形态（锤子/阳包阴/收盘位置等），失败不影响主流程
        from app.services.patterns import add_kline_patterns

        df = add_kline_patterns(df)
    except Exception as exc:  # noqa: BLE001
        log.warning("f2s kline patterns unavailable: %s", exc)
    mkt = df.group_by("date").agg(
        (pl.col("consecutive_limit_ups") >= 1).sum().alias("mkt_lu"),
        pl.col("consecutive_limit_ups").max().alias("mkt_height"),
        (pl.col("close") > pl.col("prev_close")).sum().alias("mkt_up"),
        pl.len().alias("mkt_n"),
    ).with_columns((pl.col("mkt_up") / pl.col("mkt_n")).alias("mkt_up_ratio"))
    df = df.join(mkt, on="date", how="left")

    bm = None
    try:  # 优先「走势最相关的概念板块」（board_link），回退同花顺二级行业
        from app.services.board_link import load as _load_board_link

        link = _load_board_link(data_dir)
        if link is not None and link.height:
            bm = link.select("symbol", "board")
    except Exception as exc:  # noqa: BLE001
        log.warning("f2s board_link unavailable: %s", exc)
    if bm is None:
        try:
            from app.strategy.market_data import get_board_membership

            ind = get_board_membership("industry", 1)
            if getattr(ind, "height", 0):
                bm = ind.select("symbol", "board")
        except Exception as exc:  # noqa: BLE001
            log.warning("f2s board membership unavailable: %s", exc)
    if bm is not None:
        df = df.join(bm, on="symbol", how="left")
        # 板块热度：涨停家数(权重 10) + 板块当日平均涨幅×100，再按日排名
        stats = (
            df.filter(pl.col("board").is_not_null() & (pl.col("board") != ""))
            .group_by(["date", "board"])
            .agg(
                pl.col("consecutive_limit_ups").ge(1).sum().alias("board_lu"),
                pl.when(pl.col("prev_close") > 0)
                .then(pl.col("close") / pl.col("prev_close") - 1)
                .otherwise(None)
                .mean()
                .alias("board_ret"),
            )
        )
        stats = stats.with_columns(
            (pl.col("board_lu") * 10 + pl.col("board_ret") * 100).alias("board_heat")
        ).with_columns(
            pl.col("board_heat").rank("ordinal", descending=True).over("date").alias("board_rank")
        )
        df = df.join(stats, on=["date", "board"], how="left")
    if "board" not in df.columns:
        df = df.with_columns(pl.lit("").alias("board"))
    if "board_lu" not in df.columns:
        df = df.with_columns(pl.lit(0).alias("board_lu"))
    if "board_ret" not in df.columns:
        df = df.with_columns(pl.lit(None).cast(pl.Float64).alias("board_ret"))
    if "board_heat" not in df.columns:
        df = df.with_columns(pl.lit(None).cast(pl.Float64).alias("board_heat"))
    if "board_rank" not in df.columns:
        df = df.with_columns(pl.lit(None).cast(pl.UInt32).alias("board_rank"))
    return df


def formula_score(row: dict[str, Any]) -> tuple[float, list[str]]:
    """可解释的公式分(0~100), 方向来自本地 3 年一进二样本统计 + 59 天分钟级验证。"""
    score, notes = 50.0, []

    mv = row.get("float_mv_yi") or 0
    if 50 <= mv <= 150:
        score += 10
        notes.append(f"流通市值 {mv:.0f}亿 在甜点区")
    elif 30 <= mv < 50 or 150 < mv <= 250:
        score += 4
    elif mv > 400 or mv < 20:
        score -= 8
        notes.append(f"流通市值 {mv:.0f}亿 偏离")

    tr = row.get("turnover_rate") or 0
    if 5 <= tr <= 20:
        score += 8
        notes.append(f"换手 {tr:.1f}% 健康")
    elif tr > 30:
        score -= 6
        notes.append(f"换手 {tr:.1f}% 过高")

    amp = row.get("amplitude") or 0
    if amp <= 0.08:
        score += 8
        notes.append(f"振幅 {amp:.1%} 小（封板安静）")
    elif amp >= 0.15:
        score -= 6
        notes.append(f"振幅 {amp:.1%} 过大")

    vr = row.get("vol_ratio_5d")
    if vr is not None:
        if vr <= 1.5:
            score += 6
            notes.append(f"量比 {vr:.2f} 未爆量")
        elif vr >= 3:
            score -= 6
            notes.append(f"量比 {vr:.2f} 爆量")

    gap = row.get("day_gap") or 0
    if gap <= 0.03:
        score += 5
    elif gap >= 0.07:
        score -= 5
        notes.append(f"首板高开 {gap:.1%} 偏大")

    bl = row.get("board_lu") or 0
    if bl >= 3:
        score += 7
        notes.append(f"板块内 {bl} 只涨停（有板块效应）")
    elif bl <= 1:
        score -= 5
        notes.append("板块内独苗（无板块效应）")

    # 分钟级封板强度 —— 早封板晋级率 32.8% vs 晚封板 10.9%
    sf = row.get("seal_frac")
    if sf is not None:
        if sf <= 0.15:
            score += 12
            notes.append(f"封板于 {row.get('seal_time')}（早封，强）")
        elif sf <= 0.30:
            score += 6
            notes.append(f"封板于 {row.get('seal_time')}")
        elif sf >= 0.80:
            score -= 8
            notes.append(f"封板于 {row.get('seal_time')}（尾盘封，弱）")
    ot = row.get("open_times")
    if ot is not None:
        if ot == 0:
            score += 6
            notes.append("全天未开板")
        elif ot == 1:
            notes.append("开板 1 次后回封")
        else:
            score -= 6
            notes.append(f"开板 {int(ot)} 次（封板不稳）")
    vr5 = row.get("v5_ratio")
    if vr5 is not None and vr5 >= 0.15:
        score += 5
        notes.append(f"开盘5分钟量占比 {vr5:.0%}（承接强）")
    psr = row.get("post_seal_ratio")
    if psr is not None and psr >= 0.45:
        score -= 5
        notes.append(f"封板后仍成交 {psr:.0%}（抛压/假封）")

    mom = row.get("mom_20d") or 0
    if mom <= 0:
        score += 5
        notes.append(f"20 日涨幅 {mom:+.0%} 低位启动")
    elif mom >= 0.5:
        score -= 5
        notes.append(f"20 日涨幅 {mom:+.0%} 已透支")

    ml = row.get("mkt_lu") or 0
    if 40 <= ml <= 120:
        score += 5
        notes.append(f"市场涨停 {ml} 家 情绪中性")
    elif ml >= 200:
        score -= 8
        notes.append(f"市场涨停 {ml} 家 过热")

    return round(max(0.0, min(100.0, score)), 1), notes


def _first_boards(panel: pl.DataFrame, target: str) -> pl.DataFrame:
    day = panel.filter(pl.col("date").cast(pl.Utf8) == target)
    return day.filter(
        (pl.col("consecutive_limit_ups") == 1)
        & pl.col("name").is_not_null()
        & (~pl.col("name").str.contains("ST"))
        & (~pl.col("name").str.contains("退"))
        & (pl.col("open") < pl.col("prev_close") * (1 + pl.col("thr")) * 0.999)
    )


def build_candidates(
    data_dir: Path,
    target: str | None = None,
    top: int = 20,
    symbols: list[str] | None = None,
) -> dict[str, Any]:
    """返回 {"date", "market", "candidates", "has_minute_features"}。"""
    target = target or latest_date(data_dir)
    if not target:
        return {"date": None, "market": {}, "candidates": [], "has_minute_features": False}

    panel = _panel(data_dir, target)
    if panel.is_empty():
        return {"date": target, "market": {}, "candidates": [], "has_minute_features": False}

    first = _first_boards(panel, target)
    if symbols:
        wanted = {s.strip().upper() for s in symbols if s and s.strip()}
        if wanted:
            first = first.filter(pl.col("symbol").is_in(sorted(wanted)))

    mf = _minute_features(data_dir, target)
    if mf is not None:
        first = first.join(mf, on="symbol", how="left")

    rows = []
    for r in first.to_dicts():
        sc, notes = formula_score(r)
        rows.append({**r, "formula_score": sc, "formula_notes": notes})

    rows.sort(
        key=lambda x: (
            -x["formula_score"],
            x.get("seal_frac") if x.get("seal_frac") is not None else 1.0,
            -(x.get("v5_ratio") or 0.0),
        )
    )
    rows = rows[: max(1, min(int(top), 50))]

    market = {}
    if rows:
        market = {
            "mkt_lu": int(rows[0].get("mkt_lu") or 0),
            "mkt_height": int(rows[0].get("mkt_height") or 0),
            "mkt_up_ratio": float(rows[0].get("mkt_up_ratio") or 0.0),
        }
    return {
        "date": target,
        "market": market,
        "candidates": [_serialize(r) for r in rows],
        "has_minute_features": mf is not None,
    }


def _num(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f  # NaN → None


def _pattern_label(r: dict[str, Any]) -> str:
    """把 K 线形态压成短标签（首板多为秒板/一字，超跌场景才有锤子/长下影）。"""
    tags: list[str] = []
    try:
        from app.services.patterns import pattern_label

        tags.append(pattern_label(r))
    except Exception:  # noqa: BLE001
        pass
    return "".join(t for t in tags if t)


def _serialize(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "symbol": r.get("symbol"),
        "name": r.get("name"),
        "board": r.get("board") or "",
        "close": _num(r.get("close")),
        "change_pct": _num(r.get("change_pct")),
        "open": _num(r.get("open")),
        "high": _num(r.get("high")),
        "low": _num(r.get("low")),
        "turnover_rate": _num(r.get("turnover_rate")),
        "amount": _num(r.get("amount")),
        "float_mv_yi": _num(r.get("float_mv_yi")),
        "amplitude": _num(r.get("amplitude")),
        "seal_strength": _num(r.get("seal_strength")),
        "vol_ratio_5d": _num(r.get("vol_ratio_5d")),
        "day_gap": _num(r.get("day_gap")),
        "mom_5d": _num(r.get("mom_5d")),
        "mom_20d": _num(r.get("mom_20d")),
        "dist_high_60": _num(r.get("dist_high_60")),
        "consecutive_limit_ups": int(r.get("consecutive_limit_ups") or 0),
        "board_lu": int(r.get("board_lu") or 0),
        "board_ret": _num(r.get("board_ret")),
        "board_heat": _num(r.get("board_heat")),
        "close_position": _num(r.get("close_position")),
        "body_ratio": _num(r.get("body_ratio")),
        "long_lower_shadow": bool(r.get("long_lower_shadow") or False),
        "hammer": bool(r.get("hammer") or False),
        "engulfing": bool(r.get("engulfing") or False),
        "pattern_label": _pattern_label(r),
        "board_rank": int(r["board_rank"]) if r.get("board_rank") is not None else None,
        "seal_time": r.get("seal_time"),
        "seal_frac": _num(r.get("seal_frac")),
        "open_times": int(r["open_times"]) if r.get("open_times") is not None else None,
        "v5_ratio": _num(r.get("v5_ratio")),
        "post_seal_ratio": _num(r.get("post_seal_ratio")),
        "formula_score": r.get("formula_score"),
        "formula_notes": r.get("formula_notes") or [],
        "ai_score": None,
        "ai_tag": "",
        "ai_reason": "",
        "final_score": r.get("formula_score"),
    }


_AI_SYSTEM = (
    "你是 A 股短线一进二（昨日首板、次日晋级二板）的竞价前复核员。"
    "只根据给定数据判断次日晋级概率，不要编造未提供的行情。"
)


def _ai_prompt(candidates: list[dict[str, Any]], market: dict[str, Any]) -> str:
    lines = [
        f"市场情绪：涨停 {market.get('mkt_lu')} 家、最高连板 {market.get('mkt_height')}、"
        f"上涨占比 {float(market.get('mkt_up_ratio') or 0):.0%}",
        "候选（昨日首板）：",
    ]
    for c in candidates:
        lines.append(
            f"- {c['symbol']} {c['name']}｜板块 {c.get('board') or '-'}（板块涨停 {c.get('board_lu')}）"
            f"｜换手 {c.get('turnover_rate') or 0:.1f}%｜流通 {c.get('float_mv_yi') or 0:.0f}亿"
            f"｜振幅 {(c.get('amplitude') or 0):.1%}｜量比 {c.get('vol_ratio_5d') or 0:.2f}"
            f"｜20日动量 {(c.get('mom_20d') or 0):+.1%}｜封板时刻 {c.get('seal_time') or '未知'}"
            f"（占全天 {((c.get('seal_frac') or 0) * 100):.0f}%）｜开板 {c.get('open_times')}"
            f"｜早盘5分钟量占比 {((c.get('v5_ratio') or 0) * 100):.0f}%"
            f"｜封板后成交占比 {((c.get('post_seal_ratio') or 0) * 100):.0f}%"
            f"｜公式分 {c.get('formula_score')}"
        )
    lines.append(
        "请逐只给出次日晋级概率评分(0-100)、一句话标签(≤6 字)、一句话理由"
        "(必须引用上面给的数据，指出主要风险)。"
        '只输出 JSON 数组，不要多余文字：[{"symbol":"600000.SH","score":62,"tag":"电力跟风","reason":"..."}]'
    )
    return "\n".join(lines)


async def ai_review(candidates: list[dict[str, Any]], market: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if not candidates or not ai_provider.ai_configured():
        return {}
    try:
        text = await ai_provider.generate_ai_text(
            [
                {"role": "system", "content": _AI_SYSTEM},
                {"role": "user", "content": _ai_prompt(candidates, market)},
            ],
            temperature=0.2,
            max_tokens=2000,
            timeout=120.0,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("f2s ai review failed: %s", exc)
        return {}

    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return {}
    try:
        arr = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in arr if isinstance(arr, list) else []:
        if not isinstance(item, dict):
            continue
        sym = str(item.get("symbol") or "").strip()
        if not sym:
            continue
        try:
            score = float(item.get("score"))
        except (TypeError, ValueError):
            continue
        out[sym] = {
            "ai_score": round(max(0.0, min(100.0, score)), 1),
            "tag": str(item.get("tag") or "")[:12],
            "reason": str(item.get("reason") or "")[:160],
        }
    return out


async def screen(
    data_dir: Path,
    target: str | None = None,
    top: int = 20,
    symbols: list[str] | None = None,
    use_ai: bool = True,
) -> dict[str, Any]:
    result = build_candidates(data_dir, target=target, top=top, symbols=symbols)
    if not result["candidates"]:
        return {**result, "ai_used": False}
    ai_used = False
    if use_ai:
        hits = await ai_review(result["candidates"], result["market"])
        if hits:
            ai_used = True
            for c in result["candidates"]:
                hit = hits.get(c["symbol"])
                if not hit:
                    continue
                c["ai_score"] = hit["ai_score"]
                c["ai_tag"] = hit["tag"]
                c["ai_reason"] = hit["reason"]
                c["final_score"] = round(
                    0.6 * float(c["formula_score"]) + 0.4 * float(hit["ai_score"]), 1
                )
            result["candidates"].sort(key=lambda x: -(x.get("final_score") or 0))
    return {**result, "ai_used": ai_used}


# ---------------------------------------------------------------- 分钟特征构建
def _limit_price_frame(data_dir: Path, start: str, end: str) -> pl.DataFrame:
    look = (_date.fromisoformat(start) - timedelta(days=30)).isoformat()
    frames = []
    for p in sorted((data_dir / "kline_daily_enriched").glob("date=*")):
        d = p.name.split("=")[1]
        if not (look <= d <= end):
            continue
        f = p / "part.parquet"
        if f.exists():
            frames.append(
                pl.read_parquet(f, columns=["symbol", "date", "close"]).with_columns(
                    pl.col("date").cast(pl.Utf8)
                )
            )
    if not frames:
        return pl.DataFrame()
    df = pl.concat(frames).sort(["symbol", "date"])
    df = df.with_columns(pl.col("close").shift(1).over("symbol").alias("prev_close"))
    thr = {s: limit_pct(s) for s in df["symbol"].unique().to_list()}
    df = df.with_columns(pl.col("symbol").replace_strict(thr, return_dtype=pl.Float64).alias("thr"))
    df = df.with_columns((pl.col("prev_close") * (1 + pl.col("thr"))).round(2).alias("limit_price"))
    return df.filter(pl.col("date") >= start)


def _features_frame(data_dir: Path, start: str, end: str) -> pl.DataFrame | None:
    """计算 [start, end] 内每个 (symbol, date) 的封板特征; 无数据返回 None。"""
    minute_root = data_dir / "kline_minute"
    lp = _limit_price_frame(data_dir, start, end)
    if lp.is_empty():
        return None
    rows = []
    for p in sorted(q for q in minute_root.glob("date=*") if start <= q.name.split("=")[1] <= end):
        f = p / "part.parquet"
        if not f.exists():
            continue
        d = p.name.split("=")[1]
        m = pl.read_parquet(
            f, columns=["symbol", "datetime", "open", "high", "low", "close", "volume"]
        )
        m = m.join(lp.filter(pl.col("date") == d).select("symbol", "limit_price"),
                   on="symbol", how="inner")
        if m.is_empty():
            continue
        m = m.with_columns(
            pl.col("datetime").dt.strftime("%H:%M").alias("hm"),
            pl.int_range(pl.len()).over("symbol").alias("i"),
            (pl.col("high") >= pl.col("limit_price") * 0.9995).alias("touch"),
            (pl.col("close") >= pl.col("limit_price") * 0.9995).alias("sealed"),
        ).sort("symbol", "datetime")
        m = m.with_columns(
            (~pl.col("sealed") & pl.col("sealed").shift(1).fill_null(False).over("symbol"))
            .sum()
            .over("symbol")
            .alias("open_times")
        )
        agg = m.group_by("symbol").agg(
            pl.len().alias("n_bars"),
            pl.col("open").first().alias("m_open"),
            pl.col("volume").sum().alias("v_total"),
            pl.col("volume").filter(pl.col("hm") <= "09:35").sum().alias("v5"),
            pl.col("sealed").last().alias("sealed_close"),
            pl.col("i").filter(pl.col("sealed")).min().alias("first_seal_i"),
            pl.col("open_times").max().alias("open_times"),
            pl.col("volume").filter(
                pl.col("i") <= pl.col("i").filter(pl.col("sealed")).min()
            ).sum().alias("v_to_seal"),
        )
        rows.append(agg.with_columns(pl.lit(d).alias("date")))

    if not rows:
        return None

    f = pl.concat(rows, how="diagonal_relaxed")
    f = f.with_columns(
        (pl.col("v5") / pl.col("v_total")).alias("v5_ratio"),
        (pl.col("first_seal_i") / (pl.col("n_bars") - 1)).alias("seal_frac"),
        (1 - pl.col("v_to_seal") / pl.col("v_total")).alias("post_seal_ratio"),
    ).with_columns(
        (pl.col("first_seal_i") + 9 * 60 + 31).alias("_mod"),
    )
    f = f.with_columns(
        pl.when(pl.col("first_seal_i").is_null())
        .then(pl.lit(None, dtype=pl.Utf8))
        .otherwise(
            pl.concat_str(
                [
                    (pl.col("_mod") // 60).cast(pl.Utf8),
                    pl.lit(":"),
                    ((pl.col("_mod") % 60).cast(pl.Utf8)).str.zfill(2),
                ]
            )
        )
        .alias("seal_time")
    ).drop("_mod")
    return f


def refresh_minute_features(data_dir: Path, start: str, end: str) -> dict[str, Any]:
    """全量重建封板特征缓存（写 data/f2s/minute_features.parquet）。"""
    f = _features_frame(data_dir, start, end)
    if f is None:
        return {"ok": False, "msg": "窗口内没有可用的分钟/日线数据", "rows": 0}
    out = data_dir / "f2s"
    out.mkdir(parents=True, exist_ok=True)
    f.write_parquet(out / MINUTE_FEATURE_FILE)
    return {
        "ok": True,
        "rows": int(f.height),
        "dates": int(f["date"].n_unique()),
        "path": str(out / MINUTE_FEATURE_FILE),
    }


def refresh_minute_features_incremental(
    data_dir: Path, lookback_days: int = 6
) -> dict[str, Any]:
    """只重算最近若干个交易日的封板特征, 与已有缓存合并(新数据优先)。"""
    dates = sorted(
        d.name.split("=")[1] for d in (data_dir / "kline_minute").glob("date=*")
    )
    if not dates:
        return {"ok": False, "msg": "本地没有分钟数据", "rows": 0}
    start = dates[max(0, len(dates) - max(1, lookback_days))]
    fresh = _features_frame(data_dir, start, dates[-1])
    if fresh is None:
        return {"ok": False, "msg": "最近窗口没有可算的分钟数据", "rows": 0}
    cache = data_dir / "f2s" / MINUTE_FEATURE_FILE
    if cache.exists():
        try:
            old = pl.read_parquet(cache)
            # 旧缓存里被重算的日期整段丢弃, 其余保留
            keep = old.filter(~pl.col("date").is_in(fresh["date"].unique().to_list()))
            fresh = pl.concat([keep, fresh], how="diagonal_relaxed")
        except Exception:  # 缓存损坏就整体重建
            pass
    out = data_dir / "f2s"
    out.mkdir(parents=True, exist_ok=True)
    fresh.write_parquet(cache)
    return {
        "ok": True,
        "rows": int(fresh.height),
        "dates": int(fresh["date"].n_unique()),
        "path": str(cache),
    }


def ensure_fresh(data_dir: Path, lookback_days: int = 6) -> dict[str, Any]:
    """缓存落后于最新分钟分区时自动增量刷新(供页面每天自动生成)。"""
    mroot = data_dir / "kline_minute"
    parts = sorted(mroot.glob("date=*"))
    if not parts:
        return {"ok": False, "msg": "本地没有分钟数据"}
    cache = data_dir / "f2s" / MINUTE_FEATURE_FILE
    newest = parts[-1]
    if cache.exists():
        try:
            if cache.stat().st_mtime >= newest.stat().st_mtime:
                return {"ok": True, "skipped": True}
        except OSError:
            pass
    return refresh_minute_features_incremental(data_dir, lookback_days)

