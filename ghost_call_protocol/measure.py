
"""Observable host, wall-clock, and caller-supplied event measurements.

No function in this module reads model activations, attention, logits,
or inference-engine internals.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

CLK_TCK = os.sysconf("SC_CLK_TCK")
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")

DEFAULT_FS_HZ = 10.0
DEFAULT_WINDOW_TOKENS = 128_000
CHARS_PER_TOKEN_PROXY = 4.0


@dataclass
class TimedEvent:
    started_at: datetime
    duration_seconds: float
    label: str
    returncode: int | None = None
    error: str | None = None


@dataclass
class CallerEvent:
    at: datetime
    text: str = ""
    chars: int | None = None
    tokens: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def char_count(self) -> int:
        if self.chars is not None:
            return int(self.chars)
        return len(self.text)

    def token_proxy(self) -> float:
        if self.tokens is not None:
            return float(self.tokens)
        return self.char_count() / CHARS_PER_TOKEN_PROXY


def _utcnow() -> datetime:
    return datetime.now().astimezone()


def timed_call(fn: Callable[..., Any], *args: Any, label: str = "callable", **kwargs: Any) -> tuple[Any, TimedEvent]:
    """Wall-clock a callable with perf_counter. Returns (result, event)."""
    started_at = _utcnow()
    t0 = time.perf_counter()
    error = None
    result = None
    try:
        result = fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 — recorded, not swallowed silently
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        duration = time.perf_counter() - t0
        event = TimedEvent(
            started_at=started_at,
            duration_seconds=duration,
            label=label,
            error=error,
        )
    return result, event


def timed_shell(
    argv: Sequence[str],
    *,
    timeout: float | None = 5.0,
) -> TimedEvent:
    """Wall-clock a subprocess. This is the command-wrapper the sampler uses."""
    started_at = _utcnow()
    t0 = time.perf_counter()
    returncode = None
    error = None
    try:
        completed = subprocess.run(
            list(argv),
            check=False,
            timeout=timeout,
            capture_output=True,
        )
        returncode = int(completed.returncode)
        if completed.returncode != 0:
            err = completed.stderr.decode("utf-8", errors="replace").strip()
            error = err or f"exit {completed.returncode}"
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    duration = time.perf_counter() - t0
    return TimedEvent(
        started_at=started_at,
        duration_seconds=duration,
        label=" ".join(argv),
        returncode=returncode,
        error=error,
    )


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def read_process_rss_bytes() -> int | None:
    raw = _read_text("/proc/self/statm")
    if not raw:
        return None
    parts = raw.split()
    if len(parts) < 2:
        return None
    return int(parts[1]) * PAGE_SIZE


def read_process_io_bytes() -> int | None:
    raw = _read_text("/proc/self/io")
    if not raw:
        return None
    read_b = write_b = None
    for line in raw.splitlines():
        if line.startswith("read_bytes:"):
            read_b = int(line.split()[1])
        elif line.startswith("write_bytes:"):
            write_b = int(line.split()[1])
    if read_b is None or write_b is None:
        return None
    return read_b + write_b


def read_loadavg_1m() -> float | None:
    raw = _read_text("/proc/loadavg")
    if not raw:
        return None
    return float(raw.split()[0])


def read_proc_self_cpu_ticks() -> int | None:
    raw = _read_text("/proc/self/stat")
    if not raw:
        return None
    # comm can contain spaces and is wrapped in parentheses.
    rparen = raw.rfind(")")
    if rparen == -1:
        return None
    fields = raw[rparen + 2 :].split()
    # utime, stime are fields 14, 15, which are indices 11, 12 after comm.
    if len(fields) < 13:
        return None
    return int(fields[11]) + int(fields[12])


def read_host_cpu_ticks() -> tuple[int, int] | None:
    """Return (total, idle) ticks from the aggregate cpu line in /proc/stat."""
    raw = _read_text("/proc/stat")
    if not raw:
        return None
    for line in raw.splitlines():
        if line.startswith("cpu "):
            parts = [int(p) for p in line.split()[1:]]
            if len(parts) < 4:
                return None
            total = sum(parts)
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)  # idle + iowait
            return total, idle
    return None


@dataclass
class HostSample:
    timestamps: list[datetime]
    perf_times: list[float]
    process_cpu_percent: list[float | None]
    host_cpu_percent: list[float | None]
    process_rss_bytes: list[float | None]
    process_io_rate_bytes_per_second: list[float | None]
    host_load_average_1m: list[float | None]
    tool_shell_wall_latency_seconds: list[float | None]
    fs_hz: float
    duration_seconds: float
    measured_fs_hz: float | None
    notes: list[str]


def _pct(delta_used: float, delta_total: float) -> float | None:
    if delta_total <= 0:
        return None
    value = 100.0 * delta_used / delta_total
    # A short interval can slightly overshoot 100 on a busy core count.
    return float(max(0.0, value))


def sample_host(
    seconds: float,
    fs_hz: float = DEFAULT_FS_HZ,
    *,
    wrap_command: Sequence[str] | None = ("true",),
) -> HostSample:
    """Sample observable host and process counters at a nominal rate fs_hz.

    CPU percentages are computed from successive /proc readings.
    IO is stored as a byte rate (delta / dt), not a cumulative counter.
    When wrap_command is set, each tick wall-clocks that command.
    """
    if seconds <= 0 or fs_hz <= 0:
        raise ValueError("seconds and fs_hz must be positive")

    n = max(1, int(round(seconds * fs_hz)))
    interval = 1.0 / fs_hz
    warmup_intervals = 2

    def _snapshot():
        return (
            read_proc_self_cpu_ticks(),
            read_host_cpu_ticks(),
            read_process_io_bytes(),
            time.perf_counter(),
        )

    # Prime, then discard a short warmup so deferred import/thread-pool
    # CPU ticks are not attributed to the recorded window.
    prev_proc, prev_host, prev_io, prev_t = _snapshot()
    for _ in range(warmup_intervals):
        time.sleep(interval)
        prev_proc, prev_host, prev_io, prev_t = _snapshot()

    timestamps: list[datetime] = []
    perf_times: list[float] = []
    proc_cpu: list[float | None] = []
    host_cpu: list[float | None] = []
    rss: list[float | None] = []
    io_rate: list[float | None] = []
    load: list[float | None] = []
    latencies: list[float | None] = []

    # First recorded tick is one full interval after the last warmup snapshot
    # so every delta uses a comparable dt.
    t0 = prev_t + interval
    for i in range(n):
        target = t0 + i * interval
        now = time.perf_counter()
        delay = target - now
        if delay > 0:
            time.sleep(delay)

        t = time.perf_counter()
        dt = t - prev_t
        wall = _utcnow()

        cur_proc = read_proc_self_cpu_ticks()
        cur_host = read_host_cpu_ticks()
        cur_io = read_process_io_bytes()
        cur_rss = read_process_rss_bytes()
        cur_load = read_loadavg_1m()

        proc_pct = None
        if cur_proc is not None and prev_proc is not None and dt > 0:
            proc_pct = _pct((cur_proc - prev_proc) / CLK_TCK, dt)
        host_pct = None
        if cur_host is not None and prev_host is not None:
            d_total = cur_host[0] - prev_host[0]
            d_idle = cur_host[1] - prev_host[1]
            # Fraction of all CPU ticks that were not idle/iowait in this interval.
            if d_total > 0:
                host_pct = float(max(0.0, 100.0 * (1.0 - (d_idle / d_total))))

        rate = None
        if cur_io is not None and prev_io is not None and dt > 0:
            rate = max(0.0, (cur_io - prev_io) / dt)

        latency: float | None = None
        if wrap_command:
            timed = timed_shell(wrap_command)
            latency = timed.duration_seconds

        timestamps.append(wall)
        perf_times.append(t)
        proc_cpu.append(proc_pct)
        host_cpu.append(host_pct)
        rss.append(None if cur_rss is None else float(cur_rss))
        io_rate.append(rate)
        load.append(cur_load)
        latencies.append(latency)

        prev_proc, prev_host, prev_io, prev_t = cur_proc, cur_host, cur_io, t

    notes: list[str] = [
        f"Discarded {warmup_intervals} warmup interval(s) before recording "
        "so startup and import CPU is not attributed to the series."
    ]
    measured_fs = None
    if len(perf_times) >= 2:
        gaps = [perf_times[i] - perf_times[i - 1] for i in range(1, len(perf_times))]
        mean_gap = sum(gaps) / len(gaps)
        if mean_gap > 0:
            measured_fs = 1.0 / mean_gap
            drift = abs(measured_fs - fs_hz) / fs_hz
            if drift > 0.15:
                notes.append(
                    f"Measured sample rate {measured_fs:.4f} Hz drifted more than 15% "
                    f"from nominal fs_hz={fs_hz}."
                )

    if wrap_command is None:
        notes.append("No command was wrapped; tool_shell_wall_latency_seconds was not collected.")

    return HostSample(
        timestamps=timestamps,
        perf_times=perf_times,
        process_cpu_percent=proc_cpu,
        host_cpu_percent=host_cpu,
        process_rss_bytes=rss,
        process_io_rate_bytes_per_second=io_rate,
        host_load_average_1m=load,
        tool_shell_wall_latency_seconds=latencies,
        fs_hz=float(fs_hz),
        duration_seconds=float(seconds),
        measured_fs_hz=measured_fs,
        notes=notes,
    )


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # Assume seconds since epoch; local timezone for display consistency.
        return datetime.fromtimestamp(float(value)).astimezone()
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            return dt.astimezone()
        return dt
    return None


def load_events(source: Path | str | list[str] | None = None, text: str | None = None) -> list[CallerEvent]:
    """Parse caller-supplied events from a JSONL path, JSONL lines, or raw text.

    Token counts taken from the file, or estimated as chars/4, are proxies.
    They are not tokenizer or model-internal token counts.
    """
    events: list[CallerEvent] = []
    if source is not None and not isinstance(source, list):
        path = Path(source)
        lines = path.read_text(encoding="utf-8").splitlines()
        events.extend(_events_from_jsonl_lines(lines))
    elif isinstance(source, list):
        events.extend(_events_from_jsonl_lines(source))

    if text is not None:
        # A single blob of caller text, stamped now, clearly a proxy input.
        events.append(CallerEvent(at=_utcnow(), text=text, chars=len(text)))

    events.sort(key=lambda e: e.at)
    return events


def _events_from_jsonl_lines(lines: list[str]) -> list[CallerEvent]:
    import json

    events: list[CallerEvent] = []
    pending_no_ts: list[dict[str, Any]] = []
    for line in lines:
        raw_line = line.strip()
        if not raw_line or raw_line.startswith("#"):
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            # Plain-text line with no timestamp: keep in order, assign later.
            pending_no_ts.append({"text": raw_line})
            continue
        if not isinstance(obj, dict):
            continue
        ts = _parse_timestamp(obj.get("timestamp") or obj.get("ts") or obj.get("t") or obj.get("time"))
        body = obj.get("text") or obj.get("message") or obj.get("content") or ""
        chars = obj.get("chars") or obj.get("char_count")
        tokens = obj.get("tokens") or obj.get("token_count")
        rec = {
            "text": str(body),
            "chars": None if chars is None else int(chars),
            "tokens": None if tokens is None else float(tokens),
            "raw": obj,
        }
        if ts is None:
            pending_no_ts.append(rec)
        else:
            events.append(
                CallerEvent(
                    at=ts,
                    text=rec["text"],
                    chars=rec["chars"],
                    tokens=rec["tokens"],
                    raw=obj,
                )
            )

    # Lines without timestamps keep their relative order and are spaced 1s
    # apart starting at the first timestamped event, or at now.
    if pending_no_ts:
        base = events[0].at if events else _utcnow()
        for i, rec in enumerate(pending_no_ts):
            events.append(
                CallerEvent(
                    at=base + timedelta(seconds=i),
                    text=rec.get("text", ""),
                    chars=rec.get("chars"),
                    tokens=rec.get("tokens"),
                    raw=rec.get("raw", {"text": rec.get("text", "")}),
                )
            )
    return events


def event_series(
    events: list[CallerEvent],
    fs_hz: float,
    *,
    window_tokens: float = DEFAULT_WINDOW_TOKENS,
) -> dict[str, Any]:
    """Resample irregular caller events onto a uniform grid at fs_hz.

    Inter-event intervals use the time of the later event.
    Context pressure is cumulative estimated tokens / window_tokens.
    """
    result: dict[str, Any] = {
        "inter_event_interval_seconds": None,
        "message_char_count_proxy": None,
        "token_size_proxy": None,
        "context_pressure_proxy": None,
        "notes": [],
        "fs_hz": fs_hz,
        "metadata": {
            "event_count": len(events),
            "window_tokens": window_tokens,
            "token_proxy_method": f"caller tokens if provided, else chars / {CHARS_PER_TOKEN_PROXY:g}",
            "context_pressure_definition": (
                "estimate: running sum of token_size_proxy / window_tokens"
            ),
        },
    }
    if len(events) == 0:
        result["notes"].append("No caller events or text were supplied.")
        return result

    times = [e.at.timestamp() for e in events]
    chars = [float(e.char_count()) for e in events]
    tokens = [float(e.token_proxy()) for e in events]
    cumulative = []
    running = 0.0
    for tok in tokens:
        running += tok
        cumulative.append(running)
    pressure = [c / window_tokens for c in cumulative]

    intervals_t = []
    intervals_v = []
    for i in range(1, len(events)):
        intervals_t.append(times[i])
        intervals_v.append(times[i] - times[i - 1])

    t0, t1 = times[0], times[-1]
    if t1 <= t0:
        # All events share one timestamp: hold values, still build a short grid.
        t1 = t0 + max(1.0 / fs_hz, 1.0)
        result["notes"].append(
            "All supplied events share one timestamp; intervals cannot be computed "
            "and the resample grid is extended by one nominal period."
        )

    duration = t1 - t0
    n = max(int(round(duration * fs_hz)) + 1, 2)
    import numpy as np

    grid = np.linspace(t0, t1, n)

    def _interp(tx: list[float], vx: list[float]) -> list[float] | None:
        if len(tx) < 1:
            return None
        if len(tx) == 1:
            return [float(vx[0])] * int(grid.size)
        return [float(v) for v in np.interp(grid, tx, vx)]

    result["message_char_count_proxy"] = _interp(times, chars)
    result["token_size_proxy"] = _interp(times, tokens)
    result["context_pressure_proxy"] = _interp(times, pressure)
    result["inter_event_interval_seconds"] = _interp(intervals_t, intervals_v) if intervals_v else None
    if not intervals_v:
        result["notes"].append(
            "Fewer than two timestamped events, so inter-event intervals were not computed."
        )
    result["metadata"]["resampled_n"] = int(grid.size)
    result["metadata"]["grid_start_unix"] = t0
    result["metadata"]["grid_end_unix"] = t1
    result["metadata"]["cumulative_tokens_end"] = cumulative[-1]
    result["metadata"]["pressure_ratio_end"] = pressure[-1]
    result["fs_hz"] = float((n - 1) / duration) if duration > 0 else fs_hz
    return result
