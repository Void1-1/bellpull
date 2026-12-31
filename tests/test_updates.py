"""Keeping pull requests up to date, starting the CI of that, and telling authors about conflicts"""

from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import urllib.error
from pathlib import Path
from typing import Any, Callable

import pytest

from bellpull import updates
from bellpull.comments import CONFLICTS_MARKER, HAS_CONFLICTS, UPDATE_MARKER, conflicts_comment, no_conflicts_comment
from bellpull.config import Config
from bellpull.github import DryRun, GitHub
from bellpull.updates import (CI_WAITS, MOST_COMMENTS, OPEN_PRS, SETUP, WAITS, call_out_conflicts, merged_tree,
                              update_branches)

from helpers import BOT, UPDATING, WORKFLOW, FakeGitHub, context, settings

APP = "my-app[bot]"


def open_pr(number: int = 7, *labels: str, mergeable: str = "MERGEABLE", login: str = "someone", kind: str = "User",
            fork: bool = True, edits: bool = True, draft: bool = False) -> dict:
    """An open PR as OPEN_PRS returns it"""
    return {"number": number, "isDraft": draft, "mergeable": mergeable, "headRefName": f"fix-{number}",
            "headRefOid": f"old{number}", "baseRefName": "main", "maintainerCanModify": edits, "isCrossRepository": fork,
            "headRepository": {"nameWithOwner": "someone/r" if fork else "o/r"},
            "author": {"__typename": kind, "login": login}, "labels": {"nodes": [{"name": name} for name in labels]},
            "comments": {"totalCount": 0, "nodes": []}}


def wanted(number: int = 7, *labels: str, **more: Any) -> dict:
    return open_pr(number, "Auto Update", *labels, **more)


def ci(number: int, workflow: int = 1, conclusion: str | None = "success", *, jobs: int = 1, pr: int = 7,
       repo: str = "someone/r") -> dict:
    return {"id": number, "workflow_id": workflow, "conclusion": conclusion, "status": "completed", "jobs": jobs,
            "head_branch": f"fix-{pr}", "head_repository": {"full_name": repo}}


def held(number: int = 100, workflow: int = 1, **more: Any) -> dict:
    return ci(number, workflow, "action_required", jobs=0, **more)


def refusal(code: int, said: str = "no") -> urllib.error.HTTPError:
    return urllib.error.HTTPError("x", code, "no", {}, io.BytesIO(json.dumps({"message": said}).encode()))  # type: ignore[arg-type]


