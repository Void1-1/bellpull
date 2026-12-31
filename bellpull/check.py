"""Finds mistakes in a repository's setup"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import yaml

from . import config, workflows as setup
from .config import Config, ConfigError
from .forms import PR_HEADING, headings, norm
from .repository import find_template
from .review import review_files
from .rules import CLOSE, EXECUTABLE

DEFAULT_TIMEOUT = 360
COMMAND = "'/bellpull'"


def _workflows(root: Path) -> tuple[dict[str, tuple[str, dict[Any, Any]]], list[str]]:
    """File name -> text and content, for each workflow that can be read, and a problem otherwise"""
    found, problems = {}, []
    for path in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        text = path.read_text(encoding="utf-8")
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as error:
            problems.append(f"{path.name} isn't valid YAML: {' '.join(str(error).split())}")
            continue
        if isinstance(data, dict):
            found[path.name] = text, data
    return found, problems


def _runs_on(text: str, runners: tuple[str, ...]) -> bool:
    """If a workflow has a job for one of `runners`, or for any if there are none"""
    lines = [line for line in text.split("\n") if not line.lstrip().startswith("#")
             and re.search(r"\bruns-on\b|\bos\b|matrix|-latest|-\d", line)]
    runner = re.compile("|".join(rf"\b{re.escape(label)}\b" for label in runners), re.IGNORECASE)
    return any(runner.search(line) for line in lines)


def check_workflow(root: Path, cfg: Config) -> tuple[list[str], list[str]]:
    (workflows, problems), notes = _workflows(root), []
    action = root / "action.yml"
    itself = action.is_file() and setup.is_bellpull(action.read_text(encoding="utf-8"))
    own = {name: data for name, (_, data) in workflows.items() if setup.bot_steps(data, itself=itself)}
    if not own and not problems:
        return ["No workflow in .github/workflows uses the bellpull action"], []
    for name, data in own.items():
        triggers = data.get(True) or data.get("on") or {}
        restarts = triggers.get("workflow_run") if isinstance(triggers, dict) else None
        if restarts and cfg.restarts:
            listed = restarts.get("workflows") or []
            for other, (text, content) in workflows.items():
                title = content.get("name", f".github/workflows/{other}")
                if (other not in own and title not in listed and _runs_on(text, cfg.restarts.runners)
                        and "pull_request" in (content.get(True) or content.get("on") or {})):
                    notes.append(f"{name}: {title!r} isn't under workflow_run, so its jobs won't be restarted when "
                                 "there's no runner for them.")
            titles = {content.get("name", f".github/workflows/{other}") for other, (_, content) in workflows.items()}
            problems += [f"{name}: there's no workflow named {title!r}, which is under workflow_run."
                         for title in listed if title not in titles]
            longest = max((0, *cfg.restarts.pull_request, *cfg.restarts.default_branch))
            jobs = data["jobs"].items()
            for job, content in [j for j in jobs if "workflow_run" in str(j[1].get("if"))] or jobs:
                allowed = content.get("permissions", data.get("permissions"))
                if isinstance(allowed, dict) and "checks" not in allowed:
                    problems.append(f"{name}: {job!r} needs `checks: read` to see which jobs got no runner.")
                timeout = content.get("timeout-minutes", DEFAULT_TIMEOUT)
                if isinstance(timeout, int) and timeout <= longest:
                    problems.append(f"{name}: {job!r} may only run for {timeout} minutes, but the longest wait under "
                                    f"restarts is {longest}. Raise its timeout-minutes.")
        if cfg.stale and "issue_comment" in triggers and f"'{cfg.labels.stale}'".casefold() not in workflows[name][0].casefold():
            problems.append(f"{name}: its `if` doesn't name the label {cfg.labels.stale!r}, so answering a pull request "
                            "won't remove that until the next day.")
        if cfg.commands and not any(COMMAND in workflows[other][0] for other in own):
            problems.append(f"{name}: no `if` lets comments with {COMMAND} through, so commands won't be answered.")
        for job, content, step in setup.updating(data, itself=itself):
            if lacking := setup.lacking(data, content, step):
                problems.append(f"{name}: {job!r} needs {' and '.join(f'`{what}`' for what in lacking)} to update pull "
                                "requests.")
            elif not setup.starts_ci(data, content, step):
                notes.append(f"{name}: {job!r} has no `actions: write`, so a maintainer has to start CI after each update.")
            if "push" not in triggers:
                notes.append(f"{name}: there's no push trigger, so pull requests are only updated once a day.")
    return problems, notes


def check_template(root: Path, cfg: Config) -> list[str]:
    if not cfg.template:
        return []
    found = [path.relative_to(root).as_posix() for folder in (root / ".github", root, root / "docs")
             if folder.is_dir() for path in folder.iterdir() if path.is_file()]
    path = find_template(found)
    if path is None:
        return ["template: there are sections to fill in, but no pull request template containing them."]
    written = headings((root / path).read_text(encoding="utf-8"), PR_HEADING)
    return [f"template: {path} has no heading {section.heading!r}."
            for section in cfg.template if norm(section.heading) not in written]


def check_files(root: Path, cfg: Config) -> tuple[list[str], list[str]]:
    """Reviews each tracked file as if it were new"""
    try:
        tracked = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return [], ["This isn't a git checkout, so the files already in it weren't checked."]
    in_lines = {rule.key for rule in cfg.line_rules}
    problems, notes = [], []
    for name in tracked.stdout.split("\0"):
        if not name or name.startswith(".github/") or EXECUTABLE.search(name):
            continue
        try:
            lines = (root / name).read_text(encoding="utf-8").split("\n")
        except (UnicodeDecodeError, OSError):
            continue
        patch = f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + line for line in lines)
        for finding in review_files([{"filename": name, "status": "added", "changes": 1, "patch": patch}], cfg,
                                    lines=1, count=1):
            if finding.key.split(":", 1)[0] in in_lines:
                (problems if finding.level == CLOSE and cfg.close else notes).append(finding.text)
    return ([f"A pull request that moves or edits this would be closed: {text}" for text in problems],
            [f"Already here, and reported when a pull request changes it: {text}" for text in notes])


def check(root: Path, config_path: str = config.DEFAULT_PATH) -> tuple[list[str], list[str]]:
    """Problems to fix, and notes"""
    path, notes = root / config_path, []
    if path.is_file():
        try:
            cfg = config.parse(path.read_text(encoding="utf-8"))
        except ConfigError as error:
            return [f"{config_path}: {error}"], []
    elif config_path == config.DEFAULT_PATH:
        cfg, notes = Config(), [f"There's no {config_path}, so the defaults are used."]
    else:
        return [f"There's no {config_path}."], []
    (problems, noted), (closing, already) = check_workflow(root, cfg), check_files(root, cfg)
    return problems + check_template(root, cfg) + closing, notes + noted + already
