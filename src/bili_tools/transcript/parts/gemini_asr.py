"""Gemini 语音转写（ASR）异步客户端（付费级）。

通过 NewAPI 网关的 OpenAI 兼容端点 ``/v1/chat/completions`` 调用
``gemini-3.8-flash`` 模型，把本地音频文件逐句转成带时间码的逐字稿：
音频以 ``image_url`` 块承载 ``data:audio/*;base64,...`` 的形式发送，
由网关把 base64 音频透传为 Gemini 侧的 ``inline_data`` 音频。

2026-09-05 适配说明：早期版本用 OpenAI 标准的 ``input_audio`` 块在
NewAPI 网关会被静默丢字节（实测 20 秒音频 prompt_tokens 仅 21，相当于
只有纯文本指令量），转写级「防假成功」校验全部拦截。改用 ``image_url``
承载真实 MIME 的 data URL 后网关才把音频真正送进 Gemini（20 秒音频
prompt_tokens 521，模型能正确区分纯音调与人声）——网关只认 ``image_url``
承载真实 MIME 的 data URL。

本零件必须自带「防假成功」校验：虽然当前块格式已能让音频真进模型，
仍按 ``prompt_tokens >= 文本指令 token + 时长秒 × 32 × 0.5``（容差 50%）
校验音频量是否在合理区间——实测 image_url 承载的音频 token 率约 24.5/s，
远高于有效下限 15.2/s，校验照常通过；不满足即抛错，绝不把假稿当成功。

长音频自动切片（默认 180 秒一段）与非兼容格式转码需要 ffmpeg / ffprobe：
可用环境变量 ``BILI_TRANSCRIBE_FFMPEG`` 指定 ffmpeg 路径；取不到 ffmpeg
时切片/转码会如实失败（抛错后由调用方降级到硅基 ASR），不静默出半截稿。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import httpx

logger = logging.getLogger("gemini_asr")

# ---------------------------------------------------------------------------
# 默认配置
# ---------------------------------------------------------------------------

DEFAULT_API_KEY_ENV = "NEWAPI_KEY"
DEFAULT_BASE_URL_ENV = "NEWAPI_BASE"
DEFAULT_BASE_URL = "http://127.0.0.1:3000/v1"
# GEMINI_ASR_MODEL：Gemini 语音转写模型名，默认 gemini-3.8-flash。
DEFAULT_MODEL = "gemini-3.8-flash"
DEFAULT_MODEL_ENV = "GEMINI_ASR_MODEL"

# 请求超时（v0.1.3 起分项设置）：connect/read/write/pool 各自独立，可配；
# write 放宽到 1800s（长音频上传），不设 total 封顶，避免单一 600s 同时卡住
# write 与 total 导致长音频上传被整体 413/超时（生产实测原因）。
DEFAULT_TIMEOUT = 600.0  # 兼容旧名：分项模式下作为 connect/read/pool 默认值
DEFAULT_TIMEOUT_WRITE = 1800.0
DEFAULT_TIMEOUT_READ = 600.0
DEFAULT_TIMEOUT_CONNECT = 600.0
DEFAULT_TIMEOUT_POOL = 600.0

# 提示词（主 Agent 定稿，逐字入代码，不得改动）
SYSTEM_PROMPT = "你是专业的语音转写引擎，负责把用户提供的音频逐句转成带时间码的逐字稿。严禁编造音频中不存在的语音内容。"
USER_PROMPT = (
    "请转写以下音频，规则：1) 逐句转写，每行严格以 [mm:ss] 开头表示该句起始时间；"
    "2) 时间码连续递增并覆盖整段音频；3) 保留口语原貌，不润色、不省略、不总结，"
    "非中文内容按原文转写；4) 只输出转写本身，不要任何解释；"
    "5) 先听清音频是否有人声语音：若整段都无可辨识的人声语音（纯音乐、纯环境音、"
    "静音等），只输出一行：[00:00] （无可辨识语音）；宁可输出空稿也绝不编造。"
)

# Gemini 音频计费折算：官方理论 1 秒音频 ≈ 32 tokens；2026-09-05 经 NewAPI
# 网关实测两点（20s→音频约 500、60s→约 1500，gemini-3.8-flash image_url
# 承载）精确为 25 tokens/s，与 3.7 时代生产日志反推一致（34s 实测 1033
# = 文本约 182 + 音频约 851）。
AUDIO_TOKENS_PER_SECOND = 25

# 开箱即用：文本指令 token + 音频 token×容差系数，两者都要满足
# 文本指令 token 实测校准：生产 prompt 实测约 182（3.7 时代生产失败日志与
# 3.8 探测一致），理论值 512 严重高估——叠加音频率高估后短视频（<31s）
# 会被下限公式误杀；取 256 留 40% 余量防 prompt 微调。
_TEXT_INSTRUCTION_TOKENS = 256
_AUDIO_TOLERANCE_FACTOR = 0.5
# v0.2.0 防假成功校验相对容差：prompt_tokens 达到理论下限的 95% 即放行。
# 修复边界误杀：34s 音频理论下限 1056，实测 1033 仅差 23 token 被拦（音频
# 确实进模型）；仍拦远低于下限的真假成功（如文本量级 40-50 token）。
_PROMPT_TOKENS_BOUND_TOLERANCE = 0.95

# 默认 max_tokens 随时长自适应：4096 + 时长秒×12，封顶 65536
_TOKENS_PER_SECOND_OUTPUT = 12
_DEFAULT_MAX_OUTPUT_TOKENS = 65536

# 重试：429/5xx/网络异常 指数退避，最多 3 次（2s/8s/20s）
DEFAULT_MAX_RETRIES = 3
_RETRY_DELAYS = (2.0, 8.0, 20.0)

# v0.1.3 长音频自动切片：
# - 分段识别后对「全局时间码单调性」做复验；若仍非递增，剔除乱序坏句后
#   再复验一次仍失败才整体判失败（局部修复）
_MAX_MONOTONIC_FIX_ITERATIONS = 1
# - 分段校验失败后的参变重试次数（temperature=0.0/1.0 两次）
_MAX_PARAM_RETRY_ATTEMPTS = 2
# - 切段时长（秒）：超过则自动切片，默认 180s（v0.3.0：600→180，4-8 分钟
#   长尾视频切 2-3 段并行识别，单条从 ~44s 压到 ~22s）
DEFAULT_CHUNK_SECONDS = 180.0
# - 分段识别并发上限，默认 4（并发编排由本零件内部提供，不经工具层）
DEFAULT_MAX_CHUNK_CONCURRENCY = 4
# - v0.2.0 切片部分失败容忍阈值：成功段占总段数的比例 ≥ 该值（默认 50%）
#   时，不再整体抛错，改用成功段拼接出稿（partial=True + missing_ranges）；
#   低于该值维持原失败行为（抛 GeminiASRChunkError，由调用方降级硅基 ASR）
DEFAULT_CHUNK_PARTIAL_TOLERANCE = 0.5

# v0.1.3 切片 ffprobe 探测回退值：探测失败/不可用时视为切段数未知（整段单发，
# 由调用方防假成功校验或单段错误兜底），绝不误算时长
_UNKNOWN_DURATION = -1.0

# 切片 ffprobe 探测 / ffmpeg 切片子进程超时
_FFPROBE_TIMEOUT = 15.0
_FFMPEG_CHUNK_TIMEOUT = 600.0

# end 估算：末段用 max(前一句 end_span, 1.0)；不用默认值以免作弊
_DEFAULT_LAST_SPAN = 1.0

# 音频格式归一：mime → OpenAI input_audio 的 format 取值
_AUDIO_FORMAT_BY_MIME = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/x-mp3": "mp3",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/aac": "m4a",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/vnd.wave": "wav",
}

# ffmpeg 转码目标：统一转 mp3（与 mp3 直接发送同一语义）
_TRANSCODE_EXT = ".mp3"

# 把内部用的简写格式名映射成网关/模型侧认的 MIME。
# 2026-09-05 实测：通过 NewAPI 网关直发 OpenAI 兼容的 ``input_audio`` 块
# 会被网关静默丢字节（prompt_tokens 仅含文本指令量），而 ``image_url`` 块
# 承载 ``data:audio/*;base64,...`` 时网关才会把音频真正送进 Gemini。
# 所以这里只用来生成 mime 字符串，不再作为 ``input_audio.format`` 字段。
_AUDIO_MIME_BY_FORMAT = {
    "mp3": "audio/mp3",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
    "ogg": "audio/ogg",
    "flac": "audio/flac",
}

# v0.1.3：转码/切片输出码率默认 48kbps（原 96k 改 48k）。
# v0.3.1：码率 48k→32k（用户拍板，服务器实测 3 条真实视频体积省 33%，
# 识别质量与 48k 无系统性差异，长视频每条净省约 9 秒上传时间）。
# 32k 是音频转写用途的体积与清晰度平衡点，整包体积更小、不再触碰
# 上游 413 上限。用户已于 2026-08 拍板默认 32k。
# DEFAULT_AUDIO_BITRATE：ffmpeg 转码码率，默认 32k（用户拍板）。非 env，改代码常量。
DEFAULT_AUDIO_BITRATE = "32k"

# 匹配 "[mm:ss] 文本"
_TIMECODE_RE = re.compile(r"^\s*\[(\d{1,2}):(\d{2})\]\s*(.*)$")


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class GeminiASRError(Exception):
    """Gemini ASR 客户端初始化或请求失败。"""


class GeminiASRFakeSuccessError(GeminiASRError):
    """防假成功校验失败：响应像是成功了，但证据表明音频没进模型。"""

    def __init__(self, message: str, *, usage: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.usage = usage or {}


class GeminiASRRequestError(GeminiASRError):
    """请求层失败（HTTP 非 200 / 网络异常 / 指数退避耗尽）。

    v0.1.3 起与「校验层失败」区分：请求层失败不做换参重试
    （换参数不会解决 400/网络问题），只有校验层失败才换参重试。
    """


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Segment:
    """单句话转写结果。"""

    start: float  # 句起始时间（秒）
    text: str
    end: float | None = None  # 句结束时间（秒）；末段缺省估算，可为 None

    def to_dict(self) -> dict[str, Any]:
        return {"start": self.start, "text": self.text, "end": self.end}


@dataclass(frozen=True, slots=True)
class GeminiASRResult:
    """转写结果：句级时间轴 + 拼接全文 + 用量 + 状态。

    v0.2.0（加法演进）新增 partial 相关字段（均带默认值，旧调用不受影响）：
        partial: 切片场景存在整段失败但成功率达标时 True（部分稿），
            否则 False（完整）。整段单发恒为 False。
        missing_ranges: 缺失时间段列表（人话可读），元素为 ``{start, end}``
            秒；partial=True 才有内容，否则空列表。
        failed_chunks / total_chunks: 切片失败段数 / 总段数；非切片场景为 0。
    """

    segments: list[Segment]
    text: str
    usage: dict[str, Any]  # 原样透传的 usage（可能含 reasoning tokens）
    elapsed_seconds: float
    status: str = "completed"  # "completed" | "empty"
    model: str = DEFAULT_MODEL
    duration_seconds: float | None = None
    error: str | None = None
    # v0.2.0 切片部分失败容忍（加法字段，默认值语义=旧行为）
    partial: bool = False
    missing_ranges: list[dict[str, float]] = field(default_factory=list)
    failed_chunks: int = 0
    total_chunks: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "segments": [s.to_dict() for s in self.segments],
            "text": self.text,
            "status": self.status,
            "model": self.model,
            "duration_seconds": self.duration_seconds,
            "elapsed_seconds": self.elapsed_seconds,
            "usage": self.usage,
            "error": self.error,
            "partial": self.partial,
            "missing_ranges": self.missing_ranges,
            "failed_chunks": self.failed_chunks,
            "total_chunks": self.total_chunks,
        }


# ---------------------------------------------------------------------------
# 解析与校验（纯函数，便于离线测试）
# ---------------------------------------------------------------------------

_EMPTY_CLAUSE = "（无可辨识语音）"


def _fmt_sec(value: float) -> str:
    """秒 → [mm:ss] 文案（切片/多段场景错误信息与日志用）。"""
    value = max(0.0, value)
    minutes = int(value // 60)
    seconds = int(value % 60)
    return f"[{minutes:02d}:{seconds:02d}]"


class _ChunkErrorDetail:
    """单段识别失败的明细（记录用，不抛给调用方）。

    Attributes:
        idx: 段序号（从 1 起）。
        start: 段起始时间（秒）。
        end: 段结束时间（秒）。
        step: 失败阶段（\"transcribe\" / \"retry\" / \"fix\"）。
        kind: 失败类型（\"param_retry_exhausted\" 等）。
        message: 中文错误说明。
    """

    __slots__ = ("idx", "start", "end", "step", "kind", "message")

    def __init__(
        self,
        idx: int,
        start: float,
        end: float,
        step: str,
        kind: str,
        message: str,
    ) -> None:
        self.idx = idx
        self.start = start
        self.end = end
        self.step = step
        self.kind = kind
        self.message = message

    def to_dict(self) -> dict[str, Any]:
        return {
            "idx": self.idx,
            "start": self.start,
            "end": self.end,
            "step": self.step,
            "kind": self.kind,
            "message": self.message,
        }


class GeminiASRChunkError(GeminiASRError):
    """切片转写失败：存在单段失败且换参重试后仍失败，整单报错。

    携带全部段的错误明细（``details``），供调用方记录与排查。
    """

    def __init__(
        self,
        message: str,
        *,
        details: Sequence[_ChunkErrorDetail] | None = None,
    ) -> None:
        super().__init__(message)
        self.details: list[dict[str, Any]] = (
            [detail.to_dict() for detail in details] if details else []
        )


def parse_transcript(content: str) -> list[Segment]:
    """把模型返回的逐句文本解析为句级时间轴。

    每行严格以 ``[mm:ss]`` 开头（如 ``[00:34] 你好``）。``mm`` 可是一位数
    或两位数；秒 ``ss`` 严格两位数，非两位数按 ``FormattedValueError`` 处理：
    一律按行正则丢弃（``ValueError``），绝不把伪时间码当有效行。返回的
    segments 按起始时间升序（解析结果天然有序：模型要求连续递增）。
    解析不到任何有效句时返回空列表。
    """
    segments: list[Segment] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _TIMECODE_RE.match(line)
        if not match:
            continue
        minutes = int(match.group(1))
        seconds = int(match.group(2))
        text = match.group(3).strip()
        if not text:
            continue
        if _EMPTY_CLAUSE in text:
            # 纯 empty 句走独立 empty 分支；混在句列表里视为不可用句，
            # 直接丢弃（由调用方决定是否判失败）
            continue
        start = minutes * 60 + seconds
        segments.append(Segment(start=start, text=text))
    return segments


def _estimate_end(segments: list[Segment]) -> None:
    """原地补齐段 end：句 i 的 end 取下一句 start；末段用上一句 span 估算。"""
    for i in range(len(segments) - 1):
        segments[i] = Segment(
            start=segments[i].start,
            end=float(segments[i + 1].start),
            text=segments[i].text,
        )
    if segments:
        previous_span = 1.0
        for i in range(len(segments) - 2, -1, -1):
            if segments[i].end is not None and segments[i + 1].start > 0:
                previous_span = max(1.0, segments[i].end - segments[i].start)
                break
        last = segments[-1]
        segments[-1] = Segment(
            start=last.start,
            end=last.start + previous_span,
            text=last.text,
        )


def is_empty_clause(content: str) -> bool:
    """单行 \"[00:00] （无可辨识语音）\" 视为合法的 empty 结果。"""
    stripped = content.strip()
    if not stripped:
        return False
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if len(lines) != 1:
        return False
    if not lines[0].startswith("[00:00]"):
        return False
    return _EMPTY_CLAUSE in lines[0]


