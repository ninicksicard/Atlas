#!/usr/bin/env python3
"""Entry point for Project Atlas.

Usage:
    python3 app.py                # use config.json next to this file
    python3 app.py --port 9000    # override the port
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from atlas.server import serve
from atlas.store import Atlas, AtlasError

HERE = Path(__file__).resolve().parent


def load_config(path: Path) -> dict:
    if not path.exists():
        raise SystemExit(f"missing config: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("roots"), list):
        raise SystemExit("config must contain a 'roots' list")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description="Project Atlas")
    parser.add_argument("--config", default=str(HERE / "config.json"))
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--scan-depth", type=int, default=None)
    args = parser.parse_args()

    config = load_config(Path(args.config))
    host = args.host or config.get("host", "127.0.0.1")
    port = args.port or int(config.get("port", 8765))
    depth = args.scan_depth or int(config.get("scan_depth", 4))

    try:
        atlas = Atlas(config["roots"], scan_depth=depth, mirrors=config.get("mirrors", []))
        # Touch the scan once so configuration errors surface before serving.
        projects = atlas.scan(force=True)
    except AtlasError as exc:
        print(f"atlas: {exc}", file=sys.stderr)
        return 2

    print(f"Loaded {len(projects)} project card(s)", flush=True)
    serve(atlas, host, port, HERE / "static", config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
