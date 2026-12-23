"""龙头战法用到的外部数据源（东财自由流通、腾讯竞价量额）。

只做两件事，且全部可注入失败兜底：
- 东财 F10 十大股东 → ≥5% 股东合计占流通股比例 → 自由流通股本（对齐原工具口径）。
- 腾讯分钟线第一根 → 当日集合竞价成交量/额（原工具就是这么取 jj_lb / jj_hs / jj_ar 的分子）。

网络失败一律返回 None，调用方回退到本地 parquet，不让页面报错。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# 东财 F10 十大股东（含 ≥5% 股东占流通股比例）
EM_FREEHOLDERS = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get"
    "?reportName=RPT_F10_EH_FREEHOLDERS&columns=ALL"
    "&filter=(SECURITY_CODE=%22{symbol}%22)"
    "&pageSize=10&sortColumns=END_DATE,HOLDER_RANK&sortTypes=-1,1"
)
EM_REFERER = "https://data.eastmoney.com/"

# 腾讯分钟线（第一根即集合竞价撮合，09:25 或并入 09:30）
TX_MINUTE = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/minute/query?code={code}"

FREE_FLOAT_TTL = 7 * 86400  # 股东数据按季更新，一周刷新足够
AUCTION_TTL = 6 * 3600

Fetch = Callable[..., Any]


def http_json(url: str, *, headers: dict[str, str] | None = None, timeout: float = 10.0) -> Any:
    """最小 JSON GET；任何异常返回 None（调用方负责兜底）。"""
    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        LOGGER.warning("上游请求失败 %s: %s", url.split("?")[0], exc)
        return None


def sum_free_holder_ratio(rows: list[dict[str, Any]], *, latest_only: bool = True) -> float | None:
    """把东财十大股东行聚合成「≥5% 股东合计占流通股比例」（0~1）。

    只取最新报告期（END_DATE 最大）的股东，避免把历史期重复计入；
    单只股东占比缺失时退回 HOLD_NUM_RATIO（部分老数据只有这个字段）。
    """
    if not rows:
        return None
    latest = max((str(r.get("END_DATE") or "") for r in rows), default="")
    picked = [r for r in rows if not latest_only or str(r.get("END_DATE") or "") == latest]
    total = 0.0
    seen = 0
    for row in picked:
        raw = row.get("FREE_HOLDNUM_RATIO")
        if raw is None:
            raw = row.get("HOLD_NUM_RATIO")
        try:
            ratio = float(raw)
        except (TypeError, ValueError):
            continue
        if ratio >= 5.0:  # 东财这里给的是百分数
            total += ratio
            seen += 1
    if seen == 0:
        return (latest and 0.0) or None
    return min(0.95, total / 100.0)


@dataclass(slots=True)
class TencentAuction:
    time: str
    price: float
    volume_shares: float
    amount: float


def parse_tencent_minute_line(line: Any) -> TencentAuction | None:
    """解析腾讯分钟线的一行："0930 4.20 152286 63960120.00"（量单位手）。"""
    text = str(line or "").strip()
    parts = text.split()
    if len(parts) < 4:
        return None
    try:
        price = float(parts[1])
        volume = float(parts[2]) * 100.0
        amount = float(parts[3])
    except (TypeError, ValueError):
        return None
    if price <= 0 or volume <= 0:
        return None
    clock = parts[0]
    if len(clock) == 4 and clock.isdigit():
        clock = f"{clock[:2]}:{clock[2:]}"
    return TencentAuction(time=clock, price=price, volume_shares=volume, amount=amount)


def tencent_code(symbol: str) -> str | None:
    """600000.SH / 600000 → sh600000；000001.SZ → sz000001；8/4 开头 → bj。"""
    raw = str(symbol or "").strip().upper()
    code = raw.split(".")[0]
    if len(code) != 6 or not code.isdigit():
        return None
    if raw.endswith(".SH") or raw.endswith(".SZ") or raw.endswith(".BJ"):
        return ("sh" if raw.endswith(".SH") else "sz" if raw.endswith(".SZ") else "bj") + code
    if code[0] in "69":
        return "sh" + code
    if code[0] in "03":
        return "sz" + code
    if code[0] in "48":
        return "bj" + code
    return None


def tencent_auction(symbol: str, *, fetch: Fetch = http_json, timeout: float = 4.0) -> TencentAuction | None:
    """当日集合竞价成交量/额（腾讯分钟线第一根，与原工具同一口径）。"""
    code = tencent_code(symbol)
    if not code:
        return None
    payload = fetch(TX_MINUTE.format(code=code), timeout=timeout)
    node = ((payload or {}).get("data") or {}).get(code) or {}
    inner = node.get("data") or {}
    lines = inner.get("data") if isinstance(inner, dict) else inner
    if not isinstance(lines, list) or not lines:
        return None
    return parse_tencent_minute_line(lines[0])


class FreeFloatStore:
    """东财自由流通占比的本地缓存（data/custom/longtou/free_float.json）。"""

    def __init__(self, data_dir: Path | str, *, fetch: Fetch = http_json) -> None:
        self.path = Path(data_dir) / "custom" / "longtou" / "free_float.json"
        self._fetch = fetch
        self._lock = threading.Lock()
        self._rows: dict[str, dict[str, Any]] | None = None

    def _load(self) -> dict[str, dict[str, Any]]:
        if self._rows is not None:
            return self._rows
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self._rows = raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError):
            self._rows = {}
        return self._rows

    def _save(self) -> None:
        rows = self._rows or {}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:  # 缓存写失败不该影响页面
            LOGGER.warning("自由流通缓存写入失败: %s", exc)

    def ratio(self, symbol: str) -> float | None:
        """≥5% 股东合计占流通股比例（0~1）；无数据返回 None。"""
        code = str(symbol or "").split(".")[0]
        if not code:
            return None
        rows = self._load()
        hit = rows.get(code)
        if hit and time.time() - float(hit.get("ts") or 0) < FREE_FLOAT_TTL:
            value = hit.get("ratio")
            return float(value) if value is not None else None
        return None

    def ensure(self, symbols: list[str], *, workers: int = 6) -> int:
        """批量补齐缓存里没有的股票，返回新抓到的数量。"""
        rows = self._load()
        now = time.time()
        todo: list[str] = []
        for symbol in symbols:
            code = str(symbol or "").split(".")[0]
            if len(code) != 6 or not code.isdigit() or code in todo:
                continue
            hit = rows.get(code)
            if hit and now - float(hit.get("ts") or 0) < FREE_FLOAT_TTL:
                continue
            todo.append(code)
        if not todo:
            return 0

        def _one(code: str) -> tuple[str, float | None]:
            payload = self._fetch(
                EM_FREEHOLDERS.format(symbol=code),
                headers={"Referer": EM_REFERER},
                timeout=8.0,
            )
            items = (((payload or {}).get("result") or {}).get("data")) or []
            return code, sum_free_holder_ratio([r for r in items if isinstance(r, dict)])

        added = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for code, ratio in pool.map(_one, todo):
                with self._lock:
                    rows[code] = {"ratio": ratio, "ts": now}
                    if ratio is not None:
                        added += 1
        with self._lock:
            self._rows = rows
            self._save()
        return added
