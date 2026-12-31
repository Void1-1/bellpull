"""python -m bellpull"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config, repository
from .check import check
from .comments import bullets
from .context import Context
from .config import Config, ConfigError
from .events import EVENTS, JOBS, handle
from .github import ACTIONS_BOT, DryRun, GitHub

SETUP = "https://github.com/Void1-1/bellpull#set-it-up"


def read_settings(gh: GitHub, path: str, local: Path | None = None) -> tuple[Context, list[str]]:
    repo, text = repository.load(gh, path)
    if local:
        text = local.read_text(encoding="utf-8")
    if text is None and path != config.DEFAULT_PATH:
        raise ConfigError(f"there's no such file on {repo.default_branch}")
    ctx = Context(gh, config.guarding(config.parse(text), path) if text is not None else Config(), repo)
    notes = [] if text is not None else [f"no {path} on {repo.default_branch}, so the defaults are used"]
    if not ctx.mention:
        notes.append(f"{repo.owner} is an organization, so no one is mentioned until the settings list maintainers")
    return ctx, notes


def run(env: dict[str, str]) -> int:
    """Handles the event that started a GitHub Actions run"""
    path = env.get("BELLPULL_CONFIG") or config.DEFAULT_PATH
    dry, job = env.get("BELLPULL_DRY_RUN", "").casefold() == "true", env.get("BELLPULL_JOB", "")
    if job not in JOBS:
        print(f"::error title=Bellpull setup::job: {' '.join(job.split())!r} isn't update, which is all it can be, or empty")
        return 1
    gh = (DryRun if dry else GitHub)(
        env["GITHUB_TOKEN"], env["GITHUB_REPOSITORY"], env.get("GITHUB_API_URL", "https://api.github.com"),
        env.get("GITHUB_GRAPHQL_URL", "https://api.github.com/graphql"),
        env.get("GITHUB_SERVER_URL", "https://github.com"), env.get("BELLPULL_BOT", ACTIONS_BOT))
    event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    try:
        ctx, report = read_settings(gh, path)
    except ConfigError as error:
        print(f"::error title=Bellpull settings::{path}: {' '.join(str(error).split())}")
        return 1
    name = env["GITHUB_EVENT_NAME"]
    if name not in EVENTS:
        print(f"::warning title=Bellpull setup::Bellpull does nothing on {name}. It needs the triggers and permissions "
              f"of its own workflow, see {SETUP}")
    report += handle(ctx, name, event, datetime.now(timezone.utc), job)
    if isinstance(gh, DryRun):
        report += [f"dry run, not sent: {method} {to} {json.dumps(body)}" for method, to, body in gh.skipped]
    text = bullets([" ".join(line.split()) for line in report])
    print(text)
    if summary := env.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as handle_:
            handle_.write(text + "\n")
    return 0


class Trial(DryRun):
    """Answers that `outsider` can't write to the repository"""

    outsider: str | None = None

    def request(self, method: str, path: str, body: Any = None) -> Any:
        if self.outsider and path == f"collaborators/{self.outsider}/permission":
            return {"role_name": "read", "permission": "read"}
        return super().request(method, path, body)


def try_on(repo: str, number: int, *, token: str, local: Path | None, outsider: bool) -> int:
    """Prints what would happen if issue or PR `number` had just been opened, and changes nothing"""
    gh = Trial(token, repo)
    ctx, report = read_settings(gh, config.DEFAULT_PATH, local)
    item = gh.request("GET", f"issues/{number}")
    kind = "issues"
    if item.get("pull_request"):
        kind, item = "pull_request_target", gh.request("GET", f"pulls/{number}")
    item["state"] = "open"
    if outsider:
        gh.outsider, item["author_association"] = item["user"]["login"], "NONE"
    event = {"action": "opened", "sender": item["user"], "issue" if kind == "issues" else "pull_request": item}
    report += handle(ctx, kind, event, datetime.now(timezone.utc))
    print(bullets(report))
    for method, path, body in gh.skipped:
        print(f"\nWould send {method} {path}")
        if body:
            print("\n".join("    " + line for line in (body.get("body") or json.dumps(body)).split("\n")))
    if not gh.skipped:
        print("\nWould change nothing.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bellpull", description="Checks issues and pull requests.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="handle the event of a GitHub Actions run (what the action does)")
    checking = commands.add_parser("check", help="find mistakes in the setup of a repository's checkout")
    checking.add_argument("folder", nargs="?", default=".", type=Path)
    checking.add_argument("--config", default=config.DEFAULT_PATH, help="default: %(default)s")
    trying = commands.add_parser("try", help="show what would happen to an issue or pull request, changing nothing")
    trying.add_argument("repo", metavar="OWNER/REPO")
    trying.add_argument("number", type=int)
    trying.add_argument("--config", type=Path, help="settings to try, instead of those on the default branch")
    trying.add_argument("--as-outsider", action="store_true", help="as if its author couldn't write to the repository")
    args = parser.parse_args(argv)

    if args.command == "run":
        return run(dict(os.environ))
    if args.command == "check":
        problems, notes = check(args.folder, args.config)
        for note in notes:
            print(f"note: {note}")
        for problem in problems:
            print(f"problem: {problem}")
        print(f"{len(problems)} problem{'s' if len(problems) != 1 else ''}")
        return 1 if problems else 0
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        parser.error("set GITHUB_TOKEN to read the repository with, such as from `gh auth token`")
    try:
        return try_on(args.repo, args.number, token=token, local=args.config, outsider=args.as_outsider)
    except ConfigError as error:
        parser.error(f"{args.config or config.DEFAULT_PATH}: {error}")
    except urllib.error.HTTPError as error:
        parser.error(f"GitHub answered {error.code} for {error.url}")


if __name__ == "__main__":
    sys.exit(main())
