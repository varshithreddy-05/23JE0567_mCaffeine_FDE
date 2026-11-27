"""Operator commands.

    python -m app.cli init-db
    python -m app.cli seed-users [--reset-passwords]      (password from SEED_PASSWORD)
    python -m app.cli extract path/to/po.pdf [--no-ocr]   (see exactly what the reader sees)
"""
from __future__ import annotations

import argparse
import json
import sys

from .config import get_settings


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db")
    sp = sub.add_parser("seed-users")
    sp.add_argument("--reset-passwords", action="store_true")
    ep = sub.add_parser("extract")
    ep.add_argument("pdf")
    ep.add_argument("--no-ocr", action="store_true")
    args = p.parse_args(argv)
    s = get_settings()

    if args.cmd == "init-db":
        from .db import init_schema
        init_schema()
        print("schema ready")
    elif args.cmd == "seed-users":
        from .db import init_schema, session_factory
        from .seed import seed_users
        if not s.seed_password:
            print("Set SEED_PASSWORD first.", file=sys.stderr)
            return 2
        init_schema()
        with session_factory()() as db:
            print("\n".join(seed_users(db, s.seed_password, reset_passwords=args.reset_passwords)) or "no changes")
    elif args.cmd == "extract":
        from .extraction.pipeline import extract
        from .services import _draft_from_extraction, extraction_snapshot
        if args.no_ocr:
            s = s.model_copy(update={"ocr_enabled": False})
        with open(args.pdf, "rb") as f:
            r = extract(f.read(), s)
        print(json.dumps(extraction_snapshot(r, _draft_from_extraction(r)), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
