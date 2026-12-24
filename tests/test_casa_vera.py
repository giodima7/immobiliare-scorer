"""The "casa vera" verdict against the user's own verdicts, and the ways it
turned good flats away. Run after any change to the rules or the rubric:

    python3 -m unittest discover -s tests
"""
import json
import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import photo_eval as pe                                                    # noqa: E402
from scoring import (HOME_KEYS, _home_points, _photo_features, casa_vera,   # noqa: E402
                     compute_effective_rent, home_answers)

# Casa.it 54633207 as it was read on 2026-12-24: grade 8, and "no".
VIA_ADIGE = {
    "living": {"kitchen": "apart", "size": "normal", "floor": "other", "windows": "big"},
    "entrance": False, "wardrobes": "large", "grade": 8, "red_flags": [],
    "tags": ["recently_renovated", "new_bathroom", "new_kitchen", "big_windows", "quiet_courtyard",
             "air_conditioning", "modern_furniture", "big_bedroom"]}
VIA_ADIGE_AD = {"description": "Il secondo bagno è finestrato e dispone di un ampio box doccia. "
                               "La pavimentazione di tutti gli ambienti è realizzata in resina Kerakoll."}


def reading(**k):
    living = {**VIA_ADIGE["living"], **k.pop("living", {})}
    return {**VIA_ADIGE, "living": living, **k}


class CasaVera(unittest.TestCase):
    def test_via_adige(self):
        self.assertEqual(_photo_features(VIA_ADIGE, l=VIA_ADIGE_AD)["casa_vera"], "yes")
        self.assertNotEqual(casa_vera(VIA_ADIGE), "no")                    # even without the ad's text

    def test_a_good_grade_is_never_refused_on_points(self):
        worst = reading(living={"floor": "marble", "windows": "narrow"}, wardrobes="none", bathroom_window=False)
        self.assertLess(_home_points(worst), 0)
        self.assertEqual(casa_vera(worst), "almost")
        self.assertEqual(casa_vera({**worst, "grade": 7.5}), "no")

    def test_the_users_reasons_still_refuse(self):
        for r in (reading(living={"kitchen": "in_living"}, grade=9), reading(living={"size": "small"}, grade=9),
                  reading(red_flags=["no_living_room"], grade=9), reading(red_flags=["damp"], grade=9)):
            self.assertEqual(casa_vera(home_answers(r, VIA_ADIGE_AD)), "no")

    def test_answers_have_a_key_of_their_own(self):
        """Never from the tags alone: the list stops at 8."""
        prompt = pe.PROMPT.read_text()
        for k in HOME_KEYS:
            self.assertIn(k, pe.FIELDS)
            self.assertIn(f'"{k}":', prompt)
        self.assertIn('"resin"', prompt)

    def test_bathroom_window(self):
        w = lambda r, text="": home_answers(r, {"description": text})["bathroom_window"]
        self.assertIs(w(reading(bathroom_window=False), "bagno finestrato"), False)   # the reading first
        self.assertIs(w(reading(tags=["windowless_bathroom"]), "bagno finestrato"), False)
        self.assertIs(w(reading(tags=["bathroom_window"])), True)
        self.assertIs(w(VIA_ADIGE, "ampio bagno con finestra"), True)
        self.assertIsNone(w(VIA_ADIGE, "bagno cieco con aspirazione"))
        self.assertIsNone(w(VIA_ADIGE, "bagno non finestrato"))
        self.assertIsNone(w(VIA_ADIGE, "cucina finestrata"))

    def test_the_users_verdicts(self):
        """Readings the user judged. A new disagreement fails: fix the rules,
        or add it here with the reason."""
        known = {
            "id_35692503",   # they: no, sofa facing the kitchen — Sonnet read the kitchen "apart"
            "ca_55354179",   # they: yes for the spaces — Sonnet graded it 5.5
        }
        judged = json.loads((Path(__file__).parent / "casa_vera_verdicts.json").read_text())
        for k, e in pe.load_feedback().items():                            # and the ones given since
            if e.get("casa_vera") and (e.get("sonnet") or {}).get("living"):
                judged[k] = {"verdict": e["casa_vera"], "reading": e["sonnet"]}
        self.assertGreaterEqual(len(judged), 8)
        off = {k for k, e in judged.items() if casa_vera(home_answers(e["reading"])) != e["verdict"]}
        self.assertLessEqual(off, known)


    def test_kitchen_at_the_far_end_is_almost_at_best(self):
        monte_nero = {"living": {"kitchen": "far_end", "size": "normal", "floor": "parquet", "windows": "big"},
                      "wardrobes": "large", "grade": 7, "red_flags": ["rooms_not_shown"]}      # Immobiliare 134663967
        self.assertEqual(casa_vera(monte_nero), "almost")
        self.assertEqual(casa_vera(reading(living={"kitchen": "far_end", "size": "generous", "floor": "parquet"}, grade=9)), "almost")
        self.assertEqual(casa_vera(reading(living={"kitchen": "far_end", "size": "small"}, grade=9)), "no")
        self.assertIn('"far_end"', pe.PROMPT.read_text())


class SecondLook(unittest.TestCase):
    def test_contradiction_is_read_again_once(self):
        r = reading(living={"kitchen": "in_living"}, bathroom_window=True)
        self.assertTrue(pe.second_look(r))
        self.assertTrue(pe.outdated({**r, "rubric": pe.RUBRIC_VERSION}))
        self.assertFalse(pe.second_look({**r, "looks": 2, "rubric": 8}))
        self.assertFalse(pe.second_look({**r, "grade": 7, "rubric": 8}))
        self.assertTrue(pe.second_look({**r, "grade": 7, "rubric": 7}))                # "far_end" wasn't an answer yet
        self.assertFalse(pe.second_look({**r, "by_user": True}))

    def test_missing_answer_that_would_lift_the_verdict(self):
        self.assertTrue(pe.second_look(VIA_ADIGE))
        self.assertFalse(pe.second_look({**VIA_ADIGE, "bathroom_window": None}))       # asked already
        self.assertFalse(pe.second_look(reading(grade=5)))                             # would stay a "no"


class Fees(unittest.TestCase):
    def test_fees_as_stated_up_to_half_the_rent(self):
        cost = lambda rent, fees: compute_effective_rent({"rent_mo": rent, "spese_condominiali": fees})["effective_rent_mo"]
        self.assertEqual(cost(1800, 600), 2400)
        self.assertEqual(cost(1000, 150), 1150)
        self.assertEqual(cost(1950, 3600), 1950 * 1.15)                     # a yearly figure


if __name__ == "__main__":
    unittest.main()
