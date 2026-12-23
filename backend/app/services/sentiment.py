"""打板情绪温度计 —— 一字板占比（竞价一字）与次日溢价。

口径：
- 昨日涨停（``consecutive_limit_ups >= 1``）的票，看今日**开盘价是否等于涨停价**；
  等于即为「竞价一字」（开盘就封死，按开盘价根本买不到）。
- ``one_word_ratio = 一字家数 / 昨日涨停家数``，衡量资金对最强票的拥挤程度。
- ``avg_gap`` = 这批票的今日开盘相对昨日收盘的平均溢价。

本地 727 个交易日的验证结论（写在这里，避免每次去跑）：
- 与「次日一进二晋级率」相关 IC≈+0.07、与「次日涨停股平均高开」IC≈+0.08；
- 与「次日全市场等权收益」IC≈+0.01（对大盘没有预测力）。

即：它只描述**打板环境**，不是大盘择时指标。
"""

from __future__ import annotations

import threading
import time
from datetime import date
from typing import Any

import polars as pl


_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"key": None, "at": 0.0, "payload": None}
_CACHE_TTL_S = 600.0


def _limit_ratio(symbol: str) -> float:
    code = symbol[:6]
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    if code.startswith(("8", "4")) or code.startswith("920"):
        return 0.30
    return 0.10


def _read_day(root, day: str) -> pl.DataFrame | None:
    path = root / f"date={day}" / "part.parquet"
    if not path.exists():
        return None
    try:
        return pl.read_parquet(
            path,
            columns=["symbol", "open", "close", "consecutive_limit_ups"],
        )
    except Exception:
        return None


def build_sentiment(data_dir: str, days: int = 760) -> dict[str, Any]:
    """返回情绪序列（升序）与最新一日读数。"""
    from pathlib import Path

    root = Path(data_dir) / "kline_daily_enriched"
    if not root.exists():
        return {"series": [], "latest": None}

    names = sorted(p.name[5:] for p in root.glob("date=*") if (p / "part.parquet").exists())
    names = names[-max(2, days) :]

    frames: dict[str, pl.DataFrame] = {}
    for name in names:
        df = _read_day(root, name)
        if df is not None and df.height:
            frames[name] = df

    series: list[dict[str, Any]] = []
    for i, name in enumerate(names):
        df = frames.get(name)
        if df is None:
            continue
        lu = df.filter(pl.col("consecutive_limit_ups") >= 1)
        n_lu = lu.height
        ew = float((df["close"] / df["open"] - 1).mean()) if df.height else None
        row: dict[str, Any] = {
            "date": name,
            "n_lu": n_lu,
            "ew_ret": ew,
            "one_word": None,
            "one_word_ratio": None,
            "avg_gap": None,
            "next": None,
        }
        nxt = frames.get(names[i + 1]) if i + 1 < len(names) else None
        if n_lu and nxt is not None:
            joined = lu.join(
                nxt.select(pl.col("symbol"), pl.col("open").alias("n_open")),
                on="symbol",
                how="inner",
            )
            if joined.height:
                joined = joined.with_columns(
                    (
                        pl.col("close")
                        * (1.0 + pl.col("symbol").str.slice(0, 6).map_elements(_limit_ratio, return_dtype=pl.Float64))
                    )
                    .round(2)
                    .alias("limit_price")
                )
                locked = joined.filter(pl.col("n_open") >= pl.col("limit_price") * 0.995)
                row["one_word"] = locked.height
                row["one_word_ratio"] = locked.height / joined.height
                row["avg_gap"] = float((joined["n_open"] / joined["close"] - 1).mean())
                row["next"] = names[i + 1]
        series.append(row)

    with_ratio = [r for r in series if r["one_word_ratio"] is not None]
    latest = None
    if with_ratio:
        cur = with_ratio[-1]
        hist = sorted(r["one_word_ratio"] for r in with_ratio[:-1]) or [cur["one_word_ratio"]]
        rank = sum(1 for v in hist if v <= cur["one_word_ratio"]) / len(hist)
        latest = {
            **cur,
            "pct_rank": round(rank, 3),
            "label": "偏强" if rank >= 0.8 else ("偏弱" if rank <= 0.2 else "中性"),
            "hist_mean": round(sum(hist) / len(hist), 4),
        }

    return {
        "series": series,
        "latest": latest,
        "sample_days": len(with_ratio),
        "generated_at": date.today().isoformat(),
    }


