"""龙头战法 — 数据装配层。

把「仓库里的日线/分钟线/五档/板块归属」拼成页面需要的四块数据：
情绪周期概览、连板梯队、一进二打分、断板接力。

设计约束（见 CONTRIBUTING.md）：
- 复用仓库既有能力：涨跌停/连板/炸板判定走 `app.indicators.pipeline.compute_limit_signals`
  （与连板梯队页、复盘页同一套判定价，唯一权威），
  市场阶段用 `app.services.market_phase.classify_phase_series`（唯一权威），
  五档用 `DepthService.get_sealed_map`，板块归属用 `board_link`，不另起一套口径。
- 只窄读需要的列：日线分区按目录逐日读取（与 ScreenerService.load_prior_consecutive
  同做法），避免 `_load_enriched_for_date` 的 9 日全量指标重算。
- 快照按 (as_of) 缓存 30 秒，避免 3 个端点各自重复读盘。
"""

from __future__ import annotations

import itertools
import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.request
from concurrent import futures
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from app.custom.longtou import auction as auction_rules
from app.custom.longtou import dome, kpl, lhb, lhf, rules, sources, ztpool
from app.custom.longtou import plan as plan_rules
from app.indicators.pipeline import compute_limit_signals

logger = logging.getLogger(__name__)



_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE


