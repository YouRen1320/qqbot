"""共享 omni 视觉模型 401 熔断器。

vision.py 和 video_parse.py 各自维护独立熔断状态会导致重复浪费请求，
统一到此处共享计数。
"""

import time

from nonebot.log import logger

_fail_count = 0
_threshold = 3
_open_until = 0.0
_cooldown = 1800.0  # 30 分钟


def is_open() -> bool:
    """熔断器是否处于开启状态（应跳过 omni 走 fallback）。"""
    return time.time() < _open_until


def remaining_sec() -> float:
    """熔断器剩余冷却时间（秒），未开启返回 0。"""
    r = _open_until - time.time()
    return max(0.0, r)


def record_fail() -> None:
    """记录一次 omni 认证失败，达到阈值后开启熔断。"""
    global _fail_count, _open_until
    _fail_count += 1
    if _fail_count >= _threshold:
        _open_until = time.time() + _cooldown
        logger.warning(f"omni 熔断器开启: 连续 {_fail_count} 次 401, 冷却 {_cooldown:.0f}s")


def reset() -> None:
    """omni 成功返回后重置计数；同时解除熔断（供恢复与测试）。"""
    global _fail_count, _open_until
    _fail_count = 0
    _open_until = 0.0
