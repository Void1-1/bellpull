"""A repository's settings, from its .github/bellpull.yml. templates/config.yml for documentation"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, fields, replace
from typing import Any, Collection, Iterable

import yaml

from .rules import CLOSE, FLAG, LINE_RULES, OFF, PATH_RULES, Kinds, LineRule, PathRule, Paths

DEFAULT_PATH = ".github/bellpull.yml"
VERSION = 1

# A job on GitHub's runners is stopped after six hours, and a run can be restarted 50 times
LONGEST_WAIT, MOST_RESTARTS = 350, 50


class ConfigError(ValueError):
    """Says which setting is wrong and what was expected"""


@dataclass(frozen=True)
class Section:
    """A heading a PR's description has to fill, or tick a box under. `paths` limits it to PRs that change those"""

    heading: str
    paths: Paths | None = None
    ticked: bool = False


@dataclass(frozen=True)
class Size:
    """Lines changed (added + removed) and files"""

    # Past flag_* a maintainer is told, past close_* the PR is closed
    flag_lines: int = 1500
    close_lines: int = 5000
    flag_files: int = 40
    close_files: int = 150
    ignore: Paths = Paths(tuple(f"**/{name}" for name in (
        "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "deno.lock",
        "Cargo.lock", "poetry.lock", "uv.lock", "pdm.lock", "Pipfile.lock", "go.sum", "Gemfile.lock",
        "composer.lock", "Podfile.lock", "Package.resolved", "packages.lock.json")))


@dataclass(frozen=True)
class Linked:
    assign: bool = True
    comment: bool = True
    # If another workflow copies a PR's labels to the issues it closes
    labels_copied: bool = False


@dataclass(frozen=True)
class Stale:
    """Days without activity, or without an answer to a question on the PR"""

    quiet_days: int = 30
    answer_days: int = 7


@dataclass(frozen=True)
class Restarts:
    """Minutes to wait before each restart of a run whose jobs got no runner"""

    # What their labels start with. None for any runner
    runners: tuple[str, ...] = ()
    pull_request: tuple[int, ...] = (0, 30, 60)
    default_branch: tuple[int, ...] = (0, 15, 15, 30, 30, 60, 60, 120, 120, 120)


AUTHOR, MAINTAINERS = "author", "maintainers"


@dataclass(frozen=True)
class Commands:
    """Who can use each: the PR's author and maintainers, only maintainers, or no one"""

    check: str = AUTHOR
    hold: str = MAINTAINERS
    clear: str = MAINTAINERS
    restart: str = MAINTAINERS
    updates: str = MAINTAINERS


MAINTAINERS_ONLY = {"clear", "restart"}


@dataclass(frozen=True)
class Labels:
    needs_template: str = "needs template"
    needs_signing: str = "needs signing"
    security_review: str = "security review"
    cleared: str = "maintainer cleared"
    stale: str = "stale"
    on_hold: str = "on hold"
    auto_update: str = "auto update"


@dataclass(frozen=True)
class Config:
    """The parts that can be turned off are None when they are"""

    name: str | None = "bellpull[bot]"
    maintainers: tuple[str, ...] = ()
    close: bool = False
    trusted_bots: frozenset[str] = frozenset({"dependabot[bot]"})
    template: tuple[Section, ...] | None = ()
    issue_forms: bool = True
    signing: bool | None = None
    new_account_days: int = 7
    size: Size | None = Size()
    kinds: Kinds = Kinds()
    path_rules: tuple[PathRule, ...] = PATH_RULES
    line_rules: tuple[LineRule, ...] = tuple(rule for rule in LINE_RULES if rule.level != OFF)
    linked_issues: Linked | None = Linked()
    # If authors are told that their PR has conflicts
    conflicts: bool = True
    stale: Stale | None = Stale()
    restarts: Restarts | None = Restarts()
    commands: Commands | None = Commands()
    labels: Labels = Labels()


def _fail(where: str, value: Any, expected: str) -> ConfigError:
    return ConfigError(f"{where}: {value!r} isn't {expected}")


def _table(data: Any, where: str, known: Iterable[str]) -> dict[str, Any]:
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise _fail(where, data, "a mapping of settings")
    known = list(known)
    for key in data:
        if key not in known:
            close = difflib.get_close_matches(str(key), known, n=1)
            hint = f"did you mean {close[0]!r}?" if close else f"expected one of {', '.join(known)}"
            raise ConfigError(f"{where}: there's no setting {key!r}, {hint}")
    return data


def _bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise _fail(where, value, "true or false")
    return value


