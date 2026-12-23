"""一进二 · 集合竞价实时/历史代理。

数据源: eltdx ``client.auctions.series(code, date)``（0x056a，虚拟撮合过程快照），
窗口取 09:15:00–09:25:00。盘中 9:15–9:25 不传日期即取当日最新序列，可轮询。

因子（均只用 09:25 前可见信息，9:25 即可决策）:
  * ``auc_gap``      竞价价 / 首板日收盘 - 1        —— 竞价高开幅度
  * ``late_rise``    竞价价 / 09:20 首笔 - 1         —— 不可撤单阶段的抬升
  * ``unmatched_ratio`` 未匹配量 × 方向 / 已匹配量   —— 盘口失衡（>0 = 买方剩余）
  * ``auc_vol_ratio`` 竞价量 / 首板日成交量          —— 竞价参与度

本地 2026-08-03~11-06（3,266 个首板样本、63 个交易日）验证:
  ALL 首板 开盘买次日开盘卖 -0.74%/笔；``unmatched_ratio>0.2`` 子集 +0.82%/笔、
  胜率 54.6%、62 个交易日累计 +63.6%。高开幅度本身只预测「晋级」，不预测收益。
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.plugins.eltdx.client import EltdxClient, EltdxError, to_tdx_symbol

_CN_TZ = timezone(timedelta(hours=8))
_AUCTION_END = "09:25:00"
_AUCTION_PHASE_START = "09:20:00"

# (symbol, date) -> (fetched_at_monotonic, payload)
_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] = {}
_CACHE_LOCK = threading.Lock()
_TTL_LIVE = 3.0      # 竞价进行中：3 秒
_TTL_HISTORY = 3600.0  # 历史日期：1 小时

_CONCURRENCY = 8


def _now_cn() -> datetime:
    return datetime.now(_CN_TZ)


def _ttl_for(date: str | None) -> float:
    if date is None:
        return _TTL_LIVE
    today = _now_cn().date().isoformat()
    return _TTL_LIVE if date >= today else _TTL_HISTORY


def _client(client: EltdxClient | None) -> tuple[EltdxClient, bool]:
    if client is not None:
        return client, False
    return EltdxClient(), True


def _features(points) -> dict[str, Any] | None:
    auc = [p for p in points if p.time_label <= _AUCTION_END]
    if not auc:
        return None
    last = auc[-1]
    first = auc[0]
    late = [p for p in auc if p.time_label >= _AUCTION_PHASE_START]
    p920 = late[0].price if late else first.price
    matched = float(last.matched_volume or 0.0)
    unmatched = float(last.unmatched_volume or 0.0)
    direction = float(last.unmatched_direction_raw or 0.0)
    # 过程特征：撤单率（峰值未匹配买盘被撤走多少）与竞价内价格振幅（相对值）
    umax = 0.0
    for p in auc:
        u = float(p.unmatched_volume or 0.0)
        if u > umax:
            umax = u
    prices = [float(p.price) for p in auc]
    lo, hi = min(prices), max(prices)
    buy_left = unmatched if direction > 0 else 0.0
    # 卖方剩余（方向为负）时「撤单率」没有意义，返回 None，避免给死票加噪声分
    cancel_ratio = ((umax - buy_left) / umax) if (umax > 0 and direction > 0) else None
    if cancel_ratio is not None:
        cancel_ratio = max(0.0, min(1.0, cancel_ratio))
    return {
        "auc_time": last.time_label,
        "auc_price": float(last.price),
        "auc_open_price": float(first.price),
        "auc_p920": float(p920),
        "auc_matched_hand": matched,
        "auc_unmatched_hand": unmatched,
        "auc_unmatched_dir": direction,
        "auc_amount": float(last.matched_amount_estimated or 0.0),
        "auc_points": len(auc),
        "auc_unmatched_max": umax,
        "auc_price_range": (hi / lo - 1.0) if lo > 0 else None,
        "auc_cancel_ratio": cancel_ratio,
        # 抢筹金额（万元）：买方总委托 ≈ 已成交 + 未匹配买盘，用于替代量脉的「抢筹委托金额排序」
        "auc_amt_wan": float(last.matched_amount_estimated or 0.0) / 1e4,
        "auc_bid_wan": (buy_left * 100.0 * float(last.price)) / 1e4 if buy_left > 0 else 0.0,
        "auc_bid_total_wan": (
            float(last.matched_amount_estimated or 0.0) + buy_left * 100.0 * float(last.price)
        ) / 1e4,
    }


def _fetch_one(c: EltdxClient, symbol: str, date: str | None) -> dict[str, Any] | None:
    key = (symbol, date or "today")
    ttl = _ttl_for(date)
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    payload: dict[str, Any] | None = None
    try:
        points = c.auction_series([symbol], date).get(symbol) or []
        if points:
            payload = _features(points)
    except Exception:  # noqa: BLE001 - 单票失败不影响其它票
        payload = None
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic(), payload)
    return payload


def auction_features(
    symbols: list[str],
    date: str | None = None,
    client: EltdxClient | None = None,
    concurrency: int = _CONCURRENCY,
) -> dict[str, dict[str, Any] | None]:
    """批量取竞价特征。``date=None`` 取当日（盘中轮询用）。"""
    if not symbols:
        return {}
    c, owned = _client(client)
    try:
        with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(symbols)))) as ex:
            rows = list(ex.map(lambda s: _fetch_one(c, s, date), symbols))
    finally:
        if owned:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
    return {s: r for s, r in zip(symbols, rows, strict=False)}


def next_trading_day_hint(date: str) -> str:
    """粗算下一个工作日（仅用于前端提示，不做交易日历校验）。"""
    d = datetime.fromisoformat(date).date()
    d = d + timedelta(days=1)
    while d.weekday() >= 5:
        d = d + timedelta(days=1)
    return d.isoformat()


def verdict(f: dict[str, Any] | None, close: float | None, base_amount: float | None) -> dict[str, Any]:
    """把原始竞价特征换算成决策字段（阈值来自本地 3,266 样本的验证结果）。"""
    if not f:
        return {"ok": False, "auc_gap": None, "unmatched_ratio": None, "late_rise": None,
                "action": "无竞价数据", "level": "none"}
    matched = f["auc_matched_hand"] or 0.0
    gap = (f["auc_price"] / close - 1.0) if close else None
    late = (f["auc_price"] / f["auc_p920"] - 1.0) if f["auc_p920"] else None
    unmatched_ratio = (f["auc_unmatched_hand"] * f["auc_unmatched_dir"] / matched) if matched > 0 else None
    amt_ratio = (f["auc_amount"] / base_amount) if base_amount else None
    cancel = f.get("auc_cancel_ratio")
    prange = f.get("auc_price_range")

    score = 0
    if unmatched_ratio is not None:
        if unmatched_ratio > 0.3:
            score += 55
        elif unmatched_ratio > 0.2:
            score += 45
        elif unmatched_ratio > 0.1:
            score += 30
        elif unmatched_ratio > 0:
            score += 15
    if cancel is not None:
        if cancel <= 0.56:
            score += 15
        elif cancel <= 0.84:
            score += 6
        elif cancel <= 0.95:
            score -= 8
        elif cancel <= 0.99:
            score -= 3
        else:
            score += 5
    if prange is not None:
        if prange <= 0.027:
            score += 18
        elif prange <= 0.063:
            score += 10
        elif prange <= 0.12:
            score += 3
        else:
            score -= 5
    if late is not None:
        if late >= 0.01:
            score += 12
        elif late >= 0:
            score += 5
        elif late <= -0.03:
            score -= 10
    score = max(0, min(100, score))
    # 开盘价已接近/等于涨停 → 竞价挂单基本买不到（历史样本里这类票次日收益最好，但不可成交）
    buyable = True
    if gap is not None and gap >= 0.098:
        buyable = False

    if unmatched_ratio is None:
        action, level = "竞价量过小", "none"
    elif not buyable:
        action, level = "竞价已涨停，买不到", "none"
    elif unmatched_ratio <= 0:
        action, level = "卖方剩余，放弃", "bad"
    elif unmatched_ratio > 0.2 and score >= 70:
        action, level = "买方剩余强 + 竞价稳，可挂", "strong"
    elif unmatched_ratio > 0.2:
        action, level = "买方剩余中等，可挂", "ok"
    else:
        action, level = "买方剩余不足 20%，观察", "weak"
    return {
        "ok": True,
        "buyable": buyable,
        "auc_price": f["auc_price"],
        "auc_time": f["auc_time"],
        "auc_gap": gap,
        "late_rise": late,
        "unmatched_ratio": unmatched_ratio,
        "auc_amt_ratio": amt_ratio,
        "auc_amt_wan": f.get("auc_amt_wan"),
        "auc_bid_wan": f.get("auc_bid_wan"),
        "auc_bid_total_wan": f.get("auc_bid_total_wan"),
        "auc_amount": f["auc_amount"],
        "auc_matched_hand": matched,
        "cancel_ratio": cancel,
        "price_range": prange,
        "auc_score": score,
        "action": action,
        "level": level,
    }


def is_auction_window(now: datetime | None = None) -> bool:
    n = now or _now_cn()
    if n.weekday() >= 5:
        return False
    hm = n.strftime("%H:%M")
    return "09:15" <= hm <= "09:31"


def session_state(now: datetime | None = None) -> dict[str, Any]:
    n = now or _now_cn()
    hm = n.strftime("%H:%M")
    if n.weekday() >= 5:
        phase = "closed"
    elif hm < "09:15":
        phase = "before"
    elif hm <= "09:25":
        phase = "auction"
    elif hm <= "15:00":
        phase = "trading"
    else:
        phase = "closed"
    return {
        "now": n.strftime("%Y-%m-%d %H:%M:%S"),
        "phase": phase,
        "in_window": is_auction_window(n),
    }


def auction_stats_range(data_dir: Path) -> dict[str, Any]:
    """给页面用的验证摘要（缓存不存在时返回 None 字段）。"""
    p = data_dir / "f2s" / "auction_samples.parquet"
    if not p.exists():
        return {"available": False}
    return {"available": True, "path": str(p)}
