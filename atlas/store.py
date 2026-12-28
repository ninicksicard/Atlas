"""Card discovery, merging and writes for Project Atlas.

A project has two files:

* ``project.yml`` — identity and prose, authored by a human or an agent.
* ``project.ui.yml`` — decisions made in the UI (copies, links, action flags),
  written only by this application.

The UI never writes ``project.yml``, so hand-written notes are never clobbered.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Iterable

import yaml

from .launch import (
    LaunchError as LaunchConfigError,
    describe as describe_launch,
    normalize as normalize_launch,
    validate as validate_launch,
)

CARD_NAME = "project.yml"
UI_NAME = "project.ui.yml"

IGNORED_DIRS = {
    ".git", ".hg", ".svn", ".cache", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".venv", "venv", "node_modules", "__pycache__",
    ".idea", ".vscode", ".esp32", "dist", "build",
}

ROLES = ["source", "mirror", "backup", "variant", "stale"]

LINK_KINDS = [
    "related", "template", "derived_from", "duplicate_of", "supersedes",
    "eda", "cad", "firmware", "docs", "library", "github", "codeberg",
]

README_NAMES = ("readme.md", "readme.markdown", "readme.mdown", "readme.mkdn")
MAX_README_BYTES = 1_500_000

DEFAULT_ACTIONS = {
    "rename_ok": False,
    "publish_ok": False,
    "archive_ok": False,
    "consolidate": False,
    "cleanup": False,
    "analyze": False,
    "launch": False,
    "import_ok": False,
    "push_ok": False,
    "codeberg_push_ok": False,
    "presentation": False,
    "backup_to": None,
}


class AtlasError(Exception):
    """A problem the API should report to the caller."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def today() -> str:
    return dt.date.today().isoformat()


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "project"


def read_yaml(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
    except yaml.YAMLError as exc:
        raise AtlasError(f"{path.name} is not valid YAML: {exc}") from exc
    except OSError as exc:
        raise AtlasError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise AtlasError(f"{path.name} must contain a mapping at the top level")
    return data


def write_yaml_atomic(path: Path, data: dict[str, Any]) -> None:
    """Write YAML atomically, keeping the previous version as ``*.bak``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            shutil.copy2(path, Path(str(path) + ".bak"))
        except OSError:
            pass
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".atlas-", suffix=".yml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            yaml.safe_dump(
                data,
                handle,
                sort_keys=False,
                allow_unicode=True,
                default_flow_style=False,
                width=100,
            )
            handle.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _normalize_copy(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        raw = {"path": raw}
    if not isinstance(raw, dict):
        return None
    path = str(raw.get("path") or "").strip()
    if not path:
        return None
    role = str(raw.get("role") or "variant")
    if role not in ROLES:
        role = "variant"
    return {
        "path": path,
        "role": role,
        "note": str(raw.get("note") or ""),
        "bundled": str(raw.get("bundled") or ""),
    }


def _normalize_link(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    target = str(raw.get("target") or "").strip()
    if not target:
        return None
    kind = str(raw.get("kind") or "related")
    return {
        "kind": kind,
        "target": target,
        "note": str(raw.get("note") or ""),
    }


def _normalize_import(raw: Any) -> dict[str, Any] | None:
    """The remote source a local card was created from.

    The block is written when a card is created for a folder outside the
    workspace. ``status`` starts as ``requested`` when the user asked for the
    files to be brought over, or ``offered`` when they only wanted the card.
    The agent owns the transition to ``completed``.
    """
    if not isinstance(raw, dict):
        return None
    source = str(raw.get("from") or "").strip()
    if not source:
        return None
    status = str(raw.get("status") or "offered")
    if status not in {"offered", "requested", "completed", "failed"}:
        status = "offered"
    return {
        "requested_at": str(raw.get("requested_at") or ""),
        "from": source,
        "to": str(raw.get("to") or ""),
        "status": status,
        "completed_at": str(raw.get("completed_at") or ""),
        "files": int(raw.get("files") or 0),
        "note": str(raw.get("note") or ""),
    }


def _local_folder_name(raw: Any) -> str:
    """Accept one plain folder name; reject anything that could escape."""
    name = str(raw or "").strip()
    if not name:
        raise AtlasError("local folder name cannot be empty")
    if name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
        raise AtlasError("local folder name must be a single folder name")
    if name.startswith("."):
        raise AtlasError("hidden folders are not scanned by Atlas; pick another name")
    return name


def _normalize_push_target(raw: Any) -> dict[str, Any]:
    """Destination of a push, plus what the last one did.

    Only ``repo``, ``visibility``, ``branch``, ``create`` and ``last_push`` are
    known here; anything else a human wrote is preserved by ``save_ui``. The
    same shape backs the ``github`` and ``codeberg`` blocks.
    """
    data = raw if isinstance(raw, dict) else {}
    last = data.get("last_push") if isinstance(data.get("last_push"), dict) else {}
    last_push = None
    if last.get("at") or last.get("commit"):
        last_push = {
            "at": str(last.get("at") or ""),
            "commit": str(last.get("commit") or ""),
            "url": str(last.get("url") or ""),
            "branch": str(last.get("branch") or ""),
            "files": int(last.get("files") or 0),
            "bytes": int(last.get("bytes") or 0),
        }
    return {
        "repo": str(data.get("repo") or ""),
        "visibility": "public" if str(data.get("visibility") or "private") == "public" else "private",
        "branch": str(data.get("branch") or "main"),
        "create": bool(data.get("create", True)),
        "last_push": last_push,
    }


def _merge_copies(items: Iterable[Any]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items:
        item = _normalize_copy(raw)
        if item and item["path"] not in seen:
            seen.add(item["path"])
            merged.append(item)
    return merged


def _merge_links(items: Iterable[Any]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw in items:
        item = _normalize_link(raw)
        if not item:
            continue
        key = (item["kind"], item["target"])
        if key not in seen:
            seen.add(key)
            merged.append(item)
    return merged


def _count_files(path: Path, limit: int = 5000) -> tuple[int, int, bool, float | None]:
    """Count files and bytes below ``path`` and return the newest content mtime.

    Stops at ``limit`` and reports truncation. Symlinks are not followed. The
    Atlas cards at the top level are metadata, not content, so the project
    folder and a mirror without them still compare equal.
    """
    total = 0
    size = 0
    newest: float | None = None
    stack = [path]
    while stack:
        directory = stack.pop()
        try:
            entries = os.scandir(directory)
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    if directory == path and entry.name in (CARD_NAME, UI_NAME, UI_NAME + ".bak"):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name not in IGNORED_DIRS:
                            stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total += 1
                        stat = entry.stat(follow_symlinks=False)
                        size += stat.st_size
                        mtime = stat.st_mtime
                        if newest is None or mtime > newest:
                            newest = mtime
                        if total >= limit:
                            return total, size, True, newest
                except OSError:
                    continue
    return total, size, False, newest


def _mount_points() -> list[Path]:
    """Return the current mount points, undoing the kernel's octal escapes."""
    points: list[Path] = []
    try:
        with open("/proc/self/mounts", "r", encoding="utf-8") as handle:
            for line in handle:
                fields = line.split()
                if len(fields) >= 2:
                    point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[1])
                    points.append(Path(point))
    except OSError:
        pass
    return points


