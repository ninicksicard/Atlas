"""HTTP layer for Project Atlas: a small JSON API plus static files."""

from __future__ import annotations

import datetime as dt
import json
import mimetypes
import os
import posixpath
import shutil
import subprocess
import sys
import threading
import urllib.parse
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import export
from .codeberg import connect as connect_codeberg, resolve_codeberg_auth_path
from .github import (
    API_BASE,
    Auth,
    GitHubApi,
    GitHubError,
    build_plan,
    connect,
    forge_api,
    repo_status,
    resolve_auth_path,
)
from .launch import LaunchError, execute as execute_launch
from .relaunch import RelaunchPlan, plan_relaunch, spawn
from .store import Atlas, AtlasError, today
from .sync import Syncthing

SERVER_BOOT = uuid.uuid4().hex[:12]
SERVER_STARTED = dt.datetime.now().replace(microsecond=0).isoformat()

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}

ASSET_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
}
MAX_ASSET_BYTES = 15_000_000


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


class AtlasHandler(BaseHTTPRequestHandler):
    server_version = "ProjectAtlas/0.1"
    protocol_version = "HTTP/1.1"

    atlas: Atlas
    static_dir: Path
    config: dict[str, Any]
    auth: Auth
    codeberg_auth: Auth
    syncthing: Syncthing
    relaunch_plan: RelaunchPlan | None
    relaunch_lock: threading.Lock
    httpd: ThreadingHTTPServer

    # -- helpers ---------------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet, one line
        print(f"[atlas] {self.address_string()} {fmt % args}", flush=True)

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: Any) -> None:
        self._send(status, _json_bytes(payload), "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message})

    def _discard_body(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return
        if length:
            self.rfile.read(length)

    def _body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise AtlasError("invalid Content-Length")
        if length > 2_000_000:
            raise AtlasError("request body is too large", 413)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AtlasError(f"invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise AtlasError("JSON body must be an object")
        return data

    def _static(self, url_path: str) -> None:
        relative = url_path[len("/static/"):] if url_path.startswith("/static/") else "index.html"
        relative = posixpath.normpath(urllib.parse.unquote(relative)).lstrip("/")
        candidate = (self.static_dir / relative).resolve()
        try:
            candidate.relative_to(self.static_dir.resolve())
        except ValueError:
            self._error(HTTPStatus.FORBIDDEN, "forbidden")
            return
        if not candidate.is_file():
            self._error(HTTPStatus.NOT_FOUND, "not found")
            return
        content_type = MIME.get(
            candidate.suffix.lower(),
            mimetypes.guess_type(candidate.name)[0] or "application/octet-stream",
        )
        self._send(HTTPStatus.OK, candidate.read_bytes(), content_type)

    def _reveal(self, raw_path: str) -> Path:
        try:
            target = Path(raw_path).expanduser().resolve(strict=True)
        except OSError as exc:
            raise AtlasError(f"path does not exist: {raw_path}", 404) from exc
        folder = target if target.is_dir() else target.parent
        if not (os.environ.get("DBUS_SESSION_BUS_ADDRESS") or os.environ.get("DISPLAY")):
            raise AtlasError("no desktop session is available to open a file manager", 409)

        # D-Bus activation reaches the desktop even when this server runs in a
        # sandbox without the X11 socket. The URI must be passed without shell
        # quotes; dbus-send receives argv verbatim.
        if shutil.which("dbus-send"):
            result = subprocess.run(
                [
                    "dbus-send", "--session",
                    "--dest=org.freedesktop.FileManager1",
                    "--type=method_call",
                    "--print-reply",
                    "/org/freedesktop/FileManager1",
                    "org.freedesktop.FileManager1.ShowFolders",
                    f"array:string:{folder.as_uri()}",
                    "string:",
                ],
                capture_output=True,
                timeout=5,
                check=False,
            )
            if result.returncode == 0:
                return folder

        if shutil.which("gdbus"):
            result = subprocess.run(
                [
                    "gdbus", "call", "--session",
                    "--dest", "org.freedesktop.FileManager1",
                    "--object-path", "/org/freedesktop/FileManager1",
                    "--method", "org.freedesktop.FileManager1.ShowFolders",
                    f"['{folder.as_uri()}']", "",
                ],
                capture_output=True,
                timeout=5,
                check=False,
            )
            if result.returncode == 0:
                return folder

        # Direct xdg-open only makes sense when the X11/Wayland socket is
        # actually reachable; otherwise it exits 0 without opening anything.
        has_display = bool(os.environ.get("WAYLAND_DISPLAY")) or (
            bool(os.environ.get("DISPLAY")) and Path("/tmp/.X11-unix").is_dir()
        )
        if has_display and shutil.which("xdg-open"):
            try:
                subprocess.Popen(
                    ["xdg-open", str(folder)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return folder
            except OSError:
                pass
        raise AtlasError(
            "the desktop file manager did not accept the request; check the D-Bus session",
            500,
        )

    def _launch(self, project_id: str, index: int) -> dict[str, Any]:
        """Run one pre-recorded launch button on this host."""
        project = self.atlas.get(project_id)
        log_dir = Path(self.atlas.workspace_root) / ".atlas-work" / "launch"
        try:
            return execute_launch(project, index, log_dir)
        except LaunchError as exc:
            raise AtlasError(str(exc), 409) from exc

    def _archive(self, project_id: str, parsed: urllib.parse.ParseResult) -> None:
        """Stream one project folder as tar.gz, for a device without Syncthing."""
        project = self.atlas.get(project_id)
        settings = self.config.get("archive") or {}
        max_bytes = int(float(settings.get("max_gb") or export.DEFAULT_MAX_GB) * 1024**3)
        query = urllib.parse.parse_qs(parsed.query)
        force = (query.get("force") or ["0"])[0] in {"1", "true", "yes"}

        try:
            info = export.inspect(project, max_bytes)
        except export.ArchiveError as exc:
            raise AtlasError(str(exc), 409) from exc
        if info["oversize"] and not force:
            raise AtlasError(
                f"{project['name']} is {info['bytes'] / 1024**3:.1f} GB, over the "
                f"{max_bytes / 1024**3:.0f} GB download limit — use Copy to this device, "
                "or add ?force=1 to stream it anyway",
                413,
            )

        filename = f"{project['id']}.tar.gz"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/gzip")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Atlas-Files", str(info["files"]))
        self.send_header("X-Atlas-Bytes", str(info["bytes"]))
        if self.command == "HEAD":
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        writer = export.ChunkedWriter(self.wfile)
        try:
            export.stream(info["folder"], project["id"], writer)
            writer.finish()
        except (BrokenPipeError, ConnectionResetError):
            self.log_message("download of %s stopped by the client", project["id"])
            self.close_connection = True
            return
        except Exception as exc:  # noqa: BLE001 - headers are already out
            self.log_message("download of %s failed mid-stream: %r", project["id"], exc)
            self.close_connection = True
            return
        self.log_message(
            "sent %s: %d files, %.1f MB",
            project["id"],
            info["files"],
            info["bytes"] / 1e6,
        )

    def _presentation_asset(self, project_id: str, raw: str) -> None:
        """Serve an image referenced by the project's README.

        Only image extensions are served, and the resolved file must stay
        inside the project folder even when the README path contains symlinks.
        """
        if not raw:
            raise AtlasError("path is required")
        project = self.atlas.get(project_id)
        folder = Path(project["card_path"]).parent.resolve()
        try:
            candidate = (folder / raw).resolve(strict=True)
        except OSError as exc:
            raise AtlasError(f"image not found: {raw}", 404) from exc
        try:
            candidate.relative_to(folder)
        except ValueError as exc:
            raise AtlasError("image is outside the project folder", 403) from exc
        if not candidate.is_file():
            raise AtlasError(f"image not found: {raw}", 404)
        content_type = ASSET_MIME.get(candidate.suffix.lower())
        if not content_type:
            raise AtlasError("only image assets can be shown", 415)
        if candidate.stat().st_size > MAX_ASSET_BYTES:
            raise AtlasError("image is too large to show", 413)
        headers = None
        if content_type == "image/svg+xml":
            # An SVG opened directly would be same-origin; forbid its scripts
            # and external loads while still allowing it inside README pages.
            headers = {
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
            }
        self._send(HTTPStatus.OK, candidate.read_bytes(), content_type, headers)

    def _state(self) -> dict[str, Any]:
        projects = self.atlas.scan()
        return {
            "generated_at": today(),
            "config": {
                "scan_depth": self.atlas.scan_depth,
                "workspace_root": self.atlas.workspace_root,
                "home": str(Path.home()),
            },
            "roots": self.atlas.roots,
            "projects": projects,
            "stats": self.atlas.stats(projects),
            "roles": ["source", "mirror", "backup", "variant", "stale"],
            "github": self.auth.status(),
            "codeberg": self.codeberg_auth.status(),
            "sync": self._sync_state(projects),
            "server": self._server_info(),
        }

    def _sync_state(self, projects: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """What Syncthing knows, plus which device is asking for a copy.

        A browser on another device identifies itself by its address, which is
        the same address the daemon reports for that peer. The whole snapshot is
        closed: a daemon that is down gives ``available: false`` and a reason,
        never an exception the UI has to catch.
        """
        if projects is None:
            projects = self.atlas.scan()
        return self.syncthing.snapshot(self.client_address[0], projects)

    def _server_info(self) -> dict[str, Any]:
        plan = self.relaunch_plan
        return {
            "boot_id": SERVER_BOOT,
            "pid": os.getpid(),
            "started_at": SERVER_STARTED,
            "relaunch": plan.describe() if plan else None,
        }

    def _github_settings(self) -> dict[str, Any]:
        return self.config.get("github") or {}

    def _api(self) -> GitHubApi:
        token = self.auth.token()
        if not token:
            raise GitHubError("GitHub is not connected", 409)
        return GitHubApi(token, str(self._github_settings().get("api_base") or API_BASE))

    def _codeberg_api(self) -> Any:
        token = self.codeberg_auth.token()
        if not token:
            raise GitHubError("Codeberg is not connected", 409)
        return forge_api("codeberg", token, self.config)

    # -- verbs -----------------------------------------------------------

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/health":
                self._json(HTTPStatus.OK, {
                    "ok": True,
                    "date": today(),
                    "boot_id": SERVER_BOOT,
                    "pid": os.getpid(),
                    "started_at": SERVER_STARTED,
                })
                return
            if path == "/api/state":
                self._json(HTTPStatus.OK, self._state())
                return
            if path == "/api/discover":
                query = urllib.parse.parse_qs(parsed.query)
                root = (query.get("root") or [None])[0]
                try:
                    depth = int((query.get("depth") or ["2"])[0])
                except ValueError:
                    depth = 2
                self._json(HTTPStatus.OK, {"items": self.atlas.discover(root, max(1, min(depth, 4)))})
                return
            if path == "/api/browse":
                query = urllib.parse.parse_qs(parsed.query)
                target = (query.get("path") or [None])[0]
                hidden = (query.get("hidden") or ["0"])[0] in {"1", "true", "yes"}
                self._json(HTTPStatus.OK, self.atlas.browse(target, hidden))
                return
            if path.startswith("/api/project/") and path.endswith("/archive"):
                project_id = urllib.parse.unquote(
                    path[len("/api/project/"): -len("/archive")]
                )
                self._archive(project_id, parsed)
                return
            if path.startswith("/api/project/") and path.endswith("/git"):
                project_id = urllib.parse.unquote(
                    path[len("/api/project/"): -len("/git")]
                )
                project = self.atlas.get(project_id)
                self._json(
                    HTTPStatus.OK,
                    repo_status(Path(project["card_path"]).parent),
                )
                return
            if path.startswith("/api/project/") and path.endswith("/presentation"):
                project_id = urllib.parse.unquote(
                    path[len("/api/project/"): -len("/presentation")]
                )
                self._json(HTTPStatus.OK, self.atlas.presentation(project_id))
                return
            if path.startswith("/api/project/") and path.endswith("/asset"):
                project_id = urllib.parse.unquote(
                    path[len("/api/project/"): -len("/asset")]
                )
                query = urllib.parse.parse_qs(parsed.query)
                raw = (query.get("path") or [""])[0]
                self._presentation_asset(project_id, raw)
                return
            if path.startswith("/api/project/"):
                project_id = urllib.parse.unquote(path[len("/api/project/"):])
                self._json(HTTPStatus.OK, self.atlas.get(project_id))
                return
            if path == "/api/github":
                self._json(HTTPStatus.OK, self.auth.status())
                return
            if path == "/api/codeberg":
                self._json(HTTPStatus.OK, self.codeberg_auth.status())
                return
            if path == "/api/sync":
                self._json(HTTPStatus.OK, self._sync_state())
                return
            if path == "/api/github/repos":
                status = self.auth.status()
                if not status["connected"]:
                    raise GitHubError("GitHub is not connected", 409)
                self._json(HTTPStatus.OK, {
                    "login": status.get("login") or "",
                    "repos": self._api().repos(limit=200),
                })
                return
            if path == "/api/codeberg/repos":
                status = self.codeberg_auth.status()
                if not status["connected"]:
                    raise GitHubError("Codeberg is not connected", 409)
                self._json(HTTPStatus.OK, {
                    "login": status.get("login") or "",
                    "repos": self._codeberg_api().repos(limit=200),
                })
                return
            if path == "/" or path == "/index.html":
                self._static("/static/index.html")
                return
            if path == "/favicon.svg":
                self._static("/static/favicon.svg")
                return
            if path.startswith("/static/"):
                self._static(path)
                return
            self._error(HTTPStatus.NOT_FOUND, "not found")
        except AtlasError as exc:
            self._error(exc.status, str(exc))
        except Exception as exc:  # noqa: BLE001 - surface, never crash the server
            self.log_message("unhandled GET error: %r", exc)
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def _relaunch(self) -> dict[str, Any]:
        """Hand the port to a fresh process, then stop this one.

        The response is written before the hand-over timer fires, so the caller
        always sees a clean answer instead of a dropped connection.
        """
        plan = self.relaunch_plan
        if plan is None:
            raise AtlasError("this server does not know how it was started; relaunch it by hand", 500)
        if plan.mode == "blocked":
            raise AtlasError(plan.reason or "relaunch is not available on this server", 409)
        if not self.relaunch_lock.acquire(blocking=False):
            raise AtlasError("a relaunch is already in progress", 409)
        try:
            launcher = spawn(plan)
        except OSError as exc:
            self.relaunch_lock.release()
            raise AtlasError(f"cannot start the replacement process: {exc}", 500) from exc

        # Scheduled before the response is written: a small write to an
        # unbuffered socket completes in microseconds, and a slow or vanished
        # client must not leave the replacement waiting for a port nobody frees.
        timer = threading.Timer(1.0, self._hand_over)
        timer.daemon = True
        timer.start()
        self.log_message("relaunch requested: %s via %s", plan.mode, launcher)
        return {
            "ok": True,
            "mode": plan.mode,
            "launcher_pid": launcher,
            "log_file": plan.log_file,
            "boot_id": SERVER_BOOT,
        }

    def _hand_over(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception as exc:  # noqa: BLE001 - the process is leaving anyway
            self.log_message("shutdown during relaunch: %r", exc)
        os._exit(0)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        is_launch = (
            parsed.path.startswith("/api/project/")
            and parsed.path.endswith("/launch")
        )
        body_paths = (
            "/api/add", "/api/merge", "/api/reveal",
            "/api/github/connect", "/api/github/disconnect", "/api/github/plan",
            "/api/codeberg/connect", "/api/codeberg/disconnect", "/api/codeberg/plan",
            "/api/sync/share", "/api/sync/unshare",
            "/api/sync/hello", "/api/sync/pair", "/api/sync/dismiss",
            "/api/relaunch",
        )
        try:
            if parsed.path not in body_paths and not is_launch:
                # Drain bodies on routes that do not parse one, so keep-alive
                # does not misread them as the next request line.
                self._discard_body()
            if parsed.path == "/api/relaunch":
                self._discard_body()
                self._json(HTTPStatus.OK, self._relaunch())
                return
            if is_launch:
                # A custom header is required so a cross-origin page cannot
                # trigger a recorded command with a simple form POST.
                if self.headers.get("X-Atlas-Action") != "launch":
                    self._discard_body()
                    raise AtlasError(
                        "launch requests need the X-Atlas-Action header", 403
                    )
                project_id = urllib.parse.unquote(
                    parsed.path[len("/api/project/"): -len("/launch")]
                )
                body = self._body()
                try:
                    index = int(body.get("index", 0))
                except (TypeError, ValueError) as exc:
                    raise AtlasError("index must be an integer") from exc
                self._json(HTTPStatus.OK, self._launch(project_id, index))
                return
            if parsed.path == "/api/github/connect":
                body = self._body()
                status = connect(str(body.get("token") or ""), self.config, self.auth)
                self._json(HTTPStatus.OK, {"github": status, "state": self._state()})
                return
            if parsed.path == "/api/github/disconnect":
                self._discard_body()
                self.auth.clear()
                self._json(HTTPStatus.OK, {"github": self.auth.status(), "state": self._state()})
                return
            if parsed.path == "/api/codeberg/connect":
                body = self._body()
                status = connect_codeberg(
                    str(body.get("token") or ""), self.config, self.codeberg_auth
                )
                self._json(HTTPStatus.OK, {"codeberg": status, "state": self._state()})
                return
            if parsed.path == "/api/codeberg/disconnect":
                self._discard_body()
                self.codeberg_auth.clear()
                self._json(HTTPStatus.OK, {
                    "codeberg": self.codeberg_auth.status(),
                    "state": self._state(),
                })
                return
            if parsed.path == "/api/github/plan":
                body = self._body()
                project = self.atlas.get(str(body.get("project") or ""))
                plan = build_plan(
                    self.atlas,
                    project,
                    self.config,
                    self.auth,
                    repo=body.get("repo") or None,
                    visibility=body.get("visibility") or None,
                    branch=body.get("branch") or None,
                )
                self._json(HTTPStatus.OK, plan)
                return
            if parsed.path == "/api/codeberg/plan":
                body = self._body()
                project = self.atlas.get(str(body.get("project") or ""))
                plan = build_plan(
                    self.atlas,
                    project,
                    self.config,
                    self.codeberg_auth,
                    repo=body.get("repo") or None,
                    visibility=body.get("visibility") or None,
                    branch=body.get("branch") or None,
                    provider="codeberg",
                )
                self._json(HTTPStatus.OK, plan)
                return
            if parsed.path == "/api/sync/hello":
                body = self._body()
                entry = self.syncthing.hello(
                    str(body.get("id") or ""),
                    str(body.get("name") or ""),
                    # The peer's address as this machine sees it. A device that
                    # cannot reach us on 22000 can still reach this port, so the
                    # address is worth remembering for the outbound dial.
                    str(body.get("address") or self.client_address[0]),
                )
                self._json(HTTPStatus.OK, {"hello": entry, "sync": self._sync_state()})
                return
            if parsed.path == "/api/sync/pair":
                body = self._body()
                device = self.syncthing.pair(
                    str(body.get("id") or ""),
                    str(body.get("name") or ""),
                    str(body.get("address") or ""),
                )
                self._json(HTTPStatus.OK, {"device": device, "sync": self._sync_state()})
                return
            if parsed.path == "/api/sync/dismiss":
                body = self._body()
                removed = self.syncthing.dismiss(str(body.get("id") or ""))
                self._json(
                    HTTPStatus.OK, {"dismissed": removed, "sync": self._sync_state()}
                )
                return
            if parsed.path == "/api/sync/share":
                body = self._body()
                project = self.atlas.get(str(body.get("project") or ""))
                result = self.syncthing.share(
                    project, str(body.get("device") or ""), self.atlas.scan()
                )
                self._json(HTTPStatus.OK, {"share": result, "sync": self._sync_state()})
                return
            if parsed.path == "/api/sync/unshare":
                body = self._body()
                project = self.atlas.get(str(body.get("project") or ""))
                result = self.syncthing.unshare(project)
                self._json(HTTPStatus.OK, {"share": result, "sync": self._sync_state()})
                return
            if parsed.path == "/api/reveal":
                body = self._body()
                path = str(body.get("path") or "").strip()
                if not path:
                    raise AtlasError("path is required")
                folder = self._reveal(path)
                self._json(HTTPStatus.OK, {"ok": True, "path": str(folder)})
                return
            if parsed.path == "/api/merge":
                body = self._body()
                target = str(body.get("target") or "").strip()
                members = body.get("members") or []
                if not target:
                    raise AtlasError("target is required")
                if not isinstance(members, list) or len(members) < 2:
                    raise AtlasError("select at least two projects")
                project = self.atlas.request_merge(target, members, str(body.get("note") or ""))
                self._json(HTTPStatus.CREATED, {"project": project, "state": self._state()})
                return
            if parsed.path == "/api/rescan":
                self.atlas.invalidate()
                self._json(HTTPStatus.OK, self._state())
                return
            if parsed.path == "/api/add":
                body = self._body()
                source = str(body.get("path") or "").strip()
                if not source:
                    raise AtlasError("path is required")
                project = self.atlas.create_project(
                    source,
                    name=body.get("name"),
                    project_id=body.get("id"),
                    folder=body.get("folder"),
                    request_import=(
                        body.get("import_ok") if "import_ok" in body else None
                    ),
                )
                self._json(HTTPStatus.CREATED, {"project": project, "state": self._state()})
                return
            self._error(HTTPStatus.NOT_FOUND, "not found")
        except AtlasError as exc:
            self._error(exc.status, str(exc))
        except Exception as exc:  # noqa: BLE001
            self.log_message("unhandled POST error: %r", exc)
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def do_PUT(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        try:
            body = self._body()
            prefix = "/api/project/"
            if not parsed.path.startswith(prefix):
                self._error(HTTPStatus.NOT_FOUND, "not found")
                return
            project_id = urllib.parse.unquote(parsed.path[len(prefix):])
            project = self.atlas.save_ui(project_id, body)
            self._json(HTTPStatus.OK, {"project": project, "state": self._state()})
        except AtlasError as exc:
            self._error(exc.status, str(exc))
        except Exception as exc:  # noqa: BLE001
            self.log_message("unhandled PUT error: %r", exc)
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))


def serve(atlas: Atlas, host: str, port: int, static_dir: Path, config: dict[str, Any]) -> None:
    try:
        workspace = atlas.workspace_root
    except AtlasError:
        workspace = None
    auth = Auth(resolve_auth_path(config, workspace))
    codeberg_auth = Auth(resolve_codeberg_auth_path(config, workspace))
    syncthing = Syncthing(config, workspace)
    try:
        relaunch_plan = plan_relaunch(config=config, workspace=workspace)
    except Exception as exc:  # noqa: BLE001 - serving must not depend on it
        print(f"atlas: relaunch is unavailable: {exc}", file=sys.stderr)
        relaunch_plan = None
    handler = type(
        "BoundAtlasHandler",
        (AtlasHandler,),
        {
            "atlas": atlas,
            "static_dir": static_dir,
            "config": config,
            "auth": auth,
            "codeberg_auth": codeberg_auth,
            "syncthing": syncthing,
            "relaunch_plan": relaunch_plan,
            "relaunch_lock": threading.Lock(),
        },
    )
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    handler.httpd = httpd
    print(f"Project Atlas on http://{host}:{port}  ({len(atlas.roots)} roots)", flush=True)
    print(f"GitHub token: {'connected' if auth.load() else 'not connected'} ({auth.path})", flush=True)
    print(
        f"Codeberg token: {'connected' if codeberg_auth.load() else 'not connected'} "
        f"({codeberg_auth.path})",
        flush=True,
    )
    if relaunch_plan:
        detail = (
            f" via {relaunch_plan.unit}" if relaunch_plan.unit
            else f", log {relaunch_plan.log_file or '(none)'}" if relaunch_plan.mode == "exec"
            else ""
        )
        print(f"Relaunch: {relaunch_plan.mode}{detail}", flush=True)
        if relaunch_plan.reason:
            print(f"  {relaunch_plan.reason}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
