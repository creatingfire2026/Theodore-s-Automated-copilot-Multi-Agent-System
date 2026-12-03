"""CLI: python -m ghost_call_protocol sample --seconds N | selftest."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from .measure import DEFAULT_FS_HZ, DEFAULT_WINDOW_TOKENS
from .reading import collect_reading, repo_root, validate_reading, write_reading


def _cmd_sample(args: argparse.Namespace) -> int:
    if args.no_command:
        wrap_arg: list[str] | None = []
    elif args.command:
        wrap_arg = list(args.command)
    else:
        wrap_arg = None  # default: wall-clock `true` each tick

    reading = collect_reading(
        args.seconds,
        args.fs,
        events_path=args.events,
        text=args.text,
        window_tokens=args.window_tokens,
        wrap_command=wrap_arg,
    )

    validate_reading(reading)
    log_dir = Path(args.log_dir) if args.log_dir else None
    path = write_reading(reading, log_dir=log_dir)
    if args.stdout:
        json.dump(reading, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        available = [
            name
            for name, sig in reading["signals"].items()
            if sig.get("available") is True
        ]
        print(f"wrote {path}")
        print(f"timestamp {reading['timestamp']}")
        print(f"available signals: {', '.join(available) if available else '(none)'}")
    return 0


def _cmd_selftest(args: argparse.Namespace) -> int:
    root = repo_root()
    test_file = root / "tests" / "test_ghost_call_protocol.py"
    cmd = [sys.executable, "-m", "pytest", "-q", str(test_file)]
    if args.verbose:
        cmd = [sys.executable, "-m", "pytest", "-v", str(test_file)]
    print("running:", " ".join(cmd), flush=True)
    return subprocess.call(cmd, cwd=str(root))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ghost_call_protocol",
        description=(
            "Sample observable host and caller-supplied signals, convert them "
            "to a frequency-domain reading, and log JSONL. Model internals are "
            "always marked unavailable."
        ),
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sample = sub.add_parser("sample", help="Take a timed host sample and write a reading.")
    sample.add_argument("--seconds", type=float, required=True, help="Sample duration in seconds.")
    sample.add_argument("--fs", type=float, default=DEFAULT_FS_HZ, help="Nominal sample rate in Hz (default 10).")
    sample.add_argument("--events", type=Path, default=None, help="Optional JSONL event log.")
    sample.add_argument("--text", type=str, default=None, help="Optional raw text used as a size-proxy event.")
    sample.add_argument("--window-tokens", type=float, default=DEFAULT_WINDOW_TOKENS, dest="window_tokens")
    sample.add_argument("--command", nargs="+", default=None, help="Command to wall-clock each tick (default: true).")
    sample.add_argument("--no-command", action="store_true", help="Do not wrap a command each tick.")
    sample.add_argument("--log-dir", type=Path, default=None, help="Override log directory.")
    sample.add_argument("--stdout", action="store_true", help="Print the reading as JSON.")
    sample.set_defaults(func=_cmd_sample)

    selftest = sub.add_parser("selftest", help="Run the pytest self-test for this module.")
    selftest.add_argument("-v", "--verbose", action="store_true")
    selftest.set_defaults(func=_cmd_selftest)

    args = parser.parse_args(argv)
    return int(args.func(args))