def is_monotonic(segments: list[Segment]) -> bool:
    """时间码单调不降（后一句 start >= 前一句 start）。

    v0.1.3 放宽：允许相邻时间码相等（Gemini 生产实测相邻句时间戳可能重复，
    语义上同一时刻的连续短句合法；仍是修复前的硬失败来源）。
    """
    return all(segments[i].start <= segments[i + 1].start for i in range(len(segments) - 1))


def validate_segments(segments: list[Segment]) -> None:
    """句级时间轴硬校验。

    v0.1.3 起先做局部修复：如果第一遍严格检查发现「存在乱序坏句」
    （时间码非严格递增），剔除坏句后自动复验，剔除后单调（或孤句/空）即
    视为通过——只保留破坏单调性的乱序句，坏句中保留文本。仍失败（剔除后
    依然有乱序、或全为空）才抛 ``GeminiASRError``。

    修复前的旧语义（严格递增、一律失败）被乱序样本出现后废弃；修复思路
    与切片多段拼接场景一致：优先保全段结果，避免整段干净时间轴被个别
    坏句连坐。
    """
    if not segments:
        raise GeminiASRError("转写结果为空：未解析到任何 [mm:ss] 时间码句")
    if is_monotonic(segments):
        return
    bad_indexes = _non_monotonic_indexes(segments)
    if not bad_indexes:
        return
    _repaired = [
        segment for i, segment in enumerate(segments) if i not in bad_indexes
    ]
    if not _repaired:
        raise GeminiASRError("转写时间码非递增：剔除坏句后无可用句，结果不可用")
    if is_monotonic(_repaired):
        return
    logger.warning(
        "转写时间码非递增：剔除 %d 个坏句后仍非递增，结果判失败（坏句起始时间码: %s）",
        len(bad_indexes), sorted(segments[i].start for i in bad_indexes),
    )
    raise GeminiASRError(
        f"转写时间码非递增，结果不可用；已自动剔除 {len(bad_indexes)} 个乱序坏句仍失败"
    )


