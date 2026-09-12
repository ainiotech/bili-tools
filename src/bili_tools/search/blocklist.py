"""关键词拉黑表（数据文件持久化，纯 stdlib）。

预检在搜索链路最前面：命中拉黑表的关键词直接返回空结果并带出原因，
不发起任何网络请求。数据文件默认取包内 ``data/blocklist.json``，
文件缺失或损坏时视为空表（fail-open，不阻断搜索）。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 默认拉黑表：包目录下的 data/blocklist.json
_DEFAULT_BLOCKLIST_PATH = Path(__file__).parent / "data" / "blocklist.json"


class Blocklist:
    """关键词拉黑表。

    文件格式::

        {
          "keywords": {
            "某关键词": {"reason": "拉黑原因", "source": "manual"},
            ...
          }
        }

    首次查询时加载进内存缓存，之后不再读盘；:meth:`reload` 可热重载。
    """

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path else _DEFAULT_BLOCKLIST_PATH
        self._cache: dict[str, dict[str, str]] | None = None

    # ------------------------------------------------------------------
    # 内部：加载 / 保存
    # ------------------------------------------------------------------

    def _load(self) -> dict[str, dict[str, str]]:
        """加载拉黑表到内存缓存；文件不存在或损坏时返回空表。"""
        if self._cache is not None:
            return self._cache
        if not self._path.exists():
            self._cache = {}
            return self._cache
        try:
            data: Any = json.loads(self._path.read_text(encoding="utf-8"))
            keywords = data.get("keywords", {}) if isinstance(data, dict) else {}
            self._cache = keywords if isinstance(keywords, dict) else {}
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            logger.warning("拉黑表 %s 读取失败，按空表处理: %s", self._path, exc)
            self._cache = {}
        return self._cache

    def _save(self, keywords: dict[str, dict[str, str]]) -> None:
        """写回拉黑表并刷新内存缓存。"""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps({"keywords": keywords}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self._cache = keywords

    # ------------------------------------------------------------------
    # 公共 API
    # ------------------------------------------------------------------

    def is_blocked(self, keyword: str) -> bool:
        """关键词是否被拉黑；空字符串返回 False。"""
        keyword = (keyword or "").strip()
        if not keyword:
            return False
        return keyword in self._load()

    def get_reason(self, keyword: str) -> str | None:
        """拉黑原因；未拉黑返回 None。"""
        keyword = (keyword or "").strip()
        if not keyword:
            return None
        entry = self._load().get(keyword)
        if entry is None:
            return None
        return entry.get("reason", "")

    def add(self, keyword: str, reason: str, source: str = "manual") -> None:
        """拉黑关键词（已存在则更新原因/来源）。"""
        keyword = (keyword or "").strip()
        if not keyword:
            return
        keywords = dict(self._load())
        keywords[keyword] = {"reason": reason, "source": source}
        self._save(keywords)

    def remove(self, keyword: str) -> None:
        """解除拉黑；不存在时静默忽略。"""
        keyword = (keyword or "").strip()
        if not keyword:
            return
        keywords = dict(self._load())
        if keyword in keywords:
            keywords.pop(keyword, None)
            self._save(keywords)

    def list_all(self) -> dict[str, dict[str, str]]:
        """全部拉黑条目（深拷贝，调用方修改不影响内部状态）。"""
        return {kw: dict(entry) for kw, entry in self._load().items()}

    def reload(self) -> None:
        """清除内存缓存，下次查询重新读盘。"""
        self._cache = None
