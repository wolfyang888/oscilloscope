"""Backward-compatible name for the plan3 sender service.

plan3 §3.4 generalizes SerialSyncService to SenderService.  The implementation
now lives in :mod:`dho_capture.sender_service`; old imports keep working.
"""

from __future__ import annotations

from .sender_service import SenderService, SyncState, TransportFactory

SerialSyncService = SenderService

__all__ = ["SenderService", "SerialSyncService", "SyncState", "TransportFactory"]
