"""量脉（Liangmai）金融数据接入。

职责
----
* Token 存储：`data/user_data/secrets.json` 的 `liangmai_token`（0600），环境变量
  `LIANGMAI_TOKEN` 兜底，语义与 fuyao / tickflow 一致。
* 懒加载 `liangmai.Client`：只有真正调接口时才建实例，没配 Token 时不影响启动。
* 结果 TTL 缓存：竞价类数据一天只变一次，同一 (接口, 参数) 在 TTL 内直接复用。
* 原始返回透传：量脉 255 个接口字段各不相同，先原样返回，字段映射在调用方做，
  这样加新接口不用改这一层。

设计取舍
--------
量脉是「REST + Token」的 SaaS（https://liangmai.pro/api/gateway），与 eltdx（通达信协议、
免费主站）不同：它给的是**平台算好的榜单**（早盘/尾盘抢筹委托金额排序、竞价一字板、
热点板块竞价），eltdx 给的是**原始逐笔撮合快照**。两者互补：

* eltdx  → 自己算「买方剩余 / 撤单率 / 竞价振幅」，实时、免费、可覆盖任意标的
* 量脉   → 直接拿平台口径的「抢筹金额排名」，省去自算，但需要账号且按接口授权

因此本模块只做「取数 + 缓存」，不在这里做打分，避免两套口径混在一起。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from app import secrets_store

logger = logging.getLogger(__name__)

SECRETS_FIELD = "liangmai_token"
ENV_FIELD = "LIANGMAI_TOKEN"

# 竞价类数据按交易日缓存 30 分钟；盘中榜单变化快，改由调用方传 ttl
_DEFAULT_TTL = 1800.0

_lock = threading.Lock()
_cache: dict[tuple, tuple[float, Any]] = {}
_client = None


# --------------------------------------------------------------------------- token


def get_token() -> str:
    """取量脉 Token：secrets.json 优先，环境变量兜底。"""
    val = str(secrets_store.load().get(SECRETS_FIELD) or "").strip()
    if val:
        return val
    import os

    return str(os.environ.get(ENV_FIELD, "") or "").strip()


def set_token(token: str) -> str:
    """保存（或清空）量脉 Token，返回保存后的值。"""
    value = (token or "").strip()
    if value:
        secrets_store.save({SECRETS_FIELD: value})
    else:
        secrets_store.clear(SECRETS_FIELD)
    reset_client()
    return value


def masked_token() -> str:
    tok = get_token()
    if not tok:
        return ""
    return tok[:4] + "…" + tok[-4:] if len(tok) > 10 else "已配置"


def availability() -> tuple[bool, str]:
    """loader / 状态接口用：只判断有没有 Token，不连网。"""
    if get_token():
        return True, "ok"
    return False, "缺少 Token（量脉控制台 → API Token）"


# --------------------------------------------------------------------------- client


def reset_client() -> None:
    global _client
    with _lock:
        _client = None
        _cache.clear()


def _get_client():
    global _client
    token = get_token()
    if not token:
        raise RuntimeError("未配置量脉 Token")
    with _lock:
        if _client is None:
            from liangmai import Client  # 延迟导入：没装 / 没配 Token 时不影响启动

            _client = Client(token=token, timeout=20)
        return _client


def _cached(key: tuple, ttl: float, fn):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = fn()
    _cache[key] = (now, value)
    return value


# --------------------------------------------------------------------------- 通用调用


def api_names() -> list[str]:
    """量脉 SDK 暴露的全部接口名（255 个）。"""
    try:
        from liangmai import INTERFACES  # type: ignore[attr-defined]

        return sorted(INTERFACES) if isinstance(INTERFACES, dict) else sorted(INTERFACES)
    except Exception:  # pragma: no cover - SDK 版本差异
        return []


def call(api: str, /, **kwargs: Any) -> Any:
    """按接口名直调，原样返回平台 JSON（`{"code":0,"msg":"success","data":...}`）。"""
    client = _get_client()
    fn = getattr(client, api, None)
    if fn is None or api.startswith("_"):
        raise ValueError(f"量脉没有这个接口: {api}")
    return fn(**kwargs)


def cached_call(api: str, ttl: float = _DEFAULT_TTL, **kwargs: Any) -> Any:
    key = (api, tuple(sorted(kwargs.items())))
    return _cached(key, ttl, lambda: call(api, **kwargs))


def probe(api: str, ttl: float = 60.0, **kwargs: Any) -> dict:
    """诊断用：返回 {ok, code, msg, n, sample}，sample 只取前 5 行避免刷屏。"""
    try:
        raw = cached_call(api, ttl=ttl, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 诊断接口要如实回显
        return {"ok": False, "error": type(exc).__name__, "detail": str(exc)[:400]}

    code = raw.get("code") if isinstance(raw, dict) else None
    msg = raw.get("msg") if isinstance(raw, dict) else None
    data = raw.get("data") if isinstance(raw, dict) else raw
    rows = data if isinstance(data, list) else ([data] if data else [])
    return {
        "ok": code in (0, 200, None) and bool(rows),
        "code": code,
        "msg": msg,
        "n": len(rows) if isinstance(rows, list) else None,
        "sample": rows[:5] if isinstance(rows, list) else rows,
    }


# --------------------------------------------------------------------------- 竞价专用封装
# 只包装「竞价 / 抢筹」相关接口，其余按需用 call()/cached_call() 直接调。


def one_word_limit(trade_date: str) -> Any:
    """竞价一字板（当天集合竞价一字涨停名单）。"""
    return cached_call("auction_one_word_limit", tradeDate=trade_date)


def grab_rank(trade_date: str, period: str = "0", type_: str = "1") -> Any:
    """抢筹榜单。period: 0=早盘 1=尾盘；type: 1=委托金额 2=成交金额 3=开/收盘金额 4=涨幅。"""
    return cached_call(
        "auction_morning_grab_amount",
        ttl=300.0,
        tradeDate=trade_date,
        period=period,
        type_=type_,
    )


def sector_auction(trade_date: str) -> Any:
    """早盘热点板块竞价（增强版）。"""
    return cached_call("auction_morning_sector_pro", tradeDate=trade_date)


def sector_members(trade_date: str, bk_code: str) -> Any:
    """某个板块下的个股竞价明细。"""
    return cached_call(
        "auction_morning_sector_members_pro", tradeDate=trade_date, bkCode=bk_code
    )


def limit_perf(code: str) -> Any:
    """单只股票的集合竞价表现（开盘/收盘竞价成交量）。"""
    return cached_call("auction_limit_perf", ttl=600.0, stock_code=code)
