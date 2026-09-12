"""B 站接口客户端测试：全部 mock，零网络请求、零付费调用。

假会话（FakeSession/FakeResponse）只承载内存里的预置响应；
任何真实 httpx/aiohttp 网络出口都不会被触碰。
"""

from __future__ import annotations

import time
from typing import Any

import aiohttp
import pytest

from bili_tools import bili_api as api


# ---------------------------------------------------------------------------
# 假 aiohttp 会话
# ---------------------------------------------------------------------------


class FakeHeaders(dict):
    """假响应头（支持 getall，模拟 aiohttp 的 CIMultiDict）。"""

    def getall(self, key: str, default: Any = None) -> list[str]:
        value = self.get(key)
        if value is None:
            return [] if default is None else list(default)
        return value if isinstance(value, list) else [value]


class FakeRequestInfo:
    """假请求信息（aiohttp.ClientResponseError 的 str() 会读 real_url）。"""

    real_url = "https://api.bilibili.com/x/fake"


class FakeResponse:
    """假 aiohttp 响应：可 async-with，带 status/headers/json/text。"""

    def __init__(
        self,
        payload: Any = None,
        *,
        status: int = 200,
        text: str = "",
        headers: dict[str, Any] | None = None,
    ) -> None:
        self.status = status
        self._payload = payload if payload is not None else {"code": 0, "data": {}}
        self._text = text
        self.headers = FakeHeaders(headers or {})

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                FakeRequestInfo(), (), status=self.status, message="fake http error"
            )

    async def json(self) -> Any:
        return self._payload

    async def text(self) -> str:
        return self._text


class FakeSession:
    """假 aiohttp.ClientSession：按预置顺序发响应，记录全部请求。"""

    def __init__(self, responses: list[FakeResponse] | None = None) -> None:
        self.headers: dict[str, str] = {}
        self.closed = False
        self.calls: list[tuple[str, str, dict]] = []
        self._queue = list(responses or [])
        self._last: FakeResponse | None = None

    def _next(self) -> FakeResponse:
        if self._queue:
            self._last = self._queue.pop(0)
        if self._last is None:
            self._last = FakeResponse()
        return self._last

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self._next()

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self._next()

    async def close(self) -> None:
        self.closed = True


def _make_adapter(**kwargs: Any) -> api.BilibiliAdapter:
    """构造不睡觉、不联网的适配器。"""
    kwargs.setdefault("cookie", "SESSDATA=fake; bili_jct=csrf")
    kwargs.setdefault("request_delay", 0)
    kwargs.setdefault("retry_delay", 0)
    return api.BilibiliAdapter(**kwargs)


def _use_session(monkeypatch: pytest.MonkeyPatch, adapter: api.BilibiliAdapter, session: FakeSession) -> FakeSession:
    """把适配器的会话换成假会话。"""

    async def _fake_get_session() -> FakeSession:
        return session

    monkeypatch.setattr(adapter, "_get_session", _fake_get_session)
    return session


def _seed_anti_spider(adapter: api.BilibiliAdapter) -> None:
    """预置反爬四件套缓存，让 _ensure_anti_spider 不再发起领取请求。"""
    adapter._buvid3 = "buvid3-seeded"
    adapter._buvid4 = "buvid4-seeded"
    adapter._bili_ticket = "ticket-seeded"
    adapter._bili_ticket_expires = time.time() + 3600
    adapter._b_nut = "1700000000"


# ---------------------------------------------------------------------------
# WBI 签名
# ---------------------------------------------------------------------------


def test_wbi_sign_query_is_sorted_and_deterministic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api.time, "time", lambda: 1757000000.0)
    keys = api.WbiKeys(
        img_key="7cd084941338484aae1ad9425b84077c",
        sub_key="4932caff0ff746eab6f01bf08b70ac45",
    )
    query = api.wbi_sign_query({"keyword": "北欧 风", "page": 1}, keys)
    assert query.startswith("dm_cover_img_str=")  # 合并后的参数按键名排序
    assert "&keyword=" in query
    assert "&page=1&" in query
    assert "wts=1757000000" in query
    assert "w_rid=" in query
    assert " " not in query
    # 同一密钥与同一时刻 -> 同一条签名串
    assert api.wbi_sign_query({"keyword": "北欧 风", "page": 1}, keys) == query


def test_get_mixin_key_length() -> None:
    mixin = api._get_mixin_key(
        "7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45"
    )
    assert len(mixin) == 32
    assert mixin.isalnum()


