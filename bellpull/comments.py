"""The text of every comment, and some background"""

from __future__ import annotations

import json
import re
from typing import Any, Collection, Sequence

from .config import Config
from .context import Context
from .forms import Form
from .review import Finding, code
from .rules import CLOSE, FLAG

MARKER = "<!-- bellpull -->"
# On the separate comment about the issues a PR closes, which maintainers' PRs can get too
LINKED_MARKER = "<!-- linked-issues -->"
STATE = re.compile(r"<!-- bellpull-state (\{.*?\}) -->")
CONFLICTS_MARKER, HAS_CONFLICTS = "<!-- bellpull-conflicts", "<!-- bellpull-conflicts open -->"
UPDATE_MARKER = "<!-- bellpull-update "
_NOTICE = re.compile(re.escape(UPDATE_MARKER) + r"(\{.*?\}) -->")
UPDATES_GUIDE = "https://github.com/Void1-1/bellpull/blob/main/docs/updates.md"

UNSIGNED_SHOWN = 10
SIGNING_GUIDE = ("https://docs.github.com/en/authentication/managing-commit-signature-verification/about-commit-signature-verification")


def read_state(comment: str | None, key: str = "pinged") -> set[str]:
    """What the comment told people about: `pinged` for maintainers, and `told` for the author"""
    match = STATE.search(comment or "")
    if not match:
        return set()
    try:
        return set(json.loads(match.group(1)).get(key, []))
    except (ValueError, AttributeError):
        return set()


def to(login: str | None, text: str) -> str:
    """`text` as said to `login`, so GitHub notifies them"""
    if not login:
        return text
    start = len(text) - len(text.lstrip("*"))
    return f"@{login}, {text[:start]}{text[start].lower()}{text[start + 1:]}"


def bullets(items: Sequence[str]) -> str:
    return "\n".join(f"- {item}" for item in items)


def _cc(mention: Sequence[str], author: str | None = None) -> list[str]:
    others = [login for login in mention if login.casefold() != (author or "").casefold()]
    return ["cc " + " ".join(f"@{login}" for login in others)] if others else []


def _footer(mention: Sequence[str], pinged: set[str], told: Collection[str], author: str | None) -> list[str]:
    state = json.dumps({"pinged": sorted(pinged), "told": sorted(told)})
    return _cc(mention, author) + [f"<!-- bellpull-state {state} -->"]


def pr_comment(ctx: Context, template: list[str], findings: list[Finding], *, was_cleared: bool,
               mention: list[str], pinged: set[str], unsigned: Sequence[str] = (), base: str = "main",
               author: str | None = None, told: Collection[str] = (), trusted: bool = False) -> str:
    """`trusted` is if the author can write to the repository, and it's only checked as someone asked"""
    parts = []
    closes = [f.text for f in findings if f.level == CLOSE]
    flags = [f.text for f in findings if f.level == FLAG]
    if not template and not findings and not unsigned:
        parts.append("Everything checks out now. Thanks!")
    if template:
        name = "template"
        if ctx.repo.template_path:
            name = f"[template]({ctx.gh.server}/{ctx.gh.repo}/blob/{ctx.repo.default_branch}/{ctx.repo.template_path})"
        missing = (f"The description is missing parts of the {name}, which are important for reviewers to know"
                   if ctx.cfg.template or ctx.repo.templates else "A reviewer needs to know what it's for")
        parts.append(f"Thanks for the pull request! {missing}:\n\n{bullets(template)}\n\n"
                     "Editing the description runs this check again.")
    if unsigned:
        shown = ", ".join(f"`{sha}`" for sha in unsigned[:UNSIGNED_SHOWN])
        if len(unsigned) > UNSIGNED_SHOWN:
            shown += f", and {len(unsigned) - UNSIGNED_SHOWN} more"
        some = "This commit doesn't" if len(unsigned) == 1 else f"These {len(unsigned)} commits don't"
        parts.append(f"{some} have a verified signature, and `{base}` only takes commits that do: {shown}. "
                     "`Signed-off-by` lines are a different thing and don't count. Any SSH or GPG key added "
                     f"to your GitHub account as a signing key works ([GitHub's guide]({SIGNING_GUIDE})). "
                     "With signing set up (`git config commit.gpgsign true`), rebasing onto the latest "
                     f"`{base}` with `git rebase -S` signs each commit as it goes; then force-push. Squashing "
                     "to one signed commit is fine too. Pushing runs this check again.")
    if closes:
        parts.append("**This was closed automatically**, because ordinary contributions almost never do "
                     f"this:\n\n{bullets(closes)}\n\nA maintainer has been notified and will reopen it if it's "
                     "fine. There's nothing you need to do.")
    if flags:
        intro = ("A maintainer cleared this, so these are only noted:" if was_cleared
                 else "Also:" if closes
                 else "In a pull request from outside, a maintainer would take a closer look at this:" if trusted
                 else "A maintainer will take a closer look at this before it's merged:")
        parts.append(f"{intro}\n\n{bullets(flags)}")
    return "\n\n".join([MARKER, to(author, parts[0]), *parts[1:], *_footer(mention, pinged, told, author)])


