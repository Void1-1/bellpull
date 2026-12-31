"""What the bot does about an event, with the settings a repository starts with and others"""

from __future__ import annotations

import urllib.error
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

import pytest

from bellpull import events
from bellpull.comments import MARKER, issue_comment, pr_comment, read_state, to
from bellpull.config import Config
from bellpull.forms import read_forms
from bellpull.github import GraphQLError
from bellpull.repository import Repository
from bellpull.review import fingerprint, review_files

from helpers import (BOT, CFG, FORMS, ORDINARY, REPO, FakeGitHub, added, comments_on, context, labeled_with, pr_event,
                     removed, rendered, settings)

WORKFLOW = added(".github/workflows/x.yml", "on: push")
CLOSED = ("PATCH", "pulls/7", {"state": "closed"})
BARE = Repository(owner="owner")


def handle_pr(gh: FakeGitHub, event: dict, cfg: Config = CFG, repo: Repository = REPO) -> list[str]:
    return events.handle_pr(context(gh, cfg, repo), event)


def test_nothing_is_closed_until_the_settings_say_so():
    gh = FakeGitHub(files=(WORKFLOW,))
    handle_pr(gh, pr_event(), settings())
    assert CLOSED not in gh.sent and labeled_with(gh) == ["security review"]
    [comment] = comments_on(gh)
    assert "closed automatically" not in comment and "@someone, a maintainer will take a closer look" in comment
    assert "cc @owner" in comment

    gh = FakeGitHub(files=(WORKFLOW,))
    handle_pr(gh, pr_event(), settings("close: true"))
    assert CLOSED in gh.sent and "closed automatically" in comments_on(gh)[0]


def test_an_ordinary_pr_is_left_alone_with_the_defaults():
    gh = FakeGitHub(files=(ORDINARY,))
    handle_pr(gh, pr_event(), Config(), BARE)
    assert gh.sent == []


@pytest.mark.parametrize("body, repo, says", [
    ("", BARE, "A reviewer needs to know what it's for:\n\n- The description is empty."),
    ("## Why\r\n\r\n- [ ] Tests pass\r\n", replace(REPO, templates=("## Why\n<!-- why? -->\n- [ ] Tests pass",)),
     "Nothing in the template has been filled in yet."),
])
def test_without_sections_only_an_empty_or_unfilled_description_is_reported(body, repo, says):
    gh = FakeGitHub(files=(ORDINARY,))
    handle_pr(gh, pr_event(body=body), Config(), repo)
    assert says in comments_on(gh)[0] and labeled_with(gh) == ["needs template"]


def test_the_template_link_follows_the_repository():
    repo = replace(REPO, default_branch="trunk", template_path="docs/pull_request_template.md")
    gh = FakeGitHub(files=(ORDINARY,))
    gh.server = "https://git.example.com"
    handle_pr(gh, pr_event(body="x"), CFG, repo)
    assert "(https://git.example.com/o/r/blob/trunk/docs/pull_request_template.md)" in comments_on(gh)[0]


UNSIGNED = ({"sha": "abc1234def", "commit": {"verification": {"verified": False}}},)


@pytest.mark.parametrize("signing, rules, base, checked", [
    ("auto", ("required_signatures", "deletion"), "main", True), ("auto", ("deletion",), "main", False),
    ("true", (), "main", True), ("true", (), "feature", False), ("false", ("required_signatures",), "main", False),
])
def test_signatures_are_asked_for_where_the_branch_needs_them(signing, rules, base, checked):
    gh = FakeGitHub(files=(ORDINARY,), rules=rules, pr_commits=UNSIGNED)
    handle_pr(gh, pr_event(base={"ref": base}), settings(f"signing: {signing}"))
    assert labeled_with(gh) == (["needs signing"] if checked else [])
    assert any("`abc1234`" in comment for comment in comments_on(gh)) is checked


def test_a_repository_without_rulesets_needs_no_signatures(monkeypatch):
    gh = FakeGitHub(files=(ORDINARY,), pr_commits=UNSIGNED)
    pages = gh.pages

    def answer(path: str, limit: int = 30) -> list:
        if path.startswith("rules/"):
            raise urllib.error.HTTPError(path, code, "no", {}, None)  # type: ignore[arg-type]
        return pages(path, limit)

    monkeypatch.setattr(gh, "pages", answer)
    code = 403
    handle_pr(gh, pr_event(), Config())
    assert gh.sent == []
    code = 500
    with pytest.raises(urllib.error.HTTPError):
        handle_pr(gh, pr_event(), Config())


