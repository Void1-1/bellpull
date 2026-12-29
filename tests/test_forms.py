"""What descriptions and issues are found to be missing"""

from __future__ import annotations

import pytest

from bellpull.forms import PR_HEADING, headings, issue_problems, match_form, norm, template_problems

from helpers import CFG, FILLED, FIXTURES, FORMS, TEMPLATE, rendered

SECTIONS = ("What this changes", "Why", "How it was verified")
SOURCE_SECTION = "If this adds or changes a source"


def problems_of(body: str, paths: list[str]) -> list[str]:
    return template_problems(body, paths, CFG.template or (), (TEMPLATE,))


def test_the_required_sections_are_headings_of_the_template():
    sections = headings(TEMPLATE, PR_HEADING)
    for name in (*SECTIONS, SOURCE_SECTION):
        assert norm(name) in sections


def test_the_template_left_unfilled_is_reported_section_by_section():
    problems = problems_of(TEMPLATE, ["youpdated/importers.py"])
    assert problems == [f"**{name}** is empty." for name in SECTIONS]


def test_a_filled_template_passes():
    assert problems_of(FILLED, ["youpdated/importers.py"]) == []


def test_a_description_written_without_the_template_misses_every_section():
    body = "Fixes #135\n\nI added `Cargo.toml` import support with unit tests.\n\nVerified with `pytest`."
    assert problems_of(body, []) == [f"**{name}** is missing." for name in SECTIONS]
    assert problems_of("<!-- only a comment -->\n", []) == ["The description is empty."]


def test_a_retyped_heading_at_another_level_still_counts():
    body = FILLED.replace("## Why", "### why:")
    assert problems_of(body, []) == []


def test_a_source_change_needs_the_source_checklist():
    problems = problems_of(FILLED, ["youpdated/sources/cargo.py"])
    assert len(problems) == 1 and SOURCE_SECTION in problems[0]

    ticked = FILLED + f"\n## {SOURCE_SECTION}\n\n- [x] `uid` is stable\n- [ ] `key` is stable\n"
    assert problems_of(ticked, ["youpdated/sources/cargo.py"]) == []


def test_every_issue_form_is_loaded():
    files = {p.stem for p in (FIXTURES / "ISSUE_TEMPLATE").glob("*.yml")} - {"config"}
    assert len(FORMS) == len(files)
    assert all(form.fields for form in FORMS)


@pytest.mark.parametrize("form", FORMS, ids=lambda f: f.name)
def test_an_issue_from_each_form_is_matched_to_it_and_passes(form):
    body = rendered(form)
    assert match_form(body, FORMS) == form
    assert issue_problems(body, form) == []


@pytest.mark.parametrize("form", FORMS, ids=lambda f: f.name)
def test_an_empty_required_field_is_reported(form):
    field = next(f for f in form.fields if f.required and f.kind != "checkboxes")
    body = rendered(form, skip=field.label)
    assert issue_problems(body, form) == [f"**{field.label}** is empty."]


def test_an_empty_rendered_field_counts_as_empty():
    form = next(f for f in FORMS if f.name == "Command line bug")
    body = rendered(form).replace("### Output\n\nsomething", "### Output\n\n```text\n\n```")
    assert issue_problems(body, form) == ["**Output** is empty."]


def test_required_boxes_have_to_be_ticked():
    form = next(f for f in FORMS if f.name == "Command line bug")
    problems = issue_problems(rendered(form, unticked=True), form)
    assert len(problems) == 2 and all("isn't ticked" in p for p in problems)


def test_an_issue_sent_without_a_form_matches_none():
    assert match_form("Your app is great, check out my site!", FORMS) is None
    assert match_form("### Hello\n\nworld", FORMS) is None
