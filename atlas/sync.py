"""Hand a project to another device through Syncthing.

The Atlas server and the Syncthing daemon run on the same machine, so the
"copy to this device" button pressed in a browser somewhere else on the network
can change the daemon's configuration directly: the project becomes a
send-only folder offered to the device that asked for it, and Syncthing moves
the bytes from then on. Atlas itself copies nothing, which is why the copy keeps
up to date after the page is closed.

The daemon is the source of truth. Nothing is written into ``project.ui.yml``,
so a share removed outside Atlas simply disappears from the panel.

Configuration lives under ``"syncthing"`` in ``config.json``; the GUI address
and API key are read from the daemon's own ``config.xml`` when they are absent.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterable

from .store import AtlasError

DEFAULT_GUI = "http://127.0.0.1:8384"
FOLDER_PREFIX = "atlas-"

# A Syncthing device ID is base32, eight groups of seven characters.
DEVICE_ID = re.compile(r"^[A-Z2-7]{7}(?:-[A-Z2-7]{7}){7}$")

# Build output and local environments never make sense on the other device:
# they are large, rebuilt in place, and different per machine.
DEFAULT_IGNORE = [
    "// Project Atlas: build output and local environments stay on the PC",
    "node_modules",
    ".venv*",
    "__pycache__",
    "*.pyc",
    ".pytest_cache",
    ".mypy_cache",
    ".direnv",
    ".DS_Store",
]

CONFIG_CANDIDATES = (
    "~/.local/state/syncthing/config.xml",
    "~/.config/syncthing/config.xml",
    "~/.stfolder/config.xml",
)


class SyncError(AtlasError):
    """A Syncthing problem with a message worth showing verbatim."""


# -- discovery ---------------------------------------------------------------


def _config_candidates() -> list[Path]:
    paths = [Path(os.path.expanduser(item)) for item in CONFIG_CANDIDATES]
    home = os.environ.get("STHOMEDIR")
    if home:
        paths.insert(0, Path(home) / "config.xml")
    return paths


def resolve_config_xml(settings: dict[str, Any]) -> Path | None:
    explicit = str(settings.get("config_xml") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    for candidate in _config_candidates():
        if candidate.is_file():
            return candidate
    return None


def _read_xml(path: Path) -> tuple[str | None, str | None]:
    """The GUI address and API key the daemon wrote for itself."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None, None
    gui = root.find("gui")
    if gui is None:
        return None, None
    address = (gui.findtext("address") or "").strip()
    key = (gui.findtext("apikey") or "").strip()
    return address or None, key or None


def _gui_from_address(address: str | None) -> str | None:
    if not address:
        return None
    address = address.strip()
    if "://" in address:
        return address
    host, _, port = address.rpartition(":")
    if not host or not port:
        return f"http://{address}"
    if host in ("0.0.0.0", "[::]", "::"):
        host = "127.0.0.1"
    return f"http://{host}:{port}"


def folder_id(project_id: str) -> str:
    return f"{FOLDER_PREFIX}{project_id}"


def _norm(path: str | os.PathLike[str]) -> str:
    return os.path.realpath(os.path.expanduser(str(path)))


def _short(text: str, limit: int = 200) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _address_host(address: str | None) -> str:
    """``192.0.2.58:22000`` and ``[::1]:22000`` become their host part."""
    value = (address or "").strip()
    if not value:
        return ""
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end > 0 else value
    return value.rsplit(":", 1)[0] if ":" in value else value


