"""B站逐字稿统一入口（skill 后端）。

一个命令覆盖三种取稿场景，产物落盘为可直接阅读的逐字稿文件：

    单视频：  python -m bili_tools.transcript BV1xx411c7mD
    单视频：  python -m bili_tools.transcript https://www.bilibili.com/video/BV1xx411c7mD
    批量：    python -m bili_tools.transcript --batch list.txt     # 每行一个 BV 号/URL
    关键词：  python -m bili_tools.transcript --keyword "关键词" --max-results 5
    自检：    python -m bili_tools.transcript --check

转写链（默认 auto）：CC 字幕 → Gemini → 硅基 ASR 兜底。
- 成本闸门：auto 通道下无 CC 的视频会走 Gemini 转写（付费，约几分钱/视频），
  开跑前在 stdout 打成本提示，汇总里每个视频明写「付费=是（…）」；
- LLM 纠错缺 NEWAPI_KEY 时自动跳过，不中断转写；产物与汇总如实标记
  「纠错稿=原稿」（降级必报，不悄悄交付未经大模型校对的稿子）；
- ``--free-only`` 是硬零费用档：强制只走 CC，且不装配 Gemini / 硅基 / LLM 纠错；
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

logger = logging.getLogger("bili_transcript")

# 仓根：src/bili_tools/transcript/cli.py -> parents[3]
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUT_DIR = Path("out") / "transcripts"
DEFAULT_MAX_RESULTS = 10
DEFAULT_CONCURRENCY = 12
DEFAULT_COOKIE_FILE = REPO_ROOT / ".data" / "bili_cookies.json"
FARM_STATE_FILE = REPO_ROOT / ".data" / "farm_state.json"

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
        _ENV_CACHE = load_dotenv(REPO_ROOT / ".env")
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
        help="转写通道：auto=CC→Gemini→硅基 兜底链（默认）；cc=只走 CC 字幕；"
             "siliconflow=直接硅基 ASR",
    )
    parser.add_argument(
        "--concurrency", type=int, default=DEFAULT_CONCURRENCY,
        help=f"批量并发数（默认 {DEFAULT_CONCURRENCY}）",
    )
    parser.add_argument(
        "--free-only", action="store_true",
        help="零费用档：强制只走 CC 字幕，不装配 Gemini/硅基/LLM 纠错",
    )
    parser.add_argument(
        "--check", action="store_true",
        help="自检：报告凭证池号数与在线有效性、各转写级可用性（只调免费 B 站 API）",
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
        logger.warning("音频下载器装配失败（ASR 路径将不可用）: %s", exc)
        return None


def _build_asr_client() -> Any:
    """装配硅基 ASR 客户端（兜底级，走额度）。缺 key 返回 None。"""
    try:
        return SiliconflowASR()
    except ASRError as exc:
        logger.warning("硅基 ASR 未配置（缺 SILICONFLOW_API_KEY）: %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("硅基 ASR 装配异常: %s", exc)
    return None


def _build_gemini_client() -> Any:
    """装配 Gemini 转写客户端（付费级）。缺 NEWAPI_KEY 返回 None。"""
    try:
        api_key = _env("NEWAPI_KEY")
        if not api_key:
            logger.warning(
                "Gemini 转写未装配：缺 NEWAPI_KEY（跳过该级；无 CC 的视频将"
                "降级硅基 ASR，无句级时间轴）"
            )
            return None
        client = GeminiASR(api_key=api_key, base_url=_env("NEWAPI_BASE"))
        logger.info("Gemini 转写客户端已装配（付费级，失败自动降级硅基 ASR）")
        return client
    except Exception as exc:  # noqa: BLE001
        logger.warning("Gemini 转写客户端装配异常（跳过该级）: %s", exc)
        return None


def _build_llm_callable() -> Any:
    """装配 LLM 纠错 callable。缺 NEWAPI_KEY 返回 None（转写照旧，不中断）。"""
    api_key = _env("NEWAPI_KEY")
    if not api_key:
        logger.warning("LLM 纠错未配置：缺 NEWAPI_KEY（corrected=raw，不中断）")
        return None
    try:
        client = LLMClient(
            api_key=api_key,
            base_url=_env("NEWAPI_BASE") or LLM_DEFAULT_BASE_URL,
            model=_env("LLM_MODEL") or LLM_DEFAULT_MODEL,
        )
        return client.chat_completion
    except LLMError as exc:
        logger.warning("LLM 纠错客户端创建失败: %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("LLM 纠错装配异常: %s", exc)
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


def _paid_marks(result: dict[str, Any]) -> list[str]:
    """该视频走了哪些付费出口（含 LLM 纠错）。"""
    marks: list[str] = []
    if str(result.get("path", "")) in PAID_PATHS:
        marks.append(f"转写通道={result.get('path')}")
    if result.get("corrected_text") and not result.get("correction_skipped", True):
        marks.append("LLM纠错")
    return marks


def _paid_flag(result: dict[str, Any]) -> str:
    """标注该视频是否走了付费通道（含 LLM 纠错）。"""
    marks = _paid_marks(result)
    return "、".join(marks) if marks else "否"


def _degradation_notes(
    result: dict[str, Any], *, free_only: bool
) -> list[str]:
    """该视频的降级说明（降级必报；免费档的纠错跳过属预期，不逐条报）。"""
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
        notes.append("降级：LLM 纠错未跑（纠错稿=原稿，未做大模型校对）")
    return notes


def _print_summary(
    results: Sequence[dict[str, Any]],
    written: dict[str, list[Path]],
    *,
    free_only: bool = False,
) -> int:
    """stdout 汇总：每视频状态 / 所用通道 / 是否付费 / 降级说明 / 产物路径。"""
    total = len(results)
    ok = sum(1 for r in results if str(r.get("status")) == "completed")
    _print(f"=== 完成：{ok}/{total} 成功 ===")
    for index, result in enumerate(results, start=1):
        vid = str(result.get("video_id") or "unknown")
        status = result.get("status", "")
        channel = result.get("path", "") or result.get("source", "")
        paid = _paid_flag(result)
        _print(
            f"[{index}/{total}] {vid}｜状态={status}｜通道={channel}"
            f"｜付费={'是（' + paid + '）' if paid != '否' else '否'}"
        )
        if result.get("error"):
            _print(f"    错误：{result.get('error')}")
        for note in _degradation_notes(result, free_only=free_only):
            _print(f"    {note}")
        for path in written.get(vid, []):
            _print(f"    产物：{path}")
    if free_only:
        _print("说明：--free-only 只走 CC 字幕、不跑 LLM 纠错，纠错稿=原稿属预期。")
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


def check_levels() -> dict[str, dict[str, Any]]:
    """报告各转写级的配置可用性（不发起任何网络/付费调用）。"""
    return {
        "cc": {"available": True, "paid": False, "detail": "CC 字幕（免费，需要有效 cookie 抗风控）"},
        "gemini": {
            "available": bool(_env("NEWAPI_KEY")),
            "paid": True,
            "detail": "NEWAPI_KEY " + ("已配置" if _env("NEWAPI_KEY") else "缺失，该级将跳过"),
        },
        "siliconflow": {
            "available": bool(_env("SILICONFLOW_API_KEY")),
            "paid": True,
            "detail": "SILICONFLOW_API_KEY "
            + ("已配置" if _env("SILICONFLOW_API_KEY") else "缺失，兜底级不可用"),
        },
        "llm_correction": {
            "available": bool(_env("NEWAPI_KEY")),
            "paid": True,
            "detail": "LLM 纠错（NEWAPI_KEY）"
            + ("已配置" if _env("NEWAPI_KEY") else "缺失，纠错稿=原稿"),
        },
    }


async def check_credentials(args: argparse.Namespace) -> int:
    """--check 自检：凭证池号数/有效性 + 各转写级可用性。只调免费 B 站 API。"""
    cookie_path, farm = _load_farm(args.cookie_file)
    _print("=== B站逐字稿自检 ===")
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
        _print(f"  - {name}（{tag}）：{state}｜{detail}")

    if status["count"] == 0:
        _print("提示：池内无凭证，转写将以匿名方式调用，B 站风控会大概率拦截。")
    elif online == 0:
        _print("提示：池内凭证在线校验全部失败，请让用户重新扫码补号（cookie 失效）。")
    else:
        _print(f"提示：{online}/{status['count']} 个凭证在线可用。")
    _print("说明：链路封顶 CC / Gemini / 硅基 ASR；GPU 烧钱档（AutoDL 等）本仓禁用，未装配。")
    return 0


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def _print_cost_notice(channel: str) -> None:
    """开跑前的成本提示（付费档先说清楚，再花钱）。"""
    if channel == CHANNEL_SILICONFLOW:
        _print(
            "成本提示：--channel siliconflow 直接走硅基 ASR（走额度，不跑 CC/Gemini）"
        )
        return
    _print(
        "成本提示：auto 通道下无 CC 字幕的视频会走 Gemini 转写"
        "（付费，约几分钱/视频）；要零费用请加 --free-only"
    )


async def _run_async(args: argparse.Namespace) -> int:
    """按模式执行：check 自检或转写主流程。"""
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
        _print_cost_notice(channel)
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
    args = build_parser().parse_args(argv)
    _configure_logging(args.verbose)
    try:
        return asyncio.run(_run_async(args))
    except ValueError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return 2
    except ImportError as exc:
        print(f"环境缺依赖：{exc}", file=sys.stderr)
        print("提示：请在仓根执行 pip install -e . 装齐依赖后重试。", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        return 130
