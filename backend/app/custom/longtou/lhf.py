"""lfhupan 竞价分钟资金（对齐原工具「竞价分钟资金 09:15→09:25」）。

上游 `https://www.lhfupan.cn/api/up_limit_data/bid_price_data_list_query` 返回
`{"ik": "<iv_b64>##&lh1&##<key_b64>", "t": "<cipher_b64>"}`，密文是 AES-256-CTR
（nonce 为空、16 字节 IV 作为整块计数器）加密的 JSON 文本。

项目不额外引入加密库，这里用 numpy 向量化实现 AES-256 分组加密，1.9MB 密文
（全市场约 2100 只 × 11 分钟）解密约 0.5s；结果按交易日缓存到
`<data_dir>/custom/longtou/lhf/<date>.json.gz`，当日 60s 内复用内存结果。

明文结构：
    {"code": 200, "trade_date": "2026-11-30", "times": ["09:25", ..., "09:15"],
     "rows": [{"stock_code": "000158", "stock_name": "常山北明", "plates": "…",
               "chg": 10.02, "price": 16.8,
               "09:15_chg": 0.0, "09:15_buy_1": 6065006640.0, "09:15_sell_1": 3087840.0, …}]}
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
import time
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

LHF_URL = "https://www.lhfupan.cn/api/up_limit_data/bid_price_data_list_query"
LHF_REFERER = "https://www.lhfupan.cn/bid_price_list"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"

LIVE_TTL = 60.0
HISTORY_TTL = 6 * 3600.0

_SBOX = np.frombuffer(
    bytes.fromhex(
        "637c777bf26b6fc53001672bfed7ab76"
        "ca82c97dfa5947f0add4a2af9ca472c0"
        "b7fd9326363ff7cc34a5e5f171d83115"
        "04c723c31896059a071280e2eb27b275"
        "09832c1a1b6e5aa0523bd6b329e32f84"
        "53d100ed20fcb15b6acbbe394a4c58cf"
        "d0efaafb434d338545f9027f503c9fa8"
        "51a3408f929d38f5bcb6da2110fff3d2"
        "cd0c13ec5f974417c4a77e3d645d1973"
        "60814fdc222a908846eeb814de5e0bdb"
        "e0323a0a4906245cc2d3ac629195e479"
        "e7c8376d8dd54ea96c56f4ea657aae08"
        "ba78252e1ca6b4c6e8dd741f4bbd8b8a"
        "703eb5664803f60e613557b986c11d9e"
        "e1f8981169d98e949b1e87e9ce5528df"
        "8ca1890dbfe6426841992d0fb054bb16"
    ),
    dtype=np.uint8,
)

_SHIFT_IDX = np.array(
    [4 * ((c + r) % 4) + r for c in range(4) for r in range(4)], dtype=np.int64
)

_MEM: dict[str, tuple[float, dict[str, Any]]] = {}


def _xtime(a: np.ndarray) -> np.ndarray:
    return ((a.astype(np.uint16) << 1) ^ np.where(a & 0x80, 0x1B, 0)).astype(np.uint8)


def expand_key(key: bytes) -> np.ndarray:
    """AES-128/192/256 密钥扩展，返回 (nr+1, 16) 轮密钥。"""
    nk = len(key) // 4
    if nk not in (4, 6, 8):
        raise ValueError("AES key must be 16/24/32 bytes")
    nr = nk + 6
    w = [list(key[4 * i : 4 * i + 4]) for i in range(nk)]
    rcon = np.uint8(1)
    for i in range(nk, 4 * (nr + 1)):
        t = list(w[i - 1])
        if i % nk == 0:
            t = t[1:] + t[:1]
            t = [int(_SBOX[b]) for b in t]
            t[0] ^= int(rcon)
            rcon = _xtime(np.array([rcon], dtype=np.uint8))[0]
        elif nk > 6 and i % nk == 4:
            t = [int(_SBOX[b]) for b in t]
        w.append([a ^ b for a, b in zip(w[i - nk], t, strict=False)])
    return np.array(w, dtype=np.uint8).reshape(nr + 1, 16)


def encrypt_blocks(rk: np.ndarray, blocks: np.ndarray) -> np.ndarray:
    """对 (n, 16) 的分组做 AES 加密（向量化）。"""
    nr = rk.shape[0] - 1
    s = (blocks ^ rk[0]).copy()
    for rnd in range(1, nr + 1):
        s = _SBOX[s][:, _SHIFT_IDX]
        if rnd != nr:
            a = s.reshape(-1, 4, 4)
            total = a[:, :, 0] ^ a[:, :, 1] ^ a[:, :, 2] ^ a[:, :, 3]
            out = np.empty_like(a)
            out[:, :, 0] = a[:, :, 0] ^ total ^ _xtime(a[:, :, 0] ^ a[:, :, 1])
            out[:, :, 1] = a[:, :, 1] ^ total ^ _xtime(a[:, :, 1] ^ a[:, :, 2])
            out[:, :, 2] = a[:, :, 2] ^ total ^ _xtime(a[:, :, 2] ^ a[:, :, 3])
            out[:, :, 3] = a[:, :, 3] ^ total ^ _xtime(a[:, :, 3] ^ a[:, :, 0])
            s = out.reshape(-1, 16)
        s = s ^ rk[rnd]
    return s


def ctr_decrypt(key: bytes, iv: bytes, cipher: bytes) -> bytes:
    """AES-CTR（整块计数器、大端递增，与 pycryptodome nonce=b"" 等价）。"""
    if not cipher:
        return b""
    rk = expand_key(key)
    n = (len(cipher) + 15) // 16
    base = int.from_bytes(iv, "big")
    span = np.arange(n, dtype=object) + base
    span %= 1 << 128
    blocks = np.frombuffer(
        b"".join(int(c).to_bytes(16, "big") for c in span), dtype=np.uint8
    ).reshape(n, 16)
    stream = encrypt_blocks(rk, blocks).tobytes()
    return bytes(a ^ b for a, b in zip(cipher, stream, strict=False))


def _fetch_raw(day: str | None, timeout: float = 20.0) -> dict[str, Any] | None:
    url = LHF_URL + (f"?trade_date={day}" if day else "")
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Referer": LHF_REFERER,
            "X-Requested-With": "XMLHttpRequest",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return json.loads(resp.read())
    except Exception as exc:  # noqa: BLE001
        logger.warning("lhfupan 请求失败(%s): %s", day, exc)
        return None


def decode_payload(raw: dict[str, Any]) -> dict[str, Any] | None:
    """把 {"ik","t"} 解成明文 JSON 对象。"""
    try:
        iv_b64, key_b64 = str(raw["ik"]).split("##&lh1&##")
        iv = base64.b64decode(iv_b64)
        key = base64.b64decode(key_b64)
        cipher = base64.b64decode(str(raw["t"]))
    except Exception as exc:  # noqa: BLE001
        logger.warning("lhfupan 响应格式异常: %s", exc)
        return None
    text = ctr_decrypt(key, iv, cipher).decode("utf-8", "ignore").rstrip("\x00")
    end = text.rfind("}")
    if end < 0:
        return None
    try:
        payload = json.loads(text[: end + 1])
    except json.JSONDecodeError as exc:
        logger.warning("lhfupan 明文解析失败: %s", exc)
        return None
    if not isinstance(payload, dict) or not payload.get("rows"):
        return None
    return payload


def _cache_path(data_dir: Path | None, day: str) -> Path | None:
    if data_dir is None:
        return None
    return Path(data_dir) / "custom" / "longtou" / "lhf" / f"{day}.json.gz"


def _read_cache(path: Path | None, *, max_age: float) -> dict[str, Any] | None:
    if path is None or not path.exists():
        return None
    try:
        age = time.time() - path.stat().st_mtime
        if age > max_age:
            return None
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            payload = json.load(fh)
        return payload if payload.get("rows") else None
    except Exception:  # noqa: BLE001
        return None


def _write_cache(path: Path | None, payload: dict[str, Any]) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
        tmp.replace(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("lhfupan 缓存写入失败: %s", exc)


def load(
    day: str | None,
    *,
    data_dir: Path | None = None,
    live: bool = False,
    ttl: float | None = None,
    fetch: Any = None,
) -> dict[str, Any] | None:
    """取某个交易日的竞价分钟资金（含缓存）。返回 None 表示不可用。"""
    key = day or "live"
    ttl = (LIVE_TTL if live else HISTORY_TTL) if ttl is None else ttl
    hit = _MEM.get(key)
    if hit and time.time() - hit[0] <= ttl:
        return hit[1]

    path = _cache_path(data_dir, day) if day else None
    cached = _read_cache(path, max_age=ttl)
    if cached is not None:
        _MEM[key] = (time.time(), cached)
        return cached

    raw = (fetch or _fetch_raw)(day)
    if not raw:
        return None
    payload = decode_payload(raw)
    if payload is None:
        return None
    _MEM[key] = (time.time(), payload)
    _write_cache(path, payload)
    return payload


def clear_memory_cache() -> None:
    _MEM.clear()
