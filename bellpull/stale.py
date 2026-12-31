"""Labels pull requests nobody is working on.

Once a day, every open PR that isn't a bot's (maintainers' PRs too) is labeled "stale", with a new comment
that mentions its author, when

    a maintainer's review asked for something, and   -> answer_days after the review, or after
      the author hasn't answered                        the maintainer's last comment since
    it still "needs template" or "needs signing"     -> answer_days after the label, or after
      (not for a draft)                                 the author's last activity since
    nothing at all has happened on it                -> quiet_days after the last activity. If
                                                        it was the maintainers' turn, they're
                                                        mentioned too
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .commands import only_commands
from .comments import stale_comment
from .config import Labels
from .context import Context, label_names
from .forms import template_problems
from .review import parse_time

ACTIVITY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      state isDraft createdAt lastEditedAt body baseRefName mergeable authorAssociation
      author { ...who }
      editor { ...who }
      labels(first: 100) { nodes { name } }
      commits(last: 50) { nodes { commit {
        committedDate author { name } parents { totalCount } checkSuites(first: 1) { nodes { createdAt } }
      } } }
      timelineItems(last: 100, itemTypes: [
        ISSUE_COMMENT, PULL_REQUEST_REVIEW, HEAD_REF_FORCE_PUSHED_EVENT, REVIEW_REQUESTED_EVENT, REOPENED_EVENT,
        READY_FOR_REVIEW_EVENT, CONVERT_TO_DRAFT_EVENT, RENAMED_TITLE_EVENT, LABELED_EVENT, UNLABELED_EVENT
      ]) {
        nodes {
          __typename
          ... on IssueComment { createdAt body authorAssociation by: author { ...who } }
          ... on PullRequestReview { submittedAt state authorAssociation by: author { ...who } }
          ... on HeadRefForcePushedEvent { createdAt by: actor { ...who } }
          ... on ReviewRequestedEvent { createdAt by: actor { ...who } }
          ... on ReopenedEvent { createdAt by: actor { ...who } }
          ... on ReadyForReviewEvent { createdAt by: actor { ...who } }
          ... on ConvertToDraftEvent { createdAt by: actor { ...who } }
          ... on RenamedTitleEvent { createdAt by: actor { ...who } }
          ... on LabeledEvent { createdAt by: actor { ...who } label { name } }
          ... on UnlabeledEvent { createdAt by: actor { ...who } label { name } }
        }
      }
    }
  }
}
fragment who on Actor { __typename login }"""


@dataclass(frozen=True)
class Activity:
    """What the staleness rules need to know about a PR"""
    # The last time anyone did something
    anyone: datetime
    author: datetime
    since: list[dict[str, Any]]
    labeled: dict[str, datetime]


def pushed_at(pr: dict[str, Any]) -> datetime | None:
    """When the PR's last commit was pushed, other than a bot's merges. Those update it without anyone working on it"""
    for node in reversed(pr["commits"]["nodes"]):
        commit = node["commit"]
        if commit["parents"]["totalCount"] > 1 and ((commit["author"] or {}).get("name") or "").endswith("[bot]"):
            continue
        suites = commit["checkSuites"]["nodes"]
        return parse_time(suites[0]["createdAt"] if suites else commit["committedDate"])
    return None


def activity(pr: dict[str, Any], labels: Labels) -> Activity:
    login = pr["author"]["login"]
    anyone = author = parse_time(pr["createdAt"])
    if pushed := pushed_at(pr):
        anyone = author = max(author, pushed)
    if pr["lastEditedAt"] and pr["editor"] and pr["editor"]["__typename"] != "Bot":
        edited = parse_time(pr["lastEditedAt"])
        anyone = max(anyone, edited)
        if pr["editor"]["login"] == login:
            author = max(author, edited)

    said: list[dict[str, Any]] = []
    labeled: dict[str, datetime] = {}
    for item in pr["timelineItems"]["nodes"]:
        stamp = item["submittedAt"] if item["__typename"] == "PullRequestReview" else item["createdAt"]
        if stamp is None:
            continue
        at, by = parse_time(stamp), item["by"] or {"__typename": "User", "login": "ghost"}
        kind, person = item["__typename"], by["__typename"] != "Bot"
        if kind == "LabeledEvent":
            labeled[item["label"]["name"].casefold()] = at
        elif kind == "UnlabeledEvent":
            name = item["label"]["name"].casefold()
            labeled.pop(name, None)
            if person and name in (labels.stale.casefold(), labels.on_hold.casefold()):
                anyone, author = max(anyone, at), max(author, at)
        elif person:
            anyone = max(anyone, at)
            if by["login"] == login or kind == "HeadRefForcePushedEvent":
                author = max(author, at)
            elif kind == "PullRequestReview" or kind == "IssueComment" and not only_commands(item.get("body")):
                said.append({**item, "at": at, "by": by})
    since = sorted((item for item in said if item["at"] > author), key=lambda item: item["at"])
    return Activity(anyone, author, since, labeled)


