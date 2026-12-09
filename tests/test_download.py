"""下载模块测试：全 mock，零网络请求、零付费调用。

真实网络、真实 B 站接口、真实凭证一律不碰：直链流下载打桩 aiohttp 会话，
yt-dlp 用假模块注入 ``sys.modules``，ffmpeg 用 monkeypatch 替身。
"""

from __future__ import annotations

import logging
import sys
import types
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from bili_tools.download import bilibili_download, cli, downloader
from bili_tools.download.downloader import (
    AudioDownloadResult,
    DownloadTarget,
    VideoDownloadResult,
    direct_total_timeout,
    download_audio,
    download_video,
    extract_bvid,
    is_permanent_failure,
    sanitize_duration,
    video_url,
)

# ---------------------------------------------------------------------------
# 打桩工具
# ---------------------------------------------------------------------------


class FakeResponse:
    """假 aiohttp 响应：按块吐出预设字节。"""

    def __init__(self, chunks: list[bytes], status: int = 200, content_type: str = "audio/mp4"):
        self._chunks = chunks
        self.status = status
        self.content_type = content_type
        self.headers: dict[str, str] = {"Content-Type": content_type}

        class _Content:
            def __init__(self, chunks_: list[bytes]) -> None:
                self._chunks = chunks_

            async def iter_chunked(self, _size: int):
                for chunk in self._chunks:
                    yield chunk

        self.content = _Content(chunks)

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        return None


class FakeSession:
    """假 aiohttp 会话：``get()`` 返回预设响应。"""

    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.requests: list[dict[str, Any]] = []

    def get(self, url: str, *, headers=None, timeout=None, proxy=None):
        self.requests.append({"url": url, "headers": dict(headers or {})})
        return self.response

    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        return None


@contextmanager
def fake_stream(monkeypatch, chunks: list[bytes] | None = None, **kwargs):
    """把 aiohttp 会话替换成假会话，返回会话对象供断言。"""
    session = FakeSession(FakeResponse(chunks or [b"\x00" * 32], **kwargs))
    monkeypatch.setattr(downloader.aiohttp, "ClientSession", lambda *a, **k: session)
    yield session


def fake_adapter(audio_url: str = "https://example.invalid/audio.m4a", duration: float = 90.0):
    """假适配器：返回直链信息，不需要任何网络。"""

    class _Info:
        def __init__(self) -> None:
            self.audio_url = audio_url
            self.headers = {"Referer": "https://www.bilibili.com"}
            self.duration = duration

    class _Adapter:
        def __init__(self) -> None:
            self.bvids: list[str] = []
            self.closed = False
            self.kwargs: list[dict[str, Any]] = []

        async def get_download_url(self, bvid: str, **kwargs: Any):
            self.bvids.append(bvid)
            self.kwargs.append(kwargs)
            return _Info()

        async def close(self) -> None:
            self.closed = True

    return _Adapter()


