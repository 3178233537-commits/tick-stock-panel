"""次日剧本（思考台）：位置分档 × 竞价形态 → 动作。

这一层不做预测，只把"盘后要看的东西"整理成明天开盘能照着做的一张表：
- 位置：低位（1 进 2 / 2 进 3）、中位（3-4 / 4-5）、高位（5 板以上）
- 竞价形态：一字 / 高开 / 温开 / 低开 / 深水开
- 动作：排板、打板、半路、回封、接力、观察、回避

阈值与动作都可以按自己的战法改，改这里的常量即可，页面上不会藏口径。
"""

from __future__ import annotations

from typing import Any

# 竞价形态：以"相对涨停幅度"判断一字，其余按绝对涨幅分档
SCENARIOS: tuple[str, ...] = ("yizi", "gap_high", "gap_warm", "gap_low", "gap_deep")
SCENARIO_LABEL: dict[str, str] = {
    "yizi": "一字（竞价即涨停）",
    "gap_high": "高开 >5%",
    "gap_warm": "温开 0~5%",
    "gap_low": "低开 0~-3%",
    "gap_deep": "深水开 <-3%",
}
# 分档顺序：从上到下命中第一个
GAP_TIERS: tuple[tuple[float, float, str], ...] = (
    (5.0, 0.0, "gap_high"),
    (0.0, 0.0, "gap_warm"),
    (-3.0, 0.0, "gap_low"),
)
GAP_DEEP = "gap_deep"
YIZI_TOL = 0.3  # 距涨停价 0.3 个百分点以内算一字

BANDS: tuple[str, ...] = ("low", "mid", "high")
BAND_LABEL: dict[str, str] = {
    "low": "低位（1进2 / 2进3）",
    "mid": "中位（3-4 / 4-5）",
    "high": "高位（5 板以上）",
}

# 位置 × 竞价形态 → (动作, 仓位, 备注)
MATRIX: dict[str, dict[str, tuple[str, str, str]]] = {
    "low": {
        "yizi": ("排板", "2-3 成", "一字不追高，只小仓排队；开板不补"),
        "gap_high": ("打板", "3 成", "高开靠情绪，打的是当天封板确定性"),
        "gap_warm": ("半路/等回封", "2-3 成", "0~5% 温和高开优先等回封点"),
        "gap_low": ("观察", "0", "低开先看能否拉回均价线"),
        "gap_deep": ("放弃", "0", "深水开等于昨日接力失败"),
    },
    "mid": {
        "yizi": ("排板·卡一字晋级", "2 成", "中位一字最容易被撬，只排不追"),
        "gap_high": ("半路接力", "3 成", "高位分歧后高开，接力要快、要轻"),
        "gap_warm": ("良性换手打回封", "3 成", "3-4/4-5 的正常剧本：换手后回封"),
        "gap_low": ("观察弱转强", "1-2 成", "低开拉回均价线才算弱转强"),
        "gap_deep": ("放弃", "0", "中位深水开常常是断板起点"),
    },
    "high": {
        "yizi": ("不追·防断板", "0", "高位一字随时开板，只做旁观"),
        "gap_high": ("只做龙头", "2 成", "高位只做龙一，跟风一律不碰"),
        "gap_warm": ("换手观察", "1 成", "换手率放大再看能否二次封板"),
        "gap_low": ("断板接力候选", "1 成", "低位接力看谁先起来，不是它自己"),
        "gap_deep": ("回避", "0", "高位深水开直接放弃，不接飞刀"),
    },
}


def band_of(boards: int) -> str:
    """板数 → 位置分档。"""
    if boards >= 5:
        return "high"
    if boards >= 3:
        return "mid"
    return "low"


def scenario_of(*, gap_pct: float | None, limit_pct: float = 10.0) -> str | None:
    """竞价涨幅 → 形态。gap_pct 为 None（没有竞价数据）时返回 None。"""
    if gap_pct is None:
        return None
    if gap_pct >= limit_pct - YIZI_TOL:
        return "yizi"
    for threshold, _unused, key in GAP_TIERS:
        if gap_pct >= threshold:
            return key
    return GAP_DEEP


