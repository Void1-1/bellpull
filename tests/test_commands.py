"""/bellpull commands: what counts as one, who can use which, and what they do"""

from __future__ import annotations

import urllib.error
from datetime import datetime, timezone
from typing import Any

import pytest

from bellpull import events
from bellpull.commands import only_commands, written
from bellpull.comments import MARKER, REFUSED, held_comment, refused_comment
from bellpull.config import Config
from bellpull.stale import ACTIVITY
from bellpull.updates import SETUP

from helpers import (BOT, CFG, FILLED, ORDINARY, RESTARTING, UPDATING, FakeGitHub, added, comments_on, context, labeled_with,
                     pr_event, removed, settings)

WORKFLOW = added(".github/workflows/x.yml", "on: push")
REOPENED = ("PATCH", "pulls/7", {"state": "open"})
CLOSED = ("PATCH", "pulls/7", {"state": "closed"})
NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize("text, names", [
    ("/bellpull check", ["check"]),
    ("  /Bellpull   CHECK  \r\nthanks", ["check"]),
    ("Fixed!\n\n/bellpull check\n/bellpull hold\n/bellpull check", ["check", "hold"]),
    ("/bellpull", ["help"]),
    ("/bellpull check please", ["check please"]),
    ("Try `/bellpull check`", []),
    ("I wrote /bellpull check", []),
    ("> /bellpull clear", []),
    ("- /bellpull clear", []),
    ("    /bellpull clear", []),
    ("```\n/bellpull clear\n```", []),
    ("~~~sh\n/bellpull clear\n```\n/bellpull clear\n~~~\n/bellpull check", ["check"]),
    ("````\n```\n/bellpull clear\n````\n/bellpull check", ["check"]),
    ("```\n/bellpull clear", []),
    ("```x``` is code\n/bellpull check", ["check"]),
    ("<!-- write\n/bellpull clear\n-->\n/bellpull check", ["check"]),
    ("<!--\n/bellpull clear", []),
    ("/bellpull-old check", []),
    ("/bellpullcheck", []),
    ("", []), (None, []),
])
def test_what_counts_as_a_command(text, names):
    assert written(text) == names


class CommandGitHub(FakeGitHub):
    """Has PR 7 and its CI runs. `writer` and `owner` can write to the repository"""

    def __init__(self, pr: dict | None = None, *, closed_by: str = BOT, runs: tuple[dict, ...] = (),
                 fails: dict[str, int] | None = None, workflow: str | None = UPDATING, **kwargs: Any) -> None:
        super().__init__(writers=("writer", "owner"), files=kwargs.pop("files", (ORDINARY,)), **kwargs)
        self.pr, self.closed_by, self.runs, self.fails = pr or pr_event()["pull_request"], closed_by, runs, fails or {}
        self.workflow = workflow

    def graphql(self, query: str, **variables: Any) -> dict:
        if query != SETUP:
            return super().graphql(query, **variables)
        entries = [{"name": "tests.yml", "object": {"text": "on: push"}}, {"name": "logo.png", "object": {"text": None}}]
        if self.workflow:
            entries.append({"name": "bot.yml", "object": {"text": self.workflow}})
        return {"repository": {"action": None, "workflows": {"entries": entries}}}

    def request(self, method: str, path: str, body=None) -> Any:
        answer = super().request(method, path, body)
        if path in self.fails and method != "GET":
            raise urllib.error.HTTPError(path, self.fails[path], "no", {}, None)  # type: ignore[arg-type]
        if method == "GET" and path == "pulls/7":
            return self.pr
        if method == "GET" and path == "issues/7":
            return {"closed_by": {"login": self.closed_by}}
        if path.startswith("actions/runs?"):
            assert "head_sha=abc1234def" in path
            return {"workflow_runs": list(self.runs)}
        return answer


def comment(text: str, login: str = "writer", *, kind: str = "User", action: str = "created", labels=()) -> dict:
    user = {"login": login, "type": kind}
    return {"action": action, "sender": user, "comment": {"id": 1, "user": user, "body": text, "author_association": "NONE"},
            "issue": {"number": 7, "state": "open", "pull_request": {"url": "x"}, "labels": [{"name": n} for n in labels]}}


def say(gh: FakeGitHub, event: dict, cfg: Config = CFG) -> list[str]:
    return events.handle(context(gh, cfg), "issue_comment", event, NOW)


