"""Synthetic integration checks for the delivery rules in GI-I04, GI-I10 and GI-I11."""
import sys
import unittest
from datetime import date
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_claude_r42_prawa_projekcji_20261221 as fixtures
import gi_source_rights as rights


class EditionDecisionTests(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 12, 21)
        self.sources = fixtures.adapters(alpha="ALLOW")
        self.raw = fixtures.boot(fixtures.profile("alpha"))
        self.grant = fixtures.grant("alpha", "public_display")

    def included(self, data, day=None):
        return fixtures.build_cloud.public_permitted(
            self.sources, None, rights.load_ledger(data), day or self.day)

    def test_decision_recorded_later_does_not_change_closed_edition(self):
        late = rights.record_event(self.raw, self.grant, "2026-12-21T23:59:59Z", "fixture")
        self.assertEqual(self.included(late), set())
        self.assertEqual(self.included(late, date(2026, 12, 22)), {"alpha"})

    def test_grant_at_close_is_included(self):
        when = rights.edition_close(self.day).strftime("%Y-%m-%dT%H:%M:%SZ")
        exact = rights.record_event(self.raw, self.grant, when, "fixture")
        self.assertEqual(self.included(exact), {"alpha"})

    def test_later_changes_only_narrow_delivery(self):
        initial = fixtures.add(self.raw, self.grant)
        self.assertEqual(self.included(initial), {"alpha"})
        for use in ("public_display", "storage", "automatic_fetch"):
            with self.subTest(use=use):
                event = dict(kind="REVOCATION", source_id="alpha", use=use,
                             decision_ref="fixture", reason="test")
                data = rights.record_event(initial, event, "2026-12-21T23:59:59Z", "fixture")
                self.assertEqual(self.included(data), set())
                self.assertEqual(self.included(initial), {"alpha"})