def sentiment_cached(data_dir: str, days: int = 760) -> dict[str, Any]:
    key = (data_dir, days)
    now = time.time()
    with _LOCK:
        if _CACHE["key"] == key and now - float(_CACHE["at"]) < _CACHE_TTL_S:
            return _CACHE["payload"]
    payload = build_sentiment(data_dir, days)
    with _LOCK:
        _CACHE.update({"key": key, "at": time.time(), "payload": payload})
    return payload


# --------------------------------------------------------------------------
# 当日实时一字占比：9:25 开盘价一出来就能算，比「昨日值」新鲜一天。
# --------------------------------------------------------------------------

_LIVE_CACHE: dict[str, Any] = {"key": None, "at": 0.0, "payload": None}
_LIVE_TTL_S = 20.0


def _now_cn():
    from datetime import datetime, timedelta, timezone

    return datetime.now(timezone(timedelta(hours=8)))


def live_one_word_ratio(data_dir: str, day: str, client=None) -> dict[str, Any] | None:
    """用**今天**的开盘价算当日一字占比（昨日涨停 → 今日开盘是否即涨停）。

    只在 ``day`` 就是今天、且已过 9:25（开盘价已定）时返回数值；否则返回 None，
    调用方回退到「昨日值」。窗口外结果缓存 20 秒，避免盘中轮询打爆报价接口。
    """
    from pathlib import Path

    if day != _now_cn().date().isoformat():
        return None
    now = _now_cn()
    if (now.hour, now.minute) < (9, 25):
        return None

    key = (data_dir, day)
    if _LIVE_CACHE["key"] == key and time.time() - float(_LIVE_CACHE["at"]) < _LIVE_TTL_S:
        return _LIVE_CACHE["payload"]

    root = Path(data_dir) / "kline_daily_enriched"
    if not root.exists():
        return None
    days = sorted(p.name[5:] for p in root.glob("date=*") if (p / "part.parquet").exists() and p.name[5:] < day)
    if not days:
        return None
    prev = days[-1]
    try:
        lu = pl.read_parquet(
            root / f"date={prev}" / "part.parquet",
            columns=["symbol", "raw_close", "consecutive_limit_ups"],
        ).filter(pl.col("consecutive_limit_ups") >= 1)
    except Exception:
        return None
    if not lu.height:
        return None

    symbols = lu["symbol"].to_list()
    owns = client is None
    if client is None:
        try:
            from app.plugins.eltdx.client import EltdxClient

            client = EltdxClient()
        except Exception:
            return None
    try:
        quotes = client.quotes(symbols)
    except Exception:
        return None
    finally:
        if owns:
            try:
                client.close()
            except Exception:
                pass

    rows = []
    for sym, raw_close in zip(symbols, lu["raw_close"].to_list()):
        q = quotes.get(sym) or {}
        open_px = float(q.get("open") or 0.0)
        if open_px <= 0 or not raw_close:
            continue
        limit = round(float(raw_close) * (1 + _limit_ratio(sym)), 2)
        rows.append((open_px >= limit * 0.995, open_px / float(raw_close) - 1))

    if len(rows) < 5:
        return None
    one_word = sum(1 for flag, _ in rows if flag)
    payload = {
        "date": day,
        "basis": "live",
        "prev_date": prev,
        "n_lu": len(rows),
        "one_word": one_word,
        "one_word_ratio": round(one_word / len(rows), 4),
        "avg_gap": round(sum(g for _, g in rows) / len(rows), 4),
        "as_of": now.strftime("%H:%M:%S"),
    }
    _LIVE_CACHE.update({"key": key, "at": time.time(), "payload": payload})
    return payload
