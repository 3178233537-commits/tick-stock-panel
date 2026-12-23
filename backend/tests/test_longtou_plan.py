"""思考台（次日剧本）的纯规则测试。"""

from __future__ import annotations

import pytest

from app.custom.longtou import plan


class TestBand:
    @pytest.mark.parametrize(
        ("boards", "band"),
        [(1, "low"), (2, "low"), (3, "mid"), (4, "mid"), (5, "high"), (9, "high")],
    )
    def test_band_of(self, boards: int, band: str) -> None:
        assert plan.band_of(boards) == band


class TestScenario:
    def test_one_word_uses_limit_ratio(self) -> None:
        # 主板 10%：9.8% 以上算一字
        assert plan.scenario_of(gap_pct=9.8, limit_pct=10.0) == "yizi"
        assert plan.scenario_of(gap_pct=9.5, limit_pct=10.0) == "gap_high"
        # 创业板 20%：10% 就不算一字
        assert plan.scenario_of(gap_pct=10.0, limit_pct=20.0) == "gap_high"
        assert plan.scenario_of(gap_pct=19.8, limit_pct=20.0) == "yizi"

    @pytest.mark.parametrize(
        ("gap", "key"),
        [(5.0, "gap_high"), (4.9, "gap_warm"), (0.0, "gap_warm"), (-0.1, "gap_low"),
         (-3.0, "gap_low"), (-3.1, "gap_deep")],
    )
    def test_gap_tiers(self, gap: float, key: str) -> None:
        assert plan.scenario_of(gap_pct=gap, limit_pct=10.0) == key

    def test_missing_gap_returns_none(self) -> None:
        assert plan.scenario_of(gap_pct=None) is None


class TestPlanRow:
    def test_without_auction_says_pending(self) -> None:
        row = plan.plan_row(boards=2, gap_pct=None)
        assert row["scenario"] is None
        assert row["action"] == "待竞价"
        assert "竞价" in row["note"]

    def test_low_band_deep_water_is_abandon(self) -> None:
        row = plan.plan_row(boards=1, gap_pct=-6.0)
        assert row["band"] == "low"
        assert row["action"] == "放弃"
        assert row["size"] == "0"

    def test_mid_band_warm_open_is_reseal(self) -> None:
        row = plan.plan_row(boards=4, gap_pct=2.0)
        assert row["action"] == "良性换手打回封"

    def test_high_band_one_word_is_no_chase(self) -> None:
        row = plan.plan_row(boards=6, gap_pct=10.0)
        assert row["action"] == "不追·防断板"
        assert row["size"] == "0"


class TestScenarios:
    def test_five_scenarios_with_prices(self) -> None:
        rows = plan.scenarios_for(boards=3, limit_pct=10.0, limit_price=11.0, prev_close=10.0)
        assert [r["scenario"] for r in rows] == list(plan.SCENARIOS)
        assert rows[0]["trigger"] == "涨停价 11.00"
        assert rows[0]["invalidate"] == "跌破 9.70（-3%）"

    def test_trigger_missing_without_prices(self) -> None:
        rows = plan.scenarios_for(boards=1)
        assert all(r["trigger"] is None and r["invalidate"] is None for r in rows)


