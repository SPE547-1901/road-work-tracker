"""Offline tests for planned (multi-year program) projects: python -m unittest discover tests"""
import datetime as dt
import os
import re
import unittest
from unittest import mock

from tracker import common, planned

HERE = os.path.dirname(__file__)


def fx(name, mode="rb"):
    with open(os.path.join(HERE, "fixtures", name), mode) as f:
        return f.read()


class IdotTests(unittest.TestCase):
    def rows(self):
        rows = planned._rows(planned.read_xlsx(fx("idot-myp.xlsx")))
        return [r for r in rows if str(r["DistrictNumber"]).strip() == "8"]

    def test_xlsx_reader_and_district_filter(self):
        self.assertEqual(len(self.rows()), 3)

    def test_build_drops_engineering_flag_and_formats(self):
        items = {i["route"]: i for i in planned.idot_build({"rows": self.rows()}, {"label": "IDOT"}, {})}
        self.assertEqual(items["3rd St"]["counties"], ["Madison"])
        self.assertEqual(items["3rd St"]["year"], 2027)
        self.assertEqual(items["I-55"]["cost"], 172900000)
        self.assertTrue([i for i in items.values() if i["engineering"]])
        self.assertTrue(items["3rd St"]["id"].startswith("pl-il-"))

    def test_duplicate_rows_collapse(self):
        r = self.rows()
        self.assertEqual(len(planned.idot_build({"rows": r + r}, {}, {})), 3)


    def test_engineering_row_does_not_hide_the_construction_row(self):
        base = {"Routes": "GOSHEN RD", "Location": "AT X", "Counties": "MADISON", "ProgrammedYear": "2028", "_kind": "myp"}
        rows = [dict(base, Improvements=" LAND ACQUISITION", CurrentAmount=1140000),
                dict(base, Improvements=" RECONSTRUCTION", CurrentAmount=17519000),
                dict(base, Improvements=" RECONSTRUCTION", CurrentAmount=17519000, _kind="annual")]
        it, = planned.idot_build({"rows": rows}, {}, {})
        self.assertEqual((it["engineering"], it["cost"], it["workType"]), (False, 17519000, "Reconstruction"))


class ModotTests(unittest.TestCase):
    def items(self):
        raw = {"url": "https://x/documents/2027Sec04SL.pdf", "text": fx("modot-schedule.txt", "r")}
        return {i["programNo"]: i for i in planned.modot_build(raw, {"label": "MoDOT"}, {})}

    def test_project_fields(self):
        it = self.items()["SL0148"]
        self.assertEqual((it["route"], it["counties"], it["cost"], it["miles"]), ("MO 100", ["St. Louis"], 12505000, 5.93))
        self.assertIn("Westglen Farms Drive", it["location"])
        self.assertEqual((it["year"], it["when"]), (2028, "Award 2028"))

    def test_every_project_number_in_the_schedule_becomes_an_item(self):
        want = set(re.findall(r"Project No\.: +(\S*\d\S*)", fx("modot-schedule.txt", "r")))
        self.assertEqual(set(self.items()), want)
        self.assertTrue(any(n.startswith("6I") for n in want))  # older numbers start with a digit

    def test_no_page_furniture_in_the_text(self):
        for i in self.items().values():
            self.assertNotRegex(i["route"] + " " + i["location"], r"Section \d|BUDGETING|Prog\b|Dollars|Tip No|East-West")
            self.assertRegex(i["location"], r"^[A-Z]")
            self.assertTrue(i["counties"] and i["route"])

    def test_text_continuing_with_a_number_and_wrapped_routes(self):
        it = self.items()
        self.assertIn("east of Rte. 30, rest area", it["SL0038"]["location"])  # line break before "30,"
        self.assertEqual(it["6S3583B"]["route"], "MO 100")  # first project after the cover pages
        self.assertEqual(it["6I3503"]["counties"], ["St. Louis City"])  # one space from the description
        self.assertEqual(it["6I3503"]["location"], "Bridge rehabilitation at I-64. Project involves bridge A3740.")
        self.assertEqual(it["SL0086"]["route"], "Ramp I-270 E to I-70 W")
        self.assertEqual(it["6S3552"]["route"], "West Florissant Ave")

    def test_month_award_and_fiscal_year(self):
        self.assertEqual(self.items()["SL0295"]["when"], "Award June 2027")
        self.assertEqual(planned.award_when("9/2026"), ("Award September 2026", "2026-09", 2027))
        self.assertEqual(planned.award_when("/")[2], None)

    def test_no_award_date_uses_construction_year(self):
        it = self.items()["SL0251"]
        self.assertEqual((it["year"], it["when"]), (2027, "Construction FY2027"))

    def test_candidates_follow_the_fiscal_year(self):
        with mock.patch.object(planned, "today", return_value=dt.date(2026, 12, 27)):
            self.assertTrue(planned.modot_candidates({})[0].endswith("2027Sec04SL.pdf"))
        with mock.patch.object(planned, "today", return_value=dt.date(2027, 3, 1)):
            self.assertTrue(planned.modot_candidates({})[0].endswith("2027Sec04SL.pdf"))


class RefreshTests(unittest.TestCase):
    CFG = {"planned": [{"id": "p", "type": "idot-xlsx", "label": "IDOT", "district": "8"}]}

    def run_refresh(self, stored, today, fetch):
        with mock.patch.object(planned, "today", return_value=today), \
                mock.patch.dict(planned.ADAPTERS, {"idot-xlsx": (fetch, planned.idot_build)}):
            return planned.refresh_planned(self.CFG, stored, [])

    def good(self, src, region):
        return {"rows": IdotTests().rows()}

    def test_region_without_planned(self):
        self.assertIsNone(planned.refresh_planned({}, {}, []))

    def test_fresh_source_is_not_refetched_and_failure_keeps_items(self):
        first = self.run_refresh({}, dt.date(2026, 12, 27), self.good)
        self.assertTrue(first["sources"]["p"]["ok"])
        n = len(first["items"])
        boom = mock.Mock(side_effect=RuntimeError("blocked"))
        again = self.run_refresh(first, dt.date(2026, 12, 29), boom)  # two days old: not due
        boom.assert_not_called()
        self.assertEqual(len(again["items"]), n)
        later = self.run_refresh(first, dt.date(2027, 1, 10), boom)  # due, fetch fails: stored kept, error shown
        self.assertFalse(later["sources"]["p"]["ok"])
        self.assertEqual(len(later["items"]), n)

    def test_empty_parse_is_a_failure(self):
        out = self.run_refresh({}, dt.date(2026, 12, 27), lambda s, r: {"rows": []})
        self.assertFalse(out["sources"]["p"]["ok"])

    def test_links_to_current_work_on_same_route_and_county(self):
        items = [{"route": "I-55", "counties": ["Madison"]}, {"route": "I-70", "counties": ["Madison"]}]
        cur = [{"id": "il-1", "route": "I-55/70", "counties": ["Madison"], "status": "active"},
               {"id": "il-2", "route": "I-55", "counties": ["St. Clair"], "status": "active"}]
        planned.link_current(items, cur)
        self.assertEqual(items[0]["currentIds"], ["il-1"])
        self.assertEqual(items[1]["currentIds"], ["il-1"])


if __name__ == "__main__":
    unittest.main()
