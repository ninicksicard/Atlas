import sys
import tempfile
import time
import unittest
from pathlib import Path

from atlas import launch
from atlas.store import Atlas, AtlasError, read_yaml


class LaunchNormalizeTest(unittest.TestCase):
    def test_single_mapping_becomes_a_list_with_a_default_label(self):
        buttons = launch.normalize({"kind": "url", "url": "https://example.com"})
        self.assertEqual(len(buttons), 1)
        self.assertEqual(buttons[0]["label"], "Open link")
        self.assertEqual(buttons[0]["kind"], "url")

    def test_a_list_keeps_order_and_notes(self):
        buttons = launch.normalize([
            {"label": "One", "kind": "url", "url": "/one"},
            {"label": "Two", "kind": "url", "url": "/two", "note": "second"},
        ])
        self.assertEqual([button["label"] for button in buttons], ["One", "Two"])
        self.assertEqual(buttons[1]["note"], "second")

    def test_unknown_kind_and_fields_are_rejected(self):
        with self.assertRaises(launch.LaunchError):
            launch.normalize({"kind": "script", "argv": ["x"]})
        with self.assertRaises(launch.LaunchError):
            launch.normalize({"kind": "url", "url": "/x", "args": []})

    def test_command_requires_an_argv_list(self):
        with self.assertRaises(launch.LaunchError):
            launch.normalize({"kind": "command", "argv": "python app.py"})
        with self.assertRaises(launch.LaunchError):
            launch.normalize({"kind": "command", "argv": []})

    def test_unsafe_urls_are_rejected(self):
        for value in ("javascript:alert(1)", "file:///etc/passwd", "//example.com"):
            with self.assertRaises(launch.LaunchError):
                launch.normalize({"kind": "url", "url": value})


class LaunchResolveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        (self.folder / "app.py").write_text("print('hi')\n", encoding="utf-8")
        (self.folder / "part-a.stl").write_text("solid\n", encoding="utf-8")
        (self.folder / "part-b.stl").write_text("solid\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_command_resolves_cwd_and_program(self):
        button = launch.normalize({
            "kind": "command",
            "argv": [sys.executable, "app.py"],
            "cwd": ".",
            "url": "http://127.0.0.1:8000",
        })[0]
        plan = launch.resolve(button, self.folder)
        self.assertEqual(plan["cwd"], str(self.folder.resolve()))
        self.assertEqual(plan["argv"][0], str(Path(sys.executable).resolve()))
        self.assertEqual(plan["url"], "http://127.0.0.1:8000")

    def test_cwd_cannot_leave_the_project(self):
        button = launch.normalize({
            "kind": "command",
            "argv": [sys.executable],
            "cwd": "..",
        })[0]
        with self.assertRaises(launch.LaunchError):
            launch.resolve(button, self.folder)

    def test_open_needs_an_app_for_several_files(self):
        button = launch.normalize({
            "kind": "open",
            "paths": ["part-a.stl", "part-b.stl"],
        })[0]
        with self.assertRaises(launch.LaunchError):
            launch.resolve(button, self.folder)

    def test_open_with_an_app_keeps_all_files_in_one_process(self):
        button = launch.normalize({
            "kind": "open",
            "app": sys.executable,
            "paths": ["part-a.stl", "part-b.stl"],
        })[0]
        plan = launch.resolve(button, self.folder)
        self.assertEqual(len(plan["argv"]), 3)
        self.assertEqual(plan["argv"][1], str((self.folder / "part-a.stl").resolve()))

    def test_a_missing_file_is_reported(self):
        button = launch.normalize({
            "kind": "open",
            "app": sys.executable,
            "paths": ["missing.stl"],
        })[0]
        with self.assertRaises(launch.LaunchError):
            launch.resolve(button, self.folder)


class LaunchExecuteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.log_dir = self.folder / ".atlas-work"
        self.project = {
            "id": "test",
            "card_path": str(self.folder / "project.yml"),
            "launch": launch.normalize({
                "label": "Run test",
                "kind": "command",
                "argv": [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; Path('touched.txt').write_text('ok')",
                ],
            }),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_command_starts_detached_and_writes_a_log(self):
        result = launch.execute(self.project, 0, self.log_dir)
        self.assertIsNotNone(result["pid"])
        self.assertTrue(Path(result["log"]).is_file())
        touched = self.folder / "touched.txt"
        for _ in range(40):
            if touched.exists():
                break
            time.sleep(0.05)
        self.assertTrue(touched.exists())

    def test_a_url_only_button_starts_nothing(self):
        project = {
            "id": "url",
            "card_path": str(self.folder / "project.yml"),
            "launch": launch.normalize({"kind": "url", "url": "https://example.com"}),
        }
        result = launch.execute(project, 0, self.log_dir)
        self.assertIsNone(result["pid"])
        self.assertEqual(result["url"], "https://example.com")

    def test_an_immediate_failure_is_reported(self):
        false = Path("/bin/false")
        if not false.exists():
            self.skipTest("/bin/false is not available")
        project = {
            "id": "fail",
            "card_path": str(self.folder / "project.yml"),
            "launch": launch.normalize({"kind": "command", "argv": [str(false)]}),
        }
        with self.assertRaises(launch.LaunchError) as caught:
            launch.execute(project, 0, self.log_dir)
        self.assertIn("status 1", str(caught.exception))


class LaunchStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "main.py").write_text("print('hi')\n", encoding="utf-8")
        self.atlas = Atlas(
            [{"label": "workspace", "path": str(self.workspace), "writable": True}],
            scan_depth=3,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_mark_enters_the_queue_and_recording_clears_it(self):
        project = self.atlas.create_project(
            str(self.source), name="Launch Test", request_import=False
        )
        marked = self.atlas.save_ui(project["id"], {"actions": {"launch": True}})
        self.assertTrue(marked["needs_review"])

        saved = self.atlas.record_launch(
            project["id"],
            {"label": "Open docs", "kind": "url", "url": "https://example.com"},
        )
        self.assertEqual(saved["launch"][0]["label"], "Open docs")
        self.assertFalse(saved["actions"]["launch"])
        self.assertFalse(saved["needs_review"])
        ui = Path(saved["ui_path"]).read_text(encoding="utf-8")
        self.assertIn("launch:", ui)
        self.assertIn("https://example.com", ui)

    def test_save_ui_cannot_inject_a_button(self):
        project = self.atlas.create_project(str(self.source), name="Inject Test")
        saved = self.atlas.save_ui(project["id"], {
            "launch": [{"kind": "url", "url": "https://example.com"}],
        })
        self.assertEqual(saved["launch"], [])
        self.assertNotIn("launch", read_yaml(Path(saved["ui_path"])))

    def test_recording_validates_programs(self):
        project = self.atlas.create_project(str(self.source), name="Validate Test")
        with self.assertRaises(AtlasError) as caught:
            self.atlas.record_launch(project["id"], {
                "kind": "command",
                "argv": ["./missing-binary"],
            })
        self.assertIn("program", str(caught.exception).lower())
        # The mark stays untouched after a rejected write.
        self.assertFalse(self.atlas.get(project["id"])["actions"]["launch"])

    def test_project_yml_is_a_fallback_and_survives_clear(self):
        folder = self.workspace / "fallback"
        folder.mkdir()
        (folder / "project.yml").write_text(
            "id: fallback\n"
            "name: Fallback\n"
            "launch:\n"
            "  kind: url\n"
            "  url: https://example.com\n",
            encoding="utf-8",
        )
        project = self.atlas.get("fallback")
        self.assertEqual(project["launch"][0]["url"], "https://example.com")

        self.atlas.record_launch("fallback", {
            "kind": "url",
            "url": "https://other.example",
        })
        self.assertEqual(self.atlas.get("fallback")["launch"][0]["url"], "https://other.example")

        self.atlas.clear_launch("fallback")
        self.assertEqual(self.atlas.get("fallback")["launch"][0]["url"], "https://example.com")

    def test_an_invalid_launch_block_is_reported_without_breaking_the_scan(self):
        folder = self.workspace / "broken"
        folder.mkdir()
        (folder / "project.yml").write_text(
            "id: broken\nname: Broken\nlaunch:\n  kind: nope\n",
            encoding="utf-8",
        )
        project = self.atlas.get("broken")
        self.assertEqual(project["launch"], [])
        self.assertTrue(project["launch_error"])


if __name__ == "__main__":
    unittest.main()
