"""What every part of a run works with"""

from __future__ import annotations

import urllib.error
import urllib.parse
from dataclasses import dataclass
from typing import Any

from .config import Config
from .github import ACTIONS_BOT, GitHub
from .repository import Repository

WRITE_ROLES = {"admin", "maintain", "write"}
YELLOW, RED, GREEN, BLUE, GRAY = "fbca04", "b60205", "0e8a16", "1d76db", "ededed"
# Field of config.Labels -> color and description, for creating the labels
LABELS = {
    "needs_template": (YELLOW, "Missing part of the PR template or issue form"),
    "needs_signing": (YELLOW, "Has commits without a verified signature"),
    "security_review": (RED, "Bellpull found something a maintainer should look at"),
    "cleared": (GREEN, "A maintainer looked: bellpull reports but won't close"),
    "stale": (GRAY, "Nothing has happened on this pull request for a while"),
    "on_hold": (GRAY, "Waiting on purpose, so it doesn't become stale"),
    "auto_update": (BLUE, "Gets the changes of its base branch as they land, unless there are conflicts"),
}


def label_names(labels: list[dict[str, Any]]) -> dict[str, str]:
    """Label names by how they're compared"""
    return {label["name"].casefold(): label["name"] for label in labels}


def person(user: dict[str, Any] | None) -> str | None:
    """The login to mention for `user`"""
    return user["login"] if user and user.get("type") != "Bot" else None


@dataclass(frozen=True)
class Context:
    gh: GitHub
    cfg: Config
    repo: Repository

    @property
    def mention(self) -> list[str]:
        """Who to tell when a maintainer is needed: logins, or org/team"""
        return list(self.cfg.maintainers) or ([self.repo.owner] if self.repo.owner_is_person else [])

    def can_write(self, user: dict[str, Any], association: str | None) -> bool:
        if user.get("type") == "Bot":
            return user["login"] in self.cfg.trusted_bots
        if association == "OWNER":
            return True
        try:
            found = self.gh.request("GET", f"collaborators/{urllib.parse.quote(user['login'])}/permission")
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return False
            return association == "COLLABORATOR"
        return found.get("role_name") in WRITE_ROLES or found.get("permission") in ("admin", "write")

    def comment_with(self, number: int, marker: str) -> dict[str, Any] | None:
        """The bot's own latest comment that has `marker`, if it wrote one"""
        for comment in reversed(self.gh.pages(f"issues/{number}/comments")):
            if (comment["user"] or {}).get("login") == self.gh.bot and marker in (comment.get("body") or ""):
                return comment
        return None

    def post(self, number: int, existing: dict[str, Any] | None, body: str, *, again: bool = False) -> None:
        """Comments, or edits the `existing` comment"""
        if self.cfg.name and self.gh.bot == ACTIONS_BOT:
            body += f"\n\n<sub>{self.cfg.name}</sub>"
        if not existing or again:
            self.gh.request("POST", f"issues/{number}/comments", {"body": body})
            if existing:
                self.gh.request("DELETE", f"issues/comments/{existing['id']}")
        elif existing.get("body") != body:
            self.gh.request("PATCH", f"issues/comments/{existing['id']}", {"body": body})

    def has(self, have: dict[str, str], which: str) -> bool:
        return getattr(self.cfg.labels, which).casefold() in have

    def label(self, number: int, have: dict[str, str], which: str, on: bool) -> None:
        """Adds or takes off a label, by its field in config.Labels. `have` is label_names() of those it has"""
        name = getattr(self.cfg.labels, which)
        if on and not self.has(have, which):
            color, description = LABELS[which]
            try:
                self.gh.request("POST", "labels", {"name": name, "color": color, "description": description})
            except urllib.error.HTTPError as error:
                if error.code != 422:
                    raise
            self.gh.request("POST", f"issues/{number}/labels", {"labels": [name]})
        elif not on and self.has(have, which):
            self.gh.request("DELETE", f"issues/{number}/labels/{urllib.parse.quote(have[name.casefold()], safe='')}")
