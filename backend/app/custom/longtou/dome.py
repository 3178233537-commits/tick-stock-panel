"""原工具「尾盘抢筹 / 板块竞价」的数据源（gp.domekj.top，与作者同源）。

两个页面都是服务端渲染：
- `wpqc.php` 把榜单内嵌成 ``const closingBidData = {...};``，行是定长数组（14:57 尾盘竞价后才有数）。
- `bkjj.php?action=getPlateBid` 直接返回板块竞价强度的 JSON 数组。

这里只做「取下来 + 按作者的口径换算成字典」，网络失败返回 None / 空列表，由调用方兜底。
字段下标来自作者页面自己的渲染函数（`renderClosingBidTable`），不要凭猜：
0 代码 / 1 名称 / 2 资金属性 / 3 标记 / 4 板块 / 5 涨跌幅% / 6 成交额(元) / 7 实际流通(元)
8 主力买(元) / 9 主力卖(元) / 10 主力净额(元) / 11 抢筹金额(元) / 12 撮合成交(元)
15 抢筹幅度% / 16 抢筹占比%
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any

LOGGER = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
DOME_REFERER = "https://gp.domekj.top/"
DOME_WPQC = "https://gp.domekj.top/wpqc.php"
DOME_BKJJ_STOCK = "https://gp.domekj.top/bkjj.php?action=getPlateStock"
DOME_BKJJ_BID = "https://gp.domekj.top/bkjj.php?action=getPlateBid"

_WPQC_RE = re.compile(r"closingBidData\s*=\s*(\{.*?\});", re.S)

Fetch = Callable[..., Any]


def http_text(url: str, *, timeout: float = 12.0) -> str | None:
    """最小文本 GET（服务端渲染页面）；任何异常返回 None。"""
    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": DOME_REFERER})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "ignore")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        LOGGER.warning("dome 上游请求失败 %s: %s", url.split("?")[0], exc)
        return None


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


def _yi(value: Any) -> float | None:
    num = _num(value)
    return None if num is None else round(num / 1e8, 2)


def _wan(value: Any) -> float | None:
    num = _num(value)
    return None if num is None else round(num / 1e4, 2)


def parse_wpqc(html: str | None) -> dict[str, Any] | None:
    """解析尾盘抢筹页内嵌的 closingBidData。"""
    if not html:
        return None
    hit = _WPQC_RE.search(html)
    if not hit:
        return None
    try:
        payload = json.loads(hit.group(1))
    except json.JSONDecodeError:
        LOGGER.warning("dome 尾盘抢筹 JSON 解析失败")
        return None
    if not isinstance(payload, dict):
        return None
    rows: list[dict[str, Any]] = []
    for item in payload.get("List") or []:
        if not isinstance(item, list) or len(item) < 17:
            continue
        code = str(item[0] or "").strip()
        if not code:
            continue
        rows.append(
            {
                "code": code,
                "name": str(item[1] or "").strip(),
                "tag": str(item[2] or "").strip(),
                "flag": int(item[3] or 0) if _num(item[3]) is not None else 0,
                "plate": str(item[4] or "").strip(),
                "change_pct": _num(item[5]),
                # 作者表格里金额一律换算成 万 / 亿 展示
                "qc_wan": _wan(item[11]),
                "match_wan": _wan(item[12]),
                "main_net_yi": _yi(item[10]),
                "main_buy_yi": _yi(item[8]),
                "main_sell_yi": _yi(item[9]),
                "amount_yi": _yi(item[6]),
                "float_cap_yi": _yi(item[7]),
                "qc_gap_pct": _num(item[15]),
                "qc_share_pct": _num(item[16]),
            }
        )
    return {
        "day": str(payload.get("Day") or ""),
        "state": payload.get("State"),
        "ts": _num(payload.get("Time")),
        "rows": rows,
    }


def parse_bkjj_bid(text: str | None) -> list[dict[str, Any]]:
    """解析板块竞价强度：[板块代码, 板块名, 强度, 竞价额(元), 净额(万元)]。"""
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        LOGGER.warning("dome 板块竞价 JSON 解析失败")
        return []
    if not isinstance(payload, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, list) or len(item) < 5:
            continue
        rows.append(
            {
                "code": str(item[0] or "").strip(),
                "name": str(item[1] or "").strip(),
                "score": _num(item[2]),
                "amount_yi": _yi(item[3]),
                "net_yi": _wan(item[4]),
            }
        )
    return rows


def load_wpqc(*, fetch: Fetch = http_text) -> dict[str, Any] | None:
    return parse_wpqc(fetch(DOME_WPQC))


def load_bkjj_bid(*, fetch: Fetch = http_text) -> list[dict[str, Any]]:
    return parse_bkjj_bid(fetch(DOME_BKJJ_BID))


def parse_bkjj_stocks(text: str) -> list[dict[str, Any]]:
    """板块成分股（上游定长数组，只取能确认含义的列）。

    上游字段顺序（实测 2026-12-02）：
    `[0]`代码 `[1]`名称 `[2]`价格 `[4]`强度（上游排序键，口径未公开）
    `[9]`流通市值(元) `[10]`所属概念 `[11]`标记位
    其余列含义未公开，不做猜测，也不显示。
    """
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for row in data:
        if not isinstance(row, list) or len(row) < 3:
            continue
        code = str(row[0] or "").strip()
        if not code.isdigit() or len(code) != 6:
            continue

        cells = row

        def _f(idx: int, values: list[Any] = cells) -> float | None:
            if len(values) <= idx:
                return None
            try:
                return float(values[idx])
            except (TypeError, ValueError):
                return None

        strength = _f(4)
        float_cap = _f(9)
        out.append(
            {
                "code": code,
                "name": str(row[1] or "").strip(),
                "price": _f(2),
                "strength": strength,
                "float_cap_yi": round(float_cap / 1e8, 2) if float_cap else None,
                "plates": str(row[10]).strip() if len(row) > 10 and row[10] else None,
                "flag": int(row[11]) if len(row) > 11 and str(row[11]).strip().isdigit() else None,
            }
        )
    out.sort(key=lambda r: -(r["strength"] or 0))
    return out


def load_bkjj_stocks(
    plate_code: str, *, fetch: Fetch = http_text
) -> list[dict[str, Any]]:
    code = str(plate_code).strip()
    if not code.isdigit():
        return []
    url = f"{DOME_BKJJ_STOCK}&plateCode={code}"
    text = fetch(url)
    return [] if text is None else parse_bkjj_stocks(text)
