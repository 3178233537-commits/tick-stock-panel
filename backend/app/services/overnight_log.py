"""隔夜单台账：记录每日 A/B 档挂单，T+1 成交、T+2 开盘卖，滚动统计真实胜率。

字段与口径：
- 记录日 T = 出隔夜单的那天（收盘后挂单）
- 成交日 T+1 = 开盘价成交（若 T+1 一字涨停开盘，视为买不到）
- 卖出日 T+2 = 开盘价卖出（T+1 制度最早可卖点）
- 成本 0.12%（万二佣金双边 + 印花税 + 滑点近似）
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import polars as pl

from app.services import overnight

LOG_DIR = "overnight_log"
COST = 0.0012
_COLS = ["symbol", "date", "open", "high", "low", "close", "consecutive_limit_ups"]


def _path(data_dir: str | Path) -> Path:
    p = Path(data_dir) / "f2s" / LOG_DIR
    p.mkdir(parents=True, exist_ok=True)
    return p / "log.jsonl"


def _days(data_dir: str | Path) -> list[str]:
    root = Path(data_dir) / "kline_daily_enriched"
    return sorted(d.name.split("=")[1] for d in root.glob("date=*") if (d / "part.parquet").exists())


def _panel(data_dir: str | Path, days: list[str]) -> pl.DataFrame:
    root = Path(data_dir) / "kline_daily_enriched"
    frames = []
    for day in days:
        p = root / f"date={day}" / "part.parquet"
        if p.exists():
            frames.append(pl.read_parquet(p, columns=_COLS).with_columns(pl.col("date").cast(pl.Utf8)))
    return pl.concat(frames).sort(["symbol", "date"]) if frames else pl.DataFrame()


def _read(data_dir: str | Path) -> list[dict]:
    p = _path(data_dir)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def record(data_dir: str | Path, day: str, rows: list[dict] | None = None) -> dict:
    """把某天的 A/B 档挂单写进台账（同一天同一代码只记一次）。"""
    if rows is None:
        plan = overnight.plan(data_dir, target=day, capital=1_000_000, max_slots=9)
        rows = plan["rows"]
    existing = {(r["date"], r["symbol"]) for r in _read(data_dir)}
    path = _path(data_dir)
    added = 0
    with path.open("a", encoding="utf-8") as fh:
        for r in rows:
            if r.get("grade") not in ("A", "B"):
                continue
            key = (day, r["symbol"])
            if key in existing:
                continue
            fh.write(json.dumps({
                "date": day,
                "symbol": r["symbol"],
                "name": r.get("name"),
                "grade": r["grade"],
                "close": r.get("close"),
                "order_price": r.get("limit_price") or r.get("order_price"),
                "shares": r.get("shares"),
                "one_word_prob": r.get("one_word_prob"),
                "expect": r.get("expect"),
                "board_lu": r.get("board_lu"),
                "mom_20d": r.get("mom_20d"),
                "reason": r.get("reason"),
                "recorded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }, ensure_ascii=False) + "\n")
            added += 1
    return {"ok": True, "date": day, "added": added, "total": len(_read(data_dir))}


def settle(data_dir: str | Path, lookback: int = 400) -> list[dict]:
    """给台账每条记录补上 T+1 成交、T+2 卖出与盈亏。"""
    rows = _read(data_dir)
    if not rows:
        return []
    days = _days(data_dir)
    panel = _panel(data_dir, days[-lookback:])
    if panel.is_empty():
        return rows

    # 每只股票按日索引
    idx: dict[str, dict[str, dict]] = {}
    for rec in panel.to_dicts():
        idx.setdefault(rec["symbol"], {})[rec["date"]] = rec
    order = {d: i for i, d in enumerate(days)}

    out = []
    for r in rows:
        rec = dict(r)
        dates = idx.get(r["symbol"], {})
        i = order.get(r["date"])
        if i is None or not dates:
            out.append(rec)
            continue
        t1 = days[i + 1] if i + 1 < len(days) else None
        t2 = days[i + 2] if i + 2 < len(days) else None
        if not t1 or t1 not in dates or not t2 or t2 not in dates:
            rec["status"] = "pending"
            out.append(rec)
            continue
        d1, d2 = dates[t1], dates[t2]
        limit1 = overnight.limit_price(r["close"], r["symbol"], r.get("name") or "")
        fill = d1["open"]
        one_word = limit1 is not None and fill >= limit1 * 0.995
        rec.update({
            "t1_date": t1,
            "t1_open": fill,
            "t2_date": t2,
            "t2_open": d2["open"],
            "one_word": bool(one_word),
            "filled": not one_word,
            "status": "settled",
        })
        if not one_word:
            rec["pnl"] = round(d2["open"] / fill - 1 - COST, 5)
        out.append(rec)
    return out


def stats(data_dir: str | Path, days: int = 20) -> dict:
    rows = settle(data_dir)
    settled = [r for r in rows if r.get("status") == "settled" and r.get("filled")]
    cutoff = sorted({r["date"] for r in rows})[-days:]
    recent = [r for r in settled if r["date"] in cutoff or r["date"] >= cutoff[0]] if cutoff else settled
    by_grade: dict[str, dict] = {}
    for g in ("A", "B"):
        sub = [r for r in recent if r["grade"] == g and "pnl" in r]
        if sub:
            pnls = [r["pnl"] for r in sub]
            by_grade[g] = {
                "n": len(sub),
                "win": round(sum(1 for p in pnls if p > 0) / len(pnls), 3),
                "avg": round(sum(pnls) / len(pnls), 4),
                "best": round(max(pnls), 4),
                "worst": round(min(pnls), 4),
            }
        else:
            by_grade[g] = {"n": 0, "win": None, "avg": None, "best": None, "worst": None}
    return {
        "days_recorded": len({r["date"] for r in rows}),
        "records": len(rows),
        "settled": len(settled),
        "unfilled_one_word": sum(1 for r in rows if r.get("one_word")),
        "by_grade": by_grade,
        "recent": sorted(recent, key=lambda r: (r["date"], r["symbol"]))[-40:],
    }
