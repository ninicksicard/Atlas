import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from atlas.codeberg import (
    API_BASE,
    CodebergApi,
    CodebergError,
    connect,
    resolve_codeberg_auth_path,
)
from atlas.github import Auth, build_plan, execute_push, resolve_auth_path
from atlas.store import Atlas


class FakeResponse:
    def __init__(self, payload, status=200, headers=None):
        self._body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        self.status = status
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


PROFILE = {
    "login": "someone",
    "full_name": "Someone Else",
    "avatar_url": "https://codeberg.org/avatars/someone",
}


class AuthPathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_codeberg_path_is_separate_from_github(self):
        config = {
            "github": {"auth_file": str(self.base / "github.json")},
            "codeberg": {"auth_file": str(self.base / "codeberg.json")},
        }
        self.assertEqual(resolve_auth_path(config), self.base / "github.json")
        self.assertEqual(resolve_codeberg_auth_path(config), self.base / "codeberg.json")

    def test_environment_override(self):
        target = self.base / "from-env.json"
        with mock.patch.dict(os.environ, {"ATLAS_CODEBERG_AUTH": str(target)}):
            self.assertEqual(resolve_codeberg_auth_path({}), target)

    def test_default_names_are_provider_specific(self):
        home = self.base / "home"
        with mock.patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": ""}):
            with mock.patch("atlas.github._dir_is_writable", return_value=True):
                self.assertEqual(
                    resolve_codeberg_auth_path({}, workspace=str(self.base)),
                    home / ".config" / "project-atlas" / "codeberg.json",
                )
            with mock.patch("atlas.github._dir_is_writable", return_value=False):
                self.assertEqual(
                    resolve_codeberg_auth_path({}, workspace=str(self.base)),
                    self.base / ".atlas-work" / "codeberg.json",
                )


