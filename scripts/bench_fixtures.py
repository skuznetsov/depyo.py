#!/usr/bin/env python3
"""Port of bench-fixtures.js — measures decompile throughput on a root of .pyc."""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PKG_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(PKG_ROOT / "src"))

from depyo.pyc_reader import PycReader  # noqa: E402
from depyo.pyc_decompiler import PycDecompiler  # noqa: E402


def decompile_pyc(path: Path) -> str:
    buf = path.read_bytes()
    reader = PycReader(buf)
    obj = reader.ReadObject()
    dec = PycDecompiler(obj)
    tree = dec.decompile()
    return str(tree.codeFragment())


def run_bench(files, repeat: int) -> list[float]:
    timings = []
    for _ in range(repeat):
        start = time.perf_counter()
        for f in files:
            try:
                decompile_pyc(f)
            except Exception:
                pass
        timings.append((time.perf_counter() - start) * 1000.0)
    return timings


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="../../NodeJS/depyo/test/bytecode_3.11")
    ap.add_argument("--pattern", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--repeat", type=int, default=3)
    args = ap.parse_args()

    root = Path(args.root)
    if not root.exists():
        print(f"Root not found: {root}", file=sys.stderr)
        sys.exit(1)

    files = []
    for f in sorted(root.rglob("*.pyc")):
        fs = str(f)
        if args.pattern and args.pattern not in fs:
            continue
        files.append(f)
        if args.limit and len(files) >= args.limit:
            break

    if not files:
        print("No .pyc files matched selection.")
        return

    print(f"Benchmarking {len(files)} file(s) from {root}"
          f"{' pattern=' + args.pattern if args.pattern else ''}, repeat={args.repeat}")
    timings = run_bench(files, max(1, args.repeat))
    avg = sum(timings) / len(timings)
    mn = min(timings)
    mx = max(timings)
    per = avg / max(1, len(files))
    tput = len(files) / (avg / 1000.0) if avg > 0 else 0.0
    print(f"timings (ms): min={mn:.2f} avg={avg:.2f} max={mx:.2f}")
    print(f"per-file avg: {per:.2f} ms, throughput: {tput:.2f} pyc/s")


if __name__ == "__main__":
    main()
