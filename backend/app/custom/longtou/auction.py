"""竞价选股 — 抢筹(qc) / 青夜(qy) 的纯规则。

原工具 `/jingjia?formula=qc|qy` 的判据写在后端闭源包里，这里按它公开的说明与
界面列复算一份近似实现（口径见 `ui_js/all.js` 与工具内注释）：

* 抢筹 qc：① 9:25 竞价涨幅 > 9:20 竞价涨幅（末段跳升）② 竞价额 ÷ 昨成交额 > 5%
  ③ 竞价额 ÷ 流通市值 > 0.5% ④ 昨日涨停 ⑤ 主板非 ST。
* 青夜 qy：昨日涨停池里按「一字(兔) → 同题材同阶位换手(龟) → 连板 → 弱转强 →
  半路」给信号，再给角色/操作/仓位/触发价/证伪。原版 30 列里无法复算的列
  （主力净额等）这里不给，页面明确标注"未覆盖"，不拿 0 冒充。

所有函数只吃标量、只回标量/列表，不碰 IO，便于单测。
"""

from __future__ import annotations

from typing import Any

# —— 抢筹 qc ——
QC_JUMP_MIN_PCT = 0.0  # 末段抬升：9:25 涨幅必须高于 9:20（>0）
QC_AMT_RATIO_MIN = 5.0  # 竞价额 ÷ 昨成交额 %
QC_AMT_CIRC_MIN = 0.5  # 竞价额 ÷ 流通市值 %
QC_PRICE_MIN = 3.0
QC_PRICE_MAX = 300.0
QC_SKIP_PREFIX = ("688", "689", "4", "8", "92")

# —— 青夜 qy ——
QY_YIZI_SEAL_MIN_YI = 1.0  # 一字板封单（竞价未匹配买入额）下限
QY_GEGAO_MIN_PCT = 3.0  # 弱转强：竞价高开幅度下限
QY_MIN_BOARDS = 2  # 接力板数区间
QY_MAX_BOARDS = 10
QY_PRICE_MIN = 3.0
QY_PRICE_MAX = 300.0
QY_PAR_TURNOVER_PCT = 0.5  # 龟：同阶位里换手最高者的参考下限（竞价换手能到 0.5% 已算有量）
QY_GAP_CAP_PCT = 7.0  # 高开超过这个幅度：不是弱转强也不是半路，是兑现

SIGNAL_LABEL = {
    5: "兔",
    6: "龟",
    4: "弱转强",
    3: "连板",
    2: "半路",
}
SIGNAL_NOTE = {
    5: "9:25 一字大单封死（今开=涨停价 且 竞价封单≥1 亿）",
    6: "同题材同阶位里竞价换手最高（非一字）",
    3: "连板接力，竞价没有明显跳升",
    4: "竞价高开≥3%，弱转强",
    2: "竞价小幅高开，半路观察",
}

ACTION_BY_SIGNAL = {
    5: ("排板/隔夜单", "30-50%"),
    6: ("打板/半路", "30%"),
    4: ("打板/半路", "20-30%"),
    3: ("半路", "20-30%"),
    2: ("谨慎补涨", "10-20%"),
}


def is_skip_board(symbol: str) -> bool:
    """科创(688/689)/北交(4/8/92) 不参与竞价接力。"""
    return str(symbol).startswith(QC_SKIP_PREFIX)


def is_main_board(symbol: str) -> bool:
    return not is_skip_board(symbol)


def qc_gate(
    *,
    jump_pct: float | None,
    amt_ratio_pct: float | None,
    amt_circ_pct: float | None,
    prev_limit_up: bool,
    symbol: str,
    name: str | None = None,
    price: float | None = None,
    is_st: bool | None = None,
) -> list[str]:
    """抢筹硬条件，返回未通过原因（空 = 通过）。缺字段视为未通过，不用 0 顶替。"""
    reasons: list[str] = []
    if not prev_limit_up:
        reasons.append("昨日未涨停")
    if is_st is None:
        from app.custom.longtou.rules import is_st as _is_st

        is_st = _is_st(name or "")
    if is_st:
        reasons.append("ST")
    if is_skip_board(symbol):
        reasons.append("科创/北交")
    if jump_pct is None:
        reasons.append("缺 9:20 竞价价")
    elif jump_pct <= QC_JUMP_MIN_PCT:
        reasons.append("竞价末段未抬升")
    if amt_ratio_pct is None:
        reasons.append("缺竞价额或昨成交额")
    elif amt_ratio_pct < QC_AMT_RATIO_MIN:
        reasons.append(f"竞价额÷昨额<{QC_AMT_RATIO_MIN:g}%")
    if amt_circ_pct is None:
        reasons.append("缺竞价额或流通市值")
    elif amt_circ_pct < QC_AMT_CIRC_MIN:
        reasons.append(f"竞价额÷流通<{QC_AMT_CIRC_MIN:g}%")
    if price is None:
        reasons.append("缺竞价价")
    elif not (QC_PRICE_MIN <= price <= QC_PRICE_MAX):
        reasons.append(f"股价不在 {QC_PRICE_MIN:g}~{QC_PRICE_MAX:g}")
    return reasons


