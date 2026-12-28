import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from atlas.store import Atlas
from atlas.sync import DEFAULT_IGNORE, Syncthing, SyncError, _gui_from_address

SELF_ID = "SELFAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH"
PHONE_ID = "PHONE-PEER"
LAPTOP_ID = "LAPTOP-PEER"
API_KEY = "test-key"

DEVICE_DEFAULTS = {
    "deviceID": "",
    "name": "",
    "addresses": ["dynamic"],
    "compression": "metadata",
    "certName": "",
    "introducer": False,
    "skipIntroductionRemovals": False,
    "introducedBy": "",
    "paused": False,
    "allowedNetwork": "",
    "autoAcceptFolders": False,
    "maxSendKbps": 0,
    "maxRecvKbps": 0,
}

FOLDER_DEFAULTS = {
    "id": "",
    "label": "",
    "path": "",
    "type": "sendreceive",
    "devices": [],
    "fsWatcherEnabled": False,
    "rescanIntervalS": 3600,
    "ignorePerms": False,
    "autoNormalize": True,
    "paused": False,
    "versioning": {"type": "", "params": {}},
}


class FakeDaemon:
    """Just enough of the Syncthing REST API to be worth calling."""

    def __init__(self):
        self.devices = [
            {"deviceID": SELF_ID, "name": "atlas-pc"},
            {"deviceID": PHONE_ID, "name": "atlas-phone"},
            {"deviceID": LAPTOP_ID, "name": "atlas-laptop"},
        ]
        self.folders = []
        self.connections = {PHONE_ID: {"connected": True, "address": "192.0.2.58:22000"}}
        self.completion = {}
        self.ignores = {}
        self.fail_ignores = False
        self.calls = []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def folder(self, folder_id):
        return next((item for item in self.folders if item["id"] == folder_id), None)

    def _handler(self):
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep the test output clean
                return

            def _send(self, status, payload):
                body = b"" if payload is None else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read(self):
                length = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(length) or b"{}")

            def _guard(self):
                if self.headers.get("X-API-Key") != API_KEY:
                    self._send(403, {"error": "forbidden"})
                    return False
                return True

            def do_GET(self):  # noqa: N802
                parsed = urlparse(self.path)
                daemon.calls.append(("GET", parsed.path))
                if not self._guard():
                    return
                if parsed.path == "/rest/system/status":
                    return self._send(200, {"myID": SELF_ID})
                if parsed.path == "/rest/config/devices":
                    return self._send(200, daemon.devices)
                if parsed.path == "/rest/config/folders":
                    return self._send(200, daemon.folders)
                if parsed.path == "/rest/config/defaults/folder":
                    return self._send(200, dict(FOLDER_DEFAULTS))
                if parsed.path == "/rest/config/defaults/device":
                    return self._send(200, dict(DEVICE_DEFAULTS))
                if parsed.path.startswith("/rest/config/devices/"):
                    wanted = parsed.path.rsplit("/", 1)[-1]
                    for item in daemon.devices:
                        if item["deviceID"] == wanted:
                            return self._send(200, item)
                    return self._send(404, {"error": "no such device"})
                if parsed.path == "/rest/system/connections":
                    return self._send(200, {"connections": daemon.connections, "total": {}})
                if parsed.path == "/rest/db/completion":
                    query = parse_qs(parsed.query)
                    key = (query["folder"][0], query["device"][0])
                    return self._send(200, daemon.completion.get(key, {
                        "completion": 0, "needBytes": 0, "remoteState": "unknown",
                    }))
                return self._send(404, {"error": "not found"})

            def do_PUT(self):  # noqa: N802
                parsed = urlparse(self.path)
                if not self._guard():
                    return
                folder = self._read()
                folder_id = parsed.path.rsplit("/", 1)[-1]
                folder["id"] = folder_id
                for index, item in enumerate(daemon.folders):
                    if item["id"] == folder_id:
                        daemon.folders[index] = folder
                        break
                else:
                    daemon.folders.append(folder)
                daemon.calls.append(("PUT", folder_id))
                return self._send(200, None)

            def do_POST(self):  # noqa: N802
                parsed = urlparse(self.path)
                if not self._guard():
                    return
                if parsed.path == "/rest/config/devices":
                    device = self._read()
                    device_id = device.get("deviceID")
                    for index, item in enumerate(daemon.devices):
                        if item["deviceID"] == device_id:
                            daemon.devices[index] = device
                            break
                    else:
                        daemon.devices.append(device)
                    daemon.calls.append(("POST", "devices"))
                    return self._send(200, None)
                if parsed.path == "/rest/db/ignores":
                    query = parse_qs(parsed.query)
                    body = self._read()
                    if daemon.fail_ignores:
                        return self._send(500, {"error": "cannot write ignore patterns"})
                    daemon.ignores[query["folder"][0]] = body.get("ignore") or []
                    return self._send(200, {"ignore": body.get("ignore") or []})
                return self._send(404, {"error": "not found"})

            def do_PATCH(self):  # noqa: N802
                parsed = urlparse(self.path)
                if not self._guard():
                    return
                wanted = parsed.path.rsplit("/", 1)[-1]
                patch = self._read()
                for item in daemon.devices:
                    if item["deviceID"] == wanted:
                        item.update(patch)
                        return self._send(200, item)
                return self._send(404, {"error": "no such device"})

            def do_DELETE(self):  # noqa: N802
                parsed = urlparse(self.path)
                if not self._guard():
                    return
                folder_id = parsed.path.rsplit("/", 1)[-1]
                for index, item in enumerate(daemon.folders):
                    if item["id"] == folder_id:
                        daemon.folders.pop(index)
                        daemon.calls.append(("DELETE", folder_id))
                        return self._send(200, None)
                return self._send(404, {"error": "no such folder"})

        return Handler


class SyncTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.source = self.base / "source-demo"
        self.source.mkdir()
        (self.source / "main.py").write_text("print('hi')\n", encoding="utf-8")
        self.atlas = Atlas(
            [{"label": "workspace", "path": str(self.workspace), "writable": True}],
            scan_depth=3,
        )
        self.project = self.atlas.create_project(str(self.source), name="Demo Project")
        self.daemon = FakeDaemon()
        self.client = Syncthing(
            {"syncthing": {"gui": self.daemon.url, "api_key": API_KEY}},
            str(self.workspace),
        )

    def tearDown(self):
        self.daemon.close()
        self.tmp.cleanup()

    # -- reading ---------------------------------------------------------

    def test_snapshot_marks_the_device_that_is_asking(self):
        snapshot = self.client.snapshot("192.0.2.58", [self.project])
        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["here"], PHONE_ID)
        self.assertEqual(snapshot["my_id"], SELF_ID)
        names = [device["name"] for device in snapshot["devices"]]
        self.assertNotIn("atlas-pc", names, "the local device is not a destination")
        self.assertEqual(set(names), {"atlas-phone", "atlas-laptop"})
        phone = next(item for item in snapshot["devices"] if item["id"] == PHONE_ID)
        self.assertTrue(phone["here"])
        self.assertTrue(phone["connected"])

    def test_a_local_browser_is_not_a_device(self):
        self.assertIsNone(self.client.snapshot("127.0.0.1", [self.project])["here"])
        self.assertIsNone(self.client.snapshot("203.0.113.7", [self.project])["here"])

    def test_snapshot_is_closed_when_the_daemon_is_down(self):
        offline = Syncthing(
            {"syncthing": {"gui": "http://127.0.0.1:9", "api_key": API_KEY}},
            str(self.workspace),
        )
        snapshot = offline.snapshot("192.0.2.58", [self.project])
        self.assertFalse(snapshot["available"])
        self.assertIn("not reachable", snapshot["reason"])
        self.assertEqual(snapshot["shares"], {})
        self.assertEqual(snapshot["devices"], [])

    def test_snapshot_maps_a_shared_folder_back_to_its_project(self):
        self.client.share(self.project, "atlas-phone")
        snapshot = self.client.snapshot("192.0.2.58", [self.project])
        share = snapshot["shares"]["demo-project"]
        self.assertEqual(share["folder_id"], "atlas-demo-project")
        self.assertEqual(share["type"], "sendonly")
        self.assertEqual(share["devices"][0]["name"], "atlas-phone")

    def test_peer_state_waiting_synced_and_offline(self):
        self.client.share(self.project, "atlas-phone")
        folder_id = "atlas-demo-project"
        key = (folder_id, PHONE_ID)

        self.daemon.completion[key] = {"completion": 0, "needBytes": 4096, "remoteState": "unknown"}
        share = self.client.snapshot("192.0.2.58", [self.project])["shares"]["demo-project"]
        self.assertEqual(share["devices"][0]["state"], "waiting")

        self.daemon.completion[key] = {"completion": 100, "needBytes": 0, "remoteState": "valid"}
        share = self.client.snapshot("192.0.2.58", [self.project])["shares"]["demo-project"]
        self.assertEqual(share["devices"][0]["state"], "synced")

        self.daemon.connections[PHONE_ID]["connected"] = False
        share = self.client.snapshot("192.0.2.58", [self.project])["shares"]["demo-project"]
        self.assertEqual(share["devices"][0]["state"], "offline")

    # -- writing ---------------------------------------------------------

    def test_share_creates_a_send_only_folder_with_ignores(self):
        result = self.client.share(self.project, "atlas-phone")
        self.assertEqual(result["folder_id"], "atlas-demo-project")
        folder = self.daemon.folder("atlas-demo-project")
        self.assertIsNotNone(folder)
        self.assertEqual(folder["type"], "sendonly")
        self.assertEqual(folder["path"], str(self.workspace / "demo-project"))
        self.assertEqual(folder["label"], "Atlas: Demo Project")
        self.assertEqual(
            [item["deviceID"] for item in folder["devices"]],
            [SELF_ID, PHONE_ID],
        )
        self.assertEqual(
            self.daemon.ignores["atlas-demo-project"], DEFAULT_IGNORE,
            "build output must not travel to the device",
        )

    def test_share_accepts_a_device_name_case_insensitively(self):
        result = self.client.share(self.project, "atlas-phone")
        self.assertEqual(result["device"], "atlas-phone")

    def test_sharing_twice_does_not_duplicate_the_device(self):
        self.client.share(self.project, "atlas-phone")
        again = self.client.share(self.project, "atlas-phone")
        self.assertTrue(again["already"])
        folder = self.daemon.folder("atlas-demo-project")
        self.assertEqual(len(folder["devices"]), 2)

    def test_a_second_device_joins_the_same_folder(self):
        self.client.share(self.project, "atlas-phone")
        self.client.share(self.project, "atlas-laptop")
        folders = [item for item in self.daemon.folders if item["id"] == "atlas-demo-project"]
        self.assertEqual(len(folders), 1)
        self.assertEqual(
            [item["deviceID"] for item in folders[0]["devices"]],
            [SELF_ID, PHONE_ID, LAPTOP_ID],
        )

    def test_share_refuses_a_folder_nested_in_an_existing_one(self):
        self.daemon.folders.append({
            "id": "whole-workspace",
            "label": "Workspace",
            "path": str(self.workspace),
            "type": "sendonly",
            "devices": [],
        })
        with self.assertRaises(SyncError) as caught:
            self.client.share(self.project, "atlas-phone")
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("inside the shared folder", str(caught.exception))

    def test_share_keeps_the_folder_when_ignores_fail(self):
        # A daemon that rejects the ignore file must not lose the share.
        self.daemon.fail_ignores = True
        result = self.client.share(self.project, "atlas-phone")
        self.assertEqual(result["folder_id"], "atlas-demo-project")
        self.assertIsNotNone(self.daemon.folder("atlas-demo-project"))
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("ignore patterns", result["warnings"][0])

    def test_an_existing_stignore_is_left_alone(self):
        (self.workspace / "demo-project" / ".stignore").write_text(
            "custom-rules\n", encoding="utf-8"
        )
        result = self.client.share(self.project, "atlas-phone")
        self.assertIsNone(self.daemon.ignores.get("atlas-demo-project"))
        self.assertTrue(any(".stignore" in warning for warning in result["warnings"]))

    def test_unshare_removes_the_ignore_file_it_wrote(self):
        self.client.share(self.project, "atlas-phone")
        ignore_path = self.workspace / "demo-project" / ".stignore"
        ignore_path.write_text("\n".join(DEFAULT_IGNORE) + "\n", encoding="utf-8")
        self.client.unshare(self.project)
        self.assertFalse(ignore_path.exists())

    def test_unshare_keeps_an_edited_ignore_file(self):
        self.client.share(self.project, "atlas-phone")
        ignore_path = self.workspace / "demo-project" / ".stignore"
        ignore_path.write_text("node_modules\nsecrets\n", encoding="utf-8")
        self.client.unshare(self.project)
        self.assertTrue(ignore_path.exists())

    def test_unshare_deletes_the_folder(self):
        self.client.share(self.project, "atlas-phone")
        self.client.unshare(self.project)
        self.assertIsNone(self.daemon.folder("atlas-demo-project"))

    def test_unshare_of_an_unshared_project_is_a_404(self):
        with self.assertRaises(SyncError) as caught:
            self.client.unshare(self.project)
        self.assertEqual(caught.exception.status, 404)


