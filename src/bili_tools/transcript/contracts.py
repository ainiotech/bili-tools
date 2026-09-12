"""转写侧数据契约：句级时间轴段与转写结果。

平台契约（适配器/搜索/下载共用的 P3 模型）里，转写链实际只需要两个：
``TranscriptSegment`` 与 ``TranscriptResult``。这里做一份自含副本，让本包在
兄弟模块（bili_api / download / search）未就位时也能被导入与单测（零网络）。

摄入侧不做类型强校验：适配器返回的字幕段可以是任意带 ``start``/``end``/
``text`` 属性的对象或 dict，由 ``parts.timeline.normalize_timeline`` 做鸭子
类型摄入后统一规范成这里的 ``TranscriptSegment``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

CONTRACT_VERSION = 4


@dataclass(frozen=True, slots=True)
class TranscriptSegment:
    """逐字稿句级时间轴段。"""

    start: float  # 秒，>= 0
    end: float  # 秒，> start
    text: str
    # 字幕来源可回溯字段（带默认值，非 CC 路径保持空串）：
    # aid/cid 为字幕所属视频的 B 站编号，subtitle_url 为字幕文件地址，
    # 供排查「字幕绑错」问题时反查本次字幕来自哪个视频、哪份字幕文件。
    aid: str = ""
    cid: str = ""
    subtitle_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "text": self.text,
            "aid": self.aid,
            "cid": self.cid,
            "subtitle_url": self.subtitle_url,
        }


@dataclass(slots=True)
class TranscriptResult:
    """逐字稿结果（raw/corrected 双层）。

    部分稿透传字段（仅 Gemini 切片路径会置为真值，其余路径保持默认）：
        partial: 切片转写存在整段失败但成功率达标时 True（部分稿）——
                 成功段拼接出稿，不是整体失败。
        missing_ranges: 缺失时间段列表（人话可读），元素为 {start, end} 秒；
                        partial=True 才有内容，否则空列表。
        failed_chunks / total_chunks: 切片失败段数 / 总段数；非切片场景为 0。
    """

    raw_text: str
    corrected_text: str | None = None
    segments: list[TranscriptSegment] = field(default_factory=list)
    source: str = ""  # "cc_subtitle" | "gemini" | "siliconflow_asr"
    has_timeline: bool = False
    timeline_source: str = "none"  # "cc" | "gemini" | "none"
    status: str = "completed"  # "completed" | "failed"
    error: str | None = None
    partial: bool = False
    missing_ranges: list[dict[str, float]] = field(default_factory=list)
    failed_chunks: int = 0
    total_chunks: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_text": self.raw_text,
            "corrected_text": self.corrected_text,
            "segments": [s.to_dict() for s in self.segments],
            "source": self.source,
            "has_timeline": self.has_timeline,
            "timeline_source": self.timeline_source,
            "status": self.status,
            "error": self.error,
            "partial": self.partial,
            "missing_ranges": self.missing_ranges,
            "failed_chunks": self.failed_chunks,
            "total_chunks": self.total_chunks,
        }
