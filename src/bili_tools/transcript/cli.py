"""B站逐字稿统一入口（skill 后端）。

一个命令覆盖三种取稿场景，产物落盘为可直接阅读的逐字稿文件：

    单视频：  python -m bili_tools.transcript BV1xx411c7mD
    单视频：  python -m bili_tools.transcript https://www.bilibili.com/video/BV1xx411c7mD
    批量：    python -m bili_tools.transcript --batch list.txt     # 每行一个 BV 号/URL
    关键词：  python -m bili_tools.transcript --keyword "关键词" --max-results 5
    自检：    python -m bili_tools.transcript --check

转写链（默认 auto）：CC 字幕 → 大模型听音识别 → 硅基流动识别 兜底。
- 成本闸门：成本提示只在对应付费级真装配时才打——配了 NEWAPI_KEY 的 auto 通道
  会在开跑前说明无 CC 字幕的视频要走大模型听音识别（付费，约几分钱/视频）；
  一个付费级都没装配时如实说明「无 CC 字幕的视频会失败、不产生费用」；
  ``--channel cc`` 只保证 CC 字幕「获取」免费——配了 NEWAPI_KEY 时大模型校对
  照常装配、拿到字幕后仍会产生付费调用，零费用须用 ``--free-only``；
  汇总里每个视频明写「付费=是（…）」；
- LLM 纠错缺 NEWAPI_KEY 时自动跳过，不中断转写；产物与汇总如实标记
  「纠错稿=原稿」（降级必报，不悄悄交付未经大模型校对的稿子）；
- ``--free-only`` 是硬零费用档：强制只走 CC，且不装配大模型听音识别 /
  硅基流动识别 / 纠错；
- ``--check`` 输出最前面打印仓根 ``.env`` 的完整绝对路径与存在状态（新用户
  配网关的第一步就是找到并编辑这个文件；不存在时给出三终端复制模板命令；
  只报路径，不读取、不打印文件里的任何值）；随后对用户自己的网关发一个免费
  GET 探连通性（不可达时亮红灯并打出实际使用的地址；NEWAPI_BASE 未配置时
  明确提示默认本机网关），输出一律用人话名，不给用户看内部通道名；
- 运行期零件缺三方依赖（httpx 等）时按 exit 3 给中文人话提示，不裸 traceback；
- GPU 烧钱档（AutoDL 等）本仓明令禁用，链路里没有该档。

凭证解析顺序：``--cookie-file`` > 仓根 ``.data/bili_cookies.json`` 凭证池轮询取号
> 环境变量 ``BILI_COOKIE`` / ``BILIBILI_COOKIE``；全无则以匿名方式调用并在
stdout 打印风控警告（B 站匿名拉字幕/搜索容易被 -352/-412 挡）。

产物（``--out``，默认 ``./out/transcripts``）：每个视频三件套
``{BV}_raw.txt`` / ``{BV}_corrected.txt`` / ``{BV}.segments.json``（句级时间轴）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Sequence

from ._deps import (
    load_acquire_farm_cookie,
    load_adapter_class,
    load_b23_matcher,
    load_config_getter,
    load_credential_farm,
    load_download_factory,
    load_env_loader,
    load_keyword_search,
    load_video_id_parser,
)
# 运行期零件的模块级 import 全包一层：缺三方依赖（httpx 等）时入口不再裸
# traceback 炸掉，按 bili-transcript 说明书承诺走 ImportError -> exit 3 中文
# 人话提示（缺什么由 _require_runtime_parts 在开跑时补报出来）。
try:
    from .parts.gemini_asr import DEFAULT_BASE_URL as ASR_DEFAULT_BASE_URL
    from .parts.gemini_asr import GeminiASR
    from .parts.llm_client import DEFAULT_BASE_URL as LLM_DEFAULT_BASE_URL
    from .parts.llm_client import DEFAULT_MODEL as LLM_DEFAULT_MODEL
    from .parts.llm_client import LLMClient, LLMError
    from .parts.siliconflow_asr import ASRError, SiliconflowASR
    from .pipeline import (
        CHANNEL_AUTO,
        CHANNEL_CC,
        CHANNEL_SILICONFLOW,
        transcribe_batch,
    )
except ImportError as exc:  # noqa: BLE001 - 缺依赖不在这里抛，留到运行时给人话
    _PART_IMPORT_ERROR: ImportError | None = exc
else:
    _PART_IMPORT_ERROR = None

logger = logging.getLogger("bili_transcript")

# 仓根：src/bili_tools/transcript/cli.py -> parents[3]
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUT_DIR = Path("out") / "transcripts"
DEFAULT_MAX_RESULTS = 10
DEFAULT_CONCURRENCY = 12
DEFAULT_COOKIE_FILE = REPO_ROOT / ".data" / "bili_cookies.json"
FARM_STATE_FILE = REPO_ROOT / ".data" / "farm_state.json"
# 仓根 .env：与凭证池同源（同一 REPO_ROOT，包定位、不依赖运行目录）。
# 本 CLI 实际读配置用的就是这份文件；--check 只打印它的路径与存在性。
DEFAULT_ENV_FILE = REPO_ROOT / ".env"

# 走的路径属于付费通道（Gemini / 硅基）时的标记集合
PAID_PATHS = frozenset(
    {"gemini", "gemini_empty", "siliconflow", "siliconflow_degraded"}
)

# 免费 B 站登录态校验端点（返回 isLogin，不产生任何付费调用）
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

_ENV_CACHE: dict[str, str] | None = None


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _configure_console_encoding() -> None:
    """在 Windows 命令行中保持中文 UTF-8 输出。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _print(msg: str) -> None:
    """带时间戳的进度打印（stdout，供 skill 调用方直接展示）。"""
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _env_dict() -> dict[str, str]:
    """读取仓根 .env（只解析、不外泄内容），进程内缓存。"""
    global _ENV_CACHE
    if _ENV_CACHE is None:
        load_dotenv = load_env_loader()
        _ENV_CACHE = load_dotenv(DEFAULT_ENV_FILE)
    return _ENV_CACHE


