"""R52-POR-98: powiązania „wpis GI ↔ artykuł gazety” z publicznego API portalu. Zmyślony portal na 127.0.0.1 i fikcyjna baza."""
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gi_sources import portal_export, press_relations as press
from gi_sources.store import Record, SourceStore
from test_claude_v51_newsroom_20261220 import GOOD
from test_claude_v51_rights_ledger_20261220 import boot, profile, grant, add, clock
from test_claude_r42_prawa_projekcji_20261221 import adapters

ACT, LIST = "https://example.invalid/akt/1", "https://example.invalid/glosowania"
EKSPRES, KONESER = "wydanie-e", "wydanie-k"


class Portal(BaseHTTPRequestHandler):
    def do_GET(self):
        state = self.server.state
        state["asked"].append(self.path)
        path, _, query = self.path.removeprefix("/api/portal/v1").partition("?")
        code, body = 200, None
        if path == "/editions":
            body = state["editions"]
        elif path.startswith("/editions/"):
            body = state["articles"].get(path.split("/")[2])
        elif (sources := state["sources"].get(path.removeprefix("/articles/"))) is not None:
            body = {"item": {"sources": [{"canonical_url": url} for url in sources]}}
        if isinstance(body, list):                                   # strony po dwa, żeby test przeszedł też przez next_offset
            start = int(dict(p.split("=") for p in query.split("&"))["offset"])
            body = {"items": body[start:start + 2], "next_offset": start + 2 if len(body) > start + 2 else None}
        raw = json.dumps(body).encode()
        if body is None or path.removeprefix("/articles/") in state["refused"]:
            code, raw = 503, b"{}"
        self.send_response(state["code"] or code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args):
        pass


def edition(ident, form, day="2026-12-20", revision=1):
    return {"edition_id": ident, "issue_date": day, "format": form, "revision": revision}


def article(ident, title="Tytuł", revision=1, link=None):
    return {"article_id": ident, "title": title, "revision": revision, "updated_at": "2026-12-20T21:00:00Z",
            "link_url": link or "/tekst-wydania/plik#art-" + ident}


