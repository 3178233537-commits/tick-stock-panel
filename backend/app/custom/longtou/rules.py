"""龙头战法 — 纯规则层（无 IO，可单测）。

规则来源：从「龙头复盘工具 v3.7」前端 `_qScore` / `_planIronJudge` / `_pStrategy`
及其后端情绪引擎移植而来，并按本仓库数据口径做了修正（见各函数 docstring 的
「移植差异」）。所有函数只接受普通 dict / 标量，不接触 parquet、仓库或 FastAPI。

阈值集中在本模块常量，改阈值只改这里。
"""

from __future__ import annotations

from typing import Any

# ---------------------------------------------------------------- 基础判定

LIMIT_TOL = 0.005  # 涨跌停价容差（与 repository/limit_up.py 同口径）
MAIN_PLATE_MIN = 3  # 板块涨停数达到该值即视为主线
ONE_WORD_TOL = 0.005

# 低位首板五维权重（合计 100）
W_FIRST_SEAL = 35
W_SEAL_RATIO = 25
W_TURNOVER = 20
W_FLOAT = 10
W_PLATE = 10

# 首封时间档位（HH:MM 字符串，零填充后字典序可比较）
FIRST_SEAL_TIERS: tuple[tuple[str, int, str], ...] = (
    ("09:25", 35, "09:25 竞价/一字封板"),
    ("09:45", 32, "09:45 前首封"),
    ("10:30", 24, "10:30 前首封"),
    ("11:30", 14, "上午收市前首封"),
    ("14:30", 9, "午后首封"),
    ("23:59", 4, "尾盘封板"),
)

# 封单额 / 流通市值
SEAL_RATIO_TIERS: tuple[tuple[float, int, str], ...] = (
    (0.05, 25, "封成比 ≥5%"),
    (0.02, 18, "封成比 ≥2%"),
    (0.005, 10, "封成比 ≥0.5%"),
    (0.0, 4, "封成比 >0"),
)

# 换手率(%)档位：修正原工具 25~35% 掉到 9 分的非单调凹陷
TURNOVER_TIERS: tuple[tuple[float, float, int, str], ...] = (
    (5.0, 15.0, 20, "换手 5~15%（适中）"),
    (15.0, 25.0, 14, "换手 15~25%"),
    (25.0, 35.0, 11, "换手 25~35%"),
    (35.0, None, 4, "换手 >35%（过热）"),
    (0.0, 5.0, 6, "换手 <5%（过冷）"),
)

# 流通市值(亿)档位
FLOAT_TIERS: tuple[tuple[float, float, int, str], ...] = (
    (30.0, 200.0, 10, "流通 30~200 亿"),
    (10.0, 30.0, 6, "流通 10~30 亿"),
    (200.0, 500.0, 5, "流通 200~500 亿"),
    (0.0, 10.0, 2, "流通 <10 亿"),
)

GRADE_STRONG = 80
GRADE_MID = 60
# 可得维度权重之和低于该值时不给出「打板/半仓」结论，只做排序参考：
# 首封(35)+封单(25) 都缺时只剩 40 分权重，此时归一化分数会虚高。
COVERAGE_MIN = 60

# 情绪六维（移植自作者后端 _senti_score 的加权秩和，满分 4.0）
EMOTION_WEIGHTS = {"height": 30, "limit_up": 15, "seal": 15, "limit_down": 15, "tier2": 15, "promo": 10}
EMOTION_DENOM_NO_PROMO = 90
EMOTION_DENOM_FULL = 100

# 节点 → 建议仓位区间（%，总资金）
NODE_POSITION: dict[str, tuple[int, int]] = {
    "冰点": (0, 20),
    "破局点": (20, 40),
    "试错期": (20, 30),
    "主升启动": (40, 60),
    "主升确认": (50, 80),
    "主升高潮": (50, 70),
    "加速": (50, 80),
    "延续": (30, 50),
    "穿越": (30, 50),
    "强分歧": (0, 30),
    "弱修复": (0, 30),
    "修复日": (20, 40),
    "正式退潮": (0, 0),
    "分歧轮动": (0, 30),
    "混沌期": (0, 20),
}

NODE_NOTE: dict[str, str] = {
    "冰点": "高度贴地，只做超跌与低位首板，等破局信号",
    "破局点": "冰点后高度抬升，试仓低位首板与二板",
    "试错期": "新周期未确认，小仓位试错，错了不恋战",
    "主升启动": "主线确立，加仓核心与补涨",
    "主升确认": "周期主升，重仓龙头，缩量不追高",
    "主升高潮": "情绪最高点，只做减仓与落袋，不新开重仓",
    "加速": "高度极限，优先兑现",
    "延续": "高度不再抬升，降低预期，只做弱转强",
    "穿越": "老周期未死新周期未起，快进快出",
    "强分歧": "分歧加大，只做首板与低吸，仓位减半",
    "弱修复": "修复力度弱，等确认再加仓",
    "修复日": "修复日可低吸，次日看能否延续",
    "正式退潮": "退潮确认，空仓等待冰点",
    "分歧轮动": "资金无主线，题材轮动，短线为主",
    "混沌期": "无高度无主线，空仓或极小仓位",
}

MODE_LABEL = {"m1": "模式一 · 主升做多", "mid": "模式中 · 降级参与", "chaos": "混沌 · 控制仓位", "m2": "模式二 · 退潮防守"}

MODE_POS_K = {"m1": 1.0, "mid": 0.6, "chaos": 0.3, "m2": 0.0}