def _non_monotonic_indexes(segments: list[Segment]) -> set[int]:
    """返回所有破坏严格递增的句下标（用于局部修复剔除）。

    剔除判定：存在更早时间码的句排在它后面。用 `>` 判定（v0.1.3 放宽后
    ``==`` 视为合法，边界处同时间码两句都保留）：
    对每个 i，若存在 j>i 且 start_i > start_j，则 i 为坏句。

    性质：剔除后剩余序列必然单调（每个剩余节点后面都没有更小的节点），
    因此「剔除后仍非递增」只可能发生在剔除后为空时。
    """
    bad: set[int] = set()
    n = len(segments)
    for i in range(n - 1):
        for j in range(i + 1, n):
            if segments[i].start > segments[j].start:
                bad.add(i)
                break
    return bad


def merged_usage(target: dict[str, Any], source: dict[str, Any]) -> None:
    """把一段的 usage 合并累加进总量（切片多段场景）。

    只累加数值型 key（prompt_tokens/completion_tokens/total_tokens 等）；
    reasoning_tokens 若有 detail 子键同样累加。其余非数值 key 原样覆盖。
    """
    for key, value in source.items():
        if isinstance(value, dict):
            if key not in target or not isinstance(target[key], dict):
                target[key] = {}
            merged_usage(target[key], value)
        elif isinstance(value, (int, float)):
            target[key] = target.get(key, 0) + value
        else:
            target[key] = value


