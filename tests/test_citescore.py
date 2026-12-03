#!/usr/bin/env python3
"""citescore.py and scotus.score_*: which case a cite is, by points. The fixtures are cites 25-246 (Jouppi v.
Alaska) marked red that were right, and the wrong ones that must stay red, in a small stand-in database.

    python -m pytest tests/test_citescore.py
"""
import sqlite3, sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tribonian import citescore as C, scotus as S          # noqa: E402

CLUSTERS = [  # id, name, short, full, citations, docket, filed, court
    (1, "Cheeseman v. United States", "", "", 0, 1, "2010-11-29", "scotus"),
    (2, "Arizona Free Enterprise Club's Freedom Club PAC v. Bennett", "", "", 1, 2, "2010-11-29", "scotus"),
    (3, "United States v. McFarland", "", "", 6, 3, "2005-05-09", "med"),
    (4, "United States v. $100,348.00 in U.S. Currency", "", "", 1, 4, "2004-01-16", "ca9"),
    (5, "", "", "United States of America v. $100,348.00 in U.S. Currency", 0, 5, "2004-01-16", "ca9"),
    (6, "Jones v. Commonwealth", "", "", 0, 6, "1799-04-22", "va"),
    (7, "Bullock v. Goodall", "", "", 0, 7, "1801-10-14", "va"),
    (8, "Bullock v. Goodall & Clough", "", "", 0, 8, "1801-10-14", "va"),
    (9, "The Slavers. (Sarah.)", "", "", 5, 9, "1865-03-10", "scotus"),
    (10, "The Slavers. (Sarah.)", "", "", 0, 10, "1864-12-15", "scotus"),
    (11, "Ewing v. California", "", "", 900, 11, "2003-03-05", "scotus"),
    (12, "Lockyer v. Andrade", "", "", 800, 12, "2003-03-05", "scotus"),
    (13, "June Medical Services L. L. C. v. Russo", "", "", 109, 13, "2020-06-29", "scotus"),
    (14, "Russo v. June Med. Servs. L.L.C.", "", "", 0, 14, "2020-02-24", "scotus"),
    (15, "Gerardo Serrano v. U.S. Customs and Border", "", "", 3, 15, "2020-09-23", "ca5"),
    (16, "Smith v. Jones", "", "", 10, 16, "2010-06-01", "scotus"),
    (17, "State v. . Manuel", "", "", 0, 17, "1838-12-05", "nc"),       # 20 N.C. in two page numberings
    (18, "State v. Manuel", "", "", 0, 18, "1838-12-15", "nc"),
    (19, "Dodson v. Mock", "", "", 0, 19, "1838-12-15", "nc"),
    (20, "State v. Chandler", "", "", 0, 20, "1850-05-15", "la"),        # CourtListener: "5 La. 489"
    (21, "Chandler v. Spear", "", "", 0, 21, "1850-06-01", "la"),
    (22, "District of Columbia v. Heller", "", "", 9000, 22, "2008-06-26", "scotus"),
]
CITES = [(1, "562", "U.S.", "1060"), (2, "562", "U.S.", "1060"), (3, "369", "F. Supp. 2d", "54"),
         (4, "354", "F.3d", "1110"), (5, "354", "F.3d", "1110"), (6, "5", "Va.", "482"), (6, "1", "Call", "555"),
         (7, "3", "Va.", "44"), (8, "3", "Va.", "39"), (9, "69", "U.S.", "366"), (10, "69", "U.S.", "369"),
         (11, "538", "U.S.", "11"), (12, "538", "U.S.", "63"), (13, "140", "S. Ct.", "2103"), (14, "140", "S. Ct.", "1101"),
         (15, "975", "F.3d", "488"), (16, "562", "U.S.", "1095"), (17, "20", "N.C.", "144"), (18, "20", "N.C.", "20"),
         (19, "20", "N.C.", "146"), (20, "5", "La.", "489"), (22, "554", "U.S.", "570")]