def describe(gh: FakeGitHub, event: dict, cfg: Config = CFG) -> list[str]:
    return events.handle(context(gh, cfg), "pull_request_target", event, NOW)


ALL = ("check", "clear", "restart", "hold", "unhold", "automate-updates", "stop-updates")
# What an author can use without write access
AUTHORS = ["check", "stop-updates"]


def allowed(gh: FakeGitHub) -> bool:
    """If it did something, rather than refuse"""
    return not any("Only people who can write" in text or "only people who can write" in text or "no command" in text
                   for text in comments_on(gh))


@pytest.mark.parametrize("name", ALL)
def test_who_can_use_what(name):
    for login, may in (("writer", True), ("someone", name in AUTHORS)):
        gh = CommandGitHub()
        say(gh, comment(f"/bellpull {name}", login))
        assert allowed(gh) is may, login
        assert len(comments_on(gh)) == 1 and f"@{login}, " in comments_on(gh)[0]
        if not may:
            assert labeled_with(gh) == [] and len(gh.sent) == 1


@pytest.mark.parametrize("name", [*ALL, "help", "nonsense"])
@pytest.mark.parametrize("event", [
    {"login": "passerby"}, {"login": "dependabot[bot]", "kind": "Bot"}, {"login": BOT, "kind": "Bot"},
    {"login": "writer", "action": "edited"},
], ids=["a passerby", "a trusted bot", "itself", "an edit"])
def test_who_gets_no_answer(name, event):
    gh = CommandGitHub()
    say(gh, comment(f"/bellpull {name}", **event))
    assert gh.sent == [] and removed(gh) == []


def test_who_can_use_what_is_a_setting():
    cfg = settings("commands: { hold: author, check: maintainers, clear: off }")
    for name, login, may in (("hold", "someone", True), ("check", "someone", False), ("clear", "writer", False)):
        gh = CommandGitHub()
        say(gh, comment(f"/bellpull {name}", login), cfg)
        assert allowed(gh) is may, name
    gh = CommandGitHub()
    say(gh, comment("/bellpull check"), settings("commands: false"))
    assert gh.calls == []


def test_help_lists_only_what_someone_can_use():
    texts = {}
    for login in ("writer", "someone"):
        gh = CommandGitHub()
        say(gh, comment("/bellpull help", login))
        [texts[login]] = comments_on(gh)
    assert all(f"`/bellpull {name}`" in texts["writer"] for name in ALL)
    assert [name for name in ALL if f"`/bellpull {name}`" in texts["someone"]] == AUTHORS


def test_an_author_can_always_stop_updates_but_not_when_theyre_off():
    for value, may in (("author", True), ("maintainers", True), ("off", False)):
        gh = CommandGitHub(pr_event(labels=("Auto Update",))["pull_request"])
        say(gh, comment("/bellpull stop-updates", "someone"), settings(f"commands: {{ updates: {value} }}"))
        assert allowed(gh) is may and removed(gh) == (["issues/7/labels/Auto%20Update"] if may else [])
    gh = CommandGitHub()
    say(gh, comment("/bellpull stop-updates", "someone"))
    assert removed(gh) == [] and "this wasn't being updated" in comments_on(gh)[0]


def from_fork(edits: bool = True, **pr: Any) -> dict:
    return pr_event(head={"sha": "abc1234def", "repo": {"full_name": "someone/r"}}, maintainer_can_modify=edits,
                    **pr)["pull_request"]


INSIDE = {"head": {"sha": "abc1234def", "repo": {"full_name": "O/r"}}, "maintainer_can_modify": False}
DISPATCH = ("POST", "actions/workflows/bot.yml/dispatches", {"ref": "main"})


@pytest.mark.parametrize("pr", [from_fork(), pr_event(**INSIDE)["pull_request"]], ids=["fork", "own branch"])
def test_automating_updates_labels_a_pr_and_starts_the_first(pr):
    gh = CommandGitHub(pr)
    say(gh, comment("/bellpull automate-updates"))
    assert labeled_with(gh) == ["auto update"] and DISPATCH in gh.sent
    [body] = comments_on(gh)
    assert body.startswith("@writer, added `auto update`. From now on the latest `main` is merged into this, unless")
    assert "until `/bellpull stop-updates`.\n" in body


