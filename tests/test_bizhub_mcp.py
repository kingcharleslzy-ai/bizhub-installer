from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from test_bizhubctl_contract import four_sources_map, load_cli
from ubuntu_release_e2e import exercise_mcp


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "bizhub-core"
MCP_CONFIG = json.loads((PLUGIN / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["bizhub-mcp"]


class McpSession:
    def __init__(self, env: dict[str, str] | None = None):
        self.env = env or {}

    def __enter__(self) -> "McpSession":
        self.process = subprocess.Popen(
            [MCP_CONFIG["command"], *MCP_CONFIG["args"]],
            cwd=PLUGIN / MCP_CONFIG.get("cwd", "."),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, **self.env},
        )
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.process.stdin.close()
        self.process.wait(timeout=3)
        stderr = self.process.stderr.read()
        self.process.stdout.close()
        self.process.stderr.close()
        if self.process.returncode != 0:
            raise AssertionError(stderr)

    def request(self, request_id: int, method: str, params=None):
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()
        return json.loads(self.process.stdout.readline())

    def tool(self, request_id: int, name: str, arguments: dict | None = None):
        return self.request(request_id, "tools/call", {"name": name, "arguments": arguments or {}})["result"]


class FakeBizHub(BaseHTTPRequestHandler):
    calls: list[tuple[str, dict]] = []
    rule_map = {"health_summary": {"private": 0, "total": 1}, "matrix": [{"scope": "private_code", "count": 0}]}

    def log_message(self, *_):
        return

    def _json(self, status: int, payload: dict | list, cookie: bool = False):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if cookie:
            self.send_header("Set-Cookie", "sid=test-erp-session; HttpOnly; SameSite=Lax; Path=/")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/health":
            return self._json(200, {"status": "ok", "version": "0.2.0"})
        if self.headers.get("Cookie") != "sid=test-erp-session":
            return self._json(401, {"detail": "authentication required"})
        endpoints = {
            "/api/resource/Warehouse?limit_page_length=100": {"data": [{"name": "Stores - E2E"}]},
            "/api/resource/Sales%20Order?limit_page_length=100": {"data": []},
            "/api/resource/Purchase%20Order?limit_page_length=100": {"data": []},
            "/api/resource/Stock%20Ledger%20Entry?limit_page_length=10": {"data": [{"name": "MAT-SLE-0001"}]},
            "/api/resource/Stock%20Ledger%20Entry?limit_page_length=20": {"data": [{"name": str(i)} for i in range(3)]},
            "/api/attention/rule-map": self.rule_map,
            "/api/bots/catalog": {"bots": [{"id": "supervisor"}]},
            "/api/auth/me": {"authenticated": True, "erpnext_user": "admin@e2e.local"},
        }
        return self._json(200, endpoints.get(self.path, {}))

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        self.calls.append((self.path, body))
        if self.path == "/api/method/login":
            return self._json(200, {"message": "Logged In"}, cookie=True)
        if self.headers.get("X-BizHub-Request") != "1" or self.headers.get("Cookie") != "sid=test-erp-session":
            return self._json(403, {"detail": "rejected"})
        if self.path == "/api/business-edits/preview":
            return self._json(200, {"status": "preview_ready", "preview_digest": "d" * 64})
        if self.path == "/api/business-edits/apply":
            return self._json(200, {"status": "applied", "owner_ref": "erpnext:document-owner"})
        return self._json(404, {"detail": "missing"})


class BizHubMcpTests(unittest.TestCase):
    def test_exact_bounded_tool_catalog(self):
        with McpSession() as session:
            initialized = session.request(1, "initialize", {"protocolVersion": "2099", "capabilities": {}})
            self.assertEqual(initialized["result"]["protocolVersion"], "2024-11-05")
            listed = session.request(2, "tools/list")["result"]["tools"]
        self.assertEqual([tool["name"] for tool in listed], [
            "bizhub_bootstrap_status", "bizhub_bootstrap_questions", "bizhub_target_preflight",
            "bizhub_instance_health", "bizhub_resource_query", "bizhub_action_preview", "bizhub_action_apply",
        ])
        for tool in listed:
            schema = json.dumps(tool["inputSchema"])
            self.assertNotIn("url", schema.lower())
            self.assertNotIn("shell", schema.lower())
        self.assertFalse(listed[-1]["annotations"]["readOnlyHint"])

    def test_bootstrap_is_short_and_reports_real_boundary(self):
        with McpSession() as session:
            status = session.tool(1, "bizhub_bootstrap_status")["structuredContent"]
            questions = session.tool(2, "bizhub_bootstrap_questions", {"stage": "deployment"})["structuredContent"]
            preflight = session.tool(3, "bizhub_target_preflight")["structuredContent"]
        self.assertEqual(status["deployment_model"], "one_company_one_instance")
        self.assertEqual(status["maturity"], "implementation_preview")
        self.assertIn("MariaDB 11.8", status["database"])
        self.assertLessEqual(len(questions["questions"]), 2)
        self.assertFalse(preflight["target_verified"])
        self.assertEqual(preflight["scope"], "mcp_host_only")

    def test_instance_reads_preview_and_apply_use_only_configured_origin(self):
        FakeBizHub.calls = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeBizHub)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        with tempfile.TemporaryDirectory() as temporary:
            password = Path(temporary) / "password"
            password.write_text("correct horse battery staple\n", encoding="utf-8")
            password.chmod(0o600)
            env = {
                "BIZHUB_INSTANCE_URL": f"http://127.0.0.1:{server.server_port}",
                "BIZHUB_ADMIN_USERNAME": "admin",
                "BIZHUB_ADMIN_PASSWORD_FILE": str(password),
            }
            with McpSession(env) as session:
                health = session.tool(1, "bizhub_instance_health")["structuredContent"]
                locations = session.tool(2, "bizhub_resource_query", {"resource": "locations"})["structuredContent"]
                rule_map = session.tool(3, "bizhub_resource_query", {"resource": "rule_map"})["structuredContent"]
                bots = session.tool(4, "bizhub_resource_query", {"resource": "bots"})["structuredContent"]
                movements = session.tool(5, "bizhub_resource_query", {"resource": "inventory", "limit": 10})["structuredContent"]
                data = {"doctype": "Item", "name": "RAW-MAT-01"}
                preview = session.tool(6, "bizhub_action_preview", {"action": "master_data", "data": data})["structuredContent"]
                applied = session.tool(7, "bizhub_action_apply", {"action": "master_data", "preview": preview})["structuredContent"]
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(locations["data"][0]["name"], "Stores - E2E")
        self.assertEqual(load_cli().verify_generic_rule_map(rule_map), 0)
        self.assertEqual(bots["bots"][0]["id"], "supervisor")
        self.assertEqual(movements["data"][0]["name"], "MAT-SLE-0001")
        self.assertEqual(applied["status"], "applied")
        self.assertEqual([call[0] for call in FakeBizHub.calls], [
            "/api/method/login", "/api/business-edits/preview", "/api/business-edits/apply",
        ])
        self.assertNotIn("correct horse", json.dumps([health, locations, rule_map, bots, movements, preview, applied]))

    def test_release_mcp_checks_both_rule_map_formats_and_rejects_private_rules(self):
        cli = load_cli()
        with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), FakeBizHub) as server:
            password = Path(tmp) / "password"
            password.write_text("synthetic test\n")
            password.chmod(0o600)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for manifest, body in [(None, FakeBizHub.rule_map), ("a" * 64, four_sources_map())]:
                    cli.REVIEWED_MANIFEST_SHA256 = manifest
                    args = (cli, ROOT, f"http://127.0.0.1:{server.server_port}", "admin", password)
                    with patch.object(FakeBizHub, "rule_map", body):
                        exercise_mcp(*args)
                    if manifest:
                        body["rules"][0]["tag"] = "企业扩展包"
                    else:
                        body = dict(body, matrix=[{"scope": "private_code", "count": 1}])
                    with patch.object(FakeBizHub, "rule_map", body), self.assertRaises(RuntimeError):
                        exercise_mcp(*args)
            finally:
                server.shutdown()
                thread.join(timeout=2)

    def test_missing_or_public_http_configuration_fails_closed(self):
        cases = [
            {},
            {"BIZHUB_INSTANCE_URL": "http://example.com", "BIZHUB_ADMIN_USERNAME": "admin", "BIZHUB_ADMIN_PASSWORD_FILE": "/missing"},
        ]
        for env in cases:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), McpSession(env) as session:
                result = session.tool(1, "bizhub_resource_query", {"resource": "locations"})
                self.assertTrue(result["isError"])


if __name__ == "__main__":
    unittest.main()
