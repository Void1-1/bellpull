"""Commands people can write to the bot on a pull request

    /bellpull check    -> runs the checks again, also for a maintainer's PR, which otherwise isn't checked
    /bellpull clear    -> adds "maintainer cleared", and reopens the PR if the bot closed it
    /bellpull restart  -> restarts the CI jobs that didn't pass
    /bellpull hold     -> adds "on hold", so the PR doesn't become stale. unhold takes it off
    /bellpull automate-updates -> adds "auto update", so the base branch is merged in as it moves, see updates.py.
                                  stop-updates takes it off
    /bellpull help     -> lists the ones they can use

What someone can use depends on who wrote it, and from where:

    a comment      -> whoever wrote the comment
    a description  -> the PR's author, and only what they wrote themselves
    a bot          -> nothing. Dependabot's descriptions quote the release notes of others
    anyone else    -> no answer, so they can't make the bot comment
"""

from __future__ import annotations

import re
from typing import Any

from .config import AUTHOR, OFF, Commands
from .context import Context
from .forms import COMMAND
from .review import code

# Command -> its setting in config.Commands, and what it does
COMMANDS = {
    "check": ("check", "runs the checks again"),
    "clear": ("clear", "overrules the checks, and reopens this if they closed it"),
    "restart": ("restart", "restarts the CI jobs that didn't pass"),
    "hold": ("hold", "keeps this from being marked `{stale}`"),
    "unhold": ("hold", "lets it be marked `{stale}` again"),
    "automate-updates": ("updates", "keeps this up to date with its base branch, unless there are conflicts"),
    "stop-updates": ("updates", "stops the automatic updates of this"),
}
# What an author can always do on their own PR if it isn't off
_AUTHORS = {"stop-updates"}

_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_FENCE = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})")


def written(text: str | None) -> list[str]:
    """The commands in `text`, each once"""
    found: dict[str, None] = {}
    fence = ""
    for line in _COMMENT.sub("", text or "").split("\n"):
        line = line.rstrip()
        mark = _FENCE.match(line)
        if fence:
            if mark and line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif mark:
            fence = mark.group(1)
        elif match := COMMAND.fullmatch(line):
            found[" ".join((match.group(1) or "help").casefold().split())] = None
    return list(found)


def only_commands(text: str | None) -> bool:
    lines = [line for line in (text or "").split("\n") if line.strip()]
    return bool(lines) and all(COMMAND.fullmatch(line.rstrip()) for line in lines)


def in_comment(ctx: Context, event: dict[str, Any]) -> list[str]:
    comment = event["comment"]
    if not ctx.cfg.commands or event.get("action") != "created" or comment["user"].get("type") == "Bot":
        return []
    return written(comment.get("body"))


def in_description(ctx: Context, event: dict[str, Any]) -> list[str]:
    """The commands of a new description, or that its author just added to it"""
    pr = event["pull_request"]
    if not ctx.cfg.commands or pr["user"].get("type") == "Bot" or event["sender"]["login"] != pr["user"]["login"]:
        return []
    names = written(pr.get("body"))
    if event["action"] == "opened":
        return names
    change = (event.get("changes") or {}).get("body")
    if event["action"] != "edited" or change is None:
        return []
    before = written(change.get("from"))
    return [name for name in names if name not in before]


def _may(settings: Commands, name: str, writes: bool) -> bool:
    who = getattr(settings, COMMANDS[name][0])
    return who != OFF and (writes or who == AUTHOR or name in _AUTHORS)


def refusal(ctx: Context, name: str, writes: bool) -> str | None:
    """Why someone can't use command `name`, if they can't. `writes` is if they can write to the repository"""
    settings = ctx.cfg.commands
    assert settings
    if name not in COMMANDS or getattr(settings, COMMANDS[name][0]) == OFF:
        return f"There's no command {code(name)} here. `/bellpull help` lists what you can use."
    if not _may(settings, name, writes):
        return f"Only people who can write to this repository can use `/bellpull {name}`."
    return None


def help_text(ctx: Context, writes: bool) -> str:
    settings = ctx.cfg.commands
    assert settings
    lines = [f"- `/bellpull {name}` {does.format(stale=ctx.cfg.labels.stale)}"
             for name, (_, does) in COMMANDS.items() if _may(settings, name, writes)]
    if not lines:
        return "There are no commands you can use here."
    return "You can write these in a comment here, each on a line of its own:\n\n" + "\n".join(lines)
