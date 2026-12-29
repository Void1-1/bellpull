"""A repository's settings and what they change"""

from __future__ import annotations

import re

import pytest

from bellpull.config import Commands, Config, ConfigError, Labels, Restarts, Section, Size, guarding, parse
from bellpull.review import review_files

from helpers import ROOT, added, settings


def review(cfg: Config, *files: dict, lines: int = 10) -> dict[str, str]:
    return {f.key: f.level for f in review_files(list(files), cfg, lines=lines, count=len(files))}


def test_the_documented_defaults_are_the_defaults():
    documented = parse((ROOT / "templates" / "config.yml").read_text(encoding="utf-8"))
    for name in Config.__dataclass_fields__:
        if name not in ("path_rules", "line_rules"):
            assert getattr(documented, name) == getattr(Config(), name), name
    for name in ("path_rules", "line_rules"):
        assert [(r.key, r.level) for r in getattr(documented, name)] == [(r.key, r.level) for r in getattr(Config(), name)]


def test_every_setting_is_documented():
    text = (ROOT / "templates" / "config.yml").read_text(encoding="utf-8")
    from bellpull.config import TOP_LEVEL, Linked, Stale
    from bellpull.rules import LINE_RULES, PATH_RULES
    names = [*TOP_LEVEL, *(rule.key for rule in (*PATH_RULES, *LINE_RULES))]
    for part in (Size, Linked, Stale, Restarts, Commands, Labels, Section):
        names += part.__dataclass_fields__
    assert [name for name in names if f"{name}:" not in text] == []


def test_settings_change_only_what_they_name():
    cfg = settings("size:\n  flag_lines: 10\nlabels:\n  stale: inactive\nstale:\n  quiet_days: 90\n")
    assert cfg.size and (cfg.size.flag_lines, cfg.size.close_lines) == (10, Size.close_lines)
    assert (cfg.labels.stale, cfg.labels.on_hold) == ("inactive", "on hold")
    assert cfg.stale and (cfg.stale.quiet_days, cfg.stale.answer_days) == (90, 7)


@pytest.mark.parametrize("name", ["template", "size", "linked_issues", "stale", "restarts", "commands"])
def test_false_turns_a_part_off_and_true_leaves_it_as_it_was(name):
    assert getattr(settings(f"{name}: false"), name) is None
    assert getattr(settings(f"{name}: true"), name) == getattr(Config(), name)


@pytest.mark.parametrize("text, says", [
    ("stael: false", "did you mean 'stale'?"),
    ("stale:\n  days: 3", "there's no setting 'days', expected one of quiet_days, answer_days"),
    ("stale:\n  quiet_days: soon", "stale.quiet_days: 'soon' isn't a whole number from 1 up"),
    ("stale:\n  quiet_days: true", "stale.quiet_days: True isn't a whole number"),
    ("close: maybe", "close: 'maybe' isn't true or false"),
    ("signing: always", "signing: 'always' isn't auto, true, or false"),
    ("maintainers: ['bad!login']", "maintainers: 'bad!login' isn't a login or an org/team"),
    ("rules:\n  workflow: loud", "rules.workflow: 'loud' isn't close or flag or off"),
    ("rules:\n  worklfow: flag", "did you mean 'workflow'?"),
    ("rules:\n  telemetry: { reason: phones home }", "rules.telemetry: this rule is off unless it has a level"),
    ("rules:\n  blob: { match: ['*'] }", "rules.blob: there's no setting 'match'"),
    ("size:\n  flag_lines: 9000", "flag_lines (9000) should be at most close_lines (5000)"),
    ("docs: ['*.{md,rst}']", "has braces, which aren't supported"),
    ("docs: ['./docs/**']", "should be a path from the root"),
    ("docs: ['!docs/**']", "should be a path from the root"),
    ("template:\n  sections: Why", "template.sections: 'Why' isn't a list"),
    ("template:\n  sections: [{ paths: ['x'] }]", "template.sections, number 1, heading: None isn't text"),
    ("path_rules: [{ key: a, reason: b }]", "path_rules, 'a', match: None isn't a list"),
    ("path_rules: [{ key: workflow, match: ['x'], reason: b }]", "there's already a rule 'workflow'"),
    ("line_rules: [{ key: a, pattern: '(', reason: b }]", "line_rules, 'a', pattern: '(' isn't a regular expression"),
    ("line_rules: [{ key: a, pattern: x, reason: b, level: off }]", "level: 'off' isn't close or flag"),
    ("restarts:\n  pull_request: [0, 600]", "restarts.pull_request: 600 isn't a whole number from 0 to 350"),
    ("restarts:\n  runners: []", "restarts.runners: [] isn't any, or a list"),
    ("commands: { clear: author }", "commands.clear: 'author' isn't maintainers or off"),
    ("commands: { restart: author }", "commands.restart: 'author' isn't maintainers or off"),
    ("commands: { check: anyone }", "commands.check: 'anyone' isn't author or maintainers or off"),
    ("commands: { chekc: off }", "did you mean 'check'?"),
    ("labels:\n  stale: on hold", "two of them have the same name"),
    ("- close", "it isn't valid YAML"),
])
def test_a_mistake_is_named(text, says):
    with pytest.raises(ConfigError) as error:
        settings(text)
    assert says in str(error.value)