def issue_comment(ctx: Context, form: Form | None, problems: list[str], *, closed: bool,
                  mention: list[str], pinged: set[str], author: str | None = None,
                  told: Collection[str] = ()) -> str:
    forms = f"{ctx.gh.server}/{ctx.gh.repo}/issues/new/choose"
    if closed:
        text = (f"This issue doesn't follow any of the [issue forms]({forms}), so it was closed "
                "automatically. Please open a new one from a form, which will ask for the information needed.")
    elif not problems:
        text = "Everything checks out now. Thanks!"
    elif form is None:
        text = (f"This issue doesn't follow any of the [issue forms]({forms}). Editing runs this check again.")
    else:
        text = (f"Thanks for opening this! Some fields of the **{form.name}** form are missing or empty, "
                f"and they're needed to act on it:\n\n{bullets(problems)}\n\nEditing runs this "
                "check again.")
    return "\n\n".join([MARKER, to(author, text), *_footer(mention, pinged, told, author)])


LINKED = re.compile(r"#(\d+) (?:was|is) already")
CLOSED_AS = {"COMPLETED": " as completed", "NOT_PLANNED": " as not planned", "DUPLICATE": " as a duplicate"}


def linked_comment(closed: list[tuple[int, str | None]], taken: list[tuple[int, list[str]]],
                   author: str | None = None) -> str:
    """`closed` is (issue, state reason) and `taken` is (issue, assignees)"""
    parts = []
    for number, reason in closed:
        parts.append(f"#{number} was already closed{CLOSED_AS.get(reason or '', '')}, so this pull request may "
                     "be introducing something that has already been handled. Please check the issue and the "
                     "latest code. If something is still missing, describe what in the description.")
    for number, logins in taken:
        parts.append(f"#{number} is already assigned to {', '.join(f'`{login}`' for login in logins)}, who may "
                     "be working on it. Please check on the issue first, so the work isn't done twice.")
    if not closed and not taken:
        parts.append("There's no longer anything to point out about the linked issues.")
    return "\n\n".join([LINKED_MARKER, to(author, parts[0]), *parts[1:]])


def invite_marker(login: str) -> str:
    return f"<!-- assignment-invite {login} -->"


def invite_comment(login: str, pr: int) -> str:
    return (f"{invite_marker(login)}\n\n@{login}, thanks for opening #{pr} for this! GitHub only lets someone be "
            "assigned to an issue once they've commented on it. If you'd like this one assigned to you, so "
            "others know it's being worked on, reply here with any comment and it will be.")