def _expected_volume(path: Path) -> Path | None:
    """The mount point that must be current for ``path`` to be reachable.

    Removable media keep their parent folders when unplugged, so only the
    volume root being a mount point proves the path is reachable.
    """
    parts = path.parts
    if not parts or parts[0] != "/":
        return None
    if len(parts) >= 5 and parts[1] == "run" and parts[2] == "media":
        return Path(*parts[:5])
    if len(parts) >= 4 and parts[1] == "media":
        return Path(*parts[:4])
    if len(parts) >= 3 and parts[1] == "mnt":
        return Path(*parts[:3])
    return None


def _storage_available(path: Path) -> bool:
    """Whether the storage that should hold ``path`` is mounted and readable."""
    expected = _expected_volume(path)
    if expected is not None:
        return os.path.ismount(expected)
    return path.is_dir()


def _volume_for(
    path: Path,
    known: list[tuple[str, str]],
    mounts: list[Path],
) -> dict[str, Any]:
    """The storage behind a copy path, labelled and marked mounted or not.

    ``known`` maps configured root and mirror paths to display labels. A path on
    the local filesystem is always mounted: a stale mount below ``/`` cannot be
    detected portably.
    """
    text = str(path)
    label = ""
    for candidate_label, candidate_path in known:
        prefix = candidate_path.rstrip("/")
        if text == prefix or text.startswith(prefix + "/"):
            label = candidate_label
            break
    expected = _expected_volume(path)
    if expected is not None:
        return {"label": label or expected.name, "mounted": os.path.ismount(expected)}
    point = Path("/")
    for candidate in mounts:
        if candidate == point:
            continue
        if (path == candidate or candidate in path.parents) and len(candidate.parts) > len(point.parts):
            point = candidate
    return {"label": label or (point.name or "/"), "mounted": True}


def _freshness(copy: dict[str, Any], source: dict[str, Any]) -> dict[str, Any] | None:
    """Compare a reachable copy with its source by count, bytes and newest date.

    Returns ``None`` when either side is unreachable or the two paths are the
    same; the verdict is a cheap estimate, not a content diff, so a copy can
    pass while one file changed in place (``atlasctl copies --deep`` checks).
    """
    if not copy.get("exists") or not source.get("exists"):
        return None
    if copy.get("path") == source.get("path"):
        return None
    if copy.get("truncated") or source.get("truncated"):
        return {"verdict": "unknown", "note": "too many files to compare"}
    copy_date = str(copy.get("last_modified") or "")
    source_date = str(source.get("last_modified") or "")
    same_size = copy["files"] == source["files"] and copy["bytes"] == source["bytes"]
    if same_size:
        verdict = "current" if copy_date >= source_date else "source-newer"
    elif copy["files"] < source["files"] or copy["bytes"] < source["bytes"]:
        verdict = "behind"
    else:
        verdict = "differs"
    return {
        "verdict": verdict,
        "source_files": source["files"],
        "source_bytes": source["bytes"],
        "source_newest": source_date or None,
    }


