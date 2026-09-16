"""转写链单测：全 mock，零网络请求、零付费调用。

覆盖：
- pipeline：CC / Gemini / 硅基 三条路径、兜底降级标记、质量门、批处理
- cli：参数路由、成本闸门与免费档、降级必报、产物三件套、--check、退出码
- parts：Gemini 防假成功校验与时间码解析、硅基垃圾稿质量门、纠错 fail-safe、
  时间轴规范化的严格性
- _deps：跨任务模块（M1/M2）候选名解析与报错

跨任务模块（parser / config / bili_api / credit_farm / download / search）在
并行任务合并前用 sys.modules 替身补位，合并后自动改用真身；真正发起网络或
付费的组件（适配器 / 下载器 / 搜索 / 凭证池 / nav 探活）一律在用例内替换，
确保任何时候跑本文件都不碰真实 B 站接口与真实 key。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import re
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# 跨任务模块替身（仅当对应模块不存在时安装）
# ---------------------------------------------------------------------------

_BV_PATTERN = re.compile(r"(BV[0-9A-Za-z]{10})")
_B23_PATTERN = re.compile(r"b23\.tv/", re.IGNORECASE)


def _stub_parse_video_id(raw: str | None) -> str | None:
    """与 bili_tools.parser.parse_video_id 同口径的最小实现。"""
    if not raw:
        return None
    match = _BV_PATTERN.search(raw.strip())
    return match.group(1) if match else None


def _stub_is_b23_link(raw: str | None) -> bool:
    return bool(raw and _B23_PATTERN.search(raw.strip()))


def _stub_load_dotenv(path: Any) -> dict[str, str]:
    return {}


def _stub_get_config(key: str, env_dict: dict[str, str], default: str = "") -> str:
    """与 bili_tools.config.get_config 同口径：os.environ 优先，其次 .env，最后默认。"""
    return os.environ.get(key) or env_dict.get(key, "") or default


def _install_stub_module(name: str, **attrs: Any) -> bool:
    """模块不存在时把替身装进 sys.modules（含父包属性）；已存在则不覆盖。"""
    try:
        importlib.import_module(name)
        return False
    except ImportError:
        pass
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    parent_name, _, child = name.rpartition(".")
    if parent_name:
        parent = sys.modules.get(parent_name) or importlib.import_module(parent_name)
        setattr(parent, child, module)
    return True


_install_stub_module(
    "bili_tools.parser",
    parse_video_id=_stub_parse_video_id,
    is_b23_link=_stub_is_b23_link,
)
_install_stub_module(
    "bili_tools.config",
    load_dotenv=_stub_load_dotenv,
    get_config=_stub_get_config,
)

from bili_tools.transcript import _deps, cli, pipeline  # noqa: E402
from bili_tools.transcript.contracts import TranscriptResult  # noqa: E402
from bili_tools.transcript.parts import asr_corrector, gemini_asr, siliconflow_asr  # noqa: E402
from bili_tools.transcript.parts.timeline import normalize_timeline  # noqa: E402

BV = "BV1xx411c7mD"
BV2 = "BV1yy411c7mE"

# 真实 key 值绝不进测试：一律用明显的假串
FAKE_NEWAPI_KEY = "test-key-not-real"
FAKE_SILICONFLOW_KEY = "test-sf-key-not-real"
# 硅基兜底稿的假文本：长度要过质量门（时长未知时下限 100 字）
FAKE_ASR_TEXT = "这是硅基识别的稿子，用来验证兜底路径。" * 10

_ENV_KEYS = (
    "NEWAPI_KEY",
    "NEWAPI_BASE",
    "GEMINI_ASR_MODEL",
    "LLM_MODEL",
    "LLM_TIMEOUT",
    "SILICONFLOW_API_KEY",
    "SILICONFLOW_API_KEY_SECONDARY",
    "BILI_COOKIE",
    "BILIBILI_COOKIE",
    "BILI_TRANSCRIBE_FFMPEG",
)


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """清掉本链路会读的环境变量，并让配置读取不看仓根 .env。"""
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(cli, "_ENV_CACHE", {})


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


@dataclass
class FakeSubtitleSegment:
    start: float
    end: float
    text: str
    aid: str = ""
    cid: str = ""
    subtitle_url: str = ""


@dataclass
class FakeDownloadResult:
    success: bool
    local_path: str = ""
    error: str | None = None
    duration: float | None = None


def make_download_fn(
    tmp_dir: Path,
    *,
    success: bool = True,
    duration: float | None = 120.0,
    error: str | None = None,
):
    """假下载器：把假音频落到输出目录，不碰网络。"""

    async def _download(url: str, output_dir: Any, *, cookie: str = "") -> FakeDownloadResult:
        if not success:
            return FakeDownloadResult(success=False, error=error or "假下载失败")
        audio_dir = Path(output_dir)
        audio_dir.mkdir(parents=True, exist_ok=True)
        audio_path = audio_dir / f"{Path(url).name or 'audio'}.mp3"
        audio_path.write_bytes(b"fake-audio-bytes")
        return FakeDownloadResult(
            success=True, local_path=str(audio_path), duration=duration
        )

    return _download


class FakeAdapter:
    """假适配器：字幕按 video_id 由回调决定；不发任何请求。"""

    def __init__(self, subtitle_for: Any = None, *, cookie: str = "") -> None:
        self._subtitle_for = subtitle_for
        self.cookie = cookie
        self.closed = False

    async def get_subtitle(self, video_id: str) -> Any:
        if self._subtitle_for is None:
            return None
        result = self._subtitle_for(video_id)
        if isinstance(result, Exception):
            raise result
        return result

    async def close(self) -> None:
        self.closed = True


@dataclass
class FakeGeminiSegment:
    start: float
    end: float
    text: str


@dataclass
class FakeGeminiResult:
    segments: list[FakeGeminiSegment]
    text: str
    status: str = "completed"
    partial: bool = False
    missing_ranges: list[dict[str, float]] = field(default_factory=list)
    failed_chunks: int = 0
    total_chunks: int = 0


class FakeGeminiClient:
    """假 Gemini 客户端：可返回结果或抛错；记录调用次数。"""

    def __init__(self, result: Any = None, *, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls = 0
        self.closed = False

    async def transcribe(self, file_path: Any, *, duration_seconds: float | None = None) -> Any:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.result

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class FakeASRResult:
    success: bool
    text: str = ""
    error: str | None = None


class FakeASRClient:
    """假硅基 ASR：返回固定文本或失败。"""

    def __init__(self, result: Any = None, *, error: Exception | None = None) -> None:
        self.result = result or FakeASRResult(success=True, text=FAKE_ASR_TEXT)
        self.error = error
        self.calls = 0
        self.closed = False

    async def transcribe(self, file_path: Any, **_: Any) -> Any:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.result

    async def aclose(self) -> None:
        self.closed = True


async def _fake_llm(system_prompt: str, user_prompt: str) -> str:
    return f"纠错稿：{user_prompt}"


def _patch_cli_deps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    subtitle_for: Any = None,
    download_fn: Any = None,
    farm_cookie: str = "",
    keyword_videos: list[str] | None = None,
) -> dict[str, Any]:
    """把 CLI 里所有会碰外网的装配点换成替身，返回记录用 dict。"""
    state: dict[str, Any] = {"adapters": []}

    def _adapter_class(cookie: str = "") -> FakeAdapter:
        adapter = FakeAdapter(subtitle_for, cookie=cookie)
        state["adapters"].append(adapter)
        return adapter

    monkeypatch.setattr(cli, "load_adapter_class", lambda: _adapter_class)
    monkeypatch.setattr(
        cli, "load_download_factory", lambda: (lambda adapter: download_fn)
    )
    monkeypatch.setattr(
        cli,
        "load_acquire_farm_cookie",
        lambda: (lambda credentials_file=None, state_file=None: farm_cookie),
    )
    if keyword_videos is not None:

        class _SearchResult:
            videos = [{"video_id": vid} for vid in keyword_videos]

        async def _keyword_search(keyword: str, *, max_results: int, cookie: str) -> Any:
            state["keyword"] = keyword
            return _SearchResult()

        monkeypatch.setattr(cli, "load_keyword_search", lambda: _keyword_search)
    return state


# ---------------------------------------------------------------------------
# pipeline：CC 路径
# ---------------------------------------------------------------------------


def test_cc_path_collects_segments_and_marks_free(tmp_path: Path) -> None:
    segments = [
        FakeSubtitleSegment(0.0, 2.0, "第一句", aid="1", cid="2", subtitle_url="http://x/sub.json"),
        FakeSubtitleSegment(2.0, 4.0, "第二句", aid="1", cid="2", subtitle_url="http://x/sub.json"),
    ]
    adapter = FakeAdapter(lambda vid: segments)
    out = asyncio.run(
        pipeline.transcribe_video(BV, adapter=adapter, channel=pipeline.CHANNEL_AUTO)
    )

    assert out.path == "cc"
    assert out.result.status == "completed"
    assert out.result.source == "cc_subtitle"
    assert out.result.has_timeline is True
    assert out.result.timeline_source == "cc"
    assert out.result.raw_text == "第一句\n第二句"
    assert len(out.result.segments) == 2
    # 无 llm_callable：纠错稿=原稿，且标记 correction_skipped（降级必报依据）
    assert out.correction_skipped is True
    assert out.result.corrected_text == out.result.raw_text
    # 字幕来源可回溯字段透传
    assert (out.aid, out.cid, out.subtitle_url) == ("1", "2", "http://x/sub.json")


def test_cc_path_accepts_dict_segments_and_runs_correction(tmp_path: Path) -> None:
    subtitle = [
        {"start": 0.0, "end": 1.5, "text": "原始一句"},
        {"start": 1.5, "end": 3.0, "text": "原始二句"},
    ]
    adapter = FakeAdapter(lambda vid: subtitle)
    out = asyncio.run(
        pipeline.transcribe_video(
            BV, adapter=adapter, llm_callable=_fake_llm, channel=pipeline.CHANNEL_AUTO
        )
    )

    assert out.path == "cc"
    assert out.correction_skipped is False
    assert out.result.corrected_text == "纠错稿：原始一句\n原始二句"


def test_cc_path_invalid_timeline_keeps_text_without_timeline() -> None:
    # 第二段起点早于第一段终点：normalize 整体拒绝，文本仍保留
    segments = [
        FakeSubtitleSegment(5.0, 9.0, "后一句"),
        FakeSubtitleSegment(0.0, 3.0, "前一句"),
    ]
    adapter = FakeAdapter(lambda vid: segments)
    out = asyncio.run(
        pipeline.transcribe_video(BV, adapter=adapter, channel=pipeline.CHANNEL_CC)
    )

    assert out.path == "cc"
    assert out.result.has_timeline is False
    assert out.result.timeline_source == "none"
    assert out.result.raw_text == "后一句\n前一句"


def test_cc_channel_fails_when_no_subtitle() -> None:
    adapter = FakeAdapter(None)
    out = asyncio.run(
        pipeline.transcribe_video(BV, adapter=adapter, channel=pipeline.CHANNEL_CC)
    )

    assert out.path == "failed"
    assert out.result.status == "failed"
    assert "指定通道 cc" in (out.result.error or "")
    assert out.correction_skipped is True


# ---------------------------------------------------------------------------
# pipeline：Gemini（付费级）与硅基兜底
# ---------------------------------------------------------------------------


def test_auto_channel_gemini_success_has_gemini_timeline(tmp_path: Path) -> None:
    gemini = FakeGeminiClient(
        FakeGeminiResult(
            segments=[FakeGeminiSegment(0.0, 2.0, "gemini 一句")],
            text="gemini 一句",
        )
    )
    download = make_download_fn(tmp_path)
    out = asyncio.run(
        pipeline.transcribe_video(
            BV,
            adapter=FakeAdapter(None),
            download_audio_fn=download,
            asr_client=FakeASRClient(),
            gemini_client=gemini,
            audio_output_dir=tmp_path,
            channel=pipeline.CHANNEL_AUTO,
        )
    )

    assert gemini.calls == 1
    assert out.path == "gemini"
    assert out.result.source == "gemini"
    assert out.result.timeline_source == "gemini"
    assert out.result.has_timeline is True
    assert out.result.raw_text == "gemini 一句"
    assert out.download_seconds >= 0.0
    assert out.audio_size_mb > 0.0
    # 失败出口没被用到
    assert out.degraded is False


def test_auto_channel_gemini_empty_is_not_failure() -> None:
    gemini = FakeGeminiClient(
        FakeGeminiResult(segments=[], text="[00:00] （无可辨识语音）", status="empty")
    )
    out = asyncio.run(
        pipeline.transcribe_video(
            BV,
            adapter=FakeAdapter(None),
            download_audio_fn=make_download_fn(Path(".")),
            asr_client=FakeASRClient(),
            gemini_client=gemini,
            channel=pipeline.CHANNEL_AUTO,
        )
    )

    assert out.path == "gemini_empty"
    assert out.result.status == "completed"
    assert out.result.raw_text == ""
    assert out.result.has_timeline is False


def test_auto_channel_gemini_failure_degrades_to_siliconflow() -> None:
    gemini = FakeGeminiClient(error=RuntimeError("网关 500"))
    asr = FakeASRClient(FakeASRResult(success=True, text=FAKE_ASR_TEXT))
    out = asyncio.run(
        pipeline.transcribe_video(
            BV,
            adapter=FakeAdapter(None),
            download_audio_fn=make_download_fn(Path("."), duration=60.0),
            asr_client=asr,
            gemini_client=gemini,
            channel=pipeline.CHANNEL_AUTO,
        )
    )

    assert asr.calls == 1
    assert out.path == "siliconflow_degraded"
    assert out.degraded is True
    assert "大模型听音识别失败" in out.degraded_reason
    # 降级原因是要给用户看的：不出现内部通道名
    assert "Gemini" not in out.degraded_reason
    assert out.result.has_timeline is False
    assert out.result.raw_text == FAKE_ASR_TEXT
    assert out.result.corrected_text == out.result.raw_text


def test_auto_channel_without_gemini_client_marks_degraded() -> None:
    """缺 NEWAPI_KEY（gemini_client=None）时降级要留痕，不许静默跳过。"""
    out = asyncio.run(
        pipeline.transcribe_video(
            BV,
            adapter=FakeAdapter(None),
            download_audio_fn=make_download_fn(Path(".")),
            asr_client=FakeASRClient(),
            gemini_client=None,
            channel=pipeline.CHANNEL_AUTO,
        )
    )

    assert out.path == "siliconflow_degraded"
    assert out.degraded is True
    assert "NEWAPI_KEY" in out.degraded_reason
    assert "大模型听音识别未装配" in out.degraded_reason
    assert "Gemini" not in out.degraded_reason


def test_explicit_siliconflow_channel_is_not_degradation() -> None:
    gemini = FakeGeminiClient(FakeGeminiResult(segments=[], text="不该被调用"))
    out = asyncio.run(
        pipeline.transcribe_video(
            BV,
            adapter=FakeAdapter(None),
            download_audio_fn=make_download_fn(Path(".")),
            asr_client=FakeASRClient(FakeASRResult(success=True, text=FAKE_ASR_TEXT)),
            gemini_client=gemini,
            channel=pipeline.CHANNEL_SILICONFLOW,
        )
    )

    assert gemini.calls == 0
    assert out.path == "siliconflow"
    assert out.degraded is False
    assert out.degraded_reason == ""


def test_asr_unconfigured_fails_with_clear_error() -> None:
    out = asyncio.run(
        pipeline.transcribe_video(
            BV,
            adapter=FakeAdapter(None),
            download_audio_fn=None,
            asr_client=None,
            channel=pipeline.CHANNEL_AUTO,
        )
    )

    assert out.path == "failed"
    assert "识别出口未配置" in (out.result.error or "")
    # 报错文案说人话：不出现内部通道名 / 内部缩写
    for internal in ("ASR", "Gemini"):
        assert internal not in (out.result.error or "")


def test_download_failure_is_reported() -> None:
    out = asyncio.run(
        pipeline.transcribe_video(
            BV,
            adapter=FakeAdapter(None),
            download_audio_fn=make_download_fn(Path("."), success=False, error="直链 412"),
            asr_client=FakeASRClient(),
            channel=pipeline.CHANNEL_AUTO,
        )
    )

    assert out.path == "failed"
    assert "音频下载失败" in (out.result.error or "")
    assert "直链 412" in (out.result.error or "")


def test_garbage_transcript_is_rejected_by_quality_gate() -> None:
    # 音乐符号占比高：质量门判垃圾稿，不记成功
    out = asyncio.run(
        pipeline.transcribe_video(
            BV,
            adapter=FakeAdapter(None),
            download_audio_fn=make_download_fn(Path("."), duration=60.0),
            asr_client=FakeASRClient(FakeASRResult(success=True, text="🎼🎵🎶" * 20)),
            channel=pipeline.CHANNEL_SILICONFLOW,
        )
    )

    assert out.path == "failed"
    assert "垃圾稿" in (out.result.error or "")


def test_unknown_channel_raises_value_error() -> None:
    with pytest.raises(ValueError):
        asyncio.run(
            pipeline.transcribe_video(
                BV, adapter=FakeAdapter(None), channel="autodl"
            )
        )


# ---------------------------------------------------------------------------
# pipeline：批处理
# ---------------------------------------------------------------------------


def test_batch_preserves_order_and_isolates_failure(tmp_path: Path) -> None:
    def subtitle_for(video_id: str) -> Any:
        if video_id == BV2:
            return [
                FakeSubtitleSegment(0.0, 1.0, "二号"),
                FakeSubtitleSegment(1.0, 2.0, "视频"),
            ]
        raise RuntimeError("接口炸了")

    adapter = FakeAdapter(subtitle_for)
    outputs = asyncio.run(
        pipeline.transcribe_batch(
            [BV, BV2],
            adapter=adapter,
            download_audio_fn=make_download_fn(tmp_path, success=False, error="没得下"),
            concurrency=2,
            channel=pipeline.CHANNEL_AUTO,
        )
    )

    assert [o.video_id for o in outputs] == [BV, BV2]
    assert outputs[0].path == "failed"          # 取字幕抛错 + 无下载 → 失败
    assert outputs[1].path == "cc"              # 单条失败不阻断其余
    assert outputs[1].result.raw_text == "二号\n视频"


def test_batch_all_fail_returns_failed_outputs(tmp_path: Path) -> None:
    outputs = asyncio.run(
        pipeline.transcribe_batch(
            [BV],
            adapter=FakeAdapter(None),
            download_audio_fn=None,
            channel=pipeline.CHANNEL_CC,
        )
    )
    assert len(outputs) == 1
    assert outputs[0].result.status == "failed"


# ---------------------------------------------------------------------------
# parts：Gemini 解析与防假成功校验
# ---------------------------------------------------------------------------


def test_gemini_parse_transcript_and_empty_clause() -> None:
    segments = gemini_asr.parse_transcript("[00:01] 你好\n[00:03] 世界\n非时间码行")
    assert [(s.start, s.text) for s in segments] == [(1.0, "你好"), (3.0, "世界")]
    assert gemini_asr.is_empty_clause("[00:00] （无可辨识语音）") is True
    assert gemini_asr.is_empty_clause("[00:01] 有语音") is False


def test_gemini_fake_success_guard_blocks_text_only_tokens() -> None:
    # 20 秒音频应至少有 ~250 prompt_tokens，只报 21 视为音频没进模型
    with pytest.raises(gemini_asr.GeminiASRFakeSuccessError):
        gemini_asr.GeminiASR._check_audio_included(21, 20)
    # 实测正常值放行
    gemini_asr.GeminiASR._check_audio_included(521, 20)


def test_gemini_timeline_validation_repairs_or_rejects() -> None:
    # 单句乱序：剔除坏句后仍单调 → 局部修复通过，不整单判失败
    gemini_asr.validate_segments(
        [
            gemini_asr.Segment(start=5.0, text="后"),
            gemini_asr.Segment(start=1.0, text="前"),
        ]
    )
    # 解析不到任何句：硬失败
    with pytest.raises(gemini_asr.GeminiASRError):
        gemini_asr.validate_segments([])


def test_gemini_request_error_carries_gateway_and_model() -> None:
    """请求层报错要带实际网关地址与模型名，用户才知道是不是 NEWAPI_BASE 配错。"""
    import httpx

    class _BoomClient:
        async def post(self, url: str, **_: Any) -> Any:
            raise httpx.ConnectError("假装连不上")

    client = gemini_asr.GeminiASR(
        api_key="fake-key",
        base_url="https://gw.example.com/v1/",
        model="test-model",
        max_retries=0,
        client=_BoomClient(),
    )
    with pytest.raises(gemini_asr.GeminiASRRequestError) as excinfo:
        asyncio.run(client._request_with_retry({"model": "test-model"}))  # noqa: SLF001
    message = str(excinfo.value)
    assert "请求异常" in message
    assert "https://gw.example.com/v1/chat/completions" in message
    assert "test-model" in message

    class _Bad400Client:
        async def post(self, url: str, **_: Any) -> Any:
            return httpx.Response(
                400, text="bad request", request=httpx.Request("POST", url)
            )

    client = gemini_asr.GeminiASR(
        api_key="fake-key",
        base_url="https://gw.example.com/v1",
        model="test-model",
        max_retries=0,
        client=_Bad400Client(),
    )
    with pytest.raises(gemini_asr.GeminiASRRequestError) as excinfo:
        asyncio.run(client._request_with_retry({"model": "test-model"}))  # noqa: SLF001
    message = str(excinfo.value)
    assert "HTTP 400" in message
    assert "https://gw.example.com/v1/chat/completions" in message
    assert "test-model" in message


def test_llm_request_error_carries_gateway_and_model() -> None:
    """LLM 请求层报错同样带请求地址与模型名，能定位 NEWAPI_BASE / LLM_MODEL 配错。"""
    import httpx

    from bili_tools.transcript.parts import llm_client

    class _BoomClient:
        async def post(self, url: str, **_: Any) -> Any:
            raise httpx.ConnectError("假装连不上")

    client = llm_client.LLMClient(
        api_key="fake-key",
        base_url="https://gw.example.com/v1/",
        model="test-model",
        max_retries=0,
        retry_base_delay=0.0,
        client=_BoomClient(),
    )
    with pytest.raises(llm_client.LLMError) as excinfo:
        asyncio.run(client.chat_completion_with_meta("system", "user"))
    message = str(excinfo.value)
    assert "请求异常" in message
    assert "https://gw.example.com/v1/chat/completions" in message
    assert "test-model" in message

    class _UnauthorizedClient:
        async def post(self, url: str, **_: Any) -> Any:
            return httpx.Response(
                401,
                text="unauthorized",
                request=httpx.Request("POST", url),
            )

    client = llm_client.LLMClient(
        api_key="fake-key",
        base_url="https://gw.example.com/v1",
        model="test-model",
        max_retries=0,
        retry_base_delay=0.0,
        client=_UnauthorizedClient(),
    )
    with pytest.raises(llm_client.LLMError) as excinfo:
        asyncio.run(client.chat_completion_with_meta("system", "user"))
    message = str(excinfo.value)
    assert "HTTP 401" in message
    assert "https://gw.example.com/v1/chat/completions" in message
    assert "test-model" in message


def test_llm_timeout_env_var_read_as_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LLM_TIMEOUT 环境变量读取：合法正值成为 client 默认超时。"""
    from bili_tools.transcript.parts import llm_client

    monkeypatch.setenv("LLM_TIMEOUT", "120")
    client = llm_client.LLMClient(api_key="fake-key")
    assert client._timeout == 120.0  # noqa: SLF001

    # 环境变量生效后，延迟分流的 per-request 超时取 min(新默认, 阈值)
    chained = llm_client.LLMClient(
        api_key="fake-key",
        latency_fallback_seconds=30.0,
        fallback_chain=["backup-model"],
    )
    assert chained._effective_timeout() == 30.0  # noqa: SLF001


