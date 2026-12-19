"""艾宾浩斯懒计算：召回时按保持率衰减，命中时强化。"""

from __future__ import annotations

import math

DAY_SECONDS = 86400.0
INITIAL_STABILITY = 3.0
REINFORCE_FACTOR = 1.25
REINFORCE_OFFSET = 1.0


def retention(stability: float, last_reinforce: float, now: float) -> float:
    """``R(f) = exp(-max(0, now - last_reinforce) / (86400 * S))``。"""

    if not math.isfinite(stability) or stability <= 0:
        raise ValueError(f"记忆强度必须为正数: {stability!r}")
    if not math.isfinite(last_reinforce) or not math.isfinite(now):
        raise ValueError("时间戳必须是有限数值")
    elapsed = max(0.0, float(now) - float(last_reinforce))
    return math.exp(-elapsed / (DAY_SECONDS * float(stability)))


def reinforce(stability: float) -> float:
    """``S_new = S * 1.25 + 1.0``。"""

    if not math.isfinite(stability) or stability <= 0:
        raise ValueError(f"记忆强度必须为正数: {stability!r}")
    return float(stability) * REINFORCE_FACTOR + REINFORCE_OFFSET


def decayed_weight(stability: float, last_reinforce: float, now: float) -> float:
    """召回排序使用的“当前权重”：保持率 × 强度归一化因子。

    文档的主公式在 ``recall.combined_weight`` 中实现；这里提供单条记忆的
    强度视角权重（无 context 的按人查询排序使用）。
    """

    return retention(stability, last_reinforce, now) * math.log1p(float(stability))


def combined_weight(
    semantic: float,
    bm25: float,
    edge_or_recent: float,
    retention_value: float,
) -> float:
    """``W(f) = (0.55*sem + 0.25*bm25 + 0.20*edge_or_recent) * (0.4 + 0.6*R)``。"""

    base = 0.55 * float(semantic) + 0.25 * float(bm25) + 0.20 * float(edge_or_recent)
    return base * (0.4 + 0.6 * float(retention_value))


__all__ = [
    "DAY_SECONDS",
    "INITIAL_STABILITY",
    "REINFORCE_FACTOR",
    "REINFORCE_OFFSET",
    "combined_weight",
    "decayed_weight",
    "reinforce",
    "retention",
]
