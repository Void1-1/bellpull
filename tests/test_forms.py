"""What descriptions and issues are found to be missing"""

from __future__ import annotations

import time

import pytest

from bellpull.config import Section
from bellpull.forms import PR_HEADING, headings, issue_problems, match_form, norm, strip_comments, template_problems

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


CHANGES, TESTED = "What this changes", "How it was tested"
BOTH = f"**{CHANGES}** is empty.", f"**{TESTED}** is empty."


def missing(body: str, *required: str | Section) -> list[str]:
    sections = [Section(item) if isinstance(item, str) else item for item in required or (CHANGES, TESTED)]
    return template_problems(body, [], sections)


@pytest.mark.parametrize("under", [
    "### Added\n\n- a list",
    "\n#### Added\n- a list\n\n### Removed\n",
    "### Import\n\n#### Cargo\n\nReads `Cargo.toml`.",
    "### Added\n\n### Removed\n\n- a list",
])
def test_what_is_under_a_subheading_fills_the_section(under):
    assert missing(f"## {CHANGES}\n{under}\n\n## {TESTED}\n\nRan it") == []
    assert missing(f"## {CHANGES}\n\nMore\n\n## {TESTED}\n{under}") == []


@pytest.mark.parametrize("under", ["", "### Added", "### Added\n\n#### Import\n\n### Removed\n", "##### Added",
                                   "### Added\n\n<!-- what's new -->\n\n- [ ] a box"])
def test_empty_subheadings_do_not_fill_a_section(under):
    assert missing(f"## {CHANGES}\n\n{under}\n\n## {TESTED}\n\n{under}") == list(BOTH)


@pytest.mark.parametrize("first, second", [("#", "##"), ("#", "####"), ("##", "##"), ("###", "#")])
def test_the_next_required_section_never_fills_the_one_before(first, second):
    assert missing(f"{first} {CHANGES}\n\n{second} {TESTED}\n\nRan it") == [BOTH[0]]
    assert missing(f"{first} {CHANGES}\n\nMore\n\n{second} {TESTED}\n") == [BOTH[1]]
    assert missing(f"{first} {CHANGES}\n\nMore\n\n{second} {TESTED}\n\nRan it") == []


def test_a_heading_that_is_not_below_a_section_ends_it():
    assert missing(f"## {CHANGES}\n\n## Notes\n\nNone\n\n## {TESTED}\n\n# Notes\n\nNone") == list(BOTH)


def test_required_sections_are_found_inside_one_another():
    required = "Testing", "Unit tests", "By hand"
    body = "## Testing\n\nBoth ways\n\n### Unit tests\n\n`pytest`\n\n#### By hand\n\nOpened it"
    assert missing(body, *required) == []
    assert missing(body.replace("Both ways", ""), *required) == ["**Testing** is empty."]
    assert missing(body.replace("`pytest`", ""), *required) == ["**Unit tests** is empty."]
    assert missing(body.replace("#### By hand", ""), *required) == ["**By hand** is missing."]


def test_boxes_count_under_a_subheading_and_after_a_comment_in_code():
    source = Section("Source", ticked=True)
    assert missing("## Source\n\n### Checks\n\n- [x] `uid` is stable", source) == []
    assert missing("## Source\n\n```sh\n# run it twice\nyoupdated\n```\n\n- [x] `uid` is stable", source) == []
    assert len(missing("## Source\n\n### Checks\n\n- [ ] `uid` is stable", source)) == 1


def test_a_comment_hides_the_sections_it_spans():
    body = f"## Notes\n\nNone\n\n<!--\n## {CHANGES}\n\nMore\n-->\n\n## {TESTED}\n\nRan it"
    assert missing(body) == [f"**{CHANGES}** is missing."]


@pytest.mark.parametrize("text", ["Takes out the `<!--` marker", "Takes out the <!-- marker", "Reads <!-- as text\nnow"])
@pytest.mark.parametrize("gap", ["\n", "\n\n"])
def test_a_comment_marker_in_a_sentence_hides_nothing_below_it(text, gap):
    """GitHub only shows it as text, as a comment inside a paragraph can't go on past it"""
    hint = "<!-- Say what you ran -->"
    assert missing(f"## {CHANGES}\n{text}{gap}## {TESTED}\n{hint}\nRan it") == []
    assert missing(f"## {CHANGES}\n{text}{gap}## {TESTED}\n{hint}\n") == [BOTH[1]]


def test_a_comment_in_a_sentence_is_no_text():
    assert missing(f"## {CHANGES}\n\n- [ ] a box <!-- tick\nit -->\n\n## {TESTED}\n\nRan it") == [BOTH[0]]


@pytest.mark.parametrize("unit", ["<!--", "<!--\n", "x <!-- ", "x <!--\ny", "x <!--" + " " * 50 + "\r\n"])
def test_a_text_full_of_comment_markers_is_read_quickly(unit):
    body = (unit * 65000)[:65000]
    start = time.process_time()
    assert strip_comments(body) == body
    assert strip_comments(f"x {body}\n\n-->").startswith("x ")
    assert time.process_time() - start < 2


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


BUG = next(form for form in FORMS if form.name == "Command line bug")
WRITTEN = [field for field in BUG.fields if field.required and field.kind != "checkboxes"]


def answered(**answers: str) -> str:
    """An issue with `first` or `last` as the answer to its first or last required field"""
    body = rendered(BUG)
    for which, answer in answers.items():
        label = WRITTEN[0 if which == "first" else -1].label
        body = body.replace(f"### {label}\n\nsomething", f"### {label}\n\n{answer}")
    return body


@pytest.mark.parametrize("level", ["#", "##", "###", "####"])
def test_an_answer_can_start_with_a_heading(level):
    body = answered(first=f"{level} Expected\n\nAn update\n\n{level} Got\n\nNothing", last=f"{level} Log\n\nNone")
    assert match_form(body, FORMS) == BUG
    assert issue_problems(body, BUG) == []


@pytest.mark.parametrize("answer", ["### Expected", "### Expected\n\n### Got\n", "### Expected\n\n_No response_",
                                    "<!-- nothing -->", "<!--\n### Expected\n-->"])
def test_empty_headings_and_comments_are_no_answer(answer):
    assert issue_problems(answered(first=answer), BUG) == [f"**{WRITTEN[0].label}** is empty."]


@pytest.mark.parametrize("start", ["It printed <!-- and stopped", "<!-- is all it printed", "```html\n<!--\n```"])
@pytest.mark.parametrize("end", ["and then -->", "-->"])
def test_a_comment_can_not_span_fields(start, end):
    body = answered(first=start, last=end)
    assert match_form(body, FORMS) == BUG
    assert issue_problems(body, BUG) == []


def test_code_in_an_answer_is_not_read_as_headings():
    assert issue_problems(answered(first="```text\n### Error\n```", last="```sh\n# only a comment\n```"), BUG) == []


def test_code_left_open_in_an_answer_does_not_reach_the_next():
    body = answered(first="```sh\nyoupdated", last="### Log")
    assert issue_problems(body, BUG) == [f"**{WRITTEN[-1].label}** is empty."]