def lacking(*what: str) -> str:
    text = UPDATING
    for line in what:
        assert f"      {line}\n" in text
        before, _, after = text.partition("  update:\n")
        text = f"{before}  update:\n{after.replace(f'      {line}\n', '', 1)}"
    return text


@pytest.mark.parametrize("pr, workflow, says", [
    (from_fork(), None, "has no job for updates yet, so nothing was turned on"),
    (from_fork(), RESTARTING, "has no job for updates yet, so nothing was turned on"),
    (from_fork(), lacking("contents: write"), "in `bot.yml` needs `contents: write`, so nothing"),
    (from_fork(), lacking("contents: write", "pull-requests: write"), "`contents: write` and `pull-requests: write`"),
    (from_fork(edits=False), UPDATING, "comes from a fork that doesn't allow edits by maintainers"),
    (from_fork(state="closed"), UPDATING, "this is closed"),
    (pr_event(head={"sha": "abc1234def", "repo": None})["pull_request"], UPDATING, "nothing was turned on"),
], ids=["no workflow", "job commented out", "no contents", "neither", "no edits allowed", "closed", "fork deleted"])
def test_automating_updates_says_whats_missing_and_changes_nothing(pr, workflow, says):
    gh = CommandGitHub(pr, workflow=workflow)
    say(gh, comment("/bellpull automate-updates"))
    [body] = comments_on(gh)
    assert says in body and len(gh.sent) == 1 and removed(gh) == []


@pytest.mark.parametrize("pr, workflow, fails, says, starts", [
    (from_fork(labels=("on hold",)), UPDATING, {}, "waits while this is `on hold`", False),
    (from_fork(), lacking("actions: write"), {}, "A maintainer has to start CI after each update", True),
    (from_fork(), UPDATING.replace("  workflow_dispatch:\n", ""), {}, "It starts with the next run", False),
    (from_fork(), UPDATING, {DISPATCH[1]: 403}, "It starts with the next run", True),
], ids=["on hold", "can't start CI", "can't be started", "may not be started"])
def test_automating_updates_says_what_to_expect(pr, workflow, fails, says, starts):
    gh = CommandGitHub(pr, workflow=workflow, fails=fails)
    say(gh, comment("/bellpull automate-updates"))
    assert says in comments_on(gh)[0] and labeled_with(gh) == ["auto update"] and (DISPATCH in gh.sent) is starts


def test_automating_updates_again_tries_what_github_refused_before():
    refused = {"id": 5, "user": {"login": "my-app[bot]", "type": "Bot"},
               "body": refused_comment("someone", "main", {"why": REFUSED, "head": "abc1234def", "edits": True})}
    held = {"id": 6, "user": {"login": BOT, "type": "Bot"}, "body": held_comment([])}
    quoted = {"id": 8, "user": {"login": "someone", "type": "User"}, "body": refused["body"]}
    gh = CommandGitHub(from_fork(labels=("auto update",)), comments=(refused, held, quoted))
    say(gh, comment("/bellpull automate-updates"))
    assert removed(gh) == ["issues/comments/5"] and labeled_with(gh) == [] and DISPATCH in gh.sent


def test_an_unknown_command_cant_add_to_the_answer():
    gh = CommandGitHub()
    say(gh, comment("/bellpull `x` @everyone [a](https://evil.example)", "someone"))
    [body] = comments_on(gh)
    assert "there's no command `x @everyone [a](https://evil.example)` here" in body


def test_check_answers_even_when_nothing_is_wrong():
    gh = CommandGitHub()
    say(gh, comment("/bellpull check", "someone"))
    [body] = comments_on(gh)
    assert body.startswith("@someone, checked `abc1234`, and there's nothing to point out.")


def test_check_finds_what_it_would_on_a_push_and_doesnt_repeat_itself():
    gh = CommandGitHub(pr_event(body="")["pull_request"])
    say(gh, comment("/bellpull check"))
    [body] = comments_on(gh)
    assert MARKER in body and "@someone" in body and labeled_with(gh) == ["needs template"]

    before = {"id": 5, "user": {"login": BOT}, "body": body, "html_url": "https://x/5"}
    gh = CommandGitHub(pr_event(body="", labels=("needs template",))["pull_request"], comments=(before,))
    say(gh, comment("/bellpull check"))
    [answer] = comments_on(gh)
    assert "[the same as before](https://x/5) still needs a look" in answer and MARKER not in answer