def _copy_status(
    copy: dict[str, Any],
    known: list[tuple[str, str]] | None = None,
    mounts: list[Path] | None = None,
) -> dict[str, Any]:
    """Resolve one recorded copy into a status with a reason and freshness slot."""
    path = Path(copy["path"]).expanduser()
    absolute = path if path.is_absolute() else Path.cwd() / path
    volume = _volume_for(absolute, known or [], mounts or [])
    status = {
        **copy,
        "exists": False,
        "files": 0,
        "bytes": 0,
        "truncated": False,
        "last_modified": None,
        "kind": "missing",
        "volume": volume,
    }
    try:
        if path.is_dir():
            status["exists"] = True
            status["kind"] = "dir"
            files, size, truncated, newest = _count_files(path)
            status["files"] = files
            status["bytes"] = size
            status["truncated"] = truncated
            stamp = newest if newest is not None else path.stat().st_mtime
            status["last_modified"] = dt.date.fromtimestamp(stamp).isoformat()
        elif path.is_file():
            status["exists"] = True
            status["kind"] = "file"
            status["files"] = 1
            status["bytes"] = path.stat().st_size
            status["last_modified"] = dt.date.fromtimestamp(
                path.stat().st_mtime
            ).isoformat()
    except OSError:
        pass
    if status["exists"] and status["kind"] == "dir" and status["files"] == 0:
        status["state"], status["reason"] = "empty", "empty folder"
    elif status["exists"]:
        status["state"], status["reason"] = "present", "present"
    elif not volume["mounted"]:
        status["state"], status["reason"] = "offline", f"{volume['label'] or 'volume'} is not mounted"
    else:
        status["state"], status["reason"] = "missing", f"not found on {volume['label'] or 'the mounted volume'}"
    return status


