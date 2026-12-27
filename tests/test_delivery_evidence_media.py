import unittest
from copy import deepcopy

from delivery_evidence import media_gaps


class MediaGapsTests(unittest.TestCase):
    def test_all_literal_true(self):
        checks = dict(auth=True, traversal=True, manifest=True, ranges=True, memory=True)
        self.assertEqual(media_gaps(checks), [])

    def test_missing_checks_in_fixed_order(self):
        self.assertEqual(media_gaps({}), ["auth", "traversal", "manifest", "ranges", "memory"])
        self.assertEqual(media_gaps({"ranges": True, "auth": True}), ["traversal", "manifest", "memory"])

    def test_false_and_none_are_gaps_and_extra_keys_are_ignored(self):
        checks = dict(memory=None, extra=False, ranges=True, manifest=False, traversal=True, auth=False)
        self.assertEqual(media_gaps(checks), ["auth", "manifest", "memory"])

    def test_non_booleans_are_gaps_and_input_is_unchanged(self):
        checks = dict(memory=["ok"], ranges={}, manifest="true", traversal=1, auth=True)
        before = deepcopy(list(checks.items()))
        self.assertEqual(media_gaps(checks), ["traversal", "manifest", "ranges", "memory"])
        self.assertEqual(list(checks.items()), before)
