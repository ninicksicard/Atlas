"""Downloads intake: match new files against a project and its libraries.

Read-only. The command proposes dispositions; the agent performs any copy after
confirmation. Nothing is moved or deleted here.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import zipfile
from pathlib import Path
from typing import Any

HASH_LIMIT = 25 * 1024 * 1024
ARCHIVE_LIMIT = 300 * 1024 * 1024
ARCHIVE_SUFFIXES = {".zip", ".sc", ".f3d", ".3mf", ".rar", ".7z"}
CAD_SUFFIXES = {
    ".stl", ".step", ".stp", ".f3d", ".f3z", ".3mf", ".obj", ".iges", ".igs",
    ".sldprt", ".sldasm", ".ipt", ".iam", ".scad", ".dxf", ".dwg", ".blend",
}
DOC_SUFFIXES = {".pdf", ".md", ".txt", ".csv", ".xlsx"}
IGNORED_SUFFIXES = {
    ".appimage", ".flatpak", ".iso", ".img", ".xz", ".mp4", ".mkv", ".webm",
    ".png", ".jpg", ".jpeg", ".gif", ".exe", ".msi", ".rpm", ".deb", ".pyc",
}
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".idea", ".vscode", ".cache", ".pytest_cache", ".ruff_cache", "target",
    ".next", "dist", "build", ".esp32",
}

STOPWORDS = {
    "the", "and", "for", "with", "from", "your", "this", "that", "model",
    "models", "file", "files", "download", "downloads", "copy", "final",
    "snapshot", "part", "parts", "assembly", "render", "renderings", "image",
    "step", "stp", "stl", "3mf", "obj", "iges", "igs", "zip", "rar", "7z",
    "pdf", "json", "bin", "cache", "blobs", "body", "bodies", "data", "temp",
    "test", "new", "old", "version", "master", "main", "src", "source",
    "document", "untitled", "freecad", "fusion", "solidworks", "solidcraft",
    "openscad", "btt", "bigtreetech", "mm", "v1", "v2", "v3", "v4", "v5", "3d",
}

PART_CATEGORIES = {
    "fans": {"fan", "fans", "blower", "noctua", "radial", "4010", "4020", "5015", "3010"},
    "psu": {"psu", "power", "supply", "wx", "dc", "buck", "converter"},
    "boards": {"manta", "m8p", "skr", "octopus", "mainboard", "pcb", "board", "mcu"},
    "motors": {"motor", "stepper", "nema", "servo", "bldc"},
    "fasteners": {"screw", "bolt", "nut", "insert", "tnut", "heatset"},
    "bearings": {"bearing", "608", "625", "6001"},
    "connectors": {"connector", "xt60", "jst", "usb", "din"},
    "linear": {"rail", "mgn", "leadscrew", "belt", "pulley", "gt2"},
}
PART_WORDS = set().union(*PART_CATEGORIES.values())
# Words that describe a kind of part, not a specific one. A project that
# happens to use a Manta board keeps "manta"/"m8p" as project tokens; a project
# that uses "fan" does not keep "fan" as a project token because every fan
# download would then look project-specific.
GENERIC_PART_WORDS = {
    "fan", "fans", "blower", "radial", "psu", "power", "supply", "buck",
    "converter", "mainboard", "pcb", "board", "mcu", "motor", "motors",
    "stepper", "nema", "servo", "bldc", "screw", "screws", "bolt", "bolts",
    "nut", "nuts", "insert", "tnut", "heatset", "bearing", "bearings",
    "connector", "connectors", "jst", "usb", "din", "rail", "mgn",
    "leadscrew", "belt", "pulley", "gt2",
}
GENERIC_PROJECT_WORDS = {
    "case", "mount", "mounts", "holder", "bracket", "adapter", "user",
    "manual", "screen", "printed", "print", "reference", "download",
}


def is_archive(path: Path) -> bool:
    return path.suffix.lower() in ARCHIVE_SUFFIXES


def is_relevant(path: Path) -> bool:
    suffix = path.suffix.lower()
    return suffix in CAD_SUFFIXES or suffix in ARCHIVE_SUFFIXES or suffix in DOC_SUFFIXES


def sha256_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def tokenize(text: str) -> set[str]:
    value = str(text)
    value = re.sub(r"([a-z])([A-Z])", r"\1 \2", value)
    value = re.sub(r"[_\-./]+", " ", value)
    tokens = {
        token for token in re.findall(r"[a-z0-9]+", value.lower())
        if len(token) >= 2 and token not in STOPWORDS
    }
    lowered = value.lower()
    for match in re.finditer(r"\b(\d{2,3})\s*(?:mm|x)\b", lowered):
        tokens.add(f"{match.group(1)}mm")
    if re.search(r"\b120\s*x\s*120\b", lowered):
        tokens.add("120mm")
    return tokens


def part_category(tokens: set[str]) -> str | None:
    for category, words in PART_CATEGORIES.items():
        if tokens & words:
            return category
    return None


def category_path(
    category: str | None, tokens: set[str], fallback: set[str] | None = None
) -> str:
    if category == "fans":
        dims = sorted(token for token in tokens if re.fullmatch(r"\d{2,3}mm", token))
        if not dims and fallback:
            dims = sorted(token for token in fallback if re.fullmatch(r"\d{2,3}mm", token))
        return "fans/" + dims[0] if dims else "fans"
    return category or "misc"


def slugify(value: str) -> str:
    value = re.sub(r"\.(zip|rar|7z|stl|step|stp|f3d|f3z|3mf|obj|iges|igs|pdf|sldprt|sldasm)$", "", value, flags=re.I)
    value = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return value or "item"


def human_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def short_path(path: str | Path) -> str:
    text = str(path)
    home = str(Path.home())
    if text.startswith(home + "/"):
        return "~/" + text[len(home) + 1:]
    match = re.match(r"^/run/media/[^/]+/[0-9a-f-]{36}/(.*)$", text)
    if match:
        return "…/" + match.group(1)
    return text


def walk_files(root: Path, max_depth: int = 4, max_files: int = 4000) -> list[Path]:
    found: list[Path] = []
    root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        try:
            depth = len(current.relative_to(root).parts)
        except ValueError:
            depth = 0
        dirnames[:] = [
            name for name in dirnames
            if name not in SKIP_DIRS and not name.startswith(".")
        ]
        if depth >= max_depth:
            dirnames[:] = []
        for name in filenames:
            if name.startswith("."):
                continue
            found.append(current / name)
            if len(found) >= max_files:
                return found
    return found


def walk_dirs(root: Path, max_depth: int = 4) -> list[Path]:
    found: list[Path] = []
    root = root.resolve()
    for dirpath, dirnames, _ in os.walk(root):
        current = Path(dirpath)
        try:
            depth = len(current.relative_to(root).parts)
        except ValueError:
            depth = 0
        dirnames[:] = [
            name for name in dirnames
            if name not in SKIP_DIRS and not name.startswith(".")
        ]
        if depth >= max_depth:
            dirnames[:] = []
        for name in dirnames:
            found.append(current / name)
    return found


def document_names(payload: bytes) -> set[str]:
    try:
        data = json.loads(payload.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return set()
    names: set[str] = set()

    def visit(node: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {"name", "file", "title", "label", "source"} and isinstance(value, str):
                    names.add(value)
                else:
                    visit(value, depth + 1)
        elif isinstance(node, list):
            for value in node[:200]:
                visit(value, depth + 1)

    visit(data)
    return names


def inspect_archive(path: Path, hash_members: bool = True) -> tuple[list[dict[str, Any]], set[str]]:
    members: list[dict[str, Any]] = []
    names: set[str] = set()
    if not zipfile.is_zipfile(path):
        return members, names
    try:
        with zipfile.ZipFile(path) as archive:
            infos = [info for info in archive.infolist() if not info.is_dir()][:600]
            for info in infos:
                member = {"name": info.filename, "size": info.file_size, "sha": None}
                names.add(info.filename)
                if hash_members and info.file_size <= HASH_LIMIT:
                    try:
                        digest = hashlib.sha256()
                        with archive.open(info) as handle:
                            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                                digest.update(chunk)
                        member["sha"] = digest.hexdigest()
                    except (OSError, RuntimeError):
                        pass
                members.append(member)
                if info.filename == "document.json" and info.file_size < 15 * 1024 * 1024:
                    try:
                        names |= document_names(archive.read(info))
                    except (OSError, RuntimeError):
                        pass
    except (OSError, zipfile.BadZipFile):
        pass
    return members, names


def build_context(
    project_paths: list[Path],
    card: dict[str, Any] | None,
    extra_context: list[str],
    libraries: list[dict[str, Any]],
) -> dict[str, Any]:
    context: dict[str, Any] = {
        "paths": [str(path) for path in project_paths],
        "tokens": set(),
        "project_tokens": set(),
        "context_tokens": set(),
        "file_keys": {},
        "library_keys": {},
        "hashes": {},
        "dirs": set(),
        "libraries": libraries,
    }

    for path in project_paths:
        root = path.resolve()
        for part in root.parts:
            context["tokens"] |= tokenize(part)
        context["dirs"].add(root.name.lower())
        # Immediate siblings catch an archive whose extracted folder lives next door.
        try:
            for sibling in root.parent.iterdir():
                if sibling.is_dir():
                    context["dirs"].add(sibling.name.lower())
        except OSError:
            pass

        for directory in walk_dirs(root, max_depth=4):
            context["tokens"] |= tokenize(directory.name)
            context["dirs"].add(directory.name.lower())

        files = walk_files(root, max_depth=4, max_files=4000)
        hashed_bytes = 0
        for file in files:
            try:
                size = file.stat().st_size
            except OSError:
                continue
            rel = file.relative_to(root)
            context["file_keys"][(file.name.lower(), size)] = str(rel)
            context["tokens"] |= tokenize(file.name)
            if is_archive(file) and size <= ARCHIVE_LIMIT:
                members, names = inspect_archive(file)
                context["tokens"] |= tokenize(" ".join(name for name in names))
                for member in members:
                    if member["sha"]:
                        context["hashes"].setdefault(
                            member["sha"], f"{file.name}:{member['name']}"
                        )
            elif size <= HASH_LIMIT and hashed_bytes + size <= 150 * 1024 * 1024:
                digest = sha256_file(file)
                if digest:
                    context["hashes"][digest] = str(rel)
                    hashed_bytes += size

    if card:
        context["tokens"] |= tokenize(" ".join([
            card.get("name", ""), card.get("summary", ""),
            card.get("family", "") or "", " ".join(card.get("tags") or []),
            card.get("notes", ""),
        ]))

    for text in extra_context:
        context["context_tokens"] |= tokenize(text)

    for library in libraries:
        library_path = Path(library["path"]).expanduser()
        if not library_path.is_dir():
            continue
        for file in walk_files(library_path, max_depth=3, max_files=2500):
            try:
                size = file.stat().st_size
            except OSError:
                continue
            context["library_keys"][(file.name.lower(), size)] = str(file)

    context["project_tokens"] = {
        token for token in context["tokens"]
        if token not in GENERIC_PART_WORDS
        and token not in STOPWORDS
        and token not in GENERIC_PROJECT_WORDS
        and not re.fullmatch(r"\d+", token)
        and not re.fullmatch(r"\d{2,3}mm", token)
    }
    context["tokens"] |= context["context_tokens"]
    return context


def scan_downloads(root: Path, cutoff: dt.datetime) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        entries = list(os.scandir(root))
    except OSError:
        return items

    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            stat = entry.stat()
        except OSError:
            continue
        if stat.st_mtime < cutoff.timestamp():
            continue

        item: dict[str, Any] = {
            "name": entry.name,
            "path": entry.path,
            "kind": "file",
            "size": stat.st_size,
            "mtime": stat.st_mtime,
            "files": [],
            "members": [],
            "doc_names": set(),
            "tokens": set(),
            "suffix": Path(entry.name).suffix.lower(),
        }

        if entry.is_file():
            suffix = item["suffix"]
            if suffix in IGNORED_SUFFIXES or not is_relevant(Path(entry.name)):
                continue
            item["files"].append({"name": entry.name, "size": stat.st_size, "sha": None})
            if stat.st_size <= HASH_LIMIT:
                item["files"][0]["sha"] = sha256_file(Path(entry.path))
            if suffix in ARCHIVE_SUFFIXES:
                members, names = inspect_archive(
                    Path(entry.path), hash_members=stat.st_size <= 20 * 1024 * 1024
                )
                item["members"] = members
                item["doc_names"] = names
        elif entry.is_dir():
            files = [
                file for file in walk_files(Path(entry.path), max_depth=3, max_files=1200)
                if is_relevant(file)
            ]
            if not files:
                continue
            item["kind"] = "dir"
            item["size"] = sum(file.stat().st_size for file in files if file.is_file())
            for file in files[:400]:
                try:
                    size = file.stat().st_size
                except OSError:
                    continue
                item["files"].append({"name": file.name, "size": size, "sha": None})
            if item["size"] <= HASH_LIMIT:
                for file in files:
                    if file.stat().st_size <= HASH_LIMIT:
                        for record in item["files"]:
                            if record["name"] == file.name and record["sha"] is None:
                                record["sha"] = sha256_file(file)
                                break
        else:
            continue

        item["tokens"] = tokenize(entry.name)
        for record in item["files"]:
            item["tokens"] |= tokenize(record["name"])
        for member in item["members"]:
            item["tokens"] |= tokenize(member["name"])
        item["tokens"] |= tokenize(" ".join(item["doc_names"]))
        items.append(item)

    items.sort(key=lambda item: item["mtime"], reverse=True)
    return items


def classify(item: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    duplicates: list[dict[str, str]] = []
    checked: set[str] = set()

    def add_duplicate(kind: str, label: str) -> None:
        key = f"{kind}:{label}"
        if key in checked:
            return
        checked.add(key)
        duplicates.append({"kind": kind, "label": label})

    for record in item["files"] + item["members"]:
        digest = record.get("sha")
        if digest and digest in context["hashes"]:
            add_duplicate("embedded", context["hashes"][digest])
        key = (record["name"].lower(), record["size"])
        if key in context["file_keys"]:
            add_duplicate("same", context["file_keys"][key])
        if key in context["library_keys"]:
            add_duplicate("library", context["library_keys"][key])

    stem = slugify(item["name"])
    if stem and stem in context["dirs"]:
        add_duplicate("extracted", stem)

    category = part_category(item["tokens"])
    project_matches = sorted(item["tokens"] & context["project_tokens"])
    context_matches = sorted(item["tokens"] & context["context_tokens"])
    if duplicates:
        disposition = "duplicate"
    elif project_matches:
        disposition = "project"
    elif category:
        disposition = "library"
    else:
        disposition = "ignore"

    return {
        "disposition": disposition,
        "category": category,
        "project_matches": project_matches,
        "context_matches": context_matches,
        "duplicates": duplicates,
        "library_hint": category is not None and not project_matches and category != "boards",
    }


def run_intake(
    downloads: Path,
    project_paths: list[Path],
    card: dict[str, Any] | None,
    context_text: list[str],
    libraries: list[dict[str, Any]],
    days: int,
    since: str | None,
) -> dict[str, Any]:
    if since:
        cutoff = dt.datetime.combine(dt.date.fromisoformat(since), dt.time.min)
    else:
        cutoff = dt.datetime.now() - dt.timedelta(days=days)

    context = build_context(project_paths, card, context_text, libraries)
    items = scan_downloads(downloads, cutoff)
    for item in items:
        item.update(classify(item, context))

    # The same release often arrives as both an extracted folder and a zip.
    by_stem: dict[str, dict[str, Any]] = {}
    for item in items:
        stem = slugify(item["name"])
        if stem in by_stem:
            item["twin"] = by_stem[stem]["name"]
            by_stem[stem]["twin"] = item["name"]
        else:
            by_stem[stem] = item

    library = next(
        (entry for entry in libraries if entry.get("writable")),
        libraries[0] if libraries else None,
    )
    project_root = project_paths[0] if project_paths else None
    for item in items:
        suggestion = None
        if item["disposition"] == "project" and project_root:
            suggestion = {
                "action": "copy",
                "target": str(project_root / "reference" / slugify(item["name"])),
                "reason": "project-specific reference",
            }
        elif item["disposition"] == "library" and library:
            suggestion = {
                "action": "copy",
                "target": str(
                    Path(library["path"]) / category_path(
                        item["category"], item["tokens"], context["context_tokens"]
                    ) / slugify(item["name"])
                ),
                "reason": f"reusable {item['category']} part",
            }
        elif item["disposition"] == "duplicate":
            suggestion = {"action": "none", "target": None, "reason": "already present"}
        if item["library_hint"] and library:
            item["library_target"] = str(
                Path(library["path"]) / category_path(
                    item["category"], item["tokens"], context["context_tokens"]
                ) / slugify(item["name"])
            )
        item["suggestion"] = suggestion

    return {
        "generated_at": dt.date.today().isoformat(),
        "window": {"days": days, "since": since, "cutoff": cutoff.isoformat(timespec="minutes")},
        "downloads": str(downloads),
        "project": {
            "paths": [str(path) for path in project_paths],
            "name": project_paths[0].name if project_paths else None,
            "card": card.get("id") if card else None,
        },
        "libraries": [
            {"name": entry.get("name"), "path": str(entry.get("path"))}
            for entry in libraries
        ],
        "items": items,
    }


def format_report(report: dict[str, Any]) -> str:
    lines = [f"# Downloads intake — {report['generated_at']}", ""]
    project = report["project"]
    if project["name"]:
        lines.append(f"Project: **{project['name']}** · `{short_path(project['paths'][0])}`")
    lines.append(
        f"Window: {report['window']['days']} days · Downloads `{short_path(report['downloads'])}`"
    )
    if report["libraries"]:
        lines.append("Libraries: " + ", ".join(f"`{entry['name']}`" for entry in report["libraries"]))
    lines.append("")

    groups = {
        "project": ("Likely project-specific", []),
        "library": ("Library candidates", []),
        "duplicate": ("Already in the project or library", []),
        "unclear": ("Needs a look", []),
        "ignore": ("Ignored", []),
    }
    for item in report["items"]:
        groups.setdefault(item["disposition"], ("Other", []))[1].append(item)

    for disposition in ("project", "library", "duplicate", "unclear"):
        title, items = groups[disposition]
        if not items:
            continue
        lines.append(f"## {title}")
        lines.append("")
        for item in items:
            size = human_bytes(item["size"])
            stamp = dt.datetime.fromtimestamp(item["mtime"]).strftime("%Y-%m-%d %H:%M")
            lines.append(f"- **{item['name']}** — {size} · {stamp}")
            evidence = []
            if item["project_matches"]:
                evidence.append("project tokens: " + ", ".join(f"`{token}`" for token in item["project_matches"][:5]))
            if item["category"]:
                evidence.append(f"part type: `{item['category']}`")
            if item.get("context_matches"):
                evidence.append("session context: " + ", ".join(f"`{token}`" for token in item["context_matches"][:4]))
            for duplicate in item["duplicates"]:
                evidence.append(f"{duplicate['kind']}: `{duplicate['label']}`")
            if item.get("twin"):
                evidence.append(f"same set as `{item['twin']}`")
            if evidence:
                lines.append("  - " + " · ".join(evidence))
            suggestion = item.get("suggestion")
            if suggestion and suggestion.get("target"):
                lines.append(f"  - suggest `{suggestion['action']}` → `{short_path(suggestion['target'])}`")
            elif disposition == "duplicate" and item.get("library_target"):
                lines.append(
                    f"  - no copy needed · library hint `{short_path(item['library_target'])}`"
                )
            elif disposition == "duplicate":
                lines.append("  - no copy needed")
        lines.append("")

    ignored = len(groups["ignore"][1])
    if ignored:
        lines.append(f"{ignored} item(s) ignored: no project token, no part category, or not a CAD/document type.")
        lines.append("")
    return "\n".join(lines)
