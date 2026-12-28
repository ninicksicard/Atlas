#!/usr/bin/env python3
"""Build a static, read-only Project Atlas demo for GitHub Pages.

The generated site copies the production UI and replaces the JSON API with a
sanitized snapshot captured from a running Atlas server. Only the sample
projects are included by default; personal home and removable-drive paths,
account credentials and Syncthing peer data are removed. The output directory
is a plain static site and can be published as-is.

Usage:
    python3 scripts/build_static_demo.py
    python3 scripts/build_static_demo.py --source http://127.0.0.1:8765 \\
        --out site --projects project-atlas,cat-toy
    python3 -m http.server 8770 --directory site
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any  # JSON payloads are arbitrary mappings, lists and scalars.

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
STATIC = ROOT / "static"
SHIM = HERE / "static-demo"
DEFAULT_SOURCE = "http://127.0.0.1:8765"
DEFAULT_OUT = ROOT / "site"
DEFAULT_PROJECTS = "project-atlas,cat-toy"

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif", ".bmp", ".svg"}
IMAGE_RE = re.compile(
    r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)"
)

OFFLINE_AUTH: dict[str, Any] = {
    "connected": False,
    "login": "",
    "name": "",
    "avatar_url": "",
    "scopes": [],
    "connected_at": None,
    "verified_at": None,
    "auth_file": "",
    "token_hint": "",
}

UUID = r"[0-9a-fA-F-]{36}"
PATH_REPLACEMENTS = (
    (rf"/home/[^/\s\"']+/Projects", "/projects"),
    (rf"/home/[^/\s\"']+/Documents/phone_documents/Projects", "/phone/Projects"),
    (rf"/run/media/[^/\s\"']+/{UUID}/MyDrive/Projects", "/mnt/mydrive/Projects"),
    (rf"/run/media/[^/\s\"']+/{UUID}/ActiveProjects", "/mnt/mydrive/ActiveProjects"),
    (rf"/run/media/[^/\s\"']+/backup/Projects mirror", "/mnt/backup/Projects mirror"),
    (rf"/home/[^/\s\"']+", "~"),
    (rf"/run/media/[^/\s\"']+/{UUID}", "/mnt/drive"),
    (rf"/run/media/[^/\s\"']+", "/media"),
)


def _fetch(source: str, path: str) -> bytes:
    """Fetch one URL from the running Atlas server."""
    url = source.rstrip("/") + path
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read()


def _fetch_json(source: str, path: str) -> Any:
    """Fetch and decode one JSON endpoint from the running Atlas server."""
    return json.loads(_fetch(source, path))


def _sanitize_text(text: str) -> str:
    """Replace personal machine paths with stable demo paths."""
    for pattern, replacement in PATH_REPLACEMENTS:
        text = re.sub(pattern, replacement, text)
    return text


def _sanitize(value: Any) -> Any:
    """Recursively sanitize the strings in a decoded JSON value."""
    if isinstance(value, dict):
        return {key: _sanitize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        return _sanitize_text(value)
    return value


def _assert_clean(value: Any, label: str) -> None:
    """Fail the build if a personal path survived sanitization."""
    text = json.dumps(value, ensure_ascii=False)
    for needle in ("/home/", "/run/media/"):
        if needle in text:
            raise SystemExit(f"{label}: sanitizer left {needle!r} in the demo data")


def _stats(projects: list[dict[str, Any]], roots: list[dict[str, Any]]) -> dict[str, int]:
    """Recompute the header counters for the selected projects."""
    families = {project["family"] for project in projects if project.get("family")}
    return {
        "projects": len(projects),
        "families": len(families),
        "copies": sum(len(project.get("copies") or []) for project in projects),
        "missing_copies": sum(
            1
            for project in projects
            for copy in project.get("copies") or []
            if not copy.get("exists")
        ),
        "review": sum(1 for project in projects if project.get("needs_review")),
        "roots": len(roots),
        "roots_available": sum(1 for root in roots if root.get("available")),
    }


def _safe_image_path(raw: str) -> str | None:
    """Return a normalized relative image path, or None when it is unsafe."""
    path = raw.strip().replace("\\", "/")
    if not path or path.startswith("/") or "://" in path:
        return None
    path = path.split("#", 1)[0].split("?", 1)[0]
    try:
        path = urllib.parse.unquote(path)
    except ValueError:
        return None
    clean = posixpath.normpath(path)
    if clean in (".", "..") or clean.startswith("../"):
        return None
    if Path(clean).suffix.lower() not in IMAGE_SUFFIXES:
        return None
    return clean


def _copy_project_images(
    source: str,
    project_id: str,
    markdown: str,
    assets_dir: Path,
    warnings: list[str],
) -> None:
    """Copy the images a README references into the static asset tree."""
    seen: set[str] = set()
    for raw in IMAGE_RE.findall(markdown):
        path = _safe_image_path(raw)
        if not path or path in seen:
            continue
        seen.add(path)
        query = urllib.parse.urlencode({"path": path})
        try:
            payload = _fetch(
                source,
                f"/api/project/{urllib.parse.quote(project_id, safe='')}/asset?{query}",
            )
        except urllib.error.HTTPError as exc:
            warnings.append(f"{project_id}: {path} skipped ({exc.code})")
            continue
        target = assets_dir / project_id / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)


def _prepare_output(out: Path) -> None:
    """Clear and recreate the demo output directory."""
    resolved = out.resolve()
    if resolved in (Path("/"), Path.home(), ROOT):
        raise SystemExit(f"refusing to use {resolved} as the demo output directory")
    if resolved.exists():
        if not resolved.is_dir():
            raise SystemExit(f"{resolved} exists and is not a directory")
        shutil.rmtree(resolved)
    resolved.mkdir(parents=True)


def _write_ui(out: Path) -> None:
    """Copy the production UI with relative asset URLs and the demo shim."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    replacements = {
        'href="/favicon.svg"': 'href="favicon.svg"',
        'href="/static/style.css"': 'href="style.css"',
        '<script src="/static/app.js"></script>':
            '<script src="demo.js"></script>\n  <script src="app.js"></script>',
    }
    for old, new in replacements.items():
        if old not in html:
            raise SystemExit(f"static/index.html changed: cannot find {old!r}")
        html = html.replace(old, new)
    html = html.replace(
        "</head>",
        '  <link rel="stylesheet" href="demo.css">\n</head>',
        1,
    )
    (out / "index.html").write_text(html, encoding="utf-8")

    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    old_asset = (
        r'''    return `/api/project/${encodeURIComponent(project.id)}/asset?path=${encodeURIComponent(path)}`;'''
    )
    new_asset = (
        r'''    const clean = String(path).replace(/^\/+/, "");
    return `./assets/${encodeURIComponent(project.id)}/${clean.split("/").map(encodeURIComponent).join("/")}`;'''
    )
    if old_asset not in app_js:
        raise SystemExit("static/app.js changed: cannot find the asset URL builder")
    app_js = app_js.replace(old_asset, new_asset, 1)
    (out / "app.js").write_text(
        app_js,
        encoding="utf-8",
    )

    shutil.copyfile(STATIC / "style.css", out / "style.css")
    shutil.copyfile(STATIC / "favicon.svg", out / "favicon.svg")
    shutil.copyfile(SHIM / "demo.js", out / "demo.js")
    shutil.copyfile(SHIM / "demo.css", out / "demo.css")
    (out / ".nojekyll").write_text("", encoding="utf-8")


