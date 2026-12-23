"""龙头战法规则层单测（backend/app/custom/longtou/rules.py）。

这些规则全部是纯函数，不读盘、不联网，覆盖三类风险：
1. 数据缺失时的口径 —— 原工具在缺首封时间时 `'-' <= '09:45'` 成立，缺数据反而拿满分；
2. 阈值边界 —— 换手 25~35% 在原工具里出现 13→9→5 的非单调凹陷；
3. 周期标签打架 —— market_phase 与情绪分对同一交易日常给出不同结论。
"""

from __future__ import annotations

from typing import ClassVar

import pytest

from app.custom.longtou import rules


class TestParseHhmm:
    def test_normalizes_padding(self) -> None:
        assert rules.parse_hhmm("9:25") == "09:25"
        assert rules.parse_hhmm("09:25") == "09:25"
        assert rules.parse_hhmm("13:01:00") == "13:01"

    @pytest.mark.parametrize("value", [None, "", "-", "  ", "abc", "25:00", "12:60"])
    def test_rejects_missing_or_invalid(self, value: object) -> None:
        assert rules.parse_hhmm(value) is None


class TestFirstSealScore:
    def test_missing_first_seal_is_unavailable_not_full_score(self) -> None:
        """缺首封时间必须标记为“不可用”，否则会重演原工具“缺数据拿 35 分”的问题。"""
        score, _note, available = rules.score_first_seal(None)
        assert score == 0
        assert available is False

    @pytest.mark.parametrize(
        ("first_seal", "expected"),
        [
            ("09:25", 35),  # 一字板：原工具只给 30 分，这里给满分并用 flags 提示买不到
            ("09:30", 32),
            ("09:45", 32),
            ("10:00", 24),
            ("10:30", 24),
            ("11:00", 14),
            ("11:30", 14),
            ("13:30", 9),
            ("14:57", 4),
        ],
    )
    def test_tiers(self, first_seal: str, expected: int) -> None:
        score, _note, available = rules.score_first_seal(first_seal)
        assert score == expected
        assert available is True


class TestTurnoverScore:
    @pytest.mark.parametrize(
        ("turnover", "expected"),
        [(3.0, 6), (5.0, 20), (10.0, 20), (15.0, 20), (20.0, 14), (25.0, 14), (30.0, 11), (36.0, 4)],
    )
    def test_monotonic_tiers(self, turnover: float, expected: int) -> None:
        """25~35% 这一档必须给中间分，不能出现 13→9→5 的凹陷。"""
        score, _note, available = rules.score_turnover(turnover)
        assert score == expected
        assert available is True

    def test_missing_turnover_is_unavailable(self) -> None:
        assert rules.score_turnover(None) == (0, "缺换手率，该项不参与归一", False)


class TestFirstToSecond:
    ROW: ClassVar[dict] = {
        "symbol": "600001.SH",
        "name": "样本一",
        "boards": 1,
        "first_seal": "09:30",
        "seal_yi": 0.6,
        "circ_yi": 40.0,
        "turnover": 9.0,
        "float_cap_yi": 40.0,
        "plate": "PCB概念",
        "is_one_word": False,
        "change_pct": 10.0,
    }

    def test_full_data_sums_to_hundred(self) -> None:
        scored = rules.score_first_to_second(self.ROW, "PCB概念", ["PCB概念", "预制菜"])
        assert scored["available_weight"] == 100
        assert scored["partial"] is False
        assert scored["missing"] == []
        # 32(09:30) + 10(封单 0.6/40=1.5%) + 20 + 10 + 10 = 82
        assert scored["score"] == 82
        assert scored["grade"] == "strong"

    def test_missing_heavy_dimensions_downgrades_to_insufficient(self) -> None:
        """首封(35) + 封单(25) 都缺时只剩 40 分权重，不能给出打板结论。"""
        row = {**self.ROW, "first_seal": None, "seal_yi": None}
        scored = rules.score_first_to_second(row, "PCB概念", ["PCB概念"])
        assert scored["available_weight"] == 40
        assert scored["partial"] is True
        assert scored["missing"] == ["first_seal", "seal_ratio"]
        assert scored["grade"] == "insufficient"
        assert set(scored["raw_score"] for _ in [0]) == {scored["raw_score"]}

    def test_partial_normalization_keeps_ranking_meaningful(self) -> None:
        """同样缺首封/封单时，换手与流通更优的那只必须排在前面。"""
        weak = {**self.ROW, "first_seal": None, "seal_yi": None, "turnover": 40.0, "float_cap_yi": 8.0}
        strong = {**self.ROW, "first_seal": None, "seal_yi": None}
        a = rules.score_first_to_second(weak, "PCB概念", ["PCB概念"])
        b = rules.score_first_to_second(strong, "PCB概念", ["PCB概念"])
        assert b["score"] > a["score"]

    def test_flags_one_word_and_st(self) -> None:
        row = {**self.ROW, "name": "ST样本", "is_one_word": True}
        scored = rules.score_first_to_second(row, "PCB概念", ["PCB概念"])
        joined = " ".join(scored["flags"])
        assert "一字板" in joined
        assert "ST" in joined