def db():
    con = sqlite3.connect(":memory:")
    con.executescript("CREATE TABLE clusters(id, case_name, case_name_short, case_name_full, citation_count, docket_id, date_filed);"
                      "CREATE TABLE dockets(id, court_id, docket_number, case_name, date_filed);"
                      "CREATE TABLE cites(cluster_id, volume, reporter, page); CREATE TABLE courts(id, citation_string);"
                      "CREATE INDEX clusters_by_date ON clusters(date_filed);")
    con.executemany("INSERT INTO clusters VALUES(?,?,?,?,?,?,?)", [r[:7] for r in CLUSTERS])
    con.executemany("INSERT INTO dockets VALUES(?,?,?,?,?)", [(r[5], r[7], "", r[1], r[6]) for r in CLUSTERS])
    con.executemany("INSERT INTO cites VALUES(?,?,?,?)", CITES)
    con.executemany("INSERT INTO courts VALUES(?,?)", [("med", "D. Me."), ("ca9", "9th Cir."), ("ca5", "5th Cir."),
                                                       ("va", "Va."), ("nc", "N.C."), ("la", "La."), ("scotus", "SCOTUS")])
    return con


def fresh():
    for cache in (S._CINFO, S._OWN, S._BYNAME, S._STARTS, S._VOLDATES, S.FOUND, S._COURTS, S._ONLINE):
        cache.clear()


class Decide(unittest.TestCase):
    """The rule: the best candidate wins with THRESHOLD points and a lead of MARGIN; else red, with the reason."""

    def cand(self, name, *keys):
        c = C.Cand(name, name)
        for k in keys:
            c.add(k, *(("x",) * C.POINTS[k][1].count("%s")))
        return c

    def test_threshold_and_margin(self):
        self.assertEqual(C.decide([self.cand("A", "exact")]).status, "ok")
        self.assertIn("points needed", C.decide([self.cand("A", "keystroke")]).why)
        v = C.decide([self.cand("A", "exact", "name_one"), self.cand("B", "exact")])
        self.assertEqual((v.status, v.target), ("red", None))
        self.assertIn("two candidates within", v.why)
        self.assertEqual(C.decide([self.cand("A", "exact", "name_both"), self.cand("B", "exact")]).target, "A")

    def test_settled_but_wrong(self):
        self.assertEqual(C.decide([self.cand("A", "exact", "name_both", "pin_out")]).status, "red")    # pin outside
        self.assertEqual(C.decide([self.cand("A", "by_name", "name_both", "year", "elsewhere")]).status, "red")

    def test_audit(self):
        C.reset()
        self.assertEqual(C.record("494 U.S. 872", C.decide([self.cand("A", "exact")])), "")      # plain: not listed
        i = C.record("494 U.S. 872", C.decide([self.cand("A", "exact", "name_both"), self.cand("B", "exact", "name_none")]))
        C.placed(i, "citemark-0")
        tex = C.section_tex(lambda t: t, {"ok": "\\citeok", "red": "\\citebad", "pink": "\\citemis"})
        self.assertIn("How cites were scored", tex)
        self.assertIn("\\pageref{citemark-0}", tex)
        md = C.section_md(lambda t: t)                # the note: the same, as nested lists
        self.assertEqual(md[0], "## How cites were scored")
        self.assertIn("- **494 U.S. 872** — green", md)
        self.assertIn("    - **+8** A", md)
        self.assertIn("        - −6 the name written fits neither party: it is x", md)