# 风控：炸板率高 / 赚钱效应弱 → 仓位打折
DAMP_ZBL = 50.0
DAMP_PROMO = 40.0
DAMP_FACTOR = 0.5


def limit_ratio(name: str, symbol: str = "") -> float:
    """涨跌停幅度：ST 5%，创业板/科创板 20%，北交所 30%，其余 10%。

    代码前缀只认 `symbol`（中文名里没有 300/688 前缀），`name` 只用来判 ST；
    只传一个参数时按老口径当代码前缀用，避免调用方漏传。
    """
    upper = (name or "").upper()
    if "ST" in upper:
        return 0.05
    code = (symbol or name or "").strip().upper()
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    if code.startswith(("4", "8", "92")):
        return 0.30
    return 0.10


def is_st(name: str) -> bool:
    return "ST" in (name or "").upper()


def parse_hhmm(value: Any) -> str | None:
    """把时间戳/时间串规整成零填充 HH:MM；无法解析返回 None。

    移植差异：原工具的 `_pFmtTs` 在缺数据时返回 '-'，而 JS 里 `'-' <= '09:45'`
    为真 → 缺数据反而拿满档分。这里缺数据一律返回 None，由调用方计 0 分。
    """
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or text in {"-", "--"}:
            return None
        # 兼容 "09:25" / "9:25" / "09:25:00" / "2026-11-17 09:25:00"
        if " " in text:
            text = text.split()[-1]
        parts = text.split(":")
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            return None
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        return f"{hour:02d}:{minute:02d}"
    # datetime / time / pandas.Timestamp
    try:
        hour = int(value.hour)  # type: ignore[attr-defined]
        minute = int(value.minute)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return None
    return f"{hour:02d}:{minute:02d}"


def limit_pattern(
    *,
    prev_state: str | None = None,
    prev_change: float | None = None,
    gap_pct: float | None = None,
    first_seal: str | None = None,
    break_count: int = 0,
    seal_ratio_pct: float | None = None,
) -> dict[str, Any]:
    """给一只票贴一个"它凭什么封"的形态标签（反包 / 弱转强 / 低开拉板 / 接力 / 首板）。

    这不是打分，只是把"为什么它会出现在列表里"讲清楚：同一只票的反包和接力，
    第二天的赔率完全不同，混在一起看容易误判。
    """
    ts = parse_hhmm(first_seal)
    minutes = None
    if ts:
        minutes = int(ts[:2]) * 60 + int(ts[3:5])
    early = minutes is not None and minutes <= 9 * 60 + 45
    late = minutes is not None and minutes >= 13 * 60

    base: tuple[str, str, str] | None = None
    if prev_state == "broken":
        base = ("fanbao", "反包", "昨日炸板（烂板），今日重新封回去")
    elif prev_state == "limit_up":
        base = ("relay", "接力", "昨日已涨停，今日继续封板")
    elif prev_change is not None and gap_pct is not None and prev_change < 0 and gap_pct >= 1.0:
        base = ("reversal", "弱转强", f"昨日收 {prev_change:+.1f}%，今日高开 {gap_pct:+.1f}%")
    elif gap_pct is not None and gap_pct <= -1.0:
        base = ("low_pull", "低开拉板", f"低开 {gap_pct:+.1f}% 后被拉起来封板")
    if base is None:
        base = ("first_board", "首板", "昨日未涨停，今日直接封板")

    tags: list[str] = []
    if break_count and break_count >= 3:
        tags.append(f"烂板{break_count}次")
    elif break_count:
        tags.append(f"炸{break_count}次")
    if late:
        tags.append("午后板")
    elif early:
        tags.append("早封")
    if seal_ratio_pct is not None and seal_ratio_pct < 0.5:
        tags.append("封单薄")
    key, label, note = base
    return {"key": key, "label": label, "note": note, "tags": tags}


def _tier_ge(value: float, cuts: tuple[tuple[float, int], ...], floor: int = 1) -> int:
    """降序阈值：>= 第一档即取该档分，否则逐档下降，最后返回 floor。"""
    for threshold, score in cuts:
        if value >= threshold:
            return score
    return floor


def score_first_seal(first_seal: str | None) -> tuple[int, str, bool]:
    """首封时间 → 0~35 分，返回 (分数, 说明, 数据是否可用)。

    移植差异：原工具 09:25 一字板只给 30 分（比 09:45 的 35 分还低），
    隐含"买不到所以降权"。这里改为 09:25 拿满分，另用「一字买不到」标记提醒，
    避免分数与可执行性混在一起。
    """
    ts = parse_hhmm(first_seal)
    if ts is None:
        return 0, "缺首封时间（当日无分钟 K），该项不参与归一", False
    for bound, score, label in FIRST_SEAL_TIERS:
        if ts <= bound:
            return score, label, True
    return 4, "尾盘封板", True


def score_seal_ratio(seal_yi: float | None, circ_yi: float | None) -> tuple[int, str, bool]:
    """封单额/流通市值 → 0~25 分。"""
    if seal_yi is None or circ_yi is None or circ_yi <= 0:
        return 0, "缺封单额（需当日五档快照），该项不参与归一", False
    ratio = seal_yi / circ_yi
    for bound, score, label in SEAL_RATIO_TIERS:
        if ratio >= bound:
            return score, f"{label}（{ratio * 100:.2f}%）", True
    return 0, "封成比缺失", False


