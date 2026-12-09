"""B 站下载接线：把平台适配器的直链信息接进下载器。

对外三个入口：

- :func:`create_bilibili_download_fn` —— 音频流抽取（转写链用），签名与参考
  实现一致：``async (url, output_dir, *, cookie="")``；内部先向适配器要直链
  （转写场景固定最低码率档），失败自动降级 yt-dlp。
- :func:`create_bilibili_video_download_fn` —— 整视频下载（截帧等用途）。
- :func:`download_to_dir` —— 命令行直接调用：BV 号/URL 进，文件出。

适配器（``bili_tools.bili_api.BilibiliAPIAdapter``）在函数内惰性 import，
保证引擎未装齐时本模块仍可导入、下载链可单测。
"""

from __future__ import annotations

import inspect
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from .downloader import (
    QUALITY_VIDEO_TIMEOUT,
    AudioDownloadResult,
    DownloadTarget,
    VideoDownloadResult,
    download_audio,
    download_video,
    sanitize_duration,
    video_format_for_quality,
    video_url,
)

logger = logging.getLogger(__name__)

# 音频下载函数签名（转写链按此调用）
DownloadAudioFn = Callable[..., Awaitable[AudioDownloadResult]]

# 转写场景音频档位：最低码率档（体积小、下载与转码更快）
_AUDIO_TIER = "lowest"


def create_bilibili_adapter(cookie: str) -> Any:
    """惰性创建 B 站适配器（M1 契约）。"""
    from bili_tools.bili_api import BilibiliAPIAdapter

    return BilibiliAPIAdapter(cookie=cookie)


@asynccontextmanager
async def _usable_adapter(cookie: str, adapter: Any | None) -> AsyncIterator[Any]:
    """取一个适配器供直链使用：注入的复用不关，自建的在退出时关。"""
    if adapter is not None:
        yield adapter
        return

    created = create_bilibili_adapter(cookie)
    try:
        yield created
    finally:
        close = getattr(created, "close", None)
        if callable(close):
            try:
                await close()
            except Exception as exc:  # noqa: BLE001 - 关连接失败不影响结果
                logger.warning("适配器关闭失败: %s", exc)


async def _get_audio_direct_url(adapter: Any, bvid: str) -> Any:
    """取音频直链：固定最低码率档；适配器不识别该参数时回退默认档。"""
    get_download_url = getattr(adapter, "get_download_url", None)
    if not callable(get_download_url):
        raise RuntimeError("适配器缺少 get_download_url，无法走直链路径")

    accepts_tier = _accepts_audio_tier(get_download_url)

    if not accepts_tier:
        return await get_download_url(bvid)

    try:
        return await get_download_url(bvid, audio_tier=_AUDIO_TIER)
    except TypeError as exc:
        # 旧副本适配器签名不识别该参数：回退默认档位，不打断下载
        if "audio_tier" not in str(exc):
            raise
        logger.warning("适配器不识别 audio_tier 参数，已回退默认档位取直链")
        return await get_download_url(bvid)


def _accepts_audio_tier(method: Any) -> bool:
    """适配器是否接受 ``audio_tier`` 参数。

    签名不可读（装饰器包装等）时按「可尝试」处理，由 TypeError 兜底；
    显式不接受（``**kwargs`` 也没有）时直接不传，避免必然失败的调用。
    """
    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return True
    if "audio_tier" in parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _to_download_target(info: Any) -> DownloadTarget:
    """把适配器返回的直链信息规整成 DownloadTarget（鸭子类型）。"""
    audio_url = str(getattr(info, "audio_url", "") or "")
    if not audio_url:
        raise RuntimeError("适配器未返回音频直链（可能该视频没有音频流）")
    headers = getattr(info, "headers", None) or {}
    return DownloadTarget(
        url=audio_url,
        headers=dict(headers),
        duration=sanitize_duration(getattr(info, "duration", None)),
    )


def _make_url_provider(adapter: Any) -> Callable[[str], Awaitable[DownloadTarget]]:
    """由适配器造直链 provider（入参 bvid，出参 DownloadTarget）。"""

    async def _url_provider(bvid: str) -> DownloadTarget:
        info = await _get_audio_direct_url(adapter, bvid)
        return _to_download_target(info)

    return _url_provider


def create_bilibili_download_fn(
    adapter: Any,
    *,
    credential_provider: Callable[[], Awaitable[str | None]] | None = None,
) -> DownloadAudioFn:
    """创建音频流抽取函数（转写链的标准接线点）。

    Args:
        adapter: 平台适配器，需提供 ``get_download_url(bvid, ...)``。
        credential_provider: 可选。直链失败降级前取一次新凭证。

    Returns:
        ``async (url, output_dir, *, cookie="") -> AudioDownloadResult``。
    """
    url_provider = (
        _make_url_provider(adapter) if hasattr(adapter, "get_download_url") else None
    )

    async def _download_with_direct(
        url: str, output_dir: Path, *, cookie: str = ""
    ) -> AudioDownloadResult:
        return await download_audio(
            url,
            Path(output_dir),
            cookie=cookie,
            url_provider=url_provider,
            credential_provider=credential_provider,
        )

    return _download_with_direct


def create_bilibili_video_download_fn(
    adapter: Any,
) -> Callable[..., Awaitable[VideoDownloadResult]]:
    """创建整视频下载函数（同一适配器接线，便于调用方统一持有）。"""

    async def _download_video(
        url: str, output_dir: Path, *, cookie: str = ""
    ) -> VideoDownloadResult:
        return await download_video(url, Path(output_dir), cookie=cookie)

    return _download_video


async def download_to_dir(
    video_id: str,
    output_dir: Path | str,
    *,
    audio_only: bool = False,
    audio_format: str = "m4a",
    cookie: str = "",
    use_direct_link: bool = True,
    adapter: Any | None = None,
    quality: int | None = None,
) -> AudioDownloadResult | VideoDownloadResult:
    """把 BV 号/URL 下载到目录（命令行入口用）。

    Args:
        video_id: BV 号或视频 URL。
        output_dir: 输出目录（自动创建）。
        audio_only: 真=只抽音频（转写链用）；假=下整视频。
        audio_format: 音频目标格式，默认 ``m4a``。
        cookie: 凭证字符串（不打印不落盘）。
        use_direct_link: 是否优先走官方直链（拿不到或失败自动降级 yt-dlp）。
        adapter: 注入适配器（测试用）；None 时按 cookie 惰性创建并在结束时关闭。
        quality: 整视频清晰度上限（360/480/720/1080）。None 沿用旧行为：360p、
            只有画面没有声音；指定后下载带声音的 mp4。只对整视频有效。
    """
    url = video_url(video_id)
    target_dir = Path(output_dir)

    if not audio_only:
        if quality is None:
            return await download_video(url, target_dir, cookie=cookie)
        return await download_video(
            url,
            target_dir,
            format_selector=video_format_for_quality(quality),
            cookie=cookie,
            timeout=QUALITY_VIDEO_TIMEOUT,
        )

    if not use_direct_link:
        return await download_audio(url, target_dir, audio_format=audio_format, cookie=cookie)

    async with _usable_adapter(cookie, adapter) as active:
        url_provider = (
            _make_url_provider(active)
            if callable(getattr(active, "get_download_url", None))
            else None
        )
        if url_provider is None:
            logger.warning("适配器没有 get_download_url，音频将走 yt-dlp 路径")
        return await download_audio(
            url,
            target_dir,
            audio_format=audio_format,
            cookie=cookie,
            url_provider=url_provider,
        )
