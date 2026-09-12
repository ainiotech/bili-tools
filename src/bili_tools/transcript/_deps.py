"""跨任务模块的惰性解析（M1/M2 契约，集中一处便于对齐命名）。

转写链要调的兄弟模块——``bili_tools.parser`` / ``bili_tools.config`` /
``bili_tools.bili_api`` / ``bili_tools.credit_farm`` / ``bili_tools.download`` /
``bili_tools.search``——由并行任务交付，契约要求「函数内惰性 import」：本包
在它们未就位时也能被导入与单测。

命名以参考实现为准；少数名字在不同任务书里写法有出入（如适配器类名），
这里给出候选表：命中任一候选即可工作，全不命中时抛中文 ImportError 说明
候选与失败原因，不做静默降级。
"""

from __future__ import annotations

import importlib
from typing import Any, Callable, Sequence

# 候选表：(模块名, 属性名)；按序尝试
_CANDIDATES_PARSER = (("bili_tools.parser", "parse_video_id"),)
_CANDIDATES_B23 = (("bili_tools.parser", "is_b23_link"),)
_CANDIDATES_ENV_LOADER = (("bili_tools.config", "load_dotenv"),)
_CANDIDATES_CONFIG_GETTER = (("bili_tools.config", "get_config"),)
_CANDIDATES_ACQUIRE_COOKIE = (
    ("bili_tools.credit_farm", "acquire_farm_cookie"),
    ("bili_tools.credit_farm.farm_cookie", "acquire_farm_cookie"),
)
_CANDIDATES_CREDENTIAL_FARM = (
    ("bili_tools.credit_farm", "CredentialFarm"),
    ("bili_tools.credit_farm.farm", "CredentialFarm"),
)
_CANDIDATES_ADAPTER = (
    ("bili_tools.bili_api", "BilibiliAPIAdapter"),
    ("bili_tools.bili_api", "BilibiliAdapter"),
)
_CANDIDATES_DOWNLOAD_FACTORY = (
    ("bili_tools.download", "create_bilibili_download_fn"),
    ("bili_tools.download.bilibili_download", "create_bilibili_download_fn"),
)
_CANDIDATES_KEYWORD_SEARCH = (
    ("bili_tools.search.searcher", "keyword_search"),
    ("bili_tools.search", "keyword_search"),
)


def load_attr(candidates: Sequence[tuple[str, str]], what: str) -> Any:
    """按候选 ``(模块, 属性)`` 顺序惰性解析对象；全不命中抛 ImportError。

    Args:
        candidates: 候选表，形如 ``(("pkg.mod", "name"), ...)``。
        what: 中文说明（用于报错与日志，如「视频号解析器」）。

    Returns:
        解析到的对象（函数/类，随候选而定）。

    Raises:
        ImportError: 所有候选都不可用；异常信息含每个候选的失败原因。
    """
    reasons: list[str] = []
    for module_name, attr in candidates:
        try:
            module = importlib.import_module(module_name)
        except ImportError as exc:
            reasons.append(f"{module_name}: {type(exc).__name__}: {exc}")
            continue
        obj = getattr(module, attr, None)
        if obj is None:
            reasons.append(f"{module_name}.{attr} 不存在")
            continue
        return obj
    tried = "、".join(f"{m}.{a}" for m, a in candidates)
    raise ImportError(
        f"{what}未就绪：已尝试 {tried}；失败原因——{'；'.join(reasons)}"
    )


def load_video_id_parser() -> Callable[[str], str | None]:
    """视频号解析器（``bili_tools.parser.parse_video_id``）。"""
    return load_attr(_CANDIDATES_PARSER, "视频号解析器")


def load_b23_matcher() -> Callable[[str], bool]:
    """b23 短链判定（``bili_tools.parser.is_b23_link``）。"""
    return load_attr(_CANDIDATES_B23, "b23 短链判定")


def load_env_loader() -> Callable[[Any], dict[str, str]]:
    """仓根 .env 解析器（``bili_tools.config.load_dotenv``）。"""
    return load_attr(_CANDIDATES_ENV_LOADER, "配置加载器")


def load_config_getter() -> Callable[..., str]:
    """配置取值器（``bili_tools.config.get_config``）。"""
    return load_attr(_CANDIDATES_CONFIG_GETTER, "配置取值器")


def load_acquire_farm_cookie() -> Callable[..., str]:
    """凭证池轮换取号（``bili_tools.credit_farm.acquire_farm_cookie``）。"""
    return load_attr(_CANDIDATES_ACQUIRE_COOKIE, "凭证池取号")


def load_credential_farm() -> Any:
    """凭证池类（``bili_tools.credit_farm.CredentialFarm``）。"""
    return load_attr(_CANDIDATES_CREDENTIAL_FARM, "凭证池")


def load_adapter_class() -> Any:
    """B 站适配器类（``bili_tools.bili_api.BilibiliAPIAdapter``）。"""
    return load_attr(_CANDIDATES_ADAPTER, "B 站适配器")


def load_download_factory() -> Callable[..., Callable[..., Any]]:
    """音频直链接线工厂（``bili_tools.download.create_bilibili_download_fn``）。"""
    return load_attr(_CANDIDATES_DOWNLOAD_FACTORY, "音频下载接线")


def load_keyword_search() -> Callable[..., Any]:
    """关键词搜索（``bili_tools.search.searcher.keyword_search``）。"""
    return load_attr(_CANDIDATES_KEYWORD_SEARCH, "关键词搜索")