class TestDecide:
    def test_all_checks_pass_is_go(self):
        out = plan.decide(
            band="low",
            scenario="gap_warm",
            gap_pct=2.0,
            vol_ratio48=2.0,
            amt_ratio_pct=1.0,
            plate_delta=1,
            is_leader=True,
            boards=1,
        )
        assert out["tier"] == "go"
        assert out["passed"] == 4
        assert all(c["pass"] for c in out["checks"])

    def test_disallowed_scenario_is_no_even_if_rich(self):
        # 高位一字：钱再多也不做（防断板），这是矩阵硬规则
        out = plan.decide(
            band="high",
            scenario="yizi",
            gap_pct=10.0,
            vol_ratio48=9.0,
            amt_ratio_pct=50.0,
            plate_delta=3,
            is_leader=True,
            boards=6,
        )
        assert out["tier"] == "no"
        assert out["checks"][0]["pass"] is False

    def test_two_checks_is_watch(self):
        out = plan.decide(
            band="mid",
            scenario="gap_warm",
            gap_pct=1.0,
            vol_ratio48=0.4,
            amt_ratio_pct=1.0,
            plate_delta=-2,
            is_leader=True,
            boards=3,
        )
        assert out["tier"] == "watch"
        assert out["passed"] == 2

    def test_missing_data_never_passes(self):
        out = plan.decide(
            band="low",
            scenario=None,
            gap_pct=None,
            vol_ratio48=None,
            amt_ratio_pct=None,
            plate_delta=None,
            is_leader=False,
            boards=1,
        )
        assert out["tier"] == "no"
        assert out["score"] == 0

    def test_missing_fund_data_is_unknown_not_fail(self):
        # 竞价量额一个都没取到：既不能说到位，也不能说不到位，界面要显示"未取到"
        out = plan.decide(
            band="low",
            scenario="gap_warm",
            gap_pct=2.0,
            vol_ratio48=None,
            amt_ratio_pct=None,
            plate_delta=1,
            is_leader=True,
            boards=1,
        )
        fund = next(c for c in out["checks"] if c["key"] == "fund")
        assert fund["status"] == "unknown"
        assert fund["pass"] is False
        assert fund["label"] == "资金未取到"
        assert out["missing"] == ["fund"]
        assert out["passed"] == 3

    def _decide(self, **over):
        base = {
            "band": "low",
            "scenario": "gap_warm",
            "gap_pct": 2.0,
            "vol_ratio48": 2.0,
            "amt_ratio_pct": 6.0,
            "plate_delta": 1,
            "is_leader": True,
            "boards": 1,
        }
        base.update(over)
        return plan.decide(**base)

    def test_extended_adds_three_checks(self):
        out = self._decide(
            prev_first_seal="09:25",
            prev_break_count=0,
            turnover_pct=8.0,
            peer_delta=0.5,
        )
        keys = [c["key"] for c in out["checks"]]
        assert keys == ["form", "fund", "plate", "role", "seal", "chase", "peer"]
        assert out["passed"] == 7
        assert out["tier"] == "go"
        assert out["missing"] == []

    def test_legacy_call_keeps_four_checks(self):
        out = self._decide()
        assert [c["key"] for c in out["checks"]] == ["form", "fund", "plate", "role"]

    def test_seal_check_three_states(self):
        ok = self._decide(prev_first_seal="09:32", prev_break_count=0)
        seal = next(c for c in ok["checks"] if c["key"] == "seal")
        assert seal["status"] == "pass"
        assert "09:32" in seal["value"]

        late = self._decide(prev_first_seal="14:35", prev_break_count=0)
        assert next(c for c in late["checks"] if c["key"] == "seal")["status"] == "fail"

        messy = self._decide(prev_first_seal="09:30", prev_break_count=4)
        assert next(c for c in messy["checks"] if c["key"] == "seal")["status"] == "fail"

        unknown = self._decide(turnover_pct=8.0)
        assert next(c for c in unknown["checks"] if c["key"] == "seal")["status"] == "unknown"

    def test_chase_check_turnover_band(self):
        for value, expect in ((8.0, "pass"), (1.0, "fail"), (60.0, "fail"), (2.0, "unknown")):
            out = self._decide(turnover_pct=value)
            chase = next(c for c in out["checks"] if c["key"] == "chase")
            assert chase["status"] == expect, value

    def test_peer_check_compares_with_plate_median(self):
        above = self._decide(peer_delta=1.2)
        assert next(c for c in above["checks"] if c["key"] == "peer")["status"] == "pass"
        below = self._decide(peer_delta=-0.8)
        assert next(c for c in below["checks"] if c["key"] == "peer")["status"] == "fail"
        unknown = self._decide(prev_break_count=0)
        assert next(c for c in unknown["checks"] if c["key"] == "peer")["status"] == "unknown"

    def test_extended_needs_five_passes_for_go(self):
        # 4 项通过 + 1 项不过 = 观察（老口径 4/4 是 go，新口径要求更高）
        out = self._decide(
            vol_ratio48=None,
            amt_ratio_pct=None,
            prev_first_seal="09:25",
            prev_break_count=0,
            turnover_pct=8.0,
            peer_delta=0.5,
        )
        assert out["passed"] == 6
        assert out["tier"] == "go"

        out2 = self._decide(
            scenario="gap_low",
            prev_first_seal="09:25",
            prev_break_count=0,
            turnover_pct=8.0,
            peer_delta=0.5,
        )
        assert out2["tier"] == "no"  # 形态不过直接放弃


