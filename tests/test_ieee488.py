import pytest

from dho_capture.errors import ScreenshotParseError
from dho_capture.utils.ieee488 import build_binary_block, parse_binary_block


def test_known_header():
    payload = b"PNG-DATA" * 10  # 80 bytes -> length field "80" -> header "#280"
    block = build_binary_block(payload)
    assert block.startswith(b"#280")
    assert parse_binary_block(block) == payload


def test_length_width_variants():
    for n in (1, 5, 80, 387356):
        payload = b"x" * n
        assert parse_binary_block(build_binary_block(payload)) == payload


def test_empty_payload():
    assert parse_binary_block(b"#100") == b""


def test_reject_missing_hash():
    with pytest.raises(ScreenshotParseError, match="start with"):
        parse_binary_block(b"9000387356abc")


def test_reject_indefinite_length():
    with pytest.raises(ScreenshotParseError, match="Indefinite"):
        parse_binary_block(b"#0")


def test_reject_truncated_length():
    with pytest.raises(ScreenshotParseError, match="Truncated"):
        parse_binary_block(b"#90")


def test_reject_truncated_payload():
    # #9 = 9-digit length field "000000010" = 10 bytes, but only 3 bytes follow
    with pytest.raises(ScreenshotParseError, match="Truncated payload"):
        parse_binary_block(b"#9000000010abc")


def test_reject_non_digit_length():
    with pytest.raises(ScreenshotParseError, match="Invalid length"):
        parse_binary_block(b"#9ABCDEFGHI")
