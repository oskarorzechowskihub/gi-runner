"""GI-067: version negotiation, real receipt evidence and explicit UNKNOWN. Offline fixtures only."""
import json
import unittest
from pathlib import Path
import jsonschema
from gi_sources import audit_export as audit
from gi_sources.api import PREFIX, Api
from test_claude_v51_contract_20261220 import Store, NOW

V2 = "sd-audit/2"

class AuditV2(Store):
    def populate(self):
        source = "sejm-votings"
        for i, (name, count, attempts, status) in enumerate((
            ("zero", 1, [1], "OK"),
            ("retry", 3, [1,2,3], "OK"),
            ("separate", 2, [1,1], "OK"),
            ("missing", 1, [], "FAILED_RATE_LIMITED"),
            ("extra", 1, [1,2], "OK"),
            ("invalid", 1, [0], "OK"),
            ("idle", 0, [], "OK_NO_CHANGE"),
            ("large", 103, list(range(1,104)), "OK"),
        )):
            at = f"2026-12-17T10:{i:02}Z".replace("Z", ":00Z")
            self.run_(name, source, at, status, requests=count)
            for j, attempt in enumerate(attempts):
                self.receipt(name, source, "https://api.sejm.gov.pl/a" + (str(j) if name=="separate" else ""), attempt, at)
        self.run_("foreign", source, "2026-12-17T10:09:00Z", "OK", requests=1)
        self.receipt("foreign", "sejm-proceedings", "https://api.sejm.gov.pl/a", 1)
        self.run_("running", source, "2026-12-17T10:10:00Z", "RUNNING")

    def test_exact_or_unknown_and_versioned_legacy(self):
        self.populate()
        page = audit.audit_page(self.store, schema=V2)
        expected = [0,2,0,"UNKNOWN","UNKNOWN","UNKNOWN",0,102,"UNKNOWN"]
        self.assertEqual([e["retry_count"] for e in page["events"]], expected)
        self.assertEqual(page["running"][0]["retry_count"], "UNKNOWN")
        self.assertEqual(page["events"][3]["next_action"], "WAIT_PROVIDER_BACKOFF")
        for event in page["events"]+page["running"]:
            self.assertEqual(event["schema"], V2)
            jsonschema.validate(event, audit.load_schema("audit-event.v2.json"))
        v1 = audit.audit_page(self.store)
        self.assertEqual([e["retry_count"] for e in v1["events"]], [0,2,0,0,0,0,0,100,0])
        self.assertEqual([e["log_id"] for e in page["events"]], [e["log_id"] for e in v1["events"]])
        for event in v1["events"]:
            jsonschema.validate(event, audit.load_schema("audit-event.v1.json"))

    def test_redirect_hops_do_not_inflate_logical_retries(self):
        source="sejm-votings"
        self.run_("redirect",source,"2026-12-17T10:00:00Z","OK",requests=5)
        for url, attempt, outcome in (
            ("a",1,"REDIRECT"),("b",1,"HTTP_503"),
            ("a",2,"REDIRECT"),("b",2,"REDIRECT"),("c",2,"HTTP_200"),
        ):
            self.store.record_fetch(run_id="redirect",source_id=source,url="https://api.sejm.gov.pl/"+url,
                requested_at="2026-12-17T10:00:00Z",attempt=attempt,status=200,outcome=outcome,
                byte_length=1,elapsed_ms=1,response_sha256="a"*64,etag=None,last_modified=None)
        self.run_("orphan",source,"2026-12-17T10:01:00Z","OK",requests=1)
        self.receipt("orphan",source,"https://api.sejm.gov.pl/a",2)
        self.run_("repeated",source,"2026-12-17T10:02:00Z","OK",requests=3)
        for attempt in (1,2,2):
            self.receipt("repeated",source,"https://api.sejm.gov.pl/a",attempt)
        self.assertEqual([e["retry_count"] for e in audit.audit_events(self.store,schema=V2)],
                         [1,"UNKNOWN","UNKNOWN"])

    def test_api_opt_in_and_bad_version(self):
        self.populate()
        api = Api(self.path, self.adapters, now=lambda: NOW)
        route = PREFIX + "/ecosystem/audit"
        q={"since":"2026-12-17T00:00:00Z"}
        code, old=api.get(route,q)
        self.assertEqual(code,200)
        self.assertEqual(old["data"]["events"][0]["schema"],"sd-audit/1")
        code,new=api.get(route,{**q,"schema":V2})
        self.assertEqual(code,200)
        self.assertIn("UNKNOWN",[e["retry_count"] for e in new["data"]["events"]])
        self.assertEqual(api.get(route,{**q,"schema":"sd-audit/99"})[0],400)

    def test_v2_scope_and_counts(self):
        self.populate()
        event=audit.audit_events(self.store,schema=V2)[0]
        schema=audit.load_schema("audit-event.v2.json")
        for bad in ({"scope":"PUBLIC"},{"domain":"PORTAL"},{"event_type":"SYNC"},
                    {"retry_count":None},{"retry_count":False},{"retry_count":-1},{"retry_count":0.1},
                    {"retry_count":9007199254740992},{"retry_count":"0"},{"extra":"x"}):
            with self.subTest(bad=bad), self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate({**event,**bad},schema)
        with self.assertRaises(ValueError):
            audit.audit_events(self.store,schema="sd-audit/99")

    def test_wire_fixture(self):
        self.populate()
        events=audit.audit_events(self.store,schema=V2)
        fixture=json.loads((Path(__file__).parent/"audit_v2_wire_fixture.json").read_text())
        self.assertEqual([events[i] for i in (0,1,3,7)],fixture)
