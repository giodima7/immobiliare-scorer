"""La Maddalena's flats for sale (sea_sales.py). python3 -m unittest discover tests"""
import copy
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sea_sales as ss

TODAY = date.today()


def flat(**k):
    return {"id": "1", "source": "sale", "city": "la_maddalena", "price": 200_000, "sqm": 70, "ask_psqm": 2857,
            "rooms": 3, "title": "Trilocale via Giuseppe Garibaldi, La Maddalena",
            "address": "Via Giuseppe Garibaldi", "latitude": 41.2135, "longitude": 9.4080, **k}


class Limits(unittest.TestCase):
    CFG = {"max_price": 300_000, "min_sqm": 45}

    def test_price_and_size(self):
        self.assertTrue(ss.keep(flat(), self.CFG))
        self.assertTrue(ss.keep(flat(price=300_000, sqm=45), self.CFG))
        self.assertFalse(ss.keep(flat(price=300_001), self.CFG))
        self.assertFalse(ss.keep(flat(sqm=44), self.CFG))
        self.assertTrue(ss.keep(flat(sqm=None), self.CFG))        # size not stated: the page may say
        self.assertFalse(ss.keep(flat(price=None), self.CFG))

    def test_a_timeshare_is_not_a_flat(self):
        self.assertFalse(ss.keep(flat(description="Vendesi multiproprietà, seconda settimana di agosto"), self.CFG))
        self.assertTrue(ss.keep(flat(description="Trilocale di proprietà con terrazza"), self.CFG))


class Place(unittest.TestCase):
    def test_town_beach_and_neither(self):
        self.assertEqual(ss.location_score(200, 200), 100)
        self.assertEqual(ss.location_score(300, 5000), 50)
        self.assertEqual(ss.location_score(3000, 3000), 0)
        self.assertGreater(ss.location_score(600, 1200), ss.location_score(1500, 1200))

    def test_streets(self):
        self.assertEqual(ss.street_of(flat(address="Via Giuseppe Garibaldi, 12, La Maddalena SS")),
                         ss.street_of(flat()))
        self.assertIsNone(ss.street_of(flat(address="La Maddalena")))
        for address in ("Via Giuseppe Garibaldi s.n.c, Centro Storico - Cala Gavetta, La Maddalena",
                        "Traversa di Via Giuseppe Garibaldi, Punta Tegge, La Maddalena"):
            self.assertEqual(ss.street_of(flat(address=address)), ss.street_of(flat()), address)

    def test_placed_by_another_listing_on_the_street(self):
        rows = [flat(), flat(id="id_2", source="idealista_sale", latitude=None, longitude=None)]
        self.assertEqual(ss.place(rows), 1)
        self.assertEqual((rows[1]["latitude"], rows[1]["geo_precision"]), (41.2135, "street"))

    def test_beaches_are_on_the_two_islands(self):
        from fetch_listings import is_outside_city_bbox
        s = ss.sea()
        self.assertGreater(len(s["beaches"]), 40)
        self.assertFalse(is_outside_city_bbox(s["port"]["lat"], s["port"]["lng"], ss.CITY))
        self.assertTrue(is_outside_city_bbox(41.1812, 9.3856, ss.CITY))       # Palau, across the water
        self.assertFalse(is_outside_city_bbox(41.2575, 9.4290, ss.CITY))      # Porto Massimo


class Sweep(unittest.TestCase):
    def merge(self, old, fresh, complete=True, seen=None):
        return ss.merge(copy.deepcopy(old), copy.deepcopy(fresh), "sale", complete, {} if seen is None else seen)

    def test_new_drop_and_gone(self):
        old = [flat(id="1", last_seen_date=str(TODAY - timedelta(days=1)), first_seen_date="2026-12-01"),
               flat(id="2", last_seen_date=str(TODAY - timedelta(days=1)), missed_sweeps=1),
               flat(id="3", last_seen_date="2026-05-16"),
               flat(id="id_4", source="idealista_sale", last_seen_date=str(TODAY - timedelta(days=1)))]
        rows, n, new = self.merge(old, [flat(id="1", price=180_000), flat(id="9")], seen={"1": {}})
        by = {r["id"]: r for r in rows}
        self.assertEqual((by["1"]["previous_price"], by["1"]["price"]), (200_000, 180_000))
        self.assertEqual(new, ["9"])
        self.assertTrue(by["2"]["is_stale"])                      # missed twice
        self.assertNotIn("3", by)                                 # not seen since May
        self.assertFalse(by["id_4"].get("missed_sweeps"))         # the other site's: untouched
        self.assertEqual(by["9"]["city"], "la_maddalena")

    def test_an_unfinished_sweep_hides_nothing(self):
        old = [flat(id="2", last_seen_date=str(TODAY), missed_sweeps=1)]
        rows, _, _ = self.merge(old, [], complete=False)
        self.assertFalse(rows[0].get("is_stale"))


class Photos(unittest.TestCase):
    READ = {"red_flags": ["not_in_city", "attic"], "living": {"where": "own_room"}, "grade": 8, "deal_check": "confirms",
            "confidence": "high", "features": {"floors": "tiles"}, "tags": [], "via_twin": True}

    def test_the_sea_does_not_hide_a_flat(self):
        import scoring
        here, milan = flat(score_total=70), flat(score_total=70)
        scoring.apply_photo_verdict(here, {"1": ss.sea_reading(self.READ)}, 69)
        scoring.apply_photo_verdict(milan, {"1": self.READ}, 69)
        self.assertFalse(here.get("_excluded"))
        self.assertTrue(milan.get("_excluded"))
        self.assertEqual(here["photo_grade"], 8)
        self.assertNotIn("casa_vera", here["photo_features"])

    def test_every_flat_there_is_read_with_the_note(self):
        import photo_eval as pe
        l = flat(score_total=20)
        self.assertTrue(pe.is_top(l, 75))
        self.assertFalse(pe.is_top({**l, "city": "milano"}, 75))
        self.assertIn("Sardinia", pe.context(l)["area"])
        self.assertEqual(pe.context({**l, "city": "milano", "neighbourhood": "Crocetta"})["area"], "Crocetta")


class Idealista(unittest.TestCase):
    def test_the_town_page(self):
        import subprocess
        code = ("import fetch_idealista as f; m = f.build_idealista_url(1, None, 450000, 0, 0, mode='sale'); "
                "f._apply_city('la_maddalena'); "
                "print(m, f.build_idealista_url(2, None, 300000, 0, 0, mode='sale'), "
                "f._extract_neighbourhood('Via Barbagia, Moneta, La Maddalena'))")
        out = subprocess.run([sys.executable, "-c", code], cwd=ss.BASE_DIR, capture_output=True, text=True).stdout
        self.assertIn("/vendita-case/milano-milano/con-prezzo_450000/", out)
        self.assertIn("/vendita-case/la-maddalena-sassari/con-prezzo_300000/lista-2.htm", out)
        self.assertIn("Moneta", out)


if __name__ == "__main__":
    unittest.main()
