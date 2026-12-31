"""Requests to GitHub's API"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

ACTIONS_BOT = "github-actions[bot]"


class GraphQLError(RuntimeError):
    """`forbidden` if the token isn't allowed to read what was asked for"""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        super().__init__(f"GraphQL: {errors}")
        self.forbidden = any(error.get("type") == "FORBIDDEN" for error in errors)


def message(error: urllib.error.HTTPError) -> str:
    """What GitHub said about a request it didn't do"""
    try:
        return " ".join(str(json.loads(error.read())["message"]).split())
    except (ValueError, KeyError, TypeError):
        return ""


class GitHub:
    """`bot` is the login the token acts as, which its own comments and restarts are found by"""

    def __init__(self, token: str, repo: str, api: str = "https://api.github.com",
                 graphql_url: str = "https://api.github.com/graphql", server: str = "https://github.com",
                 bot: str = ACTIONS_BOT) -> None:
        self.token, self.repo, self.api = token, repo, api.rstrip("/")
        self.graphql_url, self.server, self.bot = graphql_url, server.rstrip("/"), bot

    def request(self, method: str, path: str, body: Any = None) -> Any:
        url = f"{self.api}{path}" if path.startswith("/") else f"{self.api}/repos/{self.repo}/{path}"
        return self._send(method, url, body)

    def graphql(self, query: str, **variables: Any) -> Any:
        """A query's `data`, with None for what doesn't exist"""
        answer = self._send("POST", self.graphql_url, {"query": query, "variables": variables})
        errors = [e for e in answer.get("errors") or [] if e.get("type") != "NOT_FOUND"]
        if errors:
            raise GraphQLError(errors)
        return answer["data"]

    def _send(self, method: str, url: str, body: Any) -> Any:
        request = urllib.request.Request(
            url, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "bellpull",
            })
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
        return json.loads(raw) if raw else None

    def pages(self, path: str, limit: int = 30) -> list[Any]:
        """Every page of a list, up to `limit` pages"""
        out: list[Any] = []
        for page in range(1, limit + 1):
            sep = "&" if "?" in path else "?"
            batch = self.request("GET", f"{path}{sep}per_page=100&page={page}")
            out.extend(batch)
            if len(batch) < 100:
                break
        return out


class DryRun(GitHub):
    """Reads as usual, but keeps what it would have changed in `skipped` instead of sending it"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.skipped: list[tuple[str, str, Any]] = []

    def request(self, method: str, path: str, body: Any = None) -> Any:
        if method != "GET":
            self.skipped.append((method, path, body))
            return None
        return super().request(method, path, body)
