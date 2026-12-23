"""开盘啦（KPL）板块数据：直连开盘啦行情接口（不依赖任何本地 exe）。

作者那套「板块分类」是开盘啦自己的行情板块（化工 / 数字经济 / 芯片 / 华为概念 …），
和我们手上的同花顺概念不是一套体系。这里直接调用开盘啦 App 的行情接口：

- 板块榜：`GET  https://apphwhq.longhuvip.com/w1/api/index.php`（a=RealRankingInfo）
- 成分股：`POST 同上`（a=ZhiShuStockList_W8，apiv=w43，PlateID + st 一次拉全）

约定：
- 只读公开行情，不落盘敏感信息；
- 任何一步失败都返回空/None，由调用方回退到同花顺概念；
- 结果按 TTL 缓存，避免盘中反复打接口被限流。
"""

from __future__ import annotations

import json
import logging
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BASE_URL = "https://apphwhq.longhuvip.com/w1/api/index.php"
UA = "Dalvik/2.1.0 (Linux; U; Android 12; MI 9 Build/SQ3A.220705.004) kpl/5.20.0"
VERSION = "5.20.0.8"
TIMEOUT = 20.0
PAGE_SIZE = 300
MAX_PLATES = 24
PLATE_LABELS = 2  # 每只票只留主+副两个板块：龙头的跟风盘常走副板块，第三个以后基本是蹭概念
PLATE_FETCH_WORKERS = 6
PAGE_LIMIT = 1500
# 与原工具同源的板块成分股参数：Isst=1 → 只返回当日强势/涨停股；RStart/REnd 为分时区间
PLATE_STOCK_PARA = {
    "Order": "1",
    "a": "ZhiShuStockList_W8",
    "c": "ZhiShuRanking",
    "PhoneOSNew": "1",
    "old": "1",
    "VerSion": "5.12.0.4",
    "IsZZ": "0",
    "apiv": "w43",
    "Type": "6",
    "IsKZZType": "0",
    "Isst": "1",
    "FilterMotherboard": "0",
    "Filter": "0",
    "Ratio": "6",
    "FilterTIB": "0",
    "FilterGem": "0",
}

_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE


def _auth() -> tuple[str, str, str]:
    """开盘啦行情接口凭据：环境变量优先，其次 data/custom/longtou/kpl_auth.json。

    仓库不保存任何 token；三项都为空时接口会拒绝，调用方自动回退同花顺概念。
    """
    device_id = os.environ.get("LONGTOU_KPL_DEVICE_ID", "").strip()
    user_id = os.environ.get("LONGTOU_KPL_USER_ID", "").strip()
    token = os.environ.get("LONGTOU_KPL_TOKEN", "").strip()
    if not (device_id and token):
        try:
            from app.config import settings

            path = Path(settings.data_dir) / "custom" / "longtou" / "kpl_auth.json"
            raw = json.loads(path.read_text("utf-8"))
            device_id = device_id or str(raw.get("device_id") or "").strip()
            user_id = user_id or str(raw.get("user_id") or "").strip()
            token = token or str(raw.get("token") or "").strip()
        except (OSError, ValueError):
            pass
    return device_id, user_id, token


def _http_get_json(params: str) -> dict[str, Any] | None:
    url = f"{BASE_URL}?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_SSL_CTX) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.info("kpl sectors failed: %s", exc)
        return None


def _http_post_json(form: dict[str, str]) -> dict[str, Any] | None:
    data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(
        BASE_URL,
        data=data,
        headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_SSL_CTX) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.info("kpl plate %s failed: %s", form.get("PlateID"), exc)
        return None


@dataclass
class _Cache:
    at: float
    value: Any


