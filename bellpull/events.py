"""What each event does.

    PR description without a section of the template -> "needs template" + comment
    PR with a commit that has no verified signature, -> "needs signing" + comment
      into a branch that only takes those
    Issue with an empty required field of its form   -> "needs template" + comment
    Issue that follows no form, where one is needed  -> the same, or closed as not planned
    Something a maintainer should see before merging -> "security review" + comment
      (see FLAG in rules.py)                            that mentions the maintainers
    Something an ordinary contribution almost never  -> closed + "security review" +
      does (CLOSE in rules.py)                          comment that mentions the
                                                        maintainers
    /bellpull in a PR's comments or description    -> what it asks for, see commands.py
    A branch that PRs are for moves, or a day passes -> a comment on PRs that have conflicts, and
                                                        updates of those that want them, see
                                                        updates.py
"""

from __future__ import annotations

import time
import urllib.error
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

from .commands import help_text, in_comment, in_description, refusal
from .comments import MARKER, command_comment, issue_comment, pr_comment, read_state
from .context import Context, label_names, person
from .forms import form_problems, match_form, template_problems
from .github import DryRun, GraphQLError
from .linked import clear_closed_issues, closing_issues, match_linked_issues
from .restarts import handle_run, restart_failed
from .review import Finding, fingerprint, only_reported, review_account, review_files, unsigned_commits
from .rules import CLOSE
from .stale import sweep, update_stale
from .updates import WAITS, automate, call_out_conflicts, stop, update_branches
from .workflows import UPDATE

# What handle() does something for. A workflow with none of these has likely only copied the step
EVENTS = ("issues", "issue_comment", "pull_request_target", "push", "schedule", "workflow_dispatch", "workflow_run")
# What the action's `job` can be
JOBS = ("", UPDATE)


def pr_findings(ctx: Context, pr: dict[str, Any], files: list[dict[str, Any]]) -> list[Finding]:
    lines = pr.get("additions", 0) + pr.get("deletions", 0) or sum(f.get("changes", 0) for f in files)
    findings = review_files(files, ctx.cfg, lines=lines, count=pr.get("changed_files") or len(files))
    if ctx.cfg.new_account_days:
        user = ctx.gh.request("GET", f"/users/{urllib.parse.quote(pr['user']['login'])}")
        findings += review_account(user["created_at"], ctx.cfg, datetime.now(timezone.utc))
    return findings if ctx.cfg.close else only_reported(findings)


def takes_only_signed(ctx: Context, branch: str) -> bool:
    if ctx.cfg.signing is not None:
        return ctx.cfg.signing and branch == ctx.repo.default_branch
    try:
        rules = ctx.gh.pages(f"rules/branches/{urllib.parse.quote(branch, safe='')}")
    except urllib.error.HTTPError as error:
        if error.code in (403, 404):
            return False
        raise
    return any(rule["type"] == "required_signatures" for rule in rules)


def cleared_by_reopening(ctx: Context, event: dict[str, Any], item: dict[str, Any], have: dict[str, str]) -> None:
    sender = event["sender"]
    if (event["action"] == "reopened" and sender["login"] != item["user"]["login"]
            and ctx.can_write(sender, None)):
        ctx.label(item["number"], have, "cleared", True)
        have[ctx.cfg.labels.cleared.casefold()] = ctx.cfg.labels.cleared


@dataclass(frozen=True)
class Checked:
    report: list[str]
    problems: int = 0
    # If it told the author about them in a new comment
    commented: bool = False
    comment: str | None = None


