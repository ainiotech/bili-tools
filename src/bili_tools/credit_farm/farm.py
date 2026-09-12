"""本地登录凭证池：加载、轮换分发、上报式冷却、失效禁用、手动恢复与状态持久化。

背景：B 站 cookie 会过期，一个号还容易被风控盯上。本模块只做「凭证池」本身：
用户把凭证列表投放到本地 JSON 文件（默认 ``.data/bili_cookies.json``），本模块
只读；记账、预算守卫、自动续期等一概不做，纯标准库零第三方依赖。

日志与状态文件里只出现凭证名（``name``）与运行状态，绝不出现凭证内容
（cookie 明文只在内存流转，由调用方按需取用）。

行为对齐参考实现（find_sparks_v2 toolkit/credit_farm/farm.py）。
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Union

logger = logging.getLogger(__name__)

PathLike = Union[str, Path]

# 调用方注入的探针类型：返回 True=正常 / False=失效 / None=无法判断。
# 零件不内置任何 B站 网络知识，探针内容完全由调用方决定。
Verifier = Callable[["Credential"], Union[bool, None]]


def _now_iso() -> str:
    """当前 UTC 时间的 ISO 字符串（用于 last_checked_at 展示）。"""
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True, slots=True)
class Credential:
    """单条登录凭证（不可变）。

    Attributes:
        credential_id: 池内唯一标识（条目 ``id`` 字段，缺省用 ``name``）。
        name: 展示名（用户投放，用于日志标识）。
        kind: 凭证类型：``cookie``（内联字符串）或 ``file``（文件型，
            如别的平台登录态文件，加载时读取文件内容）。
        value: 凭证内容（cookie 明文，或文件型凭证的文件内容）。只存内存，
            永不写入状态文件、永不进入 status() 返回。
        source_file: 文件型凭证的原始路径（展示用）；cookie 型为空串。
    """

    credential_id: str
    name: str
    kind: str
    value: str
    source_file: str = ""

    def mask(self) -> str:
        """安全日志表示：只暴露凭证名、类型与来源文件，绝不输出凭证内容。"""
        if self.kind == "file":
            return (
                f"Credential(name={self.name}, kind=file, "
                f"source={self.source_file})"
            )
        return f"Credential(name={self.name}, kind=cookie)"


@dataclass(slots=True)
class _CredState:
    """单条凭证的可变运行状态（唯一会被持久化的部分）。

    状态值：
        status: ``ready`` 可用 / ``cooldown`` 冷却中 / ``invalid`` 已禁用。
        cooldown_until: 冷却截止时刻（epoch 秒，墙上时钟）；None 表示无冷却。
        failure_count: 连续失败次数（mark_success 清零，rearm 清零）。
        invalid_reason: 禁用原因（仅 invalid 时有值）。
        last_checked_at: 最近一次被检查/上报的时间（UTC ISO 字符串）。
    """

    status: str = "ready"
    cooldown_until: float | None = None
    failure_count: int = 0
    invalid_reason: str | None = None
    last_checked_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """序列化为落盘字典（只含运行状态，不含任何凭证内容）。"""
        return {
            "status": self.status,
            "cooldown_until": self.cooldown_until,
            "failure_count": self.failure_count,
            "invalid_reason": self.invalid_reason,
            "last_checked_at": self.last_checked_at,
        }


def _parse_entry(item: dict[str, Any], base_dir: Path) -> Credential | None:
    """把 JSON 列表条目解析为 Credential；无效条目返回 None。

    条目格式：

    .. code-block:: json

        {"id": "acc-1", "name": "账号1", "cookie": "SESSDATA=xxx; bili_jct=yyy"}
        {"name": "账号1", "cookie": "SESSDATA=xxx"}              # 缺省 id=name
        {"id": "auto-1", "name": "别的平台", "file": "storage_state.json"}

    - ``name`` 必填且非空白；``cookie`` 与 ``file`` 至少给一个，
      同时给时优先 cookie（记 warning）。
    - 文件型凭证的 ``file`` 相对路径以列表文件所在目录为基准解析；
      文件缺失或读取失败 → 该条目标记 warning 跳过（整体不抛异常）。
    """
    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    name = name.strip()
    credential_id = item.get("id")
    if not isinstance(credential_id, str) or not credential_id.strip():
        credential_id = name
    else:
        credential_id = credential_id.strip()

    cookie = item.get("cookie")
    if isinstance(cookie, str) and cookie.strip():
        if item.get("file") is not None:
            logger.warning(
                "条目同时给出 cookie 与 file，优先使用 cookie: %s",
                Credential(credential_id, name, "cookie", cookie).mask(),
            )
        return Credential(
            credential_id=credential_id,
            name=name,
            kind="cookie",
            value=cookie,
        )

    file_ref = item.get("file")
    if isinstance(file_ref, str) and file_ref.strip():
        file_path = Path(file_ref)
        if not file_path.is_absolute():
            file_path = base_dir / file_path
        if not file_path.is_file():
            logger.warning("文件型凭证文件不存在，跳过条目: %s", file_path)
            return None
        try:
            content = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("文件型凭证读取失败，跳过条目: %s - %s", file_path, exc)
            return None
        return Credential(
            credential_id=credential_id,
            name=name,
            kind="file",
            value=content,
            source_file=str(file_path),
        )

    return None


def _dedupe_entries(entries: list[Credential]) -> list[Credential]:
    """按内容去重（保留先出现的条目）+ 按 credential_id 去重（丢弃后到的）。

    cookie 型身份键 = cookie 明文；file 型身份键 = 规范化文件路径。
    credential_id 必须池内唯一：重复 id 的后到条目直接丢弃（记 warning）。
    """
    seen_identity: set[str] = set()
    seen_ids: set[str] = set()
    result: list[Credential] = []
    for entry in entries:
        if entry.kind == "file":
            identity = f"file:{Path(entry.source_file).resolve()}"
        else:
            identity = f"cookie:{entry.value}"
        if identity in seen_identity:
            continue
        if entry.credential_id in seen_ids:
            logger.warning("凭证 id 重复，丢弃后到条目: %s", entry.mask())
            continue
        seen_identity.add(identity)
        seen_ids.add(entry.credential_id)
        result.append(entry)
    return result


class CredentialFarm:
    """本地登录凭证池（纯内存 + 状态文件，纯标准库）。

    六个能力（一个都不能多）：

    1. 凭证加载：``from_file`` 从外部 JSON 文件加载凭证列表（用户投放，
       本模块只读，永不写入凭据本身）；文件缺失/格式错 → 空池不抛异常；
       日志/状态里只出现凭证名与掩码，绝不输出 cookie 明文。
    2. 轮换分发：``get_next()`` 线性扫描返回下一个可用凭证，跳过冷却/
       禁用中的条目；全不可用返回 None。
    3. 冷却：``mark_failed(credential_id, seconds, reason)`` 上报式冷却，
       冷却期内跳过；``mark_success(credential_id)`` 立即恢复。
    4. 失效与禁用：``invalid(credential_id, reason)`` 永久禁用（如 cookie
       登录失效）；连续失败 max_failures 次（默认 3，可配）自动禁用。
       禁用只是标记，不做任何续期动作。
    5. 恢复：``rearm(credential_id)`` 用户补好新凭证后手动恢复
       （清失败计数、解禁用），只能显式调用。
    6. 状态持久化与一览：可变状态原子写 ``state.json``（临时文件 +
       rename），实例重建后状态还在；``status()`` 返回全量一览 dict。

    可选钩子：``verify`` 探针由调用方注入（callable），本模块不内置任何
    B站 网络知识，只提供注入点与 ``verify_credential`` 转发入口。
    """

    def __init__(
        self,
        credentials: list[Credential],
        state_file: PathLike = "state.json",
        max_failures: int = 3,
        verify: Verifier | None = None,
    ) -> None:
        """用已有凭证列表构建凭证池。

        Args:
            credentials: 凭证列表（调用方负责构建，复制不引用原列表）。
            state_file: 状态文件路径（可变状态落盘处；相对路径按当前
                工作目录解析）。
            max_failures: 连续失败自动禁用阈值（默认 3）。
            verify: 可选探针（callable），只存注入点。
        """
        self._entries: list[Credential] = list(credentials)
        self._index: int = 0
        self._state_file: Path = Path(state_file)
        self._max_failures: int = max(1, int(max_failures))
        self._verifier: Verifier | None = verify
        self._states: dict[str, _CredState] = {
            entry.credential_id: _CredState()
            for entry in self._entries
        }
        self._load_state()

    @classmethod
    def from_file(
        cls,
        path: PathLike,
        state_file: PathLike = "state.json",
        max_failures: int = 3,
        verify: Verifier | None = None,
    ) -> CredentialFarm:
        """从外部 JSON 凭证列表文件加载并构建凭证池。

        文件不存在/读取失败/JSON 解析失败/顶层不是列表 → 返回空池，
        不抛异常（记 warning）。条目无效（缺 name、cookie/file 均缺、
        空白值、文件型凭证文件缺失）→ 跳过该条目不抛异常。

        文件型凭证的 ``file`` 相对路径以列表文件所在目录为基准解析。

        Args:
            path: 凭证列表 JSON 文件路径。
            state_file: 状态文件路径（默认 ``state.json``）。
            max_failures: 连续失败自动禁用阈值（默认 3）。
            verify: 可选探针（callable），只存注入点。
        """
        file_path = Path(path)
        if not file_path.is_file():
            logger.warning("凭证列表文件不存在，返回空池: %s", file_path)
            return cls(
                [], state_file=state_file, max_failures=max_failures,
                verify=verify,
            )

        try:
            raw_text = file_path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning(
                "凭证列表读取/解析失败，返回空池: %s - %s", file_path, exc
            )
            return cls(
                [], state_file=state_file, max_failures=max_failures,
                verify=verify,
            )

        if not isinstance(data, list):
            logger.warning("凭证列表格式非法，期望列表，返回空池: %s", file_path)
            return cls(
                [], state_file=state_file, max_failures=max_failures,
                verify=verify,
            )

        entries: list[Credential] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            entry = _parse_entry(item, file_path.parent)
            if entry is not None:
                entries.append(entry)

        deduped = _dedupe_entries(entries)
        dropped = len(entries) - len(deduped)
        if dropped:
            logger.info("凭证按内容去重，丢弃重复 %d 条", dropped)
        if not deduped:
            logger.warning("凭证列表文件中无有效条目: %s", file_path)

        return cls(
            deduped, state_file=state_file, max_failures=max_failures,
            verify=verify,
        )

    # ------------------------------------------------------------------
    # 轮换分发
    # ------------------------------------------------------------------

    @property
    def count(self) -> int:
        """返回池中凭证数量。"""
        return len(self._entries)

    def get_next(self) -> Credential | None:
        """轮转返回下一个「可用」的凭证。

        从当前指针开始线性扫描（最多扫一圈），返回第一个未冷却、未禁用的
        条目，并把指针移到该条目之后；全部不可用或池为空返回 None
        （不推进指针）。命中时刷新该凭证的 last_checked_at 并落盘；
        轮转指针随状态一并落盘，跨进程/跨实例接续轮转。
        """
        if not self._entries:
            return None
        n = len(self._entries)
        for offset in range(n):
            idx = (self._index + offset) % n
            entry = self._entries[idx]
            if self._is_available(entry):
                self._index = (idx + 1) % n
                state = self._states[entry.credential_id]
                state.last_checked_at = _now_iso()
                self._save_state()
                return entry
        return None

    def _is_available(self, entry: Credential) -> bool:
        """返回凭证是否可用：未禁用且不在冷却中（冷却已过视为可用）。"""
        state = self._states[entry.credential_id]
        if state.status == "invalid":
            return False
        if state.cooldown_until is not None and time.time() < state.cooldown_until:
            return False
        return True

    # ------------------------------------------------------------------
    # 按 id 取凭证 / 更新凭证值
    # ------------------------------------------------------------------

    def get(self, credential_id: str) -> Credential | None:
        """按 id 取池内凭证（含凭证内容，供调用方读取使用）。

        与 ``status()`` 不同，本方法返回完整 ``Credential``（含 ``value``
        明文），调用方负责安全处理（不写日志/状态文件）。id 不在池内时
        返回 None（不抛异常）。
        """
        return self._entry_by_id(credential_id)

    def update_value(self, credential_id: str, new_value: str) -> bool:
        """把新凭证内容写回池内条目（扫码补号/刷新成功后调用）。

        替换整个 ``Credential`` 对象（frozen 不可变，整体换新），
        保留原 id/name/kind/source_file，仅更新 value。只改内存，
        凭证文件的持久化写回由调用方负责——本模块不主动写凭据文件。
        id 不在池内时返回 False（不抛异常）。
        """
        entry = self._entry_by_id(credential_id)
        if entry is None:
            logger.warning("凭证 id 不在池内，忽略更新: %s", credential_id)
            return False
        updated = Credential(
            credential_id=entry.credential_id,
            name=entry.name,
            kind=entry.kind,
            value=new_value,
            source_file=entry.source_file,
        )
        for index, item in enumerate(self._entries):
            if item.credential_id == credential_id:
                self._entries[index] = updated
                break
        logger.info("凭证内容已更新（不落盘，写回由调用方负责）: %s", updated.mask())
        return True

    # ------------------------------------------------------------------
    # 上报式冷却
    # ------------------------------------------------------------------

    def mark_failed(
        self,
        credential_id: str,
        seconds: float,
        reason: str,
    ) -> None:
        """上报一次失败：进入冷却 ``seconds`` 秒。

        failure_count +1（reason 用于日志与自动禁用原因说明）；
        连续失败达到 ``max_failures`` 次时自动禁用（永久跳过，需 rearm
        恢复）。id 不在池内或已禁用时记录 warning 并忽略，不抛异常。
        """
        state = self._get_state(credential_id)
        if state is None:
            return
        if state.status == "invalid":
            logger.warning("凭证已禁用，忽略失败上报: %s", self._mask(credential_id))
            return
        state.failure_count += 1
        state.cooldown_until = time.time() + max(0.0, seconds)
        state.status = "cooldown"
        state.last_checked_at = _now_iso()
        if state.failure_count >= self._max_failures:
            state.status = "invalid"
            state.cooldown_until = None
            state.invalid_reason = (
                f"连续失败 {self._max_failures} 次自动禁用（最近原因: {reason}）"
            )
            logger.warning(
                "凭证连续失败 %d 次自动禁用: %s",
                self._max_failures, self._mask(credential_id),
            )
        else:
            logger.warning(
                "凭证标记失败: %s (累计失败 %d, 冷却 %.1fs, 原因: %s)",
                self._mask(credential_id), state.failure_count,
                max(0.0, seconds), reason,
            )
        self._save_state()

    def mark_success(self, credential_id: str) -> None:
        """上报一次成功：立即解除冷却并清零失败计数。

        已禁用（invalid）的凭证不受影响——禁用只能通过 rearm 恢复。
        id 不在池内时记录 warning 并忽略，不抛异常。
        """
        state = self._get_state(credential_id)
        if state is None:
            return
        if state.status == "invalid":
            logger.warning(
                "凭证已禁用，mark_success 不生效（请用 rearm 恢复）: %s",
                self._mask(credential_id),
            )
            return
        state.status = "ready"
        state.cooldown_until = None
        state.failure_count = 0
        state.last_checked_at = _now_iso()
        self._save_state()

    # ------------------------------------------------------------------
    # 失效与禁用 / 恢复
    # ------------------------------------------------------------------

    def invalid(self, credential_id: str, reason: str) -> None:
        """永久禁用一条凭证（如 cookie 登录失效）。

        禁用只是标记（状态落盘），不做任何续期/清除动作；恢复只能通过
        rearm 显式调用。id 不在池内时记录 warning 并忽略，不抛异常。
        """
        state = self._get_state(credential_id)
        if state is None:
            return
        state.status = "invalid"
        state.cooldown_until = None
        state.invalid_reason = reason
        state.last_checked_at = _now_iso()
        logger.warning(
            "凭证永久禁用: %s (原因: %s)", self._mask(credential_id), reason
        )
        self._save_state()

    def rearm(self, credential_id: str) -> None:
        """手动恢复一条凭证（用户补好新凭证后调用）。

        清失败计数、解除禁用与冷却。只能显式调用——任何失败/成功上报
        都不会触发恢复。id 不在池内时记录 warning 并忽略，不抛异常。
        """
        state = self._get_state(credential_id)
        if state is None:
            return
        state.status = "ready"
        state.cooldown_until = None
        state.failure_count = 0
        state.invalid_reason = None
        state.last_checked_at = _now_iso()
        logger.info("凭证手动恢复: %s", self._mask(credential_id))
        self._save_state()

    # ------------------------------------------------------------------
    # verify 探针注入点（只转发，不自动调用、不改状态）
    # ------------------------------------------------------------------

    async def verify_credential(self, credential_id: str) -> bool | None:
        """调用调用方注入的 verify 探针检查一条凭证。

        探针为 None 时返回 None 且不做任何事；同步/异步探针均可
        （返回 True=正常 / False=失效 / None=无法判断）。本模块不根据结果
        自动改状态（自动失效由调用方决定后走 invalid/mark_failed）。
        """
        entry = self._entry_by_id(credential_id)
        if entry is None:
            logger.warning(
                "verify 收到不在池内的凭证 id，忽略: %s", credential_id
            )
            return None
        if self._verifier is None:
            return None
        result = self._verifier(entry)
        if inspect.isawaitable(result):
            result = await result
        state = self._states[credential_id]
        state.last_checked_at = _now_iso()
        self._save_state()
        return bool(result) if result is not None else None

    # ------------------------------------------------------------------
    # 状态持久化与一览
    # ------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """返回全量一览 dict（供 CLI 展示）。

        只含凭证名（name/credential_id/kind/source_file）与运行状态
        （status/cooldown_until/failure_count/invalid_reason/
        last_checked_at），绝不含凭证内容（cookie 明文/文件内容）。
        冷却已过期的条目在一览中显示为 ``ready``（懒刷新，不写盘）。
        """
        states: list[dict[str, Any]] = []
        available = 0
        for entry in self._entries:
            state = self._states[entry.credential_id]
            shown = self._shown_status(state)
            if shown != "invalid" and self._is_available(entry):
                available += 1
            states.append(
                {
                    "credential_id": entry.credential_id,
                    "name": entry.name,
                    "kind": entry.kind,
                    "source_file": entry.source_file,
                    "status": shown,
                    "cooldown_until": state.cooldown_until,
                    "failure_count": state.failure_count,
                    "invalid_reason": state.invalid_reason,
                    "last_checked_at": state.last_checked_at,
                }
            )
        return {
            "count": len(self._entries),
            "available": available,
            "credentials": states,
        }

    def _shown_status(self, state: _CredState) -> str:
        """冷却已过期的条目在展示层显示为 ready（不写盘，懒刷新）。"""
        if (
            state.status == "cooldown"
            and state.cooldown_until is not None
            and time.time() >= state.cooldown_until
        ):
            return "ready"
        return state.status

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    def _entry_by_id(self, credential_id: str) -> Credential | None:
        """按 id 查池内凭证；不在池内返回 None。"""
        for entry in self._entries:
            if entry.credential_id == credential_id:
                return entry
        return None

    def _mask(self, credential_id: str) -> str:
        """返回凭证的安全日志表示；不在池内时只输出 id。"""
        entry = self._entry_by_id(credential_id)
        if entry is None:
            return f"Credential(id={credential_id})"
        return entry.mask()

    def _get_state(self, credential_id: str) -> _CredState | None:
        """按 id 取可变状态；不在池内时记 warning 并返回 None。"""
        state = self._states.get(credential_id)
        if state is None:
            logger.warning("凭证 id 不在池内，忽略: %s", credential_id)
        return state

    def _load_state(self) -> None:
        """从状态文件恢复可变状态。

        文件缺失/解析失败/格式非法 → 保持默认状态不抛异常（记 warning）；
        池中已移除凭证的状态直接丢弃（凭据配置以列表文件为真源）。
        """
        file_path = self._state_file
        if not file_path.is_file():
            return
        try:
            raw_text = file_path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning(
                "状态文件读取/解析失败，从空状态开始: %s - %s", file_path, exc
            )
            return
        records = data.get("credentials") if isinstance(data, dict) else None
        if not isinstance(records, dict):
            logger.warning("状态文件格式非法，从空状态开始: %s", file_path)
            return
        for credential_id, record in records.items():
            state = self._states.get(credential_id)
            if state is None or not isinstance(record, dict):
                continue
            raw_status = record.get("status")
            if raw_status in ("ready", "cooldown", "invalid"):
                state.status = raw_status
            cooldown_until = record.get("cooldown_until")
            if isinstance(cooldown_until, (int, float)):
                state.cooldown_until = float(cooldown_until)
            failure_count = record.get("failure_count")
            if isinstance(failure_count, int) and failure_count >= 0:
                state.failure_count = failure_count
            invalid_reason = record.get("invalid_reason")
            if isinstance(invalid_reason, str) and invalid_reason:
                state.invalid_reason = invalid_reason
            last_checked_at = record.get("last_checked_at")
            if isinstance(last_checked_at, str) and last_checked_at:
                state.last_checked_at = last_checked_at
        # 轮转指针落盘——跨进程/跨实例接续轮转（每次新建池实例不再恒定从
        # 第一条开始）。旧状态文件无此键时保持 0，向后兼容。
        next_index = data.get("next_index")
        if isinstance(next_index, int) and next_index >= 0:
            self._index = next_index

    def _save_state(self) -> None:
        """原子写状态文件（临时文件 + rename）。

        只写可变运行状态，绝不写凭证内容（value）。写入失败仅记 warning，
        不抛异常——内存状态仍然有效，只是未落盘。
        """
        payload: dict[str, Any] = {
            "version": 1,
            "next_index": self._index,
            "credentials": {
                credential_id: state.to_dict()
                for credential_id, state in self._states.items()
            },
        }
        tmp_file = self._state_file.with_name(self._state_file.name + ".tmp")
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_file.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_file, self._state_file)
        except OSError as exc:
            logger.warning("状态文件写入失败: %s - %s", self._state_file, exc)
