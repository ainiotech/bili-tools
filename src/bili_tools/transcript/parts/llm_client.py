"""OpenAI 兼容 LLM 异步客户端零件。

通过 httpx 异步调用 OpenAI 兼容的 ``/chat/completions`` 接口，支持纯文本
和 JSON 两种返回模式。内置五道防线应对生产网关的常见异常：

① content_filter（内容审核拦截）-> 零重试直接失败
② tool_calls（模型请求工具调用而非文本）-> 零重试直接失败
③ 空 completion（假成功空响应）-> 限 1 次重试
④ JSON 截断（finish_reason=length 或 JSON 解析失败）-> 重试并加大 max_tokens
⑤ 429 / 5xx / 超时 -> 指数退避有限重试

纯文本路径（``chat_completion`` / ``chat_completion_with_meta``）检测到
``finish_reason=length`` 时直接抛 ``LLMError(kind=truncated)``，不做重试，
让调用方知情。

支持 ``reasoning_effort`` 逐调用参数（构造默认 + 调用覆盖）和上下文分流
（``max_context_tokens`` + ``fallback_model``）。

默认请求超时支持环境变量 ``LLM_TIMEOUT``（秒，浮点数）：构造时未显式传
``timeout`` 则读该变量，未设置或值非法（非数字、非正数）回退 60.0 秒。

支持延迟分流链（``latency_fallback_seconds`` + ``fallback_chain``）：单次
请求超时后按链切换备用模型，每模型独立重试预算，链走尽才抛超时错误。
上下文分流先判定起始模型，延迟分流链追加备用模型，两者独立可叠加。

日志与异常信息均不包含 API key。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
from typing import Any

import httpx

logger = logging.getLogger("llm_client")

# ---------------------------------------------------------------------------
# 默认配置
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "https://api.openai.com/v1"
# 默认模型名：纠错用通用小模型，可在调用侧用环境变量 LLM_MODEL 覆盖
# （经 NewAPI 等自建网关调用时，改成网关支持的模型名）。
DEFAULT_MODEL = "gpt-4o-mini"
# 默认请求超时秒数：环境变量 LLM_TIMEOUT 未设置或非法时的回退值
DEFAULT_TIMEOUT = 60.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_MAX_TOKENS = 16384

# 退避参数
_RETRY_BASE_DELAY = 1.0
_MAX_RETRY_DELAY = 10.0
_MAX_RETRY_AFTER = 60.0

# 防线②：空 completion 重试上限
_MAX_EMPTY_RETRIES = 1

# 防线③：JSON 截断重试上限与 max_tokens 放大倍数
_MAX_TRUNCATION_RETRIES = 2
_TRUNCATION_TOKEN_MULTIPLIER = 2

# 错误分类常量
KIND_CONTENT_FILTER = "content_filter"
KIND_EMPTY = "empty"
KIND_TRUNCATED = "truncated"
KIND_TOOL_CALLS = "tool_calls"
KIND_HTTP = "http"
KIND_TIMEOUT = "timeout"


def _resolve_default_timeout() -> float:
    """解析环境变量 ``LLM_TIMEOUT`` 作为默认请求超时秒数。

    规则：未设置 / 空串视为未配置，静默回退 ``DEFAULT_TIMEOUT``（60.0）；
    非数字或非正数视为非法，记 warning 后同样回退；合法正值按浮点数返回
    （如 ``LLM_TIMEOUT=120`` 即 120 秒）。
    """
    raw = os.environ.get("LLM_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "环境变量 LLM_TIMEOUT=%r 不是合法数字，回退默认超时 %.0fs",
            raw,
            DEFAULT_TIMEOUT,
        )
        return DEFAULT_TIMEOUT
    if value <= 0:
        logger.warning(
            "环境变量 LLM_TIMEOUT=%r 不是正数，回退默认超时 %.0fs",
            raw,
            DEFAULT_TIMEOUT,
        )
        return DEFAULT_TIMEOUT
    return value


class LLMError(Exception):
    """LLM 请求失败的统一异常。

    Attributes:
        kind: 错误分类，取值为 ``content_filter`` / ``tool_calls`` / ``empty``
            / ``truncated`` / ``http`` / ``timeout``。
        status_code: HTTP 状态码（仅 ``http`` 类错误）。
        finish_reason: ``finish_reason`` 值（``content_filter`` / ``tool_calls`` / ``truncated`` 类错误）。
        completion_tokens: ``completion_tokens`` 值（``empty`` 类错误）。
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str = "unknown",
        status_code: int | None = None,
        finish_reason: str | None = None,
        completion_tokens: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.finish_reason = finish_reason
        self.completion_tokens = completion_tokens