class ApiTest(unittest.TestCase):
    def test_user_maps_the_forgejo_profile_and_sends_the_token(self):
        response = FakeResponse(
            PROFILE, headers={"X-OAuth-Scopes": "read:user, write:repository"}
        )
        with mock.patch(
            "atlas.codeberg.urllib.request.urlopen", return_value=response
        ) as urlopen:
            profile = CodebergApi("secret-token").user()

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, f"{API_BASE}/user")
        self.assertEqual(request.get_header("Authorization"), "token secret-token")
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertEqual(profile["login"], "someone")
        self.assertEqual(profile["name"], "Someone Else")
        self.assertEqual(profile["avatar_url"], PROFILE["avatar_url"])
        self.assertEqual(profile["scopes"], ["read:user", "write:repository"])

    def test_repos_are_reduced_to_the_fields_atlas_shows(self):
        response = FakeResponse([
            {
                "full_name": "someone/demo",
                "private": True,
                "description": "Fixture",
                "updated_at": "2026-12-06T10:00:00Z",
                "ignored": "value",
            }
        ])
        with mock.patch("atlas.codeberg.urllib.request.urlopen", return_value=response):
            repos = CodebergApi("token").repos(limit=10)
        self.assertEqual(repos, [{
            "full_name": "someone/demo",
            "private": True,
            "description": "Fixture",
            "updated_at": "2026-12-06T10:00:00Z",
        }])

    def test_a_rejected_token_is_a_401_and_is_redacted(self):
        error = urllib.error.HTTPError(
            f"{API_BASE}/user",
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"message": "token secret-token is invalid"}'),
        )
        with mock.patch("atlas.codeberg.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(CodebergError) as caught:
                CodebergApi("secret-token").user()
        error.close()
        self.assertEqual(caught.exception.status, 401)
        self.assertIn("is invalid", str(caught.exception))
        self.assertNotIn("secret-token", str(caught.exception))

    def test_an_unreachable_instance_is_a_502(self):
        error = urllib.error.URLError("name resolution failed")
        with mock.patch("atlas.codeberg.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(CodebergError) as caught:
                CodebergApi("token", "http://127.0.0.1:9").user()
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("cannot reach", str(caught.exception))


class ConnectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.auth_path = self.base / "codeberg.json"
        self.auth = Auth(self.auth_path)
        self.config = {
            "codeberg": {
                "auth_file": str(self.auth_path),
                "api_base": "http://127.0.0.1:9",
            }
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_connect_validates_then_stores_the_profile(self):
        with mock.patch(
            "atlas.codeberg.urllib.request.urlopen",
            return_value=FakeResponse(PROFILE),
        ):
            status = connect("a-codeberg-token", self.config, self.auth)

        self.assertTrue(status["connected"])
        self.assertEqual(status["login"], "someone")
        self.assertEqual(self.auth.token(), "a-codeberg-token")
        self.assertEqual(stat.S_IMODE(self.auth.path.stat().st_mode), 0o600)
        self.assertNotIn("a-codeberg-token", json.dumps(status))
        self.assertTrue(status["token_hint"].endswith("oken"))

    def test_an_empty_or_space_separated_token_never_reaches_the_network(self):
        with mock.patch("atlas.codeberg.urllib.request.urlopen") as urlopen:
            with self.assertRaises(CodebergError):
                connect("", self.config, self.auth)
            with self.assertRaises(CodebergError):
                connect("two words", self.config, self.auth)
        urlopen.assert_not_called()
        self.assertFalse(self.auth.status()["connected"])

    def test_a_profile_without_a_login_is_refused(self):
        with mock.patch(
            "atlas.codeberg.urllib.request.urlopen",
            return_value=FakeResponse({"login": "", "full_name": "Nobody"}),
        ):
            with self.assertRaises(CodebergError):
                connect("a-codeberg-token", self.config, self.auth)
        self.assertFalse(self.auth.status()["connected"])


class RepositoryApiTest(unittest.TestCase):
    def test_a_missing_repository_is_none(self):
        error = urllib.error.HTTPError(
            f"{API_BASE}/repos/someone/demo", 404, "Not Found", {}, io.BytesIO(b"{}")
        )
        with mock.patch("atlas.codeberg.urllib.request.urlopen", side_effect=error):
            self.assertIsNone(CodebergApi("token").repo("someone", "demo"))
        error.close()

    def test_create_repo_posts_to_the_account_and_returns_the_repository(self):
        response = FakeResponse({"full_name": "someone/demo", "private": True}, status=201)
        with mock.patch(
            "atlas.codeberg.urllib.request.urlopen", return_value=response
        ) as urlopen:
            repo = CodebergApi("token").create_repo(
                "someone", "demo", private=True, description="Demo", login="someone"
            )

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, f"{API_BASE}/user/repos")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(repo["full_name"], "someone/demo")


class CodebergPushTest(unittest.TestCase):
    """Plan and push share the git plumbing with GitHub, against a bare remote."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        workspace = self.base / "workspace"
        self.project = workspace / "demo"
        self.project.mkdir(parents=True)
        (self.project / "main.py").write_text("print('hello')\n", encoding="utf-8")
        (self.project / "project.yml").write_text(
            "id: demo\nname: Demo\nsummary: Fixture.\nrole: software\n",
            encoding="utf-8",
        )
        (self.project / "project.ui.yml").write_text(
            "version: 1\n"
            "actions:\n  push_ok: true\n  codeberg_push_ok: true\n"
            "github:\n  repo: someone/elsewhere\n"
            "codeberg:\n  repo: someone/demo\n  visibility: private\n"
            "  branch: main\n  create: true\n",
            encoding="utf-8",
        )
        self.auth_path = self.base / "codeberg.json"
        self.auth = Auth(self.auth_path)
        self.auth.save("a-codeberg-token", {"login": "someone"})
        self.bare = self.base / "remote.git"
        self.env = {
            "GIT_AUTHOR_NAME": "Atlas Test",
            "GIT_AUTHOR_EMAIL": "atlas@example.invalid",
            "GIT_COMMITTER_NAME": "Atlas Test",
            "GIT_COMMITTER_EMAIL": "atlas@example.invalid",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(self.bare)],
            check=True, capture_output=True, env={**os.environ, **self.env},
        )
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.atlas = Atlas(
            [{"label": "workspace", "path": str(workspace), "writable": True}],
            scan_depth=3,
        )
        self.config = {
            "codeberg": {
                "auth_file": str(self.auth_path),
                "api_base": "http://127.0.0.1:9",
            }
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_plan_reads_the_codeberg_block(self):
        plan = build_plan(
            self.atlas, self.atlas.get("demo"), self.config, self.auth,
            remote_url=str(self.bare), provider="codeberg",
        )
        self.assertTrue(plan["ready"], plan["blockers"])
        self.assertEqual(plan["provider"], "codeberg")
        self.assertEqual(plan["target"]["repo"], "someone/demo")

    def test_push_records_codeberg_and_clears_only_its_mark(self):
        report = execute_push(
            self.atlas, "demo", self.config, self.auth,
            yes=True, remote_url=str(self.bare), provider="codeberg",
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["provider"], "codeberg")
        project = self.atlas.get("demo")
        self.assertFalse(project["actions"]["codeberg_push_ok"])
        self.assertTrue(project["actions"]["push_ok"])
        self.assertEqual(project["codeberg"]["repo"], "someone/demo")
        self.assertEqual(project["codeberg"]["last_push"]["commit"], report["commit"])
        self.assertIn(
            ("codeberg", report["url"]),
            {(link["kind"], link["target"]) for link in project["links"]},
        )

        log = subprocess.run(
            ["git", "--git-dir", str(self.bare), "log", "--oneline"],
            capture_output=True, text=True, check=True, env={**os.environ, **self.env},
        ).stdout
        self.assertIn("Add Demo from Project Atlas", log)


if __name__ == "__main__":
    unittest.main()
