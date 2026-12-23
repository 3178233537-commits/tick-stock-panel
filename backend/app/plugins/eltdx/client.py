"""eltdx 传输层: 通达信 7709 行情协议的最小封装。

只做三件事:

1. 代码转换: 面板内部 ``600519.SH`` ↔ 通达信 ``sh600519``;
2. 批量取分钟 K: 一次请求多个代码, 返回「内部代码 → 行元组」, 与 Rust 对象解耦;
3. 批量取五档快照: 返回带买卖五档的轻量字典。

单位约定(实测校准): ``KlineBar.volume_lots`` 是手、``KlineBar.amount`` 是元,
例如 600519 的 15:00 分钟线 2546 手 × 100 × 1392.05 ≈ 354,415,930 元 = 上游 amount。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

_CN_TZ = timezone(timedelta(hours=8))

_EXCHANGE_PREFIX = {"SH": "sh", "SZ": "sz", "BJ": "bj"}
_PREFIX_EXCHANGE = {v: k for k, v in _EXCHANGE_PREFIX.items()}

# 单次 bars 请求的代码数量; 通达信主站对单请求包大小有限制, 太小又浪费往返
_BAR_BATCH = 60
_QUOTE_BATCH = 500


class EltdxError(RuntimeError):
    """eltdx 调用失败(网络/协议/依赖缺失)。"""


def to_tdx_symbol(symbol: str | None) -> str | None:
    """``600519.SH`` → ``sh600519``; 已是 ``sh600519`` 形式则原样返回。"""
    text = (symbol or "").strip()
    if not text:
        return None
    if "." in text:
        code, _, exchange = text.partition(".")
        prefix = _EXCHANGE_PREFIX.get(exchange.upper())
        if prefix is None or not code:
            return None
        return f"{prefix}{code}"
    if text[:2].lower() in _PREFIX_EXCHANGE:
        return text.lower()
    return None


def to_internal_symbol(tdx_code: str | None) -> str | None:
    """``sh600519`` → ``600519.SH``。"""
    text = (tdx_code or "").strip().lower()
    if len(text) < 3:
        return None
    prefix, code = text[:2], text[2:]
    exchange = _PREFIX_EXCHANGE.get(prefix)
    if exchange is None or not code:
        return None
    return f"{code}.{exchange}"


def _naive_cn(value: datetime) -> datetime:
    """带时区的时间 → 北京墙钟 naive(与面板分钟 K 的 naive datetime 可比)。"""
    if value.tzinfo is None:
        return value
    return value.astimezone(_CN_TZ).replace(tzinfo=None)


class EltdxClient:
    """线程安全的 eltdx 客户端薄封装(内部复用一条 Rust 连接)。"""

    def __init__(self, timeout: float = 8.0) -> None:
        try:
            from eltdx import TdxClient  # 延迟导入, 未安装时由 availability() 报出
        except Exception as exc:  # noqa: BLE001
            raise EltdxError(f"未安装 eltdx: {exc}") from exc
        self._lock = threading.Lock()
        try:
            self._client = TdxClient(timeout=timeout, probe_hosts=False)
        except Exception as exc:  # noqa: BLE001
            raise EltdxError(f"初始化 eltdx 客户端失败: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            client, self._client = getattr(self, "_client", None), None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 — 关闭失败不影响调用方
                logger.debug("eltdx 客户端关闭失败", exc_info=True)

    # ---- 集合竞价 ----
    def auction_series(self, symbols: list[str], date: str | None = None) -> dict[str, list]:
        """批量取集合竞价过程快照 → ``{内部代码: [AuctionPoint, ...]}``。

        ``date`` 为 ``YYYY-MM-DD`` 时取历史日期，``None`` 取当日（盘中轮询）。
        返回的是 eltdx 原生 ``AuctionPoint`` 列表（含 time_label / price /
        matched_volume / unmatched_volume / unmatched_direction_raw）。
        """
        client = self._client
        if client is None:
            raise EltdxError("eltdx 客户端已关闭")
        out: dict[str, list] = {}
        for symbol in symbols:
            tdx = to_tdx_symbol(symbol)
            if not tdx:
                continue
            try:
                with self._lock:
                    series = (
                        client.auctions.series(tdx, date)
                        if date
                        else client.auctions.series(tdx)
                    )
                out[symbol] = list(getattr(series, "points", ()) or ())
            except Exception as exc:  # noqa: BLE001 — 单只失败不影响整批
                logger.debug("eltdx 竞价序列失败 %s: %s", symbol, exc)
                out[symbol] = []
        return out

    # ---- 分钟 K ----
    def minute_bars(
        self,
        symbols: list[str],
        period: str = "1m",
        count: int = 240,
        all_pages: bool = True,
    ) -> dict[str, list[tuple]]:
        """批量取分钟 K → ``{内部代码: [(naive_datetime, o, h, l, c, volume_hand, amount)]}``。"""
        codes = [c for c in (to_tdx_symbol(s) for s in symbols) if c]
        if not codes:
            return {}
        client = self._client
        if client is None:
            raise EltdxError("eltdx 客户端已关闭")
        code_to_symbol = {to_tdx_symbol(s): s for s in symbols if to_tdx_symbol(s)}
        out: dict[str, list[tuple]] = {}
        for start in range(0, len(codes), _BAR_BATCH):
            batch = codes[start : start + _BAR_BATCH]
            try:
                with self._lock:
                    result = client.bars.get(
                        batch, period=period, count=count, all_pages=all_pages
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("eltdx 分钟K批量失败(%d 只): %s", len(batch), exc)
                continue
            if not isinstance(result, dict):
                result = {batch[0]: result} if len(batch) == 1 else {}
            for tdx_code, series in result.items():
                symbol = code_to_symbol.get(tdx_code) or to_internal_symbol(tdx_code)
                if not symbol:
                    continue
                rows: list[tuple] = []
                for bar in getattr(series, "bars", ()) or ():
                    try:
                        rows.append(
                            (
                                _naive_cn(bar.time),
                                float(bar.open),
                                float(bar.high),
                                float(bar.low),
                                float(bar.close),
                                float(bar.volume_lots),
                                float(bar.amount),
                            )
                        )
                    except Exception:  # noqa: BLE001 — 单根坏数据跳过
                        continue
                if rows:
                    out[symbol] = rows
        return out

    # ---- 逐笔成交（用于资金流） ----
    def trades_day(self, symbols: list[str], date: str | None = None) -> dict[str, list[tuple[str, float, float]]]:
        """取某日逐笔成交 → ``{内部代码: [(side, price, volume_hand), ...]}``。

        免费主站单只一天通常 3k~30k 笔，0.1s 一页即可取完。``side`` 取值 buy/sell/neutral/status_*。
        """
        codes = [c for c in (to_tdx_symbol(s) for s in symbols) if c]
        if not codes:
            return {}
        client = self._client
        if client is None:
            raise EltdxError("eltdx 客户端已关闭")
        code_to_symbol = {to_tdx_symbol(s): s for s in symbols if to_tdx_symbol(s)}
        out: dict[str, list[tuple[str, float, float]]] = {}
        for code in codes:
            try:
                with self._lock:
                    page = client.trades.all_history(code, date, page_size=1800, max_pages=100)
            except Exception as exc:  # noqa: BLE001 — 单只失败不影响其它
                logger.debug("eltdx 逐笔失败 %s(%s): %s", code, date, exc)
                continue
            rows: list[tuple[str, float, float]] = []
            for tick in getattr(page, "ticks", None) or ():
                try:
                    rows.append((str(tick.side), float(tick.price), float(tick.volume)))
                except Exception:  # noqa: BLE001
                    continue
            symbol = code_to_symbol.get(code)
            if symbol and rows:
                out[symbol] = rows
        return out

    # ---- 五档 ----
    def quotes(self, symbols: list[str], include_depth: bool = True) -> dict[str, dict]:
        """批量快照 → ``{内部代码: {last_price, pre_close, open, high, low, amount, bid_*, ask_*}}``。"""
        codes = [c for c in (to_tdx_symbol(s) for s in symbols) if c]
        if not codes:
            return {}
        client = self._client
        if client is None:
            raise EltdxError("eltdx 客户端已关闭")
        code_to_symbol = {to_tdx_symbol(s): s for s in symbols if to_tdx_symbol(s)}
        out: dict[str, dict] = {}
        for start in range(0, len(codes), _QUOTE_BATCH):
            batch = codes[start : start + _QUOTE_BATCH]
            try:
                with self._lock:
                    if include_depth:
                        snaps = client.helpers.full_quotes(batch)
                    else:
                        snaps = client.quotes.get_snapshots(batch)
            except Exception as exc:  # noqa: BLE001
                logger.warning("eltdx 快照批量失败(%d 只): %s", len(batch), exc)
                continue
            for snap in snaps or ():
                full_code = f"{snap.exchange}{snap.code}".lower()
                symbol = code_to_symbol.get(full_code) or to_internal_symbol(full_code)
                if not symbol:
                    continue
                bids = list(getattr(snap, "buy_levels", ()) or ())
                asks = list(getattr(snap, "sell_levels", ()) or ())
                entry = {
                    "last_price": float(snap.last_price or 0.0),
                    "pre_close": float(snap.pre_close_price or 0.0),
                    "open": float(snap.open_price or 0.0),
                    "high": float(snap.high_price or 0.0),
                    "low": float(snap.low_price or 0.0),
                    "amount": float(snap.amount or 0.0),
                    "volume_hand": float(getattr(snap, "total_hand", 0) or 0.0),
                }
                if bids or asks:
                    entry["bid_prices"] = [float(lv.price or 0.0) for lv in bids[:5]]
                    entry["bid_volumes"] = [int(lv.volume or 0) for lv in bids[:5]]
                    entry["ask_prices"] = [float(lv.price or 0.0) for lv in asks[:5]]
                    entry["ask_volumes"] = [int(lv.volume or 0) for lv in asks[:5]]
                out[symbol] = entry
        return out


__all__ = [
    "EltdxClient",
    "EltdxError",
    "to_internal_symbol",
    "to_tdx_symbol",
]
