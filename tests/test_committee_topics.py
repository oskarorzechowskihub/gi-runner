"""A heading followed by bullet points is not the committee's topic. Local data only."""
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
import sys
import tempfile
import unittest

from gi_sources import briefing, newsroom
from gi_sources.adapters.sejm import SejmProceedings
from gi_sources.store import SourceStore

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import gi_editorial_handoff as handoff  # noqa: E402

HEAD = "Rozpatrzenie informacji na temat:"
NOW = datetime.fromisoformat("2026-11-25T19:51:00Z")
SINCE = "2026-11-24T19:45:00Z"


class CommitteeTopics(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SourceStore(Path(tmp.name) / "db", data_nature="TEST_FIXTURE")
        self.addCleanup(self.store.close)
        adapter = SejmProceedings()
        self.adapters = {adapter.source_id: adapter}
        data = {"code": "TEST", "num": 1, "date": "2026-11-26", "status": "PLANNED",
                "agenda": f"<div>{HEAD}</div><div>– żeglugi;</div><div>– floty.</div><div>Referują:</div><div>– Osoba.</div>"}
        self.record = adapter._committee_sitting(10, data, "a" * 64, "test")
        self.store.put_record(self.record, run_id="a", now="2026-11-24T23:33:10Z",
                              parser_version=adapter.parser_version, rights_ref=adapter.rights.ref)

    def test_upcoming_date_names_both_topics_not_speakers(self):
        feed = newsroom.build_feed(self.store, self.adapters, edition=date(2026, 11, 25), now=NOW)
        brief = briefing.build_brief(self.store, self.adapters, since=SINCE, now=NOW)
        page = briefing.brief_list(self.store, self.adapters, name="committee_sittings_ahead", since=SINCE,
                                   until="2026-11-25T19:51:00Z")
        policy = {"sejm-proceedings": {"public": True, "attribution": "Sejm"}}
        package = handoff.build(feed, policy)
        for row in (feed["dates_ahead"][0], brief["dates_ahead"][0], page["items"][0], package["dates_ahead"][0]):
            self.assertEqual(row["title"], HEAD + " żeglugi; floty.")
            self.assertEqual(row["official_url"], self.record.document_url)
        self.assertIn(HEAD + " żeglugi; floty.", handoff.render(package))
        self.assertEqual(self.store.record(self.record.canonical_id)["title"], HEAD)
        self.assertEqual(handoff.build(feed, policy, production=set())["dates_ahead"], [])
        self.assertFalse(package["approval"]["published"])

    def test_do_not_extend_a_restricted_title(self):
        adapter = self.adapters["sejm-proceedings"]
        adapter.rights = replace(adapter.rights, public_projection="LINK_ONLY")
        feed = newsroom.build_feed(self.store, self.adapters, edition=date(2026, 11, 25), now=NOW)
        self.assertEqual(feed["dates_ahead"][0]["title"], HEAD)
        self.assertEqual(briefing.build_brief(self.store, self.adapters, since=SINCE, now=NOW)["dates_ahead"][0]["title"], HEAD)

    def test_no_extra_detail_for_closed_or_unclassified_sitting(self):
        record = self.store.record(self.record.canonical_id)
        for closed in (True, None):
            payload = {**record["payload"], "closed": closed}
            self.assertEqual(briefing._item({**record, "payload": payload}, self.adapters)["title"], HEAD)

    def test_ordinary_title_or_incomplete_agenda_keeps_existing_words(self):
        record = self.store.record(self.record.canonical_id)
        for title, lines in (("Plan", ["Plan", "– dalsze dane"]), ("Referują:", ["Referują:", "– Osoba"]),
                             (HEAD, [HEAD]), (HEAD, []), (HEAD, None), (HEAD, ["Inny nagłówek", "– x"])):
            row = {**record, "title": title, "payload": {"agenda": lines, "closed": False}}
            self.assertEqual(briefing._item(row, self.adapters)["title"], title)
