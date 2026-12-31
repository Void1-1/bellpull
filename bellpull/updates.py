"""Keeps pull requests up to date with their base branch.

    conflicts -> a comment that mentions the author, once until they're resolved
    updates   -> only on PRs with "auto update", which `/bellpull automate-updates` adds

Neither is done while a PR is "on hold". Updates run in a job of their own, as they need `contents: write`.
"""

from __future__ import annotations

import base64
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from .comments import (CONFLICTS_MARKER, FORK, HAS_CONFLICTS, HELD, REFUSED, UPDATE_MARKER, UPDATES_GUIDE, WORKFLOWS,
                       conflicts_comment, held_comment, no_conflicts_comment, read_notice, refused_comment)
from .context import Context, label_names
from .github import ACTIONS_BOT, DryRun, GitHub, message
from .workflows import find_updating, is_bellpull, lacking, starts_ci, triggers

OPEN_PRS = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 50, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number isDraft mergeable headRefName headRefOid baseRefName maintainerCanModify isCrossRepository
        headRepository { nameWithOwner }
        author { __typename login }
        labels(first: 100) { nodes { name } }
        comments(last: 100) { totalCount nodes { fullDatabaseId body author { __typename login } } }
      }
    }
  }
}"""

SETUP = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    action: object(expression: "HEAD:action.yml") { ... on Blob { text } }
    workflows: object(expression: "HEAD:.github/workflows") {
      ... on Tree { entries { name object { ... on Blob { text } } } }
    }
  }
}"""

# Seconds to wait each time GitHub is still working out if PRs have conflicts, which it only does when asked
WAITS = (3, 5, 10, 20, 30, 40)
CI_WAITS = (4, 6, 10, 10, 15, 20, 30)
MOST_COMMENTS = 40

Sleep = Callable[[float], None]


def _read(ctx: Context, query: str, **variables: Any) -> dict[str, Any]:
    owner, name = ctx.gh.repo.split("/")
    return ctx.gh.graphql(query, owner=owner, name=name, **variables)["repository"]


def _open_prs(ctx: Context) -> list[dict[str, Any]]:
    found, after = [], None
    while True:
        page = _read(ctx, OPEN_PRS, after=after)["pullRequests"]
        found += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return found
        after = page["pageInfo"]["endCursor"]


def _settled(ctx: Context, wanted: Callable[[dict[str, Any]], bool], sleep: Sleep, waits: Sequence[int]
             ) -> list[dict[str, Any]]:
    """The open PRs that are `wanted`, once GitHub knows if they have conflicts, or after the last of `waits`"""
    prs = [pr for pr in _open_prs(ctx) if wanted(pr)]
    for wait in waits:
        if all(pr["mergeable"] != "UNKNOWN" for pr in prs):
            break
        sleep(wait)
        prs = [pr for pr in _open_prs(ctx) if wanted(pr)]
    return prs


def _own_comment(ctx: Context, pr: dict[str, Any], marker: str) -> dict[str, Any] | None:
    """The bot's own latest comment that has `marker`"""
    comments = pr["comments"]
    for comment in reversed(comments["nodes"]):
        author = comment["author"] or {"__typename": "User", "login": "ghost"}
        login = author["login"].removesuffix("[bot]") + ("[bot]" if author["__typename"] == "Bot" else "")
        if login == ctx.gh.bot and marker in (comment["body"] or ""):
            return {"id": comment["fullDatabaseId"], "body": comment["body"]}
    return ctx.comment_with(pr["number"], marker) if comments["totalCount"] > len(comments["nodes"]) else None


