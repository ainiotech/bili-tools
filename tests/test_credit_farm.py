"""本地凭证池测试：全部 mock，零网络请求、零付费调用。

覆盖面：池文件加载/去重、轮换与冷却状态、状态落盘、取号接线、扫码登录
（假会话驱动状态机）、池文件写回、CLI（--check / --login-one）。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from bili_tools import config
from bili_tools.bili_api import LoginStatus
from bili_tools.credit_farm import (
    CredentialFarm,
    QrCodeLoginTimeoutError,
    QrLoginIncompleteCookieError,
    QrLoginHandle,
    acquire_farm_cookie,
    login_with_qrcode,
    qrcode_login,
    store,
    upsert_cookie,
)
from bili_tools.credit_farm import __main__ as cli

SECRET_COOKIE = "SESSDATA=SUPER-SECRET-VALUE; bili_jct=csrf-secret"


# ---------------------------------------------------------------------------
# 假会话（扫码登录用）
# ---------------------------------------------------------------------------


class FakeHeaders(dict):
    def getall(self, key: str, default: Any = None) -> list[str]:
        value = self.get(key)
        if value is None:
            return [] if default is None else list(default)
        return value if isinstance(value, list) else [value]


class FakeQrResponse:
    def __init__(
        self,
        payload: Any = None,
        *,
        status: int = 200,
        set_cookie: list[str] | None = None,
    ) -> None:
        self.status = status
        self._payload = payload if payload is not None else {"code": 0}
        self.headers = FakeHeaders({"Set-Cookie": set_cookie or []})

    async def __aenter__(self) -> "FakeQrResponse":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"fake http {self.status}")

    async def json(self) -> Any:
        return self._payload


class FakeQrSession:
    """假扫码会话：按 URL 路由到预置响应。"""

    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[str] = []

    async def __aenter__(self) -> "FakeQrSession":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    def get(self, url: str, **kwargs: Any) -> FakeQrResponse:
        self.calls.append(url)
        return self.handler(url, kwargs)


def _use_qr_session(monkeypatch: pytest.MonkeyPatch, session: FakeQrSession) -> FakeQrSession:
    monkeypatch.setattr(qrcode_login, "_make_session", lambda: session)
    return session


# ---------------------------------------------------------------------------
# 池文件加载
# ---------------------------------------------------------------------------


def _write_pool(path: Path, entries: list[Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    return path


def test_from_file_missing_returns_empty_pool(tmp_path: Path) -> None:
    farm = CredentialFarm.from_file(tmp_path / "nope.json", state_file=tmp_path / "state.json")
    assert farm.count == 0
    assert farm.get_next() is None
    assert farm.status()["count"] == 0


def test_from_file_broken_json_returns_empty_pool(tmp_path: Path) -> None:
    pool = tmp_path / "bili_cookies.json"
    pool.write_text("{ 不是 JSON", encoding="utf-8")
    farm = CredentialFarm.from_file(pool, state_file=tmp_path / "state.json")
    assert farm.count == 0


def test_from_file_parses_dedupes_and_skips_invalid(tmp_path: Path) -> None:
    pool = _write_pool(
        tmp_path / "bili_cookies.json",
        [
            {"id": "acc-1", "name": "账号1", "cookie": "cookie-1"},
            {"name": "账号2", "cookie": "cookie-2"},  # 缺省 id=name
            {"name": "账号2", "cookie": "cookie-3"},  # id 重复 -> 丢弃
            {"name": "重复内容", "cookie": "cookie-1"},  # 内容重复 -> 丢弃
            {"name": "  ", "cookie": "cookie-4"},  # 名字空白 -> 跳过
            {"name": "没有凭证"},  # cookie/file 都缺 -> 跳过
            "不是字典",  # -> 跳过
        ],
    )
    farm = CredentialFarm.from_file(pool, state_file=tmp_path / "state.json")
    assert [c.credential_id for c in [farm.get("acc-1"), farm.get("账号2")]] == ["acc-1", "账号2"]
    assert farm.count == 2
    assert farm.get("账号2").value == "cookie-2"
    assert farm.get("acc-1").mask() == "Credential(name=账号1, kind=cookie)"


def test_from_file_file_kind_entry(tmp_path: Path) -> None:
    (tmp_path / "other_state.json").write_text("file-content", encoding="utf-8")
    pool = _write_pool(
        tmp_path / "bili_cookies.json",
        [{"id": "f1", "name": "别的平台", "file": "other_state.json"}],
    )
    farm = CredentialFarm.from_file(pool, state_file=tmp_path / "state.json")
    cred = farm.get("f1")
    assert cred.kind == "file" and cred.value == "file-content"
    assert "file-content" not in cred.mask()


def test_from_file_missing_file_kind_is_skipped(tmp_path: Path) -> None:
    pool = _write_pool(
        tmp_path / "bili_cookies.json",
        [{"id": "f1", "name": "别的平台", "file": "not-here.json"}],
    )
    farm = CredentialFarm.from_file(pool, state_file=tmp_path / "state.json")
    assert farm.count == 0


# ---------------------------------------------------------------------------
# 轮换 / 冷却 / 失效
# ---------------------------------------------------------------------------


def _farm(tmp_path: Path, cookies: dict[str, str], **kwargs: Any) -> CredentialFarm:
    entries = [{"name": name, "cookie": cookie} for name, cookie in cookies.items()]
    pool = _write_pool(tmp_path / "bili_cookies.json", entries)
    return CredentialFarm.from_file(
        pool, state_file=tmp_path / "farm_state.json", **kwargs
    )


def test_get_next_rotates_in_order(tmp_path: Path) -> None:
    farm = _farm(tmp_path, {"一号": "ck-1", "二号": "ck-2"})
    assert farm.get_next().name == "一号"
    assert farm.get_next().name == "二号"
    assert farm.get_next().name == "一号"  # 转回来


def test_get_next_skips_invalid(tmp_path: Path) -> None:
    farm = _farm(tmp_path, {"一号": "ck-1", "二号": "ck-2"})
    farm.invalid("一号", "登录失效")
    assert farm.get_next().name == "二号"
    assert farm.get_next().name == "二号"


def test_get_next_skips_cooldown_then_recovers(tmp_path: Path) -> None:
    farm = _farm(tmp_path, {"一号": "ck-1", "二号": "ck-2"})
    farm.mark_failed("一号", seconds=3600, reason="风控")
    assert farm.get_next().name == "二号"
    farm.mark_success("一号")
    assert farm.get_next().name == "一号"


def test_get_next_returns_none_when_all_unavailable(tmp_path: Path) -> None:
    farm = _farm(tmp_path, {"一号": "ck-1", "二号": "ck-2"})
    farm.invalid("一号", "失效")
    farm.mark_failed("二号", seconds=3600, reason="冷却")
    assert farm.get_next() is None


def test_mark_failed_auto_invalid_after_max_failures(tmp_path: Path) -> None:
    farm = _farm(tmp_path, {"一号": "ck-1"}, max_failures=2)
    farm.mark_failed("一号", seconds=1, reason="第一次")
    assert farm.status()["credentials"][0]["status"] == "cooldown"
    farm.mark_failed("一号", seconds=1, reason="第二次")
    status = farm.status()["credentials"][0]
    assert status["status"] == "invalid"
    assert "连续失败 2 次" in status["invalid_reason"]
    assert farm.get_next() is None


def test_rearm_restores_after_invalid(tmp_path: Path) -> None:
    farm = _farm(tmp_path, {"一号": "ck-1"})
    farm.invalid("一号", "失效")
    farm.rearm("一号")
    status = farm.status()["credentials"][0]
    assert status["status"] == "ready"
    assert status["invalid_reason"] is None
    assert farm.get_next().name == "一号"


def test_state_survives_new_instance(tmp_path: Path) -> None:
    farm = _farm(tmp_path, {"一号": "ck-1", "二号": "ck-2"})
    farm.invalid("二号", "失效")
    assert farm.get_next().name == "一号"

    reloaded = CredentialFarm.from_file(
        tmp_path / "bili_cookies.json", state_file=tmp_path / "farm_state.json"
    )
    assert reloaded.status()["credentials"][1]["status"] == "invalid"
    # 轮转指针接续：上一个实例已把指针推到「一号」之后
    assert reloaded.get_next().name == "一号"


def test_update_value_and_get(tmp_path: Path) -> None:
    farm = _farm(tmp_path, {"一号": "ck-1"})
    assert farm.update_value("一号", "ck-new") is True
    assert farm.get("一号").value == "ck-new"
    assert farm.update_value("不存在", "x") is False


async def test_verify_credential_async_probe(tmp_path: Path) -> None:
    async def _probe(cred) -> bool:
        return cred.name == "一号"

    farm = _farm(tmp_path, {"一号": "ck-1", "二号": "ck-2"}, verify=_probe)
    assert await farm.verify_credential("一号") is True
    assert await farm.verify_credential("二号") is False
    assert await farm.verify_credential("不存在") is None


def test_no_credential_content_leaks_into_status_or_state_file(tmp_path: Path) -> None:
    farm = _farm(tmp_path, {"一号": SECRET_COOKIE})
    farm.get_next()  # 触发一次状态落盘
    state_text = (tmp_path / "farm_state.json").read_text(encoding="utf-8")

    assert "SUPER-SECRET-VALUE" not in state_text
    assert "SUPER-SECRET-VALUE" not in json.dumps(farm.status(), ensure_ascii=False)
    assert "SUPER-SECRET-VALUE" not in farm.get("一号").mask()


# ---------------------------------------------------------------------------
# 取号接线（farm_cookie）
# ---------------------------------------------------------------------------


def test_acquire_farm_cookie_rotates(tmp_path: Path) -> None:
    pool = _write_pool(
        tmp_path / "bili_cookies.json",
        [{"name": "一号", "cookie": "ck-1"}, {"name": "二号", "cookie": "ck-2"}],
    )
    state = tmp_path / "farm_state.json"
    assert acquire_farm_cookie(credentials_file=pool, state_file=state) == "ck-1"
    assert acquire_farm_cookie(credentials_file=pool, state_file=state) == "ck-2"


def test_acquire_farm_cookie_missing_or_broken_returns_empty(tmp_path: Path) -> None:
    assert acquire_farm_cookie(
        credentials_file=tmp_path / "nope.json", state_file=tmp_path / "state.json"
    ) == ""
    broken = tmp_path / "broken.json"
    broken.write_text("{不是 JSON", encoding="utf-8")
    assert acquire_farm_cookie(
        credentials_file=broken, state_file=tmp_path / "state.json"
    ) == ""


def test_acquire_farm_cookie_ignores_non_cookie_credentials(tmp_path: Path) -> None:
    (tmp_path / "other.json").write_text("别的平台登录态", encoding="utf-8")
    pool = _write_pool(
        tmp_path / "bili_cookies.json",
        [{"id": "f1", "name": "别的平台", "file": "other.json"}],
    )
    assert acquire_farm_cookie(
        credentials_file=pool, state_file=tmp_path / "state.json"
    ) == ""


def test_acquire_farm_cookie_uses_config_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = _write_pool(tmp_path / ".data" / "bili_cookies.json", [{"name": "一号", "cookie": "ck-1"}])
    monkeypatch.setattr(config, "DEFAULT_COOKIE_FILE", pool)
    monkeypatch.setattr(config, "DEFAULT_FARM_STATE_FILE", tmp_path / ".data" / "farm_state.json")
    assert acquire_farm_cookie() == "ck-1"


# ---------------------------------------------------------------------------
# 池文件写回（store）
# ---------------------------------------------------------------------------


def test_upsert_creates_new_pool_file(tmp_path: Path) -> None:
    pool = tmp_path / ".data" / "bili_cookies.json"
    assert upsert_cookie(pool, "账号1", "SESSDATA=new") == "created"
    data = json.loads(pool.read_text(encoding="utf-8"))
    assert data == [{"id": "账号1", "name": "账号1", "cookie": "SESSDATA=new"}]
    assert list(pool.parent.glob("*.tmp")) == []


def test_upsert_updates_existing_entry(tmp_path: Path) -> None:
    pool = _write_pool(
        tmp_path / "bili_cookies.json",
        [
            {"id": "acc-1", "name": "账号1", "cookie": "SESSDATA=old", "note": "保留我"},
            {"id": "acc-2", "name": "账号2", "cookie": "SESSDATA=other"},
        ],
    )
    assert upsert_cookie(pool, "账号1", "SESSDATA=new") == "updated"
    data = json.loads(pool.read_text(encoding="utf-8"))
    assert data[0]["cookie"] == "SESSDATA=new"
    assert data[0]["note"] == "保留我"  # 其他字段原样保留
    assert data[1]["cookie"] == "SESSDATA=other"
    assert len(data) == 2


def test_upsert_refuses_to_clobber_malformed_file(tmp_path: Path) -> None:
    pool = tmp_path / "bili_cookies.json"
    pool.write_text("{ 这不是列表", encoding="utf-8")
    with pytest.raises(ValueError):
        upsert_cookie(pool, "账号1", "SESSDATA=new")
    assert pool.read_text(encoding="utf-8") == "{ 这不是列表"  # 原文件未被破坏


def test_upsert_rejects_empty_cookie(tmp_path: Path) -> None:
    pool = tmp_path / "bili_cookies.json"
    with pytest.raises(ValueError):
        upsert_cookie(pool, "账号1", "   ")
    assert not pool.exists()


# ---------------------------------------------------------------------------
# 扫码登录（假会话）
# ---------------------------------------------------------------------------


def test_render_qr_png_returns_png_bytes() -> None:
    data = qrcode_login._render_qr_png("https://passport.bilibili.com/login?x=1")
    assert data[:8] == b"\x89PNG\r\n\x1a\n"


def test_harvest_set_cookie_picks_wanted_only() -> None:
    jar = qrcode_login._harvest_set_cookie(
        [
            "SESSDATA=sess-1; Path=/; HttpOnly",
            "sid=ignore-me; Path=/",
            "bili_jct=csrf-1; Path=/",
            "SESSDATA=sess-2; Path=/",  # 同名取最后一个
        ]
    )
    assert jar == {"SESSDATA": "sess-2", "bili_jct": "csrf-1"}


def test_build_cookie_parts_canonical_order() -> None:
    cookie = qrcode_login._build_cookie_parts(
        {"buvid3": "b3", "SESSDATA": "sess", "bili_jct": "csrf", "DedeUserID": "42"},
        "ac-time",
    )
    assert cookie == "SESSDATA=sess; bili_jct=csrf; buvid3=b3; DedeUserID=42; ac_time_value=ac-time"


async def test_start_qr_login_writes_png(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = FakeQrSession(
        lambda url, kwargs: FakeQrResponse(
            {"code": 0, "data": {"qrcode_key": "key-1", "url": "https://passport/login?k=1"}}
        )
    )
    _use_qr_session(monkeypatch, session)
    handle, img_path = await qrcode_login.start_qr_login("我的小号", tmp_path)
    assert handle.qrcode_key == "key-1"
    assert img_path == tmp_path / "qrcode_我的小号_1.png"
    assert img_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


async def test_start_qr_login_generate_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = FakeQrSession(
        lambda url, kwargs: FakeQrResponse({"code": -1, "message": "接口挂了"})
    )
    _use_qr_session(monkeypatch, session)
    with pytest.raises(RuntimeError):
        await qrcode_login.start_qr_login("我的小号", tmp_path)


def _poll_response(payload: dict, set_cookie: list[str] | None = None) -> FakeQrResponse:
    return FakeQrResponse({"code": 0, "data": payload}, set_cookie=set_cookie)


async def _wait(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[FakeQrResponse],
    *,
    timeout: int = 180,
) -> str:
    monkeypatch.setattr(qrcode_login, "_POLL_INTERVAL_SECONDS", 0)

    def _handler(url: str, kwargs: dict) -> FakeQrResponse:
        if "finger/spi" in url:
            return FakeQrResponse({"code": 0, "data": {"b_3": "b3", "b_4": "b4"}})
        return responses.pop(0)

    session = FakeQrSession(_handler)
    _use_qr_session(monkeypatch, session)
    handle = QrLoginHandle(qrcode_key="key-1", login_url="https://passport/login?k=1")
    return await qrcode_login._wait_for_scan(handle, "我的小号", timeout=timeout)


async def test_wait_for_scan_success_from_set_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    cookie = await _wait(
        monkeypatch,
        [
            _poll_response(
                {"code": 0, "refresh_token": "ac-time"},
                set_cookie=[
                    "SESSDATA=sess; Path=/",
                    "bili_jct=csrf; Path=/",
                    "DedeUserID=42; Path=/",
                ],
            )
        ],
    )
    assert "SESSDATA=sess" in cookie
    assert "bili_jct=csrf" in cookie
    assert "DedeUserID=42" in cookie
    assert "buvid3=b3" in cookie  # 缺 buvid3 时自动领一次
    assert cookie.endswith("ac_time_value=ac-time")


async def test_wait_for_scan_url_query_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    cookie = await _wait(
        monkeypatch,
        [
            _poll_response(
                {
                    "code": 0,
                    "url": "https://passport/login?SESSDATA=sess&bili_jct=csrf&foo=bar",
                }
            )
        ],
    )
    assert "SESSDATA=sess" in cookie and "bili_jct=csrf" in cookie
    assert "foo=bar" not in cookie


async def test_wait_for_scan_refuses_incomplete_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(QrLoginIncompleteCookieError):
        await _wait(
            monkeypatch,
            [_poll_response({"code": 0}, set_cookie=["bili_jct=csrf; Path=/"])],
        )


async def test_wait_for_scan_expired_raises_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(TimeoutError):
        await _wait(monkeypatch, [_poll_response({"code": 86038, "message": "二维码已失效"})])


async def test_wait_for_scan_pending_states_then_success(monkeypatch: pytest.MonkeyPatch) -> None:
    cookie = await _wait(
        monkeypatch,
        [
            _poll_response({"code": 86101}),  # 未扫码
            _poll_response({"code": 86090}),  # 已扫未确认
            _poll_response({"code": 0}, set_cookie=["SESSDATA=sess; Path=/"]),
        ],
    )
    assert "SESSDATA=sess" in cookie


async def test_wait_for_scan_poll_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qrcode_login, "_POLL_INTERVAL_SECONDS", 0.05)
    session = FakeQrSession(lambda url, kwargs: _poll_response({"code": 86101}))
    _use_qr_session(monkeypatch, session)
    handle = QrLoginHandle(qrcode_key="key-1", login_url="https://passport/login?k=1")
    with pytest.raises(TimeoutError):
        await qrcode_login._wait_for_scan(handle, "我的小号", timeout=1)


async def test_wait_for_scan_buvid_failure_does_not_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qrcode_login, "_POLL_INTERVAL_SECONDS", 0)

    def _handler(url: str, kwargs: dict) -> FakeQrResponse:
        if "finger/spi" in url:
            return FakeQrResponse(None, status=500)
        return _poll_response({"code": 0}, set_cookie=["SESSDATA=sess; Path=/"])

    _use_qr_session(monkeypatch, FakeQrSession(_handler))
    handle = QrLoginHandle(qrcode_key="key-1", login_url="https://passport/login?k=1")
    cookie = await qrcode_login._wait_for_scan(handle, "我的小号", timeout=180)
    assert cookie == "SESSDATA=sess"


async def test_login_with_qrcode_retries_then_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[tuple[int, str]] = []
    started: list[int] = []

    async def _fake_start(
        account_name: str, output_dir: Any, attempt: int = 1
    ) -> tuple[QrLoginHandle, Path]:
        started.append(attempt)
        return (
            QrLoginHandle("key", "https://passport/login?k=retry"),
            tmp_path / f"q_{attempt}.png",
        )

    calls = {"n": 0}

    async def _fake_wait(qr: QrLoginHandle, account_name: str, timeout: int | None) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("第一次超时")
        return "SESSDATA=sess"

    monkeypatch.setattr(qrcode_login, "start_qr_login", _fake_start)
    monkeypatch.setattr(qrcode_login, "_wait_for_scan", _fake_wait)

    def _on_qr(path: Path, attempt: int, total: int, login_url: str) -> None:
        attempts.append((attempt, login_url))

    cookie = await login_with_qrcode("我的小号", tmp_path, on_qr_ready=_on_qr)
    assert cookie == "SESSDATA=sess"
    # 每张码（含重发）都回调，且带上二维码内容供终端字符渲染
    assert attempts == [(1, "https://passport/login?k=retry"), (2, "https://passport/login?k=retry")]
    assert calls["n"] == 2
    # 换码必须把张序传给落盘函数（每张码独立文件名的前提）
    assert started == [1, 2]


async def test_login_with_qrcode_all_timeouts_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[int] = []

    async def _fake_start(
        account_name: str, output_dir: Any, attempt: int = 1
    ) -> tuple[QrLoginHandle, Path]:
        started.append(1)
        return QrLoginHandle("key", "https://passport/login"), tmp_path / "q.png"

    async def _fake_wait(qr: QrLoginHandle, account_name: str, timeout: int | None) -> str:
        raise TimeoutError("过期")

    monkeypatch.setattr(qrcode_login, "start_qr_login", _fake_start)
    monkeypatch.setattr(qrcode_login, "_wait_for_scan", _fake_wait)

    with pytest.raises(QrCodeLoginTimeoutError):
        await login_with_qrcode("我的小号", tmp_path)
    assert len(started) == qrcode_login._MAX_RETRIES == 3


async def test_start_qr_login_each_attempt_writes_own_png(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """每张码文件名带张序（qrcode_<号名>_<attempt>.png），换码绝不重写同路径。"""

    def _handler(url: str, kwargs: dict) -> FakeQrResponse:
        return FakeQrResponse(
            {"code": 0, "data": {"qrcode_key": "key-1", "url": "https://passport/login?k=1"}}
        )

    _use_qr_session(monkeypatch, FakeQrSession(_handler))
    _, p2 = await qrcode_login.start_qr_login("我的小号", tmp_path, 2)
    _, p3 = await qrcode_login.start_qr_login("我的小号", tmp_path, 3)
    assert p2 == tmp_path / "qrcode_我的小号_2.png"
    assert p3 == tmp_path / "qrcode_我的小号_3.png"
    assert p2.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert p3.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


async def test_start_qr_login_png_write_oserror_degrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PNG 写不进（Windows 看图器占用文件抛 OSError）不许崩：图片路径降级为 None。"""
    _use_qr_session(
        monkeypatch,
        FakeQrSession(
            lambda url, kwargs: FakeQrResponse(
                {
                    "code": 0,
                    "data": {"qrcode_key": "key-1", "url": "https://passport/login?k=1"},
                }
            )
        ),
    )

    def _locked(self: Path, data: Any) -> int:
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(Path, "write_bytes", _locked)
    handle, img_path = await qrcode_login.start_qr_login("我的小号", tmp_path, 2)
    assert handle.qrcode_key == "key-1"  # 轮询句柄照常返回，登录流程继续
    assert img_path is None  # 图片通道降级：如实以 None 告知调用方


