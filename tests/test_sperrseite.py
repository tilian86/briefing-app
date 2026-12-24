"""24.12.2026: Sperrseiten (zeit.de & Co.) duerfen nicht als Artikel durchgehen."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import feedly_fetch as ff  # noqa: E402

FUELL = "Der Gemeinderat hat am Dienstag über die neue Satzung beraten und sie beschlossen. "


class Sperrseite(unittest.TestCase):
    def test_zeit_sperrseite_trotz_laenge(self):
        t = ("Ihre Anfrage wurde blockiert.\n\nWir schützen unsere Inhalte vor unbefugten und automatisierten "
             "Zugriffen. " + "Als normaler Besucher sind Sie hier versehentlich gelandet. " * 50)
        self.assertGreater(len(t.split()), ff.VOLLTEXT_AB_WOERTERN)
        self.assertIn("sperrt", ff._detect_paywall_teaser(t, "https://www.zeit.de/x"))

    def test_cloudflare(self):
        self.assertTrue(ff._sperrseite("example.com\nVerify you are human by completing the action below."))
        self.assertTrue(ff._sperrseite("Access Denied\nYou don’t have permission to access this page."))

    def test_artikel_bleiben_artikel(self):
        self.assertIsNone(ff._detect_paywall_teaser(FUELL * 40))
        # Artikel, der das Thema erst im Verlauf erwaehnt
        self.assertIsNone(ff._detect_paywall_teaser(FUELL * 40 + "„Ihre Anfrage wurde blockiert“, las er dort. " + FUELL * 5))
        # langer Artikel mit dem Zitat im Vorspann
        self.assertIsNone(ff._detect_paywall_teaser("Verify you are human: Wie Captchas nerven. " + FUELL * 70))


if __name__ == "__main__":
    unittest.main()