def project_from_card(
    card_path: Path,
    root: str,
    writable: bool,
    mirrors: list[dict[str, Any]] | None = None,
    roots: list[dict[str, Any]] | None = None,
    mounts: list[Path] | None = None,
) -> dict[str, Any]:
    """Build the registry entry for one card, with copy health and freshness.

    Args:
        card_path: Path of the project's ``project.yml``.
        root: Label of the configured root the card was found under.
        writable: Whether that root accepts writes.
        mirrors: Configured mirrors, used for backup suggestions and labels.
        roots: Configured roots, used to label the volumes copies live on.
        mounts: Mount table snapshot, to avoid re-reading it per card.

    Returns:
        The project mapping served by the API and the CLI.
    """
    card = read_yaml(card_path)
    ui_path = card_path.parent / UI_NAME
    ui = read_yaml(ui_path) if ui_path.is_file() else {}

    project_id = str(card.get("id") or slugify(card_path.parent.name))
    actions = {**DEFAULT_ACTIONS, **(ui.get("actions") or {})}
    import_request = _normalize_import(ui.get("import"))
    copies = _merge_copies(list(card.get("copies") or []) + list(ui.get("copies") or []))
    links = _merge_links(list(card.get("links") or []) + list(ui.get("links") or []))

    known = [
        (str(item.get("label") or ""), str(item.get("path") or ""))
        for item in [*(mirrors or []), *(roots or [])]
        if item.get("path")
    ]
    known.sort(key=lambda item: len(item[1]), reverse=True)
    mount_list = mounts if mounts is not None else _mount_points()

    copies_status = [_copy_status(copy, known, mount_list) for copy in copies]
    project_folder = str(card_path.parent)
    source_status = next(
        (
            copy for copy in copies_status
            if copy["role"] == "source" and copy["exists"]
        ),
        None,
    )
    if source_status is None:
        source_status = _copy_status(
            {"path": project_folder, "role": "source", "note": "", "bundled": ""},
            known,
            mount_list,
        )
    for copy in copies_status:
        copy["freshness"] = _freshness(copy, source_status)

    role_counts: dict[str, int] = {}
    for copy in copies_status:
        role_counts[copy["role"]] = role_counts.get(copy["role"], 0) + 1
    consolidation_raw = ui.get("consolidation") if isinstance(ui.get("consolidation"), dict) else {}
    consolidation_items = []
    for item in (consolidation_raw.get("items") or []):
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or "").strip()
        if not slug:
            continue
        consolidation_items.append({
            "slug": slug,
            "from": str(item.get("from") or ""),
            "to": str(item.get("to") or f"variants/{slug}"),
            "files": int(item.get("files") or 0),
            "status": str(item.get("status") or "copied"),
            "note": str(item.get("note") or ""),
        })
    completed_at = consolidation_raw.get("completed_at")
    consolidation = {
        "completed_at": str(completed_at) if completed_at else None,
        "items": consolidation_items,
    }

    merge_raw = ui.get("merge") if isinstance(ui.get("merge"), dict) else {}
    merge = None
    if merge_raw.get("target"):
        merge = {
            "requested_at": str(merge_raw.get("requested_at") or ""),
            "target": str(merge_raw.get("target")),
            "members": [str(member) for member in (merge_raw.get("members") or []) if str(member)],
            "note": str(merge_raw.get("note") or ""),
        }
    merge_into = str(ui.get("merge_into") or "") or None

    # A button belongs to the project, so a hand-written ``project.yml`` block
    # is honoured; the UI sidecar wins when both exist because that is the file
    # ``atlasctl launch`` writes.
    launch_raw = ui["launch"] if "launch" in ui else card.get("launch")
    launch_error = None
    try:
        launch_buttons = normalize_launch(launch_raw)
    except LaunchConfigError as exc:
        launch_buttons = []
        launch_error = str(exc)
    launch = [
        {**button, "detail": describe_launch(button)}
        for button in launch_buttons
    ]

    stamps = [copy["last_modified"] for copy in copies_status if copy["last_modified"]]
    copy_stats = {
        "total": len(copies_status),
        "by_role": role_counts,
        "present": sum(1 for copy in copies_status if copy["exists"]),
        "missing": sum(1 for copy in copies_status if not copy["exists"]),
        "offline": sum(1 for copy in copies_status if copy["state"] == "offline"),
        "absent": sum(1 for copy in copies_status if copy["state"] == "missing"),
        "behind": sum(
            1 for copy in copies_status
            if (copy.get("freshness") or {}).get("verdict") in ("behind", "source-newer")
        ),
        "empty": sum(
            1 for copy in copies_status
            if copy["exists"] and copy["kind"] == "dir" and copy["files"] == 0
        ),
        "files": sum(copy["files"] for copy in copies_status),
        "bytes": sum(copy["bytes"] for copy in copies_status),
        "newest": max(stamps) if stamps else None,
        "oldest": min(stamps) if stamps else None,
        "bundled": len(consolidation_items),
    }

    project = {
        "id": project_id,
        "name": str(card.get("name") or project_id),
        "summary": str(card.get("summary") or ""),
        "role": str(card.get("role") or "software"),
        "family": card.get("family"),
        "tags": [str(tag) for tag in (card.get("tags") or [])],
        "origin": card.get("origin"),
        "template": card.get("template"),
        "next": str(card.get("next") or ""),
        "updated": str(card.get("updated") or ""),
        "notes": str(card.get("notes") or ""),
        "copies": copies_status,
        "copy_stats": copy_stats,
        "links": links,
        "github": _normalize_push_target(ui.get("github")),
        "codeberg": _normalize_push_target(ui.get("codeberg")),
        "actions": {
            "rename_ok": bool(actions.get("rename_ok")),
            "publish_ok": bool(actions.get("publish_ok")),
            "archive_ok": bool(actions.get("archive_ok")),
            "consolidate": bool(actions.get("consolidate")),
            "cleanup": bool(actions.get("cleanup")),
            "analyze": bool(actions.get("analyze")),
            "launch": bool(actions.get("launch")),
            "import_ok": bool(actions.get("import_ok")),
            "push_ok": bool(actions.get("push_ok")),
            "codeberg_push_ok": bool(actions.get("codeberg_push_ok")),
            "presentation": bool(actions.get("presentation")),
            "backup_to": actions.get("backup_to") or None,
        },
        "review": str(ui.get("review") or ""),
        "ui_notes": str(ui.get("notes") or ""),
        "consolidation": consolidation,
        "launch": launch,
        "launch_error": launch_error,
        "import": import_request,
        "merge": merge,
        "merge_into": merge_into,
        "backup_suggestions": [
            {
                "label": mirror["label"],
                "path": str(Path(mirror["path"]) / project_id),
                "available": mirror["available"],
                "reason": "Mirror the whole project folder here",
            }
            for mirror in (mirrors or [])
        ],
        "ui_updated": str(ui.get("updated") or ""),
        "card_path": str(card_path),
        "ui_path": str(ui_path),
        "root": root,
        "writable": writable,
        "has_ui": ui_path.is_file(),
    }
    project["needs_review"] = bool(
        project["review"]
        or project["actions"]["rename_ok"]
        or project["actions"]["publish_ok"]
        or project["actions"]["archive_ok"]
        or project["actions"]["analyze"]
        or project["actions"]["launch"]
        or project["actions"]["import_ok"]
        or project["actions"]["push_ok"]
        or project["actions"]["codeberg_push_ok"]
        or project["actions"]["presentation"]
        or project["actions"]["cleanup"]
        or project["actions"]["backup_to"]
        or project["merge"] is not None
        or project["merge_into"] is not None
    )
    return project


def _walk(root: Path, max_depth: int):
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        directory, depth = stack.pop()
        yield directory, depth
        if depth >= max_depth:
            continue
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if entry.name in IGNORED_DIRS or entry.name.startswith("."):
                continue
            stack.append((Path(entry.path), depth + 1))


