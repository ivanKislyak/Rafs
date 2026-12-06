from django.test import SimpleTestCase

from movies.services.search import (
    TRIGRAM_MIN_QUERY_LENGTH, LAYOUT_WEIGHT, build_text_query, parse_query, parse_query_variant, uses_trigrams,
)
from movies.services.search_text import build_search_title, convert_keyboard_layout, normalize_search_text


class NormalizeSearchTextTests(SimpleTestCase):
    def test_case_diacritics_yo_and_punctuation(self):
        cases = {
            "Léon: The Professional": "leon the professional",
            "Тёмный  РЫЦАРЬ!": "темный рыцарь",
            "Amélie": "amelie",
            "Человек-паук": "человек паук",
            "1+1": "1 1",
            "Straße": "strasse",
            "  ": "",
            None: "",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(normalize_search_text(value), expected)

    def test_short_i_and_ukrainian_letters_survive(self):
        # й is a letter of its own; і stays і, ї loses its dots like ё.
        self.assertEqual(normalize_search_text("Мой герой"), "мой герой")
        self.assertEqual(normalize_search_text("Відьмак"), "відьмак")
        self.assertEqual(normalize_search_text("Їжак"), "іжак")

    def test_search_title_keeps_one_line_per_distinct_name(self):
        title = build_search_title(["Léon", "LEON", "Леон", None, "", "Леон (фильм)"])
        self.assertEqual(title.split("\n"), ["leon", "леон", "леон фильм"])


class KeyboardLayoutTests(SimpleTestCase):
    def test_latin_only_query_is_converted(self):
        self.assertEqual(convert_keyboard_layout("gbkf"), "пила")
        self.assertEqual(convert_keyboard_layout("Vfnhbwf"), "матрица")
        # Keys that hold Russian letters on the punctuation positions.
        self.assertEqual(convert_keyboard_layout("k.,jdm"), "любовь")
        self.assertEqual(convert_keyboard_layout("gbkf 2"), "пила 2")

    def test_cyrillic_digits_only_or_other_symbols_are_left_alone(self):
        for query in ["пила", "gbkf пила", "1994", "", "spider-man", "naïve"]:
            with self.subTest(query=query):
                self.assertIsNone(convert_keyboard_layout(query))

    def test_converted_variant_is_weighted_lower(self):
        variants = parse_query("gbkf")
        self.assertEqual([(v.normalized, w) for v, w in variants], [("gbkf", 1.0), ("пила", LAYOUT_WEIGHT)])
        self.assertLess(LAYOUT_WEIGHT, 1.0)
        self.assertEqual(len(parse_query("пила")), 1)


class QueryParsingTests(SimpleTestCase):
    def test_one_or_two_characters_use_prefix_only(self):
        self.assertEqual(TRIGRAM_MIN_QUERY_LENGTH, 3)
        for query in ["b", "ab", "1+1", "Я"]:
            with self.subTest(query=query):
                self.assertFalse(parse_query_variant(query).use_trigrams)
        self.assertTrue(parse_query_variant("abc").use_trigrams)
        self.assertFalse(uses_trigrams("  "))
        self.assertFalse(uses_trigrams("b"))
        self.assertTrue(uses_trigrams("матрца"))

    def test_trailing_year_is_split_for_the_exact_match(self):
        variant = parse_query_variant("Маска 1994")
        self.assertEqual((variant.title_without_year, variant.year), ("маска", "1994"))
        self.assertIsNone(parse_query_variant("1994").year)
        self.assertIsNone(parse_query_variant("1+1").year)

    def test_empty_query_has_no_variants(self):
        self.assertEqual(parse_query(" ,.! "), [])


class LastWordPrefixTests(SimpleTestCase):
    def tsquery(self, query: str) -> str:
        # repr of a combined SearchQuery lists every raw term, e.g. "SearchQuery(m:*)".
        return repr(build_text_query(parse_query_variant(query).words))

    def test_one_letter_last_word_after_other_words_has_no_prefix(self):
        self.assertNotIn("m:*", self.tsquery("spider m"))
        self.assertIn("ma:*", self.tsquery("spider ma"))

    def test_one_word_query_keeps_its_prefix(self):
        self.assertIn("b:*", self.tsquery("b"))
