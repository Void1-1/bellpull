"""The commands, and what's read from the repository before any of them does something"""

from __future__ import annotations

import json
from typing import Any

import pytest

from bellpull import __main__ as cli
from bellpull import repository
from bellpull.config import ConfigError
from bellpull.github import DryRun, GitHub

from helpers import FIXTURES, TEMPLATE, added, not_found, pr_event


def answer(config: str | None = "version: 1", owner: str = "User", **changes: Any) -> dict:
    def entries(*names: str) -> dict:
        return {"entries": [{"name": name.rstrip("/"), "type": "tree" if name.endswith("/") else "blob"} for name in names]}

    forms = [{"name": path.name, "object": {"text": path.read_text(encoding="utf-8")}}
             for path in (FIXTURES / "ISSUE_TEMPLATE").iterdir()]
    return {"defaultBranchRef": {"name": "trunk"}, "owner": {"__typename": owner, "login": "o"},
            "pullRequestTemplates": [{"body": TEMPLATE}], "config": {"text": config} if config is not None else None,
            "forms": {"entries": forms}, "root": entries("README.md", "docs/"),
            "github": entries("PULL_REQUEST_TEMPLATE.md", "ISSUE_TEMPLATE/"), "docs": None, **changes}


class Api:
    """Answers requests by path. Anything else that changes something fails the test"""

    def __init__(self, monkeypatch, repo: dict | None, answers: dict[str, Any] | None = None) -> None:
        self.answers, self.changed, self.config_at = answers or {}, [], ""

        def send(gh: GitHub, method: str, url: str, body: Any) -> Any:
            if url.endswith("/graphql"):
                if "closingIssuesReferences" in body["query"]:
                    pr = {"state": "OPEN", "baseRefName": "trunk", "closingIssuesReferences": {"nodes": []},
                          "commits": {"nodes": []}}
                    return {"data": {"repository": {"defaultBranchRef": {"name": "trunk"}, "pullRequest": pr}}}
                self.config_at = body["variables"]["config"]
                viewer = {"viewer": {"login": "my-app[bot]"}} if body["variables"]["viewer"] else {}
                return {"data": {"repository": repo, **viewer}}
            path = url.split("/repos/o/r/")[-1].split("?")[0].removeprefix("https://api.github.com")
            if method != "GET":
                self.changed.append((method, path))
                return None
            if path not in self.answers:
                raise not_found(path)
            return self.answers[path]

        monkeypatch.setattr(GitHub, "_send", send)


PR = {"pulls/7/files": [added(".github/workflows/x.yml", "on: push")], "/users/someone": {"created_at": "2020-01-01T00:00:00Z"},
      "issues/7/comments": [], "rules/branches/main": []}


def test_the_repository_is_read_from_its_default_branch(monkeypatch):
    api = Api(monkeypatch, answer())
    repo, text = repository.load(GitHub("t", "o/r"), "ci/bot.yml")
    assert api.config_at == "HEAD:ci/bot.yml" and text == "version: 1"
    assert (repo.default_branch, repo.owner, repo.owner_is_person) == ("trunk", "o", True)
    assert repo.template_path == ".github/PULL_REQUEST_TEMPLATE.md" and repo.templates == (TEMPLATE,)
    assert len(repo.issue_forms.forms) == 6 and not repo.issue_forms.optional


def test_the_login_of_an_apps_token_is_found_out(monkeypatch, tmp_path):
    Api(monkeypatch, answer())
    known, unknown = GitHub("t", "o/r"), GitHub("t", "o/r", bot="")
    for gh in (known, unknown):
        repository.load(gh, "x")
    assert (known.bot, unknown.bot) == ("github-actions[bot]", "my-app[bot]")
    theirs = {"id": 5, "user": {"login": "my-app[bot]"}, "body": "<!-- bellpull -->"}
    api = Api(monkeypatch, answer(), {**PR, "issues/7/comments": [theirs]})
    cli.run(environment(tmp_path, pr_event(), BELLPULL_BOT=""))
    assert ("DELETE", "issues/comments/5") in api.changed


def test_a_repository_with_none_of_it(monkeypatch):
    Api(monkeypatch, answer(None, "Organization", pullRequestTemplates=[], forms=None, root=None, github=None,
                            defaultBranchRef=None))
    ctx, notes = cli.read_settings(GitHub("t", "o/r"), ".github/bellpull.yml")
    assert ctx.repo.template_path is None and ctx.repo.issue_forms.forms == () and ctx.mention == []
    assert "the defaults are used" in notes[0] and "no one is mentioned" in notes[1]
    with pytest.raises(ConfigError, match="no such file"):
        cli.read_settings(GitHub("t", "o/r"), "elsewhere.yml")
    Api(monkeypatch, None)
    with pytest.raises(RuntimeError, match="o/r doesn't exist"):
        repository.load(GitHub("t", "o/r"), "x")


@pytest.mark.parametrize("paths, found", [
    (["pull_request_template.md"], "pull_request_template.md"),
    (["docs/Pull_Request_Template.md", "README.md"], "docs/Pull_Request_Template.md"),
    (["PULL_REQUEST_TEMPLATE.md", ".github/pull_request_template.md"], ".github/pull_request_template.md"),
    (["README.md"], None),
])
def test_where_the_template_is(paths, found):
    assert repository.find_template(paths) == found


