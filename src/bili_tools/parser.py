"""BV 号 / URL 解析：从输入字符串中提取 B 站视频 BV 号。

支持以下输入：
- 纯 BV 号：``BV1xx411c7mD``
- 完整视频 URL：``https://www.bilibili.com/video/BV1xx411c7mD``
- 带参数 URL：``https://www.bilibili.com/video/BV1xx411c7mD?p=2&t=30``
- b23 短链：``https://b23.tv/xxx``（只判定不解析，调用方需让用户点开短链
  复制完整 URL 或 BV 号）

行为对齐参考实现（find_sparks_v2 toolkit/transcript/parser.py）。
"""

from __future__ import annotations

import re

# BV 号正则：BV + 10 位字母数字
_BV_PATTERN = re.compile(r"(BV[0-9A-Za-z]{10})")

# b23 短链正则
_B23_PATTERN = re.compile(r"b23\.tv/", re.IGNORECASE)


def parse_video_id(raw: str) -> str | None:
    """从输入字符串中提取 BV 号。

    Args:
        raw: 原始输入字符串（BV 号、视频 URL 或 b23 短链）。

    Returns:
        提取到的 BV 号；无法识别时返回 None。
    """
    if not raw:
        return None
    s = raw.strip()
    match = _BV_PATTERN.search(s)
    if match:
        return match.group(1)
    return None


def is_b23_link(raw: str) -> bool:
    """判断输入是否为 b23.tv 短链。"""
    if not raw:
        return False
    return bool(_B23_PATTERN.search(raw.strip()))
