"""Matching pull requests with the issues they close"""

from __future__ import annotations

import pytest

from bellpull.comments import LINKED_MARKER
from bellpull.events import handle_comment, handle_pr
from bellpull.linked import INVITE_LIMIT, clear_closed_issues

from helpers import BOT, FORMS, ORDINARY, FakeGitHub, added, closed_issue, context, pr_event, removed, rendered, settings


def test_needs_template_comes_off_the_issues_a_passing_pr_closes():
    gh = FakeGitHub(closed_issue(135, association="OWNER"),
                    closed_issue(136, login="writer"),
                    closed_issue(137, body=rendered(FORMS[0])), writers=("writer",))
    report = clear_closed_issues(context(gh), 7)
    assert removed(gh) == [f"issues/{n}/labels/needs%20template" for n in (135, 136, 137)]
    assert report == [f"#{n}: needs template cleared, as #7 passes" for n in (135, 136, 137)]


def test_an_issue_that_fails_its_own_form_keeps_needs_template():
    form = FORMS[0]
    required = next(f.label for f in form.fields if f.required and f.kind != "checkboxes")
    gh = FakeGitHub(closed_issue(138, body=rendered(form, skip=required)),
                    closed_issue(139, body="no form at all"))
    assert clear_closed_issues(context(gh), 7) == []
    assert removed(gh) == []


def test_issues_without_the_label_closed_or_elsewhere_are_left_alone():
    gh = FakeGitHub(closed_issue(1, labels=("good first issue",), association="OWNER"),
                    closed_issue(2, state="CLOSED", association="OWNER"),
                    closed_issue(3, repo="o/other", association="OWNER"))
    assert clear_closed_issues(context(gh), 7) == []
    assert gh.calls == []


def test_a_deleted_authors_issue_is_checked_against_its_form():
    issue = closed_issue(140, body="no form at all")
    issue["author"] = None
    gh = FakeGitHub(issue)
    assert clear_closed_issues(context(gh), 7) == []


def handle(gh: FakeGitHub, event: dict) -> list[str]:
    return handle_pr(context(gh), event)


def assigned(gh: FakeGitHub) -> list[tuple[str, dict]]:
    return [(path, body) for method, path, body in gh.sent if method == "POST" and path.endswith("/assignees")]


def linked_comments(gh: FakeGitHub) -> list[tuple[str, str, str]]:
    return [(method, path, body["body"]) for method, path, body in gh.sent
            if LINKED_MARKER in body.get("body", "")]


def test_an_ordinary_pr_gets_its_author_the_free_issues_it_closes():
    gh = FakeGitHub(closed_issue(12, labels=()), closed_issue(13, labels=(), repo="o/other"),
                    files=(ORDINARY,), assignable=("someone",))
    assert "#12: assigned to someone" in handle(gh, pr_event())
    assert assigned(gh) == [("issues/12/assignees", {"assignees": ["someone"]})]
    assert linked_comments(gh) == []


@pytest.mark.parametrize("event", [
    pr_event("owner", association="OWNER"), pr_event("writer", association="COLLABORATOR")])
def test_a_maintainers_pr_skips_the_checks_but_not_the_matching(event):
    login = event["pull_request"]["user"]["login"]
    gh = FakeGitHub(closed_issue(12, labels=()), closed_issue(13, labels=(), state="CLOSED"),
                    writers=("writer",), assignable=(login,))
    handle(gh, event)
    assert assigned(gh) == [("issues/12/assignees", {"assignees": [login]})]
    assert [path for _, path, _ in linked_comments(gh)] == ["issues/7/comments"]
    assert not any(path.startswith("pulls/") for _, path in gh.calls)


def test_a_pr_the_checks_close_takes_no_issue():
    gh = FakeGitHub(closed_issue(12, labels=()), closed_issue(13, labels=(), state="CLOSED"),
                    files=(added(".github/workflows/x.yml", "on: push"),), assignable=("someone",))
    handle(gh, pr_event())
    assert ("PATCH", "pulls/7", {"state": "closed"}) in gh.sent
    assert assigned(gh) == [] and linked_comments(gh) == []


def test_a_pr_waiting_for_a_security_review_takes_no_issue_until_its_cleared():
    flagged = added("pyproject.toml", "x = 1")
    gh = FakeGitHub(closed_issue(12, labels=()), files=(flagged,), assignable=("someone",))
    assert "#12: not assigned, as a maintainer should look at the PR first" in handle(gh, pr_event())
    assert assigned(gh) == []
    gh = FakeGitHub(closed_issue(12, labels=()), files=(flagged,), assignable=("someone",))
    handle(gh, pr_event(labels=("maintainer cleared",)))
    assert len(assigned(gh)) == 1


