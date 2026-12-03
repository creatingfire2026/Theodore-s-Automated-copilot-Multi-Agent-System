"""Self-tests for ghost_call_protocol. No model internals are fabricated."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from ghost_call_protocol.measure import CallerEvent, load_events, timed_shell
from ghost_call_protocol.reading import (
    MODEL_INTERNAL_KEYS,
    build_fixture_reading,
    collect_reading,
    validate_reading,
    write_reading,
)
from ghost_call_protocol.spectrum import analyze_series

ISO_OFFSET = re.compile(r".*[+-]\d{2}:\d{2}$")
KNOWN_SINE_HZ = 5.0
# Frequency resolution is fs/n = 50/200 = 0.25 Hz; allow one bin.
SINE_TOLERANCE_HZ = 0.3


def _walk_unavailable(obj, path=""):
    found = []
    if isinstance(obj, dict):
        if obj.get("available") is False:
            found.append((path, obj))
        for key, value in obj.items():
            found.extend(_walk_unavailable(value, f"{path}.{key}" if path else key))
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            found.extend(_walk_unavailable(value, f"{path}[{i}]"))
    return found


def assert_unavailable_have_no_numbers(reading: dict) -> list[tuple[str, dict]]:
    entries = _walk_unavailable(reading)
    assert entries, "expected at least one unavailable field"
    for path, obj in entries:
        assert set(obj.keys()) == {"available", "reason"}, (
            f"{path} must have only available and reason, got {sorted(obj)}"
        )
        assert obj["available"] is False
        assert isinstance(obj["reason"], str) and obj["reason"]
        for value in obj.values():
            # bool is a subclass of int; available:false is a flag, not a measurement.
            if isinstance(value, bool):
                assert value is False
                continue
            assert not isinstance(value, (int, float)), f"{path} carries a number: {obj}"
    return entries


def test_fixture_sine_fft_recovers_known_frequency():
    """test_fixture_sine is a synthetic sinusoid, not a measured internal state."""
    reading = build_fixture_reading(KNOWN_SINE_HZ, fs_hz=50.0, duration_seconds=4.0)
    validate_reading(reading)
    assert reading["source"] == "test_fixture"
    fixture = reading["signals"]["test_fixture_sine"]
    assert fixture["available"] is True
    assert fixture["kind"] == "test_fixture"
    assert fixture["metadata"]["fixture"] is True
    assert fixture["metadata"]["known_frequency_hz"] == KNOWN_SINE_HZ
    assert fixture["dominant_frequency_hz"] == pytest.approx(KNOWN_SINE_HZ, abs=SINE_TOLERANCE_HZ)
    assert fixture["period_seconds"] == pytest.approx(1.0 / KNOWN_SINE_HZ, abs=0.05)
    assert fixture["temporal_wavelength_seconds"] == fixture["period_seconds"]
    assert "not a spatial wavelength" in fixture["temporal_wavelength_note"].lower()
    assert ISO_OFFSET.match(reading["timestamp"])
    datetime.fromisoformat(reading["timestamp"])  # tz-aware ISO-8601
    assert_unavailable_have_no_numbers(reading)
    for key in MODEL_INTERNAL_KEYS:
        assert reading["signals"][key]["available"] is False
        assert reading["unavailable_model_internals"][key]["available"] is False


def test_analyze_series_rejects_short_and_nonfinite():
    short = analyze_series([1.0, 2.0, 3.0], 10.0, unit="u", kind="observed", description="d")
    assert short["available"] is False
    assert "available" in short and "reason" in short
    assert set(short) == {"available", "reason"}

    import math

    nonfinite = analyze_series(
        [math.nan] + [0.0] * 15,
        10.0,
        unit="u",
        kind="observed",
        description="d",
    )
    assert nonfinite["available"] is False
    assert set(nonfinite) == {"available", "reason"}


def test_short_real_host_sample_validates(tmp_path: Path):
    reading = collect_reading(seconds=1.0, fs_hz=10.0)
    validate_reading(reading)
    assert reading["source"] == "host_sample"
    assert reading["sampling"]["window"] == "hann"
    assert reading["sampling"]["detrend"] is True
    assert reading["sampling"]["n_samples"] == 10
    assert ISO_OFFSET.match(reading["timestamp"])

    observed = [
        "process_cpu_percent",
        "host_cpu_percent",
        "process_rss_bytes",
        "process_io_rate_bytes_per_second",
        "host_load_average_1m",
        "tool_shell_wall_latency_seconds",
    ]
    available_host = []
    for name in observed:
        sig = reading["signals"][name]
        if sig["available"]:
            available_host.append(name)
            assert sig["kind"] == "observed"
            assert sig["n_samples"] == 10
            assert sig["fs_hz"] == 10.0
    # RSS, load average, and wrapped-command latency should be readable on Linux CI.
    for required in ("process_rss_bytes", "host_load_average_1m", "tool_shell_wall_latency_seconds"):
        assert reading["signals"][required]["available"] is True, (
            f"{required} should be available on a Linux host with /proc; "
            f"got {reading['signals'][required]}"
        )

    # Event-derived signals were not supplied, so they stay unavailable.
    for name in (
        "inter_event_interval_seconds",
        "message_char_count_proxy",
        "token_size_proxy",
        "context_pressure_proxy",
    ):
        assert reading["signals"][name]["available"] is False
        assert "not inferred" in reading["signals"][name]["reason"].lower() or "no event" in reading["signals"][name]["reason"].lower()

    assert_unavailable_have_no_numbers(reading)
    path = write_reading(reading, log_dir=tmp_path)
    assert path.name.endswith(".jsonl")
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    loaded = json.loads(lines[0])
    validate_reading(loaded)
    assert available_host, "expected at least one observed host signal"


def test_unavailable_model_internals_never_carry_numbers():
    reading = collect_reading(seconds=0.8, fs_hz=10.0)
    validate_reading(reading)
    for key in MODEL_INTERNAL_KEYS:
        for section in (reading["signals"], reading["unavailable_model_internals"]):
            obj = section[key]
            assert obj == {
                "available": False,
                "reason": obj["reason"],
            }
            assert "activation" in obj["reason"].lower() or "no access" in obj["reason"].lower()
            assert not any(isinstance(v, (int, float)) and not isinstance(v, bool) for v in obj.values())
    # Schema must reject an unavailable field that sneaks in a number.
    import jsonschema
    from ghost_call_protocol.reading import load_schema

    tampered = json.loads(json.dumps(reading))
    tampered["signals"]["logits"] = {
        "available": False,
        "reason": "no",
        "dominant_frequency_hz": 4.2,
    }
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=tampered, schema=load_schema())


def test_event_proxies_are_labeled_and_resampled():
    start = datetime.now().astimezone()
    events = [
        CallerEvent(at=start, text="aaaa", chars=4),
        CallerEvent(at=start + timedelta(seconds=0.5), text="bbbbbbbb", chars=8),
        CallerEvent(at=start + timedelta(seconds=1.0), text="cc", chars=2),
        CallerEvent(at=start + timedelta(seconds=1.5), text="dddddd", chars=6),
        CallerEvent(at=start + timedelta(seconds=2.0), text="eeeee", chars=5),
        # Enough events over 2s at 10 Hz after resample to clear the FFT minimum.
        CallerEvent(at=start + timedelta(seconds=2.5), text="ffffff", chars=6),
        CallerEvent(at=start + timedelta(seconds=3.0), text="gggg", chars=4),
        CallerEvent(at=start + timedelta(seconds=3.5), text="hhhhhhhh", chars=8),
        CallerEvent(at=start + timedelta(seconds=4.0), text="ii", chars=2),
    ]
    from ghost_call_protocol.measure import sample_host
    from ghost_call_protocol.reading import build_reading

    host = sample_host(1.0, 10.0)
    reading = build_reading(host=host, events=events, source="events_and_host")
    validate_reading(reading)
    chars = reading["signals"]["message_char_count_proxy"]
    tokens = reading["signals"]["token_size_proxy"]
    pressure = reading["signals"]["context_pressure_proxy"]
    intervals = reading["signals"]["inter_event_interval_seconds"]
    assert chars["available"] is True
    assert chars["kind"] == "proxy"
    assert tokens["available"] is True
    assert tokens["kind"] == "proxy"
    assert "chars / 4" in tokens["metadata"]["token_proxy_method"]
    assert pressure["available"] is True
    assert pressure["kind"] == "estimate"
    assert "estimate" in pressure["description"].lower()
    assert intervals["available"] is True
    assert intervals["kind"] == "observed"
    # Context pressure is cumulative / window, so the final ratio is well below 1.
    assert pressure["metadata"]["pressure_ratio_end"] < 1.0
    assert_unavailable_have_no_numbers(reading)


def test_load_events_jsonl(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    path.write_text(
        "\n".join(
            [
                '{"timestamp": "2026-12-02T20:00:00-06:00", "text": "hello"}',
                '{"ts": 1764727201, "message": "world", "tokens": 2}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    events = load_events(path)
    assert len(events) == 2
    by_text = {e.text: e for e in events}
    assert by_text["hello"].char_count() == 5
    assert by_text["world"].token_proxy() == 2


def test_timed_shell_records_wall_clock():
    event = timed_shell(["true"])
    assert event.duration_seconds >= 0
    assert event.returncode == 0
    assert event.started_at.tzinfo is not None
