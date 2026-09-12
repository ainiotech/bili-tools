"""BV 号 / URL 解析测试（纯本地，零网络）。"""

from __future__ import annotations

from bili_tools.parser import is_b23_link, parse_video_id


def test_parse_video_id_pure_bv() -> None:
    assert parse_video_id("BV1xx411c7mD") == "BV1xx411c7mD"


def test_parse_video_id_full_url_and_params() -> None:
    assert (
        parse_video_id("https://www.bilibili.com/video/BV1xx411c7mD") == "BV1xx411c7mD"
    )
    assert (
        parse_video_id("https://www.bilibili.com/video/BV1xx411c7mD?p=2&t=30")
        == "BV1xx411c7mD"
    )


def test_parse_video_id_strips_whitespace() -> None:
    assert parse_video_id("  BV1xx411c7mD  ") == "BV1xx411c7mD"


def test_parse_video_id_rejects_b23_and_junk() -> None:
    # b23 短链里没有 BV 号，解析不出（短链判定交给 is_b23_link）
    assert parse_video_id("https://b23.tv/abc123") is None
    assert parse_video_id("hello world") is None
    assert parse_video_id("") is None
    assert parse_video_id("   ") is None
    # BV 号后面必须正好 10 位
    assert parse_video_id("BV1xx411c7m") is None


def test_is_b23_link() -> None:
    assert is_b23_link("https://b23.tv/abc123") is True
    assert is_b23_link(" B23.TV/xyz ") is True
    assert is_b23_link("https://www.bilibili.com/video/BV1xx411c7mD") is False
    assert is_b23_link("") is False