def plan_row(
    *,
    boards: int,
    gap_pct: float | None,
    limit_pct: float = 10.0,
) -> dict[str, Any]:
    """单只票在某个竞价形态下的结论（没数据时给 observe，不假装有结论）。"""
    band = band_of(boards)
    scenario = scenario_of(gap_pct=gap_pct, limit_pct=limit_pct)
    if scenario is None:
        return {
            "band": band,
            "band_label": BAND_LABEL[band],
            "scenario": None,
            "scenario_label": None,
            "action": "待竞价",
            "size": "—",
            "note": "还没有竞价数据：9:15–9:25 采样后才定档",
        }
    action, size, note = MATRIX[band][scenario]
    return {
        "band": band,
        "band_label": BAND_LABEL[band],
        "scenario": scenario,
        "scenario_label": SCENARIO_LABEL[scenario],
        "action": action,
        "size": size,
        "note": note,
    }


def scenarios_for(
    *,
    boards: int,
    limit_pct: float = 10.0,
    limit_price: float | None = None,
    prev_close: float | None = None,
) -> list[dict[str, Any]]:
    """给一只票生成 5 档剧本（明日开盘照着执行）。"""
    band = band_of(boards)
    out: list[dict[str, Any]] = []
    for key in SCENARIOS:
        action, size, note = MATRIX[band][key]
        out.append(
            {
                "scenario": key,
                "label": SCENARIO_LABEL[key],
                "action": action,
                "size": size,
                "note": note,
                "trigger": f"涨停价 {limit_price:.2f}" if limit_price else None,
                "invalidate": (
                    f"跌破 {prev_close * (1 - 0.03):.2f}（-3%）" if prev_close else None
                ),
            }
        )
    return out


# ---------------------------------------------------------------- 9:25 竞价决断

# 每个位置"允许做"的竞价形态：其余形态即便看起来漂亮也不做（一致性比机会重要）
ACTIONABLE: dict[str, tuple[str, ...]] = {
    "low": ("yizi", "gap_high", "gap_warm"),
    "mid": ("yizi", "gap_high", "gap_warm"),
    "high": ("gap_high", "gap_warm"),
}

# 资金确认门槛：竞价量比（竞价量×48÷5日总量）与 竞价额÷昨日成交额
FUND_GATE: dict[str, tuple[float, float]] = {
    "low": (1.5, 3.0),
    "mid": (1.5, 3.0),
    "high": (2.0, 5.0),
}

DECISION_TIERS: tuple[tuple[str, str], ...] = (("go", "可做"), ("watch", "观察"), ("no", "不做"))


SEAL_EARLY = "10:00"
SEAL_LATE = "14:00"
CHASE_TURNOVER = (3.0, 25.0)
CHASE_TURNOVER_HARD = (1.5, 35.0)


