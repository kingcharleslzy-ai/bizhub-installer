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
        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in {"BIZHUB_INSTANCE_URL", "BIZHUB_AI_TOKEN_FILE"}
        }
        self.process = subprocess.Popen(
            [MCP_CONFIG["command"], *MCP_CONFIG["args"]],
            cwd=PLUGIN / MCP_CONFIG.get("cwd", "."),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**clean_env, **self.env},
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
    expected_token = "ai_key_synthetic:ai_secret_synthetic"
    rule_map = {"health_summary": {"private": 0, "total": 1}, "matrix": [{"scope": "private_code", "count": 0}]}
    cross_redirect = False

    def log_message(self, *_):
        return

    def _json(self, status: int, payload: dict | list):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.cross_redirect:
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.2:19999/api/health")
            self.end_headers()
            return
        if self.path == "/api/health":
            return self._json(200, {"status": "ok", "version": "0.8.0"})
        if self.path == "/backup-status.json":
            return self._json(200, {
                "status": "ok",
                "gap": "since recovery_point",
                "recovery_point": "2026-12-14T00:00:00+00:00",
                "rehearsal": False,
                "offsite_verified": True,
                "site_stage": "live",
            })
        if self.headers.get("Authorization") != f"token {self.expected_token}":
            return self._json(401, {"detail": "authentication required"})
        endpoints = {
            "/api/resource/Warehouse?limit_page_length=100": {"data": [{"name": "Stores - E2E"}]},
            "/api/resource/Sales%20Order?limit_page_length=100": {"data": []},
            "/api/resource/Purchase%20Order?limit_page_length=100": {"data": []},
            "/api/resource/Stock%20Ledger%20Entry?limit_page_length=10": {"data": [{"name": "MAT-SLE-0001"}]},
            "/api/resource/Stock%20Ledger%20Entry?limit_page_length=20": {"data": [{"name": str(i)} for i in range(3)]},
            "/api/attention/rule-map": self.rule_map,
            "/api/bots/catalog": {"bots": [{"id": "supervisor"}]},
            "/api/auth/me": {"authenticated": True, "erpnext_user": "bizhub-ai@e2e.local"},
        }
        return self._json(200, endpoints.get(self.path, {}))

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        self.calls.append((self.path, body))
        if (self.headers.get("X-BizHub-Request") != "1"
                or self.headers.get("Authorization") != f"token {self.expected_token}"):
            return self._json(403, {"detail": "rejected"})
        if self.path == "/api/business-edits/preview":
            return self._json(200, {"status": "preview_ready", "preview_digest": "d" * 64})
        return self._json(404, {"detail": "missing"})


