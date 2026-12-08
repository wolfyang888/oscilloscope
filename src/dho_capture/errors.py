"""Core exception types for dho_capture."""


class DhoCaptureError(Exception):
    """Base exception for all tool errors."""


class ScopeNotConnectedError(DhoCaptureError):
    """No scope connection or connection lost."""


class ScopeTimeoutError(DhoCaptureError):
    """SCPI operation timed out."""


class TriggerTimeoutError(DhoCaptureError):
    """Waiting for trigger condition exceeded timeout."""


class ScreenshotParseError(DhoCaptureError):
    """Failed to parse IEEE 488.2 binary block or image data."""


class WaveformParseError(DhoCaptureError):
    """Failed to parse waveform preamble or data."""


class UnsupportedModelError(DhoCaptureError):
    """Connected device is not a supported model."""


class ConfigError(DhoCaptureError):
    """Invalid configuration file or value."""
