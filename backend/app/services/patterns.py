"""K 线形态因子（源自聚宽「四模式量化—趋势」的 calculate_micro_structure）。

只做纯计算，不读盘、不依赖数据库，供 f2s / eod / 策略 filter 复用。

字段口径（与原文一致）：
    body_ratio          = |close-open| / (high-low)
    upper_shadow_ratio  = (high-max(open,close)) / (high-low)
    lower_shadow_ratio  = (min(open,close)-low) / (high-low)
    close_position      = (close-low) / (high-low)
    open_position       = (open-low) / (high-low)
    hammer              = 下影>0.5 且 实体<0.3 且 上影<0.1
    engulfing           = 阳包阴（今收>今开、昨收<昨开、今收>昨开、今开<昨收）
    low_open_high_close = 开盘位置<0.3 且 收盘位置>0.6
    long_lower_shadow   = 下影比 > 2×实体比（宽松版锤子，用于打分成）
"""

from __future__ import annotations

import polars as pl

_EPS = 1e-6


def kline_pattern_exprs() -> list[pl.Expr]:
    """返回一组基于 open/high/low/close 的形态列表达式。

    输入 DataFrame 必须含 open/high/low/close 四列（且按 symbol 排序后的当根 K 线）。
    """
    rng = (pl.col("high") - pl.col("low")).clip(lower_bound=_EPS)
    body = (pl.col("close") - pl.col("open")).abs()
    upper = pl.col("high") - pl.max_horizontal(pl.col("open"), pl.col("close"))
    lower = pl.min_horizontal(pl.col("open"), pl.col("close")) - pl.col("low")

    body_ratio = (body / rng).alias("body_ratio")
    upper_ratio = (upper / rng).alias("upper_shadow_ratio")
    lower_ratio = (lower / rng).alias("lower_shadow_ratio")
    cpos = ((pl.col("close") - pl.col("low")) / rng).alias("close_position")
    opos = ((pl.col("open") - pl.col("low")) / rng).alias("open_position")

    return [
        body_ratio,
        upper_ratio,
        lower_ratio,
        cpos,
        opos,
        (
            (lower_ratio > 0.5) & (body_ratio < 0.3) & (upper_ratio < 0.1)
        ).alias("hammer"),
        (
            (pl.col("close") > pl.col("open"))
            & (pl.col("close").shift(1).over("symbol") < pl.col("open").shift(1).over("symbol"))
            & (pl.col("close") > pl.col("open").shift(1).over("symbol"))
            & (pl.col("open") < pl.col("close").shift(1).over("symbol"))
        ).alias("engulfing"),
        (
            (opos < 0.3) & (cpos > 0.6)
        ).alias("low_open_high_close"),
        (
            (lower_ratio > 0.45) & (lower_ratio > body_ratio * 2.0)
        ).alias("long_lower_shadow"),
    ]


def add_kline_patterns(df: pl.DataFrame) -> pl.DataFrame:
    """在原表上追加形态列（不改行数、不改顺序）。"""
    if df.height == 0:
        return df
    need = {"open", "high", "low", "close"}
    if not need.issubset(set(df.columns)):
        return df
    return df.with_columns(kline_pattern_exprs())


def pattern_label(row: dict) -> str:
    """把形态布尔量压成一个中文短标签，用于表格展示。"""
    tags: list[str] = []
    if row.get("hammer"):
        tags.append("锤子")
    if row.get("engulfing"):
        tags.append("阳包阴")
    elif row.get("long_lower_shadow"):
        tags.append("长下影")
    cpos = row.get("close_position")
    if isinstance(cpos, (int, float)) and cpos >= 0.85:
        tags.append("收最高")
    elif isinstance(cpos, (int, float)) and cpos <= 0.15:
        tags.append("收最低")
    return "·".join(tags)
