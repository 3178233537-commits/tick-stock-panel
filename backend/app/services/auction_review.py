"""一进二 · 9:25 定稿快照的事后复盘。

每份快照冻结了「当天 9:25 那一刻推荐了什么」，这里把它和当日/次日真实行情对比：

- `promoted`: 当日收盘价 >= 涨停价 × 0.997（真的再次封板；不用 consecutive_limit_ups，
  该列实测有脏值）；当日未收盘（分区不是 15:00 定稿）时一律不计入，状态标「进行中」
- `day_ret`: 当日开盘买 → 当日收盘 的收益
- `hold1_ret`: 当日开盘买 → 次日开盘卖 的收益
- 只统计「过闸门」的标的（能买到 + 买方剩余 > 20%），也顺带统计全表作为对照
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import polars as pl

LOGGER = logging.getLogger(__name__)

SNAPSHOT_DIR = "auction_snapshot"
_COLS = ["symbol", "open", "close", "high", "low", "consecutive_limit_ups", "prev_close", "quote_ts"]


def _snapshots(data_dir: Path, limit: int) -> list[dict]:
    root = Path(data_dir) / "f2s" / SNAPSHOT_DIR
    if not root.exists():
        return []
    rows: list[dict] = []
    for path in sorted(root.glob("*.json"))[-limit:]:
        try:
            rows.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("read snapshot failed %s: %s", path, exc)
    return rows


def _day_frame(data_dir: Path, day: str) -> pl.DataFrame | None:
    path = Path(data_dir) / "kline_daily_enriched" / f"date={day}" / "part.parquet"
    if not path.exists():
        return None
    try:
        df = pl.read_parquet(path)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("read %s failed: %s", path, exc)
        return None
    keep = [c for c in _COLS if c in df.columns]
    return df.select(keep)


def _trading_days_after(data_dir: Path, day: str) -> str | None:
    root = Path(data_dir) / "kline_daily_enriched"
    days = sorted(p.name.split("=")[1] for p in root.glob("date=*") if p.name.split("=")[1] > day)
    return days[0] if days else None


def review(data_dir: Path, days: int = 20) -> dict:
    snaps = _snapshots(data_dir, days)
    out: list[dict] = []
    totals = {
        "days": 0,
        "qualified": 0,
        "qualified_promoted": 0,
        "qualified_sum_day_ret": 0.0,
        "qualified_n_day_ret": 0,
        "qualified_sum_hold1": 0.0,
        "qualified_n_hold1": 0,
        "all_rows": 0,
        "all_promoted": 0,
    }
    for snap in snaps:
        auc_day = snap.get("auction_date")
        if not auc_day:
            continue
        day_df = _day_frame(data_dir, auc_day)
        nxt = _trading_days_after(data_dir, auc_day)
        nxt_df = _day_frame(data_dir, nxt) if nxt else None

        rows = snap.get("rows") or []
        qual_syms = set(snap.get("qualified_symbols") or [])
        entry: dict = {
            "auction_date": auc_day,
            "signal_date": snap.get("signal_date"),
            "saved_at": snap.get("saved_at"),
            "qualified": len(qual_syms),
            "has_market_data": day_df is not None,
            "next_date": nxt,
            "rows": len(rows),
        }
        if day_df is None:
            entry["status"] = "行情未落盘"
            out.append(entry)
            continue

        closed = True
        if "quote_ts" in day_df.columns:
            try:
                import datetime as _dt

                ts = day_df["quote_ts"].max()
                if ts:
                    cst = _dt.datetime.fromtimestamp(
                        int(ts) / 1000, tz=_dt.timezone(_dt.timedelta(hours=8))
                    )
                    closed = (cst.hour, cst.minute) >= (15, 0)
            except Exception:  # noqa: BLE001
                closed = True

        from app.services.overnight import limit_price as _limit_price

        # 快照里不存「首板日收盘」，用 signal_date 分区取；取不到再用
        # auc_price/(1+auc_gap) 反推（两者等价，都是 9:25 那一刻的昨收）。
        prev_close: dict[str, float] = {}
        sig_df = _day_frame(data_dir, snap.get("signal_date")) if snap.get("signal_date") else None
        if sig_df is not None:
            prev_close = {
                r["symbol"]: r["close"] for r in sig_df.iter_rows(named=True) if r.get("close")
            }
        for r in rows:
            sym = r.get("symbol")
            if sym and sym not in prev_close:
                px, gap = r.get("auc_price"), r.get("auc_gap")
                if px and gap is not None and (1 + gap) > 0:
                    prev_close[sym] = px / (1 + gap)
        quotes = {r["symbol"]: r for r in day_df.iter_rows(named=True)}
        nxt_open = {}
        if nxt_df is not None:
            nxt_open = {r["symbol"]: r["open"] for r in nxt_df.iter_rows(named=True)}

        def _stat(symbols: set[str]) -> dict:
            promoted = 0
            day_rets: list[float] = []
            hold1: list[float] = []
            for sym in symbols:
                q = quotes.get(sym)
                if not q:
                    continue
                p0 = prev_close.get(sym)
                c0 = q.get("close")
                sealed = False
                if p0 and c0:
                    try:
                        sealed = c0 >= _limit_price(p0, sym) * 0.997
                    except Exception:  # noqa: BLE001
                        sealed = False
                if sealed and closed:
                    promoted += 1
                o = q.get("open") or 0.0
                c = q.get("close") or 0.0
                if o > 0 and c > 0:
                    day_rets.append(c / o - 1)
                no = nxt_open.get(sym)
                if o > 0 and no:
                    hold1.append(no / o - 1)
            return {
                "n": len(symbols),
                "promoted": promoted,
                "day_ret": (sum(day_rets) / len(day_rets)) if day_rets else None,
                "hold1": (sum(hold1) / len(hold1)) if hold1 else None,
                "n_hold1": len(hold1),
            }

        qual = _stat(qual_syms)
        allsyms = {r.get("symbol") for r in rows if r.get("symbol")}
        entry["qualified_stats"] = qual
        entry["all_stats"] = _stat(allsyms)
        entry["closed"] = closed
        entry["status"] = "ok" if closed else "进行中（未收盘）"

        totals["days"] += 1
        totals["qualified"] += qual["n"]
        totals["qualified_promoted"] += qual["promoted"]
        if qual["day_ret"] is not None:
            totals["qualified_sum_day_ret"] += qual["day_ret"] * qual["n"]
            totals["qualified_n_day_ret"] += qual["n"]
        if qual["hold1"] is not None and qual["n_hold1"]:
            totals["qualified_sum_hold1"] += qual["hold1"] * qual["n_hold1"]
            totals["qualified_n_hold1"] += qual["n_hold1"]
        totals["all_rows"] += entry["all_stats"]["n"]
        totals["all_promoted"] += entry["all_stats"]["promoted"]
        out.append(entry)

    summary = {
        "days": totals["days"],
        "qualified": totals["qualified"],
        "promoted": totals["qualified_promoted"],
        "promote_rate": (
            round(totals["qualified_promoted"] / totals["qualified"], 4)
            if totals["qualified"]
            else None
        ),
        "avg_day_ret": (
            round(totals["qualified_sum_day_ret"] / totals["qualified_n_day_ret"], 5)
            if totals["qualified_n_day_ret"]
            else None
        ),
        "avg_hold1": (
            round(totals["qualified_sum_hold1"] / totals["qualified_n_hold1"], 5)
            if totals["qualified_n_hold1"]
            else None
        ),
        "all_rows": totals["all_rows"],
        "all_promote_rate": (
            round(totals["all_promoted"] / totals["all_rows"], 4) if totals["all_rows"] else None
        ),
    }
    return {"summary": summary, "days": list(reversed(out))}
