import unittest
from unittest.mock import patch
from checkpoint import Checkpoint
from test_why import index, row


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        fake = patch("why.snapshot")
        self.snapshot = fake.start()
        self.addCleanup(fake.stop)
        self.root = row(10, 1)
        self.baseline = row(20, 10)
        self.probe = row(30, 10)
        self.snapshot.return_value = index(self.root, self.baseline)
        self.tracker = Checkpoint(10)

    def test_baseline_and_later_helpers_excluded(self):
        self.snapshot.return_value = index(self.root, self.baseline, self.probe)
        self.assertEqual(self.tracker.mark(), 1)
        self.snapshot.return_value = index(self.root, self.baseline, row(40, 10))
        self.assertEqual(self.tracker.check(5, 5)['state'], 'released')

    def test_retention(self):
        self.snapshot.return_value = index(self.root, self.probe)
        self.tracker.mark()
        self.assertEqual(self.tracker.check(58, 63)['state'], 'waiting')
        self.assertEqual(self.tracker.check(63, 63)['state'], 'over_budget')
        self.snapshot.return_value = index(self.root, row(30, 10, 'b'))
        self.assertEqual(self.tracker.check(64, 63)['state'], 'released')

    def test_empty_observation_is_inconclusive(self):
        self.tracker.mark()
        self.assertEqual(self.tracker.check(6, 5)['state'], 'inconclusive')

    def test_root_replaced(self):
        self.snapshot.return_value = index(row(10, 1, 'b'))
        with self.assertRaises(RuntimeError):
            self.tracker.mark()

    def test_unmarked(self):
        with self.assertRaises(RuntimeError):
            self.tracker.check(1, 5)