def call_out_conflicts(ctx: Context, sleep: Sleep = time.sleep, waits: Sequence[int] = WAITS) -> list[str]:
    """Tells authors about new conflicts, and marks the comments about resolved ones"""
    if not ctx.cfg.conflicts:
        return ["conflicts is off"]

    def wanted(pr: dict[str, Any]) -> bool:
        return pr["author"] is not None and pr["author"]["__typename"] != "Bot"

    report, told = [], 0
    for pr in _settled(ctx, wanted, sleep, waits):
        number, base, have = pr["number"], pr["baseRefName"], label_names(pr["labels"]["nodes"])
        if pr["mergeable"] == "UNKNOWN":
            report.append(f"#{number}: GitHub doesn't know yet if it has conflicts")
            continue
        conflicts = pr["mergeable"] == "CONFLICTING"
        existing = _own_comment(ctx, pr, CONFLICTS_MARKER)
        if conflicts == (existing is not None and HAS_CONFLICTS in existing["body"]):
            continue
        if not conflicts:
            ctx.post(number, existing, no_conflicts_comment(base))
            report.append(f"#{number}: no longer has conflicts with {base}")
        elif pr["isDraft"] or ctx.has(have, "on_hold"):
            continue
        elif told == MOST_COMMENTS:
            report.append(f"#{number}: has conflicts with {base}, which the next run says, as this one wrote enough")
        else:
            told += 1
            ctx.post(number, existing, conflicts_comment(pr["author"]["login"], base,
                                                         updates=ctx.has(have, "auto_update")), again=True)
            report.append(f"#{number}: has conflicts with {base}")
    return report


@dataclass
class Update:
    """An update that GitHub accepted, whose CI may have to be started"""
    pr: dict[str, Any]
    ran: set[int]
    merge: str = ""
    approved: set[int] = field(default_factory=set)


def _runs(ctx: Context, pr: dict[str, Any], sha: str) -> list[dict[str, Any]]:
    """The CI runs of the PR for commit `sha`"""
    found = ctx.gh.request("GET", f"actions/runs?head_sha={sha}&event=pull_request&per_page=100")["workflow_runs"]
    name = (pr["headRepository"] or {}).get("nameWithOwner")
    return [run for run in found if run["head_branch"] == pr["headRefName"]
            and (run["head_repository"] or {}).get("full_name") == name]


def _is_held(run: dict[str, Any]) -> bool:
    return run["conclusion"] == "action_required"


def _ran_ci(ctx: Context, pr: dict[str, Any]) -> set[int]:
    """The workflows whose CI really ran on the PR's head: it was never held, or someone approved it"""
    runs = _runs(ctx, pr, pr["headRefOid"])
    if any(_is_held(run) for run in runs):
        return set()
    return {run["workflow_id"] for run in runs
            if ctx.gh.request("GET", f"actions/runs/{run['id']}/jobs?per_page=1")["total_count"]}


def merged_tree(gh: GitHub, common: str, ours: str, theirs: str) -> str | None:
    """The content (as the ID of its tree) that merging commit `theirs` into `ours` gives"""
    login = base64.b64encode(f"x-access-token:{gh.token}".encode()).decode()
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{gh.server}/.extraheader",
           "GIT_CONFIG_VALUE_0": f"Authorization: Basic {login}"}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        def git(*args: str) -> str:
            return subprocess.run(["git", "-C", folder, *args], env=env, capture_output=True, text=True, check=True,
                                  timeout=60).stdout

        try:
            git("init", "--quiet", "--bare", f"--object-format={'sha256' if len(ours) == 64 else 'sha1'}")
            git("remote", "add", "origin", f"{gh.server}/{gh.repo}.git")
            git("config", "remote.origin.promisor", "true")
            git("fetch", "--quiet", "--no-tags", "--depth=1", "--filter=blob:none", "origin", common, ours, theirs)
            return git("merge-tree", "--write-tree", f"--merge-base={common}", ours, theirs).split("\n")[0]
        except (OSError, subprocess.SubprocessError):
            return None


def _compare(ctx: Context, base: str, head: str) -> dict[str, Any]:
    return ctx.gh.request("GET", f"compare/{urllib.parse.quote(base, safe='')}...{urllib.parse.quote(head, safe='')}"
                                 "?per_page=1")


