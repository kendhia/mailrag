"""Only temporary fictional vaults. Never contact a running reader or embedding service."""

import json
import re
from unittest.mock import patch

from mailrag.clients.api import TOOLS
from mailrag.clients.integrations import SCOPES, Credentials
from mailrag.documents.document_store import catalog_path
from mailrag.mail.archive_store import archive_path
from mailrag.web import create_app
from tests import test_retrieval


class Integrations(test_retrieval.FictionalVault):
    def setUp(self):
        super().setUp()
        self.remote = "https://node.test:8446"
        self.client = create_app(
            self.index, "owner", "node.test", password=b"demo", gateway=self.gw
        ).test_client()
        self.store = Credentials(self.index)
        self.auth = ("mailrag", "demo")
        self.identity = {"Tailscale-User-Login": "owner"}
        self.mcp = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
        }
        self.body = self.enterContext(
            patch(
                "mailrag.mail.reader.fetch",
                return_value={
                    "plain": "Confidential reply " + "x" * 5000,
                    "html": "",
                    "raw": "original.mime",
                    "root": "",
                },
            )
        )

    def issue(self, *scopes, transport="local"):
        page = self.client.post(
            "/integrations",
            base_url=self.base,
            auth=self.auth,
            headers={"Origin": self.base},
            data={
                "label": "Demo",
                "transport": transport,
                "action": "issue",
                "scope": list(scopes),
                "days": 1,
                "confirm": "yes",
            },
        )
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        return re.search(rb"mr1_[a-f0-9]{16}\.[A-Za-z0-9_-]{43}", page.data)[0].decode()

    def post(self, route, token, payload=None, **kwargs):
        headers = {"Authorization": "Bearer " + token, **kwargs.pop("headers", {})}
        return self.client.post(
            route if route.startswith("/") else "/api/v1/" + route,
            base_url=kwargs.pop("base_url", self.base),
            headers=headers,
            json=payload,
            **kwargs,
        )

    def rpc(self, token, method, params, **kwargs):
        return self.post(
            "/mcp",
            token,
            {"jsonrpc": "2.0", "method": method, "params": params, "id": 1},
            headers=self.mcp,
            **kwargs,
        )

    def test_quick_search_opens_remote_reader_with_separate_web_login(self):
        token = self.issue("mail:search", "mail:metadata", transport="tailnet")
        with patch("mailrag.web.encoder_for", return_value=self.encoder):
            result = self.post(
                "mail/search",
                token,
                {"query": "dentist", "limit": 5},
                base_url=self.remote,
                headers=self.identity,
            )
        self.assertEqual(result.status_code, 200)
        hit = result.json["emails"][0]
        self.assertRegex(hit["id"], r"^[a-f0-9]{64}$")
        self.assertIn("sender", hit)
        self.assertIn("subject", hit)
        self.assertNotIn("excerpt", hit)
        headers = {**self.identity, "Origin": self.remote}
        args = {"base_url": self.remote, "data": {"key": hit["id"]}}
        denied = self.client.post(
            "/read", headers={**headers, "Authorization": "Bearer " + token}, **args
        )
        self.assertEqual(denied.status_code, 401)
        page = self.client.post("/read", headers=headers, auth=self.auth, **args)
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Confidential reply", page.data)

    def test_disabled_and_no_auth_fallback(self):
        for route in ("/api/v1/stats", "/mcp"):
            r = self.client.post(route, base_url=self.base, json={}, auth=self.auth)
            self.assertEqual(r.status_code, 401)
            self.assertIn("Bearer", r.headers["WWW-Authenticate"])
        self.assertFalse(self.store.path.exists())
        self.assertEqual(
            self.client.get("/integrations", base_url=self.base).status_code, 401
        )
        self.assertEqual(
            self.client.post(
                "/integrations", base_url=self.base, auth=self.auth
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                "/integrations",
                base_url=self.remote,
                auth=self.auth,
                headers=self.identity,
            ).status_code,
            403,
        )
        token = self.issue("analytics:read")
        for path in (
            "/gmail/sync",
            "/library/save",
            "/integrations",
            "/read",
            "/attachment",
            "/",
        ):
            self.assertEqual(self.post(path, token, {}).status_code, 401)
        for headers in (
            {"Origin": self.base},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "same-origin"},
        ):
            self.assertEqual(
                self.post("stats", token, {}, headers=headers).status_code, 403
            )
        self.assertEqual(self.post("stats?query=x", token, {}).status_code, 403)
        self.assertEqual(self.post("stats", token[:-4] + "!!!!", {}).status_code, 401)
        self.assertEqual(self.post("stats", token, {}).json["messages"], 3)

    def test_owner_and_token_transport_must_both_match(self):
        local = self.issue("analytics:read")
        remote = self.issue("analytics:read", transport="tailnet")
        self.assertEqual(
            self.post("stats", remote, {}, headers=self.identity).status_code, 401
        )
        for token, headers, code in (
            (local, self.identity, 401),
            (remote, {}, 403),
            (remote, {"Tailscale-User-Login": "other"}, 403),
            (remote, self.identity, 200),
        ):
            self.assertEqual(
                self.post(
                    "stats", token, {}, headers=headers, base_url=self.remote
                ).status_code,
                code,
            )
        self.assertEqual(
            self.post(
                "stats",
                remote,
                {},
                base_url="https://other.test:8446",
                headers=self.identity,
            ).status_code,
            403,
        )

    def test_revoke_expire_rate_and_audit(self):
        token = self.issue("mail:search")
        with patch("mailrag.clients.integrations.RATE", 1):
            self.assertEqual(
                self.post("mail/search", token, {"query": "SECRET_NEEDLE"}).status_code,
                200,
            )
            self.assertEqual(
                self.post("mail/search", token, {"query": "more"}).status_code, 429
            )
        admin = self.client.get("/integrations", base_url=self.base, auth=self.auth)
        self.assertIn(b"search_mail", admin.data)
        for secret in (token.encode(), b"SECRET_NEEDLE", self.key.encode(), b"dentist"):
            self.assertNotIn(secret, admin.data)
            self.assertNotIn(secret, self.store.path.read_bytes())
        with patch("mailrag.clients.integrations.time.time", return_value=4102444800):
            self.assertEqual(
                self.post("mail/search", token, {"query": "q"}).status_code, 401
            )
        r = self.client.post(
            "/integrations",
            base_url=self.base,
            auth=self.auth,
            headers={"Origin": self.base},
            data={"action": "revoke", "id": token[4:20]},
        )
        self.assertEqual(r.status_code, 303)
        self.assertEqual(
            self.post("mail/search", token, {"query": "q"}).status_code, 401
        )

    def test_revocation_while_reading_discards_response(self):
        token = self.issue("mail:read")

        def revoke(key):
            with self.store.connect() as db:
                db.execute("UPDATE clients SET digest=NULL WHERE id=?", (token[4:20],))
            return {"plain": "private synthetic body", "html": ""}

        self.body.side_effect = revoke
        response = self.post("mail/read", token, {"id": self.key})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(b"private synthetic body", response.data)

    def test_cache_shared_but_grants_are_not(self):
        a = self.issue("mail:search", "mail:excerpts")
        b = self.issue("mail:search")
        with patch("mailrag.web.encoder_for", return_value=self.encoder) as encoder:
            browser = self.client.post(
                "/",
                base_url=self.base,
                auth=self.auth,
                headers={"Origin": self.base},
                data={"q": "dentist"},
            )
            self.assertEqual(browser.status_code, 200)
            for token, allowed in ((a, True), (b, False)):
                hit = self.post("mail/search", token, {"query": "dentist"}).json[
                    "emails"
                ][0]
                self.assertEqual("excerpt" in hit, allowed)
            encoder.assert_called_once()

    def test_projections_and_filters(self):
        token = self.issue("mail:search", "documents:search")
        data = self.post("search", token, {"query": "dentist", "limit": 1}).json
        self.assertEqual(set(data["emails"][0]), {"id"})
        self.assertEqual(set(data["documents"][0]), {"id", "section"})
        for query in ("filename:invoice", "is:bookmarked", "from:test", "last month"):
            self.assertEqual(
                self.post("search", token, {"query": query}).status_code, 403
            )
        for name, tool in TOOLS.items():
            if not name.startswith("search_"):
                self.assertEqual(self.post(tool.path, token, {}).status_code, 403)
        self.body.assert_not_called()
        t = self.issue("mail:search", "mail:metadata")
        self.assertEqual(self.post("search", t, {"query": "dentist"}).status_code, 403)
        rows = self.post(
            "search",
            t,
            {"query": "dentist", "scope": "emails", "filters": {"from": "alice"}},
        ).json["emails"]
        self.assertEqual([r["id"] for r in rows], [self.key])
        self.assertNotIn("excerpt", rows[0])

    def test_combined_reuses_vectors_and_reader_is_bounded(self):
        token = self.issue(*SCOPES)
        with patch.object(
            self.encoder, "query_vector", wraps=self.encoder.query_vector
        ) as ask:
            results = self.post("search", token, {"query": "dentist"}).json
            ask.assert_called_once_with("dentist")
        self.assertIn("excerpt", results["emails"][0])
        self.assertNotIn("source", results["emails"][0])
        section = results["documents"][0]
        self.assertEqual(section["id"], self.file_id)
        self.assertIn("dentist", section["excerpt"])
        r = self.post(
            "documents/read", token, {"id": self.file_id, "section": section["section"]}
        )
        self.assertIn("dentist", r.json["text"])
        self.assertEqual(
            self.post(
                "documents/read", token, {"id": self.key, "section": section["section"]}
            ).status_code,
            404,
        )
        r = self.post("mail/read", token, {"id": self.key})
        self.assertEqual(len(r.json["text"]), 4096)
        self.assertEqual(r.json["next_offset"], 4096)
        self.assertNotIn("raw", r.json)
        self.assertIsNone(
            self.post("mail/read", token, {"id": self.key, "offset": 4096}).json[
                "next_offset"
            ]
        )
        self.assertEqual(
            self.post("mail/attachments", token, {"id": self.key}).json["results"][0][
                "id"
            ],
            self.file_id,
        )
        self.assertEqual(
            self.frozen,
            [
                p.read_bytes()
                for p in (
                    self.index,
                    catalog_path(self.index),
                    archive_path(self.index),
                )
            ],
        )

    def test_strict_inputs_and_no_private_errors(self):
        token = self.issue(*SCOPES)
        for bad in (
            {"query": "q", "limit": True},
            {"query": "q", "limit": 11},
            {"query": "in:documents"},
            {"query": "q", "filters": {"scope": "mail"}},
            {"query": "q", "scope": "private"},
            {"query": "q", "raw": True},
        ):
            self.assertEqual(self.post("search", token, bad).status_code, 400)
        for raw in ('{"query":"a","query":"b"}', "[]", "{"):
            self.assertEqual(
                self.post(
                    "search", token, data=raw, content_type="application/json"
                ).status_code,
                400,
            )
        self.assertEqual(self.post("stats", token, data="{}").status_code, 415)
        self.assertEqual(
            self.post("mail/read", token, {"id": "../file"}).status_code, 400
        )
        self.body.side_effect = RuntimeError("DO NOT DISCLOSE")
        reply = self.post("mail/read", token, {"id": self.key})
        self.assertEqual(reply.status_code, 503)
        self.assertNotIn(b"DISCLOSE", reply.data)

    def test_mcp_handshake_scoping_and_transport(self):
        token = self.issue("analytics:read")
        result = self.rpc(token, "initialize", {"protocolVersion": "future"}).json[
            "result"
        ]
        self.assertEqual(result["protocolVersion"], "2025-11-25")
        r = self.post(
            "/mcp",
            token,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=self.mcp,
        )
        self.assertEqual((r.status_code, r.data), (202, b""))
        self.assertEqual(self.rpc(token, "ping", {}).json["result"], {})
        tools = self.rpc(token, "tools/list", {}).json["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["get_archive_stats"])
        for denied in ("get_email", "search", "not_a_tool"):
            self.assertEqual(
                self.rpc(token, "tools/call", {"name": denied}).json["error"]["code"],
                -32602,
            )
        self.assertEqual(
            self.rpc(token, "prompts/list", {}).json["error"]["code"], -32601
        )
        self.assertEqual(
            self.post(
                "/mcp",
                token,
                {},
                headers={**self.mcp, "MCP-Protocol-Version": "unknown"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                "/mcp", base_url=self.base, headers={"Authorization": "Bearer " + token}
            ).status_code,
            405,
        )

    def test_all_advertised_mcp_tools_match_rest(self):
        token = self.issue(*SCOPES)
        tools = self.rpc(token, "tools/list", {}).json["result"]["tools"]
        self.assertEqual(len(tools), len(TOOLS))
        for tool in tools:
            name = tool["name"]
            fields = tool["inputSchema"]["required"]
            values = {
                "id": self.file_id if name == "get_document_section" else self.key,
                "query": "dentist",
                "kind": "mail",
            }
            args = {f: values[f] for f in fields}
            with self.subTest(name=name):
                r = self.rpc(token, "tools/call", {"name": name, "arguments": args})
                self.assertEqual(r.status_code, 200)
                self.assertFalse(r.json["result"]["isError"])
                rest = self.post(TOOLS[name].path, token, args)
                self.assertEqual(rest.status_code, 200)
                self.assertEqual(
                    json.loads(r.json["result"]["content"][0]["text"]), rest.json
                )