class UpdatingGitHub(FakeGitHub):
    """Has open PRs behind their base branch. Updating one makes a merge commit, which `after` are the CI runs of"""

    def __init__(self, *prs: dict, before: tuple[dict, ...] = (ci(1),), after: tuple[dict, ...] = (held(),),
                 workflow: str = UPDATING, bot: str = BOT) -> None:
        super().__init__()
        self.prs, self.bot, self.workflow, self.after = {pr["number"]: pr for pr in prs}, bot, workflow, after
        self.runs = {pr["headRefOid"]: list(before) for pr in prs}
        self.merges: dict[str, dict] = {}
        self.closed: set[int] = set()
        self.commented = 0
        self.fails: dict[tuple[str, str], Exception] = {}
        self.meanwhile: Callable[[], Any] = lambda: None
        self.later: list[Callable[[], Any]] = []
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        if self.later:
            self.later.pop(0)()

    def graphql(self, query: str, **variables: Any) -> dict:
        if query == SETUP:
            entries = [{"name": "bellpull.yml", "object": {"text": self.workflow}}]
            return {"repository": {"action": None, "workflows": {"entries": entries}}}
        assert query == OPEN_PRS
        start, numbers = variables["after"] or 0, sorted(set(self.prs) - self.closed)
        page = {"hasNextPage": len(numbers) > start + 2, "endCursor": start + 2}
        return copy.deepcopy({"repository": {"pullRequests": {
            "pageInfo": page, "nodes": [self.prs[number] for number in numbers[start:start + 2]]}}})

    def comment(self, number: int, body: str, login: str = "github-actions", kind: str = "Bot") -> None:
        comments = self.prs[number]["comments"]
        comments["totalCount"] += 1
        self.commented += 1
        comments["nodes"].append({"fullDatabaseId": str(self.commented), "body": body,
                                  "author": {"__typename": kind, "login": login}})

    def comments_of(self, number: int = 7) -> list[str]:
        return [comment["body"] for comment in self.prs[number]["comments"]["nodes"]]

    def pages(self, path: str, limit: int = 30) -> list:
        number = int(path.split("/")[1])
        return [{"id": node["fullDatabaseId"], "body": node["body"], "user": {"login": node["author"]["login"] + "[bot]"}}
                for node in self.prs[number]["comments"]["nodes"]]

    def _update(self, pr: dict, expected: str) -> None:
        old = pr["headRefOid"]
        if expected != old:
            raise refusal(422, "expected head sha didn't match current head ref.")
        pr["headRefOid"] = new = f"new-{old}"
        self.merges[new] = {"parents": [{"sha": old}, {"sha": "tip"}], "tree": {"sha": "merged"}}
        self.runs[new] = [dict(run) for run in self.after]
        self.meanwhile()

    def request(self, method: str, path: str, body: Any = None) -> Any:
        super().request(method, path, body)
        for (verb, start), error in self.fails.items():
            if method == verb and path.startswith(start):
                if isinstance(error, urllib.error.HTTPError) and error.fp:
                    error.fp.seek(0)
                raise error
        parts = path.split("?")[0].split("/")
        if parts[0] == "pulls":
            pr = self.prs[int(parts[1])]
            if method == "PUT":
                return self._update(pr, body["expected_head_sha"])
            return {"state": "closed" if pr["number"] in self.closed else "open", "head": {"sha": pr["headRefOid"]}}
        if parts[0] == "compare":
            base, _, head = parts[1].partition("...")
            return {"behind_by": 0 if head in self.merges or (base, head) == ("tip", "main") else 1,
                    "merge_base_commit": {"sha": "common"}}
        if parts[:2] == ["git", "commits"]:
            return self.merges[parts[2]]
        if path.startswith("actions/runs?"):
            assert "event=pull_request&" in path
            return {"workflow_runs": self.runs.get(path.split("head_sha=")[1].split("&")[0], [])}
        if parts[:2] == ["actions", "runs"]:
            run = next(run for runs in self.runs.values() for run in runs if run["id"] == int(parts[2]))
            if parts[3] == "jobs":
                return {"total_count": run["jobs"]}
            assert (method, parts[3]) == ("POST", "approve")
            run.update(conclusion="success", jobs=1)
        elif method == "POST" and parts[-1] == "comments":
            self.comment(int(parts[1]), body["body"], self.bot.removesuffix("[bot]"))
        elif parts[:2] == ["issues", "comments"]:
            for pr in self.prs.values():
                nodes = pr["comments"]["nodes"]
                for node in [node for node in nodes if node["fullDatabaseId"] == parts[2]]:
                    if method == "PATCH":
                        node["body"] = body["body"]
                    else:
                        nodes.remove(node)
        return None

    def did(self, method: str, end: str = "") -> list[str]:
        return [path for verb, path in self.calls if verb == method and path.endswith(end)]

    @property
    def updated(self) -> list[str]:
        return self.did("PUT", "/update-branch")

    @property
    def approved(self) -> list[str]:
        return self.did("POST", "/approve")


@pytest.fixture(autouse=True)
def merges(monkeypatch) -> dict[str, Any]:
    """What doing the merge again gives, and what it was asked with"""
    seen: dict[str, Any] = {"gives": "merged", "asked": []}
    monkeypatch.setattr(updates, "merged_tree", lambda _, *commits: seen["asked"].append(commits) or seen["gives"])
    return seen


def update(gh: UpdatingGitHub, cfg: Config = settings()) -> list[str]:
    """What a run for updates reports"""
    gh.calls.clear()
    return update_branches(context(gh, cfg), gh.sleep)


def look(gh: UpdatingGitHub, cfg: Config = settings()) -> list[str]:
    """What a run for conflicts reports"""
    gh.calls.clear()
    return call_out_conflicts(context(gh, cfg), gh.sleep)


def test_a_clean_update_starts_the_ci_that_had_run_before(merges):
    gh = UpdatingGitHub(wanted(), before=(ci(1), ci(2, 2, "failure")), after=(held(100), held(101, 2)))
    assert update(gh) == ["#7: main merged into old7", "#7: its CI was started"]
    assert ("PUT", "pulls/7/update-branch", {"expected_head_sha": "old7"}) in gh.sent
    assert gh.approved == ["actions/runs/100/approve", "actions/runs/101/approve"]
    assert merges["asked"] == [("common", "old7", "tip")] and gh.comments_of() == []
    gh.merges.clear()
    assert update(gh)[-1] == "#7: its CI was started" and len(gh.approved) == 2