@contextmanager
def fake_yt_dlp(monkeypatch, out_name: str = "BV1xx411c7mD.webm", info: dict | None = None):
    """把假 yt-dlp 模块塞进 ``sys.modules``，避免真依赖与真网络。"""
    captured: dict[str, Any] = {}

    class _YDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            captured["opts"] = opts

        def __enter__(self) -> "_YDL":
            return self

        def __exit__(self, *exc_info: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            template = captured["opts"]["outtmpl"]
            path = Path(str(template).replace("%(id)s", Path(out_name).stem).replace(
                "%(ext)s", Path(out_name).suffix.lstrip(".")
            ))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fake-audio-bytes")
            payload = {"id": Path(out_name).stem, "duration": 120, "url": url}
            payload.update(info or {})
            captured["info"] = payload
            return payload

    module = types.ModuleType("yt_dlp")
    module.YoutubeDL = _YDL  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yt_dlp", module)
    yield captured


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


def test_extract_bvid_supports_urls_and_bare_ids():
    assert extract_bvid("BV1xx411c7mD") == "BV1xx411c7mD"
    assert extract_bvid("https://www.bilibili.com/video/BV1xx411c7mD?p=2&t=30") == "BV1xx411c7mD"
    assert extract_bvid("https://b23.tv/BV1xx411c7mD") == "BV1xx411c7mD"
    assert extract_bvid("https://www.bilibili.com/read/cv123") is None
    assert extract_bvid("") is None


def test_video_url_normalizes_id_and_url():
    assert video_url("BV1xx411c7mD") == "https://www.bilibili.com/video/BV1xx411c7mD"
    assert video_url("https://www.bilibili.com/video/BV1xx411c7mD") == (
        "https://www.bilibili.com/video/BV1xx411c7mD"
    )


def test_sanitize_duration_rejects_invalid():
    assert sanitize_duration(90) == 90.0
    assert sanitize_duration("90.5") == 90.5
    assert sanitize_duration(None) is None
    assert sanitize_duration("不是数") is None
    assert sanitize_duration(float("nan")) is None
    assert sanitize_duration(float("inf")) is None
    assert sanitize_duration(-3) is None


def test_direct_total_timeout_scales_with_duration():
    assert direct_total_timeout(None) == 300.0
    assert direct_total_timeout(30) == 300.0  # 下限 300 秒
    assert direct_total_timeout(600) == 1320.0
    assert direct_total_timeout(99999) == 1800.0  # 封顶 30 分钟


def test_is_permanent_failure_matches_markers():
    markers = ["视频已删除", "-404"]
    assert is_permanent_failure("永久失败: 视频已删除", markers) is True
    assert is_permanent_failure("网络抖动", markers) is False
    assert is_permanent_failure(None, markers) is False


# ---------------------------------------------------------------------------
# 直链音频路径
# ---------------------------------------------------------------------------


def test_download_audio_via_direct_skips_transcode_when_format_matches(tmp_path: Path, monkeypatch):
    adapter = fake_adapter(audio_url="https://example.invalid/a.m4a")
    with fake_stream(monkeypatch, [b"audio-bytes-1", b"audio-bytes-2"]) as session:
        result = downloader_mod_run_direct(tmp_path, adapter)

    assert result.success is True
    assert result.converted is False
    assert result.local_path is not None and result.local_path.suffix == ".m4a"
    assert result.local_path.read_bytes() == b"audio-bytes-1audio-bytes-2"
    assert result.file_size_bytes == len(b"audio-bytes-1audio-bytes-2")
    assert session.requests[0]["url"] == "https://example.invalid/a.m4a"
    # 适配器给的请求头原样带上（用于绕开下载风控）
    assert session.requests[0]["headers"]["Referer"] == "https://www.bilibili.com"


def downloader_mod_run_direct(tmp_path: Path, adapter: Any) -> AudioDownloadResult:
    """跑一次直链音频下载（走真实编排：适配器 -> 直链 -> 音频）"""
    import asyncio

    async def _url_provider(bvid: str) -> DownloadTarget:
        info = await adapter.get_download_url(bvid)
        return DownloadTarget(
            url=info.audio_url, headers=dict(info.headers), duration=info.duration
        )

    async def _run() -> AudioDownloadResult:
        return await download_audio(
            "https://www.bilibili.com/video/BV1xx411c7mD",
            tmp_path,
            audio_format="m4a",
            url_provider=_url_provider,
        )

    return asyncio.run(_run())


def test_download_audio_via_direct_converts_when_ffmpeg_available(tmp_path: Path, monkeypatch):
    calls: list[tuple[Path, Path]] = []

    def fake_convert(input_path: Path, output_path: Path, ffmpeg_path: str = "ffmpeg") -> None:
        calls.append((input_path, output_path))
        output_path.write_bytes(b"converted")

    monkeypatch.setattr(downloader, "convert_with_ffmpeg", fake_convert)
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda path="ffmpeg": True)

    with fake_stream(monkeypatch, [b"webm-bytes"]):
        result = downloader_mod_run_direct(
            tmp_path, fake_adapter(audio_url="https://example.invalid/a.webm")
        )

    assert result.success is True
    assert result.converted is True
    assert result.local_path is not None and result.local_path.suffix == ".m4a"
    assert result.local_path.read_bytes() == b"converted"
    assert len(calls) == 1


