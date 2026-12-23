"""lhfupan 竞价分钟资金（AES-CTR 解密 + 行映射）单测。"""

from __future__ import annotations

import base64
import json
from datetime import date

import polars as pl
import pytest

from app.custom.longtou import lhf
from app.custom.longtou.service import LongtouService

NIST_KEY = bytes.fromhex(
    "603deb1015ca71be2b73aef0857d77811f352c073b6108d72d9810a30914dff4"
)
NIST_CTR = bytes.fromhex("f0f1f2f3f4f5f6f7f8f9fafbfcfdfeff")
NIST_CT = bytes.fromhex("601ec313775789a5b7a7f504bbf3d228")
NIST_PT = bytes.fromhex("6bc1bee22e409f96e93d7e117393172a")


def _svc() -> LongtouService:
    return LongtouService.__new__(LongtouService)


def _window() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [date(2026, 11, 27), date(2026, 11, 30), date(2026, 11, 30)],
            "symbol": ["000158.SZ", "000158.SZ", "002197.SZ"],
            "name": ["常山北明", "常山北明", "证通电子"],
            "raw_close": [15.27, 16.8, 8.54],
            "lu_streak": [2, 2, 3],
            "plate": ["算力租赁", "算力租赁", "数字水印"],
            "change_pct_calc": [10.0, 10.02, 10.05],
            "is_limit_up": [True, True, True],
        }
    ).with_columns(pl.col("date").cast(pl.Date))


def test_ctr_decrypt_matches_nist_aes256_ctr_vector() -> None:
    assert lhf.ctr_decrypt(NIST_KEY, NIST_CTR, NIST_CT).hex() == NIST_PT.hex()


def test_decode_payload_reads_encrypted_json() -> None:
    payload = {
        "code": 200,
        "trade_date": "2026-11-30",
        "times": ["09:25", "09:24"],
        "rows": [{"stock_code": "000158", "09:25_buy_1": 1.0}],
    }
    text = json.dumps(payload)
    cipher = lhf.ctr_decrypt(NIST_KEY, NIST_CTR, text.encode("utf-8"))
    raw = {
        "ik": f"{base64.b64encode(NIST_CTR).decode()}##&lh1&##{base64.b64encode(NIST_KEY).decode()}",
        "t": base64.b64encode(cipher).decode(),
    }
    decoded = lhf.decode_payload(raw)
    assert decoded is not None
    assert decoded["trade_date"] == "2026-11-30"
    assert decoded["rows"][0]["stock_code"] == "000158"


def test_decode_payload_rejects_garbage() -> None:
    assert lhf.decode_payload({"ik": "broken", "t": "AAAA"}) is None


def test_full_symbol_adds_exchange_suffix() -> None:
    svc = _svc()
    assert svc._full_symbol("600519") == "600519.SH"
    assert svc._full_symbol("300750") == "300750.SZ"
    assert svc._full_symbol("002197") == "002197.SZ"
    assert svc._full_symbol("830799") == "830799.BJ"
    assert svc._full_symbol("920118") == "920118.BJ"
    assert svc._full_symbol("600519.SH") == "600519.SH"


def test_flow_from_lhf_orders_times_and_scales_to_yi() -> None:
    payload = {
        "trade_date": "2026-11-30",
        "times": ["09:25", "09:24"],
        "rows": [
            {
                "stock_code": "000158",
                "stock_name": "常山北明",
                "chg": 10.02,
                "price": 16.8,
                "09:25_chg": 10.02,
                "09:25_buy_1": 5_291_443_886.4,
                "09:25_sell_1": 1_250_000.0,
                "09:24_chg": 9.9,
                "09:24_buy_1": 5_200_000_000.0,
                "09:24_sell_1": 1_000_000.0,
            },
            {
                "stock_code": "002197",
                "stock_name": "证通电子",
                "chg": 10.05,
                "price": 8.54,
                "09:25_chg": 10.05,
                "09:25_buy_1": 1_000_000.0,
                "09:25_sell_1": 0.0,
                "09:24_chg": 10.0,
                "09:24_buy_1": 900_000.0,
                "09:24_sell_1": 0.0,
            },
        ],
    }
    out = _svc()._flow_from_lhf(
        payload,
        base={"as_of": "2026-11-30", "source": "lhf"},
        window=_window(),
        target=date(2026, 11, 30),
        prev=date(2026, 11, 27),
        min_buy_wan=500.0,
        limit=60,
    )

    assert out["available"] is True
    assert out["times"] == ["09:24", "09:25"]
    assert out["stats"]["matched_count"] == 1  # 002197 买一不足 500 万被过滤
    row = out["rows"][0]
    assert row["symbol"] == "000158.SZ"
    assert row["buys"] == [52.0, 52.914]
    assert row["sells"] == [0.01, 0.013]
    assert row["nets"] == [51.99, 52.901]
    assert row["buy_last"] == 52.914
    assert row["buy_peak"] == 52.914
    assert row["boards"] == 2
    assert row["plate"] == "算力租赁"
    assert row["prev_close"] == 15.27


def test_flow_from_lhf_without_threshold_keeps_all() -> None:
    payload = {
        "times": ["09:25"],
        "rows": [
            {
                "stock_code": "000158",
                "stock_name": "常山北明",
                "chg": 10.02,
                "price": 16.8,
                "09:25_buy_1": 5_291_443_886.4,
                "09:25_sell_1": 1_250_000.0,
            },
            {
                "stock_code": "002197",
                "stock_name": "证通电子",
                "chg": 10.05,
                "price": 8.54,
                "09:25_buy_1": 1_000_000.0,
                "09:25_sell_1": 0.0,
            },
        ],
    }
    out = _svc()._flow_from_lhf(
        payload,
        base={"as_of": "2026-11-30", "source": "lhf"},
        window=_window(),
        target=date(2026, 11, 30),
        prev=date(2026, 11, 27),
        min_buy_wan=0.0,
        limit=60,
    )
    assert out["stats"]["matched_count"] == 2
    assert [r["symbol"] for r in out["rows"]] == ["000158.SZ", "002197.SZ"]


@pytest.mark.parametrize("bad", [None, {}, {"ik": "x", "t": "y"}])
def test_load_returns_none_on_bad_upstream(bad, tmp_path) -> None:
    lhf.clear_memory_cache()
    assert lhf.load("2026-11-30", data_dir=tmp_path, fetch=lambda _d: bad) is None
