"""龙头战法 — 后端扩展入口。

把「龙头复盘工具」里的情绪周期、连板梯队、一进二打分、断板接力搬到本项目，
以 L2 扩展方式注册（不修改核心源码），API 前缀 /api/custom/longtou。

规则实现在 rules.py（纯函数，可单测），数据装配在 service.py，
端点定义在 routes.py。
"""

from __future__ import annotations

from app.custom.longtou.routes import router
from app.extensions import BACKEND_EXTENSION_API_VERSION, BackendExtensionRegistrar

EXTENSION_ID = "official.longtou"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION


def setup(registrar: BackendExtensionRegistrar) -> None:
    registrar.include_router(router)
