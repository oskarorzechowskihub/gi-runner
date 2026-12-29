"""Spójność kodów na ostatniej stronie BDL. Dane syntetyczne, bez sieci."""
import test_v51_r40_04_bdl_wszystkie_odrzucone_20261225 as bdl
from gi_sources.adapters.gus_bdl import GusBdlRegional, VOIVODESHIPS, unit_geo


class BdlIdentifiers(bdl.base.review.StoreCase):
    def collect(self, amount, defect=None):
        self.source.on(r"/attributes\?", bdl.base.reply({"results": [{"id": 1, "name": "wartość"}]}))
        last = list(GusBdlRegional.VARIABLES)[-1]

        def page(_url, match):
            variable, level = map(int, match.groups())
            codes = ["01%s00000000" % c for c in sorted(VOIVODESHIPS)] if level else ["000000000000"]
            if level and variable == last:
                if defect == "float":
                    variable = float(variable)
                elif defect:
                    codes[-1] = defect + codes[-1][1:]
            rows = [{"id": code, "name": "Test", "values": [{"year": "2024", "val": amount, "attrId": 1}]}
                    for code in codes]
            return bdl.base.reply({"variableId": variable, "totalRecords": len(rows), "results": rows})

        self.source.on(r"/data/by-variable/(\d+)\?.*unit-level=(\d)", page)
        return self.run_adapter(GusBdlRegional()).status

    def verify_unchanged(self, defect):
        self.assertEqual(self.collect(14), "OK")
        self.clock.advance(2 * 86400)
        status = self.collect(77, defect)
        total = self.count("SELECT COUNT(*) FROM observations")
        current = self.count("SELECT COUNT(*) FROM observations WHERE is_current=1 AND value_text='14'")
        self.assertEqual((status, total, current), ("FAILED_SOURCE_FORMAT", 68, 68))
        self.clock.advance(2 * 86400)
        self.assertEqual(self.collect(77), "OK")
        self.assertEqual(self.count("SELECT COUNT(*) FROM observations WHERE is_current=1 AND value_text='77'"), 68)

    def test_superscript_is_not_a_territorial_digit(self):
        self.verify_unchanged("²")

    def test_fullwidth_zero_is_not_a_territorial_digit(self):
        self.verify_unchanged("０")

    def test_decimal_variable_is_not_an_identifier(self):
        self.verify_unchanged("float")

    def test_every_region_still_resolves(self):
        for code in VOIVODESHIPS:
            self.assertEqual(unit_geo("01%s00000000" % code, 2), "PL-" + code)
        self.assertEqual(unit_geo("000000000000", 0), "PL")
