"""Protected Markdown in a source is not a step, and in a task is not an edit."""

import pytest

from brain_tasks import replace_checklist, reset_checklist


@pytest.mark.parametrize("example", [
    # Delimiter character, width, indentation and container all matter.
    "````md\r\n```\r\n- [x] code\r\n~~~~\r\n- [X] still code\r\n`````\r\n",
    "- > ~~~\n  > > ~~~\n  > - [X] quoted code\n  > ~~~\n",
    "> - > ```\n>   > - [x] inner code\n>   > ```\n",
    "    - [x] indented\n\t- [ ] tab-indented\n",
    "- parent\n\n      > - [ ] indented in a list\n      - [X] also code\n",
    # Verbatim HTML and comments may contain blank lines and fence delimiters.
    "<PrE class='sample'>\n\n- [x] preformatted\n</pRE>\n",
    "> - <textarea>\n>   ```\n>   - [x] example\n>   </textarea>\n",
    "- > <!-- hidden\n  >\n  > - [X] still hidden\n  > -->\n",
    "<!-- first --> <!-- second\n- [x] in the second comment\n--> <!-- third\n- [x] in the third\n-->\n",
    "<?example\n- [x] instruction\n?>\n",
    "<![CDATA[\n- [x] CDATA\n]]>\n",
    # Generic HTML blocks end at a blank line, not at a closing tag.
    "<div class='note'>\n</div>\n- [ ] still HTML\n\n",
    "- parent\n  > <widget data-note='a > b'>\n  > - [x] custom tag\n  >\n",
    # After a heading (unlike prose) a standalone inline tag opens an HTML block.
    "paragraph with a `\n   ### Heading with a ` ###\n<span>\n- [x] ATX example\n\n",
    "Heading\n====\n<widget>\n- [x] setext example\n\n",
    "> Heading\n> --\n> <em>\n> - [x] quoted setext example\n> \n",
    # An apparent closing fence in a new container is actually an opener.
    "- > ```\n  > - [x] first block\n  ```\n  - [x] second block\n  ```\n",
    "> - ```\n>   - [X] list code\n> ```\n> - [x] quote code\n> ```\n",
    "- > > <!--\n  > > - [x] hidden\n  > <pre>\n  > - [X] different block\n  > </pre>\n",
    "Inside ``a code span:\n2. [X] still code ` here``\n",
])
def test_protected_examples_in_both_source_and_task(example):
    body = example + "- [X] real step"
    assert replace_checklist("", body) == "- [ ] real step"
    assert replace_checklist(body, "1. [x] fresh") == example + "- [ ] fresh"
    assert replace_checklist(body, "no steps") == example
    assert reset_checklist(body) == example + "- [ ] real step"


@pytest.mark.parametrize("example", [
    "  ~~~~not closed\r\n- [x] inside\r\n",
    "  <PRE>\n\n- [x] inside",
    "  <div>\n- [x] inside",
    "  <!--\n\n- [x] inside",
    "  prose <!-- open\n- [x] inside",
])
def test_insert_outside_unclosed_task_block(example):
    updated = replace_checklist(example, "- [x] first")
    assert example in updated
    assert replace_checklist("", updated) == "- [ ] first"
    assert replace_checklist(updated, "- [x] first") == updated
    corrected = replace_checklist(updated, "- [ ] corrected")
    assert example in corrected and "first" not in corrected
    assert replace_checklist("", corrected) == "- [ ] corrected"


def test_steps_resume_at_container_boundaries_without_terminator():
    body = ("- parent\n  > <pre>\n  > - [x] hidden\n  - [X] in parent\n"
            "> <!--\n> - [x] hidden too\n> > - [X] not a new quote inside comment\n"
            "> -->\n> - > - [ ] deeply nested\n- [x] outside")
    assert replace_checklist("", body) == "- [ ] in parent\n- [ ] deeply nested\n- [ ] outside"


