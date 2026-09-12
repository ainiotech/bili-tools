"""搜索模块的数据模型。

``VideoMeta`` 是搜索链内部的统一视频模型（字段对齐参考实现的零件契约），
过滤器、去重、相关度排序、粉丝补齐都在它上面工作；最后的 JSON 产物结构
为 ``{"stats": ..., "videos": [...]}``，每条视频由 :meth:`VideoMeta.to_dict`
序列化，字段名与旧 skill 说明书一致（video_id / title / author_name /
author_id / views / likes / comments / fans_count / duration / published_at）。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

# 平台适配器返回的视频对象若不提供 to_dict，则按这些键取值回填 VideoMeta
_VIDEO_FIELDS: tuple[str, ...] = (
    "platform",
    "video_id",
    "title",
    "author_name",
    "author_id",
    "views",
    "likes",
    "comments",
    "fans_count",
    "duration",
    "published_at",
    "tags",
    "thumbnail_url",
    "url",
    "description",
)


@dataclass(frozen=True, slots=True)
class VideoMeta:
    """平台无关的视频元数据（搜索链内部统一模型）。"""

    platform: str = "bilibili"
    video_id: str = ""
    title: str = ""
    author_name: str = ""
    author_id: str = ""
    views: int = 0
    likes: int = 0
    comments: int = 0
    fans_count: int | None = None
    duration: float = 0.0  # 秒
    published_at: datetime | None = None
    tags: list[str] = field(default_factory=list)
    thumbnail_url: str = ""
    url: str = ""
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        """序列化为产物 JSON 里的单条视频。"""
        data = asdict(self)
        published = self.published_at
        data["published_at"] = published.isoformat() if published else None
        return data


def _as_int(value: Any, default: int = 0) -> int:
    """宽松转 int：None/非数值回退默认值，避免适配器脏数据炸链。"""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    """宽松转 float：None/非数值回退默认值。"""
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_datetime(value: Any) -> datetime | None:
    """宽松转 datetime：非 datetime 一律按未知（None）处理。"""
    return value if isinstance(value, datetime) else None


def coerce_video(source: Any) -> VideoMeta:
    """把适配器返回的视频对象规整成 VideoMeta（鸭子类型，不绑定实现类）。

    - 已是 VideoMeta 时原样返回；
    - 对象自带 ``to_dict()`` 时以其结果为准（保真适配器带来的额外字段值
      用于本链需要的字段）；
    - dict 直接按键取值；
    - 其余对象按属性名取值（缺字段用默认值），时间字段丢弃非法值。
    """
    if isinstance(source, VideoMeta):
        return source

    raw: dict[str, Any] | None = None
    to_dict = getattr(source, "to_dict", None)
    if callable(to_dict):
        try:
            data = to_dict()
        except Exception:  # noqa: BLE001 - 序列化失败退化为逐属性取值
            data = None
        if isinstance(data, dict):
            raw = data
    elif isinstance(source, dict):
        raw = source

    def _get(name: str, default: Any) -> Any:
        if raw is not None:
            value = raw.get(name, default)
        else:
            value = getattr(source, name, default)
        return default if value is None else value

    tags_raw = _get("tags", [])
    tags = [str(t) for t in tags_raw] if isinstance(tags_raw, (list, tuple)) else []

    return VideoMeta(
        platform=str(_get("platform", "bilibili") or "bilibili"),
        video_id=str(_get("video_id", "") or ""),
        title=str(_get("title", "") or ""),
        author_name=str(_get("author_name", "") or ""),
        author_id=str(_get("author_id", "") or ""),
        views=_as_int(_get("views", 0)),
        likes=_as_int(_get("likes", 0)),
        comments=_as_int(_get("comments", 0)),
        fans_count=(
            None
            if _get("fans_count", None) is None
            else _as_int(_get("fans_count", None))
        ),
        duration=_as_float(_get("duration", 0.0)),
        published_at=_as_datetime(_get("published_at", None)),
        tags=tags,
        thumbnail_url=str(_get("thumbnail_url", "") or ""),
        url=str(_get("url", "") or ""),
        description=str(_get("description", "") or ""),
    )


def coerce_videos(sources: Any) -> list[VideoMeta]:
    """批量规整：适配器返回非列表时按空列表处理（fail-open）。"""
    if not isinstance(sources, (list, tuple)):
        return []
    return [coerce_video(item) for item in sources]
