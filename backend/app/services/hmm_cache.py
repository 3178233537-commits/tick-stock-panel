"""首达概率缓存：把 HMM + 吸收链算出的 pT 落到 parquet，供选股页面直接 join。

设计取舍：
- HMM 拟合较慢（每票 ~0.2s），不能放在请求路径上，所以做成**手动/夜间刷新**的缓存表。
- 计划（G/L/H/成本）随表一起存，页面提示"这列是按 +10% / -5% / 3 天算的"。
- 只算"最近 N 个交易日出现过首板"的票（~2,000 只），覆盖全部候选，避免全市场 5,900 只的开销。
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import numpy as np
import polars as pl

from app.services.hmm_passage import filter_probs, first_passage, fit_hmm

LOGGER = logging.getLogger(__name__)

# timeout_ret_pct 是"3 天都没触发止盈止损、按计划平仓"的期望收益。
# 一进二的超时退出实测约 -0.5%（T+2 收盘卖），不设成 0 会把盈亏平衡线算得过低。
# 历史同档先到率（来自 tools/hmm_calib_3y_fast.py，36,293 个首板样本 / 739 天 / 2023-11~2026-11）：
#   模型 pT 分位 -> 真实「先到 +10% 而非 -5%」的概率
#   Q1 0.0000 -> 20.8%   Q2 0.0155-0.1318 -> 19.3%   Q3 0.1319-0.1513 -> 21.9%
#   Q4 0.1514-0.1791 -> 26.4%   Q5 0.1792+ -> 31.8%；全样本 24.3%
# 这是**样本内**分位映射（同一段历史既用来排序也用来算率），只能当经验参考，不是样本外验证。
_EDGES = [0.0, 0.1318, 0.1513, 0.1791]
_RATES = [0.2079, 0.1928, 0.2191, 0.2645, 0.3182]
_BASE_RATE = 0.2426

_REAL_BREAKEVEN = 0.341


def calibrate_p_tp(p_tp: float) -> float:
    """把模型 pT 映射到「历史同档真实先到率」（分位分段，样本内）。"""
    x = float(max(0.0, min(1.0, p_tp or 0.0)))
    for i, edge in enumerate(_EDGES):
        if x <= edge + 1e-12:
            return round(_RATES[i], 4)
    return round(_RATES[4], 4)


DEFAULT_PLAN = {
    "gain_pct": 0.10,
    "loss_pct": 0.05,
    "horizon": 3,
    "cost_pct": 0.0012,
    "timeout_ret_pct": -0.005,
}
_CACHE_NAME = "hmm_p_tp.parquet"
_META_NAME = "hmm_p_tp.meta.json"
_CACHE: dict[str, tuple[float, dict]] = {}


def cache_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "f2s"


def _limit_pool(data_dir: Path, lookback_days: int = 120) -> list[str]:
    """最近 lookback 个交易日出现过涨停的票（即所有可能的候选）。"""
    days = sorted(p.name[5:] for p in (Path(data_dir) / "kline_daily_enriched").glob("date=*") if p.is_dir())
    if not days:
        return []
    syms: set[str] = set()
    for d in days[-lookback_days:]:
        p = Path(data_dir) / "kline_daily_enriched" / f"date={d}" / "part.parquet"
        if not p.exists():
            continue
        df = pl.read_parquet(p, columns=["symbol", "consecutive_limit_ups"])
        syms.update(df.filter(pl.col("consecutive_limit_ups") >= 1)["symbol"].to_list())
    return sorted(syms)


def build(
    data_dir: Path,
    *,
    plan: dict | None = None,
    history_days: int = 300,
    lookback_days: int = 120,
    max_symbols: int | None = None,
) -> dict:
    data_dir = Path(data_dir)
    cfg = {**DEFAULT_PLAN, **(plan or {})}
    t0 = time.time()

    symbols = _limit_pool(data_dir, lookback_days)
    if max_symbols:
        symbols = symbols[: int(max_symbols)]
    if not symbols:
        return {"ok": False, "msg": "没有候选池（kline_daily_enriched 为空？）"}

    all_days = sorted(p.name[5:] for p in (data_dir / "kline_daily_enriched").glob("date=*") if p.is_dir())
    days = all_days[-int(history_days):]
    want = set(symbols)

    frames = []
    for d in days:
        p = data_dir / "kline_daily_enriched" / f"date={d}" / "part.parquet"
        if not p.exists():
            continue
        df = pl.read_parquet(p, columns=["symbol", "open", "high", "low", "close"])
        df = df.filter(pl.col("symbol").is_in(want))
        if df.height:
            frames.append(df.with_columns(pl.lit(d).alias("date")))
    if not frames:
        return {"ok": False, "msg": "面板为空"}
    panel = pl.concat(frames).sort(["symbol", "date"])

    rows: list[dict] = []
    for sym, g in panel.partition_by("symbol", as_dict=True).items():
        s = sym[0] if isinstance(sym, tuple) else sym
        if g.height < 120:
            continue
        closes = g["close"].to_numpy().astype(float)
        rets = np.diff(closes) / closes[:-1]
        rets = rets[np.isfinite(rets)]
        if rets.size < 120:
            continue
        model = fit_hmm(rets, k=2)
        # 注意: 必须用「整段历史」滤波后的最后一行, 只喂最后一根等于只做一次先验更新
        pi = filter_probs(model, rets)[-1]
        hi = g["high"].to_numpy().astype(float)
        lo = g["low"].to_numpy().astype(float)
        rng = ((hi - lo) / np.maximum(closes, 1e-9))[-60:]
        sigma = float(np.nanmean(rng) or 0.04)
        fp = first_passage(
            model, pi, sigma,
            gain_pct=float(cfg["gain_pct"]),
            loss_pct=float(cfg["loss_pct"]),
            horizon=int(cfg["horizon"]),
            cost_pct=float(cfg["cost_pct"]),
            timeout_ret_pct=float(cfg.get("timeout_ret_pct", 0.0)),
        )
        rows.append(
            {
                "symbol": s,
                "p_tp": fp["p_tp"],
                "p_sl": fp["p_sl"],
                "p_timeout": fp["p_timeout"],
                "required_p_tp": fp["required_p_tp"],
                "edge": fp["edge"],
                "expected_pct": fp["expected_pct"],
                "step_pct": fp["step_pct"],
                "sigma": round(sigma, 4),
                "last_day": g["date"][-1],
            }
        )

    out = pl.DataFrame(rows)
    d = cache_dir(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / (_CACHE_NAME + ".tmp")
    out.write_parquet(tmp)
    tmp.replace(d / _CACHE_NAME)
    meta = {
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "rows": out.height,
        "plan": cfg,
        "history_days": int(history_days),
        "lookback_days": int(lookback_days),
        "elapsed_s": round(time.time() - t0, 1),
    }
    (d / _META_NAME).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    _CACHE.pop(str(data_dir), None)
    LOGGER.info("hmm cache built rows=%s elapsed=%.1fs", out.height, time.time() - t0)
    return {"ok": True, **meta}


def load(data_dir: Path) -> dict[str, dict]:
    """返回 symbol → 记录；按 mtime 缓存。"""
    data_dir = Path(data_dir)
    p = cache_dir(data_dir) / _CACHE_NAME
    if not p.exists():
        return {}
    key = str(data_dir)
    mtime = p.stat().st_mtime
    hit = _CACHE.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    df = pl.read_parquet(p)
    data = {}
    for r in df.iter_rows(named=True):
        r["p_tp_cal"] = calibrate_p_tp(r.get("p_tp") or 0.0)
        r["p_tp_pass"] = bool(r["p_tp_cal"] >= _REAL_BREAKEVEN)
        data[r["symbol"]] = r
    _CACHE[key] = (mtime, data)
    return data


def status(data_dir: Path) -> dict:
    d = cache_dir(Path(data_dir))
    p, m = d / _CACHE_NAME, d / _META_NAME
    if not p.exists():
        return {"ok": False, "exists": False}
    meta = {}
    if m.exists():
        try:
            meta = json.loads(m.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            meta = {}
    return {
        "ok": True,
        "exists": True,
        "size_kb": round(p.stat().st_size / 1024, 1),
        "breakeven": _REAL_BREAKEVEN,
        "base_rate": _BASE_RATE,
        "calibrated": "quintile_3y",
        **meta,
    }


def attach(rows: list[dict], data_dir: Path) -> int:
    """把 p_tp 等字段并进候选行（就地修改），返回命中数。"""
    data = load(Path(data_dir))
    if not data:
        return 0
    n = 0
    for r in rows:
        rec = data.get(r.get("symbol"))
        if not rec:
            continue
        r["p_tp"] = rec["p_tp"]
        r["p_tp_cal"] = rec["p_tp_cal"]
        r["p_sl"] = rec["p_sl"]
        r["p_timeout"] = rec["p_timeout"]
        r["p_tp_required"] = rec["required_p_tp"]
        r["p_tp_edge"] = rec["edge"]
        r["p_tp_ev"] = rec["expected_pct"]
        r["p_tp_flag"] = bool(rec["p_tp_pass"])
        r["p_tp_breakeven"] = _REAL_BREAKEVEN
        n += 1
    return n
