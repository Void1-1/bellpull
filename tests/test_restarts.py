"""Restarting the jobs that got no runner"""

from __future__ import annotations

import urllib.error
from typing import Any

import pytest

from bellpull.config import Config, Restarts
from bellpull.restarts import handle_run

from helpers import BOT, CFG, FakeGitHub, context, settings

PR_WAITS, MAIN_WAITS = Restarts.pull_request, Restarts.default_branch


GAVE_UP = "The job was not acquired by Runner of type hosted even after multiple attempts"
FAIL_FAST = "The strategy configuration was canceled because \"test.ubuntu-latest_3_11\" failed"


def job(name: str, conclusion: str = "success", *, steps: int = 16, number: int = 1, note: str | None = None,
        started: str = "2026-12-24T02:15:11Z", completed: str = "2026-12-24T02:30:12Z") -> dict:
    """A job that ended before any step ran is one GitHub gave up on, unless it has another `note`"""
    return {"id": number, "name": name, "conclusion": conclusion, "steps": [{}] * steps,
            "labels": [name.split(" ")[0]], "started_at": started, "completed_at": completed,
            "note": note if note is not None else "" if steps else GAVE_UP}


NO_RUNNER = job("macos-latest · py3.11", "cancelled", steps=0, number=11)
WAITED = job("macos-latest · py3.12", "cancelled", steps=0, number=10)
CARRIED = {**WAITED, "id": 12, "started_at": "2026-12-24T02:33:55Z", "note": ""}
FAILED = job("windows-latest · py3.12", "failure")
PASSED = job("macos-latest · py3.11")


class RunGitHub(FakeGitHub):
    def __init__(self, *starters: str, jobs: tuple[dict, ...] = (NO_RUNNER, job("ubuntu-latest · py3.11")),
                 earlier: dict[int, tuple[dict, ...]] | None = None,
                 newer: tuple[dict, ...] = (), latest: dict | None = None, open_prs: tuple[str, ...] = ("abc",),
                 merged: tuple[dict, ...] = ({"number": 7, "user": {"login": "someone"}},),
                 labels: tuple[str, ...] = (), held: bool = False, **run) -> None:
        """`held` is if the first attempt had to be approved"""
        super().__init__(writers=("writer",))
        self.starters, self.open_prs, self.merged = starters, open_prs, merged
        self.labels, self.held = [{"name": name} for name in labels], held
        self.jobs = {**dict.fromkeys(range(1, len(starters) + 1), jobs), **(earlier or {})}
        self.run = {"id": 1, "name": "tests", "html_url": "https://x/1", "run_number": 50, "workflow_id": 3,
                    "event": "pull_request", "conclusion": "failure", "status": "completed",
                    "run_attempt": len(starters), "triggering_actor": self.actor(starters[-1]),
                    "head_branch": "fix", "head_sha": "abc", "head_repository": {"owner": {"login": "someone"}}, **run}
        self.runs = [*newer, self.run]
        self.latest = {**self.run, **(latest or {})}
        self.slept: list[float] = []
        self.unseen = False

    @staticmethod
    def actor(login: str) -> dict:
        return {"login": login, "type": "Bot" if login.endswith("[bot]") else "User"}

    def request(self, method: str, path: str, body=None) -> Any:
        if path.startswith("actions/runs/1/attempts/"):
            number = int(path.split("/")[4])
            if path.endswith("/jobs?per_page=100"):
                return {"jobs": list(self.jobs[number])}
            return {**self.run, "run_attempt": number, "triggering_actor": self.actor(self.starters[number - 1]),
                    **({"conclusion": "action_required"} if self.held and number == 1 else {})}
        if path == "actions/runs/1":
            return self.latest
        if path.startswith("check-runs/"):
            if self.unseen:
                raise urllib.error.HTTPError(path, 403, "no", {}, None)  # type: ignore[arg-type]
            number = int(path.split("/")[1])
            notes = {job["note"] for jobs in self.jobs.values() for job in jobs if job["id"] == number}
            return [{"message": "Due to capacity constraints, ..."}, *({"message": note} for note in notes)]
        if path == "pulls?state=open&head=someone%3Afix":
            return [{"number": 7, "head": {"sha": sha}, "user": self.actor("someone"), "labels": self.labels} for sha in self.open_prs]
        if path == "actions/workflows/3/runs?event=pull_request&head_sha=abc&per_page=100":
            return {"workflow_runs": self.runs}
        if path == "commits/abc/pulls":
            return list(self.merged)
        return super().request(method, path, body)


