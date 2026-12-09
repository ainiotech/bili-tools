"""B 站下载器：音频流抽取（供转写链用）与整视频下载。

两条路径：

- **首选直链路径**（``url_provider`` 注入官方接口拿到的直链 + 请求头）：
  aiohttp 带请求头直接拉流，绕开 yt-dlp 容易触发风控的老问题；
- **备胎 yt-dlp 路径**：直链拿不到或下载失败时自动降级。

音频目标格式与原始流一致时跳过转码，省掉 ffmpeg 依赖；需要转码但本机没有
ffmpeg 时**不报成功也不静默**：保留原始音频并如实标注未转码与原因。

零件零粘连：本模块不 import 任何平台实现，直链信息由调用方经
:class:`DownloadTarget` 注入。
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable

try:
    import aiohttp
except ImportError:  # 运行期依赖：缺失时不阻断模块导入，真用到时给中文 ImportError
    aiohttp = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# 默认永久失败标记：命中即判定视频已删除/不可见，不再重试也不降级
DEFAULT_PERMANENT_FAILURE_MARKERS: list[str] = [
    "KeyError('bvid')",
    "稿件不可见",
    "啥都木有",
    "-404",
    "62002",
    "This video may be deleted or geo-restricted",
    "视频已删除",
    "视频不存在",
]

# 真实浏览器 User-Agent 池：降低下载请求被识别为爬虫的概率
_BILIBILI_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36 Edg/125.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
]

# 直链下载总预算（秒）：随时长放大，未知时长用固定值，封顶 30 分钟
_DIRECT_TOTAL_DEFAULT = 300.0
_DIRECT_TOTAL_CAP = 1800.0
# 持续无数据超时：防卡流
_DIRECT_SOCK_READ_TIMEOUT = 60.0

# 默认下载超时
DEFAULT_AUDIO_TIMEOUT = 60.0
DEFAULT_VIDEO_TIMEOUT = 180.0

# yt-dlp 视频格式选择器：360p -> 最差 mp4 -> 最差（真测 30016 可用）
DEFAULT_VIDEO_FORMAT = "30016/worst[ext=mp4]/worst"

# 指定清晰度时允许的档位（视频高度上限）
VIDEO_QUALITIES = (360, 480, 720, 1080)
# 指定清晰度时的下载超时：带声音的高清流比 360p 画面流大得多
QUALITY_VIDEO_TIMEOUT = 1800.0


def video_format_for_quality(quality: int | None) -> str:
    """按清晰度上限给出 yt-dlp 格式选择器。

    ``None`` 沿用旧行为（360p、只有画面没有声音，供截帧用）。
    指定档位时取「不超过该高度的画面 + 最好的声音」合成一个文件，画面优先
    H.264（浏览器都能放）；没有 H.264 就退到任意编码，再退到单文件流。
    """
    if quality is None:
        return DEFAULT_VIDEO_FORMAT
    if quality not in VIDEO_QUALITIES:
        raise ValueError(f"不支持的清晰度: {quality}（可选 {VIDEO_QUALITIES}）")
    return (
        f"bv*[height<={quality}][vcodec^=avc]+ba"
        f"/bv*[height<={quality}]+ba"
        f"/b[height<={quality}]"
    )

# 音频流 mime 优先级说明：直链交给平台适配器挑选（音频档位由适配器的
# audio_tier 参数决定），本模块只消费最终直链，不做流选择。

# 临时下载目录前缀
_TMP_AUDIO_PREFIX = "bili_dl_audio_"
_TMP_VIDEO_PREFIX = "bili_dl_video_"


@dataclass(frozen=True, slots=True)
class DownloadTarget:
    """直链下载目标（由调用方从平台适配器的下载信息适配注入）。"""

    url: str
    headers: dict[str, str]
    duration: float | None = None  # 视频时长（秒），用于放大直链总预算


@dataclass(frozen=True, slots=True)
class AudioDownloadResult:
    """音频下载结果。

    ``converted``：最终文件是否由 ffmpeg 转码得到；``False`` 且 ``success``
    为真时说明拿到的是原始流（后缀与目标格式一致，或本机缺 ffmpeg 时保留），
    调用方须如实告知（``note`` 里有人话说明）。
    ``note``：降级/提示信息（中文，面向用户可说人话）。
    """

    success: bool
    local_path: Path | None = None
    audio_url: str | None = None
    duration: float | None = None
    file_size_bytes: int = 0
    error: str | None = None
    converted: bool = True
    note: str = ""


@dataclass(frozen=True, slots=True)
class VideoDownloadResult:
    """整视频下载结果（B 站视频流为 video-only mp4，无音轨）。"""

    success: bool
    local_path: Path | None = None
    duration: float | None = None
    file_size_bytes: int = 0
    error: str | None = None
    note: str = ""


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def pick_user_agent() -> str:
    """随机取一个真实浏览器 User-Agent。"""
    return random.choice(_BILIBILI_USER_AGENTS)


def sanitize_duration(duration: Any) -> float | None:
    """时长净化：None/非数值/NaN/±inf/负数统一按未知（None）处理。"""
    if duration is None:
        return None
    try:
        value = float(duration)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def direct_total_timeout(duration: float | None) -> float:
    """直链下载内部总预算：2×时长+120 秒，下限 300 秒，上限 30 分钟。"""
    value = sanitize_duration(duration)
    if value is None:
        return _DIRECT_TOTAL_DEFAULT
    return min(_DIRECT_TOTAL_CAP, max(_DIRECT_TOTAL_DEFAULT, value * 2 + 120.0))


def extract_bvid(url: str) -> str | None:
    """从视频 URL（或直接给的 BV 号）里提取 bvid；提不到返回 None。"""
    if not url:
        return None
    clean = url.split("?")[0].split("#")[0].strip()
    if clean.startswith(("BV", "bv")):
        return clean
    segments = [s for s in clean.split("/") if s]
    for index, segment in enumerate(segments):
        if segment == "video" and index + 1 < len(segments):
            return segments[index + 1]
        if segment.startswith(("BV", "bv")):
            return segment
    return None


def is_permanent_failure(error: str | None, markers: list[str]) -> bool:
    """错误消息命中永久失败标记（视频已删/不可见等），无需重试。"""
    if not error:
        return False
    return any(marker in error for marker in markers)


# 底层英文报错 -> 用户能看懂的人话（按顺序匹配，具体规则在前）。
# 命中即只给中文；英文原文一律进 DEBUG 日志，不糊到用户脸上。
_ERROR_HUMAN_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("缺少 yt-dlp", "No module named 'yt_dlp'"),
        "缺少 yt-dlp（下载备用通道依赖），请先在项目根目录完成安装（pip install -e .）",
    ),
    (
        ("KeyError('bvid')", 'KeyError("bvid")', "Unsupported URL", "not a valid URL"),
        "这不是有效的 B 站视频编号或链接（BV 号或完整 URL），请检查后重试",
    ),
    (
        (
            "Sign in to confirm",
            "login required",
            "Login required",
            "需要登录",
            "账号未登录",
            "-101",
            "大会员",
        ),
        "该视频需要登录 B 站账号（或大会员）才能下载，请先扫码入池："
        "python -m bili_tools.credit_farm --login-one <号名>",
    ),
    (
        (
            "deleted or geo-restricted",
            "视频已删除",
            "稿件不可见",
            "啥都木有",
            "视频不存在",
            "-404",
            "62002",
            "62004",
        ),
        "视频不存在、已删除或不可见，请确认编号或链接是否正确",
    ),
    (
        ("HTTP Error 412", "HTTP Error 403", "-412", "请求被拦截", "risk control"),
        "请求被 B 站风控拦截（多半是访问太频繁），请稍后重试或换个网络",
    ),
    (
        (
            "Unable to download webpage",
            "ConnectionError",
            "timed out",
            "Timeout",
            "Temporary failure in name resolution",
            "HTTP Error",
            "Connection reset",
            "Remote end closed connection",
            "SSL",
        ),
        "连接 B 站失败（网络超时或中断），请检查网络后重试",
    ),
)

# 规则都没命中时的兜底：照样说人话，不回吐英文原文
_YTDLP_UNKNOWN_ERROR = "下载失败：B 站没有返回可用的视频流（原因未能自动识别），请稍后重试"


def humanize_download_error(message: str | None) -> str:
    """把底层英文报错转成人话；规则都没命中时给通用中文说明。

    英文原文不丢：由调用方写进 DEBUG 日志（``logger.debug``），
    用户可见的错误信息里只有中文。
    """
    text = (message or "").strip()
    for markers, human in _ERROR_HUMAN_RULES:
        if any(marker in text for marker in markers):
            return human
    return _YTDLP_UNKNOWN_ERROR


# ---------------------------------------------------------------------------
# yt-dlp 路径
# ---------------------------------------------------------------------------


class _YtDlpLogger:
    """yt-dlp 自己的输出出口（进度/告警/报错原文）一律降到 DEBUG 日志。

    不接这个出口时 yt-dlp 会直接往 stderr 打英文（如
    ``ERROR: Unsupported URL: ...``），新手看到的是「要去 yt-dlp 报 bug」。
    """

    def debug(self, message: str) -> None:
        logger.debug("yt-dlp: %s", message)

    def info(self, message: str) -> None:
        logger.debug("yt-dlp: %s", message)

    def warning(self, message: str) -> None:
        logger.debug("yt-dlp: %s", message)

    def error(self, message: str) -> None:
        logger.debug("yt-dlp: %s", message)


def _run_yt_dlp(
    url: str,
    out_template: str,
    cookie: str,
    format_selector: str = "bestaudio/best",
) -> dict[str, Any]:
    """同步执行 yt-dlp 下载，返回 info dict（缺 yt-dlp 时抛清晰错误）。"""
    try:
        import yt_dlp
    except ImportError as exc:  # 备胎路径依赖，缺失时给可执行的修复提示
        raise RuntimeError(
            "缺少 yt-dlp（下载备胎路径依赖），请先安装: pip install yt-dlp"
        ) from exc

    ydl_opts: dict[str, Any] = {
        "format": format_selector,
        "outtmpl": out_template,
        "cookie": cookie or None,
        "headers": {
            "User-Agent": pick_user_agent(),
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,*/*;q=0.8"
            ),
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": "https://www.bilibili.com",
        },
        "quiet": True,
        "no_warnings": True,
        # 输出全部改走本模块日志：英文原文只落 DEBUG，不进用户终端
        "logger": _YtDlpLogger(),
        "retries": 3,
        "fragment_retries": 3,
        # 只下当前条目，避免合集/分 P URL 误下整个播放列表
        "noplaylist": True,
    }
    if "+" in format_selector:
        # 画面流和声音流分开下再合成：统一出 mp4
        ydl_opts["merge_output_format"] = "mp4"

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)

    return info if isinstance(info, dict) else {}


def _find_downloaded_file(temp_dir: Path, video_id: str) -> Path | None:
    """在临时目录里找下载产物：先按 id 前缀，再退化为目录内任意文件。"""
    candidates = sorted(temp_dir.glob(f"{video_id}.*"))
    if candidates:
        return candidates[0]
    candidates = sorted(f for f in temp_dir.iterdir() if f.is_file())
    return candidates[0] if candidates else None


def ffmpeg_available(ffmpeg_path: str = "ffmpeg") -> bool:
    """本机是否有可用的 ffmpeg 可执行文件。"""
    if Path(ffmpeg_path).is_file():
        return True
    return shutil.which(ffmpeg_path) is not None


def convert_with_ffmpeg(
    input_path: Path, output_path: Path, ffmpeg_path: str = "ffmpeg"
) -> None:
    """用 ffmpeg 把音频转成目标格式（输出格式由输出文件后缀决定）。"""
    cmd = [
        ffmpeg_path,
        "-y",
        "-i",
        str(input_path),
        "-vn",
        str(output_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"ffmpeg 转码失败（返回码 {result.returncode}）: {result.stderr}"
        )


def _finalize_audio(
    raw_path: Path,
    output_dir: Path,
    stem: str,
    audio_format: str,
    ffmpeg_path: str,
) -> tuple[Path | None, bool, str, str]:
    """把下好的原始音频落成目标格式。

    Returns:
        ``(最终文件, 是否转码, 错误, 降级说明)``。错误非空表示失败；
        降级说明非空表示「保留原始格式但未转码」这一类如实告知项。
    """
    target_format = (audio_format or "m4a").lower()
    suffix = raw_path.suffix.lower()

    if suffix == f".{target_format}":
        # 原始流已是目标格式：不用转码，也不需要 ffmpeg
        final_path = output_dir / f"{stem}{suffix}"
        final_path.unlink(missing_ok=True)
        shutil.move(str(raw_path), str(final_path))
        return final_path, False, "", ""

    if not ffmpeg_available(ffmpeg_path):
        # 缺 ffmpeg：不静默转码失败——保留原始音频并如实标注
        fallback = output_dir / f"{stem}{suffix or '.m4s'}"
        fallback.unlink(missing_ok=True)
        shutil.move(str(raw_path), str(fallback))
        stream_hint = (
            "（原始音频为 B 站分片流 m4s，部分播放器/工具需先转封装）"
            if fallback.suffix.lower() == ".m4s"
            else ""
        )
        note = (
            f"本机未找到 ffmpeg，已保留原始音频格式（{fallback.suffix}）{stream_hint}，"
            f"未转码为 {target_format}；需要 {target_format} 请先安装 ffmpeg"
        )
        logger.warning("%s", note)
        return fallback, False, "", note

    final_path = output_dir / f"{stem}.{target_format}"
    final_path.unlink(missing_ok=True)
    try:
        convert_with_ffmpeg(raw_path, final_path, ffmpeg_path)
    except (RuntimeError, FileNotFoundError) as exc:
        return None, False, str(exc), ""

    if not final_path.exists():
        return None, False, f"ffmpeg 转码后未找到输出文件: {final_path}", ""
    return final_path, True, "", ""


def _download_audio_via_ytdlp(
    url: str,
    output_dir: Path,
    audio_format: str,
    cookie: str,
    ffmpeg_path: str,
    markers: list[str],
) -> AudioDownloadResult:
    """yt-dlp 备胎路径（同步实现，由 async 包装控制超时）。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=_TMP_AUDIO_PREFIX, dir=str(output_dir)))
    try:
        try:
            # 优先 m4a 流：默认目标格式即 m4a，可省掉转码（本机没 ffmpeg 也能出成品）
            info = _run_yt_dlp(
                url,
                str(temp_dir / "%(id)s.%(ext)s"),
                cookie,
                "bestaudio[ext=m4a]/bestaudio[ext=mp4]/bestaudio/best",
            )
        except Exception as exc:  # noqa: BLE001 - 下载失败按结果返回，不抛
            message = f"{type(exc).__name__}: {exc}"
            logger.debug("yt-dlp 音频下载失败原文: %s", message)
            error = humanize_download_error(message)
            if is_permanent_failure(message, markers):
                logger.info("命中永久失败标记，不再重试: %s", error)
            else:
                logger.warning("yt-dlp 音频下载失败: %s", error)
            return AudioDownloadResult(success=False, error=error)

        video_id = str(info.get("id", "audio"))
        downloaded = _find_downloaded_file(temp_dir, video_id)
        if downloaded is None or not downloaded.exists():
            return AudioDownloadResult(
                success=False, error=f"未找到下载的音频文件: {temp_dir}"
            )

        final_path, converted, error, note = _finalize_audio(
            downloaded, output_dir, video_id, audio_format, ffmpeg_path
        )
        if error:
            return AudioDownloadResult(success=False, error=error)
        assert final_path is not None

        file_size = final_path.stat().st_size
        audio_url = info.get("url") or info.get("webpage_url") or url
        logger.info("音频下载完成(yt-dlp): path=%s, size=%d", final_path, file_size)
        return AudioDownloadResult(
            success=True,
            local_path=final_path,
            audio_url=str(audio_url),
            duration=sanitize_duration(info.get("duration")),
            file_size_bytes=file_size,
            converted=converted,
            note=note,
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _download_video_impl(
    url: str,
    output_dir: Path,
    format_selector: str,
    cookie: str,
    markers: list[str],
) -> VideoDownloadResult:
    """整视频下载（同步实现，由 async 包装控制超时）。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=_TMP_VIDEO_PREFIX, dir=str(output_dir)))
    try:
        try:
            info = _run_yt_dlp(
                url, str(temp_dir / "%(id)s.%(ext)s"), cookie, format_selector
            )
        except Exception as exc:  # noqa: BLE001 - 下载失败按结果返回，不抛
            message = f"{type(exc).__name__}: {exc}"
            logger.debug("yt-dlp 视频下载失败原文: %s", message)
            error = humanize_download_error(message)
            if is_permanent_failure(message, markers):
                logger.info("命中永久失败标记，不再重试: %s", error)
            else:
                logger.warning("yt-dlp 视频下载失败: %s", error)
            return VideoDownloadResult(success=False, error=error)

        video_id = str(info.get("id", "video"))
        downloaded = _find_downloaded_file(temp_dir, video_id)
        if downloaded is None or not downloaded.exists():
            return VideoDownloadResult(
                success=False, error=f"未找到下载的视频文件: {temp_dir}"
            )

        final_path = output_dir / downloaded.name
        final_path.unlink(missing_ok=True)
        shutil.move(str(downloaded), str(final_path))
        if not final_path.exists():
            return VideoDownloadResult(
                success=False, error=f"移动文件后未找到输出文件: {final_path}"
            )

        file_size = final_path.stat().st_size
        logger.info("视频下载完成: path=%s, size=%d", final_path, file_size)
        return VideoDownloadResult(
            success=True,
            local_path=final_path,
            duration=sanitize_duration(info.get("duration")),
            file_size_bytes=file_size,
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 直链路径
# ---------------------------------------------------------------------------


async def _download_stream_once(
    media_url: str,
    raw_path: Path,
    headers: dict[str, str],
    duration: float | None,
) -> tuple[bool, str, int | None]:
    """单次流式下载媒体流。

    Returns:
        ``(是否成功, 错误描述, HTTP 状态码)``；状态码仅在非 200 时有值。

    本机缺 aiohttp 时抛中文 ``ImportError``（上抛给 CLI 统一成「exit 3 +
    提示 pip install -e .」），不当成下载失败吞掉。
    """
    if aiohttp is None:  # 缺运行期依赖：给中文说明，交给 CLI 转退出码
        raise ImportError("缺少 aiohttp（下载音频流组件依赖）")

    try:
        timeout = aiohttp.ClientTimeout(
            total=direct_total_timeout(duration),
            sock_read=_DIRECT_SOCK_READ_TIMEOUT,
        )
        async with aiohttp.ClientSession() as session:
            async with session.get(
                media_url, headers=headers, timeout=timeout
            ) as resp:
                if resp.status != 200:
                    return False, f"HTTP {resp.status}", resp.status
                content_type = (getattr(resp, "content_type", "") or "").lower()
                if not content_type and hasattr(resp, "headers"):
                    content_type = (
                        resp.headers.get("Content-Type", "")
                        .split(";")[0]
                        .strip()
                        .lower()
                    )
                # 200 但返回网页（拦截/人机校验）：不写盘，按失败进降级链
                if content_type.startswith("text/html") or content_type in (
                    "application/xhtml+xml",
                ):
                    return False, "risk_control:html_interstitial", resp.status
                with raw_path.open("wb") as handle:
                    async for chunk in resp.content.iter_chunked(1024 * 1024):
                        handle.write(chunk)
        if not raw_path.exists() or raw_path.stat().st_size == 0:
            return False, "下载文件为空", None
        return True, "", None
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}", None


async def _download_audio_via_direct(
    *,
    url: str,
    target: DownloadTarget,
    output_dir: Path,
    audio_format: str,
    cookie: str,
    ffmpeg_path: str,
    markers: list[str],
) -> AudioDownloadResult | None:
    """首选直链下载路径。

    Returns:
        ``AudioDownloadResult``（成功或永久失败，已终结不再降级）；
        失败仍可降级 yt-dlp 时返回 None。
    """
    bvid = extract_bvid(url)
    if bvid is None:
        return None

    headers = dict(target.headers)
    headers.setdefault("User-Agent", pick_user_agent())
    headers.setdefault("Referer", f"https://www.bilibili.com/video/{bvid}")
    if cookie:
        headers.setdefault("Cookie", cookie)

    output_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=_TMP_AUDIO_PREFIX, dir=str(output_dir)))
    try:
        raw_path = temp_dir / f"{bvid}{_guess_suffix(target.url)}"
        ok, error, status = await _download_stream_once(
            target.url, raw_path, headers, target.duration
        )
        if not ok:
            if status in (404, 410):
                return AudioDownloadResult(
                    success=False,
                    error=(
                        f"永久失败: HTTP {status} 音频流不可用"
                        "（视频可能已删除或不可见）"
                    ),
                )
            if is_permanent_failure(error, markers):
                return AudioDownloadResult(
                    success=False, error=f"永久失败: {error}"
                )
            logger.warning("直链下载失败（转 yt-dlp 备胎路径）: %s", error)
            return None

        final_path, converted, conv_error, note = _finalize_audio(
            raw_path, output_dir, bvid, audio_format, ffmpeg_path
        )
        if conv_error:
            return AudioDownloadResult(success=False, error=conv_error)
        assert final_path is not None

        file_size = final_path.stat().st_size
        logger.info("音频直链下载完成: bvid=%s, size=%d", bvid, file_size)
        return AudioDownloadResult(
            success=True,
            local_path=final_path,
            audio_url=target.url,
            duration=sanitize_duration(target.duration),
            file_size_bytes=file_size,
            converted=converted,
            note=note,
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _guess_suffix(media_url: str) -> str:
    """按直链路径猜原始流后缀（仅用于临时文件名，不影响产物格式）。"""
    path = media_url.split("?")[0]
    suffix = Path(path).suffix.lower()
    return suffix if suffix and len(suffix) <= 6 else ".m4s"


async def _resolve_direct_target(
    url: str,
    url_provider: Callable[[str], Awaitable[DownloadTarget]],
    timeout: float,
    markers: list[str],
) -> tuple[DownloadTarget | None, AudioDownloadResult | None]:
    """探测直链目标。

    Returns:
        ``(target, terminal)``：``terminal`` 非空表示已终结（永久失败），
        两者都空表示可降级 yt-dlp。
    """
    bvid = extract_bvid(url)
    if bvid is None:
        logger.warning("无法从 URL 提取 bvid，跳过直链路径")
        return None, None

    try:
        target = await asyncio.wait_for(url_provider(bvid), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("获取直链超时，转 yt-dlp 备胎路径")
        return None, None
    except Exception as exc:  # noqa: BLE001 - 取直链失败可降级
        message = f"{type(exc).__name__}: {exc}"
        if is_permanent_failure(message, markers):
            logger.info("永久失败，不重试: %s", message)
            return None, AudioDownloadResult(
                success=False, error=f"永久失败: {message}"
            )
        logger.warning("获取直链失败，转 yt-dlp 备胎路径: %s", message)
        return None, None

    return replace(target, duration=sanitize_duration(target.duration)), None


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


async def download_audio(
    url: str,
    output_dir: Path,
    *,
    audio_format: str = "m4a",
    cookie: str = "",
    timeout: float = DEFAULT_AUDIO_TIMEOUT,
    permanent_failure_markers: list[str] | None = None,
    ffmpeg_path: str = "ffmpeg",
    url_provider: Callable[[str], Awaitable[DownloadTarget]] | None = None,
    credential_provider: Callable[[], Awaitable[str | None]] | None = None,
) -> AudioDownloadResult:
    """下载视频音频流并落成目标格式；失败返回 ``success=False``，不抛异常。

    Args:
        url: 视频 URL（用直链路径时须能从 URL 里提取 bvid）。
        output_dir: 音频输出目录（自动创建）。
        audio_format: 目标音频格式，默认 ``m4a``；原始流已是该格式时跳过转码。
        cookie: 凭证字符串（只用于请求头/yt-dlp，不打印不落盘）。
        timeout: 外层超时（秒）；直链路径已知时长时按 ``max(timeout, 时长预算)``
            放大，长视频不被固定超时截断。
        permanent_failure_markers: 永久失败标记；None 用默认表，传空列表关闭检测。
        ffmpeg_path: ffmpeg 可执行文件路径（缺 ffmpeg 时保留原始格式并如实标注）。
        url_provider: 可选。入参 bvid，返回直链目标（官方接口拿到的直链+请求头）。
        credential_provider: 可选。直链失败降级前取一次新凭证（换号重试）。
    """
    markers = (
        permanent_failure_markers
        if permanent_failure_markers is not None
        else DEFAULT_PERMANENT_FAILURE_MARKERS
    )

    known_duration: float | None = None
    if url_provider is not None:
        target, terminal = await _resolve_direct_target(
            url, url_provider, timeout, markers
        )
        if terminal is not None:
            return terminal
        if target is not None:
            known_duration = target.duration
            direct_outer = timeout
            if known_duration is not None:
                direct_outer = max(timeout, direct_total_timeout(known_duration))
            try:
                direct_result = await asyncio.wait_for(
                    _download_audio_via_direct(
                        url=url,
                        target=target,
                        output_dir=output_dir,
                        audio_format=audio_format,
                        cookie=cookie,
                        ffmpeg_path=ffmpeg_path,
                        markers=markers,
                    ),
                    timeout=direct_outer,
                )
            except asyncio.TimeoutError:
                return AudioDownloadResult(
                    success=False, error=f"下载超时（{direct_outer:.0f} 秒）: {url}"
                )
            if direct_result is not None:
                return direct_result
        logger.warning("直链下载失败，转 yt-dlp 备胎路径")

    ytdlp_cookie = cookie
    if credential_provider is not None:
        try:
            new_cookie = await credential_provider()
        except Exception as exc:  # noqa: BLE001 - 换号失败沿用原凭证
            logger.warning("换号失败，沿用原凭证: %s", exc)
            new_cookie = None
        if new_cookie:
            ytdlp_cookie = new_cookie

    ytdlp_timeout = timeout
    if known_duration is not None:
        ytdlp_timeout = max(timeout, direct_total_timeout(known_duration))

    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                _download_audio_via_ytdlp,
                url,
                output_dir,
                audio_format,
                ytdlp_cookie,
                ffmpeg_path,
                markers,
            ),
            timeout=ytdlp_timeout,
        )
    except asyncio.TimeoutError:
        return AudioDownloadResult(
            success=False, error=f"下载超时（{ytdlp_timeout:.0f} 秒）: {url}"
        )
    except Exception as exc:  # noqa: BLE001 - 顶层兜底：失败按结果返回
        message = f"{type(exc).__name__}: {exc}"
        logger.error("音频下载异常: %s", message)
        return AudioDownloadResult(success=False, error=message)


async def download_video(
    url: str,
    output_dir: Path,
    *,
    format_selector: str = DEFAULT_VIDEO_FORMAT,
    cookie: str = "",
    timeout: float = DEFAULT_VIDEO_TIMEOUT,
    permanent_failure_markers: list[str] | None = None,
) -> VideoDownloadResult:
    """下载整视频流（供截帧等用途）；失败返回 ``success=False``，不抛异常。

    B 站视频流是 video-only mp4（无音轨）；下载后不做后处理。
    """
    markers = (
        permanent_failure_markers
        if permanent_failure_markers is not None
        else DEFAULT_PERMANENT_FAILURE_MARKERS
    )
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                _download_video_impl,
                url,
                output_dir,
                format_selector,
                cookie,
                markers,
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        return VideoDownloadResult(
            success=False, error=f"下载超时（{timeout:.0f} 秒）: {url}"
        )
    except Exception as exc:  # noqa: BLE001 - 顶层兜底：失败按结果返回
        message = f"{type(exc).__name__}: {exc}"
        logger.error("视频下载异常: %s", message)
        return VideoDownloadResult(success=False, error=message)


def video_url(video_id: str) -> str:
    """BV 号/URL 归一成可下载的视频 URL（下游统一从这里拿 URL）。"""
    if video_id.startswith(("http://", "https://")):
        return video_id
    return f"https://www.bilibili.com/video/{video_id}"
