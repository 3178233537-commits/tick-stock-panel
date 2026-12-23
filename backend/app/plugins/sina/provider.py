"""新浪财经 Provider: 分钟 K(minute) + 买卖五档(depth5)。

设计边界(与 docs/plugin-development.md 契约对齐):
  - 只声明真正提供的两项数据集, 其余(日K/全市场快照/财务)不声明 → 自动回退 TickFlow;
  - 分钟 K 上游只有最近约 5 个交易日(1023 根), 通过类属性 ``minute_history_days = 5``
    声明浅源, 分时档位会自动收窄到可行范围;
  - 价格一律不复权原始价; volume 股→手、amount 元口径在 provider 内完成;
  - 失败软处理: 分钟 K 空数据返回空帧, 五档缺失的标的直接跳过。
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import polars as pl

from app.plugins.sina.client import (
    SinaClient,
    SinaError,
    quote_time_ms,
    to_internal_symbol,
    to_sina_symbol,
)

logger = logging.getLogger(__name__)

_DATASETS = ("minute", "depth5")

# 固定 UTC+8: Windows 上 ZoneInfo 需要 tzdata 包, 用固定偏移避免额外依赖
_CN_TZ = timezone(timedelta(hours=8))

_MINUTE_SCHEMA = {
    "symbol": pl.String,
    "datetime": pl.Datetime("us"),
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
}

_MINUTE_BARS = 1023      # 服务端上限 ≈ 5 个交易日
_MINUTE_INTERVAL_S = 0.12  # 单标的请求节流(116 次/分钟, 温和)
_MAX_DEPTH_SYMBOLS = 5000  # 防御: 单次五档请求的标的上限


def availability() -> tuple[bool, str]:
    """loader 启动自检: 纯 HTTP 公开端点, 无依赖无 Key。不抛异常。"""
    return True, "ok"


@dataclass
class _SinaConfig:
    """轻量 config shim, 让 custom loader 的 provider_has_dataset 能识别本 provider。"""

    name: str = "sina"
    display_name: str = "新浪财经"
    datasets: dict = field(default_factory=lambda: dict.fromkeys(_DATASETS))
    path: None = None
    builtin: bool = True


def _to_float(value) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _parse_bar_time(value) -> datetime | None:
    """``2026-10-30 14:49:00`` → 北京墙钟 naive datetime(契约要求 naive)。"""
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _as_naive(dt: datetime | None) -> datetime | None:
    """带时区的窗口端点 → 北京墙钟 naive(与分钟 K 的 naive datetime 可比)。"""
    if dt is None or dt.tzinfo is None:
        return dt
    return dt.astimezone(_CN_TZ).replace(tzinfo=None)


def _minute_rows(
    symbol: str,
    raw_bars: list[dict],
    start_dt: datetime | None,
    end_dt: datetime | None,
) -> list[dict]:
    """上游分钟 K 行 → 内部契约行(volume 股→手, datetime 北京墙钟 naive)。"""
    start_dt = _as_naive(start_dt)
    end_dt = _as_naive(end_dt)
    rows: list[dict] = []
    for bar in raw_bars:
        if not isinstance(bar, dict):
            continue
        dt = _parse_bar_time(bar.get("day"))
        if dt is None:
            continue
        if start_dt is not None and dt < start_dt:
            continue
        if end_dt is not None and dt > end_dt:
            continue
        open_ = _to_float(bar.get("open"))
        high = _to_float(bar.get("high"))
        low = _to_float(bar.get("low"))
        close = _to_float(bar.get("close"))
        if open_ is None or high is None or low is None or close is None:
            continue
        volume_share = _to_float(bar.get("volume"))
        amount = _to_float(bar.get("amount"))
        rows.append(
            {
                "symbol": symbol,
                "datetime": dt,
                # 上游 volume 为股, 契约要手
                "volume": (volume_share / 100.0) if volume_share is not None else None,
                "amount": amount,
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
            }
        )
    return rows


class SinaProvider:
    """新浪财经 Provider(minute / depth5)。"""

    name = "sina"
    builtin = True
    minute_history_days = 5  # 上游只保留最近约 5 个交易日的 1 分钟 K

    def __init__(self) -> None:
        self.config = _SinaConfig()
        self._client: SinaClient | None = None

    def close(self) -> None:  # loader.load_all 重建注册表时会对每个 provider 调 close
        if self._client is not None:
            try:
                self._client.close()
            finally:
                self._client = None

    def _get_client(self) -> SinaClient:
        if self._client is None:
            self._client = SinaClient()
        return self._client

    # ---- minute ----
    def get_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """分钟 K → 内部契约帧(symbol/datetime/ohlcv/volume 手/amount 元)。"""
        chunks = list(
            self.iter_minute(
                symbols,
                start_time=start_time,
                end_time=end_time,
                asset_type=asset_type,
                freq=freq,
                on_chunk_done=on_chunk_done,
            )
        )
        parts = [df for df in chunks if not df.is_empty()]
        if not parts:
            return pl.DataFrame(schema=_MINUTE_SCHEMA)
        return pl.concat(parts, how="diagonal_relaxed")

    def iter_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> Iterator[pl.DataFrame]:
        """逐标的拉最近 1023 根再按窗口过滤(上游不支持区间查询)。"""
        if not symbols or freq != "1m":
            if on_chunk_done:
                on_chunk_done(0, 0)
            return
        client = self._get_client()
        total = len(symbols)
        for i, symbol in enumerate(symbols):
            sina_symbol = to_sina_symbol(symbol)
            rows: list[dict] = []
            if sina_symbol is None:
                logger.debug("新浪分钟K跳过无法识别的代码: %s", symbol)
            else:
                try:
                    raw = client.minute_bars(sina_symbol, _MINUTE_BARS)
                except SinaError as exc:
                    logger.warning("新浪分钟K %s 拉取失败: %s", symbol, exc)
                    raw = []
                rows = _minute_rows(symbol, raw, start_time, end_time)
                time.sleep(_MINUTE_INTERVAL_S)
            yield pl.DataFrame(rows, schema=_MINUTE_SCHEMA)
            if on_chunk_done:
                on_chunk_done(i + 1, total)

    # ---- depth5 ----
    def get_depth_batch(self, symbols: list[str]) -> dict[str, dict]:
        """五档盘口 → ``{symbol: 标准盘口字典}``(价格 float, 数量手)。"""
        if not symbols:
            return {}
        client = self._get_client()
        out: dict[str, dict] = {}
        fields_map = client.quotes(symbols[:_MAX_DEPTH_SYMBOLS])
        for sina_symbol, fields in fields_map.items():
            entry = _depth_entry(fields)
            if entry is None:
                continue
            symbol = to_internal_symbol(sina_symbol)
            if symbol:
                out[symbol] = entry
        return out

    # ---- 设置页试拉 ----
    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        if dataset == "minute":
            syms = [s for s in (symbols or [])][:3] or ["600519.SH"]
            end = datetime.now()
            # 回看 3 个自然日: 非交易时段(周末/盘前)直接用"今天 0 点起"会试拉出 0 行
            start = (end - timedelta(days=3)).replace(hour=0, minute=0, second=0, microsecond=0)
            try:
                df = self.get_minute(syms, start_time=start, end_time=end)
            except Exception as exc:  # noqa: BLE001 — 试拉接口只要失败原因
                return {"provider": self.name, "dataset": dataset, "rows": 0, "error": str(exc)}
            return _preview(self.name, dataset, df)
        if dataset == "depth5":
            syms = [s for s in (symbols or [])][:5] or ["600519.SH", "000001.SZ"]
            try:
                depths = self.get_depth_batch(syms)
            except Exception as exc:  # noqa: BLE001
                return {"provider": self.name, "dataset": dataset, "rows": 0, "error": str(exc)}
            return {
                "provider": self.name,
                "dataset": dataset,
                "rows": len(depths),
                "columns": [
                    "symbol",
                    "bid_prices",
                    "bid_volumes",
                    "ask_prices",
                    "ask_volumes",
                    "timestamp",
                ],
                "preview": [{"symbol": k, **v} for k, v in list(depths.items())[:5]],
            }
        return {
            "provider": self.name,
            "dataset": dataset,
            "rows": 0,
            "error": f"sina 插件未接入 {dataset} 数据集(自动回退 TickFlow)",
        }


def _preview(provider: str, dataset: str, df: pl.DataFrame) -> dict:
    head = df.head(5).to_dicts()
    for row in head:  # datetime → ISO 字符串, 保证 JSON 可序列化
        for key, value in list(row.items()):
            if isinstance(value, datetime):
                row[key] = value.isoformat()
    return {
        "provider": provider,
        "dataset": dataset,
        "rows": df.height,
        "columns": df.columns,
        "preview": head,
    }


def _depth_entry(fields: list[str]) -> dict | None:
    """快照字段 → 标准五档字典。

    字段布局(实测 34 字段): 0 名称, 1 今开, 2 昨收, 3 现价, 4 最高, 5 最低,
    6 竞买价, 7 竞卖价, 8 成交量(股), 9 成交额(元),
    10~19 买一~买五(量, 价), 20~29 卖一~卖五(量, 价), 30 日期, 31 时间。
    """
    if len(fields) < 30:
        return None

    def _price(idx: int) -> float:
        return _to_float(fields[idx]) or 0.0

    def _volume(idx: int) -> int:
        value = _to_float(fields[idx])
        if not value:
            return 0
        return int(math.floor(value / 100.0))  # 股 → 手

    bid_prices = [_price(11 + 2 * i) for i in range(5)]
    bid_volumes = [_volume(10 + 2 * i) for i in range(5)]
    ask_prices = [_price(21 + 2 * i) for i in range(5)]
    ask_volumes = [_volume(20 + 2 * i) for i in range(5)]
    if not any(bid_prices) and not any(ask_prices):
        return None  # 停牌/无盘口
    return {
        "bid_prices": bid_prices,
        "bid_volumes": bid_volumes,
        "ask_prices": ask_prices,
        "ask_volumes": ask_volumes,
        "timestamp": quote_time_ms(fields) or int(time.time() * 1000),
    }


__all__ = ["SinaProvider", "availability"]