class TestEmotion:
    def test_strong_market_reaches_climax(self) -> None:
        metrics = {
            "max_boards": 8,
            "limit_up": 65,
            "limit_down": 2,
            "broken": 5,
            "seal_rate": 0.92,
            "tier2": 14,
            "promo_rate": 0.55,
        }
        scored = rules.emotion_score(metrics)
        assert scored["score"] >= 3.2
        assert scored["max"] == 4.0
        assert rules.emotion_stage(scored["score"], max_boards=8) == "高潮"

    def test_crash_day_forced_to_ice(self) -> None:
        metrics = {
            "max_boards": 3,
            "limit_up": 18,
            "limit_down": 40,
            "broken": 30,
            "seal_rate": 0.37,
            "tier2": 2,
            "promo_rate": 0.08,
        }
        scored = rules.emotion_score(metrics)
        assert rules.emotion_stage(scored["score"], limit_down=40) == "冰点"

    def test_promo_minus_one_does_not_break_normalization(self) -> None:
        """原工具晋级率分母取错时会 >100% 或为 None，导致分数翻档。"""
        metrics = {
            "max_boards": 5,
            "limit_up": 45,
            "limit_down": 8,
            "broken": 10,
            "seal_rate": 0.8,
            "tier2": 8,
            "promo_rate": None,
        }
        scored = rules.emotion_score(metrics)
        assert 0 < scored["score"] <= 4
        assert scored["has_promo"] is False


class TestNodeAndMode:
    def test_ice_stage_overrides_repair_phase(self) -> None:
        """阶段=修复但情绪分=冰点时，节点必须服从情绪结论，避免同屏两个周期标签。"""
        node = rules.phase_to_node(
            "repair",
            stage="冰点",
            max_boards=3,
            prev_max_boards=3,
            limit_down=104,
            broken_rate=45.5,
        )
        assert node["node"] == "冰点"
        assert (node["position_low"], node["position_high"]) == (0, 20)

    def test_ice_stage_with_rising_height_is_breakout_point(self) -> None:
        node = rules.phase_to_node(
            "repair",
            stage="冰点",
            max_boards=4,
            prev_max_boards=3,
            limit_down=0,
            broken_rate=30.0,
        )
        assert node["node"] == "破局点"

    def test_ebb_stage_maps_to_formal_ebb(self) -> None:
        node = rules.phase_to_node(
            "ebb",
            stage="退潮",
            max_boards=3,
            prev_max_boards=6,
            limit_down=10,
            broken_rate=42.0,
        )
        assert node["node"] == "正式退潮"
        assert node["position_high"] == 0

    def test_without_stage_uses_phase(self) -> None:
        node = rules.phase_to_node(
            "climax", max_boards=6, prev_max_boards=5, limit_down=5, broken_rate=20.0
        )
        assert node["node"] == "主升高潮"

    def test_ebb_mode_wins_over_strong_core(self) -> None:
        mode = rules.judge_mode(
            stage="退潮",
            max_boards=6,
            core_strength="强",
            plate_resonance=9,
            broken_rate=20.0,
            promo_pct=30.0,
            fade=False,
        )
        assert mode["mode"] == "m2"

    def test_climax_with_strong_core_is_mode_one(self) -> None:
        mode = rules.judge_mode(
            stage="高潮",
            max_boards=6,
            core_strength="强",
            plate_resonance=5,
            broken_rate=20.0,
            promo_pct=55.0,
            fade=False,
        )
        assert mode["mode"] == "m1"

    def test_missing_core_data_is_flagged_degraded(self) -> None:
        mode = rules.judge_mode(
            stage="分歧",
            max_boards=5,
            core_strength=None,
            plate_resonance=4,
            broken_rate=30.0,
            promo_pct=40.0,
            fade=False,
        )
        assert mode["degraded"] is True
        assert any("数据缺失" in r for r in mode["reasons"])