class BizHubMcpTests(unittest.TestCase):
    def test_exact_bounded_tool_catalog(self):
        self.assertEqual(MCP_CONFIG["env_vars"], ["BIZHUB_INSTANCE_URL", "BIZHUB_AI_TOKEN_FILE"])
        with McpSession() as session:
            initialized = session.request(1, "initialize", {"protocolVersion": "2099", "capabilities": {}})
            self.assertEqual(initialized["result"]["protocolVersion"], "2024-11-05")
            listed = session.request(2, "tools/list")["result"]["tools"]
        self.assertEqual([tool["name"] for tool in listed], [
            "bizhub_bootstrap_status", "bizhub_bootstrap_questions", "bizhub_target_preflight",
            "bizhub_instance_health", "bizhub_backup_status", "bizhub_resource_query", "bizhub_action_preview",
        ])
        self.assertNotIn("bizhub_action_apply", [tool["name"] for tool in listed])
        for tool in listed:
            schema = json.dumps(tool["inputSchema"])
            self.assertNotIn("url", schema.lower())
            self.assertNotIn("shell", schema.lower())
            self.assertTrue(tool["annotations"]["readOnlyHint"])

    def test_bootstrap_is_short_and_reports_real_boundary(self):
        with McpSession() as session:
            status = session.tool(1, "bizhub_bootstrap_status")["structuredContent"]
            questions = session.tool(2, "bizhub_bootstrap_questions", {"stage": "deployment"})["structuredContent"]
            preflight = session.tool(3, "bizhub_target_preflight")["structuredContent"]
        self.assertEqual(status["deployment_model"], "one_company_one_instance")
        self.assertEqual(status["maturity"], "stable")
        self.assertIn("MariaDB 11.8", status["database"])
        self.assertLessEqual(len(questions["questions"]), 2)
        self.assertFalse(preflight["target_verified"])
        self.assertEqual(preflight["scope"], "mcp_host_only")

    def test_instance_reads_and_preview_use_ai_token_file_and_reject_unsafe_files_or_redirects(self):
        FakeBizHub.calls = []
        FakeBizHub.cross_redirect = False
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeBizHub)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as temporary:
                token_file = Path(temporary) / "ai-token.secret"
                token_file.write_text(FakeBizHub.expected_token + "\n", encoding="utf-8")
                token_file.chmod(0o600)
                env = {
                    "BIZHUB_INSTANCE_URL": f"http://127.0.0.1:{server.server_port}",
                    "BIZHUB_AI_TOKEN_FILE": str(token_file),
                }
                with McpSession(env) as session:
                    health = session.tool(1, "bizhub_instance_health")["structuredContent"]
                    backup = session.tool(2, "bizhub_backup_status")["structuredContent"]
                    locations = session.tool(3, "bizhub_resource_query", {"resource": "locations"})["structuredContent"]
                    rule_map = session.tool(4, "bizhub_resource_query", {"resource": "rule_map"})["structuredContent"]
                    bots = session.tool(5, "bizhub_resource_query", {"resource": "bots"})["structuredContent"]
                    movements = session.tool(6, "bizhub_resource_query", {"resource": "inventory", "limit": 10})["structuredContent"]
                    data = {"doctype": "Item", "name": "RAW-MAT-01"}
                    preview = session.tool(7, "bizhub_action_preview", {"action": "master_data", "data": data})["structuredContent"]
                    removed = session.tool(8, "bizhub_action_apply", {"action": "master_data", "preview": preview})
                    FakeBizHub.cross_redirect = True
                    redirected = session.tool(9, "bizhub_resource_query", {"resource": "locations"})
                    FakeBizHub.cross_redirect = False

                # Symlink, FIFO named pipe, and group-readable token files must fail closed immediately without hanging.
                link = Path(temporary) / "linked.secret"
                link.symlink_to(token_file)
                with McpSession({**env, "BIZHUB_AI_TOKEN_FILE": str(link)}) as session:
                    self.assertTrue(session.tool(1, "bizhub_resource_query", {"resource": "locations"})["isError"])
                fifo = Path(temporary) / "pipe.secret"
                os.mkfifo(fifo, 0o600)
                with McpSession({**env, "BIZHUB_AI_TOKEN_FILE": str(fifo)}) as session:
                    self.assertTrue(session.tool(1, "bizhub_resource_query", {"resource": "locations"})["isError"])
                token_file.chmod(0o644)
                with McpSession(env) as session:
                    self.assertTrue(session.tool(1, "bizhub_resource_query", {"resource": "locations"})["isError"])
        finally:
            FakeBizHub.cross_redirect = False
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(health["status"], "ok")
        self.assertEqual(backup["site_stage"], "live")
        self.assertEqual(locations["data"][0]["name"], "Stores - E2E")
        self.assertEqual(load_cli().verify_generic_rule_map(rule_map), 0)
        self.assertEqual(bots["bots"][0]["id"], "supervisor")
        self.assertEqual(movements["data"][0]["name"], "MAT-SLE-0001")
        self.assertEqual(preview["status"], "preview_ready")
        self.assertTrue(removed["isError"])
        self.assertEqual(removed["structuredContent"]["error"], "unknown_tool")
        self.assertTrue(redirected["isError"])
        self.assertEqual([call[0] for call in FakeBizHub.calls], ["/api/business-edits/preview"])
        self.assertNotIn("ai_secret_synthetic", json.dumps([health, backup, locations, rule_map, bots, movements, preview]))

    def test_release_mcp_checks_both_rule_map_formats_and_rejects_private_rules(self):
        cli = load_cli()
        with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), FakeBizHub) as server:
            token_file = Path(tmp) / "ai-token.secret"
            token_file.write_text(FakeBizHub.expected_token + "\n", encoding="utf-8")
            token_file.chmod(0o600)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for manifest, body in [(None, FakeBizHub.rule_map), ("a" * 64, four_sources_map())]:
                    cli.REVIEWED_MANIFEST_SHA256 = manifest
                    args = (cli, ROOT, f"http://127.0.0.1:{server.server_port}", token_file)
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
            {"BIZHUB_INSTANCE_URL": "http://example.com", "BIZHUB_AI_TOKEN_FILE": "/missing"},
        ]
        for env in cases:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), McpSession(env) as session:
                result = session.tool(1, "bizhub_resource_query", {"resource": "locations"})
                self.assertTrue(result["isError"])


if __name__ == "__main__":
    unittest.main()