class PairingTest(unittest.TestCase):
    """A device that cannot reach this machine still gets paired."""

    PEER = "AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name) / "workspace"
        self.workspace.mkdir()
        self.daemon = FakeDaemon()
        self.client = Syncthing(
            {"syncthing": {"gui": self.daemon.url, "api_key": API_KEY}},
            str(self.workspace),
        )

    def tearDown(self):
        self.daemon.close()
        self.tmp.cleanup()

    def test_hello_only_records_a_request(self):
        entry = self.client.hello(self.PEER, "peer-workshop", "192.0.2.50")
        self.assertEqual(entry["name"], "peer-workshop")
        self.assertEqual(self.client.pairing()[0]["address"], "192.0.2.50")
        self.assertNotIn(
            self.PEER, [item["deviceID"] for item in self.daemon.devices],
            "hello must not change the daemon configuration",
        )

    def test_hello_rejects_a_nonsense_id(self):
        with self.assertRaises(SyncError):
            self.client.hello("hello", "x", "192.0.2.1")
        with self.assertRaises(SyncError):
            self.client.hello(SELF_ID, "self", "192.0.2.1")

    def test_pair_adds_the_device_and_dials_its_address(self):
        self.client.hello(self.PEER, "peer-workshop", "192.0.2.50:22000")
        result = self.client.pair(self.PEER)
        self.assertFalse(result["already"])
        device = next(
            item for item in self.daemon.devices if item["deviceID"] == self.PEER
        )
        self.assertEqual(device["name"], "peer-workshop")
        self.assertIn("tcp://192.0.2.50:22000", device["addresses"])
        self.assertIn("dynamic", device["addresses"])
        self.assertFalse(device["autoAcceptFolders"])
        self.assertEqual(self.client.pairing(), [], "the request is consumed")

    def test_pair_twice_is_harmless(self):
        self.client.hello(self.PEER, "peer-workshop", "192.0.2.50")
        self.client.pair(self.PEER)
        again = self.client.pair(self.PEER)
        self.assertTrue(again["already"])
        matches = [item for item in self.daemon.devices if item["deviceID"] == self.PEER]
        self.assertEqual(len(matches), 1)

    def test_pair_rejects_this_machine(self):
        with self.assertRaises(SyncError) as caught:
            self.client.pair(SELF_ID)
        self.assertEqual(caught.exception.status, 409)

    def test_dismiss_forgets_a_request(self):
        self.client.hello(self.PEER, "peer-workshop", "192.0.2.50")
        self.assertTrue(self.client.dismiss(self.PEER))
        self.assertEqual(self.client.pairing(), [])

    def test_snapshot_carries_pairing_requests(self):
        self.client.hello(self.PEER, "peer-workshop", "192.0.2.50")
        snapshot = self.client.snapshot("192.0.2.9", [])
        self.assertEqual(snapshot["pairing"][0]["id"], self.PEER)

    def test_an_address_without_a_port_gets_the_syncthing_one(self):
        self.client.hello(self.PEER, "peer-workshop", "192.0.2.50")
        self.client.pair(self.PEER)
        device = next(item for item in self.daemon.devices if item["deviceID"] == self.PEER)
        self.assertIn("tcp://192.0.2.50:22000", device["addresses"])