@pytest.mark.parametrize("text", ["", "close: true", "version: 2", "version: true", "version: '1'"])
def test_the_version_is_required(text):
    with pytest.raises(ConfigError, match="version"):
        parse(text)


def test_built_in_rules_can_be_changed_or_turned_off():
    files = (added(".github/workflows/x.yml", "on: push"), added("package.json", "{}"), added("a.py", "import sentry_sdk"))
    assert review(settings(), *files) == {"workflow:.github/workflows/x.yml": "close", "packaging:package.json": "flag"}
    cfg = settings("rules:\n  workflow: flag\n  packaging: off\n  telemetry: { level: close, reason: phones home. }")
    assert review(cfg, *files) == {"workflow:.github/workflows/x.yml": "flag", "telemetry:a.py": "close"}
    [finding] = [f for f in review_files([files[2]], cfg, lines=1, count=1)]
    assert finding.text == "`a.py` (line 1) phones home."
    cfg = settings("rules:\n  packaging: { match: ['web/**'] }")
    assert review(cfg, files[1], added("web/a.js", "")) == {"packaging:web/a.js": "flag"}


def test_a_repositorys_own_rules():
    cfg = settings("""
path_rules:
  - { key: schema, match: ["db/**/*.sql"], level: close, reason: changes the database }
line_rules:
  - { key: http, pattern: 'fetch\\(', match: ["src/**"], except: ["src/http.ts"], reason: skips the client }
  - { key: todo, pattern: fixme, ignore_case: true, reason: leaves something unfinished }
""")
    assert review(cfg, added("db/a/b.sql", ""), added("db/c.sql", ""), added("a.sql", "")) == {
        "schema:db/a/b.sql": "close", "schema:db/c.sql": "close"}
    assert review(cfg, added("src/a.ts", "fetch(x)"), added("src/http.ts", "fetch(x)"), added("b.ts", "fetch(x)")) == {
        "http:src/a.ts": "flag"}
    assert review(cfg, added("b.ts", "// FIXME")) == {"todo:b.ts": "flag"}


def test_a_change_to_the_settings_is_caught_wherever_they_are():
    moved = added("ci/bot.yml", "close: false")
    assert review(settings(), added(".github/bellpull.yml", "")) == {"bellpull:.github/bellpull.yml": "close"}
    assert review(settings(), moved) == {}
    cfg = guarding(settings(), "ci/bot.yml")
    assert review(cfg, moved, added(".github/bellpull.yml", "")) == {
        "bellpull:ci/bot.yml": "close", "bellpull:.github/bellpull.yml": "close"}


@pytest.mark.parametrize("path, key", [
    ("package.json", "packaging"), ("crates/a/Cargo.toml", "packaging"), ("requirements-dev.txt", "packaging"),
    ("go.mod", "packaging"), ("app/build.gradle.kts", "packaging"), ("crates/a/build.rs", "startup"),
    (".npmrc", "startup"), (".cargo/config.toml", "startup"), ("setup.py", "startup"), (".gitmodules", "submodule"),
    ("renovate.json", "automation"), (".github/dependabot.yml", "automation"),
])
def test_files_that_matter_in_other_languages(path, key):
    assert review(settings(), added(path, "x")) == {f"{key}:{path}": "flag"}


def test_a_command_npm_runs_at_install():
    file = added("web/package.json", '  "postinstall": "node x.js",')
    assert review(settings("rules: { packaging: off }"), file) == {"install-script:web/package.json": "flag"}


def test_lockfiles_dont_count_towards_the_size():
    lock = {"filename": "web/package-lock.json", "status": "modified", "changes": 9000, "patch": "@@ -1 +1 @@\n+x"}
    small = added("web/a.js", "x")
    assert review(settings(), lock, small, lines=9001) == {}
    assert review(settings("size: { ignore: [] }"), lock, small, lines=9001) == {"size-close": "close"}
    [finding] = review_files([lock, small], settings(), lines=9000 + 1501, count=2)
    assert finding.text == "It's large: 1,501 lines across 1 file, not counting generated files."
    del lock["patch"]
    assert review(settings(), lock, small, lines=9001) == {"unscanned:web/package-lock.json": "flag"}


def test_the_settings_in_the_readme_work():
    blocks = re.findall(r"```yaml\n(version: 1\n.*?)```", (ROOT / "README.md").read_text(encoding="utf-8"), re.DOTALL)
    assert len(blocks) == 3
    strict, small, own = map(parse, blocks)
    assert strict.close and strict.template and len(strict.template) == 3
    assert small.template is None and small.size is None and small.stale and small.stale.quiet_days == 60
    assert review(own, added("src/a.py", 'db.execute(f"select {x}")')) == {"raw-sql:src/a.py": "flag"}
