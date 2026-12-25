"""Streets named after towns, and the thin gaps between the city's zones.
python3 -m unittest discover tests"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import omi_lookup
from fetch_listings import detect_misrepresented_address
from fetch_subito import other_town


def away(text: str) -> bool:
    return detect_misrepresented_address("Bilocale, Milano", text)[0]


class Titles(unittest.TestCase):
    def test_streets_are_in_milan(self):
        for title in ("Trilocale in Viale Monza 50", "Bilocale in Corso Magenta 32", "Bilocale in Via Corsico 9",
                      "Bilocale in Via Francesco Arese 18", "Bilocale in Via Marco d'Agrate 34", "Bilocale in Via Melzo",
                      "Appartamento in Marco d Agrate", "Bilocale in Via Pinamonte da Vimercate 2", "Trilocale in Via Legnano",
                      "Bilocale in Via Sesto San Giovanni 31", "BILOCALE LUMINOSO, ACCOGLIENTE ,MILANO VIALE MONZA",
                      "Bilocale zona Magenta", "Appartamento zona baggio-cesano boscone"):
            self.assertIsNone(other_town(title), title)

    def test_towns(self):
        self.assertEqual(other_town("Bilocale in centro Vimercate"), "Vimercate")
        self.assertEqual(other_town("Bilocale Trezzano sul Naviglio piano alto"), "Trezzano Sul Naviglio")
        self.assertEqual(other_town("Trilocale a Monza, vicino al parco"), "Monza")


class Descriptions(unittest.TestCase):
    def test_not_another_town(self):
        for text in ("In Corso Magenta, a pochi passi da Cadorna", "MAGENTA - CADORNA - CASTELLO Corso Magenta",
                     "Appartamento Elegante in Affitto a Magenta, Milano", "Trilocale in Via Brisa, 3 zona Magenta",
                     "L'affiliato Fondocasa C.so Magenta propone", "VIA CORSICO (Darsena - Porta Genova)",
                     "La nostra società opera nel settore immobiliare", "Stabile di fine anni 40, ad opera dell'arch. Martinenghi",
                     "casa e opera d'arte", "Ben collegata anche a San Siro e Rho Fiera",
                     "IMMOBILIARE PENTAGONO DI BUCCINASCO VIA EMILIA 7 PROPONE IN MILANO",
                     "Riceviamo nei nostri uffici ad Abbiategrasso, Rosate, Assago, Milano e Pavia",
                     "via Sesto San Giovanni 31, in stabile signorile"):
            self.assertFalse(away(text), text)

    def test_distances_inside_the_city(self):
        for text in ("In via Candiani, a circa 4 km dal centro di Milano", "a soli 7 km dall'Aeroporto di Milano Linate",
                     "dista solo 10 km dal centro di Milano", "a 3,8 km da Porta Romana Metro Station",
                     "a 5 km da Milano Centrale", "a 2 km da Milano"):
            self.assertFalse(away(text), text)

    def test_another_town(self):
        for text in ("Ad Assago proponiamo bilocale", "A Novate Milanese, alle porte della città", "Nel comune di Opera, trilocale",
                     "Appartamento vicino allo IEO, Noverasco di Opera (Milano)", "Opera (MI) - via Dante, bilocale",
                     "Trilocale a soli 8 km da Milano", "Bilocale a 5,5 km circa da Milano"):
            self.assertTrue(away(text), text)


class Pins(unittest.TestCase):
    def test_gaps_between_the_zones_are_milan(self):
        for lat, lng in ((45.456787, 9.205284), (45.486081, 9.214822), (45.458, 9.177)):
            self.assertFalse(omi_lookup.outside_city(lat, lng), (lat, lng))

    def test_outside(self):
        for lat, lng in ((45.51457, 9.28773), (45.5488, 9.2316), (45.4181, 9.0839)):
            self.assertTrue(omi_lookup.outside_city(lat, lng), (lat, lng))

    def test_no_zones_no_verdict(self):
        self.assertFalse(omi_lookup.outside_city(45.4568, 9.2053, "nowhere"))


if __name__ == "__main__":
    unittest.main()