def environment(tmp_path, event: dict, **more: str) -> dict[str, str]:
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event), encoding="utf-8")
    return {"GITHUB_EVENT_PATH": str(path), "GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r",
            "GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"), **more}


def test_a_run(monkeypatch, tmp_path, capsys):
    api = Api(monkeypatch, answer("version: 1\nclose: true"), PR)
    assert cli.run(environment(tmp_path, pr_event())) == 0
    assert ("PATCH", "pulls/7") in api.changed and ("POST", "issues/7/comments") in api.changed
    assert "#7: closed" in capsys.readouterr().out and "#7: closed" in (tmp_path / "summary.md").read_text()


def test_a_dry_run_changes_nothing_and_says_what_it_would(monkeypatch, tmp_path, capsys):
    api = Api(monkeypatch, answer("version: 1\nclose: true"), PR)
    assert cli.run(environment(tmp_path, pr_event(), BELLPULL_DRY_RUN="true")) == 0
    out = capsys.readouterr().out
    assert api.changed == [] and 'dry run, not sent: PATCH pulls/7 {"state": "closed"}' in out


def test_a_mistake_in_the_settings_stops_the_run_before_anything_happens(monkeypatch, tmp_path, capsys):
    api = Api(monkeypatch, answer("version: 1\nclose: yes please"), PR)
    assert cli.run(environment(tmp_path, pr_event())) == 1
    assert api.changed == []
    assert capsys.readouterr().out == ("::error title=Bellpull settings::.github/bellpull.yml: close: "
                                       "'yes please' isn't true or false\n")


@pytest.mark.parametrize("name", ["release", "pull_request"])
def test_an_event_it_does_nothing_for_leaves_a_warning(monkeypatch, tmp_path, capsys, name):
    api = Api(monkeypatch, answer(), PR)
    assert cli.run(environment(tmp_path, pr_event(), GITHUB_EVENT_NAME=name)) == 0
    warning, *report = capsys.readouterr().out.splitlines()
    assert warning.startswith(f"::warning title=Bellpull setup::Bellpull does nothing on {name}. ")
    assert warning.endswith("https://github.com/Void1-1/bellpull#set-it-up")
    assert report == [f"- nothing to do for {name}"] and api.changed == []


def test_a_job_it_doesnt_know_stops_the_run(monkeypatch, tmp_path, capsys):
    api = Api(monkeypatch, answer(), PR)
    assert cli.run(environment(tmp_path, pr_event(), BELLPULL_JOB="updates\n::x")) == 1
    assert capsys.readouterr().out == ("::error title=Bellpull setup::job: 'updates ::x' isn't update, which is all it "
                                       "can be, or empty\n")
    assert cli.run(environment(tmp_path, pr_event(), BELLPULL_JOB="update")) == 0
    assert "- nothing is updated on pull_request_target" in capsys.readouterr().out and api.changed == []


def test_nothing_in_the_log_can_be_taken_for_a_command(monkeypatch, tmp_path, capsys):
    name = "::error::x\n::add-mask::y"
    event = {"workflow_run": {"name": name, "html_url": "https://x/1", "conclusion": "success", "id": 1, "run_attempt": 1}}
    Api(monkeypatch, answer())
    cli.run(environment(tmp_path, event, GITHUB_EVENT_NAME="workflow_run"))
    assert all(line.startswith("- ") for line in capsys.readouterr().out.splitlines())


def test_trying_a_pr_shows_the_comment_and_changes_nothing(monkeypatch, tmp_path, capsys):
    pr = {**pr_event(association="OWNER")["pull_request"], "state": "closed"}
    api = Api(monkeypatch, answer(None), {**PR, "issues/7": {"pull_request": {"url": "x"}}, "pulls/7": pr})
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    assert cli.main(["try", "o/r", "7"]) == 0
    assert "Would change nothing." in capsys.readouterr().out
    local = tmp_path / "bellpull.yml"
    local.write_text("version: 1\nclose: true\n", encoding="utf-8")
    assert cli.main(["try", "o/r", "7", "--as-outsider", "--config", str(local)]) == 0
    out = capsys.readouterr().out
    assert "Would send PATCH pulls/7" in out and "    @someone, **this was closed automatically**" in out
    assert api.changed == []


def test_graphql_takes_a_missing_issue_as_none_and_raises_the_rest(monkeypatch):
    gh = GitHub("token", "o/r")
    reply = {"data": {"repository": {"issue": None}}, "errors": [{"type": "NOT_FOUND", "message": "no"}]}
    monkeypatch.setattr(gh, "_send", lambda *_: reply)
    assert gh.graphql("query") == {"repository": {"issue": None}}
    reply["errors"].append({"type": "RATE_LIMITED", "message": "slow down"})
    with pytest.raises(RuntimeError, match="slow down"):
        gh.graphql("query")


def test_a_dry_run_still_reads(monkeypatch):
    Api(monkeypatch, answer(), {"x": 1})
    gh = DryRun("t", "o/r")
    assert gh.request("GET", "x") == 1 and gh.request("DELETE", "x") is None and gh.skipped == [("DELETE", "x", None)]