def score_turnover(turnover: float | None) -> tuple[int, str, bool]:
    """换手率(%) → 0~20 分。缺数据时不计入归一（原工具会落到 9 分的中档）。"""
    if turnover is None:
        return 0, "缺换手率，该项不参与归一", False
    for low, high, score, label in TURNOVER_TIERS:
        if high is None:
            if turnover > low:
                return score, label, True
            continue
        if low <= turnover <= high:
            return score, f"{label}（{turnover:.1f}%）", True
    return 6, f"换手 {turnover:.1f}%", True


def score_float(float_cap_yi: float | None) -> tuple[int, str, bool]:
    """流通市值(亿) → 0~10 分。"""
    if float_cap_yi is None or float_cap_yi <= 0:
        return 0, "缺流通市值，该项不参与归一", False
    for low, high, score, label in FLOAT_TIERS:
        if low <= float_cap_yi <= high:
            return score, f"{label}（{float_cap_yi:.0f} 亿）", True
    if float_cap_yi > 500:
        return 2, f"流通 >500 亿（{float_cap_yi:.0f} 亿）", True
    return 2, f"流通 {float_cap_yi:.0f} 亿", True


def score_plate(plate: str | None, main_plate: str | None, top_plates: list[str]) -> tuple[int, str, bool]:
    """主线共振 → 0~10 分。

    移植差异：原工具用中文字符串 indexOf 匹配板块名，跨数据源命名不一致就静默漏分。
    这里改为显式板块名比较，并把「无板块归属」标为不可用维度。
    """
    if not plate:
        return 0, "无板块归属（board_link 缺失），该项不参与归一", False
    if main_plate and plate == main_plate:
        return 10, f"主线板块（{plate}）", True
    if plate in top_plates[:3]:
        return 6, f"前 3 板块（{plate}）", True
    return 0, f"非主线（{plate}）", True


def score_first_to_second(
    row: dict[str, Any], main_plate: str | None, top_plates: list[str]
) -> dict[str, Any]:
    """低位首板综合打分（0~100，按可得维度归一）。

    `row` 需含：name, boards, first_seal, seal_yi, circ_yi, turnover,
    float_cap_yi, plate, is_one_word。

    移植差异：原工具缺数据时各维度落到中档分（首封 35、换手 9…），一支数据
    缺失的股票能拿 60 分进"半仓"档。这里把缺失维度整体剔除后按剩余权重归一到
    100，并用 `partial` + `missing` 明示"这个分数只用了部分维度"。
    """
    raws = [
        ("first_seal", "首封时间", W_FIRST_SEAL, score_first_seal(row.get("first_seal"))),
        ("seal_ratio", "封单/流通", W_SEAL_RATIO, score_seal_ratio(row.get("seal_yi"), row.get("circ_yi"))),
        ("turnover", "换手", W_TURNOVER, score_turnover(row.get("turnover"))),
        ("float", "流通盘", W_FLOAT, score_float(row.get("float_cap_yi"))),
        ("plate", "主线共振", W_PLATE, score_plate(row.get("plate"), main_plate, top_plates)),
    ]
    parts: list[dict[str, Any]] = []
    raw_total = 0
    avail_weight = 0
    missing: list[str] = []
    for key, label, weight, (score, note, available) in raws:
        raw_total += score
        if available:
            avail_weight += weight
        else:
            missing.append(key)
        parts.append(
            {
                "key": key,
                "label": label,
                "weight": weight,
                "score": score,
                "note": note,
                "available": available,
            }
        )

    # score = 实际拿到的分数（受可得权重限制）；score_pct = 按可得维度归一到 100，
    # 只用于跨股票横向比较，不能和 GRADE_* 的 80/60 阈值直接比（覆盖不足时会虚高）。
    total_pct = 0 if avail_weight == 0 else round(raw_total * 100.0 / avail_weight)
    if avail_weight < COVERAGE_MIN:
        grade, action = "insufficient", "缺首封/封单，仅按可得维度排序"
    elif total_pct >= GRADE_STRONG:
        grade, action = "strong", "打板/首选"
    elif total_pct >= GRADE_MID:
        grade, action = "mid", "半仓参与"
    else:
        grade, action = "watch", "仅观察"

    flags: list[str] = []
    if row.get("is_one_word"):
        flags.append("一字板：竞价即封，实际难以成交")
    if is_st(row.get("name") or ""):
        flags.append("ST 股：涨跌停 5%，流动性与退市风险另行评估")
    if (row.get("boards") or 1) > 1:
        flags.append("非首板：连板数 >1，不适用低位首板口径")
    if (row.get("change_pct") or 0) >= 19.5 or (row.get("symbol") or "").startswith(("30", "68", "92")):
        flags.append("20cm/30cm 标的：波动与监管风险更高")

    return {
        "score": raw_total,
        "score_pct": total_pct,
        "raw_score": raw_total,
        "available_weight": avail_weight,
        "partial": avail_weight < 100,
        "missing": missing,
        "grade": grade,
        "action": action,
        "parts": parts,
        "flags": flags,
    }


# ---------------------------------------------------------------- 情绪周期