def test_labels_of_checks_that_are_off_arent_taken_away():
    labels = ("needs template", "needs signing")
    gh = FakeGitHub(files=(ORDINARY,))
    handle_pr(gh, pr_event(labels=labels), settings("template: false\nsigning: false"))
    assert removed(gh) == []
    gh = FakeGitHub(files=(ORDINARY,))
    handle_pr(gh, pr_event(labels=labels), Config())
    assert removed(gh) == ["issues/7/labels/needs%20template", "issues/7/labels/needs%20signing"]


def test_labels_can_be_renamed_and_ignore_case_as_github_does():
    cfg = settings("labels:\n  security_review: 'Security: review'")
    gh = FakeGitHub(files=(WORKFLOW,))
    handle_pr(gh, pr_event(), cfg)
    assert labeled_with(gh) == ["Security: review"]
    gh = FakeGitHub(files=(WORKFLOW,))
    handle_pr(gh, pr_event(labels=("security: REVIEW",)), cfg)
    assert labeled_with(gh) == []
    gh = FakeGitHub(files=(ORDINARY,))
    handle_pr(gh, pr_event(labels=("security: REVIEW",)), cfg)
    assert removed(gh) == ["issues/7/labels/security%3A%20REVIEW"]


@pytest.mark.parametrize("sender, clears", [("writer", True), ("someone", False), ("passerby", False)])
def test_a_maintainer_who_reopens_a_pr_overrules_closing(sender, clears):
    gh = FakeGitHub(files=(WORKFLOW,), writers=("writer",))
    handle_pr(gh, pr_event(action="reopened", sender=sender))
    assert (CLOSED in gh.sent) is not clears
    assert ("maintainer cleared" in labeled_with(gh)) is clears
    assert ("a maintainer cleared this" in comments_on(gh)[0]) is clears


def test_maintainers_are_mentioned_once_per_finding():
    gh = FakeGitHub(files=(WORKFLOW,))
    handle_pr(gh, pr_event())
    [body] = comments_on(gh)
    [finding] = review_files([WORKFLOW], CFG, lines=1, count=1)
    assert "cc @owner" in body and read_state(body) == {fingerprint(finding.key)}

    ours = {"id": 5, "user": {"login": BOT}, "body": body}
    gh = FakeGitHub(files=(WORKFLOW, added("a.pth", "")), comments=(ours,))
    handle_pr(gh, pr_event())
    # A new comment in place of the old one, since GitHub doesn't notify someone of an edit
    [again] = comments_on(gh)
    assert "cc @owner" in again and len(read_state(again)) == 2 and removed(gh) == ["issues/comments/5"]
    gh = FakeGitHub(files=(WORKFLOW,), comments=(ours,))
    handle_pr(gh, pr_event())
    [(method, path, same)] = [sent for sent in gh.sent if "body" in sent[2]]
    assert (method, path) == ("PATCH", "issues/comments/5") and "cc @" not in same["body"]


def test_only_the_bots_own_comment_is_taken_for_its():
    theirs = {"id": 5, "user": {"login": "someone"}, "body": f"{MARKER}"}
    gone = {"id": 6, "user": None, "body": MARKER}
    gh = FakeGitHub(files=(WORKFLOW,), comments=(theirs, gone))
    handle_pr(gh, pr_event())
    assert len(comments_on(gh)) == 1
    gh = FakeGitHub(files=(WORKFLOW,), comments=({"id": 9, "user": {"login": "my-app[bot]"}, "body": MARKER},))
    gh.bot = "my-app[bot]"
    handle_pr(gh, pr_event())
    assert removed(gh) == ["issues/comments/9"]


def test_the_author_is_told_again_only_when_something_new_is_wrong():
    gh = FakeGitHub(files=(ORDINARY,))
    handle_pr(gh, pr_event(body="## Why\n\nIt"))
    [body] = comments_on(gh)
    assert f"{MARKER}\n\n@someone, thanks for the pull request! The description" in body
    ours = {"id": 5, "user": {"login": BOT}, "body": body}

    gh = FakeGitHub(files=(ORDINARY,), comments=(ours,))
    handle_pr(gh, pr_event(body="## What this changes\n\nIt"))
    assert comments_on(gh) == removed(gh) == [] and gh.sent[0][:2] == ("PATCH", "issues/comments/5")
    gh = FakeGitHub(files=(ORDINARY,), comments=(ours,))
    handle_pr(gh, pr_event(labels=("needs template",)))
    [(_, path, fixed)] = gh.sent
    assert path == "issues/comments/5" and "@someone, everything checks out now." in fixed["body"]

    gh = FakeGitHub(files=(ORDINARY,), comments=({**ours, "body": fixed["body"]},))
    handle_pr(gh, pr_event(body=""))
    assert len(comments_on(gh)) == 1 and removed(gh) == ["issues/comments/5"]


