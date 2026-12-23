from __future__ import annotations

from datetime import date

import polars as pl

from app.custom.longtou import dome
from app.custom.longtou.service import LongtouService

_DAY = date(2026, 12, 16)
_PREV = date(2026, 12, 15)


def _window() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [_PREV, _DAY, _PREV, _DAY, _DAY],
            "symbol": ["600376.SH", "600376.SH", "603933.SH", "603933.SH", "600000.SH"],
            "name": ["首开股份", "首开股份", "睿能科技", "睿能科技", "浦发银行"],
            "open": [8.0, 8.4, 10.0, 10.2, 9.0],
            "high": [8.2, 9.24, 10.5, 11.0, 9.3],
            "close": [8.0, 9.24, 10.0, 10.45, 9.1],
            "float_cap_yi": [100.0, 100.0, 50.0, 50.0, 300.0],
            "plate": ["房地产", "房地产", "半导体", "半导体", "银行"],
        }
    )


def _pool() -> dict[str, dict]:
    return {
        "600376": {
            "state": "zt",
            "name": "首开股份",
            "first_seal": "09:25:01",
            "last_seal": "09:25:01",
            "break_count": 0,
            "boards": 3,
            "seal_yi": 0.93,
            "circ_yi": 100.0,
            "turnover_pct": 2.1,
            "change_pct": 10.0,
            "industry": "房地产",
        },
        "603933": {
            "state": "zt",
            "name": "睿能科技",
            "first_seal": "09:54:30",
            "last_seal": "09:54:30",
            "break_count": 0,
            "boards": 1,
            "seal_yi": 0.5,
            "circ_yi": 50.0,
            "turnover_pct": 4.5,
            "change_pct": 10.0,
            "industry": "半导体",
        },
        "600000": {
            "state": "zt",
            "name": "浦发银行",
            "first_seal": "09:30:00",
            "last_seal": "10:20:00",
            "break_count": 2,
            "boards": 1,
            "seal_yi": 1.0,
            "circ_yi": 300.0,
            "turnover_pct": 1.0,
            "change_pct": 10.0,
            "industry": "银行",
        },
        "002045": {
            "state": "zt",
            "name": "国光电器",
            "first_seal": "10:30:00",
            "last_seal": "10:30:00",
            "break_count": 0,
            "boards": 1,
            "seal_yi": 0.4,
            "circ_yi": 40.0,
            "turnover_pct": 3.0,
            "change_pct": 10.0,
            "industry": "消费电子",
        },
        "000001": {
            "state": "zb",
            "name": "平安银行",
            "first_seal": "09:31:00",
            "last_seal": None,
            "break_count": 1,
            "boards": 1,
            "seal_yi": 0.2,
            "circ_yi": 800.0,
            "turnover_pct": 5.0,
            "change_pct": 4.0,
            "industry": "银行",
        },
    }


def _service() -> LongtouService:
    svc = object.__new__(LongtouService)
    svc.partition_dates = lambda as_of=None, limit=2: [_DAY, _PREV]  # type: ignore[method-assign]
    svc._load_window_with_tail = lambda *args, **kwargs: _window()  # type: ignore[method-assign]
    svc._limit_pool = lambda day: _pool()  # type: ignore[method-assign]
    svc._kpl_labels = lambda day: {  # type: ignore[method-assign]
        "600376.SH": {"plate": "房地产", "plates": ["房地产", "物业管理"]},
        "603933.SH": {"plate": "半导体", "plates": ["半导体"]},
    }
    svc._lhb_rows = lambda day, top=20: [  # type: ignore[method-assign]
        {
            "symbol": "600376.SH",
            "name": "首开股份",
            "net_yi": 2.0,
            "buy_yi": 3.0,
            "sell_yi": 1.0,
            "explain": "日涨幅偏离值达7%",
            "turnover_pct": 2.1,
            "circ_yi": 100.0,
            "change_pct": 10.0,
        }
    ]
    return svc


def test_summary_quality_keeps_only_early_seal_without_breaks() -> None:
    out = _service().summary(_DAY, top=30)
    quality = out["quality"]
    assert quality["cutoff"] == "10:00"
    assert quality["count"] == 2
    symbols = [r["symbol"] for r in quality["rows"]]
    # 10:30 首封、炸板过的、收盘没封住的全部剔除；按首封时间早晚排序
    assert symbols == ["600376.SH", "603933.SH"]
    first = quality["rows"][0]
    assert first["name"] == "首开股份"
    assert first["boards"] == 3
    assert first["first_seal"] == "09:25"
    assert first["break_count"] == 0
    assert first["seal_yi"] == 0.93
    assert first["seal_ratio_pct"] == 0.93
    # 竞价 = 开盘/昨收-1，拉升 = 最高/开盘-1
    assert first["gap_pct"] == 5.0
    assert first["lift_pct"] == 10.0
    assert first["plate"] == "房地产"
    assert first["plates"] == ["房地产", "物业管理"]


def test_summary_quality_empty_when_no_dates() -> None:
    svc = object.__new__(LongtouService)
    svc.partition_dates = lambda as_of=None, limit=2: []  # type: ignore[method-assign]
    out = svc.summary(None, top=30)
    assert out["quality"] == {"cutoff": "10:00", "count": 0, "rows": []}


def test_dome_board_adds_full_symbol_for_wpqc(monkeypatch) -> None:
    monkeypatch.setattr(
        dome,
        "load_wpqc",
        lambda: {
            "day": "2026-12-16",
            "ts": 1765880000,
            "rows": [
                {
                    "code": "002579",
                    "name": "中京电子",
                    "tag": "首板",
                    "plate": "PCB",
                    "change_pct": 9.98,
                    "qc_wan": 23032.9,
                }
            ],
        },
    )
    monkeypatch.setattr(dome, "load_bkjj_bid", lambda: [])
    svc = object.__new__(LongtouService)
    svc.resolve_as_of = lambda as_of=None: _DAY  # type: ignore[method-assign]
    svc._dome_cache = None
    out = svc.dome_board(_DAY)
    row = out["wpqc"]["rows"][0]
    assert row["code"] == "002579"
    assert row["symbol"] == "002579.SZ"
    assert out["wpqc"]["count"] == 1