def decide(
    *,
    band: str,
    scenario: str | None,
    gap_pct: float | None,
    vol_ratio48: float | None,
    amt_ratio_pct: float | None,
    plate_delta: int | None,
    is_leader: bool,
    boards: int,
    prev_first_seal: str | None = None,
    prev_break_count: int | None = None,
    turnover_pct: float | None = None,
    peer_delta: float | None = None,
) -> dict[str, Any]:
    """9:25 竞价结束后，把一只票收敛成「做 / 观察 / 不做」+ 四条检查明细。

    四条检查对应四件必须同时成立的事：形态允许、钱到位、板块没散、它是主角。
    缺数据一律算"未通过"并显式标注，不猜。
    """
    checks: list[dict[str, Any]] = []

    allowed = ACTIONABLE.get(band, ())
    ok_form = scenario in allowed
    checks.append(
        {
            "key": "form",
            "label": "形态可做",
            "pass": ok_form,
            "status": "pass" if ok_form else "fail",
            "value": scenario,
            "note": "允许：" + "、".join(allowed) if allowed else "该位置不参与",
        }
    )

    gate_lb, gate_amt = FUND_GATE.get(band, (1.5, 3.0))
    ok_lb = vol_ratio48 is not None and vol_ratio48 >= gate_lb
    ok_amt = amt_ratio_pct is not None and amt_ratio_pct >= gate_amt
    # 竞价量额一个都没取到时是"不知道"，不是"资金不到位"：这俩结论差得远。
    if vol_ratio48 is None and amt_ratio_pct is None:
        fund_status = "unknown"
    else:
        fund_status = "pass" if (ok_lb or ok_amt) else "fail"
    parts: list[str] = []
    if vol_ratio48 is not None:
        parts.append(f"量比 {vol_ratio48:.2f}")
    if amt_ratio_pct is not None:
        parts.append(f"额比 {amt_ratio_pct:.1f}%")
    checks.append(
        {
            "key": "fund",
            "label": "资金到位" if fund_status != "unknown" else "资金未取到",
            "pass": fund_status == "pass",
            "status": fund_status,
            "value": " / ".join(parts) if parts else None,
            "note": f"量比≥{gate_lb:g} 或 竞价额÷昨额≥{gate_amt:g}%"
            + ("（额度达标）" if ok_amt and not ok_lb else "")
            + ("；缺竞价量额，按未通过处理" if fund_status == "unknown" else ""),
        }
    )

    ok_plate = plate_delta is not None and plate_delta >= 0
    checks.append(
        {
            "key": "plate",
            "label": "板块没散",
            "pass": ok_plate,
            "status": "unknown" if plate_delta is None else ("pass" if ok_plate else "fail"),
            "value": plate_delta,
            "note": "同板块涨停家数未减少",
        }
    )
    checks.append(
        {
            "key": "role",
            "label": "它是主角",
            "pass": bool(is_leader),
            "status": "pass" if is_leader else "fail",
            "value": "龙一/龙二" if is_leader else "跟风",
            "note": "高位只做龙一；跟风只在低位参与",
        }
    )

    # 昨日封板质量：封得早（≤10:00）、没怎么炸过，次日才容易有溢价
    if prev_first_seal is None and prev_break_count is None:
        seal_status = "unknown"
    elif (prev_break_count is not None and prev_break_count >= 3) or (
        prev_first_seal is not None and prev_first_seal >= SEAL_LATE
    ):
        seal_status = "fail"
    elif prev_first_seal is not None and prev_first_seal <= SEAL_EARLY and (prev_break_count or 0) <= 1:
        seal_status = "pass"
    else:
        seal_status = "fail"
    seal_bits: list[str] = []
    if prev_first_seal:
        seal_bits.append(f"首封 {prev_first_seal}")
    if prev_break_count:
        seal_bits.append(f"炸{prev_break_count}次")
    seal_check = {
        "key": "seal",
        "label": "昨封得早" if seal_status != "unknown" else "昨封未知",
        "pass": seal_status == "pass",
        "status": seal_status,
        "value": " / ".join(seal_bits) if seal_bits else None,
        "note": f"T-1 首封不晚于 {SEAL_EARLY} 且炸板≤1 次；炸板≥3 或 {SEAL_LATE} 后才封算弱封",
    }

    # 换手筹码：缩量一字、巨量分歧都不适合追
    lo, hi = CHASE_TURNOVER
    lo_hard, hi_hard = CHASE_TURNOVER_HARD
    if turnover_pct is None:
        chase_status = "unknown"
    elif lo <= turnover_pct <= hi:
        chase_status = "pass"
    elif turnover_pct < lo_hard or turnover_pct > hi_hard:
        chase_status = "fail"
    else:
        chase_status = "unknown"
    chase_check = {
        "key": "chase",
        "label": "换手合适" if chase_status != "unknown" else "换手一般",
        "pass": chase_status == "pass",
        "status": chase_status,
        "value": f"T-1 换手 {turnover_pct:.1f}%" if turnover_pct is not None else None,
        "note": f"{lo:g}%~{hi:g}% 最舒服；低于 {lo_hard:g}% 是缩量、高于 {hi_hard:g}% 是巨量分歧",
    }

    # 同板块内竞价强度：同板块谁高开得更多，强者恒强
    peer_status = "unknown" if peer_delta is None else ("pass" if peer_delta >= 0 else "fail")
    peer_check = {
        "key": "peer",
        "label": "强于同板" if peer_status != "unknown" else "同板未知",
        "pass": peer_status == "pass",
        "status": peer_status,
        "value": f"比中位 {peer_delta:+.2f}pp" if peer_delta is not None else None,
        "note": "竞价涨幅不低于同板块其它昨涨停票的中位数",
    }

    extended = any(v is not None for v in (prev_first_seal, prev_break_count, turnover_pct, peer_delta))
    if extended:
        checks.extend([seal_check, chase_check, peer_check])
    need_go, need_watch = (5, 3) if extended else (3, 2)

    passed = sum(1 for c in checks if c["pass"])
    weights = (
        {"form": 0.24, "fund": 0.20, "plate": 0.14, "role": 0.11, "seal": 0.15, "chase": 0.10, "peer": 0.06}
        if extended
        else {"form": 0.35, "fund": 0.30, "plate": 0.20, "role": 0.15}
    )
    weight_sum = sum(weights.values())
    score = sum(weights.get(c["key"], 0.0) for c in checks if c["pass"]) / weight_sum
    if not ok_form:
        tier = "no"
    elif passed >= need_go:
        tier = "go"
    elif passed >= need_watch:
        tier = "watch"
    else:
        tier = "no"
    return {
        "tier": tier,
        "tier_label": dict(DECISION_TIERS)[tier],
        "score": round(score * 100.0),
        "passed": passed,
        "missing": [c["key"] for c in checks if c.get("status") == "unknown"],
        "checks": checks,
    }