class CredentialTest(unittest.TestCase):
    def test_gui_and_key_are_read_from_the_daemon_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.xml"
            path.write_text(
                "<configuration><gui><address>127.0.0.1:8384</address>"
                "<apikey>from-xml</apikey></gui></configuration>",
                encoding="utf-8",
            )
            client = Syncthing({"syncthing": {"config_xml": str(path)}}, "/tmp")
            self.assertEqual(client.credentials(), ("http://127.0.0.1:8384", "from-xml"))

    def test_explicit_settings_win_over_the_file(self):
        client = Syncthing(
            {"syncthing": {"gui": "http://127.0.0.1:9999/", "api_key": "explicit",
                           "config_xml": "/does/not/exist"}},
            "/tmp",
        )
        self.assertEqual(client.credentials(), ("http://127.0.0.1:9999", "explicit"))

    def test_a_missing_key_is_a_clear_error(self):
        client = Syncthing(
            {"syncthing": {"gui": "http://127.0.0.1:8384", "config_xml": "/nope/config.xml"}},
            "/tmp",
        )
        with self.assertRaises(SyncError) as caught:
            client.credentials()
        self.assertIn("syncthing.api_key", str(caught.exception))

    def test_wildcard_bind_addresses_become_localhost(self):
        self.assertEqual(_gui_from_address("0.0.0.0:8384"), "http://127.0.0.1:8384")
        self.assertEqual(_gui_from_address("[::]:8384"), "http://127.0.0.1:8384")
        self.assertEqual(_gui_from_address("127.0.0.1:8384"), "http://127.0.0.1:8384")


if __name__ == "__main__":
    unittest.main()
