"""TEST_FIXTURE. Ten sam akt i seria od harmonogramu przez pakiet i eksport PL po odtworzenie."""
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from test_claude_v51_kopie_lokalne_20261222 import Store, reply
from gi_sources.adapter import Rights, SchedulePolicy, SourceAdapter
from gi_sources.api import Api, PREFIX
from gi_sources.newsroom import build_feed
from gi_sources.portal_export import build_export, read_export, write_export
from gi_sources.registry import DB_NAME
from gi_sources.store import Observation, Record, Series, SourceStore
from gi_editorial_handoff import build

SID = "synthetic-pl"
URL = "https://fixture.gov.pl/synthetic"
DAY = "2026-12-20"


class Synthetic(SourceAdapter):
    source_id = SID
    title = "TEST_FIXTURE"
    allowed_hosts = ("fixture.gov.pl",)
    rights = Rights("fixture", title, URL, "ALLOW")
    schedule = SchedulePolicy(900, 86400)

    def run(self, ctx):
        data, response = ctx.get_json(URL)
        with ctx.unit():
            ctx.put_record(Record("fixture:7", "legal_act", SID, "7", {"geo": "PL"}, response.sha256,
                                  title=data["title"], document_url=URL, published_at=DAY))
            ctx.put_series(Series("fixture:level", SID, "level", "TEST", "szt.", "M", "PL", "LEVEL", URL))
            ctx.put_observation(Observation("fixture:level", "2026-11", "2026-11-01", "2026-11-30",
                                            data["value"], response.sha256))


class SearchRestore(Store):
    def prepare(self, base, moment):
        super().prepare(base, moment)
        self.adapters = {SID: Synthetic()}
        self.sender.on(r"/synthetic$", reply({"title": "TEST Łączność", "value": "0"}))

    def read(self, directory):
        path = directory / DB_NAME
        status, body = Api(path, self.adapters, self.clock.now).get(PREFIX + "/search", {"q": "łączność"})
        self.assertEqual((status, body["data_nature"]), (200, "TEST_FIXTURE"))
        hit, = body["data"]["results"]
        now = self.clock.now()
        with SourceStore(path, readonly=True) as store:
            feed = build_feed(store, self.adapters, now=now, edition=now.date())
            package = build(feed, {SID: {"public": True, "attribution": Synthetic.title}})
            export = build_export(store, self.adapters, now=now, permitted={SID})
        out = self.base / ("export-" + directory.name)
        write_export(export, out, snapshot=True)
        snapshot = read_export(out, now=now, attempts=1, wait=0)
        self.assertEqual(snapshot["state"], "OK")
        page = snapshot["countries"]["PL"]
        event, = page["events"]
        article, = package["events"]
        self.assertEqual((hit["canonical_id"], article["canonical_id"], event["id"]), ("fixture:7",) * 3)
        self.assertEqual((hit["published_at"], article["published_at"], event["when"]), (DAY,) * 3)
        self.assertEqual((hit["source_id"], article["source_id"], event["source_id"]), (SID,) * 3)
        indicator, = page["indicators"]
        self.assertEqual((indicator["value"], indicator["previous_value"], indicator["change"]), ("0", None, None))
        return hit, article, event, indicator

    def command(self, directory, *args):
        output = subprocess.check_output(
            [sys.executable, "-m", "runner.local_runtime", "--data-dir", str(directory), *args],
            cwd=Path(__file__).resolve().parents[1], timeout=30)
        return json.loads(output)

    def test_search_country_package_restore(self):
        self.assertEqual(self.sender.calls, [URL])
        before = self.read(self.data)
        self.assertEqual(self.make()["copy"], "SAVED")
        target = self.base / "restored"
        slots = self.command(self.data, "status")["slots"]
        self.assertEqual([s["status"] for s in slots], ["SUCCESS"])
        result = self.command(target, "--copies-to", str(self.folder), "restore")
        self.assertEqual(result["restore"], "RESTORED")
        self.assertEqual(self.command(target, "status")["slots"], slots)
        self.assertEqual(self.read(target), before)
        self.assertEqual(self.sender.calls, [URL])
        with self.runtime(target) as runtime:
            self.assertEqual(runtime.run_slot()["status"], "NOT_DUE")
        self.assertEqual(self.sender.calls, [URL])
