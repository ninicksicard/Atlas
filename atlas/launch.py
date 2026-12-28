"""Card-declared launch buttons for Project Atlas.

A button is a small, declarative recipe stored under ``launch:`` in a project
sidecar (``project.ui.yml``, or ``project.yml`` as a fallback). Atlas executes
exactly the recorded recipe; it never builds a command from click-time input.

Three kinds are supported:

``command``
    Run ``argv`` on the Atlas host, detached, in ``cwd`` (default: the project
    folder). An optional ``url`` is returned so the browser can open it.
``open``
    Open one or more files with ``app``, or with the desktop default handler
    when only one file is given.
``url``
    Open a URL in the browser that clicked the button.

There is no shell: argv is passed to :mod:`subprocess` as a list. This module is
used by the store (normalisation and card payload), ``atlasctl launch``
(validation and writing), and the HTTP server (execution).
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

MAX_BUTTONS = 8
MAX_ARGUMENTS = 64
MAX_PATHS = 64
MAX_LABEL = 60
MAX_NOTE = 240

KINDS = ("command", "open", "url")

_COMMON_FIELDS = {"label", "kind", "note"}
_KIND_FIELDS = {
    "command": {"argv", "cwd", "url"},
    "open": {"app", "paths"},
    "url": {"url"},
}
_DEFAULT_LABELS = {"command": "Launch", "open": "Open", "url": "Open link"}


class LaunchError(Exception):
    """A launch button is malformed or cannot be executed."""


def _text(value: Any, field: str, limit: int) -> str:
    """Return a trimmed, single-line string or raise :class:`LaunchError`."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise LaunchError(f"{field} must be text")
    text = value.strip()
    if len(text) > limit:
        raise LaunchError(f"{field} is longer than {limit} characters")
    if any(character in text for character in "\r\n\x00"):
        raise LaunchError(f"{field} must be one line without NUL bytes")
    return text


def _text_list(value: Any, field: str, limit: int) -> list[str]:
    """Return a non-empty list of strings without altering their spacing."""
    if not isinstance(value, list):
        raise LaunchError(f"{field} must be a list of strings")
    if not value:
        raise LaunchError(f"{field} needs at least one entry")
    if len(value) > limit:
        raise LaunchError(f"{field} has more than {limit} entries")
    items: list[str] = []
    for entry in value:
        if not isinstance(entry, str):
            raise LaunchError(f"{field} must contain strings only")
        if not entry:
            raise LaunchError(f"{field} contains an empty entry")
        if "\x00" in entry:
            raise LaunchError(f"{field} contains a NUL byte")
        items.append(entry)
    return items


def _url(value: Any) -> str:
    """Validate an HTTP(S) URL or a root-relative path."""
    text = _text(value, "url", 2048)
    if not text:
        raise LaunchError("url is required")
    if text.startswith("/") and not text.startswith("//"):
        return text
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise LaunchError("url must be http(s) or an absolute path starting with /")
    if parsed.username or parsed.password:
        raise LaunchError("url must not contain credentials")
    return text


def _normalize_button(raw: Any, index: int) -> dict[str, Any]:
    """Normalise one raw button mapping."""
    if not isinstance(raw, Mapping):
        raise LaunchError(f"launch button {index + 1} must be a mapping")
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind.strip().lower() not in KINDS:
        raise LaunchError(
            f"launch button {index + 1} needs kind: one of {', '.join(KINDS)}"
        )
    kind = kind.strip().lower()
    unknown = {
        str(key) for key in raw
        if str(key) not in _COMMON_FIELDS | _KIND_FIELDS[kind]
    }
    if unknown:
        raise LaunchError(
            f"launch button {index + 1} has unknown field(s): {', '.join(sorted(unknown))}"
        )

    label = _text(raw.get("label"), "label", MAX_LABEL) or _DEFAULT_LABELS[kind]
    note = _text(raw.get("note"), "note", MAX_NOTE)
    button: dict[str, Any] = {"label": label, "kind": kind}

    if kind == "command":
        button["argv"] = _text_list(raw.get("argv"), "argv", MAX_ARGUMENTS)
        cwd = _text(raw.get("cwd"), "cwd", 2048)
        if cwd and cwd != ".":
            button["cwd"] = cwd
        if raw.get("url") is not None:
            button["url"] = _url(raw["url"])
    elif kind == "open":
        button["paths"] = _text_list(raw.get("paths"), "paths", MAX_PATHS)
        app = _text(raw.get("app"), "app", 2048)
        if app:
            button["app"] = app
    else:
        button["url"] = _url(raw.get("url"))

    if note:
        button["note"] = note
    return button


