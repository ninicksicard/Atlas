"""Relaunching the Atlas server from inside itself.

The web UI can ask the running process to hand over to a fresh one. Two modes,
picked at startup:

* **systemd** — when the process runs inside a user unit (``INVOCATION_ID`` is
  set and the cgroup names a ``.service``), ask systemd to restart that unit.
  systemd stops this process and starts the new one, so nothing escapes the
  unit's cgroup.
* **detached re-exec** — otherwise spawn a small shell that waits for this pid
  to disappear, then execs the same command line. It runs in its own session, so
  it outlives the terminal, the job or the harness that started the old server.

Both paths answer the HTTP request first: the caller stops serving only after
the response is on the wire, and the replacement waits for the old pid before it
binds the port.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LOG_ROTATE_BYTES = 2 * 1024 * 1024
UNIT = re.compile(r"/(?P<name>[^/]+\.service)(?:/|$)")
# systemd's per-user manager is a service in every user cgroup; it is never the
# unit an application was started from.
USER_MANAGER = re.compile(r"^user@\d+\.service$")

DELAY = "sleep 0.4\n"

# sh -c script: give the response time to flush, then wait for the old pid to
# vanish (max 3s — it exits in well under a second; the cap is only there for a
# process nobody reaped, which keeps the pid alive as a zombie). $1 is the pid,
# $@ after shift is the argv.
HANDOVER = (
    DELAY
    + "i=0\n"
    'while kill -0 "$1" 2>/dev/null && [ "$i" -lt 15 ]; do sleep 0.2; i=$((i + 1)); done\n'
    "shift\n"
    "exec \"$@\"\n"
)

# systemd stops this unit and starts it again; nothing to wait for.
RESTART_UNIT = DELAY + "exec \"$@\"\n"

# PID 1 names that outlive the process they supervise. Anything else (bwrap, a
# shell, python itself in a container) tears its whole namespace down when the
# last pid it knows about exits, taking the replacement with it.
SUPERVISORS = {
    "systemd", "init", "tini", "dumb-init", "catatonit", "s6-svscan",
    "runit", "openrc-init", "launchd",
}


@dataclass
class RelaunchPlan:
    mode: str
    command: list[str]
    cwd: str
    env: dict[str, str]
    log_file: str | None
    pid: int
    unit: str | None = None
    reason: str | None = None
    argv: list[str] = field(default_factory=list)

    def describe(self) -> dict[str, Any]:
        """What the UI and the API may know: no environment, no token."""
        return {
            "mode": self.mode,
            "unit": self.unit,
            "log_file": self.log_file,
            "pid": self.pid,
            "reason": self.reason,
        }


def pid1_name() -> str:
    try:
        return Path("/proc/1/comm").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def sandbox_reason(pid1: str | None = None) -> str | None:
    name = pid1_name() if pid1 is None else pid1
    if name and name not in SUPERVISORS:
        return (
            f"This server runs inside a sandbox (PID 1 is {name}), so a replacement "
            "process would die together with it. Start Atlas from a terminal or a "
            "systemd user unit and Relaunch works."
        )
    return None


def unit_name(cgroup_text: str | None) -> str | None:
    """The innermost ``.service`` in a cgroup path, not the user manager."""
    matches = [name for name in UNIT.findall(cgroup_text or "") if not USER_MANAGER.match(name)]
    return matches[-1] if matches else None


def unit_scope(cgroup_text: str | None) -> str:
    text = cgroup_text or ""
    return "user" if "/user.slice/" in text or re.search(r"/user@\d+\.service", text) else "system"


def _read_cgroup() -> str:
    try:
        return Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except OSError:
        return ""


def _log_candidates(config: dict[str, Any], workspace: str | None, pid: int) -> list[Path]:
    settings = config.get("server") or {}
    candidates: list[Path] = []
    if settings.get("log_file"):
        candidates.append(Path(str(settings["log_file"])).expanduser())

    # Reuse the file this process already logs to when it is a regular file
    # (``python3 app.py >> .atlas-work/atlas-server.log``), so a relaunch keeps
    # writing to the same place the user is watching.
    try:
        target = os.readlink(f"/proc/{pid}/fd/1")
        if target.startswith("/") and stat.S_ISREG(os.stat(target).st_mode):
            candidates.append(Path(target))
    except OSError:
        pass

    if workspace:
        candidates.append(Path(workspace) / ".atlas-work" / "atlas-server.log")
    state = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    candidates.append(state / "project-atlas" / "server.log")
    return candidates


def resolve_log_file(config: dict[str, Any], workspace: str | None, pid: int) -> Path | None:
    """First candidate that can actually be opened for appending."""
    for path in _log_candidates(config, workspace, pid):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8"):
                pass
            return path
        except OSError:
            continue
    return None


def _rotate(path: Path) -> None:
    try:
        if path.stat().st_size <= LOG_ROTATE_BYTES:
            return
    except OSError:
        return
    try:
        os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass


def build_command(
    argv: list[str], *, mode: str, pid: int, unit: str | None, scope: str = "user"
) -> list[str]:
    if mode == "systemd" and unit:
        base = ["systemctl", "--user"] if scope == "user" else ["systemctl"]
        return ["/bin/sh", "-c", RESTART_UNIT, "atlas-relaunch", *base, "restart", unit]
    script = Path(argv[0]).resolve() if argv else None
    tail = list(argv[1:])
    if script is not None:
        tail = [str(script), *tail]
    exe = sys.executable or "python3"
    return ["/bin/sh", "-c", HANDOVER, "atlas-relaunch", str(pid), exe, *tail]


def plan_relaunch(
    *,
    config: dict[str, Any],
    workspace: str | None,
    argv: list[str] | None = None,
    env: dict[str, str] | None = None,
    pid: int | None = None,
    cgroup: str | None = None,
    pid1: str | None = None,
) -> RelaunchPlan:
    pid = os.getpid() if pid is None else pid
    argv = list(sys.argv if argv is None else argv)
    env = dict(os.environ if env is None else env)
    cgroup = _read_cgroup() if cgroup is None else cgroup
    settings = config.get("server") or {}
    preference = str(settings.get("relaunch") or "auto")

    unit = None
    scope = "user"
    mode = "exec"
    reason = None
    if env.get("INVOCATION_ID"):
        found = unit_name(cgroup)
        if found and shutil.which("systemctl"):
            unit, mode, scope = found, "systemd", unit_scope(cgroup)

    if preference == "off":
        mode = "blocked"
        reason = "Relaunch is switched off in config.json (server.relaunch is \"off\")."
    elif mode != "systemd" and preference != "always":
        blocked = sandbox_reason(pid1)
        if blocked:
            mode = "blocked"
            reason = blocked

    cwd = str(Path(argv[0]).resolve().parent) if argv else os.getcwd()
    log_file = resolve_log_file(config, workspace, pid)
    return RelaunchPlan(
        mode=mode,
        command=build_command(argv, mode=mode, pid=pid, unit=unit, scope=scope),
        cwd=cwd,
        env={**env, "ATLAS_RELAUNCH": "1"},
        log_file=str(log_file) if log_file else None,
        pid=pid,
        unit=unit,
        reason=reason,
        argv=argv,
    )


def spawn(plan: RelaunchPlan) -> int:
    """Start the replacement and return its launcher pid. Raises OSError."""
    log_path = Path(plan.log_file) if plan.log_file else None
    handle = None
    if log_path is not None:
        _rotate(log_path)
        try:
            handle = log_path.open("a", encoding="utf-8")
        except OSError:
            handle = None
    target = handle if handle is not None else subprocess.DEVNULL
    try:
        process = subprocess.Popen(
            plan.command,
            cwd=plan.cwd,
            env=plan.env,
            stdin=subprocess.DEVNULL,
            stdout=target,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        if handle is not None:
            handle.close()
    return process.pid
