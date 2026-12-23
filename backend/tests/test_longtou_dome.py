"""尾盘抢筹 / 板块竞价解析（gp.domekj.top 同源）。"""

from __future__ import annotations

import json

from app.custom.longtou import dome

_WPQC_HTML = """<html><script>
const closingBidData = {"Day":"2026-12-02","State":1,"List":[
 ["002579","中京电子","游资",1,"PCB、端侧AI",8.07,3897322345,9312356766,1200101226,-1187588725,12512501,230328955,410090401,0,0,0.29,56.16540997749421],
 ["688981","中芯国际","",1,"芯片、华为概念",0.83,6252385590,238980627865,2715377903,-2637293788,78084115,42707888,56037822,0,0,0.06,76.21261226034089]
],"Time":1796220814,"ttag":0.010116,"errcode":"0"};
</script></html>"""

_BKJJ = '[["801001","芯片",7.3,2385378217,-17260],["801016","稀土永磁",6,370206806,-1129]]'


def test_parse_wpqc_maps_author_columns() -> None:
    payload = dome.parse_wpqc(_WPQC_HTML)
    assert payload is not None
    assert payload["day"] == "2026-12-02"
    assert payload["ts"] == 1796220814
    rows = payload["rows"]
    assert len(rows) == 2
    first = rows[0]
    assert first["code"] == "002579"
    assert first["name"] == "中京电子"
    assert first["tag"] == "游资"
    assert first["plate"] == "PCB、端侧AI"
    assert first["change_pct"] == 8.07
    # 抢筹金额与撮合成交按「万元」换算（作者页面 /1e4）
    assert first["qc_wan"] == 23032.9
    assert first["match_wan"] == 41009.04
    # 主力买/卖/净额/成交额/实际流通按「亿元」换算
    assert first["main_buy_yi"] == 12.0
    assert first["main_sell_yi"] == -11.88
    assert first["main_net_yi"] == 0.13
    assert first["amount_yi"] == 38.97
    assert first["float_cap_yi"] == 93.12
    assert first["qc_gap_pct"] == 0.29
    assert round(first["qc_share_pct"] or 0, 2) == 56.17
    assert rows[1]["name"] == "中芯国际"


def test_parse_wpqc_handles_bad_input() -> None:
    assert dome.parse_wpqc(None) is None
    assert dome.parse_wpqc("<html>没有数据</html>") is None
    assert dome.parse_wpqc("const closingBidData = {坏JSON};") is None
    empty = dome.parse_wpqc('const closingBidData = {"Day":"2026-12-02","List":[]};')
    assert empty is not None and empty["rows"] == []


def test_parse_bkjj_bid() -> None:
    rows = dome.parse_bkjj_bid(_BKJJ)
    assert len(rows) == 2
    assert rows[0] == {
        "code": "801001",
        "name": "芯片",
        "score": 7.3,
        "amount_yi": 23.85,
        "net_yi": -1.73,
    }
    assert dome.parse_bkjj_bid(None) == []
    assert dome.parse_bkjj_bid("not json") == []
    assert dome.parse_bkjj_bid('{"a":1}') == []


def test_load_wpqc_uses_injected_fetch() -> None:
    calls: list[str] = []

    def fake_fetch(url: str, **_: object) -> str:
        calls.append(url)
        return _WPQC_HTML

    payload = dome.load_wpqc(fetch=fake_fetch)
    assert payload is not None and len(payload["rows"]) == 2
    assert calls == [dome.DOME_WPQC]

    def boom(*_: object, **__: object) -> str | None:
        return None

    assert dome.load_wpqc(fetch=boom) is None
    assert dome.load_bkjj_bid(fetch=lambda *a, **k: _BKJJ)[0]["name"] == "芯片"


def test_service_dome_board_shapes(monkeypatch) -> None:
    """service.dome_board 只组装结构，上游用 monkeypatch 打桩。"""
    from app.custom.longtou import service as svc_mod

    class _Svc(svc_mod.LongtouService):
        def __init__(self) -> None:
            self._dome_cache = None

        def resolve_as_of(self, as_of=None):
            from datetime import date

            return as_of or date(2026, 12, 2)

    from datetime import date

    monkeypatch.setattr(
        svc_mod.dome, "load_wpqc", lambda **_: dome.parse_wpqc(_WPQC_HTML)
    )
    monkeypatch.setattr(svc_mod.dome, "load_bkjj_bid", lambda **_: dome.parse_bkjj_bid(_BKJJ))

    out = _Svc().dome_board(date(2026, 12, 2))
    assert out["source"] == "dome"
    assert out["wpqc"]["available"] is True and out["wpqc"]["count"] == 2
    assert out["bkjj"]["plates"][0]["code"] == "801001"
    assert "stale" not in out

    stale = _Svc().dome_board(date(2026, 11, 20))
    assert stale["stale"] is True
    assert "2026-12-02" in stale["note"]


def test_parse_wpqc_ignores_short_rows() -> None:
    html = 'const closingBidData = {"Day":"2026-12-02","List":[["600000","浦发银行"],["000001","平安银行"]]};'
    payload = dome.parse_wpqc(html)
    assert payload is not None
    assert payload["rows"] == []
    assert json.dumps(payload)


def test_parse_bkjj_stocks_maps_confirmed_columns() -> None:
    payload = (
        '[["301503","智迪科技",19.2,-1.69,10,1118604,-1.59,0,0.14,810700800,"芯片、算力",1,"",""],'
        '["600714","金瑞矿业",12.61,2.19,8.18,2684952,1.86,1519713,0.11,2353721933,"玻璃基板",0,"",""]]'
    )
    rows = dome.parse_bkjj_stocks(payload)
    assert [r["code"] for r in rows] == ["301503", "600714"]
    top = rows[0]
    assert top["name"] == "智迪科技"
    assert top["price"] == 19.2
    assert top["strength"] == 10.0
    assert top["float_cap_yi"] == 8.11
    assert top["plates"] == "芯片、算力"
    # 按强度降序
    assert rows[0]["strength"] > rows[1]["strength"]


def test_parse_bkjj_stocks_skips_bad_rows() -> None:
    payload = '[["600714","金瑞矿业",12.61],["abc","坏行",1.0],"oops",[]]'
    rows = dome.parse_bkjj_stocks(payload)
    assert len(rows) == 1
    assert rows[0]["float_cap_yi"] is None
    assert dome.parse_bkjj_stocks("not json") == []


def test_load_bkjj_stocks_rejects_non_numeric_plate() -> None:
    calls: list[str] = []

    def fake(url: str) -> str:
        calls.append(url)
        return "[]"

    assert dome.load_bkjj_stocks("abc", fetch=fake) == []
    assert calls == []
    dome.load_bkjj_stocks("801001", fetch=fake)
    assert calls and "plateCode=801001" in calls[0]