def emotion_metrics(day: dict[str, Any], prev_day: dict[str, Any] | None) -> dict[str, Any]:
    """把当日聚合指标整理成情绪六维输入。"""
    limit_up = int(day.get("limit_up") or 0)
    broken = int(day.get("broken") or 0)
    prev_lu = int((prev_day or {}).get("limit_up") or 0)
    seal_rate = day.get("seal_rate")
    if seal_rate is None:
        denom = limit_up + broken
        seal_rate = (limit_up / denom) if denom else None
    promo = day.get("promo_rate")
    if promo is None and prev_lu > 0:
        promo = int(day.get("ge2_count") or 0) / prev_lu
    return {
        "max_boards": int(day.get("max_boards") or 0),
        "limit_up": limit_up,
        "limit_down": int(day.get("limit_down") or 0),
        "broken": broken,
        "seal_rate": seal_rate,
        "tier2": int(day.get("ge2_count") or 0),
        "promo_rate": promo,
    }


def emotion_score(metrics: dict[str, Any]) -> dict[str, Any]:
    """短线情绪六维加权分（0~4，移植自作者 `_senti_score`）。

    维度：高度(30) 涨停数(15) 封板率(15) 跌停数(15) 二板以上家数(15) 晋级率(10)。
    晋级率缺失时按 90 分制归一（原工具同样处理）。

    移植差异：原工具的晋级率分子是"非 ST 连板家数"、分母却取了"昨日涨停中含 ST
    字样家数"，多数交易日为 None、有 ST 涨停时又 >100%，导致分数在边界处翻档。
    这里分子分母同口径：今日 2 板以上家数 / 昨日涨停家数。
    """
    max_boards = metrics["max_boards"]
    limit_up = metrics["limit_up"]
    limit_down = metrics["limit_down"]
    seal_rate = metrics["seal_rate"]
    tier2 = metrics["tier2"]
    promo = metrics["promo_rate"]

    broken_rate = None if seal_rate is None else (1.0 - float(seal_rate)) * 100.0
    seal_score = 3 if broken_rate is None else (4 if broken_rate < 20 else 3 if broken_rate <= 30 else 2 if broken_rate <= 40 else 1)

    dims = [
        {"key": "height", "label": "连板高度", "value": max_boards, "score": _tier_ge(max_boards, ((7, 4), (5, 3), (4, 2))), "weight": 30, "unit": "板"},
        {"key": "limit_up", "label": "涨停家数", "value": limit_up, "score": _tier_ge(limit_up, ((61, 4), (40, 3), (30, 2))), "weight": 15, "unit": "家"},
        {"key": "seal", "label": "封板质量", "value": None if broken_rate is None else round(broken_rate, 1), "score": seal_score, "weight": 15, "unit": "%炸板"},
        {"key": "limit_down", "label": "跌停家数", "value": limit_down, "score": 4 if limit_down < 5 else 3 if limit_down <= 10 else 2 if limit_down <= 20 else 1, "weight": 15, "unit": "家"},
        {"key": "tier2", "label": "二板以上", "value": tier2, "score": _tier_ge(tier2, ((10, 4), (5, 3), (2, 2))), "weight": 15, "unit": "家"},
        {"key": "promo", "label": "晋级率", "value": None if promo is None else round(float(promo) * 100, 1), "score": _tier_ge(float(promo or 0) * 100, ((50, 4), (30, 3), (15, 2))), "weight": 10, "unit": "%", "optional": True},
    ]

    has_promo = promo is not None
    denom = EMOTION_DENOM_FULL if has_promo else EMOTION_DENOM_NO_PROMO
    weighted = sum(d["score"] * d["weight"] for d in dims if has_promo or d["key"] != "promo")
    score = round(weighted / denom, 2)
    return {"score": score, "max": 4.0, "dims": dims, "has_promo": has_promo}


def emotion_stage(
    score: float,
    *,
    prev_score: float | None = None,
    max_boards: int = 0,
    prev_max_boards: int | None = None,
    limit_down: int = 0,
) -> str:
    """情绪阶段：高潮 / 分歧 / 退潮 / 冰点（移植自作者 `_senti_stage`）。"""
    if limit_down >= 20:
        return "冰点"
    if score >= 3.2:
        return "高潮"
    if score >= 2.4:
        return "分歧"
    if score >= 1.6:
        falling = (prev_score is not None and score <= prev_score) or (
            prev_max_boards is not None and max_boards <= prev_max_boards
        )
        return "退潮" if falling else "分歧"
    return "冰点"


def phase_to_node(
    phase: str | None,
    *,
    stage: str | None = None,
    max_boards: int,
    prev_max_boards: int | None,
    limit_down: int,
    broken_rate: float | None,
) -> dict[str, Any]:
    """市场阶段 + 情绪阶段 → 龙头战法节点（12 组仓位矩阵）。

    设计说明：节点不重新实现周期判定，而是复用本仓库的 market_phase（唯一权威）
    再用连板高度方向细化。原工具自己维护 18 个节点 + 11 条硬编码分支，
    与 market_phase 高度重叠，重复实现会出现两套互相打架的周期结论。

    情绪阶段优先：`market_phase` 用连板高度/晋级率/封板率做 EMA 平滑，
    反应比情绪分慢一拍，盘中常出现「阶段=修复、情绪分=冰点」的错位。
    冰点/退潮这两个极值一旦成立，就按情绪结论定节点，避免同屏两个周期标签打架。
    """
    prev_mb = prev_max_boards if prev_max_boards is not None else max_boards
    delta = max_boards - prev_mb

    if stage == "冰点":
        node = "破局点" if max_boards >= 4 and delta > 0 else "冰点"
    elif stage == "退潮":
        node = "正式退潮" if delta <= -2 else "强分歧"
    elif phase == "ice":
        node = "破局点" if max_boards > 3 else "冰点"
    elif phase == "ignite":
        node = "主升启动" if (max_boards >= 5 and delta > 0) else "试错期"
    elif phase == "rally":
        node = "主升确认" if delta >= 0 else "延续"
    elif phase == "climax":
        node = "主升高潮" if max_boards >= 5 else "加速"
    elif phase == "ebb":
        node = "正式退潮" if delta <= -2 else "强分歧"
    elif phase == "repair":
        node = "修复日" if delta > 0 else "弱修复"
    else:
        node = "混沌期"

    if limit_down >= 20 and node not in {"冰点", "破局点"}:
        node = "冰点"
    low, high = NODE_POSITION.get(node, (0, 20))
    return {
        "node": node,
        "position_low": low,
        "position_high": high,
        "note": NODE_NOTE.get(node, ""),
        "phase": phase,
        "board_delta": delta,
    }


