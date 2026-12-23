"""龙头战法 — API（挂在 backend 扩展上，路径前缀 /api/custom/longtou）。

所有读端点共用同一份 30 秒快照，页面可以并行拉取而只付出一次读盘成本。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.custom.longtou import external
from app.custom.longtou.service import LongtouService

router = APIRouter(prefix="/api/custom/longtou", tags=["custom-longtou"])


def _service(request: Request) -> LongtouService:
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="数据仓库尚未就绪")
    svc = getattr(request.app.state, "_longtou_service", None)
    if svc is None or svc.repo is not repo:
        svc = LongtouService(repo)
        request.app.state._longtou_service = svc
    return svc


def _as_of(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"as_of 不是合法日期: {value}") from exc


def _snapshot(request: Request, value: str | None) -> dict:
    svc = _service(request)
    try:
        return svc.snapshot(_as_of(value), app_state=request.app.state)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/dates")
def dates(request: Request, limit: int = Query(120, ge=1, le=500)) -> dict:
    """可选交易日（由近到远）。"""
    svc = _service(request)
    return {"items": [d.isoformat() for d in svc.partition_dates(limit=limit)]}


@router.get("/overview")
def overview(request: Request, as_of: str | None = Query(None)) -> dict:
    """情绪周期：市场宽度、六维情绪、阶段/节点、模式与仓位建议。"""
    snap = _snapshot(request, as_of)
    return {
        "as_of": snap["as_of"],
        "prev_trade_date": snap["prev_trade_date"],
        "plate_source": snap.get("plate_source"),
        "plate_note": snap.get("plate_note"),
        "quality": snap["quality"],
        "market": snap["market"],
        "emotion": snap["emotion"],
        "node": snap["node"],
        "mode": snap["mode"],
        "position": snap["position"],
        "core": snap["core"],
        "plates": snap["plates"],
    }


@router.get("/ladder")
def ladder(request: Request, as_of: str | None = Query(None)) -> dict:
    """连板梯队 + 断板清单。"""
    snap = _snapshot(request, as_of)
    return {
        "as_of": snap["as_of"],
        "tiers": snap["tiers"],
        "ladder_gap": snap["ladder_gap"],
        "broken_stocks": snap["broken_stocks"],
        "plates": snap["plates"],
        "market": snap["market"],
        "quality": snap["quality"],
    }


@router.get("/first-to-second")
def first_to_second(request: Request, as_of: str | None = Query(None)) -> dict:
    """一进二打分（只在首板里选）。"""
    snap = _snapshot(request, as_of)
    return {"as_of": snap["as_of"], "quality": snap["quality"], **snap["first_to_second"]}


@router.get("/summary")
def summary(
    request: Request,
    as_of: str | None = Query(None),
    top: int = Query(20, ge=5, le=100),
) -> dict:
    """总结池：当日龙虎榜净买入前 N 的票 + 竞价/开盘拉升统计（复盘找因子用）。"""
    svc = _service(request)
    try:
        return svc.summary(_as_of(as_of), top=top)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/sector-watch")
def sector_watch(
    request: Request,
    as_of: str | None = Query(None),
    days: int = Query(5, ge=2, le=10),
    lookback: int = Query(20, ge=10, le=40),
    top: int = Query(6, ge=3, le=12),
) -> dict:
    """板块异动监控：近 N 日「有资金记忆的老龙」被盘中先手（低开拉板/午后拉板/炸板回封）的板块。"""
    svc = _service(request)
    try:
        return svc.sector_watch(_as_of(as_of), days=days, lookback=lookback, top=top)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/rotation")
def rotation(
    request: Request,
    as_of: str | None = Query(None),
    days: int = Query(10, ge=5, le=20),
    top: int = Query(8, ge=3, le=12),
) -> dict:
    """板块轮动（日级）：近 N 日各行业涨停家数，替代本机分钟数据不全的盘中轮动图。"""
    svc = _service(request)
    try:
        return svc.rotation(_as_of(as_of), days=days, top=top)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/rotation/leaders")
def rotation_leaders(
    request: Request,
    plate: str = Query(..., min_length=1, max_length=40),
    as_of: str | None = Query(None),
    days: int = Query(10, ge=3, le=20),
    top: int = Query(5, ge=1, le=8),
) -> dict:
    """某板块近 N 日每天的龙 1~N（涨停池口径，行业名或同花顺概念名皆可）。"""
    svc = _service(request)
    return svc.rotation_leaders(plate, _as_of(as_of), days=days, top=top)


@router.get("/relay")
def relay(request: Request, as_of: str | None = Query(None)) -> dict:
    """断板接力：高位断板股 + 同板块/全场接力候选。"""
    snap = _snapshot(request, as_of)
    items = snap["relay"]
    return {
        "as_of": snap["as_of"],
        "quality": snap["quality"],
        "emotion_score": snap["emotion"]["score"],
        "market": snap["market"],
        "items": items,
        "tomorrow": snap.get("relay_tomorrow") or [],
        "base_rate": (snap.get("relay_meta") or {}).get("base_rate"),
        "verify": (snap.get("relay_meta") or {}).get("verify"),
        "counts": {
            "broken_high": len(items),
            "sector": sum(1 for i in items if i["verdict"]["kind"] == "sector"),
            "space": sum(1 for i in items if i["verdict"]["kind"] == "space"),
            "ebb": sum(1 for i in items if i["verdict"]["kind"] == "ebb"),
        },
    }


@router.get("/plan")
def plan(request: Request, as_of: str | None = Query(None)) -> dict:
    """思考台：主线抱团 + 位置 × 竞价形态的次日剧本。"""
    svc = _service(request)
    try:
        return svc.plan(_as_of(as_of))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e



@router.get("/plan/review")
def plan_review(
    request: Request, days: int = Query(20, ge=1, le=120)
) -> dict[str, Any]:
    """决断回看：历次 9:25 存档 vs 当日实际结果。"""
    svc = _service(request)
    return svc.plan_review(days)


@router.get("/dome/bkjj-stocks")
def dome_bkjj_stocks(
    request: Request,
    plate_code: str = Query(..., min_length=1),
    as_of: str | None = Query(None),
) -> dict:
    """板块竞价的成分股（上游名单 + 本地涨幅/板数）。"""
    svc = _service(request)
    try:
        return svc.bkjj_stocks(plate_code, _as_of(as_of))
    except ValueError as e:
        raise HTTPException(status_code=400 if "plate_code" in str(e) else 404, detail=str(e)) from e


@router.get("/premium")
def premium(request: Request, as_of: str | None = Query(None)) -> dict:
    """涨停溢价：昨日涨停股今日表现（按昨日板高分层）+ 近 40 日溢价曲线。"""
    snap = _snapshot(request, as_of)
    return {
        "as_of": snap["as_of"],
        "quality": snap["quality"],
        "market": snap["market"],
        **snap["premium"],
    }


@router.get("/cycle")
def cycle(
    request: Request,
    as_of: str | None = Query(None),
    days: int = Query(30, ge=10, le=120),
) -> dict:
    """情绪周期矩阵：最近 N 个交易日的阶段/节点/家数 + 板高天梯 + 次日接力者。"""
    svc = _service(request)
    try:
        return svc.cycle(_as_of(as_of), days=days, app_state=request.app.state)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/qinlong")
def qinlong(
    request: Request,
    as_of: str | None = Query(None),
    fallback: bool = Query(True, description="指定日无竞价采样时，回退到之前最近有采样的一天"),
) -> dict:
    """竞价擒龙：昨日涨停池 × 竞价硬条件 → 竞价涨幅前 10 ∩ 竞价额占昨额前 10。"""
    svc = _service(request)
    try:
        return svc.qinlong(_as_of(as_of), fallback=fallback)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/qinlong/record")
def qinlong_record(
    request: Request,
    as_of: str | None = Query(None),
    days: int = Query(40, ge=5, le=120, description="重放多少个有竞价采样的交易日"),
) -> dict[str, Any]:
    """竞价擒龙历史战绩：逐日重放 9:25 的名单，再看次日开盘/收盘的收益。"""
    svc = _service(request)
    try:
        return svc.qinlong_record(_as_of(as_of), days=days)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/qinlong/hold")
def qinlong_hold(
    request: Request,
    as_of: str | None = Query(None),
    days: int = Query(40, ge=5, le=120, description="重放多少个有竞价采样的交易日"),
) -> dict[str, Any]:
    """竞价擒龙 · 打板持有口径：10:00 前封板才持有，之后每天 9:35 前封板继续持有，最多 5 个交易日。"""
    svc = _service(request)
    try:
        return svc.hold_record(_as_of(as_of), days=days)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/auction")
def auction(
    request: Request,
    as_of: str | None = Query(None),
    fallback: bool = Query(True, description="指定日无竞价采样时，回退到之前最近有采样的一天"),
) -> dict:
    """竞价选股：全池 + 抢筹(qc) + 青夜(qy)。"""
    svc = _service(request)
    try:
        return svc.auction_board(_as_of(as_of), fallback=fallback)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/auction/curve")
def auction_curve(
    request: Request,
    symbol: str = Query(..., min_length=1, description="6 位代码或 symbol，如 600814.SH"),
    as_of: str | None = Query(None),
    fallback: bool = Query(True, description="指定日无竞价采样时，回退到之前最近有采样的一天"),
) -> dict:
    """单只个股的当日竞价分时（09:15–09:25 逐点撮合价 / 匹配量 / 未匹配量）。"""
    svc = _service(request)
    try:
        return svc.auction_curve(symbol, _as_of(as_of), fallback=fallback)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/auction/flow")
def auction_flow(
    request: Request,
    as_of: str | None = Query(None),
    fallback: bool = Query(True, description="指定日无竞价采样时，回退到之前最近有采样的一天"),
    min_buy_wan: float = Query(0.0, ge=0.0, description="只保留最后一分钟买一 ≥ 该值（万元）"),
    limit: int = Query(60, ge=1, le=300),
) -> dict:
    """竞价分钟资金：09:15→09:25 每分钟的买一/卖一挂单资金（对齐原工具「竞价分钟资金」）。"""
    svc = _service(request)
    try:
        return svc.auction_flow(
            _as_of(as_of),
            fallback=fallback,
            min_buy_wan=min_buy_wan,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/dome")
def dome(
    request: Request,
    as_of: str | None = Query(None),
) -> dict:
    """尾盘抢筹 + 板块竞价（与作者同源 gp.domekj.top，只有当日一份数据）。"""
    svc = _service(request)
    return svc.dome_board(_as_of(as_of))


@router.get("/open-external")
def open_external(
    symbol: str = Query(..., min_length=1, description="6 位代码或 symbol，如 600814.SH"),
) -> dict:
    """把代码送到本机行情终端（同花顺/通达信/大智慧/东方财富）。

    不注入进程、不读对方内存：找到窗口 → 置前台 → 逐位发数字键 + 回车。
    未安装/未运行终端时返回 ok=false + 提示，由前端展示。
    """
    return external.open_symbol(symbol)
