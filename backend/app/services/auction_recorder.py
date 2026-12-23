"""集合竞价序列落盘（自己的竞价因子库）。

为什么需要它：eltdx 的竞价序列是「重放」接口 —— 事后能取到，但按票逐一拉很慢，
且只有我们在那一刻抓下来的才算「当时可见」。把 09:15–09:25 的每秒快照存到本地，
以后做竞价因子挖掘就不用再回放，也能拿到临时被撤的单子这类过程信息。

落盘结构::

    data/auction_series/date=2026-11-06/part.parquet      # 逐点快照
    data/auction_series/date=2026-11-06/features.parquet  # 逐票聚合

采集池 = 上一交易日的首板（全市场）。正常情况下 30–80 只，8 线程约 1–2 秒一轮，
窗口内每 8 秒轮询一次并增量合并（同 symbol+time 以新数据为准）。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import polars as pl

from app.plugins.eltdx.client import EltdxClient

log = logging.getLogger(__name__)

_CN_TZ = timezone(timedelta(hours=8))
_AUCTION_END = "09:25:00"
_WINDOW_START = "09:15"
_WINDOW_END = "09:25:40"
_POLL_S = 8.0
_IDLE_S = 30.0

_POINT_SCHEMA: dict[str, Any] = {
    "date": pl.Utf8,
    "symbol": pl.Utf8,
    "time": pl.Utf8,
    "sec": pl.Int32,
    "price": pl.Float64,
    "matched": pl.Int64,
    "unmatched": pl.Int64,
    "udir": pl.Int8,
    "amount": pl.Float64,
}


def _now_cn() -> datetime:
    return datetime.now(_CN_TZ)


def series_dir(data_dir: Path, day: str) -> Path:
    return Path(data_dir) / "auction_series" / f"date={day}"


def _sec_of(label: str) -> int:
    try:
        hh, mm, ss = (int(x) for x in label.split(":"))
    except (ValueError, AttributeError):
        return -1
    return hh * 3600 + mm * 60 + ss


def _prev_trading_day(data_dir: Path, day: str) -> str | None:
    root = Path(data_dir) / "kline_daily_enriched"
    days = sorted(
        p.name[5:] for p in root.glob("date=*") if p.is_dir() and len(p.name) == 15 and p.name[5:] < day
    )
    return days[-1] if days else None


def pool_for_day(data_dir: Path, day: str) -> list[str]:
    """采集池：上一交易日涨停（含连板）的标的。"""
    prev = _prev_trading_day(data_dir, day)
    if not prev:
        return []
    p = Path(data_dir) / "kline_daily_enriched" / f"date={prev}" / "part.parquet"
    if not p.exists():
        return []
    try:
        # 需要「前一日」来算涨停价，所以连上上一交易日一起读
        prev2 = _prev_trading_day(data_dir, prev)
        frames = []
        if prev2:
            p2 = Path(data_dir) / "kline_daily_enriched" / f"date={prev2}" / "part.parquet"
            if p2.exists():
                frames.append(pl.read_parquet(p2, columns=["symbol", "raw_close", "date"]))
        frames.append(pl.read_parquet(p, columns=["symbol", "raw_close", "date"]))
        df = pl.concat(frames)
    except Exception as exc:  # noqa: BLE001
        log.warning("auction pool read failed: %s", exc)
        return []
    # 涨停判定现算（不信任 consecutive_limit_ups，见 app/services/limit_up.py）
    try:
        from app.services.limit_up import add_limit_flags

        inst_f = Path(data_dir) / "instruments" / "instruments.parquet"
        if inst_f.exists():
            inst = pl.read_parquet(inst_f, columns=["symbol", "name"])
            df = df.join(inst, on="symbol", how="left")
        else:
            df = df.with_columns(pl.lit("").alias("name"))
        df = add_limit_flags(df)
        df = df.filter((pl.col("date").cast(pl.Utf8) == prev) & pl.col("is_limit_up"))
        return df["symbol"].unique().to_list()
    except Exception as exc:  # noqa: BLE001
        log.warning("auction pool limit-up recompute failed: %s", exc)
        return []


def _rows_from_points(day: str, symbol: str, points) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for p in points:
        label = getattr(p, "time_label", None) or ""
        if not label or label > _AUCTION_END:
            continue
        rows.append(
            {
                "date": day,
                "symbol": symbol,
                "time": label,
                "sec": _sec_of(label),
                "price": float(getattr(p, "price", 0.0) or 0.0),
                "matched": int(getattr(p, "matched_volume", 0) or 0),
                "unmatched": int(getattr(p, "unmatched_volume", 0) or 0),
                "udir": int(getattr(p, "unmatched_direction_raw", 0) or 0),
                "amount": float(getattr(p, "matched_amount_estimated", 0.0) or 0.0),
            }
        )
    return rows


def load_points(data_dir: Path, day: str) -> pl.DataFrame:
    p = series_dir(data_dir, day) / "part.parquet"
    if not p.exists():
        return pl.DataFrame(schema=_POINT_SCHEMA)
    try:
        return pl.read_parquet(p)
    except Exception as exc:  # noqa: BLE001
        log.warning("auction series read failed (%s): %s", p, exc)
        return pl.DataFrame(schema=_POINT_SCHEMA)


def load_features(data_dir: Path, day: str) -> pl.DataFrame:
    p = series_dir(data_dir, day) / "features.parquet"
    if not p.exists():
        return pl.DataFrame()
    try:
        return pl.read_parquet(p)
    except Exception as exc:  # noqa: BLE001
        log.warning("auction features read failed (%s): %s", p, exc)
        return pl.DataFrame()


def build_features(points: pl.DataFrame, prev_close: dict[str, float] | None = None) -> pl.DataFrame:
    """逐票聚合：竞价价、盘口失衡、9:20 后的抬升、撤单量、封单强度等。"""
    if points.is_empty():
        return pl.DataFrame()
    prev_close = prev_close or {}
    agg = (
        points.sort(["symbol", "sec"])
        .group_by("symbol")
        .agg(
            pl.col("time").last().alias("last_time"),
            pl.col("price").last().alias("auc_price"),
            pl.col("price").first().alias("auc_open_price"),
            pl.col("price").filter(pl.col("sec") >= 9 * 3600 + 20 * 60).first().alias("auc_p920"),
            pl.col("matched").last().alias("matched_hand"),
            pl.col("unmatched").last().alias("unmatched_hand"),
            pl.col("udir").last().alias("udir"),
            pl.col("amount").last().alias("auc_amount"),
            pl.col("unmatched").max().alias("unmatched_max"),
            pl.col("matched").max().alias("matched_max"),
            pl.len().alias("points"),
            (pl.col("price").max() - pl.col("price").min()).alias("price_range"),
        )
    )
    pc = pl.DataFrame(
        {"symbol": list(prev_close.keys()), "prev_close": list(prev_close.values())},
        schema={"symbol": pl.Utf8, "prev_close": pl.Float64},
    )
    if not pc.is_empty():
        agg = agg.join(pc, on="symbol", how="left")
    else:
        agg = agg.with_columns(pl.lit(None, dtype=pl.Float64).alias("prev_close"))
    agg = agg.with_columns(
        [
            pl.when(pl.col("matched_hand") > 0)
            .then(pl.col("unmatched_hand") * pl.col("udir") / pl.col("matched_hand"))
            .otherwise(None)
            .alias("unmatched_ratio"),
            pl.when(pl.col("prev_close") > 0)
            .then(pl.col("auc_price") / pl.col("prev_close") - 1.0)
            .otherwise(None)
            .alias("auc_gap"),
            pl.when(pl.col("auc_p920") > 0)
            .then(pl.col("auc_price") / pl.col("auc_p920") - 1.0)
            .otherwise(None)
            .alias("late_rise"),
            # 9:20 之后被撤掉的买盘占比（撤单量 = 峰值未匹配 - 最终未匹配）
            pl.when(pl.col("unmatched_max") > 0)
            .then((pl.col("unmatched_max") - pl.col("unmatched_hand")) / pl.col("unmatched_max"))
            .otherwise(None)
            .alias("cancel_ratio"),
            pl.lit(None, dtype=pl.Float64).alias("placeholder"),
        ]
    ).drop("placeholder")
    return agg


def _prev_close_map(data_dir: Path, day: str) -> dict[str, float]:
    prev = _prev_trading_day(data_dir, day)
    if not prev:
        return {}
    p = Path(data_dir) / "kline_daily_enriched" / f"date={prev}" / "part.parquet"
    if not p.exists():
        return {}
    try:
        df = pl.read_parquet(p, columns=["symbol", "close"])
    except Exception:  # noqa: BLE001
        return {}
    return {s: float(c) for s, c in zip(df["symbol"].to_list(), df["close"].to_list(), strict=False) if c}


def snapshot(
    data_dir: Path,
    day: str | None = None,
    symbols: list[str] | None = None,
    client: EltdxClient | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """抓一次当前（或指定日）的竞价序列并合并落盘。"""
    day = day or _now_cn().date().isoformat()
    syms = symbols or pool_for_day(data_dir, day)
    if not syms:
        return {"ok": False, "date": day, "symbols": 0, "points": 0, "reason": "空池（上一交易日无涨停）"}
    owned = client is None
    c = client or EltdxClient()
    rows: list[dict[str, Any]] = []
    errors = 0
    try:
        series = c.auction_series(syms, None if day == _now_cn().date().isoformat() else day)
        for sym, points in series.items():
            if not points:
                errors += 1
                continue
            rows.extend(_rows_from_points(day, sym, points))
    except Exception as exc:  # noqa: BLE001
        log.warning("auction snapshot failed: %s", exc)
        return {"ok": False, "date": day, "symbols": len(syms), "points": 0, "reason": str(exc)[:200]}
    finally:
        if owned:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass

    if not rows:
        return {"ok": False, "date": day, "symbols": len(syms), "points": 0, "reason": f"无竞价点（{errors} 只失败）"}

    new = pl.DataFrame(rows, schema=_POINT_SCHEMA)
    written = 0
    if persist:
        out_dir = series_dir(data_dir, day)
        out_dir.mkdir(parents=True, exist_ok=True)
        old = load_points(data_dir, day)
        merged = (
            pl.concat([old, new], how="diagonal_relaxed")
            .unique(subset=["symbol", "time"], keep="last")
            .sort(["symbol", "sec"])
        )
        tmp = out_dir / "part.parquet.tmp"
        merged.write_parquet(tmp)
        tmp.replace(out_dir / "part.parquet")
        feats = build_features(merged, _prev_close_map(data_dir, day))
        if not feats.is_empty():
            ftmp = out_dir / "features.parquet.tmp"
            feats.write_parquet(ftmp)
            ftmp.replace(out_dir / "features.parquet")
        written = merged.height
    return {
        "ok": True,
        "date": day,
        "symbols": int(new["symbol"].n_unique()),
        "points": int(new.height),
        "stored": written,
        "errors": errors,
    }


def list_days(data_dir: Path) -> list[dict[str, Any]]:
    root = Path(data_dir) / "auction_series"
    out: list[dict[str, Any]] = []
    if not root.exists():
        return out
    for d in sorted(root.glob("date=*")):
        day = d.name[5:]
        p = d / "part.parquet"
        if not p.exists():
            continue
        try:
            df = pl.read_parquet(p, columns=["symbol", "time"])
        except Exception:  # noqa: BLE001
            continue
        out.append(
            {
                "date": day,
                "symbols": int(df["symbol"].n_unique()),
                "points": int(df.height),
                "size_kb": round(p.stat().st_size / 1024, 1),
            }
        )
    return out


def library_summary(data_dir: Path) -> dict[str, Any]:
    """竞价库概况（只数目录，不读 parquet，开销可忽略）。"""
    root = Path(data_dir) / "auction_series"
    days = sorted(
        d.name[5:] for d in root.glob("date=*") if (d / "part.parquet").exists()
    ) if root.exists() else []
    return {"days": len(days), "latest": days[-1] if days else None, "earliest": days[0] if days else None}


class AuctionRecorder:
    """09:15–09:25 常驻采集器（随 FastAPI 生命周期启动）。"""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._data_dir: Path | None = None
        self.last: dict[str, Any] | None = None
        self.rounds = 0

    def start(self, data_dir: Path) -> None:
        if self._task is not None:
            return
        self._data_dir = Path(data_dir)
        try:
            self._task = asyncio.create_task(self._loop())
            log.info("auction recorder started (data_dir=%s)", self._data_dir)
        except RuntimeError:
            # 无事件循环（脚本/测试）时跳过, 由 snapshot() 手动调用
            self._task = None

    def status(self) -> dict[str, Any]:
        now = _now_cn()
        hm = now.strftime("%H:%M")
        return {
            "running": self._task is not None and not self._task.done(),
            "in_window": hm >= _WINDOW_START and hm <= _WINDOW_END and now.weekday() < 5,
            "now": now.strftime("%Y-%m-%d %H:%M:%S"),
            "rounds": self.rounds,
            "last": self.last,
        }

    async def _loop(self) -> None:
        while True:
            try:
                now = _now_cn()
                hm = now.strftime("%H:%M")
                weekday = now.weekday() < 5
                if weekday and hm >= _WINDOW_START and hm <= _WINDOW_END:
                    self.rounds += 1
                    res = await asyncio.to_thread(snapshot, self._data_dir, None)
                    self.last = {**res, "at": now.strftime("%H:%M:%S")}
                    await asyncio.sleep(_POLL_S)
                else:
                    await asyncio.sleep(_IDLE_S)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("auction recorder loop error: %s", exc)
                await asyncio.sleep(10.0)


auction_recorder = AuctionRecorder()