def _clean_device_id(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def _clean_address(value: str) -> str:
    """A host or host:port, ready to be prefixed with ``tcp://``."""
    text = str(value or "").strip()
    if not text:
        return ""
    text = re.sub(r"^[a-z]+://", "", text, flags=re.IGNORECASE).strip("/")
    if text.count(":") > 1 and not text.startswith("["):
        text = f"[{text}]"
    host, _, port = text.rpartition(":")
    if host and port.isdigit():
        return f"{host}:{port}"
    return f"{text}:22000"


def _device_label(device: dict[str, Any]) -> str:
    name = str(device.get("name") or "").strip()
    device_id = str(device.get("deviceID") or "")
    return name or device_id[:7] or "unnamed device"


def _device_entry(device_id: str) -> dict[str, Any]:
    return {"deviceID": device_id, "introducedBy": "", "encryptionPassword": ""}


def _find_device(
    devices: Iterable[dict[str, Any]], wanted: str, my_id: str
) -> dict[str, Any]:
    """Resolve a device by exact id, then by case-insensitive name."""
    wanted = str(wanted or "").strip()
    if not wanted:
        raise SyncError("no device was named")
    candidates = [item for item in devices if str(item.get("deviceID") or "") != my_id]
    for device in candidates:
        if str(device.get("deviceID") or "") == wanted:
            return device
    folded = wanted.casefold()
    for device in candidates:
        if _device_label(device).casefold() == folded:
            return device
    known = ", ".join(_device_label(item) for item in candidates) or "none"
    raise SyncError(f"no paired device is called {wanted!r} (known: {known})", 404)


# -- the daemon --------------------------------------------------------------


class Syncthing:
    """A thin client for the local daemon, plus the few decisions Atlas makes."""

    def __init__(self, config: dict[str, Any], workspace: str | None = None) -> None:
        self.settings = dict(config.get("syncthing") or {})
        self.workspace = workspace
        self._credentials: tuple[str, str] | None = None
        # Devices that announced themselves through Atlas but are not paired
        # yet. In memory on purpose: a pairing request is a moment, not state.
        self._pairing: dict[str, dict[str, Any]] = {}
        self._pairing_lock = threading.Lock()

    # -- configuration ---------------------------------------------------

    @property
    def enabled(self) -> bool:
        return bool(self.settings.get("enabled", True))

    @property
    def share_type(self) -> str:
        requested = str(self.settings.get("type") or "sendonly").strip()
        return requested if requested in ("sendonly", "sendreceive") else "sendonly"

    def ignore_patterns(self) -> list[str]:
        configured = self.settings.get("ignore")
        if configured is None:
            return list(DEFAULT_IGNORE)
        if isinstance(configured, str):
            configured = [configured]
        return [str(item) for item in configured]

    def credentials(self) -> tuple[str, str]:
        """The GUI base URL and API key, from config.json or the daemon's file."""
        if self._credentials:
            return self._credentials
        gui = str(self.settings.get("gui") or "").strip()
        key = str(self.settings.get("api_key") or "").strip()
        if not gui or not key:
            xml = resolve_config_xml(self.settings)
            xml_address, xml_key = _read_xml(xml) if xml else (None, None)
            gui = gui or _gui_from_address(xml_address) or DEFAULT_GUI
            key = key or (xml_key or "")
        gui = gui.rstrip("/")
        if not key:
            raise SyncError(
                "no Syncthing API key: set syncthing.api_key in config.json, "
                "or let Atlas read it from the daemon's config.xml",
                503,
            )
        self._credentials = (gui, key)
        return self._credentials

    def _call(
        self,
        method: str,
        path: str,
        body: Any = None,
        timeout: float = 6.0,
        gui: str | None = None,
    ) -> Any:
        base, key = self.credentials()
        base = gui or base
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            f"{base}{path}",
            data=data,
            method=method,
            headers={"X-API-Key": key, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            try:
                detail = _short(exc.read().decode("utf-8", "replace"))
            finally:
                exc.close()
            raise SyncError(
                f"Syncthing refused {method} {path} ({exc.code}): {detail}",
                502,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise SyncError(f"Syncthing is not reachable at {base}: {reason}", 503) from exc
        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SyncError(f"Syncthing sent unreadable JSON for {path}", 502) from exc

    # -- reading ---------------------------------------------------------

    def _gather(self, *paths: str, timeout: float = 3.0) -> list[Any]:
        """Read several endpoints at once, so a hung daemon costs one timeout."""
        with ThreadPoolExecutor(max_workers=len(paths)) as pool:
            futures = [pool.submit(self._call, "GET", path, None, timeout) for path in paths]
            return [future.result() for future in futures]

    def snapshot(
        self, client_ip: str | None = None, projects: Iterable[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """Everything the panel needs, or a closed shape when the daemon is down."""
        empty: dict[str, Any] = {
            "available": False,
            "devices": [],
            "shares": {},
            "pairing": self.pairing(),
        }
        if not self.enabled:
            return {**empty, "reason": "Syncthing integration is disabled in config.json"}
        try:
            status, devices, folders, connections = self._gather(
                "/rest/system/status",
                "/rest/config/devices",
                "/rest/config/folders",
                "/rest/system/connections",
            )
        except SyncError as exc:
            return {**empty, "reason": str(exc)}

        my_id = str((status or {}).get("myID") or "")
        live = (connections or {}).get("connections") or {}
        address_by_device: dict[str, str] = {}
        for device_id, connection in live.items():
            address_by_device[str(device_id)] = str((connection or {}).get("address") or "")

        ip = (client_ip or "").strip()
        here = None
        if ip and ip not in ("127.0.0.1", "::1", "localhost"):
            for device in devices or []:
                device_id = str(device.get("deviceID") or "")
                if device_id == my_id:
                    continue
                if _address_host(address_by_device.get(device_id)) == ip:
                    here = device_id
                    break

        remote_devices = []
        for device in devices or []:
            device_id = str(device.get("deviceID") or "")
            if not device_id or device_id == my_id:
                continue
            connection = live.get(device_id) or {}
            remote_devices.append(
                {
                    "id": device_id,
                    "name": _device_label(device),
                    "connected": bool(connection.get("connected")),
                    "address": address_by_device.get(device_id) or "",
                    "here": device_id == here,
                }
            )

        shares: dict[str, Any] = {}
        project_by_path = {
            _norm(Path(project["card_path"]).parent): project["id"]
            for project in (projects or [])
        }
        for folder in folders or []:
            fid = str(folder.get("id") or "")
            if not fid.startswith(FOLDER_PREFIX):
                continue
            project_id = project_by_path.get(_norm(folder.get("path") or ""))
            if not project_id:
                continue
            peers = []
            for entry in folder.get("devices") or []:
                device_id = str(entry.get("deviceID") or "")
                if not device_id or device_id == my_id:
                    continue
                peer = {"id": device_id, "name": device_id[:7]}
                for known in remote_devices:
                    if known["id"] == device_id:
                        peer = {"id": device_id, "name": known["name"]}
                        peer["connected"] = known["connected"]
                        break
                peer.update(self._peer_state(fid, device_id, peer.get("connected")))
                peers.append(peer)
            shares[project_id] = {
                "folder_id": fid,
                "label": str(folder.get("label") or ""),
                "path": str(folder.get("path") or ""),
                "type": str(folder.get("type") or ""),
                "paused": bool(folder.get("paused")),
                "devices": peers,
            }

        return {
            "available": True,
            "gui": self.credentials()[0],
            "my_id": my_id,
            "client_ip": ip,
            "here": here,
            "ignore": self.ignore_patterns(),
            "devices": remote_devices,
            "shares": shares,
            "pairing": self.pairing(),
        }

    def _peer_state(
        self, folder: str, device_id: str, connected: bool | None
    ) -> dict[str, Any]:
        """How far behind one device is, without failing the whole snapshot."""
        if not connected:
            return {"state": "offline", "completion": 0, "need_bytes": 0}
        try:
            result = self._call(
                "GET",
                f"/rest/db/completion?folder={urllib.parse.quote(folder)}"
                f"&device={urllib.parse.quote(device_id)}",
                timeout=4.0,
            )
        except SyncError:
            return {"state": "unknown", "completion": 0, "need_bytes": 0}
        result = result or {}
        completion = int(result.get("completion") or 0)
        need_bytes = int(result.get("needBytes") or 0)
        remote = str(result.get("remoteState") or "")
        if remote in ("unknown", "") and need_bytes:
            # The daemon has no state for the folder on that device yet: the
            # offer has not been accepted there.
            state = "waiting"
        elif completion >= 100 and not need_bytes:
            state = "synced"
        else:
            state = "syncing"
        return {"state": state, "completion": completion, "need_bytes": need_bytes}

    # -- pairing ---------------------------------------------------------

    def pairing(self) -> list[dict[str, Any]]:
        """Devices that announced themselves and are waiting for a decision."""
        with self._pairing_lock:
            return [dict(item) for item in self._pairing.values()]

    def _my_id(self) -> str:
        return str((self._call("GET", "/rest/system/status") or {}).get("myID") or "")

    def hello(self, device_id: str, name: str = "", address: str = "") -> dict[str, Any]:
        """A new device saying who it is.

        This changes no configuration: it only records the request so the panel
        can offer a one-click *Pair*. Dropping it costs nothing.
        """
        device_id = _clean_device_id(device_id)
        if not DEVICE_ID.match(device_id):
            raise SyncError("that does not look like a Syncthing device ID", 400)
        if device_id == self._my_id():
            raise SyncError("that is this machine's own device ID", 400)
        entry = {
            "id": device_id,
            "name": str(name or "").strip()[:64] or device_id[:7],
            "address": str(address or "").strip()[:64],
            "at": int(time.time()),
        }
        with self._pairing_lock:
            self._pairing[device_id] = entry
            while len(self._pairing) > 20:
                self._pairing.pop(next(iter(self._pairing)))
        return entry

    def dismiss(self, device_id: str) -> bool:
        device_id = _clean_device_id(device_id)
        with self._pairing_lock:
            return self._pairing.pop(device_id, None) is not None

    def pair(self, device_id: str, name: str = "", address: str = "") -> dict[str, Any]:
        """Add a device to the daemon, dialling the address it reported.

        The peer cannot always reach this machine (a firewall in the way), so
        Atlas records the address the device announced and connects outwards.
        """
        device_id = _clean_device_id(device_id)
        if not DEVICE_ID.match(device_id):
            raise SyncError("that does not look like a Syncthing device ID", 400)
        my_id = self._my_id()
        if device_id == my_id:
            raise SyncError("that is this machine's own device ID", 409)

        devices = self._call("GET", "/rest/config/devices") or []
        existing = next(
            (item for item in devices if str(item.get("deviceID") or "") == device_id), None
        )
        if existing:
            self.dismiss(device_id)
            return {"id": device_id, "name": _device_label(existing), "already": True}

        pending = self._pairing.get(device_id) or {}
        address = _clean_address(address or str(pending.get("address") or ""))
        label = str(name or pending.get("name") or device_id[:7]).strip()[:64]

        defaults = self._call("GET", "/rest/config/defaults/device") or {}
        body = {
            **defaults,
            "deviceID": device_id,
            "name": label,
            "addresses": ([f"tcp://{address}"] if address else []) + ["dynamic"],
            # The new device accepts what this one offers; Auto Accept is a
            # setting on *its* side, not here.
            "autoAcceptFolders": False,
            "paused": False,
        }
        self._call("POST", "/rest/config/devices", body)
        self.dismiss(device_id)
        return {"id": device_id, "name": label, "address": address, "already": False}

    # -- writing ---------------------------------------------------------

    def share(
        self, project: dict[str, Any], device: str, projects: Iterable[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """Offer this project's folder to a paired device as a send-only folder."""
        folder = Path(project["card_path"]).parent
        if not folder.is_dir():
            raise SyncError(f"the project folder is missing: {folder}", 409)

        my_id = str((self._call("GET", "/rest/system/status") or {}).get("myID") or "")
        devices = self._call("GET", "/rest/config/devices") or []
        target = _find_device(devices, device, my_id)

        folders = self._call("GET", "/rest/config/folders") or []
        existing = next(
            (item for item in folders if _norm(item.get("path") or "") == _norm(folder)),
            None,
        )
        warnings: list[str] = []

        if existing:
            fid = str(existing.get("id") or "")
            current = [str(entry.get("deviceID") or "") for entry in existing.get("devices") or []]
            target_id = str(target["deviceID"])
            if target_id in current:
                return {
                    "folder_id": fid,
                    "device": _device_label(target),
                    "already": True,
                    "warnings": [],
                }
            body = dict(existing)
            body["devices"] = [
                *(existing.get("devices") or []),
                _device_entry(target_id),
            ]
            self._call("PUT", f"/rest/config/folders/{urllib.parse.quote(fid)}", body)
            return {
                "folder_id": fid,
                "device": _device_label(target),
                "already": False,
                "warnings": warnings,
            }

        self._check_overlap(str(folder), folders)

        fid = folder_id(str(project["id"]))
        taken = next((item for item in folders if str(item.get("id")) == fid), None)
        if taken:
            raise SyncError(
                f"a Syncthing folder named {fid} already points at {taken.get('path')}; "
                "rename the project id or share that folder instead",
                409,
            )

        defaults = self._call("GET", "/rest/config/defaults/folder") or {}
        body = {
            **defaults,
            "id": fid,
            "label": f"Atlas: {project['name']}",
            "path": str(folder),
            "type": self.share_type,
            "devices": [_device_entry(my_id), _device_entry(str(target["deviceID"]))],
            "fsWatcherEnabled": True,
            "rescanIntervalS": int(self.settings.get("rescan_interval_s") or 3600),
            "ignorePerms": False,
            "autoNormalize": True,
            "paused": False,
        }
        self._call("PUT", f"/rest/config/folders/{urllib.parse.quote(fid)}", body)

        if (folder / ".stignore").is_file():
            # Never overwrite rules somebody wrote by hand: they may be the
            # reason this folder is shareable at all.
            warnings.append(
                "this project already had a .stignore; Atlas left its rules alone"
            )
        else:
            try:
                self._set_ignores(fid)
            except SyncError as exc:
                # The share exists and works; it just carries build output now.
                warnings.append(f"ignore patterns were not applied: {exc}")
        return {
            "folder_id": fid,
            "device": _device_label(target),
            "already": False,
            "warnings": warnings,
        }

    def _set_ignores(self, fid: str) -> None:
        patterns = self.ignore_patterns()
        if not patterns:
            return
        self._call(
            "POST",
            f"/rest/db/ignores?folder={urllib.parse.quote(fid)}",
            {"ignore": patterns},
        )

    def _drop_stignore(self, folder: Path) -> None:
        """Remove the ignore file this share created, unless someone edited it."""
        path = folder / ".stignore"
        try:
            lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError:
            return
        if lines != self.ignore_patterns():
            return
        try:
            path.unlink()
        except OSError:
            pass

    def _check_overlap(self, folder: str, folders: Iterable[dict[str, Any]]) -> None:
        """Syncthing cannot have one folder inside another, so say it plainly."""
        target = _norm(folder).rstrip(os.sep)
        for item in folders:
            other = _norm(item.get("path") or "").rstrip(os.sep)
            if not other or other == target:
                continue
            if target.startswith(other + os.sep):
                raise SyncError(
                    f"{folder} is inside the shared folder "
                    f"{item.get('label') or item.get('id')} ({other}); "
                    "share the parent instead",
                    409,
                )
            if other.startswith(target + os.sep):
                raise SyncError(
                    f"{folder} contains the shared folder "
                    f"{item.get('label') or item.get('id')} ({other}); "
                    "unshare that folder first",
                    409,
                )

    def unshare(self, project: dict[str, Any]) -> dict[str, Any]:
        """Stop offering this project's folder to every device."""
        folder = Path(project["card_path"]).parent
        folders = self._call("GET", "/rest/config/folders") or []
        existing = next(
            (item for item in folders if _norm(item.get("path") or "") == _norm(folder)),
            None,
        )
        if not existing:
            raise SyncError("this project is not shared through Syncthing", 404)
        fid = str(existing.get("id") or "")
        self._call("DELETE", f"/rest/config/folders/{urllib.parse.quote(fid)}")
        self._drop_stignore(folder)
        return {"folder_id": fid}