def judge_mode(
    *,
    stage: str,
    max_boards: int,
    core_strength: str | None,
    plate_resonance: int,
    broken_rate: float | None,
    promo_pct: float | None,
    fade: bool,
) -> dict[str, Any]:
    """模式判定（移植自「铁人四项」）。

    优先级 m2 > m1 > mid > chaos。core_strength 为 None 表示缺首封/封单数据，
    按"中"处理并在 reasons 里标注降级。
    """
    reasons: list[str] = []
    strength = core_strength or "中"
    degraded = core_strength is None
    if degraded:
        reasons.append("核心标的首封/封单数据缺失，强度按「中」处理")

    zbl_bad = broken_rate is not None and broken_rate >= DAMP_ZBL
    promo_bad = promo_pct is not None and promo_pct < DAMP_PROMO

    hit2 = (
        stage in {"退潮", "冰点"}
        or fade
        or strength == "弱"
        or zbl_bad
        or promo_bad
    )
    diff_bad = zbl_bad or (broken_rate is not None and broken_rate >= 40)
    hit1 = stage in {"高潮", "分歧"} and strength != "弱" and plate_resonance >= 4 and not diff_bad
    hit_mid = stage in {"高潮", "分歧"} and strength != "弱" and plate_resonance >= 4 and diff_bad

    if hit2:
        mode = "m2"
    elif hit1:
        mode = "m1"
    elif hit_mid:
        mode = "mid"
    else:
        mode = "chaos"

    if stage in {"退潮", "冰点"}:
        reasons.append(f"情绪阶段={stage}")
    if fade:
        reasons.append("情绪较两日前走弱（fade）")
    if zbl_bad:
        reasons.append(f"炸板率 {broken_rate:.0f}% 过高")
    if promo_bad:
        reasons.append(f"晋级率 {promo_pct:.0f}% 偏低")
    if strength == "弱":
        reasons.append("核心标的封板质量弱")
    if plate_resonance >= 4 and not hit2:
        reasons.append(f"主线板块涨停 {plate_resonance} 家")
    if not reasons:
        reasons.append("无高度无主线，控制仓位")

    return {"mode": mode, "label": MODE_LABEL[mode], "reasons": reasons, "degraded": degraded}


def position_plan(
    *,
    node_low: int,
    node_high: int,
    mode: str,
    broken_rate: float | None,
    promo_pct: float | None,
) -> dict[str, Any]:
    """把节点仓位区间按模式系数与两条风控打折，输出可执行仓位建议。"""
    pos_k = MODE_POS_K.get(mode, 0.3)
    reasons: list[str] = []
    if broken_rate is not None and broken_rate >= DAMP_ZBL:
        pos_k *= DAMP_FACTOR
        reasons.append(f"炸板率≥{DAMP_ZBL:.0f}% → 仓位 ×{DAMP_FACTOR}")
    if promo_pct is not None and promo_pct < DAMP_PROMO:
        pos_k *= DAMP_FACTOR
        reasons.append(f"晋级率<{DAMP_PROMO:.0f}% → 仓位 ×{DAMP_FACTOR}")
    low = round(node_low * pos_k)
    high = round(node_high * pos_k)
    return {"pct_low": low, "pct_high": high, "pos_k": round(pos_k, 3), "reasons": reasons}


def fade_signal(days: list[dict[str, Any]]) -> bool:
    """情绪走弱信号（移植自作者 fade）：涨停较两日前减少 / 跌停增加 / 高度掉 2 板。"""
    if len(days) < 3:
        return False
    today, ref = days[-1], days[-3]
    return (
        int(today.get("limit_up") or 0) < int(ref.get("limit_up") or 0)
        or int(today.get("limit_down") or 0) > int(ref.get("limit_down") or 0)
        or int(today.get("max_boards") or 0) <= int(ref.get("max_boards") or 0) - 2
    )


# ---------------------------------------------------------------- 梯队与板块


