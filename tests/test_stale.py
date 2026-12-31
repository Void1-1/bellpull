"""When a pull request is marked stale, and when it stops being"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from bellpull.comments import LINKED_MARKER, MARKER
from bellpull.config import Config
from bellpull.stale import ACTIVITY, pushed_at, sweep, update_stale

from helpers import BOT, CFG, FILLED, ORDINARY, REPO, FakeGitHub, context, removed, settings


NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)


def ago(days: float) -> str:
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def who(login: str) -> dict:
    return {"__typename": "Bot" if login == "github-actions" else "User", "login": login}


def event(kind: str, days: float, login: str, **extra) -> dict:
    return {"__typename": kind, "createdAt": ago(days), "authorAssociation": "NONE", "by": who(login), **extra}


def said(days: float, login: str) -> dict:
    return event("IssueComment", days, login)


def reviewed(days: float, login: str = "writer", state: str = "CHANGES_REQUESTED") -> dict:
    return event("PullRequestReview", days, login, submittedAt=ago(days), state=state)


def labeled(days: float, name: str, login: str = "github-actions") -> dict:
    return event("LabeledEvent", days, login, label={"name": name})


def unlabeled(days: float, name: str, login: str) -> dict:
    return event("UnlabeledEvent", days, login, label={"name": name})


def commit(pushed: float, author: str = "someone", parents: int = 1) -> dict:
    return {"commit": {"committedDate": ago(pushed + 30), "author": {"name": author}, "parents": {"totalCount": parents},
                       "checkSuites": {"nodes": [{"createdAt": ago(pushed)}]}}}


def stale_pr(*timeline: dict, pushed: float = 60, labels: tuple[str, ...] = (), author: str = "someone",
             **extra) -> dict:
    """A PR as the activity query returns it, opened and last pushed to `pushed` days ago"""
    return {"state": "OPEN", "isDraft": False, "createdAt": ago(pushed), "lastEditedAt": None, "editor": None,
            "body": FILLED, "baseRefName": "main", "mergeable": "MERGEABLE", "authorAssociation": "NONE",
            "author": who(author), "labels": {"nodes": [{"name": name} for name in labels]},
            "commits": {"nodes": [commit(pushed)]}, "timelineItems": {"nodes": list(timeline)}, **extra}


class StaleGitHub(FakeGitHub):
    def __init__(self, pr: dict, **kwargs) -> None:
        super().__init__(writers=("writer",), pulls=({"number": 7},), **kwargs)
        self.pr = pr

    def graphql(self, query: str, **variables):
        assert query == ACTIVITY and variables == {"owner": "o", "name": "r", "number": 7}
        return {"repository": {"pullRequest": self.pr}}


def swept(pr: dict, cfg: Config = CFG, **kwargs) -> StaleGitHub:
    gh = StaleGitHub(pr, **kwargs)
    sweep(context(gh, cfg), NOW)
    return gh


def stale_comments(gh: FakeGitHub) -> list[str]:
    return [body["body"] for _, path, body in gh.sent if path == "issues/7/comments"]


def is_marked(gh: FakeGitHub) -> bool:
    marked = ("POST", "issues/7/labels", {"labels": ["stale"]}) in gh.sent
    assert len(stale_comments(gh)) == marked
    return marked


@pytest.mark.parametrize("pr, marked", [
    (stale_pr(pushed=29.9), False),
    (stale_pr(pushed=30), True),
    (stale_pr(said(29, "passerby")), False),
    (stale_pr(said(1, "github-actions"), labeled(1, "app")), True),
    (stale_pr(reviewed(6.9)), False),
    (stale_pr(reviewed(7)), True),
    (stale_pr(reviewed(7, state="COMMENTED")), True),
    (stale_pr(reviewed(7, "passerby")), False),
    (stale_pr(reviewed(7, state="APPROVED")), False),
    (stale_pr(reviewed(9), reviewed(8, state="APPROVED")), False),
    (stale_pr(reviewed(9), said(8, "someone")), False),
    (stale_pr(reviewed(9), reviewed(8, "someone", "COMMENTED")), False),
    (stale_pr(reviewed(9), event("ReviewRequestedEvent", 8, "someone")), False),
    (stale_pr(reviewed(9), said(8, "passerby")), True),
    (stale_pr(reviewed(9), said(2, "writer")), False),
    (stale_pr(reviewed(9), pushed=8), False),
    (stale_pr(reviewed(9), lastEditedAt=ago(8), editor=who("someone")), False),
    (stale_pr(reviewed(9), lastEditedAt=ago(8), editor=who("writer")), True),
    (stale_pr(event("PullRequestReview", 9, "writer", submittedAt=None, state="PENDING"), pushed=20), False),
], ids=["almost a month", "a month", "a comment", "only bots", "almost a week", "a week", "review comments",
        "a passerby's review", "approved", "approved later", "answered", "answered inline", "asked for a review",
        "someone else answered", "maintainer followed up", "pushed", "edited", "edited by a maintainer",
        "unsubmitted review"])
def test_when_a_pr_is_stale(pr, marked):
    assert is_marked(swept(pr)) is marked


def test_the_push_time_falls_back_to_the_commits_date():
    pr = stale_pr(pushed=20)
    pr["commits"]["nodes"][0]["commit"]["checkSuites"]["nodes"] = []
    assert pushed_at(pr) == NOW - timedelta(days=50)


@pytest.mark.parametrize("newer, marked", [
    ((commit(3, BOT, 2), commit(1, "my-app[bot]", 2)), True),
    ((commit(3, "someone", 2),), False),
    ((commit(3, "pre-commit-ci[bot]"),), False),
    ((commit(3, BOT, 2), commit(1)), False),
], ids=["only updates", "merged by hand", "a bot's own change", "pushed after an update"])
def test_updates_arent_activity(newer, marked):
    pr = stale_pr(pushed=60)
    pr["commits"]["nodes"] += newer
    assert is_marked(swept(pr)) is marked


def test_a_pr_with_nothing_but_updates_goes_by_when_it_was_opened():
    pr = stale_pr(pushed=60, commits={"nodes": [commit(1, BOT, 2)]})
    assert pushed_at(pr) is None and is_marked(swept(pr))


def test_the_stale_comment_mentions_the_author_and_says_why():
    [body] = stale_comments(swept(stale_pr(reviewed(8), mergeable="CONFLICTING")))
    assert body.startswith("@someone, this pull request was marked `stale`")
    assert "reviewed 8 days ago" in body and "conflicts with `main`" in body
    assert "@owner" not in body and "won't be closed" in body
    assert MARKER not in body and LINKED_MARKER not in body


@pytest.mark.parametrize("pr, ours", [
    (stale_pr(), True),
    (stale_pr(reviewed(40, state="APPROVED")), True),
    (stale_pr(said(40, "writer")), False),
    (stale_pr({**said(40, "writer"), "body": "/bellpull check"}), True),
    (stale_pr({**said(40, "writer"), "body": "/bellpull check\nCan you rebase?"}), False),
    (stale_pr(isDraft=True), False),
    (stale_pr(author="writer"), False),
], ids=["never reviewed", "approved", "maintainer commented last", "maintainer used a command", "and asked something", "draft", "a maintainer's own"])
def test_maintainers_are_mentioned_when_its_their_turn(pr, ours):
    [body] = stale_comments(swept(pr))
    assert ("cc @owner" in body) is ours and ("Are you still working on it?" in body) is not ours


@pytest.mark.parametrize("name, body, says", [
    ("needs template", "no template", "missing parts of the template for 8 days"),
    ("needs signing", FILLED, "without a verified signature for 8 days"),
])
def test_a_check_left_failing_for_a_week_is_stale(name, body, says):
    [comment] = stale_comments(swept(stale_pr(labeled(8, name), pushed=9, labels=(name,), body=body)))
    assert says in comment
    for pr in (stale_pr(labeled(6, name), pushed=9, body=body),
               stale_pr(labeled(8, name), pushed=9, body=body, isDraft=True),
               stale_pr(labeled(8, name), pushed=9, body=body, author="writer"),
               stale_pr(labeled(8, name), said(5, "someone"), pushed=9, body=body),
               stale_pr(labeled(8, name), unlabeled(7.5, name, "github-actions"), pushed=9, body=body)):
        assert not is_marked(swept(pr))


def test_needs_template_copied_from_an_issue_doesnt_make_a_pr_stale():
    pr = stale_pr(labeled(8, "needs template"), pushed=9, labels=("needs template",))
    assert not is_marked(swept(pr, files=(ORDINARY,)))


def test_a_stale_pr_is_told_once():
    assert swept(stale_pr(labeled(1, "stale"), labels=("stale",))).sent == []


@pytest.mark.parametrize("pr", [
    stale_pr(labels=("on hold",)),
    stale_pr(author="github-actions"),
    {**stale_pr(), "author": None},
    stale_pr(state="MERGED"),
    stale_pr(labeled(40, "stale"), unlabeled(3, "stale", "writer")),
    stale_pr(reviewed(40), labeled(39, "on hold", "writer"), unlabeled(3, "on hold", "writer")),
], ids=["on hold", "a bot's", "deleted author", "merged since", "stale taken off by hand", "hold just ended"])
def test_a_pr_that_is_left_alone(pr):
    assert swept(pr).sent == []


@pytest.mark.parametrize("pr, off", [
    (stale_pr(labeled(9, "stale"), said(0, "someone"), labels=("stale",)), True),
    (stale_pr(labeled(9, "stale"), labels=("stale", "on hold")), True),
    (stale_pr(reviewed(20), labeled(9, "stale"), said(0, "passerby"), labels=("stale",)), False),
    (stale_pr(labels=()), False),
], ids=["answered", "on hold", "someone else commented", "not marked yet"])
def test_an_event_only_ever_takes_stale_off(pr, off):
    gh = StaleGitHub(pr)
    update_stale(context(gh), 7, NOW, mark=False)
    assert removed(gh) == (["issues/7/labels/stale"] if off else []) and gh.sent == []


def test_the_days_are_settings_and_it_can_be_off():
    cfg = settings("stale: { quiet_days: 90, answer_days: 1 }")
    assert not is_marked(swept(stale_pr(pushed=89), cfg)) and is_marked(swept(stale_pr(pushed=90), cfg))
    [body] = stale_comments(swept(stale_pr(reviewed(1)), cfg))
    assert "reviewed 1 day ago" in body
    gh = swept(stale_pr(pushed=900), settings("stale: false"))
    assert gh.sent == gh.calls == []


def test_a_label_that_only_differs_in_case_is_the_same_one():
    assert swept(stale_pr(labeled(1, "Stale"), labels=("Stale",))).sent == []
    assert swept(stale_pr(labels=("On Hold",))).sent == []


def test_a_renamed_label():
    cfg = settings("labels: { stale: inactive }")
    [body] = stale_comments(gh := swept(stale_pr(labels=("stale",)), cfg))
    assert "marked `inactive`" in body and ("POST", "issues/7/labels", {"labels": ["inactive"]}) in gh.sent


def test_an_organization_without_maintainers_mentions_nobody():
    gh = StaleGitHub(stale_pr())
    sweep(context(gh, CFG, replace(REPO, owner_is_person=False)), NOW)
    [body] = stale_comments(gh)
    assert "waiting for a maintainer, not for you." in body and "cc" not in body


def test_a_template_check_that_is_off_makes_nothing_stale():
    pr = stale_pr(labeled(8, "needs template"), pushed=9, labels=("needs template",), body="")
    assert is_marked(swept(pr)) and not is_marked(swept(pr, settings("template: false")))
