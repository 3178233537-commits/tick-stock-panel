"""竞价擒龙每日推送（daily_push）单测。

只测纯逻辑：等待判据、消息拼装、推送配置优先级、各渠道 payload、当天去重；
网络请求（本机接口 / 推送渠道）全部打桩，不发真实请求。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from datetime import time as dt_time

import polars as pl
import pytest

from app.config import settings
from app.custom.longtou import daily_push
from app.market_time import CN_TZ

DAY = date(2026, 1, 5)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "LONGTOU_WECOM_WEBHOOK",
        "LONGTOU_BARK_URL",
        "LONGTOU_WXPUSHER_TOKEN",
        "LONGTOU_WXPUSHER_UIDS",
        "LONGTOU_WXPUSHER_TOPIC_IDS",
        "LONGTOU_PUSH_API_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(daily_push, "_preferences_wecom", lambda: "")


@pytest.fixture
def data_dir(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return tmp_path


def _payload(*, as_of: str = DAY.isoformat(), rows: bool = True) -> dict:
    picks = (
        [
            {
                "symbol": "600000.SH",
                "name": "天元智能",
                "plate": "汽车零部",
                "boards": 2,
                "boards_next": 3,
                "gap_pct": 6.2,
                "vol_ratio48": 3.21,
                "auc_amount_yi": 0.83,
                "amt_ratio_pct": 12.4,
                "open_turnover_pct": 1.85,
                "circ_yi": 45.6,
                "auction_src": "sample",
            },
            {
                "symbol": "000001.SZ",
                "name": "平安银行",
                "plate": None,
                "boards": 1,
                "gap_pct": 5.55,
                "vol_ratio48": None,
                "auc_amount_yi": None,
                "amt_ratio_pct": None,
                "open_turnover_pct": None,
                "circ_yi": None,
                "auction_src": "sample",
            },
        ]
        if rows
        else []
    )
    return {
        "as_of": as_of,
        "available": True,
        "live": False,
        "pool_size": 51,
        "passed": 8,
        "top_n": 10,
        "rows": picks,
    }


# ---------------------------------------------------------------- 等待判据


def test_features_ready_uses_last_time(data_dir) -> None:
    day_dir = data_dir / "auction_series" / f"date={DAY.isoformat()}"
    day_dir.mkdir(parents=True)
    path = day_dir / "features.parquet"
    pl.DataFrame({"last_time": ["09:24:57", "09:24:58"]}).write_parquet(path)
    assert daily_push.features_last_time(DAY) == "09:24:58"
    assert daily_push.features_ready(DAY) is True

    pl.DataFrame({"last_time": ["09:24:40"]}).write_parquet(path)
    assert daily_push.features_ready(DAY) is False
    assert daily_push.features_ready(date(2026, 1, 6)) is False


def test_wait_for_qinlong_returns_when_local_features_ready(monkeypatch) -> None:
    payload = _payload()
    monkeypatch.setattr(daily_push, "features_ready", lambda day: True)
    monkeypatch.setattr(daily_push, "fetch_qinlong", lambda base=None: payload)
    out = daily_push.wait_for_qinlong(
        day=DAY, base_url="http://127.0.0.1:3018", wait_seconds=0.2, poll_seconds=0.01
    )
    assert out is payload


def test_wait_times_out_while_api_still_on_previous_day(monkeypatch) -> None:
    monkeypatch.setattr(daily_push, "features_ready", lambda day: False)
    monkeypatch.setattr(
        daily_push, "fetch_qinlong", lambda base=None: _payload(as_of="2026-01-04")
    )
    with pytest.raises(TimeoutError) as exc_info:
        daily_push.wait_for_qinlong(
            day=DAY, base_url="http://127.0.0.1:3018", wait_seconds=0.0, poll_seconds=0.01
        )
    assert "接口日期还停在 2026-01-04" in str(exc_info.value)


def test_wait_accepts_tencent_fallback_only_after_0925(monkeypatch) -> None:
    payload = _payload()
    payload["live"] = True
    monkeypatch.setattr(daily_push, "features_ready", lambda day: False)
    monkeypatch.setattr(daily_push, "fetch_qinlong", lambda base=None: payload)

    monkeypatch.setattr(
        daily_push, "cn_now", lambda: datetime(2026, 1, 5, 9, 25, 0, tzinfo=CN_TZ)
    )
    with pytest.raises(TimeoutError):
        daily_push.wait_for_qinlong(
            day=DAY, base_url="http://127.0.0.1:3018", wait_seconds=0.0, poll_seconds=0.01
        )

    monkeypatch.setattr(
        daily_push, "cn_now", lambda: datetime(2026, 1, 5, 9, 26, 0, tzinfo=CN_TZ)
    )
    out = daily_push.wait_for_qinlong(
        day=DAY, base_url="http://127.0.0.1:3018", wait_seconds=0.2, poll_seconds=0.01
    )
    assert out is payload


# ---------------------------------------------------------------- 消息拼装


def test_build_markdown_and_text_include_picks(data_dir) -> None:
    data = _payload()
    title = daily_push.build_title(data)
    assert title == "竞价擒龙 2026-01-05 · 2 只"

    md = daily_push.build_markdown(data)
    assert "昨涨停 51 只 · 过闸门 8 只 · 双前10交集 **2 只**" in md
    assert "天元智能（600000）" in md
    assert "竞价 **+6.20%**" in md
    assert "量比 3.21" in md
    assert "竞价额 0.83亿" in md
    assert "占昨额 12.4%" in md
    assert "本地 09:15–09:25 采样" in md
    assert "不构成买卖建议" in md

    text = daily_push.build_text(data)
    assert "1. 天元智能 600000（汽车零部）" in text
    assert "昨2板 · 竞价 +6.20%" in text
    assert "量比 —" in text  # 缺失数据用 — 占位，不拿 0 冒充

    empty_md = daily_push.build_markdown(_payload(rows=False))
    assert "今天没有双前十交集" in empty_md
    live_data = _payload()
    live_data["live"] = True
    assert "腾讯竞价兜底" in daily_push.build_markdown(live_data)


def _relay_payload() -> dict:
    return {
        "as_of": "2026-01-02",
        "emotion_score": 2.15,
        "counts": {"broken_high": 2, "sector": 1, "space": 1, "ebb": 0},
        "items": [
            {
                "name": "思特奇",
                "symbol": "300608.SZ",
                "today_change_pct": -1.55,
                "verdict": {"kind": "sector", "label": "板块内接力"},
            },
            {
                "name": "二六三",
                "symbol": "002467.SZ",
                "today_change_pct": -4.2,
                "verdict": {"kind": "space", "label": "空间接力"},
            },
        ],
        "tomorrow": [
            {
                "name": "思特奇",
                "symbol": "300608.SZ",
                "plate": "芯片",
                "boards": 2,
                "score": 58,
                "tier": "关注",
                "watch": "竞价 -3%~+2% 且量比>2 才算承接",
                "reason": "信号打架，等竞价再看",
                "candidates": ["茂硕电源", "露笑科技"],
            },
        ],
    }


def test_build_markdown_and_text_include_relay(data_dir) -> None:
    data = _payload()
    data["prev_date"] = "2026-01-02"
    relay = _relay_payload()

    assert daily_push.build_title(data, relay) == "竞价擒龙 2026-01-05 · 2 只 · 断板 2 只"

    md = daily_push.build_markdown(data, relay)
    assert "断板接力 · 2026-01-02 收盘断板 → 今日预期" in md
    assert "断板 2 只 · 板块内 1 · 空间 1 · 退潮 0 · 情绪 2.15" in md
    assert "思特奇（300608）" in md
    assert "芯片 · 断 2 板 · 关注 58 分" in md
    assert "读法：信号打架，等竞价再看" in md
    assert "同板块候选：茂硕电源、露笑科技" in md
    assert "断板名单：思特奇 -1.55%（板块内接力）、二六三 -4.20%（空间接力）" in md

    text = daily_push.build_text(data, relay)
    assert "【断板接力 · 2026-01-02 → 今日预期】" in text
    assert "1. 思特奇 300608（芯片）断2板 · 关注 58 分" in text
    assert "断板名单：思特奇 -1.55%（板块内接力）" in text

    empty_relay = {**relay, "items": [], "tomorrow": []}
    assert "当日没有高位断板股" in daily_push.build_markdown(data, empty_relay)
    weak_relay = {**relay, "tomorrow": []}
    assert "没有选出明日预期" in daily_push.build_text(data, weak_relay)


# ---------------------------------------------------------------- 推送配置


def test_load_config_prefers_env_then_json_then_preferences(data_dir, monkeypatch) -> None:
    path = data_dir / "custom" / "longtou" / "push_config.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fromjson",
                "bark_url": "https://api.day.app/abc",
                "wxpusher": {"app_token": "AT_x", "uids": ["U1", "U2"], "topic_ids": [7]},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(daily_push, "_preferences_wecom", lambda: "key=frompref")

    config = daily_push.load_config()
    assert config.wecom_webhook and config.wecom_webhook.endswith("key=fromjson")
    assert config.bark_url == "https://api.day.app/abc"
    assert config.wxpusher_uids == ("U1", "U2")
    assert config.wxpusher_topic_ids == ("7",)
    assert config.channels == ["wecom", "bark", "wxpusher"]

    monkeypatch.setenv(
        "LONGTOU_WECOM_WEBHOOK", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fromenv"
    )
    assert daily_push.load_config().wecom_webhook.endswith("key=fromenv")


def test_load_config_falls_back_to_settings_preference(data_dir, monkeypatch) -> None:
    monkeypatch.setattr(daily_push, "_preferences_wecom", lambda: "key=frompref")
    config = daily_push.load_config()
    assert config.wecom_webhook == "key=frompref"
    assert config.channels == ["wecom"]


def test_load_config_tolerates_utf8_bom(data_dir) -> None:
    path = data_dir / "custom" / "longtou" / "push_config.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps({"bark_url": "https://api.day.app/key123"}).encode("utf-8")
    )
    config = daily_push.load_config()
    assert config.bark_url == "https://api.day.app/key123"
    assert config.channels == ["bark"]


def test_dispatch_sends_to_each_configured_channel(monkeypatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(
        daily_push,
        "send_wecom",
        lambda webhook, title, text, md: calls.append(("wecom", webhook, title)) or True,
    )
    monkeypatch.setattr(
        daily_push,
        "send_bark",
        lambda url, title, text, **kw: calls.append(("bark", url, title, kw)) or False,
    )
    monkeypatch.setattr(
        daily_push,
        "send_wxpusher",
        lambda token, uids, topics, **kw: calls.append(
            ("wxpusher", token, kw.get("content"))
        )
        or True,
    )
    config = daily_push.PushConfig(
        wecom_webhook="w",
        bark_url="https://api.day.app/x",
        wxpusher_token="AT",
        wxpusher_uids=("U1",),
    )

    results = daily_push.dispatch(config, title="T", text="txt", markdown="md")
    assert results == {"wecom": True, "bark": False, "wxpusher": True}
    assert calls[0] == ("wecom", "w", "T")
    assert calls[1] == ("bark", "https://api.day.app/x", "T", {})
    assert calls[2][0] == "wxpusher"
    assert calls[2][2].startswith("## T\n\nmd")


def test_bark_markdown_puts_qinlong_table_in_code_block(data_dir) -> None:
    data = _payload()
    table = daily_push.build_table(data)
    lines = table.splitlines()
    assert lines[0].startswith("名称")
    assert "代码" in lines[0] and "量比" in lines[0]
    assert len(lines) == 2 + 2
    widths = {daily_push._disp_width(line.rstrip("\n")) for line in lines}
    assert len(widths) == 1
    body = "\n".join(lines[2:])
    assert "天元智能" in body and "600000" in body
    assert "汽车零部" in body and "+6.20" in body and "3.21" in body
    assert "—" in body  # 缺失字段也保持列对齐
    assert "🟨 天元智能" in body  # 竞价 6.2% -> 黄色方块
    assert "🟩 平安银行" in body  # 竞价 5.55% -> 绿色方块

    md = daily_push.build_bark_markdown(data)
    assert "```" in md
    assert daily_push.build_table(data) in md
    assert "<font" not in md
    assert "竞价%" in md
    assert "🟥竞价≥9.5" in md

    relay = _relay_payload()
    md_relay = daily_push.build_bark_markdown(data, relay)
    assert daily_push.build_table(data) in md_relay
    assert "断板接力 · 2026-01-02" in md_relay
    assert "🟠 思特奇（300608）" in md_relay
    assert "断板名单：思特奇 -1.55%（板块内接力）" in md_relay
    assert "<font" not in md_relay

    empty_md = daily_push.build_bark_markdown(_payload(rows=False))
    assert "今天没有双前十交集" in empty_md
    assert "```" not in empty_md
    assert daily_push._clip_display("超超临界发电", 10) == "超超临界.."
    assert daily_push._disp_width(daily_push._clip_display("超超临界发电", 10)) == 10


def test_bark_and_wxpusher_payload_shape(monkeypatch) -> None:
    requests: list[tuple[str, dict]] = []

    def fake_post(url: str, payload: dict, *, timeout: float = 15.0) -> dict:
        requests.append((url, payload))
        if "wxpusher" in url:
            return {"code": 1000, "success": True}
        return {"code": 200}

    monkeypatch.setattr(daily_push, "_post_json", fake_post)

    assert daily_push.send_bark("https://api.day.app/abc", "标题", "正文") is True
    assert requests[0][0] == "https://api.day.app/abc"
    assert requests[0][1] == {
        "title": "标题",
        "body": "正文",
        "group": "竞价擒龙",
        "isArchive": 1,
    }
    assert daily_push.send_bark(
        "https://api.day.app/abc", "标题", "正文", markdown="## md"
    )
    assert requests[1][1]["markdown"] == "## md"
    assert "body" not in requests[1][1]

    assert (
        daily_push.send_wxpusher(
            "AT_x", ("U1",), ("7",), title="标题", content="## 标题\n\n正文"
        )
        is True
    )
    assert requests[2][0] == daily_push.WXPUSHER_ENDPOINT
    payload = requests[2][1]
    assert payload["appToken"] == "AT_x"
    assert payload["contentType"] == 3
    assert payload["summary"] == "标题"
    assert payload["uids"] == ["U1"]
    assert payload["topicIds"] == ["7"]

    monkeypatch.setattr(daily_push, "_post_json", lambda url, payload, **kw: {"code": 500})
    assert daily_push.send_bark("https://api.day.app/abc", "标题", "正文") is False
    assert (
        daily_push.send_wxpusher("AT_x", ("U1",), (), title="标题", content="正文") is False
    )


# ---------------------------------------------------------------- 主流程


def test_run_skips_when_already_pushed(data_dir, monkeypatch) -> None:
    state = daily_push.state_path(DAY)
    state.parent.mkdir(parents=True)
    state.write_text(
        json.dumps({"date": DAY.isoformat(), "pushed_at": "2026-01-05 09:26:30"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(daily_push, "load_config", lambda: daily_push.PushConfig())
    monkeypatch.setattr(
        daily_push,
        "ensure_backend",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不应拉起后端")),
    )
    monkeypatch.setattr(
        daily_push,
        "fetch_qinlong",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不应请求接口")),
    )
    assert daily_push.run(day=DAY) == 0


def test_run_dry_run_prints_without_sending_or_recording(data_dir, monkeypatch, capsys) -> None:
    monkeypatch.setattr(daily_push, "load_config", lambda: daily_push.PushConfig())
    monkeypatch.setattr(daily_push, "ensure_backend", lambda *a, **kw: True)
    monkeypatch.setattr(
        daily_push,
        "fetch_qinlong",
        lambda base=None, **kw: _payload(as_of="2025-12-31"),
    )
    day = date(2025, 12, 31)
    assert daily_push.run(day=day, dry_run=True) == 0
    out = capsys.readouterr().out
    assert "竞价擒龙 2025-12-31 · 2 只" in out
    assert "天元智能 600000" in out
    assert not daily_push.state_path(day).exists()


def test_run_sends_records_state_and_reports_no_channels(data_dir, monkeypatch) -> None:
    monkeypatch.setattr(daily_push, "ensure_backend", lambda *a, **kw: True)
    monkeypatch.setattr(daily_push, "fetch_qinlong", lambda base=None, **kw: _payload())
    monkeypatch.setattr(
        daily_push,
        "load_config",
        lambda: daily_push.PushConfig(bark_url="https://api.day.app/abc"),
    )
    sent: list[tuple] = []
    monkeypatch.setattr(
        daily_push,
        "send_bark",
        lambda url, title, text, **kw: sent.append((url, title, text, kw)) or True,
    )
    assert daily_push.run(day=DAY) == 0
    assert len(sent) == 1
    assert sent[0][1] == "竞价擒龙 2026-01-05 · 2 只"
    assert "markdown" in sent[0][3]
    assert "天元智能" in sent[0][3]["markdown"]
    state = json.loads(daily_push.state_path(DAY).read_text(encoding="utf-8"))
    assert state["channels"] == ["bark"]
    assert state["failed"] == []
    assert [p["symbol"] for p in state["picks"]] == ["600000.SH", "000001.SZ"]

    # 无渠道：打印消息并以 2 退出，也不写已推送状态
    monkeypatch.setattr(daily_push, "load_config", lambda: daily_push.PushConfig())
    monkeypatch.setattr(daily_push, "state_path", lambda d: data_dir / "none" / "x.json")
    assert daily_push.run(day=DAY) == 2


def test_run_fetches_relay_for_previous_day_and_appends_section(
    data_dir, monkeypatch
) -> None:
    payload = _payload()
    payload["prev_date"] = "2026-01-02"
    monkeypatch.setattr(daily_push, "ensure_backend", lambda *a, **kw: True)
    monkeypatch.setattr(daily_push, "fetch_qinlong", lambda base=None, **kw: payload)
    monkeypatch.setattr(
        daily_push,
        "load_config",
        lambda: daily_push.PushConfig(bark_url="https://api.day.app/abc"),
    )
    relay_calls: list[str | None] = []

    def fake_relay(base_url=None, *, as_of=None, timeout=120.0):
        relay_calls.append(as_of)
        return _relay_payload()

    monkeypatch.setattr(daily_push, "fetch_relay", fake_relay)
    sent: list[tuple] = []
    monkeypatch.setattr(
        daily_push,
        "send_bark",
        lambda url, title, text, **kw: sent.append((url, title, text, kw)) or True,
    )
    monkeypatch.setattr(
        daily_push, "state_path", lambda d: data_dir / "push" / f"{d.isoformat()}.json"
    )
    assert daily_push.run(day=DAY) == 0
    assert relay_calls == ["2026-01-02"]
    assert sent[0][1] == "竞价擒龙 2026-01-05 · 2 只 · 断板 2 只"
    assert "断板接力 · 2026-01-02" in sent[0][2]
    assert "思特奇 300608" in sent[0][2]


def test_run_still_pushes_when_relay_fetch_fails(data_dir, monkeypatch) -> None:
    payload = _payload()
    payload["prev_date"] = "2026-01-02"
    monkeypatch.setattr(daily_push, "ensure_backend", lambda *a, **kw: True)
    monkeypatch.setattr(daily_push, "fetch_qinlong", lambda base=None, **kw: payload)
    monkeypatch.setattr(
        daily_push,
        "load_config",
        lambda: daily_push.PushConfig(bark_url="https://api.day.app/abc"),
    )
    monkeypatch.setattr(
        daily_push,
        "fetch_relay",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("relay boom")),
    )
    sent: list[tuple] = []
    monkeypatch.setattr(
        daily_push,
        "send_bark",
        lambda url, title, text, **kw: sent.append((url, title, text, kw)) or True,
    )
    monkeypatch.setattr(
        daily_push, "state_path", lambda d: data_dir / "push" / f"{d.isoformat()}.json"
    )
    assert daily_push.run(day=DAY) == 0
    assert sent[0][1] == "竞价擒龙 2026-01-05 · 2 只"
    assert "断板接力" not in sent[0][2]


def test_wait_live_ready_time_constant() -> None:
    assert dt_time(9, 25, 45) == daily_push.LIVE_READY_TIME
    assert daily_push.FEATURE_READY_TIME == "09:24:50"
