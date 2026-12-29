"""Checks a pull request's diff and its author's account against the rules"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Iterator

from .config import Config
from .rules import ASSET, CLOSE, EXECUTABLE, FLAG

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class Finding:
    level: str
    key: str
    text: str


def fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def code(text: str) -> str:
    clean = re.sub(r"[`\r\n]", "", text)
    return f"`{clean[:200]}`"


def added_lines(patch: str) -> Iterator[tuple[int, str]]:
    """(line number in the new file, text) for each added line of a unified diff"""
    line = 0
    for raw in patch.split("\n"):
        hunk = _HUNK.match(raw)
        if hunk:
            line = int(hunk.group(1))
        elif raw.startswith("+"):
            yield line, raw[1:]
            line += 1
        elif not raw.startswith(("-", "\\")):
            line += 1


def review_size(files: list[dict[str, Any]], cfg: Config, *, lines: int, count: int) -> list[Finding]:
    size = cfg.size
    if size is None:
        return []
    ignored = [entry.get("changes", 0) for entry in files if size.ignore.match(entry["filename"])]
    lines, count = max(0, lines - sum(ignored)), count - len(ignored)
    size_of = f"{lines:,} lines across {count:,} file{'s' if count != 1 else ''}"
    size_of += ", not counting generated files" if ignored else ""
    if lines > size.close_lines or count > size.close_files:
        return [Finding(CLOSE, "size-close",
                        f"It changes {size_of}, past the {size.close_lines:,} lines "
                        f"or {size.close_files:,} files anyone can review from outside the project. Smaller PRs are preferred, "
                        "ideally after an issue to agree on the approach.")]
    if lines > size.flag_lines or count > size.flag_files:
        return [Finding(FLAG, "size-flag", f"It's large: {size_of}.")]
    return []


def review_files(files: list[dict[str, Any]], cfg: Config, *, lines: int, count: int) -> list[Finding]:
    """What a PR's diff (the files API's entries) may do that a maintainer should know about"""
    found = {finding.key: finding for finding in review_size(files, cfg, lines=lines, count=count)}

    def add(level: str, key: str, text: str) -> None:
        found.setdefault(key, Finding(level, key, text))

    for entry in files:
        path = entry["filename"]
        names = [path] + ([entry["previous_filename"]] if entry.get("previous_filename") else [])
        for rule in cfg.path_rules:
            hit = next((name for name in names if rule.match(name)), None)
            if hit:
                add(rule.level, f"{rule.key}:{hit}", f"{code(hit)} {rule.reason}.")
        if entry["status"] == "removed":
            continue

        filename = path.rsplit("/", 1)[-1]
        if EXECUTABLE.search(filename):
            add(FLAG if cfg.kinds.fixture(path) else CLOSE, f"executable:{path}",
                f"{code(path)} is an executable or archive, which can't be reviewed as text.")
        patch = entry.get("patch")
        if patch is None:
            if entry.get("changes"):
                add(FLAG, f"unscanned:{path}",
                    f"{code(path)} has a diff too large for GitHub to show, so it wasn't scanned.")
            elif entry["status"] != "renamed" and not ASSET.search(filename) and not EXECUTABLE.search(filename):
                add(FLAG, f"binary:{path}", f"{code(path)} is a binary file.")
            continue

        rules = [rule for rule in cfg.line_rules if rule.applies(path, cfg.kinds)]
        soft = cfg.kinds.soft(path)
        for number, text in added_lines(patch):
            for rule in rules:
                if rule.pattern.search(text):
                    add(FLAG if soft else rule.level, f"{rule.key}:{path}",
                        f"{code(path)} (line {number}) {rule.reason}.")

    return sorted(found.values(), key=lambda finding: finding.level != CLOSE)


def parse_time(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def review_account(created_at: str, cfg: Config, now: datetime) -> list[Finding]:
    days = max(0, (now - parse_time(created_at)).days)
    if days >= cfg.new_account_days:
        return []
    age = "today" if days == 0 else f"{days} day{'s' if days != 1 else ''} ago"
    return [Finding(FLAG, "new-account", f"It comes from an account created {age}.")]


def only_reported(findings: list[Finding]) -> list[Finding]:
    return [replace(finding, level=FLAG) for finding in findings]


def unsigned_commits(commits: list[dict[str, Any]]) -> list[str]:
    """Short SHAs of the commits GitHub doesn't show as verified: unsigned, or signed by a key it can't match"""
    return [c["sha"][:7] for c in commits
            if not ((c.get("commit") or {}).get("verification") or {}).get("verified")]