def test_wbi_keys_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = api.WbiKeys(img_key="a", sub_key="b", fetched_at=1000.0)
    monkeypatch.setattr(api.time, "time", lambda: 1000.0 + 601)
    assert keys.is_stale() is True
    monkeypatch.setattr(api.time, "time", lambda: 1000.0 + 10)
    assert keys.is_stale() is False


# ---------------------------------------------------------------------------
# 请求头与凭证片段解析
# ---------------------------------------------------------------------------


def test_headers_by_scenario() -> None:
    assert api.search_headers()["Referer"] == "https://search.bilibili.com/"
    assert api.space_headers(42)["Referer"] == "https://space.bilibili.com/42/video"
    assert api.media_headers()["Accept"] == "*/*"
    headers = api.api_headers()
    assert headers["User-Agent"] == api.CHROME_UA
    assert headers["Accept-Encoding"] in ("gzip, deflate", "gzip, deflate, br")


def test_extract_cookie_fields() -> None:
    cookie = "SESSDATA=a; bili_jct=csrf1; buvid3=b3; buvid4=; b_nut=1700"
    assert api.extract_buvid(cookie) == ("b3", None)
    assert api.extract_bili_jct(cookie) == "csrf1"
    assert api.extract_b_nut(cookie) == "1700"
    assert api.extract_buvid("") == (None, None)
    assert api.extract_bili_jct("SESSDATA=a") is None
    assert api.extract_b_nut("SESSDATA=a") is None


def test_gen_ticket_params_shape() -> None:
    params = api._gen_ticket_params(csrf="csrf1")
    assert params["key_id"] == "ec02"
    assert params["csrf"] == "csrf1"
    assert params["context[ts]"].isdigit()
    assert len(params["hexsign"]) == 64
    assert api._gen_ticket_params()["csrf"] == ""


# ---------------------------------------------------------------------------
# 反爬四件套领取（假会话）
# ---------------------------------------------------------------------------


async def test_fetch_spi_buvid() -> None:
    session = FakeSession(
        [FakeResponse({"code": 0, "data": {"b_3": "b3", "b_4": "b4"}})]
    )
    assert await api.fetch_spi_buvid(session) == ("b3", "b4")


async def test_fetch_spi_buvid_missing_fields_raises() -> None:
    session = FakeSession([FakeResponse({"code": 0, "data": {"b_3": "b3"}})])
    with pytest.raises(ValueError):
        await api.fetch_spi_buvid(session)


async def test_gen_bili_ticket() -> None:
    session = FakeSession([FakeResponse({"code": 0, "data": {"ticket": "tk-1"}})])
    assert await api.gen_bili_ticket(session, csrf="csrf1") == "tk-1"
    assert session.calls[0][0] == "POST"


async def test_gen_bili_ticket_business_error() -> None:
    session = FakeSession([FakeResponse({"code": -352, "message": "风控"})])
    with pytest.raises(RuntimeError):
        await api.gen_bili_ticket(session)


async def test_fetch_b_nut_from_set_cookie() -> None:
    session = FakeSession(
        [
            FakeResponse(
                {"code": 0},
                headers={"Set-Cookie": ["buvid3=x; Path=/", "b_nut=1700111; Path=/"]},
            )
        ]
    )
    assert await api.fetch_b_nut(session) == "1700111"


async def test_fetch_b_nut_falls_back_to_timestamp() -> None:
    session = FakeSession([FakeResponse({"code": 0}, headers={})])
    value = await api.fetch_b_nut(session)
    assert value.isdigit()


async def test_apply_and_reset_anti_spider_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()
    _seed_anti_spider(adapter)
    session = FakeSession()
    _use_session(monkeypatch, adapter, session)
    adapter._session = session

    await adapter._ensure_anti_spider()
    merged = session.headers["Cookie"]
    assert "SESSDATA=fake" in merged
    assert "buvid4=buvid4-seeded" in merged
    assert "b_nut=1700000000" in merged

    adapter._reset_anti_spider_fingerprint()
    assert session.headers["Cookie"] == "SESSDATA=fake; bili_jct=csrf"
    assert adapter._buvid3 is None and adapter._bili_ticket is None


# ---------------------------------------------------------------------------
# 数据模型与静态工具
# ---------------------------------------------------------------------------