def stale_comment(cfg: Config, author: str, reasons: list[str], *, ours: bool, mention: Sequence[str] = (),
                  conflicts: str | None = None) -> str:
    """`ours` is if it waits for a maintainer, and `conflicts` the branch it conflicts with"""
    parts = [f"@{author}, this pull request was marked `{cfg.labels.stale}`:\n\n{bullets(reasons)}"]
    if conflicts:
        parts.append(f"It also has conflicts with `{conflicts}`, which need resolving before it can be merged.")
    if ours:
        parts.append(" ".join(["It looks like it's waiting for a maintainer, not for you.", *_cc(mention, author)]))
    else:
        parts.append("Are you still working on it? Pushing a commit or replying here takes the label off. If you "
                     "won't get to it, that's fine too: say so, and someone else can pick it up.")
    parts.append("It won't be closed automatically.")
    return "\n\n".join(parts)


def conflicts_comment(author: str, base: str, *, updates: bool) -> str:
    """`updates` is if it's kept up to date otherwise"""
    text = (f"@{author}, this has conflicts with `{base}`, so it can't be merged until they're resolved. If GitHub "
            f"doesn't offer that below, merge the latest `{base}` into your branch and push the result.")
    return "\n\n".join([HAS_CONFLICTS, text + (" Then the automatic updates go on." if updates else "")])


def no_conflicts_comment(base: str) -> str:
    return f"{CONFLICTS_MARKER} resolved -->\n\nThe conflicts with `{base}` are resolved."


# Why GitHub didn't let the bot update a PR
FORK, WORKFLOWS, REFUSED, HELD = "fork", "workflows", "refused", "held"


def read_notice(comment: str | None) -> dict[str, Any]:
    """The state of a comment about an update: `why`, and the PR's `head` and if it allowed `edits` at the time"""
    match = _NOTICE.search(comment or "")
    try:
        found = json.loads(match.group(1)) if match else {}
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def refused_comment(author: str | None, base: str, state: dict[str, Any]) -> str:
    why = {FORK: "its fork doesn't allow edits by maintainers",
           WORKFLOWS: f"`{base}` has workflow changes, which GitHub doesn't let a bot bring into a fork"
           }.get(state["why"], "GitHub didn't allow it")
    again = "after that, or once you allow those edits" if state["why"] == FORK else "after that, or after any push"
    return "\n\n".join([f"{UPDATE_MARKER}{json.dumps(state)} -->", to(author, (
        f"This couldn't be updated with the latest `{base}`, because {why}. You can do it with **Update branch** below. "
        f"Bellpull only tries again {again}."))])


def held_comment(mention: Sequence[str]) -> str:
    return "\n\n".join([
        f"{UPDATE_MARKER}{json.dumps({'why': HELD})} -->",
        "Bellpull updated this, but GitHub holds the CI of an update, and Bellpull couldn't start all of it. A "
        "maintainer can, with **Approve workflows to run** below, after a look at the changes. The next updates may need "
        f"that too ([why]({UPDATES_GUIDE}#ci)).", *_cc(mention)])


def gave_up_comment(run: dict[str, Any], jobs: list[str], times: int, mention: Sequence[str],
                    author: str | None = None, *, command: bool = False) -> str:
    """`command` is if maintainers can use `/bellpull restart`"""
    where = "" if run["event"] == "pull_request" else f" on `{run['head_branch']}` ({run['head_sha'][:7]})"
    # A pull request can rename its own workflow
    return "\n\n".join([
        to(author, f"No runner was free for [{code(run['name'])}]({run['html_url']}){where} {times} times, so these "
           f"jobs timed out without starting:\n\n{bullets([code(job) for job in jobs])}\n\nThey won't be restarted "
           "automatically again. Nothing in this pull request caused the timeouts, and a maintainer can restart "
           f"the jobs once runners are free{', with `/bellpull restart`' if command else ''}."),
        *_cc(mention, author)])


def command_comment(login: str, answers: Sequence[str]) -> str:
    return "\n\n".join([to(login, answers[0]), *answers[1:]])
