"""时间轴纯函数三件套：规范化、校验、是否存在已验证时间轴。

只做时间轴本身的事，不含平台专属预处理（如 B 站 CC 字幕的调用侧清洗），
canonical 输出为 TranscriptSegment（frozen dataclass）。

设计原则：
- normalize_timeline 是鸭子类型摄入，宽容输入；
- validate_timeline 是严格 canonical 校验，只接受 TranscriptSegment；
- 任一段无效则整体返回 []，绝不部分保留、绝不补造时间。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from typing import Any

from ..contracts import TranscriptSegment

logger = logging.getLogger(__name__)

_MISSING = object()


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------


def _segment_value(segment: object, field: str) -> object:
    """从鸭子类型段对象中提取字段值。

    支持 Mapping（dict 等）和任意带属性的对象（含 slots dataclass）。
    字段不存在时返回 _MISSING 哨兵。
    """
    if isinstance(segment, Mapping):
        return segment.get(field, _MISSING)
    return getattr(segment, field, _MISSING)


def _finite_number(value: object) -> float | None:
    """将值转为有限浮点数；bool / 非数值 / 无穷 / NaN 返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _is_native_finite_number(value: object) -> bool:
    """判断值是否为原生 int/float（排除 bool）且有限。"""
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


# ---------------------------------------------------------------------------
# 公开接口
# ---------------------------------------------------------------------------


def normalize_timeline(raw: object) -> list[TranscriptSegment]:
    """将外部时间轴摄入规范为 P3 TranscriptSegment 列表。

    鸭子类型摄入 list[dict] / list[object] / list[TranscriptSegment]。
    逐段校验：start >= 0、end > start、段间不逆序不重叠、text 非空。
    **任一段无效整体返回 []**，绝不部分保留、绝不补造时间。

    Args:
        raw: 原始时间轴，预期为 list，元素含 start/end/text 字段。

    Returns:
        规范化后的 TranscriptSegment 列表；输入非 list 或任一段无效时返回 []。
    """
    if not isinstance(raw, list):
        return []

    normalized: list[TranscriptSegment] = []
    previous_end: float | None = None
    for index, segment in enumerate(raw):
        start = _finite_number(_segment_value(segment, "start"))
        end = _finite_number(_segment_value(segment, "end"))
        text = _segment_value(segment, "text")

        if (
            start is None
            or end is None
            or start < 0
            or end <= start
            or (previous_end is not None and start < previous_end)
            or not isinstance(text, str)
            or not text.strip()
        ):
            logger.warning("时间轴段 %d 无效，整体丢弃", index)
            return []

        normalized.append(
            TranscriptSegment(start=start, end=end, text=text.strip())
        )
        previous_end = end

    return normalized


def validate_timeline(segments: object) -> bool:
    """校验可发布的 canonical TranscriptSegment 时间轴。

    严格校验：每个元素必须是 TranscriptSegment 实例，且满足
    start >= 0、end > start、段间不逆序不重叠、text 非空。
    空列表表示合法无时间轴，返回 True。

    Args:
        segments: 待校验的时间轴。

    Returns:
        空列表或全部段合法且为 TranscriptSegment 时返回 True，否则 False。
    """
    if not isinstance(segments, list):
        return False

    previous_end: float | None = None
    for segment in segments:
        if not isinstance(segment, TranscriptSegment):
            return False

        start = segment.start
        end = segment.end
        text = segment.text

        if (
            not _is_native_finite_number(start)
            or not _is_native_finite_number(end)
            or start < 0
            or end <= start
            or (previous_end is not None and start < previous_end)
            or not isinstance(text, str)
            or not text.strip()
        ):
            return False
        previous_end = end

    return True


def has_verified_timeline(segments: object) -> bool:
    """判断是否存在至少一个可发布的 canonical 时间轴段。

    空列表 = 合法无时间轴，返回 False。

    Args:
        segments: 待判断的时间轴。

    Returns:
        列表非空且 validate_timeline 通过时返回 True，否则 False。
    """
    return (
        isinstance(segments, list)
        and bool(segments)
        and validate_timeline(segments)
    )