def _env(key: str, default: str = "") -> str:
    """取配置：os.environ 优先，其次仓根 .env，最后 default。"""
    get_config = load_config_getter()
    return get_config(key, _env_dict(), default)


def _load_env_into_environ() -> None:
    """把仓根 .env 的键注入 os.environ（不覆盖已有值）。

    ``SiliconflowASR()`` 与 ``GeminiASR()`` 等组件只读 os.environ，不经本注入
    时「只写在 .env 里」的 SILICONFLOW_API_KEY / NEWAPI_KEY / GEMINI_ASR_MODEL
    会被静默忽略，链路会悄悄少掉一级。``setdefault`` 幂等，装配前调用一次即可。
    """
    for key, value in _env_dict().items():
        os.environ.setdefault(key, value)


def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )


def _require_runtime_parts() -> None:
    """开跑前确认运行期零件已装配。

    缺三方依赖（httpx 等）时抛模块级捕获到的 ``ImportError``，由 ``main``
    转成 exit 3 的中文人话提示——不让用户看到裸 traceback。
    """
    if _PART_IMPORT_ERROR is not None:
        raise _PART_IMPORT_ERROR


# ---------------------------------------------------------------------------
# 参数解析与模式路由
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """创建命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="python -m bili_tools.transcript",
        description=(
            "B站逐字稿统一入口：单视频 / 批量清单 / 关键词搜索后批量转写，"
            "产物为 raw/corrected 文本 + 句级时间轴 JSON"
        ),
    )
    parser.add_argument("video", nargs="?", help="单视频 BV 号或完整视频 URL（b23 短链不支持）")
    parser.add_argument("--batch", metavar="FILE", help="批量清单文件，每行一个 BV 号或 URL")
    parser.add_argument("--keyword", metavar="WORD", help="关键词，经 B 站搜索后批量转写")
    parser.add_argument(
        "--max-results", type=int, default=DEFAULT_MAX_RESULTS,
        help=f"关键词模式最多转写几个视频（默认 {DEFAULT_MAX_RESULTS}）",
    )
    parser.add_argument(
        "--out", default=str(DEFAULT_OUT_DIR),
        help=f"产物输出目录（默认 {DEFAULT_OUT_DIR}）",
    )
    parser.add_argument(
        "--cookie-file", default=None,
        help="显式指定凭证池 JSON 文件（默认用仓根 .data/bili_cookies.json）",
    )
    parser.add_argument(
        "--channel", choices=[CHANNEL_AUTO, CHANNEL_CC, CHANNEL_SILICONFLOW],
        default=CHANNEL_AUTO,
        help="转写通道：auto=CC 字幕→大模型听音识别→硅基流动 逐级尝试（默认）；"
             "cc=只走 CC 字幕；siliconflow=直接走硅基流动识别",
    )
    parser.add_argument(
        "--concurrency", type=int, default=DEFAULT_CONCURRENCY,
        help=f"批量并发数（默认 {DEFAULT_CONCURRENCY}）",
    )
    parser.add_argument(
        "--free-only", action="store_true",
        help="零费用档：强制只走 CC 字幕，不装配大模型听音识别/硅基流动/大模型校对",
    )
    parser.add_argument(
        "--check", action="store_true",
        help="自检：.env 配置文件定位（完整路径+存在状态）、凭证池号数/在线有效性、"
             "大模型网关连通性、各转写级可用性（只调免费接口，不产生费用）",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="DEBUG 级日志")
    return parser


def select_mode(args: argparse.Namespace) -> str:
    """判定运行模式：check / single / batch / keyword。

    位置参数、``--batch``、``--keyword`` 三者必须且只能给一个；否则抛 ValueError。
    """
    if args.check:
        return "check"
    chosen = [
        name
        for name, flag in (
            ("single", args.video),
            ("batch", args.batch),
            ("keyword", args.keyword),
        )
        if flag
    ]
    if len(chosen) != 1:
        raise ValueError(
            "请且仅指定一种目标：位置参数 <视频> / --batch <清单文件> / --keyword <词>"
            f"（当前：{chosen or '未指定'}）"
        )
    return chosen[0]


def _channel_of(args: argparse.Namespace) -> str:
    """把参数映射为 pipeline 通道名，并做免费档校验。"""
    if args.free_only:
        if args.channel not in (CHANNEL_AUTO, CHANNEL_CC):
            raise ValueError(
                f"--free-only 与 --channel {args.channel} 冲突（免费档只走 CC 字幕）"
            )
        return CHANNEL_CC
    return args.channel


# ---------------------------------------------------------------------------
# 输入解析（视频号 / 批量清单 / 关键词搜索）
# ---------------------------------------------------------------------------


def parse_video_inputs(raw_inputs: Sequence[str]) -> tuple[list[str], list[str]]:
    """把原始输入行解析为 BV 号列表，返回 ``(视频号列表, 被拒条目说明)``。

    跳过空行与 ``#`` 注释行；b23 短链明确拒绝并给出提示；重复 BV 号去重保序。
    """
    is_b23_link = load_b23_matcher()
    parse_video_id = load_video_id_parser()
    videos: list[str] = []
    rejected: list[str] = []
    seen: set[str] = set()
    for raw in raw_inputs:
        item = (raw or "").strip()
        if not item or item.startswith("#"):
            continue
        if is_b23_link(item):
            rejected.append(f"{item}（b23 短链不支持，请点开短链后复制完整 URL 或 BV 号）")
            continue
        vid = parse_video_id(item)
        if not vid:
            rejected.append(f"{item}（无法识别为 BV 号/视频 URL）")
            continue
        if vid in seen:
            continue
        seen.add(vid)
        videos.append(vid)
    return videos, rejected


def read_batch_file(path: str | Path) -> list[str]:
    """读取批量清单文件（UTF-8，每行一个 BV 号/URL，``#`` 行忽略）。"""
    file_path = Path(path)
    if not file_path.is_file():
        raise ValueError(f"批量清单文件不存在：{file_path}")
    return file_path.read_text(encoding="utf-8").splitlines()