def ladder_tiers(
    stocks: list[dict[str, Any]], *, tier_limit: int = 12, first_limit: int = 0
) -> list[dict[str, Any]]:
    """按连板数分档（高板在前，每档最多 tier_limit 只，首板只给家数）。

    ST 不参与龙头战法（5% 涨跌幅 + 退市风险，接力/打板都不是同一套赔率），
    梯队里出现 ST 只会把「2 板 N 家」这类数字污染掉。
    """
    by_board: dict[int, list[dict[str, Any]]] = {}
    for s in stocks:
        boards = int(s.get("boards") or 0)
        if boards <= 0:
            continue
        if s.get("is_st") or is_st(s.get("name") or ""):
            continue
        by_board.setdefault(boards, []).append(s)

    top = max(by_board) if by_board else 0
    tiers: list[dict[str, Any]] = []
    for board in range(top, 1, -1):
        items = sorted(
            by_board.get(board, []),
            key=lambda s: (s.get("first_seal") or "99:99", s.get("symbol") or ""),
        )
        tiers.append(
            {
                "boards": board,
                "count": len(by_board.get(board, [])),
                "stocks": items[:tier_limit],
            }
        )
    first = by_board.get(1, [])
    if first:
        tiers.append(
            {
                "boards": 1,
                "count": len(first),
                "stocks": sorted(first, key=lambda s: (s.get("first_seal") or "99:99", s.get("symbol") or ""))[
                    :first_limit
                ]
                if first_limit
                else [],
            }
        )
    return tiers


def plate_rank(stocks: list[dict[str, Any]], *, top: int = 10) -> list[dict[str, Any]]:
    """板块涨停家数排名（剔除 ST；「其他」恒排最后）。"""
    counts: dict[str, list[dict[str, Any]]] = {}
    for s in stocks:
        if is_st(s.get("name") or ""):
            continue
        plate = s.get("plate") or "其他"
        counts.setdefault(plate, []).append(s)
    ranked = sorted(
        counts.items(),
        key=lambda kv: (kv[0] == "其他", -len(kv[1]), kv[0]),
    )
    out = []
    for plate, items in ranked[:top]:
        top_board = max((int(x.get("boards") or 0) for x in items), default=0)
        out.append({"plate": plate, "count": len(items), "max_boards": top_board})
    return out


def ladder_gap(tiers: list[dict[str, Any]]) -> int | None:
    """二板断层：最高板 ≥2 但某档为 0 时返回该档（原工具只特判二板 ===0）。"""
    counts = {t["boards"]: t["count"] for t in tiers}
    for board in range(2, max(counts) if counts else 1):
        if counts.get(board, 0) == 0:
            return board
    return None


def core_strength(first_seal: str | None, seal_yi: float | None) -> str | None:
    """核心标的封板强度：强 / 中 / 弱；数据不足返回 None。"""
    ts = parse_hhmm(first_seal)
    if ts is None and seal_yi is None:
        return None
    if ts is not None and ts <= "09:25":
        return "强"
    if ts is not None and ts <= "09:45" and (seal_yi or 0) >= 1.0:
        return "强"
    if ts is None or ts > "11:00" or (seal_yi is not None and seal_yi < 0.3):
        return "弱"
    return "中"


# ---------------------------------------------------------------- 断板接力


def relay_verdict(
    *,
    broken_boards: int,
    was_market_top: bool,
    plate_yday: int,
    plate_today: int,
    candidates: list[dict[str, Any]],
    market_max_today: int,
) -> dict[str, Any]:
    """断板股次日/当日接力判定。

    四条互斥结论（按优先级）：
    1. `sector`   板块内接力：断板股所在板块今日涨停 ≥ MAIN_PLATE_MIN 且存在连板候选；
    2. `space`    空间接力：断板的是全场最高板，但今日市场高度未塌（≥ 断板高度-1）→ 新龙头；
    3. `ebb`      退潮不接力：板块涨停数较昨日缩减 ≥2 且无连板候选；
    4. `none`     无接力：其余情况（板块尚可但没有更高标，或梯队整体偏弱）。
    """
    best = candidates[0] if candidates else None
    best_boards = int(best.get("boards") or 0) if best else 0

    if plate_today >= MAIN_PLATE_MIN and candidates:
        kind, label = "sector", "板块内接力"
        detail = f"板块今日 {plate_today} 家涨停，候选 {best.get('name')}（{best_boards} 板）"
    elif was_market_top and market_max_today >= broken_boards - 1:
        kind, label = "space", "空间接力"
        detail = f"断板高度 {broken_boards} 板，市场仍有 {market_max_today} 板新龙头"
    elif plate_yday - plate_today >= 2 and not candidates:
        kind, label = "ebb", "退潮不接力"
        detail = f"板块涨停 {plate_yday}→{plate_today} 家，资金撤离"
    else:
        kind = "none"
        label = "无明确接力"
        if candidates:
            detail = f"板块今日 {plate_today} 家涨停（不足 {MAIN_PLATE_MIN} 家），候选 {best.get('name')}（{best_boards} 板）"
        elif plate_today >= MAIN_PLATE_MIN:
            detail = "板块有热度，但今日没有连板候选"
        else:
            detail = "板块与梯队均无接力信号"

    return {"kind": kind, "label": label, "detail": detail}


def relay_score(
    *,
    plate_delta: int,
    best_boards: int,
    broken_boards: int,
    emotion: float,
    has_candidates: bool,
    today_change_pct: float | None = None,
    was_market_top: bool = False,
) -> int:
    """接力强度 0~100：板块动能 30 + 候选高度 30 + 情绪 20 + 断板股自身强弱 20。

    `today_change_pct` 用来区分「同样是断板、但资金还在抢」和「断板后直接跌停」；
    缺当日数据时该分项不计入（不用中性值假装有数据）。
    """
    plate_part = max(0.0, min(1.0, 0.5 + plate_delta / 6.0)) * 30.0
    if has_candidates:
        height_part = max(0.0, min(1.0, best_boards / max(2, broken_boards))) * 30.0
    else:
        height_part = 0.0
    emotion_part = max(0.0, min(1.0, emotion / 4.0)) * 20.0
    if today_change_pct is None:
        strength_part = 0.0
    else:
        # -10% 跌停 → 0 分, +10% 涨停 → 20 分, 线性映射
        strength_part = max(0.0, min(1.0, (today_change_pct + 10.0) / 20.0)) * 20.0
        if was_market_top:
            strength_part = min(20.0, strength_part + 4.0)
    return max(0, min(100, round(plate_part + height_part + emotion_part + strength_part)))