def test_video_meta_to_dict_serializes_datetime() -> None:
    meta = api.VideoMeta(
        platform="bilibili",
        video_id="BV1xx411c7mD",
        title="t",
        author_name="a",
        author_id="42",
        published_at=api.BilibiliAdapter._to_datetime(1700000000),
    )
    doc = meta.to_dict()
    assert doc["published_at"].startswith("2023-11-14")
    assert doc["video_id"] == "BV1xx411c7mD"


def test_static_helpers() -> None:
    assert api.BilibiliAdapter._clean_title("<em>你好</em>&amp;世界") == "你好&世界"
    assert api.BilibiliAdapter._parse_duration("3:45") == 225.0
    assert api.BilibiliAdapter._parse_duration("1:02:03") == 3723.0
    assert api.BilibiliAdapter._parse_duration(120) == 120.0
    assert api.BilibiliAdapter._parse_duration("abc") == 0.0
    assert api.BilibiliAdapter._parse_duration(None) == 0.0
    assert api.BilibiliAdapter._fix_url("//i0.hdslb.com/x.jpg").startswith("https://")
    assert api.BilibiliAdapter._fix_url("https://a/b") == "https://a/b"
    assert api.BilibiliAdapter._to_datetime(None) is None


def test_select_best_subtitle_priority() -> None:
    official = {"lan": "zh-CN", "subtitle_url": "u1"}
    ai = {"lan": "ai-zh", "subtitle_url": "u2"}
    en = {"lan": "en-US", "subtitle_url": "u3"}
    assert api.BilibiliAdapter._select_best_subtitle([ai, official, en]) is official
    assert api.BilibiliAdapter._select_best_subtitle([ai, en]) is ai
    assert api.BilibiliAdapter._select_best_subtitle([en]) is en
    assert api.BilibiliAdapter._select_best_subtitle([]) is None


def test_adapter_alias_and_transport_validation() -> None:
    assert api.BilibiliAPIAdapter is api.BilibiliAdapter
    with pytest.raises(ValueError):
        api.BilibiliAdapter(transport="curl_cffi")


# ---------------------------------------------------------------------------
# 关键词搜索 / 视频信息 / 统计
# ---------------------------------------------------------------------------


async def test_search_videos_parses_items(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()
    captured: list[tuple[str, dict]] = []

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        captured.append((api_url, params))
        return {
            "code": 0,
            "data": {
                "result": [
                    {
                        "bvid": "BV1xx411c7mD",
                        "title": '<em class="keyword">测试</em>&amp;视频',
                        "author": "UP甲",
                        "mid": 42,
                        "play": 1000,
                        "like": 50,
                        "review": 3,
                        "duration": "3:45",
                        "pubdate": 1700000000,
                        "tag": "标签A, 标签B",
                        "pic": "//i0.hdslb.com/x.jpg",
                        "description": "简介",
                        "is_pay": 0,
                    },
                    {"bvid": "", "title": "无 BV 号条目"},
                ]
            },
        }

    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)
    videos = await adapter.search_videos("测试关键词", max_results=5)

    assert len(videos) == 1
    video = videos[0]
    assert video.video_id == "BV1xx411c7mD"
    assert video.title == "测试&视频"
    assert video.author_name == "UP甲"
    assert video.views == 1000 and video.likes == 50 and video.comments == 3
    assert video.duration == 225.0
    assert video.tags == ["标签A", "标签B"]
    assert video.thumbnail_url == "https://i0.hdslb.com/x.jpg"
    assert video.url == "https://www.bilibili.com/video/BV1xx411c7mD"
    assert video.is_paid is False
    assert captured[0][1]["search_type"] == "video"
    assert captured[0][1]["page_size"] == 5


async def test_search_videos_marks_paid(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        return {
            "code": 0,
            "data": {"result": [{"bvid": "BV1xx411c7mD", "is_charge_video": 1}]},
        }

    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)
    videos = await adapter.search_videos("k")
    assert videos[0].is_paid is True


