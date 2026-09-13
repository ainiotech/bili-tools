"""B 站扫码登录（自实现 HTTP 轮询，aiohttp）。

背景（必须保留的事故教训）：B 站现网扫码成功响应不再把 SESSDATA 等 cookie
放在 ``data.url`` 的 query 参数里，而是只走 Set-Cookie 响应头；老实现按
query 解析会得到「半截 cookie」。因此本模块：

- 成功（``code == 0``）时优先收割 **Set-Cookie 响应头**，``data.url`` query
  解析仅作兜底；
- ``data.refresh_token`` 即 ac_time_value（换证凭证）；
- **拿不到 SESSDATA 一律视为失败、拒绝落盘**（宁可报错也不写半残 cookie）；
- cookie 串交给调用方写回本地凭证池，本模块不落盘任何凭证内容。

交互流程（面向用户说人话）：生成二维码（终端直接打印可扫的字符码，同时
落盘 PNG 图片）→ 用户用手机 B 站 App 扫码 →
每 3 秒轮询一次扫码状态。单个二维码约 3 分钟有效，超时自动重发新码，
最多 3 张（``login_with_qrcode``）。

Windows 真机教训：换码时不许重写同一路径 PNG——用户常开着看图器看上一张
码，文件被占用，同路径重写会抛 OSError 崩掉整个登录。因此每张码落盘
独立文件名 ``qrcode_<号名>_<第几张>.png``；PNG 写不进也只是降级图片通道
（如实提示改扫屏幕字符码），登录轮询绝不因此中断。
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

import aiohttp

try:  # qrcode 仅在渲染二维码 PNG 时需要
    import qrcode
except ModuleNotFoundError:  # pragma: no cover - 取决于部署环境
    qrcode = None  # type: ignore[assignment]

from ..bili_api import fetch_spi_buvid

logger = logging.getLogger(__name__)

_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://passport.bilibili.com/login",
}

_POLL_INTERVAL_SECONDS = 3
_MAX_RETRIES = 3

# 扫码成功响应头里关心的 cookie 名（其余 sid 等一并保留无害，但只取这几个）
_WANTED_COOKIES = ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "buvid3")


class QrCodeLoginTimeoutError(Exception):
    """所有二维码尝试均超时/过期（调用方据此升级失败计数）。"""


class QrLoginIncompleteCookieError(Exception):
    """扫码确认成功但响应里没有 SESSDATA——拒绝落盘半残 cookie。"""


@dataclass(frozen=True, slots=True)
class QrLoginHandle:
    """扫码登录句柄：qrcode_key（轮询凭证）+ 二维码内容（登录页 url）。"""

    qrcode_key: str
    login_url: str


def _make_session() -> aiohttp.ClientSession:
    """创建扫码会话（测试用 monkeypatch 替换为假会话）。"""
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=15), headers=_HEADERS
    )


def _render_qr_png(content: str) -> bytes:
    """把二维码内容渲染成 PNG 图片字节。"""
    if qrcode is None:
        raise RuntimeError(
            "当前环境未安装 qrcode 库，无法渲染二维码（pip install qrcode Pillow）"
        )
    img = qrcode.make(content)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# 终端字符码的空白边距（quiet zone）：四周各 4 个模块，与 PNG 默认一致；
# 一个模块横向占 2 个字符宽（▀/▄/█ 字形接近正方形），纵向两行模块压成一行文字。
_QR_TERMINAL_QUIET_ZONE = 4

# 半块渲染的 ANSI 颜色：白底（47）+ 黑字（30），每行独立上色并在行尾复位，
# 深色/浅色终端主题下都是「白底黑码」，不依赖终端配色即可扫。
_ANSI_WHITE_ON = "\x1b[0m\x1b[47;30m"
_ANSI_RESET = "\x1b[0m"


def render_qr_terminal(content: str) -> str:
    """把二维码内容渲染成终端可扫的字符画（半块字符 + ANSI 黑白）。

    返回多行字符串：每行文字行首带 ANSI 白底黑字前缀、行尾复位，行间用
    ``\\n`` 分隔。
    两个像素行压成一个字符行（▀=上半黑、▄=下半黑、█=全黑、空格=全白），
    四周留 ``_QR_TERMINAL_QUIET_ZONE`` 模块宽度的白边。

    二维码内容只是登录页 URL（不含任何 cookie/凭证），可放心打印。
    """
    if qrcode is None:
        raise RuntimeError(
            "当前环境未安装 qrcode 库，无法渲染终端字符二维码（pip install qrcode）"
        )
    qr = qrcode.QRCode(border=0)
    qr.add_data(content)
    qr.make(fit=True)
    matrix = qr.get_matrix()  # matrix[行][列]，True=黑模块
    size = len(matrix)
    zone = _QR_TERMINAL_QUIET_ZONE
    total = size + zone * 2  # 加白边后的模块边长

    lines: list[str] = []
    for row in range(0, total, 2):  # 每次吃掉两行模块，产出一行文字
        cells: list[str] = []
        for col in range(total):
            top = _module_black(matrix, size, zone, row, col)
            bottom = _module_black(matrix, size, zone, row + 1, col)
            if top and bottom:
                glyph = "█"
            elif top:
                glyph = "▀"
            elif bottom:
                glyph = "▄"
            else:
                glyph = " "
            cells.append(glyph * 2)  # 一模块占 2 字符宽
        lines.append(_ANSI_WHITE_ON + "".join(cells) + _ANSI_RESET)
    return "\n".join(lines)


def _module_black(
    matrix: list[list[bool]], size: int, zone: int, row: int, col: int
) -> bool:
    """取加白边坐标系下 (row, col) 模块是否黑色；白边与越界都算白色。"""
    r = row - zone
    c = col - zone
    if r < 0 or r >= size or c < 0 or c >= size:
        return False
    return bool(matrix[r][c])


def _set_cookie_headers(headers: Any) -> list[str]:
    """取响应里的 Set-Cookie 头列表（aiohttp CIMultiDict 支持 getall）。"""
    if hasattr(headers, "getall"):
        return list(headers.getall("Set-Cookie", []))
    return [headers.get("Set-Cookie", "") or ""]


def _harvest_set_cookie(set_cookie_parts: Iterable[str]) -> dict[str, str]:
    """从 Set-Cookie 头里收割目标 cookie（同名取最后一个）。"""
    jar: dict[str, str] = {}
    for sc in set_cookie_parts:
        first = sc.split(";", 1)[0]
        if "=" not in first:
            continue
        key, value = first.split("=", 1)
        key = key.strip()
        if key in _WANTED_COOKIES:
            jar[key] = value.strip()
    return jar


def _build_cookie_parts(jar: dict[str, str], ac_time_value: str) -> str:
    """按消费方约定顺序拼装 cookie 字符串。

    顺序固定：``SESSDATA=...; bili_jct=...; buvid3=...; DedeUserID=...; ac_time_value=...``。
    """
    parts: dict[str, str] = {}
    for key in ("SESSDATA", "bili_jct", "buvid3", "DedeUserID"):
        if jar.get(key):
            parts[key] = jar[key]
    if ac_time_value:
        parts["ac_time_value"] = ac_time_value
    return "; ".join(f"{key}={value}" for key, value in parts.items())


async def start_qr_login(
    account_name: str,
    output_dir: Path | str,
    attempt: int = 1,
) -> tuple[QrLoginHandle, Path | None]:
    """申请一个二维码，渲染成 PNG 存盘，返回轮询句柄 + 图片路径。

    图片文件名带张序 ``qrcode_<号名>_<attempt>.png``：每张码独立文件，
    从根上避开换码时重写同路径撞 Windows 看图器文件锁。
    PNG 写不进（文件被占用等 OSError）**不抛错**：只降级图片通道，
    返回图片路径 None，终端字符码通道与登录轮询不受影响。
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    async with _make_session() as session:
        async with session.get(_GENERATE_URL) as resp:
            resp.raise_for_status()
            payload = await resp.json()
    if payload.get("code") != 0:
        raise RuntimeError(
            f"申请二维码失败: code={payload.get('code')} {payload.get('message')}"
        )
    data = payload["data"]
    handle = QrLoginHandle(qrcode_key=data["qrcode_key"], login_url=data["url"])
    img_path = output_dir / f"qrcode_{account_name}_{attempt}.png"
    try:
        img_path.write_bytes(_render_qr_png(handle.login_url))
    except OSError as exc:
        # 典型场景：Windows 下看图器开着上一张码占用文件。图片通道降级即可，
        # 二维码内容仍在句柄里（终端字符码照常能打），登录流程不许崩。
        logger.warning(
            "二维码 PNG 保存失败，图片通道降级（请改扫终端字符码）: account=%s path=%s err=%s",
            account_name,
            img_path,
            exc,
        )
        return handle, None
    logger.info("二维码已生成: account=%s path=%s", account_name, img_path)
    return handle, img_path


