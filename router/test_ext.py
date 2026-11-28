#!/usr/bin/env python3
"""新增驱动测试：dsh（ACP stdio，用假 ACP 服务器）与 hermes-api（SSE，用假 Hermes 服务器）。"""
import asyncio
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path as _P
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROUTER_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROUTER_DIR))

from test_v2 import mk_router  # noqa: E402
from drivers_ext import read_local_hermes, normalize_base  # noqa: E402

FAKE_ACP = r'''#!/usr/bin/env python3
import json, sys
def w(o):
    sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
pending_perm = {}
for line in sys.stdin:
    m = json.loads(line)
    meth, rid, p = m.get("method"), m.get("id"), m.get("params") or {}
    if meth == "initialize":
        w({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentInfo": {"name": "fake"}}})
    elif meth == "session/new":
        assert p["cwd"].startswith("/")
        w({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "S1", "configOptions": [{"id": "model", "currentValue": "x"}]}})
    elif meth == "session/set_config_option":
        w({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif meth == "session/prompt":
        sid = p["sessionId"]
        def up(u): w({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": u}})
        up({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "先想一想\n\n"}})
        up({"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "chrome_open", "kind": "fetch", "status": "pending"})
        w({"jsonrpc": "2.0", "id": 900, "method": "session/request_permission", "params": {"sessionId": sid, "toolCall": {"title": "chrome_open"},
           "options": [{"optionId": "ok1", "kind": "allow_once", "name": "Allow"}, {"optionId": "no", "kind": "reject_once", "name": "Reject"}]}})
        resp = json.loads(sys.stdin.readline())
        assert resp["result"]["outcome"]["optionId"] == "ok1", resp
        up({"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed", "content": [{"type": "content", "content": {"type": "text", "text": "opened"}}]})
        up({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "完成了。\n<<<WBR_REPORT>>>\n"}})
        up({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": '{"status":"success","summary":"dsh ok","step_results":[]}\n<<<END_WBR_REPORT>>>'}})
        w({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif meth == "session/close":
        w({"jsonrpc": "2.0", "id": rid, "result": {}})
'''


class DshDriverTests(unittest.IsolatedAsyncioTestCase):
    async def test_dsh_acp_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake = root / "fake_dsh"
            fake.write_text(FAKE_ACP.replace("#!/usr/bin/env python3", "#!" + sys.executable))
            fake.chmod(0o755)
            agents = [{"id": "dsh", "name": "DSH", "type": "dsh", "dsh_bin": str(fake), "cwd": str(root / "ws"),
                       "model": "workbuddy/m1", "is_default": True, "enabled": True}]
            r = mk_router(root, agents)
            t = r._create_task({"title": "打开网页", "objective": "x", "steps": [{"id": "s1"}]}, agents[0])
            await r._scheduler_tick()
            for _ in range(80):
                await asyncio.sleep(0.1)
                if r.store.get(t["task_id"])["state"] == "done":
                    break
            row = r.store.get(t["task_id"])
            self.assertEqual(row["state"], "done", row)
            self.assertEqual(row["report"]["summary"], "dsh ok")
            lines = "\n".join(l["line"] for l in r.store.logs(t["task_id"]))
            self.assertIn("chrome_open", lines)
            self.assertIn("权限请求", lines)
            self.assertIn("先想一想", lines)
            self.assertTrue((root / "ws").is_dir())