def branches(
    *,
    band: str,
    action: str,
    size: str,
    limit_price: float | None,
    prev_close: float | None,
) -> list[dict[str, str]]:
    """开盘后的三种走法各自怎么办（这是"推断开盘各种情况"的落地版）。"""
    lp = f"{limit_price:.2f}" if limit_price else "涨停价"
    pc = f"{prev_close:.2f}" if prev_close else "昨收"
    out = [
        {
            "case": "强转强",
            "trigger": f"开盘后站上均价线、封单持续增加，冲 {lp}",
            "action": action,
            "size": size,
            "note": "按剧本执行，不追高；封板后不看盘",
        },
        {
            "case": "冲高回落",
            "trigger": f"触板不封或跌破均价线（{pc} 上方震荡）",
            "action": "减半/离场",
            "size": "剩 1 成",
            "note": "当日接力失败，不留隔夜",
        },
        {
            "case": "低开破位",
            "trigger": f"跌破 {prev_close * 0.97:.2f}（-3%）" if prev_close else "跌破 -3%",
            "action": "放弃/止损",
            "size": "0",
            "note": "不再是弱转强，是断板",
        },
    ]
    if band == "high":
        out[0]["note"] = "高位只做龙一，封板即走，不隔夜加仓"
    return out


def review_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """把回看明细按 tier / 形态 / 档位聚合成命中率，用来校准矩阵。"""

    def _agg(items: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        buckets: dict[str, list[dict[str, Any]]] = {}
        for row in items:
            buckets.setdefault(str(row.get(key) or "—"), []).append(row)
        out: list[dict[str, Any]] = []
        for name, group in buckets.items():
            hits = sum(1 for r in group if r.get("limit_up"))
            chg = [r["change_pct"] for r in group if r.get("change_pct") is not None]
            out.append(
                {
                    "key": name,
                    "samples": len(group),
                    "hits": hits,
                    "hit_rate": round(hits / len(group) * 100.0, 1) if group else 0.0,
                    "avg_change": round(sum(chg) / len(chg), 2) if chg else None,
                }
            )
        out.sort(key=lambda x: (-x["samples"], x["key"]))
        return out

    return {
        "total": len(rows),
        "by_tier": _agg(rows, "tier"),
        "by_scenario": _agg(rows, "scenario"),
        "by_band": _agg(rows, "band"),
    }
