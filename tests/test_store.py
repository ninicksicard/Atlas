import tempfile
import unittest
from pathlib import Path

from atlas.store import Atlas, AtlasError, slugify


class CardLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.source = self.root / "source-project"
        self.source.mkdir()
        (self.source / "main.py").write_text("print('hi')\n", encoding="utf-8")
        self.atlas = Atlas(
            [{"label": "workspace", "path": str(self.workspace), "writable": True}],
            scan_depth=3,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_slugify(self):
        self.assertEqual(slugify("Cat Toy"), "cat-toy")
        self.assertEqual(slugify("  mesh fixer  "), "mesh-fixer")
        self.assertEqual(slugify("###"), "project")

    def test_create_writes_both_cards_and_records_source(self):
        project = self.atlas.create_project(str(self.source), name="Test Project")
        target = self.workspace / "test-project"
        self.assertTrue((target / "project.yml").is_file())
        self.assertTrue((target / "project.ui.yml").is_file())
        self.assertEqual(project["id"], "test-project")
        self.assertEqual(project["copies"][0]["path"], str(self.source))
        self.assertEqual(project["copies"][0]["role"], "source")
        self.assertTrue(project["copies"][0]["exists"])

    def test_save_ui_updates_sidecar_without_touching_identity(self):
        project = self.atlas.create_project(str(self.source), name="Test Project")
        card = Path(project["card_path"])
        before = card.read_bytes()

        saved = self.atlas.save_ui(project["id"], {
            "actions": {"rename_ok": True, "backup_to": "/tmp/backups"},
            "review": "pick a canonical copy",
            "notes": "ui note",
            "copies": [
                {"path": str(self.source), "role": "source"},
                {"path": str(self.root / "gone"), "role": "stale", "note": "missing"},
            ],
            "links": [{"kind": "template", "target": "smart-iot-template"}],
        })

        self.assertEqual(card.read_bytes(), before)
        self.assertTrue(saved["actions"]["rename_ok"])
        self.assertEqual(saved["actions"]["backup_to"], "/tmp/backups")
        self.assertEqual(saved["review"], "pick a canonical copy")
        self.assertEqual(len(saved["copies"]), 2)
        self.assertFalse(saved["copies"][1]["exists"])
        self.assertEqual(saved["links"][0]["target"], "smart-iot-template")
        self.assertTrue(saved["needs_review"])
        self.assertTrue((Path(saved["ui_path"]).parent / "project.ui.yml").is_file())

    def test_second_save_keeps_a_backup(self):
        project = self.atlas.create_project(str(self.source), name="Backup Test")
        self.atlas.save_ui(project["id"], {"review": "one"})
        self.atlas.save_ui(project["id"], {"review": "two"})
        backup = Path(str(Path(project["ui_path"])) + ".bak")
        self.assertTrue(backup.is_file())
        self.assertIn("one", backup.read_text(encoding="utf-8"))
        self.assertIn("two", Path(project["ui_path"]).read_text(encoding="utf-8"))

    def test_save_ui_clears_backup_with_null(self):
        project = self.atlas.create_project(str(self.source), name="Null Backup")
        self.atlas.save_ui(project["id"], {"actions": {"backup_to": "/tmp/x"}})
        cleared = self.atlas.save_ui(project["id"], {"actions": {"backup_to": None}})
        self.assertIsNone(cleared["actions"]["backup_to"])

    def test_read_only_root_rejects_writes(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "project.yml").write_text(
            "id: outside\nname: Outside\n", encoding="utf-8"
        )
        atlas = Atlas([
            {"label": "workspace", "path": str(self.workspace), "writable": True},
            {"label": "drive", "path": str(self.root), "writable": False},
        ], scan_depth=2)
        with self.assertRaises(AtlasError):
            atlas.save_ui("outside", {"review": "nope"})

    def test_scan_finds_nested_cards(self):
        nested = self.workspace / "group" / "nested"
        nested.mkdir(parents=True)
        (nested / "project.yml").write_text(
            "id: nested\nname: Nested\n", encoding="utf-8"
        )
        ids = {project["id"] for project in self.atlas.scan(force=True)}
        self.assertIn("nested", ids)

    def test_create_inside_workspace_writes_the_card_in_place(self):
        folder = self.workspace / "existing-project"
        folder.mkdir()
        (folder / "main.py").write_text("print('x')\n", encoding="utf-8")
        project = self.atlas.create_project(str(folder), name="Existing Project")
        self.assertEqual(project["id"], "existing-project")
        self.assertTrue((folder / "project.yml").is_file())
        self.assertTrue((folder / "project.ui.yml").is_file())
        self.assertEqual(Path(project["card_path"]).parent, folder)
        # No duplicate card folder was created in the workspace.
        self.assertFalse((self.workspace / "existing-project-card").exists())

    def test_browse_lists_folders_and_marks_cards(self):
        with_card = self.workspace / "with-card"
        with_card.mkdir()
        (with_card / "project.yml").write_text("id: with-card\nname: With Card\n", encoding="utf-8")
        plain = self.workspace / "plain"
        plain.mkdir()
        result = self.atlas.browse(str(self.workspace))
        names = {entry["name"]: entry for entry in result["entries"]}
        self.assertIn("with-card", names)
        self.assertIn("plain", names)
        self.assertTrue(names["with-card"]["has_card"])
        self.assertFalse(names["plain"]["has_card"])
        self.assertEqual(result["path"], str(self.workspace))

    def test_browse_rejects_locations_outside_allowed_roots(self):
        with self.assertRaises(AtlasError):
            self.atlas.browse("/etc")

    def test_create_remote_folder_keeps_name_and_requests_import(self):
        remote = self.root / "Remote Project"
        remote.mkdir()
        (remote / "README.md").write_text("# remote\n", encoding="utf-8")

        project = self.atlas.create_project(str(remote))

        target = self.workspace / "Remote Project"
        self.assertTrue((target / "project.yml").is_file())
        self.assertTrue((target / "project.ui.yml").is_file())
        self.assertEqual(project["id"], "remote-project")
        self.assertEqual(project["name"], "Remote Project")
        self.assertEqual(Path(project["card_path"]).parent, target)
        self.assertEqual(project["origin"]["path"], str(remote))
        self.assertEqual(project["copies"][0]["path"], str(remote))

        self.assertTrue(project["actions"]["import_ok"])
        self.assertTrue(project["needs_review"])
        self.assertEqual(project["import"]["from"], str(remote))
        self.assertEqual(project["import"]["to"], str(target))
        self.assertEqual(project["import"]["status"], "requested")

    def test_create_remote_can_skip_the_import_request(self):
        remote = self.root / "already-here"
        remote.mkdir()

        project = self.atlas.create_project(str(remote), request_import=False)

        self.assertFalse(project["actions"]["import_ok"])
        self.assertFalse(project["needs_review"])
        self.assertEqual(project["import"]["status"], "offered")
        self.assertTrue((self.workspace / "already-here" / "project.yml").is_file())

    def test_import_mark_can_be_cleared_from_the_ui(self):
        remote = self.root / "import-me"
        remote.mkdir()
        project = self.atlas.create_project(str(remote))
        self.assertTrue(project["needs_review"])

        cleared = self.atlas.save_ui(project["id"], {"actions": {"import_ok": False}})
        self.assertFalse(cleared["actions"]["import_ok"])
        self.assertFalse(cleared["needs_review"])
        self.assertEqual(cleared["import"]["status"], "requested")

    def test_create_remote_refuses_a_busy_local_folder(self):
        remote = self.root / "busy"
        remote.mkdir()
        existing = self.workspace / "busy"
        existing.mkdir()
        (existing / "keep.txt").write_text("mine\n", encoding="utf-8")

        with self.assertRaises(AtlasError) as caught:
            self.atlas.create_project(str(remote), folder="busy")
        self.assertIn("not empty", str(caught.exception))
        self.assertTrue((existing / "keep.txt").is_file())

    def test_create_remote_accepts_an_empty_local_folder(self):
        remote = self.root / "empty-target"
        remote.mkdir()
        target = self.workspace / "empty-target"
        target.mkdir()

        project = self.atlas.create_project(str(remote), folder="empty-target")

        self.assertEqual(Path(project["card_path"]).parent, target)
        self.assertTrue((target / "project.yml").is_file())

    def test_copy_stats_count_roles_and_missing(self):
        project = self.atlas.create_project(str(self.source), name="Stats Test")
        saved = self.atlas.save_ui(project["id"], {
            "copies": [
                {"path": str(self.source), "role": "source"},
                {"path": str(self.root / "gone"), "role": "stale"},
            ],
        })
        stats = saved["copy_stats"]
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["present"], 1)
        self.assertEqual(stats["missing"], 1)
        self.assertEqual(stats["by_role"]["source"], 1)
        self.assertEqual(stats["by_role"]["stale"], 1)
        self.assertEqual(stats["files"], 1)

    def test_consolidation_and_bundled_fields_are_loaded(self):
        project = self.atlas.create_project(str(self.source), name="Bundle Test")
        ui = Path(project["ui_path"])
        ui.write_text(
            "version: 1\n"
            "actions:\n"
            "  consolidate: false\n"
            "consolidation:\n"
            "  completed_at: 2026-11-22\n"
            "  items:\n"
            "    - slug: flat\n"
            "      from: /tmp/source\n"
            "      to: variants/flat\n"
            "      files: 8\n"
            "      status: copied\n"
            "copies:\n"
            "  - path: /tmp/source\n"
            "    role: backup\n"
            "    bundled: variants/flat\n",
            encoding="utf-8",
        )
        self.atlas.invalidate()
        project = self.atlas.get(project["id"])
        self.assertEqual(project["consolidation"]["completed_at"], "2026-11-22")
        self.assertEqual(project["consolidation"]["items"][0]["slug"], "flat")
        self.assertEqual(project["copy_stats"]["bundled"], 1)
        bundled = [copy for copy in project["copies"] if copy["bundled"]]
        self.assertEqual(bundled[0]["bundled"], "variants/flat")

    def test_backup_suggestions_come_from_mirrors(self):
        atlas = Atlas(
            [{"label": "workspace", "path": str(self.workspace), "writable": True}],
            scan_depth=2,
            mirrors=[{"label": "Mirror", "path": str(self.root / "mirror")}],
        )
        project = atlas.create_project(str(self.source), name="Mirror Test")
        suggestions = project["backup_suggestions"]
        self.assertEqual(len(suggestions), 1)
        self.assertTrue(suggestions[0]["path"].endswith("/mirror/mirror-test"))
        self.assertEqual(suggestions[0]["label"], "Mirror")

    def test_writable_card_shadows_readonly_duplicate(self):
        workspace_card = self.workspace / "dup"
        workspace_card.mkdir()
        (workspace_card / "project.yml").write_text(
            "id: dup\nname: Dup\n", encoding="utf-8"
        )
        mirror_root = self.root / "mirror"
        mirror_card = mirror_root / "dup"
        mirror_card.mkdir(parents=True)
        (mirror_card / "project.yml").write_text(
            "id: dup\nname: Dup\n", encoding="utf-8"
        )
        atlas = Atlas([
            {"label": "workspace", "path": str(self.workspace), "writable": True},
            {"label": "mirror", "path": str(mirror_root), "writable": False},
        ], scan_depth=2)
        projects = atlas.scan(force=True)
        self.assertEqual([project["id"] for project in projects], ["dup"])
        self.assertTrue(projects[0]["writable"])
        self.assertEqual(projects[0]["shadowed_cards"], [str(mirror_card / "project.yml")])

    def test_analyze_action_is_saved_and_needs_review(self):
        project = self.atlas.create_project(str(self.source), name="Analyze Test")
        saved = self.atlas.save_ui(project["id"], {"actions": {"analyze": True}})
        self.assertTrue(saved["actions"]["analyze"])
        self.assertTrue(saved["needs_review"])
        cleared = self.atlas.save_ui(project["id"], {"actions": {"analyze": False}})
        self.assertFalse(cleared["actions"]["analyze"])

    def test_presentation_action_and_readme_are_available(self):
        project = self.atlas.create_project(str(self.source), name="Presentation Test")
        folder = Path(project["card_path"]).parent
        (folder / "README.md").write_text(
            "# Presentation Test\n\nReal project details.\n", encoding="utf-8"
        )
        info = self.atlas.presentation(project["id"])
        self.assertTrue(info["available"])
        self.assertEqual(info["name"], "README.md")
        self.assertIn("Real project details.", info["markdown"])

        saved = self.atlas.save_ui(
            project["id"], {"actions": {"presentation": True}}
        )
        self.assertTrue(saved["actions"]["presentation"])
        self.assertTrue(saved["needs_review"])
        cleared = self.atlas.save_ui(
            project["id"], {"actions": {"presentation": False}}
        )
        self.assertFalse(cleared["actions"]["presentation"])

    def test_presentation_without_readme_is_unavailable(self):
        project = self.atlas.create_project(str(self.source), name="No README")
        info = self.atlas.presentation(project["id"])
        self.assertFalse(info["available"])
        self.assertEqual(info["markdown"], "")

    def test_request_merge_writes_target_and_member(self):
        first = self.atlas.create_project(str(self.source), name="First")
        second_source = self.root / "second-source"
        second_source.mkdir()
        (second_source / "main.py").write_text("print('two')\n", encoding="utf-8")
        second = self.atlas.create_project(str(second_source), name="Second")

        target = self.atlas.request_merge(first["id"], [first["id"], second["id"]], "one project")
        self.assertEqual(target["merge"]["members"], [second["id"]])
        self.assertEqual(target["merge"]["note"], "one project")
        self.assertTrue(target["needs_review"])

        self.atlas.invalidate()
        member = self.atlas.get(second["id"])
        self.assertEqual(member["merge_into"], first["id"])
        self.assertTrue(member["needs_review"])

    def test_request_merge_requires_two_projects(self):
        project = self.atlas.create_project(str(self.source), name="Alone")
        with self.assertRaises(AtlasError):
            self.atlas.request_merge(project["id"], [project["id"]], "")

    def test_duplicate_ids_are_disambiguated(self):
        for name in ("one", "two"):
            group = self.workspace / name
            group.mkdir()
            (group / "project.yml").write_text(
                "id: same\nname: Same\n", encoding="utf-8"
            )
        ids = sorted(project["id"] for project in self.atlas.scan(force=True))
        self.assertEqual(ids, ["same", "same-2"])


if __name__ == "__main__":
    unittest.main()
