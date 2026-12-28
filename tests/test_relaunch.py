import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from atlas.relaunch import (
    build_command,
    plan_relaunch,
    resolve_log_file,
    unit_name,
    unit_scope,
)

PROJECT = Path(__file__).resolve().parent.parent
APP = PROJECT / "app.py"
CGROUP = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/project-atlas.service"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def fetch(url: str, timeout: float = 2.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read())


def post(url: str, payload: dict | None = None, timeout: float = 5.0) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload or {}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


class UnitNameTest(unittest.TestCase):
    def test_the_innermost_service_wins(self):
        self.assertEqual(unit_name(CGROUP), "project-atlas.service")
        self.assertEqual(unit_name("0::/system.slice/project-atlas.service"), "project-atlas.service")
        self.assertIsNone(unit_name("0::/user.slice/user@1000.service/app.slice/x.scope"))
        self.assertIsNone(unit_name(""))

    def test_scope(self):
        self.assertEqual(unit_scope(CGROUP), "user")
        self.assertEqual(unit_scope("0::/system.slice/project-atlas.service"), "system")


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.argv = ["/srv/atlas/app.py", "--config", "/srv/atlas/config.json"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_plain_process_relaunches_itself_detached(self):
        plan = plan_relaunch(
            config={}, workspace=str(self.base), argv=self.argv, env={}, pid=4242,
            cgroup=CGROUP, pid1="systemd",
        )
        self.assertEqual(plan.mode, "exec")
        script = plan.command[2]
        self.assertIn("kill -0", script)
        self.assertIn("exec", script)
        # $1 is the old pid, and the rest is the original command line
        self.assertEqual(plan.command[4], "4242")
        self.assertEqual(plan.command[5:], [sys.executable, *self.argv])
        self.assertEqual(plan.cwd, "/srv/atlas")

    def test_a_systemd_unit_is_restarted_through_systemctl(self):
        with mock.patch("atlas.relaunch.shutil.which", return_value="/usr/bin/systemctl"):
            plan = plan_relaunch(
                config={}, workspace=str(self.base), argv=self.argv,
                env={"INVOCATION_ID": "abc"}, pid=7, cgroup=CGROUP, pid1="systemd",
            )
        self.assertEqual(plan.mode, "systemd")
        self.assertEqual(plan.unit, "project-atlas.service")
        self.assertEqual(plan.command[4:], ["systemctl", "--user", "restart", "project-atlas.service"])

    def test_without_a_unit_name_it_still_re_execs(self):
        with mock.patch("atlas.relaunch.shutil.which", return_value="/usr/bin/systemctl"):
            plan = plan_relaunch(
                config={}, workspace=str(self.base), argv=self.argv,
                env={"INVOCATION_ID": "abc"}, pid=7,
                cgroup="0::/user.slice/user@1000.service/app.slice/x.scope", pid1="systemd",
            )
        self.assertEqual(plan.mode, "exec")

    def test_the_log_prefers_the_configured_file(self):
        desired = self.base / "logs" / "atlas.log"
        plan = plan_relaunch(
            config={"server": {"log_file": str(desired)}}, workspace=str(self.base),
            argv=self.argv, env={}, pid=4242, cgroup=CGROUP, pid1="systemd",
        )
        self.assertEqual(plan.log_file, str(desired))
        self.assertTrue(desired.exists())

    def test_the_log_falls_back_into_the_workspace(self):
        with mock.patch("atlas.relaunch.os.readlink", side_effect=OSError), \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.base / "unwritable" / "nested")}, clear=False), \
                mock.patch("pathlib.Path.open", side_effect=OSError), \
                mock.patch("pathlib.Path.mkdir", side_effect=OSError):
            self.assertIsNone(resolve_log_file({}, str(self.base), os.getpid()))

    def test_the_command_never_contains_a_shell_string_built_from_the_config(self):
        argv = ["/srv/my atlas/app.py", "--config", "/srv/config with spaces.json"]
        plan = plan_relaunch(
            config={}, workspace=str(self.base), argv=argv, env={}, pid=1,
            cgroup=CGROUP, pid1="systemd",
        )
        # every path is a separate argv element; nothing is interpolated into the script
        self.assertNotIn("my atlas", plan.command[2])
        self.assertEqual(plan.command[-2:], argv[1:])
        self.assertEqual(build_command(argv, mode="exec", pid=1, unit=None)[5], sys.executable)

    def test_a_sandboxed_process_refuses(self):
        plan = plan_relaunch(
            config={}, workspace=str(self.base), argv=self.argv, env={}, pid=9,
            cgroup=CGROUP, pid1="bwrap",
        )
        self.assertEqual(plan.mode, "blocked")
        self.assertIn("sandbox", plan.reason)

    def test_the_config_can_ask_for_it_anyway(self):
        plan = plan_relaunch(
            config={"server": {"relaunch": "always"}}, workspace=str(self.base),
            argv=self.argv, env={}, pid=9, cgroup=CGROUP, pid1="bwrap",
        )
        self.assertEqual(plan.mode, "exec")

    def test_the_config_can_switch_it_off(self):
        plan = plan_relaunch(
            config={"server": {"relaunch": "off"}}, workspace=str(self.base),
            argv=self.argv, env={}, pid=9, cgroup=CGROUP, pid1="systemd",
        )
        self.assertEqual(plan.mode, "blocked")
        self.assertIn("switched off", plan.reason)

    def test_a_supervisor_is_not_a_sandbox(self):
        for name in ("systemd", "tini", "dumb-init", ""):
            plan = plan_relaunch(
                config={}, workspace=str(self.base), argv=self.argv, env={}, pid=9,
                cgroup=CGROUP, pid1=name,
            )
            self.assertEqual(plan.mode, "exec", name)