class TestPosition:
    def test_mode_two_forces_empty_position(self) -> None:
        plan = rules.position_plan(node_low=40, node_high=60, mode="m2", broken_rate=20.0, promo_pct=50.0)
        assert (plan["pct_low"], plan["pct_high"]) == (0, 0)

    def test_damping_applies_twice(self) -> None:
        plan = rules.position_plan(node_low=40, node_high=60, mode="m1", broken_rate=55.0, promo_pct=20.0)
        assert plan["pos_k"] == pytest.approx(0.25)
        assert (plan["pct_low"], plan["pct_high"]) == (10, 15)
        assert len(plan["reasons"]) == 2


class TestLadder:
    STOCKS: ClassVar[list] = [
        {"symbol": "A", "boards": 4, "first_seal": "09:31", "plate": "P1", "name": "甲"},
        {"symbol": "B", "boards": 2, "first_seal": "10:00", "plate": "P1", "name": "乙"},
        {"symbol": "C", "boards": 2, "first_seal": "09:40", "plate": "P2", "name": "丙"},
        {"symbol": "D", "boards": 1, "first_seal": "13:00", "plate": "P2", "name": "丁"},
    ]

    def test_empty_tier_is_preserved_for_gap_visualisation(self) -> None:
        tiers = rules.ladder_tiers(self.STOCKS)
        assert [(t["boards"], t["count"]) for t in tiers] == [(4, 1), (3, 0), (2, 2), (1, 1)]
        # 首板只给家数，不铺开个股
        assert tiers[-1]["stocks"] == []

    def test_gap_detects_three_board_hole(self) -> None:
        tiers = rules.ladder_tiers(self.STOCKS)
        assert rules.ladder_gap(tiers) == 3

    def test_no_gap_when_all_tiers_filled(self) -> None:
        stocks = [
            {"symbol": "A", "boards": 3, "plate": "P1", "name": "甲"},
            {"symbol": "B", "boards": 2, "plate": "P1", "name": "乙"},
            {"symbol": "C", "boards": 1, "plate": "P1", "name": "丙"},
        ]
        assert rules.ladder_gap(rules.ladder_tiers(stocks)) is None

    def test_tiers_exclude_st(self) -> None:
        """ST 不算龙头战法的连板（5% 涨跌幅、退市风险），否则「2 板 N 家」会被污染。"""
        tiers = rules.ladder_tiers(
            [
                {"symbol": "A", "boards": 2, "name": "*ST发展", "is_st": True},
                {"symbol": "B", "boards": 2, "name": "中京电子", "is_st": False},
                {"symbol": "C", "boards": 1, "name": "*ST甲", "is_st": True},
                {"symbol": "D", "boards": 1, "name": "乙"},
            ]
        )
        two = next(t for t in tiers if t["boards"] == 2)
        assert two["count"] == 1
        assert [s["name"] for s in two["stocks"]] == ["中京电子"]
        assert tiers[-1] == {"boards": 1, "count": 1, "stocks": []}

    def test_plate_rank_excludes_st_and_pins_other_last(self) -> None:
        ranked = rules.plate_rank(
            [
                *self.STOCKS,
                {"symbol": "E", "boards": 1, "plate": "P1", "name": "*ST壬"},
                {"symbol": "F", "boards": 1, "plate": None, "name": "戊"},
            ]
        )
        assert ranked[0] == {"plate": "P1", "count": 2, "max_boards": 4}
        assert ranked[-1]["plate"] == "其他"
        assert all("ST" not in str(p["plate"]) for p in ranked)