@pytest.mark.parametrize("pr, says", [
    (open_pr(), "no pull request is labeled auto update"),
    (wanted(7, "On Hold"), "no pull request is labeled auto update"),
    (wanted(mergeable="CONFLICTING"), "#7: not updated, as it has conflicts with main"),
    (wanted(mergeable="UNKNOWN"), "#7: not updated, as GitHub doesn't know yet if it has conflicts"),
], ids=["not asked for", "on hold", "conflicts", "unknown"])
def test_a_pr_that_isnt_updated(pr, says):
    gh = UpdatingGitHub(pr)
    assert update(gh) == [says] and gh.updated == gh.approved == gh.comments_of() == []


def test_a_pr_that_has_everything_isnt_updated():
    gh = UpdatingGitHub(wanted())
    gh.merges["old7"] = {}
    assert update(gh) == ["#7: has all of main"] and gh.updated == []


def test_it_waits_until_github_knows_about_conflicts():
    gh = UpdatingGitHub(wanted(mergeable="UNKNOWN"))
    gh.later = [lambda: None, lambda: gh.prs[7].update(mergeable="MERGEABLE")]
    assert "#7: its CI was started" in update(gh) and gh.slept[:2] == list(WAITS[:2])


@pytest.mark.parametrize("before", [
    (held(1),), (), (ci(1, conclusion="failure", jobs=0),), (ci(1), held(2, 2)),
    (ci(1, repo="another/r"),), (ci(1, pr=8),),
], ids=["it was held", "there was none", "it was held for a month", "some of it was held", "another fork's",
        "another branch's"])
def test_ci_isnt_started_when_that_of_the_commit_before_never_ran(before):
    gh = UpdatingGitHub(wanted(), before=before)
    assert update(gh) == ["#7: main merged into old7"]
    assert gh.approved == [] and gh.comments_of() == [] and gh.slept == []


def pushed(gh: UpdatingGitHub, *parents: str, tree: str = "merged") -> None:
    """Someone pushes commit `theirs`, whose CI is held too"""
    gh.prs[7]["headRefOid"] = "theirs"
    gh.merges["theirs"] = {"parents": [{"sha": sha} for sha in parents], "tree": {"sha": tree}}
    gh.runs["theirs"] = [held(200)]


@pytest.mark.parametrize("parents", [("old7",), ("mine", "tip"), ("new-old7",), ("old7", "tip", "third"), ()],
                         ids=["instead of the update", "before it", "on top of it", "with a third parent", "a new root"])
def test_nothing_is_started_when_someone_pushes_in_between(parents):
    gh = UpdatingGitHub(wanted())
    gh.meanwhile = lambda: pushed(gh, *parents)
    assert update(gh)[1:] == ["#7: someone else pushed too, so the CI of that is left to GitHub's rules"]
    assert gh.approved == [] and gh.comments_of() == []


def test_nothing_more_is_started_when_someone_pushes_while_it_waits_for_ci():
    gh = UpdatingGitHub(wanted(), after=())
    gh.later = [lambda: None, lambda: pushed(gh, "old7", "tip")]
    assert update(gh)[1:] == ["#7: someone else pushed too, so the CI of that is left to GitHub's rules"]
    assert gh.approved == []


def test_a_push_just_before_the_update_stops_it():
    gh = UpdatingGitHub(wanted())
    gh.fails["PUT", "pulls/7"] = refusal(422, "expected head sha didn’t match current head ref.")
    [line] = update(gh)
    assert line.startswith("#7: not updated this time (422 expected head sha") and gh.comments_of() == []


@pytest.mark.parametrize("change", [
    lambda gh, merges: merges.update(gives="something else"),
    lambda gh, merges: merges.update(gives=None),
    lambda gh, merges: gh.merges["new-old7"]["parents"][1].update(sha="elsewhere"),
], ids=["has more than the merge", "git can't tell", "merges another branch"])
def test_a_commit_that_isnt_only_the_merge_is_left_to_a_maintainer(merges, change):
    """Someone's own workflow can write one that looks like GitHub's, with the right parents and signature"""
    gh = UpdatingGitHub(wanted())
    gh.meanwhile = lambda: change(gh, merges)
    assert update(gh)[1:] == ["#7: can't tell if new-old is only the update, so a maintainer has to start its CI"]
    assert gh.approved == []
    [body] = gh.comments_of()
    assert "**Approve workflows to run**" in body and "cc @owner" in body and "@someone" not in body