def test_someone_is_only_mentioned_once_and_a_bot_never():
    gh = FakeGitHub(files=(WORKFLOW,))
    handle_pr(gh, pr_event("Alice"), settings("maintainers: [alice, bob]"))
    assert comments_on(gh)[0].count("@") == 2 and "cc @bob" in comments_on(gh)[0]
    gh = FakeGitHub(files=(WORKFLOW,))
    handle_pr(gh, pr_event("renovate[bot]", kind="Bot"))
    assert "@renovate" not in comments_on(gh)[0] and "cc @owner" in comments_on(gh)[0]


@pytest.mark.parametrize("text, said", [
    ("Thanks!", "@a, thanks!"), ("**This was** x", "@a, **this was** x"), ("#1 is", "@a, #1 is"), ("`x` is", "@a, `x` is"),
])
def test_saying_something_to_someone(text, said):
    assert to("a", text) == said and to(None, text) == text


@pytest.mark.parametrize("bot, text, signature", [
    (BOT, "", "<sub>bellpull[bot]</sub>"), (BOT, "name: Porter", "<sub>Porter</sub>"), (BOT, "name: false", None),
    ("my-app[bot]", "", None),
])
def test_comments_are_signed_unless_the_bot_has_a_name_of_its_own(bot, text, signature):
    gh = FakeGitHub(files=(WORKFLOW,))
    gh.bot = bot
    handle_pr(gh, pr_event(), settings(text))
    [body] = comments_on(gh)
    assert body.endswith(signature) if signature else "<sub>" not in body


def test_who_is_mentioned():
    gh = FakeGitHub()
    assert context(gh).mention == ["owner"]
    assert context(gh, settings("maintainers: ['@a', org/team]")).mention == ["a", "org/team"]
    organization = replace(REPO, owner_is_person=False)
    assert context(gh, repo=organization).mention == []
    assert context(gh, settings("maintainers: a"), organization).mention == ["a"]


def test_a_new_account_check_that_is_off_asks_nothing():
    gh = FakeGitHub(files=(ORDINARY,))
    handle_pr(gh, pr_event(), settings("new_account_days: 0"))
    assert not any(path.startswith("/users/") for _, path in gh.calls)


def test_a_resolved_comment_says_so():
    body = pr_comment(context(FakeGitHub()), [], [], was_cleared=False, mention=[], pinged={"abc"})
    assert body.startswith(MARKER) and "Everything checks out" in body and "cc" not in body


def test_unsigned_commits_are_listed_with_how_to_sign():
    body = pr_comment(context(FakeGitHub()), [], [], was_cleared=False, mention=[], pinged=set(), unsigned=["abc1234"])
    assert "This commit doesn't have a verified signature" in body and "`abc1234`" in body
    assert "git rebase -S" in body and "Everything checks out" not in body
    shas = [f"{n:07d}" for n in range(13)]
    body = pr_comment(context(FakeGitHub()), [], [], was_cleared=False, mention=[], pinged=set(), unsigned=shas)
    assert "These 13 commits don't" in body and ", and 3 more." in body and f"`{shas[-1]}`" not in body


def issue_event(body: str, *, action: str = "opened", labels: tuple[str, ...] = ()) -> dict:
    user = {"login": "someone", "type": "User"}
    return {"action": action, "sender": user, "issue": {
        "number": 7, "state": "open", "user": user, "author_association": "NONE", "body": body,
        "labels": [{"name": name} for name in labels]}}


def handle_issue(gh: FakeGitHub, event: dict, cfg: Config = CFG, repo: Repository = REPO) -> list[str]:
    return events.handle_issue(context(gh, cfg, repo), event)


CLOSED_ISSUE = ("PATCH", "issues/7", {"state": "closed", "state_reason": "not_planned"})


def test_an_issue_that_follows_no_form():
    gh = FakeGitHub()
    handle_issue(gh, issue_event("Check out my site!"))
    assert CLOSED_ISSUE in gh.sent and labeled_with(gh) == []
    assert "https://github.com/o/r/issues/new/choose" in comments_on(gh)[0] and "cc @owner" in comments_on(gh)[0]
    assert "@someone, this issue doesn't follow" in comments_on(gh)[0]
    for event, cfg in ((issue_event("x", action="edited"), CFG), (issue_event("x"), settings()),
                       (issue_event("x", labels=("maintainer cleared",)), CFG)):
        gh = FakeGitHub()
        handle_issue(gh, event, cfg)
        assert CLOSED_ISSUE not in gh.sent and labeled_with(gh) == ["needs template"]


FORM = "name: Bug\nbody:\n  - type: input\n    attributes: { label: Version }\n    validations: { required: true }\n"


