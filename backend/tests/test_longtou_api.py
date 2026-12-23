"""龙头战法 API 契约测试（backend/app/custom/longtou/routes.py）。

分两层：
1. 路由契约 —— 用 stub 服务锁定 6 个端点的返回结构、as_of 透传、错误码，
   不依赖本地数据（CI 里没有 data/ 也能跑）；
2. 真实数据冒烟 —— 本地有 enriched 分区时，用真仓库跑一次快照，
   校验 service 装配出来的键与类型（跳过条件：data/ 无日线分区）。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.custom.longtou import routes
from app.custom.longtou.service import LongtouService

_AS_OF = "2026-11-20"

_SNAPSHOT: dict = {
    "as_of": _AS_OF,
    "prev_trade_date": "2026-11-19",
    "quality": {
        "minute_ready": False,
        "sealed_ready": False,
        "plate_ready": True,
        "promo_ready": True,
    },
    "market": {
        "limit_up": 36,
        "broken": 30,
        "limit_down": 104,
        "limit_up_intraday": 66,
        "limit_down_intraday": 172,
        "count_basis": "close",
        "max_boards": 4,
        "prev_max_boards": 3,
        "prev_limit_up": 33,
        "broken_rate": 45.5,
        "seal_rate": 54.5,
        "first_board": 31,
        "ge2": 5,
        "ge3": 2,
        "promo_rate": 15.2,
        "state": None,
        "regime_score": None,
        "phase": "repair",
        "phase_label": "修复",
        "phase_source": "computed",
    },
    "emotion": {
        "score": 1.85,
        "max": 4.0,
        "stage": "冰点",
        "prev_stage": "冰点",
        "dims": [],
        "fade": True,
        "series": [],
    },
    "node": {"node": "破局点", "position_low": 20, "position_high": 40, "note": "", "phase": "repair", "board_delta": 1},
    "mode": {"mode": "m2", "label": "模式二 · 退潮防守", "reasons": ["情绪阶段=冰点"], "degraded": False},
    "position": {"pct_low": 0, "pct_high": 0, "pos_k": 0.0, "reasons": ["模式二 → 空仓"]},
    "core": None,
    "plates": [{"plate": "PCB概念", "count": 5, "max_boards": 2}],
    "tiers": [{"boards": 4, "count": 2, "stocks": []}],
    "ladder_gap": 3,
    "broken_stocks": [
        {
            "symbol": "603030.SH",
            "name": "全筑股份",
            "status": "failed",
            "boards": 3,
            "boards_prev": 3,
            "change_pct": -9.83,
            "plate": "装配式建筑",
        }
    ],
    "first_to_second": {
        "main_plate": "PCB概念",
        "items": [],
        "total": 0,
        "grade_strong": 80,
        "grade_mid": 60,
        "coverage_min": 60,
    },
    "relay": [
        {
            "symbol": "603030.SH",
            "name": "全筑股份",
            "broken_boards": 3,
            "plate": "装配式建筑",
            "today_status": "failed",
            "today_change_pct": -9.83,
            "was_market_top": True,
            "plate_yday_limit_up": 1,
            "plate_today_limit_up": 0,
            "plate_health": -1,
            "candidates": [],
            "candidate_source": "space",
            "verdict": {"kind": "space", "label": "空间接力", "detail": "断板高度 3 板"},
            "relay_score": 53,
            "touched_limit": True,
            "break_time": "10:12",
            "break_phase": "morning",
            "break_reason": "touched",
            "prev_first_seal": "09:31",
            "best_candidate_score": 57,
        },
        {
            "symbol": "000711.SZ",
            "name": "京蓝科技",
            "broken_boards": 2,
            "plate": "金属锌",
            "today_status": "failed",
            "today_change_pct": 0.78,
            "was_market_top": False,
            "plate_yday_limit_up": 1,
            "plate_today_limit_up": 0,
            "plate_health": -1,
            "candidates": [],
            "candidate_source": "space",
            "verdict": {"kind": "sector", "label": "板块内接力", "detail": ""},
            "relay_score": 60,
        },
    ],
    "cycle": [
        {
            "date": "2026-11-19",
            "stage": "冰点",
            "emotion_score": 1.6,
            "emotion_pct": 40.0,
            "phase": "repair",
            "node": "冰点",
            "index_pct": -0.42,
            "index_state": "震荡",
            "forecast": "修复",
            "limit_up": 33,
            "limit_down": 120,
            "broken": 18,
            "seal_rate": 64.7,
            "promo_rate": 12.1,
            "max_boards": 3,
            "first_board": 29,
            "ge2": 4,
            "ge3": 1,
            "one_word": 2,
            "core": {"name": "真视通", "boards": 3},
            "main_plate": "PCB概念",
            "ladder": {"3": [{"name": "真视通", "one_word": False}]},
            "relay": {"name": "盛剑科技", "boards": 4},
            "core_changed": True,
        },
        {
            "date": "2026-11-20",
            "stage": "冰点",
            "emotion_score": 1.85,
            "emotion_pct": 46.0,
            "phase": "repair",
            "node": "破局点",
            "index_pct": 0.31,
            "index_state": "震荡",
            "forecast": "修复",
            "limit_up": 36,
            "limit_down": 104,
            "broken": 30,
            "seal_rate": 54.5,
            "promo_rate": 15.2,
            "max_boards": 4,
            "first_board": 31,
            "ge2": 5,
            "ge3": 1,
            "one_word": 1,
            "core": {"name": "盛剑科技", "boards": 4},
            "main_plate": "PCB概念",
            "ladder": {"4": [{"name": "盛剑科技", "one_word": True}]},
            "relay": None,
            "core_changed": False,
        },
    ],
    "premium": {
        "prev_date": "2026-11-19",
        "rows": [
            {
                "boards": 3,
                "count": 3,
                "promoted": 2,
                "broken": 0,
                "premium": 3.4,
                "promotion_rate": 66.7,
                "up_ratio": 66.7,
                "best": [{"name": "真视通", "change_pct": 10.01}],
                "worst": [{"name": "全筑股份", "change_pct": -4.2}],
            },
        ],
        "summary": {
            "count": 24,
            "promoted": 3,
            "broken": 2,
            "premium": -3.5,
            "promotion_rate": 12.5,
            "up_ratio": 29.2,
        },
        "series": [
            {
                "date": "2026-11-20",
                "base_date": "2026-11-19",
                "count": 24,
                "promoted": 3,
                "broken": 2,
                "premium": -3.5,
                "promotion_rate": 12.5,
                "up_ratio": 29.2,
            },
        ],
    },
}

_CYCLE = {
    "as_of": "2026-11-20",    "quality": {
        "minute_ready": False,
        "sealed_ready": True,
        "plate_ready": True,
        "promo_ready": True,
    },
    "market": {
        "limit_up": 36,
        "limit_down": 104,
        "broken": 30,
        "seal_rate": 54.5,
        "promo_rate": 15.2,
        "max_boards": 4,
        "first_board": 31,
        "ge2": 5,
        "count_basis": "close",
    },
    "node": {"node": "破局点", "position_low": 20, "position_high": 40, "note": "", "phase": "repair", "board_delta": 1},
    "emotion": {"score": 1.85, "stage": "冰点", "fade": True},
    "days": list(reversed(_SNAPSHOT["cycle"])),
}



_QINLONG = {
    "available": True,
    "as_of": "2026-11-20",
    "prev_date": "2026-11-19",
    "auction_day": "2026-11-20",
    "requested_as_of": "2026-11-20",
    "fallback": False,
    "auction_days": ["2026-11-20", "2026-11-19"],
    "pool_size": 30,
    "no_auction": 2,
    "passed": 4,
    "top_n": 10,
    "filters": {
        "gap_min": 5.0,
        "open_turnover_min": 0.8,
        "circ_min_yi": 20.0,
        "circ_max_yi": 150.0,
        "price_min": 3.0,
        "price_max": 25.0,
        "skip_prefix": ["688", "689", "4", "8", "92"],
        "secondary": "竞价额 ÷ 昨成交额（替代原版竞价量比）",
    },
    "rows": [
        {
            "symbol": "002771.SZ",
            "name": "真视通",
            "plate": "PCB概念",
            "boards": 3,
            "prev_close": 14.38,
            "auc_price": 15.82,
            "gap_pct": 10.01,
            "open_turnover_pct": 1.23,
            "auc_amount_yi": 0.62,
            "amt_ratio_pct": 8.4,
            "amt_circ_pct": 0.71,
            "circ_yi": 87.3,
            "late_rise": 0.012,
            "cancel_ratio": 0.91,
            "auc_time": "09:24:59",
            "today_change_pct": 10.01,
            "today_limit_up": True,
        }
    ],
    "candidates": [],
    "blocked": [],
    "first_top": ["002771.SZ"],
    "second_top": ["002771.SZ"],
}


_AUCTION_ROW = {
    "symbol": "002771.SZ",
    "name": "真视通",
    "plate": "PCB概念",
    "boards": 3,
    "is_st": False,
    "prev_close": 14.38,
    "limit_price": 15.82,
    "auc_price": 15.82,
    "gap_pct": 10.01,
    "is_yizi": True,
    "seal_yi": 0.62,
    "auc_amount_yi": 0.62,
    "amt_ratio_pct": 8.4,
    "amt_circ_pct": 0.71,
    "open_turnover_pct": 1.23,
    "vol_ratio48": 12.5,
    "circ_yi": 87.3,
    "late_rise": 0.012,
    "cancel_ratio": 0.91,
    "unmatched_ratio": 0.03,
    "auc_time": "09:24:59",
    "today_change_pct": 10.01,
    "today_limit_up": True,
}

_DOME = {
    "requested_as_of": "2026-11-20",
    "fetched_at": 1.0,
    "source": "dome",
    "note": "测试用",
    "wpqc": {
        "available": True,
        "day": "2026-11-20",
        "ts": 1.0,
        "count": 1,
        "rows": [
            {
                "code": "002579",
                "name": "中京电子",
                "tag": "游资",
                "flag": 1,
                "plate": "PCB、端侧AI",
                "change_pct": 8.07,
                "qc_wan": 23032.9,
                "match_wan": 41009.04,
                "main_net_yi": 0.13,
                "main_buy_yi": 12.0,
                "main_sell_yi": -11.88,
                "amount_yi": 38.97,
                "float_cap_yi": 93.12,
                "qc_gap_pct": 0.29,
                "qc_share_pct": 56.17,
            }
        ],
    },
    "bkjj": {
        "available": True,
        "count": 1,
        "plates": [{"code": "801001", "name": "芯片", "score": 7.3, "amount_yi": 23.85, "net_yi": -1.73}],
    },
}

_AUCTION = {
    "available": True,
    "as_of": "2026-11-20",
    "requested_as_of": "2026-11-20",
    "fallback": False,
    "auction_days": ["2026-11-20", "2026-11-19"],
    "prev_date": "2026-11-19",
    "auction_day": "2026-11-20",
    "qc_filters": {
        "jump_min_pct": 0.0,
        "amt_ratio_min": 5.0,
        "amt_circ_min": 0.5,
        "price_min": 3.0,
        "price_max": 300.0,
        "skip_prefix": ["688", "689", "4", "8", "92"],
    },
    "qy_filters": {
        "yizi_seal_min_yi": 1.0,
        "gegao_min_pct": 3.0,
        "boards_min": 2,
        "boards_max": 10,
        "price_min": 3.0,
        "price_max": 300.0,
    },
    "mode_note": {
        "pool": "全池",
        "qc": "抢筹",
        "qy": "青夜",
        "unsupported": ["尾盘抢筹", "板块竞价", "竞价明细买一卖一"],
    },
    "pool": {"count": 1, "rows": [_AUCTION_ROW]},
    "qc": {
        "count": 1,
        "passed": [{**_AUCTION_ROW, "jump_pct": 1.2}],
        "blocked": [{**_AUCTION_ROW, "symbol": "600000.SH", "jump_pct": -0.4, "reasons": ["竞价额÷昨额<5%"]}],
    },
    "qy": {
        "count": 1,
        "rows": [
            {
                **_AUCTION_ROW,
                "signal": 5,
                "label": "兔",
                "note": "一字封板",
                "strength": "强",
                "role": "龙头",
                "action": "排板/隔夜单",
                "position": "30-50%",
                "trigger": "涨停价 15.82",
                "invalid": "开板且封单<0.3亿",
                "reasons": [],
            }
        ],
        "counts": {"兔": 1},
    },
}

_CURVE = {
    "available": True,
    "as_of": "2026-11-20",
    "requested_as_of": "2026-11-20",
    "fallback": False,
    "auction_days": ["2026-11-20", "2026-11-19"],
    "symbol": "600814.SH",
    "prev_date": "2026-11-19",
    "name": "杭州解百",
    "prev_close": 7.59,
    "limit_price": 8.34,
    "change_pct": 10.01,
    "last_price": 8.2,
    "auc_gap_pct": 8.04,
    "high": 8.35,
    "low": 8.0,
    "flow": {
        "buy_peak": 432671,
        "sell_peak": 0,
        "buy_ticks": 2,
        "sell_ticks": 0,
        "neutral_ticks": 0,
        "last_dir": 1,
    },
    "points": [
        {"time": "09:15:03", "sec": 33303, "price": 8.35, "matched": 21631, "unmatched": 432671, "amount": 1.8e7, "udir": 1},
        {"time": "09:25:00", "sec": 33900, "price": 8.2, "matched": 126225, "unmatched": 376, "amount": 1.03e8, "udir": -1},
    ],
}


_FLOW_ROW = {
    "symbol": "002122.SZ",
    "name": "汇洲智能",
    "plate": "共封装光学(CPO)",
    "boards": 2,
    "prev_close": 7.32,
    "last_price": 8.06,
    "chg": 10.12,
    "chgs": [0.0, 5.16, 10.12],
    "buys": [1.1e8, 2.4e8, 3.8e8],
    "sells": [2.0e7, 1.0e7, 3.2e6],
    "nets": [9.0e7, 2.3e8, 3.77e8],
    "matcheds": [100.0, 200.0, 300.0],
    "buy_last": 3.8e8,
    "sell_last": 3.2e6,
    "net_last": 3.77e8,
    "buy_peak": 3.8e8,
    "sell_peak": 2.0e7,
}

_FLOW = {
    "as_of": "2026-11-25",
    "requested_as_of": "2026-11-25",
    "fallback": False,
    "auction_days": ["2026-11-25", "2026-11-17"],
    "prev_date": "2026-11-24",
    "unit": "yuan",
    "min_buy_wan": 0.0,
    "available": True,
    "times": ["09:15", "09:20", "09:25"],
    "rows": [_FLOW_ROW],
    "stats": {
        "count": 1,
        "buy_total": 3.8e8,
        "sell_total": 3.2e6,
        "net_total": 3.77e8,
        "minutes": 3,
    },
}


class _StubService:
    """只实现路由需要的方法，并把收到的 as_of / days 记录下来的桩服务。"""

    def __init__(self, repo: object, snapshot: dict | None = None) -> None:
        self.repo = repo
        self.calls: list[date | None] = []
        self.cycle_calls: list[tuple[date | None, int]] = []
        self.qinlong_calls: list[tuple[date | None, bool]] = []
        self.auction_calls: list[tuple[date | None, bool]] = []
        self.curve_calls: list[tuple[str, date | None, bool]] = []
        self.flow_calls: list[tuple[date | None, bool, float, int]] = []
        self.dome_calls: list[tuple[date | None, float]] = []
        self._snapshot = snapshot

    def partition_dates(self, limit: int = 120) -> list[date]:
        assert limit > 0
        return [date(2026, 11, 20), date(2026, 11, 19)]

    def snapshot(self, as_of: date | None, *, app_state: object | None = None) -> dict:
        self.calls.append(as_of)
        if self._snapshot is None:
            return _SNAPSHOT
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return self._snapshot

    def cycle(
        self,
        as_of: date | None = None,
        *,
        days: int = 30,
        app_state: object | None = None,
    ) -> dict:
        self.cycle_calls.append((as_of, days))
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return _CYCLE

    def qinlong(self, as_of: date | None = None, *, fallback: bool = True) -> dict:
        self.qinlong_calls.append((as_of, fallback))
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return _QINLONG

    def dome_board(self, as_of: date | None = None, *, ttl: float = 30.0) -> dict:
        self.dome_calls.append((as_of, ttl))
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return _DOME

    def auction_board(self, as_of: date | None = None, *, fallback: bool = True) -> dict:
        self.auction_calls.append((as_of, fallback))
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return _AUCTION

    def auction_curve(self, symbol: str, as_of: date | None = None, *, fallback: bool = True) -> dict:
        self.curve_calls.append((symbol, as_of, fallback))
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return {**_CURVE, "symbol": symbol, "requested_as_of": (as_of or date(2026, 11, 25)).isoformat()}

    def auction_flow(
        self,
        as_of: date | None = None,
        *,
        fallback: bool = True,
        min_buy_wan: float = 0.0,
        limit: int = 60,
    ) -> dict:
        self.flow_calls.append((as_of, fallback, min_buy_wan, limit))
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return {
            **_FLOW,
            "min_buy_wan": min_buy_wan,
            "requested_as_of": (as_of or date(2026, 11, 25)).isoformat(),
        }



@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    repo = object()
    app = FastAPI()
    app.state.repo = repo
    stub = _StubService(repo)
    monkeypatch.setattr(routes, "LongtouService", lambda r: stub)
    app.state._longtou_service = stub
    app.include_router(routes.router)
    app.state._stub = stub  # type: ignore[attr-defined]
    return TestClient(app)


def test_dates_returns_iso_strings(client: TestClient) -> None:
    resp = client.get("/api/custom/longtou/dates")
    assert resp.status_code == 200
    body = resp.json()
    assert body["items"] == ["2026-11-20", "2026-11-19"]


def test_overview_shape_and_as_of_passthrough(client: TestClient) -> None:
    resp = client.get(f"/api/custom/longtou/overview?as_of={_AS_OF}")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {
        "as_of", "prev_trade_date", "plate_source", "plate_note", "quality", "market",
        "emotion", "node", "mode", "position", "core", "plates",
    }
    assert body["market"]["count_basis"] == "close"
    assert body["emotion"]["stage"] == "冰点"
    stub = client.app.state._stub  # type: ignore[attr-defined]
    assert stub.calls == [date(2026, 11, 20)]


def test_ladder_shape(client: TestClient) -> None:
    body = client.get("/api/custom/longtou/ladder").json()
    assert set(body) == {"as_of", "tiers", "ladder_gap", "broken_stocks", "plates", "market", "quality"}
    assert body["ladder_gap"] == 3


def test_first_to_second_passes_through_grade_thresholds(client: TestClient) -> None:
    body = client.get("/api/custom/longtou/first-to-second").json()
    assert set(body) == {"as_of", "quality", "main_plate", "items", "total", "grade_strong", "grade_mid", "coverage_min"}
    assert body["coverage_min"] == 60
    assert body["total"] == 0


def test_relay_counts_are_derived_from_items(client: TestClient) -> None:
    body = client.get("/api/custom/longtou/relay").json()
    assert body["counts"] == {"broken_high": 2, "sector": 1, "space": 1, "ebb": 0}
    assert body["emotion_score"] == pytest.approx(1.85)


def test_premium_exposes_layers_and_summary(client: TestClient) -> None:
    body = client.get("/api/custom/longtou/premium").json()
    assert set(body) == {
        "as_of", "quality", "market", "prev_date", "rows", "summary", "series",
    }
    assert body["prev_date"] == "2026-11-19"
    assert body["summary"]["premium"] == pytest.approx(-3.5)
    # 分层必须按昨日板高从高到低，且带着最好/最差三只，页面才能直接画
    assert [r["boards"] for r in body["rows"]] == [3]
    assert body["rows"][0]["best"][0]["name"] == "真视通"
    assert len(body["series"]) == 1


def test_premium_stats_put_each_stock_in_exactly_one_dist_bucket() -> None:
    """分布条是前端的核心视觉，桶必须互斥且覆盖全部样本（含涨跌停优先级）。"""
    stats = LongtouService._premium_stats(
        [
            {"change_pct": 10.0, "is_limit_up": True},
            {"change_pct": 6.2, "is_limit_up": False},
            {"change_pct": 2.0, "is_limit_up": False},
            {"change_pct": 0.0, "is_limit_up": False},
            {"change_pct": -1.8, "is_limit_up": False},
            {"change_pct": -7.5, "is_limit_up": False},
            {"change_pct": -10.0, "is_limit_down": True},
        ]
    )
    assert stats["dist"] == {
        "limit_up": 1, "up5": 1, "up0": 1, "flat": 1,
        "down0": 1, "down5": 1, "limit_down": 1,
    }
    assert sum(stats["dist"].values()) == stats["count"] == 7
    # 均值被 -10% 这类极端票拖累，中位数给出更接近体感的读数
    assert stats["premium"] is not None and stats["median"] is not None
    assert stats["median"] > stats["premium"]


def test_cycle_returns_daily_rows_with_relay_pointer(client: TestClient) -> None:
    body = client.get("/api/custom/longtou/cycle?days=60").json()
    assert set(body) == {"as_of", "quality", "market", "node", "emotion", "days"}
    assert body["emotion"]["stage"] == "冰点"
    days = body["days"]
    # 最新交易日排在最前（页面默认看今天）
    assert [d["date"] for d in days] == ["2026-11-20", "2026-11-19"]
    last, first = days
    # 断板接力：前一天的高度股与次日高度股不同 → 打出「换」标记并指向接力者
    assert first["relay"] == {"name": "盛剑科技", "boards": 4}
    assert first["core_changed"] is True
    assert last["relay"] is None and last["core_changed"] is False
    # 板高天梯只给 ≥2 板的名字，首板只给家数
    assert set(first["ladder"]) == {"3"}
    assert last["first_board"] == 31
    # 指数情绪 / 明日预判 / 连板家数 等补充行必须逐日给出
    for day in days:
        assert set(day) >= {
            "emotion_pct", "index_pct", "index_state", "forecast", "ge3",
        }
    assert first["index_state"] == "震荡" and first["forecast"] == "修复"
    stub = client.app.state._stub  # type: ignore[attr-defined]
    assert stub.cycle_calls == [(None, 60)]


def test_cycle_days_is_validated(client: TestClient) -> None:
    assert client.get("/api/custom/longtou/cycle?days=5").status_code == 422
    assert client.get("/api/custom/longtou/cycle?days=500").status_code == 422


def test_qinlong_exposes_gate_and_intersection(client: TestClient) -> None:
    resp = client.get(f"/api/custom/longtou/qinlong?as_of={_AS_OF}")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) >= {
        "available", "as_of", "prev_date", "auction_day", "pool_size",
        "no_auction", "passed", "top_n", "filters", "rows", "candidates", "blocked",
        "requested_as_of", "fallback", "auction_days",
    }
    assert body["available"] is True
    # 池子只取昨日涨停：prev_date 必须早于 auction_day
    assert body["prev_date"] == "2026-11-19" and body["auction_day"] == "2026-11-20"
    assert body["top_n"] == 10
    # 硬条件原样透出，前端据此渲染筛选说明
    filters = body["filters"]
    assert filters["gap_min"] == 5.0 and filters["open_turnover_min"] == 0.8
    assert filters["circ_min_yi"] == 20.0 and filters["circ_max_yi"] == 150.0
    assert filters["price_min"] == 3.0 and filters["price_max"] == 25.0
    assert "688" in filters["skip_prefix"]
    row = body["rows"][0]
    assert row["symbol"] == "002771.SZ" and row["boards"] == 3
    assert row["gap_pct"] == 10.01 and row["amt_ratio_pct"] == 8.4
    assert row["today_limit_up"] is True
    assert body["pool_size"] - body["no_auction"] >= body["passed"]
    stub = client.app.state._stub  # type: ignore[attr-defined]
    assert stub.qinlong_calls == [(date(2026, 11, 20), True)]


def test_qinlong_fallback_can_be_disabled(client: TestClient) -> None:
    """休市复盘靠 fallback 兜底，但调用方要能显式关掉它看真实状态。"""
    resp = client.get(f"/api/custom/longtou/qinlong?as_of={_AS_OF}&fallback=0")
    assert resp.status_code == 200
    stub = client.app.state._stub  # type: ignore[attr-defined]
    assert stub.qinlong_calls == [(date(2026, 11, 20), False)]


def test_qinlong_without_auction_data_is_explicit(client: TestClient) -> None:
    stub = client.app.state._stub  # type: ignore[attr-defined]
    stub.qinlong = lambda as_of=None, *, fallback=True: {  # type: ignore[method-assign]
        **_QINLONG,
        "available": False,
        "reason": "当日没有竞价采样",
        "rows": [],
        "candidates": [],
        "blocked": [],
    }
    body = client.get("/api/custom/longtou/qinlong").json()
    assert body["available"] is False
    assert body["rows"] == [] and "竞价采样" in body["reason"]


def test_auction_exposes_pool_qc_qy(client: TestClient) -> None:
    """竞价选股：全池 / 抢筹 / 青夜三块都要有，阈值要原样透出。"""
    resp = client.get(f"/api/custom/longtou/auction?as_of={_AS_OF}")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) >= {
        "available", "as_of", "requested_as_of", "fallback", "auction_days",
        "prev_date", "auction_day", "qc_filters", "qy_filters", "mode_note",
        "pool", "qc", "qy",
    }
    assert body["qc_filters"]["amt_ratio_min"] == 5.0
    assert body["qy_filters"]["yizi_seal_min_yi"] == 1.0
    assert body["pool"]["count"] == 1 and body["pool"]["rows"][0]["symbol"] == "002771.SZ"
    assert body["qc"]["count"] == 1 and body["qc"]["passed"][0]["jump_pct"] == 1.2
    assert body["qc"]["blocked"][0]["reasons"] == ["竞价额÷昨额<5%"]
    assert body["qy"]["rows"][0]["label"] == "兔"
    assert "尾盘抢筹" in body["mode_note"]["unsupported"]
    stub = client.app.state._stub  # type: ignore[attr-defined]
    assert stub.auction_calls == [(date(2026, 11, 20), True)]


def test_auction_fallback_can_be_disabled(client: TestClient) -> None:
    client.get(f"/api/custom/longtou/auction?as_of={_AS_OF}&fallback=0")
    stub = client.app.state._stub  # type: ignore[attr-defined]
    assert stub.auction_calls == [(date(2026, 11, 20), False)]


def test_invalid_as_of_is_400(client: TestClient) -> None:
    resp = client.get("/api/custom/longtou/overview?as_of=2026-13-40")
    assert resp.status_code == 400
    assert "as_of" in resp.json()["detail"]


def test_missing_date_is_404(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = client.app.state._stub  # type: ignore[attr-defined]
    stub._snapshot = ValueError("没有 2026-01-01 的日线数据")
    resp = client.get("/api/custom/longtou/overview?as_of=2026-01-01")
    assert resp.status_code == 404
    assert "2026-01-01" in resp.json()["detail"]


def test_missing_repo_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    monkeypatch.setattr(routes, "LongtouService", _StubService)
    app.include_router(routes.router)
    resp = TestClient(app).get("/api/custom/longtou/dates")
    assert resp.status_code == 503


def test_empty_snapshot_renders_empty_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = object()
    empty = {
        **_SNAPSHOT,
        "tiers": [],
        "broken_stocks": [],
        "plates": [],
        "relay": [],
        "first_to_second": {**_SNAPSHOT["first_to_second"], "items": [], "total": 0, "main_plate": None},
    }
    app = FastAPI()
    app.state.repo = repo
    stub = _StubService(repo, empty)
    monkeypatch.setattr(routes, "LongtouService", lambda r: stub)
    app.state._longtou_service = stub
    app.include_router(routes.router)
    c = TestClient(app)
    assert c.get("/api/custom/longtou/ladder").json()["tiers"] == []
    assert c.get("/api/custom/longtou/relay").json()["counts"]["broken_high"] == 0
    assert c.get("/api/custom/longtou/first-to-second").json()["main_plate"] is None


# ── 真实数据冒烟（本地有 data/ 时才跑） ─────────────────────
def _data_ready() -> bool:
    from app.tickflow.repository import DataStore

    root: Path = DataStore().data_dir / "kline_daily_enriched"
    return root.is_dir() and any(root.glob("date=*"))


@pytest.mark.skipif(not _data_ready(), reason="本地没有 data/kline_daily_enriched 分区")
def test_real_snapshot_has_consistent_shape() -> None:
    from app.tickflow.repository import DataStore, KlineRepository

    repo = KlineRepository(DataStore())
    svc = LongtouService(repo)
    latest = svc.resolve_as_of(None)
    snap = svc.snapshot(latest)

    assert snap["as_of"] == latest.isoformat()
    assert snap["market"]["count_basis"] == "close"
    assert 0.0 <= snap["emotion"]["score"] <= snap["emotion"]["max"]
    assert snap["emotion"]["stage"] in {"高潮", "分歧", "退潮", "冰点"}
    assert snap["node"]["position_low"] <= snap["node"]["position_high"]
    assert snap["mode"]["mode"] in {"m1", "m2", "mid", "chaos"}
    # 梯队档位必须严格降序且家数自洽（梯队剔 ST，故 +st_limit_up 才是涨停家数）
    boards = [t["boards"] for t in snap["tiers"]]
    assert boards == sorted(boards, reverse=True)
    assert (
        sum(t["count"] for t in snap["tiers"]) + snap["market"]["st_limit_up"]
        == snap["market"]["limit_up"]
    )
    # 梯队里不能再出现 ST（ST 单独计数）
    for tier in snap["tiers"]:
        assert all("ST" not in s["name"].upper() for s in tier["stocks"])
    # 一进二只收首板，且覆盖率口径一致
    assert all(item["boards"] == 1 for item in snap["first_to_second"]["items"])
    for item in snap["first_to_second"]["items"]:
        assert 0 <= item["score"] <= 100
        assert item["available_weight"] <= 100
        if item["available_weight"] < 60:
            assert item["grade"] == "insufficient"
    # 接力候选与来源标记必须自洽
    for item in snap["relay"]:
        assert item["candidate_source"] in {"plate", "space"}
        assert 0 <= item["relay_score"] <= 100


@pytest.mark.skipif(not _data_ready(), reason="本地没有 data/kline_daily_enriched 分区")
def test_plan_entries_come_from_previous_limit_up_pool() -> None:
    """决断池只能用 T-1 收盘就能确定的信息，不能拿当日涨停反推（先射箭后画靶）。"""
    import polars as pl

    from app.tickflow.repository import DataStore, KlineRepository

    repo = KlineRepository(DataStore())
    svc = LongtouService(repo)
    latest = svc.resolve_as_of(None)
    plan = svc.plan(latest)
    if not plan.get("entries"):
        pytest.skip("当天没有竞价数据，决断为空")
    pool_date = plan["entries_pool_date"]
    assert plan["entries_pool"] == "prev_limit_up"
    assert pool_date == plan["prev_trade_date"]

    dates = svc.partition_dates(latest, limit=14)
    window = svc._load_window_with_tail(latest, dates)
    prev_day = date.fromisoformat(pool_date)
    allowed = set(
        window.filter(
            (pl.col("date") == prev_day) & pl.col("is_limit_up").fill_null(False)
        )["symbol"].to_list()
    )
    picked = {e["symbol"] for e in plan["entries"]}
    assert picked, "决断池不该为空"
    assert picked <= allowed, f"决断池混进了 {sorted(picked - allowed)[:5]}，这些票 T-1 并没涨停"


@pytest.mark.skipif(not _data_ready(), reason="本地没有 data/kline_daily_enriched 分区")
def test_real_qinlong_falls_back_to_reviewable_day() -> None:
    """休市/当日没开采集器时，要能自动回退到最近一个有竞价采样的日子复盘。"""
    from app.tickflow.repository import DataStore, KlineRepository

    svc = LongtouService(KlineRepository(DataStore()))
    days = svc._auction_days()
    if not days:
        pytest.skip("本地没有 auction_series/features.parquet")
    latest = svc.resolve_as_of(None)

    auto = svc.qinlong(latest)
    assert auto["requested_as_of"] == latest.isoformat()
    assert auto["auction_day"] <= latest.isoformat()
    if auto["auction_day"] == latest.isoformat():
        # 最新交易日没有本地采样时走 live（腾讯/上游补齐），此时不要求回退
        assert auto["fallback"] is False
        assert isinstance(auto.get("live"), bool)
    else:
        # 有采样日才回退，且必须回退到最近一个可复盘日
        assert auto["available"] is True
        assert auto["auction_day"] in days
        assert auto["fallback"] is True
        assert auto["auction_day"] == max(d for d in days if d <= latest.isoformat())
        assert auto["auction_days"][0] == days[0]

    strict = svc.qinlong(latest, fallback=False)
    assert strict["auction_day"] == latest.isoformat()
    assert strict["fallback"] is False


def test_auction_curve_returns_points(client: TestClient) -> None:
    resp = client.get("/api/custom/longtou/auction/curve", params={"symbol": "600814.SH"})
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) >= {
        "available", "as_of", "requested_as_of", "fallback", "auction_days", "symbol",
        "prev_date", "name", "prev_close", "limit_price", "change_pct", "last_price",
        "auc_gap_pct", "high", "low", "points",
    }
    assert body["points"], "竞价分时至少要有一个点"
    assert set(body["points"][0]) == {
        "time", "sec", "price", "matched", "unmatched", "amount", "udir",
    }
    assert body["flow"] == {
        "buy_peak": 432671,
        "sell_peak": 0,
        "buy_ticks": 2,
        "sell_ticks": 0,
        "neutral_ticks": 0,
        "last_dir": 1,
    }
    assert body["points"][-1]["time"] == "09:25:00"
    stub: _StubService = client.app.state._stub  # type: ignore[attr-defined]
    assert stub.curve_calls == [("600814.SH", None, True)]


def test_auction_curve_passes_as_of_and_fallback(client: TestClient) -> None:
    resp = client.get(
        "/api/custom/longtou/auction/curve",
        params={"symbol": "600814", "as_of": "2026-11-25", "fallback": "0"},
    )
    assert resp.status_code == 200
    stub: _StubService = client.app.state._stub  # type: ignore[attr-defined]
    assert stub.curve_calls == [("600814", date(2026, 11, 25), False)]
    assert resp.json()["requested_as_of"] == "2026-11-25"


def test_auction_curve_requires_symbol(client: TestClient) -> None:
    assert client.get("/api/custom/longtou/auction/curve").status_code == 422


def test_auction_curve_bad_date_is_400(client: TestClient) -> None:
    resp = client.get("/api/custom/longtou/auction/curve", params={"symbol": "600814", "as_of": "2026-13-01"})
    assert resp.status_code == 400


def test_auction_curve_missing_day_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = object()
    app = FastAPI()
    app.state.repo = repo
    stub = _StubService(repo, snapshot=ValueError("2026-01-01 没有行情"))
    monkeypatch.setattr(routes, "LongtouService", lambda r: stub)
    app.state._longtou_service = stub
    app.include_router(routes.router)
    resp = TestClient(app).get(
        "/api/custom/longtou/auction/curve",
        params={"symbol": "600814", "as_of": "2026-01-01"},
    )
    assert resp.status_code == 404


@pytest.mark.skipif(not _data_ready(), reason="本地没有 data/kline_daily_enriched 分区")
def test_real_auction_curve_shape() -> None:
    """真实数据：任取一个有竞价采样的日子，池子里的第一只必须能画出分时。"""
    from app.tickflow.repository import DataStore, KlineRepository

    svc = LongtouService(KlineRepository(DataStore()))
    days = svc._auction_days()
    if not days:
        pytest.skip("本地没有 auction_series/features.parquet")
    day = date.fromisoformat(days[0])

    board = svc.auction_board(day)
    rows = board["pool"]["rows"]
    if not rows:
        pytest.skip("该日竞价池为空")
    first = rows[0]
    curve = svc.auction_curve(first["symbol"], day)
    assert curve["available"] is True
    assert curve["symbol"] == first["symbol"]
    assert curve["as_of"] == day.isoformat()
    assert curve["points"], "逐点数据不能为空"
    first_point, last_point = curve["points"][0], curve["points"][-1]
    assert first_point["sec"] >= 9 * 3600 + 15 * 60
    assert last_point["sec"] <= 9 * 3600 + 30 * 60
    prices = [p["price"] for p in curve["points"] if p["price"] is not None]
    assert prices
    # 撮合价必须落在"昨收 ± 涨跌幅上限"的合理范围内。
    # 注意不用 limit_price 做上界：维表 limit_up 偶有滞后（instruments 快照慢一拍），
    # 会让涨停价偏低一点点，这里只做数量级自检。
    prev_close = curve["prev_close"] or prices[0]
    assert min(prices) >= prev_close * 0.7
    assert max(prices) <= prev_close * 1.35
    # 买卖盘口径：udir 必须落在 -1/0/1，flow 的峰值与点数要和非零方向一致
    assert {p["udir"] for p in curve["points"]} <= {-1, 0, 1}
    flow = curve["flow"]
    assert flow["buy_ticks"] + flow["sell_ticks"] + flow["neutral_ticks"] == len(curve["points"])
    assert flow["buy_peak"] <= max((p["unmatched"] or 0) for p in curve["points"])
    assert flow["sell_peak"] <= max((p["unmatched"] or 0) for p in curve["points"])
    # 6 位代码也要能命中
    short = first["symbol"].split(".")[0]
    assert svc.auction_curve(short, day)["available"] is True

def test_auction_flow_returns_minutes_and_money(client: TestClient) -> None:
    resp = client.get(f"/api/custom/longtou/auction/flow?as_of={_AS_OF}&min_buy_wan=500")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {
        "as_of", "requested_as_of", "fallback", "auction_days", "prev_date", "unit",
        "min_buy_wan", "available", "times", "rows", "stats",
    }
    stub = client.app.state._stub  # type: ignore[attr-defined]
    assert stub.flow_calls == [(date(2026, 11, 20), True, 500.0, 60)]
    assert body["min_buy_wan"] == 500.0
    assert body["times"] == ["09:15", "09:20", "09:25"]
    row = body["rows"][0]
    assert set(row) == {
        "symbol", "name", "plate", "boards", "prev_close", "last_price", "chg", "chgs",
        "buys", "sells", "nets", "matcheds", "buy_last", "sell_last", "net_last",
        "buy_peak", "sell_peak",
    }
    assert len(row["buys"]) == len(body["times"]) == len(row["sells"]) == len(row["chgs"])
    assert body["stats"]["buy_total"] == row["buy_last"]


def test_auction_flow_passes_limit(client: TestClient) -> None:
    resp = client.get("/api/custom/longtou/auction/flow?limit=12")
    assert resp.status_code == 200
    stub = client.app.state._stub  # type: ignore[attr-defined]
    assert stub.flow_calls[-1][3] == 12

def test_dome_exposes_wpqc_and_bkjj(client: TestClient) -> None:
    r = client.get("/api/custom/longtou/dome?as_of=2026-11-20")
    assert r.status_code == 200
    data = r.json()
    assert set(data) >= {"requested_as_of", "source", "note", "wpqc", "bkjj"}
    assert data["wpqc"]["available"] is True
    assert data["wpqc"]["rows"][0]["code"] == "002579"
    assert data["wpqc"]["rows"][0]["qc_wan"] == 23032.9
    assert data["bkjj"]["plates"][0]["name"] == "芯片"
    assert data["bkjj"]["plates"][0]["net_yi"] == -1.73

def test_relay_exposes_base_rate_key(client: TestClient) -> None:
    body = client.get("/api/custom/longtou/relay").json()
    assert "base_rate" in body
    # 桩数据没有 relay_meta，所以这里应为 None（前端据此显示「样本不足」）
    assert body["base_rate"] is None


def test_relay_items_carry_break_timing_fields(client: TestClient) -> None:
    items = client.get("/api/custom/longtou/relay").json()["items"]
    assert items, "桩数据应至少有一条断板接力"
    first = items[0]
    for key in (
        "touched_limit",
        "break_time",
        "break_phase",
        "break_reason",
        "prev_first_seal",
        "best_candidate_score",
        "plate_health",
    ):
        assert key in first
    for cand in first["candidates"]:
        assert {"is_fresh", "score", "plate"} <= set(cand)