class TestRelay:
    def test_sector_relay_when_plate_is_hot(self) -> None:
        verdict = rules.relay_verdict(
            broken_boards=3,
            was_market_top=True,
            plate_yday=4,
            plate_today=5,
            candidates=[{"name": "新龙", "boards": 4}],
            market_max_today=4,
        )
        assert verdict["kind"] == "sector"
        assert "新龙" in verdict["detail"]

    def test_space_relay_when_top_broken_but_height_holds(self) -> None:
        verdict = rules.relay_verdict(
            broken_boards=5,
            was_market_top=True,
            plate_yday=2,
            plate_today=1,
            candidates=[],
            market_max_today=4,
        )
        assert verdict["kind"] == "space"

    def test_ebb_when_plate_drains(self) -> None:
        verdict = rules.relay_verdict(
            broken_boards=3,
            was_market_top=False,
            plate_yday=5,
            plate_today=1,
            candidates=[],
            market_max_today=4,
        )
        assert verdict["kind"] == "ebb"

    def test_none_detail_mentions_weak_sector_with_candidates(self) -> None:
        verdict = rules.relay_verdict(
            broken_boards=2,
            was_market_top=False,
            plate_yday=2,
            plate_today=2,
            candidates=[{"name": "候选", "boards": 2}],
            market_max_today=4,
        )
        assert verdict["kind"] == "none"
        assert "不足" in verdict["detail"]

    def test_score_is_bounded(self) -> None:
        assert rules.relay_score(
            plate_delta=10, best_boards=9, broken_boards=2, emotion=4.0, has_candidates=True
        ) <= 100
        assert rules.relay_score(
            plate_delta=-10, best_boards=0, broken_boards=5, emotion=0.0, has_candidates=False
        ) >= 0


class TestIndexState:
    @pytest.mark.parametrize(
        ("pct", "expected"),
        [
            (2.4, "强势"),
            (1.01, "强势"),
            (1.0, "震荡"),  # >1 才算强势，边界值落在震荡
            (0.0, "震荡"),
            (-1.0, "震荡"),
            (-1.5, "弱势"),
            (-2.0, "弱势"),
            (-2.6, "冰点"),
        ],
    )
    def test_thresholds(self, pct: float, expected: str) -> None:
        assert rules.index_state(pct) == expected

    def test_missing_value_returns_none(self) -> None:
        assert rules.index_state(None) is None


class TestForecast:
    def test_signals_skip_unknown_side(self) -> None:
        """缺前一日数据时信号应为未知，而不是当成"没抬升"。"""
        sig = rules.forecast_signals(
            limit_up=40,
            limit_down=10,
            seal_rate=70.0,
            prev_limit_up=None,
            prev_limit_down=None,
            prev_seal_rate=None,
        )
        assert sig["limit_up_up"] is None
        assert sig["known"] == 0
        assert sig["score"] == 0

    def test_signals_count_direction(self) -> None:
        sig = rules.forecast_signals(
            limit_up=40,
            limit_down=10,
            seal_rate=70.0,
            prev_limit_up=30,
            prev_limit_down=20,
            prev_seal_rate=60.0,
        )
        assert (sig["limit_up_up"], sig["limit_down_down"], sig["seal_up"]) == (True, True, True)
        assert sig["score"] == 3 and sig["known"] == 3

    @pytest.mark.parametrize(
        ("stage", "score", "expected"),
        [
            ("高潮", 1, "高潮"),      # 高潮只需要 1 个正向信号就延续
            ("高潮", 0, "分歧"),
            ("冰点", 2, "高潮"),      # 冰点需要 2 个信号才敢看反转
            ("冰点", 1, "修复"),
            ("退潮", 1, "修复"),
            ("退潮", 0, "冰点"),
            ("分歧", 2, "修复"),
            ("分歧", 1, "分歧"),
        ],
    )
    def test_stage_table(self, stage: str, score: int, expected: str) -> None:
        signals = {"score": score, "known": 3}
        assert rules.forecast_stage(stage, signals) == expected

    def test_no_signal_or_unknown_stage_returns_none(self) -> None:
        assert rules.forecast_stage("高潮", {"score": 0, "known": 0}) is None
        assert rules.forecast_stage("不存在", {"score": 3, "known": 3}) is None
        assert rules.forecast_stage(None, {"score": 3, "known": 3}) is None


