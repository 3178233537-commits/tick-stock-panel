"""开盘啦行情客户端测试：解析逻辑用假响应驱动，不打真实网络。"""

from __future__ import annotations

from typing import Any

import pytest

from app.custom.longtou import kpl
from app.custom.longtou.service import _kpl_fallback_note


class TestSectorParsing:
    def test_rows_are_normalised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        payload = {
            "list": [
                ["801235", "化工", 15534, 1.731, 0.795, 201311951075, 2212916901],
                ["801584", "数字经济", 14402, -0.5, 0.6, 1_000_000_000, -2_000_000_000],
            ]
        }
        monkeypatch.setattr(kpl, "_http_get_json", lambda params: payload)
        rows = kpl.KplClient().sectors(10)
        assert [r["name"] for r in rows] == ["化工", "数字经济"]
        assert rows[0]["strength"] == 15534.0
        assert rows[0]["chg"] == pytest.approx(1.731)
        assert rows[0]["amount_yi"] == pytest.approx(2013.1, abs=0.2)
        assert rows[0]["mainflow_yi"] == pytest.approx(22.13, abs=0.01)
        assert rows[1]["mainflow_yi"] < 0

    def test_short_rows_are_skipped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(kpl, "_http_get_json", lambda params: {"list": [["801235", "化工"]]})
        assert kpl.KplClient().sectors(10) == []

    def test_failure_returns_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(kpl, "_http_get_json", lambda params: None)
        assert kpl.KplClient().sectors(10) == []


class TestPlateStocks:
    @staticmethod
    def _row(**over: Any) -> list[Any]:
        row: list[Any] = [""] * 70
        row[0] = "000158"
        row[1] = "常山北明"
        row[5] = 12.5
        row[6] = 10.0
        row[23] = "6连板"
        row[24] = "龙一"
        row[38] = 5_000_000_000
        for key, value in over.items():
            row[int(key[1:])] = value
        return row

    def test_row_mapping(self, monkeypatch: pytest.MonkeyPatch) -> None:
        payload = {"Count": 1, "list": [self._row()]}
        monkeypatch.setattr(kpl, "_http_post_json", lambda form: payload)
        rows = kpl.KplClient().plate_stocks("801584")
        assert len(rows) == 1
        item = rows[0]
        assert item["symbol"] == "000158.SZ"
        assert item["name"] == "常山北明"
        assert item["price"] == pytest.approx(12.5)
        assert item["change_pct"] == pytest.approx(10.0)
        assert item["boards_label"] == "6连板"
        assert item["board_rank"] == "龙一"
        assert item["float_cap_yi"] == pytest.approx(50.0)

    def test_caches_second_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[dict[str, str]] = []

        def fake(form: dict[str, str]) -> dict[str, Any]:
            calls.append(form)
            return {"Count": 1, "list": [self._row()]}

        monkeypatch.setattr(kpl, "_http_post_json", fake)
        client = kpl.KplClient()
        client.plate_stocks("801584")
        client.plate_stocks("801584")
        assert len(calls) == 1
        assert calls[0]["Isst"] == "1"
        assert calls[0]["RStart"] == "0925"

    def test_failure_returns_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(kpl, "_http_post_json", lambda form: None)
        assert kpl.KplClient().plate_stocks("801584") == []


class TestBoardsFromLabel:
    @pytest.mark.parametrize(
        ("label", "want"),
        [("首板", 1), ("3连板", 3), ("5天4板", 4), ("4天2板", 2), ("", 0), ("--", 0)],
    )
    def test_parse(self, label: str, want: int) -> None:
        assert kpl.boards_from_label(label) == want


class TestSymbol:
    @pytest.mark.parametrize(
        ("code", "want"),
        [("600000", "600000.SH"), ("000158", "000158.SZ"), ("430139", "430139.BJ")],
    )
    def test_suffix(self, code: str, want: str) -> None:
        assert kpl._full_symbol(code) == want


class TestNoLocalProcess:
    def test_client_has_no_proxy_dependency(self) -> None:
        client = kpl.KplClient()
        assert client.ensure() is True
        assert client.state == "ok"
        assert not hasattr(client, "port")


class TestFallbackNote:
    def test_mentions_concept_fallback(self) -> None:
        for state in ("starting", "missing", "failed", "unknown"):
            assert "同花顺" in _kpl_fallback_note(state)