async def test_get_video_info_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_raw(bvid: str) -> dict:
        return {
            "bvid": "BV1xx411c7mD",
            "title": "标题",
            "owner": {"name": "UP甲", "mid": 42},
            "stat": {"view": 100, "like": 10, "reply": 5},
            "duration": 300,
            "pubdate": 1700000000,
            "tags": [{"tag_name": "T1"}, "bad"],
            "pic": "//i0.hdslb.com/p.jpg",
            "desc": "简介",
            "pages": [{}, {}],
            "ugc_season": {"is_pay_season": True},
        }

    monkeypatch.setattr(adapter, "_fetch_video_raw", _fake_raw)
    info = await adapter.get_video_info("BV1xx411c7mD")
    assert info.author_name == "UP甲" and info.author_id == "42"
    assert info.views == 100 and info.likes == 10 and info.comments == 5
    assert info.duration == 300.0
    assert info.tags == ["T1"]
    assert info.pages_count == 2
    assert info.has_ugc_season is True
    assert info.is_paid is True


async def test_get_fans_count(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_json(url: str, **kwargs: Any) -> dict:
        return {"code": 0, "data": {"follower": 1234}}

    monkeypatch.setattr(adapter, "_get_json", _fake_json)
    assert await adapter.get_fans_count("42") == 1234


async def test_get_fans_count_missing_field_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_json(url: str, **kwargs: Any) -> dict:
        return {"code": 0, "data": {}}

    monkeypatch.setattr(adapter, "_get_json", _fake_json)
    with pytest.raises(api.BilibiliAdapterError):
        await adapter.get_fans_count("42")


async def test_get_fans_count_invalid_mid_raises() -> None:
    adapter = _make_adapter()
    with pytest.raises(api.BilibiliAdapterError):
        await adapter.get_fans_count("abc")


async def test_get_author_info_merges_two_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        return {
            "code": 0,
            "data": {"name": "UP甲", "archive_count": 9, "sign": "签名", "level": 6},
        }

    async def _fake_json(url: str, **kwargs: Any) -> dict:
        return {"code": 0, "data": {"follower": 888}}

    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)
    monkeypatch.setattr(adapter, "_get_json", _fake_json)
    info = await adapter.get_author_info("42")
    assert info.name == "UP甲"
    assert info.fans == 888
    assert info.videos == 9
    assert info.level == 6


async def test_get_videos_stat_batch_skips_known_and_survives_failure() -> None:
    adapter = _make_adapter()
    requested: list[str] = []

    async def _fake_stat(bvid: str) -> api.VideoStat:
        requested.append(bvid)
        if bvid == "BVbad":
            raise api.BilibiliAdapterError("boom")
        return api.VideoStat(bvid=bvid, views=7, likes=1)

    adapter.get_video_stat = _fake_stat  # type: ignore[method-assign]
    known = {"BVknown": api.VideoStat(bvid="BVknown", views=99)}
    stats = await adapter.get_videos_stat_batch(
        ["BVbad", "BVok", "BVok", "", "BVknown"], known_stats=known
    )

    assert "BVbad" not in stats
    assert stats["BVok"].views == 7
    assert stats["BVknown"].views == 99
    assert requested == ["BVbad", "BVok"]  # 去重 + 已有数据不发请求


# ---------------------------------------------------------------------------
# 字幕
# ---------------------------------------------------------------------------


def _subtitle_player_payload(lan: str, url: str) -> dict:
    return {
        "code": 0,
        "data": {"subtitle": {"subtitles": [{"lan": lan, "subtitle_url": url}]}},
    }


async def test_get_subtitle_success(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_raw(bvid: str) -> dict:
        return {"aid": 111, "cid": 222, "duration": 120}

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        return _subtitle_player_payload("zh-CN", "//i0.hdslb.com/sub.json")

    session = FakeSession(
        [
            FakeResponse(
                {
                    "body": [
                        {"from": 0, "to": 3.5, "content": " 第一句 "},
                        {"from": 3.5, "to": 118, "content": "第二句"},
                        {"from": 118, "to": 120, "content": "   "},
                        "bad-item",
                        {"content": "缺字段"},
                    ]
                }
            )
        ]
    )
    monkeypatch.setattr(adapter, "_fetch_video_raw", _fake_raw)
    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)
    _use_session(monkeypatch, adapter, session)

    segments = await adapter.get_subtitle("BV1xx411c7mD")
    assert segments is not None
    assert [s.text for s in segments] == ["第一句", "第二句", "缺字段"]
    assert segments[0].start == 0.0 and segments[0].end == 3.5
    assert segments[0].aid == "111" and segments[0].cid == "222"
    assert segments[0].subtitle_url == "https://i0.hdslb.com/sub.json"