ALL = ["actions/runs/1/rerun-failed-jobs"]


def finish(gh: RunGitHub, cfg: Config = CFG) -> tuple[list[float], list[str], list[str]]:
    handle_run(context(gh, cfg), {"workflow_run": gh.run}, sleep=gh.slept.append)
    return ([seconds / 60 for seconds in gh.slept], [path for _, path in gh.calls if "/rerun" in path],
            [body["body"] for _, path, body in gh.sent if path == "issues/7/comments"])


MAIN: dict[str, Any] = {"event": "push", "head_branch": "main"}


@pytest.mark.parametrize("before, waited", [(0, 0), (1, 30), (2, 60)])
def test_a_pr_run_without_runners_is_restarted_after_longer_waits(before, waited):
    assert finish(RunGitHub("writer", *[BOT] * before)) == ([waited], ALL, [])


def test_after_the_last_restart_of_a_pr_run_it_comments_instead():
    waited, restarted, [body] = finish(RunGitHub("writer", *[BOT] * 3))
    assert waited == restarted == []
    assert "4 times, so" in body and "`macos-latest · py3.11`" in body and "ubuntu" not in body
    assert body.startswith("@someone, no runner was free for [`tests`](https://x/1)") and "cc @owner" in body
    assert "with `/bellpull restart`" in body
    _, _, [body] = finish(RunGitHub("writer", *[BOT] * 3), settings("commands: { restart: off }"))
    assert "/bellpull" not in body


def test_main_is_restarted_more_often_and_for_longer():
    assert len(MAIN_WAITS) > len(PR_WAITS) and sum(MAIN_WAITS) > sum(PR_WAITS)
    assert all(ours <= prs for ours, prs in zip(MAIN_WAITS, PR_WAITS))
    for before, waited in enumerate(MAIN_WAITS):
        assert finish(RunGitHub("someone", *[BOT] * before, **MAIN)) == ([waited], ALL, [])


def test_giving_up_on_main_comments_on_the_pr_the_commit_came_from():
    starters = ("writer", *[BOT] * len(MAIN_WAITS))
    waited, restarted, [body] = finish(RunGitHub(*starters, **MAIN))
    assert waited == restarted == []
    assert f"on `main` (abc) {len(starters)} times, so" in body
    assert "@someone" not in body and "cc @owner" in body and "/bellpull" not in body
    assert finish(RunGitHub(*starters, merged=(), **MAIN)) == ([], [], [])


@pytest.mark.parametrize("starters, restarted", [
    (("someone",), False),
    (("someone", "writer"), True),
    (("someone", "writer", BOT), True),
    (("someone", BOT), False),
    (("dependabot[bot]",), True),
    ((BOT,), False),
], ids=["nobody approved it", "approved", "approved, restarted before", "restarted unapproved", "dependabot",
        "a workflow's own"])
def test_a_pr_run_has_to_be_started_or_approved_by_a_maintainer(starters, restarted):
    assert finish(RunGitHub(*starters))[1] == (ALL if restarted else [])


UPDATED: dict[str, Any] = {"labels": ("Auto Update",)}


def test_the_ci_of_an_update_is_restarted_too():
    assert finish(RunGitHub("my-app[bot]", **UPDATED)) == ([0], ALL, [])
    assert finish(RunGitHub("my-app[bot]")) == ([], [], [])
    assert finish(RunGitHub("someone", **UPDATED)) == ([], [], [])


