"""本地登录凭证池（credit farm）。

面向用户的说法是「登录凭证管理」：用户自己扫码，把自己的 B 站号放进
自己机器上的池文件（默认 ``.data/bili_cookies.json``，永不入仓）。

对外能力：

- ``CredentialFarm`` / ``Credential``：池文件读写、轮换取号、冷却与失效状态；
- ``acquire_farm_cookie``：各成员统一的取号入口（取不到返回空串）；
- ``login_with_qrcode`` 等扫码登录能力：``--login-one`` 与程序化补号用；
- CLI：``python -m bili_tools.credit_farm --check``（逐号在线校验）、
  ``python -m bili_tools.credit_farm --login-one <号名>``（扫码补号/新号入池）。

不含常驻保活守护进程：本地自包含形态下，号过期重新扫码即可（``--check``
会告诉你哪个号不在线）。
"""

from .farm import Credential, CredentialFarm, PathLike, Verifier
from .farm_cookie import acquire_farm_cookie
from .qrcode_login import (
    QrCodeLoginTimeoutError,
    QrLoginHandle,
    QrLoginIncompleteCookieError,
    finish_qr_login,
    login_with_qrcode,
    render_qr_terminal,
    start_qr_login,
)
from .store import upsert_cookie

__version__ = "0.1.0"

__all__ = [
    "Credential",
    "CredentialFarm",
    "PathLike",
    "Verifier",
    "acquire_farm_cookie",
    "QrCodeLoginTimeoutError",
    "QrLoginHandle",
    "QrLoginIncompleteCookieError",
    "start_qr_login",
    "finish_qr_login",
    "login_with_qrcode",
    "render_qr_terminal",
    "upsert_cookie",
    "__version__",
]