def test_download_audio_without_ffmpeg_keeps_original_and_reports(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda path="ffmpeg": False)

    with fake_stream(monkeypatch, [b"webm-bytes"]):
        result = downloader_mod_run_direct(
            tmp_path, fake_adapter(audio_url="https://example.invalid/a.webm")
        )

    assert result.success is True
    assert result.converted is False
    assert "ffmpeg" in result.note  # 缺 ffmpeg 时如实告知，不静默
    assert result.local_path is not None
    assert result.local_path.read_bytes() == b"webm-bytes"


def test_download_audio_raw_is_target_format_has_no_notice(tmp_path: Path, monkeypatch):
    """原始流已是 m4a：不转码也不出「未转码」提示（没有降级就不必报警）。"""
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda path="ffmpeg": False)

    with fake_stream(monkeypatch, [b"m4a-bytes"]):
        result = downloader_mod_run_direct(tmp_path, fake_adapter())

    assert result.success is True
    assert result.converted is False
    assert result.note == ""
    assert result.local_path is not None and result.local_path.suffix == ".m4a"


def test_download_audio_raw_m4s_when_no_ffmpeg_explains(tmp_path: Path, monkeypatch):
    """B 站直链原始流是 m4s：缺 ffmpeg 时保留并说明分片流的可用性问题。"""
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda path="ffmpeg": False)

    with fake_stream(monkeypatch, [b"m4s-bytes"]):
        result = downloader_mod_run_direct(
            tmp_path, fake_adapter(audio_url="https://example.invalid/a.m4s")
        )
    assert result.success is True
    assert result.local_path is not None and result.local_path.suffix == ".m4s"
    assert "m4s" in result.note and "ffmpeg" in result.note


def test_download_audio_direct_permanent_failure_is_terminal(tmp_path: Path, monkeypatch):
    with fake_stream(monkeypatch, [], status=404, content_type="text/plain"):
        result = downloader_mod_run_direct(tmp_path, fake_adapter())

    assert result.success is False
    assert "永久失败" in (result.error or "")


def test_download_audio_direct_html_interstitial_falls_back(tmp_path: Path, monkeypatch, caplog):
    """200 但返回网页（风控拦截页）不能被当成功，要能降级 yt-dlp。"""
    fake_downloader_fails(monkeypatch)

    with caplog.at_level(logging.DEBUG, logger="bili_tools.download.downloader"):
        with fake_stream(monkeypatch, [b"<html>risk</html>"], content_type="text/html"):
            result = downloader_mod_run_direct(tmp_path, fake_adapter())

    assert result.success is False
    assert "下载失败" in (result.error or "")  # 用户侧是人话
    assert "fake-ytdlp-failure" not in (result.error or "")  # 英文原文不糊到用户脸上
    assert "fake-ytdlp-failure" in caplog.text  # 确实降级到了备胎路径（原文在 DEBUG 日志里）
    assert not list(tmp_path.glob("*.m4a"))  # 拦截页内容没被当音频写盘


