"""板块轮动 · 每日龙头（rotation_leaders）单测。

只测纯聚合逻辑：涨停池与概念成分都打桩，不发网络、不读 parquet。
"""

from __future__ import annotations

from datetime import date

from app.custom.longtou.service import LongtouService

DAY1 = date(2026, 12, 4)
DAY2 = date(2026, 12, 7)


def _svc(pools: dict[date, dict[str, dict]], concepts: dict[str, set[str]] | None = None):
    svc = object.__new__(LongtouService)
    svc.partition_dates = lambda as_of=None, limit=10: sorted(pools)[:limit]  # type: ignore[method-assign]
    svc._limit_pool = lambda day: pools.get(day, {})  # type: ignore[method-assign]
    svc._concept_members = lambda: concepts or {}  # type: ignore[method-assign]
    return svc


def _row(**kw):
    base = {
        "name": "样本",
        "state": "zt",
        "industry": "汽车零部",
        "boards": 1,
        "first_seal": "09:35",
        "last_seal": "09:35",
        "seal_yi": 1.0,
        "break_count": 0,
        "change_pct": 10.0,
        "turnover_pct": 5.0,
    }
    base.update(kw)
    return base


def test_industry_path_ranks_by_boards_then_first_seal_then_seal() -> None:
    pools = {
        DAY1: {
            "000001": _row(name="三连板", boards=3, first_seal="10:00"),
            "000002": _row(name="早封首板", boards=1, first_seal="09:31"),
            "000003": _row(name="晚封首板", boards=1, first_seal="13:20"),
            "000004": _row(name="炸板", state="zb"),
        },
        DAY2: {"000005": _row(name="二板", boards=2, first_seal="09:25")},
    }
    out = _svc(pools).rotation_leaders("汽车零部", days=5, top=2)
    assert out["state"] == "ok"
    assert out["kind"] == "industry"
    assert [d["date"] for d in out["days"]] == [DAY1.isoformat(), DAY2.isoformat()]
    first = out["days"][0]
    assert first["count"] == 3
    assert [r["name"] for r in first["rows"]] == ["三连板", "早封首板"]
    assert out["days"][1]["rows"][0]["name"] == "二板"


def test_concept_path_matches_six_digit_codes() -> None:
    pools = {
        DAY1: {
            "300047": _row(name="天源迪科", industry="软件服务", boards=2),
            "600000": _row(name="不相干", industry="银行"),
        }
    }
    concepts = {"机器人概念": {"300047.SZ"}}
    out = _svc(pools, concepts).rotation_leaders("机器人概念", days=5)
    assert out["kind"] == "concept"
    assert out["days"][0]["count"] == 1
    row = out["days"][0]["rows"][0]
    assert row["symbol"] == "300047.SZ"
    assert row["name"] == "天源迪科"


def test_unknown_plate_returns_hint() -> None:
    pools = {DAY1: {"000001": _row()}}
    out = _svc(pools, {}).rotation_leaders("不存在的板块", days=5)
    assert out["state"] == "unknown"
    assert out["days"] == []
    assert "行业" in (out["hint"] or "")


def test_empty_plate_returns_empty_state() -> None:
    out = _svc({DAY1: {}}).rotation_leaders("  ", days=5)
    assert out["state"] == "empty"
