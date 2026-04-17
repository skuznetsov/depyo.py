#!/usr/bin/env python3
"""Run port decompiler across fixtures and apply JS check-parseable /
check-no-sentinels gates to the port's output. Lists real bugs independent
of snapshot parity.
"""
from __future__ import annotations

import argparse
import ast as py_ast
import re
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PKG_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(PKG_ROOT / "src"))

from depyo.pyc_reader import PycReader  # noqa: E402
from depyo.pyc_decompiler import PycDecompiler  # noqa: E402

SENTINELS = [
    ("###FIXME###", re.compile(r"###FIXME###")),
    ("##ERROR_DECORATOR##", re.compile(r"##ERROR_DECORATOR##")),
    ("##ERROR##", re.compile(r"##ERROR##")),
    ("##SPECIAL##", re.compile(r"##SPECIAL##")),
    ("#TODO pattern", re.compile(r"#TODO pattern\b")),
    ("#TODO <Class>", re.compile(r"#TODO [A-Z][A-Za-z_0-9]+")),
]


def decompile(pyc_path: Path) -> str:
    buf = pyc_path.read_bytes()
    reader = PycReader(buf)
    obj = reader.ReadObject()
    dec = PycDecompiler(obj)
    tree = dec.decompile()
    return str(tree.codeFragment())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="../../NodeJS/depyo/test")
    ap.add_argument("--pattern", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--no-parse", action="store_true", help="skip syntax parse (only sentinels)")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    if not root.exists():
        print(f"Root {root} missing", file=sys.stderr)
        sys.exit(1)

    sentinel_hits = []
    parse_errors = []
    decompile_errors = []
    total = 0

    for pyc in sorted(root.rglob("*.pyc")):
        if args.pattern and args.pattern not in str(pyc):
            continue
        if args.limit and total >= args.limit:
            break
        total += 1
        try:
            out = decompile(pyc)
        except Exception as e:
            decompile_errors.append((str(pyc), f"{type(e).__name__}: {e}"))
            continue

        for name, rx in SENTINELS:
            if rx.search(out):
                sentinel_hits.append((str(pyc), name))

        if not args.no_parse:
            # skip version-mismatched files — only parse 3.x syntax reliably
            # if the path suggests 3.6+ we attempt compile; else skip.
            version_ok = False
            for v in ("3.6", "3.7", "3.8", "3.9", "3.10", "3.11", "3.12", "3.13", "3.14", "3.15"):
                if f"bytecode_{v}" in str(pyc):
                    version_ok = True
                    break
            if version_ok:
                try:
                    py_ast.parse(out)
                except SyntaxError as e:
                    parse_errors.append((str(pyc), f"L{e.lineno}: {e.msg}"))

    print(f"Scanned: {total} fixtures")
    print(f"Sentinel hits: {len(sentinel_hits)}")
    print(f"Parse errors (3.x): {len(parse_errors)}")
    print(f"Decompile errors: {len(decompile_errors)}")

    if sentinel_hits:
        print("\nSENTINEL HITS:")
        for p, s in sentinel_hits[:50]:
            print(f"  [{s}] {p}")
        if len(sentinel_hits) > 50:
            print(f"  ... and {len(sentinel_hits) - 50} more")

    if parse_errors:
        print("\nPARSE ERRORS:")
        for p, s in parse_errors[:50]:
            print(f"  {p}: {s}")
        if len(parse_errors) > 50:
            print(f"  ... and {len(parse_errors) - 50} more")

    if decompile_errors:
        print("\nDECOMPILE ERRORS:")
        for p, s in decompile_errors[:50]:
            print(f"  {p}: {s}")
        if len(decompile_errors) > 50:
            print(f"  ... and {len(decompile_errors) - 50} more")


if __name__ == "__main__":
    main()