def test_llm_timeout_env_custom_float_and_explicit_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自定义超时生效：小数与前后空白被容忍；显式传参优先于环境变量。"""
    from bili_tools.transcript.parts import llm_client

    monkeypatch.setenv("LLM_TIMEOUT", " 90.5 ")
    client = llm_client.LLMClient(api_key="fake-key")
    assert client._timeout == 90.5  # noqa: SLF001

    monkeypatch.setenv("LLM_TIMEOUT", "120")
    client = llm_client.LLMClient(api_key="fake-key", timeout=10.0)
    assert client._timeout == 10.0  # noqa: SLF001


def test_llm_timeout_env_invalid_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """LLM_TIMEOUT 未设置/空/非数字/非正数一律回退默认 60.0（非法值记警告）。"""
    import logging

    from bili_tools.transcript.parts import llm_client

    monkeypatch.delenv("LLM_TIMEOUT", raising=False)
    client = llm_client.LLMClient(api_key="fake-key")
    assert client._timeout == 60.0  # noqa: SLF001

    with caplog.at_level(logging.WARNING, logger="llm_client"):
        for raw in ("", "   ", "abc", "0", "-3"):
            monkeypatch.setenv("LLM_TIMEOUT", raw)
            client = llm_client.LLMClient(api_key="fake-key")
            assert client._timeout == 60.0, f"LLM_TIMEOUT={raw!r} 应回退默认值"
    # 非数字与非正数要给警告；空串按未配置处理，不要求警告
    messages = [record.getMessage() for record in caplog.records]
    assert any("LLM_TIMEOUT" in message for message in messages)


# ---------------------------------------------------------------------------
# parts：硅基质检、纠错 fail-safe、时间轴规范化
# ---------------------------------------------------------------------------


def test_siliconflow_quality_gate_cases() -> None:
    ok, reason = siliconflow_asr.evaluate_transcript_quality("正常口播文本" * 30, 60.0)
    assert ok is True and reason == "ok"
    ok, reason = siliconflow_asr.evaluate_transcript_quality("", 60.0)
    assert ok is False and reason == "空文本"
    ok, reason = siliconflow_asr.evaluate_transcript_quality("短", 600.0)
    assert ok is False and "语速" in reason
    assert siliconflow_asr.SiliconflowASR(api_key="fake") is not None


def test_corrector_falls_back_to_raw_on_llm_error() -> None:
    async def _boom(system_prompt: str, user_prompt: str) -> str:
        raise RuntimeError("LLM 挂了")

    result = asyncio.run(asr_corrector.correct("原始稿", _boom))
    assert result.corrected_text == "原始稿"
    assert result.error is not None


def test_timeline_normalize_rules() -> None:
    assert normalize_timeline([{"start": 0, "end": 1, "text": " ok "}])[0].text == "ok"
    # 空文本、逆序、end<=start 一律整体拒绝
    assert normalize_timeline([{"start": 0, "end": 1, "text": " "}]) == []
    assert normalize_timeline([{"start": 3, "end": 4, "text": "a"}, {"start": 1, "end": 2, "text": "b"}]) == []
    assert normalize_timeline("not-a-list") == []


def test_transcript_result_to_dict_shape() -> None:
    payload = TranscriptResult(raw_text="x", corrected_text="y").to_dict()
    for key in ("raw_text", "corrected_text", "segments", "status", "has_timeline"):
        assert key in payload


# ---------------------------------------------------------------------------
# _deps：跨任务模块解析
# ---------------------------------------------------------------------------


def test_deps_resolves_parser_from_stub_or_real() -> None:
    parse = _deps.load_video_id_parser()
    assert parse(f"https://www.bilibili.com/video/{BV}?p=2") == BV
    assert _deps.load_b23_matcher()("https://b23.tv/abcdefg") is True


def test_deps_reports_missing_module_with_candidates() -> None:
    with pytest.raises(ImportError) as excinfo:
        _deps.load_attr((("bili_tools.__nope__", "nothing"),), "不存在的东西")
    message = str(excinfo.value)
    assert "不存在的东西未就绪" in message
    assert "bili_tools.__nope__.nothing" in message


def test_deps_adapter_name_falls_back_to_second_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = types.ModuleType("bili_tools.bili_api")
    module.BilibiliAdapter = FakeAdapter  # 只有回退候选名
    monkeypatch.setitem(sys.modules, "bili_tools.bili_api", module)
    assert _deps.load_adapter_class() is FakeAdapter


# ---------------------------------------------------------------------------
# CLI：参数与凭证
# ---------------------------------------------------------------------------


def _args(**kwargs: Any) -> Any:
    """构造 argparse.Namespace 替身（只带本链路会读的属性）。"""
    base = dict(
        video=None,
        batch=None,
        keyword=None,
        max_results=10,
        out="out",
        cookie_file=None,
        channel="auto",
        concurrency=2,
        free_only=False,
        check=False,
        verbose=False,
    )
    base.update(kwargs)
    return argparse.Namespace(**base)


def test_select_mode_requires_exactly_one_target() -> None:
    assert cli.select_mode(_args(check=True)) == "check"
    assert cli.select_mode(_args(video=BV)) == "single"
    assert cli.select_mode(_args(batch="list.txt")) == "batch"
    assert cli.select_mode(_args(keyword="词")) == "keyword"
    with pytest.raises(ValueError):
        cli.select_mode(_args())
    with pytest.raises(ValueError):
        cli.select_mode(_args(video=BV, keyword="词"))


def test_channel_selection_and_free_only_conflict() -> None:
    assert cli._channel_of(_args(channel="auto")) == "auto"
    assert cli._channel_of(_args(channel="siliconflow")) == "siliconflow"
    # --free-only 强制 CC，且与付费通道冲突时参数错误
    assert cli._channel_of(_args(channel="auto", free_only=True)) == "cc"
    assert cli._channel_of(_args(channel="cc", free_only=True)) == "cc"
    with pytest.raises(ValueError):
        cli._channel_of(_args(channel="siliconflow", free_only=True))


def test_cli_has_no_autodl_channel() -> None:
    """GPU 烧钱档不移植：--channel 里不许再有 autodl。"""
    parser = cli.build_parser()
    channel_choices = [a.choices for a in parser._actions if a.dest == "channel"][0]
    assert channel_choices == ["auto", "cc", "siliconflow"]
    with pytest.raises(SystemExit):
        parser.parse_args([BV, "--channel", "autodl"])


def test_parse_video_inputs_rejects_b23_and_dedupes() -> None:
    videos, rejected = cli.parse_video_inputs(
        [
            "",
            "# 注释",
            f"https://www.bilibili.com/video/{BV}?p=2",
            BV,
            "https://b23.tv/abcd123",
            "不是视频号",
            BV2,
        ]
    )
    assert videos == [BV, BV2]
    assert any("b23 短链不支持" in item for item in rejected)
    assert any("无法识别" in item for item in rejected)


def test_read_batch_file_missing(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        cli.read_batch_file(tmp_path / "nope.txt")


def test_resolve_cookie_prefers_farm_then_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli, "load_acquire_farm_cookie", lambda: (lambda credentials_file=None, state_file=None: "池里的号")
    )
    monkeypatch.setenv("BILI_COOKIE", "环境变量里的号")
    assert cli.resolve_cookie() == ("池里的号", "farm")
    assert cli.resolve_cookie("some-file.json") == ("池里的号", "farm(cookie-file)")


def test_resolve_cookie_falls_back_to_env_then_anonymous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(credentials_file: Any = None, state_file: Any = None) -> str:
        raise RuntimeError("池坏了")

    monkeypatch.setattr(cli, "load_acquire_farm_cookie", lambda: _boom)
    monkeypatch.delenv("BILI_COOKIE", raising=False)
    monkeypatch.setenv("BILIBILI_COOKIE", "备用环境变量号")
    assert cli.resolve_cookie() == ("备用环境变量号", "env")

    monkeypatch.delenv("BILIBILI_COOKIE", raising=False)
    assert cli.resolve_cookie() == ("", "none")


# ---------------------------------------------------------------------------
# CLI：装配（成本闸门）
# ---------------------------------------------------------------------------


def test_free_only_assembles_no_paid_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("NEWAPI_KEY", FAKE_NEWAPI_KEY)
    monkeypatch.setenv("SILICONFLOW_API_KEY", FAKE_SILICONFLOW_KEY)
    _patch_cli_deps(monkeypatch)

    components = asyncio.run(cli.build_components("", free_only=True))
    try:
        assert components["gemini_client"] is None
        assert components["asr_client"] is None
        assert components["llm_callable"] is None
        assert components["download_audio_fn"] is None
    finally:
        import shutil

        shutil.rmtree(components["audio_output_dir"], ignore_errors=True)


def test_paid_exits_assembled_when_keys_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NEWAPI_KEY", FAKE_NEWAPI_KEY)
    _patch_cli_deps(monkeypatch)

    components = asyncio.run(cli.build_components("", free_only=False))
    try:
        assert isinstance(components["gemini_client"], gemini_asr.GeminiASR)
        assert components["llm_callable"] is not None
        # 没配 SILICONFLOW_API_KEY：兜底级如实缺席（不假装可用）
        assert components["asr_client"] is None
    finally:
        asyncio.run(cli._close_components(components))
        import shutil

        shutil.rmtree(components["audio_output_dir"], ignore_errors=True)


def test_build_llm_callable_honours_llm_timeout_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """装配处不传 timeout：LLM_TIMEOUT 经 os.environ 成为 client 默认超时。

    走真实装配路径（真 LLMClient，仅构造不调用，零网络）：返回的
    ``client.chat_completion`` 绑定方法借 ``__self__`` 拿到实例断言。
    """
    monkeypatch.setenv("NEWAPI_KEY", FAKE_NEWAPI_KEY)
    monkeypatch.setenv("LLM_TIMEOUT", "120")
    _patch_cli_deps(monkeypatch)

    llm = cli._build_llm_callable()
    assert llm is not None
    assert llm.__self__._timeout == 120.0  # noqa: SLF001


def test_check_levels_reports_missing_keys() -> None:
    levels = cli.check_levels()
    assert levels["cc"]["available"] is True and levels["cc"]["paid"] is False
    assert levels["gemini"]["available"] is False
    assert levels["siliconflow"]["available"] is False
    assert levels["llm_correction"]["available"] is False
    assert "autodl" not in levels
    # 上屏的是人话名：内部通道名（gemini/siliconflow/llm_correction）不露出来
    assert [level["label"] for level in levels.values()] == [
        "CC 字幕",
        "大模型听音识别",
        "硅基流动识别",
        "大模型校对",
    ]


def test_cost_notice_only_when_paid_level_assembled(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """成本提示按装配级：没装配的付费级不许打「会花钱」的误导提示。"""
    # 一个 key 都没配：如实说会失败，不出现「会走…（付费）」
    cli._print_cost_notice("auto", gemini_ready=False, siliconflow_ready=False)
    out = capsys.readouterr().out
    assert "不会产生费用" in out
    assert "约几分钱" not in out

    # 只装配硅基流动：说清改走硅基（走额度），不提听音识别的费用
    cli._print_cost_notice("auto", gemini_ready=False, siliconflow_ready=True)
    out = capsys.readouterr().out
    assert "硅基流动识别" in out and "约几分钱" not in out

    # 装配了大模型听音识别：付费提示照旧（花钱之前先说清）
    cli._print_cost_notice("auto", gemini_ready=True, siliconflow_ready=False)
    out = capsys.readouterr().out
    assert "成本提示" in out and "约几分钱" in out

    # 显式 --channel cc 且配了 NEWAPI_KEY：CC 获取免费≠整条链免费，
    # 校对已装配仍会付费——提示必须如实，不许打「不会产生费用」的空头承诺
    cli._print_cost_notice("cc", gemini_ready=True, siliconflow_ready=True)
    out = capsys.readouterr().out
    assert "大模型校对" in out and "付费" in out and "--free-only" in out
    assert "不会产生费用" not in out

    # --channel cc 且一个 key 都没配：如实零费用，不打付费提示
    cli._print_cost_notice("cc", gemini_ready=False, siliconflow_ready=False)
    out = capsys.readouterr().out
    assert "不会产生费用" in out and "成本提示" not in out

    # --channel siliconflow 但没配 key：如实说会失败，不假装能走
    cli._print_cost_notice("siliconflow", gemini_ready=False, siliconflow_ready=False)
    out = capsys.readouterr().out
    assert "会如实失败" in out and "成本提示" not in out


# ---------------------------------------------------------------------------
# CLI：产物与汇总
# ---------------------------------------------------------------------------


def test_write_artifacts_writes_three_files(tmp_path: Path) -> None:
    result = {
        "video_id": BV,
        "raw_text": "原稿内容",
        "corrected_text": "原稿内容",
        "status": "completed",
        "path": "cc",
        "source": "cc_subtitle",
        "has_timeline": True,
        "timeline_source": "cc",
        "segments": [{"start": 0.0, "end": 1.0, "text": "原稿内容", "aid": "", "cid": "", "subtitle_url": ""}],
        "correction_skipped": True,
        "degraded": False,
        "degraded_reason": "",
    }
    written = cli.write_artifacts(tmp_path, [result])

    paths = {p.name for p in written[BV]}
    assert paths == {f"{BV}_raw.txt", f"{BV}_corrected.txt", f"{BV}.segments.json"}
    assert (tmp_path / f"{BV}_raw.txt").read_text(encoding="utf-8") == "原稿内容"
    doc = json.loads((tmp_path / f"{BV}.segments.json").read_text(encoding="utf-8"))
    assert doc["video_id"] == BV
    assert doc["segments"][0]["text"] == "原稿内容"
    # 降级/成本可识别字段：纠错稿=原稿这件事不用比对文本就能看出来
    assert doc["correction_skipped"] is True
    assert doc["corrected_equals_raw"] is True
    assert doc["paid"] == []


def test_write_artifacts_falls_back_to_raw_when_corrected_missing(tmp_path: Path) -> None:
    cli.write_artifacts(tmp_path, [{"video_id": BV, "raw_text": "只有原稿"}])
    assert (tmp_path / f"{BV}_corrected.txt").read_text(encoding="utf-8") == "只有原稿"


def test_paid_flag_and_marks() -> None:
    assert cli._paid_flag({"path": "cc"}) == "否"
    # 上屏用的人话标记（「是（…）」外壳由汇总行加）
    assert cli._paid_flag({"path": "gemini"}) == "大模型听音识别"
    assert cli._paid_flag({"path": "gemini_empty"}) == "大模型听音识别"
    assert cli._paid_flag({"path": "siliconflow_degraded"}) == "硅基流动识别"
    # 走了大模型校对也算付费
    assert cli._paid_flag(
        {"path": "cc", "corrected_text": "x", "correction_skipped": False}
    ) == "大模型校对"
    assert cli._paid_marks({"path": "cc", "corrected_text": "x", "correction_skipped": True}) == []
    # 边界：产物 JSON 的 paid 字段仍写内部口径（文档按字段值写），只有上屏换人话
    assert cli._paid_marks(
        {"path": "siliconflow_degraded", "corrected_text": "x", "correction_skipped": False}
    ) == ["转写通道=siliconflow_degraded", "LLM纠错"]
    assert cli._display_mark("转写通道=gemini") == "大模型听音识别"
    assert cli._display_mark("LLM纠错") == "大模型校对"
    # 汇总行与 --check 共用同一套人话标签
    assert cli._channel_label({"path": "siliconflow_asr"}) == "硅基流动识别"
    assert cli._channel_label({"source": "cc_subtitle"}) == "CC 字幕"
    assert cli._channel_label({"path": "failed"}) == "失败"
    assert cli._channel_label({"path": "没有映射的路径"}) == "未知"


def test_degradation_notes_report_skipped_correction() -> None:
    result = {
        "path": "cc",
        "status": "completed",
        "raw_text": "原稿",
        "correction_skipped": True,
        "degraded": True,
        "degraded_reason": "大模型听音识别未装配（缺 NEWAPI_KEY 或装配失败）",
    }
    notes = cli._degradation_notes(result, free_only=False)
    assert len(notes) == 2
    assert any("NEWAPI_KEY" in note for note in notes)
    assert any("大模型校对未跑" in note for note in notes)
    # 免费档：校对跳过属预期，只保留其它降级说明
    assert cli._degradation_notes(result, free_only=True) == [notes[0]]
    # 失败条目不再重复报校对跳过
    failed = dict(result, status="failed", degraded=False, degraded_reason="")
    assert cli._degradation_notes(failed, free_only=False) == []


def test_print_summary_returns_nonzero_when_any_failed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    results = [
        {
            "video_id": BV,
            "status": "completed",
            "path": "cc",
            "raw_text": "原稿",
            "correction_skipped": True,
        },
        {
            "video_id": BV2,
            "status": "failed",
            "path": "failed",
            "error": "无 CC 字幕，且识别出口未配置",
            "correction_skipped": True,
        },
    ]
    code = cli._print_summary(results, {BV: [Path("a.txt")]}, free_only=False)
    out = capsys.readouterr().out
    assert code == 1
    assert "=== 完成：1/2 成功 ===" in out
    assert f"[1/2] {BV}｜状态=completed｜通道=CC 字幕｜付费=否" in out
    assert f"[2/2] {BV2}｜状态=failed｜通道=失败" in out
    assert "错误：无 CC 字幕，且识别出口未配置" in out
    assert "大模型校对未跑" in out
    assert "产物：a.txt" in out


def test_print_summary_uses_human_channel_labels(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """汇总行说人话：内部通道名不出现在 stdout（产物 JSON 里的字段值照旧）。"""
    bv_sf = "BV1zz411c7mF"
    bv_fail = "BV1ww411c7mG"
    results = [
        {"video_id": BV, "status": "completed", "path": "cc", "raw_text": "稿"},
        {"video_id": BV2, "status": "completed", "path": "gemini", "raw_text": "稿"},
        {
            "video_id": bv_sf,
            "status": "completed",
            "path": "siliconflow_degraded",
            "raw_text": "稿",
            "corrected_text": "稿",
            "correction_skipped": False,
        },
        {
            "video_id": bv_fail,
            "status": "failed",
            "path": "failed",
            "error": "无 CC 字幕，且识别出口未配置",
        },
    ]
    cli._print_summary(results, {}, free_only=False)
    out = capsys.readouterr().out

    assert f"{BV}｜状态=completed｜通道=CC 字幕" in out
    assert f"{BV2}｜状态=completed｜通道=大模型听音识别" in out
    assert f"{bv_sf}｜状态=completed｜通道=硅基流动识别" in out
    assert f"{bv_fail}｜状态=failed｜通道=失败" in out
    # 付费标记同样说人话（产物 JSON 的 paid 字段才是内部口径）
    assert "付费=是（大模型听音识别）" in out
    assert "付费=是（硅基流动识别、大模型校对）" in out
    for internal in ("gemini", "siliconflow", "llm_correction", "LLM纠错"):
        assert internal not in out


def test_print_summary_hides_empty_artifact_paths(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """失败条目不再列空产物路径行；成功条目照常给路径。"""
    results = [
        {"video_id": BV, "status": "completed", "path": "cc", "raw_text": "原稿"},
        {
            "video_id": BV2,
            "status": "failed",
            "path": "failed",
            "error": "无 CC 字幕，且识别出口未配置",
        },
    ]
    written = {
        BV: [Path(f"{BV}_raw.txt")],
        # 失败条目的空文件仍然落盘（segments.json 留失败记录），但不该当产物报出来
        BV2: [Path(f"{BV2}_raw.txt"), Path(f"{BV2}_corrected.txt")],
    }
    cli._print_summary(results, written, free_only=False)
    out = capsys.readouterr().out

    assert f"产物：{BV}_raw.txt" in out
    assert f"{BV2}_raw.txt" not in out
    assert f"{BV2}_corrected.txt" not in out
    assert "产物：无（本条没产出稿件" in out


# ---------------------------------------------------------------------------
# CLI：端到端（全替身，零网络）
# ---------------------------------------------------------------------------


def test_main_single_video_free_only_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    subtitle = [
        FakeSubtitleSegment(0.0, 2.0, "一句话"),
        FakeSubtitleSegment(2.0, 4.0, "两句话"),
    ]
    _patch_cli_deps(monkeypatch, subtitle_for=lambda vid: subtitle, farm_cookie="")

    code = cli.main(
        [BV, "--free-only", "--out", str(tmp_path), "--concurrency", "1"]
    )
    out = capsys.readouterr().out

    assert code == 0
    assert f"[1/1] {BV}｜状态=completed｜通道=CC 字幕｜付费=否" in out
    assert "--free-only 只走 CC 字幕" in out
    # 免费档不该出现成本提示
    assert "成本提示" not in out
    doc = json.loads((tmp_path / f"{BV}.segments.json").read_text(encoding="utf-8"))
    assert doc["has_timeline"] is True and doc["timeline_source"] == "cc"
    assert doc["paid"] == []
    assert doc["corrected_equals_raw"] is True


def test_main_auto_channel_without_keys_fails_honestly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """无 CC、无 key：如实失败，不打「会走大模型听音识别（付费）」的误导提示。"""
    _patch_cli_deps(monkeypatch, subtitle_for=lambda vid: None)

    code = cli.main([BV, "--out", str(tmp_path)])
    out = capsys.readouterr().out

    assert code == 1
    # 一个付费级都没装配：不许打「会花钱」的成本提示，改成如实降级说明
    assert "成本提示" not in out
    assert "约几分钱" not in out
    assert "不会产生费用" in out
    assert f"｜付费=否" in out
    assert "错误：无 CC 字幕，且识别出口未配置" in out
    assert "产物：无（本条没产出稿件" in out
    # 汇总里不出现内部通道名 / 内部缩写（产物 JSON 的字段值另说）
    for internal in ("gemini", "siliconflow", "ASR"):
        assert internal not in out
    doc = json.loads((tmp_path / f"{BV}.segments.json").read_text(encoding="utf-8"))
    assert doc["status"] == "failed"


def test_main_auto_channel_with_key_prints_cost_notice(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """装配了付费级（NEWAPI_KEY）才在花钱之前打成本提示。"""
    monkeypatch.setenv("NEWAPI_KEY", FAKE_NEWAPI_KEY)
    _patch_cli_deps(monkeypatch, subtitle_for=lambda vid: None)

    code = cli.main([BV, "--out", str(tmp_path)])
    out = capsys.readouterr().out

    assert code == 1
    assert "成本提示" in out and "约几分钱" in out
    assert out.index("成本提示") < out.index("=== 完成")


def _install_llm_client_spy(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """把 ``cli.LLMClient`` 换成假客户端（真 `_build_llm_callable` 照跑）。

    返回记录列表：每个元素是一次被构造出的 client 的 user_prompt 记录，
    全程零网络（chat_completion 本地返回固定校对稿）。
    """
    clients: list[list[str]] = []

    class _SpyLLMClient:
        def __init__(
            self,
            *,
            api_key: str = "",
            base_url: str = "",
            model: str = "",
            **_: Any,
        ) -> None:
            assert api_key  # 装配前置仍由真实 _build_llm_callable 把守
            self.prompts: list[str] = []
            clients.append(self.prompts)

        async def chat_completion(
            self, system_prompt: str, user_prompt: str, **_: Any
        ) -> str:
            self.prompts.append(user_prompt)
            return f"校对后：{user_prompt}"

    monkeypatch.setattr(cli, "LLMClient", _SpyLLMClient)
    return clients


def test_main_channel_cc_with_key_runs_and_discloses_correction_cost(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """P1 回归：--channel cc + NEWAPI_KEY——校对契约保留，但成本提示必须如实。

    走真实装配/编排路径（只换 LLMClient 类与适配器替身）：
    - 开跑前说清「CC 获取免费、大模型校对是付费调用」，不再空头承诺零费用；
    - mock LLM 真的被调用了一次（校对照跑，不是为规避问题而禁用）；
    - 汇总明标「付费=是（大模型校对）」，产物 JSON 的 paid 内部值不变。
    """
    monkeypatch.setenv("NEWAPI_KEY", FAKE_NEWAPI_KEY)
    prompts = _install_llm_client_spy(monkeypatch)
    subtitle = [
        FakeSubtitleSegment(0.0, 2.0, "一句话"),
        FakeSubtitleSegment(2.0, 4.0, "两句话"),
    ]
    _patch_cli_deps(monkeypatch, subtitle_for=lambda vid: subtitle)

    code = cli.main(
        [BV, "--channel", "cc", "--out", str(tmp_path), "--concurrency", "1"]
    )
    out = capsys.readouterr().out

    assert code == 0
    assert sum(len(p) for p in prompts) == 1  # 校对真的跑了
    assert "成本提示" in out and "大模型校对" in out and "付费" in out
    assert "不会产生费用" not in out  # 不许再打假的免费承诺
    assert "--free-only" in out  # 指明唯一能保证零费用的路
    assert "付费=是（大模型校对）" in out
    doc = json.loads((tmp_path / f"{BV}.segments.json").read_text(encoding="utf-8"))
    assert doc["paid"] == ["LLM纠错"]  # JSON 内部口径零改动
    assert doc["correction_skipped"] is False
    corrected = (tmp_path / f"{BV}_corrected.txt").read_text(encoding="utf-8")
    assert corrected == "校对后：一句话\n两句话"


def test_main_channel_cc_free_only_never_touches_llm(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """对照：同样参数加 --free-only——校对不装配，LLM 零调用，零费用承诺成立。"""
    monkeypatch.setenv("NEWAPI_KEY", FAKE_NEWAPI_KEY)
    prompts = _install_llm_client_spy(monkeypatch)
    subtitle = [FakeSubtitleSegment(0.0, 2.0, "一句话")]
    _patch_cli_deps(monkeypatch, subtitle_for=lambda vid: subtitle)

    code = cli.main(
        [BV, "--channel", "cc", "--free-only", "--out", str(tmp_path),
         "--concurrency", "1"]
    )
    out = capsys.readouterr().out

    assert code == 0
    assert prompts == []  # LLMClient 一次都没构造（真·零费用档）
    assert "成本提示" not in out
    assert "--free-only 只走 CC 字幕" in out
    doc = json.loads((tmp_path / f"{BV}.segments.json").read_text(encoding="utf-8"))
    assert doc["paid"] == []
    assert doc["correction_skipped"] is True


def test_main_channel_cc_without_key_stays_free(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--channel cc 且未配 NEWAPI_KEY：校对没装配，如实报零费用（不报付费）。"""
    prompts = _install_llm_client_spy(monkeypatch)
    subtitle = [FakeSubtitleSegment(0.0, 2.0, "一句话")]
    _patch_cli_deps(monkeypatch, subtitle_for=lambda vid: subtitle)

    code = cli.main(
        [BV, "--channel", "cc", "--out", str(tmp_path), "--concurrency", "1"]
    )
    out = capsys.readouterr().out

    assert code == 0
    assert prompts == []
    assert "不会产生费用" in out and "成本提示" not in out
    assert "付费=否" in out


