"""Assemble, validate, and store a spectral reading."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from .measure import (
    DEFAULT_FS_HZ,
    DEFAULT_WINDOW_TOKENS,
    CallerEvent,
    HostSample,
    event_series,
    sample_host,
)
from .spectrum import analyze_series

SCHEMA_VERSION = "1.0.0"
MODULE_NAME = "ghost_call_protocol"

MODEL_INTERNAL_REASON = (
    "The running assistant process has no access to model token activations, "
    "attention weights, logits, or the model's own inference-latency internals. "
    "This field is never estimated, simulated, randomized, or proxy-labeled."
)
MODEL_INTERNAL_KEYS = (
    "token_activation_density",
    "attention_weight_entropy",
    "logits",
    "model_inference_latency_internals",
)

HOST_SIGNAL_SPECS = (
    ("process_cpu_percent", "%", "observed", "This process CPU use from /proc/self/stat deltas."),
    ("host_cpu_percent", "%", "observed", "System CPU use from /proc/stat (100 * (1 - idle_ticks / total_ticks))."),
    ("process_rss_bytes", "bytes", "observed", "This process RSS from /proc/self/statm."),
    (
        "process_io_rate_bytes_per_second",
        "bytes/s",
        "observed",
        "This process IO rate from /proc/self/io (delta of read_bytes + write_bytes over dt).",
    ),
    ("host_load_average_1m", "load", "observed", "1-minute load average from /proc/loadavg."),
    (
        "tool_shell_wall_latency_seconds",
        "seconds",
        "observed",
        "Wall-clock duration of a command the module wrapped with perf_counter.",
    ),
)

EVENT_SIGNAL_SPECS = (
    (
        "inter_event_interval_seconds",
        "seconds",
        "observed",
        "Interval between successive caller-supplied events, resampled onto a uniform grid.",
    ),
    (
        "message_char_count_proxy",
        "characters",
        "proxy",
        "Character count of caller-supplied text or event payloads (a size proxy, not a model signal).",
    ),
    (
        "token_size_proxy",
        "tokens",
        "proxy",
        "Caller-supplied token count, or chars/4 when omitted. Not a model tokenizer output.",
    ),
    (
        "context_pressure_proxy",
        "ratio",
        "estimate",
        "Estimate: cumulative token_size_proxy divided by the configured context window.",
    ),
)


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def schema_path() -> Path:
    return repo_root() / "ghost-call-protocol" / "schema.json"


def default_log_dir() -> Path:
    return repo_root() / "ghost-call-protocol" / "logs"


def unavailable(reason: str) -> dict[str, Any]:
    return {"available": False, "reason": reason}


def model_internals() -> dict[str, Any]:
    return {key: unavailable(MODEL_INTERNAL_REASON) for key in MODEL_INTERNAL_KEYS}


def _now() -> datetime:
    return datetime.now().astimezone()


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.isoformat(timespec="microseconds")


def _finite_series(values: list[float | None] | list[float] | None) -> list[float] | None:
    if not values:
        return None
    cleaned: list[float] = []
    for item in values:
        if item is None:
            return None
        number = float(item)
        if not np.isfinite(number):
            return None
        cleaned.append(number)
    return cleaned


def _signal_from_series(
    values: list[float | None] | list[float] | None,
    fs_hz: float,
    *,
    unit: str,
    kind: str,
    description: str,
    empty_reason: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    series = _finite_series(values)
    if series is None:
        return unavailable(empty_reason)
    return analyze_series(
        series,
        fs_hz,
        unit=unit,
        kind=kind,
        description=description,
        metadata=metadata,
    )


def _sampling_block(
    fs_hz: float,
    duration_seconds: float,
    n_samples: int,
    measured_fs_hz: float | None = None,
) -> dict[str, Any]:
    block: dict[str, Any] = {
        "fs_hz": float(fs_hz),
        "duration_seconds": float(duration_seconds),
        "n_samples": int(n_samples),
        "window": "hann",
        "detrend": True,
    }
    if measured_fs_hz is not None:
        block["measured_fs_hz"] = float(measured_fs_hz)
    return block


def build_reading(
    *,
    host: HostSample | None = None,
    events: list[CallerEvent] | None = None,
    window_tokens: float = DEFAULT_WINDOW_TOKENS,
    source: str = "host_sample",
    notes: list[str] | None = None,
    fixture_signal: dict[str, Any] | None = None,
    timestamp: datetime | None = None,
    fs_hz: float | None = None,
    duration_seconds: float | None = None,
) -> dict[str, Any]:
    """Build one schema-conforming reading. Model internals are always unavailable."""
    stamp = timestamp or (host.timestamps[-1] if host and host.timestamps else _now())
    collected_notes = list(notes or [])
    signals: dict[str, Any] = {}

    nominal_fs = fs_hz
    duration = duration_seconds
    n_samples = 0
    measured_fs = None

    if host is not None:
        nominal_fs = host.fs_hz
        duration = host.duration_seconds
        n_samples = len(host.timestamps)
        measured_fs = host.measured_fs_hz
        collected_notes.extend(host.notes)
        missing_host = "Host sample did not produce a complete finite series for this signal."
        for name, unit, kind, description in HOST_SIGNAL_SPECS:
            series = getattr(host, name)
            reason = missing_host
            if name == "tool_shell_wall_latency_seconds" and all(v is None for v in series):
                reason = "No command was wrapped, so wall-clock tool/shell latency was not collected."
            signals[name] = _signal_from_series(
                series,
                host.fs_hz,
                unit=unit,
                kind=kind,
                description=description,
                empty_reason=reason,
            )
    else:
        for name, _unit, _kind, _description in HOST_SIGNAL_SPECS:
            signals[name] = unavailable(
                "No host sample was taken for this reading."
            )

    event_fs = nominal_fs or DEFAULT_FS_HZ
    if events:
        derived = event_series(events, event_fs, window_tokens=window_tokens)
        collected_notes.extend(derived["notes"])
        event_fs_used = float(derived["fs_hz"])
        if nominal_fs is None:
            nominal_fs = event_fs_used
        if duration is None and derived["metadata"].get("resampled_n"):
            n = int(derived["metadata"]["resampled_n"])
            n_samples = max(n_samples, n)
            if event_fs_used > 0 and n > 1:
                duration = (n - 1) / event_fs_used
        for name, unit, kind, description in EVENT_SIGNAL_SPECS:
            series = derived.get(name)
            extra_meta = dict(derived["metadata"])
            if series is None:
                signals[name] = unavailable(
                    next(
                        (
                            note
                            for note in derived["notes"]
                            if name.split("_")[0] in note.lower() or "event" in note.lower()
                        ),
                        "Caller events were insufficient to build this series.",
                    )
                )
            else:
                signals[name] = _signal_from_series(
                    series,
                    event_fs_used,
                    unit=unit,
                    kind=kind,
                    description=description,
                    empty_reason="Caller event series was empty after resampling.",
                    metadata=extra_meta,
                )
    else:
        reason = "No event log or text was supplied; this signal is not inferred."
        for name, _unit, _kind, _description in EVENT_SIGNAL_SPECS:
            signals[name] = unavailable(reason)

    signals.update(model_internals())
    if fixture_signal is not None:
        signals["test_fixture_sine"] = fixture_signal

    if nominal_fs is None:
        nominal_fs = DEFAULT_FS_HZ
    if duration is None:
        duration = 0.0

    reading: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "module": MODULE_NAME,
        "timestamp": _iso(stamp),
        "source": source,
        "notes": collected_notes,
        "sampling": _sampling_block(nominal_fs, duration, n_samples, measured_fs),
        "unavailable_model_internals": model_internals(),
        "signals": signals,
    }
    return reading


def build_fixture_reading(
    frequency_hz: float,
    *,
    fs_hz: float = 50.0,
    duration_seconds: float = 4.0,
    amplitude: float = 1.0,
) -> dict[str, Any]:
    """Construct a reading whose test_fixture_sine is a synthetic sinusoid.

    This series is a test fixture only. It is not a measured internal state.
    """
    n = int(round(duration_seconds * fs_hz))
    t = np.arange(n, dtype=float) / fs_hz
    series = amplitude * np.sin(2.0 * np.pi * frequency_hz * t)
    fixture = analyze_series(
        series,
        fs_hz,
        unit="amplitude",
        kind="test_fixture",
        description=(
            f"Synthetic sine of {frequency_hz:g} Hz, amplitude {amplitude:g}, "
            "generated as a test fixture to verify FFT recovery. "
            "Not a measured process or model signal."
        ),
        metadata={
            "fixture": True,
            "known_frequency_hz": float(frequency_hz),
            "amplitude": float(amplitude),
        },
    )
    return build_reading(
        host=None,
        events=None,
        source="test_fixture",
        notes=[
            "test_fixture_sine is a synthetic sinusoid used only to verify FFT recovery.",
            "Host and event signals were not collected for this fixture reading.",
        ],
        fixture_signal=fixture,
        fs_hz=fs_hz,
        duration_seconds=duration_seconds,
        timestamp=_now(),
    )


def load_schema() -> dict[str, Any]:
    return json.loads(schema_path().read_text(encoding="utf-8"))


def validate_reading(reading: dict[str, Any]) -> None:
    """Raise jsonschema.ValidationError if the reading does not match the schema."""
    import jsonschema

    jsonschema.validate(instance=reading, schema=load_schema())


def write_reading(reading: dict[str, Any], log_dir: Path | None = None) -> Path:
    """Append one JSON line under ghost-call-protocol/logs/YYYY-MM-DD.jsonl."""
    validate_reading(reading)
    directory = Path(log_dir) if log_dir is not None else default_log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromisoformat(reading["timestamp"])
    filename = stamp.date().isoformat() + ".jsonl"
    path = directory / filename
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(reading, default=str) + "\n")
    return path


def collect_reading(
    seconds: float,
    fs_hz: float = DEFAULT_FS_HZ,
    *,
    events_path: Path | str | None = None,
    text: str | None = None,
    window_tokens: float = DEFAULT_WINDOW_TOKENS,
    wrap_command: list[str] | None = None,
) -> dict[str, Any]:
    from .measure import load_events

    if wrap_command is None:
        wrapped: list[str] | tuple[str, ...] | None = ("true",)
    elif len(wrap_command) == 0:
        wrapped = None
    else:
        wrapped = wrap_command
    host = sample_host(seconds, fs_hz, wrap_command=wrapped)
    ev = load_events(events_path, text=text) if (events_path or text) else None
    source = "events_and_host" if ev else "host_sample"
    return build_reading(host=host, events=ev, window_tokens=window_tokens, source=source)
