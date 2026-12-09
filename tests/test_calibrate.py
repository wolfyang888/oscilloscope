from datetime import datetime, timezone

from dho_capture.calibrate import (
    calibrate_gpio_anchor, calibrate_rtt, fingerprint_matches, is_valid,
    load_calibration, save_calibration,
)
from dho_capture.clock import Clock


class QueryTransport:
    def __init__(self, delays_ns=(1000, 3000, 2000, 5000)):
        self.delays = list(delays_ns)

    def query(self, cmd, *, strip=True):
        return "RIGOL TECHNOLOGIES,DHO924S,DS1,00.01.04"


def test_rtt_reports_median_and_budget():
    c = calibrate_rtt(QueryTransport(), Clock(), samples=8)
    assert c.method == "rtt"
    assert c.rtt_ns_median is not None and c.rtt_ns_median >= 0
    assert c.uncertainty_s >= 0
    assert c.samples == 8
    assert "NOT a clock offset" in c.note


def test_gpio_anchor_median_and_validity():
    c = calibrate_gpio_anchor(
        [0.0002, 0.00022, 0.00018, 0.00021],
        fingerprints={"port": "COM5", "baud": 921600},
        valid_hours=1,
    )
    assert c.method == "gpio_anchor"
    assert abs(c.d_sys_us_median - 205) < 1
    assert is_valid(c, {"port": "COM5", "baud": 921600}) is True
    assert is_valid(c, {"port": "COM7", "baud": 921600}) is False


def test_expired_calibration():
    c = calibrate_gpio_anchor([0.0002], valid_hours=0)
    assert is_valid(c, now=datetime.now(timezone.utc).replace(year=2099)) is False


def test_save_load_roundtrip(tmp_path):
    c = calibrate_gpio_anchor([0.0003], fingerprints={"port": "COM9"})
    p = tmp_path / "cal" / "calibration.json"
    save_calibration(c, p)
    loaded = load_calibration(p)
    assert loaded.method == c.method
    assert loaded.fingerprints == c.fingerprints
