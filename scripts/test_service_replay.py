import gzip
from pathlib import Path
from statistics import mean
import tempfile
import unittest

from service_replay import capacity_series, cheap
from service_score import bounds


class ReplayTests(unittest.TestCase):
    def test_completion_windows_preserve_work_and_normalize(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            row = dict(rate=60, goodput=12, completions=4, warm_s=5, duration_s=25,
                       max_haproxy_backend_queue=1, cpu_cores=dict(wp1=.75, wp2=.75))
            # Arrival time is deliberately in a different window from completion.
            with gzip.open(folder/"stair-1.tsv.gz", "wt") as stream:
                for end in (5_000_000, 5_000_001, 10_000_000, 10_000_001, 30_000_000, 30_000_001):
                    stream.write(f"0 {end-1234} 1234 1 200\n")
                stream.write("0 13000000 1000 0 503\n")
            profile = capacity_series(folder, [[row]], 50)
            self.assertEqual(profile["raw"], [.4, .2, 0., 0., .2])
            self.assertAlmostEqual(mean(profile["rates"]), 50)
            self.assertFalse(profile["fallback"])
            self.assertTrue(capacity_series(folder, [[dict(row, rate=30)]], 50)["fallback"])

    def test_hybrid_only_uses_contiguous_passes(self):
        def point(r, valid=True):
            return dict(rate=r, p95_us=31000 if valid else 2e6, goodput=r, success=1.)
        legs = [[point(r) for r in (10,20,30,40)], [point(10),point(20),point(30,False),point(40)]]
        self.assertEqual(cheap("hybrid", 15, 50, legs)["goodput"], 15)
        self.assertIsNone(cheap("hybrid", 35, 50, legs))
        self.assertAlmostEqual(cheap("capacity", 55, 50, legs)["success"], 50/55)
        self.assertEqual(cheap("capacity", 55, 50, legs)["p95_us"], 6280000)

    def test_pair_bounds_count_hosts(self):
        self.assertEqual(bounds(range(7)), [0,6])
        self.assertEqual(bounds(range(14)), [2,11])
        self.assertIsNone(bounds(range(4)))