async def finish_qr_login(
    qr: QrLoginHandle,
    account_name: str,
    timeout: int = 180,
) -> str:
    """等待一个已生成的二维码被扫码，返回新 cookie 串（含 ac_time_value）。

    每 3 秒轮询一次，直到扫码成功、二维码过期或超时；成功时优先从
    Set-Cookie 响应头收割登录态（url query 兜底），拿不到 SESSDATA 抛
    ``QrLoginIncompleteCookieError`` 拒绝落盘。
    """
    return await _wait_for_scan(qr, account_name, timeout=timeout)


async def _poll_once(
    session: aiohttp.ClientSession,
    qrcode_key: str,
) -> tuple[dict[str, Any], list[str]]:
    """轮询一次扫码状态，返回 (data 子对象, Set-Cookie 头列表)。"""
    async with session.get(_POLL_URL, params={"qrcode_key": qrcode_key}) as resp:
        resp.raise_for_status()
        payload = await resp.json()
        set_cookie_parts = _set_cookie_headers(resp.headers)
    return (payload.get("data") or {}), set_cookie_parts


async def _wait_for_scan(
    qr: QrLoginHandle,
    account_name: str,
    timeout: int | None,
) -> str:
    """轮询扫码状态直到成功或超时（核心循环）。

    ``timeout`` 为 None 或 0 表示无限等待（直到二维码在服务端过期）。
    """
    start = time.monotonic()
    async with _make_session() as session:
        while True:
            data, set_cookie_parts = await _poll_once(session, qr.qrcode_key)
            code = data.get("code")

            if code == 0:
                ac_time_value = data.get("refresh_token") or ""
                jar = _harvest_set_cookie(set_cookie_parts)
                # 兜底：老格式在 data.url 的 query 里也带一份 cookie
                query = urllib.parse.urlparse(data.get("url") or "").query
                for key, value in urllib.parse.parse_qsl(query):
                    if key in _WANTED_COOKIES:
                        jar.setdefault(key, value)
                if not jar.get("SESSDATA"):
                    raise QrLoginIncompleteCookieError(
                        f"扫码确认成功但响应无 SESSDATA: account={account_name}"
                        "（Set-Cookie 与 url query 均未携带），拒绝落盘"
                    )
                if not jar.get("buvid3"):
                    # buvid3 不在登录响应里，单独领一次（失败不阻断，非登录态关键项）
                    try:
                        jar["buvid3"], _buvid4 = await fetch_spi_buvid(session)
                    except Exception as exc:  # noqa: BLE001 - 防御
                        logger.warning("获取 buvid3 失败（不阻断）: %s", exc)
                cookie = _build_cookie_parts(jar, ac_time_value)
                logger.info("扫码登录成功: account=%s", account_name)
                return cookie

            if code == 86038:
                raise TimeoutError(f"二维码已过期: account={account_name}")

            # 86101 未扫码 / 86090 已扫码未确认 → 继续等待
            elapsed = time.monotonic() - start
            if timeout and elapsed >= timeout:
                raise TimeoutError(
                    f"扫码等待超时: account={account_name} after {timeout}s"
                )

            logger.debug(
                "等待扫码: account=%s elapsed=%.0fs", account_name, elapsed
            )
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)


