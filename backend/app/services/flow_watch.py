"""日内资金流：把 eltdx 逐笔成交聚合成「主动买 / 大单净流入」。

口径（都换算成万元）：
- ``flow_buy_wan`` / ``flow_sell_wan``：按逐笔 ``side`` 为 buy / sell 的成交额
- ``flow_buy_ratio``：主动买占比 = buy / (buy + sell)
- ``flow_big_*``：单笔成交额 ≥ 100 万元的成交，单独统计（大单）
- ``flow_big_net_wan``：大单净流入 = 大单买 − 大单卖

用途：一进二页用「首板日」的资金流作为选股因子；尾盘页用「当日」资金流判断尾盘是否有真金进场。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import date as date_cls
from datetime import datetime

logger = logging.getLogger(__name__)

_BIG_AMT = 1_000_000.0  # 单笔 ≥ 100 万元算大单
_TTL_LIVE = 30.0
_TTL_HISTORY = 3600.0
_MAX_CACHE = 4096

_lock = threading.Lock()
_cache: dict[tuple[str, str], tuple[float, dict]] = {}


def _ttl(day: str) -> float:
    today = date_cls.today().isoformat()
    if day == today:
        now = datetime.now()
        # 盘中才需要短 TTL，盘后按历史缓存
        if 9 <= now.hour < 16:
            return _TTL_LIVE
    return _TTL_HISTORY


def _empty() -> dict:
    return {
        "flow_buy_wan": None,
        "flow_sell_wan": None,
        "flow_net_wan": None,
        "flow_big_buy_wan": None,
        "flow_big_sell_wan": None,
        "flow_big_net_wan": None,
        "flow_buy_ratio": None,
        "flow_ticks": 0,
    }


def _agg(ticks: list[tuple[str, float, float]]) -> dict:
    """``ticks`` = [(side, price, volume_hand), ...] → 资金流字典。"""
    if not ticks:
        return _empty()
    buy = sell = 0.0
    big_buy = big_sell = 0.0
    for side, price, volume in ticks:
        amount = price * volume * 100.0
        if side == "buy":
            buy += amount
            if amount >= _BIG_AMT:
                big_buy += amount
        elif side == "sell":
            sell += amount
            if amount >= _BIG_AMT:
                big_sell += amount
    total = buy + sell
    return {
        "flow_buy_wan": round(buy / 1e4, 1),
        "flow_sell_wan": round(sell / 1e4, 1),
        "flow_net_wan": round((buy - sell) / 1e4, 1),
        "flow_big_buy_wan": round(big_buy / 1e4, 1),
        "flow_big_sell_wan": round(big_sell / 1e4, 1),
        "flow_big_net_wan": round((big_buy - big_sell) / 1e4, 1),
        "flow_buy_ratio": round(buy / total, 4) if total > 0 else None,
        "flow_ticks": len(ticks),
    }


def day_flow(symbols: list[str], day: str | None = None, client=None) -> dict[str, dict]:
    """批量取某日资金流 → ``{symbol: {...}}``。带 TTL 缓存，失败返回空字典。"""
    if not symbols:
        return {}
    day = day or date_cls.today().isoformat()
    out: dict[str, dict] = {}
    missing: list[str] = []
    ttl = _ttl(day)
    now = time.time()
    with _lock:
        for symbol in symbols:
            hit = _cache.get((symbol, day))
            if hit and now - hit[0] < ttl:
                out[symbol] = hit[1]
            else:
                missing.append(symbol)
    if not missing:
        return out
    try:
        from app.plugins.eltdx.client import EltdxClient

        own = client is None
        cli = client or EltdxClient()
        try:
            raw = cli.trades_day(missing, day)
        finally:
            if own and client is None:
                try:
                    cli.close()
                except Exception:  # noqa: BLE001
                    pass
    except Exception as exc:  # noqa: BLE001 — 资金流是增值信息，失败不影响主流程
        logger.warning("逐笔资金流获取失败(%s 只, %s): %s", len(missing), day, exc)
        return out
    with _lock:
        for symbol in missing:
            data = _agg(raw.get(symbol) or [])
            out[symbol] = data
            _cache[(symbol, day)] = (now, data)
        if len(_cache) > _MAX_CACHE:
            for key in list(_cache.keys())[: len(_cache) - _MAX_CACHE]:
                _cache.pop(key, None)
    return out


def clear_cache() -> None:
    with _lock:
        _cache.clear()
