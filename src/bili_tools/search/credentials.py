"""凭证获取（只取用，不打印）。

顺序：环境变量 ``BILI_COOKIE`` 优先（服务器/CI 场景），取不到再从本地凭证池
轮转取一个可用账号。凭证池与轮换逻辑归 ``bili_tools.credit_farm``（本模块只在
函数内惰性 import，不依赖其文件在开发期是否存在）。

**安全约束**：本模块只返回 cookie 值本身，绝不写日志、绝不进产物；调用方也
不得把返回值打印或落盘。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

# 凭证池文件环境变量（不设置时按默认位置探测）
CREDENTIALS_FILE_ENV = "BILI_CREDENTIALS_FILE"

# 默认凭证池相对路径（相对当前工作目录 / 包所在仓根）
_DEFAULT_CREDENTIALS_REL = Path(".data") / "bili_cookies.json"


def default_credentials_file() -> Path:
    """凭证池文件默认位置：当前工作目录下没有时回退到包所在仓根。"""
    env_value = os.environ.get(CREDENTIALS_FILE_ENV, "").strip()
    if env_value:
        return Path(env_value)

    cwd_candidate = Path.cwd() / _DEFAULT_CREDENTIALS_REL
    if cwd_candidate.is_file():
        return cwd_candidate
    # search/credentials.py -> bili_tools -> src -> 仓根
    repo_root = Path(__file__).resolve().parents[3]
    return repo_root / _DEFAULT_CREDENTIALS_REL


def acquire_cookie(*, credentials_file: Path | str | None = None) -> str:
    """取一个可用 cookie；取不到返回空串（调用方须如实告知未取到）。

    凭证池缺失、为空、读池失败都走同一个结果：空串。日志只记状态，不记值。
    """
    env_cookie = os.environ.get("BILI_COOKIE", "").strip()
    if env_cookie:
        logger.info("使用环境变量 BILI_COOKIE 提供的凭证")
        return env_cookie

    cred_file = Path(credentials_file) if credentials_file else default_credentials_file()
    try:
        cookie = _from_farm(cred_file)
    except Exception as exc:  # noqa: BLE001 - 凭证池不可用不阻断任务
        logger.warning("凭证池取号失败（降级为无凭证）: %s", exc)
        cookie = ""

    if cookie:
        logger.info("已从本地凭证池取到一个可用账号")
    else:
        logger.warning("本地凭证池没有可用账号（%s）", cred_file)
    return cookie or ""


def _from_farm(cred_file: Path) -> str:
    """按 M1 契约取号：优先 ``acquire_farm_cookie``，回退 ``CredentialFarm``。"""
    try:
        from bili_tools.credit_farm import acquire_farm_cookie

        return acquire_farm_cookie(credentials_file=cred_file) or ""
    except ImportError:
        # 包的 __init__ 未导出该函数时，直接用契约里的 farm 类取号
        from bili_tools.credit_farm.farm import CredentialFarm

    state_file = cred_file.with_name("farm_state.json")
    farm = CredentialFarm.from_file(cred_file, state_file=state_file)
    entry = farm.get_next()
    return (getattr(entry, "value", "") or "") if entry is not None else ""