def test_approving_the_ci_of_an_update_isnt_a_restart_of_it():
    for restarts, waited in enumerate(PR_WAITS):
        assert finish(RunGitHub(BOT, BOT, *[BOT] * restarts, held=True, **UPDATED)) == ([waited], ALL, [])
    assert len(finish(RunGitHub(BOT, BOT, *[BOT] * len(PR_WAITS), held=True, **UPDATED))[2]) == 1
    assert finish(RunGitHub(BOT, "writer", BOT, held=True)) == ([PR_WAITS[1]], ALL, [])


def test_restarting_by_hand_starts_the_waits_over():
    assert finish(RunGitHub("writer", *[BOT] * 3, "writer")) == ([0], ALL, [])
    assert finish(RunGitHub("writer", *[BOT] * 3, "writer", BOT)) == ([30], ALL, [])


@pytest.mark.parametrize("run", [
    {"jobs": (FAILED, job("macos-latest · py3.11", "failure"))},
    {"jobs": (FAILED, job("macos-latest · py3.11", "cancelled"))},
    {"jobs": (FAILED, job("ubuntu-latest · py3.11", "cancelled", steps=0, note=FAIL_FAST))},
    {"jobs": (FAILED, job("ubuntu-latest · py3.11", "cancelled", steps=0, note=""))},
    {"jobs": (FAILED, job("macos-latest · py3.11", "skipped", steps=0))},
    {"conclusion": "cancelled"},
], ids=["it failed", "stopped while running", "canceled as another failed", "no reason given", "skipped",
        "the run was cancelled"])
def test_only_jobs_that_never_got_a_runner_count(run):
    gh = RunGitHub("writer", **run)
    assert finish(gh) == ([], [], []) and gh.sent == []


@pytest.mark.parametrize("label", ["ubuntu-latest", "ubuntu-24.04-arm", "windows-latest", "macos-26", "self-hosted",
                                   "our-large-runner"])
def test_it_works_on_every_platform(label):
    waiting = job(f"{label} · py3.11", "cancelled", steps=0)
    assert finish(RunGitHub("writer", jobs=(waiting, PASSED))) == ([0], ALL, [])
    _, _, [body] = finish(RunGitHub("writer", *[BOT] * 3, jobs=(waiting, PASSED)))
    assert f"`{label} · py3.11`" in body


def test_a_job_canceled_along_with_the_first_failure_stays_so_next_to_one_without_a_runner():
    """Also once it's repeated in the next attempt, where nothing says why it was canceled"""
    canceled = job("ubuntu-latest · py3.12", "cancelled", steps=0, number=20, note=FAIL_FAST)
    repeated = {**canceled, "id": 21, "started_at": "2026-12-24T02:33:55Z", "note": ""}
    assert finish(RunGitHub("writer", jobs=(FAILED, canceled, NO_RUNNER))) == ([0], FIRST, [])
    gh = RunGitHub("writer", BOT, jobs=(FAILED, repeated, PASSED), earlier={1: (FAILED, canceled, NO_RUNNER)})
    assert finish(gh) == ([], [], [])


def test_a_workflow_that_cant_see_why_says_so():
    gh = RunGitHub("writer")
    gh.unseen = True
    [line] = handle_run(context(gh), {"workflow_run": gh.run}, sleep=gh.slept.append)
    assert "needs `checks: read`" in line and gh.sent == [] == gh.slept


FIRST, SECOND = ["actions/jobs/11/rerun"], ["actions/jobs/12/rerun"]
BOTH = (FAILED, NO_RUNNER, WAITED)