def fake_downloader_fails(monkeypatch, message: str = "fake-ytdlp-failure") -> None:
    """把假 yt-dlp 塞进 sys.modules，并让它在下载时报错（防真网络）。"""
    class _YDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = opts

        def __enter__(self) -> "_YDL":
            return self

        def __exit__(self, *exc_info: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            raise RuntimeError(message)

    module = types.ModuleType("yt_dlp")
    module.YoutubeDL = _YDL  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yt_dlp", module)


# ---------------------------------------------------------------------------
# yt-dlp 备胎路径
# ---------------------------------------------------------------------------


def test_download_audio_falls_back_to_ytdlp(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda path="ffmpeg": True)

    def fake_convert(input_path: Path, output_path: Path, ffmpeg_path: str = "ffmpeg") -> None:
        output_path.write_bytes(input_path.read_bytes())

    monkeypatch.setattr(downloader, "convert_with_ffmpeg", fake_convert)

    with fake_yt_dlp(monkeypatch, "BV1xx411c7mD.webm") as captured:
        result = run(
            download_audio(
                "https://www.bilibili.com/video/BV1xx411c7mD",
                tmp_path,
                audio_format="m4a",
            )
        )

    assert result.success is True
    assert result.local_path is not None
    assert result.local_path.name == "BV1xx411c7mD.m4a"
    assert result.duration == 120.0
    opts = captured["opts"]
    assert opts["noplaylist"] is True  # 不误下整个合集
    assert opts["cookie"] is None  # 未传凭证时不设 cookie
    assert "User-Agent" in opts["headers"]


def test_download_audio_fallback_missing_ytdlp_reports_clear_error(tmp_path: Path, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any):
        if name == "yt_dlp":
            raise ImportError("No module named 'yt_dlp'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.delitem(sys.modules, "yt_dlp", raising=False)

    result = run(download_audio("BV1xx411c7mD", tmp_path))

    assert result.success is False
    assert "yt-dlp" in (result.error or "")  # 缺哪个组件要说清
    assert "pip install -e ." in (result.error or "")  # 并给可执行的修复命令


def test_download_video_writes_file(tmp_path: Path, monkeypatch):
    with fake_yt_dlp(monkeypatch, "BV1xx411c7mD.mp4"):
        result = run(download_video("BV1xx411c7mD", tmp_path))

    assert result.success is True
    assert result.local_path is not None
    assert result.local_path.name == "BV1xx411c7mD.mp4"
    assert result.file_size_bytes > 0


# ---------------------------------------------------------------------------
# B 站接线
# ---------------------------------------------------------------------------


def run(coro):
    import asyncio

    return asyncio.run(coro)


def test_download_to_dir_uses_direct_link_then_adapter_closed(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda path="ffmpeg": False)
    adapter = fake_adapter()

    with fake_stream(monkeypatch, [b"m4a-bytes"]):
        result = run(
            bilibili_download.download_to_dir(
                "BV1xx411c7mD", tmp_path, audio_only=True, adapter=adapter
            )
        )

    assert isinstance(result, AudioDownloadResult)
    assert result.success is True
    assert adapter.bvids == ["BV1xx411c7mD"]  # 直链按 bvid 取
    assert adapter.kwargs == [{"audio_tier": "lowest"}]  # 转写场景取最低码率档
    assert adapter.closed is False  # 注入的适配器不由本函数关闭


def test_download_to_dir_closes_self_created_adapter(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda path="ffmpeg": False)
    adapter = fake_adapter()
    monkeypatch.setattr(bilibili_download, "create_bilibili_adapter", lambda cookie: adapter)

    with fake_stream(monkeypatch, [b"m4a-bytes"]):
        result = run(bilibili_download.download_to_dir("BV1xx411c7mD", tmp_path, audio_only=True))

    assert result.success is True
    assert adapter.closed is True  # 自建的适配器用完即关


def test_download_to_dir_skips_direct_link_when_disabled(tmp_path: Path, monkeypatch):
    with fake_yt_dlp(monkeypatch, "BV1xx411c7mD.webm"):
        monkeypatch.setattr(downloader, "ffmpeg_available", lambda path="ffmpeg": False)
        result = run(
            bilibili_download.download_to_dir(
                "BV1xx411c7mD", tmp_path, audio_only=True, use_direct_link=False
            )
        )

    assert result.success is True
    assert "yt-dlp" not in (result.error or "")


def test_get_audio_direct_url_falls_back_without_audio_tier(tmp_path: Path, monkeypatch):
    """适配器不认 audio_tier 参数时应回退默认档，不把下载打断。"""

    class OldAdapter:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def get_download_url(self, bvid: str, audio_tier: str = "") -> Any:
            # 旧副本签名带默认值但忽略该参数（模拟真实旧实现）
            self.calls.append((bvid, {"audio_tier": audio_tier}))

            class _Info:
                audio_url = "https://example.invalid/x.m4a"
                headers: dict[str, str] = {}
                duration = 10

            return _Info()

    adapter = OldAdapter()
    info = run(bilibili_download._get_audio_direct_url(adapter, "BV1xx411c7mD"))
    assert info.audio_url.endswith(".m4a")


def test_create_download_fn_signature_matches_contract(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda path="ffmpeg": False)
    adapter = fake_adapter()
    download_fn = bilibili_download.create_bilibili_download_fn(adapter)

    with fake_stream(monkeypatch, [b"m4a-bytes"]):
        result = run(download_fn("https://www.bilibili.com/video/BV1xx411c7mD", tmp_path))

    assert result.success is True
    assert adapter.bvids == ["BV1xx411c7mD"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_parser_defaults():
    parser = cli.build_parser()
    args = parser.parse_args(["BV1xx411c7mD"])

    assert args.video == "BV1xx411c7mD"
    assert args.audio_only is False
    assert args.full_video is False
    assert args.audio_format == "m4a"
    assert args.output == "."
    assert args.no_cookie is False
    assert args.no_direct_link is False

    # --audio-only 与 --full-video 互斥（同时指定应当报错退出）
    try:
        parser.parse_args(["BV1xx411c7mD", "--audio-only", "--full-video"])
    except SystemExit:
        pass
    else:
        raise AssertionError("--audio-only 与 --full-video 同时指定应报错")


def test_cli_default_downloads_full_video_and_passes_dirs(tmp_path: Path, monkeypatch, capsys):
    captured: dict[str, Any] = {}

    async def fake_download_to_dir(video, output_dir, **kwargs):
        captured["video"] = video
        captured["output_dir"] = Path(output_dir)
        captured.update(kwargs)
        return VideoDownloadResult(
            success=True,
            local_path=tmp_path / "BV1xx411c7mD.mp4",
            file_size_bytes=456,
            duration=120.0,
        )

    monkeypatch.setattr(cli, "download_to_dir", fake_download_to_dir)
    monkeypatch.setattr(cli, "_acquire_cookie", lambda credentials_file: "")

    code = cli.main(["BV1xx411c7mD", "-o", str(tmp_path)])
    out = capsys.readouterr()

    assert code == 0
    assert captured["video"] == "BV1xx411c7mD"
    assert captured["output_dir"] == tmp_path
    assert captured["audio_only"] is False  # 不给 --audio-only 就下整视频
    assert "下载完成" in out.out

    # 显式 --full-video 与默认同义（兼容写法，行为不变）
    assert cli.main(["BV1xx411c7mD", "--full-video", "-o", str(tmp_path)]) == 0
    assert captured["audio_only"] is False


def test_cli_audio_only_flag_extracts_audio(tmp_path: Path, monkeypatch, capsys):
    captured: dict[str, Any] = {}

    async def fake_download_to_dir(video, output_dir, **kwargs):
        captured.update(kwargs)
        return AudioDownloadResult(
            success=True,
            local_path=tmp_path / "BV1xx411c7mD.m4s",
            file_size_bytes=123,
            duration=90.0,
            converted=False,
            note="本机未找到 ffmpeg，已保留原始音频格式",
        )

    monkeypatch.setattr(cli, "download_to_dir", fake_download_to_dir)
    monkeypatch.setattr(cli, "_acquire_cookie", lambda credentials_file: "")

    code = cli.main(["BV1xx411c7mD", "--audio-only", "-o", str(tmp_path)])
    out = capsys.readouterr()

    assert code == 0
    assert captured["audio_only"] is True  # 显式 --audio-only 才抽音频
    assert "ffmpeg" in out.out  # 未转码要如实提示


def test_cli_reports_failure_exit_code(tmp_path: Path, monkeypatch, capsys):
    async def fake_download_to_dir(video, output_dir, **kwargs):
        return AudioDownloadResult(success=False, error="永久失败: HTTP 404 音频流不可用")

    monkeypatch.setattr(cli, "download_to_dir", fake_download_to_dir)
    monkeypatch.setattr(cli, "_acquire_cookie", lambda credentials_file: "")

    code = cli.main(["BV1xx411c7mD", "-o", str(tmp_path)])

    assert code == 1
    assert "下载失败" in capsys.readouterr().err


def test_cli_requires_video_argument(capsys):
    assert cli.main([]) == 1
    assert "usage" in capsys.readouterr().out


def test_cli_no_cookie_skips_credential_lookup(monkeypatch):
    called = {"n": 0}

    def fake_acquire(credentials_file: str) -> str:
        called["n"] += 1
        return ""

    monkeypatch.setattr(cli, "_acquire_cookie", fake_acquire)

    async def fake_download_to_dir(video, output_dir, **kwargs):
        return VideoDownloadResult(success=True, local_path=Path("x.mp4"), file_size_bytes=1)

    monkeypatch.setattr(cli, "download_to_dir", fake_download_to_dir)

    assert cli.main(["BV1xx411c7mD", "--no-cookie"]) == 0
    assert called["n"] == 0


# ---------------------------------------------------------------------------
# 报错转译 / 缺依赖口径 / 日志格式
# ---------------------------------------------------------------------------

# M7 冷启动预演里新手会看到的 yt-dlp 原文（无效 BV）
_YTDLP_INVALID_ID_RAW = (
    "ERROR: 1zzzzzzzzz: An extractor error has occurred. (caused by KeyError('bvid')); "
    "please report this issue on https://github.com/yt-dlp/yt-dlp/issues"
)


def test_humanize_error_maps_invalid_bvid_to_plain_chinese():
    human = downloader.humanize_download_error(f"DownloadError: {_YTDLP_INVALID_ID_RAW}")

    assert human == "这不是有效的 B 站视频编号或链接（BV 号或完整 URL），请检查后重试"
    assert "yt-dlp" not in human and "KeyError" not in human  # 不再让人去 yt-dlp 报 bug


def test_humanize_error_distinguishes_network_and_risk_control():
    network = downloader.humanize_download_error(
        "DownloadError: ERROR: Unable to download webpage: <urlopen error timed out>"
    )
    risk = downloader.humanize_download_error(
        "DownloadError: ERROR: [BiliBili] BV1xx: Unable to download webpage: "
        "HTTP Error 412: Precondition Failed"
    )

    assert "网络" in network
    assert "风控" in risk
    assert network != risk


def test_humanize_error_unknown_case_stays_chinese():
    human = downloader.humanize_download_error("DownloadError: something nobody has seen")

    assert "下载失败" in human
    assert "DownloadError" not in human  # 不回吐英文原文


def test_download_video_invalid_id_reports_human_message(tmp_path: Path, monkeypatch, caplog):
    """无效 BV：用户看到人话，英文原文降级进 DEBUG 日志（排障信息不丢）。"""
    fake_downloader_fails(monkeypatch, _YTDLP_INVALID_ID_RAW)

    with caplog.at_level(logging.DEBUG, logger="bili_tools.download.downloader"):
        result = run(download_video("1zzzzzzzzz", tmp_path))

    assert result.success is False
    assert "这不是有效的 B 站视频编号或链接" in (result.error or "")
    assert "yt-dlp" not in (result.error or "")
    assert "please report this issue" not in (result.error or "")
    assert "KeyError('bvid')" in caplog.text  # 原文在 DEBUG 日志里


def test_download_audio_without_aiohttp_raises_chinese_importerror(tmp_path: Path, monkeypatch):
    """缺 aiohttp：不当成下载失败吞掉，抛中文 ImportError（CLI 统一转 exit 3）。"""
    monkeypatch.setattr(downloader, "aiohttp", None)

    async def _url_provider(bvid: str) -> DownloadTarget:
        return DownloadTarget(url="https://example.invalid/a.m4a", headers={}, duration=10.0)

    with pytest.raises(ImportError) as excinfo:
        run(
            download_audio(
                "https://www.bilibili.com/video/BV1xx411c7mD", tmp_path, url_provider=_url_provider
            )
        )

    assert "aiohttp" in str(excinfo.value)


def test_cli_missing_dependency_exit_3_with_chinese_hint(tmp_path: Path, monkeypatch, capsys):
    async def fake_download_to_dir(*args, **kwargs):
        raise ImportError("No module named 'aiohttp'")

    monkeypatch.setattr(cli, "download_to_dir", fake_download_to_dir)
    monkeypatch.setattr(cli, "_acquire_cookie", lambda credentials_file: "")

    code = cli.main(["BV1xx411c7mD", "-o", str(tmp_path)])
    err = capsys.readouterr().err

    assert code == 3  # 环境缺依赖的退出码（与 transcript 一致）
    assert "组件缺失" in err
    assert "pip install -e ." in err


def test_cli_no_cookie_hint_is_directly_runnable(tmp_path: Path, monkeypatch, capsys):
    async def fake_download_to_dir(video, output_dir, **kwargs):
        return VideoDownloadResult(success=True, local_path=Path("x.mp4"), file_size_bytes=1)

    monkeypatch.setattr(cli, "download_to_dir", fake_download_to_dir)
    monkeypatch.setattr(cli, "_acquire_cookie", lambda credentials_file: "")

    assert cli.main(["BV1xx411c7mD", "-o", str(tmp_path)]) == 0
    err = capsys.readouterr().err

    # 提示必须是可直接敲的完整命令（无 console_scripts，缺 python -m 就是 command not found）
    assert "python -m bili_tools.credit_farm --login-one" in err


def test_cli_log_format_is_uniform_across_clis():
    """四个 CLI 的用户可见日志格式一致：时间戳 + 级别 + 消息。"""
    from bili_tools.credit_farm import __main__ as credit_farm_cli
    from bili_tools.search import cli as search_cli

    assert cli.LOG_FORMAT == search_cli.LOG_FORMAT == credit_farm_cli.LOG_FORMAT
    assert cli.LOG_FORMAT == "%(asctime)s [%(levelname)s] %(message)s"


def test_cli_invalid_bv_reports_human_message(tmp_path: Path, monkeypatch, capsys):
    """M7 复现场景：无效 BV 时命令行只给人话，不再直出 yt-dlp 英文原文。"""
    def fake_run_yt_dlp(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError(_YTDLP_INVALID_ID_RAW)

    monkeypatch.setattr(downloader, "_run_yt_dlp", fake_run_yt_dlp)
    monkeypatch.setattr(cli, "_acquire_cookie", lambda credentials_file: "")

    code = cli.main(["1zzzzzzzzz", "-o", str(tmp_path)])
    captured = capsys.readouterr()

    assert code == 1  # 下载失败（不是环境缺依赖）
    assert "这不是有效的 B 站视频编号或链接（BV 号或完整 URL），请检查后重试" in captured.err
    assert "yt-dlp" not in captured.err and "please report this issue" not in captured.err


def test_cli_missing_aiohttp_on_audio_path_exit_3(tmp_path: Path, monkeypatch, capsys):
    """缺 aiohttp 时跑 --audio-only（要走直链适配器）：中文提示 + exit 3，不抛裸栈。"""
    def fake_create_adapter(cookie: str) -> Any:
        raise ImportError("No module named 'aiohttp'")

    monkeypatch.setattr(bilibili_download, "create_bilibili_adapter", fake_create_adapter)
    monkeypatch.setattr(cli, "_acquire_cookie", lambda credentials_file: "")

    code = cli.main(["BV1xx411c7mD", "--audio-only", "-o", str(tmp_path)])
    err = capsys.readouterr().err

    assert code == 3
    assert "组件缺失" in err and "pip install -e ." in err


def test_ytdlp_own_stderr_output_goes_to_debug(tmp_path: Path, monkeypatch, caplog):
    """yt-dlp 自己往 stderr 打的行（ERROR: ...）也要降 DEBUG，别让用户看到英文。"""
    captured: dict[str, Any] = {}

    class _YDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = opts

        def __enter__(self) -> "_YDL":
            return self

        def __exit__(self, *exc_info: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            captured["logger"] = self.opts.get("logger")
            raise RuntimeError(_YTDLP_INVALID_ID_RAW)

    module = types.ModuleType("yt_dlp")
    module.YoutubeDL = _YDL  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yt_dlp", module)

    run(download_video("1zzzzzzzzz", tmp_path))

    relay = captured["logger"]  # yt-dlp 的输出出口已接上（不接就会直写 stderr）
    assert relay is not None

    with caplog.at_level(logging.DEBUG, logger="bili_tools.download.downloader"):
        relay.error("ERROR: Unsupported URL: https://www.bilibili.com/video/1zzzzzzzzz")

    record = caplog.records[-1]
    assert record.levelno == logging.DEBUG  # 原文只落 DEBUG
    assert "ERROR: Unsupported URL" in record.getMessage()


# ---------------------------------------------------------------------------
# 整视频清晰度（--quality）
# ---------------------------------------------------------------------------


def test_video_format_default_keeps_legacy_360p_video_only():
    assert downloader.video_format_for_quality(None) == downloader.DEFAULT_VIDEO_FORMAT


def test_video_format_for_quality_prefers_h264_with_audio():
    selector = downloader.video_format_for_quality(720)

    first, second, third = selector.split("/")
    assert first == "bv*[height<=720][vcodec^=avc]+ba"  # 先要 H.264 画面加声音
    assert second == "bv*[height<=720]+ba"  # 没有 H.264 退到任意编码
    assert third == "b[height<=720]"  # 再退到单文件流


def test_video_format_rejects_unknown_quality():
    with pytest.raises(ValueError):
        downloader.video_format_for_quality(999)


def test_download_to_dir_quality_merges_to_mp4(tmp_path: Path, monkeypatch):
    with fake_yt_dlp(monkeypatch, "BV1xx411c7mD.mp4") as captured:
        result = run(
            bilibili_download.download_to_dir("BV1xx411c7mD", tmp_path, quality=720)
        )

    assert result.success is True
    assert captured["opts"]["format"] == downloader.video_format_for_quality(720)
    assert captured["opts"]["merge_output_format"] == "mp4"


def test_download_to_dir_without_quality_keeps_legacy_format(tmp_path: Path, monkeypatch):
    with fake_yt_dlp(monkeypatch, "BV1xx411c7mD.mp4") as captured:
        result = run(bilibili_download.download_to_dir("BV1xx411c7mD", tmp_path))

    assert result.success is True
    assert captured["opts"]["format"] == downloader.DEFAULT_VIDEO_FORMAT
    assert "merge_output_format" not in captured["opts"]


def test_cli_quality_flag_is_passed_through(tmp_path: Path, monkeypatch):
    captured: dict[str, Any] = {}

    async def fake_download_to_dir(video, output_dir, **kwargs):
        captured.update(kwargs)
        return VideoDownloadResult(
            success=True, local_path=tmp_path / "BV1xx411c7mD.mp4", file_size_bytes=1
        )

    monkeypatch.setattr(cli, "download_to_dir", fake_download_to_dir)
    monkeypatch.setattr(cli, "_acquire_cookie", lambda credentials_file: "")

    assert cli.main(["BV1xx411c7mD", "--quality", "720", "-o", str(tmp_path)]) == 0
    assert captured["quality"] == 720

    # 只取音频时清晰度不起作用
    assert cli.main(["BV1xx411c7mD", "--audio-only", "--quality", "720", "-o", str(tmp_path)]) == 0
    assert captured["quality"] is None

    # 不给就是 None，沿用旧行为
    assert cli.main(["BV1xx411c7mD", "-o", str(tmp_path)]) == 0
    assert captured["quality"] is None