def test_a_closed_pr_has_nothing_started():
    gh = UpdatingGitHub(wanted())
    gh.meanwhile = lambda: gh.closed.add(7)
    assert update(gh)[1:] == ["#7: closed since"] and gh.approved == []


def test_a_workflow_that_didnt_run_before_is_left_to_a_maintainer():
    gh = UpdatingGitHub(wanted(), after=(held(100), held(101, 2)))
    assert "has CI that didn't run before the update" in update(gh)[-1]
    assert gh.approved == ["actions/runs/100/approve"] and len(gh.comments_of()) == 1


@pytest.mark.parametrize("code", [403, 404, 422])
def test_when_github_refuses_to_start_ci_its_said_once(code):
    gh = UpdatingGitHub(wanted())
    gh.fails["POST", "actions/runs/100/approve"] = refusal(code, "Not from a fork")
    assert update(gh)[-1] == f"#7: GitHub didn't let its CI be started ({code} Not from a fork)"
    [body] = gh.comments_of()
    assert "A maintainer can" in body
    gh.runs["new-old7"] = [ci(100)]
    gh.merges.clear()
    assert "GitHub didn't let its CI be started" in update(gh)[-1]
    assert gh.comments_of() == [body] and gh.did("POST", "comments") == gh.did("PATCH") == []
    gh.fails.clear()
    gh.runs["new-new-old7"] = [ci(100)]
    gh.merges.clear()
    assert update(gh)[-1] == "#7: its CI was started" and gh.comments_of() == []


@pytest.mark.parametrize("code", [403, 404])
def test_without_permission_to_see_ci_a_maintainer_starts_it(code):
    gh = UpdatingGitHub(wanted())
    gh.fails["GET", "actions/runs?"] = refusal(code)
    assert update(gh) == ["#7: main merged into old7"] and gh.approved == [] and len(gh.comments_of()) == 1
    gh.merges.clear()
    assert update(gh) == ["#7: main merged into new-old"] and len(gh.comments_of()) == 1


def test_with_an_apps_token_github_starts_ci_by_itself():
    gh = UpdatingGitHub(wanted(), bot=APP)
    gh.fails["GET", "actions/"] = gh.fails["POST", "actions/"] = refusal(403)
    assert update(gh) == ["#7: main merged into old7"]
    assert gh.approved == [] and not any(path.startswith("actions/") for _, path in gh.calls)
    assert gh.comments_of() == [] and gh.slept == []


def test_it_waits_for_the_update_and_its_ci_to_show_up():
    gh = UpdatingGitHub(wanted(), before=(ci(1), ci(2, 2)), after=())
    new = "new-old7"
    gh.meanwhile = lambda: gh.prs[7].update(headRefOid="old7")
    gh.later = [lambda: None, lambda: gh.prs[7].update(headRefOid=new), lambda: gh.runs.update({new: [held(100)]}),
                lambda: gh.runs[new].append(held(101, 2))]
    assert update(gh)[-1] == "#7: its CI was started" and gh.slept == list(CI_WAITS[:4])
    assert gh.approved == ["actions/runs/100/approve", "actions/runs/101/approve"]


def test_it_doesnt_wait_forever_for_ci():
    gh = UpdatingGitHub(wanted(), after=())
    assert update(gh)[-1] == "#7: not all of its CI could be started in time"
    assert gh.slept == list(CI_WAITS) and gh.approved == []


WORKFLOW_CHANGE = "refusing to allow a GitHub App to create or update workflow `.github/workflows/x.yml` without `workflows` permission"