class Jouppi(unittest.TestCase):
    """25-246's cites, by points."""

    def setUp(self):
        fresh()
        self.con = db()
        import tempfile
        from unittest import mock
        from tribonian import case2md
        tmp = tempfile.TemporaryDirectory()             # no online lookups cached in the real work folder
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(case2md, "CASES", Path(tmp.name))
        p.start()
        self.addCleanup(p.stop)

    def full(self, vol, rep, page, before, after=""):
        return S.score_full(self.con, vol, [rep], page, before, after)

    def test_orders_page(self):                  # a stray "free" must not pick Arizona Free Enterprise Club
        v = self.full("562", "U.S.", "1060", "their proportionality-free standard. Br. in Opp. at 7, Cheeseman v. United States, ",
                      " (No. 09-1470).")
        self.assertEqual((v.status, v.target), ("ok", 1))

    def test_signal_before_the_name(self):       # "a DUI. See United States v. McFarland": the party is not "DUI"
        v = self.full("369", "F. Supp. 2d", "54", "counts as a DUI. See United States v. McFarland, ", ", 58-59 (D. Me. 2005).")
        self.assertEqual((v.status, v.target), ("ok", 3))

    def test_placeholder_copy(self):             # two digitizations, one with no name: one case
        v = self.full("354", "F.3d", "1110", "the abstract.” United States v. $100,348.00, ", ", 1123 (9th Cir. 2004)")
        self.assertEqual(v.status, "ok")
        self.assertTrue(any(k == "merged" for _, _, k in v.winner.lines))

    def test_virginia_series(self):              # volume in one series, page in the other
        self.assertEqual(self.full("5", "Va.", "555", "in 1799. Jones v. Commonwealth, ", ", 557.").target, 6)
        self.assertEqual(self.full("7", "Va.", "44", "Bullock v. Goodall, ", ", 49 (1801) (Pendleton, J.).").target, 7)

    def test_pins(self):
        self.assertEqual(S.pin_outside(self.con, 9, "69", "U.S.", "371", start="366"), "")   # a second copy, not the next case
        self.assertIsNone(S.score_pin(self.con, "538", "U.S.", "18", "golf clubs. ", in_doc=(12, "63")))  # not Lockyer

    def test_two_numberings(self):              # 20 N.C.: Dodson v. Mock at 146 is in the other numbering
        v = self.full("20", "N.C.", "144", "But cf. State v. Manuel, ", ", 161-63 (1838)")
        self.assertEqual((v.status, v.target), ("ok", 17))
        self.assertTrue(v.winner.has("pin_unchecked"))
        self.assertEqual(S.other_copy(self.con, 17, "20", "N.C.", 144), 20)
        self.assertIsNone(S.other_copy(self.con, 19, "20", "N.C.", 146))            # one copy: its end is checked

    def test_citing_issue(self):                 # red with a known case: listed under Citing issues
        from tribonian import case2md, citefind, citemarks
        v = self.full("538", "U.S.", "11", "Ewing v. California, ", ", 90 (2003)")
        self.assertEqual((v.status, v.target), ("red", 11))
        self.assertEqual(case2md._verdict_attrs(v, citefind.Cite(0, 0, "full", "538", ("U.S.",), "11")).get("issue"), "1")
        citemarks.reset()
        citemarks.mark("red", "538 U.S. 11", "538 U.S. 11", v.why, issue=True)
        citemarks.mark("red", "169 N.E.3d 361", "169 N.E.3d 361", "no case found")
        md = citemarks.section_md(lambda t: t)
        self.assertLess(md.index("## Citing issues"), md.index("- 538 U.S. 11 — *%s*" % v.why))
        self.assertLess(md.index("## Cites not resolved"), md.index("- 169 N.E.3d 361 — *no case found*"))

    def test_no_audit(self):                     # --no-cite-audit: no closing parts; the tints stay
        from tribonian import citemarks
        citemarks.reset()
        self.assertIn("citebad", citemarks.mark("red", "169 N.E.3d 361", "169 N.E.3d 361", "no case found"))
        try:
            citemarks.AUDIT = False
            self.assertEqual((citemarks.section_tex(lambda t: t), citemarks.section_md(lambda t: t)), ("", []))
        finally:
            citemarks.AUDIT = True
        self.assertIn("Cites not resolved", citemarks.section_tex(lambda t: t))

    def test_government_party(self):             # "State v. Chandler": a government party says which side Chandler is on
        v = self.full("5", "La. Ann.", "489", "concealed weapons. State v. Chandler, ", ", 490 (1850).")
        self.assertEqual((v.status, v.target), ("ok", 20))

    def test_missing_at(self):                   # "554 U.S. 634" after Heller, 554 U.S. 570: a page of Heller
        v = S.score_full(self.con, "554", ["U.S."], "634", "worth insisting upon.” ", ". The Court", in_doc=(22, "570"))
        self.assertEqual((v.status, v.target), ("pink", 22))
        self.assertIn("likely typo for 554 U.S. at 634", v.why)
        fresh()                                  # found another way (here: earlier in the build), the same
        v = S.score_full(self.con, "554", ["U.S."], "634", "worth insisting upon.” ", ". The Court", found=22)
        self.assertEqual((v.status, v.target), ("pink", 22))

    def test_regnal_statutes(self):              # "19 Hen. 7, c. 4" is a statute, not a case
        from tribonian import citefind
        self.assertEqual(citefind.find("crossbows. 19 Hen. 7, c. 4 (1504); Statute of Northampton, 2 Edw. 3, c. 3.",
                                       "patterns"), [])

    def test_docket_court_only(self):            # "(1st Cir.)" names the court; no date needed to look it up
        self.assertEqual(S.COURT_LEAD_RE.match(" (1st Cir.). One decorated").group(1).strip(), "1st Cir.")

    def test_online(self):                       # not in the local data; CourtListener has it online
        S._ONLINE[("120", "F.4th", "223")] = [{"id": 99001, "case_name": "Andrew Hanson v. District of Columbia",
                                                "date_filed": "2024-10-29", "citation_count": 4,
                                                "citations": [{"volume": 120, "reporter": "F.4th", "page": 223}]}]
        v = self.full("120", "F.4th", "223", "magazines), with Hanson v. District of Columbia, ", ", 232 (D.C. Cir. 2024)")
        self.assertEqual((v.status, v.target), ("ok", 99001))
        self.assertTrue(v.winner.has("online") and v.winner.has("name_both"))

    def test_prefetch(self):                     # one request for every cite the local data lacks; cached after
        from unittest import mock
        from tribonian import case2md, keystore, tconfig
        asked = []
        def call(url, tok, data=None, soft=False, max_wait=None):
            asked.append(data["text"])
            return [{"citation": "120 F.4th 223", "start_index": 0, "status": 200,
                     "clusters": [{"id": 99001, "case_name": "Hanson v. District of Columbia"}]},
                    {"citation": "145 S. Ct. 1534", "start_index": 15, "status": 404, "clusters": []}]
        import tempfile, pathlib
        with tempfile.TemporaryDirectory() as d, mock.patch.object(case2md, "call", call), \
                mock.patch.object(case2md, "CASES", pathlib.Path(d)), mock.patch.object(case2md, "budget_left", lambda: 99), \
                mock.patch.object(keystore, "lookup", lambda: ("tok", "test")), mock.patch.object(tconfig, "online", lambda: True):
            text = "Hanson, 120 F.4th 223 (2024); Snope, 145 S. Ct. 1534 (2025); Riley, 573 U.S. 373; Heller, 554 U.S. 570."
            self.assertEqual(S.prefetch_online(self.con, text), 3)      # 554 U.S. 570 is local: not asked
            self.assertEqual(asked, ["120 F.4th 223; 145 S. Ct. 1534; 573 U.S. 373; "])
            self.assertEqual([c["id"] for c in S._online_cached(("120", "F.4th", "223"))], [99001])
            self.assertEqual(S._online_cached(("145", "S. Ct.", "1534")), [])
            S._ONLINE.clear()
            self.assertEqual(S.prefetch_online(self.con, text), 0)      # the disk cache answers now

    def test_abbreviated_name(self):             # "Servs." finds no "Services"; June Medical's own orders do not compete
        v = self.full("591", "U.S.", "299", "weighed.’” June Med. Servs. v. Russo, ", ", 348 (2020) (Roberts, C.J.)")
        self.assertEqual((v.status, v.target), ("ok", 13))

    def test_truncated_caption(self):            # CourtListener cuts "Customs and Border Protection" short
        self.assertEqual(self.full("975", "F.3d", "488", "in the console. Serrano v. CBP, ", ", 492 (5th Cir. 2020)").status, "ok")

    def test_still_red(self):
        v = self.full("562", "U.S.", "1060", "See Smith v. Jones, ", " (2010).")       # another case, cited elsewhere
        self.assertEqual(v.status, "red")
        self.assertIn("Smith v. Jones at 3 points: its own cite in this reporter is 562 U.S. 1095", v.why)
        self.assertEqual(self.full("169", "N.E.3d", "361", "State v. Timbs, ", ", 373 (2021)").status, "red")   # not here
        fresh()
        v = S.score_full(db(), "562", ["U.S."], "1090", "See Smith v. Jones, ", " (2010).")    # one keystroke: pink
        self.assertEqual((v.status, v.target), ("pink", 16))