class TestQinlongGate:
    """竞价擒龙的硬条件：任一维缺失都必须判定为不通过，不能拿默认值蒙混。"""

    def _ok(self, **over: object) -> list[str]:
        kwargs = {
            "gap_pct": 6.0,
            "open_turnover_pct": 1.2,
            "circ_yi": 80.0,
            "price": 12.0,
            "symbol": "002771.SZ",
            "name": "真视通",
        }
        kwargs.update(over)
        return rules.qinlong_gate(**kwargs)  # type: ignore[arg-type]

    def test_passes_on_all_dimensions(self) -> None:
        assert self._ok() == []

    @pytest.mark.parametrize(
        ("field", "value", "keyword"),
        [
            ("gap_pct", 4.99, "竞价涨幅"),
            ("gap_pct", None, "竞价涨幅"),
            ("circ_yi", 19.9, "流通"),
            ("circ_yi", 150.1, "流通"),
            ("circ_yi", None, "流通"),
            ("price", 2.99, "股价"),
            ("price", 25.01, "股价"),
            ("price", None, "股价"),
        ],
    )
    def test_each_dimension_blocks(self, field: str, value: object, keyword: str) -> None:
        reasons = self._ok(**{field: value})
        assert any(keyword in r for r in reasons), reasons

    def test_boundaries_are_inclusive(self) -> None:
        # 原版是「>5%」这类断言，这里取 >= 边界更宽松一档，但价格/流通用的是闭区间
        assert self._ok(gap_pct=5.0) == []
        assert self._ok(circ_yi=20.0) == [] and self._ok(circ_yi=150.0) == []
        assert self._ok(price=3.0) == [] and self._ok(price=25.0) == []

    def test_turnover_is_advisory_not_a_gate(self) -> None:
        # 2026-11-30 实测：作者命中的云鼎科技 0.45%、浙大网新 0.46%、法本信息 0.75%
        # 都低于 0.8%，说明 0.8% 只是展示提示；当硬门槛会让命中集合少 3 只。
        assert self._ok(open_turnover_pct=0.45) == []
        assert self._ok(open_turnover_pct=0.0) == []
        assert self._ok(open_turnover_pct=None) == []
        assert rules.QINLONG_OPEN_TURNOVER_MIN == 0.0
        assert rules.QINLONG_OPEN_TURNOVER_HINT == 0.8

    def test_strict_turnover_mode_blocks_when_enabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(rules, "QINLONG_OPEN_TURNOVER_MIN", 0.8)
        assert any("开盘换手" in r for r in self._ok(open_turnover_pct=0.79))
        assert any("开盘换手" in r for r in self._ok(open_turnover_pct=None))
        assert self._ok(open_turnover_pct=0.8) == []

    def test_skips_star_market_and_st(self) -> None:
        assert "科创/北交" in self._ok(symbol="688981.SH")
        assert "科创/北交" in self._ok(symbol="920489.BJ")
        assert "ST" in self._ok(name="*ST发展")


class TestQinlongIntersect:
    def _rows(self) -> list[dict[str, object]]:
        return [
            {"symbol": "A", "gap_pct": 9.0, "amt_ratio_pct": 3.0},
            {"symbol": "B", "gap_pct": 8.0, "amt_ratio_pct": 9.0},
            {"symbol": "C", "gap_pct": 7.0, "amt_ratio_pct": 8.0},
            {"symbol": "D", "gap_pct": None, "amt_ratio_pct": 12.0},
            {"symbol": "E", "gap_pct": 6.0, "amt_ratio_pct": None},
        ]

    def test_top_n_ignores_missing(self) -> None:
        assert rules.top_n_codes(self._rows(), "gap_pct", 2) == {"A", "B"}
        assert rules.top_n_codes(self._rows(), "amt_ratio_pct", 2) == {"D", "B"}

    def test_intersection_takes_both_sides(self) -> None:
        picked, first, second = rules.qinlong_intersect(
            self._rows(), secondary="amt_ratio_pct", n=2
        )
        assert first == ["A", "B"] and second == ["B", "D"]
        # A 只进涨幅档、D 只进金额档，交集只剩 B
        assert [r["symbol"] for r in picked] == ["B"]

    def test_intersection_is_sorted_by_primary(self) -> None:
        rows = [
            {"symbol": "A", "gap_pct": 6.0, "amt_ratio_pct": 5.0},
            {"symbol": "B", "gap_pct": 9.0, "amt_ratio_pct": 4.0},
        ]
        picked, _, _ = rules.qinlong_intersect(rows, secondary="amt_ratio_pct", n=2)
        assert [r["symbol"] for r in picked] == ["B", "A"]

    def test_default_secondary_is_volume_ratio(self) -> None:
        rows = [
            {"symbol": "A", "gap_pct": 9.0, "vol_ratio48": 5.0},
            {"symbol": "B", "gap_pct": 8.0, "vol_ratio48": 40.0},
            {"symbol": "C", "gap_pct": 7.0, "vol_ratio48": 60.0},
        ]
        picked, first, second = rules.qinlong_intersect(rows, n=2)
        # 默认第二档是竞价量比（对齐原版 jj_lb），不是竞价额÷昨额
        assert set(second) == {"B", "C"}
        assert first == ["A", "B"]
        assert [r["symbol"] for r in picked] == ["B"]

    def test_no_overlap_yields_empty(self) -> None:
        rows = [
            {"symbol": "A", "gap_pct": 9.0, "amt_ratio_pct": 1.0},
            {"symbol": "B", "gap_pct": 1.0, "amt_ratio_pct": 9.0},
        ]
        picked, _, _ = rules.qinlong_intersect(rows, secondary="amt_ratio_pct", n=1)
        assert picked == []

