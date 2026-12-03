# ghost_call_protocol

Spectral telemetry of signals this process can actually observe. It does not
read the assistant's model internals, and it will not invent them.

## What is measured

| Signal | How |
|---|---|
| `process_cpu_percent` | `/proc/self/stat` utime+stime deltas, as % of wall time |
| `host_cpu_percent` | `/proc/stat` aggregate CPU: `100 * (1 - idle_ticks / total_ticks)` |
| `process_rss_bytes` | `/proc/self/statm` RSS pages × page size |
| `process_io_rate_bytes_per_second` | `/proc/self/io` `read_bytes + write_bytes` as a rate, not a cumulative count |
| `host_load_average_1m` | first field of `/proc/loadavg` |
| `tool_shell_wall_latency_seconds` | `time.perf_counter` around a command the module wraps (default: `true`) |
| `inter_event_interval_seconds` | gaps between caller-supplied event timestamps, resampled to a uniform grid |
| `message_char_count_proxy` | character counts from caller text or a JSONL event log (a size proxy) |
| `token_size_proxy` | caller-supplied token count, or `chars / 4` if omitted (still a proxy) |
| `context_pressure_proxy` | **estimate**: running sum of `token_size_proxy` ÷ configurable window (default 128000) |

Each available series is linearly detrended, Hann-windowed, and run through
`numpy.fft.rfft`. The reading reports the dominant frequency in Hz, the period
in seconds, the spectral centroid, and band power (sum of squared rFFT
magnitudes; not a calibrated PSD).

`temporal_wavelength_seconds` is defined as the period (`1 / f`). It is a
duration, not a spatial wavelength, and is never reported in metres.

Every reading carries an ISO-8601 timestamp with a timezone offset. The sampler discards two warmup intervals before recording so startup and import CPU is not attributed to the series.

## What is not measured, and why

These fields are present on every reading as `{"available": false, "reason": "..."}`
and never carry numbers:

- `token_activation_density`
- `attention_weight_entropy`
- `logits`
- `model_inference_latency_internals`

The running assistant has no access to those values. This module will not
estimate, simulate, randomize, or proxy-label them, and it does not map any
signal to human emotions or feelings.

Event-derived signals are also marked unavailable when no event log or text is
supplied. They are not inferred from host activity.

## How to run

From the repository root (Python 3.12+, `numpy` and `jsonschema` installed):

```bash
# Take a 2-second host sample at 10 Hz and append a reading.
python -m ghost_call_protocol sample --seconds 2

# Optional caller text or JSONL events, custom rate, print the reading:
python -m ghost_call_protocol sample --seconds 2 --fs 20 --text "hello" --stdout
python -m ghost_call_protocol sample --seconds 2 --events path/to/events.jsonl

# Pytest self-test (FFT fixture, short host sample, schema, unavailable checks).
python -m ghost_call_protocol selftest
```

JSONL events accept `timestamp`/`ts` (ISO-8601 or Unix seconds) and
`text`/`message`, with optional `chars` and `tokens`.

## Logs and schema

- Readings: `ghost-call-protocol/logs/YYYY-MM-DD.jsonl` (gitignored)
- Committed example: `ghost-call-protocol/logs/sample.jsonl`
- Schema: `ghost-call-protocol/schema.json`

Real logs are not committed. `logs/sample.jsonl` is a single captured reading
kept as a format example.
