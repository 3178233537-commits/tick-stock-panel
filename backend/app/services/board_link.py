"""一进二 / 尾盘选股用的「板块归属」：按走势相关性挑板块。

同花顺行业分类（三级/二级）颗粒度粗，涨停股往往属于某个小题材。这里优先用**概念**：
对每只股票，把它近 N 日日收益与它所属每个概念指数（成员等权平均收益）做相关，
取相关性最高的那个概念作为它的「走势板块」；相关性都不够高时回退到同花顺行业。

产物：`data/f2s/board_link.parquet`，列
`symbol, board, board_corr, board_members, board_top, board_alt, board_alt_corr, board_kind`。
`board_top` 是同一板块里相关性最高的前 1 名标记，供前端做「板块龙头」提示；
`board_alt` 是次优板块（主标签回退到行业时，放概念最优解）。
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import numpy as np
import polars as pl

LOGGER = logging.getLogger(__name__)

LINK_DIR = "board_link"
LINK_FILE = "board_link.parquet"
DEFAULT_DAYS = 21
MAX_MEMBERS = 400
MIN_CORR = 0.30
INDUSTRY_MARGIN = 0.03
_MIN_MEMBERS = 3
_MIN_OBS = 20

_CACHE: dict[str, tuple[float, pl.DataFrame]] = {}


def _link_path(data_dir: Path) -> Path:
    return Path(data_dir) / "f2s" / LINK_FILE


def _days(data_dir: Path, days: int) -> list[str]:
    root = Path(data_dir) / "kline_daily_enriched"
    names = sorted(p.name.split("=")[1] for p in root.glob("date=*") if "=" in p.name)
    return names[-days:] if days and len(names) > days else names


def _close_matrix(data_dir: Path, days: list[str]) -> pl.DataFrame | None:
    frames: list[pl.DataFrame] = []
    for day in days:
        path = Path(data_dir) / "kline_daily_enriched" / f"date={day}" / "part.parquet"
        if not path.exists():
            continue
        try:
            df = pl.read_parquet(path, columns=["symbol", "close"])
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("board_link read %s failed: %s", path, exc)
            continue
        frames.append(df.select(pl.col("symbol"), pl.col("close").alias(day)))
    if len(frames) < _MIN_OBS:
        return None
    wide = frames[0]
    for f in frames[1:]:
        wide = wide.join(f, on="symbol", how="full", coalesce=True)
    return wide.sort("symbol")


def _top_boards(
    symbols: list[str],
    z: np.ndarray,
    rets: np.ndarray,
    kind: str,
    *,
    max_members: int | None = None,
    top_n: int = 2,
) -> list[list[tuple[str, float, int]]]:
    """逐股算出「所属板块」里走势最相关的 top_n 个，按相关性降序。

    只在股票**真实属于**的板块里比；成员过少（<_MIN_MEMBERS）或成员过多
    （``max_members``，即融资融券这类"大筐"）的板块不参与打分。
    """
    from app.strategy.market_data import get_board_membership

    empty: list[list[tuple[str, float, int]]] = [[] for _ in symbols]
    member = get_board_membership(kind, 1 if kind == "industry" else 0)
    if member is None or getattr(member, "height", 0) == 0:
        return empty

    index = {s: i for i, s in enumerate(symbols)}
    member = member.filter(pl.col("symbol").is_in(symbols))
    if member.height == 0:
        return empty
    names: list[str] = sorted(set(member["board"].to_list()))
    mat = np.zeros((rets.shape[1], len(names)), dtype=np.float64)
    counts = np.zeros(len(names), dtype=np.int32)
    membership: dict[int, list[int]] = {}
    for j, name in enumerate(names):
        idx = [
            index[s]
            for s in member.filter(pl.col("board") == name)["symbol"].to_list()
            if s in index
        ]
        membership[j] = idx
        counts[j] = len(idx)
        if len(idx) >= _MIN_MEMBERS:
            mat[:, j] = np.nanmean(rets[idx, :], axis=0)

    usable = counts >= _MIN_MEMBERS
    if max_members is not None:
        usable &= counts <= max_members
    ok = np.where(usable)[0]
    if ok.size == 0:
        return empty

    sub = mat[:, ok]
    mu = sub.mean(axis=0, keepdims=True)
    sd = sub.std(axis=0, keepdims=True)
    sd[sd == 0] = 1.0
    corr = (z @ ((sub - mu) / sd)) / rets.shape[1]

    mask = np.full(corr.shape, False)
    for k, j in enumerate(ok):
        idx = membership.get(int(j)) or []
        if idx:
            mask[idx, k] = True
    corr = np.where(mask, corr, -np.inf)

    order = np.argsort(-corr, axis=1)
    out: list[list[tuple[str, float, int]]] = []
    for i in range(len(symbols)):
        picks: list[tuple[str, float, int]] = []
        for k in order[i]:
            c = float(corr[i, int(k)])
            if not np.isfinite(c):
                break
            cj = int(ok[int(k)])
            picks.append((names[cj], c, int(counts[cj])))
            if len(picks) >= top_n:
                break
        out.append(picks)
    return out


def build(data_dir: Path, days: int = DEFAULT_DAYS) -> dict:
    """重算板块归属表。返回 {ok, rows, concepts, days, industry_fallback, updated_at}。

    口径（相对旧版的三点改进）：
    1. 默认只看近 21 个交易日（20 个收益样本）——题材是短周期的东西，
       60 日会把"上个月的主题"算进来；
    2. 成员数超过 ``MAX_MEMBERS`` 的"大筐"概念（融资融券、沪深股通、宽基指数等）
       不参与打分；
    3. 最高相关性低于 ``MIN_CORR`` 时改用同花顺行业（``board_kind="industry"``），
       概念最优解放进 ``board_alt``，避免给出"哪条都不像"的标签。
    """
    data_dir = Path(data_dir)
    day_list = _days(data_dir, days)
    wide = _close_matrix(data_dir, day_list)
    if wide is None:
        return {"ok": False, "error": f"可用交易日不足（{len(day_list)}）"}

    day_cols = [c for c in wide.columns if c != "symbol"]
    symbols = wide["symbol"].to_list()
    mat = wide.select(day_cols).to_numpy().astype(np.float64)
    with np.errstate(invalid="ignore", divide="ignore"):
        rets = mat[:, 1:] / mat[:, :-1] - 1.0
    rets = np.where(np.isfinite(rets), rets, np.nan)
    if rets.shape[1] < _MIN_OBS:
        return {"ok": False, "error": "交易日不足"}

    # 标准化（nan 视为 0 收益）
    filled = np.nan_to_num(rets, nan=0.0)
    mu = filled.mean(axis=1, keepdims=True)
    sd = filled.std(axis=1, keepdims=True)
    sd[sd == 0] = 1.0
    z = (filled - mu) / sd

    concept_top = _top_boards(symbols, z, rets, "concept", max_members=MAX_MEMBERS, top_n=2)
    industry_top = _top_boards(symbols, z, rets, "industry", top_n=1)

    rows = []
    fell_back = 0
    weak = 0
    for i, sym in enumerate(symbols):
        picks = concept_top[i]
        if not picks:
            # 概念成员表里没有可用概念（成员过少或全是"大筐"），直接用行业兜底
            if industry_top[i]:
                iname, icorr, imembers = industry_top[i][0]
                rows.append(
                    {
                        "symbol": sym,
                        "board": iname,
                        "board_corr": float(icorr),
                        "board_members": int(imembers),
                        "board_alt": None,
                        "board_alt_corr": None,
                        "board_kind": "industry",
                    }
                )
                fell_back += 1
            continue
        name, corr, members = picks[0]
        alt: str | None = picks[1][0] if len(picks) > 1 else None
        alt_corr: float | None = picks[1][1] if len(picks) > 1 else None
        kind = "concept"
        # 概念相关性太弱（都不像）而行业明显更贴时，才换成行业标签；
        # 概念本来就能打时就保留题材口径，避免"半导体"这类大行业吃掉小题材。
        if industry_top[i]:
            iname, icorr, imembers = industry_top[i][0]
            if corr < MIN_CORR and icorr >= MIN_CORR and icorr > corr + INDUSTRY_MARGIN:
                alt, alt_corr = name, corr
                name, corr, members, kind = iname, icorr, imembers, "industry"
                fell_back += 1
        if corr < MIN_CORR:
            weak += 1
        rows.append(
            {
                "symbol": sym,
                "board": name,
                "board_corr": float(corr),
                "board_members": int(members),
                "board_alt": alt,
                "board_alt_corr": None if alt_corr is None else float(alt_corr),
                "board_kind": kind,
            }
        )
    if not rows:
        return {"ok": False, "error": "没有可用的概念归属"}

    out = pl.DataFrame(rows).sort("board_corr", descending=True)
    out = out.with_columns(
        pl.col("board_corr").rank("ordinal", descending=True).over("board").alias("board_rank")
    )
    out = out.with_columns((pl.col("board_rank") == 1).alias("board_top")).drop("board_rank")

    path = _link_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    out.write_parquet(path)
    _CACHE.pop(str(path), None)
    return {
        "ok": True,
        "rows": out.height,
        "concepts": int(out["board"].n_unique()),
        "days": len(day_list),
        "industry_fallback": fell_back,
        "weak_links": weak,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "path": str(path),
    }


def load(data_dir: Path) -> pl.DataFrame | None:
    """读取归属表（按 mtime 缓存）。"""
    path = _link_path(data_dir)
    if not path.exists():
        return None
    key = str(path)
    mtime = path.stat().st_mtime
    hit = _CACHE.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        df = pl.read_parquet(path)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("board_link load failed: %s", exc)
        return None
    _CACHE[key] = (mtime, df)
    return df


def status(data_dir: Path) -> dict:
    path = _link_path(data_dir)
    if not path.exists():
        return {"ok": False, "exists": False}
    df = load(data_dir)
    return {
        "ok": True,
        "exists": True,
        "rows": 0 if df is None else df.height,
        "boards": 0 if df is None else df["board"].n_unique(),
        "updated_at": datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
    }