class TestBreakTiming:
    """断板时点与断板原因：早盘炸板与尾盘炸板的含义不同。"""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("09:25", "open"),
            ("09:59", "open"),
            ("10:00", "morning"),
            ("11:30", "morning"),
            ("11:31", "afternoon"),
            ("14:29", "afternoon"),
            ("14:30", "close"),
            ("14:57", "close"),
            (None, None),
            ("-", None),
        ],
    )
    def test_break_phase_buckets(self, value: str | None, expected: str | None) -> None:
        assert rules.break_phase(value) == expected

    def test_break_phase_formats(self) -> None:
        # 分钟线时间戳形如 "2026-12-02 10:31:00"，也要能分桶
        assert rules.break_phase("2026-12-02 10:31:00") == "morning"
        assert rules.break_phase("9:58") == "open"

    def test_break_reason(self) -> None:
        assert rules.break_reason(touched=True, today_change_pct=-3.0) == "touched"
        assert rules.break_reason(touched=False, today_change_pct=2.0) == "fade"
        assert rules.break_reason(touched=False, today_change_pct=-2.0) == "weak"
        assert rules.break_reason(touched=False, today_change_pct=None) == "fade"


class TestRelayCandidateScore:
    def test_bounds_and_monotonic(self) -> None:
        low = rules.relay_candidate_score(boards=1, first_seal="14:57", seal_yi=0.1)
        high = rules.relay_candidate_score(
            boards=6, first_seal="09:25", seal_yi=5.0, is_fresh=True
        )
        assert 0 <= low < high <= 100

    def test_height_dominates_at_same_seal(self) -> None:
        # 同为首封 09:25 时，高度差直接决定强弱（40 分权重高于首封 30）
        tall = rules.relay_candidate_score(boards=6, first_seal="09:25")
        short = rules.relay_candidate_score(boards=2, first_seal="09:25")
        assert tall - short >= 20

    def test_early_seal_can_offset_height(self) -> None:
        # 但首封够早 + 封单足 的低一板候选，可以盖过高度更高但尾盘才封的
        early = rules.relay_candidate_score(boards=3, first_seal="09:25", seal_yi=5.0)
        late = rules.relay_candidate_score(boards=4, first_seal="14:30")
        assert early > late

    def test_missing_fields_do_not_crash(self) -> None:
        assert rules.relay_candidate_score(boards=2) >= 0
        assert rules.relay_candidate_score(boards=2, first_seal=None, seal_yi=None) <= 100

    def test_fresh_adds_bonus(self) -> None:
        base = rules.relay_candidate_score(boards=2, first_seal="09:45", seal_yi=1.0)
        fresh = rules.relay_candidate_score(
            boards=2, first_seal="09:45", seal_yi=1.0, is_fresh=True
        )
        assert fresh == base + 10


def test_limit_pattern_labels() -> None:
    from app.custom.longtou import rules

    fan = rules.limit_pattern(
        prev_state="broken", first_seal="09:34", break_count=3, seal_ratio_pct=0.3
    )
    assert fan["key"] == "fanbao"
    assert "烂板3次" in fan["tags"]

    weak = rules.limit_pattern(
        prev_state="flat", prev_change=-2.0, gap_pct=1.5, first_seal="09:35"
    )
    assert weak["key"] == "reversal"

    low = rules.limit_pattern(
        prev_state="flat", prev_change=0.0, gap_pct=-1.5, first_seal="13:10"
    )
    assert low["key"] == "low_pull"
    assert "午后板" in low["tags"]

    relay = rules.limit_pattern(prev_state="limit_up", gap_pct=4.0, first_seal="09:25")
    assert relay["key"] == "relay"
    assert "早封" in relay["tags"]
