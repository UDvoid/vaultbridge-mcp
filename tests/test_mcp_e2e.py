"""End-to-end subprocess tests for `vaultbridge serve` MCP stdio JSON-RPC 2.0 protocol."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SRC_DIR = Path(__file__).resolve().parents[1] / "src"


class TestMcpStdioEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()

        # Outside file for traversal test
        (self.root / "secret_outside.md").write_text("# Outside\nDO_NOT_LEAK\n", encoding="utf-8")

        # Sensitive file inside vault
        (self.vault / "Credentials").mkdir()
        (self.vault / "Credentials" / "keys.md").write_text("# Keys\nAPI_TOKEN_123\n", encoding="utf-8")

        # Valid notes
        (self.vault / "README.md").write_text(
            "# Knowledge Base Home\n\nStart with [[Strategy]] and [[系统架构]].\n#moc #core\n",
            encoding="utf-8",
        )
        (self.vault / "Strategy.md").write_text(
            """---
title: Trading & Research Strategy
tags: [strategy, core]
---

# Trading & Research Strategy

Local-first research pipeline referencing [[系统架构|Architecture]].

## Risk Checklist

Always verify boundaries before execution.
""",
            encoding="utf-8",
        )
        (self.vault / "系统架构.md").write_text(
            """---
title: 系统架构设计
tags: [架构, core]
---

# 系统架构设计