def check_pr(ctx: Context, pr: dict[str, Any], event: dict[str, Any] | None = None, *, asked: bool = False) -> Checked:
    gh, cfg, number = ctx.gh, ctx.cfg, pr["number"]
    if pr["state"] != "open":
        return Checked([f"#{number} is closed"])
    trusted = ctx.can_write(pr["user"], pr.get("author_association"))
    if trusted and not asked:
        return Checked([f"#{number} is from {pr['user']['login']}, who can write to the repository"]
                       + match_linked_issues(ctx, pr, safe=True))

    have = label_names(pr["labels"])
    if event and not trusted:
        cleared_by_reopening(ctx, event, pr, have)
    was_cleared = ctx.has(have, "cleared")

    files = gh.pages(f"pulls/{number}/files")
    findings = pr_findings(ctx, pr, files)
    if was_cleared or trusted:
        findings = only_reported(findings)
    template = [] if pr.get("draft") or cfg.template is None else template_problems(
        pr.get("body") or "", [f["filename"] for f in files], cfg.template, ctx.repo.templates)
    base = pr["base"]["ref"]
    unsigned = ([] if pr.get("draft") or not takes_only_signed(ctx, base)
                else unsigned_commits(gh.pages(f"pulls/{number}/commits", limit=3)))

    closing = any(f.level == CLOSE for f in findings)
    existing = ctx.comment_with(number, MARKER)
    before = existing.get("body") if existing else None
    pinged = read_state(before)
    new = set() if trusted else {fingerprint(f.key) for f in findings} - pinged
    tell = {name for name, some in (("template", template), ("unsigned", unsigned), ("closed", closing)) if some}
    problems = len(template) + len(findings) + bool(unsigned)
    again = bool(new or tell - read_state(before, "told"))
    if existing or problems:
        ctx.post(number, existing, pr_comment(ctx, template, findings, was_cleared=was_cleared,
                                              mention=ctx.mention if new else [], pinged=pinged | new,
                                              unsigned=unsigned, base=base, author=person(pr["user"]), told=tell,
                                              trusted=trusted), again=again)
    if not trusted:
        if cfg.template is not None:
            ctx.label(number, have, "needs_template", bool(template))
        if cfg.signing is not False:
            ctx.label(number, have, "needs_signing", bool(unsigned))
        ctx.label(number, have, "security_review", bool(findings))
    cleared_issues = [] if template else clear_closed_issues(ctx, number)
    if closing:
        gh.request("PATCH", f"pulls/{number}", {"state": "closed"})
    linked = [] if closing else match_linked_issues(ctx, pr, safe=trusted or was_cleared or not findings)

    report = [f"#{number}: {'closed' if closing else 'open'}"]
    report += [f"template: {p}" for p in template] + [f"{f.level}: {f.text}" for f in findings]
    report += [f"unsigned: {sha}" for sha in unsigned]
    return Checked(report + cleared_issues + linked, problems, commented=bool(problems) and (again or not existing),
                   comment=existing.get("html_url") if existing else None)


def handle_pr(ctx: Context, event: dict[str, Any]) -> list[str]:
    pr = event["pull_request"]
    if names := in_description(ctx, event):
        return handle_commands(ctx, pr, names, pr["user"], pr.get("author_association"), described=True)
    return check_pr(ctx, pr, event).report


def clear(ctx: Context, pr: dict[str, Any]) -> str:
    """Overrules the checks of a PR"""
    number, name = pr["number"], ctx.cfg.labels.cleared
    if pr.get("merged"):
        return "This was merged already, so there's nothing to clear."
    ctx.label(number, label_names(pr["labels"]), "cleared", True)
    pr["labels"] = [*pr["labels"], {"name": name}]
    if pr["state"] == "open":
        return f"Added `{name}`, so what the checks find is only noted."
    closer = (ctx.gh.request("GET", f"issues/{number}").get("closed_by") or {}).get("login")
    if closer != ctx.gh.bot:
        return f"Added `{name}`. It wasn't closed by Bellpull, so it wasn't reopened."
    try:
        ctx.gh.request("PATCH", f"pulls/{number}", {"state": "open"})
    except urllib.error.HTTPError as error:
        if error.code != 422:
            raise
        return f"Added `{name}`, but GitHub can't reopen this. Its branch may have been deleted or force-pushed."
    pr["state"] = "open"
    return f"Added `{name}` and reopened this."


