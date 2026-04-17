#!/usr/bin/env python3
"""Port of scripts/run-fixtures.js — walks .pyc fixtures, decompiles, compares.

Usage:
  python scripts/run_fixtures.py --root ../../NodeJS/depyo/test
  python scripts/run_fixtures.py --pattern 3.8 --show-diff
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
import traceback
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PKG_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(PKG_ROOT / "src"))

from depyo.pyc_reader import PycReader  # noqa: E402
from depyo.pyc_decompiler import PycDecompiler  # noqa: E402


def walk_pyc(root: Path):
    for p in root.rglob("*.pyc"):
        yield p


def walk_py(root: Path):
    for p in root.rglob("*.py"):
        yield p


def find_expected(pyc_path: Path):
    base = pyc_path.stem
    dec_root = pyc_path.parent / "decompiled"
    direct = dec_root / f"{base}.py"
    if direct.exists():
        return direct
    if not dec_root.exists():
        return None
    for cand in walk_py(dec_root):
        if cand.stem == base:
            return cand
    return None


def normalize(src: str, strict: bool = False) -> str:
    src = src.replace("\r\n", "\n")
    src = re.sub(r"[ \t]+$", "", src, flags=re.M)
    src = re.sub(r"\n{3,}", "\n\n", src)
    src = src.strip()
    if not strict:
        src = re.sub(r"#[^\n]*$", "", src, flags=re.M)
        src = re.sub(r"[ \t]+$", "", src, flags=re.M)
        src = src.strip()
    return src


def decompile(pyc_path: Path) -> str:
    buf = pyc_path.read_bytes()
    reader = PycReader(buf)
    obj = reader.ReadObject()
    dec = PycDecompiler(obj)
    ast = dec.decompile()
    frag = ast.codeFragment()
    return str(frag)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="../../NodeJS/depyo/test")
    ap.add_argument("--pattern", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--fail-fast", action="store_true")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--show-diff", action="store_true")
    ap.add_argument("--category", action="store_true", help="group failures by category")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    if not root.exists():
        print(f"Root {root} missing", file=sys.stderr)
        sys.exit(1)

    stats = {"total": 0, "decompiled": 0, "passed": 0, "failed": 0, "missing": 0, "errored": 0}
    failures = []
    errors = []
    start = time.time()

    for pyc in walk_pyc(root):
        if args.pattern and args.pattern not in str(pyc):
            continue
        if args.limit and stats["total"] >= args.limit:
            break
        stats["total"] += 1
        try:
            actual = decompile(pyc)
            stats["decompiled"] += 1
        except Exception as e:
            stats["errored"] += 1
            msg = f"{type(e).__name__}: {e}"
            errors.append((str(pyc), msg))
            if args.fail_fast:
                break
            continue

        expected_path = find_expected(pyc)
        if not expected_path:
            stats["missing"] += 1
            continue
        expected = expected_path.read_text()
        ne = normalize(expected, args.strict)
        na = normalize(actual, args.strict)
        if ne == na:
            stats["passed"] += 1
        else:
            stats["failed"] += 1
            reason = f"differs from {expected_path}"
            if args.show_diff:
                el = ne.split("\n")
                al = na.split("\n")
                diff = []
                for i in range(max(len(el), len(al))):
                    e = el[i] if i < len(el) else None
                    a = al[i] if i < len(al) else None
                    if e != a:
                        diff.append(f"  L{i+1}:")
                        if e is not None:
                            diff.append(f"    - {e}")
                        if a is not None:
                            diff.append(f"    + {a}")
                    if len(diff) > 30:
                        diff.append("  ...truncated")
                        break
                reason += "\n" + "\n".join(diff)
            failures.append((str(pyc), reason))
            if args.fail_fast:
                break

    dur = time.time() - start
    print(f"Fixtures: {stats['total']}  decompiled: {stats['decompiled']}")
    print(f"Passed: {stats['passed']}  Failed: {stats['failed']}  Missing: {stats['missing']}  Errors: {stats['errored']}")
    print(f"Elapsed: {dur:.2f}s")

    if errors:
        print("\nERRORS:")
        for f, r in errors:
            print(f"  {f}: {r}")
    if failures and args.show_diff:
        print("\nFAILURES:")
        for f, r in failures:
            print(f"  {f}\n{r}")
    elif failures:
        print("\nFAILURES:")
        for f, _ in failures:
            print(f"  {f}")

    if failures or errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