class Atlas:
    """Scans configured roots and answers project queries."""

    def __init__(
        self,
        roots: list[dict[str, Any]],
        scan_depth: int = 4,
        mirrors: list[dict[str, Any]] | None = None,
    ) -> None:
        self.roots = [self._normalize_root(root) for root in roots]
        self.mirrors = [
            {
                "label": str(mirror.get("label") or Path(str(mirror["path"])).name),
                "path": str(Path(str(mirror["path"])).expanduser()),
                "available": _storage_available(
                    Path(str(mirror["path"])).expanduser()
                ),
            }
            for mirror in (mirrors or [])
        ]
        self.scan_depth = scan_depth
        self._cache: list[dict[str, Any]] | None = None

    @staticmethod
    def _normalize_root(root: dict[str, Any]) -> dict[str, Any]:
        path = Path(str(root["path"])).expanduser()
        return {
            "label": str(root.get("label") or path.name),
            "path": str(path),
            "writable": bool(root.get("writable", False)),
            "available": _storage_available(path),
        }

    def invalidate(self) -> None:
        self._cache = None

    @property
    def workspace_root(self) -> str:
        for root in self.roots:
            if root["writable"]:
                return root["path"]
        raise AtlasError("no writable root is configured", 500)

    def scan(self, force: bool = False) -> list[dict[str, Any]]:
        if self._cache is not None and not force:
            return self._cache

        mounts = _mount_points()
        by_id: dict[str, dict[str, Any]] = {}
        for root in self.roots:
            root_path = Path(root["path"])
            if not root["available"]:
                continue
            for directory, _depth in _walk(root_path, self.scan_depth):
                card_path = directory / CARD_NAME
                if not card_path.is_file():
                    continue
                try:
                    project = project_from_card(
                        card_path,
                        root=root["label"],
                        writable=root["writable"],
                        mirrors=self.mirrors,
                        roots=self.roots,
                        mounts=mounts,
                    )
                except AtlasError:
                    continue

                existing = by_id.get(project["id"])
                if existing is None:
                    by_id[project["id"]] = project
                    continue
                if existing["writable"] and not project["writable"]:
                    # A read-only card with the same id is a mirror of the
                    # writable one; keep it as a shadow, not a second project.
                    existing.setdefault("shadowed_cards", []).append(project["card_path"])
                    continue
                if project["writable"] and not existing["writable"]:
                    project.setdefault("shadowed_cards", []).append(existing["card_path"])
                    by_id[project["id"]] = project
                    continue

                suffix = 2
                while f"{project['id']}-{suffix}" in by_id:
                    suffix += 1
                project["id"] = f"{project['id']}-{suffix}"
                project["id_conflict"] = project["id"].rsplit("-", 1)[0]
                by_id[project["id"]] = project

        projects = list(by_id.values())
        projects.sort(key=lambda p: (p["name"].lower(), p["id"]))
        self._cache = projects
        return projects

    def get(self, project_id: str) -> dict[str, Any]:
        for project in self.scan():
            if project["id"] == project_id:
                return project
        raise AtlasError(f"unknown project {project_id!r}", 404)

    def discover(self, root_label: str | None, depth: int = 2) -> list[dict[str, Any]]:
        roots = self.roots
        if root_label:
            roots = [root for root in roots if root["label"] == root_label]
        found: list[dict[str, Any]] = []
        for root in roots:
            root_path = Path(root["path"])
            if not root["available"]:
                continue
            for directory, level in _walk(root_path, depth):
                if level == 0:
                    continue
                has_card = (directory / CARD_NAME).is_file()
                found.append(
                    {
                        "path": str(directory),
                        "name": directory.name,
                        "root": root["label"],
                        "depth": level,
                        "has_card": has_card,
                    }
                )
        found.sort(key=lambda item: (item["root"], item["path"]))
        return found

    def save_ui(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        project = self.get(project_id)
        if not project["writable"]:
            raise AtlasError(
                f"{project['name']} lives on a read-only root; add a card in the workspace first",
                409,
            )
        ui_path = Path(project["ui_path"])
        existing = read_yaml(ui_path) if ui_path.is_file() else {}

        actions = payload.get("actions") or {}
        merged_actions = {**DEFAULT_ACTIONS, **(existing.get("actions") or {})}
        for key in (
            "rename_ok", "publish_ok", "archive_ok", "consolidate", "cleanup",
            "analyze", "launch", "import_ok", "push_ok", "codeberg_push_ok",
            "presentation",
        ):
            if key in actions:
                merged_actions[key] = bool(actions[key])
        if "backup_to" in actions:
            value = actions["backup_to"]
            merged_actions["backup_to"] = None if value is None else (str(value).strip() or None)

        copies = payload.get("copies")
        if copies is not None:
            if not isinstance(copies, list):
                raise AtlasError("copies must be a list")
            copies = _merge_copies(copies)
        else:
            copies = existing.get("copies") or []

        links = payload.get("links")
        if links is not None:
            if not isinstance(links, list):
                raise AtlasError("links must be a list")
            links = _merge_links(links)
        else:
            links = existing.get("links") or []

        destinations: dict[str, dict[str, Any]] = {}
        for provider in ("github", "codeberg"):
            destination = (
                existing.get(provider)
                if isinstance(existing.get(provider), dict)
                else {}
            )
            incoming = payload.get(provider)
            if incoming is not None:
                if not isinstance(incoming, dict):
                    raise AtlasError(f"{provider} must be an object")
                # The form owns the destination; last_push is written by a push only.
                for key in ("repo", "visibility", "branch"):
                    if key in incoming:
                        destination[key] = str(incoming[key] or "").strip()
                if "create" in incoming:
                    destination["create"] = bool(incoming["create"])
                if destination.get("visibility") not in ("private", "public"):
                    destination["visibility"] = "private"
                destination["repo"] = (destination.get("repo") or "").removesuffix(".git")
            if destination:
                destinations[provider] = destination

        # ``launch`` is deliberately not read from the payload: buttons are
        # written by ``atlasctl launch`` only, never through the web API.
        merged = {
            **existing,
            "version": 1,
            "actions": merged_actions,
            "review": str(payload.get("review", existing.get("review") or "")),
            "notes": str(payload.get("notes", existing.get("notes") or "")),
            "copies": copies,
            "links": links,
            **destinations,
            "updated": today(),
        }
        write_yaml_atomic(ui_path, merged)
        self.invalidate()
        return self.get(project_id)

    def presentation(self, project_id: str) -> dict[str, Any]:
        """Read the project's README for the presentation tab.

        Args:
            project_id: Project id from the card.

        Returns:
            The README text, its absolute and relative paths, and its metadata.
            ``available`` is false when the project folder has no README.
        """
        project = self.get(project_id)
        folder = Path(project["card_path"]).parent
        candidates: list[Path] = []
        try:
            for entry in folder.iterdir():
                if entry.is_file() and entry.name.lower() in README_NAMES:
                    candidates.append(entry)
        except OSError:
            candidates = []
        if not candidates:
            return {
                "available": False,
                "markdown": "",
                "path": "",
                "name": "",
                "size": 0,
                "updated": "",
                "truncated": False,
            }
        candidates.sort(
            key=lambda path: (README_NAMES.index(path.name.lower()), path.name.lower())
        )
        readme = candidates[0]
        try:
            with readme.open("rb") as handle:
                raw = handle.read(MAX_README_BYTES + 1)
        except OSError as exc:
            raise AtlasError(f"cannot read {readme.name}: {exc}", 500) from exc
        truncated = len(raw) > MAX_README_BYTES
        text = raw[:MAX_README_BYTES].decode("utf-8", errors="replace")
        if truncated:
            text += "\n\n_README truncated at 1.5 MB._\n"
        return {
            "available": True,
            "markdown": text,
            "path": str(readme),
            "name": readme.name,
            "size": readme.stat().st_size,
            "updated": dt.datetime.fromtimestamp(
                readme.stat().st_mtime
            ).isoformat(timespec="seconds"),
            "truncated": truncated,
        }

    def record_launch(self, project_id: str, raw: Any) -> dict[str, Any]:
        """Replace a project's launch buttons and clear the request mark.

        The block is written to ``project.ui.yml`` only; the HTTP API has no
        route that accepts it. Paths, programs and working directories are
        validated now so a card cannot gain a button that is known to be broken.

        Args:
            project_id: Project id from the card.
            raw: One button mapping or a list of them, before normalisation.

        Returns:
            The refreshed project payload.

        Raises:
            AtlasError: If the card is read-only, has no buttons, or a button
                does not resolve against the project folder.
        """
        project = self.get(project_id)
        if not project["writable"]:
            raise AtlasError(
                f"{project['name']} lives on a read-only root and cannot be marked",
                409,
            )
        try:
            buttons = normalize_launch(raw)
            if not buttons:
                raise LaunchConfigError("give at least one launch button")
            validate_launch(buttons, Path(project["card_path"]).parent)
        except LaunchConfigError as exc:
            raise AtlasError(str(exc)) from exc

        ui_path = Path(project["ui_path"])
        existing = read_yaml(ui_path) if ui_path.is_file() else {}
        existing.setdefault("version", 1)
        existing["launch"] = buttons
        actions = {**DEFAULT_ACTIONS, **(existing.get("actions") or {})}
        actions["launch"] = False
        existing["actions"] = actions
        existing["updated"] = today()
        write_yaml_atomic(ui_path, existing)
        self.invalidate()
        return self.get(project_id)

    def clear_launch(self, project_id: str) -> dict[str, Any]:
        """Remove the sidecar launch buttons and clear the request mark.

        A ``launch`` block hand-written in ``project.yml`` is a fallback and is
        not touched; it becomes the visible button again after this call.

        Args:
            project_id: Project id from the card.

        Returns:
            The refreshed project payload.

        Raises:
            AtlasError: If the card lives on a read-only root.
        """
        project = self.get(project_id)
        if not project["writable"]:
            raise AtlasError(
                f"{project['name']} lives on a read-only root and cannot be marked",
                409,
            )
        ui_path = Path(project["ui_path"])
        existing = read_yaml(ui_path) if ui_path.is_file() else {}
        existing.setdefault("version", 1)
        existing.pop("launch", None)
        actions = {**DEFAULT_ACTIONS, **(existing.get("actions") or {})}
        actions["launch"] = False
        existing["actions"] = actions
        existing["updated"] = today()
        write_yaml_atomic(ui_path, existing)
        self.invalidate()
        return self.get(project_id)

    def record_push(
        self,
        project_id: str,
        provider: str,
        patch: dict[str, Any],
        clear: Iterable[str] = (),
    ) -> dict[str, Any]:
        """Merge a push result into the card and clear the marks it satisfied."""
        if provider not in ("github", "codeberg"):
            raise AtlasError(f"unknown push provider {provider!r}")
        project = self.get(project_id)
        if not project["writable"]:
            raise AtlasError(f"{project['name']} lives on a read-only root", 409)
        ui_path = Path(project["ui_path"])
        existing = read_yaml(ui_path) if ui_path.is_file() else {}
        destination = (
            existing.get(provider)
            if isinstance(existing.get(provider), dict)
            else {}
        )
        for key, value in patch.items():
            if value is not None:
                destination[key] = value
        existing[provider] = destination

        # A successful push is also a durable link to the repository. Keep one
        # entry per URL and refresh its note instead of adding duplicates.
        last_push = patch.get("last_push")
        url = str(last_push.get("url") or "") if isinstance(last_push, dict) else ""
        if url:
            links = existing.get("links") if isinstance(existing.get("links"), list) else []
            links = [
                link for link in links
                if not (isinstance(link, dict) and str(link.get("target") or "").strip() == url)
            ]
            links.append({
                "kind": provider,
                "target": url,
                "note": f"pushed {today()}",
            })
            existing["links"] = links

        actions = {**DEFAULT_ACTIONS, **(existing.get("actions") or {})}
        for key in clear:
            if key in actions:
                actions[key] = False
        existing["actions"] = actions
        existing["updated"] = today()
        write_yaml_atomic(ui_path, existing)
        self.invalidate()
        return self.get(project_id)

    def record_github(
        self,
        project_id: str,
        patch: dict[str, Any],
        clear: Iterable[str] = (),
    ) -> dict[str, Any]:
        """Backwards-compatible GitHub-only wrapper around :meth:`record_push`."""
        return self.record_push(project_id, "github", patch, clear)

    def request_merge(
        self, target_id: str, member_ids: list[str], note: str = ""
    ) -> dict[str, Any]:
        """Record a merge request on the target and every member card.

        This is intent only: no files or copies are moved.
        """
        ids: list[str] = []
        for member in [target_id, *(member_ids or [])]:
            value = str(member or "").strip()
            if value and value not in ids:
                ids.append(value)
        if target_id not in ids:
            ids.insert(0, target_id)
        if len(ids) < 2:
            raise AtlasError("select at least two projects to merge")
        if target_id not in ids:
            raise AtlasError("the target must be one of the selected projects")

        projects = {project_id: self.get(project_id) for project_id in ids}
        for project in projects.values():
            if not project["writable"]:
                raise AtlasError(
                    f"{project['name']} lives on a read-only root and cannot be marked",
                    409,
                )

        stamp = today()
        for project_id, project in projects.items():
            ui_path = Path(project["ui_path"])
            existing = read_yaml(ui_path) if ui_path.is_file() else {}
            if project_id == target_id:
                existing["merge"] = {
                    "requested_at": stamp,
                    "target": target_id,
                    "members": [candidate for candidate in ids if candidate != target_id],
                    "note": str(note or ""),
                }
                existing.pop("merge_into", None)
            else:
                existing["merge_into"] = target_id
                existing.pop("merge", None)
            existing["updated"] = stamp
            write_yaml_atomic(ui_path, existing)

        self.invalidate()
        return self.get(target_id)

    def create_project(
        self,
        source_path: str,
        name: str | None = None,
        project_id: str | None = None,
        folder: str | None = None,
        request_import: bool | None = None,
    ) -> dict[str, Any]:
        """Create a card for a folder, importing it when it lives elsewhere.

        * inside the workspace: the card is written next to the files.
        * outside the workspace: a local folder is created in the workspace
          (its name defaults to the source folder's name) and the source is
          recorded as the first copy. ``request_import`` defaults to true:
          the card is marked for review so the agent can copy the files.
        """
        source = Path(source_path).expanduser()
        try:
            source = source.resolve(strict=True)
        except OSError as exc:
            raise AtlasError(f"folder does not exist: {source_path}") from exc
        if not source.is_dir():
            raise AtlasError(f"not a folder: {source_path}")

        workspace = Path(self.workspace_root).resolve()
        if source == workspace:
            raise AtlasError("the workspace root cannot itself be a project")

        display_name = (name or source.name).strip()
        identifier = slugify(project_id or display_name)
        if not identifier:
            raise AtlasError("project id cannot be empty")

        existing_ids = {project["id"] for project in self.scan()}
        candidate = identifier
        suffix = 2
        inside_workspace = source.is_relative_to(workspace) and not source.name.startswith(".")

        import_block: dict[str, Any] | None = None
        wants_import = False

        if inside_workspace:
            # The folder is writable and already belongs here: put the card in it.
            while candidate in existing_ids:
                candidate = f"{identifier}-{suffix}"
                suffix += 1
            target = source
            if (target / CARD_NAME).exists():
                raise AtlasError(f"{source} already has a project card", 409)
        else:
            # The source folder's own name is the default; a caller that also
            # passed a display name keeps the older slugged folder convention.
            default_folder = identifier if name else source.name
            folder_name = _local_folder_name(folder or default_folder)
            target = workspace / folder_name
            try:
                target.relative_to(workspace)
            except ValueError as exc:  # pragma: no cover - defensive
                raise AtlasError("refusing to create a project outside the workspace") from exc
            if target.exists():
                if not target.is_dir():
                    raise AtlasError(f"{target} already exists and is not a folder", 409)
                if (target / CARD_NAME).exists():
                    raise AtlasError(
                        f"{target} already has a project card; pick another local folder name",
                        409,
                    )
                try:
                    occupied = any(target.iterdir())
                except OSError as exc:
                    raise AtlasError(f"cannot read {target}: {exc}", 409) from exc
                if occupied:
                    raise AtlasError(
                        f"{target} already exists and is not empty; "
                        "pick another local folder name",
                        409,
                    )
            while candidate in existing_ids:
                candidate = f"{identifier}-{suffix}"
                suffix += 1

            wants_import = True if request_import is None else bool(request_import)
            import_block = {
                "requested_at": today() if wants_import else "",
                "from": str(source),
                "to": str(target),
                "status": "requested" if wants_import else "offered",
                "completed_at": "",
                "files": 0,
                "note": "",
            }
            target.mkdir(parents=True, exist_ok=True)

        card = {
            "id": candidate,
            "name": display_name or candidate,
            "summary": "",
            "role": "software",
            "family": None,
            "tags": [],
            "origin": {"kind": "imported", "path": str(source)},
            "template": None,
            "next": (
                "Import the source files into this folder, then describe the project."
                if import_block and wants_import
                else "Describe what this project is and decide which copy is canonical."
            ),
            "updated": today(),
            "notes": "",
            "copies": [{
                "path": str(source),
                "role": "source",
                "note": (
                    "Source folder outside the workspace"
                    if import_block
                    else "Registered from folder"
                ),
            }],
            "links": [],
        }
        actions = dict(DEFAULT_ACTIONS)
        if import_block:
            actions["import_ok"] = wants_import
        ui = {
            "version": 1,
            "actions": actions,
            "review": "",
            "notes": "",
            "copies": [],
            "links": [],
            "updated": today(),
        }
        if import_block:
            ui["import"] = import_block
        write_yaml_atomic(target / CARD_NAME, card)
        write_yaml_atomic(target / UI_NAME, ui)
        self.invalidate()
        return self.get(candidate)

    def _browse_anchor(self, path: Path) -> Path | None:
        """Return the broadest allowed anchor containing ``path``."""
        candidates = [Path.home()] + [Path(root["path"]) for root in self.roots]
        best: Path | None = None
        for candidate in candidates:
            try:
                path.relative_to(candidate)
            except ValueError:
                continue
            if best is None or len(candidate.parts) > len(best.parts):
                best = candidate
        if best is None:
            media = Path("/run/media") / Path.home().name
            try:
                path.relative_to(media)
                best = media
            except ValueError:
                pass
        return best

    def browse(self, path: str | None = None, show_hidden: bool = False) -> dict[str, Any]:
        requested = Path(path).expanduser() if path else Path(self.workspace_root)
        try:
            current = requested.resolve(strict=True)
        except OSError as exc:
            raise AtlasError(f"folder does not exist: {requested}", 404) from exc
        if not current.is_dir():
            raise AtlasError(f"not a folder: {current}")

        anchor = self._browse_anchor(current)
        if anchor is None:
            raise AtlasError("that location is outside the browsable roots", 403)

        workspace = Path(self.workspace_root).resolve()
        entries: list[dict[str, Any]] = []
        try:
            scan = os.scandir(current)
        except OSError as exc:
            raise AtlasError(f"cannot read {current}: {exc}", 403) from exc
        with scan:
            for entry in scan:
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if entry.name in IGNORED_DIRS:
                    continue
                if entry.name.startswith(".") and not show_hidden:
                    continue
                child = Path(entry.path)
                entries.append({
                    "name": entry.name,
                    "path": str(child),
                    "has_card": (child / CARD_NAME).is_file(),
                    "looks_like_project": any(
                        (child / marker).exists()
                        for marker in ("README.md", ".git", "main.py", "boot.py",
                                       "package.json", "pyproject.toml", "Makefile")
                    ),
                    "writable": child.is_relative_to(workspace),
                })
        entries.sort(key=lambda item: item["name"].lower())

        crumbs = [{"name": anchor.name or str(anchor), "path": str(anchor)}]
        accumulated = anchor
        for part in current.relative_to(anchor).parts:
            accumulated = accumulated / part
            crumbs.append({"name": part, "path": str(accumulated)})

        return {
            "path": str(current),
            "parent": str(current.parent) if current != anchor else None,
            "crumbs": crumbs,
            "entries": entries,
            "has_card": (current / CARD_NAME).is_file(),
            "writable": current.is_relative_to(workspace),
            "show_hidden": show_hidden,
        }

    def stats(self, projects: list[dict[str, Any]]) -> dict[str, Any]:
        families = {project["family"] for project in projects if project.get("family")}
        copies = sum(len(project["copies"]) for project in projects)
        missing = sum(
            1
            for project in projects
            for copy in project["copies"]
            if not copy["exists"]
        )
        return {
            "projects": len(projects),
            "families": len(families),
            "copies": copies,
            "missing_copies": missing,
            "review": sum(1 for project in projects if project["needs_review"]),
            "roots": len(self.roots),
            "roots_available": sum(1 for root in self.roots if root["available"]),
        }
