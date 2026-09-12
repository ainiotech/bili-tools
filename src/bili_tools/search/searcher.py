"""关键词搜索主链（``python -m bili_tools.search`` 的引擎）。

链路：拉黑词预检 → 样本搜索 → 可选 LLM 定词（fail-open）→ 正式搜索 →
短视频/陈旧低播放过滤 → 去重 → 相关度排序 → UP 主粉丝数补齐。

产物 JSON 结构固定为 ``{"stats": {...}, "videos": [...]}``（旧 skill 说明书的
格式契约，下游筛选/时段分析直接喂）。

**降级必报**：LLM 定词是可选环节，未配置模型 key 或调用失败时都沿用原词继续，
但 ``stats.probe_skipped`` / ``stats.probe_error`` / ``stats.probe_skip_reason``
会如实记录；交付时必须向用户明说「这一步没有大模型参与」，不许当正常结果悄悄交付。

跨任务模块（``bili_tools.config`` / ``bili_tools.bili_api``）一律在函数内惰性
import，保证未装齐引擎时本模块仍可导入、单测可跑。
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from .blocklist import Blocklist
from .fans import apply_fans, enrich_fans as _enrich_fans
from .filters import deduplicate, filter_videos, score_relevance
from .models import coerce_videos
from .probe import (
    DEFAULT_MAX_CANDIDATES,
    LLMCallable,
    ProbeCandidate,
    probe_keyword_titles,
)
from .review import review_rewrites

logger = logging.getLogger(__name__)

# 默认参数（与旧 skill 说明书一致）
DEFAULT_MAX_RESULTS = 20
DEFAULT_SAMPLE_SIZE = 20
DEFAULT_MIN_DURATION = 30.0
DEFAULT_STALE_DAYS = 90
DEFAULT_STALE_MIN_VIEWS = 100


@dataclass(frozen=True, slots=True)
class CandidateInfo:
    """候选改写词（序列化用）。"""

    word: str
    topic: str
    share: float


@dataclass(slots=True)
class SearchStats:
    """搜索过程统计（累加器，可变）。"""

    keyword: str = ""
    final_keyword: str = ""
    blocked: bool = False
    block_reason: str = ""
    probe_skipped: bool = False
    probe_skip_reason: str = ""
    probe_error: str = ""
    probe_summary: str = ""
    probe_ambiguous: bool = False
    probe_sensitive: bool = False
    probe_sensitive_reason: str = ""
    candidates: list[CandidateInfo] = field(default_factory=list)
    # 改写词判定：rejected=True 表示候选词没被采用（命中拉黑表/AI 判不通过/判定失败），
    # 已回退原词；reason 记录判定理由（通过或拒绝都留痕，可审计）
    rewrite_rejected: bool = False
    rewrite_rejected_word: str = ""
    rewrite_reason: str = ""
    no_candidate_reason: str = ""
    sample_count: int = 0
    raw_count: int = 0
    filtered_count: int = 0
    final_count: int = 0
    fans_filled_count: int = 0
    fans_author_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "keyword": self.keyword,
            "final_keyword": self.final_keyword,
            "blocked": self.blocked,
            "block_reason": self.block_reason,
            "probe_skipped": self.probe_skipped,
            "probe_skip_reason": self.probe_skip_reason,
            "probe_error": self.probe_error,
            "probe_summary": self.probe_summary,
            "probe_ambiguous": self.probe_ambiguous,
            "probe_sensitive": self.probe_sensitive,
            "probe_sensitive_reason": self.probe_sensitive_reason,
            "candidates": [
                {"word": c.word, "topic": c.topic, "share": c.share}
                for c in self.candidates
            ],
            "rewrite_rejected": self.rewrite_rejected,
            "rewrite_rejected_word": self.rewrite_rejected_word,
            "rewrite_reason": self.rewrite_reason,
            "no_candidate_reason": self.no_candidate_reason,
            "sample_count": self.sample_count,
            "raw_count": self.raw_count,
            "filtered_count": self.filtered_count,
            "final_count": self.final_count,
            "fans_filled_count": self.fans_filled_count,
            "fans_author_count": self.fans_author_count,
        }


@dataclass(frozen=True, slots=True)
class SearchResult:
    """关键词搜索结果。"""

    stats: SearchStats = field(default_factory=SearchStats)
    videos: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"stats": self.stats.to_dict(), "videos": self.videos}

    def to_json(self, ensure_ascii: bool = False) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=ensure_ascii, indent=2)


def _create_adapter(cookie: str) -> Any:
    """惰性创建 B 站适配器（M1 契约：``bili_tools.bili_api.BilibiliAPIAdapter``）。"""
    from bili_tools.bili_api import BilibiliAPIAdapter

    return BilibiliAPIAdapter(cookie=cookie)


async def keyword_search(
    keyword: str,
    *,
    max_results: int = DEFAULT_MAX_RESULTS,
    auto: bool = False,
    cookie: str = "",
    llm_callable: LLMCallable | None = None,
    adapter: Any | None = None,
    blocklist: Blocklist | None = None,
    sample_size: int = DEFAULT_SAMPLE_SIZE,
    min_duration: float = DEFAULT_MIN_DURATION,
    stale_days: int = DEFAULT_STALE_DAYS,
    stale_min_views: int = DEFAULT_STALE_MIN_VIEWS,
    enrich_fans: bool = True,
    fans_concurrency: int = 5,
    fans_budget_seconds: float = 30.0,
    fans_per_author_timeout: float | None = None,
    known_fans: dict[str, int] | None = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
) -> SearchResult:
    """关键词搜视频主入口。

    Args:
        keyword: 搜索关键词。
        max_results: 最大结果数。
        auto: 是否自动采用首选候选词（还需经判定模型复核方向）。
        cookie: B 站凭证；空串时适配器按未登录处理。
        llm_callable: 注入的模型 callable；None 时定词环节跳过并如实记录。
        adapter: 注入的适配器（测试用）；None 时按 cookie 惰性创建。
        blocklist: 拉黑表；None 时用包内默认表。
        sample_size: 样本搜索条数（喂给定词环节）。
        min_duration: 最低时长（秒），低于则过滤。
        stale_days: 陈旧天数阈值。
        stale_min_views: 陈旧视频最低播放量阈值。
        enrich_fans: 是否补齐 UP 主粉丝数（公开接口，免费）。
        fans_concurrency: 粉丝补齐并发数。
        fans_budget_seconds: 粉丝补齐总时限预算（秒）。
        fans_per_author_timeout: 粉丝补齐每作者超时（秒）；None 只受总预算约束。
        known_fans: 已知粉丝映射（跨 run 缓存），补查前先应用。
        max_candidates: 定词环节最多采纳的候选词数。

    Returns:
        SearchResult：``videos`` 为最终清单，``stats`` 记录全链路统计与降级信息。
    """
    stats = SearchStats(keyword=keyword, final_keyword=keyword)

    # 1. 拉黑词预检（命中即返回空清单，不发任何请求）
    bl = blocklist or Blocklist()
    if bl.is_blocked(keyword):
        reason = bl.get_reason(keyword) or "已拉黑"
        stats.blocked = True
        stats.block_reason = reason
        logger.info("关键词已被拉黑，跳过搜索: %s", reason)
        return SearchResult(stats=stats, videos=[])

    # 2. 样本搜索
    owns_adapter = adapter is None
    if owns_adapter:
        adapter = _create_adapter(cookie)

    try:
        sample_videos = []
        try:
            sample_videos = coerce_videos(
                await adapter.search_videos(keyword, max_results=sample_size)
            )
        except Exception as exc:  # noqa: BLE001 - 样本失败不阻断链
            logger.warning("样本搜索失败（继续走原词）: %s", exc)

        stats.sample_count = len(sample_videos)
        titles = [v.title for v in sample_videos]

        # 3. LLM 定词（可选，fail-open）
        candidates: list[ProbeCandidate] = []
        if llm_callable is None:
            stats.probe_skipped = True
            stats.probe_skip_reason = "未配置大模型（缺 key 或 base_url），定词环节未参与"
            logger.info("未配置大模型，定词环节跳过")
        elif not sample_videos:
            stats.probe_skipped = True
            stats.probe_skip_reason = (
                "样本搜索无结果，没有可交给大模型的素材，定词环节未参与"
            )
            logger.info("样本搜索无结果，定词环节跳过")
        else:
            try:
                probe_result = await probe_keyword_titles(
                    keyword, titles, llm_callable, max_candidates=max_candidates
                )
                if probe_result.error:
                    stats.probe_error = probe_result.error
                    logger.info("定词环节失败（沿用原词）: %s", probe_result.error)
                else:
                    stats.probe_summary = probe_result.summary
                    stats.probe_ambiguous = probe_result.ambiguous
                    stats.probe_sensitive = probe_result.sensitive
                    stats.probe_sensitive_reason = probe_result.sensitive_reason
                    stats.no_candidate_reason = probe_result.no_candidate_reason
                    candidates = probe_result.candidates
                    if probe_result.sensitive:
                        reason = probe_result.sensitive_reason or "大模型判定关键词敏感"
                        stats.blocked = True
                        stats.block_reason = reason
                        logger.info("关键词被判定敏感（仅标记，继续搜索）: %s", reason)
            except Exception as exc:  # noqa: BLE001 - fail-open：沿用原词
                stats.probe_error = str(exc)
                logger.warning("定词环节异常（沿用原词）: %s", exc)

        # 4. 定词：--auto 采用首选候选词（还需判定模型确认方向未跑偏），否则沿用原词
        final_keyword = keyword
        if auto and candidates:
            candidate_word = candidates[0].word
            if bl.is_blocked(candidate_word):
                stats.rewrite_rejected = True
                stats.rewrite_rejected_word = candidate_word
                stats.rewrite_reason = "改写词命中拉黑表，拒绝采用"
                logger.warning("候选词命中拉黑表，回退原词")
            else:
                # candidates 非空 ⇒ 定词环节已跑通 ⇒ llm_callable 必非空
                assert llm_callable is not None
                review_result = await review_rewrites(
                    keyword,
                    [candidate_word],
                    llm_callable,
                    sample_summary=stats.probe_summary,
                    sample_titles=titles,
                )
                if review_result.error is not None:
                    stats.rewrite_rejected = True
                    stats.rewrite_rejected_word = candidate_word
                    stats.rewrite_reason = f"AI 判定失败：{review_result.error}"
                    logger.warning("候选词判定失败，回退原词: %s", review_result.error)
                else:
                    review = review_result.review_for(candidate_word)
                    if review is not None and review.keep_intent:
                        final_keyword = candidate_word
                        stats.rewrite_reason = review.reason
                        logger.info("采用候选词搜索（%s）", review.reason)
                    else:
                        reason = (
                            review.reason
                            if review is not None
                            else "AI 判定结果缺少该候选词条目"
                        )
                        stats.rewrite_rejected = True
                        stats.rewrite_rejected_word = candidate_word
                        stats.rewrite_reason = reason
                        logger.warning("候选词方向跑偏，回退原词: %s", reason)

        stats.final_keyword = final_keyword
        stats.candidates = [
            CandidateInfo(word=c.word, topic=c.topic, share=c.share)
            for c in candidates
        ]

        # 5. 正式搜索
        videos = []
        try:
            videos = coerce_videos(
                await adapter.search_videos(final_keyword, max_results=max_results)
            )
        except Exception as exc:  # noqa: BLE001 - 正式搜索失败返回空清单
            logger.warning("正式搜索失败: %s", exc)
        stats.raw_count = len(videos)

        # 6. 过滤 + 去重
        filtered = filter_videos(
            videos,
            min_duration_seconds=min_duration,
            stale_days=stale_days,
            stale_min_views=stale_min_views,
        )
        stats.filtered_count = len(filtered)
        deduped = deduplicate(filtered)

        # 7. 粉丝数补齐（fail-open）
        if enrich_fans and deduped:
            try:
                if known_fans:
                    deduped = apply_fans(deduped, known_fans)
                before = sum(1 for v in deduped if v.fans_count is not None)
                fans_map = await _enrich_fans(
                    deduped,
                    adapter,
                    concurrency=fans_concurrency,
                    budget_seconds=fans_budget_seconds,
                    per_author_timeout=fans_per_author_timeout,
                )
                if fans_map:
                    deduped = apply_fans(deduped, fans_map)
                    stats.fans_filled_count = (
                        sum(1 for v in deduped if v.fans_count is not None) - before
                    )
                    stats.fans_author_count = len(fans_map)
                    logger.info(
                        "粉丝补齐: %d 位 UP 主 / 补 %d 条",
                        stats.fans_author_count,
                        stats.fans_filled_count,
                    )
            except Exception as exc:  # noqa: BLE001 - 补齐失败不阻断出清单
                logger.warning("粉丝补齐失败（清单照常产出）: %s", exc)

        # 8. 相关度排序后截断
        scored = [(v, score_relevance(v, final_keyword)) for v in deduped]
        scored.sort(key=lambda item: item[1], reverse=True)
        final_videos = [v for v, _ in scored[:max_results]]
        stats.final_count = len(final_videos)

        return SearchResult(
            stats=stats,
            videos=[v.to_dict() for v in final_videos],
        )
    finally:
        if owns_adapter and adapter is not None:
            close = getattr(adapter, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception as exc:  # noqa: BLE001 - 关连接失败不影响结果
                    logger.warning("适配器关闭失败: %s", exc)


def run_search(keyword: str, **kwargs: Any) -> SearchResult:
    """同步包装（CLI 用）：内部 ``asyncio.run``。"""
    return asyncio.run(keyword_search(keyword, **kwargs))
