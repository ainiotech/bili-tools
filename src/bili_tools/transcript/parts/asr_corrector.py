"""ASR 转写文本 LLM 纠错器。

对 ASR 原始转写文本做 LLM 纠错（同音字/口语化断句/重复词/术语），
输出 corrected 文本。LLM 调用经注入的 async callable 完成
（零件不自含 HTTP/LLM client，不读 API key）。

fail-safe 原则：LLM 异常、返回空串/空白 -> 返回原文 + error 描述，
绝不抛异常阻断；调用方用原文继续。

v0.2.0 加法演进：长文本分块纠错。输入超过 max_chunk_chars 时自动切分为
若干块（优先在句子边界切），逐块调 LLM 纠错后拼接。单块失败回落原文，
其余块不受影响。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

# LLM callable 类型别名：(system_prompt, user_prompt) -> Awaitable[str]
LLMCallable = Callable[[str, str], Awaitable[str]]

# 句子边界字符：句号/问号/叹号/换行符（含半角）
_SENTENCE_BOUNDARIES = "。！？\n!?."

DEFAULT_SYSTEM_PROMPT = """你是一位专业的中文语音转写文本校对专家。

任务：对提供的语音识别（ASR）转写文本进行校对和纠错，输出修正后的完整文本。

要求：
1. 只输出修正后的文本，不要添加解释、总结或 markdown 代码块。
2. 修正同音字错误（如"的/地/得"、人名、品牌名、技术术语等）。
3. 修正口语化断句和重复词，使其更符合书面表达。
4. 保持原文的段落结构和说话人语义，不要大幅改写或扩写。
5. 不要编造 ASR 文本中没有的内容；不确定时保留原样。
6. 如果原文已经是高质量文本，直接返回原文即可。
"""


@dataclass(frozen=True, slots=True)
class CorrectionResult:
    """ASR 纠错结果。

    corrected_text: 纠错后文本；失败时回落为原文。
    timeline_aligned: 恒为 False--纠错后文本无法映射回原始 segment 时间戳。
    error: 非 None 表示纠错失败或部分块失败（调用方用原文继续，不阻断）。
    chunks: 实际执行的块数（1 表示未分块，>1 表示分块纠错）。
    """

    corrected_text: str
    timeline_aligned: bool
    error: str | None
    chunks: int = 1


async def correct(
    raw_text: str,
    llm: LLMCallable,
    *,
    system_prompt: str | None = None,
    max_chunk_chars: int = 6000,
) -> CorrectionResult:
    """对 ASR 原始转写文本做 LLM 纠错。

    Args:
        raw_text: ASR 原始转写文本。
        llm: 注入的 LLM 调用 callable，签名为
            ``(system_prompt: str, user_prompt: str) -> Awaitable[str]``。
            user_prompt 直接放 raw_text（或分块后的文本块）全文。
        system_prompt: 可选的自定义 system prompt；默认使用 DEFAULT_SYSTEM_PROMPT。
        max_chunk_chars: 单块最大字符数，默认 6000。输入长度 ≤ 此值时单次调用
            （行为与 v0.1.0 完全一致）；超过时自动分块纠错。

    Returns:
        CorrectionResult。error 非 None 表示纠错失败或部分块失败，
        corrected_text 回落为原文（或已纠错块拼接 + 失败块原文），
        调用方用原文继续，不阻断。chunks 为实际执行的块数。
    """
    # 空文本/空白文本：直接返回原文，不调 LLM
    if not raw_text or not raw_text.strip():
        return CorrectionResult(
            corrected_text=raw_text,
            timeline_aligned=False,
            error=None,
            chunks=1,
        )

    prompt = system_prompt if system_prompt is not None else DEFAULT_SYSTEM_PROMPT

    # 切分文本
    chunks = _split_text(raw_text, max_chunk_chars)

    # 单块路径：行为与 v0.1.0 完全一致（短输入零变化）
    if len(chunks) == 1:
        return await _correct_single(raw_text, prompt, llm)

    # 多块路径：逐块纠错，失败块回落原文
    corrected_parts: list[str] = []
    failed_chunks: list[int] = []
    total = len(chunks)

    for i, chunk in enumerate(chunks, 1):
        try:
            content = await llm(prompt, chunk)
            if not content or not content.strip():
                logger.warning(
                    "ASR 纠错第 %d/%d 块返回空内容（fail-safe，回落原文）",
                    i, total,
                )
                corrected_parts.append(chunk)
                failed_chunks.append(i)
            else:
                corrected_chunk = content.strip()
                logger.info(
                    "ASR 纠错第 %d/%d 块完成: input_len=%d, output_len=%d",
                    i, total, len(chunk), len(corrected_chunk),
                )
                corrected_parts.append(corrected_chunk)
        except Exception as exc:  # noqa: BLE001
            error = f"LLM 调用失败: {type(exc).__name__}: {exc}"
            logger.warning(
                "ASR 纠错第 %d/%d 块失败（fail-safe，回落原文）: %s",
                i, total, error,
            )
            corrected_parts.append(chunk)
            failed_chunks.append(i)

    corrected_text = "".join(corrected_parts)

    if failed_chunks:
        failed_desc = ",".join(str(c) for c in failed_chunks)
        error = f"第 {failed_desc}/{total} 块失败已回落原文"
        logger.warning("ASR 纠错分块完成（含失败块）: %s", error)
    else:
        error = None
        logger.info(
            "ASR 纠错分块完成: chunks=%d, input_len=%d, output_len=%d",
            total, len(raw_text), len(corrected_text),
        )

    return CorrectionResult(
        corrected_text=corrected_text,
        timeline_aligned=False,
        error=error,
        chunks=total,
    )


async def _correct_single(
    raw_text: str,
    prompt: str,
    llm: LLMCallable,
) -> CorrectionResult:
    """单块纠错（v0.1.0 行为，零变化）。"""
    # LLM 调用（fail-safe：异常不抛出）
    try:
        content = await llm(prompt, raw_text)
    except Exception as exc:  # noqa: BLE001
        error = f"LLM 调用失败: {type(exc).__name__}: {exc}"
        logger.warning("ASR 纠错 LLM 调用失败（fail-safe）: %s", error)
        return CorrectionResult(
            corrected_text=raw_text,
            timeline_aligned=False,
            error=error,
            chunks=1,
        )

    # LLM 返回空串/空白：fail-safe 回原文
    if not content or not content.strip():
        error = "LLM 返回空内容"
        logger.warning("ASR 纠错 LLM 返回空内容（fail-safe）")
        return CorrectionResult(
            corrected_text=raw_text,
            timeline_aligned=False,
            error=error,
            chunks=1,
        )

    # LLM 返回非空：返回纠错文本（strip 后）
    corrected = content.strip()
    logger.info(
        "ASR 纠错完成: input_len=%d, output_len=%d",
        len(raw_text),
        len(corrected),
    )
    return CorrectionResult(
        corrected_text=corrected,
        timeline_aligned=False,
        error=None,
        chunks=1,
    )


def _split_text(text: str, max_chars: int) -> list[str]:
    """将文本切分为不超过 max_chars 的块。

    优先在句子边界切分（句号/问号/叹号/换行符之后），找不到边界才硬切。

    Args:
        text: 待切分文本。
        max_chars: 单块最大字符数。

    Returns:
        切分后的块列表。输入不超过 max_chars 时返回单元素列表。
    """
    if max_chars < 1:
        max_chars = 1
    if len(text) <= max_chars:
        return [text]

    chunks: list[str] = []
    start = 0
    total_len = len(text)

    while start < total_len:
        remaining = total_len - start
        if remaining <= max_chars:
            chunks.append(text[start:])
            break

        # 在 [start, start+max_chars) 窗口内找最后一个句子边界
        window = text[start:start + max_chars]
        boundary_idx = -1
        for i in range(len(window) - 1, -1, -1):
            if window[i] in _SENTENCE_BOUNDARIES:
                boundary_idx = i
                break

        if boundary_idx >= 0:
            # 边界字符归入当前块，下一块从边界后开始
            end = start + boundary_idx + 1
        else:
            # 无边界：硬切
            end = start + max_chars

        chunks.append(text[start:end])
        start = end

    return chunks