def test_check_on_a_maintainers_pr_only_reports():
    pr = pr_event("writer", body="")["pull_request"]
    gh = CommandGitHub(pr, files=(WORKFLOW,))
    say(gh, comment("/bellpull check"))
    [body] = comments_on(gh)
    assert "The description is empty." in body and "changes a workflow" in body or ".github/workflows/x.yml" in body
    assert "a maintainer would take a closer look" in body and "cc @" not in body
    assert labeled_with(gh) == [] and CLOSED not in gh.sent


def test_check_can_close_a_pr_from_outside_as_a_push_can():
    gh = CommandGitHub(files=(WORKFLOW,))
    say(gh, comment("/bellpull check", "someone"))
    assert CLOSED in gh.sent and len(comments_on(gh)) == 1


def test_check_on_a_closed_pr():
    gh = CommandGitHub(pr_event(state="closed")["pull_request"], files=(WORKFLOW,))
    say(gh, comment("/bellpull check", "someone"))
    assert "this is closed, so there's nothing to check" in comments_on(gh)[0] and len(gh.sent) == 1


def test_clear_overrules_the_checks_and_reopens_what_they_closed():
    gh = CommandGitHub(pr_event(state="closed")["pull_request"], files=(WORKFLOW,))
    say(gh, comment("/bellpull clear"))
    assert REOPENED in gh.sent and CLOSED not in gh.sent
    assert "maintainer cleared" in labeled_with(gh)
    checks, answer = comments_on(gh)
    assert "a maintainer cleared this" in checks and "@writer, added `maintainer cleared` and reopened this." in answer


@pytest.mark.parametrize("pr, more, says", [
    ({"state": "closed"}, {"closed_by": "someone"}, "wasn't closed by Bellpull"),
    ({"state": "closed", "merged": True}, {}, "merged already"),
    ({"state": "closed"}, {"fails": {"pulls/7": 422}}, "GitHub can't reopen this"),
    ({"state": "open"}, {}, "only noted"),
], ids=["closed by its author", "merged", "branch deleted", "open"])
def test_clear_when_theres_nothing_it_can_reopen(pr, more, says):
    gh = CommandGitHub(pr_event(**pr)["pull_request"], **more)
    say(gh, comment("/bellpull clear"))
    assert says in comments_on(gh)[-1] and (REOPENED in gh.sent) is ("fails" in more)


def test_hold_and_unhold():
    gh = CommandGitHub()
    say(gh, comment("/bellpull hold"))
    assert labeled_with(gh) == ["on hold"]
    gh = CommandGitHub(pr_event(labels=("On Hold",))["pull_request"])
    say(gh, comment("/bellpull unhold"))
    assert removed(gh) == ["issues/7/labels/On%20Hold"] and "took off `on hold`" in comments_on(gh)[0]
    gh = CommandGitHub()
    say(gh, comment("/bellpull unhold"))
    assert removed(gh) == [] and "this wasn't `on hold`" in comments_on(gh)[0]


def test_several_commands_get_one_answer():
    gh = CommandGitHub()
    say(gh, comment("/bellpull hold\n/bellpull check\n/bellpull nope"))
    [body] = comments_on(gh)
    assert body.count("@writer") == 1 and "on hold" in body and "There's no command `nope`" in body and "Checked" in body


def ci(number: int, conclusion: str | None, *, workflow: int = 1, event: str = "pull_request", run: int = 1) -> dict:
    return {"id": number, "name": f"ci{workflow}", "html_url": f"https://x/{number}", "workflow_id": workflow, "event": event,
            "run_number": run, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion}


def restarts(gh: FakeGitHub) -> list[str]:
    return [path for method, path in gh.calls if method == "POST" and path.startswith("actions/")]


def test_restart_covers_the_latest_run_of_each_workflow_that_didnt_pass():
    runs = (ci(1, "failure"), ci(2, "success", run=2), ci(3, "failure", workflow=2), ci(4, "cancelled", workflow=3),
            ci(5, "action_required", workflow=4), ci(6, None, workflow=5), ci(7, "timed_out", workflow=6, event="push"),
            ci(8, "failure", workflow=7, event="pull_request_target"))
    gh = CommandGitHub(runs=runs)
    say(gh, comment("/bellpull restart"))
    assert restarts(gh) == [f"actions/runs/{n}/rerun-failed-jobs" for n in (3, 4, 7)]
    assert "restarted what didn't pass in [`ci2`](https://x/3), [`ci3`](https://x/4), [`ci6`](https://x/7)." in comments_on(gh)[0]


