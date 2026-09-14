"""本地凭证池命令行：--check 逐号在线校验；--login-one 扫码补号/新号入池。

用法：

    python -m bili_tools.credit_farm --check
    python -m bili_tools.credit_farm --login-one 我的小号

默认读写仓根 ``.data/`` 下的池文件与状态文件；``--login-one`` 出码走双通道：
在 stdout 直接打印终端可扫的字符二维码（CLI/TUI 对着屏幕扫），同时把 PNG
图片落盘到 ``.data/``（agent UI / 能看图的界面展示图片给用户扫）。
每张码的图片是独立文件（``qrcode_<号名>_<第几张>.png``，避免 Windows
看图器占用旧文件导致重写崩溃）；图片写不进时如实提示，只降级走字符码。
输出里永远不出现 cookie 内容。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Sequence

from .. import config
from ..bili_api import check_login
from .farm import CredentialFarm
from .qrcode_login import (
    QrCodeLoginTimeoutError,
    login_with_qrcode,
    render_qr_terminal,
)
from .store import upsert_cookie

# 用户可见日志统一格式：时间戳 + 级别 + 消息
# （search / download / credit_farm / transcript 四个 CLI 用同一个串）
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"


def _configure_console_encoding() -> None:
    """在 Windows 命令行中保持中文 UTF-8 输出。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _print(msg: str) -> None:
    """进度打印（stdout，供调用方直接展示）。"""
    print(msg, flush=True)