class KplClient:
    """开盘啦行情客户端（纯 HTTP，失败静默返回空）。"""

    def __init__(self, *, ttl: float = 300.0) -> None:
        self.ttl = ttl
        self.state = "ok"
        self._lock = threading.Lock()
        self._cache: dict[str, _Cache] = {}

    # ---------------------------------------------------------------- 进程
    def ensure(self) -> bool:
        """保留旧接口：现在没有本地进程，恒为 True。"""
        self.state = "ok"
        return True

    # ---------------------------------------------------------------- 取数
    def _cached(self, key: str, ttl: float) -> Any | None:
        hit = self._cache.get(key)
        if hit and time.time() - hit.at < ttl:
            return hit.value
        return None

    def _put(self, key: str, value: Any) -> None:
        self._cache[key] = _Cache(at=time.time(), value=value)

    def sectors(self, top: int = 40) -> list[dict[str, Any]]:
        """板块榜（按开盘啦热度 strength 排序），字段已折算成我们用的口径。"""
        key = f"sectors:{int(top)}"
        cached = self._cached(key, self.ttl)
        if isinstance(cached, list):
            return cached
        device_id, _user_id, _token = _auth()
        params = (
            f"Order=1&a=RealRankingInfo&st={int(top)}&c=ZhiShuRanking&PhoneOSNew=1"
            f"&DeviceID={device_id}&VerSion={VERSION}&Index=0&Type=1&ZSType=7&apiv=w21"
        )
        payload = _http_get_json(params)
        rows = (payload or {}).get("list") or []
        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, list) or len(row) < 7:
                continue
            try:
                out.append(
                    {
                        "code": str(row[0] or ""),
                        "name": str(row[1] or ""),
                        "strength": float(row[2] or 0.0),
                        "chg": float(row[3] or 0.0),
                        "amount_yi": round(float(row[5] or 0.0) / 1e8, 2),
                        "mainflow_yi": round(float(row[6] or 0.0) / 1e8, 2),
                        "qj300_yi": 0.0,
                        "lb": 0.0,
                    }
                )
            except (TypeError, ValueError):
                continue
        if out:
            self._put(key, out)
        return out

    def plate_stocks(self, code: str, *, ttl: float | None = None) -> list[dict[str, Any]]:
        """板块成分股：只取我们用得上的列（代码/名称/涨幅/几天几板/地位/流通市值）。"""
        ttl = self.ttl if ttl is None else ttl
        key = f"plate:{code}"
        cached = self._cached(key, ttl)
        if isinstance(cached, list):
            return cached
        rows: list[Any] = []
        index = 0
        device_id, user_id, token = _auth()
        while True:
            form = dict(PLATE_STOCK_PARA)
            form.update(
                {
                    "DeviceID": device_id,
                    "UserID": user_id,
                    "Token": token,
                    "PlateID": str(code),
                    "st": str(PAGE_LIMIT),
                    "Index": str(index),
                    "RStart": "0925",
                    "REnd": "1500",
                }
            )
            payload = _http_post_json(form)
            if not payload:
                break
            chunk = payload.get("list") or []
            rows.extend(chunk)
            total = int(payload.get("Count") or 0)
            index += 1
            if len(chunk) < PAGE_LIMIT or (total and len(rows) >= total) or index >= 3:
                break
        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, list) or len(row) < 39:
                continue
            try:
                out.append(
                    {
                        "symbol": _full_symbol(str(row[0])),
                        "name": str(row[1] or ""),
                        "price": float(row[5] or 0.0),
                        "change_pct": float(row[6] or 0.0),
                        "boards_label": str(row[23] or ""),
                        "board_rank": str(row[24] or ""),
                        "float_cap_yi": round(float(row[38] or 0.0) / 1e8, 2),
                    }
                )
            except (TypeError, ValueError, IndexError):
                continue
        if out:
            self._put(key, out)
        return out


def _full_symbol(code: str) -> str:
    digits = "".join(ch for ch in code if ch.isdigit())[:6]
    if len(digits) < 6:
        return code
    if digits.startswith(("4", "8", "92")):
        return f"{digits}.BJ"
    if digits.startswith(("6", "9")):
        return f"{digits}.SH"
    return f"{digits}.SZ"


def boards_from_label(label: str) -> int:
    """把「3连板 / 首板 / 5天4板」解析成连板数。"""
    text = (label or "").strip()
    if not text:
        return 0
    if text in {"首板", "1连板", "1板"}:
        return 1
    import re

    m = re.search(r"(\d+)\s*天\s*(\d+)\s*板", text)
    if m:
        return int(m.group(2))
    m = re.search(r"(\d+)\s*连板", text)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s*板", text)
    if m:
        return int(m.group(1))
    return 0


def board_rows(client: KplClient, *, top: int = 24, detail_limit: int = 14) -> dict[str, Any] | None:
    """板块榜 + 前若干个板块的成分股统计（涨停家数/最高板/连板数/龙头）。"""
    sectors = client.sectors(top=top)
    if not sectors:
        return None
    rows: list[dict[str, Any]] = []
    labels: dict[str, dict[str, Any]] = {}
    sectors_sorted = sorted(sectors, key=lambda r: -r["strength"])
    codes = [sec["code"] for sec in sectors_sorted[:detail_limit]]
    details: dict[str, list[dict[str, Any]]] = {}
    if codes:
        with ThreadPoolExecutor(max_workers=PLATE_FETCH_WORKERS) as pool:
            for code, detail in zip(codes, pool.map(client.plate_stocks, codes), strict=False):
                details[code] = detail
    for idx, sec in enumerate(sectors_sorted):
        detail = details.get(sec["code"], []) if idx < detail_limit else []
        lu = [d for d in detail if d["change_pct"] >= 9.5]
        max_boards = max((boards_from_label(d["boards_label"]) for d in lu), default=0)
        n2 = sum(1 for d in lu if boards_from_label(d["boards_label"]) >= 2)
        leaders = sorted(
            lu,
            key=lambda d: (-boards_from_label(d["boards_label"]), d["symbol"]),
        )[:3]
        rows.append(
            {
                "plate": sec["name"],
                "code": sec["code"],
                "members": len(detail),
                "limit_up": len(lu),
                "max_boards": max_boards,
                "n2": n2,
                "strength": sec["strength"],
                "chg": sec["chg"],
                "mainflow_yi": sec["mainflow_yi"],
                "amount_share": 0.0,
                "delta": 0,
                "score": 0.0,
                "leaders": [
                    {
                        "symbol": d["symbol"],
                        "name": d["name"],
                        "boards": boards_from_label(d["boards_label"]),
                        "role": ("龙一", "龙二", "跟风")[pos],
                    }
                    for pos, d in enumerate(leaders)
                ],
                "codes": {d["symbol"] for d in lu},
                "member_codes": {d["symbol"] for d in detail},
            }
        )
        for d in detail:
            slot = labels.get(d["symbol"])
            if slot is None:
                labels[d["symbol"]] = {"plate": sec["name"], "plates": [sec["name"]]}
            elif sec["name"] not in slot["plates"] and len(slot["plates"]) < PLATE_LABELS:
                slot["plates"].append(sec["name"])
    return {"rows": rows, "labels": labels, "source": "kpl"}
