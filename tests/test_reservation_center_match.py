"""Centres whose names contain one another ("WORD Radom", "WORD Radom M/E
Grójec") must not be taken for each other, run as page scripts in Node."""
import json
import shutil
import subprocess
import unittest

from info_kierowca_notifier.booking import reservation

SUMMARY = "Podsumowanie wstępnej rezerwacji 01/04/2027 08:00 Egzamin praktyczny "
PARTS = ("Podsumowanie wstępnej rezerwacji", "01/04/2027", "08:00", "Egzamin praktyczny")


@unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
class CenterMatchTests(unittest.TestCase):
    def run_js(self, setup, expression):
        script = f"{setup}\nprocess.stdout.write(JSON.stringify({expression.strip()}));"
        done = subprocess.run(["node", "-"], input=script, capture_output=True,
                              encoding="utf-8", timeout=20, check=True)
        return json.loads(done.stdout)

    def summary(self, center, page):
        setup = f"const document = {{body: {{innerText: {json.dumps(page)}}}}};"
        return self.run_js(setup, reservation.summary_matches_js(center, *PARTS))

    def pick(self, center, options):
        setup = f"""
        const els = {json.dumps(options)}.map(t => ({{innerText: t, offsetWidth: 1, click() {{}}}}));
        const document = {{querySelectorAll: () => els, querySelector: () => null}};
        """
        return self.run_js(setup, reservation.select_word_search_js(center)).get("text")

    def test_the_summary_of_a_branch_is_not_the_main_centre(self):
        self.assertFalse(self.summary("WORD Radom", SUMMARY + "WORD Radom M/E Grójec"))
        self.assertFalse(self.summary("MORD Kraków", SUMMARY + "MORD Kraków/O Kraków"))

    def test_the_right_summary_still_matches(self):
        self.assertTrue(self.summary("WORD Radom", SUMMARY + "WORD  Radom, ul. Sucha 13"))
        self.assertTrue(self.summary("WORD Radom M/E Grójec", SUMMARY + "WORD Radom M/E Grójec"))
        self.assertTrue(self.summary("WORD Radom", SUMMARY + "WORD Radom WORD Radom M/E Grójec"))
        self.assertFalse(self.summary("WORD Radom", "01/04/2027 08:00 WORD Radom"))

    def test_the_search_skips_other_centres_and_empty_items(self):
        options = ["", "WORD Radom M/E Grójec, Grójec", "WORD Radom, Radom"]
        self.assertEqual(self.pick("WORD Radom", options), "WORD Radom, Radom")
        self.assertIsNone(self.pick("WORD Radom", options[:2]))
        self.assertIsNone(self.pick("WORD Radom M/E Grójec", ["WORD Radom"]))

    def test_an_exact_name_wins(self):
        options = ["WORD Radom M/E Grójec", "WORD Radom"]
        for center in options:
            self.assertEqual(self.pick(center, options), center)


if __name__ == "__main__":
    unittest.main()
