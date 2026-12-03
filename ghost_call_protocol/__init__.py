"""Spectral telemetry of observable process and caller-supplied signals.

This module does not read model internals. Token activations, attention
weights, logits, and inference-engine latency are always reported as
unavailable and are never estimated, simulated, or labeled by proxy.
"""

from .reading import (
    SCHEMA_VERSION,
    build_fixture_reading,
    build_reading,
    default_log_dir,
    schema_path,
    validate_reading,
    write_reading,
)
from .measure import (
    load_events,
    sample_host,
    timed_call,
    timed_shell,
)
from .spectrum import analyze_series

__all__ = [
    "SCHEMA_VERSION",
    "analyze_series",
    "build_fixture_reading",
    "build_reading",
    "default_log_dir",
    "load_events",
    "sample_host",
    "schema_path",
    "timed_call",
    "timed_shell",
    "validate_reading",
    "write_reading",
]

__version__ = "1.0.0"
