"""Bait and auction checks on whole words. python3 -m unittest discover tests"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sea_sales as ss
from fetch_listings import _AUCTION_WORD_RX, detect_fake_listing as fake


class Bait(unittest.TestCase):
    def test_words_that_only_contain_a_place(self):
        for text in ("Vicino ai mezzi di trasporto, ottimo rapporto qualità prezzo", "Collegata all'aeroporto di Linate",
                     "Zona discreta e silenziosa", "A due passi dal porto turistico", "Fermata M3 Porto di Mare",
                     "Marmo rosa di Portogallo in tutte le stanze"):
            self.assertFalse(fake("Trilocale in Via Savona, Milano", text), text)

    def test_streets_named_after_places(self):
        for title in ("Bilocale piazza Tirana 12, Giambellino, Milano", "Bilocale in Via Pietro Marocco, 10, Milano",
                      "Bilocale in Via Creta 6", "Bilocale in Largo Porto di Classe, 8, Milano"):
            self.assertFalse(fake(title, "In via Marocco, a pochi passi da Piazza Tirana"), title)

    def test_an_agency_with_offices_abroad(self):
        self.assertFalse(fake("Trilocale in Via Brera, Milano", "Elegante trilocale. " * 20 + "LYON • PARIS • DUBAI • PORTO-VECCHIO"))
        self.assertFalse(fake("Trilocale in Via Brera, Milano", "PARIS • DUBAI • CANNES"))

    def test_real_bait(self):
        self.assertTrue(fake("Appartamento a Dubai Marina con piscina", ""))
        self.assertTrue(fake("Bilocale Durres fronte spiaggia", ""))
        self.assertTrue(fake("Trilocale, Milano", "Investi in Albania: appartamento nuovo a Saranda"))
        self.assertTrue(fake("Trilocale, Milano", "Splendido attico con vista mare"))
        self.assertTrue(fake("INVESTI SUBITO OCCASIONE UNICA", ""))
        self.assertFalse(fake("INVESTI SUBITO OCCASIONE UNICA", "", caps=False))

    def test_the_sea_is_real_in_la_maddalena(self):
        self.assertFalse(fake("Trilocale, La Maddalena", "Attico con vista mare sul porto", "la_maddalena"))


class Lifted(unittest.TestCase):
    def test_hidden_only_while_the_reason_stands(self):
        import scoring
        row = {"id": "1", "excluded": True, "excluded_reason": "Fake / foreign-property bait listing", "is_fake": False}
        self.assertFalse(scoring._apply_exclusion_gates(row))
        self.assertFalse(row.get("excluded") or row.get("_excluded"))
        row = {"id": "1", "excluded": True, "excluded_reason": "old", "is_auction": True}
        self.assertTrue(scoring._apply_exclusion_gates(row))
        self.assertIn("Auction", row["_excluded_reason"])
        row = {"id": "1", "excluded": True, "excluded_reason": scoring.PHOTO_ELSEWHERE_REASON}
        scoring._apply_exclusion_gates(row)
        self.assertTrue(row["excluded"])          # the photo step decides that one
        row = {"id": "1", "excluded": True, "excluded_reason": "gone from the site", "is_stale": True}
        scoring._apply_exclusion_gates(row)
        self.assertTrue(row["excluded"])


class Auctions(unittest.TestCase):
    def test_whole_word(self):
        self.assertIsNone(_AUCTION_WORD_RX.search("bilocale viale regina margherita, guastalla, milano"))
        self.assertIsNone(_AUCTION_WORD_RX.search("trilocale via panfilo castaldi, milano"))
        self.assertTrue(_AUCTION_WORD_RX.search("appartamento all'asta piazza vetra, milano"))

    def test_the_same_flat_without_the_word(self):
        a = dict(address="Via Don Vico, 10, La Maddalena", price=169_200, sqm=90)
        rows = [{**a, "id": "1", "is_auction": True}, {**a, "id": "2", "sqm": 93, "address": "Via Don Vico"},
                {**a, "id": "3", "price": 170_000}, {**a, "id": "4", "sqm": 60}, {**a, "id": "5", "address": "Via Roma"}]
        self.assertEqual(ss.undeclared_auctions(rows), 1)
        self.assertEqual([r["id"] for r in rows if r.get("is_auction")], ["1", "2"])
        self.assertEqual(ss.undeclared_auctions(rows), 1)          # the same on every rescore
        self.assertEqual(ss.undeclared_auctions(rows[1:]), 0)      # the declared one has gone
        self.assertFalse(rows[1]["is_auction"])


if __name__ == "__main__":
    unittest.main()