def normalize(raw: Any) -> list[dict[str, Any]]:
    """Return the card's ``launch`` field as a canonical list of buttons.

    Args:
        raw: ``None``, one button mapping, or a list of button mappings as read
            from YAML.

    Returns:
        Canonical button mappings, ordered as written. Empty when ``raw`` is
        ``None`` or empty.

    Raises:
        LaunchError: If the value is not a mapping/list, has an unknown kind,
            a missing required field, or an unknown field.

    Examples:
        >>> normalize({"kind": "url", "url": "https://example.com"})[0]["label"]
        'Open link'
    """
    if raw is None:
        return []
    if isinstance(raw, Mapping):
        items: list[Any] = [raw]
    elif isinstance(raw, list):
        items = raw
    else:
        raise LaunchError("launch must be a mapping or a list of mappings")
    if len(items) > MAX_BUTTONS:
        raise LaunchError(f"a card can hold at most {MAX_BUTTONS} launch buttons")
    return [_normalize_button(item, index) for index, item in enumerate(items)]


def describe(button: Mapping[str, Any]) -> str:
    """Return a short, copy-pasteable description of what a button does.

    Args:
        button: A normalised button mapping.

    Returns:
        A one-line command, open command, or URL, suitable for a tooltip or a
        review brief.
    """
    kind = str(button.get("kind") or "")
    if kind == "command":
        parts = shlex.join([str(argument) for argument in button.get("argv") or []])
        cwd = str(button.get("cwd") or "")
        if cwd and cwd != ".":
            parts += f" · in {cwd}"
        if button.get("url"):
            parts += f" · opens {button['url']}"
        return parts
    if kind == "open":
        app = str(button.get("app") or "xdg-open")
        return shlex.join([app, *[str(path) for path in button.get("paths") or []]])
    return str(button.get("url") or "")


def _resolve_cwd(raw: Any, base: Path) -> Path:
    """Resolve ``cwd`` and require it to stay inside the project folder."""
    text = str(raw or ".").strip() or "."
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise LaunchError(f"cwd does not exist: {text}") from exc
    if not resolved.is_dir():
        raise LaunchError(f"cwd is not a folder: {text}")
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise LaunchError(f"cwd must stay inside the project folder: {text}") from exc
    return resolved


def _resolve_path(raw: str, base: Path) -> Path:
    """Resolve a file path relative to the project folder and require it exists."""
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        return candidate.resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise LaunchError(f"file does not exist: {raw}") from exc


def _resolve_program(raw: str, cwd: Path) -> str:
    """Resolve a program from ``cwd`` or ``PATH`` and require it is executable."""
    explicit = (
        os.sep in raw
        or (os.altsep is not None and os.altsep in raw)
        or raw.startswith((".", "~"))
    )
    if explicit:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = cwd / candidate
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, ValueError) as exc:
            raise LaunchError(f"program does not exist: {raw}") from exc
        if not resolved.is_file():
            raise LaunchError(f"program is not a file: {raw}")
        if not os.access(resolved, os.X_OK):
            raise LaunchError(f"program is not executable: {raw}")
        return str(resolved)
    found = shutil.which(raw)
    if not found:
        raise LaunchError(f"program not found on PATH: {raw} (use an absolute path)")
    return found


def resolve(button: Mapping[str, Any], folder: Path) -> dict[str, Any]:
    """Resolve one button into the exact argv and working directory to run.

    Args:
        button: A button mapping, normally from :func:`normalize`.
        folder: The project folder used as the base for relative paths.

    Returns:
        A mapping with ``kind``, ``argv`` (``None`` for a URL-only button),
        ``cwd`` (``None`` for a URL-only button) and ``url``.

    Raises:
        LaunchError: If a path, program, working directory or URL is invalid.
    """
    kind = str(button.get("kind") or "")
    base = Path(folder).resolve()
    if kind == "url":
        return {
            "kind": kind,
            "argv": None,
            "cwd": None,
            "url": _url(button.get("url")),
        }
    if kind == "command":
        cwd = _resolve_cwd(button.get("cwd"), base)
        argv = [str(argument) for argument in button.get("argv") or []]
        if not argv:
            raise LaunchError("argv is required")
        argv[0] = _resolve_program(argv[0], cwd)
        return {
            "kind": kind,
            "argv": argv,
            "cwd": str(cwd),
            "url": _url(button["url"]) if button.get("url") else None,
        }
    if kind == "open":
        paths = [_resolve_path(str(path), base) for path in button.get("paths") or []]
        app = str(button.get("app") or "").strip()
        if app:
            program = _resolve_program(app, base)
        else:
            if len(paths) != 1:
                raise LaunchError("opening several files needs an app")
            found = shutil.which("xdg-open")
            if not found:
                raise LaunchError("xdg-open is not installed; set app explicitly")
            program = found
        return {
            "kind": kind,
            "argv": [program, *[str(path) for path in paths]],
            "cwd": str(base),
            "url": None,
        }
    raise LaunchError(f"unknown launch kind: {kind!r}")


def validate(buttons: Sequence[Mapping[str, Any]], folder: Path) -> None:
    """Resolve every button, reporting the first problem with its label.

    Args:
        buttons: Normalised button mappings.
        folder: The project folder.

    Returns:
        None.

    Raises:
        LaunchError: If any button cannot be resolved.
    """
    for index, button in enumerate(buttons, start=1):
        label = str(button.get("label") or f"button {index}")
        try:
            resolve(button, folder)
        except LaunchError as exc:
            raise LaunchError(f"{label}: {exc}") from exc


