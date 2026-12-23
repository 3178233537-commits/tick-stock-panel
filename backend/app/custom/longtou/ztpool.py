"""东财涨停池 / 炸板池：首封时间、最后封板时间、炸板次数。

为什么不用分钟线自己算：本仓库的分钟数据只覆盖部分标的（`data/kline_minute`
单日分区常常只有几 MB），算不出全市场首封时间；东财的涨停池本身就是交易所口径
的「首次封板时间 fbt / 最后封板 zbc」，一次请求就能覆盖全市场，且带炸板次数。

字段口径（东财 push2ex）：
- `fbt` 首次封板时间，形如 `92500`（=09:25:00）
- `lbt` 最后封板时间（仅涨停池）
- `zbc` 炸板次数（涨停池里 >0 表示封住后炸开又回封；炸板池里就是炸开次数）

历史日期也能取（`date=YYYYMMDD`），所以这里落盘缓存到
`<data_dir>/custom/longtou/ztpool/<date>.json`，当天 60 秒内复用内存结果。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.custom.longtou.sources import http_json

LOGGER = logging.getLogger(__name__)

EM_UT = "7eea3edcaed734bea9cbfc24409ed989"
EM_ZT = (
    "https://push2ex.eastmoney.com/getTopicZTPool"
    f"?ut={EM_UT}&dpt=wz.ztzt&Pageindex={{page}}&pagesize=200&sort=fbt%3Aasc&date={{day}}"
)
EM_ZB = (
    "https://push2ex.eastmoney.com/getTopicZBPool"
    f"?ut={EM_UT}&dpt=wz.ztzt&Pageindex={{page}}&pagesize=200&sort=fbt%3Aasc&date={{day}}"
)
EM_HEADERS = {"Referer": "https://quote.eastmoney.com/", "Accept": "application/json"}

TODAY_TTL = 60.0
SCHEMA = 3  # 缓存结构版本：2 起带 seal_yi / boards / turnover_pct，3 起带 industry
MAX_PAGES = 5


def _fmt_time(raw: Any) -> str | None:
    """92500 → 09:25:00；整分省略秒 → 09:25。"""
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    hh, mm, ss = v // 10000, (v // 100) % 100, v % 100
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        return None
    return f"{hh:02d}:{mm:02d}" if ss == 0 else f"{hh:02d}:{mm:02d}:{ss:02d}"


def _parse_pool(payload: Any, state: str) -> dict[str, dict[str, Any]]:
    """把一页 pool 行转成 `{6位代码: 记录}`；坏行直接跳过。"""
    rows = (payload or {}).get("pool") or []
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get("c") or "").strip()
        if not code:
            continue
        out[code] = {
            "state": state,
            "name": row.get("n"),
            "first_seal": _fmt_time(row.get("fbt")),
            "last_seal": _fmt_time(row.get("lbt")) if state == "zt" else None,
            "break_count": int(row.get("zbc") or 0),
            "change_pct": row.get("zdp"),
            "circ_yi": (float(row["ltsz"]) / 1e8) if row.get("ltsz") else None,
            # 封单额（元→亿）：盘中挂在涨停价上的买单规模，判断"卡位"强弱用
            "seal_yi": (float(row["fund"]) / 1e8) if row.get("fund") else None,
            "boards": int(row.get("lbc") or 0) or None,
            "turnover_pct": float(row["hs"]) if row.get("hs") is not None else None,
            "amount_yi": (float(row["amount"]) / 1e8) if row.get("amount") else None,
            # 东财行业板块（hybk）：日级板块轮动按它聚合，和概念标签互相独立
            "industry": row.get("hybk") or None,
        }
    return out


class LimitPoolStore:
    """涨停池/炸板池的取数与缓存；任何失败都返回 None，调用方回退到分钟线。"""

    def __init__(self, data_dir: Path | str, *, fetch=http_json) -> None:
        self.dir = Path(data_dir) / "custom" / "longtou" / "ztpool"
        self.fetch = fetch
        self._lock = threading.Lock()
        self._memo: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}

    def _path(self, day: date) -> Path:
        return self.dir / f"{day.isoformat()}.json"

    def _load_file(self, day: date) -> dict[str, dict[str, Any]] | None:
        path = self._path(day)
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
            return None  # 老缓存（没有封单额/板数）直接作废，下次联网重建
        rows = raw.get("rows")
        return rows if isinstance(rows, dict) and rows else None

    def _save_file(self, day: date, rows: dict[str, dict[str, Any]]) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._path(day).write_text(
                json.dumps(
                    {"schema": SCHEMA, "day": day.isoformat(), "rows": rows},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError as exc:  # 缓存写失败不影响主流程
            LOGGER.debug("涨停池缓存写入失败: %s", exc)

    def _fetch_paged(self, template: str, day: date, state: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for page in range(MAX_PAGES):
            payload = self.fetch(template.format(page=page, day=day.strftime("%Y%m%d")), headers=EM_HEADERS)
            if not isinstance(payload, dict):
                return {}
            data = payload.get("data")
            rows = (data or {}).get("pool") if isinstance(data, dict) else None
            if not rows:
                break
            out.update(_parse_pool(data, state))
            total = int(data.get("tc") or 0)
            if len(rows) < 200 or len(out) >= total:
                break
        return out

    def load(self, day: date) -> dict[str, dict[str, Any]] | None:
        key = day.isoformat()
        now = time.time()
        with self._lock:
            hit = self._memo.get(key)
            if hit and now - hit[0] < TODAY_TTL:
                return hit[1]
        cached = self._load_file(day)
        if cached is not None and day < datetime.now().date():
            with self._lock:
                self._memo[key] = (now, cached)
            return cached

        rows = self._fetch_paged(EM_ZT, day, "zt")
        zb = self._fetch_paged(EM_ZB, day, "zb")
        for code, rec in zb.items():
            rows.setdefault(code, rec)
        if not rows:
            LOGGER.warning("涨停池取数失败（%s），首封时间回退分钟线", key)
            return cached
        self._save_file(day, rows)
        with self._lock:
            self._memo[key] = (now, rows)
        return rows
