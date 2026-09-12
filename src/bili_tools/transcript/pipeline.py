"""视频转写 pipeline：CC 字幕 → Gemini → 硅基 ASR 兜底链。

每个视频的兜底链（默认 auto 通道）：
1. 有 CC 字幕：normalize_timeline 规范化 → raw=CC 全文、segments、
   has_timeline=True、timeline_source="cc"、source="cc_subtitle"、path="cc"；
   corrected 由 LLM 纠错产出（llm_callable 注入，缺则 corrected=raw）
2. 无 CC → download_audio → Gemini 转写（付费级，带句级时间轴）：
   has_timeline=True、timeline_source="gemini"、source="gemini"、path="gemini"；
   整段无可辨识语音时 path="gemini_empty"（合法空稿，不是失败）；
   gemini_client 为 None（缺 NEWAPI_KEY 或装配失败）时跳过该级并记降级原因
3. Gemini 不可用/失败 → 硅基 ASR 兜底（无时间轴）：
   has_timeline=False、timeline_source="none"、source="siliconflow_asr"、
   path="siliconflow_degraded"、degraded=True、degraded_reason 写清
   Gemini 不可用的原因；产出近空垃圾稿时按质量门判失败，不记成功
4. LLM 纠错配置缺失：corrected=raw、correction_skipped=True（供降级必报）

通道选择（CLI ``--channel`` 与调用方共用）：
- auto（默认）：上述兜底链
- cc：仅 CC 字幕，无 CC 直接失败
- siliconflow：跳过 CC 与 Gemini，直接硅基 ASR（显式选择，不算降级）

不装配 GPU/AutoDL 档：本仓明令禁用烧钱档，链路封顶在付费级 Gemini 与
兜底级硅基 ASR。

批量模式：asyncio.Semaphore 并发（默认 6），单条失败不阻断。Gemini 级为
纯 HTTP 请求不占 GPU 槽，concurrency 可由调用方上调至 12-16。
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol, Sequence, runtime_checkable
from uuid import uuid4

from .contracts import TranscriptResult, TranscriptSegment
from .parts.asr_corrector import correct
from .parts.siliconflow_asr import evaluate_transcript_quality
from .parts.timeline import normalize_timeline

logger = logging.getLogger(__name__)

# 类型别名
LLMCallable = Callable[[str, str], Awaitable[str]]
DownloadAudioFn = Callable[..., Awaitable[Any]]
# Gemini ASR 客户端接口的最小化协议（见 GeminiLike），不引入零件包 import
GeminiClient = Any

# 通道取值（CLI --channel 共用）
CHANNEL_AUTO = "auto"                # 默认兜底链：CC → Gemini → 硅基降级
CHANNEL_CC = "cc"                    # 仅 CC 字幕，无 CC 直接失败
CHANNEL_SILICONFLOW = "siliconflow"  # 跳过 CC 与 Gemini，直接硅基 ASR
VALID_CHANNELS = (CHANNEL_AUTO, CHANNEL_CC, CHANNEL_SILICONFLOW)

_LOG_FORMAT = "%(levelname)s %(name)s: %(message)s"


def _ensure_logging() -> None:
    """pipeline 直调（不经过 CLI main）时兜底配置日志。

    root logger 已有 handler 时 ``logging.basicConfig`` 不生效（幂等），
    不会覆盖调用方（CLI/demo/产品层）已配置的日志格式。
    """
    logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT)


# ---------------------------------------------------------------------------
# 依赖协议（测试时注入 mock）
# ---------------------------------------------------------------------------


@runtime_checkable
class AdapterLike(Protocol):
    """pipeline 所需的适配器接口（bili_api 适配器的子集）。"""

    async def get_subtitle(self, video_id: str) -> Any:
        """获取视频字幕，无字幕返回 None。"""
        ...

    async def close(self) -> None:
        """关闭适配器资源。"""
        ...

    async def __aenter__(self) -> Any:
        ...

    async def __aexit__(self, *args: Any) -> None:
        ...


@runtime_checkable
class ASRLike(Protocol):
    """pipeline 所需的 ASR 客户端接口（硅基 ASR 的子集）。"""

    async def transcribe(
        self, file_path: Any, *, model: str | None = None,
        fallback_models: Sequence[str] = (),
    ) -> Any:
        """转写音频文件，返回含 success/text/error 的结果对象。"""
        ...

    async def aclose(self) -> None:
        """关闭 ASR 客户端资源。"""
        ...


@runtime_checkable
class GeminiLike(Protocol):
    """pipeline 所需的 Gemini ASR 客户端接口（gemini_asr.GeminiASR 的子集）。

    transcribe 返回 GeminiASRResult（segments/text/usage/status 等）：
    - status="completed"：正常结果，segments 为句级时间轴（Segment(start,text,end)）
    - status="empty"：整段无可辨识语音（合法结果，不算失败）——
      按既有契约对下游呈现为无可用逐字稿文本，来源如实标记 gemini
    - 失败抛 GeminiASRError 或其子类 GeminiASRFakeSuccessError（防假成功拦截），
      由调用方（pipeline）捕获后降级硅基 ASR
    """

    async def transcribe(
        self, file_path: Any, *, duration_seconds: float | None = None,
    ) -> Any:
        """转写音频文件。duration_seconds 提供时启用防假成功硬校验。"""
        ...

    async def aclose(self) -> None:
        """关闭客户端资源。"""
        ...


# ---------------------------------------------------------------------------
# 统一输出模型
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TranscriptOutput:
    """单条视频转写输出（包装 TranscriptResult + 扩展字段）。

    字段顺序注意：``path`` 紧跟 ``result``，位置参数构造
    ``TranscriptOutput(video_id, result, path)`` 可直接传路径字符串；
    ``correction_skipped`` 等标志位字段放后面。``path`` 默认 ``"failed"``，
    漏传时按失败路径处理（与 pipeline 所有失败分支语义一致）。

    扩展字段：
        video_id: 输入的视频 BV 号。
        path: 实际走的转写路径（"cc" / "gemini" / "gemini_empty" /
            "siliconflow" / "siliconflow_degraded" / "failed"）。
            "gemini_empty" 表示 Gemini 转写完成但整段无可辨识语音
            （空稿，对下游呈现为无可用逐字稿文本，不阻塞后续环节）。
        correction_skipped: LLM 纠错是否被跳过（配置缺失时为 True，此时
            corrected_text 与 raw_text 同值——降级必报的可识别依据）。
        degraded: 是否降级到硅基 ASR（Gemini 不可用/失败时为 True）。
        degraded_reason: 降级原因（Gemini 不可用的原因字符串）。
        aid/cid/subtitle_url: 字幕来源可回溯字段（CC 字幕路径从字幕段透传；
            ASR 路径无字幕来源，保持空串）。
    """

    video_id: str
    result: TranscriptResult
    path: str = "failed"
    correction_skipped: bool = False
    degraded: bool = False
    degraded_reason: str = ""
    aid: str = ""
    cid: str = ""
    subtitle_url: str = ""
    # 转写耗时明细（秒）：仅 ASR 路径填充，CC 路径保持 0.0
    download_seconds: float = 0.0
    gemini_seconds: float = 0.0
    audio_size_mb: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        d = self.result.to_dict()
        d["video_id"] = self.video_id
        d["path"] = self.path
        d["correction_skipped"] = self.correction_skipped
        d["degraded"] = self.degraded
        d["degraded_reason"] = self.degraded_reason
        d["aid"] = self.aid
        d["cid"] = self.cid
        d["subtitle_url"] = self.subtitle_url
        d["download_seconds"] = self.download_seconds
        d["gemini_seconds"] = self.gemini_seconds
        d["audio_size_mb"] = self.audio_size_mb
        return d


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------


def _segments_to_text(segments: list[Any]) -> str:
    """将字幕段列表拼接为纯文本。"""
    return "\n".join(seg.text for seg in segments)


def _audio_size_mb(audio_path: Any) -> float:
    """获取音频文件大小（MB），不可读时返回 0.0。"""
    try:
        return Path(audio_path).stat().st_size / (1024 * 1024)
    except OSError:
        return 0.0


def _apply_correction(
    result: TranscriptResult,
    llm_callable: LLMCallable | None,
) -> bool:
    """同步设置 corrected_text（不调 LLM，仅设默认值）；返回 correction_skipped。

    异步纠错由 _apply_correction_async 完成；此函数仅处理 LLM 缺失时的降级。
    """
    if llm_callable is None:
        result.corrected_text = result.raw_text
        return True
    return False


async def _apply_correction_async(
    result: TranscriptResult,
    llm_callable: LLMCallable,
    video_id: str,
) -> None:
    """异步调用纠错器，将结果写入 result.corrected_text。"""
    correction = await correct(result.raw_text, llm_callable)
    result.corrected_text = correction.corrected_text
    if correction.error:
        logger.warning("纠错失败 %s: %s", video_id, correction.error)


def _failed_output(
    video_id: str,
    error: str,
    *,
    source: str = "siliconflow_asr",
    degraded: bool = False,
    degraded_reason: str = "",
) -> TranscriptOutput:
    """构造统一的失败结果（各失败分支共用，避免字段漏填）。"""
    return TranscriptOutput(
        video_id=video_id,
        result=TranscriptResult(
            raw_text="",
            segments=[],
            source=source,
            has_timeline=False,
            timeline_source="none",
            status="failed",
            error=error,
        ),
        correction_skipped=True,
        path="failed",
        degraded=degraded,
        degraded_reason=degraded_reason,
    )


# ---------------------------------------------------------------------------
# 核心 pipeline
# ---------------------------------------------------------------------------


async def transcribe_video(
    video_id: str,
    *,
    adapter: AdapterLike,
    cookie: str = "",
    download_audio_fn: DownloadAudioFn | None = None,
    asr_client: ASRLike | None = None,
    llm_callable: LLMCallable | None = None,
    gemini_client: GeminiClient | None = None,
    audio_output_dir: Path | None = None,
    channel: str = CHANNEL_AUTO,
) -> TranscriptOutput:
    """转写单个视频。

    兜底链（默认 auto 通道）：CC 字幕 → Gemini → 硅基 ASR（降级）。

    Args:
        video_id: 视频 BV 号。
        adapter: 平台适配器（bili_api 适配器或测试 mock）。
        cookie: Cookie 字符串，注入音频下载。
        download_audio_fn: 音频下载函数（异步）。为 None 时无法走 ASR 路径。
        asr_client: 硅基 ASR 客户端。为 None 时无法走硅基兜底。
        llm_callable: LLM 纠错 callable。为 None 时 corrected=raw。
        gemini_client: Gemini ASR 客户端（付费级）。为 None 或配置缺失时
            跳过 Gemini 级（行为与旧版一致）。Gemini 级为纯 HTTP 请求不占
            GPU 槽，并发上限由调用方信号量决定。
        audio_output_dir: 音频文件输出目录。为 None 时使用临时目录。
        channel: 转写通道（auto/cc/siliconflow），见模块级 CHANNEL_* 常量。
            - auto: 默认兜底链（CC → Gemini → 硅基降级）
            - cc: 仅 CC 字幕，无 CC 直接失败（status="failed"）
            - siliconflow: 跳过 CC 与 Gemini，直接硅基 ASR

    Returns:
        TranscriptOutput 统一结果。

    Raises:
        ValueError: channel 取值非法。
    """
    if channel not in VALID_CHANNELS:
        raise ValueError(
            f"未知转写通道: {channel}（可选: {'/'.join(VALID_CHANNELS)}）"
        )
    _ensure_logging()

    # 1. 尝试获取 CC 字幕
    subtitle_segments = None
    try:
        subtitle_segments = await adapter.get_subtitle(video_id)
    except Exception as exc:
        logger.warning("获取字幕失败 %s: %s", video_id, exc)

    if subtitle_segments and channel in (CHANNEL_AUTO, CHANNEL_CC):
        return await _transcribe_from_cc(
            video_id, subtitle_segments, llm_callable
        )

    # 无 CC（或指定了不走 CC 的通道）→ ASR 路径
    if channel == CHANNEL_CC:
        return _failed_output(video_id, "指定通道 cc，但视频无 CC 字幕")
    if channel == CHANNEL_SILICONFLOW:
        # 直接硅基：不传 Gemini 客户端（显式通道选择，不走降级语义）
        return await _transcribe_from_asr(
            video_id, cookie, download_audio_fn, asr_client,
            llm_callable, audio_output_dir, gemini_client=None,
            gemini_expected=False,
        )

    # 默认 auto 通道
    return await _transcribe_from_asr(
        video_id, cookie, download_audio_fn, asr_client,
        llm_callable, audio_output_dir, gemini_client=gemini_client,
        gemini_expected=True,
    )


async def _transcribe_from_cc(
    video_id: str,
    subtitle_segments: list[Any],
    llm_callable: LLMCallable | None,
) -> TranscriptOutput:
    """从 CC 字幕构建转写结果。

    normalize_timeline 规范化时间轴。任一段无效则整体降级为无时间轴，
    但文本内容仍保留。
    """
    normalized = normalize_timeline(subtitle_segments)

    if normalized:
        raw_text = _segments_to_text(normalized)
        result = TranscriptResult(
            raw_text=raw_text,
            segments=normalized,
            source="cc_subtitle",
            has_timeline=True,
            timeline_source="cc",
            status="completed",
        )
    else:
        # normalize 失败 → 降级为无时间轴，但保留文本
        raw_text = _segments_to_text(subtitle_segments) if subtitle_segments else ""
        result = TranscriptResult(
            raw_text=raw_text,
            segments=[],
            source="cc_subtitle",
            has_timeline=False,
            timeline_source="none",
            status="completed",
        )
        logger.info("CC 字幕时间轴规范化失败 %s，降级为无时间轴", video_id)

    # LLM 纠错
    correction_skipped = _apply_correction(result, llm_callable)
    if not correction_skipped:
        await _apply_correction_async(result, llm_callable, video_id)

    # 字幕来源可回溯字段：从原始字幕段透传（normalize 重建的段不带 meta，
    # 故取原始列表首段）
    first_seg = subtitle_segments[0] if subtitle_segments else None
    return TranscriptOutput(
        video_id=video_id,
        result=result,
        correction_skipped=correction_skipped,
        path="cc",
        aid=getattr(first_seg, "aid", "") or "",
        cid=getattr(first_seg, "cid", "") or "",
        subtitle_url=getattr(first_seg, "subtitle_url", "") or "",
    )


def _remove_temp_dir(path: Path) -> None:
    """尽力整树清理自建临时目录（真实口径：不保证零残留）。

    删除失败/删不干净时只记告警（Windows 下后台 yt-dlp/ffmpeg 子进程经
    asyncio.to_thread 运行、仍占用文件时是典型原因），不阻断主流程；
    CancelledError 属于 BaseException，不在本函数捕获范围内，任务取消
    继续向上传播，不会被吞。
    """
    try:
        shutil.rmtree(path, ignore_errors=True)
        leftover = path.exists()
    except OSError:
        leftover = True
    if leftover:
        logger.warning(
            "临时目录清理后仍有残留（可能被后台 yt-dlp/ffmpeg 占用，稍后释放）: %s",
            path,
        )


async def _transcribe_from_asr(
    video_id: str,
    cookie: str,
    download_audio_fn: DownloadAudioFn | None,
    asr_client: ASRLike | None,
    llm_callable: LLMCallable | None,
    audio_output_dir: Path | None,
    gemini_client: GeminiClient | None = None,
    gemini_expected: bool = False,
) -> TranscriptOutput:
    """从 ASR 转写构建结果（无 CC 字幕路径）。

    兜底链：download_audio → Gemini（付费级）→ 硅基 ASR（兜底，无时间轴）。
    Gemini 成功返回带时间轴结果；Gemini 失败/不可用（``gemini_expected=True``
    且客户端为 None，通常缺 NEWAPI_KEY）降级硅基，并在输出里写清
    ``degraded`` / ``degraded_reason``（降级必报）。

    临时音频目录治理：调用方明确传入 ``audio_output_dir`` 时不清理（目录
    归属调用方，音频文件可保留）；pipeline 自建外层临时目录
    （``transcript_*``）时，无论成功、失败、还是任务被取消，都在 ``finally``
    里尽力整树清理（见 ``_remove_temp_dir``）。
    """
    # 批量并发下同 BV 会共用 audio_output_dir，必须每任务唯一子目录防撞文件（WinError 32）
    base_dir = audio_output_dir or Path(tempfile.mkdtemp(prefix="transcript_"))
    audio_dir = base_dir / f"{video_id}_{uuid4().hex[:8]}"
    try:
        audio_dir.mkdir(parents=True, exist_ok=True)
        return await _transcribe_from_asr_impl(
            video_id, audio_dir, cookie, download_audio_fn, asr_client,
            llm_callable, gemini_client, gemini_expected,
        )
    finally:
        if audio_output_dir is None:
            _remove_temp_dir(base_dir)


async def _transcribe_from_asr_impl(
    video_id: str,
    audio_dir: Path,
    cookie: str,
    download_audio_fn: DownloadAudioFn | None,
    asr_client: ASRLike | None,
    llm_callable: LLMCallable | None,
    gemini_client: GeminiClient | None = None,
    gemini_expected: bool = False,
) -> TranscriptOutput:
    """ASR 路径主体（音频下载到 ``audio_dir``，临时目录生命周期由外层管理）。

    兜底链：Gemini（付费级，带句级时间轴）→ 硅基 ASR（兜底，无时间轴）。
    """
    # 检查 ASR 依赖：需要音频下载器 + 至少一个转写出口（Gemini / 硅基）
    if download_audio_fn is None or (
        asr_client is None and gemini_client is None
    ):
        return _failed_output(
            video_id,
            "无 CC 字幕且 ASR 未配置（需要音频下载器和至少一个转写出口："
            "Gemini / 硅基 ASR）",
        )

    url = f"https://www.bilibili.com/video/{video_id}"

    # 音频下载（计时：区分下载耗时与后续识别耗时）
    dl_start = time.monotonic()
    try:
        audio_result = await download_audio_fn(url, audio_dir, cookie=cookie)
    except Exception as exc:
        return _failed_output(
            video_id, f"音频下载异常: {type(exc).__name__}: {exc}"
        )
    dl_elapsed = time.monotonic() - dl_start

    if not audio_result.success:
        return _failed_output(
            video_id, f"音频下载失败: {audio_result.error}"
        )

    # --- 尝试 Gemini 转写（付费级，带句级时间轴） ---
    # 时长接线：下载结果携带视频时长（audio_result.duration，来自视频元数据）。
    # 提供时长时 Gemini 的防假成功硬校验才生效；拿不到则传 None，校验自动
    # 降级为跳过（零件已支持）。
    audio_path = audio_result.local_path
    audio_mb = _audio_size_mb(audio_path)
    duration_seconds = getattr(audio_result, "duration", None)
    gemini_reason = ""
    if gemini_client is not None:
        gem_start = time.monotonic()
        logger.warning(
            "付费提示 %s：无 CC 字幕，走 Gemini 转写（付费级，约几分钱/条）",
            video_id,
        )
        try:
            gemini_out = await _transcribe_from_gemini(
                video_id, audio_path, gemini_client, duration_seconds,
                llm_callable,
            )
        except Exception as exc:
            # Gemini 失败（含防假成功拦截、超时、重试耗尽）→ 中文日志后
            # 降级硅基；兜底语义保持不变
            gem_elapsed = time.monotonic() - gem_start
            gemini_reason = f"Gemini 转写失败: {type(exc).__name__}: {exc}"
            logger.warning(
                "Gemini 转写失败 %s（降级硅基 ASR，耗时 %.1fs）: %s",
                video_id, gem_elapsed, exc,
            )
            logger.info(
                "转写耗时明细(含降级): bvid=%s, 下载=%.1fs, Gemini识别=%.1fs(失败), "
                "音频=%.1fMB",
                video_id, dl_elapsed, gem_elapsed, audio_mb,
            )
        else:
            gem_elapsed = time.monotonic() - gem_start
            if gemini_out is not None:
                gemini_out.download_seconds = dl_elapsed
                gemini_out.gemini_seconds = gem_elapsed
                gemini_out.audio_size_mb = audio_mb
                logger.info(
                    "转写耗时明细: bvid=%s, 下载=%.1fs, Gemini识别=%.1fs, "
                    "音频=%.1fMB",
                    video_id, dl_elapsed, gem_elapsed, audio_mb,
                )
                return gemini_out
    elif gemini_expected:
        # auto 通道却没有 Gemini 客户端：缺 NEWAPI_KEY 或装配失败。
        # 这不是静默跳过——记降级原因，随产物与 stdout 汇总一起报出来。
        gemini_reason = "Gemini 转写未装配（缺 NEWAPI_KEY 或装配失败）"
        logger.warning(
            "无 CC 字幕且 Gemini 未装配 %s：%s（降级硅基 ASR，无句级时间轴）",
            video_id, gemini_reason,
        )

    # --- 硅基 ASR 兜底（无时间轴） ---
    if asr_client is None:
        error_msg = (
            f"硅基 ASR 未配置，且{gemini_reason}"
            if gemini_reason
            else "无 CC 字幕且硅基 ASR 未配置"
        )
        return _failed_output(
            video_id,
            error_msg,
            degraded=bool(gemini_reason),
            degraded_reason=gemini_reason,
        )

    try:
        asr_result = await asr_client.transcribe(audio_result.local_path)
    except Exception as exc:
        return _failed_output(
            video_id,
            f"ASR 转写异常: {type(exc).__name__}: {exc}",
            degraded=bool(gemini_reason),
            degraded_reason=gemini_reason,
        )

    if not asr_result.success:
        return _failed_output(
            video_id,
            f"ASR 转写失败: {asr_result.error}",
            degraded=bool(gemini_reason),
            degraded_reason=gemini_reason,
        )

    raw_text = asr_result.text
    # 垃圾稿质量门（硅基公共 API）：硅基产出近空稿（音乐主导/乱码）判不可用，
    # 如实标记为失败（下游出降级卡），不记成功——音乐视频近空稿被误记成功的
    # 根因就在只查 success 没查质量。
    ok, reason = evaluate_transcript_quality(raw_text, duration_seconds)
    if not ok:
        return _failed_output(
            video_id,
            f"ASR 转写产出垃圾稿: {reason}",
            degraded=bool(gemini_reason),
            degraded_reason=gemini_reason,
        )

    # corrected_text 默认与 raw_text 同值（无 LLM 纠错时为最终对外文本；
    # 若 LLM 异步纠错有覆盖，则在下方 _apply_correction_async 阶段再覆写）
    result = TranscriptResult(
        raw_text=raw_text,
        corrected_text=raw_text,
        source="siliconflow_asr",
        has_timeline=False,
        timeline_source="none",
        status="completed",
    )

    correction_skipped = _apply_correction(result, llm_callable)
    if not correction_skipped:
        await _apply_correction_async(result, llm_callable, video_id)
    # 兜底闸：若 LLM 纠错异常或返回空字符串导致 corrected_text 为空，
    # 降级为 raw_text，保证下游读取字段时一定能拿到非空内容
    if not (result.corrected_text or "").strip():
        result.corrected_text = result.raw_text

    path = "siliconflow_degraded" if gemini_reason else "siliconflow"
    return TranscriptOutput(
        video_id=video_id,
        result=result,
        correction_skipped=correction_skipped,
        path=path,
        degraded=bool(gemini_reason),
        degraded_reason=gemini_reason,
    )


async def _transcribe_from_gemini(
    video_id: str,
    audio_path: Any,
    gemini_client: GeminiClient,
    duration_seconds: float | None,
    llm_callable: LLMCallable | None,
) -> TranscriptOutput | None:
    """从 Gemini 转写构建结果（带句级时间轴）。

    Gemini 客户端返回 GeminiASRResult：
    - status="completed"：正常结果，segments 为句级时间轴
      （Segment(start,text,end)），source/timeline_source 标记为 "gemini"；
      partial=True 时为切片部分失败容忍产出（成功段拼接，缺段见 missing_ranges）
    - status="empty"：整段无可辨识语音。对下游呈现为无可用逐字稿文本
      （raw_text=""、segments=[]、has_timeline=False），结果里如实标记来源
      gemini、path="gemini_empty"——「空稿」语义与转写失败时的空结果一致，
      不阻塞后续环节。

    返回 None 表示「该级跳过/无法产出」，由调用方决定降级。除异常外，本函数
    不抛错：所有失败（含防假成功拦截）都会落到异常，由调用方统一捕获后降级。
    """
    gemini_result = await gemini_client.transcribe(
        audio_path, duration_seconds=duration_seconds,
    )

    if getattr(gemini_result, "status", "") == "empty":
        logger.info("Gemini 转写为空稿 %s（无可辨识语音）", video_id)
        return TranscriptOutput(
            video_id=video_id,
            result=TranscriptResult(
                raw_text="",
                segments=[],
                source="gemini",
                has_timeline=False,
                timeline_source="none",
                status="completed",
                error="Gemini 转写结果为空（无可辨识语音）",
            ),
            correction_skipped=True,
            path="gemini_empty",
        )

    # 正常结果：Gemini 句级时间轴 → 本地契约
    segments = [
        TranscriptSegment(start=s.start, end=s.end, text=s.text)
        for s in (getattr(gemini_result, "segments", None) or [])
    ]
    result = TranscriptResult(
        raw_text=getattr(gemini_result, "text", "")
        or "\n".join(s.text for s in segments),
        segments=segments,
        source="gemini",
        has_timeline=True,
        timeline_source="gemini",
        status="completed",
        # 切片部分失败信息（partial 稿）透传：失败段占比≤50%（容忍阈值）时
        # 客户端用成功段拼接出稿，不再整体抛错；非切片路径四字段保持默认值
        partial=bool(getattr(gemini_result, "partial", False)),
        missing_ranges=list(getattr(gemini_result, "missing_ranges", None) or []),
        failed_chunks=int(getattr(gemini_result, "failed_chunks", 0) or 0),
        total_chunks=int(getattr(gemini_result, "total_chunks", 0) or 0),
    )

    # 注意：Gemini 级不做规则垃圾稿拦截。Gemini 自带音乐/人声区分：纯音乐诚实
    # 返回空稿（status="empty" 已在上面处理），有台词正确转写；规则质量门对
    # Gemini 产出误伤（音乐符号高占比被误判）。故此处不调用，硅基级保留拦截。

    correction_skipped = _apply_correction(result, llm_callable)
    if not correction_skipped:
        await _apply_correction_async(result, llm_callable, video_id)

    if getattr(gemini_result, "partial", False):
        logger.info(
            "Gemini 转写成功 %s: 句数=%d 时长=%.1fs（部分稿：缺 %d 段）",
            video_id, len(segments), duration_seconds or 0.0,
            int(getattr(gemini_result, "failed_chunks", 0) or 0),
        )
    else:
        logger.info(
            "Gemini 转写成功 %s: 句数=%d 时长=%.1fs",
            video_id, len(segments), duration_seconds or 0.0,
        )
    return TranscriptOutput(
        video_id=video_id,
        result=result,
        correction_skipped=correction_skipped,
        path="gemini",
    )


# ---------------------------------------------------------------------------
# 批量转写
# ---------------------------------------------------------------------------


async def transcribe_batch(
    video_ids: list[str],
    *,
    adapter: AdapterLike,
    cookie: str = "",
    concurrency: int = 6,
    download_audio_fn: DownloadAudioFn | None = None,
    asr_client: ASRLike | None = None,
    llm_callable: LLMCallable | None = None,
    gemini_client: GeminiClient | None = None,
    audio_output_dir: Path | None = None,
    channel: str = CHANNEL_AUTO,
) -> list[TranscriptOutput]:
    """批量转写视频，asyncio.Semaphore 并发控制，单条失败不阻断。

    Args:
        video_ids: 视频 BV 号列表。
        adapter: 共享的平台适配器。
        cookie: Cookie 字符串。
        concurrency: 最大并发数，默认 6。Gemini 级为纯 HTTP 请求不占 GPU 槽，
            在 Gemini 已接入的链路里可由调用方上调至 12-16。
        download_audio_fn: 音频下载函数。
        asr_client: 硅基 ASR 客户端。
        llm_callable: LLM 纠错 callable。
        gemini_client: Gemini ASR 客户端（付费级）。为 None 或配置缺失时
            跳过 Gemini 级（行为与旧版一致）。
        audio_output_dir: 音频文件输出目录。
        channel: 转写通道（auto/cc/siliconflow），透传 transcribe_video。

    Returns:
        TranscriptOutput 列表，顺序与输入一致。
    """
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def _one(vid: str) -> TranscriptOutput:
        async with semaphore:
            try:
                return await transcribe_video(
                    vid,
                    adapter=adapter,
                    cookie=cookie,
                    download_audio_fn=download_audio_fn,
                    asr_client=asr_client,
                    llm_callable=llm_callable,
                    gemini_client=gemini_client,
                    audio_output_dir=audio_output_dir,
                    channel=channel,
                )
            except Exception as exc:
                logger.error("转写异常 %s: %s", vid, exc)
                return TranscriptOutput(
                    video_id=vid,
                    result=TranscriptResult(
                        raw_text="",
                        status="failed",
                        error=f"转写异常: {type(exc).__name__}: {exc}",
                    ),
                    correction_skipped=True,
                    path="failed",
                )

    tasks = [_one(vid) for vid in video_ids]
    return await asyncio.gather(*tasks)


# ---------------------------------------------------------------------------
# 输入解析辅助
# ---------------------------------------------------------------------------


def resolve_video_ids(raw_inputs: list[str]) -> list[str]:
    """从原始输入列表解析 BV 号列表（b23 短链跳过，不解析）。

    跨任务模块（bili_tools.parser）按契约函数内惰性 import：本包在兄弟模块
    未就位时也能被导入，单测不必等待合并。

    Args:
        raw_inputs: 原始输入字符串列表（BV 号、URL 或 b23 短链）。

    Returns:
        解析出的 BV 号列表；跳过空行、``#`` 注释行、b23 短链与无法识别的行。
    """
    from ._deps import load_b23_matcher, load_video_id_parser

    is_b23_link = load_b23_matcher()
    parse_video_id = load_video_id_parser()

    result: list[str] = []
    for raw in raw_inputs:
        raw = raw.strip()
        if not raw or raw.startswith("#"):
            continue
        if is_b23_link(raw):
            logger.warning("跳过 b23 短链（不支持）: %s", raw)
            continue
        vid = parse_video_id(raw)
        if vid:
            result.append(vid)
        else:
            logger.warning("无法识别的视频输入: %s", raw)
    return result
