import pytest

from dho_capture.errors import UnsupportedModelError
from dho_capture.scope import ensure_supported, identify
from dho_capture.transport import ScopeTransport

from test_fake_scope import FakeVisaResource


def test_identify_and_validate():
    transport = ScopeTransport()
    transport.connect(FakeVisaResource())
    info = identify(transport)
    assert info.manufacturer == "RIGOL TECHNOLOGIES"
    assert info.model == "DHO924S"
    assert info.serial == "DS1A000000001"
    assert info.firmware == "00.01.05"
    assert info.is_dho924s is True
    ensure_supported(info)
    transport.close()


def test_wrong_model_rejected():
    transport = ScopeTransport()
    transport.connect(FakeVisaResource(idn="RIGOL TECHNOLOGIES,DS1074Z,DS1A000001,00.04.02"))
    info = identify(transport)
    with pytest.raises(UnsupportedModelError, match="Expected DHO924S"):
        ensure_supported(info)
    transport.close()


def test_query_binary_uses_blocks():
    transport = ScopeTransport()
    fake = FakeVisaResource()
    transport.connect(fake)
    raw = transport.query_binary(":DISPlay:DATA? PNG")
    assert raw[0:1] == b"#"
    assert fake.last_query == ":DISPlay:DATA? PNG"
    transport.close()


def test_not_connected():
    transport = ScopeTransport()
    with pytest.raises(Exception):
        transport.query("*IDN?")
