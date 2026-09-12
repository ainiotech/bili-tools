"""B 站接口客户端（异步 aiohttp 直调，零第三方 B 站 SDK）。

本模块是引擎的 B 站访问层，自包含实现全部所需能力，只打 B 站免费接口：

- WBI 签名（搜索 / player / 空间等端点的防爬签名）；
- 反爬四件套：浏览器指纹 buvid3/buvid4、bili_ticket 通行证、b_nut 时间戳；
- ``BilibiliAdapter`` 异步客户端：登录态校验、视频信息与批量统计、CC 字幕、
  关键词搜索、UP 主粉丝数、音频流直链；
- 数据模型：``VideoMeta`` / ``TranscriptSegment`` / ``AuthorInfo`` /
  ``DownloadUrlInfo`` / ``VideoStat``。

取材：find_sparks_v2 ``toolkit/transcript/parts/bilibili_adapter``（可读移植，
类名与方法签名保持原样，行为对齐；本项目不引用外部仓代码）。差异：

- 未移植 curl_cffi 指纹伪装传输（``transport`` 参数保留，传 ``"aiohttp"``
  之外的取值会明确报错）与代理池轮换之外的扩展能力——代理参数（``proxy`` /
  ``proxy_provider`` / ``on_proxy_failed``）全部保留；评论 / 弹幕 / 专栏 /
  UP 主搜索等三步流之外的能力未移植；
- 日志只记录长度不记录凭证片段（buvid / ticket / b_nut 都属凭证材料）。

风控说明：±412 / ±403 / ±352 与软风控（v_voucher）都走指数退避重试，
可选换代理、换号（``credential_provider``）与重领指纹。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
import re
import time
import urllib.parse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping

import aiohttp

logger = logging.getLogger(__name__)

# 风控错误码（与参考实现经验一致；-352 为 2026-08 实机新增——
# 无指纹裸脚本被 -352 业务码拦截）
RISK_CONTROL_CODES = (-412, 412, -403, 403, -352, 352)

# WBI 签名失败触发密钥刷新的业务码：
# -352 风控拦截 / -403 密钥过期 / 412 风控
_WBI_RETRY_CODES = (-352, -403, 403, 412)

# API 端点
_SEARCH_API = "https://api.bilibili.com/x/web-interface/wbi/search/type"
_VIDEO_INFO_API = "https://api.bilibili.com/x/web-interface/view"
_PLAYER_API = "https://api.bilibili.com/x/player/wbi/v2"
# 非 WBI 的 player/v2：2026-08 起 WBI 端点对部分视频（尤其 AI 字幕）
# 返回空字幕轨，非签名端点仍正常，作为字幕获取的回退路径
_PLAYER_V2_API = "https://api.bilibili.com/x/player/v2"
_AUTHOR_INFO_API = "https://api.bilibili.com/x/space/wbi/acc/info"
_RELATION_STAT_API = "https://api.bilibili.com/x/relation/stat"
# 视频流直链（WBI 签名，fnval=16 即 DASH 格式）
_PLAYURL_API = "https://api.bilibili.com/x/player/wbi/playurl"
# 登录态校验（免费接口，不产生任何付费调用）
_NAV_API = "https://api.bilibili.com/x/web-interface/nav"


# ---------------------------------------------------------------------------
# 请求头（按场景生成完整浏览器请求头）
#
# 只挂 ``User-Agent: Mozilla/5.0`` 的裸请求在风控下日益脆弱，
# 这里按真实 Chrome 的请求头组合提供场景化预设。
# ---------------------------------------------------------------------------

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36"
)

_SEC_CH_UA = '"Chromium";v="132", "Not_A Brand";v="8"'


def _accept_encoding() -> str:
    """本环境能解码 br 才声明 br。

    历史教训：精简环境无 Brotli 库时，声明 br 会拿到解不了压缩的响应
    （aiohttp 报 ``Can not decode content-encoding: brotli``）。
    """
    try:
        import brotli  # noqa: F401

        return "gzip, deflate, br"
    except ModuleNotFoundError:
        try:
            import brotlicffi  # noqa: F401

            return "gzip, deflate, br"
        except ModuleNotFoundError:
            return "gzip, deflate"


def _base_headers() -> dict[str, str]:
    """所有场景共享的 Chrome 基线头。"""
    return {
        "User-Agent": CHROME_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": _accept_encoding(),
        "DNT": "1",
        "Connection": "keep-alive",
        "sec-ch-ua": _SEC_CH_UA,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
    }


def api_headers(referer: str = "https://www.bilibili.com/") -> dict[str, str]:
    """JSON API 调用请求头（Sec-Fetch 为跨站脚本读取形态）。"""
    headers = _base_headers()
    headers.update(
        {
            "Referer": referer,
            "Origin": "https://www.bilibili.com",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }
    )
    return headers


def search_headers() -> dict[str, str]:
    """搜索端点请求头（Referer 为搜索域）。"""
    return api_headers(referer="https://search.bilibili.com/")


def space_headers(mid: int | str) -> dict[str, str]:
    """UP 主空间端点请求头（Referer 为对应空间页）。"""
    return api_headers(referer=f"https://space.bilibili.com/{mid}/video")


def media_headers(referer: str = "https://www.bilibili.com/") -> dict[str, str]:
    """字幕 JSON / 音视频流等资源下载请求头。"""
    headers = _base_headers()
    headers["Accept"] = "*/*"
    headers.update(
        {
            "Referer": referer,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "no-cors",
            "Sec-Fetch-Site": "cross-site",
        }
    )
    return headers


# ---------------------------------------------------------------------------
# WBI 签名（自包含实现，参考 SocialSisterYi/bilibili-API-collect 的算法）
# ---------------------------------------------------------------------------

# WBI mixin key 重排表
MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]


@dataclass(frozen=True, slots=True)
class WbiKeys:
    """缓存的 WBI 签名密钥。"""

    img_key: str
    sub_key: str
    fetched_at: float = field(default_factory=time.time)

    def is_stale(self, ttl_seconds: float = 600.0) -> bool:
        """检查密钥是否过期。"""
        return time.time() - self.fetched_at > ttl_seconds


def _get_mixin_key(img_key: str, sub_key: str) -> str:
    """按重排表从 img_key + sub_key 生成 32 位 mixin key。"""
    raw_key = img_key + sub_key
    return "".join(raw_key[i] for i in MIXIN_KEY_ENC_TAB)[:32]


def wbi_sign_query(params: dict[str, Any], keys: WbiKeys) -> str:
    """对参数做 WBI 签名，返回带 wts / w_rid 的查询字符串。

    签名步骤：
    1. 合并用户参数与固定 dm_* 参数，加入 wts 时间戳；
    2. 按键名字母序排列，过滤 !'()* 字符后 URL 编码；
    3. 拼接 mixin_key 后取 MD5 得到 w_rid。
    """
    mixin_key = _get_mixin_key(keys.img_key, keys.sub_key)

    merged = dict(params)
    merged.update(
        {
            "wts": int(time.time()),
            "dm_img_str": "bm8gd2ViZ2",
            "dm_cover_img_str": "bm8gd2ViZ2wgZXh0ZW5zaW",
            "dm_img_list": "[]",
        }
    )

    chr_filter = re.compile(r"[!'()*]")
    query = "&".join(
        f"{urllib.parse.quote(str(k))}="
        f"{urllib.parse.quote(chr_filter.sub('', str(merged[k])))}"
        for k in sorted(merged)
    )
    w_rid = hashlib.md5(f"{query}{mixin_key}".encode()).hexdigest()
    return f"{query}&w_rid={w_rid}"


async def fetch_wbi_keys(session: aiohttp.ClientSession) -> WbiKeys:
    """从 /x/web-interface/nav 获取 WBI 密钥（匿名也可用，带 Cookie 更稳）。"""
    async with session.get(_NAV_API) as resp:
        resp.raise_for_status()
        data = await resp.json()
    img_url = data["data"]["wbi_img"]["img_url"]
    sub_url = data["data"]["wbi_img"]["sub_url"]
    img_key = img_url.rsplit("/", 1)[1].rsplit(".", 1)[0]
    sub_key = sub_url.rsplit("/", 1)[1].rsplit(".", 1)[0]
    logger.debug("WBI 密钥已获取: 长度 %d/%d", len(img_key), len(sub_key))
    return WbiKeys(img_key=img_key, sub_key=sub_key)


# ---------------------------------------------------------------------------
# 反爬四件套：浏览器指纹 / 通行证 / 访问时间戳
#
# 裸脚本请求（无 cookie、无指纹）容易被风控识别（-352 业务码、音频 412）。
# 本段只负责「领取」，不负责「带 Cookie 发请求」——组装由 adapter 完成，
# 所有领取失败都抛异常，由调用方决定降级策略。
# ---------------------------------------------------------------------------

# 指纹领取接口（匿名可用）：返回 data.b_3 / data.b_4
_SPI_API = "https://api.bilibili.com/x/frontend/finger/spi"

# bili_ticket 通行证接口（POST，参数签名见 _gen_ticket_params）
_TICKET_API = (
    "https://api.bilibili.com/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket"
)

# B 站首页（b_nut 领取：从响应头 Set-Cookie 提取）
_HOME_URL = "https://www.bilibili.com/"

# Set-Cookie 里 b_nut 的提取正则：兼容单个 Set-Cookie 头
# （"b_nut=123; Path=/; Expires=..."）与逗号合并的多个 Set-Cookie 头
_B_NUT_RE = re.compile(r"(?:^|[;,])\s*b_nut=([^;,]+)", re.IGNORECASE)

# 通行证 HMAC 密钥与有效期（3 天）
_TICKET_HMAC_KEY = "XgwSnGZ1p"
TICKET_TTL_SECONDS = 3 * 86400


def extract_buvid(cookie: str) -> tuple[str | None, str | None]:
    """从 Cookie 字符串中提取 buvid3 / buvid4，缺失返回 None。"""
    buvid3: str | None = None
    buvid4: str | None = None
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("buvid3="):
            buvid3 = part[len("buvid3="):]
        elif part.startswith("buvid4="):
            buvid4 = part[len("buvid4="):]
    return (buvid3 or None, buvid4 or None)


def extract_bili_jct(cookie: str) -> str | None:
    """从 Cookie 字符串中提取 bili_jct（CSRF Token），缺失返回 None。"""
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("bili_jct="):
            value = part[len("bili_jct="):].strip()
            if value:
                return value
    return None


def extract_b_nut(cookie: str) -> str | None:
    """从 Cookie 字符串中提取 b_nut（访问时间戳），缺失返回 None。"""
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("b_nut="):
            value = part[len("b_nut="):].strip()
            if value:
                return value
    return None


def _hmac_sha256_hex(key: str, message: str) -> str:
    """HMAC-SHA256 十六进制摘要。"""
    return hmac.new(
        key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _gen_ticket_params(csrf: str | None = None) -> dict[str, str]:
    """构造 GenWebTicket 的签名参数（key_id=ec02）。"""
    ts = str(int(time.time()))
    return {
        "key_id": "ec02",
        "hexsign": _hmac_sha256_hex(_TICKET_HMAC_KEY, f"ts{ts}"),
        "context[ts]": ts,
        "csrf": csrf or "",
    }


async def fetch_spi_buvid(session: Any) -> tuple[str, str]:
    """GET /x/frontend/finger/spi 领取 buvid3 / buvid4。

    返回 (buvid3, buvid4)。接口异常（HTTP / JSON 结构变化）直接抛异常。
    """
    async with session.get(_SPI_API) as resp:
        resp.raise_for_status()
        data: dict[str, Any] = await resp.json()
    spi = data.get("data") or {}
    b3 = spi.get("b_3") or ""
    b4 = spi.get("b_4") or ""
    if not b3 or not b4:
        raise ValueError("spi 响应缺少 b_3/b_4")
    logger.info("buvid3/buvid4 已领取: 长度 %d/%d", len(b3), len(b4))
    return b3, b4


async def gen_bili_ticket(session: Any, csrf: str | None = None) -> str:
    """POST GenWebTicket 领取 bili_ticket 通行证，返回 ticket 字符串。

    csrf 为可选 CSRF Token（即 cookie 中的 bili_jct）；未提供时按匿名领取。
    失败（HTTP 异常 / code != 0 / 缺 data.ticket）抛异常，由调用方降级。
    """
    async with session.post(
        _TICKET_API, params=_gen_ticket_params(csrf=csrf)
    ) as resp:
        resp.raise_for_status()
        data: dict[str, Any] = await resp.json()
    if data.get("code") != 0:
        raise RuntimeError(
            f"GenWebTicket 返回 code {data.get('code')}: {data.get('message')}"
        )
    ticket = (data.get("data") or {}).get("ticket") or ""
    if not ticket:
        raise ValueError("GenWebTicket 响应缺少 ticket")
    logger.info("bili_ticket 已领取: 长度 %d", len(ticket))
    return ticket


async def fetch_b_nut(session: Any) -> str:
    """GET B 站首页并从响应头 Set-Cookie 提取 b_nut，失败时回退本地时间戳。

    b_nut 是 B 站 -352 风控排查清单明列的「访问时间戳」Cookie。首页未下发
    （被风控拦截或网络异常）时不再抛异常，改用当前秒级 UNIX 时间戳兜底，
    b_nut 永远有值。
    """
    try:
        async with session.get(_HOME_URL) as resp:
            resp.raise_for_status()
            headers = resp.headers
            if hasattr(headers, "getall"):
                set_cookie_parts: list[str] = headers.getall("Set-Cookie", [])
            else:
                set_cookie_parts = [headers.get("Set-Cookie", "") or ""]
        for part in set_cookie_parts:
            match = _B_NUT_RE.search(part)
            if match:
                value = match.group(1).strip()
                if value:
                    logger.info("b_nut 已领取: 长度 %d", len(value))
                    return value
        logger.info("首页响应 Set-Cookie 缺少 b_nut，使用本地时间戳兜底")
    except Exception as exc:
        logger.info("获取 b_nut 异常（%s），使用本地时间戳兜底", exc)

    return str(int(time.time()))


# ---------------------------------------------------------------------------
# 统一数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VideoMeta:
    """视频元数据（搜索 / 详情共用）。

    边界标记字段（全带默认值，老数据不炸）：
        is_paid: 付费/会员/充电专属（搜索 is_pay/is_charge_video/badgepay，
                 详情 is_chargeable_season/is_upower_preview/ugc_season.is_pay_season）
        pages_count: 分P数，0=未知（仅 view 详情 pages 数组可知）
        has_ugc_season: 是否为合集（仅 view 详情 ugc_season 存在可知）
    """

    platform: str  # 目前只有 "bilibili"
    video_id: str
    title: str
    author_name: str
    author_id: str
    views: int = 0
    likes: int = 0
    comments: int = 0
    fans_count: int | None = None
    duration: float = 0.0  # 秒
    published_at: datetime | None = None
    tags: list[str] = field(default_factory=list)
    thumbnail_url: str = ""
    url: str = ""
    description: str = ""
    is_paid: bool = False
    pages_count: int = 0
    has_ugc_season: bool = False

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.published_at is not None:
            d["published_at"] = self.published_at.isoformat()
        return d


@dataclass(frozen=True, slots=True)
class TranscriptSegment:
    """逐字稿句级时间轴段。

    aid / cid / subtitle_url 为字幕来源可回溯字段（排查字幕绑错时用来
    反查本次字幕来自哪个 aid/cid、哪份字幕文件），纯加法带默认值。
    """

    start: float  # 秒，>= 0
    end: float  # 秒，> start
    text: str
    aid: str = ""
    cid: str = ""
    subtitle_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class AuthorInfo:
    """UP 主详细信息（含粉丝数）。"""

    platform: str
    author_id: str
    name: str
    fans: int = 0
    videos: int = 0
    sign: str = ""
    level: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class DownloadUrlInfo:
    """视频直链下载信息（供音频直链下载用）。

    人话：告诉下载器「从哪个地址拿音频、要带什么请求头」，
    直接按 headers 带 UA/Referer 请求 audio_url 即可落盘。
    """

    audio_url: str
    video_url: str | None  # 无视频流时为 None
    duration: int  # 秒
    headers: dict[str, str]  # 下载时必须带的请求头（UA/Referer），否则 B 站 403


@dataclass(frozen=True, slots=True)
class VideoStat:
    """单个视频的完整统计（批量补详情用）。

    人话：一个视频的「热度体检表」——UP 主投稿列表接口只给播放量，
    点赞/评论/投币/收藏/转发要靠这个能力补齐。字段对齐 view 详情接口的
    stat 子对象，全带默认值，某字段缺失/异常时回落 0，不炸。
    """

    bvid: str
    views: int = 0  # 播放
    likes: int = 0  # 点赞
    comments: int = 0  # 评论
    coins: int = 0  # 投币
    favorites: int = 0  # 收藏
    shares: int = 0  # 转发
    danmaku: int = 0  # 弹幕（附带）
    aid: int = 0  # 视频编号（附带）

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class LoginStatus:
    """一条凭证的登录态（nav 接口校验结果，不含凭证内容）。"""

    ok: bool
    uname: str = ""
    mid: int = 0
    reason: str = ""


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class BilibiliAdapterError(Exception):
    """适配器错误。

    code: 可选业务错误码（风控重试耗尽时携带原始风控码，供上层判断是否
    走 WBI 密钥刷新等恢复路径；网络错误等场景为 None）。
    """

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class _RiskControlError(Exception):
    """B 站风控拦截（±412 / ±403 / ±352 / 软风控 v_voucher）。"""

    def __init__(self, code: int | str) -> None:
        super().__init__(f"bilibili risk control: {code}")
        self.code = code
# ---------------------------------------------------------------------------
# B 站客户端
# ---------------------------------------------------------------------------

# 默认请求头（JSON API 场景）
_DEFAULT_HEADERS: dict[str, str] = api_headers()


class BilibiliAdapter:
    """B 站异步客户端（aiohttp 直调，零第三方 B 站 SDK 依赖）。

    反爬四件套：浏览器指纹（buvid3/buvid4）自动领取、bili_ticket 通行证、
    b_nut 访问时间戳、WBI 签名失败自动刷新密钥重试；风控 ±412/±403/±352
    指数退避重试（可选代理轮换与凭证轮换）。

    用法::

        async with BilibiliAdapter(cookie="SESSDATA=xxx") as adapter:
            videos = await adapter.search_videos("测试")
    """

    name = "bilibili"

    def __init__(
        self,
        cookie: str = "",
        timeout: float = 30.0,
        max_retries: int = 3,
        retry_delay: float = 1.0,
        request_delay: float = 0.3,
        proxy: str | None = None,
        proxy_provider: Callable[[], Awaitable[str | None]] | None = None,
        on_proxy_failed: Callable[[str], Awaitable[None]] | None = None,
        transport: str = "aiohttp",
        credential_provider: Callable[[], Awaitable[str | None]] | None = None,
        max_risk_retries: int | None = None,
        refresh_fingerprint_on_soft_risk: bool = False,
    ) -> None:
        if transport != "aiohttp":
            # 参考实现支持 transport="curl_cffi"（指纹伪装传输，可选依赖）；
            # 本项目未移植该传输，明确报错而不是静默退回默认行为。
            raise ValueError(
                f"transport 只支持 'aiohttp'（本项目未移植 curl_cffi 传输），收到: {transport!r}"
            )
        self.cookie = cookie
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.request_delay = request_delay
        # 静态代理：配置后所有请求恒走该代理（优先于动态代理）。
        # 动态代理（proxy_provider）：默认直连，命中风控后才取代理重试；
        # 代理仍失败时调 on_proxy_failed 作废并换下一个。
        # 三个参数全带默认值，不传时纯直连。
        self.proxy = proxy
        self.proxy_provider = proxy_provider
        self.on_proxy_failed = on_proxy_failed
        self.transport = transport
        # 凭证轮换与风控封顶：
        # credential_provider: 风控重试轮次取新凭证更新会话 Cookie
        # max_risk_retries: 风控类重试上限（None=沿用 max_retries）
        # refresh_fingerprint_on_soft_risk: 遇软风控重试时清空并重领指纹四件套
        self.credential_provider = credential_provider
        self.max_risk_retries = max_risk_retries
        self.refresh_fingerprint_on_soft_risk = refresh_fingerprint_on_soft_risk
        self._session: aiohttp.ClientSession | None = None
        self._wbi_keys: WbiKeys | None = None
        self._last_request_at: float = 0.0
        # 反爬四件套缓存（实例级，进程内共享同一 adapter 时只领一次）
        self._buvid3: str | None = None
        self._buvid4: str | None = None
        self._bili_ticket: str | None = None
        self._bili_ticket_expires: float = 0.0
        self._b_nut: str | None = None
        # 领取失败防抖：失败后 300s 内不再重复打领取接口
        self._buvid_failed_at: float = 0.0
        self._ticket_failed_at: float = 0.0
        self._b_nut_failed_at: float = 0.0

    # ------------------------------------------------------------------
    # session 管理
    # ------------------------------------------------------------------

    async def _get_session(self) -> aiohttp.ClientSession:
        """获取或创建 aiohttp 会话（默认头 + 用户 cookie）。"""
        if self._session is None or self._session.closed:
            headers = dict(_DEFAULT_HEADERS)
            if self.cookie:
                headers["Cookie"] = self.cookie
            self._session = aiohttp.ClientSession(
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=self.timeout),
            )
        return self._session

    async def close(self) -> None:
        """关闭会话。"""
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def __aenter__(self) -> "BilibiliAdapter":
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    # ------------------------------------------------------------------
    # 反爬四件套：指纹 / 通行证 / b_nut / 代理轮换
    # ------------------------------------------------------------------

    async def _ensure_anti_spider(self) -> None:
        """按需领取浏览器指纹（buvid3/buvid4）、bili_ticket 通行证与 b_nut。

        全部失败可降级：领取异常只记日志不阻塞主请求（指纹接口抖动不该让
        整条链路不可用）。领取成功后把指纹/通行证并入会话 Cookie，
        后续所有请求自动携带。
        """
        session = await self._get_session()

        # 1) 浏览器指纹：无 cookie 或 cookie 缺 buvid3/buvid4 时领取
        if self._buvid3 is None or self._buvid4 is None:
            cookie_b3, cookie_b4 = extract_buvid(self.cookie)
            need3 = self._buvid3 is None and cookie_b3 is None
            need4 = self._buvid4 is None and cookie_b4 is None
            if (need3 or need4) and time.time() >= self._buvid_failed_at:
                try:
                    b3, b4 = await fetch_spi_buvid(session)
                    if need3:
                        self._buvid3 = b3
                    if need4:
                        self._buvid4 = b4
                except Exception as exc:
                    # 领取失败：300s 防抖 + 降级继续（指纹是加分项不是硬门槛）
                    self._buvid_failed_at = time.time() + 300
                    logger.warning("buvid 领取失败（降级继续）: %s", exc)

        # 2) bili_ticket 通行证：过期或缺失时领取，失败降级不阻塞
        if self._bili_ticket is None or time.time() >= self._bili_ticket_expires:
            if time.time() >= self._ticket_failed_at:
                try:
                    csrf = extract_bili_jct(self.cookie)
                    self._bili_ticket = await gen_bili_ticket(session, csrf=csrf)
                    self._bili_ticket_expires = time.time() + TICKET_TTL_SECONDS
                except Exception as exc:
                    self._ticket_failed_at = time.time() + 300
                    logger.warning("bili_ticket 获取失败（降级继续）: %s", exc)

        # 3) b_nut 访问时间戳 Cookie：缺失时访问首页领取（fetch_b_nut
        #    在首页未下发或网络异常时用本地时间戳兜底，b_nut 永远有值）
        if self._b_nut is None:
            cookie_b_nut = extract_b_nut(self.cookie)
            if cookie_b_nut is None and time.time() >= self._b_nut_failed_at:
                try:
                    self._b_nut = await fetch_b_nut(session)
                except Exception as exc:
                    self._b_nut_failed_at = time.time() + 300
                    logger.warning("b_nut 获取失败（降级继续）: %s", exc)

        self._apply_anti_spider_cookie()

    def _apply_anti_spider_cookie(self) -> None:
        """把已领取的指纹/通行证并入会话 Cookie（缺啥补啥，不覆盖用户 cookie）。"""
        if self._session is None or self._session.closed:
            return
        entries: dict[str, str] = {}
        for part in self.cookie.split(";"):
            part = part.strip()
            if part and "=" in part:
                k, _, v = part.partition("=")
                entries[k.strip()] = v
        if self._buvid3 is not None:
            entries["buvid3"] = self._buvid3
        if self._buvid4 is not None:
            entries["buvid4"] = self._buvid4
        if self._bili_ticket is not None:
            entries["bili_ticket"] = self._bili_ticket
            entries["bili_ticket_expires"] = str(int(self._bili_ticket_expires))
        if self._b_nut is not None:
            entries["b_nut"] = self._b_nut
        if not entries:
            return
        self._session.headers["Cookie"] = "; ".join(
            f"{k}={v}" for k, v in entries.items()
        )

    def _reset_anti_spider_fingerprint(self) -> None:
        """清空缓存的反爬四件套与防抖时间戳，并从会话 Cookie 移除这四件套。

        人话：软风控重试时重置指纹与通行证缓存，以便下轮请求重新向 B 站
        领取全新四件套，同时重置防抖时间戳避免领取被 300s 拦截。
        用户凭证（如 SESSDATA 等）严格保留。
        """
        self._buvid3 = None
        self._buvid4 = None
        self._bili_ticket = None
        self._bili_ticket_expires = 0.0
        self._b_nut = None

        self._buvid_failed_at = 0.0
        self._ticket_failed_at = 0.0
        self._b_nut_failed_at = 0.0

        if self._session is not None and not self._session.closed:
            cookie_hdr = self._session.headers.get("Cookie", "")
            if cookie_hdr:
                fingerprint_keys = {
                    "buvid3", "buvid4", "bili_ticket",
                    "bili_ticket_expires", "b_nut",
                }
                kept_entries: list[str] = []
                for part in cookie_hdr.split(";"):
                    part = part.strip()
                    if part and "=" in part:
                        k, _, v = part.partition("=")
                        if k.strip() not in fingerprint_keys:
                            kept_entries.append(f"{k.strip()}={v}")
                if kept_entries:
                    self._session.headers["Cookie"] = "; ".join(kept_entries)
                else:
                    self._session.headers.pop("Cookie", None)

    async def _rotate_proxy(self, current_proxy: str | None) -> str | None:
        """风控/网络失败后的代理轮换，返回下一跳代理（None=直连）。

        - 静态代理（构造器 proxy）：恒用不轮换，原样返回；
        - 动态代理（proxy_provider）：当前直连则取一个；当前已是动态代理
          则先调 on_proxy_failed 作废再取新的（代理用完即弃）；
        - 无任何代理配置：始终 None（纯直连）。
        """
        if self.proxy:
            return self.proxy
        if self.proxy_provider is None:
            return None
        if current_proxy is not None:
            await self._discard_proxy(current_proxy)
        try:
            return await self.proxy_provider()
        except Exception as exc:
            # provider 自身异常也降级：继续直连重试，不阻塞主流程
            logger.warning("获取动态代理失败（继续直连）: %s", exc)
            return None

    async def _discard_proxy(self, proxy: str) -> None:
        """上报某动态代理失败（作废回调），回调异常只记日志不阻塞。"""
        if self.on_proxy_failed is None:
            return
        try:
            await self.on_proxy_failed(proxy)
        except Exception as exc:
            logger.warning("代理作废回调失败: %s", exc)

    async def _rotate_credential(self) -> None:
        """风控重试时换取新凭证并更新会话 Cookie。

        - credential_provider 为 None 时不做任何事；
        - provider 抛异常时记 warning 降级，不阻塞重试流程；
        - 返回非空新凭证时更新 self.cookie 并合并反爬四件套入会话 Cookie。
        """
        if self.credential_provider is None:
            return
        try:
            new_cookie = await self.credential_provider()
        except Exception as exc:
            logger.warning("获取新凭证失败（保持当前凭证）: %s", exc)
            return
        if new_cookie and new_cookie.strip():
            self.cookie = new_cookie.strip()
            self._apply_anti_spider_cookie()

    # ------------------------------------------------------------------
    # 限速
    # ------------------------------------------------------------------

    async def _throttle(self) -> None:
        """请求间限速：距上次请求不足 request_delay 则等待。"""
        if self.request_delay <= 0:
            return
        now = time.monotonic()
        wait = self.request_delay - (now - self._last_request_at)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request_at = time.monotonic()

    # ------------------------------------------------------------------
    # 核心请求
    # ------------------------------------------------------------------

    async def _get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """GET JSON，风控码指数退避重试（支持代理轮换与凭证轮换）。

        - HTTP 412/403、API code 在 RISK_CONTROL_CODES 中、或 code==0 但
          data 中带 v_voucher（软风控拦截）-> 重试
        - aiohttp.ClientError / TimeoutError -> 重试
        - API code != 0（非风控）-> 直接抛 BilibiliAdapterError
        - 重试期间按需走代理与换号：无配置时行为与旧版完全一致；
          配置动态代理时首次风控换代理；配置 credential_provider 时风控
          换号（先换代理再换号，会话 Cookie 更新且指纹四件套保留）；
          风控重试上限由 max_risk_retries 控制（None 沿用 max_retries）。
        """
        await self._throttle()
        await self._ensure_anti_spider()
        session = await self._get_session()

        max_risk_retries = (
            self.max_retries
            if self.max_risk_retries is None
            else self.max_risk_retries
        )
        max_network_retries = self.max_retries
        risk_attempt = 0
        net_attempt = 0
        current_proxy = self.proxy

        while True:
            try:
                # 无代理时不传 proxy 关键字：默认直连路径与旧版逐字节一致
                get_kwargs: dict[str, Any] = {
                    "params": params,
                    "headers": extra_headers,
                }
                if current_proxy is not None:
                    get_kwargs["proxy"] = current_proxy
                async with session.get(url, **get_kwargs) as resp:
                    if resp.status in (412, 403):
                        raise _RiskControlError(resp.status)
                    resp.raise_for_status()
                    data = await resp.json()

                if isinstance(data, dict):
                    inner_data = data.get("data")
                    if isinstance(inner_data, dict) and "v_voucher" in inner_data:
                        raise _RiskControlError("v_voucher")

                    if data.get("code") != 0:
                        code = data.get("code")
                        if code in RISK_CONTROL_CODES:
                            raise _RiskControlError(code)
                        msg = data.get("message") or data.get("msg") or f"code {code}"
                        raise BilibiliAdapterError(
                            f"Bilibili API error: {msg} (code {code})"
                        )
                return data
            except _RiskControlError as exc:
                if risk_attempt >= max_risk_retries:
                    code_val = exc.code if isinstance(exc.code, int) else None
                    raise BilibiliAdapterError(
                        f"风控重试耗尽 ({max_risk_retries} 次): {exc}",
                        code=code_val,
                    ) from exc
                risk_attempt += 1
                # 直连被风控 -> 换动态代理；代理也被风控 -> 作废换新
                current_proxy = await self._rotate_proxy(current_proxy)
                # 风控轮次先换代理再换号
                await self._rotate_credential()
                # 软风控指纹刷新：仅当软风控（v_voucher）且开启配置时刷新四件套
                if self.refresh_fingerprint_on_soft_risk and exc.code == "v_voucher":
                    self._reset_anti_spider_fingerprint()
                    await self._ensure_anti_spider()
                delay = self.retry_delay * (2 ** (risk_attempt - 1))
                logger.warning(
                    "风控 %s，%.1fs 后重试 (%d/%d)%s",
                    exc, delay, risk_attempt, max_risk_retries,
                    f"，代理 {current_proxy}" if current_proxy else "",
                )
                await asyncio.sleep(delay)
            except (aiohttp.ClientError, TimeoutError) as exc:
                if net_attempt >= max_network_retries:
                    raise BilibiliAdapterError(
                        f"请求失败 ({max_network_retries} 次重试后): {exc}"
                    ) from exc
                net_attempt += 1
                # 网络失败且当前走的是动态代理：作废换新（静态代理不换）
                if self.proxy_provider is not None and current_proxy is not None:
                    current_proxy = await self._rotate_proxy(current_proxy)
                delay = self.retry_delay * (2 ** (net_attempt - 1))
                logger.warning(
                    "请求失败 %s，%.1fs 后重试 (%d/%d)",
                    exc, delay, net_attempt, max_network_retries,
                )
                await asyncio.sleep(delay)

    async def _wbi_get(
        self,
        api_url: str,
        params: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """WBI 签名后 GET JSON；签名被风控拒绝时自动刷新密钥重试（上限 3 次）。

        触发刷新的业务码：-352 / -403 / 412（_WBI_RETRY_CODES）。
        """
        keys = await self._get_wbi_keys()
        for attempt in range(3):
            signed_query = wbi_sign_query(params, keys)
            url = f"{api_url}?{signed_query}"
            try:
                return await self._get_json(url, extra_headers=extra_headers)
            except BilibiliAdapterError as exc:
                if exc.code not in _WBI_RETRY_CODES or attempt >= 2:
                    raise
                logger.warning(
                    "WBI 请求风控 %s，刷新密钥重试 (%d/3)", exc.code, attempt + 1
                )
                self._wbi_keys = None
                keys = await self._get_wbi_keys()
        raise BilibiliAdapterError("WBI 重试循环意外结束")  # pragma: no cover

    async def _get_wbi_keys(self) -> WbiKeys:
        """获取缓存的 WBI 密钥（过期自动刷新）。"""
        if self._wbi_keys is None or self._wbi_keys.is_stale():
            session = await self._get_session()
            self._wbi_keys = await fetch_wbi_keys(session)
        return self._wbi_keys

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_title(raw: str) -> str:
        """移除 HTML 高亮标签并反转义 HTML 实体。"""
        text = re.sub(r"<[^>]+>", "", raw)
        return html.unescape(text).strip()

    @staticmethod
    def _parse_duration(raw: str | int | None) -> float:
        """解析时长字符串（如 '3:45'）或秒数，返回秒。"""
        if isinstance(raw, (int, float)):
            return float(raw)
        if not raw or not isinstance(raw, str):
            return 0.0
        parts = raw.strip().split(":")
        try:
            if len(parts) == 2:
                return float(int(parts[0]) * 60 + int(parts[1]))
            if len(parts) == 3:
                return float(
                    int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                )
        except ValueError:
            pass
        return 0.0

    @staticmethod
    def _to_datetime(ts: int | None) -> datetime | None:
        """时间戳转 naive datetime（UTC）。"""
        if not isinstance(ts, int):
            return None
        return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)

    @staticmethod
    def _fix_url(url: str) -> str:
        """补全协议头。"""
        if url.startswith("//"):
            return f"https:{url}"
        return url

    @staticmethod
    def _select_best_subtitle(
        subtitles: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """选择最佳字幕。

        优先级：
        1. 官方中文（lan == 'zh-CN'，非 AI）
        2. AI 中文（lan 以 'ai-' 开头且含 'zh'）
        3. 任意中文（lan 含 'zh'）
        4. 第一条
        """
        if not subtitles:
            return None

        def is_zh(lan: str) -> bool:
            return "zh" in lan.lower()

        def is_ai(lan: str) -> bool:
            return lan.lower().startswith("ai-")

        # 1. 官方中文
        for sub in subtitles:
            lan = sub.get("lan", "")
            if lan == "zh-CN" and not is_ai(lan):
                return sub
        # 2. AI 中文
        for sub in subtitles:
            lan = sub.get("lan", "")
            if is_ai(lan) and is_zh(lan):
                return sub
        # 3. 任意中文
        for sub in subtitles:
            if is_zh(sub.get("lan", "")):
                return sub
        # 4. 第一条
        return subtitles[0]

    async def _fetch_video_raw(self, bvid: str) -> dict[str, Any]:
        """获取视频原始 API 响应（含 aid/cid）。"""
        url = f"{_VIDEO_INFO_API}?bvid={bvid}"
        data = await self._get_json(url)
        return data["data"]

    # ------------------------------------------------------------------
    # 对外能力
    # ------------------------------------------------------------------

    async def search_videos(
        self,
        keyword: str,
        max_results: int = 20,
        category_id: int | None = None,
        order: str = "totalrank",
    ) -> list[VideoMeta]:
        """按关键词搜索视频。

        Args:
            keyword: 搜索关键词。
            max_results: 最大返回条数。
            category_id: B 站频道 tid（如 1022 旅游出行），None 不限制分区。
            order: B 站搜索排序方式。合法值：totalrank 综合（默认）/
                click 最多播放 / pubdate 最新发布 / dm 最多弹幕 /
                stow 最多收藏 / scores 最多评论。不加强校验直接透传。
        """
        page_size = min(max_results, 50)
        results: list[VideoMeta] = []
        page = 1

        while len(results) < max_results:
            remaining = max_results - len(results)
            current_size = min(remaining, page_size)
            params: dict[str, Any] = {
                "keyword": keyword,
                "search_type": "video",
                "order": order,
                "page": page,
                "page_size": current_size,
            }
            if category_id is not None:
                params["tid"] = category_id
            data = await self._wbi_get(
                _SEARCH_API,
                params,
                extra_headers=search_headers(),
            )
            items = data.get("data", {}).get("result", []) or []
            if not items:
                break

            for item in items:
                if len(results) >= max_results:
                    break
                bvid = item.get("bvid", "")
                if not bvid:
                    continue
                results.append(self._parse_search_video(item, bvid))

            if len(items) < current_size:
                break
            page += 1

        logger.info("搜索 '%s' 完成，共 %d 条", keyword, len(results))
        return results

    def _parse_search_video(
        self, item: dict[str, Any], bvid: str
    ) -> VideoMeta:
        """解析搜索结果单条视频。"""
        tag_text = item.get("tag", "") or ""
        tags = [t.strip() for t in tag_text.split(",") if t.strip()]
        # 透传付费标记（is_pay/is_charge_video/badgepay 任一命中即付费）；
        # 搜索接口无分P/合集信息，pages_count/has_ugc_season 保持默认（0/False）
        return VideoMeta(
            platform="bilibili",
            video_id=bvid,
            title=self._clean_title(item.get("title", "")),
            author_name=item.get("author", "") or "",
            author_id=str(item.get("mid", "") or ""),
            views=int(item.get("play", 0) or 0),
            likes=int(item.get("like", 0) or 0),
            comments=int(item.get("review", 0) or 0),
            duration=self._parse_duration(item.get("duration", "")),
            published_at=self._to_datetime(item.get("pubdate")),
            tags=tags,
            thumbnail_url=self._fix_url(item.get("pic", "") or ""),
            url=f"https://www.bilibili.com/video/{bvid}",
            description=item.get("description", "") or item.get("desc", "") or "",
            is_paid=bool(item.get("is_pay", 0))
            or bool(item.get("is_charge_video", 0))
            or bool(item.get("badgepay", False)),
        )

    async def get_video_info(self, video_id: str) -> VideoMeta:
        """获取单个视频的详细元数据。"""
        info = await self._fetch_video_raw(video_id)
        stat = info.get("stat", {})
        tags = [
            t.get("tag_name", "")
            for t in (info.get("tags") or [])
            if isinstance(t, dict)
        ]
        bvid = info.get("bvid", video_id)
        ugc_season = info.get("ugc_season") or {}
        # view 详情是分P/合集/付费标记的唯一真源
        # （pages 数组长度=分P数；ugc_season 存在=合集；付费取
        # is_chargeable_season / ugc_season.is_pay_season / is_upower_preview 任一命中）
        return VideoMeta(
            platform="bilibili",
            video_id=bvid,
            title=info.get("title", "") or "",
            author_name=info.get("owner", {}).get("name", "") or "",
            author_id=str(info.get("owner", {}).get("mid", "") or ""),
            views=int(stat.get("view", 0) or 0),
            likes=int(stat.get("like", 0) or 0),
            comments=int(stat.get("reply", 0) or 0),
            duration=float(info.get("duration", 0) or 0),
            published_at=self._to_datetime(info.get("pubdate")),
            tags=tags,
            thumbnail_url=self._fix_url(info.get("pic", "") or ""),
            url=f"https://www.bilibili.com/video/{bvid}",
            description=info.get("desc", "") or "",
            is_paid=bool(info.get("is_chargeable_season"))
            or bool(ugc_season.get("is_pay_season"))
            or bool(info.get("is_upower_preview")),
            pages_count=len(info.get("pages") or []),
            has_ugc_season=bool(ugc_season),
        )

    async def get_subtitle(
        self, video_id: str
    ) -> list[TranscriptSegment] | None:
        """获取视频字幕（CC/AI），无字幕返回 None。

        字幕错绑防护：
        - aid/cid 缺失或为 0（视频信息接口返回不完整）时不发字幕请求，
          返回 None 走语音识别兜底——曾出现缺字段默认 0 发请求、
          字幕接口返回别家字幕的情况；
        - 字幕末段结束时间与视频时长（view 接口 duration 字段）偏差
          超过 15% 且超过 10 秒时判定字幕与视频错绑，返回 None 走兜底。
        两条拦截均以日志记录降级原因。
        时长合理性守卫：view 接口在风控降级时可能返回脏时长字段
        （>86400 秒或 <=0），此时跳过错绑判定、照常返回字幕，避免误伤
        正常字幕（脏时长仅记 info 日志）。
        """
        info = await self._fetch_video_raw(video_id)
        aid = info.get("aid") or 0
        cid = info.get("cid") or 0
        if not aid or not cid:
            logger.warning(
                "视频 %s 信息缺 aid/cid（aid=%s cid=%s），字幕无法绑定，"
                "不发字幕请求，走语音识别兜底",
                video_id, aid, cid,
            )
            return None

        params: dict[str, Any] = {"aid": aid, "cid": cid}
        data = await self._wbi_get(_PLAYER_API, params)
        subtitle_info = data.get("data", {}).get("subtitle", {}) or {}
        subtitles = subtitle_info.get("subtitles", []) or []

        if not subtitles:
            # 回退：WBI 端点空字幕轨时走非签名 player/v2（bvid+cid）
            logger.info("WBI player 端点字幕为空，回退 player/v2: %s", video_id)
            data = await self._get_json(
                _PLAYER_V2_API, params={"bvid": video_id, "cid": cid}
            )
            subtitle_info = data.get("data", {}).get("subtitle", {}) or {}
            subtitles = subtitle_info.get("subtitles", []) or []

        # 归一化 URL 为 HTTPS
        for sub in subtitles:
            url = sub.get("subtitle_url", "")
            if url.startswith("//"):
                url = f"https:{url}"
            elif url.startswith("http://"):
                url = url.replace("http://", "https://", 1)
            sub["subtitle_url"] = url

        best = self._select_best_subtitle(subtitles)
        if best is None:
            logger.info("视频 %s 无字幕", video_id)
            return None

        subtitle_url = best.get("subtitle_url", "")
        if not subtitle_url:
            return None

        # 下载字幕 JSON（沿用会话默认头，与参考实现一致）
        await self._throttle()
        session = await self._get_session()
        async with session.get(subtitle_url) as resp:
            resp.raise_for_status()
            raw = await resp.json()

        body = raw.get("body") or []
        segments: list[TranscriptSegment] = []
        for item in body:
            if not isinstance(item, dict):
                continue
            text = str(item.get("content", "")).strip()
            if not text:
                continue
            segments.append(
                TranscriptSegment(
                    start=float(item.get("from", 0) or 0),
                    end=float(item.get("to", 0) or item.get("from", 0) or 0),
                    text=text,
                    # 字幕来源可回溯字段：反查本次字幕来自哪个 aid/cid、哪份字幕文件
                    aid=str(aid),
                    cid=str(cid),
                    subtitle_url=subtitle_url,
                )
            )

        # 字幕错绑防护：末段结束时间与视频时长偏差超 15% 且超 10 秒判定错绑。
        # 时长合理性守卫：>86400 秒（24 小时）或 <=0 视为脏数据，跳过错绑判定
        # 照常返回字幕；86400 整（恰好 24 小时）仍按正常时长参与判定，
        # B 站无超 24 小时视频，阈值安全。
        video_duration = float(info.get("duration", 0) or 0)
        if segments:
            if video_duration <= 0 or video_duration > 86400:
                logger.info(
                    "视频 %s 时长字段异常（%.1fs），跳过字幕错绑校验",
                    video_id, video_duration,
                )
            else:
                last_end = max(seg.end for seg in segments)
                diff = abs(last_end - video_duration)
                if diff > video_duration * 0.15 and diff > 10:
                    logger.warning(
                        "视频 %s 字幕与视频时长偏差过大（字幕末段 %.1fs vs "
                        "视频时长 %.1fs，偏差 %.1fs 超 15%% 且超 10s），"
                        "判定字幕错绑，走语音识别兜底",
                        video_id, last_end, video_duration, diff,
                    )
                    return None

        logger.info(
            "视频 %s 字幕已获取（%d 段，语言=%s）",
            video_id, len(segments), best.get("lan", "unknown"),
        )
        return segments if segments else None

    async def get_author_info(self, author_id: str) -> AuthorInfo:
        """获取 UP 主详细信息（含粉丝数）。

        合并 /x/space/wbi/acc/info（WBI 签名）和 /x/relation/stat 两个接口，
        两个接口并行请求（此前串行），返回结果不变，单作者查询耗时约减半。
        """
        mid = str(author_id).strip()
        if not mid.isdigit():
            raise BilibiliAdapterError(f"无效的 UP 主 mid: {mid!r}")

        # acc/info（WBI 签名）与 relation/stat（无 WBI）并行发出；
        # 任一接口失败由 gather 抛出（与串行语义一致：失败即整体失败）
        acc_coro = self._wbi_get(
            _AUTHOR_INFO_API,
            {"mid": int(mid)},
            extra_headers=space_headers(mid),
        )
        stat_coro = self._get_json(f"{_RELATION_STAT_API}?vmid={mid}")
        acc_data, stat_data = await asyncio.gather(acc_coro, stat_coro)
        info = acc_data.get("data", {}) or {}
        stat = stat_data.get("data", {}) or {}

        return AuthorInfo(
            platform="bilibili",
            author_id=mid,
            name=info.get("name", "") or "",
            fans=int(stat.get("follower", 0) or 0),
            videos=int(info.get("archive_count", 0) or 0),
            sign=info.get("sign", "") or "",
            level=int(info.get("level", 0) or 0),
        )

    async def get_fans_count(self, author_id: str) -> int:
        """只走轻接口 /x/relation/stat 取粉丝数（不需要名字/签名等空间信息时用）。

        与 get_author_info 的差异：不发 WBI 签名的 acc/info 请求，请求面减半，
        避开风控敏感的重接口。失败抛 BilibiliAdapterError。

        返回体缺 data 或 follower 字段时视为失败抛异常（不返回 0），
        让调用方走既有的重试/降级路径。
        """
        mid = str(author_id).strip()
        if not mid.isdigit():
            raise BilibiliAdapterError(f"无效的 UP 主 mid: {mid!r}")

        data = await self._get_json(f"{_RELATION_STAT_API}?vmid={mid}")
        stat = data.get("data") or {}
        if stat.get("follower") is None:
            raise BilibiliAdapterError(
                f"relation/stat 未返回粉丝数字段 (mid={mid})"
            )
        return int(stat.get("follower", 0) or 0)

    async def get_download_url(
        self,
        bvid: str,
        audio_tier: str = "highest",
    ) -> DownloadUrlInfo:
        """获取视频音频/视频直链（DASH 流），供后续音频直链下载用。

        流程：
        1. 先经 view API 拿 aid/cid；
        2. 调 wbi 签名的 playurl 接口（fnval=16 DASH）；
        3. 按 audio_tier 选音频流；视频流同取（无则 video_url=None）；
        4. duration 取 DASH 时长，回退 view 的 timelength。

        下载时必须携带返回的 headers（UA/Referer），否则 B 站 403。
        无 DASH 流（如未登录的付费视频）抛 BilibiliAdapterError。

        audio_tier：
        - "highest"（默认）：选带宽最高的音频流；
        - "lowest"：选带宽最低的音频流（转写场景用——下载体积更小、
          后续转码更快）；
        - 带宽缺失时回落流 id；
        - 非法取值抛 ValueError。
        """
        if audio_tier not in ("highest", "lowest"):
            raise ValueError(
                f"audio_tier 只能是 'highest'（默认）或 'lowest'，收到: {audio_tier!r}"
            )
        info = await self._fetch_video_raw(bvid)
        cid = info.get("cid", 0)
        if not cid:
            raise BilibiliAdapterError(f"视频 {bvid} 无 cid")

        params: dict[str, Any] = {
            "bvid": bvid,
            "cid": cid,
            "fnval": 16,
            "qn": 127,
            "fourk": 1,
        }
        data = await self._wbi_get(_PLAYURL_API, params)
        play_data = data.get("data") or {}
        dash = play_data.get("dash")
        if not dash:
            raise BilibiliAdapterError(
                f"视频 {bvid} 未返回 DASH 流（可能需登录或付费）"
            )

        audio_list = dash.get("audio") or []
        if not audio_list:
            raise BilibiliAdapterError(f"视频 {bvid} 无音频流")
        # 按 audio_tier 选音频流：默认 highest；lowest 供转写场景选最小体积档。
        # 带宽缺失时回落流 id，且带宽为 0 时同样走 id（与 max 分支同口径）
        picker = min if audio_tier == "lowest" else max
        best_audio = picker(
            audio_list,
            key=lambda s: int(s.get("bandwidth", 0) or 0)
            or int(s.get("id", 0) or 0),
        )
        audio_url = best_audio.get("baseUrl") or best_audio.get("base_url") or ""
        if not audio_url:
            raise BilibiliAdapterError(f"视频 {bvid} 音频流无 baseUrl")

        video_url: str | None = None
        video_list = dash.get("video") or []
        if video_list:
            best_video = max(
                video_list, key=lambda s: int(s.get("bandwidth", 0) or 0)
            )
            video_url = (
                best_video.get("baseUrl") or best_video.get("base_url") or None
            )

        duration = int(dash.get("duration", 0) or 0)
        if not duration:
            duration = int(play_data.get("timelength", 0) or 0) // 1000

        logger.info(
            "视频 %s 直链已获取（音频 %d kbps，档位 %s，时长 %ds）",
            bvid,
            int(best_audio.get("bandwidth", 0) or 0),
            audio_tier,
            duration,
        )
        return DownloadUrlInfo(
            audio_url=audio_url,
            video_url=video_url,
            duration=duration,
            headers=media_headers(),
        )

    # ------------------------------------------------------------------
    # 视频统计（单个 / 批量）
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_video_stat(bvid: str, stat: dict[str, Any]) -> VideoStat:
        """把 view 接口返回的 stat 子对象解析为 VideoStat（缺字段回落 0）。"""
        return VideoStat(
            bvid=bvid,
            aid=int(stat.get("aid", 0) or 0),
            views=int(stat.get("view", 0) or 0),
            likes=int(stat.get("like", 0) or 0),
            comments=int(stat.get("reply", 0) or 0),
            coins=int(stat.get("coin", 0) or 0),
            favorites=int(stat.get("favorite", 0) or 0),
            shares=int(stat.get("share", 0) or 0),
            danmaku=int(stat.get("danmaku", 0) or 0),
        )

    async def get_video_stat(self, bvid: str) -> VideoStat:
        """获取单个视频的完整统计（播放/点赞/评论/投币/收藏/转发）。

        复用 view 详情接口封装（x/web-interface/view，非 WBI 签名，风控敏感度
        低于 acc/info 系），一次请求拿全 stat 子对象。
        失败抛 BilibiliAdapterError（批量调用方自行降级）。
        """
        info = await self._fetch_video_raw(bvid)
        stat = info.get("stat", {}) or {}
        return self._parse_video_stat(bvid, stat)

    async def get_videos_stat_batch(
        self,
        bvids: Iterable[str],
        *,
        known_stats: Mapping[str, VideoStat] | None = None,
    ) -> dict[str, VideoStat]:
        """批量补全视频统计（请求最少化：串行 + 已有数据跳过 + 单条失败降级）。

        Args:
            bvids: BV 号序列。内部去重（保持首次出现顺序），空白项直接忽略。
            known_stats: 调用方已有数据（bvid -> VideoStat），命中的 BV 不再
                发请求直接复用。

        Returns:
            bvid -> VideoStat 映射（只含成功项）。单条失败只记 warning 日志并
            跳过，不拖垮整批；调用方用输入与返回键的差集即失败名单。
        """
        stats: dict[str, VideoStat] = {}
        if known_stats:
            stats.update(known_stats)
        seen: set[str] = set()
        for raw in bvids:
            bvid = str(raw).strip()
            if not bvid or bvid in seen:
                continue
            seen.add(bvid)
            if bvid in stats:
                continue  # 已有数据（known_stats 命中），不发请求
            try:
                stats[bvid] = await self.get_video_stat(bvid)
            except Exception as exc:
                logger.warning(
                    "视频 %s 统计补全失败（跳过，不拖垮整批）: %s", bvid, exc
                )
        logger.info(
            "批量统计补全完成：输入去重 %d 个 BV，返回 %d 条",
            len(seen), len(stats),
        )
        return stats


# M1/M2 任务书里出现的类名 BilibiliAPIAdapter 与参考实现类名 BilibiliAdapter
# 指同一个类，两个名字都可用（对外只导出一个类，避免两份实现）。
BilibiliAPIAdapter = BilibiliAdapter


# ---------------------------------------------------------------------------
# 登录态校验（免费 nav 接口）
# ---------------------------------------------------------------------------


async def _probe_nav(session: aiohttp.ClientSession, cookie: str) -> LoginStatus:
    """在给定会话上打 nav 接口判断登录态（免费接口，不产生付费调用）。"""
    headers = {"User-Agent": CHROME_UA}
    if cookie:
        headers["Cookie"] = cookie
    async with session.get(_NAV_API, headers=headers) as resp:
        resp.raise_for_status()
        payload = await resp.json()
    data = payload.get("data") or {}
    if not data.get("isLogin"):
        return LoginStatus(
            ok=False,
            reason=f"未登录（code={payload.get('code')}，cookie 可能已失效）",
        )
    return LoginStatus(
        ok=True,
        uname=str(data.get("uname") or ""),
        mid=int(data.get("mid") or 0),
    )


async def check_login(cookie: str = "", *, timeout: float = 10.0) -> LoginStatus:
    """校验一条 cookie 的登录态（B 站 nav 接口，免费）。

    人话：这是「这个号还能用吗」的免费体检，返回结果里不含凭证内容，
    网络异常也不抛错（返回 ok=False + 原因），方便逐号巡检。
    """
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as session:
            return await _probe_nav(session, cookie)
    except Exception as exc:
        return LoginStatus(
            ok=False, reason=f"请求失败：{type(exc).__name__}: {exc}"
        )


__all__ = [
    "BilibiliAPIAdapter",
    "BilibiliAdapter",
    "BilibiliAdapterError",
    "DownloadUrlInfo",
    "LoginStatus",
    "AuthorInfo",
    "TranscriptSegment",
    "VideoMeta",
    "VideoStat",
    "WbiKeys",
    "check_login",
    "TICKET_TTL_SECONDS",
]