class Links(unittest.TestCase):
    """A cite CourtListener linked: its name is checked; a typo one keystroke away is pink."""

    def setUp(self):
        fresh()
        self.con = sqlite3.connect(":memory:")
        self.con.executescript("CREATE TABLE clusters(id, case_name, case_name_short, case_name_full, citation_count, docket_id, date_filed);"
                               "CREATE TABLE dockets(id, court_id, docket_number, case_name, date_filed);"
                               "CREATE TABLE cites(cluster_id, volume, reporter, page); CREATE TABLE courts(id, citation_string);")
        self.con.executemany("INSERT INTO clusters VALUES(?,?,?,?,?,?,?)", [
            (1, "Phillips v. Pembroke Real Estate, Inc.", "Phillips", "", 7, 1, "2003-10-24"),
            (2, "Dale v. Internal Revenue Service", "Dale", "", 104, 2, "2002-11-20"),
            (3, "Lemon v. Kurtzman", "Lemon", "", 9000, 3, "1971-06-28")])
        self.con.executemany("INSERT INTO dockets VALUES(?,?,?,?,?)", [(1, "dcd", "", "", ""), (2, "dcd", "", "", ""),
                                                                      (3, "scotus", "", "", "")])
        self.con.executemany("INSERT INTO cites VALUES(?,?,?,?)", [
            (1, "288", "F. Supp. 2d", "89"), (1, "288", "F. Supp. 2d", "99"), (2, "238", "F. Supp. 2d", "99"), (3, "403", "U.S.", "602")])

    def test_typo_and_right(self):
        v = S.score_link(self.con, 1, "288", "F. Supp. 2d", "99", "within an agency. Dale v. IRS, ", ", 105 (D.D.C. 2002).")
        self.assertEqual(v.status, "pink")
        self.assertIn("likely typo for 238 F. Supp. 2d 99", v.why)
        self.assertEqual(S.score_link(self.con, 2, "238", "F. Supp. 2d", "99", "See Dale v. IRS, ", ", 105.").status, "ok")

    def test_other_caption(self):
        self.assertEqual(S.score_link(self.con, 3, "403", "U.S.", "602", "materials); Earley v. DiCenso, ", ".").status, "red")

    def test_party_has(self):
        self.assertTrue(S.party_has("irs", "dale v. internal revenue service"))
        self.assertTrue(S.party_has("ntpsa", "noem v. national tps alliance"))
        self.assertTrue(S.party_has("cbp", "gerardo serrano v. u.s. customs and border"))
        self.assertFalse(S.party_has("dale", "phillips v. pembroke real estate, inc."))
        self.assertTrue(S.party_has("national", "nat'l ass'n for gun rights v. lamont"))   # the caption abbreviated
        self.assertTrue(S.party_has("assn", "nat'l ass'n for gun rights v. lamont"))
        self.assertFalse(S.party_has("county", "smith v. jones co."))


if __name__ == "__main__":
    unittest.main()