def build(source: str, out: Path, project_ids: list[str]) -> None:
    """Build the static demo tree from a running Atlas server.

    Args:
        source: Base URL of the running Atlas server.
        out: Directory to create and fill with the static site.
        project_ids: Project ids to include in the snapshot.

    Raises:
        SystemExit: If the server is unreachable, a requested project is missing,
            or the sanitizer cannot guarantee personal paths are gone.
    """
    try:
        state = _fetch_json(source, "/api/state")
    except (urllib.error.URLError, TimeoutError) as exc:
        raise SystemExit(f"cannot reach Atlas at {source}: {exc}") from exc

    available = {project["id"] for project in state.get("projects", [])}
    missing = [project_id for project_id in project_ids if project_id not in available]
    if missing:
        raise SystemExit(f"project ids not found on the server: {', '.join(missing)}")

    state["projects"] = [
        project for project in state["projects"] if project["id"] in project_ids
    ]
    config = state.get("config") or {}
    state["config"] = {
        "scan_depth": config.get("scan_depth"),
        "workspace_root": "/projects",
        "home": "~",
    }
    state["github"] = dict(OFFLINE_AUTH)
    state["codeberg"] = dict(OFFLINE_AUTH)
    state["sync"] = {
        "available": False,
        "reason": "Syncthing is not available in this read-only demo.",
        "devices": [],
        "shares": {},
        "pairing": [],
    }
    state["server"] = {
        "boot_id": "demo",
        "pid": 0,
        "started_at": None,
        "relaunch": {
            "mode": "blocked",
            "reason": "This is a static demo; there is no server to relaunch.",
        },
    }

    _prepare_output(out)
    _write_ui(out)

    state = _sanitize(state)
    state["stats"] = _stats(state["projects"], state.get("roots") or [])
    _assert_clean(state, "state")

    data_dir = out / "data"
    presentations_dir = data_dir / "presentations"
    assets_dir = out / "assets"
    presentations_dir.mkdir(parents=True, exist_ok=True)
    assets_dir.mkdir(parents=True, exist_ok=True)

    (data_dir / "state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (data_dir / "health.json").write_text(
        json.dumps(
            {
                "ok": True,
                "date": state.get("generated_at"),
                "boot_id": "demo",
                "pid": 0,
                "started_at": None,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (data_dir / "sync.json").write_text(
        json.dumps(state["sync"], indent=2),
        encoding="utf-8",
    )

    warnings: list[str] = []
    for project in state["projects"]:
        project_id = project["id"]
        try:
            presentation = _fetch_json(
                source,
                f"/api/project/{urllib.parse.quote(project_id, safe='')}/presentation",
            )
        except (urllib.error.URLError, TimeoutError) as exc:
            warnings.append(f"{project_id}: presentation skipped ({exc})")
            presentation = {
                "available": False,
                "markdown": "",
                "path": "",
                "name": "",
                "size": 0,
                "updated": "",
                "truncated": False,
            }
        presentation = _sanitize(presentation)
        _assert_clean(presentation, f"presentation {project_id}")
        _copy_project_images(
            source,
            project_id,
            presentation.get("markdown") or "",
            assets_dir,
            warnings,
        )
        (presentations_dir / f"{project_id}.json").write_text(
            json.dumps(presentation, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    for warning in warnings:
        print(f"warning: {warning}")
    print(
        f"Wrote {out} with {len(state['projects'])} project(s): "
        f"{', '.join(project['id'] for project in state['projects'])}"
    )


def main() -> int:
    """Parse command-line options and build the demo."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default=DEFAULT_SOURCE, help="running Atlas server URL")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output directory")
    parser.add_argument(
        "--projects",
        default=DEFAULT_PROJECTS,
        help="comma-separated project ids to include",
    )
    args = parser.parse_args()
    project_ids = [item.strip() for item in args.projects.split(",") if item.strip()]
    if not project_ids:
        parser.error("--projects must name at least one project id")
    build(args.source, args.out, project_ids)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
