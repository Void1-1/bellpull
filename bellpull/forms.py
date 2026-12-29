"""Compares pr descriptions with templates and issue forms"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import yaml

from .config import Section


# A line that asks the bot for something, see commands.py
COMMAND = re.compile(r"^ {0,3}/bellpull(?:[ \t]+(.*))?$", re.IGNORECASE | re.MULTILINE)


def strip_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)


def norm(heading: str) -> str:
    return re.sub(r"\s+", " ", heading.replace("*", "")).strip().rstrip(":").casefold()


# Any heading level
PR_HEADING = r"^#{1,4}\s+(.+?)\s*#*\s*$"
FORM_HEADING = r"^###\s+(.+?)\s*$"


def headings(text: str, pattern: str) -> dict[str, str]:
    """Normalized heading -> the text under it, for headings matching `pattern`"""
    sections: dict[str, str] = {}
    current: str | None = None
    lines: list[str] = []
    for line in strip_comments(text).split("\n"):
        match = re.match(pattern, line)
        if match:
            if current is not None:
                sections.setdefault(current, "\n".join(lines))
            current, lines = norm(match.group(1)), []
        elif current is not None:
            lines.append(line)
    if current is not None:
        sections.setdefault(current, "\n".join(lines))
    return sections


_UNCHECKED = re.compile(r"^\s*[-*]\s+\[ \]")
_CHECKED = re.compile(r"^\s*[-*]\s+\[[xX]\]")


def _filled(text: str) -> bool:
    return any(line.strip() and not _UNCHECKED.match(line) for line in text.split("\n"))


def _words(text: str) -> list[str]:
    return strip_comments(text).split()


def template_problems(body: str, paths: list[str], sections: Sequence[Section],
                      templates: Sequence[str] = ()) -> list[str]:
    """What a PR's description is missing. `paths` are the files it changes, and `templates` the repository's"""
    body = COMMAND.sub("", body.replace("\r\n", "\n"))
    if not _words(body):
        return ["The description is empty."]
    if not sections:
        unfilled = any(_words(body) == _words(template) for template in templates)
        return ["Nothing in the template has been filled in yet."] if unfilled else []
    written = headings(body, PR_HEADING)
    problems = []
    for section in sections:
        name, text = section.heading, written.get(norm(section.heading))
        if section.paths and not any(section.paths.match(path) for path in paths):
            continue
        if section.ticked:
            if text is None or not any(_CHECKED.match(line) for line in text.split("\n")):
                applies = f"It changes files that **{name}** applies to" if section.paths else f"**{name}** applies"
                problems.append(f"{applies}: tick what you've checked.")
        elif text is None:
            problems.append(f"**{name}** is missing.")
        elif not _filled(text):
            problems.append(f"**{name}** is empty.")
    return problems


@dataclass(frozen=True)
class Field:
    label: str
    kind: str
    required: bool
    options: tuple[str, ...]


@dataclass(frozen=True)
class Form:
    name: str
    fields: tuple[Field, ...]


def _form(text: str) -> Form | None:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("body"), list) or not data.get("name"):
        return None
    fields = []
    for item in data["body"]:
        attributes = item.get("attributes") or {}
        if item.get("type") == "markdown" or "label" not in attributes:
            continue
        fields.append(Field(
            label=str(attributes["label"]), kind=item["type"],
            required=bool((item.get("validations") or {}).get("required")),
            options=tuple(str(option["label"]) for option in attributes.get("options") or []
                          if isinstance(option, dict) and option.get("required"))))
    return Form(str(data["name"]), tuple(fields))


@dataclass(frozen=True)
class IssueForms:
    forms: tuple[Form, ...] = ()
    # Whether an issue can be written without a form on github
    optional: bool = True


def read_forms(files: Mapping[str, str | None]) -> IssueForms:
    """The forms among the files of .github/ISSUE_TEMPLATE, as name -> text"""
    config: Any = None
    forms = []
    for name, text in sorted(files.items()):
        if name in ("config.yml", "config.yaml"):
            try:
                config = yaml.safe_load(text or "")
            except yaml.YAMLError:
                pass
        elif name.endswith((".yml", ".yaml")) and (form := _form(text or "")):
            forms.append(form)
    # Not from the API's isBlankIssuesEnabled, which is unreliable
    blank = not isinstance(config, dict) or config.get("blank_issues_enabled") is not False
    return IssueForms(tuple(forms), blank or any(name.casefold().endswith(".md") for name in files))


def _answered(text: str) -> bool:
    lines = [line for line in text.split("\n")
             if line.strip() and line.strip() != "_No response_" and not line.strip().startswith("```")]
    return bool(lines)


def match_form(body: str, forms: Sequence[Form]) -> Form | None:
    """The form an issue was written from, (guessed)"""
    present = set(headings(body, FORM_HEADING))
    best, score = None, 0.0
    for form in forms:
        labels = {norm(f.label) for f in form.fields}
        share = len(labels & present) / len(labels) if labels else 0.0
        if share > score:
            best, score = form, share
    return best if score >= 0.5 else None


def issue_problems(body: str, form: Form) -> list[str]:
    sections = headings(body, FORM_HEADING)
    problems = []
    for field in form.fields:
        text = sections.get(norm(field.label))
        if text is None:
            if field.required or field.options:
                problems.append(f"**{field.label}** is missing.")
            continue
        if field.required and not _answered(text):
            problems.append(f"**{field.label}** is empty.")
        ticked = {norm(m.group(1)) for m in re.finditer(r"^\s*[-*]\s+\[[xX]\]\s+(.+)$", text, re.MULTILINE)}
        for option in field.options:
            if norm(option) not in ticked:
                problems.append(f"**{field.label}**: \"{option}\" isn't ticked.")
    return problems


def form_problems(body: str, form: Form | None, issue_forms: IssueForms) -> list[str]:
    """What an issue is missing from `form`, the form it was written from"""
    if form:
        return issue_problems(body, form)
    return [] if issue_forms.optional or not issue_forms.forms else ["It doesn't follow an issue form."]
