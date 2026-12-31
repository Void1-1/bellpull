"""What a repository's own workflows say about how the bot is set up there"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

import yaml

USES = re.compile(r"/bellpull@")
OWN = ("$/", "./")
UPDATE = "update"


def read(text: str | None) -> dict[Any, Any]:
    """A workflow or action file, or nothing if it isn't one"""
    try:
        data = yaml.safe_load(text or "")
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def is_bellpull(action: str | None) -> bool:
    """If a repository whose action.yml this is, is Bellpull itself. Anywhere else, OWN is that repository's own action"""
    return read(action).get("name") == "Bellpull"


def triggers(workflow: Mapping[Any, Any]) -> dict[str, Any]:
    """`on`, which YAML reads as true, as a mapping"""
    found = workflow.get(True) or workflow.get("on") or {}
    if isinstance(found, dict):
        return found
    return dict.fromkeys([found] if isinstance(found, str) else found)


def bot_steps(workflow: Mapping[Any, Any], *, itself: bool) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """The name, job and step of each step that runs the bot. `itself` is if this is Bellpull's own repository"""
    return [(name, job, step) for name, job in (workflow.get("jobs") or {}).items() for step in job.get("steps") or []
            if USES.search(uses := str(step.get("uses", ""))) or itself and uses in OWN]


def updating(workflow: Mapping[Any, Any], *, itself: bool) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Those that update pull requests"""
    return [(name, job, step) for name, job, step in bot_steps(workflow, itself=itself)
            if (step.get("with") or {}).get("job") == UPDATE]


def may_write(workflow: Mapping[Any, Any], job: Mapping[str, Any], what: str) -> bool:
    """If the workflow's token can write to `what` in `job`. True if that depends on the repository's settings"""
    allowed = job.get("permissions", workflow.get("permissions"))
    return allowed.get(what) == "write" if isinstance(allowed, dict) else allowed != "read-all"


def lacking(workflow: Mapping[Any, Any], job: Mapping[str, Any], step: Mapping[str, Any]) -> list[str]:
    """The permissions `job` needs for updates and doesn't have. A token of its own brings its own"""
    if (step.get("with") or {}).get("token"):
        return []
    return [f"{what}: write" for what in ("contents", "pull-requests") if not may_write(workflow, job, what)]


def starts_ci(workflow: Mapping[Any, Any], job: Mapping[str, Any], step: Mapping[str, Any]) -> bool:
    """If CI can start on what `job` updates, without a maintainer"""
    return bool((step.get("with") or {}).get("token")) or may_write(workflow, job, "actions")


def find_updating(files: Iterable[tuple[str, str | None]], *, itself: bool
                  ) -> tuple[str, dict[Any, Any], dict[str, Any], dict[str, Any]] | None:
    """The file, workflow, job and step that update pull requests, among the names and texts of `files`"""
    for name, text in files:
        workflow = read(text)
        for _, job, step in updating(workflow, itself=itself):
            return name, workflow, job, step
    return None