@pytest.mark.parametrize("other", [
    FAILED,
    job("macos-latest · py3.13", "failure"),
    job("ubuntu-latest · py3.11", "timed_out"),
], ids=["another OS", "macOS", "a hung job"])
def test_a_job_that_really_failed_is_never_restarted(other):
    assert finish(RunGitHub("writer", jobs=(other, NO_RUNNER))) == ([0], FIRST, [])


def test_next_to_a_real_failure_jobs_are_restarted_one_after_the_other():
    assert finish(RunGitHub("writer", jobs=BOTH)) == ([0], FIRST, [])
    for ran in (PASSED, job("macos-latest · py3.11", "failure")):
        after = (FAILED, ran, CARRIED)
        assert finish(RunGitHub("writer", BOT, jobs=after, earlier={1: BOTH})) == ([0], SECOND, [])
        again = (FAILED, ran, {**CARRIED, "completed_at": "2026-12-24T02:50:00Z", "note": GAVE_UP})
        starters = ("writer", BOT, BOT)
        assert finish(RunGitHub(*starters, jobs=again, earlier={1: BOTH, 2: after})) == ([30], SECOND, [])
        assert finish(RunGitHub(*starters, BOT, jobs=again, earlier={1: BOTH, 2: after})) == ([60], SECOND, [])


def test_giving_up_next_to_a_real_failure_names_only_the_jobs_without_a_runner():
    waited, restarted, [body] = finish(RunGitHub("writer", *[BOT] * 3, jobs=(FAILED, NO_RUNNER, CARRIED),
                                                 earlier={1: BOTH}))
    assert waited == restarted == []
    assert "py3.11" in body and "macos-latest · py3.12" in body and "windows" not in body


def test_jobs_left_over_from_a_restart_by_hand_are_restarted_right_away():
    assert finish(RunGitHub("writer", "writer", jobs=(PASSED, CARRIED), earlier={1: BOTH})) == ([0], ALL, [])


@pytest.mark.parametrize("before", [1, 3], ids=["restarting", "giving up"])
@pytest.mark.parametrize("since", [
    {"latest": {"run_attempt": 9}},
    {"latest": {"status": "in_progress"}},
    {"open_prs": ()},
    {"open_prs": ("def",)},
    {"head_repository": None},
    {"newer": ({"run_number": 51, "conclusion": None},)},
], ids=["restarted by hand", "running", "closed", "pushed to", "fork deleted", "label changed"])
def test_a_run_that_was_overtaken_is_left_alone(since, before):
    gh = RunGitHub("writer", *[BOT] * before, **since)
    assert finish(gh)[1:] == ([], []) and gh.sent == []


def test_a_newer_run_waiting_for_approval_doesnt_overtake_one():
    assert finish(RunGitHub("writer", newer=({"run_number": 51, "conclusion": "action_required"},)))[1] == ALL


def test_the_runners_and_waits_are_settings():
    cfg = settings("restarts: { runners: [Windows, self-hosted], pull_request: [5] }")
    windows = job("windows-latest · py3.12", "cancelled", steps=0)
    assert finish(RunGitHub("writer", jobs=(NO_RUNNER,)), cfg) == ([], [], [])
    assert finish(RunGitHub("writer", jobs=(windows,)), cfg) == ([5], ALL, [])
    assert len(finish(RunGitHub("writer", BOT, jobs=(windows,)), cfg)[2]) == 1
    own = {**job("x", "cancelled", steps=0), "labels": ["self-hosted", "macOS"]}
    assert finish(RunGitHub("writer", jobs=(own,)), settings("restarts: { runners: macos }")) == ([0], ALL, [])


def test_restarts_can_be_off():
    gh = RunGitHub("writer")
    assert finish(gh, settings("restarts: false")) == ([], [], []) and gh.calls == []


def test_the_name_of_a_workflow_cant_add_to_the_comment():
    _, _, [body] = finish(RunGitHub("writer", *[BOT] * 3, name="x` @someone ](https://evil.example)"))
    assert "[`x @someone ](https://evil.example)`](https://x/1)" in body