def _http_text(url: str, *, headers: dict[str, str] | None = None, timeout: float = 15.0) -> str | None:
    """取一段文本（新浪 5 分钟线是 JSONP，不是纯 JSON）。失败返回 None。"""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
            ),
            **(headers or {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None


def _curve_stats(rets: list[float]) -> dict[str, Any]:
    """把逐日收益率(%)折成累计收益 / 最大回撤 / 日胜率（等权、按日复利）。

    回撤用「累计净值 / 历史峰值 - 1」，与资金曲线口径一致；不做年化，
    样本只有十几个交易日，年化会放大成离谱数字。
    """
    cum = 1.0
    peak = 1.0
    dd = 0.0
    wins = 0
    for ret in rets:
        cum *= 1.0 + ret / 100.0
        peak = max(peak, cum)
        dd = min(dd, cum / peak - 1.0)
        if ret > 0:
            wins += 1
    return {
        "days": len(rets),
        "cum_ret": round((cum - 1.0) * 100.0, 2),
        "max_drawdown": round(dd * 100.0, 2),
        "win_rate": round(wins * 100.0 / len(rets), 1) if rets else None,
        "avg_ret": round(sum(rets) / len(rets), 2) if rets else None,
    }


def _as_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None

def _ffill(values: list[Any]) -> list[Any]:
    """按顺序前向填充（首个非空之前保持 None）。

    竞价挂单量是存量指标：某分钟没有新快照时，真实状态仍是上一次的值。
    """
    out: list[Any] = []
    prev: Any = None
    for value in values:
        if value is not None:
            prev = value
        out.append(prev if value is None else value)
    return out


WINDOW_DAYS = 30
# 连板高度靠 `consecutive_limit_ups` 累加，只有"展示窗口"的 30 天会让窗口起点附近的
# 连板数被截断（11-17 有 5 板股，窗口从 10 月开始时只能数到 3 板）。多读 40 个交易日
# 作为预热，算完信号再裁回展示窗口。
WARMUP_DAYS = 40
CACHE_TTL = 30.0
RECORD_TTL = 180.0
# 5 分钟线（新浪上限 1023 根 ≈ 22 个交易日）缓存 30 分钟
MIN5_TTL = 1800.0  # 战绩重放结果缓存：一次要扫十几天的快照，别每次开页面都重算
_MINUTE_TOL = 0.011  # 分钟线最高价与涨停价的比较容差（分钟价已复权到当日口径）

# compute_limit_signals 需要的信号列（needed 之外的列不会被注入）。
_LIMIT_SIGNALS = [
    "limit_up_price",
    "limit_down_price",
    "consecutive_limit_ups",
    "consecutive_limit_downs",
    "signal_limit_up",
    "signal_limit_down",
    "signal_broken_limit_up",
]

_READ_COLS = [
    "symbol",
    "date",
    "open",
    "high",
    "low",
    "close",
    "raw_close",
    "raw_high",
    "raw_low",
    "volume",
    "amount",
    "turnover_rate",
    "consecutive_limit_ups",
]


def _series(
    row: dict[str, Any],
    times: list[str],
    suffix: str,
    to_num: Any,
    scale: float,
) -> list[float | None]:
    """把 lhfupan 行的 "{分钟}_{字段}" 抽成与 times 对齐的数组（顺带换算单位）。"""
    out: list[float | None] = []
    for t in times:
        val = to_num(row.get(f"{t}_{suffix}"))
        out.append(None if val is None else round(val / scale, 3))
    return out


def _kpl_fallback_note(state: str) -> str:
    """开盘啦标签拿不到时，给页面一句能看懂的原因。"""
    if state == "starting":
        return "开盘啦行情接口正在取数，本次标签临时用同花顺概念；稍等后点刷新即可切回开盘啦"
    if state == "missing":
        return "开盘啦行情接口不可用（网络或未开通），板块标签暂时用同花顺概念"
    if state == "failed":
        return "开盘啦行情接口请求失败（可能被限流），板块标签暂时用同花顺概念"
    return "开盘啦行情接口暂时取不到数据，板块标签暂时用同花顺概念"


class LongtouService:
    """龙头战法快照服务（每个 app.state.repo 一个实例，带 30s 缓存）。"""

    def __init__(self, repo) -> None:
        self.repo = repo
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._cache: dict[date, tuple[float, dict[str, Any]]] = {}
        self._cycle_cache: dict[tuple[date, int], tuple[float, dict[str, Any]]] = {}
        self._ff_map: dict[str, float] | None = None
        self._ff_stamp: float = 0.0
        self._ff_store: sources.FreeFloatStore | None = None
        self._ff_ensured_day: date | None = None
        self._tx_cache: dict[str, tuple[float, sources.TencentAuction | None]] = {}
        self._dome_cache: tuple[float, dict[str, Any]] | None = None
        self._zt_store: ztpool.LimitPoolStore | None = None
        self._lhb_cache: lhb.LhbStore | None = None
        self._record_cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
        self._min5_cache: dict[str, tuple[float, dict[str, list[dict[str, Any]]]]] = {}
        self._kpl_labels_cache: tuple[str, float, dict[str, dict[str, Any]]] | None = None
        self._kpl_state = "unknown"

    # ------------------------------------------------------------ 目录/日期

    def _enriched_dir(self):
        from app.tickflow.repository import enriched_dirname

        return self.repo.store.data_dir / enriched_dirname("stock")

    def partition_dates(self, as_of: date | None = None, limit: int = 120) -> list[date]:
        """enriched 目录里 ≤ as_of 的交易日（由近到远），用于日期选择与窗口读取。"""
        root = self._enriched_dir()
        try:
            entries = list(root.iterdir())
        except OSError:
            return []
        days: list[date] = []
        for part in entries:
            if not part.name.startswith("date="):
                continue
            try:
                day = date.fromisoformat(part.name[5:])
            except ValueError:
                continue
            if as_of is not None and day > as_of:
                continue
            days.append(day)
        days.sort(reverse=True)
        return days[:limit]

    def resolve_as_of(self, as_of: date | None = None) -> date:
        if as_of is not None:
            return as_of
        days = self.partition_dates(limit=1)
        if days:
            return days[0]
        latest = self.repo.latest_enriched_date("stock") or self.repo.latest_daily_date()
        if latest is None:
            raise ValueError("没有可用的日线数据")
        return latest

    # ------------------------------------------------------------ 读盘

    def _load_window_with_tail(self, as_of: date, dates: list[date]) -> pl.DataFrame:
        """加载窗口，并把帧尾锚到最新交易日，再裁回 `as_of` 及之前。

        `compute_limit_signals` 依赖"上一行的收盘"算涨停价；帧的最后一个交易日没有
        后继行可用时，它会退化为用当日收盘当昨收（涨跌停价因此虚高、涨停被漏判）。
        查询历史日期时把 as_of 之后的交易日也读进来当"尾巴"，算完再裁掉，历史日期
        的判定价就与最新一天同源了。
        """
        window = self._load_window(dates)
        if window.is_empty():
            return window
        try:
            latest = self.partition_dates(None, limit=1)
        except Exception as e:  # noqa: BLE001
            logger.debug("龙头战法: 取最新交易日失败: %s", e)
            latest = []
        if latest and latest[0] > as_of:
            tail = [d for d in self.partition_dates(latest[0], limit=12) if d > as_of]
            if tail:
                blended = self._load_window(tail + dates)
                if not blended.is_empty():
                    window = blended.filter(pl.col("date") <= as_of)
        return window

    def _load_window(self, dates: list[date]) -> pl.DataFrame:
        """读取窗口内每日分区（仅需要的列），拼成一张长表。"""
        root = self._enriched_dir()
        frames: list[pl.DataFrame] = []
        for day in dates:
            path = root / f"date={day.isoformat()}" / "part.parquet"
            if not path.exists():
                continue
            try:
                schema = pl.scan_parquet(path).collect_schema().names()
            except Exception as e:  # noqa: BLE001
                logger.warning("龙头战法: 分区 schema 读取失败 %s: %s", path, e)
                continue
            cols = [c for c in _READ_COLS if c in schema]
            if "symbol" not in cols or "raw_close" not in cols:
                continue
            try:
                frames.append(pl.read_parquet(path, columns=cols))
            except Exception as e:  # noqa: BLE001
                logger.warning("龙头战法: 分区读取失败 %s: %s", path, e)
        if not frames:
            return pl.DataFrame()
        df = pl.concat([f.with_columns(pl.col("date").cast(pl.Date)) for f in frames], how="diagonal_relaxed")
        # 必须显式按 (symbol, date) 升序排：后续用 shift(1).over("symbol") 取昨收，
        # 分区读取顺序/行顺序都不保证，未排序会让"昨收"取到别的交易日（曾出现 +1000% 的荒唐涨幅）。
        df = df.sort(["symbol", "date"])
        return self._augment(df)

    def _augment(self, df: pl.DataFrame) -> pl.DataFrame:
        """补名称/股本/涨跌停判定价/连板/炸板/一字 等派生列。

        涨跌停判定**不自己算**：走 `app.indicators.pipeline.compute_limit_signals`
        （与连板梯队页、复盘页同一套判定价 + 除权/新股无涨跌幅窗口处理），
        否则本页的涨停/跌停/炸板家数会和面板其他页对不上。
        """
        inst = self.repo.get_instruments_asset("stock")
        if inst.is_empty():
            inst = self.repo.get_instruments()
        # 注意：**不能**把 instruments 的 limit_up/limit_down 传进去。
        # 那两列是「当前交易日的涨停/跌停价快照」，喂给历史窗口等于每一天都拿
        # 今天的涨跌停价做判定，涨停家数会虚高（实测 11-27 会冒出 437 家）。
        # 让 compute_limit_signals 用窗口内 prev_close ×(1+涨跌幅比例) 自己算。
        inst_cols = [
            c
            for c in [
                "symbol", "name", "float_shares", "total_shares", "listing_date",
            ]
            if c in inst.columns
        ]
        inst = inst.select(inst_cols).unique("symbol")

        # compute_limit_signals 的必需输入：change_pct 与 vol_ratio_5d。
        # 窗口已按 (symbol, date) 升序排过，shift 才是"上一交易日"。
        df = df.with_columns(
            (
                pl.col("raw_close").cast(pl.Float64)
                / pl.col("raw_close").cast(pl.Float64).shift(1).over("symbol")
                - 1.0
            )
            .mul(100.0)
            .alias("change_pct"),
            (
                pl.col("volume").cast(pl.Float64)
                / pl.col("volume").cast(pl.Float64).shift(1).rolling_mean(5).over("symbol")
            ).alias("vol_ratio_5d"),
        )
        df = compute_limit_signals(df, inst, needed=_LIMIT_SIGNALS)
        # 名称/股本要在信号计算之后 join：compute_limit_signals 只回传它认识的列。
        join_cols = [c for c in ["symbol", "name", "float_shares", "total_shares"] if c in inst.columns]
        df = df.join(inst.select(join_cols), on="symbol", how="left")
        if "name" not in df.columns:
            df = df.with_columns(pl.lit("").alias("name"))

        price = pl.col("raw_close").cast(pl.Float64)
        lu_price = pl.col("limit_up_price").cast(pl.Float64)
        ld_price = pl.col("limit_down_price").cast(pl.Float64)
        is_limit = pl.col("signal_limit_up").fill_null(False)
        # 一字板：全天都封在涨停价（不用 open，避开前复权价与不复权判定价的口径差）。
        one_word = (
            is_limit
            & (pl.col("raw_high").cast(pl.Float64) <= lu_price + rules.LIMIT_TOL)
            & (pl.col("raw_low").cast(pl.Float64) >= lu_price - rules.LIMIT_TOL)
        ).fill_null(False)
        float_shares = (
            pl.col("float_shares").cast(pl.Float64) if "float_shares" in df.columns else pl.lit(None)
        )
        turnover = (
            pl.col("turnover_rate").cast(pl.Float64) if "turnover_rate" in df.columns else pl.lit(None)
        )
        return df.with_columns(
            is_limit.alias("is_limit_up"),
            pl.col("signal_broken_limit_up").fill_null(False).alias("is_broken"),
            pl.col("signal_limit_down").fill_null(False).alias("is_limit_down"),
            pl.col("consecutive_limit_ups").fill_null(0).cast(pl.Int32).alias("lu_streak"),
            lu_price.round(2).alias("lu_price"),
            ld_price.round(2).alias("ld_price"),
            pl.col("change_pct").cast(pl.Float64).alias("change_pct_calc"),
            (float_shares * price / 1e8).cast(pl.Float64).alias("circ_yi"),
            turnover.alias("turnover_calc"),
            one_word.alias("is_one_word"),
            # 盘中口径：只做"曾/未"提示，不进入连板与梯队计算（否则会与收盘口径打架）。
            (pl.col("raw_high").cast(pl.Float64) >= lu_price - rules.LIMIT_TOL)
            .fill_null(False)
            .alias("is_limit_up_intraday"),
            (pl.col("raw_low").cast(pl.Float64) <= ld_price + rules.LIMIT_TOL)
            .fill_null(False)
            .alias("is_limit_down_intraday"),
        )

    # ------------------------------------------------------------ 快照

    def snapshot(self, as_of: date | None = None, app_state: Any = None) -> dict[str, Any]:
        """返回页面所需的完整快照（带 30s 进程缓存）。

        并发请求只构建一次（单飞）：页面同时打多个接口，若各自冷启动构建
        全量快照，8 份 3~4 秒的计算会串成十几秒，看起来就是「打不开」。
        """
        target = self.resolve_as_of(as_of)
        cached = self._cached_snapshot(target)
        if cached is not None:
            return cached
        with self._build_lock:
            cached = self._cached_snapshot(target)
            if cached is not None:
                return cached
            snap = self._build(target, app_state)
            with self._lock:
                if len(self._cache) > 8:
                    self._cache.clear()
                self._cache[target] = (time.monotonic(), snap)
            return snap

    def _cached_snapshot(self, target: date) -> dict[str, Any] | None:
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(target)
            if hit and now - hit[0] < CACHE_TTL:
                return hit[1]
        return None

    def cycle(
        self,
        as_of: date | None = None,
        days: int = 30,
        app_state: Any = None,
    ) -> dict[str, Any]:
        """情绪周期矩阵（交易日 × 板高天梯）。天数可调，独立缓存，不与概览互相覆盖。"""
        target = self.resolve_as_of(as_of)
        span = max(10, min(120, int(days)))
        key = (target, span)
        cached = self._cached_cycle(key)
        if cached is not None:
            return cached
        with self._build_lock:
            cached = self._cached_cycle(key)
            if cached is not None:
                return cached
            return self._build_cycle(target, span, app_state, key)

    def _cached_cycle(self, key: tuple[date, int]) -> dict[str, Any] | None:
        now = time.monotonic()
        with self._lock:
            hit = self._cycle_cache.get(key)
            if hit and now - hit[0] < CACHE_TTL:
                return hit[1]
        return None

    def _build_cycle(
        self, target: date, span: int, app_state: Any, key: tuple[date, int]
    ) -> dict[str, Any]:
        wanted = max(span, WINDOW_DAYS)
        dates = self.partition_dates(target, limit=wanted + WARMUP_DAYS)
        if not dates or dates[0] != target:
            raise ValueError(f"{target} 没有日线数据")
        window = self._load_window_with_tail(target, dates)
        if window.is_empty():
            raise ValueError(f"{target} 日线为空")
        # 预热用掉的更早交易日不参与展示/统计，只用来把连板数累加对。
        keep = set(dates[:wanted])
        window = window.filter(pl.col("date").is_in(list(keep)))
        dates = dates[:wanted]

        plates = self._load_plates()
        if not plates.is_empty() and "board" in plates.columns:
            window = window.join(
                plates.select(pl.col("symbol"), pl.col("board").alias("plate")).unique("symbol"),
                on="symbol",
                how="left",
            )

        daily = self._daily_aggregates(window)
        if not daily:
            raise ValueError(f"{target} 无可用聚合数据")
        emotion = self._emotion_series(daily)
        phase_info = self._phase(daily, target)

        last = daily[-1]
        prev = daily[-2] if len(daily) > 1 else {}
        max_boards = int(last.get("max_boards") or 0)
        prev_max = int(prev.get("max_boards") or 0) if prev else None
        broken_rate = emotion.get("broken_rate")
        node = rules.phase_to_node(
            phase_info["phase"],
            stage=emotion["stage"],
            max_boards=max_boards,
            prev_max_boards=prev_max,
            limit_down=int(last.get("limit_down") or 0),
            broken_rate=broken_rate,
        )

        rows = self._cycle_matrix(window, daily, emotion, max_days=span)
        if not rows:
            raise ValueError(f"{target} 无法构建周期矩阵")

        sealed = self._load_sealed(target, app_state)
        seal_rate = last.get("seal_rate")
        promo_rate = last.get("promo_rate")
        last_day = window.filter(pl.col("date") == target)
        last_lu = last_day.filter(pl.col("is_limit_up").fill_null(False))
        # _load_window 不带 is_st 列（ST 判定在 _stock_rows 里做），这里按名字判一次。
        st_cnt = sum(1 for n in last_lu["name"].to_list() if rules.is_st(n or ""))
        payload = {
            "as_of": target.isoformat(),
            "quality": {
                "minute_ready": self._minute_ready(target),
                "sealed_ready": bool(sealed),
                "plate_ready": not plates.is_empty(),
                "promo_ready": promo_rate is not None,
            },
            "market": {
                "limit_up": int(last.get("limit_up") or 0),
                "limit_down": int(last.get("limit_down") or 0),
                "broken": int(last.get("broken") or 0),
                "seal_rate": None if seal_rate is None else round(float(seal_rate) * 100.0, 1),
                "promo_rate": None if promo_rate is None else round(float(promo_rate) * 100.0, 1),
                "max_boards": max_boards,
                "first_board": int(last.get("first_board") or 0),
                "ge2": int(last.get("ge2_count") or 0),
                "st_limit_up": st_cnt,
                "count_basis": "close",
            },
            "node": node,
            "emotion": {
                "score": emotion["score"],
                "stage": emotion["stage"],
                "fade": emotion["fade"],
            },
            "days": rows,
        }
        with self._lock:
            if len(self._cycle_cache) > 12:
                self._cycle_cache.clear()
            self._cycle_cache[key] = (time.monotonic(), payload)
        return payload

    def _free_float_map(self) -> dict[str, float]:
        """自由流通股本（股）。原版擒龙算的是自由流通市值 20~150 亿。

        本机目前没有分红/股东数据，只有 `data/ext_data/free_float/part.parquet`
        （列 symbol + free_float_shares）存在时才用自由流通，否则回退流通股本，
        由 `cap_basis` 字段把口径透出到页面，避免把两种口径混着比。
        """
        path = Path(self.repo.store.data_dir) / "ext_data" / "free_float" / "part.parquet"
        if not path.exists():
            return {}
        try:
            stamp = path.stat().st_mtime
            if self._ff_stamp == stamp and self._ff_map is not None:
                return self._ff_map
            frame = pl.read_parquet(path)
            col = "free_float_shares" if "free_float_shares" in frame.columns else None
            if col is None or "symbol" not in frame.columns:
                self._ff_map, self._ff_stamp = {}, stamp
                return {}
            self._ff_map = {
                str(r["symbol"]): float(r[col])
                for r in frame.select(["symbol", col]).drop_nulls().to_dicts()
            }
            self._ff_stamp = stamp
            return self._ff_map
        except Exception as exc:  # noqa: BLE001 - 数据缺失不该让整页 500
            logger.warning("longtou: 读取自由流通失败: %s", exc)
            return {}

    def _free_float_store(self) -> sources.FreeFloatStore:
        if self._ff_store is None:
            self._ff_store = sources.FreeFloatStore(self.repo.store.data_dir)
        return self._ff_store

    def _ensure_free_float(self, symbols: list[str], *, day: date | None = None) -> None:
        """每天最多批量补一次东财股东数据，避免每个请求都打几十次上游。"""
        stamp = day or date.today()
        if self._ff_ensured_day == stamp:
            return
        try:
            added = self._free_float_store().ensure(symbols)
            self._ff_ensured_day = stamp
            if added:
                logger.info("龙头战法: 东财自由流通补齐 %d 只", added)
        except Exception as exc:  # noqa: BLE001 - 上游异常不该拖垮页面
            logger.warning("龙头战法: 自由流通抓取失败: %s", exc)

    def _cap_shares(self, symbol: str, float_shares: float | None) -> tuple[float | None, str]:
        """返回 (口径股本, 口径标记)。

        优先面板已落盘的自由流通股本；否则用东财十大股东里 ≥5% 股东合计占比折算
        （自由流通 = 流通 × (1-Σ≥5%)，与原工具 `_jj_free_ratio` 同口径）；都没有才回退流通。
        """
        free = self._free_float_map().get(symbol)
        if free:
            return free, "free_float"
        if float_shares:
            ratio = self._free_float_store().ratio(symbol)
            if ratio is not None and 0.0 <= ratio < 1.0:
                return float_shares * (1.0 - ratio), "free_float"
        return float_shares, "float"

    def _tencent_feats(
        self, rows: list[dict[str, Any]], *, workers: int = 8, max_symbols: int = 80
    ) -> dict[str, dict[str, Any]]:
        """用腾讯分钟线给最新交易日造「竞价特征」，字段与本地 features 对齐（无档位/无未匹配）。

        腾讯要按代码逐个取，池子大时耗时线性增长，因此按昨日成交额只拉前 `max_symbols`
        只（擒龙最终只取双前十交集，没必要把全池拉一遍），其余按"没有竞价数据"处理。
        """
        rows = sorted(rows, key=lambda r: -(self._num(r.get("amount")) or 0.0))[
            :max_symbols
        ]

        def one(sym: str, prev_close: float | None) -> tuple[str, dict[str, Any] | None]:
            tx = self._tencent_auction(sym)
            if tx is None:
                return sym, None
            return sym, {
                "prev_close": prev_close,
                "auc_price": tx.price,
                "matched_hand": tx.volume_shares / 100.0,
                "auc_amount": tx.amount,
                "last_time": tx.time,
            }

        out: dict[str, dict[str, Any]] = {}
        with futures.ThreadPoolExecutor(max_workers=workers) as pool:
            jobs = [
                pool.submit(one, str(r["symbol"]), self._num(r.get("raw_close"))) for r in rows
            ]
            for job in futures.as_completed(jobs):
                sym, feat = job.result()
                if feat:
                    out[sym] = feat
        return out

    def _tencent_auction(self, symbol: str) -> sources.TencentAuction | None:
        """当日竞价量/额（腾讯分钟线第一根），带 6 小时内存缓存。"""
        now = time.time()
        hit = self._tx_cache.get(symbol)
        if hit and now - hit[0] < sources.AUCTION_TTL:
            return hit[1]
        value = sources.tencent_auction(symbol)
        self._tx_cache[symbol] = (now, value)
        return value

    @staticmethod
    def _num(value: Any) -> float | None:
        """宽松数值化：None/空串/NaN 一律返回 None（不要拿 0 冒充真实数据）。"""
        if value is None:
            return None
        try:
            out = float(value)
        except (TypeError, ValueError):
            return None
        return None if out != out else out

    def _auction_days(self) -> list[str]:
        """有竞价聚合数据的日期（新→旧），用于休市/无采样时回退复盘。"""
        root = Path(self.repo.store.data_dir) / "auction_series"
        if not root.exists():
            return []
        days = [
            d.name[5:]
            for d in root.glob("date=*")
            if (d / "features.parquet").exists()
        ]
        return sorted(days, reverse=True)

    def _auction_features(self, day: date) -> dict[str, dict[str, Any]]:
        """当日 09:15–09:25 的竞价特征（recorder 落盘的 features.parquet）。"""
        from app.services import auction_recorder

        try:
            df = auction_recorder.load_features(self.repo.store.data_dir, day.isoformat())
        except Exception as e:  # noqa: BLE001
            logger.warning("龙头战法: 读取竞价特征失败 %s: %s", day, e)
            return {}
        if df.is_empty():
            return {}
        return {str(row["symbol"]): row for row in df.to_dicts()}

    def _auction_context(
        self, as_of: date | None, *, fallback: bool
    ) -> dict[str, Any]:
        """竞价类端点共用的取数上下文（昨日池 / 窗口 / 竞价特征 / 回退日）。"""
        requested = self.resolve_as_of(as_of)
        auction_days = self._auction_days()
        latest = self.resolve_as_of(None)
        auction_day = requested
        fell_back = False
        live = False
        has_local = requested.isoformat() in auction_days
        if has_local:
            auction_day = requested
        elif requested >= latest:
            # 最新交易日没有本地采样（采集器没跑/未落盘）：用腾讯当日竞价兜底，
            # 否则会把页面回退到好几天前，看到的根本不是当天的票。
            auction_day = requested
            live = True
        elif fallback and auction_days:
            earlier = [d for d in auction_days if d <= requested.isoformat()]
            auction_day = date.fromisoformat(earlier[0] if earlier else auction_days[-1])
            fell_back = auction_day != requested

        target = auction_day
        dates = self.partition_dates(target, limit=WINDOW_DAYS + WARMUP_DAYS)
        if not dates or dates[0] != target:
            raise ValueError(f"{target} 没有日线数据")
        window = self._load_window_with_tail(target, dates)
        if window.is_empty():
            raise ValueError(f"{target} 日线为空")
        window = window.filter(pl.col("date") <= target)

        plates = self._load_plates()
        if not plates.is_empty() and "board" in plates.columns:
            window = window.join(
                plates.select(pl.col("symbol"), pl.col("board").alias("plate")).unique("symbol"),
                on="symbol",
                how="left",
            )
        elif "plate" not in window.columns:
            window = window.with_columns(pl.lit(None, dtype=pl.Utf8).alias("plate"))

        day_dates = sorted(set(window["date"].to_list()))
        prev_days = [d for d in day_dates if d < target]
        if not prev_days:
            raise ValueError(f"{target} 之前没有交易日，取不到昨涨停池")
        prev = prev_days[-1]
        return {
            "requested": requested,
            "live": live,
            "target": target,
            "prev": prev,
            "window": window,
            "feats": self._auction_features(target),
            "auction_days": auction_days,
            "fell_back": fell_back,
        }

    def qinlong(self, as_of: date | None = None, *, fallback: bool = True) -> dict[str, Any]:
        """竞价擒龙：昨日涨停池 × 竞价硬条件 → 双前十交集。

        口径对齐原工具 `/jingjia?formula=ql`（ui_js/all.js:8404、9581-9591）：
        池子只有"昨日涨停"，硬条件 涨幅>5% / 开盘换手>0.8% / 流通 20~150 亿 /
        股价 3~25 / 剔科创ST，最后取「竞价涨幅前 10 ∩ 竞价额占昨额前 10」。
        原版第二档用的是竞价量比，本页没有量比字段，改用竞价额占昨成交额替代。

        `fallback=True` 时，若指定日没有竞价采样（休市、或当天没开采集器），
        自动回退到该日之前**最近一个有采样**的交易日，并回 `fallback`/`requested_as_of`
        让页面讲清楚"你看的是哪天的竞价"，而不是直接给一片空白。
        """
        ctx = self._auction_context(as_of, fallback=fallback)
        requested: date = ctx["requested"]
        auction_days: list[str] = ctx["auction_days"]
        fell_back: bool = ctx["fell_back"]
        target: date = ctx["target"]
        prev: date = ctx["prev"]
        window: pl.DataFrame = ctx["window"]
        feats: dict[str, dict[str, Any]] = ctx["feats"]

        base = {
            "as_of": target.isoformat(),
            "requested_as_of": requested.isoformat(),
            "fallback": fell_back,
            "live": bool(ctx.get("live")),
            "auction_days": auction_days[:20],
            "prev_date": prev.isoformat(),
            "auction_day": target.isoformat(),
            "top_n": rules.QINLONG_TOP_N,
            "filters": {
                "gap_min": rules.QINLONG_GAP_MIN,
                "turnover_min": rules.QINLONG_TURNOVER_MIN,
                "open_turnover_min": rules.QINLONG_OPEN_TURNOVER_MIN,
                "open_turnover_hint": rules.QINLONG_OPEN_TURNOVER_HINT,
                "circ_min_yi": rules.QINLONG_CIRC_MIN_YI,
                "circ_max_yi": rules.QINLONG_CIRC_MAX_YI,
                "price_min": rules.QINLONG_PRICE_MIN,
                "price_max": rules.QINLONG_PRICE_MAX,
                "skip_prefix": list(rules.QINLONG_SKIP_PREFIX),
                "secondary": "竞价量比 = 竞价量×48÷5日总量",
            },
        }

        live = bool(ctx.get("live"))
        if not feats and not live:
            hint = (
                f"；最近有采样的日期是 {auction_days[0]}，把日期切过去就能复盘"
                if auction_days
                else "；本地还没有任何竞价采样"
            )
            return {
                **base,
                "available": False,
                "reason": "当日没有竞价采样：竞价数据只在 09:15–09:25 采集，需要当天开着采集器" + hint,
                "pool_size": 0,
                "no_auction": 0,
                "passed": 0,
                "rows": [],
                "candidates": [],
                "blocked": [],
            }

        pool = window.filter(
            (pl.col("date") == prev) & pl.col("is_limit_up").fill_null(False)
        )
        if live and not feats:
            # 本地没有 09:15-09:25 采样：用腾讯竞价线并行补齐池子（有 9:25 定稿量额）
            pool_rows = [
                r
                for r in pool.to_dicts()
                if not rules.is_st(r.get("name") or "") and not auction_rules.is_skip_board(str(r["symbol"]))
            ]
            feats = self._tencent_feats(pool_rows, workers=8)
            logger.info("龙头战法: 擒龙用腾讯竞价补齐 %d/%d 只", len(feats), len(pool_rows))
        today_map = {str(r["symbol"]): r for r in window.filter(pl.col("date") == target).to_dicts()}

        # 原版 jj_lb = 竞价量 × 48 ÷ 5 日总量（不是均值）；jj_ar 用 5 日均额做分母
        recent = (
            window.filter(pl.col("date") <= prev)
            .sort("date")
            .group_by("symbol")
            .agg(
                pl.col("volume").tail(5).sum().alias("sum5_vol"),
                pl.col("amount").tail(5).mean().alias("avg5_amt"),
            )
        )
        sum5 = {str(r["symbol"]): r["sum5_vol"] for r in recent.to_dicts()}
        avg5_amt = {str(r["symbol"]): r["avg5_amt"] for r in recent.to_dicts()}
        pool_symbols = [str(r["symbol"]) for r in pool.to_dicts()]
        self._ensure_free_float(pool_symbols, day=target)
        # 腾讯兜底只对「目标日 = 最新交易日」启用：它返回当天实时竞价，补历史日期会张冠李戴
        allow_tencent = bool(ctx.get("live")) or target >= self.resolve_as_of(None)
        pool_size = 0
        no_auction = 0
        passed: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        for row in pool.sort("symbol").to_dicts():
            name = row.get("name") or ""
            # ST 直接不进池（原版"剔科创ST"）：5% 涨跌幅 + 退市风险，不参与竞价接力。
            if rules.is_st(name):
                continue
            symbol = str(row["symbol"])
            pool_size += 1
            feat = feats.get(symbol)
            src = "tencent" if live else "sample"
            tx = None
            if not feat and allow_tencent:
                tx = self._tencent_auction(symbol)
                if tx is not None:
                    src = "tencent"
            if not feat and tx is None:
                no_auction += 1
                continue

            prev_close = (
                self._num(feat.get("prev_close")) if feat else self._num(row.get("raw_close"))
            ) or self._num(row.get("raw_close"))
            if feat:
                auc_price = self._num(feat.get("auc_price")) or prev_close
            else:
                auc_price = tx.price if tx is not None else prev_close
            gap_pct = (
                (auc_price / prev_close - 1.0) * 100.0 if auc_price and prev_close else None
            )
            float_shares = self._num(row.get("float_shares"))
            cap_shares, cap_basis = self._cap_shares(symbol, float_shares)
            matched_hand = self._num(feat.get("matched_hand")) if feat else None
            if matched_hand is None and tx is not None:
                matched_hand = tx.volume_shares / 100.0  # 股 → 手，与本地采样同单位
            open_turnover_pct = (
                matched_hand * 100.0 / float_shares * 100.0
                if matched_hand is not None and float_shares
                else None
            )
            sum5_vol = self._num(sum5.get(symbol))
            vol_ratio48 = (
                matched_hand * 48.0 / sum5_vol
                if matched_hand is not None and sum5_vol
                else None
            )
            circ_yi = (
                cap_shares * auc_price / 1e8 if cap_shares and auc_price else None
            )
            auc_amount = self._num(feat.get("auc_amount")) if feat else None
            if auc_amount is None and tx is not None:
                auc_amount = tx.amount
            base_amount = self._num(avg5_amt.get(symbol)) or self._num(row.get("amount"))
            amt_ratio_pct = (
                auc_amount / base_amount * 100.0
                if auc_amount is not None and base_amount
                else None
            )
            amt_yi = auc_amount / 1e8 if auc_amount is not None else None
            amt_circ_pct = (
                auc_amount / (cap_shares * auc_price) * 100.0
                if auc_amount is not None and cap_shares and auc_price
                else None
            )
            today = today_map.get(symbol)
            today_chg = (
                self._num(today.get("change_pct_calc")) if today is not None else None
            )
            item = {
                "symbol": symbol,
                "name": name,
                "plate": row.get("plate"),
                "boards": int(row.get("lu_streak") or 0),
                "boards_next": int(row.get("lu_streak") or 0) + 1,
                "prev_close": None if prev_close is None else round(prev_close, 2),
                "auc_price": None if auc_price is None else round(auc_price, 2),
                "gap_pct": None if gap_pct is None else round(gap_pct, 2),
                "open_turnover_pct": (
                    None if open_turnover_pct is None else round(open_turnover_pct, 2)
                ),
                "turnover_prev_pct": (
                    None
                    if self._num(row.get("turnover_rate")) is None
                    else round(float(self._num(row.get("turnover_rate"))), 2)
                ),
                "auc_amount_yi": None if amt_yi is None else round(amt_yi, 3),
                "amt_ratio_pct": None if amt_ratio_pct is None else round(amt_ratio_pct, 2),
                "vol_ratio48": None if vol_ratio48 is None else round(vol_ratio48, 2),
                "cap_basis": cap_basis,
                "amt_circ_pct": None if amt_circ_pct is None else round(amt_circ_pct, 2),
                "circ_yi": None if circ_yi is None else round(circ_yi, 2),
                "late_rise": self._num(feat.get("late_rise")) if feat else None,
                "cancel_ratio": self._num(feat.get("cancel_ratio")) if feat else None,
                "auc_time": feat.get("last_time") if feat else (tx.time if tx else None),
                "auction_src": src,
                "today_change_pct": (
                    None if today_chg is None else round(float(today_chg), 2)
                ),
                "today_limit_up": bool(today.get("is_limit_up")) if today is not None else None,
            }
            reasons = rules.qinlong_gate(
                gap_pct=item["gap_pct"],
                open_turnover_pct=item["open_turnover_pct"],
                turnover_prev_pct=item["turnover_prev_pct"],
                circ_yi=item["circ_yi"],
                price=item["auc_price"],
                symbol=symbol,
                name=name,
            )
            if reasons:
                blocked.append({**item, "reasons": reasons})
            else:
                passed.append(item)

        picked, first_codes, second_codes = rules.qinlong_intersect(passed)
        return {
            **base,
            "available": True,
            "pool_size": pool_size,
            "pool_warning": (
                f"昨日（{prev.isoformat()}）涨停池 {pool_size} 只，远超常态（约 40~120 只）："
                "该日线分区本身是异常交易日，涨停池被放大，命中集合会比原工具多出若干只；"
                "换成常规日期后两者会收敛"
                if pool_size > 200
                else None
            ),
            "no_auction": no_auction,
            "passed": len(passed),
            "rows": picked,
            "candidates": sorted(
                passed, key=lambda r: float(r.get("gap_pct") or 0.0), reverse=True
            )[:30],
            "blocked": blocked[:20],
            "first_top": first_codes,
            "second_top": second_codes,
        }

    def qinlong_record(self, as_of: date | None = None, *, days: int = 40) -> dict[str, Any]:
        """竞价擒龙历史战绩：逐日重放 9:25 的名单，再看这些票之后怎么走。

        筛选条件与 `/qinlong` 完全一致（同一个 `rules.qinlong_gate` +
        `rules.qinlong_intersect`），每天 9:25 之后名单就定了，不存在事后挑票。
        只重放「本地有竞价采样」的交易日（data/auction_series），没采样的日子跳过。

        买入价 = 9:25 竞价成交价；A 股 T+1，当天买进当天不能卖，所以主口径是
        「次日开盘卖出」，另外给「次日收盘」「当日收盘」两个参考口径，避免只看
        最漂亮的那个。
        """
        latest = self.resolve_as_of(as_of)
        cache_key = (latest.isoformat(), int(days))
        cached = self._record_cache.get(cache_key)
        if cached is not None and time.monotonic() - cached[0] < RECORD_TTL:
            return cached[1]
        auction_days = [d for d in self._auction_days() if d <= latest.isoformat()]
        span = auction_days[: max(3, min(int(days), 120))]
        base: dict[str, Any] = {
            "state": "empty",
            "as_of": latest.isoformat(),
            "exit": "next_open",
            "days": 0,
            "picks": 0,
            "rows": [],
            "equity": [],
            "stats": None,
            "alt": {},
            "skipped": [],
        }
        if not span:
            return {
                **base,
                "note": "本地还没有任何竞价采样（09:15–09:25 得当天开着采集器），先积累几天再看战绩",
            }
        first_day = date.fromisoformat(span[-1])
        all_dates = self.partition_dates(latest, limit=90)
        dates = [d for d in all_dates if d >= first_day]
        warm = [d for d in all_dates if d < first_day][:12]
        window = self._load_window_with_tail(latest, dates + warm)
        if window.is_empty():
            return {**base, "state": "error", "note": "读不到日线窗口，暂时算不了战绩"}
        window = window.filter(pl.col("date") <= latest)
        trading = sorted(set(window["date"].to_list()))
        pool_syms = [
            str(sym)
            for sym in window.filter(pl.col("is_limit_up").fill_null(False))["symbol"].unique().to_list()
        ]
        self._ensure_free_float(pool_syms, day=first_day)

        rows: list[dict[str, Any]] = []
        skipped: list[str] = []
        for key in sorted(span):
            target = date.fromisoformat(key)
            prevs = [d for d in trading if d < target]
            if not prevs or target not in trading:
                skipped.append(key)
                continue
            prev = prevs[-1]
            pos = trading.index(target)
            nxt = trading[pos + 1] if pos + 1 < len(trading) else None
            feats = self._auction_features(target)
            if not feats:
                skipped.append(key)
                continue
            hist = window.filter(pl.col("date") <= prev).sort("date")
            recent = hist.group_by("symbol").agg(
                pl.col("volume").tail(5).sum().alias("sum5_vol"),
                pl.col("amount").tail(5).mean().alias("avg5_amt"),
            )
            sum5 = {str(r["symbol"]): r["sum5_vol"] for r in recent.to_dicts()}
            avg5_amt = {str(r["symbol"]): r["avg5_amt"] for r in recent.to_dicts()}
            pool = window.filter(
                (pl.col("date") == prev) & pl.col("is_limit_up").fill_null(False)
            )
            today_map = {
                str(r["symbol"]): r for r in window.filter(pl.col("date") == target).to_dicts()
            }
            next_map = (
                {}
                if nxt is None
                else {str(r["symbol"]): r for r in window.filter(pl.col("date") == nxt).to_dicts()}
            )
            passed: list[dict[str, Any]] = []
            for row in pool.sort("symbol").to_dicts():
                name = row.get("name") or ""
                if rules.is_st(name):
                    continue
                symbol = str(row["symbol"])
                feat = feats.get(symbol)
                if not feat:
                    continue
                prev_close = self._num(feat.get("prev_close")) or self._num(row.get("raw_close"))
                auc_price = self._num(feat.get("auc_price")) or prev_close
                gap_pct = (
                    (auc_price / prev_close - 1.0) * 100.0
                    if auc_price and prev_close
                    else None
                )
                float_shares = self._num(row.get("float_shares"))
                cap_shares, _basis = self._cap_shares(symbol, float_shares)
                matched_hand = self._num(feat.get("matched_hand"))
                open_turnover_pct = (
                    matched_hand * 100.0 / float_shares * 100.0
                    if matched_hand is not None and float_shares
                    else None
                )
                sum5_vol = self._num(sum5.get(symbol))
                vol_ratio48 = (
                    matched_hand * 48.0 / sum5_vol
                    if matched_hand is not None and sum5_vol
                    else None
                )
                circ_yi = cap_shares * auc_price / 1e8 if cap_shares and auc_price else None
                auc_amount = self._num(feat.get("auc_amount"))
                base_amount = self._num(avg5_amt.get(symbol)) or self._num(row.get("amount"))
                amt_ratio_pct = (
                    auc_amount / base_amount * 100.0
                    if auc_amount is not None and base_amount
                    else None
                )
                item = {
                    "symbol": symbol,
                    "name": name,
                    "plate": row.get("plate"),
                    "boards": int(row.get("lu_streak") or 0),
                    "prev_close": None if prev_close is None else round(prev_close, 2),
                    "auc_price": None if auc_price is None else round(auc_price, 2),
                    "gap_pct": None if gap_pct is None else round(gap_pct, 2),
                    "turnover_prev_pct": (
                        None
                        if self._num(row.get("turnover_rate")) is None
                        else round(float(self._num(row.get("turnover_rate"))), 2)
                    ),
                    "open_turnover_pct": (
                        None if open_turnover_pct is None else round(open_turnover_pct, 2)
                    ),
                    "auc_amount_yi": None if auc_amount is None else round(auc_amount / 1e8, 3),
                    "amt_ratio_pct": None if amt_ratio_pct is None else round(amt_ratio_pct, 2),
                    "vol_ratio48": None if vol_ratio48 is None else round(vol_ratio48, 2),
                    "circ_yi": None if circ_yi is None else round(circ_yi, 2),
                    "_entry": auc_price,
                    "_today": today_map.get(symbol),
                    "_next": next_map.get(symbol),
                }
                reasons = rules.qinlong_gate(
                    gap_pct=item["gap_pct"],
                    open_turnover_pct=item["open_turnover_pct"],
                    turnover_prev_pct=item["turnover_prev_pct"],
                    circ_yi=item["circ_yi"],
                    price=item["auc_price"],
                    symbol=symbol,
                    name=name,
                )
                if not reasons:
                    passed.append(item)

            picked, first_codes, second_codes = rules.qinlong_intersect(passed)
            picks: list[dict[str, Any]] = []
            for it in picked:
                auc_entry = it.pop("_entry")
                today_row = it.pop("_today")
                # 成交价用当日开盘价：竞价快照最后一笔是 09:24:57，9:25 最终撮合价与
                # 开盘价可能差 2~3 个点，按开盘价算才和真实成交对得上。
                entry = (self._num(today_row.get("open")) if today_row else None) or auc_entry
                it["entry_price"] = None if entry is None else round(entry, 2)
                next_row = it.pop("_next")
                close_t = self._num(today_row.get("close")) if today_row else None
                n_open = self._num(next_row.get("open")) if next_row else None
                n_close = self._num(next_row.get("close")) if next_row else None
                # limit_ratio 返回的是小数（0.1 / 0.2），这里换成百分数再比 gap_pct
                limit_pct = rules.limit_ratio(it.get("name") or "", symbol=it["symbol"]) * 100.0
                it["limit_pct"] = limit_pct
                it["unbuyable"] = float(it.get("gap_pct") or 0.0) >= limit_pct - 0.3
                it["ret_day"] = (
                    None
                    if not entry or close_t is None
                    else round((close_t / entry - 1.0) * 100.0, 2)
                )
                it["ret_next_open"] = (
                    None
                    if not entry or n_open is None
                    else round((n_open / entry - 1.0) * 100.0, 2)
                )
                it["ret_next_close"] = (
                    None
                    if not entry or n_close is None
                    else round((n_close / entry - 1.0) * 100.0, 2)
                )
                picks.append(it)

            def _mean(vals: list[float]) -> float | None:
                return round(sum(vals) / len(vals), 2) if vals else None

            rows.append(
                {
                    "date": key,
                    "prev_date": prev.isoformat(),
                    "next_date": nxt.isoformat() if nxt else None,
                    "pool_size": pool.height,
                    "passed": len(passed),
                    "picked": len(picks),
                    "picks": picks,
                    "day_ret": _mean([p["ret_next_open"] for p in picks if p["ret_next_open"] is not None]),
                    "day_ret_next_close": _mean(
                        [p["ret_next_close"] for p in picks if p["ret_next_close"] is not None]
                    ),
                    "day_ret_same_day": _mean(
                        [p["ret_day"] for p in picks if p["ret_day"] is not None]
                    ),
                    "first_top": first_codes,
                    "second_top": second_codes,
                }
            )

        usable = [r for r in rows if r["day_ret"] is not None]
        all_picks = [p for r in usable for p in r["picks"] if p["ret_next_open"] is not None]
        wins = [p for p in all_picks if p["ret_next_open"] > 0]
        stats = {
            **_curve_stats([r["day_ret"] for r in usable]),
            "picks": len(all_picks),
            "pick_win_rate": (
                round(len(wins) * 100.0 / len(all_picks), 1) if all_picks else None
            ),
            "avg_pick_ret": (
                round(sum(p["ret_next_open"] for p in all_picks) / len(all_picks), 2)
                if all_picks
                else None
            ),
            "best": max(all_picks, key=lambda p: p["ret_next_open"]) if all_picks else None,
            "worst": min(all_picks, key=lambda p: p["ret_next_open"]) if all_picks else None,
        }
        buyable_days: list[float] = []
        buyable_picks: list[dict[str, Any]] = []
        for r in usable:
            vals = [
                p["ret_next_open"]
                for p in r["picks"]
                if p["ret_next_open"] is not None and not p["unbuyable"]
            ]
            if vals:
                buyable_days.append(sum(vals) / len(vals))
            buyable_picks.extend(
                p
                for p in r["picks"]
                if p["ret_next_open"] is not None and not p["unbuyable"]
            )
        stats["unbuyable"] = sum(1 for p in all_picks if p["unbuyable"])
        stats["buyable"] = {
            **_curve_stats(buyable_days),
            "picks": len(buyable_picks),
            "pick_win_rate": (
                round(
                    sum(1 for p in buyable_picks if p["ret_next_open"] > 0)
                    * 100.0
                    / len(buyable_picks),
                    1,
                )
                if buyable_picks
                else None
            ),
        }

        equity: list[dict[str, Any]] = []
        cum = 1.0
        for r in usable:
            cum *= 1.0 + r["day_ret"] / 100.0
            equity.append({"date": r["date"], "cum_pct": round((cum - 1.0) * 100.0, 2)})
        alt = {
            "next_close": _curve_stats(
                [r["day_ret_next_close"] for r in rows if r["day_ret_next_close"] is not None]
            ),
            "same_day_close": _curve_stats(
                [r["day_ret_same_day"] for r in rows if r["day_ret_same_day"] is not None]
            ),
        }
        result = {
            **base,
            "state": "ok" if rows else "empty",
            "days": len(rows),
            "picks": len(all_picks),
            "rows": list(reversed(rows)),
            "equity": equity,
            "stats": stats,
            "alt": alt,
            "skipped": skipped,
            "note": (
                "只重放本地有竞价采样（09:15–09:25）的交易日；买入价 9:25 竞价成交价，"
                "主口径次日开盘卖出（T+1 当天不能卖），另给次日收盘/当日收盘参考。"
                "样本天数少时，胜率与回撤的参考价值有限。"
            ),
        }
        self._record_cache[cache_key] = (time.monotonic(), result)
        return result

    @staticmethod
    def _sealed_by(pool: dict[str, dict[str, Any]], code: str, before: str) -> bool:
        """当天是否在 before 之前封住过涨停（东财涨停池首封时间，5 分钟线缺失时兜底）。"""
        row = pool.get(code)
        if not row or row.get("state") != "zt":
            return False
        first = row.get("first_seal")
        return bool(first) and str(first) <= before

    def _min5_bars(self, symbols: list[str]) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """新浪 5 分钟线（近 22 个交易日），把 9:35 / 10:00 的真实价位还原出来。

        日线只能给开盘/收盘，而用户的打法是「10:00 前没封板就走、之后每天 9:35
        前没封板就走」，用收盘价代替会系统性偏乐观或偏悲观，所以这里多取一层分钟线。
        """
        cache = getattr(self, "_min5_cache", None)
        if cache is None:
            cache = {}
            self._min5_cache = cache
        now = time.monotonic()
        out: dict[str, dict[str, list[dict[str, Any]]]] = {}
        todo: list[str] = []
        for sym in symbols:
            hit = cache.get(sym)
            if hit and now - hit[0] < MIN5_TTL:
                out[sym] = hit[1]
            else:
                todo.append(sym)
        if todo:
            def _one(sym: str) -> tuple[str, dict[str, list[dict[str, Any]]]]:
                num, _, ex = sym.partition(".")
                code = f"{ex.lower()}{num}"
                url = (
                    "https://quotes.sina.cn/cn/api/jsonp_v2.php/x/"
                    "CN_MarketDataService.getKLineData"
                    f"?symbol={code}&scale=5&ma=no&datalen=1023"
                )
                body = _http_text(url, headers={"Referer": "https://finance.sina.com.cn"})
                if not body:
                    return sym, {}
                left = body.find("[")
                right = body.rfind("]")
                if left < 0 or right <= left:
                    return sym, {}
                try:
                    rows = json.loads(body[left : right + 1])
                except ValueError:
                    return sym, {}
                by_day: dict[str, list[dict[str, Any]]] = {}
                for row in rows:
                    stamp = str(row.get("day") or "")
                    if len(stamp) < 16:
                        continue
                    try:
                        by_day.setdefault(stamp[:10], []).append(
                            {
                                "t": stamp[11:16],
                                "open": float(row.get("open") or 0.0),
                                "high": float(row.get("high") or 0.0),
                                "low": float(row.get("low") or 0.0),
                                "close": float(row.get("close") or 0.0),
                            }
                        )
                    except (TypeError, ValueError):
                        continue
                return sym, by_day

            with futures.ThreadPoolExecutor(max_workers=8) as pool:
                for sym, by_day in pool.map(_one, todo):
                    cache[sym] = (now, by_day)
                    out[sym] = by_day
        return out

    def hold_record(self, as_of: date | None = None, *, days: int = 40) -> dict[str, Any]:
        """按用户自己的打法重放擒龙名单（打板 → 封板持有 → 9:35 规则离场）。

        规则（用户口述）：
        - 竞价符合预期 → 9:25–9:30 挂买单，按当日开盘价成交；竞价就顶在涨停上的
          单子排不进去，算「没买」；
        - 买入当天 10:00 前没封板 → 当日了结（价格用 10:00 那根 5 分钟线的收盘）；
        - 封住了就持有，之后每个交易日 9:35 前封板继续持有，否则当日 9:35 走；
        - 最多持有 5 个交易日（含买入当天），到点按收盘价了结。

        5 分钟线只覆盖近 22 个交易日（新浪上限 1023 根），更早的样本退回东财涨停池
        的首封时间 + 日线收盘/开盘近似，逐笔标 `approx=True`，汇总里单独给精确子集。
        """
        rec = self.qinlong_record(as_of, days=days)
        base: dict[str, Any] = {
            "state": rec.get("state") or "empty",
            "as_of": rec.get("as_of"),
            "mode": "hold",
            "days": rec.get("days") or 0,
            "trades": [],
            "stats": None,
            "skipped": 0,
            "note": rec.get("note"),
        }
        if rec.get("state") != "ok" or not rec.get("rows"):
            return base
        latest = date.fromisoformat(rec["as_of"])
        rows = sorted(rec["rows"], key=lambda r: r["date"])
        first = date.fromisoformat(rows[0]["date"])
        dates = [d for d in self.partition_dates(latest, limit=140) if d >= first]
        window = self._load_window_with_tail(latest, dates).filter(pl.col("date") <= latest)
        if window.is_empty():
            return {**base, "state": "error", "note": "读不到日线窗口，暂时算不了"}
        trading = sorted(set(window["date"].to_list()))
        bars: dict[str, dict[date, dict[str, Any]]] = {}
        for row in window.iter_rows(named=True):
            bars.setdefault(str(row["symbol"]), {})[row["date"]] = row
        pools = {d: self._limit_pool(d) or {} for d in dates}
        symbols = sorted({p["symbol"] for r in rows for p in r["picks"]})
        min5 = self._min5_bars(symbols) if symbols else {}

        def _limit_price(symbol: str, day: date) -> float | None:
            series = bars.get(symbol) or {}
            past = [d for d in trading if d < day]
            if not past:
                return None
            prev_bar = series.get(past[-1])
            if not prev_bar:
                return None
            prev_close = self._num(prev_bar.get("raw_close")) or self._num(prev_bar.get("close"))
            if not prev_close:
                return None
            pct = rules.limit_ratio(str(prev_bar.get("name") or ""), symbol=symbol)
            return round(prev_close * (1.0 + pct), 2)

        trades: list[dict[str, Any]] = []
        skipped = 0
        for row in rows:
            day0 = date.fromisoformat(row["date"])
            if day0 not in trading:
                continue
            idx = trading.index(day0)
            for pick in row["picks"]:
                symbol = pick["symbol"]
                series = bars.get(symbol) or {}
                if pick.get("unbuyable") or day0 not in series:
                    skipped += 1
                    continue
                day_bars = (min5.get(symbol) or {}).get(day0.isoformat()) or []
                day_bars = sorted(day_bars, key=lambda b: b["t"])
                entry = (
                    (day_bars[0]["open"] if day_bars else None)
                    or self._num(series[day0].get("open"))
                    or pick.get("entry_price")
                )
                if not entry:
                    skipped += 1
                    continue
                limit0 = _limit_price(symbol, day0)
                sealed_days = 0
                exit_idx = idx
                exit_price = None
                reason = ""
                approx = not day_bars or limit0 is None
                if day_bars and limit0 is not None:
                    up_to_10 = [b for b in day_bars if b["t"] <= "10:00"]
                    touched0 = any(b["high"] >= limit0 for b in up_to_10)
                else:
                    touched0 = self._sealed_by(pools.get(day0) or {}, symbol.split(".")[0], "10:00")
                if not touched0:
                    exit_price = (
                        up_to_10[-1]["close"]
                        if day_bars and limit0 is not None and up_to_10
                        else self._num(series[day0].get("close"))
                    )
                    reason = "10点前没封板"
                else:
                    sealed_days = 1
                    reason = "持满5日"
                    for k in range(1, 5):
                        if idx + k >= len(trading):
                            exit_idx = len(trading) - 1
                            exit_price = self._num((series.get(trading[exit_idx]) or {}).get("close"))
                            reason = "数据到头"
                            break
                        nd = trading[idx + k]
                        nb = sorted(
                            (min5.get(symbol) or {}).get(nd.isoformat()) or [], key=lambda b: b["t"]
                        )
                        limit_n = _limit_price(symbol, nd)
                        if nb and limit_n is not None:
                            up_to_935 = [b for b in nb if b["t"] <= "09:35"]
                            held_on = any(b["high"] >= limit_n for b in up_to_935)
                            if held_on:
                                sealed_days += 1
                                continue
                            exit_idx = idx + k
                            exit_price = (
                                up_to_935[-1]["close"] if up_to_935 else nb[0]["open"]
                            )
                            reason = "9:35 前没封板"
                            break
                        if self._sealed_by(pools.get(nd) or {}, symbol.split(".")[0], "09:35"):
                            sealed_days += 1
                            approx = True
                            continue
                        exit_idx = idx + k
                        nrow = series.get(nd) or {}
                        exit_price = self._num(nrow.get("open")) or self._num(nrow.get("close"))
                        reason = "9:35 前没封板"
                        approx = True
                        break
                    else:
                        exit_idx = idx + 4
                        exit_price = self._num((series.get(trading[exit_idx]) or {}).get("close"))
                if exit_price is None:
                    skipped += 1
                    continue
                ret = round((float(exit_price) / float(entry) - 1.0) * 100.0, 2)
                trades.append(
                    {
                        "date": row["date"],
                        "symbol": symbol,
                        "name": pick["name"],
                        "plate": pick.get("plate"),
                        "boards": pick.get("boards"),
                        "gap_pct": pick.get("gap_pct"),
                        "entry_price": round(float(entry), 2),
                        "exit_date": trading[exit_idx].isoformat(),
                        "exit_price": round(float(exit_price), 2),
                        "ret": ret,
                        "days_held": exit_idx - idx + 1,
                        "sealed_days": sealed_days,
                        "reason": reason,
                        "approx": approx,
                    }
                )

        ordered = sorted(trades, key=lambda t: (t["date"], t["symbol"]))

        def _stats(items: list[dict[str, Any]]) -> dict[str, Any] | None:
            if not items:
                return None
            rets = [t["ret"] for t in items]
            wins = [r for r in rets if r > 0]
            by_reason: dict[str, int] = {}
            for t in items:
                by_reason[t["reason"]] = by_reason.get(t["reason"], 0) + 1
            return {
                **_curve_stats(rets),
                "trades": len(items),
                "win_rate": round(len(wins) * 100.0 / len(rets), 1),
                "avg_ret": round(sum(rets) / len(rets), 2),
                "avg_days": round(sum(t["days_held"] for t in items) / len(items), 1),
                "by_reason": by_reason,
                "best": max(items, key=lambda t: t["ret"]),
                "worst": min(items, key=lambda t: t["ret"]),
            }

        exact = [t for t in ordered if not t["approx"]]
        return {
            **base,
            "trades": list(reversed(ordered)),
            "stats": _stats(ordered),
            "stats_exact": _stats(exact),
            "exact_trades": len(exact),
            "skipped": skipped,
        }

    def auction_board(self, as_of: date | None = None, *, fallback: bool = True) -> dict[str, Any]:
        """竞价选股总览：全池 / 抢筹(qc) / 青夜(qy)。

        数据只用 recorder 落盘的 09:15–09:25 竞价特征 + 日线（昨板、昨成交额、5 日均量）。
        原工具的「尾盘抢筹」「板块竞价」「竞价明细买一卖一」依赖它的私有上游
        （wpqc.php / bkjj.php / 逐笔委托），本页不复刻也不造数，`mode_note` 里写明。
        """
        ctx = self._auction_context(as_of, fallback=fallback)
        target: date = ctx["target"]
        prev: date = ctx["prev"]
        window: pl.DataFrame = ctx["window"]
        feats: dict[str, dict[str, Any]] = ctx["feats"]
        auction_days: list[str] = ctx["auction_days"]
        base = {
            "as_of": target.isoformat(),
            "requested_as_of": ctx["requested"].isoformat(),
            "fallback": ctx["fell_back"],
            "live": bool(ctx.get("live")),
            "auction_days": auction_days[:20],
            "prev_date": prev.isoformat(),
            "auction_day": target.isoformat(),
            "qc_filters": {
                "jump_min_pct": auction_rules.QC_JUMP_MIN_PCT,
                "amt_ratio_min": auction_rules.QC_AMT_RATIO_MIN,
                "amt_circ_min": auction_rules.QC_AMT_CIRC_MIN,
                "price_min": auction_rules.QC_PRICE_MIN,
                "price_max": auction_rules.QC_PRICE_MAX,
                "skip_prefix": list(auction_rules.QC_SKIP_PREFIX),
            },
            "qy_filters": {
                "yizi_seal_min_yi": auction_rules.QY_YIZI_SEAL_MIN_YI,
                "gegao_min_pct": auction_rules.QY_GEGAO_MIN_PCT,
                "boards_min": auction_rules.QY_MIN_BOARDS,
                "boards_max": auction_rules.QY_MAX_BOARDS,
                "price_min": auction_rules.QY_PRICE_MIN,
                "price_max": auction_rules.QY_PRICE_MAX,
            },
            "mode_note": {
                "pool": "全池 = 当日 09:15–09:25 有竞价撮合数据的标的",
                "qc": "抢筹 = 末段抬升(9:25>9:20) ∩ 竞价额÷昨额>5% ∩ 竞价额÷流通>0.5% ∩ 昨涨停 ∩ 主板非ST",
                "qy": "青夜 = 昨涨停池按 一字/同阶位换手/连板/弱转强/半路 给信号与操作",
                "unsupported": ["尾盘抢筹", "板块竞价", "竞价明细买一卖一"],
            },
        }
        if not feats and not bool(ctx.get("live")):
            hint = (
                f"；最近有采样的日期是 {auction_days[0]}，把日期切过去就能复盘"
                if auction_days
                else "；本地还没有任何竞价采样"
            )
            return {
                **base,
                "available": False,
                "reason": "当日没有竞价采样：竞价数据只在 09:15–09:25 采集，需要当天开着采集器" + hint,
                "pool": {"count": 0, "rows": []},
                "qc": {"count": 0, "passed": [], "blocked": []},
                "qy": {"count": 0, "rows": [], "counts": {}},
            }

        today_map = {str(r["symbol"]): r for r in window.filter(pl.col("date") == target).to_dicts()}
        prev_map = {str(r["symbol"]): r for r in window.filter(pl.col("date") == prev).to_dicts()}
        live = bool(ctx.get("live"))
        if live and not feats:
            # 本地没有当日 09:15-09:25 采样：用腾讯竞价线补，至少让「涨幅/量/额」这一层可用
            pool_rows = [
                r
                for r in prev_map.values()
                if r.get("is_limit_up") and not rules.is_st(r.get("name") or "")
            ]
            feats = self._tencent_feats(pool_rows)
            lhf_feats = self._lhf_feats(target)
            for sym, item in feats.items():
                extra = lhf_feats.get(sym)
                if not extra:
                    continue
                for key, value in extra.items():
                    if value is not None:
                        item[key] = value
        # 竞价量比用 5 日总量（不是均值）；抢筹的「竞价额 ÷ 昨额」仍用昨日成交额（原工具口径）
        recent = (
            window.filter(pl.col("date") <= prev)
            .sort("date")
            .group_by("symbol")
            .agg(pl.col("volume").tail(5).sum().alias("sum5_vol"))
        )
        sum5 = {str(r["symbol"]): r["sum5_vol"] for r in recent.to_dicts()}

        rows: list[dict[str, Any]] = []
        for symbol, feat in feats.items():
            prev_row = prev_map.get(symbol) or {}
            today_row = today_map.get(symbol) or {}
            name = prev_row.get("name") or today_row.get("name") or ""
            prev_close = self._num(feat.get("prev_close")) or self._num(prev_row.get("raw_close"))
            auc_price = self._num(feat.get("auc_price"))
            gap_pct = (
                (auc_price / prev_close - 1.0) * 100.0 if auc_price and prev_close else None
            )
            ratio = rules.limit_ratio(name, symbol)
            limit_price = (
                round(prev_close * (1.0 + ratio), 2) if prev_close is not None else None
            )
            float_shares = self._num(prev_row.get("float_shares"))
            cap_shares, cap_basis = self._cap_shares(symbol, float_shares)
            matched_hand = self._num(feat.get("matched_hand"))
            unmatched_hand = self._num(feat.get("unmatched_hand"))
            auc_amount = self._num(feat.get("auc_amount"))
            prev_amount = self._num(prev_row.get("amount"))
            sum5_vol = self._num(sum5.get(symbol))
            circ_value = cap_shares * auc_price if cap_shares and auc_price else None
            seal_yi = (
                unmatched_hand * 100.0 * limit_price / 1e8
                if unmatched_hand is not None and limit_price
                else None
            )
            today_chg = self._num(today_row.get("change_pct_calc"))
            rows.append(
                {
                    "symbol": symbol,
                    "name": name,
                    "plate": prev_row.get("plate"),
                    "boards": int(prev_row.get("lu_streak") or 0),
                    "is_st": rules.is_st(name),
                    "prev_close": None if prev_close is None else round(prev_close, 2),
                    "limit_price": limit_price,
                    "auc_price": None if auc_price is None else round(auc_price, 2),
                    "gap_pct": None if gap_pct is None else round(gap_pct, 2),
                    "is_yizi": bool(
                        auc_price is not None
                        and limit_price is not None
                        and auc_price >= limit_price - rules.LIMIT_TOL
                    ),
                    "seal_yi": None if seal_yi is None else round(seal_yi, 3),
                    "auc_amount_yi": (
                        None if auc_amount is None else round(auc_amount / 1e8, 3)
                    ),
                    "amt_ratio_pct": (
                        None
                        if auc_amount is None or not prev_amount
                        else round(auc_amount / prev_amount * 100.0, 2)
                    ),
                    "amt_circ_pct": (
                        None
                        if auc_amount is None or not circ_value
                        else round(auc_amount / circ_value * 100.0, 2)
                    ),
                    "open_turnover_pct": (
                        None
                        if matched_hand is None or not float_shares
                        else round(matched_hand * 100.0 / float_shares * 100.0, 2)
                    ),
                    "vol_ratio48": (
                        None
                        if matched_hand is None or not sum5_vol
                        # 竞价量(手) × 48 / 5日均量(手)：日线 volume 存的是手，不用换股数
                        else round(matched_hand * 48.0 / sum5_vol, 2)
                    ),
                    "circ_yi": (
                        None if not circ_value else round(circ_value / 1e8, 2)
                    ),
                    "cap_basis": cap_basis,
                    "late_rise": self._num(feat.get("late_rise")),
                    "cancel_ratio": self._num(feat.get("cancel_ratio")),
                    "unmatched_ratio": self._num(feat.get("unmatched_ratio")),
                    "auc_time": feat.get("last_time"),
                    "auction_src": "tencent" if live else "sample",
                    "today_change_pct": (
                        None if today_chg is None else round(float(today_chg), 2)
                    ),
                    "today_limit_up": (
                        bool(today_row.get("is_limit_up")) if today_row else None
                    ),
                }
            )

        def _key(row: dict[str, Any]) -> float:
            # 原版擒龙第二档是竞价量比（jj_lb），这里同样用量比排序
            value = self._num(row.get("vol_ratio48"))
            return -1.0 if value is None else value

        rows.sort(key=_key, reverse=True)

        # —— 抢筹 qc：昨日涨停池 ∩ 五个硬条件 ——
        qc_passed: list[dict[str, Any]] = []
        qc_blocked: list[dict[str, Any]] = []
        for row in rows:
            if row["boards"] < 1:
                continue
            # late_rise 是 "9:25 价 / 9:20 价 - 1" 的比例（0.025 = 抬升 2.5%），换算成百分点
            jump = self._num(row.get("late_rise"))
            jump_pct = None if jump is None else round(jump * 100.0, 2)
            reasons = auction_rules.qc_gate(
                jump_pct=jump_pct,
                amt_ratio_pct=row.get("amt_ratio_pct"),
                amt_circ_pct=row.get("amt_circ_pct"),
                prev_limit_up=True,
                symbol=row["symbol"],
                name=row["name"],
                price=row.get("auc_price"),
                is_st=row["is_st"],
            )
            if reasons:
                qc_blocked.append({**row, "jump_pct": jump_pct, "reasons": reasons})
            else:
                qc_passed.append({**row, "jump_pct": jump_pct})

        # —— 青夜 qy：昨涨停池，同(板块, 板数)组内换手最高者判"龟" ——
        pool_rows = [r for r in rows if r["boards"] >= 1]
        groups: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for row in pool_rows:
            key = (str(row.get("plate") or "其他"), int(row["boards"]))
            groups.setdefault(key, []).append(row)
        peer_top: set[str] = set()
        for members in groups.values():
            best = max(
                members,
                key=lambda r: (-1.0 if r.get("open_turnover_pct") is None else r["open_turnover_pct"]),
            )
            peer_top.add(best["symbol"])

        qy_rows: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        for row in sorted(pool_rows, key=_key, reverse=True):
            verdict = auction_rules.qy_judge(
                boards=int(row["boards"]),
                gap_pct=row.get("gap_pct"),
                is_yizi=bool(row.get("is_yizi")),
                seal_yi=row.get("seal_yi"),
                open_turnover_pct=row.get("open_turnover_pct"),
                is_peer_top_turnover=row["symbol"] in peer_top,
                price=row.get("auc_price"),
                limit_price=row.get("limit_price"),
                symbol=row["symbol"],
                name=row["name"],
                is_st=row["is_st"],
            )
            label = verdict.get("label") or "无信号"
            counts[label] = counts.get(label, 0) + 1
            qy_rows.append({**row, **verdict})

        # —— 全池：作者「竞价全池」是**全市场**（不是昨涨停），tabs 按
        # 涨停委买 / 竞价净额 / 砸盘 筛；这里用 lhfupan 全市场 2127 只的
        # 09:20 与 09:25 快照还原同一套列。
        pool_all = self._lhf_pool_rows(
            target, prev_map, today_map, sum5, sample={r["symbol"]: r for r in pool_rows}
        )
        qy_view = [
            {
                **item,
                "code": str(item.get("symbol") or "").split(".")[0],
                "lb_num": item.get("boards"),
                "board": item.get("plate"),
                "jj_zf": item.get("gap_pct"),
                "real_zf": item.get("today_change_pct"),
                "jj_lb": item.get("vol_ratio48"),
                "jj_hs": item.get("open_turnover_pct"),
                "seal_pct_prev": item.get("seal_yi"),
                "jj_ar": item.get("amt_ratio_pct"),
            }
            for item in qy_rows
            if not item.get("is_st")
        ][:80]

        return {
            **base,
            "available": True,
            "pool": {"count": len(rows), "rows": rows[:150]},
            "pool_all": pool_all,
            "qc": {
                "count": len(qc_passed),
                "passed": qc_passed,
                "blocked": qc_blocked[:20],
            },
            "qy": {
                "count": len(qy_rows),
                "rows": qy_view,
                "counts": counts,
            },
        }

    def _lhf_pool_rows(
        self,
        day: date,
        prev_map: dict[str, dict[str, Any]],
        today_map: dict[str, dict[str, Any]],
        sum5: dict[str, Any],
        *,
        sample: dict[str, dict[str, Any]] | None = None,
        limit: int = 600,
    ) -> dict[str, Any]:
        """「竞价全池」：lhfupan 全市场 09:15–09:25 每分钟买一/卖一金额。

        原工具的竞价全池是**全市场**（不是昨涨停池），四个页签按
        涨停委买 / 撮合成交 / 竞价净额 / 砸盘 筛。这里用同一份上游还原列：
        涨停委买 = 9:25 买一金额、净额 = 买一 − 卖一、竞价涨幅 = 9:25 涨幅。
        本地没有全市场逐笔撮合，「撮合成交」只有池内标的能补，缺的留空。
        """
        payload = self._lhf_payload(day, live=day >= self.resolve_as_of(None))
        if not payload:
            return {
                "available": False,
                "source": "none",
                "reason": "当日没有竞价分钟资金（lhfupan 无数据，且本地没有采样）",
                "count": 0,
                "rows": [],
            }
        times = payload.get("times") or []
        if "09:25" not in times:
            return {
                "available": False,
                "source": "none",
                "reason": "该日竞价数据还没到 9:25 定格，等 9:25 后再看",
                "count": 0,
                "rows": [],
            }

        rows: list[dict[str, Any]] = []
        for raw in payload.get("rows") or []:
            code = str(raw.get("stock_code") or "").strip()
            if not code:
                continue
            symbol = self._full_symbol(code)
            buy25 = self._num(raw.get("09:25_buy_1"))
            sell25 = self._num(raw.get("09:25_sell_1"))
            buy20 = self._num(raw.get("09:20_buy_1"))
            zf925 = self._num(raw.get("09:25_chg"))
            if zf925 is None:
                zf925 = self._num(raw.get("chg"))
            prev_row = prev_map.get(symbol) or {}
            today_row = today_map.get(symbol) or {}
            cap_shares, cap_basis = self._cap_shares(
                symbol, self._num(prev_row.get("float_shares"))
            )
            price = self._num(raw.get("price"))
            circ_value = cap_shares * price if cap_shares and price else None
            # 撮合成交 / 量比 / 竞价换手：本地采样只覆盖昨涨停池那几十只，
            # 全市场拿不到逐笔撮合，所以这两列对池外标的是空的（原工具也是
            # 靠它自己的 /bid_timeline 才能给出全市场撮合额）。
            sampled = (sample or {}).get(symbol) or {}
            amount_yi = self._num(sampled.get("auc_amount_yi"))
            vol48 = self._num(sampled.get("vol_ratio48"))
            hs = self._num(sampled.get("open_turnover_pct"))
            rows.append(
                {
                    "symbol": symbol,
                    "code": code,
                    "name": raw.get("stock_name") or prev_row.get("name") or "",
                    "plates": raw.get("plates") or prev_row.get("plate") or "",
                    "price": None if price is None else round(price, 2),
                    "zf925": None if zf925 is None else round(zf925, 2),
                    "zf920": self._num(raw.get("09:20_chg")),
                    "chg_now": (
                        None
                        if today_row.get("change_pct_calc") is None
                        else round(float(today_row["change_pct_calc"]), 2)
                    ),
                    "wt": None if buy25 is None else round(buy25 / 1e8, 4),
                    "wt20": None if buy20 is None else round(buy20 / 1e8, 4),
                    "sell": None if sell25 is None else round(sell25 / 1e8, 4),
                    "net": (
                        None
                        if buy25 is None and sell25 is None
                        else round(((buy25 or 0.0) - (sell25 or 0.0)) / 1e8, 4)
                    ),
                    "lb_num": int(prev_row.get("lu_streak") or 0) or None,
                    "amount": None if amount_yi is None else round(amount_yi, 4),
                    "lb": None if vol48 is None else round(vol48, 2),
                    "hs": None if hs is None else round(hs, 2),
                    "fcap": None if not circ_value else round(circ_value / 1e8, 2),
                    "cap_basis": cap_basis,
                    "is_st": rules.is_st(
                        raw.get("stock_name") or prev_row.get("name") or ""
                    ),
                }
            )
        rows.sort(key=lambda r: (-1.0 if r.get("wt") is None else r["wt"]), reverse=True)
        return {
            "available": True,
            "source": "lhf",
            "count": len(rows),
            "trade_date": payload.get("trade_date"),
            "times": times,
            "tabs": [
                {"key": "wt", "label": "涨停委买", "limit": 0},
                {"key": "amount", "label": "撮合成交>2000万", "limit": 2000},
                {"key": "net", "label": "竞价净额>1000万", "limit": 1000},
                {"key": "smash", "label": "砸盘开盘", "limit": -9},
            ],
            "rows": rows[:limit],
        }

    @staticmethod
    def _full_symbol(code: str) -> str:
        """6 位代码补交易所后缀（lfhupan 只给 6 位）。"""
        code = (code or "").strip()
        if not code:
            return code
        if "." in code:
            return code
        if code.startswith(("4", "8", "92")):
            return f"{code}.BJ"
        if code[0] in "69":
            return f"{code}.SH"
        if code[0] in "03":
            return f"{code}.SZ"
        return code

    def _lhf_payload(self, day: date, *, live: bool) -> dict[str, Any] | None:
        """取 lhfupan 竞价分钟资金（全市场每分钟买一/卖一）。

        原工具「竞价分钟资金」就是这个上游（它自己的 /bid_timeline 包了一层）。
        失败或无数据返回 None，由调用方退回本地采样。
        """
        try:
            return lhf.load(
                day.isoformat(),
                data_dir=self.repo.store.data_dir,
                live=live,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("龙头战法: lhfupan 竞价分钟资金不可用: %s", exc)
            return None

    def _lhf_feats(self, day: date) -> dict[str, dict[str, Any]]:
        """用 lhfupan 分钟数据造 live 模式的竞价特征（涨幅 / 末段抬升 / 买一挂单）。

        腾讯那条路只给「竞价成交量与成交额」，缺 9:20→9:25 的抬升与挂单额，
        抢筹（qc）和一字封单（兔）就判不出来；这里把 lhfupan 的每分钟数据并进来。
        """
        payload = self._lhf_payload(day, live=True)
        if payload is None:
            return {}
        times = [str(t) for t in (payload.get("times") or [])]
        if not times:
            return {}
        last = times[0]
        prev_min = times[1] if len(times) > 1 else None
        out: dict[str, dict[str, Any]] = {}
        for raw in payload.get("rows") or []:
            symbol = self._full_symbol(str(raw.get("stock_code") or ""))
            if not symbol:
                continue
            price = self._num(raw.get("price"))
            chg = self._num(raw.get(f"{last}_chg"))
            prev_close = self._num(raw.get("prev_close"))
            if prev_close is None and price is not None and chg not in (None, -100.0):
                prev_close = price / (1.0 + chg / 100.0)
            jump = None
            if prev_min is not None:
                chg_prev = self._num(raw.get(f"{prev_min}_chg"))
                if chg is not None and chg_prev is not None:
                    jump = (chg - chg_prev) / 100.0
            buy1_yi = self._num(raw.get(f"{last}_buy_1"))
            unmatched_hand = None
            if buy1_yi is not None and price:
                # 反推挂单手数，使页面口径的 seal_yi = 挂单额（亿元）保持不变
                unmatched_hand = buy1_yi / (100.0 * price)
            out[symbol] = {
                "prev_close": prev_close,
                "auc_price": price,
                "late_rise": jump,
                "unmatched_hand": unmatched_hand,
                "auc_time": last,
            }
        return out

    def _flow_from_lhf(
        self,
        payload: dict[str, Any],
        *,
        base: dict[str, Any],
        window: pl.DataFrame,
        target: date,
        prev: date,
        min_buy_wan: float,
        limit: int,
    ) -> dict[str, Any]:
        """把 lhfupan 的每分钟挂单额转成页面的分钟资金表。"""
        times = [str(t) for t in (payload.get("times") or [])]
        if not times:
            times = [f"09:{m:02d}" for m in range(15, 26)]
        elif times[0] > times[-1]:
            # 上游按"最新在最前"下发，页面契约是 09:15 → 09:25 升序
            times = list(reversed(times))
        threshold_yi = min_buy_wan / 1e4  # 万元 → 亿元

        prev_map = {
            str(r["symbol"]): r for r in window.filter(pl.col("date") == prev).to_dicts()
        }
        today_map = {
            str(r["symbol"]): r for r in window.filter(pl.col("date") == target).to_dicts()
        }
        plate_map = {
            str(r["symbol"]): r.get("plate")
            for r in window.filter(pl.col("date") == target).to_dicts()
        }

        rows: list[dict[str, Any]] = []
        for raw in payload.get("rows") or []:
            symbol = self._full_symbol(str(raw.get("stock_code") or ""))
            if not symbol:
                continue
            prev_row = prev_map.get(symbol) or {}
            today_row = today_map.get(symbol) or {}

            buys = _series(raw, times, "buy_1", self._num, 1e8)
            sells = _series(raw, times, "sell_1", self._num, 1e8)
            chgs = _series(raw, times, "chg", self._num, 1.0)
            nets = [
                None if b is None or sl is None else round(b - sl, 3)
                for b, sl in zip(buys, sells, strict=False)
            ]
            buy_last = buys[-1] if buys else None
            if buy_last is None:
                continue
            if threshold_yi > 0 and buy_last < threshold_yi:
                continue
            sell_last = sells[-1] if sells else None
            net_last = nets[-1] if nets else None
            price = self._num(raw.get("price"))
            chg = self._num(raw.get("chg"))
            prev_close = self._num(prev_row.get("raw_close"))
            if prev_close is None and price is not None and chg not in (None, -100.0):
                prev_close = round(price / (1.0 + chg / 100.0), 3)

            boards = int(prev_row.get("lu_streak") or 0)
            plate = prev_row.get("plate") or plate_map.get(symbol)
            name = str(raw.get("stock_name") or prev_row.get("name") or "")
            if not plate:
                plates_raw = str(raw.get("plates") or "")
                plate = plates_raw.split("、")[0] if plates_raw else None

            rows.append(
                {
                    "symbol": symbol,
                    "name": name,
                    "plate": plate,
                    "boards": boards,
                    "prev_close": None if prev_close is None else round(float(prev_close), 2),
                    "last_price": None if price is None else round(float(price), 2),
                    "chg": None if chg is None else round(float(chg), 2),
                    "chgs": chgs,
                    "buys": buys,
                    "sells": sells,
                    "nets": nets,
                    "matcheds": [None] * len(times),
                    "buy_last": buy_last,
                    "sell_last": sell_last,
                    "net_last": net_last,
                    "buy_peak": max([v for v in buys if v is not None], default=None),
                    "sell_peak": max([v for v in sells if v is not None], default=None),
                    "today_change_pct": (
                        None
                        if today_row.get("change_pct_calc") is None
                        else round(float(today_row["change_pct_calc"]), 2)
                    ),
                    "today_limit_up": (
                        bool(today_row.get("is_limit_up")) if today_row else None
                    ),
                }
            )

        rows.sort(key=lambda r: (-(r["buy_last"] or 0.0), r["symbol"]))
        kept = rows[:limit]
        buy_total = round(sum(r["buy_last"] or 0.0 for r in kept), 3)
        sell_total = round(sum(r["sell_last"] or 0.0 for r in kept), 3)
        return {
            **base,
            "available": True,
            "trade_date": payload.get("trade_date"),
            "times": times,
            "rows": kept,
            "stats": {
                "count": len(kept),
                "matched_count": len(rows),
                "buy_total": buy_total,
                "sell_total": sell_total,
                "net_total": round(buy_total - sell_total, 3),
            },
        }

    def dome_board(self, as_of: date | None = None, *, ttl: float = 30.0) -> dict[str, Any]:
        """原工具的「尾盘抢筹 / 板块竞价」两个视图（与作者同源 gp.domekj.top）。

        * 尾盘抢筹：14:57 尾盘竞价定稿后才有数，列 = 抢筹金额 / 撮合成交 / 抢筹幅度 /
          抢筹占比 / 涨跌幅 / 板块 / 主力净额 / 主力买 / 主力卖 / 成交额 / 实际流通。
        * 板块竞价：盘前竞价强度榜（强度 / 竞价额 / 净额）。

        上游只有「当日」一份数据，不做历史回放；请求的历史日只用于提示当前看到的不是该日。
        """
        requested = self.resolve_as_of(as_of)
        now = time.time()
        if self._dome_cache and now - self._dome_cache[0] < ttl:
            snap = self._dome_cache[1]
        else:
            wpqc = dome.load_wpqc()
            plates = dome.load_bkjj_bid()
            wpqc_rows = (wpqc or {}).get("rows") or []
            snap = {
                "wpqc": {
                    "available": bool(wpqc and wpqc_rows),
                    "day": (wpqc or {}).get("day") or "",
                    "ts": (wpqc or {}).get("ts"),
                    "count": len(wpqc_rows),
                    # 上游只给 6 位代码，补交易所后缀后前端点开才有日 K
                    "rows": [
                        {**row, "symbol": self._full_symbol(str(row.get("code") or ""))}
                        for row in wpqc_rows
                    ],
                },
                "bkjj": {
                    "available": bool(plates),
                    "count": len(plates),
                    "plates": plates,
                },
            }
            self._dome_cache = (now, snap)

        out = {
            "requested_as_of": requested.isoformat(),
            "fetched_at": now,
            "source": "dome",
            "note": (
                "尾盘抢筹在 14:57 尾盘竞价定稿后才有数；板块竞价是盘前竞价强度；"
                "两者都只有当日一份数据，切历史日期不会回放"
            ),
            **snap,
        }
        day = str(out.get("wpqc", {}).get("day") or "")
        if day and day != requested.isoformat():
            out["stale"] = True
            out["note"] = f"上游最新是 {day}，你选的是 {requested.isoformat()}；" + out["note"]
        return out

    def auction_flow(
        self,
        as_of: date | None = None,
        *,
        fallback: bool = True,
        min_buy_wan: float = 0.0,
        limit: int = 60,
    ) -> dict[str, Any]:
        """竞价分钟资金：09:15→09:25 每分钟的买一 / 卖一挂单资金。

        对应原工具「竞价分钟资金」板块（ui_v38/ltfpyj.html 的 jjFlowFull，
        数据来自它的 /bid_timeline，列 = 每分钟的 涨幅 / 买1 / 卖1）。

        本地逐点数据只有撮合价、已匹配量、未匹配量与 udir（未匹配量堆在买方还是卖方），
        没有真正的买一/卖一挂单额，所以按同构口径折算：

        * 买一 = 未匹配量 × 价格 × 100（udir > 0 时，未匹配堆在买方）
        * 卖一 = 未匹配量 × 价格 × 100（udir < 0 时，未匹配堆在卖方）
        * 净额 = 买一 - 卖一

        每分钟取该分钟最后一个采样点（与 9:25 定稿口径一致），缺哪个分钟给 null，
        不做插值，避免把"没成交"画成"资金为 0"。
        """
        from app.services import auction_recorder

        ctx = self._auction_context(as_of, fallback=fallback)
        target: date = ctx["target"]
        prev: date = ctx["prev"]
        window: pl.DataFrame = ctx["window"]
        auction_days: list[str] = ctx["auction_days"]
        base = {
            "as_of": target.isoformat(),
            "requested_as_of": ctx["requested"].isoformat(),
            "fallback": ctx["fell_back"],
            "auction_days": auction_days[:20],
            "prev_date": prev.isoformat(),
            "unit": "元",
            "min_buy_wan": min_buy_wan,
            "source": "sample",
        }

        payload = self._lhf_payload(target, live=bool(ctx.get("live")))
        if payload is not None:
            return self._flow_from_lhf(
                payload,
                base={**base, "source": "lhf"},
                window=window,
                target=target,
                prev=prev,
                min_buy_wan=min_buy_wan,
                limit=limit,
            )

        point_frame = auction_recorder.load_points(
            self.repo.store.data_dir, target.isoformat()
        )
        if point_frame.is_empty():
            return {
                **base,
                "available": False,
                "reason": "当日没有竞价采样数据",
                "times": [],
                "rows": [],
                "stats": {"count": 0, "buy_total": 0.0, "sell_total": 0.0, "net_total": 0.0},
            }

        frame = point_frame.filter(pl.col("price").is_not_null())
        if frame.is_empty():
            return {
                **base,
                "available": False,
                "reason": "当日采样里没有可用撮合价",
                "times": [],
                "rows": [],
                "stats": {"count": 0, "buy_total": 0.0, "sell_total": 0.0, "net_total": 0.0},
            }

        # 分钟桶：09:15 … 09:25
        frame = frame.with_columns(pl.col("time").str.slice(0, 5).alias("minute"))
        minutes = frame.select(pl.col("minute").unique().sort()).to_series().to_list()
        last = (
            frame.sort("sec")
            .group_by(["symbol", "minute"])
            .agg(
                pl.col("price").last().alias("price"),
                pl.col("matched").last().alias("matched"),
                pl.col("unmatched").last().alias("unmatched"),
                pl.col("udir").last().alias("udir"),
            )
        )

        prev_map = {
            str(r["symbol"]): r for r in window.filter(pl.col("date") == prev).to_dicts()
        }
        today_map = {
            str(r["symbol"]): r for r in window.filter(pl.col("date") == target).to_dicts()
        }

        by_symbol: dict[str, dict[str, dict[str, Any]]] = {}
        for row in last.to_dicts():
            by_symbol.setdefault(str(row["symbol"]), {})[str(row["minute"])] = row

        rows: list[dict[str, Any]] = []
        for symbol, buckets in by_symbol.items():
            prev_row = prev_map.get(symbol) or {}
            today_row = today_map.get(symbol) or {}
            name = prev_row.get("name") or today_row.get("name") or ""
            prev_close = self._num(prev_row.get("raw_close"))
            chgs: list[float | None] = []
            buys: list[float | None] = []
            sells: list[float | None] = []
            nets: list[float | None] = []
            matcheds: list[float | None] = []
            last_price: float | None = None
            for minute in minutes:
                bucket = buckets.get(minute)
                price = self._num(bucket.get("price")) if bucket else None
                if bucket is None or price is None:
                    chgs.append(None)
                    buys.append(None)
                    sells.append(None)
                    nets.append(None)
                    matcheds.append(None)
                    continue
                unmatched = self._num(bucket.get("unmatched")) or 0.0
                matched = self._num(bucket.get("matched")) or 0.0
                udir = int(bucket.get("udir") or 0)
                last_price = price
                chg = (price / prev_close - 1.0) * 100.0 if prev_close else None
                gross = unmatched * price * 100.0
                buy = gross if udir > 0 else 0.0
                sell = gross if udir < 0 else 0.0
                chgs.append(None if chg is None else round(chg, 2))
                buys.append(round(buy, 0))
                sells.append(round(sell, 0))
                nets.append(round(buy - sell, 0))
                matcheds.append(round(matched * price * 100.0, 0))

            buys_known = [b for b in buys if b is not None]
            sells_known = [s for s in sells if s is not None]
            if not buys_known and not sells_known:
                continue
            # 挂单量是"存量"：某分钟没有新快照时，沿用上一分钟的挂单（前向填充），
            # 这样最后一列就是 9:25 定稿时的真实挂单状态，而不是把"未更新"当成 0。
            chgs = _ffill(chgs)
            buys = _ffill(buys)
            sells = _ffill(sells)
            nets = _ffill(nets)
            matcheds = _ffill(matcheds)
            buy_last = buys[-1] if buys else None
            sell_last = sells[-1] if sells else None
            rows.append(
                {
                    "symbol": symbol,
                    "name": name,
                    "plate": prev_row.get("plate"),
                    "boards": int(prev_row.get("lu_streak") or 0),
                    "prev_close": None if prev_close is None else round(prev_close, 2),
                    "last_price": None if last_price is None else round(last_price, 2),
                    "chg": chgs[-1] if chgs else None,
                    "chgs": chgs,
                    "buys": buys,
                    "sells": sells,
                    "nets": nets,
                    "matcheds": matcheds,
                    "buy_last": buy_last,
                    "sell_last": sell_last,
                    "net_last": (
                        None if buy_last is None or sell_last is None else buy_last - sell_last
                    ),
                    "buy_peak": max(buys_known) if buys_known else None,
                    "sell_peak": max(sells_known) if sells_known else None,
                }
            )

        floor = min_buy_wan * 1e4
        if floor > 0:
            rows = [r for r in rows if (r["buy_last"] or 0.0) >= floor]
        rows.sort(key=lambda r: (r["buy_last"] or 0.0), reverse=True)
        rows = rows[:limit]

        buy_total = sum((r["buy_last"] or 0.0) for r in rows)
        sell_total = sum((r["sell_last"] or 0.0) for r in rows)
        return {
            **base,
            "available": True,
            "times": minutes,
            "rows": rows,
            "stats": {
                "count": len(rows),
                "buy_total": buy_total,
                "sell_total": sell_total,
                "net_total": buy_total - sell_total,
                "minutes": len(minutes),
            },
        }

    def auction_curve(
        self,
        symbol: str,
        as_of: date | None = None,
        *,
        fallback: bool = True,
    ) -> dict[str, Any]:
        """单只个股的当日竞价分时（09:15–09:25 逐点撮合价 / 匹配量 / 未匹配量）。"""
        from app.services import auction_recorder

        sym = (symbol or "").strip().upper()
        if not sym:
            raise ValueError("symbol 不能为空")
        ctx = self._auction_context(as_of, fallback=fallback)
        target: date = ctx["target"]
        prev: date = ctx["prev"]
        window: pl.DataFrame = ctx["window"]
        auction_days: list[str] = ctx["auction_days"]
        base = {
            "as_of": target.isoformat(),
            "requested_as_of": ctx["requested"].isoformat(),
            "fallback": ctx["fell_back"],
            "auction_days": auction_days[:20],
            "symbol": sym,
            "prev_date": prev.isoformat(),
        }

        point_frame = auction_recorder.load_points(self.repo.store.data_dir, target.isoformat())
        if point_frame.is_empty():
            return {
                **base,
                "available": False,
                "reason": "当日没有竞价采样数据",
                "points": [],
            }
        mine = point_frame.filter(pl.col("symbol") == sym)
        if mine.is_empty() and len(sym) == 6 and sym.isdigit():
            mine = point_frame.filter(pl.col("symbol").str.starts_with(sym))
        if mine.is_empty():
            return {
                **base,
                "available": False,
                "reason": "该股当日没有进入竞价采样池（池子=昨涨停/观察标的）",
                "points": [],
            }
        sym = str(mine["symbol"][0])

        points: list[dict[str, Any]] = []
        for r in mine.sort(["sec", "time"]).to_dicts():
            points.append(
                {
                    "time": str(r.get("time") or ""),
                    "sec": int(r.get("sec") or 0),
                    "price": None if r.get("price") is None else round(float(r["price"]), 2),
                    "matched": None if r.get("matched") is None else int(r["matched"]),
                    "unmatched": None if r.get("unmatched") is None else int(r["unmatched"]),
                    "amount": None if r.get("amount") is None else float(r["amount"]),
                    # udir: 1=未匹配量堆在买方(买盘积压)，-1=堆在卖方，0=无剩余
                    "udir": int(r.get("udir") or 0),
                }
            )

        prev_row = window.filter((pl.col("date") == prev) & (pl.col("symbol") == sym))
        today_row = window.filter((pl.col("date") == target) & (pl.col("symbol") == sym))
        prev_close = None
        if not prev_row.is_empty():
            prev_close = prev_row.row(0, named=True).get("raw_close")
        last_price = points[-1]["price"] if points else None
        limit_price = None
        change_pct = None
        name = None
        if not today_row.is_empty():
            tr = today_row.row(0, named=True)
            limit_price = tr.get("lu_price")
            change_pct = tr.get("change_pct_calc")
            name = tr.get("name")
        if name is None and not prev_row.is_empty():
            name = prev_row.row(0, named=True).get("name")
        prices = [p["price"] for p in points if p["price"] is not None]
        # 买卖盘口径：集合竞价里"未匹配量"的剩余方向才是真正的买卖盘积压
        buy_peak = max(
            (p["unmatched"] for p in points if p["udir"] > 0 and p["unmatched"]),
            default=0,
        )
        sell_peak = max(
            (p["unmatched"] for p in points if p["udir"] < 0 and p["unmatched"]),
            default=0,
        )
        buy_ticks = sum(1 for p in points if p["udir"] > 0)
        sell_ticks = sum(1 for p in points if p["udir"] < 0)
        flow = {
            "buy_peak": int(buy_peak),
            "sell_peak": int(sell_peak),
            "buy_ticks": buy_ticks,
            "sell_ticks": sell_ticks,
            "neutral_ticks": len(points) - buy_ticks - sell_ticks,
            "last_dir": points[-1]["udir"] if points else 0,
        }
        return {
            **base,
            "available": True,
            "name": name,
            "prev_close": None if prev_close is None else round(float(prev_close), 2),
            "limit_price": None if limit_price is None else round(float(limit_price), 2),
            "change_pct": None if change_pct is None else round(float(change_pct), 2),
            "last_price": last_price,
            "auc_gap_pct": (
                None
                if (last_price is None or not prev_close)
                else round((float(last_price) / float(prev_close) - 1) * 100, 2)
            ),
            "high": max(prices) if prices else None,
            "low": min(prices) if prices else None,
            "flow": flow,
            "points": points,
        }

    def _build(self, as_of: date, app_state: Any = None) -> dict[str, Any]:
        dates = self.partition_dates(as_of, limit=WINDOW_DAYS + WARMUP_DAYS)
        if not dates or dates[0] != as_of:
            raise ValueError(f"{as_of} 没有日线数据")
        window = self._load_window_with_tail(as_of, dates)
        if window.is_empty():
            raise ValueError(f"{as_of} 日线为空")
        # 预热段只用于把 `consecutive_limit_ups` 累加对，不参与统计与展示。
        dates = dates[:WINDOW_DAYS]
        window = window.filter(pl.col("date").is_in(list(dates)))

        today = window.filter(pl.col("date") == as_of)
        prev_date = dates[1] if len(dates) > 1 else None
        prev = window.filter(pl.col("date") == prev_date) if prev_date else pl.DataFrame()
        prev2_date = dates[2] if len(dates) > 2 else None
        prev2 = window.filter(pl.col("date") == prev2_date) if prev2_date else pl.DataFrame()

        plates = self._load_plates()
        if not plates.is_empty() and "board" in plates.columns:
            # 周期矩阵要按天统计"主概念"，这里一次性把板块归属挂到窗口上。
            window = window.join(
                plates.select(pl.col("symbol"), pl.col("board").alias("plate")).unique("symbol"),
                on="symbol",
                how="left",
            )
        minute_ready = self._minute_ready(as_of)
        sealed = self._load_sealed(as_of, app_state)

        daily = self._daily_aggregates(window)
        emotion = self._emotion_series(daily)
        phase_info = self._phase(daily, as_of)

        # 今日涨停池（含炸板），并合并昨日板数
        today_rows = self._stock_rows(
            today,
            prev,
            plates=plates,
            minute_ready=minute_ready,
            sealed=sealed,
            as_of=as_of,
        )
        prev_rows = self._stock_rows(prev, prev2, plates=plates, minute_ready=False, sealed={}, as_of=prev_date) if not prev.is_empty() else []
        # 本机的五档快照只有开盘时段才录，回看时封单全是空的 → 用东财涨停池的封单额补上，
        # 顺便补首封时间（池子里本来就有，别再依赖分钟线）。
        self._fill_pool_fields(today_rows, as_of)
        if prev_date is not None and prev_rows:
            self._fill_pool_fields(prev_rows, prev_date)

        # 板块标签优先用开盘啦（作者那个口径），拿不到再退回 board_link 单标签。
        plate_labels = self._kpl_labels(as_of)
        if plate_labels:
            self._apply_plate_labels(today_rows, plate_labels)
            self._apply_plate_labels(prev_rows, plate_labels)
            today = self._relabel_window(today, plate_labels)
            prev = self._relabel_window(prev, plate_labels)
            window = self._relabel_window(window, plate_labels)

        limit_up_rows = [r for r in today_rows if r["status"] == "limit_up"]
        broken_rows = [r for r in today_rows if r["status"] == "broken"]

        # 盘中口径（曾涨停/曾跌停）：用来和面板其他页面/复盘软件的家数对齐。
        # 收盘口径才是"打板/接力"能成交的那个数，两者都在页面上标注。
        intraday_lu = today.filter(pl.col("is_limit_up_intraday").fill_null(False)).height
        intraday_ld = today.filter(pl.col("is_limit_down_intraday").fill_null(False)).height

        max_boards = max((r["boards"] for r in limit_up_rows), default=0)
        prev_max_boards = max((r["boards"] for r in prev_rows if r["status"] == "limit_up"), default=None)
        prev_lu = sum(1 for r in prev_rows if r["status"] == "limit_up")

        plate_source = "kpl" if plate_labels else "concept"
        plate_note = None if plate_labels else _kpl_fallback_note(self._kpl_state)
        plate_summary = rules.plate_rank(limit_up_rows, top=12)
        main_plate = plate_summary[0]["plate"] if plate_summary else None
        main_cnt = plate_summary[0]["count"] if plate_summary else 0
        top_plates = [p["plate"] for p in plate_summary]

        # 核心标的：最高板里首封最早的
        core = None
        if limit_up_rows:
            top = [r for r in limit_up_rows if r["boards"] == max_boards]
            top.sort(key=lambda r: (r.get("first_seal") or "99:99", r["symbol"]))
            core = top[0]

        strength = rules.core_strength(core.get("first_seal"), core.get("seal_yi")) if core else None
        broken_rate = emotion["broken_rate"]
        promo_pct = None if emotion["promo_rate"] is None else emotion["promo_rate"] * 100

        mode = rules.judge_mode(
            stage=emotion["stage"],
            max_boards=max_boards,
            core_strength=strength,
            plate_resonance=main_cnt,
            broken_rate=broken_rate,
            promo_pct=promo_pct,
            fade=emotion["fade"],
        )
        node = rules.phase_to_node(
            phase_info["phase"],
            stage=emotion["stage"],
            max_boards=max_boards,
            prev_max_boards=prev_max_boards,
            limit_down=emotion["metrics"]["limit_down"],
            broken_rate=broken_rate,
        )
        position = rules.position_plan(
            node_low=node["position_low"],
            node_high=node["position_high"],
            mode=mode["mode"],
            broken_rate=broken_rate,
            promo_pct=promo_pct,
        )

        # 梯队只放真涨停（原工具的梯队也是涨停梯队）；炸板单独一组，否则首板档
        # 会把"首板炸板"算进首板家数，画面数字与 market.limit_up 对不上。
        tiers = rules.ladder_tiers(limit_up_rows, first_limit=200)
        relay = self._relay(
            prev_rows=prev_rows,
            today_rows=today_rows,
            limit_up_rows=limit_up_rows,
            plates=plates,
            as_of=as_of,
            emotion_score=emotion["score"],
            max_boards=max_boards,
            window=window,
        )
        relay_meta = {
            "base_rate": self._relay_base_rate(window),
            "verify": self._relay_verify(window),
        }

        yijiner = self._first_to_second(
            today_rows,
            as_of=as_of,
            main_plate=main_plate,
            top_plates=top_plates,
            window=window,
            prev_date=prev_date,
        )
        premium = self._premium(window, as_of=as_of, prev_date=prev_date)
        premium_series = self._premium_series(window, daily)

        return {
            "as_of": as_of.isoformat(),
            "prev_trade_date": prev_date.isoformat() if prev_date else None,
            "dates": [d.isoformat() for d in self.partition_dates(as_of, limit=120)],
            "plate_source": plate_source,
            "plate_note": plate_note,
            "quality": {
                "minute_ready": minute_ready,
                "sealed_ready": bool(sealed),
                "plate_ready": not plates.is_empty(),
                "promo_ready": promo_pct is not None,
            },
            "market": {
                "limit_up": len(limit_up_rows),
                "broken": len(broken_rows),
                "limit_down": emotion["metrics"]["limit_down"],
                "limit_up_intraday": intraday_lu,
                "limit_down_intraday": intraday_ld,
                "count_basis": "close",
                "max_boards": max_boards,
                "prev_max_boards": prev_max_boards,
                "prev_limit_up": prev_lu,
                "broken_rate": broken_rate,
                "seal_rate": None if broken_rate is None else round(100.0 - broken_rate, 1),
                "first_board": sum(1 for r in limit_up_rows if r["boards"] == 1),
                "ge2": sum(1 for r in limit_up_rows if r["boards"] >= 2),
                "ge3": sum(1 for r in limit_up_rows if r["boards"] >= 3),
                # 梯队里剔掉了 ST，所以「梯队家数之和 + st_limit_up = 涨停家数」，
                # 这里显式给出 ST 家数，页面才能解释两个数字为什么差几只。
                "st_limit_up": sum(1 for r in limit_up_rows if r["is_st"]),
                "promo_rate": None if promo_pct is None else round(promo_pct, 1),
                "state": phase_info["state"],
                "regime_score": phase_info["regime_score"],
                "phase": phase_info["phase"],
                "phase_label": phase_info["phase_label"],
                "phase_source": phase_info["source"],
            },
            "emotion": {
                "score": emotion["score"],
                "max": 4.0,
                "stage": emotion["stage"],
                "prev_stage": emotion["prev_stage"],
                "dims": emotion["dims"],
                "fade": emotion["fade"],
                "series": emotion["series"][-20:],
            },
            "node": node,
            "mode": mode,
            "position": position,
            "core": {**core, "strength": strength} if core else None,
            "plates": plate_summary,
            "tiers": tiers,
            "ladder_gap": rules.ladder_gap(tiers),
            "relay": relay,
            "relay_meta": relay_meta,
            "relay_tomorrow": self._relay_tomorrow(relay),
            "first_to_second": yijiner,
            "premium": {**premium, "series": premium_series},
            "broken_stocks": [
                {
                    "symbol": r["symbol"],
                    "name": r["name"],
                    "status": r["status"],
                    "boards": r["boards"],
                    "boards_prev": r["prev_boards"],
                    "change_pct": r["change_pct"],
                    "plate": r["plate"],
                }
                for r in broken_rows
                if not r["is_st"]  # ST 不参与龙头战法，留在列表里只是噪音
            ],
        }

    # ------------------------------------------------------------ 各数据块

    def _load_plates(self) -> pl.DataFrame:
        from app.services import board_link

        try:
            df = board_link.load(self.repo.store.data_dir)
        except Exception as e:  # noqa: BLE001
            logger.warning("龙头战法: board_link 读取失败: %s", e)
            return pl.DataFrame()
        return df if df is not None else pl.DataFrame()

    def _minute_ready(self, as_of: date) -> bool:
        try:
            latest = self.repo.latest_minute_date_global()
        except Exception as e:  # noqa: BLE001
            logger.debug("龙头战法: 分钟线可用性检查失败: %s", e)
            return False
        return latest is not None and latest >= as_of

    def _first_seal_map(self, symbols: list[str], as_of: date, day_high: dict[str, float]) -> dict[str, str]:
        """首封时间：分钟线里第一次触及当日最高价（涨停价）的那根 K。"""
        if not symbols:
            return {}
        try:
            df = self.repo.get_minute_batch(symbols, as_of)
        except Exception as e:  # noqa: BLE001
            logger.warning("龙头战法: 分钟线读取失败: %s", e)
            return {}
        if df is None or df.is_empty() or "datetime" not in df.columns:
            return {}
        out: dict[str, str] = {}
        df = df.sort(["symbol", "datetime"])
        for sym, sub in df.group_by("symbol", maintain_order=True):
            code = sym[0] if isinstance(sym, tuple) else sym
            target = day_high.get(code)
            if target is None:
                continue
            hit = sub.filter(pl.col("high").cast(pl.Float64) >= target - _MINUTE_TOL)
            if hit.is_empty():
                continue
            ts = hit["datetime"][0]
            out[code] = rules.parse_hhmm(ts) or ""
        return out

    def _load_sealed(self, as_of: date, app_state: Any = None) -> dict[str, float]:
        """涨停封单量（手）：来自五档快照（DepthService），仅当日有效。"""
        depth = getattr(app_state, "depth_service", None) if app_state is not None else None
        if depth is None:
            return {}
        try:
            sealed = depth.get_sealed_map(as_of, False)
        except Exception as e:  # noqa: BLE001
            logger.warning("龙头战法: 五档封单读取失败: %s", e)
            return {}
        out: dict[str, float] = {}
        for sym, info in sealed.items():
            vol = info.get("vol")
            if vol:
                out[sym] = float(vol)
        return out

    def _fill_pool_fields(self, rows: list[dict[str, Any]], day: date) -> int:
        """用东财涨停池补齐封单额与首封时间。

        五档封单只在盘中有值（`_load_sealed`），历史回看、非交易时段、以及没开录制的
        日子全为空，会导致「封单/流通」维度整列 0 分。东财涨停池的 `fund` 就是收盘
        封单额，口径一致（元 → 亿），直接补。
        """
        if not rows:
            return 0
        pool = self._limit_pool(day)
        if not pool:
            return 0
        filled = 0
        for r in rows:
            code = str(r.get("symbol") or "").split(".")[0]
            info = pool.get(code)
            if not info:
                continue
            if r.get("seal_yi") is None and info.get("seal_yi") is not None:
                r["seal_yi"] = round(float(info["seal_yi"]), 2)
                r["seal_source"] = "eastmoney"
                filled += 1
            if not r.get("first_seal") and info.get("first_seal"):
                r["first_seal"] = info["first_seal"]
            if r.get("break_count") is None and info.get("break_count") is not None:
                r["break_count"] = int(info["break_count"])
            if not r.get("last_seal") and info.get("last_seal"):
                r["last_seal"] = info["last_seal"]
        return filled

    def _stock_rows(
        self,
        frame: pl.DataFrame,
        prev_frame: pl.DataFrame,
        *,
        plates: pl.DataFrame,
        minute_ready: bool,
        sealed: dict[str, float],
        as_of: date | None,
    ) -> list[dict[str, Any]]:
        if frame.is_empty():
            return []
        prev_boards: dict[str, int] = {}
        if not prev_frame.is_empty() and "lu_streak" in prev_frame.columns:
            for row in prev_frame.select(
                "symbol",
                pl.when(pl.col("is_limit_up")).then(pl.col("lu_streak")).otherwise(0).alias("b"),
            ).to_dicts():
                prev_boards[row["symbol"]] = int(row["b"] or 0)

        plate_map: dict[str, str] = {}
        alt_map: dict[str, str] = {}
        kind_map: dict[str, str] = {}
        if not plates.is_empty() and "board" in plates.columns:
            plate_map = {r["symbol"]: r["board"] for r in plates.select("symbol", "board").to_dicts()}
            if "board_alt" in plates.columns:
                alt_map = {
                    r["symbol"]: r["board_alt"]
                    for r in plates.select("symbol", "board_alt").to_dicts()
                    if r.get("board_alt")
                }
            if "board_kind" in plates.columns:
                kind_map = {
                    r["symbol"]: r["board_kind"]
                    for r in plates.select("symbol", "board_kind").to_dicts()
                    if r.get("board_kind")
                }

        limit_up = frame.filter(pl.col("is_limit_up").fill_null(False))
        symbols = limit_up["symbol"].to_list() if not limit_up.is_empty() else []
        day_high = {
            r["symbol"]: float(r["lu_price"])
            for r in limit_up.select("symbol", "lu_price").to_dicts()
            if r.get("lu_price")
        }
        first_seal = self._first_seal_map(symbols, as_of, day_high) if minute_ready and as_of else {}

        rows: list[dict[str, Any]] = []
        for r in frame.to_dicts():
            is_limit = bool(r.get("is_limit_up"))
            is_broken = bool(r.get("is_broken"))
            if not is_limit and not is_broken and not prev_boards.get(r["symbol"]):
                continue  # 只保留涨停/炸板/昨日涨停今日断板
            if is_limit:
                status, boards = "limit_up", int(r.get("lu_streak") or 0)
            elif is_broken:
                status, boards = "broken", int(prev_boards.get(r["symbol"], 0)) + 1
            else:
                status, boards = "failed", int(prev_boards.get(r["symbol"], 0))
            price = r.get("raw_close")
            seal_vol = sealed.get(r["symbol"])
            seal_yi = (seal_vol * 100.0 * float(price) / 1e8) if (seal_vol and price) else None
            rows.append(
                {
                    "symbol": r["symbol"],
                    "name": r.get("name") or "",
                    "status": status,
                    "boards": boards,
                    "prev_boards": int(prev_boards.get(r["symbol"], 0)),
                    "close": price,
                    "open": r.get("open"),
                    "limit_price": r.get("lu_price"),
                    "change_pct": None if r.get("change_pct_calc") is None else round(float(r["change_pct_calc"]), 2),
                    "turnover": None if r.get("turnover_calc") is None else round(float(r["turnover_calc"]), 2),
                    "circ_yi": None if r.get("circ_yi") is None else round(float(r["circ_yi"]), 1),
                    "float_cap_yi": None if r.get("circ_yi") is None else float(r["circ_yi"]),
                    "seal_yi": None if seal_yi is None else round(seal_yi, 2),
                    # 一字板：开盘即封，首次封板时间必然是 09:25，不需要分钟线也能确定。
                    "first_seal": first_seal.get(r["symbol"]) or ("09:25" if r.get("is_one_word") else None),
                    "is_one_word": bool(r.get("is_one_word")),
                    "is_st": rules.is_st(r.get("name") or ""),
                    "plate": plate_map.get(r["symbol"]),
                    "plate_alt": alt_map.get(r["symbol"]),
                    "plate_kind": kind_map.get(r["symbol"]),
                }
            )
        rows.sort(key=lambda x: (-x["boards"], x.get("first_seal") or "99:99", x["symbol"]))
        return rows

    def _daily_aggregates(self, window: pl.DataFrame) -> list[dict[str, Any]]:
        agg = window.group_by("date").agg(
            pl.col("is_limit_up").fill_null(False).sum().alias("limit_up"),
            pl.col("is_broken").fill_null(False).sum().alias("broken"),
            pl.col("is_limit_down").fill_null(False).sum().alias("limit_down"),
            pl.when(pl.col("is_limit_up").fill_null(False))
            .then(pl.col("lu_streak"))
            .otherwise(0)
            .max()
            .alias("max_boards"),
            (pl.col("is_limit_up").fill_null(False) & (pl.col("lu_streak") == 1)).sum().alias("first_board"),
            (pl.col("is_limit_up").fill_null(False) & (pl.col("lu_streak") >= 2)).sum().alias("ge2_count"),
            (pl.col("is_limit_up").fill_null(False) & (pl.col("lu_streak") >= 3)).sum().alias("ge3_count"),
            (pl.col("is_limit_up").fill_null(False) & (pl.col("lu_streak") >= 5)).sum().alias("ge5_count"),
            (pl.col("change_pct_calc") > 0).fill_null(False).sum().alias("up_count"),
            (pl.col("change_pct_calc") < 0).fill_null(False).sum().alias("down_count"),
        ).sort("date")

        rows = agg.to_dicts()
        out: list[dict[str, Any]] = []
        for i, row in enumerate(rows):
            lu = int(row["limit_up"] or 0)
            broken = int(row["broken"] or 0)
            denom = lu + broken
            prev_lu = int(rows[i - 1]["limit_up"] or 0) if i > 0 else 0
            out.append(
                {
                    "date": row["date"],
                    "limit_up": lu,
                    "broken": broken,
                    "limit_down": int(row["limit_down"] or 0),
                    "max_boards": int(row["max_boards"] or 0),
                    "first_board": int(row["first_board"] or 0),
                    "ge2_count": int(row["ge2_count"] or 0),
                    "ge3_count": int(row["ge3_count"] or 0),
                    "ge5_count": int(row["ge5_count"] or 0),
                    "up_count": int(row["up_count"] or 0),
                    "down_count": int(row["down_count"] or 0),
                    "seal_rate": (lu / denom) if denom else None,
                    "promo_rate": (int(row["ge2_count"] or 0) / prev_lu) if prev_lu else None,
                }
            )
        return out

    def _emotion_series(self, daily: list[dict[str, Any]]) -> dict[str, Any]:
        series: list[dict[str, Any]] = []
        prev_metrics: dict[str, Any] | None = None
        prev_entry: dict[str, Any] | None = None
        for row in daily:
            metrics = rules.emotion_metrics(row, prev_metrics)
            emo = rules.emotion_score(metrics)
            stage = rules.emotion_stage(
                emo["score"],
                prev_score=prev_entry["score"] if prev_entry else None,
                max_boards=metrics["max_boards"],
                prev_max_boards=prev_entry["max_boards"] if prev_entry else None,
                limit_down=metrics["limit_down"],
            )
            entry = {
                "date": row["date"].isoformat() if hasattr(row["date"], "isoformat") else str(row["date"]),
                "score": emo["score"],
                "stage": stage,
                "max_boards": metrics["max_boards"],
                "limit_up": metrics["limit_up"],
                "limit_down": metrics["limit_down"],
                "dims": emo["dims"],
            }
            series.append(entry)
            prev_metrics = metrics
            prev_entry = entry
        if not series:
            raise ValueError("情绪序列为空")
        today = series[-1]
        prev = series[-2] if len(series) > 1 else None
        broken_rate = None
        seal_rate = daily[-1].get("seal_rate")
        if seal_rate is not None:
            broken_rate = round((1.0 - float(seal_rate)) * 100.0, 1)
        return {
            "score": today["score"],
            "stage": today["stage"],
            "prev_stage": prev["stage"] if prev else None,
            "dims": today["dims"],
            "metrics": {
                "limit_up": today["limit_up"],
                "limit_down": today["limit_down"],
                "max_boards": today["max_boards"],
            },
            "broken_rate": broken_rate,
            "promo_rate": daily[-1].get("promo_rate"),
            "fade": rules.fade_signal(daily),
            "series": series,
        }

    def _phase(self, daily: list[dict[str, Any]], as_of: date) -> dict[str, Any]:
        from app.services import market_phase, regime_builder

        phase = None
        state = None
        regime_score = None
        source = "computed"
        try:
            hist = regime_builder.load_regime_history(self.repo.store.data_dir)
        except Exception as e:  # noqa: BLE001
            logger.warning("龙头战法: regime 历史读取失败: %s", e)
            hist = None
        if hist is not None and not hist.is_empty() and "date" in hist.columns:
            dtype = hist.schema.get("date")
            key = as_of if dtype in (pl.Date, pl.Datetime) else as_of.isoformat()
            hit = hist.filter(pl.col("date") == key)
            if not hit.is_empty():
                row = hit.to_dicts()[0]
                phase = row.get("phase")
                state = row.get("state")
                regime_score = row.get("score")
                source = "regime"

        if phase is None:
            frame = pl.DataFrame(
                [
                    {
                        "date": row["date"],
                        "max_consecutive": row["max_boards"],
                        "first_board": row["first_board"],
                        "ge2_count": row["ge2_count"],
                        "promo_rate": row["promo_rate"],
                        "seal_rate": row["seal_rate"],
                    }
                    for row in daily
                ]
            )
            try:
                labeled = market_phase.classify_phase_series(frame)
                phase = labeled["phase"][-1]
            except Exception as e:  # noqa: BLE001
                logger.warning("龙头战法: 阶段判定失败: %s", e)
                phase = None

        return {
            "phase": phase,
            "phase_label": market_phase.PHASE_LABELS.get(phase or "", "—"),
            "state": state,
            "regime_score": regime_score,
            "source": source,
        }

    INDEX_SYMBOLS = ("000001.SH", "399001.SZ", "399006.SZ")

    def _index_series(self, daily: list[dict[str, Any]]) -> dict[str, float]:
        """三大指数逐日平均涨跌幅（%），用于周期矩阵的"指数情绪"行。

        指数日线走 `KlineRepository.get_index_daily`（独立指数库，不混用个股），
        只取 close 做涨跌幅；缺某天的指数数据时该天不出现在结果里（页面显示"—"）。
        """
        if not daily:
            return {}
        first = daily[0]["date"]
        last = daily[-1]["date"]
        first_day = first if isinstance(first, date) else date.fromisoformat(str(first))
        last_day = last if isinstance(last, date) else date.fromisoformat(str(last))
        warmup = first_day - timedelta(days=12)
        per_symbol: dict[str, dict[str, float]] = {}
        for symbol in self.INDEX_SYMBOLS:
            try:
                bars = self.repo.get_index_daily(symbol, warmup, last_day, columns=["date", "close"])
            except Exception as e:  # noqa: BLE001
                logger.debug("龙头战法: 指数 %s 日线读取失败: %s", symbol, e)
                continue
            if bars.is_empty() or "close" not in bars.columns:
                continue
            bars = bars.sort("date").with_columns(
                (pl.col("close").cast(pl.Float64) / pl.col("close").cast(pl.Float64).shift(1) - 1)
                .mul(100)
                .alias("pct")
            )
            for row in bars.to_dicts():
                pct = row.get("pct")
                if pct is None:
                    continue
                day = row["date"]
                key = day.isoformat() if hasattr(day, "isoformat") else str(day)
                per_symbol.setdefault(key, {})[symbol] = float(pct)
        out: dict[str, float] = {}
        for key, values in per_symbol.items():
            if values:
                out[key] = sum(values.values()) / len(values)
        return out

    def _cycle_matrix(
        self,
        window: pl.DataFrame,
        daily: list[dict[str, Any]],
        emotion: dict[str, Any],
        *,
        max_days: int = 30,
    ) -> list[dict[str, Any]]:
        """情绪周期矩阵：交易日 × 板高天梯，并回答"断板当天谁来接力"。

        每列（= 一个交易日）给出：指数情绪、阶段/节点、明日预判、涨停/跌停/炸板
        家数、封板率、晋级率、最高板与高度股、该日各板高的个股（≥2 板给名字，
        首板只给家数）、主概念，以及**次日的高度股**（`relay`），它是"断板后
        接力者"的事后答案。
        """
        if window.is_empty() or not daily:
            return []
        from app.services import market_phase, regime_builder

        # partition_dates() 返回"由近到远"，但矩阵的语义是横轴=时间正序：
        # 接力回填要看次日、"-max_days:" 也要取最近 N 天，所以这里先按日期升序。
        daily = sorted(daily, key=lambda r: str(r["date"]))
        index_pct = self._index_series(daily)

        # 逐日阶段序列（用于周期节点），与概览用同一套阈值。
        phases: dict[str, str] = {}
        frame = pl.DataFrame(
            [
                {
                    "date": row["date"],
                    "max_consecutive": row["max_boards"],
                    "first_board": row["first_board"],
                    "ge2_count": row["ge2_count"],
                    "promo_rate": row["promo_rate"],
                    "seal_rate": row["seal_rate"],
                }
                for row in daily
            ]
        )
        try:
            labeled = market_phase.classify_phase_series(frame)
            for i, d in enumerate(labeled["date"].to_list()):
                key = d.isoformat() if hasattr(d, "isoformat") else str(d)
                phases[key] = labeled["phase"][i]
        except Exception as e:  # noqa: BLE001
            logger.warning("龙头战法: 周期矩阵阶段序列计算失败: %s", e)
        # regime 里有落盘阶段的日期优先用落盘值（与 /api/regime 保持一致）。
        try:
            hist = regime_builder.load_regime_history(self.repo.store.data_dir)
            if hist is not None and not hist.is_empty() and "phase" in hist.columns:
                dates = [str(row["date"]) for row in daily]
                sub = hist.filter(pl.col("date").cast(pl.Utf8).is_in(dates))
                for row in sub.select("date", "phase").to_dicts():
                    if row["phase"]:
                        phases[str(row["date"])] = row["phase"]
        except Exception as e:  # noqa: BLE001
            logger.debug("龙头战法: regime 阶段序列读取失败: %s", e)

        # 逐日逐板高的个股名单（≥2 板才给名字，首板只给家数，否则 payload 太大）。
        by_day_board: dict[str, dict[int, list[dict[str, Any]]]] = {}
        one_word_by_day: dict[str, int] = {}
        limit = window.filter(pl.col("is_limit_up").fill_null(False))
        if not limit.is_empty():
            for row in limit.select("date", "lu_streak", "name", "is_one_word", "symbol").to_dicts():
                key = row["date"].isoformat() if hasattr(row["date"], "isoformat") else str(row["date"])
                boards = int(row["lu_streak"] or 0)
                bucket = by_day_board.setdefault(key, {})
                if row.get("is_one_word"):
                    one_word_by_day[key] = one_word_by_day.get(key, 0) + 1
                if boards >= 2:
                    items = bucket.setdefault(boards, [])
                    if len(items) < 12 and not rules.is_st(row.get("name") or ""):
                        items.append({"name": row.get("name") or "", "one_word": bool(row.get("is_one_word"))})

        # 逐日主概念（涨停家数最多的板块）。
        main_plate: dict[str, str] = {}
        if "plate" in window.columns and not limit.is_empty():
            cnt = (
                limit.filter(pl.col("plate").is_not_null())
                .group_by("date", "plate")
                .agg(pl.len().alias("n"))
                .sort(["date", "n"], descending=[False, True])
            )
            for row in cnt.to_dicts():
                key = row["date"].isoformat() if hasattr(row["date"], "isoformat") else str(row["date"])
                main_plate.setdefault(key, row["plate"])

        stage_by_day = {e["date"]: e["stage"] for e in emotion.get("series", [])}
        score_by_day = {e["date"]: e["score"] for e in emotion.get("series", [])}

        days: list[dict[str, Any]] = []
        prev_max = 0
        prev_row: dict[str, Any] | None = None
        for row in daily[-max_days:]:
            key = row["date"].isoformat() if hasattr(row["date"], "isoformat") else str(row["date"])
            boards = by_day_board.get(key, {})
            core = None
            for b in sorted(boards, reverse=True):
                if boards[b]:
                    core = {"name": boards[b][0]["name"], "boards": b}
                    break
            if core is None and row["max_boards"] >= 1:
                # 全场最高只有 1 板时，高度股就是首板里的一只（无名字可给则不写）。
                core = None
            stage = stage_by_day.get(key)
            node = rules.phase_to_node(
                phases.get(key),
                stage=stage,
                max_boards=int(row["max_boards"] or 0),
                prev_max_boards=prev_max,
                limit_down=int(row["limit_down"] or 0),
                broken_rate=None
                if row.get("seal_rate") is None
                else round((1.0 - float(row["seal_rate"])) * 100.0, 1),
            )
            days.append(
                {
                    "date": key,
                    "stage": stage,
                    "emotion_score": score_by_day.get(key),
                    "emotion_pct": None
                    if score_by_day.get(key) is None
                    else round(float(score_by_day[key]) / 4.0 * 100.0, 0),
                    "phase": phases.get(key),
                    "node": node["node"],
                    "index_pct": None if index_pct.get(key) is None else round(index_pct[key], 2),
                    "index_state": rules.index_state(index_pct.get(key)),
                    "forecast": rules.forecast_stage(
                        stage,
                        rules.forecast_signals(
                            limit_up=int(row["limit_up"] or 0),
                            limit_down=int(row["limit_down"] or 0),
                            seal_rate=row.get("seal_rate"),
                            prev_limit_up=prev_row.get("limit_up") if prev_row else None,
                            prev_limit_down=prev_row.get("limit_down") if prev_row else None,
                            prev_seal_rate=prev_row.get("seal_rate") if prev_row else None,
                        ),
                    ),
                    "limit_up": int(row["limit_up"] or 0),
                    "limit_down": int(row["limit_down"] or 0),
                    "broken": int(row["broken"] or 0),
                    "seal_rate": None if row.get("seal_rate") is None else round(float(row["seal_rate"]) * 100.0, 1),
                    "promo_rate": None if row.get("promo_rate") is None else round(float(row["promo_rate"]) * 100.0, 1),
                    "max_boards": int(row["max_boards"] or 0),
                    "first_board": int(row["first_board"] or 0),
                    "ge2": int(row["ge2_count"] or 0),
                    "ge3": int(row["ge3_count"] or 0),
                    "one_word": one_word_by_day.get(key, 0),
                    "core": core,
                    "main_plate": main_plate.get(key),
                    "ladder": {str(b): boards[b] for b in sorted(boards, reverse=True)},
                    "relay": None,  # 次日高度股 = 断板后的接力者，下面回填
                    "core_changed": False,
                }
            )
            prev_max = int(row["max_boards"] or 0)
            prev_row = row

        for i in range(len(days) - 1):
            cur, nxt = days[i], days[i + 1]
            nxt_core = nxt.get("core")
            cur["relay"] = (
                {"name": nxt_core["name"], "boards": nxt_core["boards"]} if nxt_core else None
            )
            cur["core_changed"] = bool(
                cur.get("core") and nxt_core and cur["core"]["name"] != nxt_core["name"]
            )
        # 页面按"最新交易日排在最前"展示（用户看的是今天该不该换棒，历史是佐证），
        # 但接力回填必须按时间正序做，所以只在返回时倒序。
        return list(reversed(days))

    # ------------------------------------------------------------------ 决断存档与回看
    def _plan_dir(self) -> Path:
        return Path(self.repo.store.data_dir) / "custom" / "longtou" / "plan"

    def _archive_plan(
        self,
        target: date,
        entries: list[dict[str, Any]],
        source: str,
        frozen_at: str,
        auction_time: str | None,
        pool_date: str | None = None,
    ) -> None:
        """把 9:25 的决断落盘，供次日回填验证（写失败不影响主流程）。"""
        try:
            path = self._plan_dir()
            path.mkdir(parents=True, exist_ok=True)
            payload = {
                "date": target.isoformat(),
                "saved_at": frozen_at,
                "frozen_at": frozen_at,
                "auction_time": auction_time,
                "pool_date": pool_date,
                "source": source,
                "entries": [
                    {
                        "symbol": e["symbol"],
                        "name": e["name"],
                        "plate": e.get("plate"),
                        "boards": e.get("boards"),
                        "band": e.get("band"),
                        "scenario": e.get("scenario"),
                        "gap_pct": e.get("gap_pct"),
                        "tier": (e.get("decision") or {}).get("tier"),
                        "score": (e.get("decision") or {}).get("score"),
                        "action": e.get("action"),
                        "size": e.get("size"),
                    }
                    for e in entries
                ],
            }
            (path / f"{target.isoformat()}.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except Exception as exc:  # noqa: BLE001 - 存档失败不能影响看盘
            logger.warning("plan archive failed: %s", exc)

    def plan_review(self, days: int = 20) -> dict[str, Any]:
        """回看：把历次存档的决断和当日实际结果对齐，算命中率。"""
        days = max(1, min(120, int(days)))
        folder = self._plan_dir()
        files = sorted(folder.glob("*.json"), reverse=True)[:days] if folder.exists() else []
        if not files:
            return {
                "days": days,
                "archived": 0,
                "rows": [],
                "stats": plan_rules.review_stats([]),
                "note": "还没有存档：9:25 竞价出结论后才会存一份",
            }
        wanted: list[date] = []
        for f in files:
            try:
                wanted.append(date.fromisoformat(f.stem))
            except ValueError:
                continue
        latest = max(wanted)
        window = self._load_window_with_tail(
            latest, self.partition_dates(latest, limit=len(wanted) + 2)
        ).filter(pl.col("date").is_in(wanted))
        perf = {(r["date"], r["symbol"]): r for r in window.iter_rows(named=True)}

        rows: list[dict[str, Any]] = []
        for f in files:
            try:
                payload = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            day = payload.get("date")
            try:
                day_date = date.fromisoformat(str(day))
            except ValueError:
                continue
            for e in payload.get("entries") or []:
                info = perf.get((day_date, e.get("symbol"))) or {}
                rows.append(
                    {
                        "date": day,
                        "symbol": e.get("symbol"),
                        "name": e.get("name"),
                        "plate": e.get("plate"),
                        "boards": e.get("boards"),
                        "band": e.get("band"),
                        "scenario": e.get("scenario"),
                        "gap_pct": e.get("gap_pct"),
                        "tier": e.get("tier"),
                        "score": e.get("score"),
                        "action": e.get("action"),
                        "limit_up": bool(info.get("is_limit_up")),
                        "change_pct": info.get("change_pct_calc"),
                        "boards_after": int(info.get("lu_streak") or 0) if info else None,
                    }
                )
        rows.sort(key=lambda r: (r["date"], {"go": 0, "watch": 1, "no": 2}.get(r["tier"], 3), -(r["score"] or 0)))
        return {
            "days": days,
            "archived": len(files),
            "rows": rows,
            "stats": plan_rules.review_stats(rows),
            "note": None,
        }

    def _plan_entries(
        self,
        target: date,
        window: pl.DataFrame,
        dates: list[date],
        prev: date | None,
        labels: dict[str, dict[str, Any]],
        mainlines: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], str | None, str | None, str | None, str | None]:
        """把「昨日涨停池」按今日 9:25 竞价收敛成可执行的几只票。

        口径：池子、板数、板块强弱、龙头地位全部取 **T-1 收盘**口径，只有竞价
        量价来自今日 09:15–09:25。这样 9:25 打开页面看到的，就是 9:25 那一刻
        能知道的全部信息——不会拿当天收盘才知道的涨停票反推「我早就选中了」。
        当天结果只写进 outcome（事后回填），不参与任何打分。
        """
        if prev is None:
            return [], "没有上一交易日，构不成决断池", None, None, None

        wprev = window.filter(pl.col("date") <= prev)
        hot_prev = self._hot_boards(wprev, prev)
        labels_prev = hot_prev.get("labels") or labels
        delta_of = {r["plate"]: r.get("delta") for r in (hot_prev.get("rows") or [])}
        lu_prev = wprev.filter((pl.col("date") == prev) & pl.col("is_limit_up").fill_null(False))
        pool_prev = self._limit_pool(prev)

        pool: list[dict[str, Any]] = []
        for r in lu_prev.iter_rows(named=True):
            name = r.get("name") or ""
            if rules.is_st(name):
                continue
            boards = int(r.get("lu_streak") or 0)
            close = self._num(r.get("close"))
            if boards < 1 or not close:
                continue
            label = labels_prev.get(r["symbol"]) or {}
            plate = label.get("plate") or r.get("plate") or "其他"
            limit_pct = rules.limit_ratio(name, r["symbol"]) * 100.0
            band = plan_rules.band_of(boards)
            pool.append(
                {
                    "symbol": r["symbol"],
                    "name": name,
                    "plate": plate,
                    "plates": (label.get("plates") or [plate])[:2],
                    "boards": boards,
                    "band": band,
                    "band_label": plan_rules.BAND_LABEL[band],
                    "change_pct": r.get("change_pct_calc"),
                    "turnover": r.get("turnover_rate"),
                    "limit_price": round(close * (1 + limit_pct / 100.0), 2),
                    "prev_close": close,
                    "first_seal": (pool_prev.get(str(r["symbol"]).split(".")[0]) or {}).get("first_seal")
                    or rules.parse_hhmm(r.get("quote_ts")),
                    "prev_seal_yi": (pool_prev.get(str(r["symbol"]).split(".")[0]) or {}).get("seal_yi"),
                }
            )
        if not pool:
            return [], f"{prev} 没有可用的涨停票，决断池为空", None, None, None

        # 龙头地位取 T-1 口径：同板块里板数最高 → 封板最早 → 封单最大 的前两只。
        # 板数是硬门槛（1 板不能叫龙头，哪怕封单比谁都大），同高度才比封板时间/封单。
        leaders: dict[str, list[str]] = {}
        seal_king: dict[str, str] = {}
        for plate in {p["plate"] for p in pool}:
            members = sorted(
                (p for p in pool if p["plate"] == plate),
                key=lambda x: (
                    -x["boards"],
                    x["first_seal"] or "99:99",
                    -(x.get("prev_seal_yi") or 0.0),
                    x["symbol"],
                ),
            )
            leaders[plate] = [m["symbol"] for m in members[:2]]
            with_seal = [m for m in members if m.get("prev_seal_yi")]
            if with_seal:
                seal_king[plate] = max(with_seal, key=lambda x: x["prev_seal_yi"])["symbol"]
        leader_of = {sym: ("龙一" if idx == 0 else "龙二") for syms in leaders.values() for idx, sym in enumerate(syms)}

        prev_days = [d for d in dates if d < target][:5]
        vol5 = wprev.filter(pl.col("date").is_in(prev_days)).group_by("symbol").agg(
            pl.col("volume").sum().alias("vol5")
        )
        prev_amt = wprev.filter(pl.col("date") == prev).select(
            pl.col("symbol"), pl.col("amount").alias("prev_amount")
        )

        feats = self._auction_features(target)
        lhf_rows: dict[str, dict[str, Any]] = {}
        try:
            payload = self._lhf_payload(target, live=target >= self.resolve_as_of(None))
            if payload:
                for row in payload.get("rows") or []:
                    code = str(row.get("stock_code") or "")
                    if not code:
                        continue
                    value = row.get("09:25_chg")
                    if value is None:
                        value = row.get("chg")
                    lhf_rows[code] = {"gap": self._num(value), "price": self._num(row.get("price"))}
        except Exception:  # noqa: BLE001 - 上游异常只降级为"无竞价"
            lhf_rows = {}

        if not feats and not lhf_rows:
            return [], "还没有 9:25 竞价数据（竞价 09:15-09:25 采集，开盘后即可用）", None, None, None

        source = "sample" if feats else ("lhf" if lhf_rows else "tencent")
        vmap = {r["symbol"]: r["vol5"] for r in vol5.iter_rows(named=True)} if not vol5.is_empty() else {}
        amap = {r["symbol"]: r["prev_amount"] for r in prev_amt.iter_rows(named=True)} if not prev_amt.is_empty() else {}
        fmap_prev = {r["symbol"]: r for r in wprev.filter(pl.col("date") == prev).iter_rows(named=True)}
        fmap_today = {r["symbol"]: r for r in window.filter(pl.col("date") == target).iter_rows(named=True)}
        # 本地采样没落盘时，用腾讯分钟线第一根（=集合竞价）补量/额，否则资金检查只能"未取到"。
        tx_feats: dict[str, dict[str, Any]] = {}
        need_tx = [
            {
                "symbol": p["symbol"],
                "amount": (fmap_prev.get(p["symbol"]) or {}).get("amount"),
                "raw_close": p["prev_close"],
            }
            for p in pool
            if not (feats.get(p["symbol"]) or {}).get("matched_hand")
        ]
        if need_tx:
            try:
                tx_feats = self._tencent_feats(need_tx)
            except Exception as exc:  # noqa: BLE001 - 兜底失败就按"未取到"处理
                logger.warning("龙头战法: 竞价兜底失败 %s", exc)
                tx_feats = {}


        entries: list[dict[str, Any]] = []
        for row in pool:
            sym = row["symbol"]
            feat = feats.get(sym) or {}
            code6 = sym.split(".")[0]
            lhf = lhf_rows.get(code6) or {}
            gap_pct = None
            if feat.get("auc_gap") is not None:
                gap_pct = self._num(feat["auc_gap"])
                if gap_pct is not None and abs(gap_pct) < 1.5:  # 采样里是比例，统一成百分数
                    gap_pct *= 100.0
            if gap_pct is None:
                gap_pct = lhf.get("gap")
            tx = tx_feats.get(sym) or {}
            matched = self._num(feat.get("matched_hand")) or self._num(tx.get("matched_hand"))
            auc_amount = self._num(feat.get("auc_amount")) or self._num(tx.get("auc_amount"))
            if gap_pct is None and tx.get("auc_price") and row.get("prev_close"):
                gap_pct = (float(tx["auc_price"]) / float(row["prev_close"]) - 1.0) * 100.0
            float_shares = self._num((fmap_prev.get(sym) or {}).get("float_shares"))
            boards = int(row["boards"])
            limit_pct = rules.limit_ratio(row["name"], sym) * 100.0
            scenario = plan_rules.scenario_of(gap_pct=gap_pct, limit_pct=limit_pct) if gap_pct is not None else None
            vol_ratio48 = None
            if matched is not None and vmap.get(sym):
                vol_ratio48 = round(matched * 48.0 / float(vmap[sym]), 2)
            amt_ratio_pct = None
            if auc_amount is not None and amap.get(sym):
                amt_ratio_pct = round(auc_amount / float(amap[sym]) * 100.0, 2)
            open_turnover = None
            if matched is not None and float_shares:
                open_turnover = round(matched * 100.0 / float_shares * 100.0, 2)

            action_row = (
                plan_rules.plan_row(boards=boards, gap_pct=gap_pct, limit_pct=limit_pct)
                if scenario
                else None
            )
            prev_pool = pool_prev.get(str(sym).split(".")[0]) or {}
            decide_in: dict[str, Any] = {
                "band": row["band"],
                "scenario": scenario,
                "gap_pct": gap_pct,
                "vol_ratio48": vol_ratio48,
                "amt_ratio_pct": amt_ratio_pct,
                "plate_delta": delta_of.get(row["plate"]),
                "is_leader": sym in leader_of,
                "boards": boards,
                "prev_first_seal": prev_pool.get("first_seal"),
                "prev_break_count": prev_pool.get("break_count"),
                "turnover_pct": self._num(row.get("turnover")),
                "peer_delta": None,
            }
            decision = plan_rules.decide(**decide_in)
            action = (action_row or {}).get("action") or "待竞价"
            size = (action_row or {}).get("size") or "0"
            today = fmap_today.get(sym) or {}
            entries.append(
                {
                    **row,
                    "role": leader_of.get(sym),
                    "gap_pct": round(gap_pct, 2) if gap_pct is not None else None,
                    "prev_seal_yi": round(row["prev_seal_yi"], 2) if row.get("prev_seal_yi") else None,
                    "is_seal_king": seal_king.get(row["plate"]) == sym,
                    "scenario": scenario,
                    "scenario_label": plan_rules.SCENARIO_LABEL.get(scenario) if scenario else None,
                    "action": action,
                    "size": size,
                    "decision": decision,
                    "_decide": decide_in,
                    "auction": {
                        "vol_ratio48": vol_ratio48,
                        "amt_ratio_pct": amt_ratio_pct,
                        "open_turnover_pct": open_turnover,
                        "auc_amount_yi": round(auc_amount / 1e8, 2) if auc_amount else None,
                    },
                    "branches": plan_rules.branches(
                        band=row["band"],
                        action=action,
                        size=size,
                        limit_price=row.get("limit_price"),
                        prev_close=row.get("prev_close"),
                    ),
                    # 事后回填：只用于对照，不参与上面的任何判断
                    "boards_now": int(today.get("lu_streak") or 0) if today else None,
                    "outcome": {
                        "change_pct": today.get("change_pct_calc"),
                        "limit_up": bool(today.get("is_limit_up")),
                    }
                    if today
                    else None,
                }
            )

        # 同板块竞价强度（9:25 就能算）：与同板块其它昨涨停票的竞价涨幅中位数比
        gaps_by_plate: dict[str, list[float]] = {}
        for e in entries:
            if e.get("gap_pct") is not None:
                gaps_by_plate.setdefault(e["plate"], []).append(float(e["gap_pct"]))
        med = {
            plate: sorted(vals)[len(vals) // 2]
            for plate, vals in gaps_by_plate.items()
            if len(vals) >= 2
        }
        for e in entries:
            d_in = e.pop("_decide", None)
            if not d_in:
                continue
            gap_now = e.get("gap_pct")
            if gap_now is not None and e["plate"] in med:
                d_in["peer_delta"] = float(gap_now) - med[e["plate"]]
            e["peer_gap"] = round(d_in["peer_delta"], 2) if d_in["peer_delta"] is not None else None
            e["decision"] = plan_rules.decide(**d_in)

        order = {"go": 0, "watch": 1, "no": 2}
        entries.sort(key=lambda e: (order.get(e["decision"]["tier"], 3), -e["decision"]["score"], -e["boards"]))
        ready = any(e["gap_pct"] is not None for e in entries)
        note = None if ready else "竞价数据缺失，等 9:25 后再看这一栏"
        auction_time = None
        if feats:
            times = [str((feats.get(e["symbol"]) or {}).get("last_time") or "") for e in entries]
            times = [t for t in times if t]
            auction_time = max(times) if times else "09:25"
        elif lhf_rows:
            auction_time = "09:25"
        return entries[:200], note, (source if ready else None), auction_time, prev.isoformat()

    # ------------------------------------------------ 热点板块（题材口径，仿开盘啦）
    # 同花顺概念表里每只票有几十个概念，其中"融资融券/沪股通/国企改革"这类宽泛标签
    # 会把抱团榜刷成噪音，所以先按名字剔除，再要求成员数在合理区间。
    _BROAD_BOARD_KEYS = (
        "融资融券",
        "沪股通",
        "深股通",
        "国企改革",
        "央企",
        "专精特新",
        "一带一路",
        "摘帽",
        "破净",
        "高股息",
        "参股",
        "预盈预增",
        "业绩",
        "独角兽",
        "证金",
        "养老金",
        "MSCI",
        "富时",
        "标准普尔",
        "转融券",
        "股权转让",
        "振兴",
        "一体化",
        "自贸区",
        "特区",
    )

    def _board_membership(self) -> pl.DataFrame | None:
        """同花顺概念归属（symbol, board 长表），进程内缓存 1 小时。"""
        cached = getattr(self, "_board_cache", None)
        if cached and time.time() - cached[0] < 3600.0:
            return cached[1]
        mem: pl.DataFrame | None
        try:
            from app.strategy import market_data

            mem = market_data.get_board_membership("concept")
        except Exception as exc:  # noqa: BLE001 - 上游缺表时退回单标签
            logger.warning("board membership unavailable: %s", exc)
            mem = None
        self._board_cache = (time.time(), mem)
        return mem

    def _kpl_labels(self, target: date) -> dict[str, dict[str, Any]]:
        """开盘啦板块标签：{symbol: {plate, plates}}；拿不到本机代理时返回空字典。

        同一交易日缓存 5 分钟（开盘啦榜单盘中会变，但标签基本稳定）。
        """
        key = target.isoformat()
        cached = self._kpl_labels_cache
        if cached and cached[0] == key and (time.monotonic() - cached[1]) < 300.0:
            return cached[2]
        labels: dict[str, dict[str, Any]] = {}
        try:
            data = kpl.board_rows(self._kpl_client(), top=40, detail_limit=16)
        except Exception as exc:  # noqa: BLE001 - 代理不可用时静默回退
            logger.warning("kpl labels unavailable: %s", exc)
        else:
            labels = dict(data.get("labels") or {})
        self._kpl_labels_cache = (key, time.monotonic(), labels)
        return labels

    @staticmethod
    def _relabel_window(df: pl.DataFrame, labels: dict[str, dict[str, Any]]) -> pl.DataFrame:
        """把 window 的 plate 列换成开盘啦标签（周期矩阵的主概念用它）。"""
        if df.is_empty() or "symbol" not in df.columns:
            return df
        mapped = pl.DataFrame(
            {
                "symbol": list(labels.keys()),
                "plate_kpl": [v.get("plate") for v in labels.values()],
            }
        )
        out = df.join(mapped, on="symbol", how="left")
        if "plate" in out.columns:
            out = out.with_columns(
                pl.coalesce([pl.col("plate_kpl"), pl.col("plate")]).alias("plate")
            ).drop("plate_kpl")
        return out

    @staticmethod
    def _apply_plate_labels(
        rows: list[dict[str, Any]], labels: dict[str, dict[str, Any]]
    ) -> None:
        """用开盘啦标签覆盖 board_link 的单标签，并带上全部题材列表。"""
        for row in rows:
            lab = labels.get(row.get("symbol") or "")
            if not lab:
                continue
            row["plate"] = lab.get("plate") or row.get("plate")
            row["plates"] = list(lab.get("plates") or [])
            row["plate_source"] = "kpl"

    def _kpl_client(self) -> Any:
        client = getattr(self, "_kpl", None)
        if client is None:
            from app.custom.longtou import kpl

            client = kpl.KplClient(ttl=300.0)
            self._kpl = client
        return client

    def _kpl_boards(self, window: pl.DataFrame, target: date) -> dict[str, Any] | None:
        """开盘啦板块榜（化工/数字经济/芯片…）。拿不到就返回 None，由调用方回退同花顺概念。"""
        try:
            from app.custom.longtou import kpl

            data = kpl.board_rows(self._kpl_client(), top=40, detail_limit=16)
        except Exception as exc:  # noqa: BLE001 - 开盘啦接口异常不影响主流程
            logger.info("kpl boards unavailable: %s", exc)
            return None
        if not data or not data.get("rows"):
            return None
        today = window.filter(pl.col("date") == target)
        amt = {r["symbol"]: float(r.get("amount") or 0.0) for r in today.iter_rows(named=True)}
        boards_of = {
            r["symbol"]: int(r.get("lu_streak") or 0) for r in today.iter_rows(named=True)
        }
        market_amt = sum(amt.values()) or 1.0
        rows: list[dict[str, Any]] = []
        max_strength = max((r["strength"] for r in data["rows"]), default=1.0) or 1.0
        for r in data["rows"]:
            codes = set(r.get("codes") or ())
            if r["limit_up"] <= 0:
                continue
            share = sum(amt.get(sym, 0.0) for sym in codes) / market_amt * 100.0
            levels = len({boards_of[sym] for sym in codes if boards_of.get(sym)})
            rows.append(
                {
                    "plate": r["plate"],
                    "alias": [],
                    "members": int(r.get("members") or len(codes)),
                    "limit_up": int(r["limit_up"]),
                    "max_boards": int(r["max_boards"]),
                    "n2": int(r["n2"]),
                    "levels": levels,
                    "amount_share": round(share, 2),
                    "top3_share": 0.0,
                    "delta": 0,
                    "strength": round(r["strength"], 1),
                    "chg": r["chg"],
                    "mainflow_yi": r["mainflow_yi"],
                    "score": round(r["strength"] / max_strength * 100.0, 1),
                    "leaders": r["leaders"],
                    "codes": codes,
                }
            )
        if not rows:
            return None
        rows.sort(key=lambda r: (-r["limit_up"], -r["strength"]))
        return {"rows": rows, "labels": data["labels"], "source": "kpl"}

    def _hot_boards(self, window: pl.DataFrame, target: date) -> dict[str, Any]:
        """按「今日涨停家数」排题材热度（仿开盘啦板块榜），并给每只票挑最热的板块做标签。"""
        kpl_hot = self._kpl_boards(window, target)
        if kpl_hot is not None:
            return kpl_hot

        dates = [
            d for d in window["date"].unique().sort().to_list() if d <= target
        ]
        today = window.filter(pl.col("date") == target)
        prev = window.filter(pl.col("date") == dates[-2]) if len(dates) >= 2 else today.head(0)
        today_rows = list(today.iter_rows(named=True))
        prev_rows = list(prev.iter_rows(named=True))
        market_amt = sum(float(r.get("amount") or 0.0) for r in today_rows) or 1.0

        mem = self._board_membership()
        if mem is None or mem.is_empty():
            return {"rows": [], "labels": {}, "source": "none"}

        board_members: dict[str, set[str]] = {}
        sym_boards: dict[str, list[str]] = {}
        for r in mem.iter_rows(named=True):
            board = str(r.get("board") or "").strip()
            sym = str(r.get("symbol") or "").strip()
            if not board or not sym:
                continue
            board_members.setdefault(board, set()).add(sym)
            sym_boards.setdefault(sym, []).append(board)

        def _broad(board: str) -> bool:
            return any(k in board for k in self._BROAD_BOARD_KEYS)

        amt: dict[str, float] = {}
        lu_cnt: dict[str, int] = {}
        lu_names: dict[str, list[str]] = {}
        lu_codes: dict[str, set[str]] = {}
        lu_lv: dict[str, int] = {}
        lu_amt: dict[str, list[float]] = {}
        lu_mb: dict[str, int] = {}
        lu_n2: dict[str, int] = {}
        lu_prev: dict[str, int] = {}
        for r in today_rows:
            sym = r["symbol"]
            a = float(r.get("amount") or 0.0)
            hit = bool(r.get("is_limit_up"))
            name = r.get("name") or ""
            boards_n = int(r.get("lu_streak") or 0)
            for board in sym_boards.get(sym, ()):  # 一只票打进它所有概念
                if _broad(board):
                    continue
                amt[board] = amt.get(board, 0.0) + a
                if hit and not rules.is_st(name):
                    lu_cnt[board] = lu_cnt.get(board, 0) + 1
                    lu_names.setdefault(board, []).append(name)
                    lu_codes.setdefault(board, set()).add(sym)
                    lu_lv.setdefault(board, 0)
                    lu_lv[board] = max(lu_lv[board], boards_n)
                    lu_amt.setdefault(board, []).append(float(r.get("amount") or 0.0))
                    lu_mb[board] = max(lu_mb.get(board, 0), boards_n)
                    if boards_n >= 2:
                        lu_n2[board] = lu_n2.get(board, 0) + 1
        for r in prev_rows:
            if not r.get("is_limit_up") or rules.is_st(r.get("name") or ""):
                continue
            for board in sym_boards.get(r["symbol"], ()):
                if _broad(board):
                    continue
                lu_prev[board] = lu_prev.get(board, 0) + 1

        rows: list[dict[str, Any]] = []
        for board, members_n in ((b, len(m)) for b, m in board_members.items()):
            if _broad(board) or members_n < 8 or members_n > 400:
                continue
            lu = lu_cnt.get(board, 0)
            if lu <= 0:
                continue
            board_amt = amt.get(board, 0.0)
            share = board_amt / market_amt * 100.0
            delta = lu - lu_prev.get(board, 0)
            rows.append(
                {
                    "plate": board,
                    "members": members_n,
                    "amount_yi": round(board_amt / 1e8, 2),
                    "amount_share": round(share, 2),
                    "limit_up": lu,
                    "max_boards": lu_mb.get(board, 0),
                    "n2": lu_n2.get(board, 0),
                    "levels": lu_lv.get(board, 0),
                    "top3_share": round(
                        sum(sorted(lu_amt.get(board, []), reverse=True)[:3]) / board_amt * 100.0, 1
                    )
                    if board_amt
                    else 0.0,
                    "delta": delta,
                    "names": lu_names.get(board, [])[:6],
                    "codes": lu_codes.get(board, set()),
                }
            )

        max_lu = max((r["limit_up"] for r in rows), default=1) or 1
        for r in rows:
            # 热度分：涨停家数 40 + 最高板 20 + 连板家数 20 + 成交占比 10 + 家数变化 10
            score = (
                0.40 * min(1.0, r["limit_up"] / max(6.0, max_lu))
                + 0.20 * min(1.0, r["max_boards"] / 5.0)
                + 0.20 * min(1.0, r["n2"] / 4.0)
                + 0.10 * min(1.0, r["amount_share"] / 12.0)
                + 0.10 * min(1.0, max(0.0, 0.5 + r["delta"] / 8.0))
            )
            r["score"] = round(score * 100.0, 1)
        rows.sort(key=lambda r: (-r["score"], -r["limit_up"], -r["max_boards"]))

        # 每只票的展示标签 = 它所属概念里今天最热的那个（同热度看家数）
        rank = {r["plate"]: idx for idx, r in enumerate(rows)}
        labels: dict[str, dict[str, Any]] = {}
        for r in today_rows:
            sym = r["symbol"]
            mine = [b for b in sym_boards.get(sym, ()) if b in rank]
            if not mine:
                continue
            mine.sort(key=lambda b: (rank[b], -lu_cnt.get(b, 0)))
            labels[sym] = {
                "plate": mine[0],
                "plates": mine[:2],
                "hot_rank": {b: rank[b] for b in mine[:3]},
            }
        return {"rows": rows, "labels": labels, "source": "ths-concept"}

    def plan(self, as_of: date | None = None) -> dict[str, Any]:
        """思考台：主线抱团 + 位置分档 × 竞价形态的次日剧本。

        数据全部来自本地日线 + 概念归属，不引入新的上游；没有竞价数据时
        剧本行给「待竞价」，不假装有结论。
        """
        target = self.resolve_as_of(as_of)
        dates = self.partition_dates(target, limit=12)
        window = self._load_window_with_tail(target, dates).filter(pl.col("date") <= target)
        plates = self._load_plates()
        if not plates.is_empty():
            window = window.join(
                plates.select(pl.col("symbol"), pl.col("board").alias("plate")).unique("symbol"),
                on="symbol",
                how="left",
            )
        else:
            window = window.with_columns(pl.lit(None, dtype=pl.Utf8).alias("plate"))

        today = window.filter(pl.col("date") == target)
        if today.is_empty():
            raise ValueError(f"没有 {target} 的日线分区")

        market_amt = float(today["amount"].sum() or 0.0)
        lu_today = today.filter(pl.col("is_limit_up").fill_null(False))

        # 题材热度榜（仿开盘啦：按涨停家数排，剔除宽泛标签），并给每只票挑最热概念做标签
        hot = self._hot_boards(window, target)
        hot_rows: list[dict[str, Any]] = hot["rows"]
        labels: dict[str, dict[str, Any]] = hot["labels"]
        if not hot_rows:
            raise ValueError(f"{target} 没有可用的板块数据")
        lu_records = list(lu_today.iter_rows(named=True))

        # 主线：题材热度前 6；优先 3 家以上涨停，弱市依次放宽到 2 家、全部
        for need in (3, 2, 1):
            strong = [r for r in hot_rows if r["limit_up"] >= need]
            if strong:
                break
        # 同题材聚类：网络安全 / 数据安全 / 信创 / 智慧政务 常常是同一批票，
        # 合并成一个「题材簇」，用最热的那条当簇名，其余进 alias，避免 6 个名额全被同一波票吃掉。
        if hot.get("source") == "kpl":
            # 开盘啦自己就是一套板块体系，不再做聚类，直接按涨停家数排
            clusters = [{"items": [r], "codes": set(r.get("codes") or ())} for r in strong]
        else:
            clusters = []
            for r in strong:
                codes = set(r.get("codes") or ())
                if not codes:
                    continue
                clusters.append({"items": [r], "codes": codes})
        # 反复合并：两个簇的涨停票重合度 ≥35% 就并成一个，直到不再变化
        merged = hot.get("source") != "kpl"
        while merged:
            merged = False
            for i in range(len(clusters)):
                for j in range(i + 1, len(clusters)):
                    a, b = clusters[i], clusters[j]
                    union = a["codes"] | b["codes"]
                    if union and len(a["codes"] & b["codes"]) / len(union) >= 0.35:
                        a["items"].extend(b["items"])
                        a["codes"] = union
                        clusters.pop(j)
                        merged = True
                        break
                if merged:
                    break
        clusters.sort(key=lambda c: (-len(c["codes"]), -c["items"][0]["score"]))
        strong = [
            {
                "plate": c["items"][0]["plate"],
                "alias": [x["plate"] for x in c["items"][1:8]],
                "codes": c["codes"],
                "limit_up": len(c["codes"]),
                "max_boards": max(x["max_boards"] for x in c["items"]),
                "n2": max(x["n2"] for x in c["items"]),
                "amount_share": round(sum(x["amount_share"] for x in c["items"][:3]), 2),
                "delta": max(x["delta"] for x in c["items"]),
                "score": round(max(x["score"] for x in c["items"]), 1),
                "members": c["items"][0]["members"],
                "strength": max((x.get("strength") or 0.0) for x in c["items"]),
                "chg": c["items"][0].get("chg"),
                "mainflow_yi": sum((x.get("mainflow_yi") or 0.0) for x in c["items"][:3]),
                # 兼容旧前端字段：不再算集中度/档位覆盖，这里给簇内最大值避免渲染报错
                "top3_share": max((x.get("top3_share") or 0.0) for x in c["items"]),
                "levels": max((x.get("levels") or 0) for x in c["items"]),
            }
            for c in clusters
        ]
        if hot.get("source") == "kpl":
            # 开盘啦口径：按它自己的热度（strength）排，和客户端行情板块榜一致
            strong.sort(key=lambda r: (-(r.get("strength") or 0.0), -r["limit_up"]))
        else:
            strong.sort(key=lambda r: (-r["limit_up"], -r["score"]))
        mainlines: list[dict[str, Any]] = []
        for r in strong[:10]:
            item = dict(r)
            codes = set(item.get("codes") or ())
            mine = [
                x
                for x in lu_records
                if not rules.is_st(x.get("name") or "")
                and (x["symbol"] in codes if codes else False)
            ]
            cands = mine
            cands.sort(
                key=lambda c: (
                    -int(c.get("lu_streak") or 0),
                    rules.parse_hhmm(c.get("quote_ts")) or "99:99",
                    c["symbol"],
                )
            )
            item["leaders"] = [
                {
                    "symbol": c["symbol"],
                    "name": c["name"],
                    "boards": int(c.get("lu_streak") or 0),
                    "role": ("龙一", "龙二", "跟风")[idx],
                }
                for idx, c in enumerate(cands[:3])
            ]
            item.pop("names", None)
            item.pop("codes", None)
            mainlines.append(item)

        # 剧本：主线内所有涨停票（去掉 ST）+ 所有 ≥3 板票，按板数降序
        main_plates = {m["plate"] for m in mainlines}
        script: list[dict[str, Any]] = []
        for r in lu_records:
            name = r.get("name") or ""
            if rules.is_st(name):
                continue
            label = labels.get(r["symbol"]) or {}
            plate = label.get("plate") or "其他"
            boards = int(r.get("lu_streak") or 0)
            if plate not in main_plates and boards < 3:
                continue
            limit_pct = rules.limit_ratio(name, r["symbol"]) * 100.0
            lp = r.get("lu_price")
            prev_close = r.get("lu_prev_close")
            band = plan_rules.band_of(boards)
            script.append(
                {
                    "symbol": r["symbol"],
                    "name": name,
                    "plate": plate,
                    "plates": (label.get("plates") or [plate])[:2],
                    "boards": boards,
                    "band": band,
                    "band_label": plan_rules.BAND_LABEL[band],
                    "change_pct": r.get("change_pct_calc"),
                    "turnover": r.get("turnover_rate"),
                    "limit_price": float(lp) if lp else None,
                    "prev_close": float(prev_close) if prev_close else None,
                    "scenarios": plan_rules.scenarios_for(
                        boards=boards,
                        limit_pct=limit_pct,
                        limit_price=float(lp) if lp else None,
                        prev_close=float(prev_close) if prev_close else None,
                    ),
                }
            )
        script.sort(key=lambda x: (-x["boards"], x["plate"], x["symbol"]))

        # ------------------------------------------------ 9:25 竞价收敛（决策层）
        # 竞价数据只在 09:15-09:25 存在：本地采样 → lhfupan 实盘 → 都没有就保持"待竞价"。
        prev_day = dates[dates.index(target) + 1] if len(dates) > dates.index(target) + 1 else None
        entries, auction_note, auction_source, auction_time, entries_pool_date = self._plan_entries(
            target, window, dates, prev_day, labels, mainlines
        )
        frozen_at = datetime.now().isoformat(timespec="seconds")
        if entries and auction_source:
            # 只归档"有竞价实测"的一天，避免把收盘数据当结论存档
            self._archive_plan(
                target, entries, auction_source, frozen_at, auction_time, entries_pool_date
            )

        # 事后质检：用当日涨停池核对 9:25 的判断（只回填，不改判断）
        pool_today = self._limit_pool(target)
        for e in entries:
            outcome = e.get("outcome")
            if not outcome:
                continue
            seal = pool_today.get(str(e["symbol"]).split(".")[0]) or {}
            outcome["pool_state"] = seal.get("state")
            outcome["first_seal"] = seal.get("first_seal")
            outcome["last_seal"] = seal.get("last_seal")
            outcome["break_count"] = seal.get("break_count")
        quality = self._plan_quality(entries)
        playbooks, recommended_playbook = self._plan_playbooks(today, lu_records, mainlines, script)

        return {
            "as_of": target.isoformat(),
            "prev_trade_date": dates[dates.index(target) + 1].isoformat() if len(dates) > dates.index(target) + 1 else None,
            "market_amount_yi": round(market_amt / 1e8, 2),
            "mainlines": mainlines,
            "script": script,
            "total_limit_up": len(lu_today),
            "mainline_source": hot.get("source") or "concept",
            "entries": entries,
            "auction_note": auction_note,
            "auction_source": auction_source,
            "auction_time": auction_time,
            "frozen_at": frozen_at,
            "entries_pool": "prev_limit_up",
            "entries_pool_date": entries_pool_date,
            "quality": quality,
            "playbooks": playbooks,
            "recommended_playbook": recommended_playbook,
            "thresholds": {
                "yizi_tol": plan_rules.YIZI_TOL,
                "gap_high": 5.0,
                "gap_low": -3.0,
                "bands": {"mid": 3, "high": 5},
            },
        }

    @staticmethod
    def _plan_playbooks(
        today: pl.DataFrame,
        lu_records: list[dict[str, Any]],
        mainlines: list[dict[str, Any]],
        script: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], str]:
        """次日思路：先选一条打法，再看这条打法下的票。

        剧本一屏几十只没人看得过来；这里按"今天该做哪种钱"给 4 条思路，
        每条背后都是涨停家数 / 最高板 / 炸板率这三个可观测的量。
        """
        lu = [r for r in lu_records if not rules.is_st(r.get("name") or "")]
        lu_count = len(lu)
        max_boards = max((int(r.get("lu_streak") or 0) for r in lu), default=0)
        broken = (
            int(today.filter(pl.col("is_broken").fill_null(False)).height)
            if "is_broken" in today.columns
            else 0
        )
        touched = lu_count + broken
        broke_rate = (broken / touched) if touched else 0.0
        broke_pct = round(broke_rate * 100, 1)

        leaders: list[str] = []
        for m in mainlines:
            for c in m.get("leaders") or []:
                if c.get("role") == "龙一" and c["symbol"] not in leaders:
                    leaders.append(c["symbol"])
        leader_set = set(leaders)
        in_script = {s["symbol"] for s in script}
        high_syms = [s["symbol"] for s in script if s["boards"] >= 4]
        low_syms = [
            s["symbol"] for s in script if s["boards"] <= 2 and s["symbol"] not in leader_set
        ]

        def clamp(v: float) -> int:
            return int(max(5, min(95, round(v))))

        leader_fit = (
            40
            + (20 if max_boards >= 3 else 0)
            + (15 if len(leaders) >= 3 else 0)
            + (10 if lu_count >= 60 else 0)
            + (10 if broke_rate < 0.40 else 0)
            - (20 if max_boards >= 7 else 0)
        )
        low_fit = (
            30
            + (20 if max_boards >= 4 else 0)
            + (15 if lu_count >= 60 else 0)
            + (10 if broke_rate < 0.45 else 0)
            - (15 if max_boards >= 8 else 0)
        )
        high_fit = (
            20
            + (25 if max_boards >= 4 else 0)
            + (15 if lu_count >= 50 else 0)
            - (25 if broke_rate >= 0.50 else 0)
        )
        empty_fit = 15 + (55 if lu_count < 40 else 0) + (30 if broke_rate >= 0.50 else 0) + (
            25 if max_boards <= 2 else 0
        )

        rows = [
            {
                "key": "leader",
                "label": "做主线龙头",
                "desc": "每条主线只打板数最高的那只（龙一）：接力资金最认的位置，错了也最先被接走",
                "fit": clamp(leader_fit),
                "why": f"{len(leaders)} 条主线的龙一在连板，最高 {max_boards} 板，炸板率 {broke_pct}%",
                "stocks": [s for s in leaders if s in in_script],
            },
            {
                "key": "low",
                "label": "做低位补涨",
                "desc": "1-2 板里挑没被炒过的：主线发酵的第二波，等它自己走强再跟",
                "fit": clamp(low_fit),
                "why": f"1-2 板还有 {len(low_syms)} 只没封过主线龙头的位置，最高 {max_boards} 板",
                "stocks": low_syms,
            },
            {
                "key": "high",
                "label": "做高位加速",
                "desc": "≥4 板的空间板：只在情绪强势、炸板率低的时候做，退潮期一律不碰",
                "fit": clamp(high_fit),
                "why": f"{len(high_syms)} 只 ≥4 板，炸板率 {broke_pct}%",
                "stocks": high_syms,
            },
            {
                "key": "empty",
                "label": "空仓等破局",
                "desc": "冰点 / 炸板率高 / 没有高度：不做比做错好，等下一个情绪节点",
                "fit": clamp(empty_fit),
                "why": f"涨停 {lu_count} 家，最高 {max_boards} 板，炸板率 {broke_pct}%",
                "stocks": [],
            },
        ]
        for r in rows:
            r["count"] = len(r["stocks"])
        recommended = max(rows, key=lambda r: r["fit"])["key"]
        return rows, recommended

    def bkjj_stocks(self, plate_code: str, as_of: date | None = None) -> dict[str, Any]:
        """板块竞价的成分股展开：上游给名单，涨幅/板数用本地日线补齐。

        上游列含义未公开的字段（强度之外的列）一律不外传，只用于排序。
        """
        code = (plate_code or "").strip()
        if not code.isdigit():
            raise ValueError("plate_code 需为数字板块代码")
        target = self.resolve_as_of(as_of)
        rows = dome.load_bkjj_stocks(code)
        if not rows:
            return {"plate_code": code, "as_of": target.isoformat(), "count": 0, "rows": []}
        dates = self.partition_dates(target, limit=2)
        frame = self._load_window(dates)
        frame = frame.filter(pl.col("date") == target)
        by_symbol = {r["symbol"]: r for r in frame.iter_rows(named=True)}
        out = []
        for row in rows:
            sym = self._full_symbol(row["code"])
            local = by_symbol.get(sym) or {}
            out.append(
                {
                    **row,
                    "symbol": sym,
                    "change_pct": local.get("change_pct_calc"),
                    "boards": int(local.get("lu_streak") or 0),
                    "is_limit_up": bool(local.get("is_limit_up") or False),
                }
            )
        return {
            "plate_code": code,
            "as_of": target.isoformat(),
            "count": len(out),
            "rows": out,
        }

    def _break_features(
        self,
        symbols: list[str],
        as_of: date,
        limit_prices: dict[str, float],
    ) -> dict[str, dict[str, Any]]:
        """断板时点：当日分钟线里最后一次触板 + 其后第一次跌破涨停价的时间。

        `touched` 用来区分「炸板」和「根本没摸到板」；`break_time` 用来区分
        早盘炸板（资金撤退）和尾盘炸板（次日还有反包预期）。
        """
        if not symbols:
            return {}
        try:
            df = self.repo.get_minute_batch(symbols, as_of)
        except Exception as e:  # noqa: BLE001
            logger.warning("龙头战法: 断板分钟线读取失败: %s", e)
            return {}
        if df is None or df.is_empty() or "datetime" not in df.columns:
            return {}
        out: dict[str, dict[str, Any]] = {}
        df = df.sort(["symbol", "datetime"])
        for sym, sub in df.group_by("symbol", maintain_order=True):
            code = sym[0] if isinstance(sym, tuple) else sym
            lp = limit_prices.get(code)
            if lp is None:
                continue
            sub = sub.with_columns(pl.col("high").cast(pl.Float64).alias("_h"))
            hit = sub.filter(pl.col("_h") >= lp - rules.LIMIT_TOL)
            touched = not hit.is_empty()
            touch_time = rules.parse_hhmm(hit["datetime"][0]) if touched else None
            break_time: str | None = None
            if touched:
                last_touch = hit["datetime"][-1]
                after = sub.filter(pl.col("datetime") > last_touch)
                if not after.is_empty():
                    below = after.with_columns(pl.col("close").cast(pl.Float64).alias("_c")).filter(
                        pl.col("_c") < lp - rules.LIMIT_TOL
                    )
                    if not below.is_empty():
                        break_time = rules.parse_hhmm(below["datetime"][0])
            out[code] = {"touched": touched, "touch_time": touch_time, "break_time": break_time}
        return out

    def _tencent_break_features(
        self,
        symbols: list[str],
        limit_prices: dict[str, float],
    ) -> dict[str, dict[str, Any]]:
        """分钟线缺失时用腾讯分时兜底，判断今天有没有摸过板、几点破板。

        本仓库的分钟数据经常只有个别标的（甚至整天没落盘），而接力页只需要
        十几只票的「触板/破板」两个时间点，直接拉腾讯当日分时最省事。
        分时给的是每分钟成交价，用它近似判断是否触及涨停（容差 `LIMIT_TOL`）。
        """
        out: dict[str, dict[str, Any]] = {}
        for sym in symbols:
            lp = limit_prices.get(sym)
            code = sources.tencent_code(sym)
            if lp is None or not code:
                continue
            try:
                payload = sources.http_json(
                    f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={code}",
                    timeout=6.0,
                )
            except Exception as e:  # noqa: BLE001
                logger.debug("龙头战法: 腾讯分时失败 %s: %s", sym, e)
                continue
            node = ((payload or {}).get("data") or {}).get(code) or {}
            lines = ((node.get("data") or {}).get("data")) or []
            if not lines:
                continue
            hit_times: list[str] = []
            break_time: str | None = None
            for raw in lines:
                parts = str(raw).split()
                if len(parts) < 2:
                    continue
                raw = parts[0]
                # 腾讯分时给的是 "HHMM"，parse_hhmm 要 "HH:MM" 或时间戳
                hhmm = raw if ":" in raw else (f"{raw[:2]}:{raw[2:4]}" if len(raw) >= 4 else raw)
                try:
                    px = float(parts[1])
                except ValueError:
                    continue
                if px >= lp - rules.LIMIT_TOL:
                    hit_times.append(hhmm)
                elif hit_times and break_time is None:
                    break_time = hhmm
            if not hit_times:
                out[sym] = {"touched": False, "touch_time": None, "break_time": None}
                continue
            out[sym] = {
                "touched": True,
                "touch_time": rules.parse_hhmm(hit_times[0]),
                "break_time": rules.parse_hhmm(break_time) if break_time else None,
                "source": "tencent",
            }
        return out

    def _relay_base_rate(self, window: pl.DataFrame, *, days: int = 20) -> dict[str, Any]:
        """断板接力的历史基准：过去 N 个交易日里，高位断板当日"同板块是否还有涨停"。

        这是给「该不该赌接力」用的基准率，不是预测：它只回答"历史上这种局面，
        板块里还有没有别的票在涨停"。样本量小，所以同时给样本数。
        """
        cols = ["date", "symbol", "plate", "lu_streak", "is_limit_up"]
        if window.is_empty() or not set(cols).issubset(set(window.columns)):
            return {"days": 0, "samples": 0, "success": 0, "rate": None}
        lu = window.select(cols).filter(pl.col("is_limit_up").fill_null(False))
        if lu.is_empty():
            return {"days": 0, "samples": 0, "success": 0, "rate": None}
        by_day: dict[date, dict[str, tuple[str | None, int]]] = {}
        for d, sym, plate, streak in zip(
            lu["date"].to_list(),
            lu["symbol"].to_list(),
            lu["plate"].to_list(),
            lu["lu_streak"].to_list(),
            strict=False,
        ):
            by_day.setdefault(d, {})[sym] = (plate, int(streak or 0))
        dates = sorted(by_day)[-(days + 1) :]
        samples = success = high_samples = high_success = 0
        for i in range(len(dates) - 1):
            d1, d2 = dates[i], dates[i + 1]
            prev_map, today_map = by_day[d1], by_day[d2]
            plate_today: dict[str, int] = {}
            for plate, _boards in today_map.values():
                key = plate or "其他"
                plate_today[key] = plate_today.get(key, 0) + 1
            for sym, (plate, boards) in prev_map.items():
                if boards < 2 or sym in today_map:
                    continue
                key = plate or "其他"
                ok = sum(1 for s2, (p2, _b) in today_map.items() if (p2 or "其他") == key and s2 != sym) > 0
                samples += 1
                success += 1 if ok else 0
                if boards >= 3:
                    high_samples += 1
                    high_success += 1 if ok else 0
        rate = round(success * 100.0 / samples, 1) if samples else None
        high_rate = round(high_success * 100.0 / high_samples, 1) if high_samples else None
        return {
            "days": len(dates),
            "samples": samples,
            "success": success,
            "rate": rate,
            "high_samples": high_samples,
            "high_success": high_success,
            "high_rate": high_rate,
        }

    def _relay_verify(self, window: pl.DataFrame, *, days: int = 20) -> dict[str, Any]:
        """断板接力的「次日验证」：候选当天接住了，第二天还在不在。

        对过去 N 个交易日里每一次高位断板，取当日同板块的涨停候选（按板数排序，
        与页面同源的简化口径），看候选在**次日**是否继续涨停：
        - `top_rate`：排第一的候选次日仍涨停的比例（真接力的下限）
        - `any_rate`：任一候选次日仍涨停的比例（板块没散的上限）
        """
        cols = ["date", "symbol", "plate", "lu_streak", "is_limit_up"]
        if window.is_empty() or not set(cols).issubset(set(window.columns)):
            return {"days": 0, "events": 0, "top_hits": 0, "top_rate": None, "any_hits": 0, "any_rate": None}
        lu = window.select(cols).filter(pl.col("is_limit_up").fill_null(False))
        if lu.is_empty():
            return {"days": 0, "events": 0, "top_hits": 0, "top_rate": None, "any_hits": 0, "any_rate": None}
        by_day: dict[date, dict[str, tuple[str | None, int]]] = {}
        for d, sym, plate, streak in zip(
            lu["date"].to_list(),
            lu["symbol"].to_list(),
            lu["plate"].to_list(),
            lu["lu_streak"].to_list(),
            strict=False,
        ):
            by_day.setdefault(d, {})[sym] = (plate, int(streak or 0))
        dates = sorted(by_day)[-(days + 2) :]
        events = top_hits = any_hits = 0
        for i in range(len(dates) - 2):
            d1, d2, d3 = dates[i], dates[i + 1], dates[i + 2]
            prev_map, today_map, next_map = by_day[d1], by_day[d2], by_day[d3]
            for sym, (plate, boards) in prev_map.items():
                if boards < 2 or sym in today_map:
                    continue
                key = plate or "其他"
                cands = [
                    (c_boards, c_sym)
                    for c_sym, (c_plate, c_boards) in today_map.items()
                    if (c_plate or "其他") == key and c_sym != sym
                ]
                if not cands:
                    continue
                cands.sort(key=lambda x: (-x[0], x[1]))
                events += 1
                if cands[0][1] in next_map:
                    top_hits += 1
                if any(c_sym in next_map for _b, c_sym in cands):
                    any_hits += 1
        return {
            "days": len(dates),
            "events": events,
            "top_hits": top_hits,
            "top_rate": round(top_hits * 100.0 / events, 1) if events else None,
            "any_hits": any_hits,
            "any_rate": round(any_hits * 100.0 / events, 1) if events else None,
        }

    @staticmethod
    def _relay_evidence(item: dict[str, Any], *, plate_max_today: int) -> tuple[list[dict[str, Any]], str]:
        """把断板股的"底细"摊成可读的依据：今日走势、量能、收盘距板、断板时点、昨封质量、板块冷暖。

        tone 只表达"对次日接力是有利还是不利"：放量断板 = 有人跑；缩量断板 = 抛压不重；
        尾盘炸板 = 兑现盘居多；直接跌下去 = 今天根本没人尝试。
        """
        ev: list[dict[str, Any]] = []

        chg = item.get("today_change_pct")
        touched = bool(item.get("touched_limit"))
        if chg is None:
            ev.append({"key": "today", "label": "今日", "value": "—", "tone": "flat", "note": "缺今日收盘涨幅"})
        elif chg <= -9.5:
            ev.append({"key": "today", "label": "今日", "value": f"跌停 {chg:.1f}%", "tone": "bad", "note": "断板后直接跌停，资金用脚投票"})
        elif chg <= -5.0:
            ev.append({"key": "today", "label": "今日", "value": f"大跌 {chg:.1f}%", "tone": "bad", "note": "断板后大幅回落，承接很差"})
        elif chg < 0:
            ev.append({"key": "today", "label": "今日", "value": f"{chg:.1f}%", "tone": "flat", "note": "断板后小幅回落"})
        elif not touched:
            ev.append({"key": "today", "label": "今日", "value": f"翻红 +{chg:.1f}%", "tone": "flat", "note": "收红但没去摸板，属于弱修复"})
        else:
            ev.append({"key": "today", "label": "今日", "value": f"+{chg:.1f}%", "tone": "good", "note": "冲过板，断板后仍收在上涨"})

        vr = item.get("volume_ratio")
        if vr is None:
            ev.append({"key": "vol", "label": "量能", "value": "—", "tone": "flat", "note": "缺今日或昨日换手"})
        elif vr >= 1.5:
            ev.append({"key": "vol", "label": "量能", "value": f"放量 {vr:.1f}×", "tone": "bad", "note": "断板还放量，出货多于洗盘"})
        elif vr <= 0.7:
            ev.append({"key": "vol", "label": "量能", "value": f"缩量 {vr:.1f}×", "tone": "good", "note": "缩量断板，抛压不重"})
        else:
            ev.append({"key": "vol", "label": "量能", "value": f"持平 {vr:.1f}×", "tone": "flat", "note": "量能没有明显放大"})

        gap = item.get("gap_to_limit_pct")
        bc = item.get("today_break_count")
        if not touched:
            ev.append({"key": "gap", "label": "距涨停", "value": "全天没摸板", "tone": "bad", "note": "没上过板，不属于炸板，是直接走弱"})
        elif gap is None:
            ev.append({"key": "gap", "label": "收盘距板", "value": "—", "tone": "flat", "note": "缺收盘价或涨停价"})
        elif gap <= 1.0:
            ev.append({"key": "gap", "label": "收盘距板", "value": f"{gap:.1f} 个点", "tone": "good", "note": "收盘几乎贴在板上，承接还在"})
        elif gap >= 5.0:
            ev.append({"key": "gap", "label": "收盘距板", "value": f"{gap:.1f} 个点", "tone": "bad", "note": "断板后一路走弱，尾盘没有抵抗"})
        else:
            ev.append({"key": "gap", "label": "收盘距板", "value": f"{gap:.1f} 个点", "tone": "flat", "note": "断板后回落但没塌"})

        phase = item.get("break_phase")
        if not touched:
            ev.append({"key": "phase", "label": "断板时点", "value": "无（没摸板）", "tone": "flat", "note": "今天没有封板动作，谈不上几点断"})
        elif phase in {"open", "morning"}:
            note = "开盘不久就松，承接最差" if phase == "open" else "上午盘中就松，承接偏弱"
            ev.append({"key": "phase", "label": "断板时点", "value": item.get("break_phase_label") or "早盘", "tone": "bad", "note": note})
        elif phase == "close":
            ev.append({"key": "phase", "label": "断板时点", "value": "尾盘炸板", "tone": "good", "note": "尾盘断板多为兑现盘，次日有修复可能"})
        elif phase == "afternoon":
            ev.append({"key": "phase", "label": "断板时点", "value": "午后炸板", "tone": "flat", "note": "午后断板，看次日能否高开"})
        else:
            label = f"触板未封 {item.get('touch_time')}" if item.get("touch_time") else "触板未封"
            ev.append({"key": "phase", "label": "断板时点", "value": label, "tone": "flat", "note": "只碰到涨停价没封住，属于瞬时冲板"})
        if bc:
            ev.append({"key": "zbc", "label": "今日炸板", "value": f"{bc} 次", "tone": "bad" if bc >= 3 else "flat", "note": "封住又被砸开的次数"})

        pbc = item.get("prev_break_count")
        fs = item.get("prev_first_seal")
        if pbc is None and not fs:
            ev.append({"key": "seal", "label": "昨封质量", "value": "—", "tone": "flat", "note": "缺昨日涨停池数据"})
        elif (pbc or 0) >= 3:
            ev.append({"key": "seal", "label": "昨封质量", "value": f"昨烂板 {pbc} 次", "tone": "bad", "note": "昨天就没封干净，今天断板是延续"})
        elif (pbc or 0) == 0 and fs and str(fs) <= "10:00":
            ev.append({"key": "seal", "label": "昨封质量", "value": f"昨 {fs} 封死", "tone": "good", "note": "昨天一次封到收盘，今天是第一次松动"})
        else:
            ev.append({"key": "seal", "label": "昨封质量", "value": f"昨封 {fs or '—'}{f' 炸{pbc}次' if pbc else ''}", "tone": "flat", "note": "昨天封板不算干净也不算烂"})

        ph = item.get("plate_health")
        if ph is None:
            ev.append({"key": "plate", "label": "板块", "value": "—", "tone": "flat", "note": "缺板块统计"})
        elif ph >= 2:
            ev.append({"key": "plate", "label": "板块", "value": f"今 {item.get('plate_today_limit_up')} 家 (+{ph})", "tone": "good", "note": "同板块今天涨停更多，主线还在"})
        elif ph <= -3:
            ev.append({"key": "plate", "label": "板块", "value": f"今 {item.get('plate_today_limit_up')} 家 ({ph})", "tone": "bad", "note": "板块明显退潮，没人愿意接"})
        else:
            ev.append({"key": "plate", "label": "板块", "value": f"今 {item.get('plate_today_limit_up')} 家 ({ph:+d})", "tone": "flat", "note": "板块冷热基本持平"})

        vol_bad = vr is not None and vr >= 1.5
        vol_good = vr is not None and vr <= 0.7
        phase_bad = phase in {"open", "morning"}
        phase_good = phase == "close"
        plate_bad = ph is not None and ph <= -2
        plate_good = ph is not None and ph >= 2
        if not touched and chg is not None and chg <= -5.0:
            read = "断板后直接走弱甚至跌停，今天没有资金尝试，接力价值主要在次日反包"
        elif vol_bad and (phase_bad or plate_bad):
            read = "放量 + 早断/板块退潮：偏出货，接力的性价比低"
        elif (vol_good or phase_good) and not plate_bad:
            read = "缩量或尾盘炸、板块没退潮：偏洗盘，重点看次日竞价能否修复"
        elif (pbc or 0) >= 3 and not plate_good:
            read = "昨天就是烂板、今天再断：筹码一直在换手，接力要看竞价能否重新放量"
        elif plate_bad:
            read = "板块整体退潮，个股形态再好也缺合力"
        else:
            read = "信号打架，别急着定性，等竞价再看"
        return ev, read

    def _relay(
        self,
        *,
        prev_rows: list[dict[str, Any]],
        today_rows: list[dict[str, Any]],
        limit_up_rows: list[dict[str, Any]],
        plates: pl.DataFrame,
        as_of: date,
        emotion_score: float,
        max_boards: int,
        window: pl.DataFrame,
    ) -> list[dict[str, Any]]:
        """断板接力：昨日 2 板及以上、今日未封住的票，看今天谁来接。

        输出同时给三样东西：断板时点（早盘/尾盘炸板含义不同）、板块内候选
        （谁在同板块接力）、空间候选（板块没票时资金去了哪里）。
        """
        today_by_symbol = {r["symbol"]: r for r in today_rows}
        prev_limit_symbols = {r["symbol"] for r in prev_rows if r["status"] == "limit_up"}
        plate_yday: dict[str, int] = {}
        for r in prev_rows:
            if r["status"] != "limit_up":
                continue
            plate = r.get("plate") or "其他"
            plate_yday[plate] = plate_yday.get(plate, 0) + 1
        plate_today: dict[str, int] = {}
        for r in limit_up_rows:
            plate = r.get("plate") or "其他"
            plate_today[plate] = plate_today.get(plate, 0) + 1

        top_boards_prev = max((r["boards"] for r in prev_rows if r["status"] == "limit_up"), default=0)
        pending: list[dict[str, Any]] = []
        for r in prev_rows:
            if r["status"] != "limit_up" or r["boards"] < 2:
                continue
            # 断板接力看的是资金接力意愿，ST 股（5% 涨跌幅、退市风险）不参与，
            # 否则热点退潮日整屏都是 ST 的"接力"噪音。
            if rules.is_st(r["name"] or ""):
                continue
            now = today_by_symbol.get(r["symbol"])
            if now and now["status"] == "limit_up":
                continue
            pending.append(
                {
                    "symbol": r["symbol"],
                    "name": r["name"],
                    "broken_boards": r["boards"],
                    "plate": r.get("plate"),
                    "today_status": "broken" if (now and now["status"] == "broken") else "failed",
                    "today_change_pct": now["change_pct"] if now else None,
                    "was_market_top": r["boards"] == top_boards_prev,
                    "prev_first_seal": r.get("first_seal"),
                    "prev_seal_yi": r.get("seal_yi"),
                    "prev_turnover": r.get("turnover"),
                    "prev_circ_yi": r.get("circ_yi"),
                    "prev_break_count": r.get("break_count"),
                    "prev_last_seal": r.get("last_seal"),
                    "prev_seal_ratio_pct": (
                        round(float(r["seal_yi"]) / float(r["circ_yi"]) * 100.0, 2)
                        if r.get("seal_yi") is not None and r.get("circ_yi")
                        else None
                    ),
                    "prev_plate": r.get("plate"),
                    "plates": r.get("plates") or [],
                }
            )
        if not pending:
            return []

        # 断板时点：只有当日有分钟线时才可能算出来
        limit_prices = {
            it["symbol"]: (today_by_symbol[it["symbol"]]["limit_price"])
            for it in pending
            if it["symbol"] in today_by_symbol
            and today_by_symbol[it["symbol"]].get("limit_price") is not None
        }
        breaks = self._break_features(list(limit_prices), as_of, limit_prices)
        pool_today = self._limit_pool(as_of)
        # 分钟线没有覆盖的票，先用腾讯分时看触板/破板，再用涨停池确认"今天确实上过板"。
        missing = [
            sym
            for sym in limit_prices
            if not ((breaks.get(sym) or {}).get("touched") and (breaks.get(sym) or {}).get("touch_time"))
        ]
        if missing:
            for sym, info in self._tencent_break_features(missing, limit_prices).items():
                # 腾讯说触板就采信；腾讯说没摸板时也覆盖（比日线的"炸板"标记更细）
                if info.get("touched") or not (breaks.get(sym) or {}).get("touched"):
                    breaks[sym] = info
        for sym in list(limit_prices):
            if (breaks.get(sym) or {}).get("touched"):
                continue
            code = str(sym).split(".")[0]
            pinfo = pool_today.get(code) or {}
            if pinfo.get("state") == "zb":
                breaks[sym] = {
                    "touched": True,
                    "touch_time": pinfo.get("first_seal"),
                    "break_time": None,
                    "source": "ztpool",
                }
        for it in pending:
            info = breaks.get(it["symbol"]) or {}
            touched = bool(info.get("touched"))
            break_time = info.get("break_time")
            phase = rules.break_phase(break_time)
            reason = rules.break_reason(touched=touched, today_change_pct=it["today_change_pct"])
            code = str(it["symbol"]).split(".")[0]
            pinfo = pool_today.get(code) or {}
            it.update(
                {
                    "today_break_count": pinfo.get("break_count"),
                    "today_first_seal": pinfo.get("first_seal") or info.get("touch_time"),
                    "touched_limit": touched,
                    "touch_time": info.get("touch_time"),
                    "break_time": break_time,
                    "break_phase": phase,
                    "break_phase_label": rules.BREAK_PHASE_LABEL.get(phase) if phase else None,
                    "break_reason": reason,
                    "break_reason_label": rules.BREAK_REASON_LABEL.get(reason),
                }
            )

        plate_max_today: dict[str, int] = {}
        plate_leader_today: dict[str, dict[str, Any]] = {}
        for r in limit_up_rows:
            if rules.is_st(r["name"] or ""):
                continue
            key = r.get("plate") or "其他"
            plate_max_today[key] = max(plate_max_today.get(key, 0), int(r["boards"]))
            best = plate_leader_today.get(key)
            if best is None or (int(r["boards"]), r.get("first_seal") or "99:99") > (
                int(best["boards"]),
                best.get("first_seal") or "99:99",
            ):
                plate_leader_today[key] = {"name": r["name"], "boards": int(r["boards"]), "first_seal": r.get("first_seal")}

        for it in pending:
            now = today_by_symbol.get(it["symbol"]) or {}
            it["today_close"] = now.get("close")
            it["today_turnover"] = now.get("turnover")
            it["today_limit_price"] = now.get("limit_price")
            prev_to = it.get("prev_turnover")
            today_to = it.get("today_turnover")
            it["volume_ratio"] = (
                round(float(today_to) / float(prev_to), 2)
                if today_to is not None and prev_to not in (None, 0)
                else None
            )
            lt = rules.limit_ratio(it["name"] or "", it["symbol"])
            chg = it.get("today_change_pct")
            it["gap_to_limit_pct"] = (
                round(float(lt) - float(chg), 2) if chg is not None and it.get("touched_limit") else None
            )
            plate_key = it["plate"] or "其他"
            it["plate_max_today"] = plate_max_today.get(plate_key, 0)
            it["plate_leader_today"] = plate_leader_today.get(plate_key)
            it["plate_yday_limit_up"] = plate_yday.get(plate_key, 0)
            it["plate_today_limit_up"] = plate_today.get(plate_key, 0)
            it["plate_health"] = it["plate_today_limit_up"] - it["plate_yday_limit_up"]
            ev, read = self._relay_evidence(it, plate_max_today=it["plate_max_today"])
            it["evidence"] = ev
            it["read"] = read

        by_plate: dict[str, list[dict[str, Any]]] = {}
        for r in limit_up_rows:
            if rules.is_st(r["name"] or ""):
                continue
            by_plate.setdefault(r.get("plate") or "其他", []).append(r)

        # 空间接力候选：今日整个梯队里板数 >= 2 的标的（板块内没人涨停时，
        # 资金也可能被更高位的龙头吸走，这才是"断板后当天谁来接力"的正解）。
        space_pool = sorted(
            [r for r in limit_up_rows if r["boards"] >= 2 and not rules.is_st(r["name"] or "")],
            key=lambda c: (-c["boards"], c.get("first_seal") or "99:99"),
        )

        def _pick(
            pool: list[dict[str, Any]],
            symbol: str,
            *,
            broken_boards: int | None = None,
        ) -> list[dict[str, Any]]:
            rest = [c for c in pool if c["symbol"] != symbol]
            if broken_boards is not None:
                # 空间接力讲究"接得上"：高度差越小越像接力，离得太远是另一个故事
                rest.sort(key=lambda c: (abs(c["boards"] - broken_boards), -c["boards"]))
            scored = []
            for c in rest:
                fresh = c["symbol"] not in prev_limit_symbols
                scored.append(
                    {
                        "symbol": c["symbol"],
                        "name": c["name"],
                        "boards": c["boards"],
                        "first_seal": c.get("first_seal"),
                        "seal_yi": c.get("seal_yi"),
                        "change_pct": c["change_pct"],
                        "plate": c.get("plate"),
                        "is_fresh": fresh,
                        "boards_diff": None if broken_boards is None else int(c["boards"]) - int(broken_boards),
                        "seal_ratio_pct": (
                            round(float(c["seal_yi"]) / float(c["circ_yi"]) * 100.0, 2)
                            if c.get("seal_yi") is not None and c.get("circ_yi")
                            else None
                        ),
                        "score": rules.relay_candidate_score(
                            boards=c["boards"],
                            first_seal=c.get("first_seal"),
                            seal_yi=c.get("seal_yi"),
                            is_fresh=fresh,
                            change_pct=c["change_pct"],
                        ),
                    }
                )
            # 候选按"接力强度"排，而不是按板数排：高度只是其中一个维度
            scored.sort(key=lambda x: (-x["score"], -x["boards"]))
            return scored[:3]

        out: list[dict[str, Any]] = []
        for item in pending:
            plate = item["plate"] or "其他"
            plate_cands = _pick(
                sorted(
                    by_plate.get(plate, []),
                    key=lambda c: (-c["boards"], c.get("first_seal") or "99:99"),
                ),
                item["symbol"],
            )
            y_cnt, t_cnt = plate_yday.get(plate, 0), plate_today.get(plate, 0)
            # 板块内无候选时用梯队候选兜底，并在返回里标明候选来源，
            # 避免前端把"空间接力"的候选误读成"同板块接力"。
            if plate_cands:
                candidates, candidate_source = plate_cands, "plate"
            else:
                candidates = _pick(space_pool, item["symbol"], broken_boards=item["broken_boards"])
                candidate_source = "space"
            for c in candidates:
                if c.get("boards_diff") is None:
                    c["boards_diff"] = int(c["boards"]) - int(item["broken_boards"])
            verdict = rules.relay_verdict(
                broken_boards=item["broken_boards"],
                was_market_top=item["was_market_top"],
                plate_yday=y_cnt,
                plate_today=t_cnt,
                candidates=plate_cands,
                market_max_today=max_boards,
            )
            if candidates and candidate_source == "space":
                # 板块内没票接力时，把梯队候选写进结论文案，避免"无明确接力"
                # 却并列着三只候选股的自相矛盾展示。
                best = candidates[0]
                tail = f"梯队候选 {best['name']}（{best['boards']} 板）"
                if verdict["kind"] == "none":
                    verdict = {**verdict, "detail": f"板块今日 {t_cnt} 家涨停，{tail}"}
                elif verdict["kind"] == "space":
                    verdict = {**verdict, "detail": f"{verdict['detail']}，{tail}"}
            score = rules.relay_score(
                plate_delta=t_cnt - y_cnt,
                best_boards=candidates[0]["boards"] if candidates else 0,
                broken_boards=item["broken_boards"],
                emotion=emotion_score,
                has_candidates=bool(candidates),
                today_change_pct=item.get("today_change_pct"),
                was_market_top=item["was_market_top"],
            )
            out.append(
                {
                    **item,
                    "plate_yday_limit_up": y_cnt,
                    "plate_today_limit_up": t_cnt,
                    "plate_health": t_cnt - y_cnt,
                    "candidates": candidates,
                    "best_candidate_score": max((c["score"] for c in candidates), default=None),
                    "candidate_source": candidate_source,
                    "verdict": verdict,
                    "relay_score": score,
                }
            )
        out.sort(key=lambda x: (-x["relay_score"], -x["broken_boards"]))
        return out

    @staticmethod
    def _premium_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
        """把"昨日涨停股今日表现"聚成一行统计（溢价/晋级/破板/上涨占比/分布）。"""
        chg = [float(r["change_pct"]) for r in rows if r.get("change_pct") is not None]
        total = len(rows)
        promoted = sum(1 for r in rows if r.get("is_limit_up"))
        broken = sum(1 for r in rows if r.get("is_broken"))
        premium = sum(chg) / len(chg) if chg else None
        up_ratio = (sum(1 for c in chg if c > 0) / len(chg)) if chg else None
        median: float | None = None
        if chg:
            ordered = sorted(chg)
            mid = len(ordered) // 2
            median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0
        # 涨跌分布：给前端画一根堆叠条，比只看均值更直观（均值会被一两只极端票带偏）
        dist = {
            "limit_up": 0, "up5": 0, "up0": 0, "flat": 0,
            "down0": 0, "down5": 0, "limit_down": 0,
        }
        for r in rows:
            if r.get("is_limit_up"):
                dist["limit_up"] += 1
                continue
            if r.get("is_limit_down"):
                dist["limit_down"] += 1
                continue
            value = r.get("change_pct")
            if value is None:
                continue
            value = float(value)
            if value >= 5:
                dist["up5"] += 1
            elif value > 0:
                dist["up0"] += 1
            elif value == 0:
                dist["flat"] += 1
            elif value > -5:
                dist["down0"] += 1
            else:
                dist["down5"] += 1
        return {
            "count": total,
            "promoted": promoted,
            "broken": broken,
            # 涨停溢价：昨日涨停股今日平均涨幅（%）。这是"接不接得住"最直接的一把尺。
            "premium": None if premium is None else round(premium, 2),
            "median": None if median is None else round(median, 2),
            "promotion_rate": None if not total else round(promoted / total * 100.0, 1),
            "up_ratio": None if up_ratio is None else round(up_ratio * 100.0, 1),
            "dist": dist,
        }

    def _premium(
        self, window: pl.DataFrame, *, as_of: date, prev_date: date | None
    ) -> dict[str, Any]:
        """涨停溢价（按昨日板高分层）：昨日涨停股今天平均涨多少、几家晋级、几家破板。

        口径：昨日涨停 = 昨日收盘封住的（`is_limit_up`），今日表现取今日收盘涨幅；
        溢价取算术平均，不做市值加权（打板看的是这一批票的"体感"，加权会掩盖小票）；
        ST 不计入，与梯队/接力的口径保持一致。
        """
        empty = {
            "prev_date": prev_date.isoformat() if prev_date else None,
            "rows": [],
            "summary": self._premium_stats([]),
        }
        if prev_date is None or window.is_empty():
            return empty
        prev = window.filter(
            (pl.col("date") == prev_date) & pl.col("is_limit_up").fill_null(False)
        ).select(
            pl.col("symbol"),
            pl.col("name"),
            pl.col("lu_streak").alias("boards"),
            pl.col("plate"),
            pl.col("is_one_word"),
        )
        if prev.is_empty():
            return empty
        today = window.filter(pl.col("date") == as_of).select(
            pl.col("symbol"),
            pl.col("change_pct_calc").alias("change_pct"),
            pl.col("is_limit_up").fill_null(False).alias("is_limit_up"),
            pl.col("is_broken").fill_null(False).alias("is_broken"),
            pl.col("is_limit_down").fill_null(False).alias("is_limit_down"),
        )
        records = [
            r
            for r in prev.join(today, on="symbol", how="left").to_dicts()
            if not rules.is_st(r.get("name") or "")
        ]
        rows: list[dict[str, Any]] = []
        for boards in sorted({int(r["boards"] or 0) for r in records if r["boards"]}, reverse=True):
            sub = [r for r in records if int(r["boards"] or 0) == boards]
            ranked = sorted(
                [r for r in sub if r.get("change_pct") is not None],
                key=lambda r: float(r["change_pct"]),
                reverse=True,
            )

            def _pick(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
                return [
                    {"name": r.get("name") or "", "change_pct": round(float(r["change_pct"]), 2)}
                    for r in items[:3]
                ]

            rows.append(
                {
                    "boards": boards,
                    **self._premium_stats(sub),
                    # 该档里溢价最高/最低的三只，方便一眼看出资金往哪只集中。
                    "best": _pick(ranked),
                    "worst": _pick(list(reversed(ranked))),
                }
            )
        return {
            "prev_date": prev_date.isoformat(),
            "rows": rows,
            "summary": self._premium_stats(records),
        }

    def _premium_series(
        self, window: pl.DataFrame, daily: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """近 N 个交易日的涨停溢价曲线（用于和情绪分叠加看"情绪与溢价是否背离"）。"""
        if window.is_empty() or len(daily) < 2:
            return []
        ordered = sorted(daily, key=lambda r: str(r["date"]))
        base = (
            window.filter(pl.col("is_limit_up").fill_null(False))
            .select(pl.col("date"), pl.col("symbol"), pl.col("name"))
            .to_dicts()
        )
        perf = {
            (str(r["date"]), r["symbol"]): r
            for r in window.select(
                pl.col("date"),
                pl.col("symbol"),
                pl.col("change_pct_calc").alias("change_pct"),
                pl.col("is_limit_up").fill_null(False).alias("is_limit_up"),
                pl.col("is_broken").fill_null(False).alias("is_broken"),
            ).to_dicts()
        }
        by_day: dict[str, list[dict[str, Any]]] = {}
        for r in base:
            if rules.is_st(r.get("name") or ""):
                continue
            by_day.setdefault(str(r["date"]), []).append(r)
        out: list[dict[str, Any]] = []
        for cur, nxt in itertools.pairwise(ordered):
            prev_day, next_day = str(cur["date"]), str(nxt["date"])
            legs: list[dict[str, Any]] = []
            for r in by_day.get(prev_day, []):
                hit = perf.get((next_day, r["symbol"])) or {}
                legs.append(
                    {
                        "change_pct": hit.get("change_pct"),
                        "is_limit_up": bool(hit.get("is_limit_up")),
                        "is_broken": bool(hit.get("is_broken")),
                    }
                )
            if not legs:
                continue
            out.append({"date": next_day, "base_date": prev_day, **self._premium_stats(legs)})
        return out[-40:]

    def _seal_break_map(
        self,
        symbols: list[str],
        as_of: date,
        limit_prices: dict[str, float],
    ) -> dict[str, dict[str, Any]]:
        """封板状态机：首封时间 + 首次炸板时间 + 炸板次数（含回封）。

        和 `_break_features` 的区别：那边只关心「最后一次触板后有没有掉下来」，
        用来判断断板；这里关心全天有没有「封住 → 掉下来」，回封过的也算炸过。
        """
        if not symbols:
            return {}
        try:
            df = self.repo.get_minute_batch(symbols, as_of)
        except Exception as e:  # noqa: BLE001
            logger.warning("龙头战法: 首板分钟线读取失败: %s", e)
            return {}
        if df is None or df.is_empty() or "datetime" not in df.columns:
            return {}
        tol = rules.LIMIT_TOL
        out: dict[str, dict[str, Any]] = {}
        df = df.sort(["symbol", "datetime"])
        for sym, sub in df.group_by("symbol", maintain_order=True):
            code = sym[0] if isinstance(sym, tuple) else sym
            lp = limit_prices.get(code)
            if lp is None:
                continue
            sub = sub.with_columns(
                pl.col("high").cast(pl.Float64).alias("_h"),
                pl.col("close").cast(pl.Float64).alias("_c"),
            )
            times = sub["datetime"].to_list()
            highs = sub["_h"].to_list()
            closes = sub["_c"].to_list()
            touched = False
            touch_time: str | None = None
            first_seal: str | None = None
            first_break: str | None = None
            breaks = 0
            sealed = False
            for t, h, c in zip(times, highs, closes, strict=False):
                if h is not None and h >= lp - tol and not touched:
                    touched = True
                    touch_time = rules.parse_hhmm(t)
                if c is None:
                    continue
                if c >= lp - tol:
                    if not sealed:
                        sealed = True
                        first_seal = first_seal or rules.parse_hhmm(t)
                elif sealed:
                    sealed = False
                    breaks += 1
                    first_break = first_break or rules.parse_hhmm(t)
            out[code] = {
                "touched": touched,
                "touch_time": touch_time,
                "first_seal": first_seal,
                "first_break_time": first_break,
                "break_count": breaks,
            }
        return out

    @staticmethod
    def _plan_quality(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按决策档位汇总事后表现：封板率、平均收盘、平均首封时间。"""
        out: list[dict[str, Any]] = []
        for tier in ("go", "watch", "no"):
            rows = [e for e in entries if (e.get("decision") or {}).get("tier") == tier and e.get("outcome")]
            if not rows:
                continue
            outs = [e["outcome"] for e in rows]
            sealed = sum(1 for o in outs if o.get("pool_state") == "zt")
            closes = [o["change_pct"] for o in outs if o.get("change_pct") is not None]
            seals = [o["first_seal"] for o in outs if o.get("pool_state") == "zt" and o.get("first_seal")]
            out.append(
                {
                    "tier": tier,
                    "count": len(rows),
                    "sealed": sealed,
                    "sealed_rate": round(sealed / len(rows) * 100.0, 1),
                    "avg_close_pct": round(sum(closes) / len(closes), 2) if closes else None,
                    "avg_first_seal": sorted(seals)[len(seals) // 2] if seals else None,
                    "broken": sum(1 for o in outs if o.get("pool_state") == "zb"),
                }
            )
        return out

    def _lhb_rows(self, day: date, *, top: int = 20) -> list[dict[str, Any]]:
        """当日龙虎榜净买入前 top（东财，失败返回空）。"""
        if self._lhb_cache is None:
            self._lhb_cache = lhb.LhbStore(self.repo.store.data_dir)
        try:
            return self._lhb_cache.load(day, top=top) or []
        except Exception as e:  # noqa: BLE001
            logger.warning("龙头战法: 龙虎榜读取失败: %s", e)
            return []

    @staticmethod
    def _relay_tomorrow(items: list[dict[str, Any]], *, top: int = 5) -> list[dict[str, Any]]:
        """断板接力的「明日预期」：把六格依据 + 候选强度合成排序名单。

        只回答一个问题：明天早盘盯哪几只、盯什么价位。分档不是概率，是按
        「断板质量 + 板块没退潮 + 同板块还有票在封」的相对强弱排序。
        """
        rows: list[dict[str, Any]] = []
        for item in items:
            ev = {e["key"]: e for e in (item.get("evidence") or [])}
            base = {"sector": 58, "space": 50, "ebb": 32}.get(
                (item.get("verdict") or {}).get("kind"), 40
            )
            adj = 0.0
            for key, good, bad in (
                ("vol", 9, 7),
                ("phase", 7, 8),
                ("plate", 7, 6),
                ("seal", 4, 4),
            ):
                tone = (ev.get(key) or {}).get("tone")
                if tone == "good":
                    adj += good
                elif tone == "bad":
                    adj -= bad
            if (ev.get("today") or {}).get("tone") == "bad":
                adj -= 6
            if (ev.get("gap") or {}).get("tone") == "bad":
                adj -= 4
            cands = item.get("candidates") or []
            if cands:
                adj += (cands[0].get("score") or 0) / 100.0 * 12
            if item.get("was_market_top"):
                adj += 3
            score = max(0, min(100, round(base + adj)))
            tier = "重点" if score >= 65 else ("关注" if score >= 50 else "观察")
            phase = item.get("break_phase")
            vol_ratio = item.get("volume_ratio")
            if phase in ("open", "morning") or (vol_ratio or 0) >= 1.5:
                watch = "竞价 -3%~+2% 且量比>2 才算承接；高开 >5% 要防兑现"
            elif phase in ("afternoon", "close") or (vol_ratio or 1) <= 0.7:
                watch = "竞价平开/小低开 + 首笔放量 → 洗盘成功率更高"
            else:
                watch = "竞价红盘且强于同板块才跟，否则等二次封板"
            rows.append(
                {
                    "symbol": item["symbol"],
                    "name": item["name"],
                    "plate": item.get("plate"),
                    "boards": item.get("broken_boards"),
                    "score": score,
                    "tier": tier,
                    "watch": watch,
                    "reason": item.get("read") or "",
                    "kind": (item.get("verdict") or {}).get("kind"),
                    "candidates": [c["name"] for c in cands[:2]],
                }
            )
        rows.sort(key=lambda r: (-r["score"], -(r["boards"] or 0), r["symbol"]))
        return rows[:top]

    def sector_watch(
        self, as_of: date | None = None, *, days: int = 5, lookback: int = 20, top: int = 6
    ) -> dict[str, Any]:
        """板块异动监控：近 N 日「有资金记忆的老龙」被盘中资金先手的板块。

        资金记忆 = 过去 lookback 个交易日出现过 >=3 连板。异动 = 老龙今天低开却被
        拉板 / 午后尾盘才拉板 / 炸板后回封 —— 都是"盘中有人提前拿货"的痕迹。
        数据来自东财涨停池（行业 + 首封 + 炸板）+ 本地日线（开盘价/昨收）。
        """
        span = max(2, min(10, int(days)))
        memory_days = max(10, min(40, int(lookback)))
        if as_of is None:
            latest = self.partition_dates(None, limit=1)
            if not latest:
                return {"state": "empty", "as_of": None, "rows": [], "days": [], "lookback": memory_days}
            target = latest[0]
        else:
            target = as_of
        all_dates = sorted(self.partition_dates(target, limit=memory_days + span + 5))
        if not all_dates:
            return {"state": "empty", "as_of": target.isoformat(), "rows": [], "days": [], "lookback": memory_days}
        window = self._load_window_with_tail(target, all_dates)
        if window.is_empty():
            return {"state": "empty", "as_of": target.isoformat(), "rows": [], "days": [], "lookback": memory_days}
        window = window.filter(pl.col("date") <= target).sort(["symbol", "date"])
        window = window.with_columns(pl.col("close").shift(1).over("symbol").alias("_prev_close"))
        up_to = [d for d in all_dates if d <= target]
        watch_days = up_to[-span:]
        lookback_start = up_to[-memory_days] if len(up_to) >= memory_days else up_to[0]

        memory: dict[str, dict[str, Any]] = {}
        for r in window.filter(
            (pl.col("date") >= lookback_start) & (pl.col("lu_streak") >= 3)
        ).iter_rows(named=True):
            best = memory.get(r["symbol"])
            if best is None or int(r.get("lu_streak") or 0) > best["boards"]:
                memory[r["symbol"]] = {
                    "name": r.get("name"),
                    "boards": int(r.get("lu_streak") or 0),
                    "date": r["date"].isoformat(),
                }
        if not memory:
            return {"state": "ok", "as_of": target.isoformat(), "rows": [], "days": [], "lookback": memory_days}

        code_of = {sym.split(".")[0]: sym for sym in memory}
        bars = {
            (r["symbol"], r["date"]): r
            for r in window.filter(pl.col("date").is_in(watch_days)).iter_rows(named=True)
            if r["symbol"] in memory
        }
        signals: dict[str, list[dict[str, Any]]] = {}
        day_list: list[dict[str, Any]] = []
        plate_counts: dict[str, dict[str, int]] = {}
        for day in watch_days:
            pool = self._limit_pool(day) or {}
            zt = [r for r in pool.values() if r.get("state") == "zt"]
            day_list.append({"date": day.isoformat(), "limit_up": len(zt)})
            for code, rec in pool.items():
                plate = rec.get("industry") or "其他"
                if rec.get("state") == "zt":
                    bucket = plate_counts.setdefault(plate, {})
                    bucket[day.isoformat()] = bucket.get(day.isoformat(), 0) + 1
                sym = code_of.get(str(code))
                mem = memory.get(sym) if sym else None
                if mem is None or sym is None or rec.get("state") not in ("zt", "zb"):
                    continue
                bar = bars.get((sym, day))
                if bar is None:
                    continue
                prev_close = bar.get("_prev_close")
                open_pct = None
                if bar.get("open") and prev_close:
                    open_pct = (float(bar["open"]) / float(prev_close) - 1.0) * 100.0
                first_seal = rec.get("first_seal")
                breaks = int(rec.get("break_count") or 0)
                kinds: list[str] = []
                if rec.get("state") == "zt":
                    if open_pct is not None and open_pct <= -1.0:
                        kinds.append("低开拉板")
                    if first_seal and first_seal >= "13:00":
                        kinds.append("午后拉板")
                    if breaks >= 1:
                        kinds.append("炸板回封")
                elif open_pct is not None and open_pct <= -1.0:
                    kinds.append("低开冲板未封")
                if not kinds:
                    continue
                signals.setdefault(plate, []).append(
                    {
                        "symbol": sym,
                        "name": rec.get("name") or mem.get("name"),
                        "date": day.isoformat(),
                        "kinds": kinds,
                        "open_pct": round(open_pct, 2) if open_pct is not None else None,
                        "change_pct": rec.get("change_pct"),
                        "first_seal": first_seal,
                        "break_count": breaks,
                        "seal_yi": rec.get("seal_yi"),
                        "boards_memory": mem["boards"],
                        "memory_date": mem["date"],
                        "state": rec.get("state"),
                    }
                )

        rows: list[dict[str, Any]] = []
        for plate, sigs in signals.items():
            sigs.sort(key=lambda s: (-len(s["kinds"]), -(s.get("change_pct") or 0.0), s["date"]))
            dates = sorted({s["date"] for s in sigs})
            kinds = {k for s in sigs for k in s["kinds"]}
            score = 26 * len(sigs)
            if "低开拉板" in kinds or "低开冲板未封" in kinds:
                score += 12
            if "午后拉板" in kinds:
                score += 8
            if len(dates) >= 2:
                score += 8
            score = min(100, score)
            counts = plate_counts.get(plate, {})
            series = [counts.get(d.isoformat(), 0) for d in watch_days]
            if "低开拉板" in kinds and "午后拉板" in kinds:
                note = "低开后靠午后资金拉起来，盘中试盘成功"
            elif "低开拉板" in kinds:
                note = "低开被资金直接拉起，先手痕迹最明显"
            elif "炸板回封" in kinds:
                note = "炸板后有人回封，承接还在"
            elif len(dates) >= 2:
                note = "近几日反复有老龙异动"
            else:
                note = "老龙冲板但没封住，观察是否有二次尝试"
            rows.append(
                {
                    "plate": plate,
                    "score": score,
                    "n": len(sigs),
                    "dates": dates,
                    "latest": dates[-1] if dates else None,
                    "series": series,
                    "note": note,
                    "signals": sigs[:4],
                }
            )
        rows.sort(key=lambda r: (-r["score"], -r["n"], r["plate"]))
        return {
            "state": "ok",
            "as_of": target.isoformat(),
            "lookback": memory_days,
            "days": day_list,
            "rows": rows[:top],
        }

    def rotation(self, as_of: date | None = None, *, days: int = 10, top: int = 8) -> dict[str, Any]:
        """板块轮动（涨停家数口径）：近 N 个交易日各行业的涨停家数变化。

        盘中那张轮动图依赖全市场分钟数据，本机分钟库经常只有个别票（整张图会退化成
        一条线）；这里改用东财涨停池的行业字段做**日级**轮动，任何时段、任何历史日都能算。
        """
        span = max(3, min(20, int(days)))
        rows_limit = max(3, min(12, int(top)))
        dates = sorted(self.partition_dates(as_of, limit=span))[:span]
        if not dates:
            return {"state": "empty", "as_of": None, "days": [], "rows": [], "source": "em_ztpool"}
        counts: dict[str, list[int]] = {}
        totals: list[int] = []
        for idx, day in enumerate(dates):
            pool = self._limit_pool(day) or {}
            total = 0
            for row in pool.values():
                if row.get("state") != "zt":
                    continue
                total += 1
                industry = str(row.get("industry") or "").strip() or "其他"
                counts.setdefault(industry, [0] * len(dates))[idx] += 1
            totals.append(total)
        items: list[dict[str, Any]] = []
        for industry, vals in counts.items():
            latest = vals[-1]
            prev = vals[-2] if len(vals) > 1 else None
            items.append({
                "industry": industry,
                "counts": vals,
                "latest": latest,
                "delta": (latest - prev) if prev is not None else None,
                "sum3": sum(vals[-3:]),
                "peak": max(vals),
                "score": sum(vals[-3:]) * 2 + latest,
            })
        items.sort(key=lambda item: (-item["score"], -item["latest"], item["industry"]))
        return {
            "state": "ok",
            "as_of": dates[-1].isoformat(),
            "days": [
                {"date": d.isoformat(), "total": t}
                for d, t in zip(dates, totals, strict=True)
            ],
            "rows": items[:rows_limit],
            "source": "em_ztpool",
        }

    def _concept_members(self) -> dict[str, set[str]]:
        """同花顺概念 → 成分股集合（读 ext_gn_ths，进程内缓存一次）。"""
        cached = getattr(self, "_concept_map", None)
        if cached is not None:
            return cached
        out: dict[str, set[str]] = {}
        try:
            base = Path(self.repo.store.data_dir) / "ext_data" / "ext_gn_ths"
            files = sorted(base.rglob("*.parquet")) if base.is_dir() else []
            if files:
                df = pl.read_parquet(files[-1])
                # ext_gn_ths 的列名是「所属概念」（早期版本叫「概念名称」），两种都认。
                concept_col = next(
                    (c for c in ("所属概念", "概念名称") if c in df.columns),
                    None,
                )
                if "symbol" in df.columns and concept_col:
                    for sym, names in zip(df["symbol"].to_list(), df[concept_col].to_list(), strict=False):
                        if not sym or not names:
                            continue
                        for name in str(names).split(";"):
                            key = name.strip()
                            if key:
                                out.setdefault(key, set()).add(str(sym))
        except Exception as e:  # noqa: BLE001
            logger.warning("龙头战法: 概念成分表读取失败: %s", e)
        self._concept_map = out
        return out

    def rotation_leaders(
        self,
        plate: str,
        as_of: date | None = None,
        *,
        days: int = 10,
        top: int = 5,
    ) -> dict[str, Any]:
        """某板块近 N 个交易日每天的龙 1~N（涨停池口径）。

        「龙」按 连板数高 → 首封早 → 封单大 排；行业名走东财 hybk（与轮动图同源），
        概念名走同花顺概念成分表，找不到就返回 unknown 让前端给出提示。
        """
        name = str(plate or "").strip()
        span = max(3, min(20, int(days)))
        limit = max(1, min(8, int(top)))
        dates = sorted(self.partition_dates(as_of, limit=span))[:span]
        if not name or not dates:
            return {"state": "empty", "plate": name, "days": [], "source": "em_ztpool"}

        pools = {day: (self._limit_pool(day) or {}) for day in dates}
        industries = {
            str(row.get("industry") or "").strip()
            for pool in pools.values()
            for row in pool.values()
        }
        by_industry = name in industries
        # 涨停池的键是 6 位代码，概念成分表存的是 002159.SZ，先统一成 6 位再比。
        members = (
            None
            if by_industry
            else {str(s).split(".")[0] for s in (self._concept_members().get(name) or set())}
        )
        if not by_industry and not members:
            return {
                "state": "unknown",
                "plate": name,
                "days": [],
                "kind": None,
                "source": "em_ztpool",
                "hint": "这个板块名既不在东财行业里，也不在同花顺概念成分表里",
            }

        out_days: list[dict[str, Any]] = []
        for day in dates:
            picked: list[dict[str, Any]] = []
            for code, row in pools[day].items():
                if row.get("state") != "zt":
                    continue
                if by_industry:
                    if str(row.get("industry") or "").strip() != name:
                        continue
                elif code not in members:
                    continue
                picked.append({
                    "symbol": self._full_symbol(code),
                    "name": row.get("name"),
                    "boards": int(row.get("boards") or 0),
                    "first_seal": row.get("first_seal"),
                    "last_seal": row.get("last_seal"),
                    "seal_yi": row.get("seal_yi"),
                    "break_count": int(row.get("break_count") or 0),
                    "change_pct": row.get("change_pct"),
                    "turnover_pct": row.get("turnover_pct"),
                })
            picked.sort(
                key=lambda x: (
                    -x["boards"],
                    x["first_seal"] or "99:99",
                    -(x["seal_yi"] or 0.0),
                    x["symbol"],
                )
            )
            out_days.append({"date": day.isoformat(), "count": len(picked), "rows": picked[:limit]})

        return {
            "state": "ok",
            "plate": name,
            "kind": "industry" if by_industry else "concept",
            "as_of": dates[-1].isoformat(),
            "days": out_days,
            "source": "em_ztpool",
        }

    @staticmethod
    def _median(vals: list[float]) -> float | None:
        if not vals:
            return None
        ordered = sorted(vals)
        mid = len(ordered) // 2
        if len(ordered) % 2:
            return round(ordered[mid], 2)
        return round((ordered[mid - 1] + ordered[mid]) / 2.0, 2)

    def summary(self, as_of: date | None = None, *, top: int = 20) -> dict[str, Any]:
        """总结池：当日龙虎榜净买入前 N 的票，附竞价/开盘拉升/封板口径，供复盘找因子。

        行内字段全部来自当日已收盘数据（日线 + 涨停池 + 龙虎榜），不做任何实时推断：
        - gap_pct     开盘价相对昨收（≈竞价定格后的开盘位置）
        - lift_pct    开盘价 → 当日最高，即「开盘后往上拉了多少点」
        - close_pct   昨收 → 收盘
        """
        dates = self.partition_dates(as_of, limit=2)
        empty_stats = {
            "count": 0,
            "limit_up": 0,
            "sealed_rate": None,
            "avg_gap_pct": None,
            "avg_lift_pct": None,
            "avg_close_pct": None,
            "net_yi_sum": 0.0,
        }
        if not dates:
            return {
                "as_of": None,
                "prev_trade_date": None,
                "top": top,
                "rows": [],
                "stats": empty_stats,
                "quality": {"cutoff": "10:00", "count": 0, "rows": []},
                "source": "lhb",
            }
        day = dates[0]
        prev = dates[1] if len(dates) > 1 else None
        window = self._load_window_with_tail(day, dates)

        def _index(frame: pl.DataFrame) -> dict[str, dict[str, Any]]:
            if frame.is_empty():
                return {}
            return {str(r["symbol"]): r for r in frame.to_dicts()}

        today = _index(window.filter(pl.col("date") == day)) if not window.is_empty() else {}
        prevs = (
            _index(window.filter(pl.col("date") == prev))
            if prev is not None and not window.is_empty()
            else {}
        )
        pool = self._limit_pool(day)
        labels = self._kpl_labels(day)

        rows: list[dict[str, Any]] = []
        for it in self._lhb_rows(day, top=top):
            sym = it["symbol"]
            t = today.get(sym) or {}
            p = prevs.get(sym) or {}
            prev_close = _as_float(p.get("close"))
            open_px = _as_float(t.get("open"))
            high = _as_float(t.get("high"))
            close_px = _as_float(t.get("close"))
            gap = (open_px / prev_close - 1.0) * 100.0 if prev_close and open_px else None
            lift = (high / open_px - 1.0) * 100.0 if open_px and high else None
            close_pct = (
                (close_px / prev_close - 1.0) * 100.0
                if prev_close and close_px
                else _as_float(it.get("change_pct"))
            )
            seal = pool.get(sym.split(".")[0]) or {}
            lab = labels.get(sym) or {}
            rows.append(
                {
                    "symbol": sym,
                    "name": it["name"],
                    "net_yi": it["net_yi"],
                    "buy_yi": it.get("buy_yi"),
                    "sell_yi": it.get("sell_yi"),
                    "explain": it.get("explain") or "",
                    "turnover_pct": it.get("turnover_pct"),
                    "circ_yi": it.get("circ_yi") or _as_float(t.get("float_cap_yi")),
                    "gap_pct": round(gap, 2) if gap is not None else None,
                    "lift_pct": round(lift, 2) if lift is not None else None,
                    "close_pct": round(close_pct, 2) if close_pct is not None else None,
                    "open": open_px,
                    "high": high,
                    "close": close_px if close_px is not None else it.get("close"),
                    "pool_state": seal.get("state") if seal else None,
                    "first_seal": seal.get("first_seal"),
                    "last_seal": seal.get("last_seal"),
                    "break_count": seal.get("break_count"),
                    "plate": lab.get("plate") or t.get("plate"),
                    "plates": lab.get("plates") or [],
                }
            )

        limit_up = sum(1 for r in rows if r["pool_state"] == "zt")
        gaps = [r["gap_pct"] for r in rows if r["gap_pct"] is not None]
        lifts = [r["lift_pct"] for r in rows if r["lift_pct"] is not None]
        closes = [r["close_pct"] for r in rows if r["close_pct"] is not None]
        stats = {
            "count": len(rows),
            "limit_up": limit_up,
            "sealed_rate": round(limit_up / len(rows) * 100.0, 1) if rows else None,
            "avg_gap_pct": round(sum(gaps) / len(gaps), 2) if gaps else None,
            "avg_lift_pct": round(sum(lifts) / len(lifts), 2) if lifts else None,
            "avg_close_pct": round(sum(closes) / len(closes), 2) if closes else None,
            # 新股/次日无涨跌幅的票能把均值拉飞（曾出现 +372% 的上市首日），
            # 所以页面默认看中位数；均值只留作参考。
            "median_gap_pct": self._median(gaps),
            "median_lift_pct": self._median(lifts),
            "median_close_pct": self._median(closes),
            "new_listing": sum(1 for r in rows if (r["gap_pct"] is None and (r["close_pct"] or 0) > 30)),
            "net_yi_sum": round(sum(r["net_yi"] or 0.0 for r in rows), 2),
        }

        # 盘后精选：当天收盘封住、首封在 10:00 前、且封住后一次都没炸板的高质量封板。
        # 池子用当日涨停池全量（不只是龙虎榜上榜票），字段和 rows 同一套口径。
        quality_rows: list[dict[str, Any]] = []
        for code, rec in pool.items():
            if rec.get("state") != "zt":
                continue
            first_seal = rules.parse_hhmm(rec.get("first_seal"))
            if first_seal is None or first_seal > "10:00":
                continue
            if int(rec.get("break_count") or 0) != 0:
                continue
            sym = self._full_symbol(str(code))
            t = today.get(sym) or {}
            p = prevs.get(sym) or {}
            prev_close = _as_float(p.get("close"))
            open_px = _as_float(t.get("open"))
            high = _as_float(t.get("high"))
            close_px = _as_float(t.get("close"))
            gap = (open_px / prev_close - 1.0) * 100.0 if prev_close and open_px else None
            lift = (high / open_px - 1.0) * 100.0 if open_px and high else None
            close_pct = (
                (close_px / prev_close - 1.0) * 100.0
                if prev_close and close_px
                else _as_float(rec.get("change_pct"))
            )
            lab = labels.get(sym) or {}
            seal_yi = _as_float(rec.get("seal_yi"))
            circ_yi = _as_float(rec.get("circ_yi")) or _as_float(t.get("float_cap_yi"))
            quality_rows.append(
                {
                    "symbol": sym,
                    "name": rec.get("name") or t.get("name") or sym,
                    "boards": rec.get("boards"),
                    "first_seal": first_seal,
                    "last_seal": rec.get("last_seal"),
                    "break_count": 0,
                    "seal_yi": seal_yi,
                    "seal_ratio_pct": (
                        round(seal_yi / circ_yi * 100.0, 2)
                        if seal_yi is not None and circ_yi
                        else None
                    ),
                    "turnover_pct": rec.get("turnover_pct"),
                    "circ_yi": circ_yi,
                    "gap_pct": round(gap, 2) if gap is not None else None,
                    "lift_pct": round(lift, 2) if lift is not None else None,
                    "close_pct": round(close_pct, 2) if close_pct is not None else None,
                    "plate": lab.get("plate") or t.get("plate"),
                    "plates": lab.get("plates") or [],
                    "industry": rec.get("industry"),
                }
            )
        quality_rows.sort(
            key=lambda r: (
                r["first_seal"] or "99:99",
                -(r["boards"] or 0),
                -(r["seal_yi"] or 0.0),
                r["symbol"],
            )
        )
        quality = {
            "cutoff": "10:00",
            "count": len(quality_rows),
            "rows": quality_rows,
        }
        return {
            "as_of": day.isoformat(),
            "prev_trade_date": prev.isoformat() if prev else None,
            "top": top,
            "rows": rows,
            "stats": stats,
            "quality": quality,
            "source": "lhb",
        }

    def _limit_pool(self, day: date) -> dict[str, dict[str, Any]]:
        """东财涨停池/炸板池（首封时间、炸板次数）；失败返回空字典。"""
        if self._zt_store is None:
            self._zt_store = ztpool.LimitPoolStore(self.repo.store.data_dir)
        try:
            return self._zt_store.load(day) or {}
        except Exception as e:  # noqa: BLE001
            logger.warning("龙头战法: 涨停池读取失败: %s", e)
            return {}

    def _first_to_second(
        self,
        today_rows: list[dict[str, Any]],
        *,
        as_of: date,
        main_plate: str | None,
        top_plates: list[str],
        window: pl.DataFrame | None = None,
        prev_date: date | None = None,
    ) -> dict[str, Any]:
        """低位首板：昨日没涨停、今天冲板的票（收盘封住 / 封过又炸 / 摸板没封）。"""
        pool = [
            r
            for r in today_rows
            if (r["status"] == "limit_up" and r["boards"] == 1)
            or (r["status"] == "broken" and r["prev_boards"] == 0)
        ]
        lp = self._limit_pool(as_of)
        # 东财池已经给了首封时间与炸板次数，就不再扫分钟线（108 只扫一遍要多花 1~2 秒）；
        # 只有涨停池取不到时才回退到分钟线状态机。
        features: dict[str, dict[str, Any]] = {}
        if not lp:
            prices = {r["symbol"]: float(r["limit_price"]) for r in pool if r.get("limit_price")}
            features = self._seal_break_map([r["symbol"] for r in pool], as_of, prices)
        prev_info: dict[str, dict[str, Any]] = {}
        if window is not None and prev_date is not None:
            prev_info = {
                str(r["symbol"]): r
                for r in window.filter(pl.col("date") == prev_date).to_dicts()
            }
        items = []
        for r in pool:
            f = features.get(r["symbol"]) or {}
            sealed_now = r["status"] == "limit_up"
            code = str(r["symbol"]).split(".")[0]
            zt = lp.get(code) or {}
            breaks = int(zt.get("break_count") or f.get("break_count") or 0)
            # 没封住就不给首封分（否则摸过板的票会靠首封维度虚高）；
            # 注意：先定 first_seal 再打分，否则东财给的首封时间到不了评分里（首封 35 分白丢）。
            first_seal = (
                r.get("first_seal") or zt.get("first_seal") or f.get("first_seal")
                if sealed_now
                else None
            )
            scored = rules.score_first_to_second(
                {**r, "first_seal": first_seal}, main_plate, top_plates
            )
            pv = prev_info.get(r["symbol"]) or {}
            prev_state = (
                "limit_up"
                if pv.get("is_limit_up")
                else ("broken" if pv.get("is_broken") else "flat")
            )
            prev_change = self._num(pv.get("change_pct_calc"))
            prev_close = self._num(pv.get("close"))
            open_px = self._num(r.get("open"))
            gap = (open_px / prev_close - 1.0) * 100.0 if open_px and prev_close else None
            circ = self._num(r.get("circ_yi"))
            seal_yi = self._num(r.get("seal_yi"))
            seal_ratio_pct = seal_yi / circ * 100.0 if seal_yi is not None and circ else None
            row = {
                **r,
                **scored,
                "open_pct": None if gap is None else round(gap, 2),
                "pattern": rules.limit_pattern(
                    prev_state=prev_state,
                    prev_change=prev_change,
                    gap_pct=gap,
                    first_seal=first_seal,
                    break_count=breaks,
                    seal_ratio_pct=seal_ratio_pct,
                ),
                "sealed_now": sealed_now,
                "first_seal": first_seal,
                "touched_limit": bool(f.get("touched") or zt.get("first_seal")),
                "touch_time": zt.get("first_seal") or f.get("touch_time"),
                "first_break_time": f.get("first_break_time"),
                "break_count": breaks,
                "last_seal": zt.get("last_seal"),
                "pool_state": zt.get("state"),
            }
            items.append(row)
        items.sort(key=lambda x: (x.get("first_seal") or "99:99", -x["score"], x["symbol"]))
        sealed = sum(1 for i in items if i["sealed_now"])
        return {
            "main_plate": main_plate,
            "items": items[:120],
            "total": sealed,
            "opened": len(items) - sealed,
            "grade_strong": rules.GRADE_STRONG,
            "grade_mid": rules.GRADE_MID,
            "coverage_min": rules.COVERAGE_MIN,
        }
