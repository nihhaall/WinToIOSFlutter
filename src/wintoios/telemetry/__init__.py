"""Opt-in anonymous Firebase Auth + Cloud Firestore telemetry client."""

from __future__ import annotations

from wintoios.telemetry.client import TelemetryClient, send_telemetry_event

__all__ = ["TelemetryClient", "send_telemetry_event"]
