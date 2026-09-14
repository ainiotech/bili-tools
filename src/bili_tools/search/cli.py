"""关键词搜索命令行入口。

用法::

    python -m bili_tools.search "关键词" --max-results 20 --auto -o out.json

凭证：环境变量 ``BILI_COOKIE`` 优先，其次本地凭证池轮转（``--credentials-file``
可指定池文件）。命令与日志不出现 cookie 明文。
模型：``NEWAPI_KEY`` + ``NEWAPI_BASE``（可选 ``LLM_MODEL``）配置齐全才启用选词
环节，缺配置时照常用原词搜索，并在 stderr 与产物 stats 里如实标注「这一步没有
大模型参与」。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Awaitable, Callable, Optional, Sequence

from .searcher import (
    DEFAULT_MAX_RESULTS,
    DEFAULT_MIN_DURATION,
    DEFAULT_SAMPLE_SIZE,
    DEFAULT_STALE_DAYS,
    DEFAULT_STALE_MIN_VIEWS,
    SearchResult,
    keyword_search,
)

logger = logging.getLogger(__name__)

# 用户可见日志统一格式：时间戳 + 级别 + 消息
# （search / download / credit_farm / transcript 四个 CLI 用同一个串）
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"

DEFAULT_MODEL = "insight_llm"
_LLM_TIMEOUT_SECONDS = 60.0

# (system_prompt, user_prompt) -> Awaitable[str]
LLMCallable = Callable[[str, str], Awaitable[str]]


def _configure_console_encoding() -> None:
    """Windows 命令行下保持中文 UTF-8 输出。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    """创建命令行参数解析器（参数与旧 skill 说明书一致）。"""
    parser = argparse.ArgumentParser(
        prog="python -m bili_tools.search",
        description=(
            "按关键词搜 B 站视频：拉黑词预检 -> 样本搜索 -> （可选）大模型选词 "
            "-> 正式搜索 -> 过滤排序 -> 补齐 UP 主粉丝数"
        ),
    )
    parser.add_argument("keyword", nargs="?", help="搜索关键词（必填）")
    parser.add_argument(
        "--max-results",
        type=int,
        default=DEFAULT_MAX_RESULTS,
        help=f"最大结果数（默认 {DEFAULT_MAX_RESULTS}）",
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help="自动采用候选改写词并经模型判定后正式搜索；不加也照常完成搜索（用原词）",
    )
    parser.add_argument(
        "--min-duration",
        type=float,
        default=DEFAULT_MIN_DURATION,
        help=f"最低视频时长（秒），低于被过滤（默认 {DEFAULT_MIN_DURATION:g}）",
    )
    parser.add_argument(
        "--stale-days",
        type=int,
        default=DEFAULT_STALE_DAYS,
        help=f"陈旧天数阈值（默认 {DEFAULT_STALE_DAYS}）",
    )
    parser.add_argument(
        "--stale-min-views",
        type=int,
        default=DEFAULT_STALE_MIN_VIEWS,
        help=f"陈旧视频最低播放量阈值（默认 {DEFAULT_STALE_MIN_VIEWS}）",
    )
    parser.add_argument(
        "--no-enrich-fans",
        action="store_true",
        help="关闭 UP 主粉丝数补齐（默认开启，走 B 站公开接口，免费）",
    )
    parser.add_argument(
        "--output",
        "-o",
        default="",
        help="产物 JSON 路径（不指定则打印到终端）",
    )
    parser.add_argument(
        "--credentials-file",
        default="",
        help="本地凭证池文件路径（默认在当前目录 .data/ 下探测）",
    )
    parser.add_argument(
        "--sample-size",
        type=int,
        default=DEFAULT_SAMPLE_SIZE,
        help=f"喂给大模型的样本条数（默认 {DEFAULT_SAMPLE_SIZE}）",
    )
    parser.add_argument(
        "--max-candidates",
        type=int,
        default=5,
        help="最多采纳的候选改写词数（默认 5）",
    )
    parser.add_argument(
        "--no-cookie",
        action="store_true",
        help="不使用任何凭证（公开接口匿名搜索，结果可能更少）",
    )
    return parser


def _load_env_dict() -> dict[str, str]:
    """读仓根/当前目录 .env（有就合并，没有不影响）。"""
    try:
        from bili_tools.config import load_dotenv
    except ImportError:
        logger.debug("配置模块未装齐，跳过 .env 加载")
        return {}
    try:
        return load_dotenv() or {}
    except Exception as exc:  # noqa: BLE001 - 配置读取失败不阻断
        logger.warning("读取 .env 失败（按无配置处理）: %s", exc)
        return {}


def _get_config(key: str, env_dict: dict[str, str], default: str = "") -> str:
    """取配置值： ``bili_tools.config.get_config`` 优先，缺失时本地兜底。"""
    try:
        from bili_tools.config import get_config
    except ImportError:
        return env_dict.get(key, default)
    try:
        return get_config(key, env_dict, default)
    except Exception as exc:  # noqa: BLE001 - 配置异常按缺配置处理
        logger.warning("读取配置 %s 失败（按缺配置处理）: %s", key, exc)
        return env_dict.get(key, default)