def _count(value: Any, where: str, least: int = 0, most: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < least or (most is not None and value > most):
        raise _fail(where, value, f"a whole number from {least}{f' to {most}' if most is not None else ' up'}")
    return value


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _fail(where, value, "text")
    return value.strip()


def _list(value: Any, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise _fail(where, value, "a list")
    return value


def _texts(value: Any, where: str) -> tuple[str, ...]:
    return tuple(_text(item, where) for item in ([value] if isinstance(value, str) else _list(value, where)))


def _paths(value: Any, where: str) -> Paths:
    patterns = _texts(value, where)
    for pattern in patterns:
        if "{" in pattern:
            raise ConfigError(f"{where}: {pattern!r} has braces, which aren't supported. List each pattern instead")
        if pattern.startswith(("/", "./", "!")):
            raise ConfigError(f"{where}: {pattern!r} should be a path from the root of the repository, like 'src/**'")
    return Paths(patterns)


def _level(value: Any, where: str, levels: Collection[str] = (CLOSE, FLAG, OFF)) -> str:
    value = OFF if value is False else value
    if value not in levels:
        raise _fail(where, value, " or ".join(levels))
    return value


def _numbers(cls: type[Any], data: dict[str, Any], where: str, least: int) -> dict[str, Any]:
    return {f.name: _count(data[f.name], f"{where}.{f.name}", least) for f in fields(cls)
            if f.name in data and f.type == "int"}


def _names(cls: type[Any]) -> list[str]:
    return [f.name for f in fields(cls)]


def _sections(value: Any) -> tuple[Section, ...]:
    sections = []
    for number, item in enumerate(_list(value, "template.sections"), 1):
        where = f"template.sections, number {number}"
        if isinstance(item, str):
            sections.append(Section(_text(item, where)))
            continue
        data = _table(item, where, _names(Section))
        sections.append(Section(_text(data.get("heading"), f"{where}, heading"),
                                _paths(data["paths"], f"{where}, paths") if "paths" in data else None,
                                _bool(data.get("ticked", False), f"{where}, ticked")))
    return tuple(sections)


def _size(data: dict[str, Any]) -> Size:
    size = Size(**_numbers(Size, data, "size", 1))
    if "ignore" in data:
        size = replace(size, ignore=_paths(data["ignore"], "size.ignore"))
    for what in ("lines", "files"):
        flag, close = getattr(size, f"flag_{what}"), getattr(size, f"close_{what}")
        if flag > close:
            raise ConfigError(f"size: flag_{what} ({flag}) should be at most close_{what} ({close})")
    return size


def _restarts(data: dict[str, Any]) -> Restarts:
    settings: dict[str, Any] = {}
    if data.get("runners", "any") != "any":
        settings["runners"] = tuple(name.casefold() for name in _texts(data["runners"], "restarts.runners"))
        if not settings["runners"]:
            raise _fail("restarts.runners", data["runners"], "any, or a list of what their labels start with")
    for name in ("pull_request", "default_branch"):
        if name in data:
            where = f"restarts.{name}"
            settings[name] = tuple(_count(m, where, 0, LONGEST_WAIT) for m in _list(data[name], where))
            if len(settings[name]) > MOST_RESTARTS:
                raise ConfigError(f"{where}: GitHub restarts a run at most {MOST_RESTARTS} times")
    return Restarts(**settings)


def _commands(data: dict[str, Any]) -> Commands:
    return Commands(**{name: _level(who, f"commands.{name}", (MAINTAINERS, OFF) if name in MAINTAINERS_ONLY
                                    else (AUTHOR, MAINTAINERS, OFF)) for name, who in data.items()})


def _reason(value: Any, where: str) -> str:
    return _text(value, where).rstrip(".")


def _built_in(data: Any) -> tuple[list[PathRule], list[LineRule]]:
    """The rules every repository starts with, as its `rules` change them"""
    data = _table(data, "rules", [rule.key for rule in (*PATH_RULES, *LINE_RULES)])

    def changed(rule: Any) -> Any:
        where = f"rules.{rule.key}"
        if rule.key not in data:
            return rule
        change = data[rule.key]
        if not isinstance(change, dict):
            return replace(rule, level=_level(change, where))
        change = _table(change, where, ("level", "reason") + (("match",) if isinstance(rule, PathRule) else ()))
        if rule.level == OFF and "level" not in change:
            raise ConfigError(f"{where}: this rule is off unless it has a level, {CLOSE} or {FLAG}")
        if "level" in change:
            rule = replace(rule, level=_level(change["level"], f"{where}.level"))
        if "reason" in change:
            rule = replace(rule, reason=_reason(change["reason"], f"{where}.reason"))
        if "match" in change:
            rule = replace(rule, match=_paths(change["match"], f"{where}.match").match)
        return rule

    return [changed(rule) for rule in PATH_RULES], [changed(rule) for rule in LINE_RULES]


def _own_rules(data: dict[str, Any]) -> tuple[list[PathRule], list[LineRule]]:
    taken = {rule.key for rule in (*PATH_RULES, *LINE_RULES)}

    def each(name: str, known: tuple[str, ...]) -> Iterable[tuple[str, str, dict[str, Any]]]:
        for number, item in enumerate(_list(data.get(name) or [], name), 1):
            where = f"{name}, number {number}"
            rule = _table(item, where, known)
            key = _text(rule.get("key"), f"{where}, key")
            if key in taken:
                raise ConfigError(f"{where}: there's already a rule {key!r}")
            taken.add(key)
            yield f"{name}, {key!r}", key, rule

    paths = [PathRule(key, _level(rule.get("level", FLAG), f"{where}, level", (CLOSE, FLAG)),
                      _paths(rule.get("match"), f"{where}, match").match, _reason(rule.get("reason"), f"{where}, reason"))
             for where, key, rule in each("path_rules", ("key", "level", "match", "reason"))]

    lines = []
    for where, key, rule in each("line_rules", ("key", "level", "pattern", "ignore_case", "reason", "match", "except")):
        text = _text(rule.get("pattern"), f"{where}, pattern")
        try:
            pattern = re.compile(text, re.IGNORECASE if _bool(rule.get("ignore_case", False), f"{where}, ignore_case")
                                 else 0)
        except re.error as error:
            raise ConfigError(f"{where}, pattern: {text!r} isn't a regular expression Python can read: {error}") from None
        only = _paths(rule["match"], f"{where}, match") if "match" in rule else None
        never = _paths(rule["except"], f"{where}, except") if "except" in rule else Paths()
        lines.append(LineRule(
            key, _level(rule.get("level", FLAG), f"{where}, level", (CLOSE, FLAG)), pattern,
            _reason(rule.get("reason"), f"{where}, reason"),
            applies=lambda path, kinds, only=only, never=never:
                (only is None or only.match(path)) and not never.match(path)))
    return paths, lines


TOP_LEVEL = ("version", "name", "maintainers", "close", "trusted_bots", "template", "issue_forms", "signing",
             "new_account_days", "size", "fixtures", "docs", "rules", "path_rules", "line_rules",
             "linked_issues", "conflicts", "stale", "restarts", "commands", "labels")


def parse(text: str) -> Config:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ConfigError(f"it isn't valid YAML: {error}") from None
    data = _table(data, "top level", TOP_LEVEL)
    if data.get("version") != VERSION or isinstance(data.get("version"), bool):
        raise ConfigError(f"version: {data.get('version')!r} should be {VERSION}, the version of these settings")
    settings: dict[str, Any] = {}

    def part(name: str, known: Iterable[str]) -> dict[str, Any] | None:
        """The settings under `name`, for a part that false turns off"""
        if name not in data:
            return None
        if data[name] is False:
            settings[name] = None
            return None
        return _table({} if data[name] is True else data[name], name, known)

    if "name" in data:
        settings["name"] = None if data["name"] is False else " ".join(_text(data["name"], "name").split())
    if "maintainers" in data:
        settings["maintainers"] = tuple(m.lstrip("@") for m in _texts(data["maintainers"], "maintainers"))
        for name in settings["maintainers"]:
            if not re.fullmatch(r"[A-Za-z0-9-]+(/[A-Za-z0-9_.-]+)?", name):
                raise _fail("maintainers", name, "a login or an org/team")
    for name in ("close", "issue_forms", "conflicts"):
        if name in data:
            settings[name] = _bool(data[name], name)
    if "trusted_bots" in data:
        settings["trusted_bots"] = frozenset(_texts(data["trusted_bots"], "trusted_bots"))
    if "new_account_days" in data:
        settings["new_account_days"] = _count(data["new_account_days"], "new_account_days")
    if data.get("signing", "auto") != "auto":
        if not isinstance(data["signing"], bool):
            raise _fail("signing", data["signing"], "auto, true, or false")
        settings["signing"] = data["signing"]
    if (template := part("template", ("sections",))) is not None:
        settings["template"] = _sections(template.get("sections") or [])
    if (size := part("size", _names(Size))) is not None:
        settings["size"] = _size(size)
    if (linked := part("linked_issues", _names(Linked))) is not None:
        settings["linked_issues"] = Linked(**{k: _bool(v, f"linked_issues.{k}") for k, v in linked.items()})
    if (stale := part("stale", _names(Stale))) is not None:
        settings["stale"] = Stale(**_numbers(Stale, stale, "stale", 1))
    if (restarts := part("restarts", _names(Restarts))) is not None:
        settings["restarts"] = _restarts(restarts)
    if (commands := part("commands", _names(Commands))) is not None:
        settings["commands"] = _commands(commands)
    if "labels" in data:
        labels = _table(data["labels"], "labels", _names(Labels))
        settings["labels"] = Labels(**{k: _text(v, f"labels.{k}") for k, v in labels.items()})
        names = [getattr(settings["labels"], name).casefold() for name in _names(Labels)]
        if len(set(names)) < len(names):
            raise ConfigError("labels: two of them have the same name")

    kinds = {name: _paths(data[name], name) for name in ("fixtures", "docs") if name in data}
    built_in, own = _built_in(data.get("rules")), _own_rules(data)
    return Config(**settings, kinds=Kinds(**kinds),
                  path_rules=tuple(rule for rule in built_in[0] + own[0] if rule.level != OFF),
                  line_rules=tuple(rule for rule in built_in[1] + own[1] if rule.level != OFF))


def guarding(config: Config, path: str) -> Config:
    """`config` when it was read from `path`"""
    return replace(config, path_rules=tuple(
        replace(rule, match=lambda name, match=rule.match: name == path or match(name))
        if rule.key == "bellpull" else rule for rule in config.path_rules))
