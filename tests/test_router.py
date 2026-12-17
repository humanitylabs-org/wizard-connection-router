"""HTTP integration tests use disposable registries, grants and fake providers."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from server import Fault, Router, Server, atomic_json
from tests.fake_provider import FakeProvider, model


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.apps_file, self.grants_file = self.root / "apps.json", self.root / "grants.json"
        self.claude = self.provider("claude", [model("claude-sonnet", abilities=["web_search"])])
        self.chatgpt = self.provider("chatgpt", [model("gpt-standard", abilities=["web_search"])])
        self.need = {"tier": "standard", "tested_on": "claude-sonnet", "abilities": ["web_search"]}
        self.app = {"id": "reader", "requires": {"models": {"ask": self.need}, "services": []}}
        self.write_apps([self.claude.app()])
        self.write_grants(False, [{"from": "reader", "sha256": hashlib.sha256(b"default-fixture").hexdigest()}])
        self.router = Router(self.apps_file, self.root / "data", self.grants_file, timeout=1)
        self.server = Server(("127.0.0.1", 0), self.router)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.url = "http://127.0.0.1:" + str(self.server.server_port)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def provider(self, name, models):
        p = FakeProvider(name, models)
        self.addCleanup(p.close)
        return p

    def write_apps(self, providers, extra=None, slots=None):
        self.registry = {"schema": 1, "apps": [self.app, *providers, *(extra or [])], "slots": slots or {}}
        atomic_json(self.apps_file, self.registry)

    def write_grants(self, enforce, incoming=None, outgoing=None):
        atomic_json(self.grants_file, {"enforce": enforce, "incoming": incoming or [], "outgoing": outgoing or {}})

    def request(self, path, body=None, method=None, headers=None, owner=False) -> tuple[int, Any]:
        hdr = {} if owner else {"X-Wizard-App": "reader", "X-Wizard-Grant": "default-fixture"}
        hdr.update(headers or {})
        if body is not None:
            hdr["Content-Type"] = "application/json"
        req = Request(self.url + path, data=json.dumps(body).encode() if body is not None else None,
                      headers=hdr, method=method or ("POST" if body is not None else "GET"))
        try:
            res = urlopen(req, timeout=4)
        except HTTPError as e:
            res = e
        with res:
            raw = res.read()
            if res.headers.get_content_type() == "text/event-stream":
                data = [json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith("data: ")]
            elif res.headers.get_content_type() == "application/json":
                data = json.loads(raw) if raw else None
            else:
                data = raw
            return res.status, data

    def needs(self):
        status, data = self.request("/v1/needs")
        self.assertEqual(status, 200, data)
        return data["models"][0]

    def infer(self, headers=None, body=None):
        return self.request("/v1/models/ask/run", body or {"messages": [{"role": "user", "content": "question"}]}, headers=headers)

    def approve(self, provider="chatgpt", selected="gpt-standard", scope="install", feature="ask"):
        return self.request("/v1/owner/approve", {"app": "reader", "feature": feature, "provider": provider,
                                                "model": selected, "scope": scope}, owner=True)

    def pick(self, provider="claude", selected="claude-sonnet", feature="ask"):
        """The owner's own install-scope approval: the only way a feature gets a cloud route (DECISIONS #118)."""
        status, data = self.approve(provider, selected, feature=feature)
        self.assertEqual(status, 200, data)
        return data

    def realtime_setup(self, abilities=("realtime_voice",), model_abilities=("realtime_voice",)):
        self.chatgpt.models = [model("gpt-realtime", abilities=list(model_abilities))]
        self.app["requires"]["models"]["talk"] = {"tier": "standard", "tested_on": "gpt-realtime", "abilities": list(abilities)}
        self.write_apps([self.chatgpt.app()])

    def realtime(self, body=None, feature="talk"):
        offer = {"sdp": "v=0\r\no=offer\r\n", "session": {"type": "realtime", "model": "app-picked", "instructions": "Speak Thai."}}
        return self.request(f"/v1/realtime/{feature}/calls", offer if body is None else body)

    def test_realtime_need_ready_with_realtime_model(self):
        self.realtime_setup()
        self.pick("chatgpt", "gpt-realtime", feature="talk")
        status, data = self.request("/v1/needs")
        self.assertEqual(status, 200)
        talk = next(m for m in data["models"] if m["feature"] == "talk")
        self.assertEqual((talk["status"], talk["route"]["provider"], talk["route"]["model"]), ("ready", "chatgpt", "gpt-realtime"))

    def test_realtime_call_forwards_routed_model_and_returns_only_answer(self):
        self.realtime_setup()
        self.write_grants(False, [{"from": "reader", "sha256": hashlib.sha256(b"default-fixture").hexdigest()}],
                          {"chatgpt": "router-to-chatgpt"})
        self.pick("chatgpt", "gpt-realtime", feature="talk")
        status, data = self.realtime()
        self.assertEqual(status, 201, data)
        self.assertEqual(data, {"sdp": "v=0\r\no=answer\r\n", "call_id": "rtc_fake", "model": "gpt-realtime"})
        sent = next(r for r in self.chatgpt.requests if r["path"] == "/api/realtime/calls")
        body = json.loads(sent["body"])
        self.assertEqual(set(body), {"model", "sdp", "session"})
        self.assertEqual(body["model"], "gpt-realtime")
        self.assertEqual(body["session"], {"type": "realtime", "model": "gpt-realtime", "instructions": "Speak Thai."})
        self.assertEqual(sent["headers"].get("X-Wizard-Grant"), "router-to-chatgpt")
        self.assertNotIn("X-Wizard-App", sent["headers"])

    def test_realtime_refused_without_declared_ability(self):
        self.realtime_setup(abilities=(), model_abilities=("realtime_voice",))
        status, data = self.realtime()
        self.assertEqual((status, data["code"]), (400, "blocked"))
        self.assertIn("fix_url", data)
        self.assertFalse(any(r["path"] == "/api/realtime/calls" for r in self.chatgpt.requests))

    def test_realtime_need_unmet_by_text_only_model(self):
        self.realtime_setup(model_abilities=())
        self.assertNotEqual(next(m for m in self.request("/v1/needs")[1]["models"] if m["feature"] == "talk")["status"], "ready")
        self.assertNotEqual(self.realtime()[0], 201)
        self.assertFalse(any(r["path"] == "/api/realtime/calls" for r in self.chatgpt.requests))

    def test_text_need_never_routes_to_realtime_model(self):
        # Listed first, same tier and abilities: still never offered or approved for a text need.
        self.chatgpt.models = [model("gpt-realtime", abilities=["realtime_voice", "web_search"]),
                               model("gpt-standard", abilities=["web_search"])]
        self.write_apps([self.chatgpt.app()])
        self.assertEqual(self.needs()["offered"]["model"], "gpt-standard")
        self.assertNotEqual(self.approve(selected="gpt-realtime")[0], 200)
        self.chatgpt.models = [model("gpt-realtime", abilities=["realtime_voice", "web_search"])]
        self.write_apps([self.chatgpt.app()])
        self.assertNotIn("offered", self.needs())

    def test_realtime_rejects_bad_bodies(self):
        self.realtime_setup()
        session = {"type": "realtime"}
        for body in ({"sdp": "v=0\r\n", "session": session, "model": "gpt-4o"},
                     {"sdp": "v=0\r\n", "session": session, "provider": "claude"},
                     {"sdp": "v=0\r\n"}, {"session": session},
                     {"sdp": "not an offer", "session": session},
                     {"sdp": "v=0" + "x" * 60000, "session": session},
                     {"sdp": "v=0\r\n", "session": "realtime"}):
            with self.subTest(body=sorted(body)):
                status, data = self.realtime(body)
                self.assertEqual((status, data["code"]), (400, "blocked"))
        self.assertFalse(any(r["path"] == "/api/realtime/calls" for r in self.chatgpt.requests))

    def test_realtime_unknown_feature_and_provider_failures(self):
        self.realtime_setup()
        self.pick("chatgpt", "gpt-realtime", feature="talk")
        self.assertEqual(self.realtime(feature="nope")[0], 404)
        self.chatgpt.mode = "malformed"
        status, data = self.realtime()
        self.assertEqual((status, data["code"]), (502, "provider_error"))
        self.assertEqual(set(data), {"type", "code", "message", "fix_url"})
        self.chatgpt.mode, self.chatgpt.infer_status = "normal", 429
        self.assertEqual(self.realtime()[1]["code"], "limit")

    def test_claude_only_owner_pick_and_provenance(self):
        # Before #1617 a reachable tested cloud model was routed silently (chosen "match"); now the owner picks it.
        self.assertEqual(self.needs()["status"], "needs_owner")
        self.assertEqual(self.pick()["route"]["chosen"], "owner-pick")
        self.assertEqual(self.needs()["status"], "ready")
        status, events = self.infer()
        self.assertEqual(status, 200)
        self.assertEqual(events[-1], {"type": "done", "provider": "claude", "model": "claude-sonnet",
                                      "tier": "standard", "tested_on": "claude-sonnet", "chosen": "owner-pick",
                                      "usage": {"input": 3, "output": 1}})
        sent = json.loads(self.claude.requests[-1]["body"])
        self.assertEqual(sent["abilities"], ["web_search"])
        self.assertTrue(sent["stream"])

    def test_chatgpt_only_needs_owner(self):
        self.write_apps([self.chatgpt.app()])
        need = self.needs()
        self.assertEqual(need["status"], "needs_owner")
        self.assertEqual(need["offered"]["model"], "gpt-standard")
        self.assertEqual(self.infer()[1]["code"], "needs_owner")
        self.assertFalse(any(r["path"] == "/api/infer" for r in self.chatgpt.requests))

    def test_both_exact_tested_model_beats_provider_order(self):
        self.write_apps([self.chatgpt.app(), self.claude.app()])
        self.request("/v1/owner/provider-order", {"providers": ["chatgpt", "claude"]}, owner=True)
        need = self.needs()
        self.assertEqual((need["status"], need["route"], need["offered"]["provider"]), ("needs_owner", None, "claude"))
        self.write_apps([self.chatgpt.app(local=True), self.claude.app(local=True)])
        self.assertEqual(self.needs()["route"]["provider"], "claude")

    def test_neither_box(self):
        self.write_apps([])
        need = self.needs()
        self.assertEqual(need["status"], "needs_owner")
        self.assertNotIn("offered", need)
        self.assertIn("fix_url", self.infer()[1])

    def test_swap_never_waits_until_tested_connected(self):
        self.need["swap"] = "never"
        self.write_apps([self.chatgpt.app()])
        self.assertEqual(self.needs()["status"], "blocked")
        self.assertNotIn("offered", self.needs())
        self.assertEqual(self.approve()[0], 409)
        self.write_apps([self.chatgpt.app(), self.claude.app()])
        need = self.needs()
        self.assertEqual((need["status"], need["route"], need["offered"]["model"]), ("needs_owner", None, "claude-sonnet"))
        self.pick()
        self.assertEqual(self.needs()["status"], "ready")

    def test_install_swap_recorded_once_reused_and_survives_restart(self):
        self.write_apps([self.chatgpt.app()])
        self.assertEqual(self.needs()["status"], "needs_owner")
        self.assertEqual(self.approve()[0], 200)
        before = self.router.state_file.read_bytes()
        for _ in range(2):
            self.assertEqual(self.infer()[1][-1]["chosen"], "owner-swap")
        self.assertEqual(before, self.router.state_file.read_bytes())
        reloaded = Router(self.apps_file, self.root / "data", self.grants_file)
        self.assertEqual(reloaded.needs("reader")["models"][0]["route"]["model"], "gpt-standard")
        self.assertEqual(len(reloaded.routes()["routes"]), 1)

    def test_one_run_override_not_persisted_and_consumed(self):
        self.write_apps([self.claude.app(), self.chatgpt.app()])
        self.pick()
        before = self.router.state_file.read_bytes()
        status, approval = self.approve(scope="run")
        self.assertEqual(status, 200)
        headers = {"X-Wizard-Override": approval["override"]}
        self.assertEqual(self.infer(headers)[1][-1]["provider"], "chatgpt")
        self.assertEqual(self.infer(headers)[0], 403)
        self.assertEqual(self.infer()[1][-1]["provider"], "claude")
        self.assertEqual(before, self.router.state_file.read_bytes())
        self.assertEqual(Router(self.apps_file, self.root / "data", self.grants_file).overrides, {})

    def test_run_override_bound_to_app_feature_and_expiry(self):
        self.write_apps([self.claude.app(), self.chatgpt.app()])
        token = self.approve(scope="run")[1]["override"]
        self.router.overrides[token]["expires"] = 0
        self.assertEqual(self.infer({"X-Wizard-Override": token})[0], 403)

    def test_run_override_not_reusable_under_concurrency(self):
        self.write_apps([self.claude.app(), self.chatgpt.app()])
        token = self.approve(scope="run")[1]["override"]
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.infer({"X-Wizard-Override": token})[0])) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), [200, 403])

    def test_effective_unknown_model_fails_closed(self):
        self.pick()
        self.claude.effective_model = "unknown-model"
        status, events = self.infer()
        self.assertEqual(status, 200)
        self.assertEqual(events[-1]["code"], "provider_error")
        self.assertFalse(any(e["type"] == "done" for e in events))

    def test_missing_effective_model_and_bad_stream_fail_closed(self):
        self.pick()
        for mode in ("no-model", "missing", "malformed", "oversize"):
            with self.subTest(mode=mode):
                self.claude.mode = mode
                events = self.infer()[1]
                self.assertEqual(events[-1]["code"], "provider_error")
                self.assertFalse(any(e["type"] == "done" for e in events))

    def test_sse_text_arrives_before_provider_done(self):
        self.pick()
        self.claude.mode = "pause"
        req = Request(self.url + "/v1/models/ask/run", data=b'{"messages":[]}', headers={"X-Wizard-App": "reader"})
        with urlopen(req, timeout=2) as res:
            self.assertEqual(res.readline(), b"event: delta\n")
            self.assertIn(b"hello", res.readline())
            self.assertFalse(self.claude.release.is_set())
            self.claude.release.set()
            self.assertIn(b'"type": "done"', res.read())

    def test_no_runtime_failover_signed_out_expired_limit(self):
        self.write_apps([self.claude.app(), self.chatgpt.app()])
        self.pick()
        for state, code in (("not_connected", "signed_out"), ("expired", "expired"), ("error", "limit")):
            with self.subTest(state=state):
                self.claude.status, self.claude.error = state, {"code": "limit"}
                self.assertEqual(self.infer()[1]["code"], code)
                self.assertEqual(self.needs()["route"]["provider"], "claude")
        self.assertFalse(any(r["path"] == "/api/infer" for r in self.chatgpt.requests))

    def test_http_provider_errors_and_error_event(self):
        self.pick()
        for code, expected in ((401, "signed_out"), (403, "expired"), (429, "limit"), (500, "provider_error")):
            self.claude.infer_status = code
            self.assertEqual(self.infer()[1][-1]["code"], expected)
        self.claude.infer_status, self.claude.mode = 200, "error"
        self.assertEqual(self.infer()[1][-1]["code"], "limit")

    def test_unreachable_routed_provider_does_not_switch(self):
        self.pick()
        self.write_apps([self.chatgpt.app()])
        self.assertEqual(self.infer()[1]["code"], "unreachable")

    def test_grants_report_only_logs_unknown_without_token(self):
        with self.assertLogs("router", level="WARNING") as logs:
            status, _ = self.request("/v1/needs", headers={"X-Wizard-Grant": "fixture-secret"})
        self.assertEqual(status, 200)
        self.assertNotIn("fixture-secret", "".join(logs.output))
        self.assertIn("report-only", "".join(logs.output))

    def test_grants_enforced_identity_ignores_spoofed_app_and_reloads(self):
        row = {"from": "reader", "sha256": hashlib.sha256(b"fixture-token").hexdigest()}
        self.write_grants(True, [row])
        self.assertEqual(self.request("/v1/needs")[0], 403)
        headers = {"X-Wizard-Grant": "fixture-token", "X-Wizard-App": "other-app"}
        self.assertEqual(self.request("/v1/needs", headers=headers)[1]["app"], "reader")
        self.write_grants(True)
        self.assertEqual(self.request("/v1/needs", headers=headers)[0], 403)

    def test_invalid_grants_do_not_disable_enforcement(self):
        self.grants_file.write_text("{")
        self.assertEqual(self.request("/v1/needs")[0], 503)
        self.grants_file.unlink()
        self.assertEqual(self.request("/v1/needs")[0], 503)

    def test_outgoing_grant_is_router_grant_not_caller(self):
        self.pick()
        self.claude.grant = "provider-fixture"
        self.write_grants(False, outgoing={"claude": "provider-fixture"})
        self.assertEqual(self.infer({"X-Wizard-Grant": "caller-fixture"})[1][-1]["type"], "done")
        self.assertEqual(self.claude.requests[-1]["headers"]["X-Wizard-Grant"], "provider-fixture")
        self.write_grants(False, outgoing={"slot:ai-connection": "provider-fixture"})
        self.assertEqual(self.infer()[1][-1]["type"], "done")

    def test_malformed_apps_json_is_safe_error_not_empty_registry(self):
        for data in ("broken", "[]", '{"apps":{}}', '{"apps":[{"id":"reader","requires":{"models":[]}}]}',
                     '{"apps":[{"id":"reader","requires":{"models":{"ask":{"tier":"unknown"}}}}]}'):
            with self.subTest(data=data):
                self.apps_file.write_text(data)
                status, result = self.request("/v1/needs")
                self.assertEqual(status, 503)
                self.assertEqual(result["code"], "blocked")
        self.assertEqual(self.request("/health", owner=True)[0], 200)

    def test_one_broken_or_unreadable_app_never_blocks_another_apps_run(self):
        # wizard-connection-router#14: an owner-only agent recipe and another app's bad
        # declaration must not take AI away from a healthy app.
        recipes = self.root / "repos"
        private = recipes / "wizardapps/apps/agent-private"
        private.mkdir(parents=True)
        (private / ".wizard-commit").write_text("c" * 40)
        (private / "wizard.md").write_text("---\nid: agent-private\n---\n")
        bad = {"id": "bad", "requires": {"models": {"ask": {"tier": "unknown"}}}}
        agent = {"id": "agent-private", "urn": "agent-private:wizardapps", "commit": "c" * 40, "type": "service"}
        self.write_apps([self.claude.app()], extra=[bad, agent])
        self.pick()
        real = Path.read_text

        def read_text(path, *a, **k):
            if "agent-private" in str(path):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *a, **k)
        from unittest.mock import patch
        with patch.dict(os.environ, {"WIZARD_RECIPES_DIR": str(recipes)}), patch.object(Path, "read_text", read_text):
            self.assertEqual(self.needs()["status"], "ready")
            status, events = self.infer()
            self.assertEqual(status, 200)
            self.assertEqual(events[-1]["type"], "done")
            status, result = self.request("/v1/owner/needs/reader", owner=True)
            self.assertEqual(status, 200, result)
            self.assertEqual(result["models"][0]["feature"], "ask")
            status, result = self.request("/v1/owner/needs/bad", owner=True)
            self.assertEqual((status, result["code"]), (503, "blocked"))

    def test_private_data_only_owner_marked_providers_even_after_approval(self):
        self.need["private_data"] = True
        self.write_apps([self.claude.app(), self.chatgpt.app()])
        self.assertEqual(self.needs()["status"], "needs_owner")
        self.assertNotIn("offered", self.needs())
        self.assertEqual(self.approve()[0], 409)
        self.write_apps([self.claude.app(), self.chatgpt.app(private=True)])
        self.assertEqual(self.needs()["offered"]["provider"], "chatgpt")
        self.assertEqual(self.approve()[0], 200)
        self.write_apps([self.claude.app(), self.chatgpt.app(private=False)])
        self.assertEqual(self.infer()[1]["code"], "blocked")

    def test_private_data_runs_on_a_standard_store_attested_relay_provider(self):
        # wizard-tinfoil's registry entry as the App Manager writes it: no owner `private` mark, `source: standard`,
        # and its wizard.md's private_inference block.
        self.need["private_data"] = True
        fake = self.provider("wizard-tinfoil", [model("kimi-k3", abilities=["web_search"])])
        tinfoil = dict(fake.app(), provides=["ai-connection", "tinfoil-api-key", "private-inference"],
                       source="standard", private_inference={"kind": "attested-relay", "client": "tinfoil",
                                                             "relay_port": 8090})
        del tinfoil["private"]
        self.write_apps([self.claude.app(), tinfoil])
        self.assertEqual(self.needs()["offered"]["provider"], "wizard-tinfoil")
        self.assertEqual(self.approve("wizard-tinfoil", "kimi-k3")[0], 200)
        status, events = self.infer()
        self.assertEqual(status, 200)
        self.assertEqual(events[-1]["provider"], "wizard-tinfoil")
        # No recorded source, an app the owner installed from elsewhere, or another kind: not private (fails closed).
        no_source = dict(tinfoil)
        del no_source["source"]
        for app in (no_source, dict(tinfoil, source="owner-private"),
                    dict(tinfoil, private_inference={"kind": "self-declared"}),
                    dict(tinfoil, private_inference="attested-relay")):
            self.write_apps([self.claude.app(), app])
            self.assertEqual(self.infer()[1]["code"], "blocked")

    def test_missing_abilities_excludes_offers_and_blocks_existing(self):
        self.claude.models[0]["abilities"] = []
        self.assertEqual(self.needs()["status"], "needs_owner")
        self.claude.models[0]["abilities"] = ["web_search"]
        self.pick()
        self.assertEqual(self.infer(body={"messages": [], "abilities": ["shell"]})[0], 400)
        self.claude.models[0]["abilities"] = []
        self.assertEqual(self.infer()[1]["code"], "blocked")

    def test_provider_order_and_standing_in_tier(self):
        self.need["tested_on"] = "missing-model"
        self.write_apps([self.claude.app(), self.chatgpt.app()])
        self.request("/v1/owner/provider-order", {"providers": ["chatgpt", "claude"]}, owner=True)
        self.assertEqual(self.needs()["offered"]["provider"], "chatgpt")
        self.need["tier"] = "frontier"
        self.write_apps([self.chatgpt.app()])
        self.assertTrue(self.needs()["offered"]["standing_in"])
        self.assertEqual(self.needs()["offered"]["tier"], "standard")
        self.assertEqual(self.approve()[0], 200)
        self.assertEqual(self.infer()[1][-1]["tier"], "standard")

    def test_tested_on_update_invalidates_only_affected_feature(self):
        self.app["requires"]["models"]["other"] = dict(self.need)
        self.write_apps([self.claude.app(local=True)])
        self.needs()
        self.assertEqual(len(self.router.routes()["routes"]), 2)
        original = self.router.routes()["routes"]
        self.need["tested_on"] = "new-model"
        self.write_apps([self.claude.app(local=True)])
        self.assertEqual(self.needs()["status"], "needs_owner")
        remaining = self.router.routes()["routes"]
        self.assertEqual(remaining, [r for r in original if r["feature"] == "other"])

    def test_owner_routes_refuse_proxy_and_app_headers(self):
        for header in ("tailscale-user-login", "X-Forwarded-For", "Forwarded", "X-Real-IP", "CF-Ray", "Origin", "X-Wizard-Grant", "X-Wizard-App"):
            with self.subTest(header=header):
                self.assertEqual(self.request("/v1/owner/routes", headers={header: "fixture"}, owner=True)[0], 403)
                self.assertEqual(self.request("/v1/owner/approve", {}, headers={header: "fixture"}, owner=True)[0], 403)
        self.assertEqual(self.request("/v1/owner/routes", owner=True)[0], 200)

    def test_owner_approval_invalid_payload_and_order(self):
        for body in ({}, {"app": []}, {"app": "reader", "feature": "ask", "provider": "chatgpt", "model": "gpt", "scope": "forever"}):
            self.assertEqual(self.request("/v1/owner/approve", body, owner=True)[0], 400)
        self.assertEqual(self.request("/v1/owner/provider-order", {"providers": ["chatgpt", "chatgpt"]}, owner=True)[0], 400)

    def test_service_forwards_method_body_query_and_router_grant(self):
        service = {"id": "scraper", "status": "running", "provides": ["web-scraping"], "mcp": {"url": self.chatgpt.url + "/mcp"}}
        self.app["requires"]["services"] = [{"slot": "web-scraping", "optional": True, "recommend": "scraper"}]
        self.write_apps([self.claude.app()], [service], {"web-scraping": {"default": "scraper"}})
        self.write_grants(False, outgoing={"scraper": "service-fixture"})
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            status, result = self.request("/v1/services/web-scraping/fetch?q=one", {"input": "hello"}, method=method,
                                          headers={"Authorization": "do-not-forward"})
            self.assertEqual(status, 200)
            self.assertEqual(result["method"], method)
            self.assertEqual(result["path"], "/fetch?q=one")
            self.assertEqual(result["grant"], "service-fixture")
            self.assertIsNone(result["authorization"])
        self.assertEqual(self.request("/v1/services/other/fetch")[0], 403)
        self.assertEqual(self.request("/v1/services/web-scraping/%2e%2e/evil")[0], 400)

    def test_service_proxy_cannot_bypass_model_approval(self):
        self.app["requires"]["services"] = [{"slot": "ai-connection"}]
        self.write_apps([self.claude.app()], slots={"ai-connection": {"default": "claude"}})
        status, result = self.request("/v1/services/ai-connection/api/infer", {"model": "unapproved"})
        self.assertEqual(status, 403)
        self.assertEqual(result["code"], "blocked")
        self.assertFalse(any(r["path"] == "/api/infer" for r in self.claude.requests))

    def test_service_route_does_not_switch_silently(self):
        service = {"id": "scraper", "status": "running", "provides": ["web-scraping"], "mcp": {"url": self.chatgpt.url + "/mcp"}}
        self.app["requires"]["services"] = [{"slot": "web-scraping"}]
        self.write_apps([], [service], {"web-scraping": {"default": "scraper"}})
        self.request("/v1/needs")
        self.write_apps([], [], {})
        self.assertEqual(self.request("/v1/services/web-scraping/fetch")[1]["code"], "blocked")

    def test_mcp_has_only_readonly_needs_tool(self):
        status, result = self.request("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(status, 200)
        self.assertEqual([t["name"] for t in result["result"]["tools"]], ["connection_needs"])
        _, result = self.request("/mcp", {"id": 2, "method": "tools/call", "params": {"name": "connection_needs"}})
        self.assertEqual(json.loads(result["result"]["content"][0]["text"])["app"], "reader")

    def test_request_cannot_override_model_or_provider(self):
        for key in ("model", "provider", "chosen", "tools"):
            self.assertEqual(self.infer(body={"messages": [], key: "injected"})[0], 400)

    def test_invalid_provider_model_metadata_is_not_matched(self):
        self.claude.models = [{"id": "claude-sonnet", "tier": "frontier"}]
        self.assertEqual(self.needs()["status"], "needs_owner")
        self.assertEqual(self.approve("claude", "claude-sonnet")[0], 409)

    def test_atomic_state_has_no_temporary_files_or_tokens(self):
        self.pick()
        self.needs()
        self.assertEqual(sorted(p.name for p in self.router.state_file.parent.iterdir()), ["routes.json"])
        state = json.loads(self.router.state_file.read_text())
        self.assertEqual(state["schema"], 1)
        self.assertNotIn("token", self.router.state_file.read_text())
        self.assertEqual(self.router.state_file.stat().st_mode & 0o777, 0o600)

    def test_owner_pick_changes_existing_match(self):
        self.write_apps([self.claude.app(local=True), self.chatgpt.app()])
        self.assertEqual(self.needs()["route"]["chosen"], "match")
        self.assertEqual(self.approve()[1]["route"]["chosen"], "owner-pick")
        self.assertEqual(self.infer()[1][-1]["chosen"], "owner-pick")

    def test_install_swap_does_not_return_to_newly_connected_tested_model(self):
        self.write_apps([self.chatgpt.app()])
        self.approve()
        self.write_apps([self.claude.app(), self.chatgpt.app()])
        self.assertEqual(self.needs()["route"]["provider"], "chatgpt")
        self.assertEqual(self.infer()[1][-1]["provider"], "chatgpt")

    def test_one_run_override_is_app_and_feature_bound(self):
        other = {"id": "other-app", "requires": {"models": {"ask": dict(self.need)}}}
        self.app["requires"]["models"]["second"] = dict(self.need)
        self.write_apps([self.claude.app(), self.chatgpt.app()], [other])
        token = self.approve(scope="run")[1]["override"]
        with self.assertRaises(Fault) as raised:
            self.router.prepare_run("other-app", "ask", {"messages": []}, token)
        self.assertEqual(raised.exception.status, 403)
        with self.assertRaises(Fault):
            self.router.prepare_run("reader", "second", {"messages": []}, token)
        self.assertEqual(self.infer({"X-Wizard-Override": token})[1][-1]["type"], "done")

    def test_tested_on_update_rematches_exact_model(self):
        self.write_apps([self.claude.app(local=True), self.chatgpt.app(local=True)])
        self.needs()
        self.need["tested_on"] = "gpt-standard"
        self.write_apps([self.claude.app(local=True), self.chatgpt.app(local=True)])
        self.assertEqual(self.infer()[1][-1]["provider"], "chatgpt")
        self.assertEqual(self.needs()["route"]["chosen"], "match")

    def test_unknown_app_and_undeclared_feature_are_blocked(self):
        self.write_grants(False)
        self.assertEqual(self.request("/v1/needs", headers={"X-Wizard-App": "not-installed"})[0], 403)
        self.assertEqual(self.request("/v1/models/other/run", {"messages": []})[0], 404)

    def test_agent_binding_passed_through_without_agent_dependency(self):
        self.app["agent_binding"] = {"required": True, "purpose": "Where recaps go"}
        self.write_apps([self.claude.app()])
        self.pick()
        self.assertEqual(self.request("/v1/needs")[1]["agent_binding"], self.app["agent_binding"])
        self.assertEqual(self.infer()[1][-1]["type"], "done")

    def test_mcp_gateway_without_app_identity_lists_tools(self):
        # wizard-os 389 O3: the Agent Service gateway sends neither X-Wizard-App nor (until the App Manager writes its
        # key) a grant. Report-only mode answered its tools/list with 400, so the router vanished from the agent.
        self.write_grants(False)
        anon = {"X-Wizard-App": "", "X-Wizard-Grant": ""}
        status, response = self.request("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers=anon)
        self.assertEqual(status, 200)
        status, response = self.request("/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=anon)
        self.assertEqual((status, [t["name"] for t in response["result"]["tools"]]), (200, ["connection_needs"]))
        # An app's needs are never served to a caller that names no app.
        status, response = self.request("/mcp", {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                                 "params": {"name": "connection_needs"}}, headers=anon)
        self.assertEqual(status, 200)
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(json.loads(response["result"]["content"][0]["text"])["code"], "blocked")
        self.assertNotIn("reader", json.dumps(response))
        # Non-MCP app routes still require an identity in report-only mode.
        self.assertEqual(self.request("/v1/needs", headers=anon)[0], 400)

    def test_mcp_gateway_host_row_lists_tools_under_enforcement(self):
        key = "gateway-fixture-key"
        rows = [{"from": "host:agent-service", "sha256": hashlib.sha256(key.encode()).hexdigest()},
                {"from": "reader", "sha256": hashlib.sha256(b"default-fixture").hexdigest()}]
        for enforce in (False, True):
            self.write_grants(enforce, rows)
            # One valid host row must not poison existing app or owner reads in either mode.
            self.assertEqual(self.request("/v1/needs")[0], 200)
            self.assertEqual(self.request("/v1/owner/needs/reader", owner=True)[0], 200)
        gw = {"X-Wizard-App": "", "X-Wizard-Grant": key}
        status, response = self.request("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=gw)
        self.assertEqual((status, len((response.get("result") or {}).get("tools", []))), (200, 1), response)
        status, response = self.request("/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                 "params": {"name": "connection_needs"}}, headers=gw)
        self.assertTrue(response["result"]["isError"])
        # The gateway row is not an app: app routes refuse it, other rows keep working (the file is not rejected).
        self.assertEqual(self.request("/v1/needs", headers=gw)[0], 403)
        self.assertEqual(self.request("/v1/models/ask/run", {"messages": []}, headers=gw)[0], 403)
        self.assertEqual(self.request("/v1/services/web-scraping/x", headers=gw)[0], 403)
        # Enforcement unchanged: no grant (or a spoofed app name) is still refused before any MCP method.
        self.assertEqual(self.request("/mcp", {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                                      headers={"X-Wizard-App": "reader", "X-Wizard-Grant": ""})[0], 403)

    def test_mcp_initialize_and_notifications(self):
        status, response = self.request("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(status, 200)
        self.assertEqual(response["result"]["serverInfo"]["name"], "wizard-connection-router")
        self.assertEqual(self.request("/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})[0], 202)

    def test_invalid_persisted_state_refuses_start(self):
        self.router.state_file.parent.mkdir()
        self.router.state_file.write_text("{\"schema\":1}")
        with self.assertRaises(ValueError):
            Router(self.apps_file, self.root / "data", self.grants_file)

    # DECISIONS #118 / humanitylabs-org/wizard-os#1617: only an owner action sets a route to a cloud provider.
    def test_cloud_tested_model_needs_owner_until_owner_approves(self):
        need = self.needs()
        self.assertEqual(need["status"], "needs_owner")
        self.assertIsNone(need["route"])
        self.assertEqual((need["offered"]["provider"], need["offered"]["model"]), ("claude", "claude-sonnet"))
        self.assertFalse(need["offered"]["standing_in"])
        self.assertEqual(self.router.routes()["routes"], [])
        self.assertFalse(self.router.state_file.exists())
        status, data = self.infer()
        self.assertEqual((status, data["code"]), (409, "needs_owner"))
        self.assertIn("Owner action is required", data["message"])
        self.assertFalse(any(r["path"] == "/api/infer" for r in self.claude.requests))
        self.assertEqual(self.pick()["route"]["chosen"], "owner-pick")
        self.assertEqual(self.infer()[1][-1]["provider"], "claude")
        saved = json.loads(self.router.state_file.read_text())["routes"]["reader/ask"]
        self.assertEqual((saved["provider"], saved["chosen"]), ("claude", "owner-pick"))

    def test_cloud_tested_model_one_run_override_still_works(self):
        token = self.approve("claude", "claude-sonnet", scope="run")[1]["override"]
        self.assertEqual(self.infer({"X-Wizard-Override": token})[1][-1]["chosen"], "owner-pick")
        self.assertEqual(self.infer()[1]["code"], "needs_owner")
        self.assertEqual(self.router.routes()["routes"], [])

    def test_silent_match_saved_by_older_router_is_dropped(self):
        self.router.state_file.parent.mkdir()
        old = {"app": "reader", "feature": "ask", "provider": "claude", "model": "claude-sonnet",
               "tested_on": "claude-sonnet", "chosen": "match", "at": 1}
        atomic_json(self.router.state_file, {"schema": 1, "routes": {"reader/ask": old}, "services": {}, "provider_order": []})
        router = Router(self.apps_file, self.root / "data", self.grants_file, timeout=1)
        need = router.needs("reader")["models"][0]
        self.assertEqual((need["status"], need["route"], need["offered"]["model"]), ("needs_owner", None, "claude-sonnet"))
        self.assertEqual(json.loads(router.state_file.read_text())["routes"], {})
        with self.assertRaises(Fault) as raised:
            router.prepare_run("reader", "ask", {"messages": []})
        self.assertEqual(raised.exception.code, "needs_owner")
        # The owner's own picks are kept.
        for chosen in ("owner-pick", "owner-swap"):
            atomic_json(router.state_file, {"schema": 1, "routes": {"reader/ask": dict(old, chosen=chosen)}, "services": {}, "provider_order": []})
            router = Router(self.apps_file, self.root / "data", self.grants_file, timeout=1)
            self.assertEqual(router.needs("reader")["models"][0]["status"], "ready")

    def test_local_provider_still_auto_matches(self):
        self.write_apps([self.claude.app(local=True)])
        need = self.needs()
        self.assertEqual((need["status"], need["route"]["chosen"]), ("ready", "match"))
        self.assertEqual(self.infer()[1][-1]["chosen"], "match")
        # A match to a provider that is later no longer marked local is dropped, not used.
        self.write_apps([self.claude.app()])
        self.assertEqual(self.needs()["status"], "needs_owner")
        self.assertEqual(self.router.routes()["routes"], [])
        for flag in (False, "true", 1):
            with self.subTest(local=flag):
                self.write_apps([self.claude.app(local=flag)])
                self.assertEqual(self.needs()["status"], "needs_owner")

    def test_cloud_tested_model_offered_before_local_swap(self):
        local = self.provider("ollama", [model("llama-local", abilities=["web_search"])])
        self.write_apps([local.app(local=True), self.claude.app()])
        need = self.needs()
        self.assertEqual((need["status"], need["offered"]["model"]), ("needs_owner", "claude-sonnet"))
        self.assertFalse(any(r["path"] == "/api/infer" for r in self.claude.requests + local.requests))

    def test_swap_never_with_cloud_tested_model_needs_owner_not_blocked(self):
        self.need["swap"] = "never"
        self.write_apps([self.claude.app(), self.chatgpt.app()])
        need = self.needs()
        self.assertEqual((need["status"], need["offered"]["model"]), ("needs_owner", "claude-sonnet"))
        self.assertEqual(self.approve()[0], 409)
        self.pick()
        self.assertEqual(self.infer()[1][-1]["model"], "claude-sonnet")

    def test_owner_needs_for_installed_app_and_route_after_approval(self):
        self.write_apps([self.chatgpt.app()])
        status, data = self.request("/v1/owner/needs/reader", owner=True)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["models"][0]["status"], "needs_owner")
        self.assertEqual(data["models"][0]["offered"]["provider"], "chatgpt")
        self.assertEqual([p["id"] for p in data["providers"]], ["chatgpt"])
        self.assertEqual(data["providers"][0]["models"][0]["id"], "gpt-standard")
        self.approve("chatgpt", "gpt-standard")
        data = self.request("/v1/owner/needs/reader", owner=True)[1]
        self.assertEqual((data["models"][0]["status"], data["models"][0]["route"]["chosen"]), ("ready", "owner-swap"))
        self.assertEqual(self.request("/v1/owner/needs/missing", owner=True)[0], 403)
        self.assertEqual(self.request("/v1/owner/needs/reader", owner=True, headers={"Origin": "https://x"})[0], 403)
        self.assertEqual(self.request("/v1/owner/needs/reader", owner=True, headers={"X-Forwarded-For": "1.2.3.4"})[0], 403)
        self.assertNotIn("grant", json.dumps(data).lower())


if __name__ == "__main__":
    unittest.main()
