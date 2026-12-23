"""东财涨停池解析（首封时间/炸板次数）——只测纯函数与缓存行为，不打真网络。"""

from __future__ import annotations

from datetime import date, timedelta

from app.custom.longtou import ztpool


class TestFmtTime:
    def test_whole_minute(self):
        assert ztpool._fmt_time(92500) == "09:25"

    def test_with_seconds(self):
        assert ztpool._fmt_time(93037) == "09:30:37"

    def test_afternoon(self):
        assert ztpool._fmt_time(145959) == "14:59:59"

    def test_zero_is_none(self):
        assert ztpool._fmt_time(0) is None

    def test_garbage_is_none(self):
        assert ztpool._fmt_time("x") is None
        assert ztpool._fmt_time(None) is None

    def test_out_of_range_is_none(self):
        assert ztpool._fmt_time(999999) is None


class TestParsePool:
    def test_maps_fields(self):
        payload = {
            "pool": [
                {"c": "002226", "n": "江南化工", "fbt": 92500, "lbt": 93336, "zbc": 2, "zdp": 10.06, "ltsz": 1.8e10}
            ]
        }
        rows = ztpool._parse_pool(payload, "zt")
        rec = rows["002226"]
        assert rec["first_seal"] == "09:25"
        assert rec["last_seal"] == "09:33:36"
        assert rec["break_count"] == 2
        assert rec["state"] == "zt"
        assert round(rec["circ_yi"]) == 180

    def test_maps_seal_and_boards(self):
        # 封单额(fund)/连板数(lbc)/换手(hs)/成交额(amount) 都要落进缓存，龙一与封单王靠它们排序
        payload = {
            "pool": [
                {
                    "c": "002226",
                    "n": "江南化工",
                    "fbt": 92500,
                    "lbc": 1,
                    "hs": 0.61,
                    "fund": 893209865,
                    "amount": 109417891,
                    "hybk": "化学制品",
                }
            ]
        }
        rec = ztpool._parse_pool(payload, "zt")["002226"]
        # 行业板块：日级板块轮动按它聚合
        assert rec["industry"] == "化学制品"
        assert round(rec["seal_yi"], 2) == 8.93
        assert rec["boards"] == 1
        assert rec["turnover_pct"] == 0.61
        assert round(rec["amount_yi"], 2) == 1.09

    def test_missing_fund_is_none(self):
        rec = ztpool._parse_pool({"pool": [{"c": "600000", "n": "浦发银行"}]}, "zt")["600000"]
        assert rec["seal_yi"] is None
        assert rec["boards"] is None

    def test_zb_has_no_last_seal(self):
        payload = {"pool": [{"c": "000698", "n": "沈阳化工", "fbt": 93000, "zbc": 2}]}
        rec = ztpool._parse_pool(payload, "zb")["000698"]
        assert rec["last_seal"] is None
        assert rec["break_count"] == 2

    def test_bad_rows_skipped(self):
        payload = {"pool": [{"n": "没有代码"}, "garbage", {"c": "600000"}]}
        rows = ztpool._parse_pool(payload, "zt")
        assert list(rows) == ["600000"]
        assert rows["600000"]["first_seal"] is None
        assert rows["600000"]["break_count"] == 0

    def test_empty_payload(self):
        assert ztpool._parse_pool(None, "zt") == {}
        assert ztpool._parse_pool({"pool": []}, "zt") == {}


class TestLimitPoolStore:
    def _store(self, tmp_path, payload):
        calls = []

        def fetch(url, **kwargs):
            calls.append(url)
            if "getTopicZTPool" in url:
                return payload
            return {"data": {"tc": 1, "pool": [{"c": "000698", "fbt": 93000, "zbc": 3}]}}

        store = ztpool.LimitPoolStore(tmp_path, fetch=fetch)
        return store, calls

    def test_merges_zt_and_zb(self, tmp_path):
        payload = {"data": {"tc": 1, "pool": [{"c": "002226", "fbt": 92500, "zbc": 0}]}}
        store, calls = self._store(tmp_path, payload)
        rows = store.load(date(2026, 12, 3))
        assert set(rows) == {"002226", "000698"}
        assert rows["000698"]["state"] == "zb"
        assert len(calls) == 2

    def test_memo_hits_do_not_refetch(self, tmp_path):
        payload = {"data": {"tc": 1, "pool": [{"c": "002226", "fbt": 92500}]}}
        store, calls = self._store(tmp_path, payload)
        store.load(date(2026, 12, 3))
        store.load(date(2026, 12, 3))
        assert len(calls) == 2

    def test_historical_day_reads_file_cache(self, tmp_path):
        payload = {"data": {"tc": 1, "pool": [{"c": "002226", "fbt": 92500}]}}
        day = date.today() - timedelta(days=3)
        store, calls = self._store(tmp_path, payload)
        store.load(day)
        first = len(calls)
        fresh = ztpool.LimitPoolStore(tmp_path, fetch=lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应联网")))
        rows = fresh.load(day)
        assert rows["002226"]["first_seal"] == "09:25"
        assert first == 2

    def test_network_failure_returns_none(self, tmp_path):
        store = ztpool.LimitPoolStore(tmp_path, fetch=lambda *a, **k: None)
        assert store.load(date(2026, 12, 3)) is None
