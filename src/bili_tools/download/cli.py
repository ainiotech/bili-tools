"""下载命令行入口。

用法::

    python -m bili_tools.download BV1xx411c7mD -o downloads                # 默认下整视频
    python -m bili_tools.download https://www.bilibili.com/video/BVxx -o downloads
    python -m bili_tools.download BV1xx411c7mD --audio-only -o downloads   # 只抽音频（转写用）

凭证：环境变量 ``BILI_COOKIE`` 优先，其次本地凭证池轮转（``--credentials-file``
可指定池文件）。命令与日志不出现 cookie 明文。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Optional, Sequence

from .bilibili_download import download_to_dir
from .downloader import VIDEO_QUALITIES, AudioDownloadResult, VideoDownloadResult

logger = logging.getLogger(__name__)

# 用户可见日志统一格式：时间戳 + 级别 + 消息
# （search / download / credit_farm / transcript 四个 CLI 用同一个串）
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"


def _configure_console_encoding() -> None:
    """Windows 命令行下保持中文 UTF-8 输出。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    """创建命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="python -m bili_tools.download",
        description="下载 B 站视频：默认下整视频，加 --audio-only 只抽音频流",
    )
    parser.add_argument("video", nargs="?", help="BV 号或视频 URL（必填）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--audio-only",
        action="store_true",
        help="只下载音频流（转写链用，体积小；不加则下整视频）",
    )
    mode.add_argument(
        "--full-video",
        action="store_true",
        help="下载整视频（默认行为，显式指定更清楚）",
    )
    parser.add_argument(
        "--quality",
        type=int,
        choices=VIDEO_QUALITIES,
        default=None,
        help=(
            "整视频清晰度上限（360/480/720/1080）；指定后下载带声音的 mp4，画面优先 H.264。"
            "不指定时沿用旧行为：360p、只有画面没有声音（供截帧用）"
        ),
    )
    parser.add_argument(
        "--audio-format",
        default="m4a",
        help="音频目标格式（默认 m4a；与原始流一致时跳过转码）",
    )
    parser.add_argument(
        "--output",
        "-o",
        default=".",
        help="输出目录（默认当前目录）",
    )
    parser.add_argument(
        "--credentials-file",
        default="",
        help="本地凭证池文件路径（默认在当前目录 .data/ 下探测）",
    )
    parser.add_argument(
        "--no-cookie",
        action="store_true",
        help="不使用任何凭证（公开视频通常也能下，受限视频会失败）",
    )
    parser.add_argument(
        "--no-direct-link",
        action="store_true",
        help="跳过高清直链路径，直接用 yt-dlp 下载（排障用）",
    )
    parser.add_argument(
        "--ffmpeg-path",
        default="ffmpeg",
        help="ffmpeg 可执行文件路径（默认从 PATH 找；缺失时保留原始格式）",
    )
    return parser


def _acquire_cookie(credentials_file: str) -> str:
    """取一个可用凭证；取不到返回空串（不打印其内容）。"""
    from bili_tools.search.credentials import acquire_cookie

    return acquire_cookie(credentials_file=credentials_file or None)


def _report(result: AudioDownloadResult | VideoDownloadResult) -> int:
    """把结果打到终端；成功 0，失败 1。"""
    if result.success:
        print(f"下载完成: {result.local_path}")
        print(f"文件大小: {result.file_size_bytes} bytes")
        if result.duration is not None:
            print(f"时长: {result.duration:.1f} 秒")
        if isinstance(result, AudioDownloadResult) and result.note:
            print(f"[注意] {result.note}")
        return 0

    print(f"下载失败: {result.error}", file=sys.stderr)
    return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    """命令行入口。返回进程退出码。"""
    _configure_console_encoding()
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.video:
        parser.print_help()
        return 1

    cookie = "" if args.no_cookie else _acquire_cookie(args.credentials_file)
    if not args.no_cookie and not cookie:
        print(
            "[提示] 没取到登录凭证，本次按未登录状态下载；"
            "要扫码入池请用 python -m bili_tools.credit_farm --login-one <号名>",
            file=sys.stderr,
        )

    # 默认下整视频（bili-download 是用户直接用的独立 skill）；
    # 转写链取音频走 create_bilibili_download_fn 编程接口，或显式加 --audio-only
    audio_only = args.audio_only

    try:
        result = asyncio.run(
            download_to_dir(
                args.video,
                Path(args.output),
                audio_only=audio_only,
                audio_format=args.audio_format,
                cookie=cookie,
                use_direct_link=not args.no_direct_link,
                quality=None if audio_only else args.quality,
            )
        )
    except ImportError as exc:
        print(
            f"[失败] 下载组件缺失，无法运行: {exc}\n"
            "请先在项目根目录完成安装（pip install -e .）",
            file=sys.stderr,
        )
        return 3  # 与 transcript 一致的「环境缺依赖」退出码
    except Exception as exc:  # noqa: BLE001 - CLI 顶层兜底，报清楚不抛栈
        print(f"[失败] 下载未完成: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    return _report(result)


if __name__ == "__main__":
    raise SystemExit(main())
