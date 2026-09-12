"""硅基流动 ASR 异步客户端。

通过 httpx 异步调用硅基流动 ``/v1/audio/transcriptions`` 接口，将音频文件
转为文字。支持双 key 故障转移、进程内熔断、模型回退链、429/5xx/超时
指数退避重试、文件大小预检。构造时允许注入外部 ``httpx.AsyncClient``
以便测试替身。日志和异常信息均不包含 API key 明文。

文档: https://api-docs.siliconflow.cn/docs/api/audio-transcriptions-post
端点: POST {base_url}/audio/transcriptions
鉴权: Authorization: Bearer <API_KEY>
参数: file (binary), model (string)
响应: {"text": "..."}
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import httpx

logger = logging.getLogger("siliconflow_asr")

# ---------------------------------------------------------------------------
# 默认配置
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"
DEFAULT_MODEL = "FunAudioLLM/SenseVoiceSmall"
DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_MAX_FILE_SIZE_BYTES = 100 * 1024 * 1024  # 100 MB

# 退避参数
_RETRY_BASE_DELAY = 1.0
_MAX_RETRY_DELAY = 10.0
_MAX_RETRY_AFTER = 60.0

# ---------------------------------------------------------------------------
# ASR 产出质量门
#
# 背景：音乐主导/背景音嘈杂的视频，SenseVoice 会产出「🎼夹碎句」式的近似乱码。
# 这种文本若入库会污染下游 LLM，质量门在落库前把它拦回 failed。
# ---------------------------------------------------------------------------

# ASR 在音乐音频上的典型输出符号
MUSIC_SYMBOLS = frozenset("🎼🎵🎶♩♪♫♬𝄞")
# 音乐符号占比上限（正常口播文本几乎不含这些符号）
DEFAULT_MAX_MUSIC_RATIO = 0.05
# 有效语速下限（字/秒）：中文口播约 3-5 字/秒，1.0 已非常宽松
DEFAULT_MIN_CHARS_PER_SECOND = 1.0
# 时长未知时的最低字数（无法算语速时的兜底）
DEFAULT_MIN_CHARS_NO_DURATION = 100


def evaluate_transcript_quality(
    text: str | None,
    duration_seconds: float | None,
    *,
    max_note_ratio: float = DEFAULT_MAX_MUSIC_RATIO,
    min_speed: float = DEFAULT_MIN_CHARS_PER_SECOND,
    min_chars: int = DEFAULT_MIN_CHARS_NO_DURATION,
) -> tuple[bool, str]:
    """ASR 产出质量门：垃圾转写（音乐主导/乱码碎片）判不可用。

    三条判定（任一命中即不可用）：
    1. 音乐符号占比 > ``max_note_ratio``；
    2. 时长已知且 有效语速（字数/时长）< ``min_speed``；
    3. 时长未知且 字数 < ``min_chars``。

    Args:
        text: ASR 产出的文本，``None`` 视为空。
        duration_seconds: 音频时长（秒），``None`` 或 <=0 视为未知。
        max_note_ratio: 音乐符号占比上限，默认 0.05。
        min_speed: 有效语速下限（字/秒），默认 1.0。
        min_chars: 时长未知时的最低字数，默认 100。

    Returns:
        ``(是否可用, 原因)``。
    """
    stripped = (text or "").strip()
    if not stripped:
        return False, "空文本"
    music_count = sum(1 for ch in stripped if ch in MUSIC_SYMBOLS)
    if music_count / len(stripped) > max_note_ratio:
        return False, f"音乐符号占比 {music_count}/{len(stripped)} 超阈"
    if duration_seconds and duration_seconds > 0:
        chars_per_second = len(stripped) / duration_seconds
        if chars_per_second < min_speed:
            return False, f"有效语速 {chars_per_second:.2f} 字/秒低于下限"
    elif len(stripped) < min_chars:
        return False, f"时长未知且字数 {len(stripped)} 低于下限"
    return True, "ok"


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ASRResult:
    """ASR 转写结果。"""

    success: bool
    text: str = ""
    model: str = ""
    elapsed_seconds: float = 0.0
    file_size_bytes: int = 0
    trace_id: str | None = None
    error: str | None = None


class ASRError(Exception):
    """ASR 客户端初始化或请求失败。"""


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


class SiliconflowASR:
    """硅基流动 ASR 异步客户端。

    通过 ``/v1/audio/transcriptions`` 接口将音频文件转为文字。

    Args:
        api_key: 主 API Key。为 ``None`` 时从环境变量
            ``SILICONFLOW_API_KEY`` 读取。
        api_key_secondary: 备用 API Key（可选）。为 ``None`` 时从环境变量
            ``SILICONFLOW_API_KEY_SECONDARY`` 读取。主 key 鉴权失败（401/403）
            时粘滞切副 key（进程内熔断）；主 key 限流（429）时切副 key 重试
            但不熔断。
        base_url: API 基址，默认 ``https://api.siliconflow.cn/v1``。
        model: 默认模型名。
        timeout: 请求超时秒数。
        max_retries: 首次请求失败后最多重试次数（默认 3）。
        max_file_size_bytes: 上传前文件大小上限（字节），默认 100 MB。
        retry_base_delay: 指数退避基准延迟秒数（默认 1.0）。
        client: 可选的外部 ``httpx.AsyncClient``，主要用于测试替身注入。
            未注入时按 ``timeout`` 为每次 ``transcribe`` 调用创建临时客户端。
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        api_key_secondary: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        max_file_size_bytes: int = DEFAULT_MAX_FILE_SIZE_BYTES,
        retry_base_delay: float = _RETRY_BASE_DELAY,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        resolved_key = api_key if api_key is not None else os.environ.get(
            "SILICONFLOW_API_KEY", ""
        )
        if not resolved_key:
            raise ASRError(
                "未提供 API key，且环境变量 SILICONFLOW_API_KEY 未设置"
            )
        resolved_secondary = (
            api_key_secondary
            if api_key_secondary is not None
            else (os.environ.get("SILICONFLOW_API_KEY_SECONDARY") or None)
        )
        self._api_key = resolved_key
        self._api_key_secondary = resolved_secondary
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._max_file_size_bytes = max_file_size_bytes
        self._retry_base_delay = max(0.0, retry_base_delay)
        self._client = client
        # 进程内熔断标记：主 key 鉴权失败后，后续请求直接用备用 key
        self._circuit_broken = False

    # ------------------------------------------------------------------
    # 只读属性
    # ------------------------------------------------------------------

    @property
    def model(self) -> str:
        """当前默认模型名。"""
        return self._model

    @property
    def base_url(self) -> str:
        """API 基址。"""
        return self._base_url

    @property
    def has_secondary_key(self) -> bool:
        """是否配置了备用 key。"""
        return self._api_key_secondary is not None

    @property
    def circuit_broken(self) -> bool:
        """主 key 熔断标记（只读）。"""
        return self._circuit_broken

    async def aclose(self) -> None:
        """关闭注入的外部 HTTP 客户端（如有）。"""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    @staticmethod
    def _key_fingerprint(key: str) -> str:
        """key 掩码指纹（前 6 位 + 长度），日志绝不打明文。"""
        return f"{key[:6]}...(len={len(key)})"

    def _get_active_key(self) -> str:
        """获取当前生效的 API key（熔断后用副 key）。"""
        if self._circuit_broken and self._api_key_secondary:
            return self._api_key_secondary
        return self._api_key

    @staticmethod
    def _is_retryable_status(code: int) -> bool:
        """429 / 5xx 值得重试。"""
        return code == 429 or code >= 500

    async def _retry_delay(
        self, attempt: int, retry_after: str | None = None
    ) -> None:
        """指数退避；429 时优先遵守 Retry-After 响应头。"""
        delay = min(self._retry_base_delay * (2 ** attempt), _MAX_RETRY_DELAY)
        if retry_after:
            try:
                delay = min(max(float(retry_after), 0.0), _MAX_RETRY_AFTER)
            except ValueError:
                pass  # Retry-After 不是数字，回退到指数退避
        await asyncio.sleep(delay)

    async def _post_once(
        self,
        client: httpx.AsyncClient,
        file_path: Path,
        file_name: str,
        mime_type: str,
        model_name: str,
        api_key: str,
    ) -> httpx.Response:
        """用指定 key 发送一次转写请求；每次调用重新打开文件以支持重试。"""
        headers = {"Authorization": f"Bearer {api_key}"}
        url = f"{self._base_url}/audio/transcriptions"
        with file_path.open("rb") as audio_file:
            files = {
                "file": (file_name, audio_file, mime_type),
                "model": (None, model_name),
            }
            return await client.post(url, headers=headers, files=files)

    async def _request_with_retry(
        self,
        client: httpx.AsyncClient,
        file_path: Path,
        file_name: str,
        mime_type: str,
        model_name: str,
        api_key: str,
        *,
        allow_429_retry: bool = True,
    ) -> httpx.Response:
        """带指数退避重试的请求（单 key）。

        429 / 5xx / 连接与超时错误重试；401 / 403 / 其他 4xx 立即返回。

        Args:
            allow_429_retry: 为 ``False`` 时 429 不重试，直接返回响应
                （用于主 key 有副 key 时触发故障转移）。
        """
        last_resp: httpx.Response | None = None
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self._post_once(
                    client, file_path, file_name, mime_type,
                    model_name, api_key,
                )
                if resp.status_code == 200:
                    return resp
                if resp.status_code == 429 and not allow_429_retry:
                    return resp  # 不重试，交由故障转移
                if not self._is_retryable_status(resp.status_code):
                    return resp  # 401/403/其他 4xx
                # 429/5xx：可重试
                last_resp = resp
                if attempt >= self._max_retries:
                    return resp
                retry_after = (
                    resp.headers.get("Retry-After", "").strip()
                    if resp.status_code == 429
                    else None
                )
                logger.warning(
                    "ASR 请求失败: status=%s, model=%s, attempt=%d/%d",
                    resp.status_code, model_name,
                    attempt + 1, self._max_retries + 1,
                )
                await self._retry_delay(attempt, retry_after)
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                if attempt >= self._max_retries:
                    raise
                logger.warning(
                    "ASR 请求异常: %s: %s, model=%s, attempt=%d/%d",
                    type(exc).__name__, exc, model_name,
                    attempt + 1, self._max_retries + 1,
                )
                await self._retry_delay(attempt)
        # 不应到达此处，但为类型安全保留
        assert last_resp is not None
        return last_resp

    async def _transcribe_with_model(
        self,
        client: httpx.AsyncClient,
        file_path: Path,
        file_name: str,
        mime_type: str,
        model_name: str,
        file_size: int,
    ) -> ASRResult:
        """用单个模型转写，含双 key 故障转移和重试。"""
        started_at = time.monotonic()
        active_key = self._get_active_key()
        is_primary = active_key == self._api_key

        # 主 key 有副 key 时，429 不重试（直接故障转移到副 key）
        allow_429_retry = not (is_primary and self._api_key_secondary)

        try:
            resp = await self._request_with_retry(
                client, file_path, file_name, mime_type,
                model_name, active_key,
                allow_429_retry=allow_429_retry,
            )
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            elapsed = time.monotonic() - started_at
            logger.error(
                "ASR 请求异常: model=%s, error=%s: %s, elapsed=%.2fs",
                model_name, type(exc).__name__, exc, elapsed,
            )
            return ASRResult(
                success=False,
                model=model_name,
                elapsed_seconds=elapsed,
                file_size_bytes=file_size,
                error=f"请求异常: {type(exc).__name__}: {exc}",
            )

        elapsed = time.monotonic() - started_at

        # 成功
        if resp.status_code == 200:
            trace_id = resp.headers.get("x-siliconcloud-trace-id")
            text = self._extract_text(resp)
            logger.info(
                "ASR 成功: model=%s, elapsed=%.2fs, trace_id=%s, text_len=%d",
                model_name, elapsed, trace_id, len(text),
            )
            return ASRResult(
                success=True,
                text=text,
                model=model_name,
                elapsed_seconds=elapsed,
                file_size_bytes=file_size,
                trace_id=trace_id,
            )

        # 故障转移：主 key 401/403/429 时切副 key
        if (
            is_primary
            and self._api_key_secondary
            and resp.status_code in (401, 403, 429)
        ):
            if resp.status_code in (401, 403):
                self._circuit_broken = True
                logger.warning(
                    "主 key 鉴权失败（status=%s），熔断切副 key: "
                    "primary=%s, secondary=%s",
                    resp.status_code,
                    self._key_fingerprint(self._api_key),
                    self._key_fingerprint(self._api_key_secondary),
                )
            else:
                logger.warning(
                    "主 key 限流（429），切副 key 重试（不熔断）: "
                    "primary=%s, secondary=%s",
                    self._key_fingerprint(self._api_key),
                    self._key_fingerprint(self._api_key_secondary),
                )

            try:
                resp = await self._request_with_retry(
                    client, file_path, file_name, mime_type,
                    model_name, self._api_key_secondary,
                    allow_429_retry=True,
                )
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                elapsed = time.monotonic() - started_at
                logger.error(
                    "ASR 副 key 请求异常: model=%s, error=%s: %s, "
                    "elapsed=%.2fs",
                    model_name, type(exc).__name__, exc, elapsed,
                )
                return ASRResult(
                    success=False,
                    model=model_name,
                    elapsed_seconds=elapsed,
                    file_size_bytes=file_size,
                    error=f"副 key 请求异常: {type(exc).__name__}: {exc}",
                )

            elapsed = time.monotonic() - started_at

            if resp.status_code == 200:
                trace_id = resp.headers.get("x-siliconcloud-trace-id")
                text = self._extract_text(resp)
                logger.info(
                    "ASR 成功（副 key）: model=%s, elapsed=%.2fs, "
                    "trace_id=%s, text_len=%d",
                    model_name, elapsed, trace_id, len(text),
                )
                return ASRResult(
                    success=True,
                    text=text,
                    model=model_name,
                    elapsed_seconds=elapsed,
                    file_size_bytes=file_size,
                    trace_id=trace_id,
                )

        # 最终失败
        trace_id = resp.headers.get("x-siliconcloud-trace-id")
        error_msg = self._format_error(resp)
        logger.error(
            "ASR 失败: model=%s, status=%s, elapsed=%.2fs, trace_id=%s, "
            "error=%s",
            model_name, resp.status_code, elapsed, trace_id, error_msg,
        )
        return ASRResult(
            success=False,
            model=model_name,
            elapsed_seconds=elapsed,
            file_size_bytes=file_size,
            trace_id=trace_id,
            error=error_msg,
        )

    @staticmethod
    def _extract_text(resp: httpx.Response) -> str:
        """从 200 响应中提取转写文本。"""
        try:
            payload = resp.json()
        except ValueError:
            return ""
        if isinstance(payload, dict):
            return payload.get("text", "")
        return ""

    @staticmethod
    def _format_error(resp: httpx.Response) -> str:
        """从响应中构造可读错误信息。"""
        status_code = resp.status_code
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            message = payload.get("message") or payload.get("data")
            code = payload.get("code")
            if code is not None and message:
                return f"[{status_code}] code={code}, message={message}"
            if message:
                return f"[{status_code}] {message}"
        raw = resp.text[:200] if resp.text else ""
        return f"[{status_code}] {raw}"

    # ------------------------------------------------------------------
    # 公开接口
    # ------------------------------------------------------------------

    async def transcribe(
        self,
        file_path: str | Path,
        *,
        model: str | None = None,
        fallback_models: Sequence[str] = (),
    ) -> ASRResult:
        """异步转写音频文件。

        按 ``model``（或默认模型）+ ``fallback_models`` 的顺序依次尝试，
        前一个失败则回退到下一个。每个模型的尝试包含双 key 故障转移和
        429/5xx/超时指数退避重试。

        Args:
            file_path: 本地音频文件路径。
            model: 覆盖默认模型。为 ``None`` 时用构造时的默认模型。
            fallback_models: 模型回退链，调用方定义顺序。主模型失败后
                依次尝试。

        Returns:
            ASRResult。成功时 ``success=True``；所有模型均失败时
            ``success=False``，``error`` 为最后一个模型的错误信息。
        """
        audio_path = Path(file_path)

        # 文件存在检查
        if not audio_path.exists():
            return ASRResult(
                success=False,
                error=f"音频文件不存在: {audio_path}",
            )

        file_size = audio_path.stat().st_size

        # 文件大小预检
        if file_size > self._max_file_size_bytes:
            logger.warning(
                "文件过大，跳过 ASR: size=%d bytes > 上限=%d bytes",
                file_size, self._max_file_size_bytes,
            )
            return ASRResult(
                success=False,
                file_size_bytes=file_size,
                error=(
                    f"文件过大: {file_size} bytes > 上限 "
                    f"{self._max_file_size_bytes} bytes"
                ),
            )

        mime_type, _ = mimetypes.guess_type(str(audio_path))
        mime_type = mime_type or "audio/mpeg"
        file_name = audio_path.name

        # 模型链
        models = [model or self._model] + list(fallback_models)

        owns_client = self._client is None
        client = self._client
        if client is None:
            client = httpx.AsyncClient(timeout=httpx.Timeout(self._timeout))

        try:
            result: ASRResult | None = None
            for i, model_name in enumerate(models):
                result = await self._transcribe_with_model(
                    client, audio_path, file_name, mime_type,
                    model_name, file_size,
                )
                if result.success:
                    return result
                if i < len(models) - 1:
                    logger.warning(
                        "模型 %s 失败，回退下一模型: %s, error=%s",
                        model_name, models[i + 1], result.error,
                    )
            assert result is not None
            return result
        finally:
            if owns_client and client is not None:
                await client.aclose()
