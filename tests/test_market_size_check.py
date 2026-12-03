import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))
import market_size_check as msc


class TestMarketSizeCheck(unittest.TestCase):
    def test_tam_suspicious_fails_overall(self):
        res = msc.check("TAM: $6T\nSAM: $100B\nSOM: $1B", web_search=False)
        self.assertIn("tam_suspicious", res["flags"])
        self.assertFalse(res["passed"])

    def test_som_unrealistic_fails_overall(self):
        res = msc.check("TAM: $50B\nSAM: $10B\nSOM: $3B", web_search=False)
        self.assertIn("som_unrealistic", res["flags"])
        self.assertFalse(res["passed"])

    def test_plausible_market_passes(self):
        res = msc.check("TAM: $50B\nSAM: $10B\nSOM: $500M", web_search=False)
        self.assertEqual(res["flags"], [])
        self.assertTrue(res["passed"])


if __name__ == "__main__":
    unittest.main()
