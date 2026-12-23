"""龙头战法 · 竞价抢筹(qc) / 青夜(qy) 的纯规则测试。

判据来自原工具 v3.8.11 的 `/jingjia?formula=qc|qy`，这里只锁"给定输入 → 给什么结论"，
不碰 IO（数据由 service 层从 auction_series 读）。
"""

from __future__ import annotations

import pytest

from app.custom.longtou import auction


class TestBoardClassify:
    def test_skip_board_covers_star_and_bj(self) -> None:
        assert auction.is_skip_board("688001.SH")
        assert auction.is_skip_board("689009.SH")
        assert auction.is_skip_board("920489.BJ")
        assert auction.is_skip_board("430047.BJ")
        assert auction.is_skip_board("830799.BJ")

    def test_main_board_is_the_rest(self) -> None:
        assert auction.is_main_board("600000.SH")
        assert auction.is_main_board("000001.SZ")
        assert auction.is_main_board("002771.SZ")
        assert auction.is_main_board("300703.SZ")  # 创业板只受 20% 涨跌幅约束，不算"跳过"
        assert not auction.is_main_board("688001.SH")


class TestQcGate:
    def _ok(self, **over: object) -> list[str]:
        kwargs: dict[str, object] = {
            "jump_pct": 1.5,
            "amt_ratio_pct": 8.0,
            "amt_circ_pct": 0.9,
            "prev_limit_up": True,
            "symbol": "600814.SH",
            "name": "杭州解百",
            "price": 8.35,
            "is_st": False,
        }
        kwargs.update(over)
        return auction.qc_gate(**kwargs)  # type: ignore[arg-type]

    def test_all_pass(self) -> None:
        assert self._ok() == []

    def test_negative_jump_is_rejected(self) -> None:
        # 9:25 比 9:20 掉下来 = 竞价走弱，不是抢筹
        assert auction.qc_gate(
            jump_pct=-0.5,
            amt_ratio_pct=8.0,
            amt_circ_pct=0.9,
            prev_limit_up=True,
            symbol="600814.SH",
            price=8.35,
        ) == ["竞价末段未抬升"]

    def test_small_amount_ratio_is_rejected(self) -> None:
        assert self._ok(amt_ratio_pct=4.9) == ["竞价额÷昨额<5%"]

    def test_small_circ_ratio_is_rejected(self) -> None:
        assert self._ok(amt_circ_pct=0.4) == ["竞价额÷流通<0.5%"]

    def test_non_prev_limit_up_is_rejected(self) -> None:
        assert self._ok(prev_limit_up=False) == ["昨日未涨停"]

    def test_star_and_bj_and_st_are_rejected(self) -> None:
        assert self._ok(symbol="688001.SH") == ["科创/北交"]
        assert self._ok(symbol="920489.BJ") == ["科创/北交"]
        assert self._ok(is_st=True) == ["ST"]

    @pytest.mark.parametrize("missing", ["jump_pct", "amt_ratio_pct", "amt_circ_pct", "price"])
    def test_missing_input_is_a_reason_not_a_pass(self, missing: str) -> None:
        reasons = self._ok(**{missing: None})
        assert reasons, f"{missing} 缺失时必须给出未通过原因"


class TestStrength:
    def test_strong_by_seal(self) -> None:
        assert auction.strength_label(seal_yi=2.5, gap_pct=1.0) == "强"

    def test_strong_by_gap(self) -> None:
        assert auction.strength_label(seal_yi=0.1, gap_pct=7.2) == "强"

    def test_weak_requires_both(self) -> None:
        assert auction.strength_label(seal_yi=0.1, gap_pct=1.0) == "弱"

    def test_middle_otherwise(self) -> None:
        assert auction.strength_label(seal_yi=0.5, gap_pct=3.0) == "中"


class TestQyJudge:
    def _judge(self, **over: object) -> dict:
        kwargs: dict[str, object] = {
            "boards": 2,
            "gap_pct": 4.0,
            "is_yizi": False,
            "seal_yi": 0.2,
            "open_turnover_pct": 1.0,
            "is_peer_top_turnover": False,
            "price": 10.0,
            "limit_price": 11.0,
            "symbol": "002771.SZ",
            "name": "真视通",
            "is_st": False,
        }
        kwargs.update(over)
        return auction.qy_judge(**kwargs)  # type: ignore[arg-type]

    def test_tuzi_needs_one_word_and_big_seal(self) -> None:
        got = self._judge(is_yizi=True, seal_yi=1.4)
        assert got["signal"] == 5
        assert got["label"] == "兔"
        assert got["action"] == "排板/隔夜单"

    def test_one_word_with_small_seal_is_not_tuzi(self) -> None:
        got = self._judge(is_yizi=True, seal_yi=0.3)
        assert got["signal"] != 5

    def test_guii_is_peer_top_turnover(self) -> None:
        got = self._judge(is_peer_top_turnover=True, gap_pct=3.5, open_turnover_pct=1.2)
        assert got["signal"] == 6
        assert got["label"] == "龟"

    def test_peer_top_but_thin_turnover_is_not_guii(self) -> None:
        # 同阶位换手最高，但绝对换手只有 0.3%，没有"龟"的慢慢爬过程
        got = self._judge(is_peer_top_turnover=True, gap_pct=3.5, open_turnover_pct=0.3)
        assert got["signal"] != 6

    def test_weak_to_strong_by_gap(self) -> None:
        got = self._judge(boards=1, is_peer_top_turnover=False, gap_pct=3.2)
        assert got["signal"] == 4
        assert got["label"] == "弱转强"

    def test_board_renewal_signal(self) -> None:
        got = self._judge(boards=4, gap_pct=1.0)
        assert got["signal"] == 3
        assert got["label"] == "连板"

    def test_halfway_signal(self) -> None:
        got = self._judge(boards=1, is_yizi=False, gap_pct=2.2, open_turnover_pct=2.5)
        assert got["signal"] == 2
        assert got["label"] == "半路"

    def test_too_high_gap_has_no_signal(self) -> None:
        # 竞价就顶到 9% 以上，原工具不追（当日溢价已被透支）
        got = self._judge(gap_pct=9.3, open_turnover_pct=0.3, boards=1)
        assert got["signal"] is None
        assert got["action"] == "回避"
        assert got["position"] == "0"

    def test_st_and_star_never_signal(self) -> None:
        assert self._judge(is_st=True, is_yizi=True, seal_yi=2.0)["signal"] is None
        assert self._judge(symbol="688001.SH", is_yizi=True, seal_yi=2.0)["signal"] is None

    def test_trigger_is_limit_price(self) -> None:
        got = self._judge(limit_price=11.0, boards=3)
        assert "11.00" in got["trigger"]

    def test_every_signal_has_operation_and_position(self) -> None:
        for over in (
            {"is_yizi": True, "seal_yi": 1.5},
            {"is_peer_top_turnover": True, "open_turnover_pct": 2.5},
            {"boards": 1, "gap_pct": 3.5},
            {"boards": 5, "gap_pct": 1.0},
            {"boards": 1, "gap_pct": 2.2, "open_turnover_pct": 2.0},
        ):
            got = self._judge(**over)
            assert got["signal"] is not None
            assert got["action"] and got["position"]
