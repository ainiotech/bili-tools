"""视频过滤、去重与相关度评分（纯函数，零第三方依赖）。

取材自参考实现的 ingest 丢弃规则与相关度算法，阈值全部参数化，时区显式处理
（naive 时间按 UTC 解释），保证同一份清单在不同机器上过滤结果一致。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Sequence

from .models import VideoMeta


def _to_utc(dt: datetime) -> datetime:
    """统一为 UTC 时区感知：naive 视为 UTC，aware 转换到 UTC。"""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _should_drop(
    video: VideoMeta,
    *,
    min_duration_seconds: float,
    stale_days: int,
    stale_min_views: int,
    now: datetime | None,
) -> bool:
    """判断单条视频是否丢弃。

    - 时长低于阈值（且 duration > 0）：信息密度过低；
    - 发布超过 ``stale_days`` 天且播放低于 ``stale_min_views``：陈旧无起量；
    - 未知字段（duration=0、published_at 缺失、views=0）一律豁免。
    """
    if (
        min_duration_seconds > 0
        and video.duration > 0
        and video.duration < min_duration_seconds
    ):
        return True

    if stale_days > 0 and stale_min_views > 0:
        if video.published_at is not None and 0 < video.views < stale_min_views:
            current = _to_utc(now if now is not None else datetime.now(UTC))
            published = _to_utc(video.published_at)
            if published < current - timedelta(days=stale_days):
                return True

    return False


def filter_videos(
    videos: Sequence[VideoMeta],
    *,
    min_duration_seconds: float = 30.0,
    stale_days: int = 90,
    stale_min_views: int = 100,
    now: datetime | None = None,
) -> list[VideoMeta]:
    """过滤低质视频，保持原始顺序；阈值 <=0 时对应规则不启用。"""
    return [
        v
        for v in videos
        if not _should_drop(
            v,
            min_duration_seconds=min_duration_seconds,
            stale_days=stale_days,
            stale_min_views=stale_min_views,
            now=now,
        )
    ]


def deduplicate(videos: Sequence[VideoMeta]) -> list[VideoMeta]:
    """按 video_id 去重，保留首次出现。"""
    seen: set[str] = set()
    result: list[VideoMeta] = []
    for video in videos:
        if video.video_id in seen:
            continue
        seen.add(video.video_id)
        result.append(video)
    return result


def score_relevance(video: VideoMeta, keyword: str) -> float:
    """按关键词在标题中的命中位置算相关度（0~1）。

    - 归一化后精确子串命中：基础分 0.5 + 位置奖励（越靠前越高，0~0.5）；
    - 未精确命中（长词组常见）：字符 bigram 覆盖率部分匹配，封顶 0.5；
    - 完全不匹配：0.0。
    """
    keyword_lower = keyword.strip().lower()
    if not keyword_lower:
        return 0.0

    keyword_norm = "".join(keyword_lower.split())
    title_norm = "".join((video.title or "").lower().split())
    pos = title_norm.find(keyword_norm)
    if pos < 0:
        kw_bigrams = {keyword_norm[i : i + 2] for i in range(len(keyword_norm) - 1)}
        if not kw_bigrams:
            return 0.0
        title_bigrams = {title_norm[i : i + 2] for i in range(len(title_norm) - 1)}
        return round(0.5 * len(kw_bigrams & title_bigrams) / len(kw_bigrams), 3)

    score = 0.5
    title_len = len(title_norm)
    if title_len > 0:
        score += 0.5 * (1.0 - min(pos / title_len, 1.0))
    return round(score, 3)