基于 SQLite FTS5 的本地零依赖检索服务。详见 [[Strategy]] 与 [[README]]。
""",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _spawn_server(self) -> subprocess.Popen[bytes]:
        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(SRC_DIR) + (os.pathsep + existing_pp if existing_pp else "")
        return subprocess.Popen(
            [sys.executable, "-m", "vaultbridge", "serve", "--vault", str(self.vault)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )

    @staticmethod
    def _send_ndjson(proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> None:
        assert proc.stdin is not None
        line = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
        proc.stdin.write(line)
        proc.stdin.flush()

    @staticmethod
    def _recv_ndjson(proc: subprocess.Popen[bytes]) -> dict[str, Any]:
        assert proc.stdout is not None
        raw = proc.stdout.readline()
        if not raw:
            raise AssertionError("Unexpected EOF from MCP server stdout")
        return json.loads(raw.decode("utf-8"))

    def test_full_mcp_handshake_and_all_5_tools(self) -> None:
        proc = self._spawn_server()
        try:
            # 1. initialize
            self._send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "test-client", "version": "1.0.0"},
                    },
                },
            )
            init_resp = self._recv_ndjson(proc)
            self.assertEqual(init_resp["id"], 1)
            self.assertEqual(init_resp["result"]["protocolVersion"], "2024-11-05")
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "vaultbridge-mcp")
            self.assertIn("tools", init_resp["result"]["capabilities"])

            # 2. notifications/initialized (must not produce a response)
            self._send_ndjson(
                proc,
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            )

            # 3. ping
            self._send_ndjson(proc, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
            ping_resp = self._recv_ndjson(proc)
            self.assertEqual(ping_resp, {"jsonrpc": "2.0", "id": 2, "result": {}})

            # 4. tools/list
            self._send_ndjson(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
            list_resp = self._recv_ndjson(proc)
            tool_names = [t["name"] for t in list_resp["result"]["tools"]]
            self.assertEqual(
                tool_names,
                ["vb_brief", "vb_search", "vb_get", "vb_related", "vb_status"],
            )

            # 5. tools/call -> vb_status
            self._send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "vb_status", "arguments": {"check_stale": True}},
                },
            )
            status_resp = self._recv_ndjson(proc)
            self.assertFalse(status_resp["result"]["isError"])
            status_data = json.loads(status_resp["result"]["content"][0]["text"])
            self.assertEqual(status_data["indexed_notes"], 3)
            self.assertTrue(status_data["fts5_available"])
            self.assertFalse(status_data["staleness"]["needs_reindex"])

            # 6. tools/call -> vb_brief
            self._send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "vb_brief", "arguments": {"topic": "架构"}},
                },
            )
            brief_resp = self._recv_ndjson(proc)
            self.assertFalse(brief_resp["result"]["isError"])
            brief_data = json.loads(brief_resp["result"]["content"][0]["text"])
            self.assertEqual(brief_data["stats"]["notes"], 3)
            self.assertEqual(brief_data["topic_matches"][0]["path"], "系统架构.md")

            # 7. tools/call -> vb_search (Chinese + English)
            self._send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "vb_search", "arguments": {"query": "FTS5 检索"}},
                },
            )
            search_resp = self._recv_ndjson(proc)
            self.assertFalse(search_resp["result"]["isError"])
            search_data = json.loads(search_resp["result"]["content"][0]["text"])
            self.assertEqual(search_data["count"], 1)
            self.assertEqual(search_data["results"][0]["path"], "系统架构.md")

            # 8. tools/call -> vb_get (valid heading slice)
            self._send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "vb_get",
                        "arguments": {"path": "Strategy.md", "heading": "Risk Checklist"},
                    },
                },
            )
            get_resp = self._recv_ndjson(proc)
            self.assertFalse(get_resp["result"]["isError"])
            get_data = json.loads(get_resp["result"]["content"][0]["text"])
            self.assertIn("Always verify boundaries", get_data["content"])

            # 9. tools/call -> vb_get (path traversal MUST be blocked)
            self._send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {
                        "name": "vb_get",
                        "arguments": {"path": "../secret_outside.md"},
                    },
                },
            )
            trav_resp = self._recv_ndjson(proc)
            self.assertTrue(trav_resp["result"]["isError"])
            self.assertIn("PathAccessError", trav_resp["result"]["content"][0]["text"])

            # 10. tools/call -> vb_get (sensitive Credentials/ MUST be blocked)
            self._send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "vb_get",
                        "arguments": {"path": "Credentials/keys.md"},
                    },
                },
            )
            cred_resp = self._recv_ndjson(proc)
            self.assertTrue(cred_resp["result"]["isError"])
            self.assertIn("PathAccessError", cred_resp["result"]["content"][0]["text"])

            # 11. tools/call -> vb_related
            self._send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "vb_related", "arguments": {"path": "Strategy.md"}},
                },
            )
            rel_resp = self._recv_ndjson(proc)
            self.assertFalse(rel_resp["result"]["isError"])
            rel_data = json.loads(rel_resp["result"]["content"][0]["text"])
            self.assertIn("README.md", {b["path"] for b in rel_data["backlinks"]})
            self.assertIn("系统架构.md", {o["path"] for o in rel_data["outgoing_links"]})

            # 12. Protocol error checks: unknown method & unknown tool & bad JSON
            self._send_ndjson(proc, {"jsonrpc": "2.0", "id": 11, "method": "no/such_method"})
            err_method = self._recv_ndjson(proc)
            self.assertEqual(err_method["error"]["code"], -32601)

            self._send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {"name": "vb_nonexistent", "arguments": {}},
                },
            )
            err_tool = self._recv_ndjson(proc)
            self.assertEqual(err_tool["error"]["code"], -32602)

            assert proc.stdin is not None
            proc.stdin.write(b"{broken json\n")
            proc.stdin.flush()
            err_parse = self._recv_ndjson(proc)
            self.assertEqual(err_parse["error"]["code"], -32700)

            # Close stdin for clean shutdown
            proc.stdin.close()
            stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            rc = proc.wait(timeout=10)
            self.assertEqual(rc, 0, f"Server exited with {rc}, stderr={stderr_out}")
            self.assertEqual(stderr_out.strip(), "")
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_content_length_framing_compatibility(self) -> None:
        proc = self._spawn_server()
        try:
            assert proc.stdin is not None and proc.stdout is not None
            body = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}).encode("utf-8")
            frame = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
            proc.stdin.write(frame)
            proc.stdin.flush()

            hdr = proc.stdout.readline().decode("ascii").strip()
            self.assertTrue(hdr.lower().startswith("content-length:"))
            length = int(hdr.split(":", 1)[1].strip())
            blank = proc.stdout.readline()
            self.assertEqual(blank, b"\r\n")
            resp_body = proc.stdout.read(length)
            resp = json.loads(resp_body.decode("utf-8"))
            self.assertEqual(resp, {"jsonrpc": "2.0", "id": 99, "result": {}})

            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=10), 0)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
