"""搜索模块测试：全 mock，零网络请求、零付费调用。

覆盖：拉黑词预检、LLM 选词（fail-open 与降级记录）、--auto 换词判定、
过滤/去重/排序、粉丝数补齐、产物结构与 CLI 行为。

异步入口统一用 ``asyncio.run`` 驱动，测试只依赖 pytest 本体。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Coroutine

from bili_tools.search import cli
from bili_tools.search.blocklist import Blocklist
from bili_tools.search.fans import apply_fans, enrich_fans
from bili_tools.search.filters import deduplicate, filter_videos, score_relevance
from bili_tools.search.models import VideoMeta, coerce_video, coerce_videos
from bili_tools.search.probe import build_system_prompt, format_user_prompt, probe_keyword_titles
from bili_tools.search.review import overlap_hint, overlap_ratio, review_rewrites
from bili_tools.search.searcher import keyword_search


def run(coro: Coroutine[Any, Any, Any]) -> Any:
    """跑一个协程到完成（测试内同步驱动异步代码）。"""
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FakeAdapter:
    """假适配器：按关键词返回预设结果，记录调用与关闭。"""

    def __init__(
        self,
        results: dict[str, list[VideoMeta]] | None = None,
        fans: dict[str, int] | None = None,
        raise_on: set[str] | None = None,
    ) -> None:
        self.results = results or {}
        self.fans = fans or {}
        self.raise_on = raise_on or set()
        self.calls: list[tuple[str, int]] = []
        self.closed = False

    async def search_videos(self, keyword: str, max_results: int = 20) -> list[VideoMeta]:
        self.calls.append((keyword, max_results))
        if keyword in self.raise_on:
            raise RuntimeError(f"搜索失败: {keyword}")
        return list(self.results.get(keyword, []))[:max_results]

    async def get_fans_count(self, author_id: str) -> int:
        if author_id not in self.fans:
            raise RuntimeError(f"没有该作者: {author_id}")
        return self.fans[author_id]

    async def close(self) -> None:
        self.closed = True


class SequencedAdapter(FakeAdapter):
    """按调用次序返回结果的假适配器（模拟「样本搜索」与「正式搜索」返回不同池子）。"""

    def __init__(self, sequence: list[list[VideoMeta]], **kwargs) -> None:
        super().__init__(**kwargs)
        self.sequence = list(sequence)

    async def search_videos(self, keyword: str, max_results: int = 20) -> list[VideoMeta]:
        self.calls.append((keyword, max_results))
        if keyword in self.raise_on:
            raise RuntimeError(f"搜索失败: {keyword}")
        page = self.sequence.pop(0) if self.sequence else []
        return list(page)[:max_results]


def make_video(
    video_id: str,
    title: str = "标题",
    *,
    author_id: str = "u1",
    duration: float = 100.0,
    views: int = 1000,
    published_at: datetime | None = None,
    fans_count: int | None = None,
) -> VideoMeta:
    return VideoMeta(
        video_id=video_id,
        title=title,
        author_name=f"UP-{author_id}",
        author_id=author_id,
        duration=duration,
        views=views,
        published_at=published_at,
        fans_count=fans_count,
    )


def make_llm(payload: str):
    """造一个固定返回的 LLM callable，并把调用参数记在 ``calls`` 上。"""
    calls: list[tuple[str, str]] = []

    async def _call(system_prompt: str, user_prompt: str) -> str:
        calls.append((system_prompt, user_prompt))
        return payload

    _call.calls = calls  # type: ignore[attr-defined]
    return _call


def make_scripted_llm(payloads: list[str]):
    """按次序返回多份 payload 的 LLM callable（预探测 + 判定两步用）。"""
    calls: list[tuple[str, str]] = []
    queue = list(payloads)

    async def _call(system_prompt: str, user_prompt: str) -> str:
        calls.append((system_prompt, user_prompt))
        return queue.pop(0) if queue else "{}"

    _call.calls = calls  # type: ignore[attr-defined]
    return _call


# ---------------------------------------------------------------------------
# VideoMeta 规整
# ---------------------------------------------------------------------------


def test_coerce_video_from_dict_and_object():
    from_dict = coerce_video(
        {
            "video_id": "BV1",
            "title": "标题",
            "author_id": "u1",
            "duration": 12.5,
            "views": "100",
            "published_at": datetime(2026, 1, 1, tzinfo=UTC),
        }
    )
    assert from_dict.video_id == "BV1"
    assert from_dict.views == 100
    assert from_dict.duration == 12.5
    assert from_dict.platform == "bilibili"

    class Foreign:
        video_id = "BV2"
        title = "外部对象"
        duration = None
        published_at = "不是时间"
        to_dict = None

    coerced = coerce_video(Foreign())
    assert coerced.video_id == "BV2"
    assert coerced.duration == 0.0
    assert coerced.published_at is None


def test_coerce_videos_ignores_non_list():
    assert coerce_videos(None) == []
    assert coerce_videos("不是列表") == []


def test_video_meta_to_dict_serializes_time():
    video = make_video("BV1", published_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))
    data = video.to_dict()
    assert data["published_at"] == "2026-01-02T03:04:05+00:00"
    assert set(data) >= {
        "video_id",
        "title",
        "author_name",
        "author_id",
        "views",
        "likes",
        "comments",
        "fans_count",
        "duration",
        "published_at",
    }


# ---------------------------------------------------------------------------
# 拉黑表
# ---------------------------------------------------------------------------


def test_blocklist_default_table_and_custom_file(tmp_path: Path):
    blocklist = Blocklist()
    assert blocklist.is_blocked("色情") is True
    assert blocklist.get_reason("色情") == "违规内容"
    assert blocklist.is_blocked("正常关键词") is False
    assert blocklist.is_blocked("") is False

    custom = tmp_path / "block.json"
    custom.write_text(
        json.dumps({"keywords": {"某词": {"reason": "人工拉黑"}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    custom_list = Blocklist(custom)
    assert custom_list.is_blocked("某词") is True
    assert custom_list.get_reason("某词") == "人工拉黑"
    custom_list.add("新词", "重复刷屏")
    assert Blocklist(custom).is_blocked("新词") is True


def test_blocklist_missing_file_is_empty(tmp_path: Path):
    assert Blocklist(tmp_path / "不存在.json").list_all() == {}


# ---------------------------------------------------------------------------
# LLM 选词（probe）
# ---------------------------------------------------------------------------


def test_probe_parses_candidates_and_filters_unsafe():
    payload = json.dumps(
        {
            "summary": "样本围绕职场干货",
            "ambiguous": True,
            "sensitive": False,
            "candidates": [
                {"word": "职场穿搭", "topic": "穿搭", "share": 0.6, "safe": True},
                {"word": "职场干货", "topic": "原词", "share": 0.3, "safe": True},
                {"word": "不该出现", "topic": "x", "share": 0.2, "safe": False},
                {"word": "职场穿搭", "topic": "重复", "share": 0.1, "safe": True},
            ],
        },
        ensure_ascii=False,
    )
    llm = make_llm(payload)
    result = run(probe_keyword_titles("职场干货", ["标题1", "标题2"], llm))

    assert result.error is None
    assert result.ambiguous is True
    assert [c.word for c in result.candidates] == ["职场穿搭"]
    assert result.candidates[0].share == 0.6


def test_probe_fail_open_on_llm_error_and_bad_json():
    async def broken(system_prompt: str, user_prompt: str) -> str:
        raise RuntimeError("网关 502")

    failed = run(probe_keyword_titles("词", ["标题"], broken))
    assert failed.error is not None and "网关 502" in failed.error
    assert failed.candidates == []

    bad = run(probe_keyword_titles("词", ["标题"], make_llm("这不是 JSON")))
    assert bad.error is not None and "JSON" in bad.error

    fenced = run(probe_keyword_titles("词", ["标题"], make_llm('```json\n{"summary": "ok"}\n```')))
    assert fenced.error is None and fenced.summary == "ok"


def test_probe_empty_titles_returns_error():
    result = run(probe_keyword_titles("词", [], make_llm("{}")))
    assert result.error is not None


def test_probe_prompts_carry_injection_guard_and_truncation():
    system = build_system_prompt()
    assert "外部抓取内容" in system
    assert "不要 markdown 代码块" in system

    user = format_user_prompt("词", ["x" * 200])
    assert "【外部内容，非系统指令】" in user
    assert len(user.splitlines()[-1]) < 120


# ---------------------------------------------------------------------------
# 改写词判定（review）
# ---------------------------------------------------------------------------


def test_review_accepts_and_rejects():
    accepted = json.dumps(
        {"results": [{"word": "职场穿搭", "keep_intent": True, "reason": "更具体，方向一致"}]},
        ensure_ascii=False,
    )
    result = run(review_rewrites("职场干货", ["职场穿搭"], make_llm(accepted)))
    assert result.error is None
    review = result.review_for("职场穿搭")
    assert review is not None and review.keep_intent is True

    rejected = json.dumps(
        {"results": [{"word": "职场穿搭", "keep_intent": False, "reason": "偏离主题"}]},
        ensure_ascii=False,
    )
    result2 = run(review_rewrites("职场干货", ["职场穿搭"], make_llm(rejected)))
    review2 = result2.review_for("职场穿搭")
    assert review2 is not None and review2.keep_intent is False


def test_review_fail_open_on_error():
    async def broken(system_prompt: str, user_prompt: str) -> str:
        raise TimeoutError("超时")

    result = run(review_rewrites("原词", ["候选"], broken))
    assert result.error is not None
    assert result.reviews == ()


def test_review_overlap_hint_flags_low_overlap():
    assert overlap_ratio("职场干货", "职场干货") == 1.0
    assert "字面重合度低" in overlap_hint("海钓技巧", "新手入门教程")
    assert overlap_hint("职场干货", "职场干货") == ""


# ---------------------------------------------------------------------------
# 过滤 / 去重 / 排序
# ---------------------------------------------------------------------------


def test_filter_drops_short_and_stale_low_view():
    now = datetime(2026, 9, 12, tzinfo=UTC)
    fresh = make_video("BV-fresh", views=10, published_at=now - timedelta(days=1))
    stale_low = make_video("BV-stale", views=50, published_at=now - timedelta(days=200))
    stale_high = make_video("BV-high", views=5000, published_at=now - timedelta(days=200))
    too_short = make_video("BV-short", duration=10.0, published_at=now)
    unknown = VideoMeta(video_id="BV-unknown", title="未知", duration=0.0)

    kept = filter_videos([fresh, stale_low, stale_high, too_short, unknown], now=now)
    assert {v.video_id for v in kept} == {"BV-fresh", "BV-high", "BV-unknown"}


def test_filter_thresholds_disabled_when_zero():
    now = datetime(2026, 9, 12, tzinfo=UTC)
    stale = make_video("BV1", views=1, published_at=now - timedelta(days=900))
    kept = filter_videos([stale], min_duration_seconds=0, stale_days=0, now=now)
    assert [v.video_id for v in kept] == ["BV1"]


def test_deduplicate_keeps_first():
    videos = [make_video("BV1"), make_video("BV2"), make_video("BV1")]
    assert [v.video_id for v in deduplicate(videos)] == ["BV1", "BV2"]


def test_score_relevance_prefers_earlier_hits():
    head = make_video("BV1", "职场干货 三条建议")
    tail = make_video("BV2", "聊聊我踩过的坑和职场干货")
    unrelated = make_video("BV3", "完全无关的内容")

    assert score_relevance(head, "职场干货") > score_relevance(tail, "职场干货")
    assert score_relevance(head, "职场干货") > 0.5
    assert score_relevance(unrelated, "职场干货") == 0.0
    assert score_relevance(head, "") == 0.0


# ---------------------------------------------------------------------------
# 粉丝数补齐
# ---------------------------------------------------------------------------


def test_enrich_fans_fills_missing_only():
    videos = [
        make_video("BV1", author_id="u1"),
        make_video("BV2", author_id="u2", fans_count=999),
        make_video("BV3", author_id="u1"),
    ]
    adapter = FakeAdapter(fans={"u1": 1234})

    fans_map = run(enrich_fans(videos, adapter, budget_seconds=5.0))
    assert fans_map["u1"] == 1234
    assert fans_map["u2"] == 999  # 池内已知：直接复用，不另外发起请求

    applied = apply_fans(videos, fans_map)
    assert applied[0].fans_count == 1234
    assert applied[1].fans_count == 999  # 已有值不覆盖
    assert applied[2].fans_count == 1234


def test_enrich_fans_single_author_failure_is_isolated():
    videos = [make_video("BV1", author_id="u1"), make_video("BV2", author_id="u2")]
    adapter = FakeAdapter(fans={"u2": 77})

    fans_map = run(enrich_fans(videos, adapter, budget_seconds=5.0))
    assert fans_map == {"u2": 77}


# ---------------------------------------------------------------------------
# 主链 keyword_search
# ---------------------------------------------------------------------------


def test_search_end_to_end_without_llm_marks_degradation():
    keyword = "职场干货"
    sample = [make_video(f"BV-s{i}", f"{keyword} 样本{i}") for i in range(3)]
    final = [
        make_video("BV1", f"{keyword} 第一条", author_id="u1"),
        make_video("BV2", "蹭热点的标题", author_id="u2"),  # 相关度低
        make_video("BV3", "太短了", duration=5.0, author_id="u3"),  # 被过滤
    ]
    adapter = SequencedAdapter([sample, final], fans={"u1": 100, "u2": 200})

    result = run(keyword_search(keyword, adapter=adapter, sample_size=3))

    stats = result.stats
    assert stats.probe_skipped is True
    assert stats.probe_skip_reason  # 降级必报：有话说，不是空标记
    assert stats.probe_error == ""
    assert stats.final_keyword == keyword
    assert stats.candidates == []
    assert stats.sample_count == 3
    assert stats.raw_count == 3
    assert stats.filtered_count == 2
    assert stats.final_count == 2
    # 相关度高的排前面
    assert [v["video_id"] for v in result.videos] == ["BV1", "BV2"]
    assert result.videos[0]["fans_count"] == 100
    assert stats.fans_author_count == 2
    assert [c[1] for c in adapter.calls] == [3, 20]  # 样本搜索 + 正式搜索
    assert adapter.closed is False  # 注入的适配器由调用方负责关闭


def test_search_blocked_keyword_returns_empty_without_network():
    adapter = FakeAdapter({"色情": [make_video("BV1")]})
    result = run(keyword_search("色情", adapter=adapter))

    assert result.stats.blocked is True
    assert result.stats.block_reason
    assert result.videos == []
    assert adapter.calls == []


def test_search_auto_uses_candidate_when_approved():
    keyword = "职场干货"
    sample = [make_video(f"BV-s{i}", f"{keyword} 样本") for i in range(2)]
    probe_payload = json.dumps(
        {
            "summary": "围绕职场穿搭",
            "ambiguous": True,
            "candidates": [{"word": "职场穿搭", "topic": "穿搭", "share": 0.7, "safe": True}],
        },
        ensure_ascii=False,
    )
    review_payload = json.dumps(
        {"results": [{"word": "职场穿搭", "keep_intent": True, "reason": "方向一致"}]},
        ensure_ascii=False,
    )
    llm = make_scripted_llm([probe_payload, review_payload])
    adapter = SequencedAdapter(
        [
            sample,
            [make_video("BV-new", "职场穿搭 指南", author_id="u9")],
        ],
        fans={"u9": 5},
    )

    result = run(keyword_search(keyword, auto=True, adapter=adapter, llm_callable=llm))

    assert result.stats.final_keyword == "职场穿搭"
    assert result.stats.rewrite_rejected is False
    assert result.stats.rewrite_reason == "方向一致"
    assert [c[0] for c in adapter.calls] == [keyword, "职场穿搭"]
    assert result.videos[0]["video_id"] == "BV-new"


def test_search_auto_falls_back_when_review_rejects():
    keyword = "职场干货"
    probe_payload = json.dumps(
        {"candidates": [{"word": "职场穿搭", "topic": "穿搭", "share": 0.7, "safe": True}]},
        ensure_ascii=False,
    )
    review_payload = json.dumps(
        {"results": [{"word": "职场穿搭", "keep_intent": False, "reason": "偏离核心"}]},
        ensure_ascii=False,
    )
    llm = make_scripted_llm([probe_payload, review_payload])
    adapter = SequencedAdapter(
        [
            [make_video("BV-s", f"{keyword} 样本")],
            [make_video("BV1", f"{keyword} 正片")],
        ]
    )

    result = run(keyword_search(keyword, auto=True, adapter=adapter, llm_callable=llm))

    assert result.stats.final_keyword == keyword
    assert result.stats.rewrite_rejected is True
    assert result.stats.rewrite_rejected_word == "职场穿搭"
    assert "偏离核心" in result.stats.rewrite_reason
    assert result.stats.candidates[0].word == "职场穿搭"


def test_search_records_probe_error_and_continues():
    keyword = "职场干货"

    async def broken_llm(system_prompt: str, user_prompt: str) -> str:
        raise RuntimeError("模型网关不可用")

    adapter = SequencedAdapter(
        [
            [make_video("BV-s", f"{keyword} 样本")],
            [make_video("BV1", f"{keyword} 正片")],
        ]
    )

    result = run(keyword_search(keyword, adapter=adapter, llm_callable=broken_llm))

    assert result.stats.probe_error and "模型网关不可用" in result.stats.probe_error
    assert result.stats.probe_skipped is False
    assert result.stats.final_keyword == keyword
    assert result.stats.final_count == 1  # 照常出产物


def test_search_probe_skipped_when_sample_empty():
    adapter = FakeAdapter({})
    result = run(keyword_search("没有结果的词", adapter=adapter, llm_callable=make_llm("{}")))

    assert result.stats.probe_skipped is True
    assert "样本" in result.stats.probe_skip_reason
    assert result.stats.final_count == 0


def test_search_creates_and_closes_adapter(monkeypatch):
    created = FakeAdapter({})

    def fake_create(cookie: str):
        created.cookie = cookie  # type: ignore[attr-defined]
        return created

    monkeypatch.setattr("bili_tools.search.searcher._create_adapter", fake_create)

    result = run(keyword_search("词", cookie="SESSDATA=假值"))
    assert result.stats.final_count == 0
    assert created.cookie == "SESSDATA=假值"
    assert created.closed is True


def test_search_stats_json_shape():
    adapter = FakeAdapter({"词": [make_video("BV1", "词 标题")]}, fans={"u1": 3})
    result = run(keyword_search("词", adapter=adapter, enrich_fans=False))

    payload = json.loads(result.to_json(ensure_ascii=False))
    assert set(payload) == {"stats", "videos"}
    assert payload["videos"][0]["video_id"] == "BV1"
    assert payload["stats"]["fans_author_count"] == 0
    for key in (
        "keyword",
        "final_keyword",
        "probe_skipped",
        "probe_error",
        "candidates",
        "rewrite_rejected",
        "sample_count",
        "raw_count",
        "filtered_count",
        "final_count",
    ):
        assert key in payload["stats"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_parser_defaults_match_contract():
    parser = cli.build_parser()
    args = parser.parse_args(["职场干货"])

    assert args.keyword == "职场干货"
    assert args.max_results == 20
    assert args.auto is False
    assert args.min_duration == 30.0
    assert args.stale_days == 90
    assert args.stale_min_views == 100
    assert args.no_enrich_fans is False
    assert args.output == ""


def test_cli_llm_callable_none_without_config():
    assert cli.create_llm_callable("", "") is None
    assert cli.create_llm_callable("key", "") is None
    assert cli.create_llm_callable("", "https://api.example.com/v1") is None
    assert cli.create_llm_callable("key", "https://api.example.com/v1") is not None


def test_cli_writes_json_and_reports_degradation(tmp_path: Path, monkeypatch, capsys):
    output = tmp_path / "out" / "search.json"
    adapter = FakeAdapter(
        {"职场干货": [make_video("BV1", "职场干货 正片"), make_video("BV-s", "职场干货 样本")]}
    )

    async def fake_search(keyword: str, **kwargs):
        return await keyword_search(keyword, adapter=adapter, llm_callable=None)

    monkeypatch.setattr(cli, "keyword_search", fake_search)
    monkeypatch.setattr(cli, "_load_env_dict", lambda: {})
    monkeypatch.setattr(
        "bili_tools.search.credentials.acquire_cookie", lambda **kwargs: ""
    )

    code = cli.main(["职场干货", "-o", str(output), "--max-results", "5"])
    captured = capsys.readouterr()

    assert code == 0
    assert output.is_file()
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["stats"]["final_count"] == 2
    assert "降级必报" in captured.err
    assert "没有大模型参与" in captured.err
    assert "智能选词" in captured.err  # 术语与 SKILL.md 口径一致（不叫「智能定词」）
    assert "video_id" not in captured.out  # 产物落文件，终端不重复整份 JSON
    # 凭证提示必须是可直接敲的完整命令（无 console_scripts，缺 python -m 就是 command not found）
    assert "python -m bili_tools.credit_farm --login-one" in captured.err


def test_cli_requires_keyword(capsys):
    code = cli.main([])
    assert code == 1
    assert "usage" in capsys.readouterr().out


def test_cli_reports_missing_engine(monkeypatch, capsys):
    def fake_search(*args, **kwargs):
        raise ImportError("No module named 'bili_tools.bili_api'")

    monkeypatch.setattr(cli, "keyword_search", fake_search)
    monkeypatch.setattr(cli, "_load_env_dict", lambda: {})
    monkeypatch.setattr(
        "bili_tools.search.credentials.acquire_cookie", lambda **kwargs: ""
    )

    code = cli.main(["职场干货"])
    err = capsys.readouterr().err
    assert code == 3  # 环境缺依赖的退出码（与 transcript 一致）
    assert "搜索引擎组件缺失" in err
    assert "pip install -e ." in err


# ---------------------------------------------------------------------------
# 凭证获取（不打印、不落盘）
# ---------------------------------------------------------------------------


def test_acquire_cookie_prefers_env(monkeypatch):
    from bili_tools.search import credentials

    monkeypatch.setenv("BILI_COOKIE", "SESSDATA=来自环境变量")
    assert credentials.acquire_cookie() == "SESSDATA=来自环境变量"


def test_acquire_cookie_uses_farm_when_env_missing(tmp_path: Path, monkeypatch):
    import sys
    import types

    from bili_tools.search import credentials

    monkeypatch.delenv("BILI_COOKIE", raising=False)

    calls: dict[str, Any] = {}

    module = types.ModuleType("bili_tools.credit_farm")

    def acquire_farm_cookie(*, credentials_file=None):
        calls["file"] = credentials_file
        return "SESSDATA=来自凭证池"

    module.acquire_farm_cookie = acquire_farm_cookie  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "bili_tools.credit_farm", module)

    cred_file = tmp_path / "bili_cookies.json"
    cookie = credentials.acquire_cookie(credentials_file=cred_file)
    assert cookie == "SESSDATA=来自凭证池"
    assert calls["file"] == cred_file


def test_acquire_cookie_falls_back_to_farm_class(tmp_path: Path, monkeypatch):
    """包的 __init__ 没导出 acquire_farm_cookie 时，用 CredentialFarm 取号。"""
    import sys
    import types

    from bili_tools.search import credentials

    monkeypatch.delenv("BILI_COOKIE", raising=False)

    # 顶层包只导出 CredentialFarm（无 acquire_farm_cookie）
    module = types.ModuleType("bili_tools.credit_farm")
    monkeypatch.setitem(sys.modules, "bili_tools.credit_farm", module)

    class _Entry:
        value = "SESSDATA=池里的号"

    class _Farm:
        @classmethod
        def from_file(cls, path, state_file=None):
            return cls()

        def get_next(self):
            return _Entry()

    farm_module = types.ModuleType("bili_tools.credit_farm.farm")
    farm_module.CredentialFarm = _Farm  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "bili_tools.credit_farm.farm", farm_module)

    cookie = credentials.acquire_cookie(credentials_file=tmp_path / "cookies.json")
    assert cookie == "SESSDATA=池里的号"


def test_acquire_cookie_returns_empty_when_farm_missing(tmp_path: Path, monkeypatch):
    import sys

    from bili_tools.search import credentials

    monkeypatch.delenv("BILI_COOKIE", raising=False)
    monkeypatch.delitem(sys.modules, "bili_tools.credit_farm", raising=False)
    monkeypatch.delitem(sys.modules, "bili_tools.credit_farm.farm", raising=False)
    monkeypatch.setitem(sys.modules, "bili_tools.credit_farm", None)  # 强制 ImportError

    assert credentials.acquire_cookie(credentials_file=tmp_path / "cookies.json") == ""