async def test_get_subtitle_missing_aid_cid_skips_request(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()
    called: list[str] = []

    async def _fake_raw(bvid: str) -> dict:
        return {"aid": 0, "cid": 0, "duration": 100}

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        called.append(api_url)
        return {}

    monkeypatch.setattr(adapter, "_fetch_video_raw", _fake_raw)
    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)
    assert await adapter.get_subtitle("BV1xx411c7mD") is None
    assert called == []


async def test_get_subtitle_mismatch_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_raw(bvid: str) -> dict:
        return {"aid": 1, "cid": 2, "duration": 100}

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        return _subtitle_player_payload("zh-CN", "https://i/sub.json")

    session = FakeSession(
        [FakeResponse({"body": [{"from": 0, "to": 300, "content": "别家字幕"}]})]
    )
    monkeypatch.setattr(adapter, "_fetch_video_raw", _fake_raw)
    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)
    _use_session(monkeypatch, adapter, session)

    # 末段 300s vs 视频时长 100s：偏差超 15% 且超 10s -> 判定错绑
    assert await adapter.get_subtitle("BV1xx411c7mD") is None


async def test_get_subtitle_dirty_duration_skips_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_raw(bvid: str) -> dict:
        return {"aid": 1, "cid": 2, "duration": 0}

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        return _subtitle_player_payload("zh-CN", "https://i/sub.json")

    session = FakeSession(
        [FakeResponse({"body": [{"from": 0, "to": 300, "content": "正常字幕"}]})]
    )
    monkeypatch.setattr(adapter, "_fetch_video_raw", _fake_raw)
    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)
    _use_session(monkeypatch, adapter, session)

    segments = await adapter.get_subtitle("BV1xx411c7mD")
    assert segments is not None and segments[0].text == "正常字幕"


async def test_get_subtitle_falls_back_to_player_v2(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()
    fallback_urls: list[str] = []

    async def _fake_raw(bvid: str) -> dict:
        return {"aid": 1, "cid": 2, "duration": 60}

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        return {"code": 0, "data": {"subtitle": {"subtitles": []}}}

    async def _fake_json(url: str, **kwargs: Any) -> dict:
        fallback_urls.append(url)
        return _subtitle_player_payload("ai-zh", "https://i/ai.json")

    session = FakeSession(
        [FakeResponse({"body": [{"from": 0, "to": 58, "content": "AI 字幕"}]})]
    )
    monkeypatch.setattr(adapter, "_fetch_video_raw", _fake_raw)
    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)
    monkeypatch.setattr(adapter, "_get_json", _fake_json)
    _use_session(monkeypatch, adapter, session)

    segments = await adapter.get_subtitle("BV1xx411c7mD")
    assert segments is not None and segments[0].text == "AI 字幕"
    assert fallback_urls and fallback_urls[0].endswith("/x/player/v2")


async def test_get_subtitle_none_when_no_subtitles(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_raw(bvid: str) -> dict:
        return {"aid": 1, "cid": 2, "duration": 60}

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        return {"code": 0, "data": {"subtitle": {"subtitles": []}}}

    async def _fake_json(url: str, **kwargs: Any) -> dict:
        return {"code": 0, "data": {"subtitle": {"subtitles": []}}}

    monkeypatch.setattr(adapter, "_fetch_video_raw", _fake_raw)
    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)
    monkeypatch.setattr(adapter, "_get_json", _fake_json)
    assert await adapter.get_subtitle("BV1xx411c7mD") is None


# ---------------------------------------------------------------------------
# 音频直链
# ---------------------------------------------------------------------------


def _playurl_payload() -> dict:
    return {
        "code": 0,
        "data": {
            "dash": {
                "audio": [
                    {"id": 30280, "bandwidth": 192000, "baseUrl": "https://a/high.m4s"},
                    {"id": 30216, "bandwidth": 64000, "baseUrl": "https://a/low.m4s"},
                ],
                "video": [
                    {"bandwidth": 500000, "baseUrl": "https://v/high.m4s"},
                    {"bandwidth": 100000, "baseUrl": "https://v/low.m4s"},
                ],
                "duration": 100,
            },
            "timelength": 100000,
        },
    }


async def test_get_download_url_picks_highest_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_raw(bvid: str) -> dict:
        return {"aid": 1, "cid": 2}

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        return _playurl_payload()

    monkeypatch.setattr(adapter, "_fetch_video_raw", _fake_raw)
    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)

    info = await adapter.get_download_url("BV1xx411c7mD")
    assert info.audio_url == "https://a/high.m4s"
    assert info.video_url == "https://v/high.m4s"
    assert info.duration == 100
    assert "User-Agent" in info.headers and "Referer" in info.headers


