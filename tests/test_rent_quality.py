"""Buying against renting a flat of the same quality:

    python3 -m unittest discover -s tests
"""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sales_scan as ss                                                    # noqa: E402

HERE = {"latitude": 45.45, "longitude": 9.18, "sqm": 70, "rooms": 3}


class RentQuality(unittest.TestCase):
    def setUp(self):
        rentals = [{**HERE, "id": str(i), "rent_mo": 1400, "spese_condominiali": 140, "effective_rent_mo": 1540}
                   for i in range(20)]
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".json")
        json.dump(rentals, self.tmp)
        self.tmp.flush()
        self.was, ss.RENTALS_PATH = ss.RENTALS_PATH, Path(self.tmp.name)

    def tearDown(self):
        ss.RENTALS_PATH = self.was
        self.tmp.close()

    def rent(self, **k):
        s = {**HERE, "id": "s", "price": 400000, **k}
        self.assertEqual(ss.estimate_rents([s]), 1)
        return s

    def test_a_better_flat_rents_for_more(self):
        by_grade = [self.rent(photo_grade=g, condition="ristrutturato")["estimated_rent_mo"] for g in (5, 7, 8.5)]
        self.assertEqual(by_grade, sorted(set(by_grade)))
        self.assertLess(self.rent(photo_grade=7, condition="buono")["estimated_rent_mo"], by_grade[1])

    def test_fees_dont_follow_the_quality(self):
        self.assertEqual(self.rent(photo_grade=8, condition="ristrutturato")["estimated_rent_mo"],
                         round((1400 * 1.09 + 140) / 10) * 10)

    def test_the_card_can_read_the_basis(self):
        js = (Path(ss.__file__).parent / "dashboard/assets/sales.js").read_text()
        rx = re.compile(re.search(r"/(;q=.*?)/\.exec", js).group(1))
        for k, want in (({"photo_grade": 8}, ("+9", "photos")), ({"photo_grade": 5, "condition": "buono"}, ("-10", "photos")),
                        ({"condition": "buono"}, ("-7", "stated"))):
            self.assertEqual(rx.search(self.rent(**k)["estimated_rent_method"]).groups(), want)


if __name__ == "__main__":
    unittest.main()