# ---------------------------------------------------------------- 断板时点 / 接力候选

BREAK_PHASE_LABEL: dict[str, str] = {
    "open": "开盘半小时",
    "morning": "上午盘中",
    "afternoon": "下午盘中",
    "close": "尾盘",
}

BREAK_REASON_LABEL: dict[str, str] = {
    "touched": "炸板（触板未封）",
    "fade": "冲高回落（未触板）",
    "weak": "走弱（未触板且下跌）",
}


def break_phase(hhmm: Any) -> str | None:
    """断板时点 → 时段桶（开盘半小时 / 上午 / 下午 / 尾盘）。

    早盘炸板和尾盘炸板的含义完全不同：早盘炸板多半是资金撤退，尾盘炸板更像
    "次日还有一次反包机会"，所以页面按这个桶分色。
    """
    t = parse_hhmm(hhmm)
    if t is None:
        return None
    if t <= "09:59":
        return "open"
    if t <= "11:30":
        return "morning"
    if t <= "14:29":
        return "afternoon"
    return "close"


def break_reason(*, touched: bool, today_change_pct: float | None) -> str:
    """断板原因：触板未封（炸板）/ 冲高回落 / 走弱。"""
    if touched:
        return "touched"
    if today_change_pct is not None and today_change_pct < 0:
        return "weak"
    return "fade"


def relay_candidate_score(
    *,
    boards: int,
    first_seal: Any = None,
    seal_yi: float | None = None,
    is_fresh: bool = False,
    change_pct: float | None = None,
) -> int:
    """接力候选强度 0~100：高度 40 + 首封 30 + 封单 20 + 新晋 10。

    候选是"当日谁在接力"，所以光看板数会把昨日的老二当成接力者；
    首封时间与封单额才区分"资金主动抢"和"被动跟"。
    """
    height = max(0.0, min(1.0, boards / 6.0)) * 40.0
    t = parse_hhmm(first_seal)
    if t is None:
        seal_part = 0.0
    elif t == "09:25":
        seal_part = 30.0
    elif t <= "09:45":
        seal_part = 26.0
    elif t <= "10:30":
        seal_part = 20.0
    elif t <= "11:30":
        seal_part = 14.0
    else:
        seal_part = 8.0
    order_part = 0.0 if seal_yi is None else max(0.0, min(1.0, seal_yi / 3.0)) * 20.0
    fresh_part = 10.0 if is_fresh else 0.0
    if change_pct is not None and change_pct <= -5.0:
        fresh_part *= 0.5
    return max(0, min(100, round(height + seal_part + order_part + fresh_part)))


# ---------------------------------------------------------------- 指数情绪 / 明日预判

# 指数三兄弟平均涨跌幅 → 指数情绪档位（原工具 _idx_sentiment 的历史口径：
# >1 强势 / ≥-1 震荡 / ≥-2 弱势 / <-2 冰点，正负两侧的开闭区间并不对称）。
INDEX_STATE_TIERS: tuple[tuple[float, str, bool], ...] = (
    (1.0, "强势", True),
    (-1.0, "震荡", False),
    (-2.0, "弱势", False),
)
INDEX_STATE_BOTTOM = "冰点"


def index_state(avg_pct: float | None) -> str | None:
    """三指数平均涨跌幅 → 指数情绪：>1 强势 / ≥-1 震荡 / ≥-2 弱势 / 更低冰点。"""
    if avg_pct is None:
        return None
    for threshold, label, strict in INDEX_STATE_TIERS:
        if avg_pct > threshold or (not strict and avg_pct == threshold):
            return label
    return INDEX_STATE_BOTTOM


def forecast_signals(
    *,
    limit_up: int,
    limit_down: int,
    seal_rate: float | None,
    prev_limit_up: int | None,
    prev_limit_down: int | None,
    prev_seal_rate: float | None,
) -> dict[str, Any]:
    """明日预判的三个方向信号：涨停抬升 / 跌停回落 / 封板率抬升。

    任一前置缺失即视为该信号未知（不猜），与"不虚构数据"的原则一致。
    """
    up = None if prev_limit_up is None else limit_up > prev_limit_up
    down = None if prev_limit_down is None else limit_down < prev_limit_down
    seal = (
        None
        if not seal_rate or not prev_seal_rate
        else seal_rate > prev_seal_rate
    )
    known = [b for b in (up, down, seal) if b is not None]
    return {
        "limit_up_up": up,
        "limit_down_down": down,
        "seal_up": seal,
        "score": sum(1 for b in known if b),
        "known": len(known),
    }


FORECAST_BY_STAGE: dict[str, tuple[int, str, str]] = {
    # stage: (需要多少个正向信号, 满足时的预判, 不满足时的预判)
    "高潮": (1, "高潮", "分歧"),
    "冰点": (2, "高潮", "修复"),
    "退潮": (1, "修复", "冰点"),
    "分歧": (2, "修复", "分歧"),
}


