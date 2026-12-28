"""Codeberg account connection.

Codeberg runs Forgejo, so the API is the Gitea-compatible v1 under
``https://codeberg.org/api/v1``. This module covers the account half of the
push integration: validate a token, store it in the same private token file
shape, let the UI show who is connected, and look up or create repositories.
The git plumbing itself lives in :mod:`atlas.github`, shared by both forges.

The token never appears in a project card, an API response, a URL or a log line;
only the last four characters are ever shown back.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# The token file shape and path precedence are provider-neutral, so Codeberg
# reuses GitHub's store rather than keeping a second copy of the 0600 logic.
from .github import Auth, ForgeError, resolve_auth_path

API_BASE = "https://codeberg.org/api/v1"
WEB_BASE = "https://codeberg.org"
TOKEN_URL = "https://codeberg.org/user/settings/applications"


class CodebergError(ForgeError):
    """A Codeberg problem with a message worth showing verbatim."""


def resolve_codeberg_auth_path(
    config: dict[str, Any], workspace: str | None = None, explicit: str | None = None
) -> Path:
    """Where ``codeberg.json`` lives, with the same precedence as GitHub's."""
    return resolve_auth_path(config, workspace, explicit, provider="codeberg")


class CodebergApi:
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
        # Forgejo accepts the "token" scheme; Bearer is not guaranteed on all
        # instances, so stay with the documented form.
        request.add_header("Authorization", f"token {self.token}")
        request.add_header("Accept", "application/json")
        request.add_header("User-Agent", "ProjectAtlas/0.1")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                body = response.read()
                headers = response.headers
                if response.status not in allow:
                    raise CodebergError(
                        f"Codeberg answered {response.status} for {path}", 502
                    )
                try:
                    return (json.loads(body) if body else None), headers
                except ValueError as exc:
                    raise CodebergError(
                        "Codeberg returned a response that is not JSON", 502
                    ) from exc
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                parsed = json.loads(exc.read() or b"{}")
                detail = str(parsed.get("message") or parsed.get("error") or "")
            except (OSError, ValueError, AttributeError):
                detail = ""
            if self.token and detail:
                detail = detail.replace(self.token, "***")
            raise CodebergError(
                f"Codeberg answered {exc.code} for {path}"
                + (f": {detail}" if detail else ""),
                401 if exc.code == 401 else 502,
            ) from exc
        except urllib.error.URLError as exc:
            raise CodebergError(
                f"cannot reach {self.api_base}: {exc.reason}", 502
            ) from exc

    def user(self) -> dict[str, Any]:
        data, headers = self.request("GET", "/user")
        if not isinstance(data, dict):
            raise CodebergError("Codeberg returned an unexpected profile", 502)
        scopes = [
            scope.strip()
            for scope in str(headers.get("X-OAuth-Scopes") or "").split(",")
            if scope.strip()
        ]
        return {
            "login": str(data.get("login") or ""),
            "name": str(data.get("full_name") or data.get("name") or ""),
            "avatar_url": str(data.get("avatar_url") or ""),
            "scopes": scopes,
        }

    def repos(self, limit: int = 50) -> list[dict[str, Any]]:
        data, _ = self.request("GET", "/user/repos?limit=50&page=1")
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

    def repo(self, owner: str, name: str) -> dict[str, Any] | None:
        """Return one repository, or ``None`` when it does not exist."""
        try:
            data, _ = self.request("GET", f"/repos/{owner}/{name}")
        except CodebergError as exc:
            if "404" in str(exc):
                return None
            raise
        return data

    def create_repo(
        self, owner: str, name: str, *, private: bool, description: str, login: str
    ) -> dict[str, Any]:
        """Create a repository on the account or an organisation it belongs to."""
        payload = {
            "name": name,
            "private": private,
            "description": description[:350],
            "auto_init": False,
        }
        if owner.lower() == login.lower():
            path = "/user/repos"
        else:
            path = f"/orgs/{owner}/repos"
        try:
            data, _ = self.request("POST", path, payload, allow=(200, 201))
        except CodebergError as exc:
            message = str(exc)
            if "409" in message or "422" in message:  # created meanwhile
                existing = self.repo(owner, name)
                if existing:
                    return existing
            if "403" in message or "404" in message:
                raise CodebergError(
                    "this token cannot create repositories in "
                    f"{owner}. Create {owner}/{name} on Codeberg first, or use a token "
                    "with the 'write:repository' scope.",
                    403,
                ) from exc
            raise
        return data


def connect(token: str, config: dict[str, Any], auth: Auth) -> dict[str, Any]:
    """Validate a token against Codeberg, then store it."""
    token = token.strip()
    if not token:
        raise CodebergError("a token is required")
    if any(character.isspace() for character in token):
        raise CodebergError("that does not look like a token: it contains whitespace")
    settings = config.get("codeberg") or {}
    api = CodebergApi(token, str(settings.get("api_base") or API_BASE))
    profile = api.user()
    if not profile["login"]:
        raise CodebergError("Codeberg did not return an account for that token", 502)
    auth.save(token, profile)
    return auth.status()
