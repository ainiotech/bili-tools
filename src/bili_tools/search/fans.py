"""UP 主粉丝数批量补齐（搜索阶段带回，fail-open）。

搜索结果的粉丝数来自 B 站公开接口（免费）：同作者在池内已有的粉丝数直接复用、
不发请求；缺失的作者按并发上限批量取，带总时限预算与可选每作者超时，单个作者
失败不影响其余作者。整步失败只记 warning，不阻断搜索——产物里 fans_count 保持
``None``，调用方须如实说明「粉丝数未补齐」。
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any, Sequence

from .models import VideoMeta

logger = logging.getLogger(__name__)

# 单个并发槽位内两次请求之间的间隔（秒），限制单槽位请求频率防风控
_PER_SLOT_INTERVAL_SECONDS = 0.2


async def _fetch_fans(adapter: Any, author_id: str) -> int | None:
    """取单个作者的粉丝数；优先轻接口 ``get_fans_count``，缺失时回退详情接口。"""
    get_fans_count = getattr(adapter, "get_fans_count", None)
    if callable(get_fans_count):
        return await get_fans_count(author_id)
    info = await adapter.get_author_info(author_id)
    fans = getattr(info, "fans", None)
    return int(fans) if fans is not None else None


async def enrich_fans(
    videos: Sequence[VideoMeta],
    adapter: Any,
    *,
    concurrency: int = 5,
    budget_seconds: float = 30.0,
    per_author_timeout: float | None = None,
) -> dict[str, int]:
    """批量补齐粉丝数，返回 ``author_id -> fans_count``（缺的键=没取到）。

    Args:
        videos: 视频列表（VideoMeta 为 frozen dataclass，不会被修改）。
        adapter: 平台适配器，需提供 ``get_fans_count`` 或 ``get_author_info``。
        concurrency: 并发上限。
        budget_seconds: 总时限预算（秒），超出即取消未完成的作者。
        per_author_timeout: 每作者独立超时（秒），排队等待不计入；
            默认 None 只受总预算约束。
    """
    known: dict[str, int] = {}
    missing: set[str] = set()
    for video in videos:
        if not video.author_id:
            continue
        if video.fans_count is not None:
            known.setdefault(video.author_id, video.fans_count)
        else:
            missing.add(video.author_id)
    missing -= set(known)

    if not missing:
        return known

    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def _fetch_acquired(author_id: str) -> tuple[str, int | None]:
        try:
            fans = await _fetch_fans(adapter, author_id)
        except Exception as exc:  # noqa: BLE001 - 单作者失败不阻断其余作者
            logger.warning("作者 %s 粉丝数获取失败（按未知处理）: %s", author_id, exc)
            fans = None
        await asyncio.sleep(_PER_SLOT_INTERVAL_SECONDS)
        return author_id, fans

    async def _fetch_one(author_id: str) -> tuple[str, int | None]:
        async with semaphore:
            if per_author_timeout is None:
                return await _fetch_acquired(author_id)
            try:
                return await asyncio.wait_for(
                    _fetch_acquired(author_id), timeout=per_author_timeout
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "作者 %s 粉丝补齐超过 %.1fs 每作者超时，跳过",
                    author_id,
                    per_author_timeout,
                )
                return author_id, None

    tasks = [asyncio.create_task(_fetch_one(mid)) for mid in sorted(missing)]
    done, pending = await asyncio.wait(tasks, timeout=budget_seconds)

    if pending:
        for task in pending:
            task.cancel()
        # 等取消落地，避免「Task was destroyed but it is pending」告警
        await asyncio.gather(*pending, return_exceptions=True)
        logger.info(
            "粉丝补齐超出 %.1fs 预算，跳过剩余 %d 位作者",
            budget_seconds,
            len(pending),
        )

    for task in done:
        author_id, fans = task.result()
        if fans is not None:
            known[author_id] = fans

    return known


def apply_fans(videos: Sequence[VideoMeta], known: dict[str, int]) -> list[VideoMeta]:
    """按已知粉丝映射补齐缺失的 ``fans_count``（已有值不覆盖）。"""
    result: list[VideoMeta] = []
    for video in videos:
        if video.fans_count is None and video.author_id in known:
            result.append(dataclasses.replace(video, fans_count=known[video.author_id]))
        else:
            result.append(video)
    return result
