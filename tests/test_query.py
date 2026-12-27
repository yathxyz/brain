"""brain's search language (brain_query): what a query becomes."""

import brain_query


def test_a_tag_is_folded_as_it_is_stored():
    assert brain_query.fold("ＰＲＶ") == "prv" and brain_query.fold("Cafe\u0301") == "caf\u00e9"
    assert brain_query.parse("tag:ＰＲＶ")[1] == [["prv"]]
    assert brain_query.as_tag("Two words, a:b") == "two_words_a_b" and brain_query.as_tag("+\u200b") == ""

import pytest

TEXT, NOT_TEXT = brain_query.TEXT, brain_query.NOT_TEXT
IN_EITHER = brain_query.IN_EITHER


def parse(text):
    clause, params, words, kinds = brain_query.parse(text)
    for shown, sql in (("TEXT", TEXT), ("NOT_TEXT", NOT_TEXT), ("SOME", IN_EITHER[TEXT]), ("NOT_SOME", IN_EITHER[NOT_TEXT])):
        clause = clause.replace(sql, shown)
    return clause, params, words, kinds


def test_words_are_one_full_text_search():
    assert parse('growth cone "axon guidance" -dish') == (
        "TEXT", ['growth cone "axon guidance" -dish'] * 2, 'growth cone "axon guidance" -dish', False)


def test_tags_and_kinds_are_exact_and_lower_case():
    assert parse("tag:Home") == ("n.tags @> %s::text[]", [["home"]], "", False)
    assert parse("KIND:Task") == ("n.kind = %s", ["task"], "", True)
    assert parse("*") == ("true", [], "", False)


def test_and_binds_tighter_than_or():
    assert parse("tag:a tag:b or tag:c") == (
        "((n.tags @> %s::text[] AND n.tags @> %s::text[]) OR n.tags @> %s::text[])", [["a"], ["b"], ["c"]], "", False)
    assert parse("tag:a and (tag:b or tag:c)")[0] == \
        "(n.tags @> %s::text[] AND (n.tags @> %s::text[] OR n.tags @> %s::text[]))"
    assert parse("tag:a AND tag:b")[0] == parse("tag:a tag:b")[0]


def test_words_around_a_tag_are_searched_and_ranked_together():
    clause, params, words, _ = parse("milk tag:home eggs")
    assert clause == "(TEXT AND n.tags @> %s::text[] AND TEXT)"
    assert params == ["milk", "milk", ["home"], "eggs", "eggs"] and words == "milk eggs"
    assert parse("milk or eggs")[2] == "milk or eggs"


def test_not_takes_one_thing_and_its_words_rank_nothing():
    assert parse("not tag:a") == ("(NOT n.tags @> %s::text[])", [["a"]], "", False)
    assert parse("-tag:a") == parse("not tag:a")
    assert parse("not milk eggs") == ("(NOT_TEXT AND TEXT)", ["milk", "milk", "eggs", "eggs"], "eggs", False)
    assert parse("not (tag:a or milk)")[0] == "(NOT (n.tags @> %s::text[] OR SOME))"
    assert parse("not not tag:a")[0] == "(NOT (NOT n.tags @> %s::text[]))"


@pytest.mark.parametrize("text,tokens", [
    ("server - outage -- now", ["server", "outage", "now"]), ("--force", ["force"]), ("well-known", ["well-known"]),
    ('27" -samsung', ["27", "-samsung"]), ('27"-inch', ["27", "inch"]), ('-27"x', ['-"27 x"']), ('"', []),
    ("a or, b", ["a", ",", "b"]), ("or-gate oracle", ["or-gate", "oracle"]), ("R&-D |-x !or y", ["R", "D", "x", "y"]),
    ("-(a b)", ["not", "(", "a", "b", ")"]), ("-(", ["not", "("]), ("f-(a)", ["f-", "(", "a", ")"]),
    ("“growth cone” -„old one“", ['"growth cone"', '-"old one"']), ("cafe\u0301", ["caf\u00e9"]),
    ("a" + " " * 100_000, ["a"]),
])
def test_words_are_handed_on_as_words(text, tokens):
    assert brain_query.tokens(text) == tokens


def test_a_quoted_tag_is_that_tag():
    assert parse('-tag:"done"') == parse("not tag:done")
    for text in ('tag:"two words"', 'tag:""', 'kind:"a'):
        with pytest.raises(brain_query.Invalid, match="without quotes"):
            brain_query.parse(text)


@pytest.mark.parametrize("prefix", brain_query.PREFIXES)
def test_a_prefix_without_a_value_is_refused(prefix):
    """As a word it would exclude next to nothing: `-tag:` would find, and `brain tag` change, nearly every record."""
    for text in (f"{prefix}:", f"-{prefix}:", f"not {prefix.upper()}:", f"a or -{prefix}:", f"-({prefix}:)"):
        with pytest.raises(brain_query.Invalid, match="takes one word"):
            brain_query.parse(text)
    assert parse(f'"{prefix}:"')[0] == "TEXT"
    for text in (f"https://example.org/a?b=1&{prefix}:", f"https://example.org/a?b=1&{prefix}:c"):
        assert parse(text)[0] == "TEXT"


def test_only_a_kind_that_is_asked_for_counts():
    assert [parse(text)[3] for text in ("kind:a", "-kind:a", "not not kind:a", "b or kind:a")] == [True, False, True, True]


def test_a_colon_that_is_no_prefix_is_a_word():
    for text in ("10:30", "tags:", "https://example.org/a"):
        quoted = f'"{text}"'  # else full text would take it apart, and a `-` would exclude its first half alone
        assert parse(text) == ("TEXT", [quoted, quoted], quoted, False), text


def test_a_value_is_bound_and_never_spliced():
    clause, params, _, _ = parse("tag:x'-- kind:a;b")
    assert "x'" not in clause and ";" not in clause and params == [["x'--"], "a;b"]


@pytest.mark.parametrize("text,message", [
    ("", "empty"), ("   ", "empty"), ("()", "holds nothing"), ("a or", "both sides"), ("or a", "both sides"),
    ("and a", "both sides"), ("a and", "both sides"), ("a and or b", "both sides"), ("not", "after it"),
    ("a not", "after it"), ("(a", "left open"), ("a)", "has no"),
])
def test_what_cannot_be_read_says_why(text, message):
    with pytest.raises(brain_query.Invalid, match=message):
        brain_query.parse(text)


def test_a_sentence_is_read_without_the_operators_that_join_nothing():
    assert brain_query.prose("is it worth it or not") == "is it worth it"
    for text in ("get more milk or eggs", "not milk", "bread milk or", "or", "", None, 7, "get more milk tag:a or",
                 "(get more milk or", 'get more "milk or" or', "get more -milk or"):
        assert brain_query.prose(text) == text


def test_not_after_a_helping_verb_excludes_nothing():
    assert brain_query.prose("the server does not boot") == "the server does boot"
    for text in ("docker not compose", "not milk", "is not milk tag:a", "does (not boot)"):
        assert brain_query.prose(text) == text


def test_the_loose_words_of_a_query():
    assert brain_query.loose('growth "axon guidance" -dish tag:a not cone (milk or eggs)') == ["growth", "milk", "eggs"]