class RelaunchIntegrationTest(unittest.TestCase):
    """Start a real server, relaunch it, and check the port came back."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        workspace = self.base / "workspace"
        project = workspace / "demo"
        project.mkdir(parents=True)
        (project / "project.yml").write_text("id: demo\nname: Demo\nrole: software\n", encoding="utf-8")
        self.port = free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.config = self.base / "config.json"
        self.config.write_text(json.dumps({
            "host": "127.0.0.1",
            "port": self.port,
            "scan_depth": 2,
            "roots": [{"label": "workspace", "path": str(workspace), "writable": True}],
            # the test harness runs inside a PID namespace: ask for the
            # detached relaunch explicitly, since the guard would refuse
            "server": {"log_file": str(self.base / "server.log"), "relaunch": "always"},
        }), encoding="utf-8")
        self.new_pid = None
        self.process = subprocess.Popen(
            [sys.executable, str(APP), "--config", str(self.config)],
            cwd=str(PROJECT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                fetch(f"{self.base_url}/api/health", timeout=1)
                return
            except OSError:
                time.sleep(0.15)
        self.fail("the server did not start")

    def tearDown(self):
        if self.new_pid:
            try:
                os.kill(self.new_pid, signal.SIGTERM)
            except OSError:
                pass
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.tmp.cleanup()

    def test_relaunch_hands_the_same_port_to_a_new_process(self):
        before = fetch(f"{self.base_url}/api/health")
        self.assertIn("boot_id", before)

        answer = post(f"{self.base_url}/api/relaunch")
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["mode"], "exec")

        after = None
        deadline = time.time() + 25
        while time.time() < deadline:
            time.sleep(0.4)
            try:
                candidate = fetch(f"{self.base_url}/api/health", timeout=1)
            except OSError:
                continue
            if candidate.get("boot_id") and candidate["boot_id"] != before["boot_id"]:
                after = candidate
                break
        self.assertIsNotNone(after, "no new process answered on the same port")
        self.new_pid = after["pid"]
        self.assertNotEqual(after["pid"], before["pid"])

        # the old process is gone, and the new one serves the same registry
        self.process.wait(10)
        self.assertIsNotNone(self.process.poll())
        state = fetch(f"{self.base_url}/api/state")
        self.assertEqual([project["id"] for project in state["projects"]], ["demo"])
        self.assertEqual(state["server"]["boot_id"], after["boot_id"])
        self.assertTrue((self.base / "server.log").exists())


if __name__ == "__main__":
    unittest.main()
