"""Restarts CI jobs that GitHub had no runner for, on any platform.

GitHub often has runner shortages, and gives up on jobs that have waited ~15 minutes for one. When a
CI run ends with jobs like that, they're restarted:

    on a pull request     -> after each wait in restarts.pull_request, then a comment that
                             mentions its author and the maintainers
    on the default branch -> after each wait in restarts.default_branch, then the same
                             comment on the PR the commit came from

A PR's run is only restarted if someone with write access started it. For a PR from outside, that's the
maintainer who approved the run: a restart repeats the commit they approved, and a new push needs a new
approval. An update of a PR that's kept up to date counts as well, as a maintainer asked for those, and its
CI only runs if that of the commit before did. A run is left alone once the PR is closed or has a newer one.
Restarting a run by hand restarts the waits, but `/bellpull restart` doesn't, as that's one of the bot's own.

A job that really failed is never restarted, as that could hide a test that only fails sometimes. GitHub
restarts either one job or all that didn't pass, and nothing else while the run goes on. So when something else
failed too, the jobs are restarted one after the other: the next one right away if the last got a runner, or
else after the next wait.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.parse
from typing import Any, Callable

from .comments import gave_up_comment
from .config import OFF
from .context import Context, label_names, person
from .review import code


NO_RUNNER = "not acquired by Runner"


def carried(job: dict[str, Any]) -> bool:
    """If a job wasn't restarted in its attempt, and only repeats how it ended in one before it"""
    return job["completed_at"] < job["started_at"]


class Attempts:
    """The attempts of a run, and which of their jobs got no runner"""

    def __init__(self, ctx: Context, run: dict[str, Any], runners: tuple[str, ...]) -> None:
        self.ctx, self.run, self.runners = ctx, run, runners
        self._jobs: dict[int, list[dict[str, Any]]] = {}
        self._gave_up: dict[int, bool] = {}

    def jobs(self, attempt: int) -> list[dict[str, Any]]:
        if attempt not in self._jobs:
            path = f"actions/runs/{self.run['id']}/attempts/{attempt}/jobs?per_page=100"
            self._jobs[attempt] = self.ctx.gh.request("GET", path)["jobs"]
        return self._jobs[attempt]

    def got_no_runner(self, job: dict[str, Any], attempt: int) -> bool:
        if (job["conclusion"] != "cancelled" or job["steps"] or self.runners
                and not any(name.casefold().startswith(self.runners) for name in job["labels"])):
            return False
        # GitHub's note is only on the job of the attempt it really waited in
        while carried(job) and attempt > 1:
            attempt -= 1
            job = next((other for other in self.jobs(attempt) if other["name"] == job["name"]), job)
        if job["id"] not in self._gave_up:
            notes = self.ctx.gh.request("GET", f"check-runs/{job['id']}/annotations")
            self._gave_up[job["id"]] = any(NO_RUNNER in (note.get("message") or "") for note in notes)
        return self._gave_up[job["id"]]

    def timed_out(self, attempt: int) -> bool:
        """If a job got no runner in this attempt, rather than in one before it"""
        return any(not carried(job) and self.got_no_runner(job, attempt) for job in self.jobs(attempt))

    def timeouts(self) -> tuple[int, dict[str, Any]]:
        """How many of the bot's restarts of the run timed out again, and who started it before those"""
        count, attempt = 0, self.run
        while attempt["triggering_actor"]["login"] == self.ctx.gh.bot and attempt["run_attempt"] > 1:
            before = self.ctx.gh.request("GET", f"actions/runs/{self.run['id']}/attempts/{attempt['run_attempt'] - 1}")
            if before["conclusion"] == "action_required":
                break
            count += self.timed_out(attempt["run_attempt"])
            attempt = before
        return count, attempt["triggering_actor"]


def pr_of_run(ctx: Context, run: dict[str, Any]) -> dict[str, Any] | None:
    """The open PR that `run` is the latest run of its workflow for"""
    if not run["head_repository"]:
        return None
    head = urllib.parse.quote(f"{run['head_repository']['owner']['login']}:{run['head_branch']}", safe="")
    found = next((pr for pr in ctx.gh.request("GET", f"pulls?state=open&head={head}")
                  if pr["head"]["sha"] == run["head_sha"]), None)
    same = ctx.gh.request("GET", f"actions/workflows/{run['workflow_id']}/runs?event=pull_request"
                                 f"&head_sha={run['head_sha']}&per_page=100")["workflow_runs"]
    newer = any(r["run_number"] > run["run_number"] and r["conclusion"] != "action_required" for r in same)
    return None if newer else found


