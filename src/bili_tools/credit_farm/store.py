"""凭证池文件写入：扫码补号/新号入池时把新 cookie 写回池文件。

池文件就是 ``CredentialFarm.from_file`` 读的那份 JSON 列表
（默认 ``.data/bili_cookies.json``，`.gitignore` 已挡住）：

.. code-block:: json

    [{"id": "acc-1", "name": "账号1", "cookie": "SESSDATA=..."}]

规矩：
- 只在扫码补号/新号入池时写这个文件；池文件存在但内容不是 JSON 列表时
  **拒绝覆盖**（宁可不写，也不毁掉用户已有的凭证）；
- 原子写（同目录临时文件 + ``os.replace``），写后尽力 ``chmod 600``；
- 日志只说账号名，不打印 cookie 内容。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)


def upsert_cookie(
    path: str | Path,
    account_name: str,
    cookie: str,
) -> str:
    """把一个新 cookie 写回池文件（按 id/name 匹配：命中更新，未命中追加）。

    Args:
        path: 凭证池 JSON 文件路径（不存在则新建，父目录自动创建）。
        account_name: 账号名（同时作为新条目的 ``id``/``name``）。
        cookie: 扫码登录拿到的 cookie 串。

    Returns:
        ``"updated"`` 命中已有条目；``"created"`` 新增条目。

    Raises:
        ValueError: 账号名为空、cookie 为空，或池文件内容不是 JSON 列表
            （拒绝覆盖已有内容）。
    """
    name = (account_name or "").strip()
    if not name:
        raise ValueError("账号名不能为空")
    if not (cookie or "").strip():
        raise ValueError("cookie 为空，拒绝写入池文件")

    file_path = Path(path)
    entries: list[dict] = []
    if file_path.is_file():
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"凭证池文件内容非法，拒绝覆盖（请先人工修好后重试）：{file_path} - {exc}"
            ) from exc
        if not isinstance(data, list):
            raise ValueError(
                f"凭证池文件内容不是 JSON 列表，拒绝覆盖：{file_path}"
            )
        entries = [item for item in data if isinstance(item, dict)]

    outcome = "created"
    for item in entries:
        item_id = item.get("id") or item.get("name")
        if item_id == name or item.get("name") == name:
            item["cookie"] = cookie.strip()
            outcome = "updated"
            break
    else:
        entries.append({"id": name, "name": name, "cookie": cookie.strip()})

    _write_json_atomic(file_path, entries)
    logger.info("凭证已写回池文件（%s）: %s", outcome, file_path)
    return outcome


def _write_json_atomic(path: Path, payload: object) -> None:
    """原子写 JSON（同目录临时文件 + replace），写后尽力限权 600。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_file: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            tmp_file = Path(temp_file.name)
            temp_file.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        try:
            os.chmod(tmp_file, 0o600)
        except OSError:
            pass  # Windows/受限文件系统上尽力而为
        os.replace(tmp_file, path)
    except OSError:
        if tmp_file is not None:
            try:
                tmp_file.unlink()
            except OSError:
                pass
        raise
