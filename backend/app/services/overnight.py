"""隔夜单（盘后挂涨停价买单、次日集合竞价成交）打分与清单生成。

规则全部来自本地 36,328 个首板样本的实测（见 `.tools/overnight_stats.json`）：

- 全部首板：次日开盘买、再次日开盘卖 = -0.47%/笔；
- **20 日跌幅 ≤ -15% 的超跌首板 = +1.30%/笔**（2024 +1.91% / 2025 +0.92% / 2026 +0.36%）；
- 超跌 + 板块涨停≥7 只 = **+2.14%/笔**；超跌 + 全市场涨停≥100 家 = **+1.92%/笔**；
- 反面：换手≥20% -0.78%、首板日高开≥5% -0.83%、20 日涨幅≥25% -0.80%。

所以隔夜单只该挂在「超跌首板 + 板块/情绪强」这一档，其余一律降级或不建议。
"""

from __future__ import annotations

from typing import Any

from app.services import f2s_screen

# 各档实测期望（次日开盘买、再次日开盘卖，已含费用口径近似）
_EXPECT = {"A": 0.0214, "B": 0.0130, "C": -0.0035, "D": -0.0100}

_BASE_ONE_WORD = 0.051  # 全部首板次日一字概率


def limit_ratio(symbol: str, name: str | None = None) -> float:
    if name and "ST" in name.upper():
        return 0.05
    code = symbol.split(".")[0]
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    if code.startswith(("4", "8", "92")):
        return 0.30
    return 0.10


def limit_price(close: float, symbol: str, name: str | None = None) -> float:
    return round(close * (1 + limit_ratio(symbol, name)), 2)


def _one_word_prob(c: dict[str, Any]) -> float:
    """次日开盘即涨停（买不到）的概率估计，基准 5.1%，按实测分档加减。"""
    p = _BASE_ONE_WORD
    turnover = c.get("turnover_rate") or 0
    vol_ratio = c.get("vol_ratio_5d") or 0
    amount_yi = (c.get("amount") or 0) / 1e8
    day_gap = c.get("day_gap") or 0
    if turnover < 3:
        p += 0.10
    elif turnover >= 20:
        p -= 0.033
    if 0 < vol_ratio < 0.9:
        p += 0.108
    elif vol_ratio >= 3:
        p -= 0.02
    if 0 < amount_yi < 1:
        p += 0.101
    elif amount_yi >= 10:
        p -= 0.026
    if day_gap >= 0.05:
        p += 0.30
    elif day_gap < -0.02:
        p -= 0.051
    return max(0.02, min(0.6, p))


def grade(c: dict[str, Any], mkt_lu: int) -> tuple[str, list[str]]:
    """返回 (档位, 理由)。档位：A 强推 / B 可挂 / C 观察 / D 不建议。"""
    mom20 = c.get("mom_20d")
    mom20 = float(mom20) if mom20 is not None else None
    board_lu = int(c.get("board_lu") or 0)
    turnover = c.get("turnover_rate") or 0
    day_gap = c.get("day_gap") or 0
    amount_yi = (c.get("amount") or 0) / 1e8
    vol_ratio = c.get("vol_ratio_5d") or 0
    notes: list[str] = []

    bad = []
    if turnover >= 20:
        bad.append(f"换手 {turnover:.1f}% 过热（实测 -0.78%/笔）")
    if day_gap >= 0.05:
        bad.append(f"首板日高开 {day_gap*100:.1f}%（实测 -0.83%/笔，且次日一字率 35%）")
    if mom20 is not None and mom20 >= 0.25:
        bad.append(f"20 日涨幅 {mom20*100:+.0f}% 高位（实测 -0.80%/笔）")
    if amount_yi >= 10:
        bad.append(f"成交额 {amount_yi:.1f} 亿 偏大（实测 -0.42%/笔）")
    if vol_ratio >= 3:
        bad.append(f"量比 {vol_ratio:.2f} 爆量（实测 -0.36%/笔）")
    if bad:
        return "D", bad

    oversold = mom20 is not None and mom20 <= -0.15
    hot_board = board_lu >= 7 or mkt_lu >= 100
    if oversold and hot_board:
        notes.append(f"超跌首板（20 日 {mom20*100:+.0f}%）+ {'板块' if board_lu >= 7 else '情绪'}强")
        notes.append("实测该组合 +2.14%/笔（2024 +2.37% / 2025 +2.89% / 2026 +0.87%）")
        return "A", notes
    if oversold:
        notes.append(f"超跌首板（20 日 {mom20*100:+.0f}%），实测 +1.30%/笔")
        if board_lu < 3:
            notes.append("板块偏弱（涨停 <3 只），建议减半仓")
        return "B", notes
    notes.append("非超跌首板，实测均值 -0.47%/笔，只能小仓试")
    if board_lu >= 7:
        notes.append(f"板块有 {board_lu} 只涨停，情绪尚可")
    return "C", notes