async def login_with_qrcode(
    account_name: str,
    output_dir: Path | str,
    timeout: int = 180,
    on_qr_ready: Callable[[Path | None, int, int, str], None] | None = None,
) -> str:
    """完整扫码登录：生成二维码 → 等扫码，超时重新生成，最多 ``_MAX_RETRIES`` 次。

    二维码图片落盘到 ``output_dir/qrcode_{account_name}_{第几张}.png``
    （每张码独立文件，绝不重写同路径——防 Windows 看图器占用旧文件撞锁崩溃）。
    ``on_qr_ready(图片路径或 None, 第几张, 共几张, 二维码内容)`` 在每张新码
    生成后回调（CLI 据此打印终端字符码并提示扫码；内容只是登录页 URL，不含
    凭证；图片路径为 None 表示 PNG 保存失败，只降级图片通道，轮询照常）。
    全部尝试超时后抛 ``QrCodeLoginTimeoutError``。
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    last_error: Exception | None = None
    for attempt in range(1, _MAX_RETRIES + 1):
        qr, img_path = await start_qr_login(account_name, output_dir, attempt)
        if on_qr_ready is not None:
            on_qr_ready(img_path, attempt, _MAX_RETRIES, qr.login_url)
        try:
            return await _wait_for_scan(qr, account_name, timeout)
        except TimeoutError as exc:
            last_error = exc
            logger.warning(
                "扫码超时，重新生成二维码: account=%s (attempt %d/%d)",
                account_name,
                attempt,
                _MAX_RETRIES,
            )

    raise QrCodeLoginTimeoutError(
        f"扫码登录失败: account={account_name} after {_MAX_RETRIES} attempts"
    ) from last_error