@pytest.mark.parametrize("pr, code, said, says", [
    (wanted(edits=False), 403, "Head repository can't be written to", "its fork doesn't allow edits by maintainers"),
    (wanted(), 403, WORKFLOW_CHANGE, "`main` has workflow changes, which GitHub doesn't let a bot bring into a fork"),
    (wanted(), 422, "Something else", "because GitHub didn't allow it"),
    (wanted(fork=False), 403, "Protected branch", "because GitHub didn't allow it"),
], ids=["no edits", "workflows", "another reason", "own branch"])
def test_an_update_github_refuses_is_said_once_and_not_tried_again(pr, code, said, says):
    gh = UpdatingGitHub(copy.deepcopy(pr))
    gh.fails["PUT", "pulls/7"] = refusal(code, said)
    assert update(gh) == [f"#7: GitHub refused to update it ({said})"]
    [body] = gh.comments_of()
    assert "\n\n@someone, this couldn't be updated" in body and says in body and "**Update branch**" in body
    assert update(gh) == ["#7: not tried, as GitHub refused it before and nothing has changed on it"]
    assert gh.updated == [] and gh.comments_of() == [body]

    # After a push it's tried again
    gh.prs[7]["headRefOid"] = "newer7"
    gh.fails["PUT", "pulls/7"] = refusal(code, said)
    update(gh)
    assert len(gh.updated) == 1 and gh.did("POST") == [] and len(gh.did("PATCH")) == 1
    assert '"head": "newer7"' in gh.comments_of()[0] and len(gh.comments_of()) == 1

    gh.prs[7]["maintainerCanModify"] = not gh.prs[7]["maintainerCanModify"]
    gh.fails.clear()
    assert "#7: main merged into newer7" in update(gh) and gh.comments_of() == []


def test_a_new_reason_is_a_new_comment():
    gh = UpdatingGitHub(wanted(edits=False))
    gh.fails["PUT", "pulls/7"] = refusal(403, "no")
    update(gh)
    gh.prs[7]["maintainerCanModify"] = True
    gh.fails["PUT", "pulls/7"] = refusal(403, WORKFLOW_CHANGE)
    update(gh)
    [body] = gh.comments_of()
    assert "workflow changes" in body and len(gh.did("POST", "comments")) == 1


def test_a_refused_update_of_a_bots_pr_mentions_nobody():
    gh = UpdatingGitHub(wanted(kind="Bot", login="dependabot"))
    gh.fails["PUT", "pulls/7"] = refusal(422, "no")
    update(gh)
    assert "\n\nThis couldn't be updated" in gh.comments_of()[0] and "@" not in gh.comments_of()[0]


@pytest.mark.parametrize("code, said", [
    (422, "merge conflict between base and head"), (403, "You have exceeded a secondary rate limit"), (409, "Conflict"),
])
def test_an_update_that_may_work_later_isnt_commented_on(code, said):
    gh = UpdatingGitHub(wanted())
    gh.fails["PUT", "pulls/7"] = refusal(code, said)
    assert update(gh) == [f"#7: not updated this time ({code} {said})"] and gh.comments_of() == []
    assert "not updated this time" in update(gh)[0] and len(gh.updated) == 1


def test_a_pr_that_was_updated_meanwhile():
    gh = UpdatingGitHub(wanted())
    gh.fails["PUT", "pulls/7"] = refusal(422, "There are no new commits on the base branch.")
    assert update(gh) == ["#7: has all of main"] and gh.comments_of() == []


@pytest.mark.parametrize("error", [refusal(502), refusal(429), urllib.error.URLError("timed out"), TimeoutError()])
def test_trouble_with_one_pr_doesnt_stop_the_others(error):
    gh = UpdatingGitHub(wanted(7), wanted(8), wanted(9), before=(ci(1), ci(2, pr=8), ci(3, pr=9)),
                        after=(held(100), held(100, pr=8), held(100, pr=9)))
    gh.fails["PUT", "pulls/8"] = error
    report = update(gh)
    assert report[1].startswith("#8: left for the next run, as GitHub had trouble")
    assert [line for line in report if "started" in line] == ["#7: its CI was started", "#9: its CI was started"]
    assert gh.comments_of(8) == []


def test_trouble_while_starting_ci_is_tried_again():
    gh = UpdatingGitHub(wanted())
    gh.fails["POST", "actions/runs/100"] = refusal(502)
    gh.later = [lambda: None, gh.fails.clear]
    assert update(gh)[-1] == "#7: its CI was started" and gh.slept == list(CI_WAITS[:2])


def test_a_wrong_request_fails_the_run():
    gh = UpdatingGitHub(wanted())
    gh.fails["GET", "compare/"] = refusal(401)
    with pytest.raises(urllib.error.HTTPError):
        update(gh)


def test_a_job_without_its_permissions_does_nothing_and_warns(capsys):
    gh = UpdatingGitHub(wanted(), workflow=UPDATING.replace("      contents: write\n", ""))
    assert update(gh) == ["nothing was updated, as the job needs contents: write"]
    assert gh.updated == gh.comments_of() == []
    assert capsys.readouterr().out.startswith("::warning title=Bellpull setup::The update job needs contents: write.")


