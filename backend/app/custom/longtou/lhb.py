"""东财龙虎榜每日明细（按净买入额取前 N，供「总结池」复盘用）。

数据来自 `datacenter-web.eastmoney.com` 的公开接口，一次请求返回当日全部上榜个股
（同一只票可能因多个上榜原因出现多行，这里按代码去重、取净买入额最大的那行）。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date
from pathlib import Path
from typing import Any

from app.custom.longtou import sources

logger = logging.getLogger(__name__)

LHB_URL = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get"
    "?reportName=RPT_DAILYBILLBOARD_DETAILSNEW"
    "&columns=ALL&pageSize=100&pageNumber=1&source=WEB&client=WEB"
    "&sortColumns=BILLBOARD_NET_AMT&sortTypes=-1"
    "&filter=(TRADE_DATE='{day}')"
)

LHB_HEADERS = {
    "Referer": "https://data.eastmoney.com/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
}

TODAY_TTL = 60.0
DEFAULT_TOP = 20


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _symbol(code: str, market: str | None) -> str:
    code = (code or "").strip()
    if not code:
        return ""
    if "." in code:
        return code
    market = (market or "").upper()
    if market in {"SH", "SZ", "BJ"}:
        return f"{code}.{market}"
    if code.startswith(("6", "9")):
        return f"{code}.SH"
    if code.startswith(("4", "8")):
        return f"{code}.BJ"
    return f"{code}.SZ"


def parse_rows(payload: dict[str, Any] | None, top: int = DEFAULT_TOP) -> list[dict[str, Any]]:
    """接口返回 → 按净买入额排序、同代码去重的前 top 行。"""
    if not payload:
        return []
    result = payload.get("result") or {}
    data = result.get("data") or []
    best: dict[str, dict[str, Any]] = {}
    for raw in data:
        if not isinstance(raw, dict):
            continue
        code = str(raw.get("SECURITY_CODE") or "").strip()
        if not code:
            continue
        net = _num(raw.get("BILLBOARD_NET_AMT"))
        if net is None:
            continue
        row = {
            "symbol": _symbol(code, raw.get("MARKET")),
            "name": raw.get("SECURITY_NAME_ABBR") or code,
            "net_yi": round(net / 1e8, 2),
            "buy_yi": round((_num(raw.get("BILLBOARD_BUY_AMT")) or 0.0) / 1e8, 2),
            "sell_yi": round((_num(raw.get("BILLBOARD_SELL_AMT")) or 0.0) / 1e8, 2),
            "change_pct": _num(raw.get("CHANGE_RATE")),
            "close": _num(raw.get("CLOSE_PRICE")),
            "turnover_pct": _num(raw.get("TURNOVERRATE")),
            "circ_yi": round((_num(raw.get("FREE_MARKET_CAP")) or 0.0) / 1e8, 2),
            "deal_ratio": _num(raw.get("DEAL_AMOUNT_RATIO")),
            "explain": (raw.get("EXPLANATION") or "").strip(),
            "market": raw.get("TRADE_MARKET") or raw.get("MARKET") or "",
        }
        prev = best.get(code)
        if prev is None or (row["net_yi"] or 0) > (prev["net_yi"] or 0):
            best[code] = row
    rows = sorted(best.values(), key=lambda r: -(r["net_yi"] or 0))
    return rows[: max(1, top)]


class LhbStore:
    """龙虎榜明细缓存：当日 60 秒、历史日直接读文件。"""

    def __init__(self, data_dir: Path | str, *, fetch: Any = None, ttl: float = TODAY_TTL) -> None:
        self.data_dir = Path(data_dir) / "custom" / "longtou" / "lhb"
        self.fetch = fetch or sources.http_json
        self.ttl = ttl
        self._lock = threading.Lock()
        self._memo: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def _path(self, day: date) -> Path:
        return self.data_dir / f"{day.isoformat()}.json"

    def load(self, day: date, *, top: int = DEFAULT_TOP) -> list[dict[str, Any]]:
        key = day.isoformat()
        now = time.monotonic()
        with self._lock:
            hit = self._memo.get(key)
            if hit and now - hit[0] < self.ttl:
                return hit[1][:top]

        path = self._path(day)
        if path.exists():
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
                rows = cached.get("rows") or []
                with self._lock:
                    self._memo[key] = (now, rows)
                return rows[:top]
            except (OSError, ValueError) as e:
                logger.warning("龙头战法: 龙虎榜缓存坏文件 %s: %s", path, e)

        payload = None
        try:
            payload = self.fetch(
                LHB_URL.format(day=key), headers=LHB_HEADERS, timeout=20.0
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("龙头战法: 龙虎榜拉取失败 %s: %s", key, e)
            return []

        rows = parse_rows(payload, top=100)
        if not rows:
            return []
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps({"day": key, "rows": rows}, ensure_ascii=False), encoding="utf-8"
            )
            tmp.replace(path)
        except OSError as e:
            logger.warning("龙头战法: 龙虎榜缓存写入失败 %s: %s", path, e)
        with self._lock:
            self._memo[key] = (now, rows)
        return rows[:top]