def _is_only_the_merge(ctx: Context, pr: dict[str, Any], commit: dict[str, Any]) -> bool:
    """If `commit`, whose first parent is the PR's previous head, only merges the base branch into that"""
    head, onto = pr["headRefOid"], commit["parents"][1]["sha"]
    if _compare(ctx, onto, pr["baseRefName"])["behind_by"]:
        return False
    common = _compare(ctx, onto, head)["merge_base_commit"]["sha"]
    return merged_tree(ctx.gh, common, head, onto) == commit["tree"]["sha"]


def _is_trouble(error: OSError) -> bool:
    """If GitHub or the network has trouble, rather than that a request was wrong"""
    return not isinstance(error, urllib.error.HTTPError) or error.code >= 500 or error.code == 429


def _tell_its_held(ctx: Context, pr: dict[str, Any]) -> None:
    """Says once that a maintainer has to start CI"""
    existing = _own_comment(ctx, pr, UPDATE_MARKER)
    if read_notice(existing["body"] if existing else None).get("why") != HELD:
        ctx.post(pr["number"], existing, held_comment(ctx.mention), again=True)


def _start_ci(ctx: Context, update: Update) -> str | None:
    """Approves the CI of an update, and says what came of it"""
    pr = update.pr
    number, previous = pr["number"], pr["headRefOid"]
    now = ctx.gh.request("GET", f"pulls/{number}")
    head = now["head"]["sha"]
    if now["state"] != "open":
        return f"#{number}: closed since"
    if head == previous:
        return None
    if update.merge not in ("", head):
        return f"#{number}: someone else pushed too, so the CI of that is left to GitHub's rules"
    if not update.merge:
        commit = ctx.gh.request("GET", f"git/commits/{head}")
        if len(commit["parents"]) != 2 or commit["parents"][0]["sha"] != previous:
            return f"#{number}: someone else pushed too, so the CI of that is left to GitHub's rules"
        if not _is_only_the_merge(ctx, pr, commit):
            _tell_its_held(ctx, pr)
            return f"#{number}: can't tell if {head[:7]} is only the update, so a maintainer has to start its CI"
        update.merge = head

    runs = _runs(ctx, pr, head)
    for run in runs:
        if _is_held(run) and run["workflow_id"] in update.ran - update.approved:
            try:
                ctx.gh.request("POST", f"actions/runs/{run['id']}/approve")
            except urllib.error.HTTPError as error:
                if _is_trouble(error):
                    raise
                _tell_its_held(ctx, pr)
                return f"#{number}: GitHub didn't let its CI be started ({error.code} {message(error)})"
            update.approved.add(run["workflow_id"])
    if not update.ran <= {run["workflow_id"] for run in runs}:
        return None
    if any(_is_held(run) and run["workflow_id"] not in update.ran for run in runs):
        _tell_its_held(ctx, pr)
        return f"#{number}: has CI that didn't run before the update, so a maintainer has to start that"
    if existing := _own_comment(ctx, pr, UPDATE_MARKER):
        ctx.gh.request("DELETE", f"issues/comments/{existing['id']}")
    return f"#{number}: its CI was started"


DONE, CURRENT, LATER, NOT_SET_UP = "done", "current", "later", "not set up"


def _merge_base(ctx: Context, pr: dict[str, Any]) -> tuple[str, str]:
    """Asks GitHub to merge the base branch into the PR. Returns what became of that, and what GitHub said"""
    try:
        ctx.gh.request("PUT", f"pulls/{pr['number']}/update-branch", {"expected_head_sha": pr["headRefOid"]})
        return DONE, ""
    except urllib.error.HTTPError as error:
        said = message(error)
        about = said.casefold()
        if "no new commits" in about:
            return CURRENT, said
        if _is_trouble(error):
            raise
        if (error.code not in (403, 422) or "rate limit" in about or "conflict" in about
                or "expected" in about and "head" in about):
            return LATER, f"{error.code} {said}"
        if "not accessible by" in about:
            return NOT_SET_UP, said
        if pr["isCrossRepository"]:
            return FORK if not pr["maintainerCanModify"] else WORKFLOWS if "workflow" in about else REFUSED, said
        return REFUSED, said


