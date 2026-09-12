"""bili-tools 引擎：B 站「搜索 → 下载 → 转写」三步流的本地自包含实现。

模块地图（各成员按需 import，不互相绑架）：

- ``bili_tools.config``：仓根 .env / 环境变量读取，本地数据目录常量；
- ``bili_tools.parser``：BV 号 / URL 解析、b23 短链判定；
- ``bili_tools.bili_api``：B 站接口客户端（``BilibiliAdapter``）与数据模型；
- ``bili_tools.credit_farm``：本地登录凭证池（扫码入池、轮换取号、在线校验）。

凭证自包含：每个用户在自己的机器上扫码，把自己的 B 站号放进自己的池
（``.data/bili_cookies.json``），不依赖任何服务器。
"""

__version__ = "0.2.0"

__all__ = ["__version__"]
