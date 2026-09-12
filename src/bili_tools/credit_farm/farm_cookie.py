"""凭证池取号接线：给各成员提供「取一个可用 cookie」的统一入口。

搜索 / 下载 / 转写三条链路的凭证解析顺序都一样，本函数的角色是其中
「本地凭证池轮换取号」那一档：调用方先试它，取不到再回退环境变量
``BILI_COOKIE`` / ``BILIBILI_COOKIE``，全无则匿名调用。

注意（如实说明）：轮转粒度是「每次调用一个号」；号的健康判定（失效标记）
不在访问点做——B 站 -352/-412 风控是 IP 级信号，不是号的问题，不能把号
误标失效。失效由 ``--check`` 逐号在线校验发现，用户扫码补号修复。

任何异常（池文件缺失/格式坏/池空/无可用号）都返回空串，本函数永不上抛，
保证调用方不被凭证池拖死。
"""

from __future__ import annotations

import logging
from pathlib import Path

from .. import config
from .farm import CredentialFarm

logger = logging.getLogger(__name__)


def acquire_farm_cookie(
    *,
    credentials_file: str | Path | None = None,
    state_file: str | Path | None = None,
) -> str:
    """从本地凭证池轮换取一个可用 cookie；取不到返回空串。

    默认读仓根 ``.data/bili_cookies.json``（池文件不存在直接返回空串）。
    日志只出现账号名，不打印 cookie 内容。
    """
    try:
        cred_file = Path(credentials_file or config.DEFAULT_COOKIE_FILE)
        if not cred_file.exists():
            return ""
        farm = CredentialFarm.from_file(
            cred_file,
            state_file=Path(state_file or config.DEFAULT_FARM_STATE_FILE),
        )
        cred = farm.get_next()
        if cred is None or cred.kind != "cookie" or not cred.value:
            return ""
        logger.info("凭证池取号（轮转）：%s", cred.name)
        return cred.value
    except Exception as exc:  # noqa: BLE001 - 池不可用不阻断，回退环境变量
        logger.warning("凭证池取号失败，回退环境变量 cookie：%s", exc)
        return ""