def test_a_token_without_permissions_isnt_the_authors_problem(capsys):
    gh = UpdatingGitHub(wanted(), workflow=WORKFLOW)
    gh.fails["PUT", "pulls/7"] = refusal(403, "Resource not accessible by integration")
    assert update(gh) == ["#7: not updated (Resource not accessible by integration)"] and gh.comments_of() == []
    assert "::warning title=Bellpull setup::The update job can't update pull requests" in capsys.readouterr().out


def test_a_dry_run_updates_nothing(monkeypatch):
    real = UpdatingGitHub(wanted())
    gh = DryRun("t", "o/r")
    monkeypatch.setattr(gh, "graphql", real.graphql)
    monkeypatch.setattr(GitHub, "request", lambda _, *request: real.request(*request))
    assert update_branches(context(gh, settings()), real.sleep) == ["#7: main merged into old7"]
    assert [method for method, _, _ in gh.skipped] == ["PUT"] and real.updated == [] and real.slept == []


# Conflicts


def test_an_author_is_told_about_conflicts_once_until_theyre_resolved():
    gh = UpdatingGitHub(open_pr(mergeable="CONFLICTING"))
    assert look(gh) == ["#7: has conflicts with main"]
    [first] = gh.comments_of()
    assert first.startswith(f"{HAS_CONFLICTS}\n\n@someone, this has conflicts with `main`") and "automatic" not in first
    assert look(gh) == [] and gh.comments_of() == [first]

    gh.prs[7]["mergeable"] = "MERGEABLE"
    assert look(gh) == ["#7: no longer has conflicts with main"]
    assert gh.did("POST") == [] and len(gh.did("PATCH")) == 1
    [resolved] = gh.comments_of()
    assert "The conflicts with `main` are resolved." in resolved and "@" not in resolved.replace("bellpull[bot]", "")
    assert look(gh) == []

    gh.prs[7]["mergeable"] = "CONFLICTING"
    look(gh)
    assert gh.comments_of() == [first] and len(gh.did("POST", "comments")) == len(gh.did("DELETE")) == 1


@pytest.mark.parametrize("pr", [
    open_pr(), open_pr(draft=True, mergeable="CONFLICTING"), open_pr(7, "On Hold", mergeable="CONFLICTING"),
    open_pr(kind="Bot", login="dependabot", mergeable="CONFLICTING"),
    {**open_pr(mergeable="CONFLICTING"), "author": None},
], ids=["no conflicts", "draft", "on hold", "a bot's", "deleted author"])
def test_whose_conflicts_arent_called_out(pr):
    gh = UpdatingGitHub(pr)
    assert look(gh) == [] and gh.sent == []


def test_conflicts_can_be_off():
    gh = UpdatingGitHub(open_pr(mergeable="CONFLICTING"))
    assert look(gh, settings("conflicts: false")) == ["conflicts is off"] and gh.sent == []


def test_a_draft_that_was_told_before_is_told_when_its_resolved():
    gh = UpdatingGitHub(open_pr(draft=True))
    gh.comment(7, conflicts_comment("someone", "main", updates=False))
    look(gh)
    assert gh.comments_of()[0].startswith(no_conflicts_comment("main"))


def test_conflicts_of_a_pr_thats_kept_up_to_date_say_that_goes_on():
    gh = UpdatingGitHub(wanted(mergeable="CONFLICTING"))
    look(gh)
    assert "Then the automatic updates go on." in gh.comments_of()[0]


def test_conflicts_github_doesnt_know_about_yet_wait_for_the_next_run():
    gh = UpdatingGitHub(open_pr(mergeable="UNKNOWN"), open_pr(8, mergeable="CONFLICTING"))
    assert look(gh) == ["#7: GitHub doesn't know yet if it has conflicts", "#8: has conflicts with main"]
    assert gh.slept == list(WAITS) and gh.comments_of(7) == []


def test_one_run_only_writes_so_many_comments():
    gh = UpdatingGitHub(*(open_pr(number, mergeable="CONFLICTING") for number in range(1, MOST_COMMENTS + 4)))
    look(gh)
    assert len(gh.did("POST", "comments")) == MOST_COMMENTS
    look(gh)
    assert len(gh.did("POST", "comments")) == 3
    assert look(gh) == []