def inspect(buttons: Sequence[Mapping[str, Any]], folder: Path) -> list[dict[str, Any]]:
    """Report each button's resolved command without raising on a bad one.

    Args:
        buttons: Normalised button mappings.
        folder: The project folder.

    Returns:
        One report mapping per button with ``ok``, ``problem``, ``command`` and
        ``cwd``. This is what ``atlasctl launch show`` prints.
    """
    report: list[dict[str, Any]] = []
    for index, button in enumerate(buttons):
        item: dict[str, Any] = {
            "index": index,
            "label": str(button.get("label") or ""),
            "kind": str(button.get("kind") or ""),
            "detail": describe(button),
            "note": str(button.get("note") or ""),
            "ok": True,
            "command": [],
            "cwd": "",
            "url": str(button.get("url") or ""),
            "problem": "",
        }
        try:
            plan = resolve(button, folder)
        except LaunchError as exc:
            item["ok"] = False
            item["problem"] = str(exc)
        else:
            item["command"] = list(plan.get("argv") or [])
            item["cwd"] = str(plan.get("cwd") or "")
            item["url"] = str(plan.get("url") or item["url"])
        report.append(item)
    return report


def _log_tail(path: Path, start: int = 0) -> str:
    """Return the last part of a log written after ``start``."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            handle.seek(max(0, start))
            text = handle.read().strip()
    except OSError:
        return ""
    return text[-800:]


def execute(project: Mapping[str, Any], index: int, log_dir: Path) -> dict[str, Any]:
    """Run one of a project's launch buttons.

    Args:
        project: A project payload from :class:`atlas.store.Atlas`, including
            ``card_path`` and the normalised ``launch`` list.
        index: Zero-based button index from the card.
        log_dir: Folder for ``<project-id>.log``; created when missing.

    Returns:
        ``ok``, ``label``, ``kind``, ``detail``, ``url``, ``pid`` (``None`` for
        a URL-only button) and ``log`` (``None`` for a URL-only button).

    Raises:
        LaunchError: If the card has no such button, it resolves to a bad
            command, the log cannot be written, the process cannot start, or it
            exits non-zero immediately.
    """
    buttons = project.get("launch") or []
    if not isinstance(buttons, list) or not buttons:
        raise LaunchError("this card has no launch button")
    if index < 0 or index >= len(buttons):
        raise LaunchError(f"launch button {index + 1} does not exist")
    card_path = str(project.get("card_path") or "")
    if not card_path:
        raise LaunchError("the project has no card path")
    button = buttons[index]
    folder = Path(card_path).parent
    plan = resolve(button, folder)

    result: dict[str, Any] = {
        "ok": True,
        "index": index,
        "label": str(button.get("label") or ""),
        "kind": str(button.get("kind") or ""),
        "detail": describe(button),
        "url": plan.get("url") or (str(button.get("url") or "") or None),
        "pid": None,
        "log": None,
    }
    if plan["kind"] == "url":
        return result
    if plan["kind"] == "open" and not (
        os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        or os.environ.get("DISPLAY")
        or os.environ.get("WAYLAND_DISPLAY")
    ):
        raise LaunchError(
            "no desktop session is available; start Atlas from the desktop "
            "or use a command button"
        )

    log_dir = Path(log_dir)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LaunchError(f"cannot create the launch log folder: {exc}") from exc
    log_name = re.sub(
        r"[^a-z0-9]+", "-", str(project.get("id") or "project").lower()
    ).strip("-") or "project"
    log_path = log_dir / f"{log_name}.log"
    start = log_path.stat().st_size if log_path.exists() else 0
    try:
        log = log_path.open("a", encoding="utf-8")
    except OSError as exc:
        raise LaunchError(f"cannot write the launch log: {exc}") from exc
    try:
        log.write(
            f"\n=== {dt.datetime.now(tz=dt.timezone.utc).isoformat(timespec='seconds')} "
            f"{result['label']} ===\n"
        )
        log.write(f"$ {shlex.join(plan['argv'])}\n")
        log.flush()
        try:
            process = subprocess.Popen(
                plan["argv"],
                cwd=plan.get("cwd") or str(folder),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            raise LaunchError(f"cannot start {plan['argv'][0]}: {exc}") from exc
    finally:
        log.close()

    result["pid"] = process.pid
    result["log"] = str(log_path)
    time.sleep(0.15)
    status = process.poll()
    if status is not None and status != 0:
        tail = _log_tail(log_path, start)
        raise LaunchError(
            f"{result['label']} exited with status {status}"
            + (f": {tail}" if tail else "")
        )
    # Reap the child when it exits; a GUI app or a server may outlive the
    # request by hours, so this cannot block the HTTP handler.
    threading.Thread(target=process.wait, daemon=True).start()
    return result
