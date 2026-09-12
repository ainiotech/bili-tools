"""本地配置：从仓根 .env 与环境变量取配置（纯标准库，无第三方依赖）。

优先级：``os.environ`` > 仓根 ``.env`` 文件 > 代码默认值。
`.env` 已被 `.gitignore` 挡住，凭证只放这里或本地凭证池文件，永不入仓。

其余成员（搜索/下载/转写）的 CLI 启动时应调用一次
``load_env_into_environ()``：部分组件只读 ``os.environ``，只写在 .env 里
的键不经注入会被静默忽略（历史教训：key 配了却没生效，链路悄悄降级）。
"""

from __future__ import annotations

import os
from pathlib import Path


def repo_root() -> Path:
    """仓根目录（本文件位于 ``src/bili_tools/``，上溯三层）。"""
    return Path(__file__).resolve().parents[2]


def default_env_path() -> Path:
    """默认 .env 路径：仓根 ``.env``。"""
    return repo_root() / ".env"


# 本地数据目录（产物、凭证池文件都在这里；.data/ 已被 .gitignore 挡住）
DEFAULT_DATA_DIR = repo_root() / ".data"
# 凭证池文件（用户扫码后的 cookie 落在这里，永不入仓）
DEFAULT_COOKIE_FILE = DEFAULT_DATA_DIR / "bili_cookies.json"
# 凭证池运行状态（冷却/失效/轮转指针）
DEFAULT_FARM_STATE_FILE = DEFAULT_DATA_DIR / "farm_state.json"


def load_dotenv(env_path: Path | str | None = None) -> dict[str, str]:
    """读取 .env 文件，返回键值字典；文件不存在时返回空字典。

    解析规则：
    - 跳过空行与 ``#`` 开头的注释行；
    - 每行按第一个 ``=`` 分割为 key 和 value；
    - value 去除首尾空白与成对引号（单引号或双引号）。
    """
    if env_path is None:
        env_path = default_env_path()
    path = Path(env_path)
    if not path.is_file():
        return {}

    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            result[key] = value
    return result


def get_config(
    key: str,
    env_dict: dict[str, str] | None = None,
    default: str = "",
) -> str:
    """取配置值：``os.environ`` 优先，其次 .env 字典，最后 ``default``。"""
    if env_dict is None:
        env_dict = load_dotenv()
    return os.environ.get(key) or env_dict.get(key, default)


def load_env_into_environ(env_path: Path | str | None = None) -> dict[str, str]:
    """把 .env 的键值注入 ``os.environ``（不覆盖已有值），返回读到的字典。

    只读 ``os.environ`` 的组件（转写链里的 ASR/LLM 客户端、凭证回退逻辑）
    靠这一步拿到 .env 里的配置。``setdefault`` 幂等，重复调用无副作用。
    """
    env_dict = load_dotenv(env_path)
    for key, value in env_dict.items():
        os.environ.setdefault(key, value)
    return env_dict
