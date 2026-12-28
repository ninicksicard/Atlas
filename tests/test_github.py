import json
import os
import stat
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from atlas.github import (
    Auth,
    GitHubError,
    build_plan,
    execute_push,
    parse_repo,
    repo_status,
    resolve_auth_path,
    scan_secrets,
)
from atlas.store import Atlas

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Atlas Test",
    "GIT_AUTHOR_EMAIL": "atlas@example.invalid",
    "GIT_COMMITTER_NAME": "Atlas Test",
    "GIT_COMMITTER_EMAIL": "atlas@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}


class GitTestCase(unittest.TestCase):
    """Temp workspace, a card, and a bare repository acting as the remote."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.workspace = self.base / "workspace"
        self.project = self.workspace / "demo"
        self.project.mkdir(parents=True)
        (self.project / "main.py").write_text("print('hello')\n", encoding="utf-8")
        (self.project / "README.md").write_text("# Demo\n", encoding="utf-8")
        self.write_card()
        self.auth_path = self.base / "github.json"
        self.bare = self.base / "remote.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(self.bare)],
            check=True, capture_output=True, env={**os.environ, **GIT_ENV},
        )
        self.atlas = Atlas(
            [{"label": "workspace", "path": str(self.workspace), "writable": True}],
            scan_depth=3,
        )
        self.config = {
            "roots": [{"label": "workspace", "path": str(self.workspace), "writable": True}],
            # api_base points at a closed port: the tests never touch the network.
            "github": {"auth_file": str(self.auth_path), "api_base": "http://127.0.0.1:9"},
        }
        self.auth = Auth(self.auth_path)
        self.auth.save("ghp_" + "c" * 36, {
            "login": "ninicksicard",
            "name": "Atlas Test",
            "avatar_url": "https://example.invalid/a.png",
            "scopes": ["repo"],
        })
        for key, value in GIT_ENV.items():
            self.addCleanup(self._restore_env, key, os.environ.get(key))
            os.environ[key] = value

    @staticmethod
    def _restore_env(key, value):
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

    def tearDown(self):
        self.tmp.cleanup()

    def write_card(self, push_ok=True, repo="ninicksicard/demo"):
        (self.project / "project.yml").write_text(
            "id: demo\nname: Demo\nsummary: Fixture.\nrole: software\n",
            encoding="utf-8",
        )
        (self.project / "project.ui.yml").write_text(
            "version: 1\n"
            "actions:\n  push_ok: %s\n  rename_ok: false\n"
            "github:\n"
            f"  repo: {repo}\n  visibility: private\n  branch: main\n  create: true\n"
            % ("true" if push_ok else "false"),
            encoding="utf-8",
        )


class AuthStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_path_precedence(self):
        config = {"github": {"auth_file": str(self.base / "from-config.json")}}
        self.assertEqual(resolve_auth_path(config), self.base / "from-config.json")
        self.assertEqual(
            resolve_auth_path({}, explicit=str(self.base / "explicit.json")),
            self.base / "explicit.json",
        )
        with mock.patch.dict(os.environ, {"HOME": str(self.base / "home"), "XDG_CONFIG_HOME": ""}):
            with mock.patch("atlas.github._dir_is_writable", return_value=True):
                self.assertEqual(
                    resolve_auth_path({}, workspace=str(self.base)),
                    self.base / "home" / ".config" / "project-atlas" / "github.json",
                )
            with mock.patch("atlas.github._dir_is_writable", return_value=False):
                self.assertEqual(
                    resolve_auth_path({}, workspace=str(self.base)),
                    self.base / ".atlas-work" / "github.json",
                )

    def test_an_existing_token_wins_over_writability(self):
        """The server may write ~/.config while a sandboxed CLI may not.

        Both must resolve to the file that already exists, or the agent would
        report "not connected" for an account the UI shows as connected.
        """
        home = self.base / "home"
        preferred = home / ".config" / "project-atlas" / "github.json"
        preferred.parent.mkdir(parents=True)
        preferred.write_text('{"token": "x"}\n', encoding="utf-8")
        fallback = self.base / ".atlas-work" / "github.json"

        with mock.patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": ""}):
            self.assertEqual(resolve_auth_path({}, workspace=str(self.base)), preferred)

        # A token written by a sandboxed server is found again on its own, even
        # though ~/.config would be the first choice for a writable server.
        preferred.unlink()
        fallback.parent.mkdir(parents=True)
        fallback.write_text('{"token": "y"}\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(self.base / "elsewhere")}), \
                mock.patch("atlas.github._dir_is_writable", return_value=False):
            self.assertEqual(resolve_auth_path({}, workspace=str(self.base)), fallback)

    def test_save_is_private_and_status_never_leaks_the_token(self):
        auth = Auth(self.base / "config" / "github.json")
        token = "ghp_" + "d" * 36
        auth.save(token, {"login": "someone", "scopes": ["repo"]})
        self.assertEqual(stat.S_IMODE(auth.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(auth.path.parent.stat().st_mode), 0o700)
        status = auth.status()
        self.assertTrue(status["connected"])
        self.assertTrue(status["token_hint"].endswith(token[-4:]))
        self.assertNotIn(token, json.dumps(status))
        self.assertEqual(auth.token(), token)
        self.assertEqual(auth.load()["token"], token)

    def test_clear_forgets_the_token(self):
        auth = Auth(self.base / "github.json")
        auth.save("ghp_" + "e" * 36, {"login": "someone"})
        self.assertTrue(auth.clear())
        self.assertFalse(auth.status()["connected"])
        self.assertIsNone(auth.token())
        self.assertFalse(auth.clear())


class RepoNameTest(unittest.TestCase):
    def test_accepts_the_forms_a_human_types(self):
        self.assertEqual(parse_repo("ninicksicard/cat-toy"), ("ninicksicard", "cat-toy"))
        self.assertEqual(parse_repo("https://github.com/ninicksicard/cat-toy"), ("ninicksicard", "cat-toy"))
        self.assertEqual(parse_repo("git@github.com:ninicksicard/cat-toy.git"), ("ninicksicard", "cat-toy"))
        self.assertEqual(parse_repo("cat-toy", "ninicksicard"), ("ninicksicard", "cat-toy"))

    def test_rejects_nonsense(self):
        with self.assertRaises(GitHubError):
            parse_repo("")
        with self.assertRaises(GitHubError):
            parse_repo("cat-toy")  # no owner and no account
        with self.assertRaises(GitHubError):
            parse_repo("a/b/c")


class SecretScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        (self.folder / "ok.py").write_text("value = 1\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_filename_rules_block(self):
        (self.folder / ".env").write_text("A=1\n", encoding="utf-8")
        (self.folder / "networks.json").write_text("{}\n", encoding="utf-8")
        found = scan_secrets(self.folder, [".env", "networks.json", "ok.py"])
        blocked = {item["path"] for item in found if item["blocking"]}
        self.assertEqual(blocked, {".env", "networks.json"})

    def test_token_shapes_block_and_passwords_warn(self):
        (self.folder / "leak.py").write_text(
            'TOKEN = "ghp_' + "f" * 36 + '"\n', encoding="utf-8"
        )
        (self.folder / "doc.md").write_text('password = "correct horse"\n', encoding="utf-8")
        found = {item["path"]: item for item in scan_secrets(self.folder, ["leak.py", "doc.md"])}
        self.assertTrue(found["leak.py"]["blocking"])
        self.assertFalse(found["doc.md"]["blocking"])

    def test_clean_tree_reports_nothing(self):
        self.assertEqual(scan_secrets(self.folder, ["ok.py"]), [])


class PlanTest(GitTestCase):
    def test_plan_reports_files_and_the_target(self):
        plan = build_plan(
            self.atlas, self.atlas.get("demo"), self.config, self.auth,
            remote_url=str(self.bare),
        )
        self.assertTrue(plan["ready"])
        self.assertEqual(plan["target"]["repo"], "ninicksicard/demo")
        self.assertEqual(plan["target"]["visibility"], "private")
        self.assertEqual(plan["files"]["count"], 4)  # two sources + both cards
        self.assertFalse(plan["repository"]["is_repo"])
        self.assertEqual(plan["secrets"], [])

    def test_a_secret_file_blocks_the_plan(self):
        (self.project / ".env").write_text("TOKEN=1\n", encoding="utf-8")
        plan = build_plan(
            self.atlas, self.atlas.get("demo"), self.config, self.auth,
            remote_url=str(self.bare),
        )
        self.assertFalse(plan["ready"])
        self.assertTrue(any(".env" in blocker for blocker in plan["blockers"]))

    def test_ignore_rules_excuse_a_secret_file(self):
        (self.project / ".env").write_text("TOKEN=1\n", encoding="utf-8")
        (self.project / ".gitignore").write_text(".env\n", encoding="utf-8")
        plan = build_plan(
            self.atlas, self.atlas.get("demo"), self.config, self.auth,
            remote_url=str(self.bare),
        )
        self.assertTrue(plan["ready"], plan["blockers"])

    def test_missing_repository_and_account_are_reported(self):
        self.write_card(repo="")
        Auth(self.auth_path).clear()
        plan = build_plan(self.atlas, self.atlas.get("demo"), self.config, self.auth)
        self.assertFalse(plan["ready"])
        joined = " ".join(plan["blockers"])
        self.assertIn("no repository is set", joined)
        self.assertIn("not connected", joined)

    def test_a_nested_folder_is_refused(self):
        subprocess.run(["git", "init", "-q"], cwd=self.workspace, check=True,
                       capture_output=True, env={**os.environ, **GIT_ENV})
        plan = build_plan(
            self.atlas, self.atlas.get("demo"), self.config, self.auth,
            remote_url=str(self.bare),
        )
        self.assertFalse(plan["ready"])
        self.assertIn("sits inside the repository", " ".join(plan["blockers"]))

    def test_foreign_origin_is_refused(self):
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.project, check=True,
                       capture_output=True, env={**os.environ, **GIT_ENV})
        subprocess.run(["git", "remote", "add", "origin", str(self.base / "elsewhere.git")],
                       cwd=self.project, check=True, capture_output=True,
                       env={**os.environ, **GIT_ENV})
        plan = build_plan(self.atlas, self.atlas.get("demo"), self.config, self.auth)
        self.assertFalse(plan["ready"])
        self.assertIn("origin points outside GitHub", " ".join(plan["blockers"]))


class PushTest(GitTestCase):
    def test_refuses_without_confirmation(self):
        with self.assertRaises(GitHubError) as caught:
            execute_push(self.atlas, "demo", self.config, self.auth, remote_url=str(self.bare))
        self.assertIn("--yes", str(caught.exception))

    def test_push_commits_records_and_clears_the_mark(self):
        report = execute_push(
            self.atlas, "demo", self.config, self.auth,
            yes=True, remote_url=str(self.bare),
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["branch"], "main")

        remote_log = subprocess.run(
            ["git", "--git-dir", str(self.bare), "log", "--oneline"],
            capture_output=True, text=True, check=True, env={**os.environ, **GIT_ENV},
        ).stdout
        self.assertIn("Add Demo from Project Atlas", remote_log)

        tree = subprocess.run(
            ["git", "--git-dir", str(self.bare), "ls-tree", "-r", "--name-only", "main"],
            capture_output=True, text=True, check=True, env={**os.environ, **GIT_ENV},
        ).stdout.split()
        self.assertIn("main.py", tree)
        self.assertIn("project.yml", tree)

        project = self.atlas.get("demo")
        self.assertFalse(project["actions"]["push_ok"])
        self.assertEqual(project["github"]["last_push"]["commit"], report["commit"])
        self.assertEqual(project["github"]["repo"], "ninicksicard/demo")
        self.assertIn(
            ("github", report["url"]),
            {(link["kind"], link["target"]) for link in project["links"]},
        )
        self.assertNotIn("push_ok: true", (self.project / "project.ui.yml").read_text(encoding="utf-8"))

    def test_the_token_never_reaches_git_config(self):
        execute_push(
            self.atlas, "demo", self.config, self.auth,
            yes=True, remote_url=str(self.bare),
        )
        config_text = (self.project / ".git" / "config").read_text(encoding="utf-8")
        self.assertNotIn("ghp_", config_text)
        self.assertNotIn("x-access-token", config_text)

    def test_a_second_push_updates_and_a_clean_tree_is_a_no_op(self):
        execute_push(self.atlas, "demo", self.config, self.auth, yes=True, remote_url=str(self.bare))
        (self.project / "main.py").write_text("print('changed')\n", encoding="utf-8")
        second = execute_push(
            self.atlas, "demo", self.config, self.auth,
            yes=True, remote_url=str(self.bare),
        )
        self.assertTrue(any("Update Demo from Project Atlas" in step for step in second["steps"]), second["steps"])
        clean = execute_push(
            self.atlas, "demo", self.config, self.auth,
            yes=True, remote_url=str(self.bare),
        )
        self.assertFalse(any(step.startswith("committed") for step in clean["steps"]))

    def test_card_backups_are_kept_out_of_the_repository(self):
        (self.project / "project.ui.yml.bak").write_text("stale: true\n", encoding="utf-8")
        execute_push(self.atlas, "demo", self.config, self.auth, yes=True, remote_url=str(self.bare))
        tree = subprocess.run(
            ["git", "--git-dir", str(self.bare), "ls-tree", "-r", "--name-only", "main"],
            capture_output=True, text=True, check=True, env={**os.environ, **GIT_ENV},
        ).stdout
        self.assertNotIn("project.ui.yml.bak", tree)

    def test_blocked_plan_stops_the_push(self):
        (self.project / ".env").write_text("TOKEN=1\n", encoding="utf-8")
        with self.assertRaises(GitHubError) as caught:
            execute_push(self.atlas, "demo", self.config, self.auth, yes=True, remote_url=str(self.bare))
        self.assertIn(".env", str(caught.exception))
        self.assertTrue(self.atlas.get("demo")["actions"]["push_ok"])


class RepoStatusTest(GitTestCase):
    def test_badge_moves_from_in_sync_to_ahead(self):
        execute_push(
            self.atlas, "demo", self.config, self.auth,
            yes=True, remote_url=str(self.bare),
        )
        self.assertEqual(repo_status(self.project)["verdict"], "in-sync")

        (self.project / "main.py").write_text("print('changed')\n", encoding="utf-8")
        subprocess.run(
            ["git", "commit", "-am", "local change"], cwd=self.project, check=True,
            capture_output=True, env={**os.environ, **GIT_ENV},
        )
        status = repo_status(self.project)
        self.assertEqual(status["ahead"], 1)
        self.assertEqual(status["behind"], 0)
        self.assertEqual(status["verdict"], "ahead")


class CardRoundTripTest(GitTestCase):
    def test_save_ui_writes_the_github_destination_and_keeps_last_push(self):
        execute_push(self.atlas, "demo", self.config, self.auth, yes=True, remote_url=str(self.bare))
        before = self.atlas.get("demo")["github"]["last_push"]
        project = self.atlas.save_ui("demo", {
            "actions": {"push_ok": True},
            "github": {"repo": "ninicksicard/demo", "visibility": "public", "branch": "trunk", "create": False},
        })
        self.assertTrue(project["actions"]["push_ok"])
        self.assertEqual(project["github"]["visibility"], "public")
        self.assertEqual(project["github"]["branch"], "trunk")
        self.assertFalse(project["github"]["create"])
        self.assertEqual(project["github"]["last_push"]["commit"], before["commit"])

    def test_unknown_github_keys_survive_a_ui_save(self):
        ui = self.project / "project.ui.yml"
        ui.write_text(ui.read_text() + "  hand_written: keep me\n", encoding="utf-8")
        self.atlas.save_ui("demo", {"actions": {"push_ok": False}, "github": {"repo": "a/b"}})
        self.assertIn("hand_written: keep me", ui.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