def handle_commands(ctx: Context, pr: dict[str, Any], names: list[str], user: dict[str, Any], association: str | None,
                    *, described: bool = False) -> list[str]:
    number, login = pr["number"], user["login"]
    writes = ctx.can_write(user, association)
    if not writes and login != pr["user"]["login"]:
        return [f"#{number}: {login} neither opened it nor can write to the repository, so commands are ignored"]

    answers, report, check = [], [], described
    for name in names:
        refused = None if name == "help" else refusal(ctx, name, writes)
        report.append(f"#{number}: {login} asked for {name[:50]}{', which they may not' if refused else ''}")
        if refused:
            answers.append(refused)
        elif name == "help":
            answers.append(help_text(ctx, writes))
        elif name == "clear":
            answers.append(clear(ctx, pr))
            check = True
        elif name in ("hold", "unhold"):
            have, labels = label_names(pr["labels"]), ctx.cfg.labels
            ctx.label(number, have, "on_hold", name == "hold")
            answers.append(f"Added `{labels.on_hold}`, so this won't be marked `{labels.stale}` until `/bellpull unhold`."
                           if name == "hold" else f"Took off `{labels.on_hold}`." if ctx.has(have, "on_hold")
                           else f"This wasn't `{labels.on_hold}`.")
        elif name == "automate-updates":
            answers.append(automate(ctx, pr))
        elif name == "stop-updates":
            answers.append(stop(ctx, pr))
        elif name == "restart":
            answers.append("`/bellpull restart` only works in a comment." if described else restart_failed(ctx, pr))
        else:
            check = True

    if check:
        asked = "check" in names and not refusal(ctx, "check", writes)
        checked = check_pr(ctx, pr, asked=asked or "clear" in names)
        report += checked.report
        if asked and pr["state"] != "open":
            answers.append("This is closed, so there's nothing to check.")
        elif asked and not checked.commented:
            at = f"Checked `{pr['head']['sha'][:7]}`"
            answers.append(f"{at}, and there's nothing to point out." if not checked.problems
                           else f"{at}, and [the same as before]({checked.comment}) still needs a look.")
    if answers:
        ctx.post(number, None, command_comment(login, answers))
    return report


def handle_issue(ctx: Context, event: dict[str, Any]) -> list[str]:
    issue, issue_forms = event["issue"], ctx.repo.issue_forms
    number = issue["number"]
    if not ctx.cfg.issue_forms or not issue_forms.forms:
        return [f"#{number}: there are no issue forms to check it against, or issue_forms is off"]
    if issue.get("pull_request") or issue["state"] != "open":
        return [f"#{number} is a pull request or closed"]
    if ctx.can_write(issue["user"], issue.get("author_association")):
        return [f"#{number} is from {issue['user']['login']}, who can write to the repository"]

    have = label_names(issue["labels"])
    cleared_by_reopening(ctx, event, issue, have)

    body = issue.get("body") or ""
    form = match_form(body, issue_forms.forms)
    problems = form_problems(body, form, issue_forms)
    closing = (ctx.cfg.close and form is None and bool(problems) and event["action"] == "opened"
               and not ctx.has(have, "cleared"))

    existing = ctx.comment_with(number, MARKER)
    before = existing.get("body") if existing else None
    pinged, tell = read_state(before), {"form"} if problems else set()
    new = {fingerprint("no-form")} - pinged if closing else set()
    if existing or problems:
        ctx.post(number, existing, issue_comment(ctx, form, problems, closed=closing, author=person(issue["user"]),
                                                 mention=ctx.mention if new else [], pinged=pinged | new, told=tell),
                 again=bool(new or tell - read_state(before, "told")))
    ctx.label(number, have, "needs_template", bool(problems) and not closing)
    if closing:
        ctx.gh.request("PATCH", f"issues/{number}", {"state": "closed", "state_reason": "not_planned"})
    return [f"#{number}: {form.name if form else 'no form'}{', closed' if closing else ''}"] + problems