def forecast_stage(stage: str | None, signals: dict[str, Any]) -> str | None:
    """按情绪阶段 + 方向信号给出"明日预判"阶段（原工具 §明日预判 的判定表）。"""
    rule = FORECAST_BY_STAGE.get(stage or "")
    if rule is None or not signals.get("known"):
        return None
    need, hit_label, miss_label = rule
    return hit_label if int(signals.get("score") or 0) >= need else miss_label


# ---------------------------------------------------------------- 竞价擒龙（ql）

# 原工具 /jingjia?formula=ql（v3.8.11 反编译 + 界面实测核对）：
#   池子 = 昨日涨停（选股宝，剔 ST）；
#   硬条件 = 竞价涨幅>5% ∩ 换手>0.8% ∩ 自由流通市值 20~150 亿 ∩ 股价 3~25 ∩ 剔科创(688/689)/ST；
#   排序 = 候选内「竞价涨幅前10 ∩ 竞价量比前10」交集（原版 jj_lb = 竞价量×48÷5日总量）。
# 🚨 纠正两次误判：①换手 0.8% 是硬条件，但用的是**昨日日线换手率**（作者 11-30 命中的
#   云鼎 1.87%、浙大 1.05%、法本 1.35% 都过线；其展示的 0.45% 是"竞价换手"，两者不是一回事）；
#   ②把"竞价换手"当门槛会误杀，故 open_turnover 仅作展示，闸门走 turnover_prev。
QINLONG_GAP_MIN = 5.0
QINLONG_TURNOVER_MIN = 0.8  # 昨日日线换手率下限（原版硬条件）
QINLONG_OPEN_TURNOVER_MIN = 0.0  # 竞价换手：仅展示，不设门槛
QINLONG_OPEN_TURNOVER_HINT = 0.8
QINLONG_CIRC_MIN_YI = 20.0
QINLONG_CIRC_MAX_YI = 150.0
QINLONG_PRICE_MIN = 3.0
QINLONG_PRICE_MAX = 25.0
QINLONG_TOP_N = 10
QINLONG_KEY_PRIMARY = "gap_pct"
QINLONG_KEY_SECONDARY = "vol_ratio48"  # 竞价量比 = 竞价量×48÷5日均量，对齐原版 jj_lb
# 科创板与北交所不参与主板竞价接力（涨跌幅 20%/30% 与主板不同源）
QINLONG_SKIP_PREFIX = ("688", "689", "4", "8", "92")


def qinlong_gate(
    *,
    gap_pct: float | None,
    open_turnover_pct: float | None,
    turnover_prev_pct: float | None = None,
    circ_yi: float | None,
    price: float | None,
    symbol: str,
    name: str | None = None,
) -> list[str]:
    """竞价擒龙硬条件：返回未通过的原因列表（空列表 = 通过）。"""
    reasons: list[str] = []
    if symbol.startswith(QINLONG_SKIP_PREFIX):
        reasons.append("科创/北交")
    if name and is_st(name):
        reasons.append("ST")
    if gap_pct is None or gap_pct < QINLONG_GAP_MIN:
        reasons.append(f"竞价涨幅<{QINLONG_GAP_MIN:g}%")
    if (
        QINLONG_TURNOVER_MIN > 0
        and turnover_prev_pct is not None
        and turnover_prev_pct < QINLONG_TURNOVER_MIN
    ):
        reasons.append(f"昨日换手<{QINLONG_TURNOVER_MIN:g}%")
    if QINLONG_OPEN_TURNOVER_MIN > 0 and (
        open_turnover_pct is None or open_turnover_pct < QINLONG_OPEN_TURNOVER_MIN
    ):
        reasons.append(f"开盘换手<{QINLONG_OPEN_TURNOVER_MIN:g}%")
    if circ_yi is None or not (QINLONG_CIRC_MIN_YI <= circ_yi <= QINLONG_CIRC_MAX_YI):
        reasons.append(f"流通不在 {QINLONG_CIRC_MIN_YI:g}~{QINLONG_CIRC_MAX_YI:g} 亿")
    if price is None or not (QINLONG_PRICE_MIN <= price <= QINLONG_PRICE_MAX):
        reasons.append(f"股价不在 {QINLONG_PRICE_MIN:g}~{QINLONG_PRICE_MAX:g}")
    return reasons


def top_n_codes(rows: list[dict[str, Any]], key: str, n: int = QINLONG_TOP_N) -> set[str]:
    """按 key 降序取前 n 只的代码集合；缺 key 的行不参与（不拿 0 顶替）。"""
    usable = [r for r in rows if isinstance(r.get(key), (int, float))]
    usable.sort(key=lambda r: float(r[key]), reverse=True)
    return {str(r["symbol"]) for r in usable[:n]}


def qinlong_intersect(
    rows: list[dict[str, Any]],
    *,
    primary: str = QINLONG_KEY_PRIMARY,
    secondary: str = QINLONG_KEY_SECONDARY,
    n: int = QINLONG_TOP_N,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """双前十交集：返回 (交集行按第一档降序, 第一档代码, 第二档代码)。

    两档都缺数据的行不会进任何一档，因此也不会出现在交集里 —— 宁可少选不猜。
    """
    first = top_n_codes(rows, primary, n)
    second = top_n_codes(rows, secondary, n)
    picked = [r for r in rows if str(r["symbol"]) in (first & second)]
    picked.sort(key=lambda r: float(r.get(primary) or 0.0), reverse=True)
    return picked, sorted(first), sorted(second)