async def test_login_with_qrcode_survives_locked_png(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端：每张 PNG 都写不进，登录轮询与取号照常完成，回调收到 None 路径。"""
    monkeypatch.setattr(qrcode_login, "_POLL_INTERVAL_SECONDS", 0)

    def _handler(url: str, kwargs: dict) -> FakeQrResponse:
        if "generate" in url:
            return FakeQrResponse(
                {
                    "code": 0,
                    "data": {"qrcode_key": "key-1", "url": "https://passport/login?k=1"},
                }
            )
        if "finger/spi" in url:
            return FakeQrResponse({"code": 0, "data": {"b_3": "b3", "b_4": "b4"}})
        return _poll_response(
            {"code": 0, "refresh_token": "ac"},
            set_cookie=["SESSDATA=sess; Path=/"],
        )

    _use_qr_session(monkeypatch, FakeQrSession(_handler))

    def _locked(self: Path, data: Any) -> int:
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(Path, "write_bytes", _locked)
    seen: list[Any] = []
    cookie = await login_with_qrcode(
        "我的小号", tmp_path, on_qr_ready=lambda p, a, t, u: seen.append(p)
    )
    assert cookie == "SESSDATA=sess; buvid3=b3; ac_time_value=ac"
    assert seen == [None]  # 图片通道降级如实告知，第一张码就扫码成功


# ---------------------------------------------------------------------------
# 终端字符二维码（半块字形 + ANSI 白底黑字）
# ---------------------------------------------------------------------------

_ANSI_SGR = re.compile(r"\x1b\[[0-9;]*m")
_QR_TEST_URL = (
    "https://passport.bilibili.com/h5-account/app-login/qrcode/auth"
    "?qrcode_key=fake-key-for-terminal-render-test"
)


def _qr_matrix(content: str) -> list[list[bool]]:
    """用 qrcode 库直接算出无边框模块矩阵（True=黑），作为比对基准。"""
    import qrcode

    qr = qrcode.QRCode(border=0)
    qr.add_data(content)
    qr.make(fit=True)
    return [[bool(v) for v in row] for row in qr.get_matrix()]


def _parse_terminal_qr(text: str) -> list[list[bool]]:
    """把 render_qr_terminal 的输出（含 ANSI）解析回模块矩阵，True=黑。

    一行文字 = 两行模块（▀=上黑、▄=下黑、█=全黑、空格=全白）；
    一个模块 = 两个字符宽且字形必须一致。渲染端对奇数总行数补了全白末行，
    解析后裁掉补位行（模块边长恒为奇数，与行数对齐）。
    """
    lines = [_ANSI_SGR.sub("", ln) for ln in text.split("\n")]
    width = len(lines[0])
    assert width % 2 == 0
    for ln in lines:
        assert len(ln) == width  # 行宽一致，否则终端换行会把码截断
    grid: list[list[bool]] = []
    for ln in lines:
        top: list[bool] = []
        bottom: list[bool] = []
        for c in range(width // 2):
            g = ln[2 * c]
            assert g == ln[2 * c + 1]
            assert g in " ▀▄█"
            top.append(g in "▀█")
            bottom.append(g in "▄█")
        grid.append(top)
        grid.append(bottom)
    return grid[: width // 2]


def test_render_qr_terminal_matrix_matches_qrcode_matrix() -> None:
    """可扫性实证（结构等价）：回读终端渲染 == qrcode 库原矩阵（含 4 模块白边）。

    环境无 pyzbar/zxing 等解码库，按塔台方案用矩阵比对锁定「打出来的就是
    这张二维码的完整矩阵」：定位角、时序图案、数据区、quiet zone 全一致。
    """
    art = qrcode_login.render_qr_terminal(_QR_TEST_URL)
    grid = _parse_terminal_qr(art)
    matrix = _qr_matrix(_QR_TEST_URL)
    zone = qrcode_login._QR_TERMINAL_QUIET_ZONE
    size = len(matrix) + zone * 2
    assert len(grid) == size
    assert all(len(row) == size for row in grid)
    for r in range(size):
        for c in range(size):
            inside = zone <= r < size - zone and zone <= c < size - zone
            expected = matrix[r - zone][c - zone] if inside else False
            assert grid[r][c] == expected, f"模块 ({r},{c}) 不一致"


def test_render_qr_terminal_line_structure_and_quiet_zone() -> None:
    """每行自带 ANSI 白底黑字与复位（不依赖终端主题），四周留白 ≥2 字符。"""
    art = qrcode_login.render_qr_terminal(_QR_TEST_URL)
    lines = art.split("\n")
    prefix = "\x1b[0m\x1b[47;30m"  # 白底(47)黑字(30)
    module_rows = len(_qr_matrix(_QR_TEST_URL)) + 2 * qrcode_login._QR_TERMINAL_QUIET_ZONE
    assert len(lines) == (module_rows + 1) // 2
    for ln in lines:
        assert ln.startswith(prefix)
        assert ln.endswith("\x1b[0m")
        body = ln[len(prefix) : -len("\x1b[0m")]
        assert len(body) == 2 * module_rows
        assert set(body) <= set(" ▀▄█")
    # quiet zone：最上/最下两行文字全白，每行左右 4 模块（8 字符）全白
    zone_chars = 2 * qrcode_login._QR_TERMINAL_QUIET_ZONE
    full_white = " " * (2 * module_rows)
    stripped = [ln[len(prefix) : -len("\x1b[0m")] for ln in lines]
    assert stripped[0] == full_white and stripped[1] == full_white
    assert stripped[-1] == full_white and stripped[-2] == full_white
    for body in stripped:
        assert body[:zone_chars] == " " * zone_chars
        assert body[-zone_chars:] == " " * zone_chars


def test_render_qr_terminal_requires_qrcode_lib(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qrcode_login, "qrcode", None)
    with pytest.raises(RuntimeError):
        qrcode_login.render_qr_terminal(_QR_TEST_URL)


# ---------------------------------------------------------------------------
# CLI：--check / --login-one
# ---------------------------------------------------------------------------


def test_cli_check_reports_online_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    pool = _write_pool(
        tmp_path / ".data" / "bili_cookies.json",
        [{"name": "一号", "cookie": "ck-1"}, {"name": "二号", "cookie": "ck-2"}],
    )
    state = tmp_path / ".data" / "farm_state.json"

    async def _fake_check_login(cookie: str) -> LoginStatus:
        if cookie == "ck-1":
            return LoginStatus(ok=True, uname="一号本人", mid=1)
        return LoginStatus(ok=False, reason="未登录（code=-101，cookie 可能已失效）")

    monkeypatch.setattr(cli, "check_login", _fake_check_login)
    exit_code = cli.main(["--file", str(pool), "--state-file", str(state), "--check"])

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "账号数：2（可用 2）" in out
    assert "一号｜池内状态=ready｜在线校验=通过（一号本人）" in out
    assert "二号｜池内状态=ready｜在线校验=失败（未登录" in out
    assert "1/2 个账号在线可用" in out


def test_cli_check_empty_pool_hints_login(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    exit_code = cli.main(
        [
            "--file", str(tmp_path / ".data" / "bili_cookies.json"),
            "--state-file", str(tmp_path / ".data" / "farm_state.json"),
            "--check",
        ]
    )
    out = capsys.readouterr().out
    assert exit_code == 0
    assert "池里还没有账号" in out
    assert "--login-one" in out
    assert "python -m bili_tools.credit_farm --login-one" in out  # 完整命令，可直接敲


def test_cli_login_one_creates_pool_entry_without_printing_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    pool = tmp_path / ".data" / "bili_cookies.json"
    state = tmp_path / ".data" / "farm_state.json"
    qr_dir = tmp_path / ".data"

    async def _fake_login(account_name: str, output_dir: Any, *, timeout: int, on_qr_ready: Any) -> str:
        on_qr_ready(
            Path(output_dir) / f"qrcode_{account_name}_1.png", 1, 3, _QR_TEST_URL
        )
        return "SESSDATA=SECRET-COOKIE; bili_jct=csrf"

    monkeypatch.setattr(cli, "login_with_qrcode", _fake_login)
    exit_code = cli.main(
        [
            "--file", str(pool), "--state-file", str(state),
            "--qr-output-dir", str(qr_dir), "--login-one", "我的小号",
        ]
    )

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "新号入池（新增账号）" in out
    assert "二维码已生成" in out
    # 双通道：终端字符码（ANSI 白底黑字 + 半块字形）与 PNG 路径同时出现
    assert "终端字符码" in out
    assert "\x1b[47;30m" in out
    assert any(g in out for g in "▀▄█")
    assert str(qr_dir / "qrcode_我的小号_1.png") in out
    assert "SECRET-COOKIE" not in out  # 凭证内容绝不打印

    data = json.loads(pool.read_text(encoding="utf-8"))
    assert data == [{"id": "我的小号", "name": "我的小号", "cookie": "SESSDATA=SECRET-COOKIE; bili_jct=csrf"}]
    assert "SECRET-COOKIE" not in state.read_text(encoding="utf-8")


def test_cli_login_one_reissued_qr_also_dual_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """超时重发的每一张码都要走双通道（字符码 + PNG 路径各一张）。"""
    pool = tmp_path / ".data" / "bili_cookies.json"

    async def _fake_login(account_name: str, output_dir: Any, *, timeout: int, on_qr_ready: Any) -> str:
        on_qr_ready(Path(output_dir) / f"qrcode_{account_name}_1.png", 1, 3, _QR_TEST_URL)
        on_qr_ready(Path(output_dir) / f"qrcode_{account_name}_2.png", 2, 3, _QR_TEST_URL + "&r=2")
        return "SESSDATA=sess"

    monkeypatch.setattr(cli, "login_with_qrcode", _fake_login)
    exit_code = cli.main(
        [
            "--file", str(pool), "--state-file", str(tmp_path / "state.json"),
            "--qr-output-dir", str(tmp_path / ".data"), "--login-one", "我的小号",
        ]
    )
    out = capsys.readouterr().out
    assert exit_code == 0
    assert "[1/3]" in out and "[2/3]" in out
    assert out.count("终端字符码") == 2  # 两张码都打了字符码
    assert out.count("图片码") == 2  # 两张码都打了 PNG 路径
    assert "python -m bili_tools.credit_farm --check" in out  # 收尾提示可直接敲


def test_cli_login_one_terminal_render_failure_falls_back_to_png(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """字符码渲染失败不许阻断扫码流程：如实报降级，图片通道照常给。"""
    pool = tmp_path / ".data" / "bili_cookies.json"

    def _boom(content: str) -> str:
        raise RuntimeError("渲染爆炸")

    async def _fake_login(account_name: str, output_dir: Any, *, timeout: int, on_qr_ready: Any) -> str:
        on_qr_ready(Path(output_dir) / f"qrcode_{account_name}_1.png", 1, 3, _QR_TEST_URL)
        return "SESSDATA=sess"

    monkeypatch.setattr(cli, "login_with_qrcode", _fake_login)
    monkeypatch.setattr(cli, "render_qr_terminal", _boom)
    exit_code = cli.main(
        [
            "--file", str(pool), "--state-file", str(tmp_path / "state.json"),
            "--qr-output-dir", str(tmp_path / ".data"), "--login-one", "我的小号",
        ]
    )
    out = capsys.readouterr().out
    assert exit_code == 0
    assert "终端字符二维码渲染失败" in out  # 降级必须明说
    assert "qrcode_我的小号_1.png" in out  # 图片通道不受影响
    assert "\x1b[47;30m" not in out  # 没有残缺的字符码输出


def test_cli_login_one_png_save_failure_degrades_honestly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """回调收到 None 图片路径（PNG 被占用写不进）：如实提示改扫字符码，
    终端字符码照常打印、登录流程继续走完。"""
    pool = tmp_path / ".data" / "bili_cookies.json"

    async def _fake_login(account_name: str, output_dir: Any, *, timeout: int, on_qr_ready: Any) -> str:
        on_qr_ready(None, 1, 3, _QR_TEST_URL)  # 引擎侧 PNG 保存失败
        on_qr_ready(Path(output_dir) / f"qrcode_{account_name}_2.png", 2, 3, _QR_TEST_URL + "&r=2")
        return "SESSDATA=sess"

    monkeypatch.setattr(cli, "login_with_qrcode", _fake_login)
    exit_code = cli.main(
        [
            "--file", str(pool), "--state-file", str(tmp_path / "state.json"),
            "--qr-output-dir", str(tmp_path / ".data"), "--login-one", "我的小号",
        ]
    )
    out = capsys.readouterr().out
    assert exit_code == 0
    assert "图片码保存失败" in out  # 降级必须明说
    assert "请扫屏幕上的字符码" in out
    assert "\x1b[47;30m" in out  # 图片挂了字符码通道照常
    assert "qrcode_我的小号_2.png" in out  # 后续码图片通道恢复照常打路径
    data = json.loads(pool.read_text(encoding="utf-8"))
    assert data[0]["cookie"] == "SESSDATA=sess"  # 登录结果不受图片通道影响


def test_cli_login_one_failure_returns_1_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    pool = tmp_path / ".data" / "bili_cookies.json"

    async def _fake_login(account_name: str, output_dir: Any, *, timeout: int, on_qr_ready: Any) -> str:
        raise QrCodeLoginTimeoutError("扫码登录失败：3 次都超时")

    monkeypatch.setattr(cli, "login_with_qrcode", _fake_login)
    exit_code = cli.main(
        ["--file", str(pool), "--state-file", str(tmp_path / "state.json"), "--login-one", "我的小号"]
    )
    out = capsys.readouterr().out
    assert exit_code == 1
    assert "扫码失败" in out
    assert not pool.exists()


def test_cli_without_args_prints_help(capsys: pytest.CaptureFixture) -> None:
    assert cli.main([]) == 0
    assert "--login-one" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 配置读取（config）
# ---------------------------------------------------------------------------


def test_load_dotenv_parsing_rules(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# 注释行\n"
        "\n"
        "NEWAPI_KEY=abc123\n"
        'SILICONFLOW_API_KEY="quoted value"\n'
        "NO_EQUALS_LINE\n"
        "BILI_COOKIE='single-quoted'\n"
        "EMPTY_VALUE=\n",
        encoding="utf-8",
    )
    env = config.load_dotenv(env_file)
    assert env["NEWAPI_KEY"] == "abc123"
    assert env["SILICONFLOW_API_KEY"] == "quoted value"
    assert env["BILI_COOKIE"] == "single-quoted"
    assert env["EMPTY_VALUE"] == ""
    assert "NO_EQUALS_LINE" not in env
    assert config.load_dotenv(tmp_path / "不存在.env") == {}


def test_get_config_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    env_dict = {"SOME_KEY": "from-env-file"}
    assert config.get_config("SOME_KEY", env_dict) == "from-env-file"
    assert config.get_config("MISSING_KEY", env_dict, "fallback") == "fallback"
    monkeypatch.setenv("SOME_KEY", "from-os-environ")
    assert config.get_config("SOME_KEY", env_dict) == "from-os-environ"


def test_load_env_into_environ_does_not_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BILI_TOOLS_TEST_KEY", raising=False)
    monkeypatch.setenv("BILI_TOOLS_TEST_KEY_EXISTING", "已有值")
    path = tmp_path / ".env"
    path.write_text(
        "BILI_TOOLS_TEST_KEY=注入值\nBILI_TOOLS_TEST_KEY_EXISTING=不该覆盖\n",
        encoding="utf-8",
    )
    loaded = config.load_env_into_environ(path)
    assert loaded["BILI_TOOLS_TEST_KEY"] == "注入值"
    assert os.environ["BILI_TOOLS_TEST_KEY"] == "注入值"
    assert os.environ["BILI_TOOLS_TEST_KEY_EXISTING"] == "已有值"  # setdefault 语义


def test_default_paths_point_into_project_data_dir() -> None:
    root = config.repo_root()
    assert (root / "src" / "bili_tools").is_dir()
    assert config.default_env_path() == root / ".env"
    assert config.DEFAULT_COOKIE_FILE == root / ".data" / "bili_cookies.json"
    assert config.DEFAULT_FARM_STATE_FILE == root / ".data" / "farm_state.json"
