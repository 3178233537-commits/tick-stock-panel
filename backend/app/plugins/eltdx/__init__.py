"""通达信(eltdx)数据源插件。

``eltdx`` 走通达信 7709 行情协议与 7615 F10 协议, 由 Rust 扩展实现, 免费主站
无需任何 Key。本插件只声明面板当前真正用得上的两项能力:

    minute  : 1 分钟 K 线(单标的约 24,000 根 ≈ 100 个交易日; 5 分钟约 2 年)
    depth5  : 买卖五档盘口(批量快照)

其余数据集(日 K / 实时全市场快照 / 财务)仍由 fuyao / TickFlow 提供; 未声明的
数据集由 loader 自动回退到已配置的数据源。
"""

from __future__ import annotations

__all__ = []