def strength_label(*, seal_yi: float | None, gap_pct: float | None) -> str:
    """强度：封单 ≥2 亿或高开 ≥7% 记强；<0.3 亿且高开 <2% 记弱。"""
    seal = seal_yi if seal_yi is not None else 0.0
    gap = gap_pct if gap_pct is not None else 0.0
    if seal >= 2.0 or gap >= 7.0:
        return "强"
    if seal < 0.3 and gap < 2.0:
        return "弱"
    return "中"


def qy_judge(
    *,
    boards: int,
    gap_pct: float | None,
    is_yizi: bool,
    seal_yi: float | None,
    open_turnover_pct: float | None,
    is_peer_top_turnover: bool,
    price: float | None,
    limit_price: float | None,
    symbol: str,
    name: str | None = None,
    is_st: bool | None = None,
) -> dict[str, Any]:
    """青夜信号 + 操作建议。返回 {signal,label,note,strength,role,action,position,trigger,invalid,reasons}。"""
    reasons: list[str] = []
    if is_st is None:
        from app.custom.longtou.rules import is_st as _is_st

        is_st = _is_st(name or "")
    if is_st:
        reasons.append("ST 不参与")
    if is_skip_board(symbol):
        reasons.append("科创/北交 不参与")
    if price is not None and not (QY_PRICE_MIN <= price <= QY_PRICE_MAX):
        reasons.append(f"股价不在 {QY_PRICE_MIN:g}~{QY_PRICE_MAX:g}")

    signal: int | None = None
    if not reasons:
        if is_yizi and seal_yi is not None and seal_yi >= QY_YIZI_SEAL_MIN_YI:
            signal = 5
        elif (
            not is_yizi
            and boards >= QY_MIN_BOARDS
            and is_peer_top_turnover
            and (open_turnover_pct or 0.0) >= QY_PAR_TURNOVER_PCT
        ):
            signal = 6
        elif boards >= QY_MIN_BOARDS:
            signal = 3
        elif gap_pct is not None and QY_GEGAO_MIN_PCT <= gap_pct < QY_GAP_CAP_PCT:
            signal = 4
        elif gap_pct is not None and 0 < gap_pct < QY_GEGAO_MIN_PCT:
            signal = 2
        # 高开 ≥ QY_GAP_CAP_PCT：竞价就把当日空间吃掉了，原工具同样不追

    strength = strength_label(seal_yi=seal_yi, gap_pct=gap_pct)
    if signal is None:
        action, position = "回避", "0"
    else:
        action, position = ACTION_BY_SIGNAL[signal]

    roles = []
    if boards >= 2:
        roles.append(f"{boards} 板")
    if is_yizi:
        roles.append("一字")
    if signal == 5:
        roles.append("题材龙头")
    elif signal == 6:
        roles.append("同阶位换手")
    elif signal in (3, 4):
        roles.append("接力")
    elif signal == 2:
        roles.append("补涨")

    trigger = None
    if limit_price is not None:
        trigger = f"涨停价 {limit_price:.2f}"
    if signal == 5:
        invalid = "开板或竞价封单缩到 3000 万以下"
    elif signal in (6, 4):
        invalid = "跌破竞价价或 9:50 未拉升"
    elif signal == 3:
        invalid = "板数断档（同题材无更高板）"
    elif signal == 2:
        invalid = "9:50 仍在均线下方"
    else:
        invalid = "竞价高开过度或数据不足，不参与"

    return {
        "signal": signal,
        "label": SIGNAL_LABEL.get(signal) if signal else None,
        "note": SIGNAL_NOTE.get(signal) if signal else None,
        "strength": strength,
        "role": " · ".join(roles) if roles else "—",
        "action": action,
        "position": position,
        "trigger": trigger or "—",
        "invalid": invalid,
        "reasons": reasons,
    }
