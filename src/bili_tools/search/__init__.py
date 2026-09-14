"""bili-tools 搜索模块：按关键词搜 B 站视频，产出一份视频清单 JSON。

链路：拉黑词预检 -> 样本搜索 -> （可选）大模型选词（fail-open）-> 正式搜索
-> 短视频/陈旧低播放过滤 -> 去重排序 -> 补齐 UP 主粉丝数。

命令行::

    python -m bili_tools.search "关键词" --max-results 20 -o out.json

产物 JSON 结构固定 ``{"stats": {...}, "videos": [...]}``，可直接喂给下游筛选
与时段分析，不需要任何转换。

**降级必报**：选词环节没跑（``stats.probe_skipped`` 为真或有 ``probe_error``）时
必须向用户明说「这一步没有大模型参与，用的是你的原词」，不许当正常结果悄悄交付。
"""

from .blocklist import Blocklist
from .models import VideoMeta, coerce_video, coerce_videos
from .searcher import (
    DEFAULT_MAX_RESULTS,
    DEFAULT_MIN_DURATION,
    DEFAULT_SAMPLE_SIZE,
    DEFAULT_STALE_DAYS,
    DEFAULT_STALE_MIN_VIEWS,
    CandidateInfo,
    SearchResult,
    SearchStats,
    keyword_search,
    run_search,
)

__all__ = [
    "Blocklist",
    "CandidateInfo",
    "DEFAULT_MAX_RESULTS",
    "DEFAULT_MIN_DURATION",
    "DEFAULT_SAMPLE_SIZE",
    "DEFAULT_STALE_DAYS",
    "DEFAULT_STALE_MIN_VIEWS",
    "SearchResult",
    "SearchStats",
    "VideoMeta",
    "coerce_video",
    "coerce_videos",
    "keyword_search",
    "run_search",
]
