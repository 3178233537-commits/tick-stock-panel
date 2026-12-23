"""通达信(eltdx) Provider: 分钟 K(minute) + 买卖五档(depth5)。

设计边界(与 ``docs/plugin-development.md`` 契约对齐):

- 只声明 ``minute`` / ``depth5`` 两项, 日 K、实时全市场快照、财务仍走 fuyao / TickFlow;
- 分钟 K 由通达信主站提供, 单标的 1 分钟线约 24,000 根(≈100 个交易日), 5 分钟线约
  2 年, 故声明 ``minute_history_days = 100``; 超出窗口的数据服务端不再返回;
- 价格是不复权原始价; 成交量上游已是手、成交额是元, provider 内只做类型归一;
- 失败软处理: 单批失败只记日志, 空结果返回空帧, 由上层决定是否回退。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import polars as pl

from app.plugins.eltdx.client import EltdxClient, EltdxError

logger = logging.getLogger(__name__)

_DATASETS = ("minute", "depth5")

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

# 服务端单标的 1 分钟线的实际上限(实测 count=24000 已顶到 2026-06 初)
_MAX_BARS_1M = 24_000
_MAX_BARS_5M = 23_520
_BARS_PER_DAY = {"1m": 240, "5m": 48}
_SYMBOL_BATCH = 60  # 与 client._BAR_BATCH 对齐, 每次产出一帧


def availability() -> tuple[bool, str]:
    """loader 启动自检: 只检查依赖是否可导入, 不主动连网(避免拖慢启动)。"""
    try:
        import eltdx  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return False, f"未安装 eltdx(uv pip install eltdx): {exc}"
    return True, "ok"


@dataclass
class _EltdxConfig:
    """轻量 config shim, 让 custom loader 的 provider_has_dataset 能识别本 provider。"""

    name: str = "eltdx"
    display_name: str = "通达信(eltdx)"
    datasets: dict = field(default_factory=lambda: dict.fromkeys(_DATASETS))
    path: None = None
    builtin: bool = True


def _as_naive(dt: datetime | None) -> datetime | None:
    if dt is None or dt.tzinfo is None:
        return dt
    return dt.astimezone(_CN_TZ).replace(tzinfo=None)


def _normalize_freq(freq: str | None) -> str | None:
    text = (freq or "1m").strip().lower()
    if text in {"1m", "1min", "min", "minute"}:
        return "1m"
    if text in {"5m", "5min"}:
        return "5m"
    return None


def _bars_needed(period: str, start_time: datetime | None) -> int:
    """按窗口起点估算需要回看多少根(服务端只给「最近 N 根」, 不支持区间查询)。"""
    max_bars = _MAX_BARS_1M if period == "1m" else _MAX_BARS_5M
    per_day = _BARS_PER_DAY[period]
    start = _as_naive(start_time)
    if start is None:
        return per_day * 5
    now = datetime.now()
    days = max(1, (now - start).days + 1)
    # 自然日 → 交易日按 5/7 折算, 再留 5 个交易日缓冲
    trading_days = int(days * 5 / 7) + 5
    return min(max_bars, max(per_day * trading_days, per_day))


class EltdxProvider:
    """通达信 Provider(minute / depth5)。"""

    name = "eltdx"
    builtin = True
    minute_history_days = 100  # 1 分钟线约 100 个交易日

    def __init__(self) -> None:
        self.config = _EltdxConfig()
        self._client: EltdxClient | None = None

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            finally:
                self._client = None

    def _get_client(self) -> EltdxClient:
        if self._client is None:
            self._client = EltdxClient()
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
        parts = [
            df
            for df in self.iter_minute(
                symbols,
                start_time=start_time,
                end_time=end_time,
                asset_type=asset_type,
                freq=freq,
                on_chunk_done=on_chunk_done,
            )
            if not df.is_empty()
        ]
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
        period = _normalize_freq(freq)
        if not symbols or period is None:
            if on_chunk_done:
                on_chunk_done(0, 0)
            return
        client = self._get_client()
        count = _bars_needed(period, start_time)
        start_dt = _as_naive(start_time)
        end_dt = _as_naive(end_time)
        total = len(symbols)
        done = 0
        for offset in range(0, total, _SYMBOL_BATCH):
            batch = symbols[offset : offset + _SYMBOL_BATCH]
            try:
                fetched = client.minute_bars(
                    batch, period=period, count=count, all_pages=True
                )
            except EltdxError as exc:
                logger.warning("通达信分钟K批量失败(%d 只): %s", len(batch), exc)
                fetched = {}
            rows: list[dict] = []
            for symbol in batch:
                for dt, open_, high, low, close, volume_hand, amount in fetched.get(symbol, ()):
                    if start_dt is not None and dt < start_dt:
                        continue
                    if end_dt is not None and dt > end_dt:
                        continue
                    rows.append(
                        {
                            "symbol": symbol,
                            "datetime": dt,
                            "open": open_,
                            "high": high,
                            "low": low,
                            "close": close,
                            "volume": volume_hand,
                            "amount": amount,
                        }
                    )
            yield pl.DataFrame(rows, schema=_MINUTE_SCHEMA)
            done += len(batch)
            if on_chunk_done:
                on_chunk_done(done, total)

    # ---- depth5 ----
    def get_depth_batch(self, symbols: list[str]) -> dict[str, dict]:
        if not symbols:
            return {}
        client = self._get_client()
        stamps = client.quotes(symbols)
        out: dict[str, dict] = {}
        for symbol, entry in stamps.items():
            if not entry.get("bid_prices") and not entry.get("ask_prices"):
                continue  # 停牌/无盘口
            out[symbol] = {
                "bid_prices": entry.get("bid_prices", []),
                "bid_volumes": entry.get("bid_volumes", []),
                "ask_prices": entry.get("ask_prices", []),
                "ask_volumes": entry.get("ask_volumes", []),
                "timestamp": int(time.time() * 1000),
            }
        return out

    # ---- 设置页试拉 ----
    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        if dataset == "minute":
            syms = [s for s in (symbols or [])][:3] or ["600519.SH"]
            end = datetime.now()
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
            "error": f"eltdx 插件未接入 {dataset} 数据集(自动回退已配置数据源)",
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


__all__ = ["EltdxProvider", "availability"]
