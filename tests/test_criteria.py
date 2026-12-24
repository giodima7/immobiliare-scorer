"""Which flats count as the user's (focus_areas.json):

    python3 -m unittest discover -s tests
"""
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import focus_areas as fa                                                   # noqa: E402
import listing_details as ld                                               # noqa: E402
import scoring                                                             # noqa: E402

ago = lambda days: (date.today() - timedelta(days=days)).isoformat()
FLAT = {"id": "1", "source": "immobiliare", "address": "Via Friuli", "latitude": 45.4559, "longitude": 9.2146,
        "sqm": 60, "floor_n": 2, "rent_mo": 1500}
HOME = {"grade": 8, "living": {"kitchen": "apart", "size": "generous", "floor": "parquet", "windows": "big"}}


class Distance(unittest.TestCase):
    def test_solari_ends_at_twenty_minutes(self):
        near = {**FLAT, "neighbourhood": "Solari", "latitude": 45.456, "longitude": 9.1655}
        self.assertEqual(fa.tier(near), "B")
        for lat, lon in ((45.45437, 9.154077), (45.4509, 9.1554)):         # Piazza Napoli, Viale Troya
            far = {**near, "latitude": lat, "longitude": lon}
            self.assertGreater(fa.walk(far)[0], 20)
            self.assertIsNone(fa.tier(far))
            self.assertFalse(fa.fits_criteria(far))

    def test_no_position_goes_by_the_name(self):
        self.assertEqual(fa.tier({"neighbourhood": "Solari"}), "B")


class OldAds(unittest.TestCase):
    def test_two_years(self):
        self.assertTrue(fa.fits_criteria({**FLAT, "published_date": ago(700)}))
        self.assertTrue(fa.fits_criteria(FLAT))                            # no date stated
        self.assertFalse(fa.fits_criteria({**FLAT, "published_date": ago(760)}))

    def copies(self, *rows):
        ld.stamp_dup_groups(list(rows), list(rows), {"group_of": {id(r): 0 for r in rows}})
        return [bool(fa.old_ad(r)) for r in rows]

    def test_a_copy_without_a_date_takes_its_twins(self):
        idealista = {**FLAT, "id": "id_2", "source": "idealista"}
        self.assertEqual(self.copies({**FLAT, "published_date": ago(900)}, idealista), [True, True])

    def test_a_flat_advertised_again_is_not_old(self):
        self.assertEqual(self.copies({**FLAT, "published_date": ago(900)}, {**FLAT, "id": "3", "published_date": ago(20)}),
                         [False, False])
        self.assertEqual(self.copies({**FLAT, "published_date": ago(900)},
                                     {**FLAT, "id": "3", "published_date": ago(20), "is_stale": True}), [True, False])

    def test_the_verdict_carries_the_date(self):
        f = scoring._photo_features(HOME, False, {**FLAT, "published_date": ago(900)})
        self.assertEqual((f["casa_vera"], f["old_ad"]), ("yes", ago(900)))
        self.assertNotIn("old_ad", scoring._photo_features(HOME, False, {**FLAT, "published_date": ago(100)}))


if __name__ == "__main__":
    unittest.main()
