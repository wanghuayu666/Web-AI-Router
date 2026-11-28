#!/usr/bin/env python3
"""Web AI Router 核心协议、调度状态机、安全鉴权与方案 A 自动审阅端到端测试。"""
import asyncio
import json
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path

ROUTER_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROUTER_DIR))

import bridge_service as bs
from router import BrainRouter


class DummyClient:
    def __init__(self, client_id, browser_label):
        self.client_id = client_id
        self.browser_label = browser_label
        self.sent = []

    async def send_json(self, payload):
        self.sent.append(payload)


class BridgeServiceTests(unittest.TestCase):
    def test_dispatch_prompt_general_capabilities(self):
        agent = {"id": "custom-coder", "name": "Claude Code 本地", "role": "全栈编程与系统运维"}
        p = bs.build_dispatch_prompt("帮我写一个 FastAPI 项目并跑测试", agent, "TASK-123456")
        self.assertIn("Claude Code 本地", p)
        self.assertIn("只要是 AI 能做的，本地执行端都能做", p)
        self.assertIn("严禁回复“我无法直接访问你的电脑/文件/终端", p)
        self.assertIn("<<<HERMES_EXEC:TASK-123456>>>", p)

    def test_review_prompt_forbids_task_envelope(self):
        task = {"task_id": "G-1", "title": "Docker 巡检", "objective": "查容器", "steps": [{"id": "s1", "action": "docker ps"}]}
        rep = {"task_id": "G-1", "status": "success", "step_results": [{"id": "s1", "output": "a | b || c | d", "exit_code": 0}]}
        p = bs.build_review_prompt(task, rep, "", "Hermes Agent")
        self.assertIn("Markdown 表格", p)
        self.assertIn("严禁**在末尾输出 `<<<HERMES_EXEC:...>>>`", p)

    def test_normalize_report_variants_and_fallback_table(self):
        rep_old = {
            "task_id": "G-old", "status": "success",
            "step_results": [{"step_id": 1, "command_or_tool": "uptime", "output_summary": "up 1d", "exit_code": 0}]
        }
        norm_old = bs.normalize_report(rep_old)
        self.assertEqual(norm_old["step_results"][0]["command"], "uptime")
        self.assertEqual(norm_old["step_results"][0]["result"], "up 1d")

        rep_new = {
            "task_id": "G-new", "status": "success", "summary": "5 containers up",
            "steps_executed": [{"id": "s1", "action": "docker stats", "output": "web | 1% | 10M || db | 2% | 20M", "exit_code": 0}],
            "risks": ["内存偏高"]
        }
        norm_new = bs.normalize_report(rep_new)
        md = bs.render_fallback_markdown(norm_new)
        self.assertIn("| web | 1% | 10M |", md)
        self.assertIn("内存偏高", md)

    def test_parse_task_envelope_and_same_second_id_uniqueness(self):
        raw_reply = '好的，开始操作。\n<<<HERMES_EXEC:TASK-ABC>>>\n{“title”:“建目录”,“objective”:“创建 010”,“risk_level”:“low”,“steps”:[{“id”:“s1”,“action”:“mkdir 010”}],}\n<<<END_HERMES_EXEC>>>'
        clean, parsed, err = bs.parse_task_envelope(raw_reply, "TASK-ABC")
        self.assertIsNone(err)
        self.assertEqual(parsed["title"], "建目录")
        self.assertEqual(clean, "好的，开始操作。")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            q = root / "tasks" / "01_queued"
            q.mkdir(parents=True)
            tid1 = bs.next_task_id(root, slug="webbrain")
            (q / f"{tid1}.json").write_text("{}", encoding="utf-8")
            tid2 = bs.next_task_id(root, slug="webbrain")
            self.assertNotEqual(tid1, tid2)
            self.assertTrue(tid2.endswith("-2"))

    def test_fenced_and_truncated_envelopes(self):
        fenced = (
            "我会安排本机只读检查。\n\n"
            "```text\n"
            "<<<HERMES_EXEC:TASK-4E9E79>>>\n"
            '{"title":"分析文件","objective":"只读检查","agent":"dsh","risk_level":"low","steps":[{"id":"s1","action":"stat"}]}\n'
            "<<<END_HERMES_EXEC>>>\n"
            "```"
        )
        clean, items, errs = bs.parse_task_envelopes(fenced, "TASK-4E9E79")
        self.assertEqual(errs, [])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["agent"], "dsh")
        self.assertEqual(clean, "我会安排本机只读检查。")

        alt = (
            "好的。\n"
            "===HERMES_EXEC:TASK-4E9E79===\n"
            '{"title":"分析","objective":"只读","steps":[{"id":"s1","action":"ls"}]}\n'
            "===END_HERMES_EXEC==="
        )
        clean2, items2, errs2 = bs.parse_task_envelopes(alt, "TASK-4E9E79")
        self.assertEqual(errs2, [])
        self.assertEqual(len(items2), 1)
        self.assertEqual(clean2, "好的。")

        truncated = '要准确、来源线索。","agent":"dsh","steps":[{"id":"s1","action":"x"}]}\n<<<END_HERMES_EXEC>>>'
        _, items3, errs3 = bs.parse_task_envelopes(truncated, "TASK-4E9E79")
        self.assertEqual(items3, [])
        self.assertEqual(len(errs3), 1)
        self.assertIn("截断", errs3[0])


class RouterAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_multi_browser_failover_and_ai_review_pipeline(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r = BrainRouter("tok-secret", root, ROUTER_DIR, port=18799, data_dir=root / "state")
            # WebAI Router 默认 Agent 改为 hermes-api / dsh；本用例专测 WatchPaths 协议桥
            r.agents = [{"id": "hermes-wp", "name": "Hermes Agent", "type": "watchpaths", "target": str(root), "enabled": True, "is_default": True}]
            r.rebuild_drivers()
            c_edge = DummyClient("edge-aaa", "Edge")
            c_chrome = DummyClient("chrome-bbb", "Chrome")
            r.clients = {"edge-aaa": c_edge, "chrome-bbb": c_chrome}
            r._sync_client_workers(c_edge, [{"tab_id": 10, "platform": "chatgpt", "status": "READY"}])
            r._sync_client_workers(c_chrome, [{"tab_id": 20, "platform": "grok", "status": "READY"}])

            # 1. Dispatch user prompt -> picks chatgpt first
            res = await r.dispatch_user_prompt("检查目标主机 Docker", preferred=None, auto_bridge=True)
            self.assertTrue(res["ok"])
            self.assertEqual(res["worker_id"], "edge-aaa:chatgpt:10")
            self.assertEqual(r.workers["edge-aaa:chatgpt:10"]["status"], "BUSY")

            # 2. Heartbeat must NOT clobber BUSY status
            r._sync_client_workers(c_edge, [{"tab_id": 10, "platform": "chatgpt", "status": "READY"}])
            self.assertEqual(r.workers["edge-aaa:chatgpt:10"]["status"], "BUSY")

            # 3. ChatGPT times out -> fails over to Grok（v2：超时不冷却，只切换）
            await r._handle_worker_event(c_edge, {
                "worker_id": "edge-aaa:chatgpt:10", "platform": "chatgpt",
                "request_id": res["request_id"], "event": "timeout", "detail": "send_unconfirmed"
            })
            self.assertEqual(r.workers["edge-aaa:chatgpt:10"]["status"], "READY")
            self.assertEqual(c_chrome.sent[-1]["worker_id"], "chrome-bbb:grok:20")

            # 4. Grok replies with task envelope -> task queued in task center -> scheduler drops it into 01_queued
            reply = f'明白。\n<<<HERMES_EXEC:{r.cipher}>>>\n{{"title":"查Docker","objective":"巡检","risk_level":"low","steps":[{{"id":"s1","action":"docker ps"}}]}}\n<<<END_HERMES_EXEC>>>'
            await r._handle_worker_event(c_chrome, {
                "worker_id": "chrome-bbb:grok:20", "platform": "grok",
                "request_id": res["request_id"], "event": "reply_done", "text": reply
            })
            msg_count_before_dup = len(r.messages)
            await r._handle_worker_event(c_chrome, {
                "worker_id": "chrome-bbb:grok:20", "platform": "grok",
                "request_id": res["request_id"], "event": "reply_done", "text": reply
            })
            self.assertEqual(len(r.messages), msg_count_before_dup)
            (root / "tasks" / "01_queued").mkdir(parents=True, exist_ok=True)
            await r._scheduler_tick()
            queued = list((root / "tasks" / "01_queued").glob("G-*.json"))
            self.assertEqual(len(queued), 1)
            tid = queued[0].stem
            self.assertEqual(r.store.get(tid)["state"], "dispatched")

            # 5. Report arrives in reports/ -> driver picks it up -> AI review on Grok -> bridge message
            (root / "reports").mkdir(exist_ok=True)
            rep_data = {"task_id": tid, "status": "success", "summary": "5 containers up", "step_results": [{"id": "s1", "output": "a | b", "exit_code": 0}]}
            (root / "reports" / f"R-{tid}.json").write_text(json.dumps(rep_data), encoding="utf-8")
            await r._scheduler_tick()
            await asyncio.sleep(0.05)
            self.assertEqual(r.store.get(tid)["state"], "done")
            rev_req_id = c_chrome.sent[-1]["request_id"]
            self.assertTrue(rev_req_id.startswith("rev-"))
            await r._handle_worker_event(c_chrome, {
                "worker_id": "chrome-bbb:grok:20", "platform": "grok",
                "request_id": rev_req_id, "event": "reply_done",
                "text": "## 验收结论\n| 容器 | 状态 |\n|---|---|\n| a | Up |",
                "html": "<div><h2>验收结论</h2><table><tr><th>容器</th><th>状态</th></tr></table></div>"
            })
            bridge_msgs = [m for m in r.messages if m["role"] == "bridge"]
            self.assertEqual(len(bridge_msgs), 1)
            self.assertEqual(bridge_msgs[0]["meta"]["review_mode"], "ai")
            self.assertIn("| 容器 | 状态 |", bridge_msgs[0]["text"])
            self.assertIn("<table>", bridge_msgs[0]["meta"].get("display_html", ""))

    async def test_http_auth_and_bootstrap_cors(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r = BrainRouter("tok-secret", root, ROUTER_DIR, port=0, data_dir=root / "state")
            srv = await asyncio.start_server(r.handle_conn, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            r.port = port
            try:
                def fetch(path, headers=None):
                    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {})
                    try:
                        with urllib.request.urlopen(req, timeout=2) as resp:
                            return resp.status, dict(resp.headers), resp.read().decode()
                    except urllib.error.HTTPError as e:
                        try:
                            return e.code, dict(e.headers), e.read().decode()
                        finally:
                            e.close()

                st1, _, _ = await asyncio.to_thread(fetch, "/api/state")
                self.assertEqual(st1, 401)
                st2, _, body2 = await asyncio.to_thread(fetch, "/api/state", {"X-WBR-Token": "tok-secret"})
                self.assertEqual(st2, 200)
                self.assertIn('"cipher"', body2)
                st3, _, _ = await asyncio.to_thread(fetch, "/api/bootstrap", {"Origin": "https://evil.example"})
                self.assertEqual(st3, 403)
                st4, hdr4, _ = await asyncio.to_thread(fetch, "/api/bootstrap", {"Origin": "chrome-extension://abcdef"})
                self.assertEqual(st4, 200)
                self.assertEqual(hdr4.get("Access-Control-Allow-Origin"), "chrome-extension://abcdef")
                st5, _, _ = await asyncio.to_thread(fetch, "/markdown.js")
                self.assertEqual(st5, 200)
            finally:
                srv.close()
                await srv.wait_closed()

    def test_workers_payload_stable_ordering(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r = BrainRouter("tok-secret", root, ROUTER_DIR, port=18799, data_dir=root / "state")
            c_edge = DummyClient("edge-1", "Edge")
            c_chrome = DummyClient("chrome-1", "Chrome")
            r.clients = {"edge-1": c_edge, "chrome-1": c_chrome}
            r._sync_client_workers(c_edge, [{"tab_id": 9, "platform": "deepseek", "status": "READY"}])
            r._sync_client_workers(c_chrome, [{"tab_id": 2, "platform": "claude", "status": "READY"}, {"tab_id": 5, "platform": "gemini", "status": "READY"}])
            order = [w["platform"] for w in r._build_state_payload()["workers"]]
            self.assertEqual(order, ["claude", "gemini", "deepseek"])

    async def test_fragmented_ws_large_html_and_persistent_cooldown(self):
        import base64, os, struct
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r = BrainRouter("tok-secret", root, ROUTER_DIR, port=0, data_dir=root / "state")
            srv = await asyncio.start_server(r.handle_conn, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                key = base64.b64encode(os.urandom(16)).decode()
                hs = (
                    f"GET /ws?token=tok-secret&client_id=chrome-x&browser=Chrome HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
                ).encode()
                writer.write(hs)
                await writer.drain()
                resp = await reader.readuntil(b"\r\n\r\n")
                self.assertIn(b"101 Switching Protocols", resp)

                def send_masked(fin, op, data_bytes):
                    b0 = (0x80 if fin else 0x00) | op
                    n = len(data_bytes)
                    hdr = bytearray([b0])
                    if n < 126:
                        hdr.append(0x80 | n)
                    elif n < 65536:
                        hdr.append(0x80 | 126)
                        hdr.extend(struct.pack("!H", n))
                    else:
                        hdr.append(0x80 | 127)
                        hdr.extend(struct.pack("!Q", n))
                    mask = b"\x12\x34\x56\x78"
                    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data_bytes))
                    writer.write(bytes(hdr) + mask + masked)

                # Register worker & set cooldown
                reg = json.dumps({"type": "register_workers", "workers": [{"tab_id": 1, "platform": "claude", "status": "READY"}]}).encode()
                send_masked(True, 0x1, reg)
                await writer.drain()
                await asyncio.sleep(0.05)

                # Send > 160KB fragmented reply_done across 3 frames with an interleaved Ping!
                big_html = "<div>" + ("A" * 170000) + "</div>"
                req_res = await r.dispatch_user_prompt("测试长分片", preferred=None, auto_bridge=False)
                # Read dispatch frame sent by router
                _ = await asyncio.wait_for(reader.read(4096), timeout=2)
                pl = json.dumps({
                    "type": "worker_event", "worker_id": "chrome-x:claude:1", "platform": "claude",
                    "request_id": req_res["request_id"], "event": "reply_done", "text": "超长完整回复", "html": big_html
                }).encode()
                mid = len(pl) // 2
                send_masked(False, 0x1, pl[:mid])
                send_masked(True, 0x9, b"hi")  # Ping interleaved mid-message
                send_masked(True, 0x0, pl[mid:])
                await writer.drain()
                # Expect Pong frame (0x8A)
                pong_hdr = await asyncio.wait_for(reader.readexactly(4), timeout=2)
                self.assertEqual(pong_hdr[0], 0x8A)
                await asyncio.sleep(0.05)

                self.assertTrue(any(m["role"] == "assistant" and m["text"] == "超长完整回复" and len(m["meta"].get("display_html", "")) > 170000 for m in r.messages))
                writer.close()
            finally:
                srv.close()
                await srv.wait_closed()


if __name__ == "__main__":
    unittest.main(verbosity=2)