def plan(
    data_dir,
    *,
    target: str | None = None,
    capital: float = 100_000.0,
    max_slots: int = 3,
    limit: int = 30,
    top_pool: int = 400,
) -> dict[str, Any]:
    """生成某一信号日的隔夜单清单（收盘后跑，次日集合竞价生效）。"""
    res = f2s_screen.build_candidates(data_dir, target=target, top=top_pool)
    date = res.get("date")
    mkt_lu = int((res.get("market") or {}).get("mkt_lu") or 0)

    rows: list[dict[str, Any]] = []
    for c in res.get("candidates") or []:
        close = c.get("close")
        if not close:
            continue
        g, notes = grade(c, mkt_lu)
        px = limit_price(float(close), c["symbol"], c.get("name"))
        ow = _one_word_prob(c)
        rows.append({
            "symbol": c["symbol"],
            "name": c.get("name"),
            "board": c.get("board"),
            "close": round(float(close), 2),
            "limit_price": px,
            "grade": g,
            "expected_ret": _EXPECT[g],
            "one_word_prob": round(ow, 4),
            "fill_prob": round(1 - ow, 4),
            "turnover_rate": c.get("turnover_rate"),
            "amount_yi": round((c.get("amount") or 0) / 1e8, 2),
            "float_mv_yi": c.get("float_mv_yi"),
            "vol_ratio_5d": c.get("vol_ratio_5d"),
            "day_gap": c.get("day_gap"),
            "mom_20d": c.get("mom_20d"),
            "board_lu": c.get("board_lu"),
            "board_heat": c.get("board_heat"),
            "formula_score": c.get("formula_score"),
            "notes": notes,
        })

    order = {"A": 0, "B": 1, "C": 2, "D": 3}
    rows.sort(key=lambda r: (order.get(r["grade"], 9), -float(r["formula_score"] or 0)))

    # 只用 A/B 档占仓位；C 档小仓；D 只展示不建议
    budget = float(capital) / max(1, max_slots)
    slots_used = 0
    for r in rows:
        r["shares"] = 0
        r["slot"] = None
        r["suggest"] = r["grade"] in ("A", "B")
        if not r["suggest"]:
            continue
        if slots_used >= max_slots:
            r["suggest"] = False
            r["notes"] = list(r["notes"]) + [f"超出 {max_slots} 个仓位上限"]
            continue
        shares = int(budget / r["limit_price"] / 100) * 100
        if shares <= 0:
            r["notes"] = list(r["notes"]) + [f"每仓 {budget:.0f} 元买不到 1 手（股价 {r['limit_price']} 元）"]
            continue
        slots_used += 1
        r["shares"] = shares
        r["slot"] = slots_used
        r["cost"] = round(shares * r["limit_price"], 2)

    picked = [r for r in rows if r["suggest"]]
    n_a = sum(1 for r in rows if r["grade"] == "A")
    n_b = sum(1 for r in rows if r["grade"] == "B")
    exp = sum(r["expected_ret"] for r in picked)
    summary = {
        "date": date,
        "mkt_lu": mkt_lu,
        "capital": capital,
        "max_slots": max_slots,
        "slots_used": slots_used,
        "grade_a": n_a,
        "grade_b": n_b,
        "grade_c": sum(1 for r in rows if r["grade"] == "C"),
        "grade_d": sum(1 for r in rows if r["grade"] == "D"),
        "picked": len(picked),
        "expected_pnl_pct": round(exp / max(1, slots_used), 4) if slots_used else 0.0,
        "budget_per_slot": round(budget, 2),
        "note": "隔夜单=按涨停价挂买单，次日集合竞价成交（开盘价不高于涨停价时以开盘价成交）",
    }
    return {"summary": summary, "rows": rows[:limit], "all_rows": len(rows)}


def order_text(rows: list[dict[str, Any]]) -> str:
    """生成可直接粘贴的委托文本：代码 买入价 数量。"""
    lines = []
    for r in rows:
        if not r.get("suggest"):
            continue
        code = r["symbol"].split(".")[0]
        lines.append(f"{code},{r['limit_price']:.2f},{r['shares']}")
    return "\n".join(lines)
