"""新浪财经公开行情端点客户端(纯 HTTP, 无需 Key)。

两个端点:
  1. ``quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData``
     分钟 K, ``scale=1`` 为 1 分钟; ``datalen`` 服务端上限 1023 根(实测 2000 返回错误),
     即最近约 5 个交易日。
  2. ``hq.sinajs.cn/list=...`` 批量快照, 一次请求可带数百只标的,
     返回文本 ``var hq_str_sh600519="名称,今开,昨收,现价,...,买一量,买一价,...,卖五量,卖五价,日期,时间,..";``

口径提醒(契约见 docs/plugin-development.md):
  - 分钟 K 的 ``volume`` 上游是**股**, provider 内显式 /100 转手;
  - 快照买卖量为**股**, 同样 /100 转手;
  - 价格均为**不复权原始价**。
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime

import httpx

logger = logging.getLogger(__name__)

_KLINE_URL = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
_QUOTE_URL = "https://hq.sinajs.cn/list="

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_KLINE_HEADERS = {"User-Agent": _UA, "Referer": "https://quotes.sina.cn/"}
_QUOTE_HEADERS = {"User-Agent": _UA, "Referer": "https://finance.sina.com.cn/"}

_MAX_BARS = 1023          # 服务端上限: 实测 datalen=2000 直接报错
_QUOTE_BATCH = 500        # 单次快照标的数(实测 500 正常, 留足余量)
_QUOTE_INTERVAL_S = 0.15  # 批次间隔, 避免触发上游限流

_EXCHANGE_PREFIX = {"SH": "sh", "SZ": "sz", "BJ": "bj"}


class SinaError(RuntimeError):
    """新浪接口异常(网络/结构变化)。"""


def to_sina_symbol(symbol: str) -> str | None:
    """内部代码 ``600519.SH`` → 新浪代码 ``sh600519``。无法识别返回 None。"""
    text = (symbol or "").strip().upper()
    if "." not in text:
        return None
    code, _, suffix = text.partition(".")
    prefix = _EXCHANGE_PREFIX.get(suffix)
    if not prefix or not code.isdigit():
        return None
    return f"{prefix}{code}"


def to_internal_symbol(sina_symbol: str) -> str | None:
    """新浪代码 ``sh600519`` → 内部代码 ``600519.SH``。"""
    text = (sina_symbol or "").strip().lower()
    if len(text) < 3:
        return None
    prefix, code = text[:2], text[2:]
    suffix = {"sh": "SH", "sz": "SZ", "bj": "BJ"}.get(prefix)
    if not suffix or not code.isdigit():
        return None
    return f"{code}.{suffix}"


class SinaClient:
    """轻量 httpx 客户端; 实例由 provider 持有并复用。"""

    def __init__(self, timeout: float = 20.0) -> None:
        self._kline = httpx.Client(timeout=timeout, headers=_KLINE_HEADERS, follow_redirects=True)
        self._quote = httpx.Client(timeout=timeout, headers=_QUOTE_HEADERS, follow_redirects=True)
        self._last_quote_at = 0.0

    def close(self) -> None:
        for client in (self._kline, self._quote):
            try:
                client.close()
            except Exception:  # noqa: BLE001 — close 失败不影响进程退出
                pass

    # ---- 分钟 K ----
    def minute_bars(self, sina_symbol: str, datalen: int = _MAX_BARS) -> list[dict]:
        """最近 ``datalen`` 根 1 分钟 K; 空数据返回 []。"""
        params = {
            "symbol": sina_symbol,
            "scale": 1,
            "ma": "no",
            "datalen": max(1, min(int(datalen), _MAX_BARS)),
        }
        try:
            resp = self._kline.get(_KLINE_URL, params=params)
        except httpx.HTTPError as exc:
            raise SinaError(f"分钟K请求失败 {sina_symbol}: {exc}") from exc
        if resp.status_code != 200:
            raise SinaError(f"分钟K HTTP {resp.status_code} {sina_symbol}")
        body = (resp.text or "").strip()
        if not body or body in ("null", "[]"):
            return []
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise SinaError(f"分钟K响应无法解析 {sina_symbol}: {body[:80]}") from exc
        return data if isinstance(data, list) else []

    # ---- 批量快照(含五档) ----
    def quotes(self, symbols: list[str]) -> dict[str, list[str]]:
        """批量快照 → ``{新浪代码: 字段列表}``; 失败软返回已拿到的部分。"""
        out: dict[str, list[str]] = {}
        sina_symbols = [s for s in (to_sina_symbol(x) for x in symbols) if s]
        for i in range(0, len(sina_symbols), _QUOTE_BATCH):
            batch = sina_symbols[i : i + _QUOTE_BATCH]
            if self._last_quote_at:
                gap = _QUOTE_INTERVAL_S - (time.time() - self._last_quote_at)
                if gap > 0:
                    time.sleep(gap)
            try:
                resp = self._quote.get(_QUOTE_URL + ",".join(batch))
            except httpx.HTTPError as exc:
                logger.warning("新浪快照批次失败(第 %d 批): %s", i // _QUOTE_BATCH + 1, exc)
                self._last_quote_at = time.time()
                continue
            self._last_quote_at = time.time()
            if resp.status_code != 200:
                logger.warning("新浪快照 HTTP %s (第 %d 批)", resp.status_code, i // _QUOTE_BATCH + 1)
                continue
            out.update(_parse_quote_text(resp.content))
        return out


def _parse_quote_text(raw: bytes) -> dict[str, list[str]]:
    """解析 ``var hq_str_xxx="a,b,c";`` 形式的多行响应(GBK 编码)。"""
    text = raw.decode("gbk", errors="replace")
    out: dict[str, list[str]] = {}
    for line in text.split(";"):
        line = line.strip()
        if not line.startswith("var hq_str_"):
            continue
        head, _, tail = line.partition("=")
        code = head[len("var hq_str_") :].strip()
        payload = tail.strip().strip('"')
        if not payload:
            continue  # 停牌/代码不存在时新浪返回空串
        out[code] = payload.split(",")
    return out


def quote_time_ms(fields: list[str]) -> int | None:
    """快照里的 ``日期,时间`` (字段 30/31, 北京时间) → 毫秒时间戳。"""
    if len(fields) < 32:
        return None
    date_text, time_text = fields[30].strip(), fields[31].strip()
    if not date_text or not time_text:
        return None
    try:
        dt = datetime.strptime(f"{date_text} {time_text}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


__all__ = [
    "SinaClient",
    "SinaError",
    "quote_time_ms",
    "to_internal_symbol",
    "to_sina_symbol",
]