async def test_get_download_url_lowest_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_raw(bvid: str) -> dict:
        return {"aid": 1, "cid": 2}

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        return _playurl_payload()

    monkeypatch.setattr(adapter, "_fetch_video_raw", _fake_raw)
    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)
    info = await adapter.get_download_url("BV1xx411c7mD", audio_tier="lowest")
    assert info.audio_url == "https://a/low.m4s"


async def test_get_download_url_duration_falls_back_to_timelength(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _make_adapter()

    async def _fake_raw(bvid: str) -> dict:
        return {"aid": 1, "cid": 2}

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        payload = _playurl_payload()
        payload["data"]["dash"].pop("duration")
        payload["data"]["timelength"] = 123000
        return payload

    monkeypatch.setattr(adapter, "_fetch_video_raw", _fake_raw)
    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)
    info = await adapter.get_download_url("BV1xx411c7mD")
    assert info.duration == 123


async def test_get_download_url_invalid_tier() -> None:
    adapter = _make_adapter()
    with pytest.raises(ValueError):
        await adapter.get_download_url("BV1xx411c7mD", audio_tier="middle")


async def test_get_download_url_without_dash_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_raw(bvid: str) -> dict:
        return {"aid": 1, "cid": 2}

    async def _fake_wbi_get(api_url: str, params: dict, *, extra_headers=None) -> dict:
        return {"code": 0, "data": {}}

    monkeypatch.setattr(adapter, "_fetch_video_raw", _fake_raw)
    monkeypatch.setattr(adapter, "_wbi_get", _fake_wbi_get)
    with pytest.raises(api.BilibiliAdapterError):
        await adapter.get_download_url("BV1xx411c7mD")


async def test_get_download_url_missing_cid_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()

    async def _fake_raw(bvid: str) -> dict:
        return {"aid": 1, "cid": 0}

    monkeypatch.setattr(adapter, "_fetch_video_raw", _fake_raw)
    with pytest.raises(api.BilibiliAdapterError):
        await adapter.get_download_url("BV1xx411c7mD")


# ---------------------------------------------------------------------------
# 风控重试 / 代理与凭证轮换
# ---------------------------------------------------------------------------


async def test_get_json_retries_risk_control_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _make_adapter()
    _seed_anti_spider(adapter)
    session = FakeSession(
        [FakeResponse({"code": -412}), FakeResponse({"code": 0, "data": {"ok": 1}})]
    )
    _use_session(monkeypatch, adapter, session)

    data = await adapter._get_json("https://api.bilibili.com/x/test")
    assert data == {"code": 0, "data": {"ok": 1}}
    assert len(session.calls) == 2


