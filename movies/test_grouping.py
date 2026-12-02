import time
from collections import namedtuple
from decimal import Decimal
from unittest import TestCase

from movies.services.grouping import diff_ids, group_by, index_by, top_by_average, unique_in_order

Item = namedtuple("Item", "id movie_id playlist_id")


class IndexByTests(TestCase):
    longMessage = False

    def test_01_index_by_key(self):
        """index_by: a "key → the element itself" dictionary"""
        items = [Item(10, 496, 1), Item(11, 510, 1), Item(12, 108, 1)]
        result = index_by(items, key=lambda item: item.movie_id)
        self.assertIsInstance(result, dict, "Expected a dictionary (dict).")
        self.assertEqual(set(result), {496, 510, 108},
                         f"The keys must be movie_id values, got {sorted(result)}. The key is key(item).")
        self.assertIs(result[510], items[1],
                      f"Under key 510 expected the element Item(id=11, …) itself, got {result[510]!r}. "
                      "The value is the whole object, not one of its fields.")

    def test_02_index_by_duplicate(self):
        """index_by: two elements with the same key – ValueError, not a silent overwrite"""
        items = [Item(1, 496, 1), Item(2, 496, 2)]
        with self.assertRaises(ValueError, msg="Two elements with key 496: a dict would silently keep the last one. "
                                               "Check the key before writing."):
            index_by(items, key=lambda item: item.movie_id)

    def test_03_index_by_empty(self):
        """index_by: empty input – empty dictionary"""
        self.assertEqual(index_by([], key=lambda item: item.id), {})


class GroupByTests(TestCase):
    longMessage = False

    def test_04_group_by(self):
        """group_by: every element of a group, in the original order"""
        items = [Item(1, 10, 7), Item(2, 11, 8), Item(3, 12, 7), Item(4, 13, 7)]
        result = group_by(items, key=lambda item: item.playlist_id)
        self.assertEqual(sorted(result), [7, 8])
        self.assertEqual([i.id for i in result[7]], [1, 3, 4],
                         f"Expected elements 1, 3, 4 in order in group 7, got {[i.id for i in result[7]]}. "
                         "It looks like the group list is recreated for every element.")
        self.assertEqual([i.id for i in result[8]], [2])

    def test_05_group_by_is_plain_dict(self):
        """group_by: a plain dict – a missing key raises KeyError instead of giving an empty list"""
        result = group_by([Item(1, 10, 7)], key=lambda item: item.playlist_id)
        self.assertIs(type(result), dict,
                      f"Expected a plain dict, got {type(result).__name__}. defaultdict is handy inside the function, "
                      "but return it as dict(…): otherwise an accidental read creates new keys.")


class UniqueTests(TestCase):
    longMessage = False

    def test_06_unique_keeps_order(self):
        """unique_in_order: repeats removed, the order of first occurrences kept"""
        self.assertEqual(unique_in_order([5, 3, 5, 1, 3, 9]), [5, 3, 1, 9])
        self.assertEqual(unique_in_order("abracadabra"), ["a", "b", "r", "c", "d"])

    def test_07_unique_is_linear(self):
        """unique_in_order: 10,000 distinct values in under 0.5 s (checked against a set, not a list)"""
        values = list(range(10000)) * 2
        start = time.perf_counter()
        result = unique_in_order(values)
        took = time.perf_counter() - start
        self.assertEqual(len(result), 10000)
        self.assertLess(took, 0.5,
                        f"Took {took:.2f} s. \"x in list\" checks elements one by one: 10,000 × 10,000 comparisons. "
                        "\"x in set\" is a single hash lookup. Keep a set of values already seen.")


class DiffTests(TestCase):
    longMessage = False

    def test_08_diff(self):
        """diff_ids: what was added and what was removed, in ascending order"""
        added, removed = diff_ids([496, 510, 108, 7], [510, 3, 108, 900])
        self.assertEqual(added, [3, 900], f"added: expected [3, 900], got {added}. Exactly what was not in old.")
        self.assertEqual(removed, [7, 496],
                         f"removed: expected [7, 496], got {removed}. And sort it: a set has no order.")

    def test_09_diff_lists(self):
        """diff_ids: returns lists, repeats in the input do not break the result"""
        added, removed = diff_ids([1, 1, 2], [2, 2, 3, 3])
        self.assertIsInstance(added, list, "Expected a list, not a set.")
        self.assertEqual((added, removed), ([3], [1]))


class TopTests(TestCase):
    longMessage = False

    def test_10_top_by_average(self):
        """top_by_average: sorted by the average rating, not by the last one"""
        pairs = [("The Mask", 9), ("The Mask", 5), ("Bruce", 8), ("The Truman Show", 10), ("The Truman Show", 8)]
        self.assertEqual(top_by_average(pairs, n=2), ["The Truman Show", "Bruce"],
                         "Averages: The Truman Show 9, Bruce 8, The Mask 7. "
                         "Every rating has to be accumulated, not overwritten.")

    def test_11_top_ties_and_min_count(self):
        """top_by_average: equal averages go alphabetically; min_count drops rarely rated titles"""
        pairs = [("B", 8), ("A", 8), ("C", 10), ("B", 8), ("A", 8)]
        self.assertEqual(top_by_average(pairs, n=3), ["C", "A", "B"],
                         "\"A\" and \"B\" both average 8 – then alphabetically. "
                         "The sort key can be a tuple: (-average, title).")
        self.assertEqual(top_by_average(pairs, n=3, min_count=2), ["A", "B"],
                         "\"C\" was rated only once – with min_count=2 it must not be there.")

    def test_12_top_decimal(self):
        """top_by_average: works with Decimal from the database and with n larger than the number of titles"""
        pairs = [("The Mask", Decimal("7.5")), ("The Mask", Decimal("8.5")), ("Bruce", Decimal("6.0"))]
        self.assertEqual(top_by_average(pairs, n=10), ["The Mask", "Bruce"])