def _update(ctx: Context, pr: dict[str, Any], updates: list[Update]) -> str:
    """Updates a PR, adds that to `updates` if its CI may have to be started, and says what came of it"""
    number, base, head = pr["number"], pr["baseRefName"], pr["headRefOid"]
    if pr["mergeable"] != "MERGEABLE":
        return (f"#{number}: not updated, as it has conflicts with {base}" if pr["mergeable"] == "CONFLICTING"
                else f"#{number}: not updated, as GitHub doesn't know yet if it has conflicts")
    if not _compare(ctx, base, head)["behind_by"]:
        return f"#{number}: has all of {base}"
    notice = _own_comment(ctx, pr, UPDATE_MARKER)
    before = read_notice(notice["body"] if notice else None)
    state = {"head": head, "edits": pr["maintainerCanModify"]}
    if before.get("why") not in (None, HELD) and {**before, **state} == before:
        return f"#{number}: not tried, as GitHub refused it before and nothing has changed on it"

    ran: set[int] | None = set()
    if ctx.gh.bot == ACTIONS_BOT:
        try:
            ran = _ran_ci(ctx, pr)
        except urllib.error.HTTPError as error:
            if error.code not in (403, 404):
                raise
            ran = None
    became, said = _merge_base(ctx, pr)
    if became == CURRENT:
        return f"#{number}: has all of {base}"
    if became == LATER:
        return f"#{number}: not updated this time ({said})"
    if became == NOT_SET_UP:
        print(f"::warning title=Bellpull setup::The update job can't update pull requests, as its token needs "
              f"`contents: write` and `pull-requests: write`. See {UPDATES_GUIDE}")
        return f"#{number}: not updated ({said})"
    if became != DONE:
        author = pr["author"]["login"] if pr["author"] and pr["author"]["__typename"] != "Bot" else None
        ctx.post(number, notice, refused_comment(author, base, {"why": became, **state}),
                 again=before.get("why") != became)
        return f"#{number}: GitHub refused to update it ({said})"
    if ran is None:
        _tell_its_held(ctx, pr)
    elif ran:
        updates.append(Update(pr, ran))
    elif notice and before.get("why") != HELD:
        ctx.gh.request("DELETE", f"issues/comments/{notice['id']}")
    return f"#{number}: {base} merged into {head[:7]}"


def _setup(ctx: Context) -> tuple[str, dict[Any, Any], dict[str, Any], dict[str, Any]] | None:
    """The workflow, job and step that update PRs"""
    found = _read(ctx, SETUP)
    files = [(entry["name"], (entry["object"] or {}).get("text")) for entry in (found["workflows"] or {}).get("entries") or []]
    return find_updating(files, itself=is_bellpull((found["action"] or {}).get("text")))


