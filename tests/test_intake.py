import tempfile
import unittest
import zipfile
from pathlib import Path

from atlas.intake import part_category, run_intake, tokenize


class TokenTest(unittest.TestCase):
    def test_tokenize_keeps_model_names_and_dimensions(self):
        tokens = tokenize("BIGTREETECH MANTA M8P V2.0 120mm fan")
        self.assertIn("m8p", tokens)
        self.assertIn("manta", tokens)
        self.assertIn("120mm", tokens)
        self.assertIn("fan", tokens)

    def test_part_categories(self):
        self.assertEqual(part_category({"noctua", "fan"}), "fans")
        self.assertEqual(part_category({"wx", "psu"}), "psu")
        self.assertIsNone(part_category({"salsa", "jar"}))


class IntakeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.project = self.root / "printer"
        self.project.mkdir()
        (self.project / "BTT M8P").mkdir()
        (self.project / "base_plate.scad").write_text("// base plate\n", encoding="utf-8")

        # A SolidCraft-style document with an embedded fan STEP.
        self.fan_bytes = b"solid fan step\n"
        with zipfile.ZipFile(self.project / "base_plate.sc", "w") as archive:
            archive.writestr("document.json", '{"name": "base_plate"}')
            archive.writestr("blobs/fan.step", self.fan_bytes)

        self.downloads = self.root / "Downloads"
        self.downloads.mkdir()
        (self.downloads / "case_fan_120mm.stp").write_bytes(self.fan_bytes)
        (self.downloads / "noctua_nf-a12_fan.stl").write_bytes(b"a different fan\n")
        (self.downloads / "BIGTREETECH MANTA M8P V2.0.pdf").write_bytes(b"board docs\n")
        (self.downloads / "notes.txt").write_text("not a part\n", encoding="utf-8")

        self.library = self.root / "library"
        self.library.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self):
        return run_intake(
            downloads=self.downloads,
            project_paths=[self.project],
            card=None,
            context_text=["baseplate 120mm fan mount Manta M8P"],
            libraries=[{"name": "workspace-library", "path": str(self.library), "writable": True}],
            days=2,
            since=None,
        )

    def test_classifies_project_library_and_embedded(self):
        report = self._run()
        by_name = {item["name"]: item for item in report["items"]}

        self.assertEqual(by_name["BIGTREETECH MANTA M8P V2.0.pdf"]["disposition"], "project")
        self.assertEqual(by_name["noctua_nf-a12_fan.stl"]["disposition"], "library")
        self.assertEqual(by_name["case_fan_120mm.stp"]["disposition"], "duplicate")
        self.assertTrue(
            any(dup["kind"] == "embedded" for dup in by_name["case_fan_120mm.stp"]["duplicates"])
        )
        self.assertIn("fans/120mm", by_name["noctua_nf-a12_fan.stl"]["suggestion"]["target"])
        self.assertEqual(by_name["notes.txt"]["disposition"], "ignore")

    def test_archive_matching_an_extracted_folder_is_duplicate(self):
        # The extracted folder lives beside the project, as Manta-M8P does.
        extracted = self.root / "Manta-M8P-master"
        extracted.mkdir()
        archive_path = self.downloads / "Manta-M8P-master.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("README.md", "board source\n")

        report = self._run()
        item = next(item for item in report["items"] if item["name"] == "Manta-M8P-master.zip")
        self.assertEqual(item["disposition"], "duplicate")
        self.assertTrue(any(dup["kind"] == "extracted" for dup in item["duplicates"]))


if __name__ == "__main__":
    unittest.main()
