"""bili-tools 下载模块：B 站音频流抽取（转写链用）与整视频下载。

命令行::

    python -m bili_tools.download BV1xx411c7mD -o downloads          # 默认只抽音频
    python -m bili_tools.download <视频URL> --full-video -o downloads

两条下载路径：官方直链（请求头直拉，风控更稳）优先，失败自动降级 yt-dlp。
音频与原始流格式一致时跳过转码，本机缺 ffmpeg 时保留原始格式并如实告知
（``AudioDownloadResult.converted`` / ``.note``），不静默降级。
"""

from .bilibili_download import (
    create_bilibili_adapter,
    create_bilibili_download_fn,
    create_bilibili_video_download_fn,
    download_to_dir,
)
from .downloader import (
    AudioDownloadResult,
    DownloadTarget,
    VideoDownloadResult,
    download_audio,
    download_video,
    extract_bvid,
    sanitize_duration,
    video_url,
)

__all__ = [
    "AudioDownloadResult",
    "DownloadTarget",
    "VideoDownloadResult",
    "create_bilibili_adapter",
    "create_bilibili_download_fn",
    "create_bilibili_video_download_fn",
    "download_audio",
    "download_to_dir",
    "download_video",
    "extract_bvid",
    "sanitize_duration",
    "video_url",
]