def test_a_closed_issue_is_pointed_out_with_how_it_was_closed():
    gh = FakeGitHub(closed_issue(12, state="CLOSED", reason="COMPLETED", assignees=("other",)),
                    closed_issue(13, state="CLOSED", reason="NOT_PLANNED"),
                    files=(ORDINARY,), assignable=("someone",))
    handle(gh, pr_event())
    [(method, path, body)] = linked_comments(gh)
    assert (method, path) == ("POST", "issues/7/comments")
    assert "#12 was already closed as completed" in body and "already been handled" in body
    assert "#13 was already closed as not planned" in body and "other" not in body
    assert assigned(gh) == []


def test_an_issue_someone_else_has_is_pointed_out_without_pinging_them():
    gh = FakeGitHub(closed_issue(12, assignees=("alice", "bob")), closed_issue(13, assignees=("bob", "someone")),
                    files=(ORDINARY,), assignable=("someone",))
    handle(gh, pr_event())
    [(_, _, body)] = linked_comments(gh)
    assert "#12 is already assigned to `alice`, `bob`" in body
    assert "#13" not in body and "@alice" not in body and "@bob" not in body
    assert "\n\n@someone, #12 is already" in body
    assert assigned(gh) == []


def test_an_author_someone_unassigned_stays_unassigned():
    gh = FakeGitHub(closed_issue(12, unassigned=("someone",)), files=(ORDINARY,), assignable=("someone",))
    assert "#12: not assigned, as someone was unassigned from it before" in handle(gh, pr_event())
    assert assigned(gh) == [] and invites(gh) == []


def invites(gh: FakeGitHub) -> list[str]:
    return [path for method, path, body in gh.sent if "assignment-invite" in body.get("body", "")]


def test_an_author_github_wont_assign_yet_is_asked_once_to_comment_on_the_issue():
    gh = FakeGitHub(closed_issue(12), files=(ORDINARY,))
    assert "#12: not assigned, as GitHub needs someone to comment on it first" in handle(gh, pr_event())
    assert assigned(gh) == [] and linked_comments(gh) == []
    [(_, path, body)] = [sent for sent in gh.sent if "assignment-invite" in sent[2].get("body", "")]
    assert path == "issues/12/comments" and "@someone, thanks for opening #7" in body["body"]

    asked = {"id": 5, "user": {"login": BOT}, "body": body["body"]}
    gh = FakeGitHub(closed_issue(12), files=(ORDINARY,), issue_comments=(asked,))
    handle(gh, pr_event())
    assert invites(gh) == []
    gh = FakeGitHub(closed_issue(12), files=(ORDINARY,), issue_comments=(asked,))
    handle(gh, pr_event("some"))
    assert invites(gh) == ["issues/12/comments"]


def test_a_pr_cant_make_the_bot_comment_on_many_issues():
    gh = FakeGitHub(*(closed_issue(n) for n in range(20, 40)), files=(ORDINARY,))
    handle(gh, pr_event())
    assert len(invites(gh)) == INVITE_LIMIT


def test_a_pr_waiting_for_a_security_review_isnt_asked_to_comment():
    gh = FakeGitHub(closed_issue(12), files=(added("pyproject.toml", "x = 1"),))
    handle(gh, pr_event())
    assert invites(gh) == []


def closing_commit(number: int, repo: str = "o/r") -> str:
    return (f'Names are rendered without markup.\n\n<span class="issue-keyword tooltipped tooltipped-se" '
            f'aria-label="This commit closes issue #{number}.">Fixes</span> <a class="issue-link js-issue-link" '
            f'data-error-text="Failed to load title" data-id="5515453456" data-permission-text="Title is private" '
            f'data-url="https://github.com/{repo}/issues/{number}" data-hovercard-type="issue" '
            f'data-hovercard-url="/{repo}/issues/{number}/hovercard" '
            f'href="https://github.com/{repo}/issues/{number}">#{number}</a>')


def test_issues_closed_by_a_commit_message_count_too():
    gh = FakeGitHub(closed_issue(12), files=(ORDINARY,), assignable=("someone",),
                    commits=(closing_commit(12), closing_commit(13), closing_commit(14), closing_commit(15, "o/other"),
                             closing_commit(16)),
                    others=(closed_issue(13), closed_issue(14, state="CLOSED"), closed_issue(15)))
    handle(gh, pr_event())
    assert [path for path, _ in assigned(gh)] == ["issues/12/assignees", "issues/13/assignees"]
    [(_, _, body)] = linked_comments(gh)
    assert "#14 was already closed" in body


def test_a_commit_that_only_mentions_an_issue_or_isnt_headed_for_the_default_branch_closes_nothing():
    mention = closing_commit(13).split("</span> ")[1]
    escaped = closing_commit(13).replace("<", "&lt;").replace('"', "&quot;")
    gh = FakeGitHub(files=(ORDINARY,), assignable=("someone",), commits=(mention, escaped), others=(closed_issue(13),))
    handle(gh, pr_event())
    assert assigned(gh) == []
    gh = FakeGitHub(files=(ORDINARY,), assignable=("someone",), commits=(closing_commit(13),),
                    others=(closed_issue(13),), base="feature")
    handle(gh, pr_event())
    assert assigned(gh) == []


