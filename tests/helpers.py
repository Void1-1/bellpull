"""A stand-in for GitHub, and the events and API answers the tests give it"""

from __future__ import annotations

import re
import urllib.error
from pathlib import Path
from typing import Any

from bellpull import linked
from bellpull.config import Config, parse
from bellpull.context import Context
from bellpull.forms import read_forms
from bellpull.github import ACTIONS_BOT
from bellpull.repository import Repository

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "youpdated"
BOT = ACTIONS_BOT

CFG = parse((ROOT / "examples" / "youpdated.yml").read_text(encoding="utf-8"))
TEMPLATE = (FIXTURES / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
ISSUE_FORMS = read_forms({path.name: path.read_text(encoding="utf-8")
                          for path in (FIXTURES / "ISSUE_TEMPLATE").iterdir()})
FORMS = ISSUE_FORMS.forms
WORKFLOW = (ROOT / "templates" / "workflow.yml").read_text(encoding="utf-8")


def with_part(name: str) -> str:
    """The template's workflow with its commented-out part `name` uncommented"""
    text, count = re.subn(rf"^  # {name}:\n(  #  .*\n)+", lambda part: re.sub("^  # ", "  ", part.group(), flags=re.MULTILINE),
                          WORKFLOW, flags=re.MULTILINE)
    assert count == 1
    return text


UPDATING, RESTARTING = with_part("update"), with_part("workflow_run")
REPO = Repository(owner="owner", templates=(TEMPLATE,), template_path=".github/PULL_REQUEST_TEMPLATE.md",
                  issue_forms=ISSUE_FORMS)

FILLED = """\
## What this changes

Adds Cargo.toml import. Fixes #135.

## Why

Rust users had to add crates one at a time.

## How it was verified

- [x] `PYTHONPATH=$PWD .venv/bin/python -m pytest` passes
- [ ] Tested against the real service (say which, and what you saw)
"""


def settings(text: str = "") -> Config:
    return parse("version: 1\n" + text)


def added(path: str, text: str) -> dict:
    lines = text.split("\n")
    patch = f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + line for line in lines)
    return {"filename": path, "status": "added", "additions": len(lines), "deletions": 0,
            "changes": len(lines), "patch": patch}


ORDINARY = added("youpdated/importers.py", "x = 1")


def rendered(form, skip: str = "", unticked: bool = False) -> str:
    """An issue body"""
    parts = []
    for field in form.fields:
        if field.kind == "checkboxes":
            box = " " if unticked else "X"
            value = "\n".join(f"- [{box}] {option}" for option in field.options) or "- [ ] anything"
        elif field.label == skip:
            value = "_No response_"
        else:
            value = "something"
        parts.append(f"### {field.label}\n\n{value}")
    return "\n\n".join(parts)


def not_found(path: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(path, 404, "Not Found", {}, None)  # type: ignore[arg-type]


class FakeGitHub:
    """Answers the closing-issues query with `issues` and records the requests made"""

    repo, bot, server = "o/r", BOT, "https://github.com"

    def __init__(self, *issues: dict, writers: tuple[str, ...] = (), assignable: tuple[str, ...] = (),
                 comments: tuple[dict, ...] = (), files: tuple[dict, ...] = (), state: str = "OPEN",
                 commits: tuple[str, ...] = (), others: tuple[dict, ...] = (), base: str = "main",
                 pulls: tuple[dict, ...] = (), issue_comments: tuple[dict, ...] = (),
                 rules: tuple[str, ...] = (), pr_commits: tuple[dict, ...] = ()) -> None:
        self.issues, self.writers, self.assignable = list(issues), writers, assignable
        self.comments, self.files, self.state = list(comments), list(files), state
        self.commits, self.others, self.base = commits, {i["number"]: i for i in others}, base
        self.pulls, self.issue_comments = list(pulls), list(issue_comments)
        self.rules, self.pr_commits = [{"type": kind} for kind in rules], list(pr_commits)
        self.calls: list[tuple[str, str]] = []
        self.sent: list[tuple[str, str, dict]] = []

    def graphql(self, query: str, **variables):
        if query == linked.ONE_ISSUE:
            return {"repository": {"issue": self.others.get(variables["number"])}}
        assert query == linked.CLOSING_ISSUES and variables == {"owner": "o", "name": "r", "number": 7}
        commits = [{"commit": {"messageHeadlineHTML": "A change", "messageBodyHTML": body}} for body in self.commits]
        return {"repository": {"defaultBranchRef": {"name": "main"},
                               "pullRequest": {"state": self.state, "baseRefName": self.base,
                                               "closingIssuesReferences": {"nodes": self.issues},
                                               "commits": {"nodes": commits}}}}

    def pages(self, path: str, limit: int = 30) -> list:
        known = {"issues/7/comments": self.comments, "pulls/7/files": self.files, "pulls/7/commits": self.pr_commits,
                 "pulls?state=open": self.pulls, "rules/branches/main": self.rules}
        if path in known:
            return known[path]
        assert path.startswith("issues/") and path.endswith("/comments"), path
        return self.issue_comments

    def request(self, method: str, path: str, body=None) -> Any:
        self.calls.append((method, path))
        if body is not None:
            self.sent.append((method, path, body))
        if method == "GET" and "/assignees/" in path and path.rsplit("/", 1)[1] not in self.assignable:
            raise not_found(path)
        if path.startswith("/users/"):
            return {"created_at": "2020-01-01T00:00:00Z"}
        if path.startswith("collaborators/"):
            if path.split("/")[1] not in self.writers:
                raise not_found(path)
            return {"role_name": "write", "permission": "write"}
        return None


def context(gh: Any, cfg: Config = CFG, repo: Repository = REPO) -> Context:
    return Context(gh, cfg, repo)


def closed_issue(number: int, *, labels=("needs template",), body: str = "", login: str = "someone",
                 association: str = "NONE", state: str = "OPEN", repo: str = "o/r",
                 kind: str = "User", reason: str | None = None, assignees: tuple[str, ...] = (),
                 unassigned: tuple[str, ...] = ()) -> dict:
    return {"number": number, "state": state, "stateReason": reason, "body": body,
            "authorAssociation": association,
            "author": {"__typename": kind, "login": login}, "repository": {"nameWithOwner": repo},
            "labels": {"nodes": [{"name": name} for name in labels]},
            "assignees": {"nodes": [{"login": name} for name in assignees]},
            "unassigned": {"nodes": [{"assignee": {"login": name}} for name in unassigned]}}


def pr_event(login: str = "someone", *, kind: str = "User", labels: tuple[str, ...] = (),
             association: str = "NONE", body: str = FILLED, action: str = "opened", sender: str | None = None,
             **pr: Any) -> dict:
    user = {"login": login, "type": kind}
    return {"action": action, "sender": {"login": sender, "type": "User"} if sender else user,
            "pull_request": {"number": 7, "state": "open", "user": user, "author_association": association,
                             "labels": [{"name": name} for name in labels], "body": body,
                             "base": {"ref": "main"}, "head": {"sha": "abc1234def"}, "additions": 1, "changed_files": 1, **pr}}


def removed(gh: FakeGitHub) -> list[str]:
    return [path for method, path in gh.calls if method == "DELETE"]


def labeled_with(gh: FakeGitHub) -> list[str]:
    return [name for method, path, body in gh.sent if path.endswith("/labels") and path != "labels"
            for name in body["labels"]]


def comments_on(gh: FakeGitHub, number: int = 7) -> list[str]:
    return [body["body"] for _, path, body in gh.sent if path == f"issues/{number}/comments"]