def _is_update(ctx: Context, run: dict[str, Any], starter: dict[str, Any]) -> bool:
    """If a bot started the run by updating a PR that's kept up to date"""
    if starter.get("type") != "Bot":
        return False
    pr = pr_of_run(ctx, run)
    return pr is not None and ctx.has(label_names(pr["labels"]), "auto_update")


def handle_run(ctx: Context, event: dict[str, Any], sleep: Callable[[float], None] = time.sleep) -> list[str]:
    """Restarts the jobs of a CI run that got no runner"""
    settings, run = ctx.cfg.restarts, event["workflow_run"]
    name = f"{run['name']} ({run['html_url']})"
    if settings is None:
        return [f"{name}: restarts are off"]
    attempts, number = Attempts(ctx, run, settings.runners), run["run_attempt"]
    jobs = attempts.jobs(number) if run["conclusion"] == "failure" else []
    try:
        waiting = [job for job in jobs if attempts.got_no_runner(job, number)]
    except urllib.error.HTTPError as error:
        if error.code != 403:
            raise
        return [f"{name}: can't see why its jobs were canceled, as the workflow's restart job needs `checks: read`"]
    if not waiting:
        kind = f"{' or '.join(settings.runners)} job" if settings.runners else "job"
        return [f"{name}: no {kind} timed out waiting for a runner"]
    on_pr = run["event"] == "pull_request"
    count, starter = attempts.timeouts()
    if on_pr and not ctx.can_write(starter, None) and not _is_update(ctx, run, starter):
        return [f"{name}: not restarted, as {starter['login']}, who started it, can't write to the repository"]

    waits = settings.pull_request if on_pr else settings.default_branch
    if count < len(waits):
        wait = waits[count] if attempts.timed_out(number) else 0
        print(f"- {name}: restarting in {wait} minutes", flush=True)
        sleep(wait * 60)
    latest = ctx.gh.request("GET", f"actions/runs/{run['id']}")
    if latest["status"] != "completed" or latest["run_attempt"] != run["run_attempt"]:
        return [f"{name}: someone else restarted it"]
    pr = pr_of_run(ctx, run) if on_pr else None
    if on_pr and pr is None:
        return [f"{name}: not restarted, as its pull request is closed or has a newer run"]

    if count < len(waits):
        alone = all(job in waiting or job["conclusion"] in ("success", "skipped", "neutral") for job in jobs)
        restarted = waiting if alone else waiting[:1]
        ctx.gh.request("POST", f"actions/runs/{run['id']}/rerun-failed-jobs" if alone
                       else f"actions/jobs/{restarted[0]['id']}/rerun")
        return [f"{name}: restarted after {count + 1} of {len(waits) + 1} timeouts"] + [j["name"] for j in restarted]
    if not on_pr:
        pr = next(iter(ctx.gh.request("GET", f"commits/{run['head_sha']}/pulls")), None)
    if pr is not None:
        commands = ctx.cfg.commands
        ctx.post(pr["number"], None, gave_up_comment(
            run, [job["name"] for job in waiting], count + 1, ctx.mention, person(pr["user"]) if on_pr else None,
            command=on_pr and commands is not None and commands.restart != OFF))
    return [f"{name}: gave up after {count + 1} timeouts"] + [job["name"] for job in waiting]


def restart_failed(ctx: Context, pr: dict[str, Any]) -> str:
    """Restarts what didn't pass in the latest CI runs of the PR's last commit, and says what it did"""
    sha = pr["head"]["sha"]
    latest: dict[tuple[int, str], dict[str, Any]] = {}
    for run in ctx.gh.request("GET", f"actions/runs?head_sha={sha}&per_page=100")["workflow_runs"]:
        key = run["workflow_id"], run["event"]
        if run["event"] in ("pull_request", "push") and (
                key not in latest or run["run_number"] > latest[key]["run_number"]):
            latest[key] = run
    restarted, refused = [], []
    for run in latest.values():
        if run["status"] != "completed" or run["conclusion"] not in ("failure", "cancelled", "timed_out"):
            continue
        link = f"[{code(run['name'])}]({run['html_url']})"
        try:
            ctx.gh.request("POST", f"actions/runs/{run['id']}/rerun-failed-jobs")
            restarted.append(link)
        except urllib.error.HTTPError as error:
            if error.code != 403:
                raise
            refused.append(link)
    parts = []
    if restarted:
        parts.append(f"Restarted what didn't pass in {', '.join(restarted)}.")
    if refused:
        parts.append(f"GitHub didn't allow restarting {', '.join(refused)}. A run can't be after a month, and the "
                     "workflow's job for commands needs `actions: write`.")
    if not parts:
        going = any(run["status"] != "completed" for run in latest.values())
        parts.append(f"There's nothing to restart for `{sha[:7]}`{' yet, as CI is still running' if going else ''}.")
    return " ".join(parts)