def test_numbered_item_must_start_at_one_to_interrupt_a_paragraph():
    body = ("Instructions\n2. [x] example\n1. [X] first\n2. [x] second\n\n"
            "> Quoted prose\n> 3) [X] quoted example\n>\n> 3) [X] quoted step")
    assert replace_checklist("", body) == "- [ ] first\n- [ ] second\n- [ ] quoted step"
    assert reset_checklist(body) == (
        "Instructions\n2. [x] example\n1. [ ] first\n2. [ ] second\n\n"
        "> Quoted prose\n> 3) [X] quoted example\n>\n> 3) [ ] quoted step")


@pytest.mark.parametrize("quote", ["'", '"'])
def test_comment_openers_in_html_attributes_are_literal(quote):
    tag = f"<span title={quote}<!--{quote}>x</span>"
    body = (f"{tag}\n- [X] keep {tag} <!-- omit -->end\n"
            f"<!-- closed --> {tag}\n> - [x] after comment")
    assert replace_checklist("- [X] old", body) == f"- [ ] keep {tag} end\n- [ ] after comment"
    assert reset_checklist(body) == (
        f"{tag}\n- [ ] keep {tag} <!-- omit -->end\n"
        f"<!-- closed --> {tag}\n> - [ ] after comment")


def test_inline_or_closed_html_does_not_hide_later_steps():
    body = ("An inline <pre> in prose.\n<em>\n- [x] after prose\n"
            "<!-- closed -->\n- [x] after comment\n"
            "<pre>closed</pre>\n- [x] after pre")
    assert replace_checklist("", body) == "- [ ] after prose\n- [ ] after comment\n- [ ] after pre"


def test_inline_comment_protects_examples_but_literal_openers_do_not():
    example = ("prose <!-- hidden\n- [x] private\n-->\n"
               "> quoted prose <!-- hidden too\n> - [x] private too\n> -->\n"
               "Code `<!--`, an escape \\<!--, and a <!-- closed --> comment.\n")
    assert replace_checklist("", example + "- [x] real") == "- [ ] real"
    assert replace_checklist(example + "- [X] old", "- [x] new") == example + "- [ ] new"


def test_replacement_does_not_rejoin_an_earlier_unclosed_quoted_fence():
    body = "> ```\n- [X] old\n\n  ```\n  - [x] protected"
    updated = replace_checklist(body, "- [x] new")
    assert "- [x] protected" in updated and "old" not in updated
    assert replace_checklist("", updated) == "- [ ] new"
    assert replace_checklist(updated, "- [x] new") == updated


def test_source_step_omits_comment_text_but_reset_preserves_its_bytes():
    note = ("- [X] ship <!-- internal ticket -->now `<!-- literal -->`\\<!--escaped -->\r\n"
            "- [x] audit<!-- confidential\r\n- [x] secret example\r\n--> not step text\r\n"
            "- [X] end <!-- one -->and<!-- two --> done")
    assert replace_checklist("", note) == (
        "- [ ] ship now `<!-- literal -->`\\<!--escaped -->\n- [ ] audit\n- [ ] end and done")
    assert reset_checklist(note) == note.replace("[X]", "[ ]").replace("[x] audit", "[ ] audit")


def test_replacing_a_step_does_not_uncomment_the_rest_of_its_block():
    example = "<!-- task annotation\r\n- [x] not a step\r\n-->\r\n"
    updated = replace_checklist("- [X] obsolete " + example, "- [X] new")
    assert example in updated and "obsolete" not in updated
    assert replace_checklist("", updated) == "- [ ] new"
    assert replace_checklist(updated, "- [X] new") == updated


def test_inserting_before_a_custom_tag_keeps_it_a_block():
    # A standalone custom tag cannot interrupt the new item's paragraph.
    example = "<widget>\n- [x] example"
    updated = replace_checklist(example, "- [x] real")
    assert updated == "- [ ] real\n\n" + example
    assert replace_checklist(updated, "- [x] real") == updated
