"""断板接力的历史基准率（`_relay_base_rate`）。"""

from __future__ import annotations

from datetime import date

import polars as pl

from app.custom.longtou.service import LongtouService


def _svc() -> LongtouService:
    """只测纯计算，不接 repo。"""
    return LongtouService.__new__(LongtouService)


def _window(rows: list[tuple[str, str, str, int, bool]]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [date.fromisoformat(r[0]) for r in rows],
            "symbol": [r[1] for r in rows],
            "plate": [r[2] for r in rows],
            "lu_streak": [r[3] for r in rows],
            "is_limit_up": [r[4] for r in rows],
        }
    )


def test_base_rate_counts_plate_relay() -> None:
    # d1: A 在 X 板块 3 板涨停、B 在 Y 板块 2 板涨停
    # d2: C 在 X 板块涨停（A 断板 → 成功接力）；Y 板块无人涨停（B 断板 → 失败）
    window = _window(
        [
            ("2026-11-30", "A", "X", 3, True),
            ("2026-11-30", "B", "Y", 2, True),
            ("2026-12-01", "C", "X", 1, True),
            ("2026-12-01", "D", "Z", 1, True),
        ]
    )
    out = _svc()._relay_base_rate(window, days=20)
    assert out["days"] == 2
    assert out["samples"] == 2
    assert out["success"] == 1
    assert out["rate"] == 50.0
    # 只有 A 是 3 板及以上
    assert out["high_samples"] == 1
    assert out["high_success"] == 1
    assert out["high_rate"] == 100.0


def test_base_rate_ignores_still_limit_and_first_board() -> None:
    window = _window(
        [
            ("2026-11-30", "A", "X", 4, True),
            ("2026-11-30", "B", "Y", 1, True),  # 首板断板不计入
            ("2026-12-01", "A", "X", 5, True),  # 连板没断
            ("2026-12-01", "C", "Y", 1, True),
        ]
    )
    out = _svc()._relay_base_rate(window, days=20)
    assert out["samples"] == 0
    assert out["rate"] is None
    assert out["high_rate"] is None


def test_base_rate_handles_empty_and_missing_columns() -> None:
    assert _svc()._relay_base_rate(pl.DataFrame(), days=20)["samples"] == 0
    partial = pl.DataFrame({"date": [date(2026, 12, 1)], "symbol": ["A"]})
    assert _svc()._relay_base_rate(partial, days=20)["rate"] is None


def test_base_rate_respects_days_window() -> None:
    rows: list[tuple[str, str, str, int, bool]] = []
    # 连续 10 个交易日：每天一只 3 板股断板，次日同板块都有人涨停
    for i in range(10):
        rows.append((f"2026-11-{i + 2:02d}", f"S{i}", "X", 3, True))
        rows.append((f"2026-11-{i + 3:02d}", f"N{i}", "X", 1, True))
    window = _window(rows)
    out = _svc()._relay_base_rate(window, days=3)
    assert out["days"] == 4
    assert out["samples"] <= 3
    assert out["rate"] == 100.0


def test_verify_counts_next_day_hits() -> None:
    # d1: A(X,3板) 涨停；d2: A 断板、C(X,1板) 接力涨停；d3: C 继续涨停
    window = _window(
        [
            ("2026-11-27", "A", "X", 3, True),
            ("2026-11-30", "C", "X", 1, True),
            ("2026-12-01", "C", "X", 2, True),
        ]
    )
    out = _svc()._relay_verify(window, days=20)
    assert out["events"] == 1
    assert out["top_hits"] == 1
    assert out["top_rate"] == 100.0
    assert out["any_rate"] == 100.0


def test_verify_misses_when_candidate_fails_next_day() -> None:
    window = _window(
        [
            ("2026-11-27", "A", "X", 3, True),
            ("2026-11-30", "C", "X", 1, True),
            ("2026-12-01", "Z", "Y", 1, True),  # 次日换板块，候选没接住
        ]
    )
    out = _svc()._relay_verify(window, days=20)
    assert out["events"] == 1
    assert out["top_hits"] == 0
    assert out["top_rate"] == 0.0


def test_verify_ignores_events_without_candidates() -> None:
    window = _window(
        [
            ("2026-11-27", "A", "X", 3, True),
            ("2026-11-30", "B", "Y", 1, True),  # X 板块当日没人涨停
            ("2026-12-01", "C", "Y", 1, True),
        ]
    )
    out = _svc()._relay_verify(window, days=20)
    assert out["events"] == 0
    assert out["top_rate"] is None


def _by_key(ev: list[dict]) -> dict[str, dict]:
    return {e["key"]: e for e in ev}


def test_evidence_marks_volume_out_and_early_break_as_distribution() -> None:
    ev, read = LongtouService._relay_evidence(
        {
            "today_change_pct": 1.2,
            "touched_limit": True,
            "volume_ratio": 2.3,
            "gap_to_limit_pct": 8.6,
            "break_phase": "open",
            "break_phase_label": "开盘",
            "prev_break_count": 0,
            "prev_first_seal": "09:25",
            "plate_health": -4,
            "plate_today_limit_up": 3,
            "plate_yday_limit_up": 7,
        },
        plate_max_today=2,
    )
    keys = _by_key(ev)
    assert keys["vol"]["tone"] == "bad"
    assert keys["phase"]["tone"] == "bad"
    assert keys["plate"]["tone"] == "bad"
    assert keys["gap"]["tone"] == "bad"
    assert "出货" in read


def test_evidence_marks_low_volume_late_break_as_washout() -> None:
    ev, read = LongtouService._relay_evidence(
        {
            "today_change_pct": -1.0,
            "touched_limit": True,
            "volume_ratio": 0.55,
            "gap_to_limit_pct": 2.4,
            "break_phase": "close",
            "break_phase_label": "尾盘",
            "prev_break_count": 0,
            "prev_first_seal": "09:32",
            "plate_health": 3,
            "plate_today_limit_up": 9,
            "plate_yday_limit_up": 6,
        },
        plate_max_today=4,
    )
    keys = _by_key(ev)
    assert keys["vol"]["tone"] == "good"
    assert keys["phase"]["tone"] == "good"
    assert keys["seal"]["tone"] == "good"
    assert "洗盘" in read


def test_evidence_flags_limit_down_without_touch() -> None:
    ev, read = LongtouService._relay_evidence(
        {
            "today_change_pct": -10.0,
            "touched_limit": False,
            "volume_ratio": 1.0,
            "gap_to_limit_pct": None,
            "break_phase": None,
            "plate_health": -2,
            "plate_today_limit_up": 5,
            "plate_yday_limit_up": 7,
        },
        plate_max_today=2,
    )
    keys = _by_key(ev)
    assert keys["today"]["tone"] == "bad"
    assert "跌停" in keys["today"]["value"]
    assert keys["gap"]["value"] == "全天没摸板"
    assert "没有资金尝试" in read


def test_evidence_missing_inputs_stay_neutral() -> None:
    ev, _ = LongtouService._relay_evidence({"touched_limit": False}, plate_max_today=0)
    keys = _by_key(ev)
    for key in ("today", "vol", "phase", "seal", "plate"):
        assert keys[key]["tone"] == "flat"
        assert keys[key]["note"]
    # 没摸板是确定性的利空，不该因为"缺数据"变中性
    assert keys["gap"]["tone"] == "bad"
