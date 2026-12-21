import unittest
from copy import deepcopy

from delivery_evidence import integrity


class IntegrityTests(unittest.TestCase):
    def test_exact_and_normalized_matches(self):
        master = ("Café", "  First\tline\nsecond line ", "")
        outputs = {
            "exact": master,
            "normalized": ["Cafe\u0301", "First line\u00a0  second\r\nline", " \t"],
        }
        self.assertEqual(integrity(master, outputs), {"exact": None, "normalized": None})

    def test_first_difference_preserves_case_punctuation_and_boundaries(self):
        master = ["Title", "Hello!", "The end."]
        outputs = {
            "case": ["title", "Hello!", "The end."],
            "punctuation": ["Title", "Hello", "Changed"],
            "merged": ["Title", "Hello! The end."],
            "last": ["Title", "Hello!", "The end"],
        }
        self.assertEqual(
            integrity(master, outputs),
            {"case": 0, "punctuation": 1, "merged": 1, "last": 2},
        )

    def test_missing_and_extra_paragraphs_even_when_blank(self):
        outputs = {"empty": [], "short": ["A"], "long": ["A", "", " "]}
        self.assertEqual(integrity(["A", ""], outputs), {"empty": 0, "short": 1, "long": 2})

    def test_empty_master(self):
        with self.assertRaises(ValueError):
            integrity([], {"print": ["A"]})

    def test_empty_outputs(self):
        with self.assertRaises(ValueError):
            integrity(["A"], {})

    def test_preserves_order_and_inputs(self):
        master = [" A ", "B"]
        outputs = {"web": ["A", " B "], "audio": [" A"], "print": ["B", "A"]}
        before = deepcopy((master, list(outputs.items())))
        result = integrity(master, outputs)
        self.assertEqual(list(result.items()), [("web", None), ("audio", 1), ("print", 0)])
        self.assertEqual((master, list(outputs.items())), before)
