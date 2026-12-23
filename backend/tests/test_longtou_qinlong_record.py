"""竞价擒龙 · 战绩重放（qinlong_record）单测。

只测“重放 → 收益”这条链路：竞价特征、日线窗口、自由流通全部打桩，
不发网络、不读 parquet；真实数据口径由页面冒烟验证。
"""

from __future__ import annotations

from datetime import date

import polars as pl

from app.custom.longtou.service import LongtouService, _curve_stats

DAY1 = date(2026, 1, 5)
DAY2 = date(2026, 1, 6)
DAY3 = date(2026, 1, 7)


def _bar(day: date, symbol: str, *, open_: float, close: float, prev_close: float, **kw) -> dict:
    base = {
        "date": day,
        "symbol": symbol,
        "name": "样本",
        "open": open_,
        "close": close,
        "raw_close": prev_close,
        "high": max(open_, close),
        "low": min(open_, close),
        "volume": 5e7,
        "amount": 5e8,
        "turnover_rate": 5.0,
        "float_shares": 1e9,
        "lu_streak": 1,
        "is_limit_up": False,
        "is_broken": False,
        "change_pct_calc": (close / prev_close - 1.0) * 100.0,
        "plate": "测试板块",
    }
    base.update(kw)
    return base


def _window() -> pl.DataFrame:
    rows = [
        _bar(DAY1, "000001.SZ", open_=10.0, close=11.0, prev_close=10.0, is_limit_up=True, lu_streak=1),
        _bar(DAY1, "000002.SZ", open_=10.0, close=11.0, prev_close=10.0, is_limit_up=True, lu_streak=2),
        _bar(DAY2, "000001.SZ", open_=11.0, close=12.1, prev_close=11.0, is_limit_up=True),
        _bar(DAY2, "000002.SZ", open_=11.5, close=11.6, prev_close=11.0),
        _bar(DAY3, "000001.SZ", open_=12.5, close=12.0, prev_close=12.1),
        _bar(DAY3, "000002.SZ", open_=10.5, close=10.9, prev_close=11.6),
    ]
    return pl.DataFrame(rows)


def _feat(*, gap: float, price: float, prev_close: float) -> dict:
    return {
        "prev_close": prev_close,
        "auc_price": price,
        "matched_hand": 1e6,
        "auc_amount": 1.166e9,
        "last_time": "09:24:57",
        "late_rise": 0.0,
        "cancel_ratio": 0.2,
    }


def _svc(feats: dict[str, dict]) -> LongtouService:
    svc = object.__new__(LongtouService)
    svc._record_cache = {}
    svc.resolve_as_of = lambda as_of=None: DAY3  # type: ignore[method-assign]
    svc._auction_days = lambda: [DAY2.isoformat(), DAY1.isoformat()]  # type: ignore[method-assign]
    svc.partition_dates = lambda as_of=None, limit=90: [DAY3, DAY2, DAY1]  # type: ignore[method-assign]
    svc._load_window_with_tail = lambda as_of, dates: _window()  # type: ignore[method-assign]
    svc._auction_features = lambda day: feats if day == DAY2 else {}  # type: ignore[method-assign]
    svc._ensure_free_float = lambda symbols, day=None: None  # type: ignore[method-assign]
    svc._cap_shares = lambda symbol, float_shares: (1e9, "float")  # type: ignore[method-assign]
    svc._num = lambda v: None if v is None else float(v)  # type: ignore[method-assign]
    return svc


def test_curve_stats_compounds_and_measures_drawdown() -> None:
    out = _curve_stats([10.0, -10.0])
    assert out["days"] == 2
    assert out["cum_ret"] == -1.0
    assert out["max_drawdown"] == -10.0
    assert out["win_rate"] == 50.0


def test_record_uses_open_price_and_next_day_exit() -> None:
    feats = {
        "000001.SZ": _feat(gap=6.0, price=11.66, prev_close=11.0),
        "000002.SZ": _feat(gap=3.0, price=11.33, prev_close=11.0),
    }
    out = _svc(feats).qinlong_record(days=5)
    assert out["state"] == "ok"
    assert out["days"] == 1
    row = out["rows"][0]
    assert row["picked"] == 1  # 3% 高开被闸门挡掉
    pick = row["picks"][0]
    assert pick["symbol"] == "000001.SZ"
    assert pick["entry_price"] == 11.0  # 成交价 = 开盘价，不是竞价快照的 11.66
    assert pick["ret_next_open"] == 13.64
    assert pick["ret_next_close"] == 9.09
    assert pick["ret_day"] == 10.0
    assert pick["unbuyable"] is False
    assert out["stats"]["picks"] == 1
    assert out["stats"]["pick_win_rate"] == 100.0
    assert out["stats"]["cum_ret"] == 13.64
    assert out["stats"]["unbuyable"] == 0


def test_record_flags_limit_up_open_as_unbuyable() -> None:
    feats = {"000001.SZ": _feat(gap=10.0, price=12.1, prev_close=11.0)}
    out = _svc(feats).qinlong_record(days=5)
    pick = out["rows"][0]["picks"][0]
    assert pick["limit_pct"] == 10.0
    assert pick["unbuyable"] is True
    assert out["stats"]["unbuyable"] == 1
    assert out["stats"]["buyable"]["picks"] == 0


def test_record_is_cached_between_calls() -> None:
    feats = {"000001.SZ": _feat(gap=6.0, price=11.66, prev_close=11.0)}
    svc = _svc(feats)
    first = svc.qinlong_record(days=5)
    calls = {"n": 0}
    svc._auction_features = lambda day: calls.__setitem__("n", calls["n"] + 1) or {}  # type: ignore[method-assign]
    second = svc.qinlong_record(days=5)
    assert calls["n"] == 0  # 命中缓存，没有再扫一遍
    assert second == first