class Press(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Portal)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.state = self.server.state = {
            "code": None, "asked": [], "refused": set(),
            "editions": [edition(EKSPRES, "Ekspres"), edition(KONESER, "Koneser"), edition("dawne", "Koneser", "2026-12-19", 3)],
            "articles": {EKSPRES: [article("e1", "Akt opisany"), article("e2"), article("e3")],
                         KONESER: [article("k1", "Raport alfa")], "dawne": [article("d1", link="/pdf/plik#page=4")]},
            "sources": {"e1": ["https://EXAMPLE.invalid/akt/1", ACT], "e2": [LIST], "e3": ["https://example.invalid/inny"],
                        "k1": [], "d1": [ACT]}}
        with closing(SourceStore(self.root / "gi_sources.sqlite3", data_nature="TEST_FIXTURE")) as store:
            for ident, url, title in (("alpha:1", ACT, "Akt"), ("alpha:g1", LIST, "Głosowanie 1"), ("alpha:g2", LIST, "Głosowanie 2"),
                                      ("alpha:r", "https://example.invalid/raport-ż", "Raport alfa")):
                store.put_record(Record(ident, "press_release", "alpha", ident, {}, GOOD, title=title, document_url=url),
                                 run_id="fx", now="2026-12-01T10:00:00Z", parser_version="1", rights_ref="fixture")

    def run_tool(self, *more):
        out, said = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(said):
            code = press.main(["--portal", f"http://127.0.0.1:{self.server.server_port}", "--data-dir", self.temp.name,
                               "--out", str(self.root / "links.json"), "--cache", str(self.root / "cache.json"), *more])
        path = self.root / "links.json"
        return code, json.loads(path.read_text(encoding="utf-8")) if path.exists() else None, out.getvalue().split(), json.loads(said.getvalue())

    def test_only_the_same_document_of_exactly_one_record_links_an_article(self):
        """Adres wspólny dwóch wpisów, sam podobny tytuł i nieznany adres nie dają powiązania."""
        code, links, revisions, said = self.run_tool()
        self.assertEqual((code, revisions), (0, ["2026-12-19/r3", "2026-12-20/r1"]))
        base = {"gi_id": "alpha:1", "kind": "REPORTED_IN", "evidence_url": ACT, "basis": press.BASIS, "article_id": "a01"}
        self.assertEqual(links, [
            {**base, "edition_revision": "2026-12-19/r3", "article_title": "Tytuł", "format": "Koneser"},      # sam PDF: bez klucza artykułu
            {**base, "edition_revision": "2026-12-20/r1", "article_title": "Akt opisany", "format": "Ekspres", "article_key": "art-e1"}])
        self.assertEqual((said["editions"], said["articles"], said["read"]), (3, 5, 5))

    def test_the_next_run_asks_only_about_changed_articles(self):
        self.run_tool()
        self.state["asked"].clear()
        self.state["articles"][KONESER] = [article("k1", "Raport alfa", revision=2)]
        self.state["sources"]["k1"] = ["https://example.invalid/raport-%C5%BC"]
        _code, links, _revisions, said = self.run_tool()
        self.assertEqual([p for p in self.state["asked"] if "/v1/articles/" in p], ["/api/portal/v1/articles/k1"])
        self.assertEqual((len(links), said["read"]), (3, 1))
        self.state["editions"] = [e for e in self.state["editions"] if e["edition_id"] != EKSPRES]                # wycofane wydanie
        self.assertEqual([x["edition_revision"] + x["format"] for x in self.run_tool()[1]], ["2026-12-19/r3Koneser", "2026-12-20/r1Koneser"])
        (self.root / "cache.json").write_text("{", encoding="utf-8")                                            # uszkodzona pamięć
        self.assertEqual(self.run_tool()[3]["read"], 2)

    def test_a_limited_run_leaves_the_rest_for_the_next_one(self):
        with patch.object(press.published, "__kwdefaults__", {"editions": press.EDITIONS, "new": 2}):
            said = [self.run_tool()[3] for _ in range(3)]
        self.assertEqual([(s["read"], s["later"]) for s in said], [(2, 3), (2, 1), (1, 0)])

    def test_a_silent_portal_leaves_no_old_links(self):
        self.assertTrue(self.run_tool()[1])
        self.state["code"] = 500
        self.assertEqual(self.run_tool()[:3], (1, None, []))
        self.state["code"] = None
        self.assertTrue(self.run_tool()[1])
        self.server.shutdown()
        self.server.server_close()
        self.assertEqual(self.run_tool()[:3], (1, None, []))

    def test_one_withheld_article_does_not_take_the_others_away(self):
        self.state["refused"] = {"d1"}
        _code, links, _revisions, said = self.run_tool()
        self.assertEqual(([x["gi_id"] for x in links], said["refused"]), (["alpha:1"], 1))
        self.state["refused"] = set()
        self.assertEqual(len(self.run_tool()[1]), 2)

    def test_the_portal_is_read_over_https_or_on_this_computer(self):
        for bad in ("http://portal.example.invalid", "ftp://127.0.0.1", "portal"):
            with self.subTest(bad), self.assertRaises(ValueError):
                press.portal_reader(bad)
        press.portal_reader("https://portal.example.invalid")

    def test_addresses_differ_only_in_notation(self):
        same = {press.address(u) for u in ("https://Example.invalid", "https://example.invalid:443/", "HTTPS://example.invalid/")}
        self.assertEqual(same, {"https://example.invalid/"})
        self.assertEqual(press.address("https://example.invalid/ż?q=ł"), "https://example.invalid/%C5%BC?q=%C5%82")
        for other in ("https://example.invalid/a", "https://example.invalid/A", "https://example.invalid/a/", "https://example.invalid/a?b=1",
                      "http://example.invalid/a"):
            same.add(press.address(other))
        self.assertEqual(len(same), 6)
        self.assertEqual({press.address(u) for u in (None, 7, "", "mailto:a@b.pl", "https://u:p@example.invalid/", "https://[")}, {None})

    def test_the_links_reach_the_portal_file(self):
        """Cała droga: publiczne API → lista → eksport GI v2, który czyta portal."""
        code, links, revisions, _said = self.run_tool()
        raw = add(boot(profile("alpha")), grant("alpha", "public_display"))
        (self.root / "ledger").write_bytes(raw)
        argv = ["--data-dir", self.temp.name, "--out", str(self.root / "v1"), "--v2-out", str(self.root / "v2"), "--date", "2026-12-21",
                "--rights-ledger", str(self.root / "ledger"), "--rights-ledger-sha256", sha256(raw).hexdigest(),
                "--relations", str(self.root / "links.json"), *(a for name in revisions for a in ("--public-revision", name))]
        with patch.object(portal_export, "datetime", clock(datetime(2026, 12, 21, 20, 42, tzinfo=timezone.utc))), redirect_stdout(io.StringIO()), \
                patch("gi_sources.registry.build_adapters", return_value=adapters(alpha="ALLOW")):
            self.assertEqual((code, portal_export.main(argv)), (0, 0))
        self.assertEqual(json.loads((self.root / "v2" / "current.json").read_bytes())["relations"]["items"], links)


if __name__ == "__main__":
    unittest.main()
