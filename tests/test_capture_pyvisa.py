"""tools/capture_pyvisa.py 的分片收满逻辑测试（不需要真实设备）。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("pyvisa")

_MODULE_PATH = Path(__file__).resolve().parents[1] / "tools" / "capture_pyvisa.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("capture_pyvisa", _MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cap = _load_module()


class FakeInst:
    """按序吐出预设分片；用尽后抛超时，模拟设备已发完。"""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.calls = 0

    def read_raw(self):
        self.calls += 1
        if not self._chunks:
            raise TimeoutError("VI_ERROR_TMO")
        return self._chunks.pop(0)


def _block(payload: bytes) -> bytes:
    return b"#" + str(len(str(len(payload)))).encode() + str(len(payload)).encode() + payload


def test_reads_all_fragments_until_declared_length():
    """块头声明 136701 字节，必须循环读满，不能只拿首片 20480。"""
    payload = bytes(range(256)) * 534 + b"x"  # 136705 字节
    payload = payload[:136701]
    block = _block(payload)
    chunks = [block[i : i + 20480] for i in range(0, len(block), 20480)]
    assert len(chunks) > 1

    inst = FakeInst(chunks)
    body, first_len = cap.read_full_block(inst)

    assert first_len == 20480
    assert body == payload
    assert len(body) == 136701


def test_falls_back_to_iend_when_header_unparseable():
    """块头不可解析（设备回的是非标准头）时，退化为收到 IEND 为止。"""
    png = cap.PNG_MAGIC + b"\x00" * 300 + cap.IEND
    chunks = [b"garbage-header" + png[:-40], png[-40:]]

    inst = FakeInst(chunks)
    body, _ = cap.read_full_block(inst)

    assert body.endswith(cap.IEND)


def test_stops_when_device_has_no_more_data():
    """设备发完后再读会超时，函数必须吞掉超时而不是抛出。"""
    png = cap.PNG_MAGIC + b"\x00" * 100 + cap.IEND
    # 块头声明 999999999 字节，实际只给了一片，后续 read_raw 必超时
    inst = FakeInst([b"#9999999999" + png])

    body, _ = cap.read_full_block(inst)  # 不应抛异常

    assert body == png
    assert inst.calls >= 2