async def search_videos_for_keyword(
    keyword: str, *, max_results: int, cookie: str
) -> list[str]:
    """关键词搜索，返回 BV 号列表（跨任务模块惰性 import）。"""
    keyword_search = load_keyword_search()
    result = await keyword_search(keyword, max_results=max_results, cookie=cookie)
    video_ids: list[str] = []
    for video in result.videos:
        vid = video.get("video_id") if isinstance(video, dict) else None
        if vid:
            video_ids.append(str(vid))
    return video_ids


async def collect_video_ids(
    args: argparse.Namespace, cookie: str
) -> tuple[list[str], list[str]]:
    """按模式收集目标视频号，返回 ``(视频号列表, 被拒条目说明)``。"""
    mode = select_mode(args)
    if mode == "single":
        return parse_video_inputs([args.video])
    if mode == "batch":
        return parse_video_inputs(read_batch_file(args.batch))
    if args.max_results < 1:
        raise ValueError(f"--max-results 必须 >= 1（当前 {args.max_results}）")
    _print(f"关键词搜索：{args.keyword}（最多取 {args.max_results} 条）")
    try:
        found = await search_videos_for_keyword(
            args.keyword, max_results=args.max_results, cookie=cookie
        )
    except Exception as exc:  # noqa: BLE001 - 搜索层异常转成人话参数错误
        raise ValueError(
            f"关键词搜索失败（{type(exc).__name__}: {exc}）；"
            "若是 B 站风控（-352），请稍后重试或先补号"
        ) from exc
    if not found:
        return [], [f"{args.keyword}（关键词搜索无结果）"]
    return parse_video_inputs(found)


# ---------------------------------------------------------------------------
# 凭证解析
# ---------------------------------------------------------------------------


def resolve_cookie(cookie_file: str | Path | None = None) -> tuple[str, str]:
    """解析 B 站凭证，返回 ``(cookie, 来源)``。

    顺序：``--cookie-file`` 指定的池文件 > 仓根 ``.data/bili_cookies.json``
    凭证池轮询取号 > 环境变量 ``BILI_COOKIE`` / ``BILIBILI_COOKIE``。
    全无时返回 ``("", "none")``，由调用方按匿名处理（打印风控警告）。
    """
    if cookie_file and not Path(cookie_file).is_file():
        logger.warning("--cookie-file 指定的池文件不存在，回退默认池/环境变量: %s", cookie_file)

    farm_cookie = ""
    try:
        acquire_farm_cookie = load_acquire_farm_cookie()
        farm_cookie = acquire_farm_cookie(credentials_file=cookie_file)
    except Exception as exc:  # noqa: BLE001 - 池不可用不阻断，回退环境变量
        logger.warning("凭证池取号异常，回退环境变量 cookie: %s", exc)
    if farm_cookie:
        return farm_cookie.strip(), ("farm(cookie-file)" if cookie_file else "farm")

    env_cookie = os.environ.get("BILI_COOKIE") or os.environ.get("BILIBILI_COOKIE", "")
    if env_cookie.strip():
        return env_cookie.strip(), "env"
    return "", "none"


# ---------------------------------------------------------------------------
# 转写组件装配
# ---------------------------------------------------------------------------


def _build_download_fn(adapter: Any) -> Any:
    """装配音频下载器（硅基 ASR 路径用）。装配失败返回 None。"""
    try:
        create_download_fn = load_download_factory()
        return create_download_fn(adapter)
    except Exception as exc:  # noqa: BLE001
        logger.warning("音频下载器装配失败（识别路径将不可用）: %s", exc)
        return None


