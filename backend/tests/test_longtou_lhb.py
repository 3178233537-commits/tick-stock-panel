"""龙虎榜（总结池数据源）解析测试。"""

from __future__ import annotations

from datetime import date

from app.custom.longtou import lhb


def _raw(code: str, name: str, net: float, *, market: str = "SZ", chg: float = 10.0) -> dict:
    return {
        "SECURITY_CODE": code,
        "SECURITY_NAME_ABBR": name,
        "MARKET": market,
        "BILLBOARD_NET_AMT": net,
        "BILLBOARD_BUY_AMT": net * 2,
        "BILLBOARD_SELL_AMT": net,
        "CHANGE_RATE": chg,
        "CLOSE_PRICE": 10.0,
        "TURNOVERRATE": 12.5,
        "FREE_MARKET_CAP": 5e9,
        "DEAL_AMOUNT_RATIO": 18.2,
        "EXPLANATION": "日涨幅偏离值达到7%的前5只证券",
        "TRADE_MARKET": "深交所主板",
    }


class TestParseRows:
    def test_sorted_by_net_and_limited(self) -> None:
        payload = {
            "result": {
                "data": [
                    _raw("000001", "A", 1.0e8),
                    _raw("600000", "B", 5.0e8, market="SH"),
                    _raw("300001", "C", 3.0e8),
                ]
            }
        }
        rows = lhb.parse_rows(payload, top=2)
        assert [r["name"] for r in rows] == ["B", "C"]
        assert rows[0]["symbol"] == "600000.SH"
        assert rows[0]["net_yi"] == 5.0

    def test_dedup_keeps_biggest_row(self) -> None:
        payload = {"result": {"data": [_raw("000001", "A", 1.0e8), _raw("000001", "A", 4.0e8)]}}
        rows = lhb.parse_rows(payload, top=20)
        assert len(rows) == 1
        assert rows[0]["net_yi"] == 4.0

    def test_bad_payload_returns_empty(self) -> None:
        assert lhb.parse_rows(None) == []
        assert lhb.parse_rows({}) == []
        assert lhb.parse_rows({"result": {"data": [{"SECURITY_CODE": "000001"}]}}) == []

    def test_historical_cache_read(self, tmp_path) -> None:
        store = lhb.LhbStore(tmp_path)
        path = store._path(date(2026, 12, 4))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '{"day": "2026-12-04", "rows": [{"symbol": "000001.SZ", "name": "A", "net_yi": 1.0}]}',
            encoding="utf-8",
        )
        rows = store.load(date(2026, 12, 4))
        assert rows and rows[0]["symbol"] == "000001.SZ"

    def test_fetch_failure_returns_empty(self, tmp_path) -> None:
        store = lhb.LhbStore(tmp_path, fetch=lambda *a, **k: None)
        assert store.load(date(2026, 12, 4)) == []
