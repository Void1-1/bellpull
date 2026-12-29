"""Matches a pull request with the issues it closes.

For a PR from anyone but a bot, each issue that merging it closes and is

    open, with nobody assigned                      -> assigned to the PR's author
    the same, but GitHub won't let them be assigned -> comment on the issue, asking them
      (without write access, they have to have         to reply there. Any comment of
      commented on the issue first)                    theirs on it then assigns them
    closed                                          -> comment: may be handled already
    assigned to someone else                        -> comment: may be in progress
"""

from __future__ import annotations

import re
import urllib.error
import urllib.parse
from typing import Any

from .comments import LINKED, LINKED_MARKER, invite_comment, invite_marker, linked_comment
from .context import Context, label_names
from .forms import form_problems, match_form

# Max issues a PR can make the bot comment on
INVITE_LIMIT = 3
# Issues looked up from a PR's commits, each a request
COMMIT_ISSUES_LIMIT = 20

ISSUE_FIELDS = """
fragment issueFields on Issue {
  number state stateReason body authorAssociation
  author { __typename login }
  repository { nameWithOwner }
  labels(first: 100) { nodes { name } }
  assignees(first: 20) { nodes { login } }
  unassigned: timelineItems(last: 50, itemTypes: [UNASSIGNED_EVENT]) {
    nodes { ... on UnassignedEvent { assignee { ... on User { login } } } }
  }
}"""

CLOSING_ISSUES = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    pullRequest(number: $number) {
      state baseRefName
      closingIssuesReferences(first: 50) { nodes { ...issueFields } }
      commits(last: 100) { nodes { commit { messageHeadlineHTML messageBodyHTML } } }
    }
  }
}""" + ISSUE_FIELDS

ONE_ISSUE = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { issue(number: $number) { ...issueFields } }
}""" + ISSUE_FIELDS


def commit_closes(server: str) -> re.Pattern[str]:
    return re.compile(r'aria-label="This commit closes issue #\d+\."[^>]*>[^<]*</span>[^<]*'
                      rf'<a [^>]*\bhref="{re.escape(server)}/([^/"]+/[^/"]+)/issues/(\d+)"')


def closing_issues(ctx: Context, number: int) -> tuple[str, list[dict[str, Any]]]:
    """The state of PR `number`, and the issues of this repository that merging it closes"""
    gh = ctx.gh
    owner, name = gh.repo.split("/")
    repo = gh.graphql(CLOSING_ISSUES, owner=owner, name=name, number=number)["repository"]
    pr = repo["pullRequest"]
    issues = {issue["number"]: issue for issue in pr["closingIssuesReferences"]["nodes"]
              if issue["repository"]["nameWithOwner"] == gh.repo}
    if pr["baseRefName"] == repo["defaultBranchRef"]["name"]:
        html = "\n".join(part for node in pr["commits"]["nodes"]
                         for part in (node["commit"]["messageHeadlineHTML"], node["commit"]["messageBodyHTML"]))
        found = dict.fromkeys(int(m.group(2)) for m in commit_closes(gh.server).finditer(html)
                              if m.group(1).casefold() == gh.repo.casefold())
        for extra in [n for n in found if n not in issues][:COMMIT_ISSUES_LIMIT]:
            issue = gh.graphql(ONE_ISSUE, owner=owner, name=name, number=extra)["repository"]["issue"]
            if issue:
                issues[extra] = issue
    return pr["state"], list(issues.values())


def clear_closed_issues(ctx: Context, number: int) -> list[str]:
    """Removes "needs template" from the open issues PR `number` closes, once its description passes.

    Only for a repository where another workflow copies labels from a PR to the issues it closes
    """
    if not ctx.cfg.linked_issues or not ctx.cfg.linked_issues.labels_copied:
        return []
    owner, name = ctx.gh.repo.split("/")
    pr = ctx.gh.graphql(CLOSING_ISSUES, owner=owner, name=name, number=number)["repository"]["pullRequest"]
    issue_forms = ctx.repo.issue_forms
    report = []
    for issue in pr["closingIssuesReferences"]["nodes"]:
        have = label_names(issue["labels"]["nodes"])
        if (issue["state"] != "OPEN" or issue["repository"]["nameWithOwner"] != ctx.gh.repo
                or not ctx.has(have, "needs_template")):
            continue
        author = issue["author"] or {"__typename": "User", "login": "ghost"}
        user = {"login": author["login"], "type": "Bot" if author["__typename"] == "Bot" else "User"}
        body = issue["body"] or ""
        if (ctx.cfg.issue_forms and not ctx.can_write(user, issue["authorAssociation"])
                and form_problems(body, match_form(body, issue_forms.forms), issue_forms)):
            continue
        ctx.label(issue["number"], have, "needs_template", False)
        report.append(f"#{issue['number']}: {ctx.cfg.labels.needs_template} cleared, as #{number} passes")
    return report


def can_be_assigned(ctx: Context, number: int, login: str) -> bool:
    """GitHub drops an assignee it doesn't allow without an error, so ask first"""
    try:
        ctx.gh.request("GET", f"issues/{number}/assignees/{urllib.parse.quote(login)}")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False
        raise
    return True


def match_linked_issues(ctx: Context, pr: dict[str, Any], *, safe: bool) -> list[str]:
    """Assigns the author of `pr` to the issues it closes that are free, or asks them to comment
    where GitHub needs that first, and comments on the PR about those that are closed or someone
    else's. With `safe` off, a maintainer should see the PR first, and it only does the last."""
    settings = ctx.cfg.linked_issues
    if settings is None or pr["user"].get("type") == "Bot":
        return []
    login: str = pr["user"]["login"]
    state, issues = closing_issues(ctx, pr["number"])
    if state != "OPEN":
        return []

    closed: list[tuple[int, str | None]] = []
    taken: list[tuple[int, list[str]]] = []
    invites = 0
    report = []
    for issue in issues:
        number = issue["number"]
        assignees = [user["login"] for user in issue["assignees"]["nodes"]]
        if issue["state"] != "OPEN":
            closed.append((number, issue["stateReason"]))
            report.append(f"#{number}: already closed")
        elif login in assignees:
            continue
        elif assignees:
            taken.append((number, assignees))
            report.append(f"#{number}: already assigned to {', '.join(assignees)}")
        elif not settings.assign:
            continue
        elif not safe:
            report.append(f"#{number}: not assigned, as a maintainer should look at the PR first")
        elif login in {(event["assignee"] or {}).get("login") for event in issue["unassigned"]["nodes"]}:
            report.append(f"#{number}: not assigned, as {login} was unassigned from it before")
        elif not can_be_assigned(ctx, number, login):
            report.append(f"#{number}: not assigned, as GitHub needs {login} to comment on it first")
            invites += 1
            if invites <= INVITE_LIMIT and not ctx.comment_with(number, invite_marker(login)):
                ctx.post(number, None, invite_comment(login, pr["number"]))
        else:
            ctx.gh.request("POST", f"issues/{number}/assignees", {"assignees": [login]})
            report.append(f"#{number}: assigned to {login}")

    if settings.comment:
        existing = ctx.comment_with(pr["number"], LINKED_MARKER)
        if existing or closed or taken:
            before = set(LINKED.findall(existing.get("body") or "")) if existing else set()
            ctx.post(pr["number"], existing, linked_comment(closed, taken, login),
                     again=bool({str(number) for number, _ in (*closed, *taken)} - before))
    return report