@pytest.mark.parametrize("runs, fails, says", [
    ((ci(1, "success"),), {}, "there's nothing to restart for `abc1234`."),
    ((ci(1, None),), {}, "as CI is still running"),
    ((), {}, "there's nothing to restart"),
    ((ci(1, "failure"),), {"actions/runs/1/rerun-failed-jobs": 403}, "needs `actions: write`"),
])
def test_restart_when_it_cant(runs, fails, says):
    gh = CommandGitHub(runs=runs, fails=fails)
    say(gh, comment("/bellpull restart"))
    assert says in comments_on(gh)[0]


def test_a_description_speaks_for_its_author():
    gh = CommandGitHub()
    describe(gh, pr_event(body=FILLED + "\n/bellpull check"))
    assert "nothing to point out" in comments_on(gh)[0]
    gh = CommandGitHub(files=(WORKFLOW,))
    describe(gh, pr_event(body=FILLED + "\n/bellpull clear\n/bellpull hold"))
    assert "maintainer cleared" not in labeled_with(gh) and "on hold" not in labeled_with(gh) and CLOSED in gh.sent
    gh = CommandGitHub(files=(WORKFLOW,))
    describe(gh, pr_event("writer", body="/bellpull check\n/bellpull hold"))
    assert labeled_with(gh) == ["on hold"] and "The description is empty." in comments_on(gh)[0]


CLEAR = FILLED + "\n/bellpull clear\n"


@pytest.mark.parametrize("event", [
    pr_event(body=CLEAR, action="edited", sender="writer", changes={"body": {"from": CLEAR + "x"}}),
    pr_event(body=CLEAR, action="edited", sender="writer", changes={"body": {"from": FILLED}}),
    pr_event(body=CLEAR, action="edited", sender="writer", changes={"title": {"from": "x"}}),
    pr_event(body=CLEAR, action="reopened", sender="someone"),
    pr_event(body=CLEAR, action="synchronize"),
    pr_event("dependabot[bot]", kind="Bot", body="Release notes\n\n/bellpull clear"),
], ids=["fixes a typo", "adds it for them", "renames it", "reopened", "pushed to", "quoted by a trusted bot"])
def test_a_description_never_lends_someone_elses_rights(event):
    event = {**event, "changes": event["pull_request"].pop("changes", None)}
    gh = CommandGitHub(files=(WORKFLOW,))
    describe(gh, event)
    assert "maintainer cleared" not in labeled_with(gh)
    assert not any("/bellpull" in text or "maintainer cleared" in text for text in comments_on(gh))


def test_an_edited_description_only_runs_what_was_added():
    def edited(before: str | None, now: str) -> FakeGitHub:
        event = {**pr_event("writer", body=now, action="edited"), "changes": {"body": {"from": before}}}
        describe(gh := CommandGitHub(), event)
        return gh

    assert labeled_with(edited("text", "text\n/bellpull hold")) == ["on hold"]
    assert labeled_with(edited(None, "/bellpull hold")) == ["on hold"]
    assert edited("a\n/bellpull hold", "b\n/bellpull hold").sent == []


def test_restart_in_a_description_is_explained():
    gh = CommandGitHub(runs=(ci(1, "failure"),))
    describe(gh, pr_event("writer", body="/bellpull restart"))
    assert restarts(gh) == [] and "only works in a comment" in comments_on(gh)[0]


def test_a_command_isnt_part_of_the_description():
    for body in ("/bellpull help", FILLED.replace("Rust users had to add crates one at a time.", "/bellpull help\r")):
        gh = CommandGitHub()
        describe(gh, pr_event(body=body))
        assert labeled_with(gh) == ["needs template"]


def test_a_comment_can_be_a_command_and_take_stale_off(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(events, "update_stale", lambda *_, **__: seen.append("stale") or [])
    say(CommandGitHub(), comment("/bellpull hold", labels=("stale",)))
    say(CommandGitHub(), comment("/bellpull hold"))
    assert seen == ["stale"]


def test_a_comment_with_only_commands_asks_the_author_for_nothing():
    assert only_commands("/bellpull check\n\n/bellpull hold\r\n") and "body" in ACTIVITY
    assert not only_commands("/bellpull check\nPlease rebase") and not only_commands("") and not only_commands(None)
