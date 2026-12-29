"""What a run needs to know about the repository, read from its default branch"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .forms import IssueForms, read_forms
from .github import GitHub

FORMS_FOLDER = ".github/ISSUE_TEMPLATE"

REPOSITORY = """
query($owner: String!, $name: String!, $config: String!, $viewer: Boolean!) {
  viewer @include(if: $viewer) { login }
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    owner { __typename login }
    pullRequestTemplates { body }
    config: object(expression: $config) { ... on Blob { text } }
    forms: object(expression: "HEAD:.github/ISSUE_TEMPLATE") {
      ... on Tree { entries { name object { ... on Blob { text } } } }
    }
    root: object(expression: "HEAD:") { ...names }
    github: object(expression: "HEAD:.github") { ...names }
    docs: object(expression: "HEAD:docs") { ...names }
  }
}
fragment names on GitObject { ... on Tree { entries { name type } } }"""


@dataclass(frozen=True)
class Repository:
    owner: str
    owner_is_person: bool = True
    default_branch: str = "main"
    templates: tuple[str, ...] = ()
    template_path: str | None = None
    issue_forms: IssueForms = IssueForms()


def find_template(paths: Iterable[str]) -> str | None:
    """Where the PR template is"""
    found = {path.casefold(): path for path in paths}
    for folder in (".github/", "", "docs/"):
        for name in ("pull_request_template.md", "pull_request_template.txt", "pull_request_template"):
            if folder + name in found:
                return found[folder + name]
    return None


def load(gh: GitHub, config_path: str) -> tuple[Repository, str | None]:
    """The repository, and the text of its settings. Also asks who the token acts as if that isn't known"""
    owner, name = gh.repo.split("/")
    answer = gh.graphql(REPOSITORY, owner=owner, name=name, config=f"HEAD:{config_path}", viewer=not gh.bot)
    gh.bot = gh.bot or answer["viewer"]["login"]
    data: dict[str, Any] | None = answer["repository"]
    if data is None:
        raise RuntimeError(f"{gh.repo} doesn't exist, or the token can't read it")

    def files(key: str) -> list[dict[str, Any]]:
        return (data[key] or {}).get("entries") or []

    paths = [folder + entry["name"] for key, folder in (("root", ""), ("github", ".github/"), ("docs", "docs/"))
             for entry in files(key) if entry["type"] == "blob"]
    repo = Repository(
        owner=data["owner"]["login"], owner_is_person=data["owner"]["__typename"] == "User",
        default_branch=data["defaultBranchRef"]["name"] if data["defaultBranchRef"] else "main",
        templates=tuple(template["body"] or "" for template in data["pullRequestTemplates"] or []),
        template_path=find_template(paths),
        issue_forms=read_forms({entry["name"]: (entry["object"] or {}).get("text") for entry in files("forms")}))
    return repo, (data["config"] or {}).get("text")
