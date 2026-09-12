"""B 站逐字稿转写包：CC 字幕 → Gemini → 硅基 ASR 兜底链。

命令行入口（三种取稿场景 + 自检）：::

    python -m bili_tools.transcript BV1xx411c7mD          # 单视频
    python -m bili_tools.transcript --batch list.txt      # 批量清单
    python -m bili_tools.transcript --keyword "关键词"    # 先搜后转
    python -m bili_tools.transcript --check               # 自检（只调免费接口）

产物为每视频三件套：``{BV}_raw.txt`` / ``{BV}_corrected.txt`` /
``{BV}.segments.json``（句级时间轴）。

模块分工：
- ``cli``：命令行入口与产物落盘（成本闸门、降级必报、汇总输出）
- ``pipeline``：转写链编排（``transcribe_video`` / ``transcribe_batch``）
- ``contracts``：转写侧数据契约（句级时间轴段与结果）
- ``parts``：自包含零件（Gemini / 硅基 ASR / LLM 客户端 / 纠错器 / 时间轴）
- ``_deps``：跨任务模块（parser / config / bili_api / credit_farm / download /
  search）的惰性解析，全部函数内按需 import，不建立顶层依赖。
"""
