"""转写链零件包：自包含的转写/纠错实现，只依赖标准库与 httpx。

成员（每个模块可独立导入，互不依赖）：
- ``gemini_asr``：Gemini 转写客户端（付费级，带句级时间轴与防假成功校验）
- ``siliconflow_asr``：硅基流动 ASR 客户端（兜底级，无时间轴，含垃圾稿质量门）
- ``llm_client``：OpenAI 兼容 chat completions 客户端（LLM 纠错出口）
- ``asr_corrector``：ASR 文本 LLM 纠错器（经注入的 callable 调 LLM，fail-safe）
- ``timeline``：句级时间轴规范化/校验纯函数
"""