def staleness(ctx: Context, number: int, pr: dict[str, Any], now: datetime) -> tuple[list[str], bool]:
    """Why the PR is stale, if it is, and if it's waiting on a maintainer rather than its author"""
    settings, labels = ctx.cfg.stale, ctx.cfg.labels
    assert settings
    seen = activity(pr, labels)
    writers: dict[str, bool] = {}

    def writes(user: dict[str, Any], association: str) -> bool:
        login = user["login"]
        if login not in writers:
            writers[login] = ctx.can_write({"login": login, "type": user["__typename"]}, association)
        return writers[login]

    def overdue(start: datetime, days: int) -> bool:
        return now - start >= timedelta(days=days)

    def age(start: datetime) -> str:
        days = (now - start).days
        return f"{days} day{'s' if days != 1 else ''}"

    asked = [item for item in seen.since if writes(item["by"], item["authorAssociation"])]
    reviews = [item for item in asked if item["__typename"] == "PullRequestReview"
               and item["state"] in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")]
    approved = bool(reviews) and reviews[-1]["state"] == "APPROVED"

    reasons = []
    if reviews and not approved and overdue(asked[-1]["at"], settings.answer_days):
        reasons.append(f"It was reviewed {age(reviews[-1]['at'])} ago, and the review hasn't been answered.")

    from_writer = writes(pr["author"], pr["authorAssociation"])
    if not from_writer and not pr["isDraft"]:
        def since(name: str) -> datetime | None:
            """When the label was added, if that has gone unanswered for too long"""
            added = seen.labeled.get(name.casefold())
            return added if added and overdue(max(added, seen.author), settings.answer_days) else None

        added = since(labels.needs_template) if ctx.cfg.template is not None else None
        if added and template_problems(pr["body"] or "", [f["filename"] for f in ctx.gh.pages(f"pulls/{number}/files")],
                                       ctx.cfg.template or (), ctx.repo.templates):
            reasons.append(f"Its description has been missing parts of the template for {age(added)}.")
        if added := since(labels.needs_signing):
            reasons.append(f"It has had commits without a verified signature for {age(added)}.")
    if reasons:
        return reasons, False

    if overdue(seen.anyone, settings.quiet_days):
        ours = not from_writer and not pr["isDraft"] and (approved or not asked)
        return [f"The last activity on it was {age(seen.anyone)} ago."], ours
    return [], False


def update_stale(ctx: Context, number: int, now: datetime, *, mark: bool) -> list[str]:
    """Adds or takes off "stale". With `mark` off, it only takes it off."""
    if ctx.cfg.stale is None:
        return []
    owner, name = ctx.gh.repo.split("/")
    pr = ctx.gh.graphql(ACTIVITY, owner=owner, name=name, number=number)["repository"]["pullRequest"]
    if pr["state"] != "OPEN" or not pr["author"] or pr["author"]["__typename"] == "Bot":
        return []
    have, stale = label_names(pr["labels"]["nodes"]), ctx.cfg.labels.stale
    marked = ctx.has(have, "stale")
    reasons, ours = ([], False) if ctx.has(have, "on_hold") else staleness(ctx, number, pr, now)
    if not reasons:
        ctx.label(number, have, "stale", False)
        return [f"#{number}: no longer {stale}"] if marked else []
    if marked:
        return [f"#{number}: still {stale}"]
    if not mark:
        return []
    ctx.post(number, None, stale_comment(ctx.cfg, pr["author"]["login"], reasons, ours=ours, mention=ctx.mention,
                                         conflicts=pr["baseRefName"] if pr["mergeable"] == "CONFLICTING" else None))
    ctx.label(number, have, "stale", True)
    return [f"#{number}: marked {stale}"] + reasons


def sweep(ctx: Context, now: datetime) -> list[str]:
    if ctx.cfg.stale is None:
        return ["stale is off"]
    numbers = [pr["number"] for pr in ctx.gh.pages("pulls?state=open")]
    report = [line for number in numbers for line in update_stale(ctx, number, now, mark=True)]
    return [f"{len(numbers)} open pull requests"] + report
