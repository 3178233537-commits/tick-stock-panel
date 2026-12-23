"""竞价擒龙 · 按「打板持有」打法重放（hold_record）单测。

只测交易规则：10:00 前没封板当日走、封住后每天 9:35 前封板继续持有、
最多 5 个交易日；分钟线、日线、竞价名单全部打桩。
"""

from __future__ import annotations

from datetime import date

import polars as pl

from app.custom.longtou.service import LongtouService

D0 = date(2026, 1, 5)
D1 = date(2026, 1, 6)
D2 = date(2026, 1, 7)
D3 = date(2026, 1, 8)


def _bar(day: date, *, open_: float, close: float, prev_close: float) -> dict:
    return {
        "date": day,
        "symbol": "000001.SZ",
        "name": "样本",
        "open": open_,
        "close": close,
        "raw_close": prev_close,
        "high": max(open_, close),
        "low": min(open_, close),
        "volume": 1e7,
        "amount": 1e8,
        "turnover_rate": 5.0,
        "float_shares": 1e9,
        "lu_streak": 1,
        "is_limit_up": False,
        "is_broken": False,
    }


def _window() -> pl.DataFrame:
    return pl.DataFrame(
        [
            # raw_close 存的是「当日未复权收盘」，涨停价要用前一交易日的它来算
            _bar(D0, open_=10.0, close=10.0, prev_close=10.0),
            _bar(D1, open_=10.0, close=11.0, prev_close=11.0),
            _bar(D2, open_=11.2, close=11.2, prev_close=11.2),
            _bar(D3, open_=11.3, close=11.3, prev_close=11.3),
        ]
    )


def _svc(*, day1_bars: list[dict], day2_bars: list[dict]) -> LongtouService:
    svc = object.__new__(LongtouService)
    svc._record_cache = {}
    rec = {
        "state": "ok",
        "as_of": D3.isoformat(),
        "days": 1,
        "rows": [
            {
                "date": D1.isoformat(),
                "picks": [
                    {
                        "symbol": "000001.SZ",
                        "name": "样本",
                        "plate": "测试",
                        "boards": 1,
                        "gap_pct": 6.0,
                        "entry_price": 10.0,
                        "unbuyable": False,
                    }
                ],
            }
        ],
    }
    svc.qinlong_record = lambda as_of=None, days=40: rec  # type: ignore[method-assign]
    svc.partition_dates = lambda as_of=None, limit=140: [D0, D1, D2, D3]  # type: ignore[method-assign]
    svc._load_window_with_tail = lambda as_of, dates: _window()  # type: ignore[method-assign]
    svc._limit_pool = lambda day: {}  # type: ignore[method-assign]
    svc._min5_bars = lambda symbols: {  # type: ignore[method-assign]
        "000001.SZ": {D1.isoformat(): day1_bars, D2.isoformat(): day2_bars}
    }
    svc._num = lambda v: None if v is None else float(v)  # type: ignore[method-assign]
    return svc


def _b(t: str, *, open_: float, high: float, close: float) -> dict:
    return {"t": t, "open": open_, "high": high, "low": min(open_, close), "close": close}


def test_exits_same_day_when_not_sealed_by_ten() -> None:
    svc = _svc(
        day1_bars=[
            _b("09:35", open_=10.0, high=10.2, close=10.1),
            _b("09:45", open_=10.1, high=10.4, close=10.3),
            _b("10:00", open_=10.3, high=10.5, close=10.2),
        ],
        day2_bars=[],
    )
    out = svc.hold_record(days=5)
    trade = out["trades"][0]
    assert trade["reason"] == "10点前没封板"
    assert trade["exit_price"] == 10.2
    assert trade["ret"] == 2.0
    assert trade["days_held"] == 1
    assert trade["approx"] is False


def test_holds_when_sealed_then_exits_at_935() -> None:
    svc = _svc(
        day1_bars=[
            _b("09:35", open_=10.0, high=10.6, close=10.5),
            _b("09:50", open_=10.5, high=11.0, close=11.0),
            _b("10:00", open_=11.0, high=11.0, close=11.0),
        ],
        day2_bars=[
            _b("09:35", open_=11.2, high=11.3, close=11.1),
            _b("09:45", open_=11.1, high=11.2, close=11.0),
        ],
    )
    out = svc.hold_record(days=5)
    trade = out["trades"][0]
    assert trade["sealed_days"] == 1
    assert trade["reason"] == "9:35 前没封板"
    assert trade["exit_date"] == D2.isoformat()
    assert trade["exit_price"] == 11.1
    assert trade["ret"] == 11.0
    assert trade["days_held"] == 2


def test_skips_unbuyable_picks() -> None:
    svc = _svc(day1_bars=[], day2_bars=[])
    rec = svc.qinlong_record()
    rec["rows"][0]["picks"][0]["unbuyable"] = True
    out = svc.hold_record(days=5)
    assert out["trades"] == []
    assert out["skipped"] == 1
    assert out["stats"] is None
