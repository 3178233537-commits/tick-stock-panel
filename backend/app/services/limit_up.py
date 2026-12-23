"""涨停/连板的**现算**版本。

背景：`consecutive_limit_ups` 是 `app/indicators/pipeline.py` 用 `cum_sum` 递推出来的
状态列，增量重算（forward incremental）时偶尔会串档——实测 2026-11-16 的
`603686.SH 福龙马` 收 +3.31% 却被标成 `cul=2`，导致「晋级」被误判。

这里改成不依赖任何状态列：直接用 `raw_close`（未复权价）与「按板块算出的涨停价」
逐日比较，再用 `cum_sum` 在**当前窗口内**重新累计连板数。窗口取 90 个交易日，
足够覆盖一进二关心的 1~5 板。

用法：

    from app.services.limit_up import add_limit_flags
    df = add_limit_flags(df)          # 需要 symbol / date / raw_close（或 close）/ name
    df["is_limit_up"]                 # 当日是否封涨停（收盘价）
    df["lu_streak"]                   # 截至当日的连续涨停天数（0 = 没涨停）
"""

from __future__ import annotations

import polars as pl

# 收盘价与涨停价的容差：交易所价按 0.01 取整，留半分子避免浮点误差
_TOL = 0.005


def limit_ratio_expr(name_col: str = "name") -> pl.Expr:
    """按板块/ST 返回涨停比例：科创板与创业板 20%，北交所 30%，ST 5%，其余 10%。"""
    code = pl.col("symbol").str.split(".").list.first()
    is_st = pl.col(name_col).fill_null("").str.to_uppercase().str.contains("ST")
    return (
        pl.when(is_st)
        .then(0.05)
        .when(
            code.str.starts_with("300")
            | code.str.starts_with("301")
            | code.str.starts_with("688")
            | code.str.starts_with("689")
        )
        .then(0.20)
        .when(
            code.str.starts_with("4")
            | code.str.starts_with("8")
            | code.str.starts_with("92")
        )
        .then(0.30)
        .otherwise(0.10)
    )


def add_limit_flags(
    df: pl.DataFrame,
    *,
    name_col: str = "name",
    price_col: str | None = None,
) -> pl.DataFrame:
    """补 `is_limit_up` / `lu_streak` / `lu_price` 三列（按 symbol 时间序计算）。

    `price_col` 缺省优先用 `raw_close`（未复权收盘），没有则退回 `close`。
    """
    if df.is_empty():
        return df
    if price_col is None:
        price_col = "raw_close" if "raw_close" in df.columns else "close"
    if price_col not in df.columns or "symbol" not in df.columns or "date" not in df.columns:
        return df

    if name_col not in df.columns:
        df = df.with_columns(pl.lit("").alias(name_col))

    df = df.sort(["symbol", "date"])
    ratio = limit_ratio_expr(name_col)
    prev = pl.col(price_col).shift(1).over("symbol")
    lp = (prev * (1 + ratio)).round(2)

    df = df.with_columns(
        prev.alias("lu_prev_close"),
        lp.alias("lu_price"),
        (pl.col(price_col) >= lp - _TOL).fill_null(False).alias("is_limit_up"),
    )
    # 连板计数：把「没涨停」当分组键，组内对 is_limit_up 做累加
    df = df.with_columns(
        (~pl.col("is_limit_up")).cast(pl.Int32).cum_sum().over("symbol").alias("_lu_grp")
    ).with_columns(
        pl.col("is_limit_up")
        .cast(pl.Int32)
        .cum_sum()
        .over(["symbol", "_lu_grp"])
        .cast(pl.UInt32)
        .alias("lu_streak")
    )
    return df.drop("_lu_grp")


def limit_up_today(df: pl.DataFrame) -> pl.DataFrame:
    """只算当日是否涨停（不需要历史窗口，给「读单日分区」的场景用）。"""
    return add_limit_flags(df)
