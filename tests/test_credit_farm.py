"""本地凭证池测试：全部 mock，零网络请求、零付费调用。

覆盖面：池文件加载/去重、轮换与冷却状态、状态落盘、取号接线、扫码登录
（假会话驱动状态机）、池文件写回、CLI（--check / --login-one）。
"""

from __future__ import annotations

import json
import os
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
    assert img_path == tmp_path / "qrcode_我的小号.png"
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
    attempts: list[int] = []

    async def _fake_start(account_name: str, output_dir: Any) -> tuple[QrLoginHandle, Path]:
        return QrLoginHandle("key", "https://passport/login"), tmp_path / "q.png"

    calls = {"n": 0}

    async def _fake_wait(qr: QrLoginHandle, account_name: str, timeout: int | None) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("第一次超时")
        return "SESSDATA=sess"

    monkeypatch.setattr(qrcode_login, "start_qr_login", _fake_start)
    monkeypatch.setattr(qrcode_login, "_wait_for_scan", _fake_wait)

    def _on_qr(path: Path, attempt: int, total: int) -> None:
        attempts.append(attempt)

    cookie = await login_with_qrcode("我的小号", tmp_path, on_qr_ready=_on_qr)
    assert cookie == "SESSDATA=sess"
    assert attempts == [1, 2]
    assert calls["n"] == 2


async def test_login_with_qrcode_all_timeouts_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[int] = []

    async def _fake_start(account_name: str, output_dir: Any) -> tuple[QrLoginHandle, Path]:
        started.append(1)
        return QrLoginHandle("key", "https://passport/login"), tmp_path / "q.png"

    async def _fake_wait(qr: QrLoginHandle, account_name: str, timeout: int | None) -> str:
        raise TimeoutError("过期")

    monkeypatch.setattr(qrcode_login, "start_qr_login", _fake_start)
    monkeypatch.setattr(qrcode_login, "_wait_for_scan", _fake_wait)

    with pytest.raises(QrCodeLoginTimeoutError):
        await login_with_qrcode("我的小号", tmp_path)
    assert len(started) == qrcode_login._MAX_RETRIES == 3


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


def test_cli_login_one_creates_pool_entry_without_printing_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    pool = tmp_path / ".data" / "bili_cookies.json"
    state = tmp_path / ".data" / "farm_state.json"
    qr_dir = tmp_path / ".data"

    async def _fake_login(account_name: str, output_dir: Any, *, timeout: int, on_qr_ready: Any) -> str:
        on_qr_ready(Path(output_dir) / f"qrcode_{account_name}.png", 1, 3)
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
    assert "SECRET-COOKIE" not in out  # 凭证内容绝不打印

    data = json.loads(pool.read_text(encoding="utf-8"))
    assert data == [{"id": "我的小号", "name": "我的小号", "cookie": "SESSDATA=SECRET-COOKIE; bili_jct=csrf"}]
    assert "SECRET-COOKIE" not in state.read_text(encoding="utf-8")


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