async def test_get_json_retries_http_412(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()
    _seed_anti_spider(adapter)
    session = FakeSession(
        [FakeResponse(None, status=412), FakeResponse({"code": 0, "data": {"ok": 2}})]
    )
    _use_session(monkeypatch, adapter, session)

    data = await adapter._get_json("https://api.bilibili.com/x/test")
    assert data["data"]["ok"] == 2


async def test_get_json_retries_soft_risk_v_voucher(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()
    _seed_anti_spider(adapter)
    session = FakeSession(
        [
            FakeResponse({"code": 0, "data": {"v_voucher": "voucher-1"}}),
            FakeResponse({"code": 0, "data": {"ok": 3}}),
        ]
    )
    _use_session(monkeypatch, adapter, session)

    data = await adapter._get_json("https://api.bilibili.com/x/test")
    assert data["data"]["ok"] == 3


async def test_get_json_exhausted_risk_retries_raises_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _make_adapter(max_risk_retries=1)
    _seed_anti_spider(adapter)
    session = FakeSession([FakeResponse({"code": -352}), FakeResponse({"code": -352})])
    _use_session(monkeypatch, adapter, session)

    with pytest.raises(api.BilibiliAdapterError) as excinfo:
        await adapter._get_json("https://api.bilibili.com/x/test")
    assert excinfo.value.code == -352


async def test_get_json_network_error_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()
    _seed_anti_spider(adapter)
    session = FakeSession(
        [FakeResponse(None, status=503), FakeResponse({"code": 0, "data": {"ok": 4}})]
    )
    _use_session(monkeypatch, adapter, session)

    data = await adapter._get_json("https://api.bilibili.com/x/test")
    assert data["data"]["ok"] == 4


async def test_get_json_non_risk_business_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()
    _seed_anti_spider(adapter)
    session = FakeSession([FakeResponse({"code": -404, "message": "啥都不存在"})])
    _use_session(monkeypatch, adapter, session)

    with pytest.raises(api.BilibiliAdapterError) as excinfo:
        await adapter._get_json("https://api.bilibili.com/x/test")
    assert "-404" in str(excinfo.value)
    assert len(session.calls) == 1  # 非风控错误不重试


async def test_wbi_get_refreshes_keys_on_risk_code(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _make_adapter()
    calls: list[str] = []
    keys_fetched: list[int] = []

    async def _fake_get_json(url: str, **kwargs: Any) -> dict:
        calls.append(url)
        if len(calls) == 1:
            raise api.BilibiliAdapterError("风控", code=-403)
        return {"code": 0, "data": {"ok": 5}}

    async def _fake_keys() -> api.WbiKeys:
        keys_fetched.append(1)
        return api.WbiKeys(img_key="a" * 32, sub_key="b" * 32)

    monkeypatch.setattr(adapter, "_get_json", _fake_get_json)
    monkeypatch.setattr(adapter, "_get_wbi_keys", _fake_keys)

    data = await adapter._wbi_get("https://api.bilibili.com/x/test", {"k": "v"})
    assert data["data"]["ok"] == 5
    assert len(calls) == 2 and len(keys_fetched) == 2


async def test_rotate_proxy_static_and_dynamic() -> None:
    static = _make_adapter(proxy="http://static-proxy:1")
    assert await static._rotate_proxy(None) == "http://static-proxy:1"

    discarded: list[str] = []

    async def _provider() -> str:
        return f"http://dynamic-{len(discarded)}:2"

    async def _on_failed(proxy: str) -> None:
        discarded.append(proxy)

    dynamic = _make_adapter(proxy_provider=_provider, on_proxy_failed=_on_failed)
    first = await dynamic._rotate_proxy(None)
    assert first == "http://dynamic-0:2"
    second = await dynamic._rotate_proxy(first)
    assert second == "http://dynamic-1:2"
    assert discarded == [first]

    plain = _make_adapter()
    assert await plain._rotate_proxy(None) is None


async def test_rotate_credential_updates_cookie() -> None:
    async def _provider() -> str:
        return "SESSDATA=new"

    adapter = _make_adapter(credential_provider=_provider)
    session = FakeSession()
    adapter._session = session
    await adapter._rotate_credential()
    assert adapter.cookie == "SESSDATA=new"


async def test_rotate_credential_degrades_on_error() -> None:
    async def _provider() -> str:
        raise RuntimeError("池挂了")

    adapter = _make_adapter(credential_provider=_provider)
    await adapter._rotate_credential()
    assert adapter.cookie == "SESSDATA=fake; bili_jct=csrf"


# ---------------------------------------------------------------------------
# 登录态校验（nav）
# ---------------------------------------------------------------------------


async def test_probe_nav_success() -> None:
    session = FakeSession(
        [FakeResponse({"code": 0, "data": {"isLogin": True, "uname": "某同学", "mid": 7}})]
    )
    status = await api._probe_nav(session, "SESSDATA=fake")
    assert status.ok is True
    assert status.uname == "某同学" and status.mid == 7
    assert session.calls[0][2]["headers"]["Cookie"] == "SESSDATA=fake"


async def test_probe_nav_not_logged_in() -> None:
    session = FakeSession(
        [FakeResponse({"code": -101, "data": {"isLogin": False}})]
    )
    status = await api._probe_nav(session, "SESSDATA=expired")
    assert status.ok is False
    assert "未登录" in status.reason


async def test_check_login_network_error_is_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(session: Any, cookie: str) -> api.LoginStatus:
        raise RuntimeError("连不上了")

    monkeypatch.setattr(api, "_probe_nav", _boom)
    status = await api.check_login("SESSDATA=fake")
    assert status.ok is False
    assert status.reason.startswith("请求失败")


def test_risk_control_codes_include_known_codes() -> None:
    """风控码集合是重试逻辑的根，确认几个已知码还在。"""
    assert -412 in api.RISK_CONTROL_CODES
    assert -352 in api.RISK_CONTROL_CODES
    assert 412 in api.RISK_CONTROL_CODES
