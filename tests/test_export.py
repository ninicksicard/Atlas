import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from atlas import export


class StreamTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name) / "demo"
        (self.folder / "sub").mkdir(parents=True)
        (self.folder / "main.py").write_text("print('hi')\n", encoding="utf-8")
        (self.folder / "sub" / "module.py").write_text("x = 1\n", encoding="utf-8")
        (self.folder / "empty").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def names(self) -> list[str]:
        buffer = io.BytesIO()
        export.stream(self.folder, "demo", buffer)
        buffer.seek(0)
        with tarfile.open(fileobj=buffer, mode="r:gz") as tar:
            return tar.getnames()

    def test_archive_has_one_top_level_folder(self):
        names = self.names()
        self.assertIn("demo", names)
        self.assertIn("demo/main.py", names)
        self.assertIn("demo/sub/module.py", names)
        for name in names:
            self.assertTrue(name == "demo" or name.startswith("demo/"), name)

    def test_empty_directories_survive(self):
        self.assertIn("demo/empty", self.names())

    def test_build_output_and_environments_are_skipped(self):
        (self.folder / "node_modules" / "pkg").mkdir(parents=True)
        (self.folder / "node_modules" / "pkg" / "index.js").write_text("//\n", encoding="utf-8")
        (self.folder / ".venv" / "lib").mkdir(parents=True)
        (self.folder / ".venv" / "lib" / "x.py").write_text("x\n", encoding="utf-8")
        (self.folder / "__pycache__").mkdir()
        (self.folder / "__pycache__" / "main.pyc").write_bytes(b"\0")
        (self.folder / "stale.pyc").write_bytes(b"\0")
        (self.folder / ".stfolder").mkdir()

        names = self.names()
        for blocked in ("node_modules", ".venv", "__pycache__", ".stfolder", "stale.pyc"):
            self.assertNotIn(f"demo/{blocked}", names)
        self.assertIn("demo/main.py", names)

    def test_symlinks_are_kept_as_links(self):
        (self.folder / "link.py").symlink_to("main.py")
        buffer = io.BytesIO()
        export.stream(self.folder, "demo", buffer)
        buffer.seek(0)
        with tarfile.open(fileobj=buffer, mode="r:gz") as tar:
            member = tar.getmember("demo/link.py")
            self.assertTrue(member.issym())
            self.assertEqual(member.linkname, "main.py")

    def test_measure_and_oversize(self):
        total, count = export.measure(self.folder, 10**9)
        self.assertGreater(total, 0)
        self.assertGreaterEqual(count, 2)

        total, count = export.measure(self.folder, 1)
        self.assertGreater(total, 1)
        self.assertGreaterEqual(count, 1)


class InspectTest(unittest.TestCase):
    def test_missing_folder_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = {"card_path": str(Path(tmp) / "gone" / "project.yml")}
            with self.assertRaises(export.ArchiveError):
                export.inspect(project, 10**9)

    def test_oversize_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "demo"
            folder.mkdir()
            (folder / "big.bin").write_bytes(b"x" * 4096)
            project = {"card_path": str(folder / "project.yml")}
            info = export.inspect(project, 1024)
            self.assertTrue(info["oversize"])
            self.assertGreater(info["bytes"], 1024)


class ChunkedWriterTest(unittest.TestCase):
    def test_frames_like_http_chunked(self):
        out = io.BytesIO()
        writer = export.ChunkedWriter(out, chunk_size=4)
        writer.write(b"hello")
        writer.write(b"!")
        writer.finish()
        self.assertEqual(out.getvalue(), b"4\r\nhell\r\n2\r\no!\r\n0\r\n\r\n")