class TestBranches:
    def test_three_cases_with_prices(self):
        rows = plan.branches(
            band="low",
            action="半路/等回封",
            size="2-3 成",
            limit_price=11.0,
            prev_close=10.0,
        )
        assert [r["case"] for r in rows] == ["强转强", "冲高回落", "低开破位"]
        assert "11.00" in rows[0]["trigger"]
        assert "9.70" in rows[2]["trigger"]
        assert rows[0]["action"] == "半路/等回封"

    def test_high_band_note_warns_overnight(self):
        rows = plan.branches(band="high", action="只做龙头", size="2 成", limit_price=None, prev_close=None)
        assert "封板即走" in rows[0]["note"]


class TestReviewStats:
    def _rows(self):
        return [
            {"tier": "go", "scenario": "gap_warm", "band": "low", "limit_up": True, "change_pct": 10.0},
            {"tier": "go", "scenario": "gap_warm", "band": "low", "limit_up": False, "change_pct": -2.0},
            {"tier": "watch", "scenario": "gap_high", "band": "mid", "limit_up": True, "change_pct": 6.0},
            {"tier": "watch", "scenario": "gap_high", "band": "mid", "limit_up": None, "change_pct": None},
        ]

    def test_hit_rate_and_avg_change(self):
        stats = plan.review_stats(self._rows())
        go = next(b for b in stats["by_tier"] if b["key"] == "go")
        assert go["samples"] == 2
        assert go["hits"] == 1
        assert go["hit_rate"] == 50.0
        assert go["avg_change"] == 4.0

    def test_none_change_is_ignored_but_counted_in_samples(self):
        stats = plan.review_stats(self._rows())
        watch = next(b for b in stats["by_tier"] if b["key"] == "watch")
        assert watch["samples"] == 2
        assert watch["avg_change"] == 6.0

    def test_empty_input(self):
        stats = plan.review_stats([])
        assert stats["total"] == 0
        assert stats["by_tier"] == []


def test_plan_playbooks_rank_the_leader_playbook_when_height_and_breadth_exist():
    """有高度、有龙头、炸板率不高时，「做主线龙头」应该排在前面，且只票来自剧本。"""
    import polars as pl

    from app.custom.longtou.service import LongtouService

    today = pl.DataFrame({"is_broken": [False, False, True]})
    lu = [
        {"symbol": "000001.SZ", "name": "甲", "lu_streak": 6},
        {"symbol": "000002.SZ", "name": "乙", "lu_streak": 3},
        {"symbol": "000003.SZ", "name": "丙", "lu_streak": 2},
    ] + [{"symbol": f"60{i:04d}.SH", "name": f"票{i}", "lu_streak": 1} for i in range(70)]
    mainlines = [
        {
            "plate": "化工",
            "leaders": [
                {"symbol": "000001.SZ", "name": "甲", "boards": 6, "role": "龙一"},
                {"symbol": "000002.SZ", "name": "乙", "boards": 3, "role": "龙二"},
            ],
        }
    ]
    script = [
        {"symbol": "000001.SZ", "boards": 6},
        {"symbol": "000002.SZ", "boards": 3},
        {"symbol": "000003.SZ", "boards": 2},
    ]
    rows, recommended = LongtouService._plan_playbooks(today, lu, mainlines, script)
    keys = [r["key"] for r in rows]
    assert keys == ["leader", "low", "high", "empty"]
    assert recommended == "leader"
    # 只收龙一：龙二留给「全部剧本」，避免一张卡又摊开十几只
    assert {r["key"]: r for r in rows}["leader"]["stocks"] == ["000001.SZ"]
    allowed = {s["symbol"] for s in script}
    for r in rows:
        assert set(r["stocks"]) <= allowed
        assert 0 <= r["fit"] <= 100
        assert r["count"] == len(r["stocks"])


def test_plan_playbooks_recommend_empty_when_market_is_cold():
    """涨停少、炸板多、没有高度时，空仓应该是首选。"""
    import polars as pl

    from app.custom.longtou.service import LongtouService

    today = pl.DataFrame({"is_broken": [True] * 9 + [False]})
    lu = [{"symbol": f"00020{i}.SZ", "name": f"票{i}", "lu_streak": 1} for i in range(8)]
    rows, recommended = LongtouService._plan_playbooks(today, lu, [], [])
    assert recommended == "empty"
    by_key = {r["key"]: r for r in rows}
    assert by_key["empty"]["fit"] > by_key["leader"]["fit"]