class FakeHermes(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer k123":
            return self._send(401, {"error": "auth"})
        self._send(200, {"ok": True} if self.path == "/health" else {"data": [{"id": "hermes-agent"}]})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        FakeHermes.calls.append((self.path, body))
        if self.headers.get("Authorization") != "Bearer k123":
            return self._send(401, {"error": "auth"})
        if self.path == "/api/sessions":
            return self._send(200, {"session": {"id": "hs1"}})
        if self.path.startswith("/v1/runs/"):
            return self._send(200, {"ok": True})
        if self.path == "/api/sessions/hs1/chat/stream":
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("X-Hermes-Run-Id", "run9"); self.end_headers()
            evs = [("run.started", {}), ("tool.started", {"tool_name": "terminal", "preview": "ls"}),
                   ("approval.request", {"run_id": "run9", "request_id": "rq1", "command": "rm -rf /tmp/x"}),
                   ("tool.completed", {"tool_name": "terminal", "preview": "a b"}),
                   ("assistant.delta", {"delta": "结果如下\n"}),
                   ("assistant.completed", {"content": '结果如下\n<<<WBR_REPORT>>>{"status":"success","summary":"hermes ok","step_results":[]}<<<END_WBR_REPORT>>>'}),
                   ("run.completed", {})]
            for e, d in evs:
                self.wfile.write(f"event: {e}\ndata: {json.dumps(d)}\n\n".encode()); self.wfile.flush()
            return
        self._send(404, {})


class HermesApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_hermes_api_manual_key_end_to_end(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeHermes)
        th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                base = f"http://127.0.0.1:{srv.server_address[1]}/v1"
                agents = [{"id": "h", "name": "Hermes", "type": "hermes-api", "base_url": base, "api_key": "k123",
                           "api_key_source": "manual", "is_default": True, "enabled": True}]
                r = mk_router(root, agents)
                info = r.drivers["h"].test_connection()   # 现在是同步返回结构化 dict（两阶段真探活）
                self.assertTrue(info["health"]["ok"])
                t = r._create_task({"title": "看目录", "objective": "x", "steps": [{"id": "s1"}]}, agents[0])
                await r._scheduler_tick()
                for _ in range(80):
                    await asyncio.sleep(0.1)
                    if r.store.get(t["task_id"])["state"] == "done":
                        break
                row = r.store.get(t["task_id"])
                self.assertEqual(row["state"], "done", row)
                self.assertEqual(row["report"]["summary"], "hermes ok")
                self.assertIn(("/v1/runs/run9/approval", {"choice": "once", "request_id": "rq1"}), FakeHermes.calls)
                agents_listed = r.agents_with_status()
                self.assertNotIn("api_key", agents_listed[0])
                self.assertTrue(agents_listed[0]["_has_key"])
        finally:
            srv.shutdown()

    def test_local_env_and_base_normalize(self):
        self.assertEqual(normalize_base("http://h:8642/v1/"), "http://h:8642")
        self.assertEqual(normalize_base("http://h:8642/v1/chat/completions"), "http://h:8642")
        with tempfile.TemporaryDirectory() as td:
            import os
            old = os.environ.get("HOME"); os.environ["HOME"] = td
            try:
                (Path(td) / ".hermes").mkdir()
                (Path(td) / ".hermes" / ".env").write_text("API_SERVER_KEY=abc\nAPI_SERVER_PORT=9999\n")
                self.assertEqual(read_local_hermes(), ("http://127.0.0.1:9999", "abc"))
            finally:
                if old is not None:
                    os.environ["HOME"] = old


ROOT_DIR = _P(__file__).resolve().parent


class DefaultAgentsTests(unittest.TestCase):
    def test_defaults_do_not_touch_original_folders(self):
        from bridge_service import default_agents
        ags = default_agents(None)
        ids = [a["id"] for a in ags]
        self.assertEqual(ids[:2], ["hermes-api", "dsh"])
        # 默认 Agent 不得写死个人任务目录；运行时 root 本身可能就在该目录下，所以扫源码而非返回值
        src = (ROOT_DIR / "bridge_service.py").read_text(encoding="utf-8")
        body = src[src.index("def default_agents"):]
        body = body[:body.index("\ndef ", 1)] if "\ndef " in body[1:] else body
        for bad in ("Desktop/执行", "执行-001", "执行/", "/Users/hua"):
            self.assertNotIn(bad, body, f"default_agents 不得写死 {bad}")
        self.assertFalse(next(a for a in ags if a["type"] == "watchpaths")["enabled"])


if __name__ == "__main__":
    unittest.main()
