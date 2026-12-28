"""Copy health: why a copy is unreachable, and whether it follows its source."""

import tempfile
import unittest
from pathlib import Path

from atlas.store import (
    Atlas,
    _copy_status,
    _count_files,
    _expected_volume,
    _freshness,
    _storage_available,
    _volume_for,
)


class CountTest(unittest.TestCase):
    def test_atlas_cards_are_not_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "project"
            folder.mkdir()
            (folder / "main.py").write_text("x", encoding="utf-8")
            (folder / "project.yml").write_text("id: x\n", encoding="utf-8")
            (folder / "project.ui.yml").write_text("version: 1\n", encoding="utf-8")
            (folder / "project.ui.yml.bak").write_text("version: 0\n", encoding="utf-8")
            files, size, truncated, newest = _count_files(folder)
            self.assertEqual(files, 1)
            self.assertEqual(size, 1)
            self.assertFalse(truncated)
            self.assertIsNotNone(newest)


class VolumeTest(unittest.TestCase):
    def test_expected_volume_for_removable_media(self):
        self.assertEqual(
            _expected_volume(Path("/run/media/me/backup/Projects mirror/x")),
            Path("/run/media/me/backup"),
        )
        self.assertEqual(_expected_volume(Path("/media/me/USB/x")), Path("/media/me/USB"))
        self.assertEqual(_expected_volume(Path("/mnt/disk/x")), Path("/mnt/disk"))

    def test_local_path_has_no_expected_volume(self):
        self.assertIsNone(_expected_volume(Path("/home/me/Projects/x")))
        self.assertIsNone(_expected_volume(Path("relative/x")))

    def test_unmounted_volume_is_not_available(self):
        self.assertFalse(
            _storage_available(Path("/run/media/atlas-test-unmounted/Projects"))
        )

    def test_volume_carries_the_configured_label(self):
        volume = _volume_for(
            Path("/run/media/me/backup/Projects mirror/cat-toy"),
            [("backup/Projects mirror", "/run/media/me/backup/Projects mirror")],
            [],
        )
        self.assertEqual(volume["label"], "backup/Projects mirror")
        self.assertFalse(volume["mounted"])


class CopyStatusTest(unittest.TestCase):
    def test_present_empty_offline_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "folder"
            folder.mkdir()
            empty = _copy_status({"path": str(folder), "role": "source"})
            (folder / "main.py").write_text("x", encoding="utf-8")
            present = _copy_status({"path": str(folder), "role": "source"})
            offline = _copy_status(
                {"path": "/run/media/atlas-test-volume/Projects/x", "role": "backup"},
                [("Volume", "/run/media/atlas-test-volume")],
            )
            missing = _copy_status({"path": str(Path(tmp) / "gone"), "role": "mirror"})
            self.assertEqual((empty["state"], empty["reason"]), ("empty", "empty folder"))
            self.assertEqual((present["state"], present["reason"]), ("present", "present"))
            self.assertEqual((offline["state"], offline["reason"]), ("offline", "Volume is not mounted"))
            self.assertEqual(missing["state"], "missing")
            self.assertIn("not found", missing["reason"])


class FreshnessTest(unittest.TestCase):
    def setUp(self):
        self.source = {
            "path": "/s", "exists": True, "files": 4, "bytes": 400,
            "last_modified": "2026-12-10",
        }
        self.copy = {
            "path": "/c", "exists": True, "files": 4, "bytes": 400,
            "last_modified": "2026-12-10",
        }

    def test_identical_copy_is_current(self):
        self.assertEqual(_freshness(self.copy, self.source)["verdict"], "current")

    def test_older_copy_of_the_same_size_is_source_newer(self):
        older = {**self.copy, "last_modified": "2026-12-09"}
        self.assertEqual(_freshness(older, self.source)["verdict"], "source-newer")

    def test_smaller_copy_is_behind(self):
        self.assertEqual(
            _freshness({**self.copy, "files": 2, "bytes": 200}, self.source)["verdict"],
            "behind",
        )

    def test_larger_copy_differs(self):
        self.assertEqual(
            _freshness({**self.copy, "files": 6, "bytes": 600}, self.source)["verdict"],
            "differs",
        )

    def test_unreachable_or_same_path_is_not_compared(self):
        self.assertIsNone(_freshness({"path": "/c", "exists": False}, self.source))
        self.assertIsNone(_freshness(self.copy, self.copy))


class CopyHealthInCardsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.source = self.root / "project"
        self.source.mkdir()
        (self.source / "main.py").write_text("print(1)\n", encoding="utf-8")
        self.copy = self.root / "copy"
        self.copy.mkdir()
        (self.copy / "main.py").write_text("print(1)\n", encoding="utf-8")
        self.atlas = Atlas(
            [{"label": "workspace", "path": str(self.workspace), "writable": True}],
            scan_depth=3,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_card_reports_state_freshness_and_bytes(self):
        project = self.atlas.create_project(str(self.source), name="Copy Test")
        saved = self.atlas.save_ui(project["id"], {
            "copies": [
                {"path": str(self.source), "role": "source"},
                {"path": str(self.copy), "role": "backup"},
                {"path": str(self.root / "never-copied"), "role": "mirror"},
            ],
        })
        by_path = {copy["path"]: copy for copy in saved["copies"]}
        self.assertEqual(by_path[str(self.source)]["state"], "present")
        self.assertGreater(by_path[str(self.source)]["bytes"], 0)
        self.assertEqual(by_path[str(self.copy)]["freshness"]["verdict"], "current")
        missing = by_path[str(self.root / "never-copied")]
        self.assertEqual(missing["state"], "missing")
        self.assertIn("not found", missing["reason"])
        self.assertEqual(saved["copy_stats"]["absent"], 1)

    def test_cleanup_mark_enters_the_queue_and_clears(self):
        project = self.atlas.create_project(str(self.source), name="Cleanup Test")
        marked = self.atlas.save_ui(
            project["id"], {"actions": {"cleanup": True, "import_ok": False}}
        )
        self.assertTrue(marked["needs_review"])
        cleared = self.atlas.save_ui(project["id"], {"actions": {"cleanup": False}})
        self.assertFalse(cleared["needs_review"])

    def test_audit_record_survives_a_later_save(self):
        project = self.atlas.create_project(str(self.source), name="Audit Test")
        ui = Path(project["ui_path"])
        ui.write_text(
            "version: 1\ncopies_audit:\n  at: '2026-12-12'\n  items: []\n",
            encoding="utf-8",
        )
        self.atlas.invalidate()
        self.atlas.save_ui(project["id"], {"review": ""})
        self.assertIn("copies_audit", ui.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