class LLMClient:
    """OpenAI 兼容 chat completions 异步客户端。

    Args:
        api_key: API Key。为 ``None`` 时从环境变量 ``OPENAI_API_KEY`` 读取。
        base_url: API 基址，默认 ``https://api.openai.com/v1``。
        model: 模型名，默认 ``gpt-4o-mini``（调用侧可用 LLM_MODEL 覆盖）。
        timeout: 请求超时秒数。为 ``None``（默认）时读环境变量
            ``LLM_TIMEOUT``（未设置或非法回退 60.0）；显式传值优先于环境变量。
        max_retries: 首次请求失败后最多重试次数（默认 3，即最多 4 次请求）。
            仅用于防线⑤（429 / 5xx / 超时），不影响防线①②③④的独立预算。
            延迟分流链启用时，每个模型独立享有此预算。
        default_max_tokens: 调用方未指定 ``max_tokens`` 时的默认输出 token 预算。
        client: 可选的外部 ``httpx.AsyncClient``，主要用于测试替身注入。
            未注入时按 ``timeout`` 为每次调用创建临时客户端。
        retry_base_delay: 指数退避基准延迟秒数（默认 1.0，测试可设为 0）。
        reasoning_effort: 推理力度（如 ``low`` / ``medium`` / ``high``），
            写入 payload 的 ``reasoning_effort`` 字段。为 ``None`` 时不写入。
            可被逐调用参数覆盖。
        max_context_tokens: 上下文 token 上限，用于粗略估算 prompt 是否超限。
            为 ``None`` 时不启用上下文分流。
        fallback_model: 当 prompt 估算超限且 ``max_context_tokens`` 已设置时，
            自动切换到的备用模型名。为 ``None`` 时维持原模型不切换。
        latency_fallback_seconds: 延迟分流阈值秒数。与 ``fallback_chain``
            同时配置时启用延迟分流链：每次尝试的 httpx 超时压缩为
            ``min(timeout, latency_fallback_seconds)``，超时即切链中下一个模型。
        fallback_chain: 备用模型链，按序尝试。与 ``latency_fallback_seconds``
            同时配置时启用。切换只影响本次调用，不改 client 默认模型。
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        timeout: float | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        default_max_tokens: int = DEFAULT_MAX_TOKENS,
        client: httpx.AsyncClient | None = None,
        retry_base_delay: float = _RETRY_BASE_DELAY,
        reasoning_effort: str | None = None,
        max_context_tokens: int | None = None,
        fallback_model: str | None = None,
        latency_fallback_seconds: float | None = None,
        fallback_chain: list[str] | None = None,
    ) -> None:
        resolved_key = api_key if api_key is not None else os.environ.get(
            "OPENAI_API_KEY", ""
        )
        if not resolved_key:
            raise LLMError(
                "未提供 API key，且环境变量 OPENAI_API_KEY 未设置",
                kind=KIND_HTTP,
            )
        self._api_key = resolved_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        if timeout is None:
            timeout = _resolve_default_timeout()
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._default_max_tokens = default_max_tokens
        self._client = client
        self._retry_base_delay = max(0.0, retry_base_delay)
        self._reasoning_effort = reasoning_effort
        self._max_context_tokens = max_context_tokens
        self._fallback_model = fallback_model
        self._latency_fallback_seconds = latency_fallback_seconds
        self._fallback_chain = list(fallback_chain) if fallback_chain else None

    @property
    def model(self) -> str:
        """当前使用的模型名。"""
        return self._model

    @property
    def base_url(self) -> str:
        """API 基址。"""
        return self._base_url

    async def aclose(self) -> None:
        """关闭注入的外部 HTTP 客户端（如有）。"""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    def _estimate_prompt_tokens(
        self, system_prompt: str, user_prompt: str
    ) -> int:
        """粗略估算 prompt token 数。

        中文粗估：约 1.5 字符 / token（混合中英文场景的经验值，
        非精确分词，仅用于上下文分流的前置判断）。
        """
        return math.ceil((len(system_prompt) + len(user_prompt)) / 1.5)

    def _resolve_model(
        self, system_prompt: str, user_prompt: str
    ) -> str | None:
        """上下文分流：超限时返回 fallback_model，未超限返回 None。

        - max_context_tokens 为 None 时完全不启用，返回 None。
        - 估算超限且 fallback_model 已设置 -> 返回 fallback_model 并记录警告。
        - 估算超限但 fallback_model 未设置 -> 返回 None（维持原模型不切换）。
        """
        if self._max_context_tokens is None:
            return None
        estimated = self._estimate_prompt_tokens(system_prompt, user_prompt)
        if estimated <= self._max_context_tokens:
            return None
        if self._fallback_model is None:
            return None
        logger.warning(
            "prompt 估算 %d tokens 超过 max_context_tokens=%d，"
            "切换模型 %s -> %s",
            estimated,
            self._max_context_tokens,
            self._model,
            self._fallback_model,
        )
        return self._fallback_model

    def _is_latency_fallback_enabled(self) -> bool:
        """延迟分流链是否启用（两个参数都配且链非空）。"""
        return (
            self._latency_fallback_seconds is not None
            and self._fallback_chain is not None
            and len(self._fallback_chain) > 0
        )

    def _effective_timeout(self) -> float | None:
        """启用延迟分流时返回压缩后的 per-request 超时，否则 None。

        返回 None 时 ``_post_with_retries`` 不传 timeout kwarg，
        使用 httpx client 自身的默认超时，行为与未演进时完全一致。
        """
        if self._is_latency_fallback_enabled():
            assert self._latency_fallback_seconds is not None
            return min(self._timeout, self._latency_fallback_seconds)
        return None

    def _build_model_chain(self, model_override: str | None) -> list[str]:
        """构建模型尝试链。

        上下文分流先判定起始模型（``model_override``），延迟分流链追加备用
        模型。未启用延迟分流时只返回单个模型的列表。

        返回值保证非空：至少包含起始模型。
        """
        start_model = (
            model_override if model_override is not None else self._model
        )
        if not self._is_latency_fallback_enabled():
            return [start_model]
        assert self._fallback_chain is not None
        return [start_model] + list(self._fallback_chain)

    def _build_payload(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        response_format: dict[str, str] | None = None,
        reasoning_effort: str | None = None,
        model_override: str | None = None,
    ) -> dict[str, Any]:
        """构造 OpenAI 兼容 chat completions 请求体。"""
        payload: dict[str, Any] = {
            "model": model_override if model_override is not None else self._model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
        }
        if response_format:
            payload["response_format"] = response_format
        effective_max_tokens = (
            max_tokens if max_tokens is not None else self._default_max_tokens
        )
        payload["max_tokens"] = effective_max_tokens
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort
        return payload

    async def _retry_delay(self, exc: Exception, attempt: int) -> None:
        """指数退避；429 时优先遵守 Retry-After 响应头。"""
        delay = min(self._retry_base_delay * (2 ** attempt), _MAX_RETRY_DELAY)
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
            retry_after = exc.response.headers.get("Retry-After", "").strip()
            if retry_after:
                with contextlib.suppress(ValueError):
                    delay = min(max(float(retry_after), 0.0), _MAX_RETRY_AFTER)
        await asyncio.sleep(delay)

    async def _post_with_retries(
        self,
        client: httpx.AsyncClient,
        payload: dict[str, Any],
        *,
        timeout: float | None = None,
        skip_timeout_retry: bool = False,
    ) -> dict[str, Any]:
        """发送 chat completion 请求（含防线①②③⑤），返回完整响应 JSON。

        - 防线① content_filter：零重试，直接抛 ``LLMError(kind=content_filter)``。
        - 防线② tool_calls：零重试，直接抛 ``LLMError(kind=tool_calls)``。
        - 防线③ 空 completion：限 1 次重试；第 2 次仍空则抛
          ``LLMError(kind=empty)``。空响应重试不消耗普通 max_retries 额度。
        - 防线⑤ 429 / 5xx / 连接错误：按 ``max_retries`` + 退避重试。
        - 防线⑤ 超时：``skip_timeout_retry`` 为 False 时按 ``max_retries`` 重试；
          为 True 时（延迟分流链启用）第一次超时即抛 ``LLMError(kind=timeout)``，
          不做同模型重试，由调用方切换到链中下一个模型。
        - 401 / 403 等不可重试 4xx：直接抛 ``LLMError(kind=http)``。

        ``timeout`` 非 None 时作为 per-request 超时传给 ``client.post``，
        覆盖 client 默认超时（用于延迟分流链压缩超时）。为 None 时不传，
        使用 client 自身超时，行为与未演进时一致。
        """
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        url = f"{self._base_url}/chat/completions"
        actual_model = payload.get("model", self._model)
        # 报错定位后缀：实际请求地址与模型名（不含 key），用户据此判断是不是
        # NEWAPI_BASE / LLM_MODEL 配错。
        where = f"（地址 {url}，模型 {actual_model}）"

        normal_attempts = 0
        empty_retries_used = 0

        while True:
            try:
                post_kwargs: dict[str, Any] = {
                    "headers": headers,
                    "json": payload,
                }
                if timeout is not None:
                    post_kwargs["timeout"] = timeout
                response = await client.post(url, **post_kwargs)
                response.raise_for_status()
                data = response.json()
                _raise_if_empty_or_filtered(data, actual_model)
                logger.info(
                    "LLM 调用完成: model=%s, usage=%s",
                    actual_model,
                    data.get("usage", {}),
                )
                return data
            except LLMError as exc:
                if exc.kind == KIND_CONTENT_FILTER:
                    # 防线①：content_filter 零重试
                    logger.error(
                        "LLM 内容审查触发（不重试）: model=%s", actual_model
                    )
                    raise
                if exc.kind == KIND_TOOL_CALLS:
                    # 防线②：tool_calls 零重试
                    logger.error(
                        "LLM 返回 tool_calls（不重试）: model=%s", actual_model
                    )
                    raise
                if exc.kind == KIND_EMPTY:
                    # 防线③：空 completion 限 1 次重试
                    if empty_retries_used >= _MAX_EMPTY_RETRIES:
                        logger.error(
                            "LLM 空响应重试用尽（共尝试 %d 次）: model=%s",
                            empty_retries_used + 1,
                            actual_model,
                        )
                        raise
                    empty_retries_used += 1
                    logger.warning(
                        "LLM 空响应，第 %d 次重试: model=%s",
                        empty_retries_used,
                        actual_model,
                    )
                    await self._retry_delay(exc, empty_retries_used)
                else:
                    raise
            except httpx.TimeoutException as exc:
                if skip_timeout_retry:
                    # 延迟分流模式：超时是模型属性，重试同一模型无价值，
                    # 第一次超时即抛出，由调用方切换到链中下一个模型
                    raise LLMError(
                        f"LLM 请求超时（延迟分流模式，不重试直接切换）: {exc}{where}",
                        kind=KIND_TIMEOUT,
                    ) from exc
                # 防线⑤：超时重试
                if normal_attempts >= self._max_retries:
                    raise LLMError(
                        f"LLM 请求超时（已重试 {normal_attempts} 次）: {exc}{where}",
                        kind=KIND_TIMEOUT,
                    ) from exc
                normal_attempts += 1
                logger.warning(
                    "LLM 请求超时，第 %d 次重试: %s", normal_attempts, exc
                )
                await self._retry_delay(exc, normal_attempts)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status == 429 or status >= 500:
                    # 防线⑤：可重试的 HTTP 错误
                    if normal_attempts >= self._max_retries:
                        raise LLMError(
                            f"HTTP {status}（已重试 {normal_attempts} 次）{where}",
                            kind=KIND_HTTP,
                            status_code=status,
                        ) from exc
                    normal_attempts += 1
                    logger.warning(
                        "LLM 请求失败 HTTP %d，第 %d 次重试",
                        status,
                        normal_attempts,
                    )
                    await self._retry_delay(exc, normal_attempts)
                else:
                    # 不可重试的 4xx
                    raise LLMError(
                        f"HTTP {status}: {exc.response.text}{where}",
                        kind=KIND_HTTP,
                        status_code=status,
                    ) from exc
            except httpx.RequestError as exc:
                # 连接错误等请求异常
                if normal_attempts >= self._max_retries:
                    raise LLMError(
                        f"请求异常（已重试 {normal_attempts} 次）: {exc}{where}",
                        kind=KIND_HTTP,
                    ) from exc
                normal_attempts += 1
                logger.warning(
                    "LLM 请求异常: %s，第 %d 次重试", exc, normal_attempts
                )
                await self._retry_delay(exc, normal_attempts)

    # ------------------------------------------------------------------
    # 公开接口
    # ------------------------------------------------------------------

    async def chat_completion(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        response_format: dict[str, str] | None = None,
        reasoning_effort: str | None = None,
    ) -> str:
        """发送 chat completion 请求，返回文本内容。

        Args:
            system_prompt: 系统提示词。
            user_prompt: 用户提示词。
            temperature: 采样温度，默认 0.0（确定性输出）。
            max_tokens: 最大输出 token 数；为 ``None`` 时使用构造时的
                ``default_max_tokens``。
            response_format: 响应格式指定（如 ``{"type": "json_object"}``）。
            reasoning_effort: 逐调用推理力度；为 ``None`` 时回落构造值。

        Returns:
            LLM 生成的文本内容。部分渠道 reasoning-only 返回时 content
            为 null，按空串返回避免调用方崩溃。
        """
        content, _usage = await self.chat_completion_with_meta(
            system_prompt,
            user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
            reasoning_effort=reasoning_effort,
        )
        return content or ""

    async def chat_completion_with_meta(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        response_format: dict[str, str] | None = None,
        reasoning_effort: str | None = None,
    ) -> tuple[str | None, dict]:
        """同 ``chat_completion``，但返回 ``(content, usage)``。

        ``usage`` 为响应中的 token 使用统计字典；无 usage 字段时返回仅含
        ``served_model`` 的字典。``content`` 为 ``None`` 时表示渠道返回了
        null content（如 reasoning-only）。

        检测到 ``finish_reason=length`` 时抛 ``LLMError(kind=truncated)``，
        不做重试，让调用方知情。

        延迟分流链（``latency_fallback_seconds`` + ``fallback_chain`` 同时
        配置时启用）：先经上下文分流（``max_context_tokens`` +
        ``fallback_model``）判定起始模型，再按 ``fallback_chain`` 逐模型尝试。
        每次尝试的 httpx 超时压缩为 ``min(timeout, latency_fallback_seconds)``，
        超时不做同模型重试（第一次超时即切下一个模型），记 warning 日志；
        429/5xx/连接错误仍按 ``max_retries`` 重试（按模型独立）。非超时错误
        不触发切换。链走尽才抛 ``LLMError(kind=timeout)``。
        切换只影响本次调用，不改 client 默认模型。

        ``usage`` 字典额外包含 ``served_model`` 键（实际服务的模型名），
        方便调用方记录走了哪一跳。
        """
        effective_reasoning_effort = (
            reasoning_effort if reasoning_effort is not None
            else self._reasoning_effort
        )
        model_override = self._resolve_model(system_prompt, user_prompt)
        model_chain = self._build_model_chain(model_override)
        owns_client = self._client is None
        client = self._client
        if client is None:
            client = httpx.AsyncClient(timeout=self._timeout)
        try:
            data: dict[str, Any] | None = None
            served_model = ""
            for idx, try_model in enumerate(model_chain):
                payload = self._build_payload(
                    system_prompt,
                    user_prompt,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    response_format=response_format,
                    reasoning_effort=effective_reasoning_effort,
                    model_override=try_model,
                )
                try:
                    data = await self._post_with_retries(
                        client, payload,
                        timeout=self._effective_timeout(),
                        skip_timeout_retry=self._is_latency_fallback_enabled(),
                    )
                    served_model = try_model
                    break
                except LLMError as exc:
                    if (
                        exc.kind == KIND_TIMEOUT
                        and idx < len(model_chain) - 1
                    ):
                        logger.warning(
                            "LLM 延迟分流：模型 %s 超时"
                            "（阈值 %.1fs），切换到备用模型 %s",
                            try_model,
                            self._latency_fallback_seconds,
                            model_chain[idx + 1],
                        )
                        continue
                    raise
            assert data is not None  # 循环内要么 break 要么 raise
            finish_reason: str | None = data["choices"][0].get(
                "finish_reason"
            )
            if finish_reason == "length":
                raise LLMError(
                    f"纯文本响应被截断（finish_reason=length, "
                    f"model={served_model}）",
                    kind=KIND_TRUNCATED,
                    finish_reason=finish_reason,
                )
            content: str | None = data["choices"][0]["message"]["content"]
            usage: dict = dict(data.get("usage") or {})
            usage["served_model"] = served_model
            return content, usage
        finally:
            if owns_client and client is not None:
                await client.aclose()

    async def chat_completion_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
    ) -> dict:
        """发送 chat completion 请求并解析为 JSON dict。

        自动添加 ``response_format={"type": "json_object"}`` 和 JSON 提示。
        内置防线④：当 ``finish_reason=length``（响应被截断）或 JSON 解析失败时，
        加大 ``max_tokens`` 并重试（最多 2 次）。

        Args:
            reasoning_effort: 逐调用推理力度；为 ``None`` 时回落构造值。

        Returns:
            解析后的 JSON 字典。
        """
        result, _usage = await self.chat_completion_json_with_meta(
            system_prompt,
            user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
        )
        return result

    async def chat_completion_json_with_meta(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
    ) -> tuple[dict, dict]:
        """同 ``chat_completion_json``，但返回 ``(parsed_json, usage)``。

        延迟分流链行为与 ``chat_completion_with_meta`` 一致：先上下文分流
        判定起始模型，再按 ``fallback_chain`` 逐模型尝试。超时不做同模型重试
        （第一次超时即切模型）；429/5xx/连接错误仍按 ``max_retries`` 重试
        （按模型独立）；截断重试预算（防线④）也按模型独立。非超时错误不切。

        ``usage`` 字典额外包含 ``served_model`` 键（实际服务的模型名）。
        """
        # 部分兼容层要求使用 json_object 时输入消息中必须出现 "json" 字样
        json_hint = "请直接输出合法 JSON 对象，不要包含 markdown 代码块。"
        if "json" not in system_prompt.lower():
            system_prompt = f"{system_prompt}\n{json_hint}"
        if "json" not in user_prompt.lower():
            user_prompt = f"{user_prompt}\n{json_hint}"

        effective_reasoning_effort = (
            reasoning_effort if reasoning_effort is not None
            else self._reasoning_effort
        )
        model_override = self._resolve_model(system_prompt, user_prompt)
        model_chain = self._build_model_chain(model_override)
        effective_max_tokens = (
            max_tokens if max_tokens is not None else self._default_max_tokens
        )

        owns_client = self._client is None
        client = self._client
        if client is None:
            client = httpx.AsyncClient(timeout=self._timeout)
        try:
            for idx, try_model in enumerate(model_chain):
                truncation_retries = 0
                model_max_tokens = effective_max_tokens
                try:
                    while True:
                        payload = self._build_payload(
                            system_prompt,
                            user_prompt,
                            temperature=temperature,
                            max_tokens=model_max_tokens,
                            response_format={"type": "json_object"},
                            reasoning_effort=effective_reasoning_effort,
                            model_override=try_model,
                        )
                        data = await self._post_with_retries(
                            client, payload,
                            timeout=self._effective_timeout(),
                            skip_timeout_retry=self._is_latency_fallback_enabled(),
                        )
                        content: str | None = data["choices"][0]["message"]["content"]
                        finish_reason: str | None = data["choices"][0].get(
                            "finish_reason"
                        )
                        usage: dict = dict(data.get("usage") or {})

                        # 防线④：finish_reason=length 表示响应被截断
                        if finish_reason == "length":
                            if truncation_retries >= _MAX_TRUNCATION_RETRIES:
                                raise LLMError(
                                    f"JSON 响应被截断（finish_reason=length，"
                                    f"已重试 {truncation_retries} 次）",
                                    kind=KIND_TRUNCATED,
                                    finish_reason=finish_reason,
                                )
                            truncation_retries += 1
                            model_max_tokens = int(
                                model_max_tokens * _TRUNCATION_TOKEN_MULTIPLIER
                            )
                            logger.warning(
                                "JSON 响应被截断，加大 max_tokens=%d，第 %d 次重试",
                                model_max_tokens,
                                truncation_retries,
                            )
                            continue

                        # 尝试解析 JSON
                        try:
                            parsed = _parse_json_response(content)
                        except (json.JSONDecodeError, ValueError) as exc:
                            if truncation_retries >= _MAX_TRUNCATION_RETRIES:
                                raise LLMError(
                                    f"JSON 解析失败（已重试 {truncation_retries} 次）: {exc}",
                                    kind=KIND_TRUNCATED,
                                    finish_reason=finish_reason,
                                ) from exc
                            truncation_retries += 1
                            model_max_tokens = int(
                                model_max_tokens * _TRUNCATION_TOKEN_MULTIPLIER
                            )
                            logger.warning(
                                "JSON 解析失败，加大 max_tokens=%d，第 %d 次重试",
                                model_max_tokens,
                                truncation_retries,
                            )
                            continue

                        usage["served_model"] = try_model
                        return parsed, usage
                except LLMError as exc:
                    if (
                        exc.kind == KIND_TIMEOUT
                        and idx < len(model_chain) - 1
                    ):
                        logger.warning(
                            "LLM 延迟分流：模型 %s 超时"
                            "（阈值 %.1fs），切换到备用模型 %s",
                            try_model,
                            self._latency_fallback_seconds,
                            model_chain[idx + 1],
                        )
                        continue
                    raise
            # 链走尽（循环内要么 return 要么 raise，不应到达此处）
            raise LLMError("延迟分流链走尽", kind=KIND_TIMEOUT)
        finally:
            if owns_client and client is not None:
                await client.aclose()


# ---------------------------------------------------------------------------
# 模块级工具函数
# ---------------------------------------------------------------------------


def _raise_if_empty_or_filtered(data: Any, model: str = "") -> None:
    """检测内容审查、tool_calls 和空响应，命中则抛对应 ``LLMError``。

    判定优先级：
    1. 任一 choice 的 ``finish_reason == "content_filter"``
       -> ``LLMError(kind=content_filter)``（零重试）
    2. content 为空且 ``finish_reason`` 含 ``"filter"``
       -> ``LLMError(kind=content_filter)``（零重试）
    3. 任一 choice 的 ``finish_reason == "tool_calls"``
       -> ``LLMError(kind=tool_calls)``（零重试）
    4. content 为 None / 空串 / 纯空白（非 filter / tool_calls 原因）
       -> ``LLMError(kind=empty)``（限 1 次重试）

    ``model`` 参数写入异常 message，方便日志定位。
    """
    choices: list = []
    content: Any = None
    finish_reason: str | None = None
    if isinstance(data, dict):
        with contextlib.suppress(KeyError, IndexError, TypeError):
            choices = data["choices"]
            content = choices[0]["message"]["content"]
            finish_reason = choices[0].get("finish_reason")

    # 1. 任一 choice 的 finish_reason == "content_filter"
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        fr = choice.get("finish_reason")
        if fr == "content_filter":
            raise LLMError(
                f"LLM 内容审查触发（finish_reason=content_filter, model={model}）",
                kind=KIND_CONTENT_FILTER,
                finish_reason=fr,
            )

    # 2. content 为空且 finish_reason 含 "filter"
    if not (isinstance(content, str) and content.strip()):
        if finish_reason and "filter" in finish_reason:
            raise LLMError(
                f"LLM 内容审查触发（finish_reason={finish_reason}, model={model}）",
                kind=KIND_CONTENT_FILTER,
                finish_reason=finish_reason,
            )

    # 4. 任一 choice 的 finish_reason == "tool_calls" -> 零重试
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        fr = choice.get("finish_reason")
        if fr == "tool_calls":
            raise LLMError(
                f"LLM 返回 tool_calls 而非文本（finish_reason=tool_calls, model={model}）",
                kind=KIND_TOOL_CALLS,
                finish_reason=fr,
            )

    # 5. content 有有效文本 -> 正常
    if isinstance(content, str) and content.strip():
        return

    # 6. content 为空（非 filter / tool_calls 原因）-> empty
    usage = data.get("usage") if isinstance(data, dict) else None
    completion_tokens = (
        usage.get("completion_tokens") if isinstance(usage, dict) else None
    )
    raise LLMError(
        f"content 无有效文本（completion_tokens={completion_tokens}, model={model}）",
        kind=KIND_EMPTY,
        completion_tokens=(
            completion_tokens if isinstance(completion_tokens, int) else None
        ),
    )


def _parse_json_response(response: str | None) -> dict[str, Any]:
    """把 LLM 返回文本解析为 JSON dict。

    容忍 markdown 代码块围栏和字符串值内部的裸控制字符。
    部分渠道 reasoning-only 返回时 content 为 null，按空串处理，
    走统一的 ``JSONDecodeError`` 路径。
    """
    cleaned = (response or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    try:
        result: dict[str, Any] = json.loads(cleaned)
    except json.JSONDecodeError:
        # 长文本输出常在字符串值里夹带裸控制字符（换行/制表），
        # 先转义字符串内部的控制字符再解析一次，仍失败则抛原错。
        result = json.loads(_escape_control_chars_in_strings(cleaned))
    return result


def _escape_control_chars_in_strings(text: str) -> str:
    """把 JSON 字符串值内部的裸控制字符转义为 ``\\uXXXX``。

    LLM 长文本输出（如多平台文案）常在字符串值里直接包含裸换行，
    严格 ``json.loads`` 会报 *Invalid control character*。只在字符串内部
    （未转义双引号之间）做转义，JSON 结构空白不受影响。
    """
    out: list[str] = []
    in_string = False
    escaped = False
    for ch in text:
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if ch == "\\":
            out.append(ch)
            escaped = True
            continue
        if ch == '"':
            in_string = not in_string
            out.append(ch)
            continue
        if in_string and ord(ch) < 0x20:
            out.append(f"\\u{ord(ch):04x}")
            continue
        out.append(ch)
    return "".join(out)