def _build_asr_client() -> Any:
    """装配硅基 ASR 客户端（兜底级，走额度）。缺 key 返回 None。"""
    try:
        return SiliconflowASR()
    except ASRError as exc:
        logger.warning("硅基流动识别未配置（缺 SILICONFLOW_API_KEY）: %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("硅基流动识别装配异常: %s", exc)
    return None


def _build_gemini_client() -> Any:
    """装配 Gemini 转写客户端（付费级）。缺 NEWAPI_KEY 返回 None。"""
    try:
        api_key = _env("NEWAPI_KEY")
        if not api_key:
            logger.warning(
                "大模型听音识别未装配：缺 NEWAPI_KEY（跳过该级；无 CC 字幕的视频"
                "将降级硅基流动识别，无句级时间轴）"
            )
            return None
        client = GeminiASR(api_key=api_key, base_url=_env("NEWAPI_BASE"))
        logger.info(
            "大模型听音识别客户端已装配（付费级，失败自动降级硅基流动识别）"
        )
        return client
    except Exception as exc:  # noqa: BLE001
        logger.warning("大模型听音识别客户端装配异常（跳过该级）: %s", exc)
        return None


def _build_llm_callable() -> Any:
    """装配 LLM 纠错 callable。缺 NEWAPI_KEY 返回 None（转写照旧，不中断）。"""
    api_key = _env("NEWAPI_KEY")
    if not api_key:
        logger.warning("大模型校对未配置：缺 NEWAPI_KEY（纠错稿=原稿，不中断转写）")
        return None
    try:
        # 不传 timeout：LLMClient 构造时读环境变量 LLM_TIMEOUT 作默认超时
        # （.env 里的值已在 build_components 里经 _load_env_into_environ 注入
        # os.environ），未配置回退 60.0 秒。
        client = LLMClient(
            api_key=api_key,
            base_url=_env("NEWAPI_BASE") or LLM_DEFAULT_BASE_URL,
            model=_env("LLM_MODEL") or LLM_DEFAULT_MODEL,
        )
        return client.chat_completion
    except LLMError as exc:
        logger.warning("大模型校对客户端创建失败: %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("大模型校对装配异常: %s", exc)
    return None


async def build_components(cookie: str, *, free_only: bool) -> dict[str, Any]:
    """装配一次转写所需的全部运行时组件。

    ``free_only=True`` 时只装 adapter（走 CC 通道），不碰任何付费出口：
    Gemini / 硅基 / LLM 纠错一律不装配。
    """
    # 先做 .env -> os.environ 引导：SiliconflowASR()/GeminiASR() 直读
    # os.environ，不注入会让「只在 .env 里配的 key」静默失效（--check 还报可用）。
    _load_env_into_environ()

    adapter_class = load_adapter_class()
    components: dict[str, Any] = {
        "adapter": adapter_class(cookie=cookie),
        "download_audio_fn": None,
        "asr_client": None,
        "gemini_client": None,
        "llm_callable": None,
        "audio_output_dir": Path(tempfile.mkdtemp(prefix="bili_transcript_")),
    }
    if free_only:
        logger.info("--free-only：仅装配 CC 通道，付费出口全部跳过")
        return components

    components["download_audio_fn"] = _build_download_fn(components["adapter"])
    components["asr_client"] = _build_asr_client()
    components["gemini_client"] = _build_gemini_client()
    components["llm_callable"] = _build_llm_callable()
    return components


async def _close_components(components: dict[str, Any]) -> None:
    """释放组件资源（适配器 / Gemini / 硅基 ASR），失败不抛。

    注意：LLM 纠错存的是 ``LLMClient.chat_completion`` 绑定方法，client 实例
    不归本脚本持有、无 aclose 可调，故这里不遍历 llm 相关键。
    """
    adapter = components.get("adapter")
    if adapter is not None:
        try:
            close = getattr(adapter, "close", None)
            if close is not None:
                await close()
        except Exception as exc:  # noqa: BLE001
            logger.debug("适配器关闭异常: %s", exc)
    for key in ("gemini_client", "asr_client"):
        client = components.get(key)
        if client is None:
            continue
        aclose = getattr(client, "aclose", None)
        if aclose is None:
            continue
        try:
            await aclose()
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s 关闭异常: %s", key, exc)


# ---------------------------------------------------------------------------
# 转写主流程与产物落盘
# ---------------------------------------------------------------------------


async def transcribe_videos(
    video_ids: Sequence[str], cookie: str, args: argparse.Namespace
) -> list[dict[str, Any]]:
    """批量转写，返回每条视频的结果 dict（TranscriptOutput.to_dict()）。"""
    channel = _channel_of(args)
    components = await build_components(cookie, free_only=args.free_only)
    try:
        outputs = await transcribe_batch(
            video_ids=list(video_ids),
            adapter=components["adapter"],
            cookie=cookie,
            concurrency=max(1, args.concurrency),
            download_audio_fn=components["download_audio_fn"],
            asr_client=components["asr_client"],
            llm_callable=components["llm_callable"],
            gemini_client=components["gemini_client"],
            audio_output_dir=components["audio_output_dir"],
            channel=channel,
        )
        return [output.to_dict() for output in outputs]
    finally:
        await _close_components(components)
        shutil.rmtree(components["audio_output_dir"], ignore_errors=True)


def write_artifacts(
    out_dir: str | Path, results: Sequence[dict[str, Any]]
) -> dict[str, list[Path]]:
    """把转写结果落盘为每视频三件套，返回 ``{BV: [路径, ...]}``。

    三件套：``{BV}_raw.txt`` / ``{BV}_corrected.txt`` / ``{BV}.segments.json``。
    时间轴 JSON 除句级时间轴外，额外带降级与成本字段（correction_skipped /
    corrected_equals_raw / degraded / degraded_reason / paid），供调用方与用户
    识别「纠错稿=原稿」这类降级，不必靠比对文本内容。
    """
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    written: dict[str, list[Path]] = {}
    for result in results:
        vid = str(result.get("video_id") or "unknown")
        raw_text = result.get("raw_text") or ""
        corrected_text = result.get("corrected_text") or raw_text

        paths: list[Path] = []
        raw_path = target / f"{vid}_raw.txt"
        raw_path.write_text(raw_text, encoding="utf-8")
        paths.append(raw_path)

        corrected_path = target / f"{vid}_corrected.txt"
        corrected_path.write_text(corrected_text, encoding="utf-8")
        paths.append(corrected_path)

        segments_doc = {
            "video_id": vid,
            "status": result.get("status", ""),
            "path": result.get("path", ""),
            "source": result.get("source", ""),
            "has_timeline": bool(result.get("has_timeline", False)),
            "timeline_source": result.get("timeline_source", "none"),
            "segments": result.get("segments") or [],
            # 降级 / 成本标记（加法字段，供降级必报）
            "correction_skipped": bool(result.get("correction_skipped", False)),
            "corrected_equals_raw": corrected_text == raw_text,
            "degraded": bool(result.get("degraded", False)),
            "degraded_reason": result.get("degraded_reason", ""),
            "paid": _paid_marks(result),
        }
        segments_path = target / f"{vid}.segments.json"
        segments_path.write_text(
            json.dumps(segments_doc, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        paths.append(segments_path)

        written[vid] = paths
    return written


# 内部转写路径 -> 上屏人话标签（产物 JSON 里的 path/source/status 取值一律不动，
# 这里只影响 stdout/stderr/日志里给人看的字符串）
_PATH_LABELS = {
    "cc": "CC 字幕",
    "cc_subtitle": "CC 字幕",
    "gemini": "大模型听音识别",
    "gemini_empty": "大模型听音识别",
    "siliconflow": "硅基流动识别",
    "siliconflow_asr": "硅基流动识别",
    "siliconflow_degraded": "硅基流动识别",
    "failed": "失败",
}


def _channel_label(result: dict[str, Any]) -> str:
    """把结果里的内部通道名换成人话标签（仅上屏用）。"""
    raw = str(result.get("path") or result.get("source") or "")
    label = _PATH_LABELS.get(raw)
    if label is None:
        if raw:
            logger.debug("人话标签表里没有这个转写路径（上屏按未知处理）: %s", raw)
        return "未知"
    return label


def _paid_marks(result: dict[str, Any]) -> list[str]:
    """该视频走了哪些付费出口（含大模型校对）。

    写进产物 JSON（``paid`` 字段）的值保持内部口径不动，供文档与调用方按
    字段值识别；上屏文案走 ``_paid_flag``。
    """
    marks: list[str] = []
    if str(result.get("path", "")) in PAID_PATHS:
        marks.append(f"转写通道={result.get('path')}")
    if result.get("corrected_text") and not result.get("correction_skipped", True):
        marks.append("LLM纠错")
    return marks


def _display_mark(mark: str) -> str:
    """付费标记的人话化：``转写通道=<内部名>`` 换成级别名，LLM纠错 -> 大模型校对。"""
    if mark.startswith("转写通道="):
        return _PATH_LABELS.get(mark.split("=", 1)[1], "未知")
    if mark == "LLM纠错":
        return "大模型校对"
    return mark


def _paid_flag(result: dict[str, Any]) -> str:
    """标注该视频是否走了付费通道（上屏人话；产物 JSON 走 ``_paid_marks``）。"""
    marks = [_display_mark(mark) for mark in _paid_marks(result)]
    return "、".join(marks) if marks else "否"


def _degradation_notes(
    result: dict[str, Any], *, free_only: bool
) -> list[str]:
    """该视频的降级说明（降级必报；免费档的校对跳过属预期，不逐条报）。"""
    notes: list[str] = []
    degraded_reason = str(result.get("degraded_reason") or "")
    if result.get("degraded") and degraded_reason:
        notes.append(f"降级：{degraded_reason}")
    if (
        not free_only
        and result.get("correction_skipped")
        and str(result.get("status")) == "completed"
        and (result.get("raw_text") or "").strip()
    ):
        notes.append("降级：大模型校对未跑（纠错稿=原稿，这一步没有大模型参与）")
    return notes


def _print_summary(
    results: Sequence[dict[str, Any]],
    written: dict[str, list[Path]],
    *,
    free_only: bool = False,
) -> int:
    """stdout 汇总：每视频状态 / 所用通道（人话名）/ 是否付费 / 降级说明 / 产物路径。"""
    total = len(results)
    ok = sum(1 for r in results if str(r.get("status")) == "completed")
    _print(f"=== 完成：{ok}/{total} 成功 ===")
    for index, result in enumerate(results, start=1):
        vid = str(result.get("video_id") or "unknown")
        status = result.get("status", "")
        paid = _paid_flag(result)
        _print(
            f"[{index}/{total}] {vid}｜状态={status}｜通道={_channel_label(result)}"
            f"｜付费={'是（' + paid + '）' if paid != '否' else '否'}"
        )
        if result.get("error"):
            _print(f"    错误：{result.get('error')}")
        for note in _degradation_notes(result, free_only=free_only):
            _print(f"    {note}")
        if str(status) == "completed":
            for path in written.get(vid, []):
                _print(f"    产物：{path}")
        else:
            # 失败条目只有空文件，不把三条空路径当产物报给用户
            _print("    产物：无（本条没产出稿件，不列空文件路径）")
    if free_only:
        _print("说明：--free-only 只走 CC 字幕、不跑大模型校对，纠错稿=原稿属预期。")
    return 0 if ok == total else 1


# ---------------------------------------------------------------------------
# --check 自检
# ---------------------------------------------------------------------------


def _load_farm(cookie_file: str | Path | None) -> tuple[Path, Any]:
    """加载凭证池，返回 ``(池文件路径, CredentialFarm)``。只读，不写状态。"""
    credential_farm = load_credential_farm()
    path = Path(cookie_file) if cookie_file else DEFAULT_COOKIE_FILE
    farm = credential_farm.from_file(path, state_file=FARM_STATE_FILE)
    return path, farm


async def _probe_cookie(cookie: str, *, timeout: float = 10.0) -> dict[str, Any]:
    """免费校验单条 cookie 的登录态（B 站 nav 接口，不产生付费调用）。"""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                NAV_URL, headers={"User-Agent": USER_AGENT, "Cookie": cookie}
            )
            payload = response.json()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
    data = payload.get("data") or {}
    if not data.get("isLogin"):
        return {
            "ok": False,
            "reason": f"未登录（code={payload.get('code')}，cookie 可能已失效）",
        }
    return {"ok": True, "uname": data.get("uname", "")}


# 网关连通性探测：一个免费 GET（OpenAI 兼容网关的 /models 不产生计费），
# 超时压短，只回答「地址通不通、key 认不认」两个问题。
GATEWAY_PROBE_PATH = "/models"
GATEWAY_PROBE_TIMEOUT = 5.0


def check_levels() -> dict[str, dict[str, Any]]:
    """报告各转写级的配置可用性（不发起任何网络/付费调用）。

    ``label`` 是上屏给用户看的人话名（内部通道名不上屏）；``available`` 只
    反映「key 配没配」，网关连通性由 ``check_credentials`` 的探测结果覆盖。
    """
    newapi_key = bool(_env("NEWAPI_KEY"))
    siliconflow_key = bool(_env("SILICONFLOW_API_KEY"))
    return {
        "cc": {
            "label": "CC 字幕",
            "available": True,
            "paid": False,
            "detail": "CC 字幕（免费，需要有效 cookie 抗风控）",
        },
        "gemini": {
            "label": "大模型听音识别",
            "available": newapi_key,
            "paid": True,
            "detail": "NEWAPI_KEY " + ("已配置" if newapi_key else "缺失，该级将跳过"),
        },
        "siliconflow": {
            "label": "硅基流动识别",
            "available": siliconflow_key,
            "paid": True,
            "detail": "SILICONFLOW_API_KEY "
            + ("已配置" if siliconflow_key else "缺失，兜底级不可用"),
        },
        "llm_correction": {
            "label": "大模型校对",
            "available": newapi_key,
            "paid": True,
            "detail": "NEWAPI_KEY " + ("已配置" if newapi_key else "缺失，纠错稿=原稿"),
        },
    }


async def _probe_gateway(
    base_url: str, api_key: str, *, timeout: float = GATEWAY_PROBE_TIMEOUT
) -> dict[str, Any]:
    """探测用户自己的大模型网关是否可达（免费 GET ``<base>/models``）。

    拿到 HTTP 响应即算可达：401/403 记「网关可达但 key 被拒绝」，5xx 记
    「网关可达但服务异常」；连接错误/超时如实记不可达。key 只进请求头，
    不落日志、不进输出。
    """
    import httpx

    url = f"{base_url.rstrip('/')}{GATEWAY_PROBE_PATH}"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                url, headers={"Authorization": f"Bearer {api_key}"}
            )
    except Exception as exc:  # noqa: BLE001 - 探测失败如实汇报，不外抛
        return {
            "reachable": False,
            "status": None,
            "reason": f"连接失败（{type(exc).__name__}: {exc}）",
        }
    status = response.status_code
    if status == 200:
        return {"reachable": True, "status": status, "reason": "HTTP 200"}
    if status in (401, 403):
        return {
            "reachable": True,
            "status": status,
            "reason": f"HTTP {status}（网关可达，但 key 被拒绝，请核对 NEWAPI_KEY）",
        }
    if status >= 500:
        return {
            "reachable": True,
            "status": status,
            "reason": f"HTTP {status}（网关可达但服务异常）",
        }
    return {
        "reachable": True,
        "status": status,
        "reason": f"HTTP {status}（网关可达，但探测未返回成功，请核对 NEWAPI_BASE 路径）",
    }


async def _check_gateway() -> dict[str, Any]:
    """大模型网关的当前落点与连通性探测（未配置 NEWAPI_KEY 时不发任何请求）。

    返回值含 reachable / status / reason：可达性由 ``_gateway_level_state``
    按 HTTP 成功状态（2xx）判定该级绿还是红，key 被拒与服务异常不算可用。
    """
    api_key = _env("NEWAPI_KEY")
    configured_base = _env("NEWAPI_BASE")
    gateway: dict[str, Any] = {
        "configured": bool(api_key),
        "base_configured": bool(configured_base),
        # NEWAPI_BASE 未配置时，大模型听音识别实际落到默认本机网关
        "base": configured_base or ASR_DEFAULT_BASE_URL,
        "reachable": False,
        "status": None,
        "reason": "未探测（缺 NEWAPI_KEY）",
    }
    if not api_key:
        return gateway
    gateway.update(await _probe_gateway(gateway["base"], api_key))
    return gateway


def _print_gateway_report(gateway: dict[str, Any]) -> None:
    """打印网关落点与探测结论（不可达时给出实际地址，方便用户改 .env）。"""
    if not gateway["configured"]:
        _print("大模型网关连通性：未探测（缺 NEWAPI_KEY，用不到网关）")
        return
    source = (
        "NEWAPI_BASE 已配置"
        if gateway["base_configured"]
        else "NEWAPI_BASE 未配置，用的是默认值"
    )
    status = gateway.get("status")
    if not gateway["reachable"]:
        verdict = "不可达"
    elif isinstance(status, int) and 200 <= status < 300:
        verdict = "可达"
    else:
        verdict = "可达但应答异常（该级不算可用）"
    _print(
        f"大模型网关连通性（免费 GET {GATEWAY_PROBE_PATH}，"
        f"超时 {GATEWAY_PROBE_TIMEOUT:.0f}s）："
    )
    _print(f"  - 探测地址：{gateway['base']}（{source}）")
    _print(f"  - 探测结果：{verdict}（{gateway['reason']}）")
    if not gateway["base_configured"]:
        _print(
            f"提示：NEWAPI_BASE 未配置，当前用默认本机网关 {ASR_DEFAULT_BASE_URL}"
            "——公网用户请在 .env 配 NEWAPI_BASE 填自己的网关地址（详见 SETUP.md；"
            "大模型听音识别按这个地址走）。"
        )


def _gateway_level_state(name: str, gateway: dict[str, Any]) -> tuple[str, str]:
    """把网关探测结果并成该级的人话状态（只有 2xx 成功应答才给绿灯）。

    「可达」只说明链路通了：401/403 是 key 被网关拒绝、5xx 是网关服务异常、
    其余非 2xx 是应答异常——一律红灯，并带上实际使用的地址与探测原因。
    """
    if not gateway["configured"]:
        return "不可用", "缺 NEWAPI_KEY，该级跳过"
    if name == "llm_correction" and not gateway["base_configured"]:
        return (
            "不可用",
            f"NEWAPI_BASE 未配置：校对请求会打到 {LLM_DEFAULT_BASE_URL}"
            "（不是你自己的网关）——请在 .env 配 NEWAPI_BASE 填自己的网关地址"
            "（详见 SETUP.md）",
        )
    if not gateway["reachable"]:
        return (
            "不可用",
            f"网关不可达：当前使用的地址是 {gateway['base']}"
            f"（{gateway['reason']}）——请核对 .env 里的 NEWAPI_BASE（详见 SETUP.md）",
        )
    status = gateway.get("status")
    if not (isinstance(status, int) and 200 <= status < 300):
        return (
            "不可用",
            f"网关应答异常：当前使用的地址是 {gateway['base']}"
            f"（{gateway['reason']}）——请按上面的原因核对 .env"
            "（NEWAPI_KEY / NEWAPI_BASE，详见 SETUP.md）",
        )
    return "可用", f"网关应答正常：{gateway['base']}（{gateway['reason']}）"


def _print_env_location() -> None:
    """打印仓根 .env 的完整绝对路径与存在状态（只报路径，绝不读取/打印内容）。

    新用户「只配网关」时最先卡住的就是「.env 到底在哪」：路径与凭证池同用
    REPO_ROOT（包定位，不依赖运行目录），缺 key 与已配 key 两种情况都打印；
    文件不存在时顺手给出三终端的复制模板命令。
    """
    env_file = DEFAULT_ENV_FILE
    exists = env_file.is_file()
    _print(f"配置文件 .env：{env_file}（{'存在' if exists else '不存在'}）")
    if exists:
        _print(
            "提示：用编辑器打开这个文件，填 NEWAPI_KEY / NEWAPI_BASE"
            "（逐项说明见 SETUP.md；工具只看路径与文件在不在，"
            "不读取、不打印里面填的值）"
        )
        return
    _print(
        "提示：.env 还没创建，先复制模板"
        "（在仓库根目录——就是上面这个路径所在的文件夹——执行）："
    )
    _print("  - Git Bash / macOS / Linux：cp .env.example .env")
    _print("  - Windows PowerShell：Copy-Item .env.example .env")
    _print("  - Windows CMD：copy .env.example .env")
    _print(
        "提示：复制后用编辑器打开 .env，填 NEWAPI_KEY / NEWAPI_BASE"
        "（逐项说明见 SETUP.md）"
    )


async def check_credentials(args: argparse.Namespace) -> int:
    """--check 自检：.env 定位 + 凭证池号数/有效性 + 网关连通性 + 各转写级可用性。

    只调免费接口——B 站 nav（验号）与大模型网关一个 GET（探地址），不发任何
    付费转写调用。输出最前面先打印仓根 ``.env`` 的完整绝对路径与存在状态
    （新用户配网关的第一步就是找到并编辑这个文件；只报路径，不读取文件内容）。
    探测目标永远是「用户自己的网关」：只有 2xx 成功应答才算可用；不可达、
    key 被拒（401/403）、服务异常（5xx）一律红灯，并把实际使用的地址打出来
    供用户定位。
    """
    cookie_path, farm = _load_farm(args.cookie_file)
    _print("=== B站逐字稿自检 ===")
    _print_env_location()
    _print(f"凭证池文件：{cookie_path}（{'存在' if cookie_path.is_file() else '不存在'}）")

    status = farm.status()
    _print(f"凭证池号数：{status['count']}（可用 {status['available']}）")

    online = 0
    probed = 0
    for item in status["credentials"]:
        cred = farm.get(item["credential_id"])
        if cred is None or cred.kind != "cookie" or not cred.value:
            _print(f"  - {item['name']}｜池内状态={item['status']}｜在线校验=跳过（非 cookie 型）")
            continue
        probed += 1
        probe = await _probe_cookie(cred.value)
        if probe["ok"]:
            online += 1
            _print(f"  - {item['name']}｜池内状态={item['status']}｜在线校验=通过（{probe['uname']}）")
        else:
            _print(f"  - {item['name']}｜池内状态={item['status']}｜在线校验=失败（{probe['reason']}）")

    gateway = await _check_gateway()
    _print_gateway_report(gateway)

    _print("转写级可用性：")
    for name, level in check_levels().items():
        tag = "付费" if level["paid"] else "免费"
        state = "可用" if level["available"] else "不可用"
        detail = level["detail"]
        if name == "cc":
            # CC 通道本身免费，但 B 站字幕轨对匿名会话基本不返回，
            # 真实可用性取决于池内是否有在线凭证
            state = "可用" if online > 0 else "受限（无在线凭证，大概率拿不到字幕轨）"
            detail = f"CC 字幕；当前池在线凭证 {online}/{probed}"
        elif name in ("gemini", "llm_correction"):
            state, detail = _gateway_level_state(name, gateway)
        _print(f"  - {level['label']}（{tag}）：{state}｜{detail}")

    if status["count"] == 0:
        _print("提示：池内无凭证，转写将以匿名方式调用，B 站风控会大概率拦截。")
    elif online == 0:
        _print("提示：池内凭证在线校验全部失败，请让用户重新扫码补号（cookie 失效）。")
    else:
        _print(f"提示：{online}/{status['count']} 个凭证在线可用。")
    _print(
        "说明：链路封顶 CC 字幕 / 大模型听音识别 / 硅基流动识别；"
        "GPU 烧钱档（AutoDL 等）本仓禁用，未装配。"
    )
    return 0


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def _paid_levels_ready() -> tuple[bool, bool]:
    """付费级是否已装配：``(大模型听音识别, 硅基流动识别)``。

    判据与 ``_build_gemini_client`` / ``_build_asr_client`` / ``check_levels``
    一致（只看对应 key 配没配），用于避免给未装配的级打「会花钱」的误导提示。
    """
    return bool(_env("NEWAPI_KEY")), bool(_env("SILICONFLOW_API_KEY"))


def _print_cost_notice(
    channel: str, *, gemini_ready: bool, siliconflow_ready: bool
) -> None:
    """开跑前的成本提示：只报真装配了的付费级，未装配的如实说会失败。

    口径注意：CC 字幕的「获取」免费，不等于 ``--channel cc`` 整条链免费——
    配了 NEWAPI_KEY 时大模型校对同样已装配（两级共用这把 key），CC 成功路径
    拿到字幕后仍会产生付费调用。唯一保证零费用的是 ``--free-only``
    （校对与识别一律不装配）。
    """
    if channel == CHANNEL_CC:
        if gemini_ready:
            _print(
                "成本提示：--channel cc 的 CC 字幕获取免费；但已配置 NEWAPI_KEY，"
                "拿到字幕后仍会走大模型校对（付费调用）。要零费用请加 --free-only"
                "（免费档连校对也不装配，纠错稿=原稿）。"
            )
        else:
            _print(
                "提示：--channel cc 只走 CC 字幕（免费），且未配置 NEWAPI_KEY——"
                "大模型校对没装配（纠错稿=原稿）；拿不到字幕的视频会如实失败，"
                "不会产生费用。"
            )
        return
    if channel == CHANNEL_SILICONFLOW:
        if siliconflow_ready:
            _print(
                "成本提示：--channel siliconflow 直接走硅基流动识别"
                "（走额度，不跑 CC 字幕/大模型听音识别）"
            )
        else:
            _print(
                "提示：--channel siliconflow，但未配置 SILICONFLOW_API_KEY"
                "——硅基流动识别没装配，转写会如实失败（不会产生费用）。"
            )
        return
    if gemini_ready:
        _print(
            "成本提示：auto 通道下无 CC 字幕的视频会走大模型听音识别"
            "（付费，约几分钱/视频）；要零费用请加 --free-only"
        )
        return
    if siliconflow_ready:
        _print(
            "提示：未配置 NEWAPI_KEY，大模型听音识别没装配；无 CC 字幕的视频会"
            "改走硅基流动识别（走额度，不免费）；要零费用请加 --free-only"
        )
        return
    _print(
        "提示：大模型听音识别与硅基流动识别都没装配（缺 NEWAPI_KEY 与"
        "SILICONFLOW_API_KEY）——无 CC 字幕的视频会如实失败，不会产生费用；"
        "要转写请先按 SETUP.md 配好网关或硅基 key。"
    )


async def _run_async(args: argparse.Namespace) -> int:
    """按模式执行：check 自检或转写主流程。"""
    _require_runtime_parts()  # 缺三方依赖：这里抛 ImportError，由 main 转 exit 3
    mode = select_mode(args)
    if mode == "check":
        return await check_credentials(args)

    channel = _channel_of(args)  # 提前校验通道 / 免费档组合，参数错尽早失败

    cookie, source = resolve_cookie(args.cookie_file)
    if cookie:
        _print(f"凭证来源：{source}")
    else:
        _print("警告：未取到任何 B 站 cookie，将以匿名方式调用（易触发 -352/-412 风控）")

    video_ids, rejected = await collect_video_ids(args, cookie)
    for item in rejected:
        _print(f"跳过：{item}")
    if not video_ids:
        _print("没有可转写的视频（全部输入被跳过或搜索无结果）。")
        return 1

    _print(f"待转写 {len(video_ids)} 条：{'、'.join(video_ids)}")
    if args.free_only:
        _print("模式：--free-only（只走 CC 字幕，零费用）")
    else:
        gemini_ready, siliconflow_ready = _paid_levels_ready()
        _print_cost_notice(
            channel, gemini_ready=gemini_ready, siliconflow_ready=siliconflow_ready
        )
    results = await transcribe_videos(video_ids, cookie, args)
    written = write_artifacts(args.out, results)
    _print(f"产物目录：{Path(args.out).resolve()}")
    return _print_summary(results, written, free_only=args.free_only)


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口。

    退出码：0 全部成功 / 1 有视频失败（含全部输入被跳过）/ 2 参数错误 /
    3 环境缺依赖（如仓内模块导入失败、pip 依赖没装）/ 130 用户中断。
    """
    _configure_console_encoding()
    try:
        # 缺三方依赖（如 httpx）时先给 exit 3 人话提示：参数表本身也要用到
        # 运行期零件里的通道常量，不能等 build_parser 撞 NameError 裸崩。
        _require_runtime_parts()
        args = build_parser().parse_args(argv)
        _configure_logging(args.verbose)
        return asyncio.run(_run_async(args))
    except ValueError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return 2
    except ImportError as exc:
        print(f"环境缺依赖：{exc}", file=sys.stderr)
        print(
            "提示：请先在项目根目录完成安装（pip install -e .），"
            "或安装缺失的包后重试。",
            file=sys.stderr,
        )
        return 3
    except KeyboardInterrupt:
        return 130