async def _run_ffmpeg(
    cmd: Sequence[str], *, timeout: float
) -> tuple[bytes, bytes]:
    """运行 ffmpeg 子进程，返回 (stdout, stderr)；非零返回码抛 ``GeminiASRError``。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise GeminiASRError(f"ffmpeg 启动失败（{exc}），无法执行: {cmd[0]}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        raise GeminiASRError(f"ffmpeg 执行超时（>{timeout:.0f}s）: {cmd[0]}") from exc
    if proc.returncode != 0:
        err_tail = (stderr or b"").decode("utf-8", errors="replace")[-300:]
        raise GeminiASRError(f"ffmpeg 执行失败（rc={proc.returncode}）: {err_tail}")
    return stdout or b"", stderr or b""


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


class GeminiASR:
    """Gemini 语音转写异步客户端（并发安全）。

    单个实例可被多个协程共享调用 ``transcribe``；实例的会话/请求状态在
    ``transcribe`` 内部是局部的，实例字段只读。构造时允许注入外部
    ``httpx.AsyncClient`` 便于离线测试替身。日志与异常信息不包含 API key 明文。

    Args:
        api_key: API Key。为 ``None`` 时从环境变量 ``NEWAPI_KEY`` 读取。
        base_url: 调用基址，默认环境变量 ``NEWAPI_BASE`` 或
            ``http://127.0.0.1:3000/v1``。调用端点拼 ``/chat/completions``。
        model: 模型名，默认 ``gemini-3.8-flash``，可用环境变量
            ``GEMINI_ASR_MODEL`` 覆盖。
        timeout: 兼容旧参数（v0.1.3 前）：只传它时作为 connect/read/write/pool
            的统一值。与任一 ``*_timeout`` 同时给时，各自独立的项优先。
        timeout_write: write 超时秒数，默认 1800（长音频上传不再被单一 600s
            同时卡住 write 与 total）。
        timeout_read: read 超时秒数，默认 600。
        timeout_connect: connect 超时秒数，默认 600。
        timeout_pool: 连接池等待超时秒数，默认 600。不设 total 封顶。
        max_tokens: 输出上限，默认随时长自适应（见 ``build_payload``）。
        max_retries: 429/5xx/网络异常 指数退避最多重试次数，默认 3。
        param_retries: 校验失败（如时间码非递增）后换参重试次数，默认 2
            （temperature 0.0/1.0 各一次；不支持变参时原样重发）。
        chunk_seconds: 时长超过该秒数（默认 180）自动切片转写，逐段识别后
            偏移拼接；None 表示不切片（整段单发，旧行为）。v0.3.0 默认值
            从 600 降为 180（4-8 分钟长尾视频切 2-3 段并行识别）。
        max_chunk_concurrency: 分段识别并发上限，默认 4。
        chunk_partial_tolerance: 切片部分失败容忍阈值（v0.2.0）：成功段比例
            ≥ 该值（默认 0.5）时不再整体抛错，改用成功段拼接出稿（
            partial=True + missing_ranges）；低于该值维持原失败行为（抛错
            降级）。传 None 表示关闭容忍（任何段失败都整体抛错，严格旧行为）。
            仅对切片场景生效；防假成功校验（token 下限/时间码）对 partial
            稿仍照常执行。
        bound_tolerance: 防假成功校验下限的相对容差（v0.2.0，默认 0.95）：
            prompt_tokens 达到理论下限的 95% 即放行（修复 34s 音频差 23
            token 的边界误杀）；仅影响校验下限计算，不改变既有校验语义。
        audio_bitrate: ffmpeg 转码/切片输出码率，默认 ``32k``（用户拍板）。
        client: 可选外部 ``httpx.AsyncClient``，未注入时每次 ``transcribe``
            创建临时客户端。
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
        timeout_write: float | None = None,
        timeout_read: float | None = None,
        timeout_connect: float | None = None,
        timeout_pool: float | None = None,
        max_tokens: int | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        param_retries: int = _MAX_PARAM_RETRY_ATTEMPTS,
        chunk_seconds: float | None = DEFAULT_CHUNK_SECONDS,
        max_chunk_concurrency: int = DEFAULT_MAX_CHUNK_CONCURRENCY,
        chunk_partial_tolerance: float | None = DEFAULT_CHUNK_PARTIAL_TOLERANCE,
        bound_tolerance: float = _PROMPT_TOKENS_BOUND_TOLERANCE,
        audio_bitrate: str = DEFAULT_AUDIO_BITRATE,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        resolved_key = api_key if api_key is not None else os.environ.get(
            DEFAULT_API_KEY_ENV, ""
        )
        if not resolved_key:
            raise GeminiASRError(
                f"未提供 API key，且环境变量 {DEFAULT_API_KEY_ENV} 未设置"
            )
        resolved_base = base_url or os.environ.get(DEFAULT_BASE_URL_ENV) or DEFAULT_BASE_URL
        self._api_key = resolved_key
        self._base_url = resolved_base.rstrip("/")
        self._model = (
            model or os.environ.get(DEFAULT_MODEL_ENV) or DEFAULT_MODEL
        )
        # 超时拆分为分项：旧参数 timeout 只作统一回退（缺省的项用它），
        # 各分项独立优先级：显式分项 > 旧 timeout > 分项默认（write=1800 其余 600）
        fallback = float(timeout) if timeout is not None else None

        def _resolve(value: float | None, default_value: float) -> float:
            if value is not None:
                return float(value)
            if fallback is not None:
                return fallback
            return default_value

        self._timeout_connect = _resolve(timeout_connect, DEFAULT_TIMEOUT_CONNECT)
        self._timeout_write = _resolve(timeout_write, DEFAULT_TIMEOUT_WRITE)
        self._timeout_read = _resolve(timeout_read, DEFAULT_TIMEOUT_READ)
        self._timeout_pool = _resolve(timeout_pool, DEFAULT_TIMEOUT_POOL)
        # 兼容旧语义：只给 timeout 时各分项相同（旧行为一致）
        self._timeout = self._timeout_connect
        self._max_tokens = int(max_tokens) if max_tokens else 0
        self._max_retries = max(0, max_retries)
        self._param_retries = max(0, param_retries)
        self._chunk_seconds = (
            float(chunk_seconds) if chunk_seconds is not None and chunk_seconds > 0
            else None
        )
        self._max_chunk_concurrency = max(1, int(max_chunk_concurrency))
        self._chunk_partial_tolerance = (
            float(chunk_partial_tolerance)
            if chunk_partial_tolerance is not None and chunk_partial_tolerance > 0
            else None
        )
        self._audio_bitrate = audio_bitrate or DEFAULT_AUDIO_BITRATE
        self._client = client
        # v0.3.0：切片并发信号量提为实例变量，跨所有 transcribe 调用共享。
        # 旧版（v0.2.0）信号量在 _transcribe_long 方法体内局部创建，12 路视频
        # 并发时理论峰值 12×4=48 路切片，超过网关吞吐拐点（30 路，压测实证）。
        # 提为实例变量后，同一 GeminiASR 实例的所有切片调用共享同一个 4 路
        # 闸门，总切片并发恒为 4，与视频级 12 并发叠加峰值 16 路，在网关拐点内。
        # asyncio.Semaphore 在 Python 3.10+ 不绑定 event loop，在 __init__ 里
        # 创建安全（本零件 Python ≥ 3.12）。
        self._chunk_semaphore = asyncio.Semaphore(self._max_chunk_concurrency)
        # v0.2.0：新增形参 bound_tolerance 只允许经关键字传入（kw-only），
        # 代码内显式持有一份，防止位置参数错位后校验被静默降级为裸下限
        self._bound_tolerance = max(0, min(1.0, float(bound_tolerance)))

    # ------------------------------------------------------------------
    # 只读属性
    # ------------------------------------------------------------------

    @property
    def api_key_fingerprint(self) -> str:
        """key 掩码指纹（前 6 位 + 长度），用于日志定位，绝不打明文。"""
        return f"{self._api_key[:6]}...(len={len(self._api_key)})"

    @property
    def model(self) -> str:
        """当前模型名。"""
        return self._model

    @property
    def base_url(self) -> str:
        """当前调用基址。"""
        return self._base_url

    @property
    def timeouts(self) -> dict[str, float]:
        """当前请求超时配置（分项，含 write；无 total 封顶）。"""
        return {
            "connect": self._timeout_connect,
            "read": self._timeout_read,
            "write": self._timeout_write,
            "pool": self._timeout_pool,
        }

    # ------------------------------------------------------------------
    # 请求构造（供测试替换内部私有方法以保持纯离线）
    # ------------------------------------------------------------------

    def build_payload(
        self,
        audio_b64: str,
        audio_format: str,
        duration_seconds: float | None = None,
        *,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        """构造 OpenAI 兼容 /chat/completions 请求体。

        messages 固定 system + user（user 为数组：image_url 承载 data:audio/*
        + 文本指令），user 不能为空（Gemini 通道对空 user 消息返回 400）。

        2026-09-05 适配说明：上一版用 OpenAI 标准的 ``input_audio`` 块
        在 NewAPI 网关上会被静默丢字节（实测 20 秒音频 prompt_tokens 仅
        21，相当于只有纯文本指令量），转写级「防假成功」校验全部拦截。
        实测 ``image_url`` 块承载 ``data:audio/mp3;base64,...`` 时网关才会
        把音频真正送进 Gemini（20 秒音频 prompt_tokens 521，模型能正确
        区分纯音调与人声）——网关只认 ``image_url`` 承载真实 MIME 的
        data URL。内部 ``audio_format`` 仍是 mp3/wav/m4a/... 的简写，
        发送前已统一转码为 mp3；这里用 ``_AUDIO_MIME_BY_FORMAT`` 把简写
        映射成实际 MIME 串到 data URL 里。

        ``max_tokens`` 随时长自适应：4096 + 时长秒×12，封顶 65536。
        ``temperature``（v0.1.3 起可配）：默认 0.0，校验失败后的参变重试
        传 1.0（尝试让模型重新生成时间码）；默认 0.0 与既有行为完全一致。
        """
        default_max = 4096 + int(duration_seconds or 0) * _TOKENS_PER_SECOND_OUTPUT
        max_tokens = int(default_max) if default_max > 0 else _DEFAULT_MAX_OUTPUT_TOKENS
        if self._max_tokens > 0:
            max_tokens = self._max_tokens
        max_tokens = min(max_tokens, _DEFAULT_MAX_OUTPUT_TOKENS)
        audio_mime = _AUDIO_MIME_BY_FORMAT.get(audio_format, "audio/mp3")
        return {
            "model": self._model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{audio_mime};base64,{audio_b64}",
                            },
                        },
                        {"type": "text", "text": USER_PROMPT},
                    ],
                },
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "reasoning_effort": "high",
        }

    # ------------------------------------------------------------------
    # 音频格式解析与 ffmpeg 转码（发送前格式归一）
    # ------------------------------------------------------------------

    @staticmethod
    def _ffmpeg_path() -> str | None:
        """解析 ffmpeg 可执行文件路径。

        优先级：1) 环境变量 BILI_TRANSCRIBE_FFMPEG 显式指定；2) 系统 PATH
        中的 ``ffmpeg``；3) 可选三方库 ``imageio_ffmpeg`` 捆绑的 ffmpeg
        （若存在）。均找不到返回 None（由调用方抛错，不硬发不兼容格式）。
        """
        explicit = os.environ.get("BILI_TRANSCRIBE_FFMPEG", "").strip()
        if explicit:
            return explicit
        resolved = shutil.which("ffmpeg")
        if resolved:
            return resolved
        try:
            import imageio_ffmpeg  # type: ignore[import-not-found]  # 可选运行时依赖

            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:  # noqa: BLE001  # 未安装/版本异常都视为不可用
            return None

    async def _probe_duration_seconds(self, audio_path: Path) -> float:
        """用 ffprobe 探测音频时长（秒）；探测不可用返回 ``_UNKNOWN_DURATION``。

        探测失败/不可靠时返回 ``_UNKNOWN_DURATION``，由调用方决定
        （不切片、整段单发），绝不基于错误时长硬切。为配合切片验证实验
        （``-f segment`` 精确切分）而引入：时长已知是安全切片的前提。
        """
        ffprobe = shutil.which("ffprobe") or shutil.which("ffprobe.exe")
        if not ffprobe:
            return _UNKNOWN_DURATION
        cmd = [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(audio_path),
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _stderr = await asyncio.wait_for(
                proc.communicate(), timeout=_FFPROBE_TIMEOUT
            )
        except (OSError, asyncio.TimeoutError, subprocess.SubprocessError):
            return _UNKNOWN_DURATION
        if proc.returncode != 0:
            return _UNKNOWN_DURATION
        text = (stdout or b"").decode("utf-8", errors="replace").strip()
        try:
            duration = float(text)
        except ValueError:
            return _UNKNOWN_DURATION
        if not math.isfinite(duration) or duration <= 0:
            return _UNKNOWN_DURATION
        return duration

    @staticmethod
    def _check_audio_format(audio_path: Path) -> tuple[bool, str]:
        """判断音频是否为 Gemini 兼容格式（mp3/wav/mpeg）。

        规则：先按扩展名白名单判断；扩展名不是 mp3/wav 但文件头嗅探命中
        ID3/MP3 或 RIFF/WAVE 时也视为兼容。返回 (是否直接发送, format)。
        未知格式（如 m4a/m4s/aac/ogg）返回 (False, detected_format)，
        由调用方走 ffmpeg 转码。
        """
        ext = audio_path.suffix.lower()
        if ext in {".mp3"}:
            return True, "mp3"
        if ext in {".wav"}:
            return True, "wav"
        # 扩展名不是 mp3/wav：嗅探文件头
        try:
            header = audio_path.open("rb").read(16)
        except OSError:
            header = b""
        if header.startswith(b"ID3") or header[:2] == b"\xfb\xff" or header[:2] == b"\xff\xfb":
            return True, "mp3"
        if header.startswith(b"RIFF") and header[8:12] == b"WAVE":
            return True, "wav"
        return False, ""

    @staticmethod
    def _detect_audio_format(audio_path: Path) -> str:
        """按扩展名+文件头确定发送时的 format 字段（mp3/wav/m4a 等）。"""
        ext_fmt = _AUDIO_FORMAT_BY_MIME.get(
            mimetypes.guess_type(str(audio_path))[0] or "", ""
        )
        if ext_fmt:
            return ext_fmt
        try:
            header = audio_path.open("rb").read(16)
        except OSError:
            header = b""
        if header.startswith(b"ID3") or header[:2] == b"\xfb\xff" or header[:2] == b"\xff\xfb":
            return "mp3"
        if header.startswith(b"RIFF") and header[8:12] == b"WAVE":
            return "wav"
        suffix = audio_path.suffix.lower().lstrip(".")
        return suffix if suffix else "mp3"

    @staticmethod
    def _build_transcode_cmd(
        ffmpeg: str,
        src: Path,
        dst: Path,
        *,
        bitrate: str = DEFAULT_AUDIO_BITRATE,
        segment_time: float | None = None,
    ) -> list[str]:
        """构造 ffmpeg 转码/切片命令（统一 16kHz 单声道 mp3）。

        转码（整段）与切片（``-f segment -segment_time``，输出模板含
        ``%04d``）共用同一套参数，保证两种场景音频语义一致。
        :param bitrate: 输出码率，默认 32k（用户拍板）。
        """
        cmd = [ffmpeg, "-y", "-i", str(src), "-vn", "-ar", "16000", "-ac", "1"]
        if segment_time is not None:
            cmd += ["-f", "segment", "-segment_time", f"{segment_time:g}"]
        cmd += ["-b:a", bitrate, str(dst)]
        return cmd

    async def _transcode_to_mp3(
        self, audio_path: Path, timeout: float = 120.0
    ) -> Path:
        """用 ffmpeg 把非兼容格式音频转码为 mp3 临时文件。

        转码在子进程同步执行（阻塞事件循环极少；10 分钟音频转码约几秒）。
        返回临时文件路径；调用方必须 finally 清理。失败抛 ``GeminiASRError``
        （中文说明，让调用方降级）。
        """
        ffmpeg = self._ffmpeg_path()
        if not ffmpeg:
            raise GeminiASRError(
                f"音频格式不兼容且缺少 ffmpeg，无法转码（{audio_path}）："
                "请安装 ffmpeg 或设置 BILI_TRANSCRIBE_FFMPEG 环境变量指向其路径"
            )
        fd, tmp_path = tempfile.mkstemp(suffix=_TRANSCODE_EXT, prefix="gemini_asr_")
        os.close(fd)
        tmp = Path(tmp_path)
        cmd = self._build_transcode_cmd(ffmpeg, audio_path, tmp, bitrate=self._audio_bitrate)
        t0 = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            raise GeminiASRError(
                f"ffmpeg 启动失败（{exc}），无法把 {audio_path.name} 转码为 mp3，"
                "请检查 ffmpeg 安装"
            ) from exc
        try:
            _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            tmp.unlink(missing_ok=True)
            raise GeminiASRError(
                f"ffmpeg 转码超时（>{timeout:.0f}s），音频 {audio_path.name} 转码失败"
            ) from exc
        elapsed = time.monotonic() - t0
        if proc.returncode != 0 or tmp.stat().st_size <= 0:
            err_tail = (stderr or b"").decode("utf-8", errors="replace")[-300:]
            tmp.unlink(missing_ok=True)
            raise GeminiASRError(
                f"ffmpeg 转码失败（rc={proc.returncode}）：{audio_path.name}，"
                f"{err_tail}"
            )
        logger.info(
            "音频格式转码完成: %s → mp3，耗时 %.1fs", audio_path.name, elapsed,
        )
        return tmp

    # ------------------------------------------------------------------
    # 重试与一次请求
    # ------------------------------------------------------------------

    async def _post_once(self, payload: dict[str, Any]) -> httpx.Response:
        """发送一次转写请求（用当前 client 或临时 client）。

        v0.1.3 起临时 client 使用分项超时（connect/read/write/pool），
        write 放宽到 1800s，无 total 封顶。
        """
        headers = {"Authorization": f"Bearer {self._api_key}"}
        url = f"{self._base_url}/chat/completions"
        owns_client = False
        client = self._client
        if client is None:
            client = httpx.AsyncClient(
                timeout=httpx.Timeout(
                    self._timeout_connect,
                    read=self._timeout_read,
                    write=self._timeout_write,
                    pool=self._timeout_pool,
                )
            )
            owns_client = True
        try:
            return await client.post(url, headers=headers, json=payload)
        finally:
            if owns_client:
                await client.aclose()

    async def _request_with_retry(self, payload: dict[str, Any]) -> httpx.Response:
        """带 429/5xx/网络异常 指数退避重试的请求。400 不重试直接抛错。

        所有失败都抛 ``GeminiASRRequestError``（请求层错误），与校验层错误
        区分——请求层失败换参重试无意义。报错文案一律带实际生效的网关地址
        与模型名（不含 key），用户据此能定位是 NEWAPI_BASE / GEMINI_ASR_MODEL
        配错，而不是只看到一句「请求异常」。
        """
        where = f"；网关 {self._base_url}/chat/completions，模型 {self._model}"
        last_error: str | None = None
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self._post_once(payload)
            except (httpx.HTTPError, httpx.TimeoutException) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt >= self._max_retries:
                    logger.error(
                        "Gemini ASR 请求异常（已重试 %d 次）: %s",
                        self._max_retries, last_error,
                    )
                    raise GeminiASRRequestError(
                        f"请求异常（已重试 {self._max_retries} 次）: {last_error}{where}"
                    ) from exc
                delay = _RETRY_DELAYS[attempt]
                logger.warning(
                    "Gemini ASR 请求异常，第 %d 次退避 %.1fs 后重试: %s",
                    attempt + 1, delay, last_error,
                )
                await asyncio.sleep(delay)
                continue

            if resp.status_code == 200:
                return resp
            if resp.status_code == 400:
                content = resp.text[:500] if resp.text else ""
                raise GeminiASRRequestError(f"HTTP 400（不重试）: {content}{where}")
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt >= self._max_retries:
                    raise GeminiASRRequestError(
                        f"HTTP {resp.status_code}（已重试 {self._max_retries} 次），"
                        f"响应: {resp.text[:500]}{where}"
                    )
                delay = _RETRY_DELAYS[attempt]
                logger.warning(
                    "Gemini ASR HTTP %s，第 %d 次退避 %.1fs 后重试",
                    resp.status_code, attempt + 1, delay,
                )
                await asyncio.sleep(delay)
                continue
            # 其他 4xx：不重试，带响应摘录抛错
            raise GeminiASRRequestError(
                f"HTTP {resp.status_code}（不重试），响应: {resp.text[:500]}{where}"
            )
        assert last_error is not None
        raise GeminiASRRequestError(f"{last_error}{where}")

    # ------------------------------------------------------------------
    # 响应处理
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_content(resp: httpx.Response) -> tuple[str, dict[str, Any]]:
        """从 200 响应提取 (拼接文本, usage)。超长 content 不截断。"""
        try:
            payload = resp.json()
        except ValueError as exc:
            raise GeminiASRError("响应非合法 JSON") from exc
        if not isinstance(payload, dict):
            raise GeminiASRError("响应格式异常：顶层不是 JSON 对象")
        try:
            content = payload["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise GeminiASRError(
                f"响应缺少 choices[0].message.content: {str(payload)[:300]}"
            ) from exc
        usage = payload.get("usage") or {}
        return str(content), usage

    @staticmethod
    def _encode_audio(path: Path) -> str:
        """读取音频文件并做 base64 编码。"""
        return base64.b64encode(path.read_bytes()).decode("ascii")

    # ------------------------------------------------------------------
    # 防假成功硬校验
    # ------------------------------------------------------------------

    @staticmethod
    def _check_audio_included(
        prompt_tokens: int,
        duration_seconds: int | None,
        *,
        text_instruction_tokens: int = _TEXT_INSTRUCTION_TOKENS,
        audio_tokens_per_second: int = AUDIO_TOKENS_PER_SECOND,
        tolerance_factor: float = _AUDIO_TOLERANCE_FACTOR,
        bound_tolerance: float = _PROMPT_TOKENS_BOUND_TOLERANCE,
    ) -> None:
        """校验音频真进模型：时长已知时 prompt_tokens 不能只有文本量。

        判据：``prompt_tokens >= (文本指令 token + 时长秒×32×0.5)×0.95``
        （v0.2.0 起加 5% 相对容差）。满足上限的 95% 即放行：修复边界误杀
        （34s 音频实测 1033 vs 理论下限 1056，音频确实进模型）；远低于下限
        的真假成功（如文本量级 40-50 token）仍被拦截。时长未知时不拦截
        （无法判据，由调用方决定是否信任通道）。
        """
        if (
            duration_seconds is not None
            and duration_seconds > 0
        ):
            raw_bound = text_instruction_tokens + int(
                duration_seconds * audio_tokens_per_second * tolerance_factor
            )
            min_expected = max(1, int(raw_bound * bound_tolerance))
            if prompt_tokens < min_expected:
                lower_bound_msg = (
                    f"文本指令 {text_instruction_tokens} + "
                    f"音频 {duration_seconds:.0f}s×{audio_tokens_per_second}"
                    f"×{tolerance_factor}"
                    f"（下限×{bound_tolerance} 容差）"
                )
                raise GeminiASRFakeSuccessError(
                    "防假成功校验拦截：音频疑似未进模型（渠道静默丢弃？）——"
                    f"prompt_tokens={prompt_tokens} 低于时长 {duration_seconds:.0f}s "
                    f"应有的下限 {min_expected}"
                    f"（{lower_bound_msg}），不满足即判失败"
                )

    # ------------------------------------------------------------------
    # 公开接口
    # ------------------------------------------------------------------

    async def _transcribe_single(
        self,
        audio_path: Path,
        *,
        duration_seconds: float | None,
        temperature: float = 0.0,
        param_retries: int | None = None,
    ) -> GeminiASRResult:
        """转写单个音频文件（不切片）。

        供整段单发（``chunk_seconds=None`` 或短音频）与切片后的单段识别共用。
        相同重试/校验语义：
        - 429/5xx/网络异常 指数退避重试（``_request_with_retry``）
        - 200 正常解析；防假成功校验 / 时间码校验失败时换参重试
          （temperature 0.0 → 1.0 → 0.0...，不支持变参时原样重发），
          次数由 ``param_retries`` 控制（默认取构造参数，默认 2：0.0+1.0 两档；
          切片单段场景固定传 1，任务书要求）
        - 换参重试耗尽仍失败抛 ``GeminiASRError``
        """
        retries = self._param_retries if param_retries is None else max(0, param_retries)
        compat, direct_format = self._check_audio_format(audio_path)
        transcode_tmp: Path | None = None
        try:
            if compat:
                send_path = audio_path
                audio_format = direct_format or self._detect_audio_format(audio_path)
            else:
                transcode_tmp = await self._transcode_to_mp3(audio_path)
                send_path = transcode_tmp
                audio_format = "mp3"

            try:
                audio_b64 = self._encode_audio(send_path)
            except OSError as exc:
                raise GeminiASRError(f"读取音频文件失败: {exc}") from exc

            started_at = time.monotonic()
            last_error: GeminiASRError | GeminiASRFakeSuccessError | None = None
            for attempt in range(max(1, retries + 1)):
                attempt_temp = (
                    temperature if attempt % 2 == 0 else 1.0
                )
                try:
                    payload = self.build_payload(
                        audio_b64,
                        audio_format,
                        duration_seconds,
                        temperature=attempt_temp,
                    )
                    resp = await self._request_with_retry(payload)
                    content, usage = self._extract_content(resp)
                    prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
                    # v0.2.0：bound_tolerance 只经显式关键字传递，绝不落入新的
                    # 第三位置参数（旧调用方/测试按位置传即失效，等于裸下限）
                    self._check_audio_included(
                        prompt_tokens,
                        duration_seconds,
                        bound_tolerance=self._bound_tolerance,
                    )

                    if is_empty_clause(content):
                        return GeminiASRResult(
                            segments=[],
                            text="[00:00] （无可辨识语音）",
                            status="empty",
                            usage=usage,
                            elapsed_seconds=time.monotonic() - started_at,
                            model=self._model,
                            duration_seconds=duration_seconds,
                        )

                    segments = parse_transcript(content)
                    validate_segments(segments)

                    if not segments:
                        # 空句 / 全部为 empty 句 → 视为 empty 结果
                        return GeminiASRResult(
                            segments=[],
                            text="[00:00] （无可辨识语音）",
                            status="empty",
                            usage=usage,
                            elapsed_seconds=time.monotonic() - started_at,
                            model=self._model,
                            duration_seconds=duration_seconds,
                        )
                    _estimate_end(segments)

                    full_text = "\n".join(segment.text for segment in segments).strip()
                    logger.info(
                        "Gemini ASR 成功: model=%s, elapsed=%.2fs, prompt=%s, "
                        "completion=%s, segments=%d",
                        self._model, time.monotonic() - started_at,
                        usage.get("prompt_tokens"), usage.get("completion_tokens"),
                        len(segments),
                    )
                    return GeminiASRResult(
                        segments=segments,
                        text=full_text,
                        usage=usage,
                        elapsed_seconds=time.monotonic() - started_at,
                        status="completed",
                        model=self._model,
                        duration_seconds=duration_seconds,
                    )
                except GeminiASRRequestError:
                    # 请求层失败（HTTP 非 200 / 网络异常）：换参数不会解决，
                    # 不进入校验层换参重试，直接重抛
                    raise
                except (GeminiASRFakeSuccessError, GeminiASRError) as exc:
                    last_error = exc
                    logger.warning(
                        "Gemini ASR 单次转写校验失败（第 %d 次，温度 %.1f）：%s",
                        attempt + 1, attempt_temp, exc,
                    )
                    # 换参重试（temperature 0.0/1.0），最后一轮不再重试
                    if attempt >= retries:
                        logger.error(
                            "Gemini ASR 换参重试 %d 次后仍失败: %s",
                            retries, exc,
                        )
                        raise
        finally:
            if transcode_tmp is not None:
                transcode_tmp.unlink(missing_ok=True)

        if last_error is not None:
            raise last_error
        raise GeminiASRError("转写失败：未知错误")

    async def _transcribe_long(
        self,
        audio_path: Path,
        *,
        duration_seconds: float | None,
        chunk_seconds: float,
    ) -> GeminiASRResult:
        """切片转写长音频（v0.1.3）：ffmpeg 切段 → 逐段识别 → 偏移拼接。

        方案已由切片验证实验成立（133 分钟视频按 600 秒切 14 段，13/14 成功、
        1582 句、拼接后全局时间码严格递增、单段 10~49 秒）。

        步骤：
        1. ffprobe 探测时长（不可用则回退整段单发，不硬切）；
           切段数 = ceil(时长 / chunk_seconds)，明确时长已知才切片。
        2. ffmpeg ``-f segment -segment_time`` 切段到临时目录
           （16kHz 单声道 32kbps mp3）。
        3. 逐段识别（信号量限制并发，默认 4）；单段失败换参重试 1 次
           （``_transcribe_single`` 内 param_retries=1，temperature 变参）。
        4. 按各段实际偏移拼接时间轴；拼后做全局单调性复验（失败则剔除
           乱序坏句后再复验，仍失败才报错）。
        5. 任一单段仍失败 → 抛 ``GeminiASRChunkError``（携带各段明细）。
        """
        ffmpeg = self._ffmpeg_path()
        if not ffmpeg:
            raise GeminiASRError(
                f"长音频切片需要 ffmpeg（{audio_path}）：请安装 ffmpeg 或设置 "
                "BILI_TRANSCRIBE_FFMPEG 环境变量指向其路径"
            )
        # 时长确定：优先调用方 duration_seconds（任务书），否则用 ffprobe 探测。
        # 两者都拿不到时长 → 整段单发（不切片，避免误切）。
        if duration_seconds is not None and duration_seconds > 0:
            split_duration = float(duration_seconds)
        else:
            probed = await self._probe_duration_seconds(audio_path)
            if probed == _UNKNOWN_DURATION or probed <= 0:
                logger.warning(
                    "ffprobe 探测时长失败，无法切片，整段单发: %s", audio_path,
                )
                return await self._transcribe_single(
                    audio_path, duration_seconds=duration_seconds
                )
            split_duration = probed

        # 探测出的时长 > chunk 阈值才切；否则整段单发（避免短音频白白切片）
        if split_duration <= chunk_seconds:
            return await self._transcribe_single(
                audio_path, duration_seconds=duration_seconds
            )

        with tempfile.TemporaryDirectory(prefix="gemini_asr_chunks_") as td:
            chunk_dir = Path(td)
            pattern = str(chunk_dir / ("chunk_%04d" + _TRANSCODE_EXT))
            cmd = self._build_transcode_cmd(
                ffmpeg,
                audio_path,
                pattern,
                bitrate=self._audio_bitrate,
                segment_time=chunk_seconds,
            )
            t0 = time.monotonic()
            stdout, stderr = await _run_ffmpeg(cmd, timeout=_FFMPEG_CHUNK_TIMEOUT)
            del stdout
            elapsed = time.monotonic() - t0
            chunk_files = sorted(
                chunk_dir.glob("chunk_*" + _TRANSCODE_EXT),
                key=lambda p: int(p.stem.split("_")[-1]),
            )
            if not chunk_files:
                err_tail = (stderr or b"").decode("utf-8", errors="replace")[-300:]
                raise GeminiASRError(
                    f"ffmpeg 切片失败，无输出切段：{audio_path.name}，{err_tail}"
                )
            logger.info(
                "ffmpeg 切片完成: %s → %d 段（每段 %.0fs），耗时 %.1fs",
                audio_path.name, len(chunk_files), chunk_seconds, elapsed,
            )

            async def _one_chunk(
                idx: int, chunk: Path
            ) -> tuple[int, float, GeminiASRResult] | tuple[int, float, None]:
                start = idx * chunk_seconds
                try:
                    # 单段识别：校验失败换参重试固定 1 次（任务书要求）
                    res = await self._transcribe_single(
                        chunk, duration_seconds=None, param_retries=1
                    )
                    return idx, start, res
                except (GeminiASRFakeSuccessError, GeminiASRError) as exc:
                    logger.error(
                        "Gemini ASR 第 %d 段失败（%s，起始 %.0fs）：%s",
                        idx + 1, chunk.name, start, exc,
                    )
                    return idx, start, None

            # v0.3.0：信号量提为实例变量 self._chunk_semaphore（见 __init__），
            # 跨所有 transcribe 调用共享，保证多视频并发时总切片并发恒为 4。
            async def _limited(
                idx: int, chunk: Path
            ) -> tuple[int, float, GeminiASRResult] | tuple[int, float, None]:
                async with self._chunk_semaphore:
                    return await _one_chunk(idx, chunk)

            results = await asyncio.gather(
                *(_limited(idx, chunk) for idx, chunk in enumerate(chunk_files))
            )
            # 切片/偏移计算与错误明细的「段序号」按切段次序（idx 升序）稳定对应：
            # 并发完成顺序无关，按 idx 重排保证 results 与 chunk_files 同序，
            # 出 partial 稿/failed_chunks/missing_ranges 的时序确定性可测。
            results = sorted(
                results, key=lambda item: item[0]
            )
            merged: list[Segment] = []
            total_usage: dict[str, Any] = {}
            error_details: list[_ChunkErrorDetail] = []
            for idx, start, result in results:
                if result is None:
                    error_details.append(
                        _ChunkErrorDetail(
                            idx=idx + 1,
                            start=start,
                            end=start + chunk_seconds,
                            step="chunk",
                            kind="chunk_transcribe_failed",
                            message=f"第 {idx + 1} 段识别失败（起始 {_fmt_sec(start)}）",
                        )
                    )
                    continue
                if result.status == "empty":
                    # 该段无可辨识语音：不贡献句，仅记录使用量
                    # （2026-09-05 修复：merged_usage(target, source) 是把 source
                    # 累加进 target，原调用方向写反导致 total_usage 恒为空、
                    # 切片路径出稿 usage 丢失 token 数）
                    merged_usage(total_usage, result.usage)
                    continue
                for seg in result.segments:
                    merged.append(
                        Segment(
                            start=seg.start + start,
                            end=(seg.end + start) if seg.end is not None else None,
                            text=seg.text,
                        )
                    )
                merged_usage(total_usage, result.usage)

            if error_details:
                total_chunks = len(chunk_files)
                failed_count = len(error_details)
                success_count = total_chunks - failed_count
                # v0.2.0 部分失败容忍：成功段占比 ≥ 阈值时不再整体抛错，
                # 改用成功段拼接出稿（partial=True + missing_ranges）；
                # 低于阈值维持原失败行为（抛错降级，携带各段明细）。
                tolerance = self._chunk_partial_tolerance
                if (
                    tolerance is not None
                    and success_count / total_chunks >= tolerance
                    and not merged
                ):
                    raise GeminiASRChunkError(
                        f"切片转写失败：{failed_count}/{total_chunks} 段失败且"
                        "成功段无可用句，无法出部分稿",
                        details=error_details,
                    )
                # 关闭容忍（tolerance=None）或成功率低于阈值：维持原失败行为。
                # 达标且成功段有句时本分支不触发，走下方 partial 出稿。
                if tolerance is None or success_count / total_chunks < tolerance:
                    detail_lines = "\n".join(
                        f"  段{detail.idx} [{_fmt_sec(detail.start)}~{_fmt_sec(detail.end)}]: "
                        f"{detail.message}"
                        for detail in error_details
                    )
                    raise GeminiASRChunkError(
                        f"切片转写失败：{failed_count}/{total_chunks} 段失败，"
                        f"成功 {len(merged)} 句。明细：\n{detail_lines}",
                        details=error_details,
                    )

            if not merged:
                # 所有段都是空稿（纯音乐/环境音/静音长音频）→ 合法 empty
                return GeminiASRResult(
                    segments=[],
                    text="[00:00] （无可辨识语音）",
                    status="empty",
                    usage=total_usage,
                    elapsed_seconds=time.monotonic() - t0,
                    model=self._model,
                    duration_seconds=duration_seconds,
                )

            # 拼后全局单调性复验：先局部修复（剔除乱序坏句）再复验，仍失败才报错
            bad_indexes = _non_monotonic_indexes(merged)
            if bad_indexes:
                _repaired = [
                    segment for i, segment in enumerate(merged) if i not in bad_indexes
                ]
                if _repaired and is_monotonic(_repaired):
                    logger.warning(
                        "切片拼接后复验发现 %d 个乱序坏句，已剔除（只保留严格递增部分）",
                        len(bad_indexes),
                    )
                    merged = _repaired
                else:
                    raise GeminiASRChunkError(
                        f"切片拼接后局部修复失败：{len(bad_indexes)} 个乱序坏句"
                        "剔除后仍不可用"
                    )

            total_elapsed = time.monotonic() - t0
            full_text = "\n".join(segment.text for segment in merged).strip()
            if error_details:
                # v0.2.0 部分失败容忍：成功段占比达阈值，出 partial 稿（不抛错）
                logger.warning(
                    "Gemini ASR 切片转写部分成功: %d/%d 段失败，出 partial 稿"
                    "（%d 句，缺失 %d 段）",
                    len(error_details), len(chunk_files), len(merged),
                    len(error_details),
                )
                missing_ranges = [
                    {
                        "start": detail.start,
                        "end": min(detail.end, split_duration),
                        "text": detail.message,
                    }
                    for detail in error_details
                ]
                total_chunks = len(chunk_files)
                failed_count = len(error_details)
                return GeminiASRResult(
                    segments=merged,
                    text=full_text,
                    usage=total_usage,
                    elapsed_seconds=total_elapsed,
                    status="completed",
                    model=self._model,
                    duration_seconds=duration_seconds,
                    partial=True,
                    missing_ranges=missing_ranges,
                    failed_chunks=failed_count,
                    total_chunks=total_chunks,
                )
            logger.info(
                "Gemini ASR 切片转写成功: %d 段，%d 句，耗时 %.2fs",
                len(chunk_files), len(merged), total_elapsed,
            )
            return GeminiASRResult(
                segments=merged,
                text=full_text,
                usage=total_usage,
                elapsed_seconds=total_elapsed,
                status="completed",
                model=self._model,
                duration_seconds=duration_seconds,
            )

    async def transcribe(
        self,
        file_path: str | Path,
        *,
        duration_seconds: float | None = None,
    ) -> GeminiASRResult:
        """异步转写音频文件（v0.1.3 支持长音频自动切片）。

        Args:
            file_path: 本地音频文件路径（mp3/m4a/wav 等）。
            duration_seconds: 音频时长秒数（调用方从视频元数据带来）。
                提供时长时启用防假成功硬校验；时长来源优先级：
                调用方 duration_seconds > ffprobe 探测（切片场景切段数计算
                优先用调用方时长，两者都不给时不切片）。

        Returns:
            GeminiASRResult。整段无可辨识语音时 ``status="empty"`` 且
            segments 为空、text 为 ``[00:00] （无可辨识语音）``，这是合法
            的 empty 结果（不算失败）。切片场景全部段为空稿时同样返回
            empty。

        Raises:
            GeminiASRError: 请求失败/解析失败/时间码非递增/防假成功校验失败。
            GeminiASRChunkError: 切片转写存在单段失败且换参重试后仍失败，
                携带各段错误明细。
        """
        audio_path = Path(file_path)
        if not audio_path.is_file():
            raise GeminiASRError(f"音频文件不存在: {audio_path}")
        if audio_path.stat().st_size <= 0:
            raise GeminiASRError(f"音频文件为空: {audio_path}")

        # 是否切片：调用方 duration 优先，否则 ffprobe 探测（探测不到不切）
        total_duration = duration_seconds if duration_seconds is not None else None
        if self._chunk_seconds is not None and total_duration is not None:
            chunk_seconds = float(self._chunk_seconds)
            if total_duration > chunk_seconds:
                return await self._transcribe_long(
                    audio_path,
                    duration_seconds=duration_seconds,
                    chunk_seconds=chunk_seconds,
                )
            # 时长不超过阈值：整段单发（短音频不切片）
            return await self._transcribe_single(
                audio_path, duration_seconds=duration_seconds
            )

        if self._chunk_seconds is not None:
            # 调用方未给时长：ffprobe 探测，够长就切
            probed = await self._probe_duration_seconds(audio_path)
            if probed != _UNKNOWN_DURATION and probed > 0:
                total_duration = probed
                chunk_seconds = float(self._chunk_seconds)
                if probed > chunk_seconds:
                    return await self._transcribe_long(
                        audio_path,
                        duration_seconds=None,
                        chunk_seconds=chunk_seconds,
                    )

        # 默认路径：整段单发（含 chunk_seconds=None 显式关切片）
        return await self._transcribe_single(
            audio_path, duration_seconds=duration_seconds
        )

    async def aclose(self) -> None:
        """关闭注入的外部 HTTP 客户端（如有）。"""
        if self._client is not None:
            await self._client.aclose()
            self._client = None