def handle_comment(ctx: Context, event: dict[str, Any]) -> list[str]:
    """Assigns a free issue to someone who comments on it, if they have an open PR that closes it"""
    issue, user = event["issue"], event["comment"]["user"]
    number, login = issue["number"], user["login"]
    if not ctx.cfg.linked_issues or not ctx.cfg.linked_issues.assign:
        return ["assigning issues is off"]
    if issue.get("pull_request") or issue["state"] != "open" or issue["assignees"] or user.get("type") == "Bot":
        return [f"#{number} is a pull request, closed, or assigned already, or {login} is a bot"]
    report = [f"#{number}: {login} commented"]
    for pr in ctx.gh.pages("pulls?state=open"):
        if (pr["user"] or {}).get("login") != login:
            continue
        if number not in {closing["number"] for closing in closing_issues(ctx, pr["number"])[1]}:
            continue
        safe = (ctx.can_write(pr["user"], pr.get("author_association"))
                or ctx.has(label_names(pr["labels"]), "cleared")
                or not pr_findings(ctx, pr, ctx.gh.pages(f"pulls/{pr['number']}/files")))
        report += match_linked_issues(ctx, pr, safe=safe)
    return report


def handle_pr_comment(ctx: Context, event: dict[str, Any], now: datetime) -> list[str]:
    issue, report = event["issue"], []
    if names := in_comment(ctx, event):
        comment, pr = event["comment"], ctx.gh.request("GET", f"pulls/{issue['number']}")
        report = handle_commands(ctx, pr, names, comment["user"], comment.get("author_association"))
    if ctx.has(label_names(issue["labels"]), "stale"):
        report += update_stale(ctx, issue["number"], now, mark=False)
    return report


def conflicts(ctx: Context, sleep: Callable[[float], None], waits: Sequence[int]) -> list[str]:
    """Looks for conflicts, without failing the run. Older workflows have no permissions meant for this"""
    try:
        return call_out_conflicts(ctx, sleep, waits)
    except (OSError, GraphQLError) as error:
        denied = error.forbidden if isinstance(error, GraphQLError) else getattr(error, "code", None) in (403, 404)
        needs = ". The job needs `pull-requests: write`" if denied else ""
        print(f"::warning title=Bellpull::Couldn't look for conflicts: {' '.join(str(error).split())}{needs}")
        return ["couldn't look for conflicts"]


def handle(ctx: Context, name: str, event: dict[str, Any], now: datetime, job: str = "") -> list[str]:
    """Does what the event `name` calls for in `job`, and says what that was"""
    sleep = (lambda _: None) if isinstance(ctx.gh, DryRun) else time.sleep
    if job == UPDATE:
        return (update_branches(ctx, sleep) if name in ("push", "schedule", "workflow_dispatch")
                else [f"nothing is updated on {name}"])
    if name == "push":
        return conflicts(ctx, sleep, WAITS)
    if name in ("schedule", "workflow_dispatch"):
        return sweep(ctx, now) + conflicts(ctx, sleep, WAITS[:4])
    if name == "workflow_run":
        return handle_run(ctx, event, sleep=sleep)
    if name == "pull_request_target":
        report = handle_pr(ctx, event)
        if ctx.has(label_names(event["pull_request"]["labels"]), "stale"):
            report += update_stale(ctx, event["pull_request"]["number"], now, mark=False)
        return report
    if name == "issues":
        return handle_issue(ctx, event)
    if name == "issue_comment" and event["issue"].get("pull_request"):
        return handle_pr_comment(ctx, event, now)
    if name == "issue_comment":
        return handle_comment(ctx, event)
    return [f"nothing to do for {name}"]