def test_only_its_own_comments_count():
    gh = UpdatingGitHub(open_pr(mergeable="CONFLICTING"))
    for login, kind in (("someone", "User"), ("another-app", "Bot"), ("github-actions", "User")):
        gh.comment(7, HAS_CONFLICTS, login, kind)
    look(gh)
    assert len(gh.did("POST", "comments")) == 1 and gh.did("DELETE") == gh.did("PATCH") == []


def test_its_comment_is_found_behind_a_hundred_others(monkeypatch):
    gh = UpdatingGitHub(open_pr(mergeable="CONFLICTING"))
    gh.prs[7]["comments"]["totalCount"] = 101
    monkeypatch.setattr(gh, "pages", lambda _: [{"id": 5, "user": {"login": BOT}, "body": HAS_CONFLICTS}])
    assert look(gh) == [] and gh.sent == []


def test_the_markers_cant_be_taken_for_each_other():
    markers = (CONFLICTS_MARKER, UPDATE_MARKER, "<!-- bellpull -->", "<!-- bellpull-state")
    assert not any(one in other for one in markers for other in markers if one != other)


# Doing the merge again


class Local:
    """A server whose repositories are folders"""

    token, repo = "secret", "o/r"

    def __init__(self, folder: Path) -> None:
        self.server = folder.as_uri()


@pytest.fixture(params=["sha1", "sha256"])
def history(request, tmp_path) -> tuple[Local, Callable[..., str]]:
    """An empty repository, and git in it"""
    folder = tmp_path / "o" / "r.git"
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           **{f"GIT_{who}_{what}": "x@example.com" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}

    def git(*args: str, text: str = "") -> str:
        return subprocess.run(["git", *args], cwd=folder, env=env, input=text, capture_output=True, text=True,
                              check=True).stdout.strip()

    folder.mkdir(parents=True)
    git("init", "--quiet", "--bare", f"--object-format={request.param}")
    # As on GitHub
    git("config", "uploadpack.allowFilter", "true")
    git("config", "uploadpack.allowAnySHA1InWant", "true")
    return Local(tmp_path), git


def commit(git: Callable[..., str], files: dict[str, str], *parents: str) -> str:
    tree = git("mktree", text="".join(f"100644 blob {git('hash-object', '-w', '--stdin', text=text)}\t{name}\n"
                                      for name, text in files.items()))
    return git("commit-tree", tree, *(part for parent in parents for part in ("-p", parent)), text="x")


LINES = "".join(f"{n}\n" for n in range(20))


def test_a_merge_done_again_gives_the_same_content(history):
    gh, git = history
    common = commit(git, {"a": LINES, "b": "1"})
    ours = commit(git, {"a": LINES.replace("2\n", "two\n", 1), "b": "1"}, common)
    theirs = commit(git, {"a": LINES + "20\n", "b": "2", "c": "new"}, common)
    merge = commit(git, {"a": LINES.replace("2\n", "two\n", 1) + "20\n", "b": "2", "c": "new"}, ours, theirs)
    assert merged_tree(gh, common, ours, theirs) == git("rev-parse", f"{merge}^{{tree}}")


def test_a_merge_with_conflicts_or_missing_commits_gives_nothing(history):
    gh, git = history
    common = commit(git, {"a": "1\n"})
    ours, theirs = commit(git, {"a": "2\n"}, common), commit(git, {"a": "3\n"}, common)
    assert merged_tree(gh, common, ours, theirs) is None
    assert merged_tree(gh, common, ours, "f" * len(ours)) is None


def test_the_token_isnt_in_the_arguments_of_a_process(history, monkeypatch):
    gh, git = history
    common = commit(git, {"a": "1\n"})
    ours, theirs = commit(git, {"a": "2\n"}, common), commit(git, {"a": "1\n", "b": "3\n"}, common)
    seen, run = [], subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda args, **more: seen.append((args, more["env"])) or run(args, **more))
    assert merged_tree(gh, common, ours, theirs)
    assert len(seen) == 5
    for args, env in seen:
        assert "secret" not in " ".join(args) and "c2VjcmV0" not in " ".join(args) and "Basic" not in " ".join(args)
        assert env["GIT_CONFIG_KEY_0"] == f"http.{gh.server}/.extraheader" and "Basic" in env["GIT_CONFIG_VALUE_0"]
