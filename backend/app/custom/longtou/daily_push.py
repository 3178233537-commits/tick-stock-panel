"""竞价擒龙每日 09:25 自动推送（附带断板接力）。

由 Windows 计划任务在交易日 09:25 调用::

    backend\\.venv\\Scripts\\python.exe -m app.custom.longtou.daily_push

流程:
  1. 休市（交易日探针判定 False）直接退出；
  2. 确保本机后端在运行，轮询 /api/custom/longtou/qinlong 直到返回**今天**的
     名单（等竞价采集器把 09:25 的 features.parquet 落盘；采集器没跑时允许用
     腾讯竞价兜底，但至少等到 09:25:45）；
  3. 名单写成 markdown / 纯文本，推送到企业微信（设置页 Webhook 或本文件配置）、
     Bark、WxPusher；同时取 T-1 收盘的断板接力（明日预期优选）一起推送；
  4. 成功后在 data/custom/longtou/push/<date>.json 记一笔，同一天重跑默认跳过。

配置（data/custom/longtou/push_config.json，全部可选）::

    {
      "wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...",
      "bark_url": "https://api.day.app/xxxxxxxx",
      "wxpusher": {
        "app_token": "AT_...",
        "uids": ["UID_..."],
        "topic_ids": []
      }
    }

企业微信 Webhook 优先级：环境变量 LONGTOU_WECOM_WEBHOOK > push_config.json >
设置页「企业微信 Webhook」。任一渠道配置了就会推送；全部未配置时只打印内容并
非 0 退出，提醒去配置。若设置页开启了访问密码，需要额外给脚本配 API Token
（环境变量 LONGTOU_PUSH_API_TOKEN，Authorization: Bearer）。

后续要加别的盘前模块（低位首板 / 竞价决断等），在 run() 里多取一份数据、
在 build_markdown()/build_text() 里多拼一段即可。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date
from datetime import time as dt_time
from pathlib import Path
from typing import Any

from app.config import settings
from app.market_time import cn_now, cn_today

logger = logging.getLogger("longtou.push")

# 竞价采集器写 features.parquet 的最后时点（09:25:40 采集窗口 + 落盘耗时）
FEATURE_READY_TIME = "09:24:50"
# 本地没采样时走腾讯竞价兜底，等过了这个点才认为兜底数据已定稿
LIVE_READY_TIME = dt_time(9, 25, 45)
PUSH_GROUP = "竞价擒龙"
WXPUSHER_ENDPOINT = "https://wxpusher.zjiecode.com/api/send/message"
RELAY_KIND_LABEL = {
    "sector": "板块内接力",
    "space": "空间接力",
    "ebb": "退潮",
    "none": "无接力",
}
RELAY_TIER_EMOJI = {"重点": "🔴", "关注": "🟠", "观察": "🟡"}


# ---------------------------------------------------------------- 基础工具


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return None if out != out else out


def _fmt_num(value: Any, digits: int = 2, suffix: str = "") -> str:
    num = _as_float(value)
    if num is None:
        return "—"
    return f"{num:.{digits}f}{suffix}"


def _fmt_pct(value: Any) -> str:
    num = _as_float(value)
    if num is None:
        return "—"
    return f"{num:+.2f}%"


def _fmt_yi(value: Any) -> str:
    num = _as_float(value)
    if num is None:
        return "—"
    return f"{num:.2f}亿"


def _fmt_signed(value: Any, digits: int = 2) -> str:
    num = _as_float(value)
    if num is None:
        return "—"
    return f"{num:+.{digits}f}"


def _fmt_plain(value: Any, digits: int = 2) -> str:
    num = _as_float(value)
    if num is None:
        return "—"
    return f"{num:.{digits}f}"


def _disp_width(text: str) -> int:
    """终端/等宽字体里的显示宽度：中文等全角字符占 2 格。"""
    return sum(
        2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text
    )


def _clip_display(text: str, limit: int) -> str:
    if _disp_width(text) <= limit:
        return text
    out = ""
    for ch in text:
        if _disp_width(out + ch) > limit - 2:
            break
        out += ch
    return out + ".."


def _pad(text: str, width: int, *, right: bool = False) -> str:
    gap = max(0, width - _disp_width(text))
    return (" " * gap + text) if right else (text + " " * gap)


def _gap_emoji(value: Any) -> str:
    """竞价强度色块：Bark markdown 不支持字体颜色，用彩色方块区分强弱。"""
    num = _as_float(value)
    if num is None:
        return "⚪"
    if num >= 9.5:
        return "🟥"
    if num >= 8.0:
        return "🟧"
    if num >= 6.0:
        return "🟨"
    return "🟩"


def _data_dir() -> Path:
    return Path(settings.data_dir)


def _base_url() -> str:
    return f"http://127.0.0.1:{settings.port}"


# ---------------------------------------------------------------- 数据等待


def features_last_time(day: date) -> str | None:
    """当天竞价 features.parquet 里最新的 last_time（文件不存在/读不到返回 None）。"""
    path = (
        _data_dir() / "auction_series" / f"date={day.isoformat()}" / "features.parquet"
    )
    if not path.exists():
        return None
    try:
        import polars as pl

        frame = pl.read_parquet(path, columns=["last_time"])
        if frame.is_empty():
            return None
        values = [str(v) for v in frame["last_time"].drop_nulls().to_list() if v]
        return max(values) if values else None
    except Exception:  # noqa: BLE001 — 采集器正在写文件时可能读到半成品，下一轮重试
        return None


def features_ready(day: date) -> bool:
    last = features_last_time(day)
    return bool(last and last >= FEATURE_READY_TIME)


def _get_json(
    path: str,
    query: dict[str, str] | None = None,
    *,
    base_url: str | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    base = (base_url or _base_url()).rstrip("/")
    url = f"{base}{path}"
    if query:
        url = f"{url}?{urllib.parse.urlencode(query)}"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    token = os.environ.get("LONGTOU_PUSH_API_TOKEN", "").strip()
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"接口返回的不是 JSON 对象: {path}")
    return payload


def fetch_qinlong(
    base_url: str | None = None,
    *,
    as_of: str | None = None,
    fallback: bool = True,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """请求本机竞价擒龙接口（只读 GET）。"""
    query: dict[str, str] = {}
    if as_of:
        query["as_of"] = as_of
        if not fallback:
            query["fallback"] = "false"
    return _get_json(
        "/api/custom/longtou/qinlong",
        query or None,
        base_url=base_url,
        timeout=timeout,
    )


def fetch_relay(
    base_url: str | None = None,
    *,
    as_of: str | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """请求本机断板接力接口（只读 GET）。"""
    query = {"as_of": as_of} if as_of else None
    return _get_json(
        "/api/custom/longtou/relay",
        query,
        base_url=base_url,
        timeout=timeout,
    )


def _health_ok(base_url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{base_url}/health", timeout=4.0) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001 — 后端未起/网络未就绪都按「没起」处理
        return False


def _port_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def ensure_backend(base_url: str | None = None, *, wait_seconds: float = 120.0) -> bool:
    """确保本机后端在跑：没跑就用项目的 venv 拉起 uvicorn，并等 /health 通过。"""
    base = (base_url or _base_url()).rstrip("/")
    if _health_ok(base):
        return True
    port = settings.port
    if not _port_listening(port):
        backend_dir = Path(__file__).resolve().parents[3]
        python = backend_dir / ".venv" / "Scripts" / "python.exe"
        if not python.exists():
            python = Path(sys.executable)
        log_dir = _data_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "auto_backend.out.log").open("ab") as out:
            creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
            subprocess.Popen(
                [
                    str(python),
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    settings.host,
                    "--port",
                    str(settings.port),
                ],
                cwd=str(backend_dir),
                stdout=out,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
                close_fds=True,
            )
        logger.info("本机后端未运行，已自动拉起: %s", python)
    deadline = time.monotonic() + max(1.0, wait_seconds)
    while time.monotonic() < deadline:
        if _health_ok(base):
            return True
        time.sleep(2.0)
    return False


def wait_for_qinlong(
    *,
    day: date,
    base_url: str | None = None,
    wait_seconds: float = 300.0,
    poll_seconds: float = 5.0,
) -> dict[str, Any]:
    """等今天竞价擒龙数据定稿后返回接口数据；超时抛 TimeoutError。

    定稿判据：接口的 as_of == 今天、available=True，且
      - 本地竞价采样已到 09:24:50 之后（优先，不在本地采样后立即返回），或
      - 走腾讯竞价兜底且已过 09:25:45。
    """
    base = (base_url or _base_url()).rstrip("/")
    deadline = time.monotonic() + max(0.0, wait_seconds)
    last_note = "等待今日数据"
    while True:
        local_ready = features_ready(day)
        data: dict[str, Any] | None = None
        try:
            data = fetch_qinlong(base)
        except Exception as exc:  # noqa: BLE001 — 后端刚起/接口瞬断，等下一轮
            last_note = f"接口请求失败: {exc}"
        if data is not None:
            as_of = str(data.get("as_of") or "")
            live = bool(data.get("live"))
            if as_of != day.isoformat():
                last_note = f"接口日期还停在 {as_of or '—'}（今日日线/竞价未就绪）"
            elif (data.get("available") and local_ready) or (data.get("available") and live and cn_now().time() >= LIVE_READY_TIME):
                return data
            elif live and not data.get("available"):
                last_note = f"腾讯竞价兜底暂不可用: {data.get('reason') or '未知'}"
            elif live:
                last_note = "等本地竞价采样落盘（腾讯兜底已可用）"
            else:
                last = features_last_time(day)
                last_note = f"等今日竞价采样落盘（本地最新 {last or '无'}）"
        if time.monotonic() >= deadline:
            raise TimeoutError(f"等待今日竞价擒龙数据超时: {last_note}")
        time.sleep(poll_seconds)


# ---------------------------------------------------------------- 消息拼装


def _row_symbol(row: dict[str, Any]) -> str:
    return str(row.get("symbol") or "").split(".")[0]


def _source_note(data: dict[str, Any]) -> str:
    if data.get("live"):
        return "腾讯竞价兜底"
    rows = data.get("rows") or []
    srcs = {str(r.get("auction_src") or "") for r in rows}
    if "tencent" in srcs:
        return "本地 09:15–09:25 采样 + 腾讯补齐"
    return "本地 09:15–09:25 采样"


def build_title(data: dict[str, Any], relay: dict[str, Any] | None = None) -> str:
    rows = data.get("rows") or []
    title = f"竞价擒龙 {data.get('as_of') or ''} · {len(rows)} 只"
    if relay and relay.get("as_of"):
        title += f" · 断板 {len(relay.get('items') or [])} 只"
    return title


def _relay_note(relay: dict[str, Any]) -> str:
    counts = relay.get("counts") or {}
    parts = [
        f"断板 {counts.get('broken_high', len(relay.get('items') or []))} 只",
        f"板块内 {counts.get('sector', 0)}",
        f"空间 {counts.get('space', 0)}",
        f"退潮 {counts.get('ebb', 0)}",
    ]
    emotion = _as_float(relay.get("emotion_score"))
    if emotion is not None:
        parts.append(f"情绪 {emotion:.2f}")
    return " · ".join(parts)


def _relay_markdown_lines(relay: dict[str, Any], *, html_font: bool = True) -> list[str]:
    """断板接力 markdown 段（企业微信 / Bark 共用的正文行，不含前导分隔线）。"""
    lines = [
        f"**断板接力 · {relay.get('as_of')} 收盘断板 → 今日预期**",
        f"> {_relay_note(relay)}",
        "",
    ]
    tomorrow = relay.get("tomorrow") or []
    items = relay.get("items") or []
    if not items:
        lines.append("当日没有高位断板股。")
        lines.append("")
        return lines
    if not tomorrow:
        lines.append("没有选出明日预期（断板质量都偏弱），只观察不参与。")
        lines.append("")
    else:
        lines.append("**明日预期（优选）**")
        for idx, row in enumerate(tomorrow, 1):
            tier_emoji = RELAY_TIER_EMOJI.get(str(row.get("tier") or "观察"), "⚪")
            lines.append(
                f"**{idx}. {tier_emoji} {row.get('name') or ''}（{_row_symbol(row)}）** "
                f"{row.get('plate') or '—'} · 断 {row.get('boards', '—')} 板 · "
                f"{row.get('tier') or '观察'} {row.get('score', '—')} 分"
            )
            if row.get("reason"):
                lines.append(f"> 读法：{row['reason']}")
            if row.get("watch"):
                lines.append(f"> 盯：{row['watch']}")
            cands = row.get("candidates") or []
            if cands:
                lines.append(f"> 同板块候选：{'、'.join(str(c) for c in cands)}")
            lines.append("")
    names = []
    for item in items:
        verdict = item.get("verdict") or {}
        label = verdict.get("label") or RELAY_KIND_LABEL.get(
            verdict.get("kind") or "", "—"
        )
        names.append(
            f"{item.get('name') or ''} "
            f"{_fmt_pct(item.get('today_change_pct'))}（{label}）"
        )
    name_line = f"断板名单：{'、'.join(names)}"
    lines.append(f'<font color="comment">{name_line}</font>' if html_font else name_line)
    lines.append("")
    return lines


def build_table(data: dict[str, Any]) -> str:
    """竞价擒龙等宽表格（放在 markdown 代码块里，按显示宽度对齐）。"""
    rows = data.get("rows") or []
    header = ["名称", "代码", "板块", "板", "竞价%", "量比", "额%"]
    limits = [12, 6, 10, 2, 7, 5, 5]
    body: list[list[str]] = []
    for row in rows:
        body.append(
            [
                f"{_gap_emoji(row.get('gap_pct'))} {row.get('name') or '—'}",
                _row_symbol(row) or "—",
                str(row.get("plate") or "—"),
                str(row.get("boards", "—")),
                _fmt_signed(row.get("gap_pct"), 2),
                _fmt_plain(row.get("vol_ratio48"), 2),
                _fmt_plain(row.get("amt_ratio_pct"), 1),
            ]
        )
    clipped = [
        [
            _clip_display(cell, limits[i]) if i in (0, 2) else cell
            for i, cell in enumerate(row)
        ]
        for row in body
    ]
    widths = [
        max([_disp_width(header[i])] + [_disp_width(row[i]) for row in clipped])
        for i in range(len(header))
    ]

    def _line(cells: list[str]) -> str:
        return " ".join(
            _pad(cells[i], widths[i], right=i >= 3) for i in range(len(widths))
        ).rstrip()

    out = [_line(header), " ".join("-" * w for w in widths)]
    out.extend(_line(row) for row in clipped)
    return "\n".join(out)


def build_bark_markdown(
    data: dict[str, Any], relay: dict[str, Any] | None = None
) -> str:
    """Bark 正文：竞价擒龙用等宽代码块表格，断板接力沿用列表。"""
    rows = data.get("rows") or []
    top_n = data.get("top_n", 10)
    lines = [
        f"**昨涨停 {data.get('pool_size', 0)} · 过闸门 {data.get('passed', 0)} · "
        f"双前{top_n}交集 {len(rows)}**",
        "",
    ]
    if not rows:
        lines.append("**今天没有双前十交集** — 强势和放量没有重合，宁缺勿滥。")
    else:
        lines.append("```")
        lines.append(build_table(data))
        lines.append("```")
        lines.append(
            "🟥竞价≥9.5 · 🟧≥8 · 🟨≥6 · 🟩<6 ｜ 量比×48 ｜ 额%=竞价额÷昨成交额"
        )
    if relay and relay.get("as_of"):
        lines.append("")
        lines.append("---")
        lines.extend(_relay_markdown_lines(relay, html_font=False))
    lines.append(f"数据：{_source_note(data)} · 9:25 定稿，仅供观察")
    return "\n".join(lines)


def build_markdown(
    data: dict[str, Any], relay: dict[str, Any] | None = None
) -> str:
    """企业微信 markdown 正文（标题由调用方/适配器加）。"""
    rows = data.get("rows") or []
    top_n = data.get("top_n", 10)
    lines = [
        f"> 昨涨停 {data.get('pool_size', 0)} 只 · 过闸门 {data.get('passed', 0)} 只 · "
        f"双前{top_n}交集 **{len(rows)} 只**",
        "",
    ]
    if not rows:
        lines.append("**今天没有双前十交集** — 强势和放量没有重合，宁缺勿滥。")
    else:
        for idx, row in enumerate(rows, 1):
            lines.append(
                f"**{idx}. {row.get('name') or ''}（{_row_symbol(row)}）**"
            )
            lines.append(
                f"> {row.get('plate') or '—'} · 昨 {row.get('boards', '—')} 板 · "
                f"竞价 **{_fmt_pct(row.get('gap_pct'))}** · "
                f"量比 {_fmt_num(row.get('vol_ratio48'), 2)}"
            )
            lines.append(
                f"> 竞价额 {_fmt_yi(row.get('auc_amount_yi'))}（占昨额 "
                f"{_fmt_num(row.get('amt_ratio_pct'), 1)}%） · 开盘换手 "
                f"{_fmt_num(row.get('open_turnover_pct'), 2)}% · 流通 "
                f"{_fmt_yi(row.get('circ_yi'))}"
            )
            lines.append("")
    if relay and relay.get("as_of"):
        lines.append("---")
        lines.extend(_relay_markdown_lines(relay))
    lines.append(
        f'<font color="comment">数据：{_source_note(data)} · 9:25 定稿，'
        "仅供观察，不构成买卖建议</font>"
    )
    return "\n".join(lines)


def build_text(data: dict[str, Any], relay: dict[str, Any] | None = None) -> str:
    """纯文本正文（Bark / 企业微信文本兜底用）。"""
    rows = data.get("rows") or []
    top_n = data.get("top_n", 10)
    lines = [
        f"昨涨停 {data.get('pool_size', 0)} 只 · 过闸门 {data.get('passed', 0)} 只 · "
        f"双前{top_n}交集 {len(rows)} 只",
        "",
    ]
    if not rows:
        lines.append("今天没有双前十交集 — 强势和放量没有重合，宁缺勿滥。")
    else:
        for idx, row in enumerate(rows, 1):
            lines.append(
                f"{idx}. {row.get('name') or ''} {_row_symbol(row)}"
                f"（{row.get('plate') or '—'}）"
            )
            lines.append(
                f"   昨{row.get('boards', '—')}板 · 竞价 {_fmt_pct(row.get('gap_pct'))} · "
                f"量比 {_fmt_num(row.get('vol_ratio48'), 2)} · "
                f"竞价额 {_fmt_yi(row.get('auc_amount_yi'))}"
                f"（占昨 {_fmt_num(row.get('amt_ratio_pct'), 1)}%） · "
                f"开盘换手 {_fmt_num(row.get('open_turnover_pct'), 2)}% · "
                f"流通 {_fmt_yi(row.get('circ_yi'))}"
            )
    if relay and relay.get("as_of"):
        lines.append("")
        lines.append(f"【断板接力 · {relay.get('as_of')} → 今日预期】")
        lines.append(_relay_note(relay))
        tomorrow = relay.get("tomorrow") or []
        items = relay.get("items") or []
        if not items:
            lines.append("当日没有高位断板股。")
        else:
            if not tomorrow:
                lines.append("没有选出明日预期（断板质量都偏弱），只观察不参与。")
            else:
                for idx, row in enumerate(tomorrow, 1):
                    lines.append(
                        f"{idx}. {row.get('name') or ''} {_row_symbol(row)}"
                        f"（{row.get('plate') or '—'}）断{row.get('boards', '—')}板 · "
                        f"{row.get('tier') or '观察'} {row.get('score', '—')} 分"
                    )
                    if row.get("reason"):
                        lines.append(f"   读法：{row['reason']}")
                    if row.get("watch"):
                        lines.append(f"   盯：{row['watch']}")
                    cands = row.get("candidates") or []
                    if cands:
                        lines.append(f"   同板块候选：{'、'.join(str(c) for c in cands)}")
            names = []
            for item in items:
                verdict = item.get("verdict") or {}
                label = verdict.get("label") or RELAY_KIND_LABEL.get(
                    verdict.get("kind") or "", "—"
                )
                names.append(
                    f"{item.get('name') or ''} "
                    f"{_fmt_pct(item.get('today_change_pct'))}（{label}）"
                )
            lines.append(f"断板名单：{'、'.join(names)}")
    lines.append("")
    lines.append(f"数据：{_source_note(data)} · 9:25 定稿，仅供观察，不构成买卖建议")
    return "\n".join(lines)


# ---------------------------------------------------------------- 推送渠道


@dataclass(frozen=True)
class PushConfig:
    wecom_webhook: str | None = None
    bark_url: str | None = None
    wxpusher_token: str | None = None
    wxpusher_uids: tuple[str, ...] = ()
    wxpusher_topic_ids: tuple[str, ...] = ()

    @property
    def channels(self) -> list[str]:
        out: list[str] = []
        if self.wecom_webhook:
            out.append("wecom")
        if self.bark_url:
            out.append("bark")
        if self.wxpusher_token and (self.wxpusher_uids or self.wxpusher_topic_ids):
            out.append("wxpusher")
        return out


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        # utf-8-sig: 兼容 Windows 记事本/Set-Content 写出的 BOM
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.warning("读取 JSON 失败: %s", path)
        return {}
    return raw if isinstance(raw, dict) else {}


def _str_list(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(x).strip() for x in value if str(x).strip())


def _preferences_wecom() -> str:
    try:
        from app.services.preferences import get_wecom_webhook_url

        return (get_wecom_webhook_url() or "").strip()
    except Exception:  # noqa: BLE001 — 偏好文件缺失/损坏不影响推送脚本判断其它渠道
        return ""


def load_config() -> PushConfig:
    raw = _read_json_file(_data_dir() / "custom" / "longtou" / "push_config.json")
    wecom = (
        os.environ.get("LONGTOU_WECOM_WEBHOOK", "").strip()
        or str(raw.get("wecom_webhook") or "").strip()
        or _preferences_wecom()
    )
    bark = (
        os.environ.get("LONGTOU_BARK_URL", "").strip()
        or str(raw.get("bark_url") or "").strip()
    )
    wx = raw.get("wxpusher") if isinstance(raw.get("wxpusher"), dict) else {}
    token = (
        os.environ.get("LONGTOU_WXPUSHER_TOKEN", "").strip()
        or str(wx.get("app_token") or "").strip()
    )
    uids = _str_list(os.environ.get("LONGTOU_WXPUSHER_UIDS", "")) or _str_list(wx.get("uids"))
    topic_ids = _str_list(os.environ.get("LONGTOU_WXPUSHER_TOPIC_IDS", "")) or _str_list(
        wx.get("topic_ids")
    )
    return PushConfig(
        wecom_webhook=wecom or None,
        bark_url=bark or None,
        wxpusher_token=token or None,
        wxpusher_uids=uids,
        wxpusher_topic_ids=topic_ids,
    )


def _post_json(url: str, payload: dict[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    try:
        parsed = json.loads(body)
    except ValueError:
        return {"raw": body}
    return parsed if isinstance(parsed, dict) else {"raw": body}


def send_wecom(webhook: str, title: str, text: str, markdown: str) -> bool:
    """企业微信群机器人：先发 markdown，失败再退回纯文本。"""
    from app.services import webhook_adapter

    if webhook_adapter.send_wecom_markdown(webhook, title, markdown):
        return True
    logger.warning("企业微信 markdown 推送失败，回退纯文本重试")
    return webhook_adapter.send_wecom(webhook, title, text)


def send_bark(
    url: str,
    title: str,
    body: str,
    *,
    markdown: str | None = None,
    timeout: float = 15.0,
) -> bool:
    """Bark 推送（url = Bark App 里的设备地址，如 https://api.day.app/xxxx）。"""
    payload = {"title": title, "group": PUSH_GROUP, "isArchive": 1}
    if markdown:
        # Bark 传 markdown 后忽略 body；两个都带会超 APNS 4KB 限制（PayloadTooLarge）
        payload["markdown"] = markdown
    else:
        payload["body"] = body
    try:
        result = _post_json(url, payload, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 — 推送失败只记日志，不阻断其它渠道
        logger.warning("Bark 推送失败: %s", exc)
        return False
    if result.get("code") == 200:
        return True
    logger.warning("Bark 推送业务失败: %s", result)
    return False


def send_wxpusher(
    token: str,
    uids: tuple[str, ...],
    topic_ids: tuple[str, ...],
    *,
    title: str,
    content: str,
    timeout: float = 15.0,
) -> bool:
    """WxPusher 推送（contentType=3 markdown）。"""
    payload: dict[str, Any] = {
        "appToken": token,
        "content": content,
        "summary": title[:90],
        "contentType": 3,
        "uids": list(uids),
        "topicIds": list(topic_ids),
    }
    try:
        result = _post_json(WXPUSHER_ENDPOINT, payload, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        logger.warning("WxPusher 推送失败: %s", exc)
        return False
    if result.get("code") == 1000 or result.get("success") is True:
        return True
    logger.warning("WxPusher 推送业务失败: %s", result)
    return False


def dispatch(
    config: PushConfig,
    *,
    title: str,
    text: str,
    markdown: str,
    bark_markdown: str | None = None,
) -> dict[str, bool]:
    """按已配置渠道逐个推送，返回 {渠道: 是否成功}。"""
    results: dict[str, bool] = {}
    if config.wecom_webhook:
        results["wecom"] = send_wecom(config.wecom_webhook, title, text, markdown)
    if config.bark_url:
        if bark_markdown:
            results["bark"] = send_bark(
                config.bark_url, title, text, markdown=bark_markdown
            )
        else:
            results["bark"] = send_bark(config.bark_url, title, text)
    if config.wxpusher_token and (config.wxpusher_uids or config.wxpusher_topic_ids):
        results["wxpusher"] = send_wxpusher(
            config.wxpusher_token,
            config.wxpusher_uids,
            config.wxpusher_topic_ids,
            title=title,
            content=f"## {title}\n\n{markdown}",
        )
    return results


# ---------------------------------------------------------------- 去重状态


def state_path(day: date) -> Path:
    return _data_dir() / "custom" / "longtou" / "push" / f"{day.isoformat()}.json"


def already_pushed(day: date) -> dict[str, Any] | None:
    path = state_path(day)
    if not path.exists():
        return None
    return _read_json_file(path) or {"date": day.isoformat()}


def record_push(day: date, *, data: dict[str, Any], results: dict[str, bool]) -> None:
    path = state_path(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "date": day.isoformat(),
        "pushed_at": cn_now().strftime("%Y-%m-%d %H:%M:%S"),
        "channels": sorted(k for k, v in results.items() if v),
        "failed": sorted(k for k, v in results.items() if not v),
        "picks": data.get("rows") or [],
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _notify_failure(config: PushConfig, day: date, reason: str) -> None:
    if not config.channels:
        return
    title = f"竞价擒龙失败 {day.isoformat()}"
    text = f"竞价擒龙自动推送失败：\n{reason}\n请检查本机后端与竞价采集器。"
    try:
        dispatch(config, title=title, text=text, markdown=text)
    except Exception as exc:  # noqa: BLE001 — 失败通知本身绝不能抛
        logger.warning("推送失败通知也失败了: %s", exc)


# ---------------------------------------------------------------- 主流程


def run(
    *,
    day: date | None = None,
    dry_run: bool = False,
    force: bool = False,
    wait_seconds: float = 300.0,
) -> int:
    target_day = day or cn_today()
    config = load_config()
    base_url = _base_url()

    if day is None:
        from app.services import trading_day

        if trading_day.is_trading_day() is False:
            logger.info("今天（%s）休市，跳过竞价擒龙推送", target_day)
            return 0

    if not dry_run and not force:
        previous = already_pushed(target_day)
        if previous is not None:
            logger.info(
                "%s 已经推送过（%s），跳过；要重推加 --force",
                target_day,
                previous.get("pushed_at") or "—",
            )
            return 0

    if not ensure_backend(base_url):
        logger.error("本机后端未能启动，无法获取竞价擒龙数据")
        if not dry_run:
            _notify_failure(config, target_day, "本机后端未能启动（3018 /health 不通）")
        return 1

    try:
        is_today = target_day == cn_today()
        if is_today:
            data = wait_for_qinlong(day=target_day, base_url=base_url, wait_seconds=wait_seconds)
        else:
            data = fetch_qinlong(
                base_url, as_of=target_day.isoformat(), fallback=False
            )
            if str(data.get("as_of")) != target_day.isoformat() or not data.get("available"):
                raise RuntimeError(data.get("reason") or "该日没有竞价数据")
    except Exception as exc:  # noqa: BLE001 — 任何取数失败都走失败通知并返回非 0
        logger.error("获取竞价擒龙失败: %s", exc)
        if not dry_run:
            _notify_failure(config, target_day, str(exc))
        return 1

    relay = None
    relay_day = str(data.get("prev_date") or "")
    if relay_day:
        try:
            relay = fetch_relay(base_url, as_of=relay_day)
        except Exception as exc:  # noqa: BLE001 — 断板接力失败不影响擒龙推送
            logger.warning("获取断板接力失败（%s），本次只推擒龙: %s", relay_day, exc)

    title = build_title(data, relay)
    markdown = build_markdown(data, relay)
    text = build_text(data, relay)
    bark_markdown = build_bark_markdown(data, relay)

    if dry_run:
        print(f"=== {title} ===")
        print(text)
        return 0

    if not config.channels:
        print(f"=== {title} ===")
        print(text)
        logger.error(
            "没有配置任何推送渠道：请在设置页填写「企业微信 Webhook」，"
            "或创建 data/custom/longtou/push_config.json（Bark / WxPusher）"
        )
        return 2

    results = dispatch(
        config,
        title=title,
        text=text,
        markdown=markdown,
        bark_markdown=bark_markdown,
    )
    logger.info("推送结果: %s", results)
    usably_sent = any(results.values())
    record_push(target_day, data=data, results=results)
    if not usably_sent:
        logger.error("所有推送渠道都失败了: %s", results)
        return 1
    return 0


def _setup_logging() -> None:
    log_dir = _data_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_dir / "longtou_push.log", encoding="utf-8"),
        ],
        force=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="竞价擒龙每日 09:25 自动推送")
    parser.add_argument("--date", help="手动补发/回放某个竞价日（YYYY-MM-DD），默认今天")
    parser.add_argument("--dry-run", action="store_true", help="只打印消息，不发送也不记录")
    parser.add_argument("--force", action="store_true", help="忽略当天已推送记录，强制再推一次")
    parser.add_argument(
        "--wait",
        type=float,
        default=300.0,
        help="等待今日竞价数据落盘的最长秒数（默认 300）",
    )
    args = parser.parse_args(argv)
    _setup_logging()
    day: date | None = None
    if args.date:
        try:
            day = date.fromisoformat(args.date)
        except ValueError:
            logger.error("--date 不是合法日期: %s", args.date)
            return 2
    return run(day=day, dry_run=args.dry_run, force=args.force, wait_seconds=args.wait)


if __name__ == "__main__":
    raise SystemExit(main())