def update_branches(ctx: Context, sleep: Sleep = time.sleep) -> list[str]:
    """Updates the PRs that are to be, and starts the CI of that"""
    def wanted(pr: dict[str, Any]) -> bool:
        have = label_names(pr["labels"]["nodes"])
        return ctx.has(have, "auto_update") and not ctx.has(have, "on_hold")

    prs = _settled(ctx, wanted, sleep, WAITS)
    if not prs:
        return [f"no pull request is labeled {ctx.cfg.labels.auto_update}"]
    if (setup := _setup(ctx)) and (needs := lacking(*setup[1:])):
        print(f"::warning title=Bellpull setup::The update job needs {' and '.join(needs)}. See {UPDATES_GUIDE}")
        return [f"nothing was updated, as the job needs {' and '.join(needs)}"]

    updates: list[Update] = []
    report = []
    for pr in prs:
        try:
            report.append(_update(ctx, pr, updates))
        except OSError as error:
            if not _is_trouble(error):
                raise
            report.append(f"#{pr['number']}: left for the next run, as GitHub had trouble ({error})")
    if isinstance(ctx.gh, DryRun):
        return report
    for wait in CI_WAITS:
        if not updates:
            break
        sleep(wait)
        waiting = []
        for update in updates:
            try:
                became = _start_ci(ctx, update)
            except OSError as error:
                if not _is_trouble(error):
                    raise
                became = None
            if became:
                report.append(became)
            else:
                waiting.append(update)
        updates = waiting
    return report + [f"#{update.pr['number']}: not all of its CI could be started in time" for update in updates]


def automate(ctx: Context, pr: dict[str, Any]) -> str:
    """Turns on updates for a PR, and starts the first"""
    number, base, label = pr["number"], pr["base"]["ref"], ctx.cfg.labels.auto_update
    if pr["state"] != "open":
        return "This is closed, so there's nothing to update."
    setup = _setup(ctx)
    if setup is None:
        return ("This repository's workflow for Bellpull has no job for updates yet, so nothing was turned on. "
                f"[How to add it]({UPDATES_GUIDE}).")
    name, workflow, job, step = setup
    if needs := lacking(workflow, job, step):
        return (f"The job for updates in `{name}` needs {' and '.join(f'`{what}`' for what in needs)}, so nothing was "
                f"turned on. [How to set it up]({UPDATES_GUIDE}).")
    head = pr["head"].get("repo") or {}
    if (head.get("full_name") or "").casefold() != ctx.gh.repo.casefold() and not pr.get("maintainer_can_modify"):
        author = (pr["user"] or {}).get("login")
        return ("This comes from a fork that doesn't allow edits by maintainers, so GitHub won't let Bellpull update it, "
                f"and nothing was turned on. If the fork isn't an organization's, @{author} can allow those on this page.")

    have = label_names(pr["labels"])
    ctx.label(number, have, "auto_update", True)
    for comment in ctx.gh.pages(f"issues/{number}/comments"):
        if (comment["user"] or {}).get("type") == "Bot" and read_notice(comment.get("body")).get("why") not in (None, HELD):
            ctx.gh.request("DELETE", f"issues/comments/{comment['id']}")
    said = [f"Added `{label}`. From now on the latest `{base}` is merged into this, unless there are conflicts, until "
            "`/bellpull stop-updates`."]
    if ctx.has(have, "on_hold"):
        said.append(f"That waits while this is `{ctx.cfg.labels.on_hold}`.")
    elif not _start_updates(ctx, name, workflow):
        said.append("It starts with the next run for updates.")
    if not starts_ci(workflow, job, step):
        said.append(f"A maintainer has to start CI after each update, as the job has no `actions: write` "
                    f"([why]({UPDATES_GUIDE}#ci)).")
    return " ".join(said)


def _start_updates(ctx: Context, name: str, workflow: dict[Any, Any]) -> bool:
    """Starts the workflow that updates PRs, if it can be"""
    if "workflow_dispatch" not in triggers(workflow):
        return False
    try:
        ctx.gh.request("POST", f"actions/workflows/{urllib.parse.quote(name)}/dispatches",
                       {"ref": ctx.repo.default_branch})
    except urllib.error.HTTPError as error:
        if error.code not in (403, 404, 422):
            raise
        return False
    return True


def stop(ctx: Context, pr: dict[str, Any]) -> str:
    """Turns off updates for a PR"""
    have, label = label_names(pr["labels"]), ctx.cfg.labels.auto_update
    ctx.label(pr["number"], have, "auto_update", False)
    return f"Took off `{label}`, so this is no longer updated." if ctx.has(have, "auto_update") else "This wasn't being updated."
