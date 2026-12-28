"""Forge connection, preflight checks and push.

Rules this module keeps, matching the rest of Project Atlas:

* The token lives in one file outside the workspace (``~/.config`` by default,
  mode 0600). It is never written to ``project.ui.yml``, never returned by the
  JSON API, never put in argv and never stored in ``.git/config``: a push hands
  it to git through a one-shot credential helper that reads the environment.
* The UI only records intent (``actions.push_ok`` / ``actions.codeberg_push_ok``
  plus a ``github`` or ``codeberg`` block). A push happens when the agent runs
  ``atlasctl github push`` or ``atlasctl codeberg push``, after the user
  confirmed the plan.
* A push refuses to run when a credential-looking file would be committed.

The git plumbing, secret scan and plan are provider-neutral; GitHub stays the
default so existing callers are unchanged.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .store import Atlas, AtlasError, today

API_BASE = "https://api.github.com"
WEB_BASE = "https://github.com"

# Files whose name alone is enough to block a push.
SECRET_NAMES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^\.env(\..+)?$"), "dotenv file"),
    (re.compile(r"^\.(netrc|npmrc|pypirc|htpasswd)$"), "credential file"),
    (re.compile(r"^id_(rsa|dsa|ecdsa|ed25519)(\.pub)?$"), "ssh key"),
    (re.compile(r".*\.(pem|key|p12|pfx|jks|keystore)$"), "key material"),
    (re.compile(r"^(networks|mqtt_config)\.json$"), "network credentials"),
    (re.compile(r"^ugit_token\.py$"), "device token"),
    (re.compile(r"^(secrets?|credentials?)(\..+)?$"), "secrets file"),
    (re.compile(r"^(\.?aws|\.?ssh)/"), "cloud/ssh credentials"),
]

# High-confidence token shapes: a match is blocking.
SECRET_CONTENT = re.compile(
    rb"gh[pousr]_[A-Za-z0-9]{30,}"
    rb"|github_pat_[A-Za-z0-9_]{40,}"
    rb"|AKIA[0-9A-Z]{16}"
    rb"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    rb"|xox[baprs]-[A-Za-z0-9-]{10,}"
)

# Softer shapes: reported, not blocking. Tutorials and fixtures trip these.
PASSWORD_ASSIGN = re.compile(
    rb"(?i)(password|passwd|secret|api[_-]?key|auth[_-]?token)\s*[:=]\s*['\"][^'\"]{8,}['\"]"
)

TEXT_EXTS = {
    ".py", ".md", ".txt", ".json", ".yml", ".yaml", ".toml", ".ini", ".cfg",
    ".conf", ".sh", ".js", ".ts", ".html", ".c", ".h", ".cpp", ".hpp", ".ino",
    ".cs", ".java", ".go", ".rs", ".php", ".rb", ".env", ".sql", ".bin",
}

ATLAS_NOISE = [
    "*.bak",
    "*.pyc",
    "__pycache__/",
    ".atlas-*",
    "project.ui.yml.bak",
    # Syncthing's own folder marker, left behind by sharing a project.
    ".stfolder/",
]

REPO_PART = re.compile(r"^[A-Za-z0-9._-]{1,100}$")

# Everything that differs between the two forges. GitHub keeps the original
# constants above; Codeberg runs Forgejo, so only the host and token shape
# change.
FORGES: dict[str, dict[str, str]] = {
    "github": {
        "label": "GitHub",
        "api_base": API_BASE,
        "web_base": WEB_BASE,
        "remote_host": "github.com",
        "token_env": "ATLAS_GITHUB_TOKEN",
        "credential_user": "x-access-token",
    },
    "codeberg": {
        "label": "Codeberg",
        "api_base": "https://codeberg.org/api/v1",
        "web_base": "https://codeberg.org",
        "remote_host": "codeberg.org",
        "token_env": "ATLAS_CODEBERG_TOKEN",
        # Forgejo accepts any Basic-auth username with the token as password.
        "credential_user": "oauth2",
    },
}


def _remote_pattern(host: str) -> re.Pattern[str]:
    escaped = re.escape(host)
    return re.compile(
        r"^(?:https?://(?:[^@/]+@)?" + escaped + r"/|git@" + escaped + r":|ssh://git@"
        + escaped + r"/)(?P<owner>[^/]+)/(?P<name>[^/]+?)(?:\.git)?/?$",
        re.IGNORECASE,
    )


FORGE_REMOTE = {key: _remote_pattern(value["remote_host"]) for key, value in FORGES.items()}
GITHUB_REMOTE = FORGE_REMOTE["github"]


class ForgeError(AtlasError):
    """A forge problem with a message worth showing verbatim."""


# Kept as an alias so existing imports and ``except GitHubError`` still work for
# both forges.
GitHubError = ForgeError


def forge(provider: str = "github") -> dict[str, str]:
    """Return the settings for a supported push provider."""
    try:
        return FORGES[provider]
    except KeyError as exc:
        raise ForgeError(f"unknown push provider {provider!r}") from exc


def _now() -> str:
    return dt.datetime.now().replace(microsecond=0).isoformat()


def _redact(text: str, token: str | None = None) -> str:
    if token:
        text = text.replace(token, "***")
    return re.sub(r"https://[^@\s/]+@", "https://", text)


# -- token storage -----------------------------------------------------------


def _dir_is_writable(path: Path) -> bool:
    """Probe by writing; the app can run inside a read-only sandbox."""
    probe = path / ".atlas-write-probe"
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def resolve_auth_path(
    config: dict[str, Any],
    workspace: str | None = None,
    explicit: str | None = None,
    *,
    provider: str = "github",
    filename: str | None = None,
    env_var: str | None = None,
) -> Path:
    """Where a forge's token file lives.

    ``<provider>.auth_file`` in config.json wins, then
    ``$ATLAS_<PROVIDER>_AUTH``, then an existing file (the user config directory
    first, then the workspace fallback), then the first writable candidate.

    The defaults are GitHub's path, so existing callers are unchanged. Codeberg
    passes its own provider name and gets ``codeberg.json`` next to
    ``github.json``.

    Order matters: the web server may be allowed to write ``~/.config`` while an
    agent-run CLI is not. Both must resolve to the *same* file when one exists,
    and only a fresh connect needs a writable directory.
    """
    if explicit:
        return Path(explicit).expanduser()
    settings = config.get(provider) or {}
    if settings.get("auth_file"):
        return Path(str(settings["auth_file"])).expanduser()
    env_var = env_var or f"ATLAS_{provider.upper()}_AUTH"
    if os.environ.get(env_var):
        return Path(os.environ[env_var]).expanduser()

    filename = filename or f"{provider}.json"
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    fallback_root = Path(workspace) if workspace else (Path.home() / "Projects")
    candidates = [
        xdg / "project-atlas" / filename,
        fallback_root / ".atlas-work" / filename,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    for candidate in candidates:
        if _dir_is_writable(candidate.parent):
            return candidate
    return candidates[-1]


class Auth:
    """A stored forge token and what the API said about it.

    The payload is provider-neutral; GitHub and Codeberg each keep one of these
    in their own file.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser()

    # -- io

    def load(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or not data.get("token"):
            return None
        return data

    def token(self) -> str | None:
        data = self.load()
        return str(data["token"]) if data else None

    def save(self, token: str, profile: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "version": 1,
            "token": token,
            "login": str(profile.get("login") or ""),
            "name": str(profile.get("name") or ""),
            "avatar_url": str(profile.get("avatar_url") or ""),
            "scopes": [str(scope) for scope in (profile.get("scopes") or [])],
            "connected_at": (self.load() or {}).get("connected_at") or _now(),
            "verified_at": _now(),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
                handle.write("\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            if tmp.exists():
                tmp.unlink()
        return payload

    def clear(self) -> bool:
        removed = False
        for candidate in (self.path, self.path.with_name(self.path.name + ".tmp")):
            try:
                candidate.unlink()
                removed = True
            except FileNotFoundError:
                pass
        return removed

    # -- view

    def status(self) -> dict[str, Any]:
        """Everything the UI needs, and nothing it should not have."""
        data = self.load()
        if not data:
            return {
                "connected": False,
                "auth_file": str(self.path),
                "token_hint": None,
            }
        token = str(data["token"])
        hint = f"…{token[-4:]}" if len(token) > 8 else "…"
        return {
            "connected": True,
            "login": data.get("login") or "",
            "name": data.get("name") or "",
            "avatar_url": data.get("avatar_url") or "",
            "scopes": data.get("scopes") or [],
            "connected_at": data.get("connected_at") or "",
            "verified_at": data.get("verified_at") or "",
            "auth_file": str(self.path),
            "token_hint": hint,
        }


# -- API client --------------------------------------------------------------


class GitHubApi:
    def __init__(self, token: str, api_base: str = API_BASE) -> None:
        self.token = token
        self.api_base = api_base.rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        allow: tuple[int, ...] = (200, 201),
    ) -> tuple[Any, Any]:
        url = f"{self.api_base}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        request.add_header("User-Agent", "ProjectAtlas/0.1")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                body = response.read()
                headers = response.headers
                if response.status not in allow:
                    raise GitHubError(f"GitHub answered {response.status} for {path}", 502)
                return (json.loads(body) if body else None), headers
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                parsed = json.loads(exc.read() or b"{}")
                detail = str(parsed.get("message") or "")
            except (OSError, ValueError):
                detail = ""
            raise GitHubError(
                f"GitHub answered {exc.code} for {path}" + (f": {detail}" if detail else ""),
                401 if exc.code == 401 else 502,
            ) from exc
        except urllib.error.URLError as exc:
            raise GitHubError(f"cannot reach {self.api_base}: {exc.reason}", 502) from exc

    def user(self) -> dict[str, Any]:
        data, headers = self.request("GET", "/user")
        scopes = [
            scope.strip()
            for scope in str(headers.get("X-OAuth-Scopes") or "").split(",")
            if scope.strip()
        ]
        return {
            "login": data.get("login") or "",
            "name": data.get("name") or "",
            "avatar_url": data.get("avatar_url") or "",
            "scopes": scopes,
        }

    def repo(self, owner: str, name: str) -> dict[str, Any] | None:
        try:
            data, _ = self.request("GET", f"/repos/{owner}/{name}")
        except GitHubError as exc:
            if "404" in str(exc):
                return None
            raise
        return data

    def create_repo(
        self, owner: str, name: str, *, private: bool, description: str, login: str
    ) -> dict[str, Any]:
        payload = {
            "name": name,
            "private": private,
            "description": description[:350],
            "has_issues": True,
            "has_wiki": False,
            "auto_init": False,
        }
        path = "/user/repos" if owner.lower() == login.lower() else f"/orgs/{owner}/repos"
        try:
            data, _ = self.request("POST", path, payload, allow=(200, 201))
        except GitHubError as exc:
            if "422" in str(exc):  # already exists, created meanwhile
                existing = self.repo(owner, name)
                if existing:
                    return existing
            if "403" in str(exc) or "404" in str(exc):
                raise GitHubError(
                    "this token cannot create repositories in "
                    f"{owner}. Create {owner}/{name} on GitHub first, or use a token "
                    "with the classic 'repo' scope / Administration: write.",
                    403,
                ) from exc
            raise
        return data

    def repos(self, limit: int = 100) -> list[dict[str, Any]]:
        data, _ = self.request(
            "GET",
            "/user/repos?per_page=100&sort=updated&affiliation=owner,collaborator,organization_member",
        )
        items = [
            {
                "full_name": repo.get("full_name") or "",
                "private": bool(repo.get("private")),
                "description": repo.get("description") or "",
                "updated_at": repo.get("updated_at") or "",
            }
            for repo in (data or [])
            if isinstance(repo, dict)
        ]
        return items[:limit]


def forge_api(provider: str, token: str, config: dict[str, Any]) -> Any:
    """Build the API client for a provider, honouring its configured base URL."""
    settings = forge(provider)
    configured = config.get(provider) or {}
    api_base = str(configured.get("api_base") or settings["api_base"])
    if provider == "codeberg":
        # Imported here so ``codeberg`` can keep importing this module.
        from .codeberg import CodebergApi

        return CodebergApi(token, api_base)
    return GitHubApi(token, api_base)


def connect(token: str, config: dict[str, Any], auth: Auth) -> dict[str, Any]:
    """Validate a token against the API, then store it."""
    token = token.strip()
    if not token:
        raise GitHubError("a token is required")
    if any(character.isspace() for character in token):
        raise GitHubError("that does not look like a token: it contains whitespace")
    settings = config.get("github") or {}
    api = GitHubApi(token, str(settings.get("api_base") or API_BASE))
    profile = api.user()
    if not profile["login"]:
        raise GitHubError("GitHub did not return an account for that token", 502)
    auth.save(token, profile)
    return auth.status()


# -- repository naming -------------------------------------------------------


def parse_repo(value: str, default_owner: str = "", provider: str = "github") -> tuple[str, str]:
    """Accept ``owner/name``, a full URL, or a bare name for the user account."""
    settings = forge(provider)
    host = re.escape(settings["remote_host"])
    raw = str(value or "").strip()
    if not raw:
        raise ForgeError("no repository is set for this project")
    raw = re.sub(rf"^(?:ssh://)?git@{host}[:/]", "", raw, flags=re.IGNORECASE)
    raw = raw.removeprefix("https://").removeprefix("http://")
    raw = re.sub(rf"^(www\.)?{host}/", "", raw, flags=re.IGNORECASE)
    raw = raw.removesuffix("/").removesuffix(".git")
    parts = [part for part in raw.split("/") if part]
    if len(parts) == 1:
        if not default_owner:
            raise ForgeError(f"write {raw!r} as owner/name: no account is connected to default the owner")
        parts = [default_owner, parts[0]]
    if len(parts) != 2:
        raise ForgeError(f"cannot read {value!r} as owner/repository")
    owner, name = parts
    if not REPO_PART.match(owner) or not REPO_PART.match(name):
        raise ForgeError(f"invalid {settings['label']} name in {value!r}")
    return owner, name


def repo_from_remote(url: str, provider: str = "github") -> tuple[str, str] | None:
    match = FORGE_REMOTE[provider].match(str(url or "").strip())
    if not match:
        return None
    return match.group("owner"), match.group("name")


# -- git plumbing ------------------------------------------------------------


def _git(
    folder: Path,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int = 120,
    allow_fail: bool = False,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=str(folder),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env={**os.environ, **(env or {})},
    )
    if result.returncode != 0 and not allow_fail:
        message = (result.stderr or result.stdout or "").strip().splitlines()
        raise GitHubError(f"git {args[0]} failed: {message[-1] if message else 'unknown error'}")
    return result


def _git_out(folder: Path, args: list[str], **kwargs: Any) -> str:
    return _git(folder, args, **kwargs).stdout.strip()


def _is_repo(folder: Path) -> bool:
    result = _git(folder, ["rev-parse", "--is-inside-work-tree"], allow_fail=True)
    return result.returncode == 0 and result.stdout.strip() == "true"


def _toplevel(folder: Path) -> Path | None:
    result = _git(folder, ["rev-parse", "--show-toplevel"], allow_fail=True)
    if result.returncode != 0:
        return None
    return Path(result.stdout.strip()).resolve()


def _current_branch(folder: Path) -> str:
    result = _git(folder, ["symbolic-ref", "--short", "HEAD"], allow_fail=True)
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    made = _git(folder, ["rev-parse", "--abbrev-ref", "HEAD"], allow_fail=True)
    return made.stdout.strip() if made.returncode == 0 else ""


def _commit_count(folder: Path) -> int:
    result = _git(folder, ["rev-list", "--count", "HEAD"], allow_fail=True)
    try:
        return int(result.stdout.strip() or 0)
    except ValueError:
        return 0


def _remote_url(folder: Path) -> str | None:
    result = _git(folder, ["remote", "get-url", "origin"], allow_fail=True)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _committable_files(folder: Path) -> list[str]:
    """Tracked plus untracked-but-not-ignored files, in one git call."""
    output = _git_out(
        folder, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"], timeout=180
    )
    return [name for name in output.split("\0") if name]


def _dirty_files(folder: Path) -> list[str]:
    output = _git_out(
        folder, ["status", "--porcelain", "-z", "--untracked-files=all"], timeout=180
    )
    names: list[str] = []
    for entry in output.split("\0"):
        if len(entry) > 3:
            names.append(entry[3:])
    return names


def repo_status(folder: Path) -> dict[str, Any]:
    """Local ahead/behind state against the branch's upstream.

    This is deliberately offline: it compares ``HEAD`` with the remote-tracking
    ref left by the last fetch or push. Run ``git fetch`` first for a fresh
    comparison with the forge.
    """
    if not _is_repo(folder):
        return {"is_repo": False, "verdict": "not-a-repo", "checked_at": _now()}

    branch = _current_branch(folder)
    origin = _remote_url(folder)
    upstream = ""
    result = _git(
        folder,
        ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
        allow_fail=True,
    )
    if result.returncode == 0 and result.stdout.strip():
        upstream = result.stdout.strip()
    elif branch:
        candidate = f"origin/{branch}"
        exists = _git(
            folder, ["rev-parse", "--verify", "--quiet", candidate], allow_fail=True
        )
        if exists.returncode == 0:
            upstream = candidate

    ahead: int | None = None
    behind: int | None = None
    verdict = "no-upstream"
    if upstream:
        counts = _git(
            folder,
            ["rev-list", "--left-right", "--count", f"HEAD...{upstream}"],
            allow_fail=True,
        )
        if counts.returncode == 0:
            parts = counts.stdout.split()
            if len(parts) == 2:
                try:
                    ahead, behind = int(parts[0]), int(parts[1])
                except ValueError:
                    ahead = behind = None
    if ahead is not None and behind is not None:
        if ahead and behind:
            verdict = "diverged"
        elif ahead:
            verdict = "ahead"
        elif behind:
            verdict = "behind"
        else:
            verdict = "in-sync"

    dirty = len(_dirty_files(folder))
    return {
        "is_repo": True,
        "branch": branch,
        "origin": origin,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "dirty": dirty,
        "verdict": verdict,
        "checked_at": _now(),
    }


def _looks_binary(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return b"\0" in handle.read(4096)
    except OSError:
        return True


def scan_secrets(folder: Path, files: list[str], budget: int = 48 * 1024 * 1024) -> list[dict[str, Any]]:
    """Look for credentials in the files that would be committed.

    Filename rules and high-confidence token shapes block; password-like
    assignments are warnings, because tutorials and fixtures contain them.
    """
    found: list[dict[str, Any]] = []
    scanned_bytes = 0
    for relative in files:
        path = folder / relative
        parts = [part for part in Path(relative).parts if part not in (".", "..")]
        matched = None
        for part in parts:
            for pattern, label in SECRET_NAMES:
                if pattern.match(part):
                    matched = label
                    break
            if matched:
                break
        if matched:
            found.append({"path": relative, "reason": matched, "blocking": True})
            continue

        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size == 0 or size > 4 * 1024 * 1024 or scanned_bytes >= budget:
            continue
        if path.suffix.lower() not in TEXT_EXTS and not relative.startswith("."):
            continue
        if _looks_binary(path):
            continue
        try:
            content = path.read_bytes()
        except OSError:
            continue
        scanned_bytes += size
        if SECRET_CONTENT.search(content):
            found.append({"path": relative, "reason": "token or private key", "blocking": True})
        elif PASSWORD_ASSIGN.search(content):
            found.append(
                {"path": relative, "reason": "password-like assignment", "blocking": False}
            )
    return found


def _walk_files(folder: Path) -> list[str]:
    """Last-resort listing when git is unavailable."""
    from .store import IGNORED_DIRS

    names: list[str] = []
    for directory, subdirectories, filenames in os.walk(folder):
        subdirectories[:] = [name for name in subdirectories if name not in IGNORED_DIRS]
        for name in filenames:
            if name.endswith((".bak", ".pyc")) or name.startswith(".atlas-") or name == ".DS_Store":
                continue
            names.append(os.path.relpath(os.path.join(directory, name), folder))
    return names


def _probe_files(folder: Path) -> list[str]:
    """What ``git add -A`` would stage, without creating a repository.

    A throwaway bare repo supplies ``GIT_DIR`` so ``ls-files -o
    --exclude-standard`` reads the folder's own ``.gitignore`` while leaving the
    folder untouched.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="atlas-ignore-") as scratch:
            init = subprocess.run(
                ["git", "init", "-q", "--bare", scratch],
                capture_output=True, text=True, timeout=60, check=False,
            )
            if init.returncode != 0:
                return _walk_files(folder)
            result = subprocess.run(
                ["git", "-c", "core.bare=false", "ls-files", "-z", "-o", "--exclude-standard"],
                cwd=str(folder),
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
                env={
                    **os.environ,
                    "GIT_DIR": scratch,
                    "GIT_WORK_TREE": str(folder),
                    "GIT_TERMINAL_PROMPT": "0",
                },
            )
            if result.returncode != 0:
                return _walk_files(folder)
            return [name for name in result.stdout.split("\0") if name]
    except (OSError, subprocess.SubprocessError):
        return _walk_files(folder)


def folder_files(folder: Path) -> tuple[list[dict[str, Any]], int, int]:
    """Every candidate file with its size, or a capped summary when enormous."""
    files = _committable_files(folder) if _is_repo(folder) else _probe_files(folder)
    entries: list[dict[str, Any]] = []
    total = 0
    for relative in files[:20000]:
        path = folder / relative
        try:
            size = path.stat().st_size
        except OSError:
            continue
        entries.append({"path": relative, "size": size})
        total += size
    entries.sort(key=lambda item: item["size"], reverse=True)
    return entries, total, len(files)


# -- plan --------------------------------------------------------------------


def build_plan(
    atlas: Atlas,
    project: dict[str, Any],
    config: dict[str, Any],
    auth: Auth,
    *,
    repo: str | None = None,
    visibility: str | None = None,
    branch: str | None = None,
    remote_url: str | None = None,
    provider: str = "github",
) -> dict[str, Any]:
    spec = forge(provider)
    label = spec["label"]
    settings = config.get(provider) or {}
    max_bytes = int(float(settings.get("max_file_mb") or 100) * 1024 * 1024)
    warn_bytes = int(float(settings.get("warn_file_mb") or 50) * 1024 * 1024)

    folder = Path(project["card_path"]).parent
    status = auth.status()
    login = str(status.get("login") or "")

    destination = project.get(provider) or {}
    target_repo = repo or destination.get("repo") or ""
    visibility = (visibility or destination.get("visibility") or settings.get("visibility") or "private")
    branch = branch or destination.get("branch") or settings.get("branch") or "main"

    blockers: list[str] = []
    warnings: list[str] = []

    owner = ""
    name = ""
    if target_repo:
        try:
            owner, name = parse_repo(target_repo, login, provider)
        except ForgeError as exc:
            blockers.append(str(exc))
    else:
        blockers.append(
            f"no repository is set for this project: type owner/name in the {label} section"
        )

    is_repo = _is_repo(folder)
    toplevel = _toplevel(folder) if is_repo else None
    remote = _remote_url(folder) if is_repo else None
    current_branch = _current_branch(folder) if is_repo else ""
    commits = _commit_count(folder) if is_repo else 0

    outside_repo = bool(is_repo and toplevel and toplevel != folder.resolve())
    if outside_repo:
        blockers.append(
            f"this folder sits inside the repository at {toplevel}; push that folder instead"
        )

    files: list[dict[str, Any]] = []
    total_bytes = 0
    candidates = 0
    dirty = 0
    if not outside_repo:
        files, total_bytes, candidates = folder_files(folder)
        dirty = len(_dirty_files(folder)) if is_repo else len(files)

    secrets = scan_secrets(folder, [item["path"] for item in files]) if files else []
    for secret in secrets:
        if secret["blocking"]:
            blockers.append(f"{secret['path']} looks like {secret['reason']}")
    for item in files:
        if item["size"] > max_bytes:
            blockers.append(
                f"{item['path']} is {item['size'] / 1e6:.0f} MB "
                f"(the limit here is {max_bytes / 1e6:.0f} MB)"
            )
        elif item["size"] > warn_bytes:
            warnings.append(f"{item['path']} is {item['size'] / 1e6:.0f} MB")

    full_name = f"{owner}/{name}" if owner and name else ""
    web_base = str(settings.get("web_base") or spec["web_base"]).rstrip("/")
    target_url = remote_url or (f"{web_base}/{full_name}.git" if full_name else "")

    exists: bool | None = None
    create = bool(destination.get("create", True))
    if full_name and status.get("connected") and not remote_url:
        try:
            api = forge_api(provider, str(auth.token() or ""), config)
            exists = api.repo(owner, name) is not None
        except ForgeError as exc:
            warnings.append(f"cannot check {full_name} right now: {exc}")
            exists = None
    if exists is False and not create:
        blockers.append(f"{full_name} does not exist and 'create the repository' is off")

    if not status.get("connected") and not remote_url:
        blockers.append(f"{label} is not connected (token file {status.get('auth_file')})")

    remote_target = repo_from_remote(remote or "", provider)
    if remote and full_name:
        if remote_target:
            if remote_target[0].lower() != owner.lower() or remote_target[1].lower() != name.lower():
                blockers.append(
                    f"origin already points at {remote_target[0]}/{remote_target[1]}; "
                    f"change the repository field or the remote"
                )
        elif not remote_url:
            blockers.append(f"origin points outside {label} ({remote}); refusing to repoint it")

    return {
        "provider": provider,
        "provider_label": label,
        "project": {"id": project["id"], "name": project["name"], "folder": str(folder)},
        "account": {
            "connected": bool(status.get("connected")),
            "login": login,
            "auth_file": status.get("auth_file"),
        },
        "target": {
            "repo": full_name,
            "url": target_url,
            "visibility": "public" if visibility == "public" else "private",
            "create": create,
            "exists": exists,
            "branch": branch,
        },
        "repository": {
            "is_repo": is_repo,
            "toplevel": str(toplevel) if toplevel else None,
            "branch": current_branch or branch,
            "commits": commits,
            "dirty": dirty,
            "remote": remote,
        },
        "files": {
            "count": candidates,
            "bytes": total_bytes,
            "largest": files[:8],
        },
        "secrets": secrets,
        "blockers": blockers,
        "warnings": warnings,
        "ready": not blockers,
        "generated_at": today(),
    }


# -- push --------------------------------------------------------------------


def _ensure_excludes(folder: Path) -> None:
    """Keep Atlas's own card backups out of every repository, locally."""
    exclude = folder / ".git" / "info" / "exclude"
    try:
        existing = exclude.read_text(encoding="utf-8").splitlines()
    except OSError:
        existing = []
    missing = [line for line in ATLAS_NOISE if line not in existing]
    if not missing:
        return
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as handle:
            if existing and existing[-1].strip():
                handle.write("\n")
            handle.write("# Project Atlas card backups\n")
            handle.write("\n".join(missing) + "\n")
    except OSError:
        pass


def execute_push(
    atlas: Atlas,
    project_id: str,
    config: dict[str, Any],
    auth: Auth,
    *,
    yes: bool = False,
    repo: str | None = None,
    visibility: str | None = None,
    branch: str | None = None,
    message: str | None = None,
    remote_url: str | None = None,
    provider: str = "github",
) -> dict[str, Any]:
    """Create the repository if needed, commit, and push. Returns a report."""
    spec = forge(provider)
    label = spec["label"]
    if not yes:
        raise ForgeError(
            f"refusing to push without --yes: run `atlasctl {provider} plan <project>` first"
        )
    project = atlas.get(project_id)
    if not project["writable"]:
        raise ForgeError(f"{project['name']} lives on a read-only root and cannot be pushed", 409)

    plan = build_plan(
        atlas, project, config, auth, repo=repo, visibility=visibility,
        branch=branch, remote_url=remote_url, provider=provider,
    )
    if plan["blockers"]:
        raise ForgeError(
            "cannot push: " + "; ".join(plan["blockers"]), 409
        )

    token = auth.token()
    if not token and not remote_url:
        raise ForgeError(f"{label} is not connected", 401)

    folder = Path(project["card_path"]).parent
    target = plan["target"]
    owner, name = parse_repo(target["repo"], plan["account"]["login"], provider)
    steps: list[str] = []
    settings = config.get(provider) or {}
    created = False

    if not plan["repository"]["is_repo"]:
        _git(folder, ["init", "-b", target["branch"]])
        steps.append(f"initialised a repository on {target['branch']}")

    _ensure_excludes(folder)

    _git(folder, ["add", "-A"], timeout=300)
    staged = [line for line in _git_out(folder, ["diff", "--cached", "--name-only"]).splitlines() if line]
    # The push record itself lands in project.ui.yml after the push. Do not let
    # that alone produce a commit: a push with no new content stays a no-op.
    content = [name for name in staged if name != "project.ui.yml"]
    commits_before = _commit_count(folder)
    if staged and (content or commits_before == 0):
        subject = message or (
            f"Add {project['name']} from Project Atlas"
            if commits_before == 0
            else f"Update {project['name']} from Project Atlas"
        )
        _git(folder, ["commit", "-m", subject], timeout=300)
        steps.append(f"committed {len(staged)} file(s): {subject}")
    elif commits_before == 0:
        raise ForgeError(f"there are no files to commit in {folder}")
    else:
        # Leave the new push record as a plain working-tree change instead of
        # keeping it quietly staged.
        _git(folder, ["reset", "-q", "--", "project.ui.yml"], allow_fail=True)

    if not remote_url and target["exists"] is not True and target["create"]:
        api = forge_api(provider, token or "", config)
        api.create_repo(
            owner,
            name,
            private=target["visibility"] != "public",
            description=project.get("summary") or f"{project['name']} — Project Atlas",
            login=plan["account"]["login"],
        )
        created = True
        steps.append(f"created {target['repo']} ({target['visibility']})")

    url = target["url"]
    remote = plan["repository"]["remote"]
    if remote != url:
        if remote:
            _git(folder, ["remote", "set-url", "origin", url])
            steps.append("pointed origin at the target repository")
        else:
            _git(folder, ["remote", "add", "origin", url])
            steps.append("added origin")

    # The token goes into the child's environment only; git reads it through a
    # one-shot credential helper, so it never lands in argv or .git/config.
    token_env = spec["token_env"]
    env = {
        token_env: token or "",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
    }
    helper = (
        '-c', 'credential.helper=',
        '-c',
        f'credential.helper=!f() {{ if [ "$1" = "get" ]; then '
        f'echo username={spec["credential_user"]}; '
        f'echo "password=${token_env}"; fi; }}; f',
    )
    result = _git(
        folder,
        [*helper, "push", "--set-upstream", "origin", f"HEAD:refs/heads/{target['branch']}"],
        env=env,
        timeout=900,
        allow_fail=True,
    )
    output = _redact((result.stdout + result.stderr).strip(), token)
    if result.returncode != 0:
        raise ForgeError(f"git push failed: {output.splitlines()[-1] if output else 'unknown error'}", 502)
    steps.append(f"pushed to {target['repo']} ({target['branch']})")

    sha = _git_out(folder, ["rev-parse", "HEAD"], allow_fail=True)
    report = {
        "ok": True,
        "provider": provider,
        "project": project["id"],
        "repo": target["repo"],
        "url": f"{str(settings.get('web_base') or spec['web_base']).rstrip('/')}/{target['repo']}",
        "visibility": target["visibility"],
        "branch": target["branch"],
        "commit": sha,
        "created": created,
        "files": plan["files"]["count"],
        "bytes": plan["files"]["bytes"],
        "steps": steps,
        "pushed_at": _now(),
        "output": output.splitlines()[-6:],
    }
    atlas.record_push(
        project_id,
        provider,
        {
            "repo": target["repo"],
            "visibility": target["visibility"],
            "branch": target["branch"],
            "last_push": {
                "at": report["pushed_at"],
                "commit": sha,
                "url": report["url"],
                "branch": target["branch"],
                "files": report["files"],
                "bytes": report["bytes"],
            },
        },
        clear=["codeberg_push_ok" if provider == "codeberg" else "push_ok"],
    )
    return report


def format_plan(plan: dict[str, Any]) -> str:
    label = plan.get("provider_label") or forge(plan.get("provider", "github"))["label"]
    target = plan["target"]
    repo = plan["repository"]
    files = plan["files"]
    lines = [
        f"## {plan['project']['name']} → {target['repo'] or '(no repository)'} ({label})",
        "",
        f"- folder: `{plan['project']['folder']}`",
        f"- account: "
        + (f"@{plan['account']['login']}" if plan["account"]["connected"] else "not connected"),
        f"- target: {target['url'] or '—'} · {target['visibility']} · branch `{target['branch']}`",
        f"- repository: "
        + ("existing" if repo["is_repo"] else "not a git repository yet")
        + (f" · {repo['commits']} commit(s), {repo['dirty']} changed" if repo["is_repo"] else "")
        + (f" · origin `{repo['remote']}`" if repo["remote"] else ""),
        f"- files: {files['count']} · {files['bytes'] / 1e6:.1f} MB"
        + (" · largest: " + ", ".join(f"`{item['path']}`" for item in files["largest"][:3]) if files["largest"] else ""),
    ]
    if target["exists"] is False:
        lines.append(f"- the repository will be created ({target['visibility']})")
    elif target["exists"] is True:
        lines.append("- the repository already exists")
    if plan["secrets"]:
        lines.append("- credential scan:")
        for secret in plan["secrets"]:
            mark = "BLOCKING" if secret["blocking"] else "warning"
            lines.append(f"  - {mark}: `{secret['path']}` ({secret['reason']})")
    else:
        lines.append("- credential scan: clean")
    for warning in plan["warnings"]:
        lines.append(f"- warning: {warning}")
    for blocker in plan["blockers"]:
        lines.append(f"- BLOCKED: {blocker}")
    lines.append("")
    lines.append("- **ready**" if plan["ready"] else "- **not ready**")
    return "\n".join(lines)