@pytest.mark.parametrize("files, needed", [
    ({"bug.yml": FORM}, False), ({"bug.yml": FORM, "config.yml": "blank_issues_enabled: true"}, False),
    ({"bug.yml": FORM, "config.yml": "blank_issues_enabled: false"}, True),
    ({"bug.yml": FORM, "config.yml": "blank_issues_enabled: false", "old.md": "---\nname: x\n---"}, False),
    ({"config.yml": "blank_issues_enabled: false"}, False),
], ids=["no config", "blank ones allowed", "forms only", "an older template too", "no forms"])
def test_a_form_is_only_needed_where_github_offers_nothing_else(files, needed):
    repo = replace(REPO, issue_forms=read_forms(files))
    gh = FakeGitHub()
    handle_issue(gh, issue_event("Something else"), CFG, repo)
    assert (CLOSED_ISSUE in gh.sent) is needed and bool(gh.sent) is needed


def test_an_issue_from_a_form_is_held_to_it_even_where_blank_ones_are_allowed():
    repo = replace(REPO, issue_forms=read_forms({"bug.yml": FORM}))
    gh = FakeGitHub()
    handle_issue(gh, issue_event("### Version\n\n_No response_"), CFG, repo)
    assert "**Version** is empty." in comments_on(gh)[0] and labeled_with(gh) == ["needs template"]
    gh = FakeGitHub()
    handle_issue(gh, issue_event(""), settings("issue_forms: false"), REPO)
    assert gh.sent == []


def test_a_form_github_cant_read_is_left_out():
    broken = {"a.yml": "name: [", "b.yml": "just text", "c.yml": "name: No body", "d.yml": FORM}
    assert [form.name for form in read_forms(broken).forms] == ["Bug"]


def test_a_filled_issue_passes():
    gh = FakeGitHub()
    handle_issue(gh, issue_event(rendered(FORMS[0])))
    assert gh.sent == []
    assert "Everything checks out" in issue_comment(context(gh), None, [], closed=False, mention=[], pinged=set())


ON_PR = {"action": "created", "comment": {"user": {"login": "someone", "type": "User"}, "body": "Done"},
         "issue": {"number": 7, "pull_request": {"url": "x"}, "labels": []}}


@pytest.mark.parametrize("name, payload, does", [
    ("schedule", {}, ["sweep", "call_out_conflicts"]),
    ("workflow_dispatch", {}, ["sweep", "call_out_conflicts"]),
    ("push", {}, ["call_out_conflicts"]),
    ("pull_request_target", pr_event(labels=("Stale",)), ["handle_pr", "update_stale"]),
    ("pull_request_target", pr_event(), ["handle_pr"]),
    ("issues", {"issue": {"number": 7}}, ["handle_issue"]),
    ("issue_comment", {**ON_PR, "issue": {**ON_PR["issue"], "labels": [{"name": "stale"}]}}, ["update_stale"]),
    ("issue_comment", ON_PR, []),
    ("issue_comment", {"issue": {"number": 12}}, ["handle_comment"]),
    ("workflow_run", {"workflow_run": {"id": 1}}, ["handle_run"]),
    ("pull_request", pr_event(), []),
])
def test_what_each_event_starts(monkeypatch, name, payload, does):
    done: list[str] = []
    for function in ("sweep", "update_stale", "handle_pr", "handle_issue", "handle_comment", "handle_run",
                     "call_out_conflicts", "update_branches"):
        monkeypatch.setattr(events, function, lambda *_, function=function, **__: done.append(function) or [])
    now = datetime.now(timezone.utc)
    events.handle(context(FakeGitHub()), name, payload, now)
    assert done == does
    done.clear()
    events.handle(context(FakeGitHub()), name, payload, now, job="update")
    assert done == (["update_branches"] if name in ("schedule", "workflow_dispatch", "push") else [])


@pytest.mark.parametrize("error, denied", [
    (urllib.error.HTTPError("x", 403, "Forbidden", {}, None), True),  # type: ignore[arg-type]
    (GraphQLError([{"type": "FORBIDDEN", "message": "Resource not accessible\n::error::by integration"}]), True),
    (GraphQLError([{"type": "RATE_LIMITED", "message": "slow down"}]), False),
    (urllib.error.URLError("no route\n::error::x"), False),
], ids=["comments", "reading", "too much", "network"])
@pytest.mark.parametrize("name", ["push", "schedule"])
def test_a_workflow_that_cant_look_for_conflicts_still_does_the_rest(monkeypatch, capsys, name, error, denied):
    def fail(*_: Any) -> list[str]:
        raise error

    monkeypatch.setattr(events, "call_out_conflicts", fail)
    monkeypatch.setattr(events, "sweep", lambda *_: ["swept"])
    report = events.handle(context(FakeGitHub()), name, {}, datetime.now(timezone.utc))
    assert report == ["swept"] * (name == "schedule") + ["couldn't look for conflicts"]
    [warning] = capsys.readouterr().out.splitlines()
    assert warning.startswith("::warning title=Bellpull::Couldn't look for conflicts: ")
    assert warning.endswith("needs `pull-requests: write`") is denied