def test_main_batch_file_and_bad_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    list_file = tmp_path / "list.txt"
    list_file.write_text(
        f"# 清单\nhttps://b23.tv/xyz\n{BV}\n不是BV号\n", encoding="utf-8"
    )
    subtitle = [FakeSubtitleSegment(0.0, 1.0, "稿子")]
    _patch_cli_deps(monkeypatch, subtitle_for=lambda vid: subtitle)

    out_dir = tmp_path / "out"
    code = cli.main(["--batch", str(list_file), "--free-only", "--out", str(out_dir)])
    assert code == 0
    assert (out_dir / f"{BV}.segments.json").is_file()


def test_main_keyword_mode_uses_search_contract(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = _patch_cli_deps(
        monkeypatch,
        subtitle_for=lambda vid: [FakeSubtitleSegment(0.0, 1.0, "关键词稿")],
        keyword_videos=[BV, BV2],
    )
    code = cli.main(
        ["--keyword", "北欧风 装修", "--max-results", "2", "--free-only",
         "--out", str(tmp_path)]
    )
    out = capsys.readouterr().out

    assert code == 0
    assert state["keyword"] == "北欧风 装修"
    assert f"待转写 2 条：{BV}、{BV2}" in out
    assert (tmp_path / f"{BV2}.segments.json").is_file()


def test_main_keyword_mode_without_results_exits_1(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_cli_deps(monkeypatch, subtitle_for=lambda vid: None, keyword_videos=[])
    code = cli.main(["--keyword", "没有结果的词", "--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 1
    assert "关键词搜索无结果" in out


def test_main_rejects_b23_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_cli_deps(monkeypatch)
    code = cli.main(["https://b23.tv/abcd123", "--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 1
    assert "b23 短链不支持" in out


def test_main_returns_2_on_argument_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_cli_deps(monkeypatch)
    assert cli.main([]) == 2                                    # 没给目标
    assert cli.main([BV, "--free-only", "--channel", "siliconflow"]) == 2  # 冲突


def test_main_returns_3_when_dependency_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """仓内模块/三方依赖没装好：给人话提示，不吐 traceback。"""

    def _boom() -> Any:
        raise ImportError("B 站适配器未就绪：bili_tools.bili_api: No module named 'aiohttp'")

    _patch_cli_deps(monkeypatch, subtitle_for=lambda vid: None)
    monkeypatch.setattr(cli, "load_adapter_class", _boom)

    code = cli.main([BV, "--out", str(tmp_path)])
    captured = capsys.readouterr()
    assert code == 3
    assert "环境缺依赖" in captured.err
    assert "pip install -e ." in captured.err


def test_main_returns_3_when_runtime_parts_unimportable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """顶层运行期零件缺依赖（如 httpx 没装）：开跑即 exit 3，不裸 traceback。"""
    monkeypatch.setattr(
        cli, "_PART_IMPORT_ERROR", ImportError("No module named 'httpx'")
    )

    code = cli.main([BV, "--out", "out"])
    captured = capsys.readouterr()
    assert code == 3
    assert "环境缺依赖" in captured.err
    assert "httpx" in captured.err
    assert "pip install -e ." in captured.err
    assert "Traceback" not in captured.err


def test_cli_import_survives_missing_httpx() -> None:
    """httpx 缺失时 cli 模块照样能导入，并给出 exit 3 人话提示（不裸 traceback）。"""
    import importlib

    saved = dict(sys.modules)
    try:
        for name in list(sys.modules):
            if name == "httpx" or name.startswith("bili_tools.transcript"):
                del sys.modules[name]
        sys.modules["httpx"] = None  # 让 import httpx 抛 ImportError
        reloaded = importlib.import_module("bili_tools.transcript.cli")
        assert reloaded._PART_IMPORT_ERROR is not None
        assert "httpx" in str(reloaded._PART_IMPORT_ERROR)
        assert reloaded.main([BV, "--out", "out"]) == 3
    finally:
        for name in [n for n in sys.modules if n not in saved]:
            del sys.modules[name]
        sys.modules.update(saved)


# ---------------------------------------------------------------------------
# CLI：--check（只读免费接口）
# ---------------------------------------------------------------------------


class _FakeCredential:
    def __init__(self, name: str) -> None:
        self.name = name
        self.kind = "cookie"
        self.value = "SESSDATA=fake-cookie-value"


class _FakeFarm:
    from_file_calls: list[Any] = []

    def __init__(self) -> None:
        self.credentials = {"cred-1": _FakeCredential("cookie1")}

    @classmethod
    def from_file(cls, path: Any, state_file: Any = None) -> "_FakeFarm":
        cls.from_file_calls.append((path, state_file))
        return cls()

    def status(self) -> dict[str, Any]:
        return {
            "count": 1,
            "available": 1,
            "credentials": [
                {"credential_id": "cred-1", "name": "cookie1", "kind": "cookie", "status": "ready"}
            ],
        }

    def get(self, credential_id: str) -> Any:
        return self.credentials.get(credential_id)


class _FakeProbeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _FakeProbeClient:
    """假 httpx 客户端：记录 (url, Authorization)，返回固定状态码或抛固定异常。"""

    def __init__(
        self, *, status_code: int | None = None, error: Exception | None = None
    ) -> None:
        self._status_code = status_code or 200
        self._error = error
        self.requests: list[tuple[str, str]] = []

    async def __aenter__(self) -> "_FakeProbeClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def get(self, url: str, headers: dict[str, str]) -> _FakeProbeResponse:
        self.requests.append((url, headers.get("Authorization", "")))
        if self._error is not None:
            raise self._error
        return _FakeProbeResponse(self._status_code)


def _patch_check_deps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cookie_probe: dict[str, Any] | None = None,
) -> None:
    """--check 的替身：凭证池 + cookie 在线校验（零网络）。"""
    monkeypatch.setattr(cli, "load_credential_farm", lambda: _FakeFarm)

    async def _probe(cookie: str, *, timeout: float = 10.0) -> dict[str, Any]:
        assert cookie == "SESSDATA=fake-cookie-value"   # 只在校验里用，不打印
        return cookie_probe or {"ok": True, "uname": "测试账号"}

    monkeypatch.setattr(cli, "_probe_cookie", _probe)


def _patch_gateway_probe(
    monkeypatch: pytest.MonkeyPatch,
    *,
    reachable: bool,
    reason: str = "",
    calls: list[tuple[str, str]] | None = None,
) -> None:
    """网关探测替身：记录探测地址，绝不真打网络。"""

    async def _probe(
        base_url: str, api_key: str, *, timeout: float = 5.0
    ) -> dict[str, Any]:
        if calls is not None:
            calls.append((base_url, api_key))
        return {
            "reachable": reachable,
            "status": 200 if reachable else None,
            "reason": reason
            or ("HTTP 200" if reachable else "连接失败（ConnectError: 假网络错）"),
        }

    monkeypatch.setattr(cli, "_probe_gateway", _probe)


def test_check_reports_levels_without_paid_calls(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_check_deps(monkeypatch)
    gateway_calls: list[tuple[str, str]] = []
    _patch_gateway_probe(
        monkeypatch, reachable=True, reason="HTTP 200", calls=gateway_calls
    )

    args = _args(check=True, cookie_file=None)
    code = asyncio.run(cli.check_credentials(args))
    out = capsys.readouterr().out

    assert code == 0
    assert "=== B站逐字稿自检 ===" in out
    assert "凭证池号数：1（可用 1）" in out
    assert "在线校验=通过" in out
    assert "转写级可用性：" in out
    # 没配 NEWAPI_KEY：一次探测都不发（零网络），只如实说明跳过
    assert gateway_calls == []
    # 人话名上屏，内部通道名一个都不许露
    assert "- 大模型听音识别（付费）：不可用" in out
    assert "- 大模型校对（付费）：不可用" in out
    assert "- 硅基流动识别（付费）：不可用" in out
    assert "- CC 字幕（免费）" in out
    for internal in ("gemini", "siliconflow", "llm_correction"):
        assert internal not in out
    assert "GPU 烧钱档" in out
    # 没配 NEWAPI_KEY：不真去打网关，只如实说明跳过
    assert "大模型网关连通性：未探测（缺 NEWAPI_KEY" in out
    # 安全红线：cookie 明文绝不进 stdout
    assert "fake-cookie-value" not in out


def test_check_gateway_unreachable_is_red_light(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """NEWAPI_BASE 没配：探默认本机网关；不可达 → 红灯 + 打出实际地址 + 配置引导。"""
    _patch_check_deps(monkeypatch)
    monkeypatch.setenv("NEWAPI_KEY", FAKE_NEWAPI_KEY)
    calls: list[tuple[str, str]] = []
    _patch_gateway_probe(
        monkeypatch,
        reachable=False,
        reason="连接失败（ConnectError: 打不通）",
        calls=calls,
    )

    code = asyncio.run(cli.check_credentials(_args(check=True)))
    out = capsys.readouterr().out

    assert code == 0
    assert calls == [(cli.ASR_DEFAULT_BASE_URL, FAKE_NEWAPI_KEY)]
    # 必说的一句：当前用默认本机网关 + 公网用户该怎么配
    assert "当前用默认本机网关 http://127.0.0.1:3000/v1" in out
    assert "公网用户请在 .env 配 NEWAPI_BASE" in out
    assert "探测结果：不可达" in out
    assert "- 大模型听音识别（付费）：不可用" in out
    assert "网关不可达：当前使用的地址是 http://127.0.0.1:3000/v1" in out
    # 校对级：NEWAPI_BASE 没配时请求会打到 api.openai.com，同样如实红灯
    assert "- 大模型校对（付费）：不可用" in out
    assert "api.openai.com" in out
    # key 明文不上屏
    assert FAKE_NEWAPI_KEY not in out


def test_check_gateway_reachable_with_configured_base(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """NEWAPI_BASE 配了且可达：两个网关级都亮绿灯，不再提默认本机网关。"""
    _patch_check_deps(monkeypatch)
    monkeypatch.setenv("NEWAPI_KEY", FAKE_NEWAPI_KEY)
    monkeypatch.setenv("NEWAPI_BASE", "https://gw.example.com/v1")
    calls: list[tuple[str, str]] = []
    _patch_gateway_probe(monkeypatch, reachable=True, reason="HTTP 200", calls=calls)

    code = asyncio.run(cli.check_credentials(_args(check=True)))
    out = capsys.readouterr().out

    assert code == 0
    assert calls == [("https://gw.example.com/v1", FAKE_NEWAPI_KEY)]
    assert "大模型网关连通性" in out
    assert "探测结果：可达（HTTP 200）" in out
    assert "- 大模型听音识别（付费）：可用" in out
    assert "- 大模型校对（付费）：可用" in out
    assert "默认本机网关" not in out


def test_probe_gateway_status_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """探测只发一个免费 GET（<base>/models），状态码分类成人话结论。"""
    import httpx

    def _install(
        *, status_code: int | None = None, error: Exception | None = None
    ) -> _FakeProbeClient:
        fake = _FakeProbeClient(status_code=status_code, error=error)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: fake)
        return fake

    ok = _install(status_code=200)
    result = asyncio.run(cli._probe_gateway("https://gw.example.com/v1/", "fake-key"))
    assert result["reachable"] is True and result["status"] == 200
    assert ok.requests == [("https://gw.example.com/v1/models", "Bearer fake-key")]

    _install(status_code=401)
    result = asyncio.run(cli._probe_gateway("https://gw.example.com/v1", "fake-key"))
    assert result["reachable"] is True and "key 被拒绝" in result["reason"]

    _install(status_code=503)
    result = asyncio.run(cli._probe_gateway("https://gw.example.com/v1", "fake-key"))
    assert result["reachable"] is True and "服务异常" in result["reason"]

    _install(error=httpx.ReadTimeout("探测超时"))
    result = asyncio.run(cli._probe_gateway("https://gw.example.com/v1", "fake-key"))
    assert result["reachable"] is False and result["status"] is None
    assert "ReadTimeout" in result["reason"]


@pytest.mark.parametrize("status", [401, 403, 503])
def test_check_gateway_reachable_but_not_success_is_red_light(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
) -> None:
    """P1 回归：网关可达但应答非 2xx（key 被拒/服务异常）——该级必须红灯。

    走真实 `_probe_gateway`（假 httpx.AsyncClient），钉的是 --check 最终输出：
    光「可达」不给绿灯，必须带实际地址与被拒/异常原因。
    """
    import httpx

    _patch_check_deps(monkeypatch)
    monkeypatch.setenv("NEWAPI_KEY", FAKE_NEWAPI_KEY)
    monkeypatch.setenv("NEWAPI_BASE", "https://gw.example.com/v1")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: _FakeProbeClient(status_code=status)
    )

    code = asyncio.run(cli.check_credentials(_args(check=True)))
    out = capsys.readouterr().out

    assert code == 0
    # 两个网关级都不许亮绿灯
    assert "- 大模型听音识别（付费）：不可用" in out
    assert "- 大模型校对（付费）：不可用" in out
    assert "（付费）：可用" not in out
    # 红灯必须带实际地址与原因
    assert "当前使用的地址是 https://gw.example.com/v1" in out
    assert f"HTTP {status}" in out
    if status in (401, 403):
        assert "key 被拒绝" in out
    else:
        assert "服务异常" in out
    assert "可达但应答异常" in out
    # key 明文不上屏
    assert FAKE_NEWAPI_KEY not in out


def test_gateway_level_state_judges_by_success_status() -> None:
    """单元口径：只有 2xx 是绿灯；401/403/5xx/状态缺失一律红灯带地址。"""
    base = {
        "configured": True,
        "base_configured": True,
        "base": "https://gw.example.com/v1",
    }

    def _gw(**kw: Any) -> dict[str, Any]:
        return {**base, "reachable": True, **kw}

    ok = cli._gateway_level_state("gemini", _gw(status=200, reason="HTTP 200"))
    assert ok[0] == "可用" and "https://gw.example.com/v1" in ok[1]

    for status, reason in (
        (401, "HTTP 401（网关可达，但 key 被拒绝，请核对 NEWAPI_KEY）"),
        (403, "HTTP 403（网关可达，但 key 被拒绝，请核对 NEWAPI_KEY）"),
        (503, "HTTP 503（网关可达但服务异常）"),
        (404, "HTTP 404（网关可达，但探测未返回成功，请核对 NEWAPI_BASE 路径）"),
    ):
        for level in ("gemini", "llm_correction", "siliconflow"):
            state, detail = cli._gateway_level_state(level, _gw(status=status, reason=reason))
            assert state == "不可用", (level, status)
            assert "当前使用的地址是 https://gw.example.com/v1" in detail
            assert reason in detail

    # 可达但没有成功状态码（异常应答）也不许绿灯
    state, _ = cli._gateway_level_state("gemini", _gw(status=None, reason="?"))
    assert state == "不可用"
    # 2xx 边缘（204）也算成功
    assert cli._gateway_level_state("gemini", _gw(status=204, reason="HTTP 204"))[0] == "可用"


def test_check_offline_when_probe_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "load_credential_farm", lambda: _FakeFarm)

    async def _probe(cookie: str, *, timeout: float = 10.0) -> dict[str, Any]:
        return {"ok": False, "reason": "未登录（code=-101，cookie 可能已失效）"}

    monkeypatch.setattr(cli, "_probe_cookie", _probe)
    code = asyncio.run(cli.check_credentials(_args(check=True)))
    out = capsys.readouterr().out

    assert code == 0
    assert "在线校验=失败" in out
    assert "受限（无在线凭证，大概率拿不到字幕轨）" in out
    assert "请让用户重新扫码补号" in out


# --check 的 .env 定位行（M11）：完整路径 + 存在状态 + 复制模板提示


def test_check_prints_env_path_when_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """.env 不存在（缺 key 场景）：打印完整绝对路径 + 「先复制模板」+ 三终端复制命令。"""
    _patch_check_deps(monkeypatch)
    monkeypatch.setattr(cli, "DEFAULT_ENV_FILE", tmp_path / ".env")

    code = asyncio.run(cli.check_credentials(_args(check=True)))
    out = capsys.readouterr().out

    assert code == 0
    assert f"配置文件 .env：{tmp_path / '.env'}（不存在）" in out
    assert "还没创建" in out and "先复制模板" in out
    assert "cp .env.example .env" in out
    assert "Copy-Item .env.example .env" in out
    assert "copy .env.example .env" in out
    assert "NEWAPI_KEY" in out and "NEWAPI_BASE" in out
    # 位置靠前：.env 定位在凭证池文件行之前
    assert out.index("配置文件 .env") < out.index("凭证池文件")


def test_check_prints_env_path_when_exists(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """.env 存在（已配 key 场景）：定位行照打，提示打开编辑，绝不读取/打印文件内容。"""
    _patch_check_deps(monkeypatch)
    _patch_gateway_probe(monkeypatch, reachable=True, reason="HTTP 200")
    env_file = tmp_path / ".env"
    env_file.write_text("NEWAPI_KEY=fake-content-never-print\n", encoding="utf-8")
    monkeypatch.setattr(cli, "DEFAULT_ENV_FILE", env_file)
    monkeypatch.setenv("NEWAPI_KEY", FAKE_NEWAPI_KEY)

    code = asyncio.run(cli.check_credentials(_args(check=True)))
    out = capsys.readouterr().out

    assert code == 0
    assert f"配置文件 .env：{env_file}（存在）" in out
    assert "用编辑器打开这个文件" in out
    assert "NEWAPI_KEY / NEWAPI_BASE" in out
    # 文件内容一个字都不许上屏（key 只在探测头里用，不落输出）
    assert "fake-content-never-print" not in out
    assert FAKE_NEWAPI_KEY not in out


def test_check_env_path_independent_of_cwd_and_same_as_repo_root(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """路径与 repo_root 同源、不依赖运行目录：换目录跑，打印的仍是仓根路径。"""
    _patch_check_deps(monkeypatch)
    monkeypatch.chdir(tmp_path)

    code = asyncio.run(cli.check_credentials(_args(check=True)))
    out = capsys.readouterr().out

    assert code == 0
    assert f"配置文件 .env：{cli.REPO_ROOT / '.env'}" in out
    # 与凭证池同源：两行打印的是同一个仓根（DEFAULT_COOKIE_FILE 就在 REPO_ROOT 下）
    pool_line = next(line for line in out.splitlines() if "凭证池文件：" in line)
    assert str(cli.DEFAULT_COOKIE_FILE) in pool_line
    assert str(cli.REPO_ROOT / ".data") in pool_line


def test_env_path_constant_matches_repo_root() -> None:
    """常量口径：DEFAULT_ENV_FILE 就是 REPO_ROOT/.env，与凭证池同一来源。"""
    assert cli.DEFAULT_ENV_FILE == cli.REPO_ROOT / ".env"
    assert cli.DEFAULT_ENV_FILE.parent == cli.DEFAULT_COOKIE_FILE.parent.parent