def _call_chat_api(
    api_key: str,
    base_url: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout: float = _LLM_TIMEOUT_SECONDS,
) -> str:
    """同步调用 OpenAI 兼容 chat/completions（纯 stdlib，不引第三方依赖）。"""
    url = f"{base_url.rstrip('/')}/chat/completions"
    payload = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")

    request = urllib.request.Request(url, data=payload, method="POST")
    request.add_header("Authorization", f"Bearer {api_key}")
    request.add_header("Content-Type", "application/json; charset=utf-8")

    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        raise RuntimeError(f"LLM API HTTP {exc.code}: {detail[:200]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"LLM API 连接失败: {exc.reason}") from exc

    data = json.loads(body)
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("LLM API 返回无 choices")
    content = choices[0].get("message", {}).get("content", "")
    if not content:
        raise RuntimeError("LLM API 返回空 content")
    return content


def create_llm_callable(
    api_key: str,
    base_url: str,
    model: str = DEFAULT_MODEL,
    *,
    timeout: float = _LLM_TIMEOUT_SECONDS,
) -> LLMCallable | None:
    """创建 async LLM callable；缺 key 或 base_url 时返回 None（选词环节跳过）。"""
    if not (api_key or "").strip() or not (base_url or "").strip():
        logger.info("未配置大模型（缺 key 或 base_url），选词环节将跳过")
        return None

    key = api_key.strip()
    base = base_url.strip()
    model_name = (model or "").strip() or DEFAULT_MODEL

    async def _call(system_prompt: str, user_prompt: str) -> str:
        return await asyncio.to_thread(
            _call_chat_api, key, base, model_name, system_prompt, user_prompt, timeout
        )

    return _call


def _print_summary(result: SearchResult) -> None:
    """把统计与降级信息打到 stderr（说人话，且必报降级）。"""
    stats = result.stats
    if stats.blocked and stats.final_count == 0 and stats.raw_count == 0:
        print(f"[拦截] 关键词已被拉黑，未发起搜索: {stats.block_reason}", file=sys.stderr)
        return

    print(
        f"[统计] 关键词='{stats.keyword}' 实际搜索词='{stats.final_keyword}' "
        f"样本={stats.sample_count} 原始={stats.raw_count} "
        f"过滤后={stats.filtered_count} 最终={stats.final_count}",
        file=sys.stderr,
    )
    if stats.fans_author_count:
        print(
            f"[粉丝数] 补齐 {stats.fans_author_count} 位 UP 主 / {stats.fans_filled_count} 条",
            file=sys.stderr,
        )
    if stats.blocked:
        print(f"[提示] 关键词被判定需要人工确认: {stats.block_reason}", file=sys.stderr)

    if stats.probe_skipped:
        print(
            "[降级必报] 智能选词这一步没有大模型参与，用的是你的原词"
            f"（原因：{stats.probe_skip_reason}）",
            file=sys.stderr,
        )
    if stats.probe_error:
        print(
            f"[降级必报] 智能选词调用失败，已沿用你的原词继续（原因：{stats.probe_error}）",
            file=sys.stderr,
        )
    if stats.final_keyword != stats.keyword and not stats.rewrite_rejected:
        print(f"[换词] 已采用更具体的搜索词: '{stats.final_keyword}'", file=sys.stderr)
    if stats.rewrite_rejected:
        print(
            f"[换词] 候选词 '{stats.rewrite_rejected_word}' 未采用，已回退原词"
            f"（原因：{stats.rewrite_reason}）",
            file=sys.stderr,
        )
    if stats.candidates:
        words = "、".join(c.word for c in stats.candidates)
        print(f"[候选词] 可加 --auto 自动采用: {words}", file=sys.stderr)
    elif stats.no_candidate_reason:
        print(f"[候选词] 无（{stats.no_candidate_reason}）", file=sys.stderr)


def _write_result(result: SearchResult, output_path: str) -> None:
    """产物写盘或打印；写盘只落 JSON，统计另走 stderr。"""
    text = result.to_json(ensure_ascii=False)
    if output_path:
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"结果已写入 {path}")
    else:
        print(text)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """命令行入口。返回进程退出码。"""
    _configure_console_encoding()
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.keyword:
        parser.print_help()
        return 1

    env_dict = _load_env_dict()

    cookie = ""
    if not args.no_cookie:
        from .credentials import acquire_cookie

        cookie = acquire_cookie(
            credentials_file=args.credentials_file or None,
        )
        if not cookie:
            print(
                "[提示] 没取到登录凭证，本次按未登录状态搜索（结果可能更少）；"
                "要扫码入池请用 python -m bili_tools.credit_farm --login-one <号名>",
                file=sys.stderr,
            )

    llm_callable = create_llm_callable(
        api_key=_get_config("NEWAPI_KEY", env_dict),
        base_url=_get_config("NEWAPI_BASE", env_dict),
        model=_get_config("LLM_MODEL", env_dict, DEFAULT_MODEL),
    )

    try:
        result = asyncio.run(
            keyword_search(
                args.keyword,
                max_results=args.max_results,
                auto=args.auto,
                cookie=cookie,
                llm_callable=llm_callable,
                min_duration=args.min_duration,
                stale_days=args.stale_days,
                stale_min_views=args.stale_min_views,
                enrich_fans=not args.no_enrich_fans,
                sample_size=args.sample_size,
                max_candidates=args.max_candidates,
            )
        )
    except ImportError as exc:
        print(
            f"[失败] 搜索引擎组件缺失，无法运行: {exc}\n"
            "请先在项目根目录完成安装（pip install -e .）",
            file=sys.stderr,
        )
        return 3  # 与 transcript 一致的「环境缺依赖」退出码
    except Exception as exc:  # noqa: BLE001 - CLI 顶层兜底，报清楚不抛栈
        print(f"[失败] 搜索未完成: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    _write_result(result, args.output)
    _print_summary(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