def comment_event(login: str = "someone", **issue) -> dict:
    return {"action": "created", "comment": {"user": {"login": login, "type": "User"}},
            "issue": {"number": 12, "state": "open", "assignees": [], **issue}}


def on_comment(gh: FakeGitHub, event: dict) -> list[str]:
    return handle_comment(context(gh), event)


OPEN_PR = pr_event()["pull_request"]


def test_commenting_on_the_issue_assigns_the_author_of_the_pr_that_closes_it():
    gh = FakeGitHub(closed_issue(12), files=(ORDINARY,), assignable=("someone",), pulls=(OPEN_PR,))
    assert "#12: assigned to someone" in on_comment(gh, comment_event())
    assert assigned(gh) == [("issues/12/assignees", {"assignees": ["someone"]})]


@pytest.mark.parametrize("event, files", [
    (comment_event("passerby"), ORDINARY),
    (comment_event(number=99), ORDINARY),
    (comment_event(state="closed"), ORDINARY),
    (comment_event(assignees=[{"login": "alice"}]), ORDINARY),
    (comment_event(pull_request={"url": "x"}), ORDINARY),
    (comment_event(), added(".github/workflows/x.yml", "on: push")),
    (comment_event(), added("pyproject.toml", "x = 1")),
], ids=["no PR", "PR for another issue", "closed", "taken", "on a PR", "would be closed", "needs a review"])
def test_a_comment_that_assigns_nobody(event, files):
    ghost = {**OPEN_PR, "number": 8, "user": None}
    gh = FakeGitHub(closed_issue(12), files=(files,), assignable=("someone", "passerby"), pulls=(ghost, OPEN_PR))
    on_comment(gh, event)
    assert gh.sent == []


def test_a_merge_since_the_event_or_a_bots_pr_is_left_alone():
    gh = FakeGitHub(closed_issue(12, state="CLOSED"), files=(ORDINARY,), state="MERGED")
    handle(gh, pr_event())
    assert linked_comments(gh) == []

    gh = FakeGitHub(closed_issue(12, labels=()), closed_issue(13, state="CLOSED"), assignable=("dependabot[bot]",))
    handle(gh, pr_event("dependabot[bot]", kind="Bot"))
    assert gh.sent == []


def test_the_linked_issues_comment_is_edited_rather_than_repeated():
    def ours(body: str) -> dict:
        return {"id": 99, "user": {"login": BOT}, "body": body}

    gh = FakeGitHub(closed_issue(12, state="CLOSED", reason="COMPLETED"), files=(ORDINARY,))
    handle(gh, pr_event())
    [(_, _, note)] = linked_comments(gh)
    gh = FakeGitHub(closed_issue(12, state="CLOSED", reason="COMPLETED"), files=(ORDINARY,), comments=(ours(note),))
    handle(gh, pr_event())
    assert linked_comments(gh) == []

    gh = FakeGitHub(closed_issue(12, state="CLOSED"), closed_issue(13, state="CLOSED"), files=(ORDINARY,),
                    comments=(ours(note),))
    handle(gh, pr_event())
    assert [method for method, _, _ in linked_comments(gh)] == ["POST"] and removed(gh) == ["issues/comments/99"]

    gh = FakeGitHub(files=(ORDINARY,), comments=(ours(note),))
    handle(gh, pr_event())
    [(method, path, body)] = linked_comments(gh)
    assert (method, path) == ("PATCH", "issues/comments/99")
    assert "no longer anything to point out" in body and "#12" not in body


def test_each_part_can_be_turned_off():
    def after(text: str) -> FakeGitHub:
        gh = FakeGitHub(closed_issue(12, association="OWNER"), closed_issue(13, state="CLOSED"),
                        closed_issue(14, association="OWNER"), files=(ORDINARY,), assignable=("someone",))
        handle_pr(context(gh, settings(text)), pr_event())
        return gh

    everything = after("")
    assert len(assigned(everything)) == 2 and len(linked_comments(everything)) == 1
    assert removed(everything) == []
    assert len(removed(after("linked_issues: { labels_copied: true }"))) == 2
    assert linked_comments(after("linked_issues: { comment: false }")) == []
    neither = after("linked_issues: { assign: false }")
    assert assigned(neither) == invites(neither) == [] and len(linked_comments(neither)) == 1
    assert after("linked_issues: false").sent == []


def test_a_comment_assigns_nobody_when_assigning_is_off():
    gh = FakeGitHub(closed_issue(12), files=(ORDINARY,), assignable=("someone",), pulls=(OPEN_PR,))
    handle_comment(context(gh, settings("linked_issues: { assign: false }")), comment_event())
    assert gh.calls == []


def test_links_on_a_github_of_ones_own():
    commit = closing_commit(13).replace("https://github.com", "https://git.example.com")
    gh = FakeGitHub(files=(ORDINARY,), assignable=("someone",), commits=(commit,), others=(closed_issue(13),))
    gh.server = "https://git.example.com"
    handle(gh, pr_event())
    assert [path for path, _ in assigned(gh)] == ["issues/13/assignees"]