def build_parser() -> argparse.ArgumentParser:
    """创建命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="python -m bili_tools.credit_farm",
        description=(
            "本地登录凭证池：查看/校验自己扫码入池的 B 站账号"
            "（--check 逐号在线校验，--login-one 扫码补号或新号入池）"
        ),
    )
    parser.add_argument(
        "--file", default=None, metavar="FILE",
        help="凭证池 JSON 文件（默认仓根 .data/bili_cookies.json）",
    )
    parser.add_argument(
        "--state-file", default=None, metavar="FILE",
        help="凭证池状态文件（默认仓根 .data/farm_state.json）",
    )
    parser.add_argument(
        "--qr-output-dir", default=None, metavar="DIR",
        help="二维码 PNG 输出目录（默认仓根 .data）",
    )
    parser.add_argument(
        "--max-failures", type=int, default=3,
        help="连续失败自动禁用阈值（默认 3）",
    )
    parser.add_argument(
        "--timeout", type=int, default=180,
        help="单张二维码等待扫码的秒数（默认 180，即 3 分钟）",
    )
    parser.add_argument(
        "--check", action="store_true",
        help="逐号在线校验登录态（免费 B 站接口）",
    )
    parser.add_argument(
        "--login-one", metavar="号名",
        help=(
            "扫码补号/新号入池：打印终端可扫的字符二维码并保存 PNG 图等扫码"
            "（约 3 分钟时效，超时自动重发，最多 3 张）"
        ),
    )
    return parser


def _pool_path(args: argparse.Namespace) -> Path:
    return Path(args.file) if args.file else config.DEFAULT_COOKIE_FILE


def _state_path(args: argparse.Namespace) -> Path:
    return Path(args.state_file) if args.state_file else config.DEFAULT_FARM_STATE_FILE


async def _check(args: argparse.Namespace) -> int:
    """--check：逐号在线校验（免费 nav 接口），只读不写池状态。"""
    pool_path = _pool_path(args)
    farm = CredentialFarm.from_file(
        pool_path,
        state_file=_state_path(args),
        max_failures=args.max_failures,
    )
    _print("=== B站登录凭证自检 ===")
    _print(f"凭证池文件：{pool_path}（{'存在' if pool_path.is_file() else '不存在'}）")

    status = farm.status()
    _print(f"账号数：{status['count']}（可用 {status['available']}）")

    online = 0
    probed = 0
    for item in status["credentials"]:
        cred = farm.get(item["credential_id"])
        if cred is None or cred.kind != "cookie" or not cred.value:
            _print(
                f"  - {item['name']}｜池内状态={item['status']}｜"
                "在线校验=跳过（非 cookie 型）"
            )
            continue
        probed += 1
        probe = await check_login(cred.value)
        if probe.ok:
            online += 1
            _print(
                f"  - {item['name']}｜池内状态={item['status']}｜"
                f"在线校验=通过（{probe.uname}）"
            )
        else:
            _print(
                f"  - {item['name']}｜池内状态={item['status']}｜"
                f"在线校验=失败（{probe.reason}）"
            )

    if status["count"] == 0:
        _print(
            "提示：池里还没有账号。跑 python -m bili_tools.credit_farm "
            "--login-one <号名> 用自己的手机扫码，把自己的 B 站号加进来。"
        )
    elif online == 0:
        _print("提示：所有账号在线校验都失败，cookie 可能已过期，请重新扫码补号：")
        _print("      python -m bili_tools.credit_farm --login-one <号名>")
    else:
        _print(f"提示：{online}/{probed} 个账号在线可用。")
    return 0


async def _login_one(args: argparse.Namespace) -> int:
    """--login-one：扫码补号（已有账号）或新号入池（新增账号）。"""
    name = args.login_one.strip()
    if not name:
        _print("错误：号名不能为空。")
        return 2

    pool_path = _pool_path(args)
    qr_output_dir = (
        Path(args.qr_output_dir) if args.qr_output_dir else config.DEFAULT_DATA_DIR
    )
    farm = CredentialFarm.from_file(
        pool_path,
        state_file=_state_path(args),
        max_failures=args.max_failures,
    )
    role = "补号（更新已有账号）" if farm.get(name) is not None else "新号入池（新增账号）"
    _print(f"账号：{name}｜{role}")
    _print(f"凭证池文件：{pool_path}")
    _print(
        f"每张二维码都会打印终端可扫的字符码，并存图片到 "
        f"{qr_output_dir / f'qrcode_{name}_<第几张>.png'}"
        "（每张码一个独立文件，换码不覆盖旧图；用手机 B 站 App 扫码；"
        "有效期约 3 分钟，超时自动换新码，最多 3 张）"
    )

    def _on_qr_ready(path: Path | None, attempt: int, total: int, login_url: str) -> None:
        _print(f"[{attempt}/{total}] 二维码已生成（对着终端窗口或图片扫都行）：")
        try:
            art = render_qr_terminal(login_url)
        except Exception as exc:  # noqa: BLE001 - 字符码失败只降级走图片，不阻断扫码
            _print(f"终端字符二维码渲染失败（{type(exc).__name__}: {exc}），请扫图片。")
        else:
            _print("【终端字符码】用手机 B 站 App 对着屏幕扫，扫完在手机上点确认：")
            _print(art)
        if path is None:
            # 引擎侧 PNG 写不进（如 Windows 看图器占用文件）：如实报降级，
            # 图片通道没了就扫屏幕字符码，登录轮询照常进行。
            _print("图片码保存失败（图片文件可能被占用），请扫屏幕上的字符码。")
        else:
            _print(f"【图片码】已保存到：{path}（窗口太窄码变形时改扫这张图）")

    try:
        cookie = await login_with_qrcode(
            name, qr_output_dir, timeout=args.timeout, on_qr_ready=_on_qr_ready
        )
    except QrCodeLoginTimeoutError as exc:
        _print(f"扫码失败：{exc}（可重跑本命令再试）")
        return 1
    except Exception as exc:  # noqa: BLE001 - 失败如实报，不打印凭证
        _print(f"扫码失败：{type(exc).__name__}: {exc}")
        return 1

    try:
        outcome = upsert_cookie(pool_path, name, cookie)
    except ValueError as exc:
        _print(f"扫码成功但写回池文件失败：{exc}")
        return 1

    # 池内状态恢复可用（若该账号此前被冷却/禁用）
    reloaded = CredentialFarm.from_file(
        pool_path,
        state_file=_state_path(args),
        max_failures=args.max_failures,
    )
    if reloaded.get(name) is not None:
        reloaded.rearm(name)

    _print(
        "登录成功，凭证已写回池文件（"
        + ("新增条目" if outcome == "created" else "更新条目")
        + "）。"
    )
    _print("提示：跑 python -m bili_tools.credit_farm --check 可确认「在线校验=通过」。")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口。"""
    _configure_console_encoding()
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.check and not args.login_one:
        parser.print_help()
        return 0

    try:
        if args.check:
            return asyncio.run(_check(args))
        return asyncio.run(_login_one(args))
    except KeyboardInterrupt:
        _print("已取消。")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
